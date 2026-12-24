"""Paid AI calls: each one bought once, inside the spending limits (design section 10).

The ledger is the only memory. Each try writes a ``start`` before the call and a ``done`` or
``failed`` after it, so a crash can lose an answer but never the money it may have cost. Two
threads or processes share the limits, because the check and the ``start`` are one transaction.
"""

from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from catalyst_lab.audit import credential_matches
from catalyst_lab.loop.rules import (
    AI_DAY_USD,
    AI_MONTH_USD,
    AI_SHARES,
    AI_TRIES,
    AI_TRY_GAP_MINUTES,
)
from catalyst_lab.loop.seats import (
    Page,
    Seat,
    SeatError,
    SeatReply,
    SeatRequest,
    data_block,
    reserved_cost,
    version_id,
    with_room,
)

KIND = "LOOP_AI"
TEXT_KIND = "LOOP_AI_TEXT"  # Whole answers and pages, apart, so that adding up costs stays quick.


class Blocked(Exception):
    """The call was not made, and cost nothing. ``last`` is the code with which its last try had
    failed, when that is why there is no other one."""

    def __init__(self, code: str, last: str | None = None):
        super().__init__(code)
        self.code, self.last = code, last


def every_version(seat: str, version: str) -> bool:
    """For tests and rehearsals: every version counts as approved."""
    return True


def no_version(seat: str, version: str) -> bool:
    return False


class Desk:
    def __init__(self, store, seats: dict[str, Seat], now: Callable[[], datetime],
                 approved: Callable[[str, str], bool] = no_version):
        self._store, self._seats, self._now, self._approved = store, seats, now, approved

    def ask(self, day: date, request: SeatRequest, priority: str) -> SeatReply:
        """The recorded answer to this call if there is one, or else a new one. ``day`` is the loop
        day that pays for it. Raises ``Blocked`` or, when the call was made, ``SeatError``."""
        share = AI_SHARES[priority]
        done = _done(self._store, request.call)
        if done:
            return _reply(done)
        seat = self._seats.get(request.seat)
        if seat is None:
            raise Blocked("SEAT_NOT_SET_UP")
        version = version_id(seat.config, request.prompt_version)
        if not self._approved(request.seat, version):
            raise Blocked("VERSION_NOT_APPROVED")

        request = with_room(request, seat.config.effort)
        reserved = reserved_cost(request, seat.config.prices)
        with self._store.transaction() as tx:
            done = _done(tx, request.call)  # Another thread may have finished it just now.
            if done:
                return _reply(done)
            at = self._now()
            number = _next_try(tx, request.call, at)
            spent_day, spent_month = _spent(tx.all(KIND), day)
            if _over(spent_day, reserved, AI_DAY_USD, share):
                raise Blocked("DAY_LIMIT")
            if _over(spent_month, reserved, AI_MONTH_USD, share):
                raise Blocked("MONTH_LIMIT")
            tx.put(KIND, _key(request.call, number, "start"), {
                "call": request.call, "try": number, "day": day, "seat": request.seat,
                "priority": priority, "reserved_usd": reserved, "version": version}, at)

        try:
            reply = seat.ask(request)
        except SeatError as error:
            self._store.put(KIND, _key(request.call, number, "failed"), {
                "call": request.call, "try": number, "code": error.code, "again": error.again,
                "cost_usd": error.cost_usd}, self._now())
            raise
        with self._store.transaction() as tx:
            at = self._now()
            tx.put(TEXT_KIND, _key(request.call, number, "text"), _storable({
                "data": reply.data, "pages": [asdict(page) for page in reply.pages]}), at)
            tx.put(KIND, _key(request.call, number, "done"), {
                "call": request.call, "try": number, "usage": reply.usage,
                "cost_usd": reply.cost_usd, "model": reply.model,
                "served_model": reply.served_model}, at)
        # Read back, so that the first use of an answer and every later one see the same thing.
        return _reply(_done(self._store, request.call))

    def spent(self, day: date) -> Decimal:
        return _spent(self._store.all(KIND), day)[0]

    def spent_month(self, day: date) -> Decimal:
        """In the calendar month of this day."""
        return _spent(self._store.all(KIND), day)[1]


def ask_checked(desk: Desk, day: date, request: SeatRequest, priority: str,
                check: Callable[[SeatReply], list[str]]) -> tuple[SeatReply, list[str]]:
    """An answer, and what ``check`` still finds wrong with it. A wrong answer goes back once,
    with its problems listed. ``check`` must be repeatable: after a crash it runs again."""
    reply = desk.ask(day, request, priority)
    problems = check(reply)
    if not problems:
        return reply, []
    again = replace(request, call=f"{request.call}:again", prompt="\n\n".join((
        request.prompt, "You answered this before. Our code found the problems below. Answer "
        "again in full, with every problem fixed.",
        data_block({"your_answer": reply.data, "problems": problems}))))
    reply = desk.ask(day, again, priority)
    return reply, check(reply)


def _key(call, number, part):
    return f"loop:ai:{call}:{number}:{part}"


def _done(records, call) -> dict | None:
    """The answer on record. There can be two when a slow try outlasted the gap and another one
    was made meanwhile. The first to be recorded stays the answer."""
    found = [records.get(_key(call, number, "done")) for number in range(1, AI_TRIES + 1)]
    done = min(filter(None, found), key=lambda done: done["_at"], default=None)
    return done and {**done, **_text(records, call, done["try"])}


def _text(records, call, number):
    text = records.get(_key(call, number, "text"))
    return {"data": text["data"], "pages": text["pages"]}


def _next_try(tx, call, at) -> int:
    """The number of the next try, or ``Blocked``. A start without an end is a try under way in
    another thread, or one that a crash cut off: either way it counts, and the gap applies."""
    for number in range(1, AI_TRIES + 1):
        start = tx.get(_key(call, number, "start"))
        if start is None:
            return number
        failed = tx.get(_key(call, number, "failed"))
        if failed and not failed["again"]:
            break
        since = (failed or start)["_at"]
        if number < AI_TRIES and at - since < timedelta(minutes=AI_TRY_GAP_MINUTES):
            raise Blocked("TRY_LATER")
    raise Blocked("NO_TRIES_LEFT", failed and failed["code"])


def last_failure(records, call) -> str | None:
    """The code with which the last try of this call, or of its second round, failed."""
    ends = [failed for each in (call, f"{call}:again") for number in range(1, AI_TRIES + 1)
            if records.get(_key(each, number, "start"))
            for failed in [records.get(_key(each, number, "failed"))]]
    return ends[-1]["code"] if ends and ends[-1] else None


def _over(spent, reserved, limit, share) -> bool:
    """A kind of call stops once its share is spent. No call at all may start if it could take the
    spending past the whole limit."""
    return spent >= limit * share or spent + reserved > limit


def _spent(records, day) -> tuple[Decimal, Decimal]:
    """What the day and its month have cost: the real cost of every try that ended, and what was
    set aside for every try that did not."""
    ended = {(record["call"], record["try"]): Decimal(record["cost_usd"])
             for record in records if "cost_usd" in record}
    of_day = of_month = Decimal(0)
    for start in records:
        if "reserved_usd" not in start:
            continue
        cost = ended.get((start["call"], start["try"]), Decimal(start["reserved_usd"]))
        if start["day"] == day.isoformat():
            of_day += cost
        if start["day"][:7] == day.isoformat()[:7]:
            of_month += cost
    return of_day, of_month


def _storable(value):
    """Web text can hold characters that the ledger's JSON cannot. And it can show a made-up key as
    an example: the hourly audit copy refuses anything that looks like one, for good."""
    if isinstance(value, str):
        text = value.replace("\x00", "").encode("utf-8", "replace").decode()
        for _, match in list(credential_matches(text)):
            text = text.replace(match.group(0), "[looks like a key]")
        return text
    if isinstance(value, dict):
        return {_storable(key): _storable(inner) for key, inner in value.items()}
    if isinstance(value, list | tuple):
        return [_storable(inner) for inner in value]
    return value


def _reply(done) -> SeatReply:
    return SeatReply(done["data"], done["model"], done["served_model"],
                     tuple(Page(**page) for page in done["pages"]), done["usage"],
                     Decimal(done["cost_usd"]))
