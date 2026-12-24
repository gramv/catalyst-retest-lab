"""Paid AI calls: bought once, inside the spending limits, with a few spaced tries."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from itertools import count

import pytest

from catalyst_lab import localdb
from catalyst_lab.audit import credential_findings
from catalyst_lab.authorization import RiskRepository
from catalyst_lab.loop import desk as desk_module
from catalyst_lab.loop.desk import Blocked, Desk, ask_checked, every_version
from catalyst_lab.loop.rules import AI_DAY_USD, AI_MONTH_USD, AI_TRIES, AI_TRY_GAP_MINUTES
from catalyst_lab.loop.seats import (
    Page,
    ScriptedSeat,
    SeatError,
    SeatReply,
    SeatRequest,
    reserved_cost,
    version_id,
)
from catalyst_lab.loop.settings import SeatConfig
from catalyst_lab.loop.store import LoopStore, MemoryStore
from catalyst_lab.managed_store import ManagedStore
from tests.loop_kit import Clock

DAY = date(2026, 12, 28)
PRICES = {"input": D("4"), "output": D("20"), "cache_read": D("0.4"), "cache_write": D("8"),
          "search": D("0.01")}
CONFIG = SeatConfig("scanner", "scripted", "test-model", "high", PRICES)
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"],
          "additionalProperties": False}
YEARS = count(2031)  # The ledger is shared by the whole session, so each test gets its own year.


@pytest.fixture(params=["memory", "ledger"])
def any_store(request):
    if request.param == "memory":
        return MemoryStore()
    cluster = request.getfixturevalue("cluster")
    return LoopStore(ManagedStore(RiskRepository(
        localdb.connection_url(cluster, "catalyst_risk"))))


def request_for(call="2026-12-28:memo", **changes):
    return SeatRequest(**{
        "call": call, "seat": "scanner", "system": "Be exact.", "prompt": "Count.",
        "schema": SCHEMA, "web": False, "max_tokens": 1000, "other_model_ok": False,
        "prompt_version": "MEMO_V1", **changes})


RESERVED = reserved_cost(request_for(), PRICES)


def answer(cost="0.5", **changes):
    return SeatReply(**{
        "data": {"n": 7, "p": 0.55}, "model": "test-model", "served_model": "test-model",
        "pages": (Page("https://a.test", "A", "words"), Page("https://b.test", "B", None)),
        "usage": {"input_tokens": 10}, "cost_usd": D(cost), **changes})


class Bench:
    """A desk with one seat, whose next answers a test lines up. An exception is raised."""

    def __init__(self, store=None, approved=every_version):
        self.store, self.clock = store or MemoryStore(), Clock()
        self.next = []
        self.seat = ScriptedSeat(self._answer, CONFIG)
        self.approved = approved
        self.desk = self.fresh_desk()

    def _answer(self, request):
        result = self.next.pop(0) if self.next else answer()
        if isinstance(result, BaseException):
            raise result
        return result

    def fresh_desk(self):
        return Desk(self.store, {"scanner": self.seat}, self.clock.now, self.approved)

    @property
    def calls(self):
        return len(self.seat.requests)

    def ask(self, *results, day=DAY, priority="memo", **changes):
        self.next = list(results)
        return self.desk.ask(day, request_for(**changes), priority)

    def blocked(self, **changes):
        before = self.calls
        with pytest.raises(Blocked) as caught:
            self.ask(**changes)
        assert self.calls == before  # A blocked call is never made.
        self.last = caught.value.last
        return caught.value.code

    def spend(self, dollars, day=DAY):
        """Put a finished call of this cost on the books."""
        self.ask(answer(dollars), day=day, priority="forecast", call=f"{day}:spend:{self.calls}")


# --- Bought once -------------------------------------------------------------------------------


def test_a_paid_answer_is_reused_after_a_crash(any_store):
    bench = Bench(any_store)
    day = date(next(YEARS), 1, 5)
    call = f"{day}:memo"
    first = bench.ask(day=day, call=call)
    again = bench.fresh_desk().ask(day, request_for(call), "memo")
    assert bench.calls == 1 and again == first == answer()
    assert isinstance(again.cost_usd, D) and isinstance(again.pages, tuple)
    assert bench.desk.spent(day) == D("0.5")


def test_a_paid_answer_is_free_even_when_the_seat_or_the_money_is_gone():
    bench = Bench()
    bench.ask()
    bench.spend("14.6")
    unapproved = Desk(bench.store, {}, bench.clock.now)
    assert unapproved.ask(DAY, request_for(), "memo") == answer()


def test_an_answer_that_arrives_while_a_second_one_is_asked_for_is_not_bought_twice():
    bench = Bench()

    def meanwhile(seat, version):
        """Another desk buys the same answer after this one has looked and found nothing."""
        if not bench.calls:
            Desk(bench.store, {"scanner": bench.seat}, bench.clock.now, every_version).ask(
                DAY, request_for(), "memo")
            bench.clock.move(minutes=AI_TRY_GAP_MINUTES)
        return True

    bench.desk = Desk(bench.store, {"scanner": bench.seat}, bench.clock.now, meanwhile)
    assert bench.ask() == answer() and bench.calls == 1


def test_a_slow_try_that_ends_last_does_not_replace_the_answer_already_used():
    """A try still running after the gap looks like one that a crash cut off, so a second one may
    start. Whichever is on record first is the answer for everyone, and both are paid for."""
    bench = Bench()

    def slow(request):
        if bench.calls == 1:
            bench.clock.move(minutes=AI_TRY_GAP_MINUTES)
            used.append(bench.fresh_desk().ask(DAY, request_for(), "memo"))
            bench.clock.move(seconds=1)
            return answer("0.25", data={"n": 1})
        return answer("0.5", data={"n": 2})

    used = []
    bench.seat = ScriptedSeat(slow, CONFIG)
    bench.desk = bench.fresh_desk()
    first = bench.ask()
    assert bench.calls == 2 and [reply.data for reply in used] == [{"n": 2}]
    assert first.data == bench.ask().data == {"n": 2}
    assert bench.desk.spent(DAY) == D("0.75")


def test_two_calls_with_different_names_are_two_calls():
    bench = Bench()
    bench.ask(call="2026-12-28:forecast:plain")
    bench.ask(call="2026-12-28:forecast:lessons")
    assert bench.calls == 2 and bench.desk.spent(DAY) == D("1.0")


def test_the_start_is_on_record_before_the_call_is_made():
    bench = Bench()
    seen = []

    def look(request):
        seen.append(bench.store.get("loop:ai:2026-12-28:memo:1:start"))
        return answer()

    bench.seat = ScriptedSeat(look, CONFIG)
    bench.desk = bench.fresh_desk()
    bench.ask()
    [start] = seen
    assert start["day"] == "2026-12-28" and start["priority"] == "memo"
    assert D(start["reserved_usd"]) == RESERVED > 0
    assert start["version"] == version_id(CONFIG, "MEMO_V1")


def test_the_whole_answer_is_kept():
    bench = Bench()
    bench.ask(answer(served_model="test-model-other"))
    kept = bench.store.get("loop:ai:2026-12-28:memo:1:done")
    assert kept["cost_usd"] == "0.5" and "pages" not in kept  # Costs are added up without them.
    assert (kept["model"], kept["served_model"]) == ("test-model", "test-model-other")
    assert kept["usage"] == {"input_tokens": 10}
    text = bench.store.get("loop:ai:2026-12-28:memo:1:text")
    assert text["data"] == {"n": 7, "p": 0.55}
    assert text["pages"][0] == {"url": "https://a.test", "title": "A", "text": "words"}


def test_web_text_that_looks_like_a_key_cannot_stop_the_audit_copies():
    """A page may show a made-up key in an example. The hourly copy of the ledger refuses any text
    that looks like one, and every later copy would meet it again."""
    shown = "Authorization: " + "Bearer " + "eyJhbGciOiJIUzI1NiJ9" * 2
    bench = Bench()
    reply = bench.ask(answer(data={"why": f"They write {shown} there."}, pages=(
        Page("https://a.test", "How to call us", f"Send {shown} each time."),)))
    assert credential_findings(json.dumps(bench.store.all("LOOP_AI_TEXT"), default=str)) == []
    assert reply.data == {"why": "They write Authorization: [looks like a key] there."}
    assert reply.pages[0].text == "Send Authorization: [looks like a key] each time."


def test_a_page_with_characters_the_ledger_cannot_hold_does_not_lose_the_answer(any_store):
    bench = Bench(any_store)
    day = date(next(YEARS), 1, 5)
    odd = answer(data={"n\x00": ["a\x00b", "c\ud800"]},
                 pages=(Page("https://a.test", "A\x00", "x\x00y"),))
    reply = bench.ask(odd, day=day, call=f"{day}:news")
    assert reply.data == {"n": ["ab", "c?"]}
    assert reply.pages == (Page("https://a.test", "A", "xy"),)


@pytest.mark.parametrize("effort, tokens", [("high", 48_000), ("xhigh", 64_000), ("max", 64_000)])
def test_a_seat_that_thinks_longer_gets_more_room_for_it(effort, tokens):
    """The provider's advice for these two. A long answer would else be cut off, and paid again."""
    bench = Bench()
    bench.seat = ScriptedSeat(lambda _: answer(), replace(CONFIG, effort=effort))
    bench.desk = bench.fresh_desk()
    bench.ask(max_tokens=48_000)
    [asked], [start] = bench.seat.requests, [r for r in bench.store.all("LOOP_AI")
                                             if "reserved_usd" in r]
    assert asked.max_tokens == tokens
    assert D(start["reserved_usd"]) == reserved_cost(asked, PRICES)


# --- An answer our own code finds wrong ----------------------------------------------------------


def wrong(reply):
    return [] if reply.data["n"] == 7 else [f"n is {reply.data['n']}, not 7"]


def test_a_wrong_answer_goes_back_once_with_its_problems_and_a_restart_pays_for_neither():
    bench = Bench()
    bench.next = [answer(data={"n": 1}), answer(data={"n": 7})]
    reply, problems = ask_checked(bench.desk, DAY, request_for(), "memo", wrong)
    assert (reply.data, problems, bench.calls) == ({"n": 7}, [], 2)
    first, second = bench.seat.requests
    assert second.call == f"{first.call}:again" and second.prompt.startswith(first.prompt)
    assert "n is 1, not 7" in second.prompt and second.schema == first.schema
    reply, _ = ask_checked(bench.fresh_desk(), DAY, request_for(), "memo", wrong)
    assert reply.data == {"n": 7} and bench.calls == 2


def test_an_answer_that_stays_wrong_is_returned_with_its_problems_and_never_asked_a_third_time():
    bench = Bench()
    bench.next = [answer(data={"n": 1}), answer(data={"n": 2})]
    reply, problems = ask_checked(bench.desk, DAY, request_for(), "memo", wrong)
    assert (reply.data, problems, bench.calls) == ({"n": 2}, ["n is 2, not 7"], 2)


def test_a_right_answer_is_not_sent_back():
    bench = Bench()
    assert ask_checked(bench.desk, DAY, request_for(), "memo", wrong)[1] == []
    assert bench.calls == 1


# --- Spending ----------------------------------------------------------------------------------


def test_a_call_that_never_ended_still_counts():
    bench = Bench()
    with pytest.raises(KeyboardInterrupt):
        bench.ask(KeyboardInterrupt())
    assert bench.fresh_desk().spent(DAY) == RESERVED
    assert bench.fresh_desk().spent_month(DAY) == RESERVED


def test_a_failed_call_counts_what_it_cost():
    bench = Bench()
    with pytest.raises(SeatError):
        bench.ask(SeatError("CUT_SHORT", again=True, cost_usd=D("0.25")))
    assert bench.desk.spent(DAY) == D("0.25")
    bench.clock.move(minutes=AI_TRY_GAP_MINUTES)
    bench.ask(answer("0.5"))
    assert bench.desk.spent(DAY) == D("0.75")


def test_practice_stops_first_then_memos_then_forecasts():
    bench = Bench()
    bench.spend("8.99")
    bench.ask(answer("0.02"), priority="practice", call="p1")
    assert bench.desk.spent(DAY) == D("9.01")
    assert bench.blocked(priority="practice", call="p2") == "DAY_LIMIT"
    bench.ask(answer("3.75"), priority="memo", call="m1")
    assert bench.desk.spent(DAY) == D("12.76")
    assert bench.blocked(priority="memo", call="m2") == "DAY_LIMIT"
    bench.ask(answer("2.24"), priority="forecast", call="f1")
    assert bench.desk.spent(DAY) == AI_DAY_USD
    for priority in ("practice", "memo", "forecast"):
        assert bench.blocked(priority=priority, call="last") == "DAY_LIMIT"


def test_a_kind_of_call_stops_as_soon_as_its_share_is_used_up():
    bench = Bench()
    bench.spend("9")
    assert bench.blocked(priority="practice") == "DAY_LIMIT"


def test_practice_and_memos_stop_first_in_a_month_too():
    bench = Bench()
    for number in range(12):
        bench.spend("12.5", day=date(2026, 12, 1) + timedelta(days=number))
    assert bench.blocked(priority="practice") == "MONTH_LIMIT"  # 150 of 250.
    bench.ask(answer("12.5"), priority="memo")
    for number in range(4):
        bench.spend("12.5", day=date(2026, 12, 13) + timedelta(days=number))
    assert bench.blocked(priority="memo", call="m2") == "MONTH_LIMIT"  # 212.50 of 250.
    bench.ask(day=DAY + timedelta(days=1), priority="forecast", call="f")


def test_a_call_that_could_pass_the_whole_limit_is_not_started():
    bench = Bench()
    bench.spend(AI_DAY_USD - RESERVED + D("0.01"))
    assert bench.blocked(priority="forecast") == "DAY_LIMIT"
    bench = Bench()
    bench.spend(AI_DAY_USD - RESERVED)
    bench.ask(priority="forecast")


def test_the_day_is_the_loop_day_the_caller_gives():
    bench = Bench()
    bench.spend("15")
    bench.ask(day=DAY + timedelta(days=1), call="tomorrow")
    assert bench.desk.spent(DAY) == D("15")
    assert bench.desk.spent(DAY + timedelta(days=1)) == D("0.5")
    assert bench.desk.spent_month(DAY) == D("15.5")


def test_the_month_limit_blocks_forecasts_too():
    bench = Bench()
    for number in range(20):
        bench.spend("12.5", day=date(2026, 12, 1) + timedelta(days=number))
    assert bench.desk.spent_month(DAY) == AI_MONTH_USD and bench.desk.spent(DAY) == 0
    assert bench.blocked(priority="forecast") == "MONTH_LIMIT"
    assert bench.desk.spent_month(date(2027, 1, 1)) == 0
    bench.ask(day=date(2027, 1, 1), call="new-month")


def test_the_same_month_of_another_year_is_another_month():
    bench = Bench()
    bench.spend("5")
    assert bench.desk.spent_month(date(2027, 12, 28)) == 0


def test_a_call_under_way_in_another_thread_already_counts(any_store):
    bench = Bench(any_store)
    day = date(next(YEARS), 1, 5)
    bench.spend(AI_DAY_USD - 2 * RESERVED + D("0.05"), day=day)  # Room for one, not for two.
    started, finish = threading.Event(), threading.Event()

    def slow(request):
        started.set()
        assert finish.wait(20)
        return answer("0.01")

    desk = Desk(any_store, {"scanner": ScriptedSeat(slow, CONFIG)}, bench.clock.now, every_version)
    with ThreadPoolExecutor(1) as other:
        first = other.submit(desk.ask, day, request_for(f"{day}:first"), "forecast")
        try:
            assert started.wait(20)
            code = bench.blocked(day=day, call=f"{day}:second", priority="forecast")
        finally:
            finish.set()
        assert code == "DAY_LIMIT" and first.result(20) == answer("0.01")
    bench.ask(day=day, call=f"{day}:second", priority="forecast")  # It cost less than set aside.


def test_only_one_of_two_desks_racing_for_the_same_call_pays(any_store, monkeypatch):
    """The spending is added up after a desk has seen that nobody has started, and before it writes
    its own start. Waiting there for the other desk lets both through, unless one has the lock."""
    bench, day = Bench(any_store), date(next(YEARS), 1, 5)
    both, add_up = threading.Barrier(2), desk_module._spent

    def wait_and_add_up(*args):
        with suppress(threading.BrokenBarrierError):
            both.wait(0.5)
        return add_up(*args)

    def race(_):
        try:
            return bench.fresh_desk().ask(day, request_for(f"{day}:raced"), "memo")
        except Blocked as blocked:
            return blocked.code

    bench.seat = ScriptedSeat(lambda request: answer("0.25"), CONFIG)
    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as threads:
        patch.setattr(desk_module, "_spent", wait_and_add_up)
        got = list(threads.map(race, range(2)))
    assert bench.seat.calls == 1 and bench.desk.spent(day) == D("0.25")
    assert answer("0.25") in got and all(one in (answer("0.25"), "TRY_LATER") for one in got)


def test_two_desks_share_the_money_through_the_ledger():
    bench = Bench()
    other = bench.fresh_desk()
    bench.spend("15")
    with pytest.raises(Blocked, match="DAY_LIMIT"):
        other.ask(DAY, request_for(), "forecast")


# --- Tries -------------------------------------------------------------------------------------


def test_three_tries_five_minutes_apart():
    bench = Bench()
    for number in range(AI_TRIES):
        with pytest.raises(SeatError, match="OVERLOADED"):
            bench.ask(SeatError("OVERLOADED", again=True))
        if number < AI_TRIES - 1:
            assert bench.blocked() == "TRY_LATER"
            bench.clock.move(minutes=AI_TRY_GAP_MINUTES, seconds=-1)
            assert bench.blocked() == "TRY_LATER"
            bench.clock.move(seconds=1)
    assert bench.blocked() == "NO_TRIES_LEFT"
    assert bench.last == "OVERLOADED"  # So that the page can say why.
    bench.clock.move(days=1)
    assert bench.blocked() == "NO_TRIES_LEFT" and bench.calls == AI_TRIES
    failed = bench.store.get("loop:ai:2026-12-28:memo:3:failed")
    assert (failed["code"], failed["again"], failed["cost_usd"]) == ("OVERLOADED", True, "0")


def test_the_gap_starts_when_the_try_failed_not_when_it_began():
    bench = Bench()

    def slow(request):
        bench.clock.move(minutes=20)
        raise SeatError("TIMED_OUT", again=True)

    bench.seat = ScriptedSeat(slow, CONFIG)
    bench.desk = bench.fresh_desk()
    with pytest.raises(SeatError):
        bench.ask()
    assert bench.blocked() == "TRY_LATER"


def test_an_unfinished_start_uses_up_a_try():
    bench = Bench()
    with pytest.raises(KeyboardInterrupt):
        bench.ask(KeyboardInterrupt())
    bench.desk = bench.fresh_desk()
    assert bench.blocked() == "TRY_LATER"
    bench.clock.move(minutes=AI_TRY_GAP_MINUTES)
    assert bench.ask() == answer()
    assert bench.store.get("loop:ai:2026-12-28:memo:2:done")
    assert bench.desk.spent(DAY) == RESERVED + D("0.5")


def test_an_error_that_will_not_go_away_ends_the_tries():
    bench = Bench()
    with pytest.raises(SeatError):
        bench.ask(SeatError("OTHER_MODEL", again=False, cost_usd=D("0.1")))
    bench.clock.move(hours=1)
    assert bench.blocked() == "NO_TRIES_LEFT" and bench.last == "OTHER_MODEL"


def test_a_last_try_that_a_crash_cut_off_has_no_known_reason():
    bench = Bench()
    for error in (SeatError("OVERLOADED", again=True),) * (AI_TRIES - 1) + (KeyboardInterrupt(),):
        with pytest.raises(type(error)):
            bench.ask(error)
        bench.clock.move(minutes=AI_TRY_GAP_MINUTES)
    assert bench.blocked() == "NO_TRIES_LEFT" and bench.last is None


# --- Who may be asked --------------------------------------------------------------------------


def test_a_seat_that_is_not_set_up_is_not_an_error():
    bench = Bench()
    assert bench.blocked(seat="judge_lead") == "SEAT_NOT_SET_UP"
    assert bench.desk.spent(DAY) == 0


def test_a_model_that_was_not_approved_is_not_called():
    known = version_id(CONFIG, "MEMO_V1")
    bench = Bench(approved=lambda seat, version: (seat, version) == ("scanner", known))
    bench.ask()
    assert bench.blocked(call="new", prompt_version="MEMO_V2") == "VERSION_NOT_APPROVED"
    newer = SeatConfig("scanner", "scripted", "test-model-2", "high", PRICES)
    bench.seat = ScriptedSeat(lambda request: answer(), newer)
    bench.desk = bench.fresh_desk()
    assert bench.blocked(call="new") == "VERSION_NOT_APPROVED"


def test_a_version_is_approved_for_one_seat_only():
    bench = Bench(approved=lambda seat, version: seat == "scanner")
    bench.desk = Desk(bench.store, {"scanner": bench.seat, "judge_second": bench.seat},
                      bench.clock.now, bench.approved)
    assert bench.blocked(seat="judge_second") == "VERSION_NOT_APPROVED"
    bench.ask()


def test_nothing_is_approved_unless_someone_says_so():
    bench = Bench()
    desk = Desk(bench.store, {"scanner": bench.seat}, bench.clock.now)
    with pytest.raises(Blocked, match="VERSION_NOT_APPROVED"):
        desk.ask(DAY, request_for(), "memo")
    assert bench.calls == 0


def test_an_unknown_priority_is_a_mistake_and_costs_nothing():
    bench = Bench()
    with pytest.raises(KeyError):
        bench.ask(priority="urgent")
    assert bench.calls == 0 and bench.store.all("LOOP_AI") == []


# --- Through a real seat -----------------------------------------------------------------------


def test_the_key_never_appears_in_a_record():
    import anthropic
    import httpx2

    from catalyst_lab.loop.claude_seat import ClaudeSeat

    key = "test-key-that-must-never-show"

    def reject(request):
        assert key in str(request.headers.raw)
        said = {"type": "error", "error": {"type": "authentication_error", "message": key}}
        return httpx2.Response(401, json=said)

    client = anthropic.Anthropic(api_key=key, max_retries=0, http_client=httpx2.Client(
        transport=httpx2.MockTransport(reject)))
    store = MemoryStore()
    desk = Desk(store, {"scanner": ClaudeSeat(CONFIG, client)},
                lambda: datetime(2026, 12, 28, 12, 5, tzinfo=UTC), every_version)
    with pytest.raises(SeatError, match="KEY_REFUSED"):
        desk.ask(DAY, request_for(), "memo")
    records = store.all("LOOP_AI")
    assert len(records) == 2 and key not in json.dumps(records, default=str)
