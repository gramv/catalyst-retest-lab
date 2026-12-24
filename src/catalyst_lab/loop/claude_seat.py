"""A seat held through Anthropic's official SDK.

The caller makes the client, with its key. Nothing here reads the environment, and an error
leaves as a short code: the SDK's own exceptions hold the request and its headers, so they are
never passed on, not even as the cause.
"""

import json
import time
from collections.abc import Callable
from decimal import Decimal

import anthropic
import httpx2
from anthropic.types.beta import BetaUsage

from catalyst_lab.loop.seats import (
    MAX_SEARCHES,
    Page,
    SeatError,
    SeatReply,
    SeatRequest,
    address,
    reserved_cost,
)
from catalyst_lab.loop.settings import SeatConfig

MAX_TURNS = 6  # A long web answer arrives in parts. Past this many it is given up.
MAX_FETCHES = 10  # For each part, like MAX_SEARCHES.
FETCH_TOKENS = 10_000  # The most the model reads of one page.
MAX_PAGES = 60
PAGE_TEXT = 20_000  # Characters kept of one page.

WEB_TOOLS = [
    {"type": "web_search_20260318", "name": "web_search", "max_uses": MAX_SEARCHES},
    {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": MAX_FETCHES,
     "max_content_tokens": FETCH_TOKENS},
]
FALLBACK_BETA = "server-side-fallback-2026-07-01"

TOKENS = {"input_tokens": "input", "output_tokens": "output",
          "cache_read_input_tokens": "cache_read", "cache_creation_input_tokens": "cache_write"}
READING = {name: price for name, price in TOKENS.items() if price != "output"}

# How an answer can stop, or a request fail: our code, and whether another try could help.
STOPS = {"refusal": ("REFUSED", False), "max_tokens": ("CUT_SHORT", True),
         "model_context_window_exceeded": ("CUT_SHORT", True),
         "schema_enforcement_failed": ("WRONG_FORMAT", True)}
RATE_LIMITED, OVERLOADED = ("RATE_LIMITED", True), ("OVERLOADED", True)
TIMED_OUT, NO_CONNECTION = ("TIMED_OUT", True), ("NO_CONNECTION", True)
PROVIDER_DOWN, BILLING = ("PROVIDER_DOWN", True), ("BILLING", False)
PAUSED_TOO_OFTEN = "PAUSED_TOO_OFTEN", True
FAILURES = {
    "enforced_spend_limit_reached": BILLING,  # The account's own cap, sent as a rate limit.
    "rate_limit_error": RATE_LIMITED, 429: RATE_LIMITED,
    "overloaded_error": OVERLOADED, 529: OVERLOADED,
    "timeout_error": TIMED_OUT, 408: TIMED_OUT, 504: TIMED_OUT,
    "api_error": PROVIDER_DOWN,
    "authentication_error": ("KEY_REFUSED", False), 401: ("KEY_REFUSED", False),
    "billing_error": BILLING, 402: BILLING,
    "permission_error": ("NOT_ALLOWED", False), 403: ("NOT_ALLOWED", False),
    "not_found_error": ("MODEL_NOT_FOUND", False), 404: ("MODEL_NOT_FOUND", False),
}
# The connection was lost after the request had gone out and before a word came back.
UNANSWERED = (httpx2.ReadTimeout, httpx2.ReadError, httpx2.RemoteProtocolError)


class ClaudeSeat:
    """``clock`` counts seconds. It says when the time of a call is over."""

    def __init__(self, config: SeatConfig, client: anthropic.Anthropic,
                 clock: Callable[[], float] = time.monotonic):
        self.config, self._client, self._clock = config, client, clock

    def ask(self, request: SeatRequest) -> SeatReply:
        settings, reserved = self._settings(request), reserved_cost(request, self.config.prices)
        replies, paid, ends = [], Decimal(0), self._clock() + 60 * request.minutes
        for _ in range(MAX_TURNS):
            reply, error = self._send(settings, request, ends)
            if error is not None:
                raise SeatError(error.code, error.again, paid + error.cost_usd)
            replies.append(reply)
            paid += self._cost(reply)
            if reply.model != self.config.model and not request.other_model_ok:
                raise SeatError("OTHER_MODEL", False, paid)
            if reply.stop_reason != "pause_turn":
                break
            if self._clock() >= ends:
                raise SeatError(*TIMED_OUT, paid)
            # The parts share the tokens and the money that were set aside for one answer.
            settings["max_tokens"] = left = request.max_tokens - _usage(replies)["output_tokens"]
            if left < 1 or paid + self._one_more(reply, left) > reserved:
                raise SeatError(*PAUSED_TOO_OFTEN, paid)
            # The provider carries on from its own paused replies: all of them, in order, with no
            # new question. Their working files are in a container that has to be named again.
            settings["messages"].append(
                {"role": "assistant", "content": _to_send_back(reply.content)})
            if reply.container is not None:
                settings["container"] = reply.container.id
        else:
            raise SeatError(*PAUSED_TOO_OFTEN, paid)
        if reply.stop_reason != "end_turn":
            code, again = STOPS.get(reply.stop_reason, ("STOPPED_EARLY", True))
            raise SeatError(code, again, paid)
        data = _data(reply)
        if data is None:
            raise SeatError("WRONG_FORMAT", True, paid)
        return SeatReply(data, self.config.model, reply.model, _pages(replies, data),
                         _usage(replies), paid)

    def _settings(self, request):
        """No thinking, sampling or tool choice settings: current models reject them."""
        settings = {
            "model": self.config.model, "max_tokens": request.max_tokens, "system": request.system,
            "messages": [{"role": "user", "content": request.prompt}],
            "output_config": {"effort": self.config.effort,
                              "format": {"type": "json_schema", "schema": request.schema}}}
        if request.web:
            # After each search the provider reads the whole answer so far again. From its cache
            # that costs a tenth.
            settings |= {"tools": WEB_TOOLS, "cache_control": {"type": "ephemeral"}}
        if request.other_model_ok:
            settings |= {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        return settings

    def _send(self, settings, request, ends):
        """One reply, or the error that stopped it. The error is returned, not raised, because
        raised in here it would hold on to the SDK's exception."""
        begun = False
        api = self._client.beta if request.other_model_ok else self._client
        try:
            with api.messages.stream(**settings) as stream:
                begun = True
                stream.response.stream = _InTime(stream.response.stream,
                                                 lambda: self._clock() >= ends)
                reply = stream.get_final_message()
            if reply.stop_reason is not None:
                return reply, None
            code, again = NO_CONNECTION  # The stream ended before the answer did.
        except Exception as problem:
            code, again = _named(problem)
            begun = begun or isinstance(problem.__cause__, UNANSWERED)
        # What a broken answer cost is not known, so it counts at what was set aside for it.
        cost = reserved_cost(request, self.config.prices) if begun else Decimal(0)
        return None, SeatError(code, again, cost)

    def _cost(self, reply) -> Decimal:
        return self._tokens(reply, TOKENS) + _searches(reply) * self.config.prices["search"]

    def _one_more(self, reply, left) -> Decimal:
        """What the part after this one may cost: every token that is left, every search, and as
        much reading as this one did."""
        prices = self.config.prices
        return (self._tokens(reply, READING) + left * prices["output"] / 1_000_000
                + MAX_SEARCHES * prices["search"])

    def _tokens(self, reply, kinds) -> Decimal:
        prices, total = self.config.prices, Decimal(0)
        for model, tokens in _attempts(reply):
            cost = sum(tokens[name] * prices[price] for name, price in kinds.items()) / 1_000_000
            # We only know our own model's prices. Twice as much is a careful guess for another.
            total += cost if model == self.config.model else 2 * cost
        return total


class _InTime(httpx2.SyncByteStream):
    """What the provider sends, until the time is over. The SDK's own events are not enough for
    that: it keeps the pings to itself, and a call that hangs can go on sending them for hours."""

    def __init__(self, stream, is_over):
        self._stream, self._is_over = stream, is_over

    def __iter__(self):
        for part in self._stream:
            if self._is_over():
                raise httpx2.ReadTimeout("The time for this call is over")
            yield part

    def close(self):
        self._stream.close()


def _named(problem) -> tuple[str, bool]:
    if isinstance(problem, anthropic.APIStatusError):
        # Once an answer has begun, the status is 200 and only the type says what went wrong.
        status = problem.status_code
        other = PROVIDER_DOWN if status == 200 or status >= 500 else ("REQUEST_REFUSED", False)
        named = (FAILURES.get(sign) for sign in (problem.error_code, problem.type, status))
        return next(filter(None, named), other)
    if isinstance(problem, anthropic.APITimeoutError):
        return TIMED_OUT
    if isinstance(problem, anthropic.APIConnectionError):
        return NO_CONNECTION
    return f"UNEXPECTED_{type(problem).__name__.upper()}", True


def _attempts(reply) -> list[tuple[str, dict]]:
    """Each model that worked on the reply, with its tokens. After a change of model the totals
    cover only the last one, and the steps cover them all. Only the beta endpoint can change the
    model: on the plain one, the SDK would leave the steps unread and as they were at the start."""
    steps = reply.usage.iterations if isinstance(reply.usage, BetaUsage) else None
    return [(getattr(step, "model", None) or reply.model,
             {name: getattr(step, name, None) or 0 for name in TOKENS})
            for step in steps or [reply.usage]]


def _searches(reply) -> int:
    used = reply.usage.server_tool_use
    return used.web_search_requests or 0 if used else 0


def _usage(replies) -> dict:
    attempts = [tokens for reply in replies for _, tokens in _attempts(reply)]
    return {"requests": len(replies),
            **{name: sum(tokens[name] for tokens in attempts) for name in TOKENS},
            "web_search_requests": sum(map(_searches, replies))}


def _to_send_back(content):
    """The reply unchanged, unless another model took over part way through it. Then what the first
    one was thinking, and any search it left open, may not be sent back."""
    last = max((n for n, block in enumerate(content) if block.type == "fallback"), default=None)
    if last is None:
        return content
    answered = {getattr(block, "tool_use_id", None) for block in content}
    dropped = {"thinking", "redacted_thinking", "connector_text", "tool_use"}
    return [block for n, block in enumerate(content) if n >= last or not (
        block.type in dropped or block.type == "server_tool_use" and block.id not in answered)]


def _data(reply) -> dict | None:
    """The JSON object in the last text block: with the web tools, earlier ones are remarks."""
    texts = [block.text for block in reply.content if block.type == "text"]
    try:
        data = json.loads(texts[-1])
        json.dumps(data, allow_nan=False)  # Python reads NaN and Infinity; no record holds them.
    except (IndexError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pages(replies, data) -> tuple[Page, ...]:
    """Every page the searches listed or the model opened, once each. The ones the answer names
    come first, then the ones with text, so that the limit drops what matters least."""
    found = {}
    for reply in replies:
        for result in _results(reply.to_dict(warnings=False)):
            url, document = result.get("url"), result.get("content") or {}
            if not url:
                continue
            source = document.get("source") or {}
            text = source.get("data") if source.get("type") == "text" else None
            title = document.get("title") or result.get("title")
            before = found.get(url, Page(url, "", None))
            found[url] = Page(url, title or before.title, text[:PAGE_TEXT] if text else before.text)
    named = {address(text) for text in _texts(data)}
    ranked = sorted(found.values(),
                    key=lambda page: (address(page.url) not in named, page.text is None))
    return tuple(ranked[:MAX_PAGES])


def _texts(value):
    if isinstance(value, dict | list):
        for inner in value.values() if isinstance(value, dict) else value:
            yield from _texts(inner)
    else:
        yield value


def _results(value):
    """Search and fetch results, however deep: a code run holds the results of its own searches."""
    if isinstance(value, dict):
        if value.get("type") in ("web_search_result", "web_fetch_result"):
            yield value
        else:
            for inner in value.values():
                yield from _results(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _results(inner)
