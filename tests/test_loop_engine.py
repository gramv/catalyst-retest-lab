"""The morning and the loop as a whole, with made-up prices and made-up answers."""

import json
import random
import re
import tempfile
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D
from functools import cache, partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from catalyst_lab import localdb
from catalyst_lab.authorization import RiskRepository
from catalyst_lab.loop import claude_seat, engine
from catalyst_lab.loop import store as records
from catalyst_lab.loop.days import NEW_YORK, hour_floor, loop_day, reference_time, run_time
from catalyst_lab.loop.desk import Blocked, Desk, every_version
from catalyst_lab.loop.engine import Loop, MorningFailed, steps
from catalyst_lab.loop.gates import JUDGES
from catalyst_lab.loop.judging import ask_judge, packet
from catalyst_lab.loop.lessons import Lesson, ask_review, to_record
from catalyst_lab.loop.memo import ask_memo, to_idea
from catalyst_lab.loop.model import DayBar, HourBar
from catalyst_lab.loop.page import page_data
from catalyst_lab.loop.practice import caught, write_pair
from catalyst_lab.loop.recheck import acceptance
from catalyst_lab.loop.rehearsal import draft, made_up
from catalyst_lab.loop.reviews import add_pause, open_asks, record_answer, version_approved
from catalyst_lab.loop.rules import COINS, PRACTICE_PAIRS, STEADY_COINS
from catalyst_lab.loop.scan import ask_forecast, ask_news
from catalyst_lab.loop.seats import PROMPTS, Page, ScriptedSeat, SeatError, SeatReply, version_id
from catalyst_lab.loop.store import LoopStore, MemoryStore
from catalyst_lab.loop.trader import book, from_record
from catalyst_lab.loop.unlocks import SLUGS, fetch_schedules, schedule_client
from catalyst_lab.managed_store import ManagedStore
from catalyst_lab.regime_gate import MacroCalendar
from tests.loop_kit import Clock, FakeMarket, _price, _walk, facts_sheet

DAY, HOUR, MINUTE = timedelta(days=1), timedelta(hours=1), timedelta(minutes=1)
MONDAY = date(2026, 12, 28)
TUESDAY, WEDNESDAY, THURSDAY = (MONDAY + n * DAY for n in (1, 2, 3))
SUNDAY = MONDAY + 6 * DAY
NO_RELEASES = MacroCalendar("TEST", date(2028, 1, 1), ())
CLEAN = {"new_on_coinbase": False, "binance_notice": False, "removal_notice": False}
SEATS = ("scanner", "judge_lead", "judge_second", "writer")
MINUTES = (5, 10, 15, 35)  # Of an hour of the morning in which these tests let the loop run.


def ny(day, hour, minute=5):
    """A New York time on a calendar day."""
    return datetime.combine(day, time(hour, minute), NEW_YORK).astimezone(UTC)


def releases(*days):
    """A calendar with an inflation release on each of these days."""
    return MacroCalendar("TEST", date(2028, 1, 1), tuple(
        ("CPI", ny(day, 8, 30), f"CPI number {n}") for n, day in enumerate(days)))


# --- A market and an AI that do as they are told ----------------------------------------------


DAYS_MADE, HOURS_MADE = {}, {}  # The untouched candles of ``Walk``, the same in every test.


class Walk(FakeMarket):
    """The same kind of prices, on fixed dates. Candles are remembered, and a day is worked out at
    once: these tests read many of them."""

    def __init__(self, clock, **changes):
        super().__init__(clock, **changes)
        self.first, self.hours_made = datetime(2025, 12, 1, tzinfo=UTC), 520 * 24

    def _bar(self, coin, at):
        if self.dropped or self.replaced or self.shifts:
            return super()._bar(coin, at)
        key = coin, at, self.drift.get(coin)
        if key not in HOURS_MADE:
            HOURS_MADE[key] = super()._bar(coin, at)
        return HOURS_MADE[key]

    def _day(self, coin, day, start):
        if self.dropped or self.replaced or self.shifts:
            return super()._day(coin, day, start)
        drift = self.drift.get(coin, 0.0)
        if (coin, day, drift) not in DAYS_MADE:
            index = int((start - self.first) / HOUR)
            levels = _walk(self.seed, coin, self.first, self.hours_made, drift,
                           0.004)[index:index + 25]
            close = _price(levels[-1])
            DAYS_MADE[coin, day, drift] = DayBar(
                day, _price(max(levels) * 1.001), _price(min(levels) * 0.999), close,
                D(20_000_000) / close)
        return DAYS_MADE[coin, day, drift]


@cache
def _calm_days(first, last, begins):
    """The days of ``Calm`` before the test begins. They are the same for every coin."""
    bars = []
    for n in range((last - first).days + 1):
        back = (begins - first).days - n
        price = D(100) - D("0.05") * back - D("0.2") * (back % 2)
        bars.append(DayBar(first + n * DAY, price, price, price, D(2_000_000)))
    return bars


class Calm(FakeMarket):
    """Every coin rose a little each day until the test begins, so every reading is 100%. From
    then on it costs 100 dollars, except where a test says otherwise. Each side costs 0.3%."""

    def __init__(self, clock):
        super().__init__(clock, volume=dict.fromkeys(COINS, 200_000_000))
        self.begins = hour_floor(clock.now()).replace(hour=0)
        self.levels = {}

    def level(self, coin, at, price):
        """From ``at`` on, every candle of ``coin`` is flat at ``price``."""
        self.levels.setdefault(coin, []).append((hour_floor(at), D(str(price))))
        self.days_made.clear()

    def delist(self, *coins):
        """From now on Coinbase knows nothing of these coins, not even their past."""
        self.coins = [coin for coin in self.coins if coin not in coins]
        self.days_made.clear()

    def _bar(self, coin, at):
        if (coin, at) in self.dropped or coin not in self.coins:
            return None
        if (coin, at) in self.replaced:
            return self.replaced[coin, at]
        price = D(100)
        for since, level in self.levels.get(coin, ()):
            if at >= since:
                price = level
        return HourBar(at, price, price, price, price)

    def daily(self, coin, last_day, count):
        """The days before the test are taken together: these tests read very many of them."""
        self._check()
        begins, first = self.begins.date(), last_day - (count - 1) * DAY
        if coin not in self.coins or first >= begins:
            return super().daily(coin, last_day, count)
        past = _calm_days(first, min(last_day, begins - DAY), begins)
        since = (last_day - begins).days + 1
        return past + (super().daily(coin, last_day, since) if since > 0 else [])


def says(answer, chance=0.6, **changes):
    """A judge's answer."""
    return {"errors": [], "missing_evidence": "Nothing that matters.", "questions": CLEAN,
            "reasons": "It is what it is.", "chance": chance, "answer": answer, "wait": None,
            **changes}


def waits(price, kind="at_or_below"):
    return says("wait", wait={"kind": kind, "value": str(price)})


class Script:
    """The AI of a test: nothing is broken, both judges say fund, and a memo holds the ideas that
    ``ideas`` has for its day, each as changes to a complete one. ``says`` replaces the answer to
    a call by its name: data, an exception, or a function of the request."""

    def __init__(self):
        self.ideas, self.says, self.asked = {}, {}, []

    def __call__(self, request):
        self.asked.append(request)
        said = self.says.get(request.call)
        said = said(request) if callable(said) else said
        if isinstance(said, Exception):
            raise said
        if said is not None:
            return said
        if request.seat in JUDGES and request.web:
            return says("fund")
        answer = made_up(request)
        if ":forecast:" in request.call:
            for idea in answer["open_ideas"]:
                idea |= {"broken": False, "condition": None, "fact": None, "url": None}
        if ":memo" in request.call:
            answer["ideas"] = self._ideas(request)
            answer["no_trade_reason"] = None if answer["ideas"] else "Nothing is mispriced."
        return answer

    def _ideas(self, request):
        facts = engine_data(request)["facts"]
        return [draft(facts, random.Random(1), [idea.get("coin", "SOL")], **{
            "kind": "strength", "entry_max": "101", "exit_price": "92", "target": "120",
            "hold_days": 12, **idea}) for idea in self.ideas.get(request.call[:10], [])]

    @property
    def calls(self):
        return [request.call for request in self.asked]


def engine_data(request):
    return json.loads(request.prompt.split("<data>\n")[1].split("\n</data>")[0])


class Scene:
    """The loop on a market and an AI that a test controls, with the clock in its hands."""

    def __init__(self, start=None, *, store=None, market=None, seats=SEATS, calendar=NO_RELEASES,
                 answers=None):
        self.clock = Clock(start or ny(MONDAY, 7, 0))  # Any earlier is still Sunday's loop day.
        self.market = market(self.clock) if market else Calm(self.clock)
        self.store, self.calendar = store or MemoryStore(), calendar
        self.script = answers or Script()
        self.unlocks, self.downloads = {}, []  # coin -> days of its large unlocks.
        self.restart(seats)

    def restart(self, seats=SEATS, **changes):
        """The process starts again: nothing but the records is left of the one before."""
        filled = {name: ScriptedSeat(self.script) for name in seats}
        self.versions = {name: version_id(seat.config, PROMPTS[name])
                         for name, seat in filled.items()} | changes.get("versions", {})
        desk = Desk(self.store, filled, self.clock.now,
                    changes.get("approved") or partial(version_approved, self.store))
        self.loop = Loop(self.store, self.market, desk, self.versions, self.schedules,
                         self.calendar, self.clock.now, D(100_000))

    def schedules(self, coins):
        """Stands in for the download, see ``no_downloads``."""
        self.downloads.append(tuple(coins))
        return {"source": "test", "coins": {coin: {"slug": coin, "error": None, "unlocks": [
            {"day": str(day), "share": 0.2} for day in self.unlocks.get(coin, ())]}
            for coin in coins}}

    # --- Time ---------------------------------------------------------------------------------
    @property
    def now(self):
        return self.clock.now()

    @property
    def today(self):
        return loop_day(self.now)

    def tick(self, at=None, by="timer"):
        """One minute of the running system: the hour, then the morning."""
        if at:
            self.clock.set(at)
        self.loop.hourly()
        return self.loop.morning(by)

    def until(self, at):
        """Let it run at five past every hour, and more often from 07:00 to 10:00."""
        while self.now + 5 * MINUTE - timedelta(minutes=self.now.minute % 5) <= at:
            self.clock.move(minutes=5 - self.now.minute % 5)
            if self.is_time():
                self.tick()
        self.clock.set(at)

    def is_time(self):
        return self.now.minute == 5 or (
            7 <= self.now.astimezone(NEW_YORK).hour < 10 and self.now.minute in MINUTES)

    # --- What was recorded --------------------------------------------------------------------
    def get(self, name, day=None):
        return self.store.get(f"loop:{day or self.today}:{name}")

    def idea(self, name, idea_id=f"{MONDAY}-SOL"):
        return self.store.get(f"loop:idea:{idea_id}:{name}")

    def states(self, day=None):
        return {step.name: step.state
                for step in steps(self.store, day or self.today, self.now, self.versions)}

    def reason(self, name, day=None):
        return next(step.reason for step in steps(
            self.store, day or self.today, self.now, self.versions) if step.name == name)

    def fills(self, part="ideas", side=None):
        return [fill for fill in map(from_record, self.store.all("LOOP_FILL"))
                if fill.part == part and side in (None, fill.side)]

    def problems(self):
        return [text for check in self.store.all("LOOP_HOUR") for text in check["problems"]]

    # --- What a test needs to have happened ---------------------------------------------------
    def tested(self):
        """Both judges have passed their mistake test."""
        for seat in JUDGES:
            for n in range(1, PRACTICE_PAIRS + 1):
                for memo in "ab":
                    self.store.put("LOOP_PRACTICE_ANSWER", f"loop:practice:{n}:{memo}:{seat}:"
                                   f"{self.versions[seat]}", {
                        "n": n, "memo": memo, "seat": seat, "version": self.versions[seat],
                        "answer": "reject", "errors": [], "caught": True if memo == "a" else None,
                        "false_alarm": False if memo == "b" else None}, self.now)
        return self

    def lesson(self, day, feature="ret28", part="top", says="lag", n=1, ends=None):
        lesson = Lesson(f"L-{day}-{n}", feature, part, says, "Strong coins tire.", day,
                        ends or day + 28 * DAY)
        assert self.store.put("LOOP_LESSON", f"loop:lesson:{lesson.lesson_id}",
                              {**to_record(lesson), "renews": None}, self.now)
        return lesson


@pytest.fixture(autouse=True)
def no_downloads(monkeypatch):
    """The unlock schedules come from the scene, which takes the place of the web client."""
    monkeypatch.setattr(engine, "fetch_schedules", lambda client, coins: client(coins))


@pytest.fixture(autouse=True)
def records_opened_once(monkeypatch):
    """These tests read the same records many thousand times, so a text is taken apart only once.
    That is safe as long as nobody changes a record after reading it, which is checked here."""
    opened = {}

    def loads(text):
        if text not in opened:
            opened[text] = json.loads(text)
        return opened[text]

    monkeypatch.setattr(records, "json", SimpleNamespace(loads=loads, dumps=json.dumps))
    yield
    assert all(json.loads(text) == record for text, record in opened.items())


@pytest.fixture
def scene():
    return Scene()


# --- An ordinary day --------------------------------------------------------------------------


@contextmanager
def ledger():
    with tempfile.TemporaryDirectory(prefix="catalyst-loop-", dir="/tmp") as directory:
        localdb.start(Path(directory))
        try:
            yield LoopStore(ManagedStore(RiskRepository(
                localdb.connection_url(Path(directory), "catalyst_risk"))))
        finally:
            localdb.stop(Path(directory))


@pytest.mark.parametrize("kept_in", ["memory", "ledger"])
def test_a_full_quiet_day(kept_in):
    if kept_in == "memory":
        quiet_days(MemoryStore())
    else:
        with ledger() as store:
            quiet_days(store)


def quiet_days(store):
    scene = Scene(ny(WEDNESDAY, 7, 0), store=store, seats=["scanner"])
    assert scene.tick() == [] and set(scene.states().values()) == {"later", "not needed"}
    assert scene.tick(ny(WEDNESDAY, 7, 4)) == []
    assert scene.tick(ny(WEDNESDAY, 7)) == ["facts", "value", "news", "forecast:plain-1"]
    assert scene.states()["steady"] == "later"
    assert scene.tick(ny(WEDNESDAY, 8, 4)) == []
    assert scene.tick(ny(WEDNESDAY, 8)) == ["steady"]
    assert scene.tick(ny(WEDNESDAY, 9, 4)) == []
    assert scene.tick(ny(WEDNESDAY, 9)) == ["prices", "grades", "reviews", "recheck", "done"]
    assert scene.states() == {
        **dict.fromkeys(("facts", "value", "news", "forecast:plain-1", "steady", "prices",
                         "grades", "reviews", "recheck", "done"), "done"),
        **dict.fromkeys(("memo", "judges", "decision", "lessons", "weekly", "practice"),
                        "not needed")}
    done = scene.get("done")
    assert {name: done[name] for name in ("day", "started_by", "missed", "complete")} == {
        "day": str(WEDNESDAY), "started_by": "timer", "missed": [], "complete": True}
    (forecast,) = store.all("LOOP_FORECAST")
    assert set(forecast["forecasts"]) == set(COINS) and forecast["lessons_shown"] == []
    assert forecast["arm"] == "plain-1" and forecast["version"] == scene.versions["scanner"]
    assert [fill.coin for fill in scene.fills("steady")] == list(STEADY_COINS)
    assert scene.fills() == [] and scene.get("recheck")["differences"] == []
    assert D(scene.get("value")["value"]) == 100_000
    assert scene.get("prices")["prices"] == dict.fromkeys(COINS, "100")
    assert scene.script.calls == [f"{WEDNESDAY}:news", f"{WEDNESDAY}:forecast:plain-1"]
    assert scene.tick(ny(WEDNESDAY, 10)) == []

    # With a lesson there are two scanners from the next morning on, and only one of them sees it.
    lesson = scene.lesson(THURSDAY)
    scene.until(ny(THURSDAY, 9))
    plain, informed = (scene.get(f"forecast:{arm}-1") for arm in ("plain", "lessons"))
    assert plain["lessons_shown"] == [] and informed["lessons_shown"] == [lesson.lesson_id]
    prompts = {request.call: request.prompt for request in scene.script.asked}
    assert lesson.lesson_id not in prompts[f"{THURSDAY}:forecast:plain-1"]
    assert lesson.lesson_id in prompts[f"{THURSDAY}:forecast:lessons-1"]
    assert scene.states()["practice"] == "not set up" and scene.get("done")["complete"]
    grade = scene.get("grade:1:plain-1", WEDNESDAY)  # Yesterday's forecast over one day.
    assert (grade["day"], grade["horizon"], grade["arm"], grade["graded"]) == (
        str(WEDNESDAY), 1, "plain-1", 33)


def test_the_first_start_is_recorded_once_and_its_cash_counts(scene):
    start = scene.store.get("loop:start")
    assert (start["start_cash"], start["rehearsal"]) == ("100000", False)
    desk = Desk(scene.store, {}, scene.clock.now)
    Loop(scene.store, scene.market, desk, {}, None, NO_RELEASES, scene.clock.now, D(5))
    assert scene.store.all("LOOP_START") == [start] and book(scene.store).cash == 100_000
    with pytest.raises(ValueError, match="rehearsal"):
        Loop(scene.store, scene.market, desk, {}, None, NO_RELEASES, scene.clock.now, D(5),
             rehearsal=True)


# --- The hour ---------------------------------------------------------------------------------


def test_the_hour_runs_once_from_five_past_and_again_after_coinbase_was_down(scene):
    def at(hour, minute):
        scene.clock.set(ny(MONDAY, hour, minute))
        return scene.loop.hourly()

    assert [at(7, 4), at(7, 5), at(7, 6), at(8, 4)] == [False, True, False, False]
    scene.until(ny(MONDAY, 8))  # The steady part has bought, so the next hour needs prices.
    scene.market.down = True
    assert at(9, 5) is False and len(scene.store.all("LOOP_HOUR")) == 2
    scene.market.down = False
    assert at(9, 59) is True


def test_the_hour_and_the_steady_trade_never_run_at_the_same_time(scene, monkeypatch):
    scene.until(ny(MONDAY, 7, 59))
    scene.clock.set(ny(MONDAY, 8))
    inside, met = threading.Event(), []
    trade, hour = engine.trade_steady, engine.run_hour

    def slow_trade(*args):
        inside.set()
        met.append(second.is_alive() and not second.join(0.2) and len(met))
        return trade(*args)

    def counted_hour(*args):
        met.append("hour")
        return hour(*args)

    monkeypatch.setattr(engine, "trade_steady", slow_trade)
    monkeypatch.setattr(engine, "run_hour", counted_hour)
    second = threading.Thread(target=lambda: inside.wait(5) and scene.loop.hourly())
    second.start()
    scene.loop.morning("timer")
    second.join(5)
    assert met == [0, "hour"]  # The hour began only after the trade was over.
    assert len(scene.fills("steady")) == 2


def test_a_fall_up_to_seven_counts_for_the_day_before_whichever_thread_is_first(scene):
    """The two threads wake at the same minute, and either one can reach the account first."""
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(TUESDAY, 6))
    assert [fill.side for fill in scene.fills()] == ["buy"]
    for coin in STEADY_COINS:
        scene.market.level(coin, ny(TUESDAY, 7, 0), 80)  # The account loses about 4%.
    scene.clock.set(ny(TUESDAY, 7))
    scene.loop.morning("timer")
    assert scene.loop.hourly() is False  # The morning did it, before it valued the account.
    assert scene.get("limit:3", MONDAY) and scene.fills(side="sell")[0].at == ny(TUESDAY, 7, 0)
    assert D(scene.get("value")["ideas"]) == 0 and scene.get("limit:2") is None


def test_a_clock_set_back_during_the_sheet_does_not_lose_the_day(scene, monkeypatch):
    """It ran ten minutes fast and was put right at 07:05, which was 06:55."""
    build = engine.build_facts

    def put_right(*args):
        scene.clock.move(minutes=-10)
        return build(*args)

    monkeypatch.setattr(engine, "build_facts", put_right)
    assert scene.tick(ny(TUESDAY, 7, 5)) == [f"{MONDAY}:done"]
    assert scene.now == ny(TUESDAY, 6, 55) and scene.get("missed:facts", TUESDAY) is None
    monkeypatch.setattr(engine, "build_facts", build)
    assert scene.tick(ny(TUESDAY, 7, 5))[:2] == ["facts", "value"]


def test_started_before_seven_the_loop_waits_for_its_first_day():
    """Sunday's loop day is still running then, and it is none of the loop's days."""
    scene = Scene(ny(MONDAY, 5, 30))
    scene.until(ny(MONDAY, 6, 59))
    assert scene.today == MONDAY - DAY and scene.states() == {}
    assert scene.tick(ny(MONDAY, 7, 0)) == [] and scene.states()["facts"] == "later"
    assert {kind for kind, _ in contents(scene.store).values()} == {"LOOP_START", "LOOP_HOUR"}
    scene.until(ny(MONDAY, 9))
    (done,) = scene.store.all("LOOP_DONE")
    assert (done["day"], done["missed"], done["complete"]) == (str(MONDAY), [], True)
    assert scene.get("memo")["reasons"] == ["It is Monday, the day of the weekly memo."]


def test_a_person_who_starts_a_pass_before_the_first_day_touches_no_day():
    scene = Scene(ny(MONDAY, 6, 30))
    assert scene.tick(by="person") == [] and scene.store.all("LOOP_TOUCHED") == []


def test_a_clock_set_back_to_before_the_first_day_starts_no_day():
    scene = Scene(ny(MONDAY, 7, 2))
    assert scene.tick(ny(MONDAY, 6, 58)) == []
    assert not [key for key in contents(scene.store) if str(MONDAY - DAY) in key]
    assert scene.tick(ny(MONDAY, 7, 5))[:2] == ["facts", "value"]


def test_a_clock_set_back_checks_no_hour_before_the_last_one(scene):
    """The system was down at 11:00. That hour cannot be checked after the one at 12:00."""
    scene.until(ny(MONDAY, 10, 10))
    scene.clock.set(ny(MONDAY, 12, 5))
    assert scene.loop.hourly() is True
    before = contents(scene.store)
    scene.clock.set(ny(MONDAY, 11, 5))
    assert scene.loop.hourly() is False and contents(scene.store) == before
    scene.clock.set(ny(MONDAY, 13, 5))
    assert scene.loop.hourly() is True


# --- Stopped at any point ---------------------------------------------------------------------


class Crash(BaseException):
    """The process is gone. No handler for ordinary errors sees it."""


class Fragile(MemoryStore):
    """Crashes at the k-th transaction that writes something: just before all of it is kept, or
    just after. It also refuses a transaction inside another one, which would never end in the
    real ledger."""

    def __init__(self, rows, at=0, kept=True):
        super().__init__()
        self._rows.update(rows)
        self.at, self.kept, self.writes, self.busy = at, kept, 0, False

    @contextmanager
    def transaction(self):
        assert not self.busy, "a transaction inside a transaction"
        self.busy, before = True, len(self._rows)
        try:
            with super().transaction() as tx:
                yield tx
                wrote = len(self._rows) > before
                self.writes += wrote
                if wrote and self.writes == self.at and not self.kept:
                    raise Crash
        finally:
            self.busy = False
        if wrote and self.writes == self.at:
            raise Crash


def contents(store):
    """Every record without its times. How often a call was tried is left out as well."""
    return {key: (kind, json.loads(text)["data"]) for key, (kind, text, _) in store._rows.items()
            if kind not in ("LOOP_AI", "LOOP_AI_TEXT")}


def a_monday_with_ideas():
    scene = Scene().tested()
    scene.script.ideas[str(MONDAY)] = [{}, {"coin": "ADA", "entry_max": "98"}]
    scene.script.says[f"{MONDAY}-ADA:judge_second"] = waits(97)
    del scene.store._rows["loop:start"]
    return scene, ny(MONDAY, 7), 7, f"loop:fill:{MONDAY}-SOL:buy"


def a_tuesday_after_an_outage():
    """Monday has to be closed, its memo is carried over, and it is a day for practice memos."""
    scene = Scene(ny(MONDAY - 2 * DAY, 7, 0))
    scene.until(ny(MONDAY, 7, 40))
    return scene, ny(TUESDAY, 7), 10, f"loop:{MONDAY}:missed:memo"


def a_sunday_with_a_review():
    scene, good, _ = lessons_that_end()
    return scene, ny(SUNDAY, 7), 4, f"loop:lesson:{good.lesson_id}:end"


def live(like, store, start):
    """Three hours of the running system on this ledger, with the prices and the answers of
    another scene. Returns the calls that were paid, and how often the process had to start."""
    scene = Scene(start, market=lambda clock: like.market, seats=like.versions)
    scene.market.clock, scene.store = scene.clock, store
    scene.script.ideas, scene.script.says = like.script.ideas, like.script.says
    starts, running = 0, False
    for minute in (60 * hour + minute for hour in range(3) for minute in MINUTES):
        while True:
            try:
                if not running:
                    starts += 1
                    scene.restart(scene.versions)
                    running = True
                scene.tick(start + minute * MINUTE)
                break
            except Crash:
                running = False
    return Counter(scene.script.calls), starts


@pytest.mark.parametrize("prepare", [a_monday_with_ideas, a_tuesday_after_an_outage,
                                     a_sunday_with_a_review])
def test_stopping_at_every_point_loses_and_repeats_nothing(monkeypatch, prepare):
    like, start, paid_calls, last = prepare()
    before, sheets, build = dict(like.store._rows), {}, engine.build_facts

    def remembered(day, now, *args):
        """The same sheet for the same moment. It takes most of the time here."""
        if (day, now) not in sheets:
            sheets[day, now] = build(day, now, *args)
        return sheets[day, now]

    monkeypatch.setattr(engine, "build_facts", remembered)
    whole = Fragile(before)
    calls, starts = live(like, whole, start)
    right = contents(whole)
    assert starts == 1 and len(calls) == paid_calls and set(calls.values()) == {1}, calls
    assert last in right and whole.get(f"loop:{loop_day(start)}:done")["missed"] == []
    assert whole.writes > 20
    differences = whole.get(f"loop:{loop_day(start)}:recheck")["differences"]
    monkeypatch.setattr(engine, "recheck", lambda *args: differences)  # It takes long as well.
    for at in range(1, whole.writes + 1):
        for kept in (True, False):
            store = Fragile(before, at, kept)
            paid, starts = live(like, store, start)
            assert starts == 2 and contents(store) == right, (at, kept)
            # Only an answer that never reached the ledger is paid for again.
            twice = [call for call, times in paid.items() if times > 1]
            assert paid.keys() == calls.keys() and len(twice) <= (not kept), (at, kept, twice)


# --- Late, and too late -----------------------------------------------------------------------


def after(scene, at, answer=None):
    """An answer that takes until ``at``."""
    def slow(request):
        scene.clock.set(at)
        return answer or made_up(request)
    return slow


def test_a_forecast_finished_at_0801_is_missed_and_never_filled_in(scene):
    call = f"{MONDAY}:forecast:plain-1"
    scene.script.says[call] = after(scene, ny(MONDAY, 8, 1))
    scene.tick(ny(MONDAY, 7))
    assert scene.get("forecast:plain-1") is None
    assert scene.get("missed:forecast:plain-1")["reason"] == "It was not finished before 08:00."
    scene.until(ny(TUESDAY, 9))
    assert scene.store.all("LOOP_FORECAST")[0]["_key"] == f"loop:{TUESDAY}:forecast:plain-1"
    done = scene.get("done", MONDAY)
    assert done["missed"] == ["forecast:plain-1"] and not done["complete"]
    assert scene.script.calls.count(call) == 1


def test_a_forecast_finished_at_0759_counts(scene):
    scene.script.says[f"{MONDAY}:forecast:plain-1"] = after(scene, ny(MONDAY, 7, 59))
    scene.tick(ny(MONDAY, 7))
    assert scene.get("forecast:plain-1")["_at"] == ny(MONDAY, 7, 59)


def test_exactly_0800_is_too_late_to_finish_a_forecast_and_to_begin_one(scene):
    call = f"{MONDAY}:forecast:plain-1"
    scene.script.says[call] = SeatError("OVERLOADED", True)
    scene.tick(ny(MONDAY, 7))
    scene.clock.set(ny(MONDAY, 7, 59))
    assert scene.states()["forecast:plain-1"] == "due"
    scene.clock.set(ny(MONDAY, 8, 0))
    assert scene.states()["forecast:plain-1"] == "missed"
    scene.script.says[call] = after(scene, ny(MONDAY, 8, 0))
    scene.tick(ny(MONDAY, 7, 59))
    assert scene.get("forecast:plain-1") is None


def test_a_late_start_at_noon_trades_steady_and_marks_forecasts_missed():
    scene = Scene(ny(MONDAY, 12, 2))
    scene.script.ideas[str(MONDAY)] = [{}]
    # The prices of this hour are not out yet, but those of 08:00 are.
    assert scene.tick() == ["prices", "grades", "recheck"]
    assert scene.states()["facts"] == scene.states()["news"] == "later"
    assert scene.tick(ny(MONDAY, 12, 5)) == [  # The news comes late too (design section 12).
        "facts", "value", "steady", "news", "memo", "judges", "decision", "reviews", "done"]
    assert [fill.at for fill in scene.fills("steady")] == [ny(MONDAY, 12, 0)] * 2
    assert scene.get("done")["missed"] == ["forecast:plain-1"]
    assert "before 08:00" in scene.get("missed:forecast:plain-1")["reason"]
    assert scene.store.all("LOOP_FORECAST") == [] and scene.get("prices")["prices"]["SOL"] == "100"


def test_facts_that_come_after_eight_are_too_late_for_a_forecast(scene):
    scene.market.down = True
    scene.until(ny(MONDAY, 8, 30))
    assert scene.states()["facts"] == "due" and scene.get("facts") is None
    assert scene.reason("forecast:plain-1") == "There was no morning sheet before 08:00."
    assert scene.reason("news") == "It waits for the morning sheet."
    scene.market.down = False
    scene.tick(ny(MONDAY, 8, 35))
    assert scene.get("facts") and scene.get("steady") and scene.get("memo")
    assert scene.script.calls == [f"{MONDAY}:news", f"{MONDAY}:memo"]


def test_an_answer_that_comes_after_the_next_seven_is_not_used(scene):
    scene.script.says[f"{MONDAY}:memo"] = after(scene, ny(TUESDAY, 7, 1))
    scene.until(ny(MONDAY, 7, 55))
    scene.tick(ny(MONDAY, 8))
    assert scene.get("memo", MONDAY) is None
    assert scene.get("missed:memo", MONDAY)["reason"] == \
        "It was not finished before the next morning."
    scene.tick(ny(TUESDAY, 7))
    assert "memo" in scene.get("done", MONDAY)["missed"]
    assert scene.get("done", MONDAY)["missed"][-2:] == ["reviews", "recheck"]


# --- Days without the system ------------------------------------------------------------------


def test_days_without_the_system_are_closed_with_their_prices_and_grades(scene):
    scene.until(ny(MONDAY, 7, 40))  # The forecast is in, and then the power goes for three days.
    scene.market.level("SOL", ny(TUESDAY, 8, 0), 110)
    finished = scene.tick(ny(THURSDAY, 7))
    assert finished[:4] == [f"{MONDAY}:done", f"{TUESDAY}:done", f"{WEDNESDAY}:done", "facts"]
    assert scene.get("done", MONDAY)["missed"] == ["steady", "memo", "reviews", "recheck"]
    assert scene.get("done", TUESDAY)["missed"] == [
        "facts", "value", "news", "forecast:plain-1", "steady", "memo", "reviews", "recheck"]
    # Tuesday's memo was due because Monday's was missed.
    assert scene.get("prices", TUESDAY)["prices"]["SOL"] == "110"
    assert scene.get("grade:1:plain-1", MONDAY)["coins"]["SOL"]["move"] == pytest.approx(0.1)
    assert scene.get("missed:steady", TUESDAY)["reason"] == \
        "The system did not get to it that day."
    assert scene.states(TUESDAY)["steady"] == "missed" and scene.states(TUESDAY)["done"] == "done"
    assert scene.states(TUESDAY)["prices"] == "done"
    assert scene.states(TUESDAY)["weekly"] == "not needed"
    assert steps(scene.store, MONDAY - 2 * DAY, scene.now, scene.versions) == []


def test_closing_a_day_waits_for_coinbase_so_that_no_price_is_ever_missed(scene):
    scene.until(ny(MONDAY, 8, 5))
    scene.market.down = True
    scene.until(ny(TUESDAY, 7, 30))
    assert scene.get("done", MONDAY) is None and scene.states(MONDAY)["steady"] == "done"
    scene.market.down = False
    scene.tick(ny(TUESDAY, 7, 35))
    assert scene.get("prices", MONDAY) and scene.get("done", MONDAY)["missed"] == [
        "reviews", "recheck"]
    assert scene.get("missed:prices", MONDAY) is None


def test_the_loop_goes_on_without_a_coin_that_coinbase_no_longer_lists(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}, {"coin": "ADA", "entry_max": "98"}]
    scene.until(ny(MONDAY, 10, 30))
    scene.market.delist("ADA", "YFI")
    scene.until(ny(WEDNESDAY, 10))
    assert [done["missed"] for done in scene.store.all("LOOP_DONE")] == [[], [], []]
    assert scene.get("facts")["coins"]["YFI"]["price"] is None
    assert set(scene.get("forecast:plain-1")["forecasts"]) == set(COINS)
    prices = scene.get("prices")["prices"]
    assert {coin for coin, price in prices.items() if price is None} == {"ADA", "YFI"}
    grade = scene.get("grade:1:plain-1", TUESDAY)
    assert grade["graded"] == 31 and grade["coins"]["YFI"] == {"move": None, "right": None}
    assert scene.get("value")["value"] and [fill.coin for fill in scene.fills()] == ["SOL"]
    (told,) = scene.problems()
    assert told.startswith("ADA was approved and was not bought.")
    assert told.endswith("There is no price for this hour.")


def test_the_result_of_an_idea_is_unknown_once_its_coin_has_lost_its_past(scene):
    """One idea is held and the other still waits for its price when Coinbase drops both coins."""
    scene.tested().script.ideas[str(MONDAY)] = [{}, {"coin": "ADA", "entry_max": "98"}]
    scene.until(ny(MONDAY, 10, 30))
    scene.market.delist("SOL", "ADA")
    scene.until(ny(TUESDAY, 9, 30))
    assert scene.store.all("LOOP_FOLLOWED") == []  # It could be a fault that passes.
    scene.until(ny(WEDNESDAY, 10))
    got = {record["coin"]: record for record in scene.store.all("LOOP_FOLLOWED")}
    assert {coin: (record["status"], record["bought_at"], record["result"])
            for coin, record in got.items()} == dict.fromkeys(("SOL", "ADA"),
                                                              ("UNKNOWN", None, None))
    assert scene.get("recheck")["differences"] == [] and scene.get("done", TUESDAY)["complete"]
    assert scene.fills(side="sell") == []
    assert "There was no price for SOL in the last 24 hours, so the account cannot be valued." in \
        scene.store.last("LOOP_HOUR")["problems"]


def test_a_coin_that_disappears_for_good_is_lost_after_a_week_and_buying_goes_on(scene):
    """The account has no value while one of its coins has no price, so nothing is bought. After a
    week the coin counts as lost. In that hour the idea that waited gets its money."""
    after, waits = MONDAY + 7 * DAY, "Today's loss cannot be worked out, so nothing is bought."
    scene.tested().script.ideas = {
        str(MONDAY): [{"exit_price": "80", "hold_days": 28}], str(after): [{"coin": "LTC"}]}
    scene.until(ny(MONDAY, 12, 30))
    scene.market.delist("SOL")
    scene.until(ny(after, 11, 30))
    assert [fill.side for fill in scene.fills()] == ["buy"]
    assert not any(scene.get("value", MONDAY + day * DAY)["value"] for day in range(1, 8))
    assert scene.store.last("LOOP_HOUR")["waiting"] == {f"{after}-LTC": waits}
    assert "cannot be valued" in scene.get("steady", after)["skipped"]

    scene.until(ny(after, 12))
    bought, lost, new = scene.fills()
    assert (lost.idea_id, lost.qty, lost.price, lost.cost) == (bought.idea_id, bought.qty, 0, 0)
    assert lost.reason == \
        "Coinbase has had no price for SOL for 7 days, so the account counts it as lost."
    assert (new.coin, new.side, new.at) == ("LTC", "buy", lost.at)
    money = page_data(scene.store, scene.now, scene.versions)["money"]
    assert money["at"] == lost.at and [idea["coin"] for idea in money["open_ideas"]] == ["LTC"]
    assert abs(money["value"] - D(scene.store.last("LOOP_HOUR")["value"])) < D("0.01")

    scene.until(ny(after + 2 * DAY, 10))
    assert scene.get("value")["value"] and scene.get("steady")["skipped"] is None
    assert scene.store.all("LOOP_LIMIT") == [] == scene.store.all("LOOP_PAUSE")
    for day in range(10):
        assert scene.get("recheck", MONDAY + day * DAY)["differences"] == [], day
        assert scene.get("done", MONDAY + day * DAY)["complete"], day


def test_a_day_is_touched_when_a_person_started_a_pass_on_it(scene):
    scene.until(ny(MONDAY, 7, 30))
    scene.tick(ny(MONDAY, 7, 31), by="person")
    assert scene.get("touched")["by"] == "person"
    scene.until(ny(TUESDAY, 9, 30))
    assert scene.get("done", MONDAY)["started_by"] == "person"
    scene.tick(ny(TUESDAY, 9, 31), by="person")  # Nothing was left to do.
    assert scene.get("touched") is None and scene.get("done")["started_by"] == "timer"
    with pytest.raises(ValueError):
        scene.loop.morning("somebody")


def test_a_person_who_finishes_an_earlier_day_touched_that_day_too(scene):
    scene.until(ny(MONDAY, 8, 30))
    scene.tick(ny(TUESDAY, 7, 5), by="person")
    assert scene.get("touched", MONDAY)["by"] == "person"
    assert scene.get("done", MONDAY)["started_by"] == "person"


# --- Without an AI ----------------------------------------------------------------------------


def test_no_ai_key_still_runs_steady_exits_and_limits(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(MONDAY, 10))
    assert [fill.coin for fill in scene.fills()] == ["SOL"]
    scene.restart(seats=())
    scene.market.set_hour("SOL", ny(TUESDAY, 9, 0), 100, 100, 91, 95)
    for coin in STEADY_COINS:
        scene.market.level(coin, ny(TUESDAY, 11, 0), 89)
    paid = len(scene.script.asked)
    scene.until(ny(TUESDAY, 11))
    assert [fill.price for fill in scene.fills(side="sell")] == [D(92)]
    assert scene.get("limit:2") and scene.get("steady")["skipped"] is None
    assert len(scene.script.asked) == paid
    states = scene.states()
    assert states["news"] == states["forecast:plain-1"] == "missed"
    assert states["practice"] == "not set up" and states["memo"] == "not needed"
    assert scene.reason("news") == "The scanner is not set up."
    assert scene.get("done")["missed"] == ["news", "forecast:plain-1"]


def test_without_any_ai_from_the_start_every_other_step_runs():
    scene = Scene(seats=())
    scene.until(ny(MONDAY, 10))
    assert scene.get("done")["missed"] == ["news", "forecast", "memo"]
    assert scene.states()["judges"] == scene.states()["decision"] == "not needed"
    assert len(scene.fills("steady")) == 2 and scene.store.all("LOOP_AI") == []


# --- Ideas ------------------------------------------------------------------------------------


def test_an_approved_idea_is_bought_at_the_next_hour_and_expires_at_the_next_morning(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}, {"coin": "ADA", "entry_max": "98"}]
    scene.market.level("ADA", ny(TUESDAY, 7, 0), 97)  # Cheap enough, but a day too late.
    scene.until(ny(MONDAY, 8, 30))
    decision = scene.idea("decision")
    assert decision == {**decision, "idea_id": f"{MONDAY}-SOL", "coin": "SOL", "kind": "strength",
                        "result": "fund", "answers": dict.fromkeys(JUDGES, "fund"),
                        "steady_coin": False}
    assert all(gate["ok"] for gate in decision["gates"]) and len(decision["gates"]) == 12
    assert decision["expected_gain"] == pytest.approx(0.6 * 0.20 - 0.4 * 0.08)
    assert {g["name"] for g in scene.idea("decision", f"{MONDAY}-ADA")["gates"]
            if not g["ok"]} == {"price"}
    assert scene.fills() == []
    scene.until(ny(WEDNESDAY, 6, 30))
    (bought,) = scene.fills()
    assert (bought.coin, bought.at, bought.idea_id) == ("SOL", ny(MONDAY, 9, 0), f"{MONDAY}-SOL")
    assert scene.idea("followed", f"{MONDAY}-ADA")["status"] == "NEVER_BOUGHT"


def test_a_rejected_idea_is_followed_to_its_result(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.script.says[f"{MONDAY}-SOL:judge_second"] = says("reject", 0.2)
    scene.market.level("SOL", ny(TUESDAY, 12, 0), 125)
    scene.until(ny(TUESDAY, 14))
    assert scene.idea("decision")["result"] == "reject" and scene.fills() == []
    # The lower of the two chances counts.
    assert scene.idea("decision")["expected_gain"] == pytest.approx(0.2 * 0.20 - 0.8 * 0.08)
    followed = scene.idea("followed")
    assert followed["status"] == "TARGET_HIT" and followed["result"] == pytest.approx(
        (120 * 0.997 - 100 * 1.003) / 8)


def test_a_yes_to_a_fixed_question_counts_as_a_reject(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.script.says[f"{MONDAY}-SOL:judge_lead"] = says(
        "fund", questions={**CLEAN, "removal_notice": True})
    scene.until(ny(MONDAY, 9))
    assert scene.idea("decision")["answers"] == {"judge_lead": "reject", "judge_second": "fund"}
    assert scene.idea("decision")["result"] == "reject" and scene.fills() == []


def test_the_best_idea_goes_first_when_places_are_short():
    scene = Scene(calendar=releases(TUESDAY)).tested()
    scene.script.ideas[str(MONDAY)] = [{"coin": "LTC"}]
    scene.script.ideas[str(WEDNESDAY)] = [
        {"coin": "ADA", "target": "112"}, {"coin": "SOL", "target": "130"},
        {"coin": "UNI", "target": "125"}]
    scene.until(ny(WEDNESDAY, 9))
    assert scene.get("memo")["reasons"] == [
        "An inflation release or a Federal Reserve decision came out yesterday."]
    assert [fill.coin for fill in scene.fills()] == ["LTC", "SOL", "UNI"]
    assert scene.store.last("LOOP_HOUR")["waiting"] == {
        f"{WEDNESDAY}-ADA": "3 ideas are already open."}
    shown = page_data(scene.store, scene.now, scene.versions)["ideas"]
    assert [idea["approval"] for idea in shown[:3]] == [
        {"until": ny(WEDNESDAY + DAY, 7, 0), "why": "3 ideas are already open."}, None, None]
    news, memo = (request for request in scene.script.asked
                  if request.call in (f"{WEDNESDAY}:news", f"{WEDNESDAY}:memo"))
    assert engine_data(news)["open_ideas"][0]["coin"] == "LTC"
    assert engine_data(memo)["open_coins"] == ["LTC"]
    assert engine_data(memo)["your_forecast"]["market_view"]


def test_a_decision_names_everything_that_stands_in_the_way():
    def closed(scene, idea_id):
        return {gate["name"] for gate in scene.idea("decision", idea_id)["gates"]
                if not gate["ok"]}

    scene = Scene()
    scene.script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(MONDAY, 8, 30))
    assert closed(scene, f"{MONDAY}-SOL") == {"judges_tested"}
    scene = Scene(calendar=releases(TUESDAY)).tested()
    scene.script.ideas[str(MONDAY)] = [{"coin": "LTC"}, {"coin": "ADA"}, {"coin": "UNI"}]
    scene.script.ideas[str(WEDNESDAY)] = [{}]
    scene.until(ny(WEDNESDAY, 7, 30))
    add_pause(scene.store, "type:strength", "Its ideas lost.", scene.now)
    scene.until(ny(WEDNESDAY, 8, 30))
    assert closed(scene, f"{WEDNESDAY}-SOL") == {"room", "not_paused"}


def test_the_memo_comes_after_the_steady_part(scene):
    """The memo can take minutes, and the steady part must not wait for it."""
    scene.until(ny(MONDAY, 7, 40))
    assert scene.tick(ny(MONDAY, 8, 4)) == []
    assert scene.reason("memo") == "It starts at 08:05."
    assert scene.tick(ny(MONDAY, 8, 5)) == ["steady", "memo"]


def test_a_late_memo_also_waits_for_the_steady_part_but_not_for_coinbase(scene):
    scene.until(ny(MONDAY, 7, 40))
    assert scene.tick(ny(MONDAY, 9, 2)) == []
    assert scene.states()["steady"] == scene.states()["memo"] == "later"
    assert scene.reason("memo") == "It waits for the steady part."
    scene.market.down = True  # The steady part has its turn, and tries again later.
    assert scene.tick(ny(MONDAY, 9, 5)) == ["memo"]
    scene.market.down = False
    assert scene.tick(ny(MONDAY, 9, 6))[0] == "steady"


def test_the_official_scanner_writes_the_memo(scene):
    lesson = scene.lesson(MONDAY)
    scene.until(ny(MONDAY, 8, 10))
    assert scene.get("memo")["arm"] == "plain-1"
    assert scene.get("forecast:lessons-1")["lessons_shown"] == [lesson.lesson_id]
    request = next(r for r in scene.script.asked if r.call == f"{MONDAY}:memo")
    assert "predicted to lag" not in request.prompt


def test_an_idea_with_problems_is_decided_and_nothing_else():
    scene = Scene().tested()
    scene.script.ideas[str(MONDAY)] = [{"target": "90"}, {"coin": "BTC"}]
    scene.until(ny(MONDAY, 9))
    decision = scene.idea("decision")
    assert (decision["result"], decision["gates"], decision["coin"]) == ("not_judged", [], "SOL")
    assert decision["answers"] == dict.fromkeys(JUDGES) and decision["expected_gain"] is None
    assert scene.idea("packet") is None and f"{MONDAY}-SOL:judge_lead" not in scene.script.calls
    steady = scene.idea("decision", f"{MONDAY}-BTC")  # Followed, never bought.
    assert steady["result"] == "fund" and steady["steady_coin"] and scene.fills() == []


def test_one_judge_never_reads_the_other(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.script.says[f"{MONDAY}-SOL:judge_lead"] = says("fund", reasons="A secret of mine.")
    scene.until(ny(MONDAY, 9))
    lead, second = (request for request in scene.script.asked if request.seat in JUDGES)
    assert lead.web and second.web and "secret" not in second.prompt
    packet = scene.idea("packet")["packet"]
    assert engine_data(lead) == engine_data(second) == packet
    said = scene.idea("judge:judge_lead")
    assert (said["seat"], said["version"], said["answer"], said["reasons"]) == (
        "judge_lead", scene.versions["judge_lead"], "fund", "A secret of mine.")


def test_an_idea_is_not_judged_when_a_judge_is_missing_or_gives_up():
    scene = Scene(seats=("scanner", "judge_lead"))
    scene.script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(MONDAY, 9))
    assert scene.idea("decision")["answers"] == {"judge_lead": "fund", "judge_second": None}
    assert scene.idea("decision")["result"] == "not_judged"
    assert scene.states()["judges"] == "done" and scene.get("done")["complete"]

    scene = Scene()
    scene.script.ideas[str(MONDAY)] = [{}]
    scene.script.says[f"{MONDAY}-SOL:judge_lead"] = SeatError("OVERLOADED", True)
    scene.until(ny(MONDAY, 8, 10))
    assert scene.states()["judges"] == "due" and scene.states()["decision"] == "later"
    assert scene.idea("judge:judge_second")  # The other one did not have to wait for it.
    scene.until(ny(MONDAY, 9))
    assert scene.script.calls.count(f"{MONDAY}-SOL:judge_lead") == 3
    assert scene.idea("decision")["result"] == "not_judged"
    assert scene.get("done")["missed"] == ["judges"]

    scene = Scene(seats=("scanner",))
    scene.script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(MONDAY, 9))
    assert scene.states()["judges"] == "not set up" and scene.idea("packet")
    assert scene.idea("decision")["result"] == "not_judged" and scene.get("done")["complete"]


# --- Losses -----------------------------------------------------------------------------------


def test_a_2_percent_day_stops_buying_and_3_percent_closes_ideas_but_not_steady(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}, {"coin": "ADA", "entry_max": "98"}]
    scene.market.level("ADA", ny(MONDAY, 10, 0), 97)
    for coin in STEADY_COINS:
        scene.market.level(coin, ny(MONDAY, 10, 0), "89.5")
        scene.market.level(coin, ny(MONDAY, 12, 0), 84)
    scene.until(ny(MONDAY, 11))
    assert scene.get("limit:2") and scene.get("limit:3") is None
    assert [fill.coin for fill in scene.fills()] == ["SOL"]
    waiting = scene.store.last("LOOP_HOUR")["waiting"]
    assert "Nothing new is bought" in waiting[f"{MONDAY}-ADA"]
    scene.until(ny(MONDAY, 12))
    assert scene.get("limit:3") and [fill.coin for fill in scene.fills(side="sell")] == ["SOL"]
    assert scene.fills("steady", "sell") == []


def test_limits_stay_on_until_a_morning_succeeds(monkeypatch):
    scene = Scene(calendar=releases(MONDAY)).tested()
    scene.script.ideas[str(TUESDAY)] = [{}, {"coin": "ADA", "entry_max": "98"}]
    scene.market.level("ADA", ny(TUESDAY, 11, 0), 97)
    for coin in STEADY_COINS:  # Back up the same day, which ends no limit.
        scene.market.level(coin, ny(MONDAY, 12, 0), 89)
        scene.market.level(coin, ny(MONDAY, 15, 0), 100)
    scene.until(ny(TUESDAY, 7, 0))
    assert scene.get("limit:2", MONDAY)
    account = engine.account
    monkeypatch.setattr(engine, "account", lambda *args: 1 / 0)
    for at in (ny(TUESDAY, 7), ny(TUESDAY, 8), ny(TUESDAY, 9)):
        with pytest.raises(MorningFailed):
            scene.tick(at)
    gates = {gate["name"]: gate["ok"] for gate in scene.idea("decision", f"{TUESDAY}-SOL")["gates"]}
    assert gates["day_limit"] is False and scene.fills() == []
    monkeypatch.setattr(engine, "account", account)
    scene.until(ny(TUESDAY, 11))  # The approval of the first idea has lasted until now.
    assert scene.get("value") and [(fill.coin, fill.at) for fill in scene.fills()] == [
        ("SOL", ny(TUESDAY, 10, 0)), ("ADA", ny(TUESDAY, 11, 0))]


def test_an_exit_during_a_three_hour_outage_fills_at_the_first_price_after(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(MONDAY, 11))
    scene.market.set_hour("SOL", ny(MONDAY, 12, 0), 100, 100, 90, 95)
    scene.market.level("SOL", ny(MONDAY, 13, 0), 95)
    scene.restart()
    scene.tick(ny(MONDAY, 14))
    (sold,) = scene.fills(side="sell")
    assert (sold.price, sold.at) == (D(95), ny(MONDAY, 14, 0))
    assert "The hourly checks did not run for 2 hours before this one." in scene.problems()
    assert scene.idea("followed")["closed_price"] == "92"


def test_steady_protection_goes_to_cash_and_asks(scene):
    for coin in STEADY_COINS:
        scene.market.level(coin, ny(MONDAY, 12, 0), 20)
    scene.until(ny(TUESDAY, 9))
    assert {fill.side for fill in scene.fills("steady")} == {"buy", "sell"}
    assert book(scene.store).held("steady") == {}
    (request,) = open_asks(scene.store, scene.now)
    assert request["what"] == "restart_steady"
    assert "paused" in scene.get("steady")["skipped"] and scene.get("steady")["traded"] == {}
    assert scene.get("recheck")["differences"] == []


def test_a_newly_announced_unlock_sells_when_its_window_opens(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(MONDAY, 10))
    scene.unlocks["SOL"] = [date(2027, 1, 13)]  # Read a week later, with the next download.
    scene.until(ny(MONDAY + 9 * DAY, 7, 0))
    assert [str(record["_at"].date()) for record in scene.store.all("LOOP_UNLOCKS")] == [
        "2026-12-28", "2027-01-04"]
    (sold,) = scene.fills(side="sell")
    assert sold.at == datetime(2027, 1, 6, tzinfo=UTC) and "large unlock" in sold.reason


def test_a_late_check_does_not_use_an_unlock_that_was_read_after_its_hour_began(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.until(ny(MONDAY, 10))
    monday = MONDAY + 7 * DAY
    scene.until(ny(monday, 6, 5))
    scene.unlocks["SOL"] = [monday + 5 * DAY]
    scene.market.level("SOL", ny(monday, 8, 0), 97)
    scene.clock.set(ny(monday, 7, 5))
    assert "facts" in scene.loop.morning("timer")  # The check of 07:00 comes only after this.
    scene.tick(ny(monday, 7, 20))
    assert scene.fills(side="sell") == []
    scene.tick(ny(monday, 8, 5))
    (sold,) = scene.fills(side="sell")
    assert (sold.price, sold.at) == (D(97), ny(monday, 8, 0)) and "large unlock" in sold.reason


def test_a_broken_condition_with_a_saved_page_closes_the_trade_early(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    url, idea_id = "https://example.org/estate", f"{MONDAY}-SOL"
    scene.script.says[f"{TUESDAY}:news"] = SeatReply({"items": [
        {"what": "The estate sold more coins.", "coins": ["SOL"], "when": "2026-12-29",
         "url": url}]}, "test-model", "test-model", (Page(url, "Estate", "text"),), {}, D(0))
    scene.script.says[f"{TUESDAY}:forecast:plain-1"] = lambda request: {
        **made_up(request), "open_ideas": [{
            "idea_id": idea_id, "broken": True, "fact": None, "url": url,
            "condition": engine_data(request)["open_ideas"][0]["breaks_if"][0]}]}
    scene.market.level("SOL", ny(TUESDAY, 8, 0), 99)
    scene.market.level("SOL", ny(WEDNESDAY, 12, 0), 121)
    scene.until(ny(TUESDAY, 8))
    (sold,) = scene.fills(side="sell")
    assert (sold.price, sold.at) == (D(99), ny(TUESDAY, 8, 0)) and "Closed early" in sold.reason
    assert scene.get("forecast:plain-1")["open_ideas"][0]["url"] == url
    scene.until(ny(WEDNESDAY, 13))
    assert scene.idea("followed")["status"] == "TARGET_HIT"  # By its first plan.


# --- Memo days --------------------------------------------------------------------------------


def test_a_wait_that_is_met_comes_back_once_through_both_judges(scene):
    first, second = f"{MONDAY}-SOL", f"{TUESDAY}-SOL"
    scene.tested().script.ideas |= {str(MONDAY): [{}], str(TUESDAY): [
        {"entry_max": "97", "exit_price": "88"}]}
    scene.script.says[f"{first}:judge_lead"] = waits(97)
    scene.script.says[f"{second}:judge_second"] = waits(93)
    scene.market.level("SOL", ny(MONDAY, 15, 0), 96)
    scene.market.level("SOL", ny(TUESDAY, 15, 0), 92)
    scene.until(ny(TUESDAY, 9))
    assert scene.idea("decision")["result"] == "wait"
    memo = scene.get("memo")
    assert memo["reasons"] == [f"What a judge was waiting for has happened: {first}."]
    assert memo["ideas"][0]["back_again"] == first and memo["ideas"][0]["judged"]
    request = next(r for r in scene.script.asked if r.call == f"{TUESDAY}:memo")
    (offered,) = engine_data(request)["may_come_back"]
    assert offered["idea_id"] == first and offered["waits"] == [
        {"kind": "at_or_below", "value": "97"}]
    assert {f"{second}:{seat}" for seat in JUDGES} <= set(scene.script.calls)
    scene.until(ny(WEDNESDAY, 9))
    assert scene.idea("wait-met", second)["day"] == str(TUESDAY)
    assert scene.states()["memo"] == "not needed" and scene.fills() == []


def test_a_missed_memo_day_carries_to_the_next_morning_only(scene):
    scene.until(ny(MONDAY, 7, 40))
    scene.tick(ny(TUESDAY, 7))
    assert "memo" in scene.get("done", MONDAY)["missed"]
    assert scene.states()["memo"] == "later"
    scene.until(ny(TUESDAY, 9))
    reason = "Yesterday's memo was missed. Its reason: It is Monday, the day of the weekly memo."
    assert scene.get("memo")["reasons"] == [reason]
    scene.until(ny(WEDNESDAY, 9))
    assert scene.states()["memo"] == "not needed"


def test_a_missed_memo_is_not_carried_over_twice(scene):
    scene.until(ny(MONDAY, 7, 40))
    scene.clock.set(ny(TUESDAY, 7, 0))
    scene.until(ny(TUESDAY, 7, 40))
    scene.clock.set(ny(WEDNESDAY, 7, 0))
    scene.until(ny(WEDNESDAY, 9))
    assert "memo" in scene.get("done", TUESDAY)["missed"]
    assert scene.states()["memo"] == "not needed" and scene.store.all("LOOP_MEMO") == []


@pytest.mark.parametrize(("start", "carried"), [
    (ny(SUNDAY, 6, 0), True), (ny(MONDAY + 7 * DAY, 23, 0), True),
    (ny(MONDAY + 8 * DAY, 6, 59), False), (ny(MONDAY + 8 * DAY, 7, 0), False)])
def test_of_a_day_without_a_sheet_only_the_weekday_is_known(start, carried):
    """The last two start on the Tuesday: there was no Monday to miss."""
    scene = Scene(start)
    scene.clock.set(ny(MONDAY + 8 * DAY, 7, 0))
    scene.until(ny(MONDAY + 8 * DAY, 9))
    assert (scene.get("memo") is not None) == carried
    assert scene.states()["memo"] == ("done" if carried else "not needed")


def test_a_wait_is_offered_once_more_when_its_memo_was_missed(scene):
    first = f"{MONDAY}-SOL"
    scene.script.ideas[str(MONDAY)] = [{}]
    scene.script.says[f"{first}:judge_lead"] = waits(97)
    scene.market.level("SOL", ny(MONDAY, 15, 0), 96)
    scene.until(ny(MONDAY, 16))
    scene.clock.set(ny(WEDNESDAY, 7, 0))  # Nothing ran on Tuesday.
    scene.until(ny(WEDNESDAY, 9))
    request = next(r for r in scene.script.asked if r.call == f"{WEDNESDAY}:memo")
    assert [idea["idea_id"] for idea in engine_data(request)["may_come_back"]] == [first]
    assert scene.get("memo")["reasons"] == [
        "Yesterday's memo was missed. Its reason: What a judge was waiting for has happened: "
        f"{first}."]
    scene.until(ny(THURSDAY, 9))
    assert scene.states()["memo"] == "not needed"


def test_a_memo_whose_ideas_were_never_decided_is_written_again_the_next_morning(scene):
    scene.script.ideas |= {str(MONDAY): [{}], str(TUESDAY): [{"coin": "ADA"}]}
    scene.script.says[f"{MONDAY}-SOL:judge_lead"] = SeatError("OVERLOADED", True)
    scene.until(ny(MONDAY, 8))
    assert scene.get("memo")
    scene.clock.set(ny(TUESDAY, 7, 0))
    scene.until(ny(TUESDAY, 9))
    assert scene.get("done", MONDAY)["missed"][:2] == ["judges", "decision"]
    assert scene.idea("decision") is None and scene.idea("decision", f"{TUESDAY}-ADA")


# --- When an AI call fails --------------------------------------------------------------------


def test_forecasts_wait_for_the_news_until_0735_and_not_longer(scene):
    def too_slow(request):
        scene.clock.move(minutes=28)
        raise SeatError("TIMED_OUT", True)

    scene.script.says[f"{MONDAY}:news"] = too_slow
    scene.tick(ny(MONDAY, 7))
    assert scene.now == ny(MONDAY, 7, 33) and scene.states()["news"] == "due"
    assert scene.reason("forecast:plain-1") == "It waits for the news."
    assert scene.tick(ny(MONDAY, 7, 34)) == []  # The next try comes five minutes after the last.
    assert scene.script.calls == [f"{MONDAY}:news"]
    del scene.script.says[f"{MONDAY}:news"]
    assert scene.tick(ny(MONDAY, 7, 35)) == ["forecast:plain-1"]
    assert "no usable news" in scene.script.asked[-1].prompt
    assert scene.tick(ny(MONDAY, 7, 40)) == ["news"]


def test_a_short_outage_at_seven_moves_the_news_behind_the_steady_part():
    """Its last try waits until then. The forecasts go without it, and the day is complete."""
    scene = Scene(ny(MONDAY, 7, 0))
    scene.script.says[f"{MONDAY}:news"] = SeatError("OVERLOADED", True)
    scene.tick(ny(MONDAY, 7, 5))
    assert scene.tick(ny(MONDAY, 7, 10)) == ["forecast:plain-1"]
    assert scene.tick(ny(MONDAY, 7, 40)) == [] and len(scene.script.calls) == 3
    assert scene.reason("news") == ("It is tried once more after the steady part. The last time, "
                                    "the AI provider was too busy.")
    assert scene.tick(ny(MONDAY, 8, 1)) == []
    scene.script.says.clear()
    assert scene.reason("memo") == "It starts at 08:05."
    assert scene.tick(ny(MONDAY, 8, 5)) == ["steady", "news", "memo"]
    prompts = {request.call: request.prompt for request in scene.script.asked}
    assert "no usable news" in prompts[f"{MONDAY}:forecast:plain-1"]
    assert "no usable news" not in prompts[f"{MONDAY}:memo"]
    scene.until(ny(MONDAY, 9))
    assert scene.get("done")["complete"]


def test_both_scanners_read_the_same_news_even_when_one_answers_later():
    """The first one had to go without the news. So the second one does too."""
    scene = Scene(ny(TUESDAY, 7, 0))
    scene.lesson(TUESDAY)
    scene.script.says[f"{TUESDAY}:news"] = SeatError("OVERLOADED", True)
    scene.tick(ny(TUESDAY, 7, 5))
    scene.script.says[f"{TUESDAY}:forecast:lessons-1"] = SeatError("OVERLOADED", True)
    assert scene.tick(ny(TUESDAY, 7, 35)) == ["forecast:plain-1"]
    scene.script.says.clear()
    assert scene.tick(ny(TUESDAY, 7, 41)) == ["forecast:lessons-1"]
    assert scene.tick(ny(TUESDAY, 7, 42)) == ["news"]
    plain, lessons = (next(request.prompt for request in reversed(scene.script.asked)
                           if request.call == f"{TUESDAY}:forecast:{arm}")
                      for arm in ("plain-1", "lessons-1"))
    assert "no usable news" in plain and lessons.startswith(plain)


def test_from_0735_the_forecasts_go_before_the_news():
    """The sheet came late, and every answer takes four minutes. Both forecasts are in time only
    if they do not wait for the news."""
    scene = Scene(ny(TUESDAY, 7, 0))
    scene.lesson(TUESDAY)

    def slow(request):
        scene.clock.move(minutes=4)
        return made_up(request)

    calls = [f"{TUESDAY}:{name}" for name in ("forecast:plain-1", "forecast:lessons-1", "news")]
    scene.script.says |= dict.fromkeys(calls, slow)
    scene.clock.set(ny(TUESDAY, 7, 50))
    assert scene.states()["news"] == "later"
    assert scene.tick() == ["facts", "value", "forecast:plain-1", "forecast:lessons-1"]
    assert scene.now == ny(TUESDAY, 7, 58) and scene.script.calls == calls[:2]
    assert scene.states()["news"] == "due" and scene.tick(ny(TUESDAY, 7, 59)) == ["news"]


@pytest.mark.parametrize(("trouble", "reason"), [
    ({"items": "none"}, "The AI's answer could not be used, even after it went back once."),
    (SeatError("KEY_REFUSED", False), "The AI key was refused. Check ANTHROPIC_API_KEY."),
    (SeatError("REFUSED", False), "The AI refused to answer.")])
def test_a_failure_that_cannot_pass_is_missed_at_once(scene, trouble, reason):
    scene.script.says |= {f"{MONDAY}:news": trouble, f"{MONDAY}:news:again": trouble}
    assert scene.tick(ny(MONDAY, 7)) == ["facts", "value", "forecast:plain-1"]
    assert scene.get("missed:news") and scene.reason("news") == reason


# Every code in the source of the seat, and whether another try could help.
SEAT_CODES = {code: True for code in re.findall(
    r'"([A-Z_]{5,})"', Path(claude_seat.__file__).read_text())} | dict.fromkeys((
        "REFUSED", "BILLING", "KEY_REFUSED", "NOT_ALLOWED", "MODEL_NOT_FOUND", "OTHER_MODEL",
        "REQUEST_REFUSED"), False) | {"UNEXPECTED_VALUEERROR": True}


def test_every_code_of_the_seat_is_known_here():
    assert len(SEAT_CODES) == 17
    named = [*claude_seat.STOPS.values(), *claude_seat.FAILURES.values(),
             claude_seat.NO_CONNECTION]
    assert all(SEAT_CODES[code] is again for code, again in named)
    said = {code: engine._why(Blocked("NO_TRIES_LEFT", code)) for code in SEAT_CODES}
    assert len(set(said.values())) == 17
    # An account that keeps no data gets this for the newest models, and their names are right.
    assert "30 days" in said["REQUEST_REFUSED"]
    for code, again in SEAT_CODES.items():
        assert again or engine._why(SeatError(code, False)) == said[code]


@pytest.mark.parametrize("code", SEAT_CODES)
def test_the_page_says_why_the_ai_gave_no_answer(code):
    """After the last try too. Never the bare code, but for a failure that nobody foresaw: its
    name is all there is to pass on."""
    scene, again = Scene(ny(MONDAY, 7, 0)), SEAT_CODES[code]
    scene.script.says[f"{MONDAY}:news"] = SeatError(code, again)
    scene.until(ny(MONDAY, 8, 5))  # The last try comes after the steady part.
    scene.tick(ny(MONDAY, 8, 6))
    reason = scene.reason("news")
    told = [reason] if not again else reason.split("times and gave no answer. The last time, ")[1:]
    assert scene.states()["news"] == "missed" and len(told) == 1 and told[0].endswith(".")
    assert (code in reason) is code.startswith("UNEXPECTED")
    shown = page_data(scene.store, scene.now, scene.versions)["steps"]
    assert reason in [step["reason"] for step in shown]


def test_a_step_that_ran_out_of_time_says_what_kept_it(scene):
    """The forecast may take 30 minutes. After two such tries there is no time for a third."""
    def silent(request):
        scene.clock.move(minutes=30)
        raise SeatError("TIMED_OUT", True)

    scene.script.says[f"{MONDAY}:forecast:plain-1"] = silent
    scene.until(ny(MONDAY, 9))
    late = "It was not finished before 08:00."
    assert scene.reason("forecast:plain-1") == f"{late} The last time, the answer took too long."
    assert scene.states()["news"] == "done"


def test_of_two_judges_the_one_that_failed_for_good_is_told(scene):
    """It is asked again while the other one is still tried. The reason is not lost on the way."""
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    scene.script.says |= {f"{MONDAY}-SOL:judge_lead": SeatError("KEY_REFUSED", False),
                          f"{MONDAY}-SOL:judge_second": SeatError("OVERLOADED", True)}
    scene.until(ny(MONDAY, 9))
    assert scene.reason("judges") == "The AI key was refused. Check ANTHROPIC_API_KEY."


def test_a_spending_limit_misses_the_memo_and_never_the_forecasts(scene, monkeypatch):
    monkeypatch.setattr("catalyst_lab.loop.desk.AI_SHARES", {
        "practice": D(0), "memo": D(0), "forecast": D(1)})
    scene.until(ny(MONDAY, 9))
    assert scene.get("done")["missed"] == ["memo"]
    assert scene.reason("memo") == "Today's limit for AI spending was reached."


def dear(answer, cost=13):
    """The same answer, after which only forecasts may still be paid for today."""
    return SeatReply(answer, "scripted", "scripted", (), {}, D(cost))


def test_ideas_that_the_day_limit_left_without_a_judge_are_judged_the_next_morning():
    """Design section 12: judges run late the same day, otherwise the next morning. The limit did
    what it is there for, so the day is complete."""
    scene, ada = Scene().tested(), f"{MONDAY}-ADA"
    scene.script.ideas[str(MONDAY)] = [{}, {"coin": "ADA"}, {"coin": "LINK"}]
    scene.script.says[f"{ada}:judge_lead"] = dear(says("fund"))
    scene.until(ny(MONDAY, 9))
    assert scene.idea("decision")["result"] == "fund"
    assert scene.idea("judge:judge_lead", ada) and not scene.idea("decision", ada)
    assert scene.states()["judges"] == scene.states()["decision"] == "done"
    assert scene.reason("judges") == ("Today's limit for AI spending was reached. The judges go "
                                      "on tomorrow morning with: ADA, LINK.")
    assert scene.get("done")["complete"]
    assert acceptance(scene.store, scene.now)["nothing_lost"]["ok"] is None

    scene.until(ny(TUESDAY, 9))
    assert scene.states()["memo"] == "not needed" and scene.get("done")["complete"]
    assert Counter(call for call in scene.script.calls if "judge" in call) == Counter(
        f"{MONDAY}-{coin}:{seat}" for coin in ("SOL", "ADA", "LINK") for seat in JUDGES)
    for idea_id in (ada, f"{MONDAY}-LINK"):
        decision = scene.idea("decision", idea_id)
        assert decision["result"] == "fund" and decision["_at"] == ny(TUESDAY, 8)
        assert all(gate["ok"] for gate in decision["gates"])
    scene.until(ny(TUESDAY, 10))
    assert [(fill.coin, fill.at) for fill in scene.fills(side="buy")] == [
        ("SOL", ny(MONDAY, 9, 0)), ("ADA", ny(TUESDAY, 9, 0)), ("LINK", ny(TUESDAY, 9, 0))]
    scene.until(ny(WEDNESDAY, 9))
    assert scene.states()["judges"] == "not needed" and scene.get("recheck")["differences"] == []


def test_an_idea_is_put_off_only_once():
    scene, ada = Scene().tested(), f"{MONDAY}-ADA"
    scene.script.ideas[str(MONDAY)] = [{}, {"coin": "ADA"}]
    scene.script.says |= {f"{MONDAY}-SOL:judge_second": dear(says("fund")),
                          f"{ada}:judge_lead": dear(says("fund"))}
    scene.until(ny(TUESDAY, 9))
    assert scene.idea("decision", ada)["result"] == "not_judged"
    assert scene.idea("decision", ada)["answers"] == {"judge_lead": "fund", "judge_second": None}
    assert scene.reason("judges") == ("Today's limit for AI spending was reached. Put off once "
                                      "already, so not judged any more: ADA.")
    assert scene.get("done")["complete"]
    scene.until(ny(WEDNESDAY, 9))
    assert scene.states()["judges"] == scene.states()["memo"] == "not needed"


def test_a_judge_that_failed_for_good_is_not_put_off():
    """The limit stops only the other one's second try. Tomorrow would not help the first."""
    scene = Scene().tested()
    scene.script.ideas[str(MONDAY)] = [{}]
    scene.script.says |= {f"{MONDAY}-SOL:judge_lead": SeatError("OVERLOADED", True),
                          f"{MONDAY}-SOL:judge_second": SeatError("KEY_REFUSED", False, D(13))}
    scene.until(ny(MONDAY, 9))
    assert scene.idea("decision")["answers"] == dict.fromkeys(JUDGES)
    assert scene.reason("judges") == "The AI key was refused. Check ANTHROPIC_API_KEY."
    assert scene.get("done")["missed"] == ["judges"]


def test_practice_that_the_day_limit_stops_goes_on_another_day_and_spoils_nothing():
    """Practice memos stop first (design section 10). That is no failure."""
    scene = practising()
    version = scene.versions["judge_lead"]
    scene.script.says[f"practice:1:a:judge_lead:{version}:{TUESDAY}"] = dear(says("reject"), 10)
    scene.until(ny(TUESDAY, 9))
    assert scene.states()["practice"] == "done" and scene.get("done")["complete"]
    assert scene.reason("practice") == ("Today's limit for AI spending was reached. The practice "
                                        "memos go on on the next practice day.")
    assert len(scene.store.all("LOOP_PRACTICE_ANSWER")) == 1
    scene.until(ny(THURSDAY, 9))
    assert len(scene.store.all("LOOP_PRACTICE_ANSWER")) == 4


def test_a_new_scanner_does_nothing_until_the_owner_says_yes(scene):
    scene.until(ny(MONDAY, 10))
    scene.restart(versions={"scanner": "SCANNER_V2-new"})
    scene.loop.desk = Desk(scene.store, {name: ScriptedSeat(scene.script) for name in SEATS},
                           scene.clock.now, lambda seat, version: scene.today > TUESDAY)
    paid = len(scene.script.asked)
    scene.until(ny(TUESDAY, 9))
    assert scene.get("done")["missed"] == ["news", "forecast:plain-1"]
    assert "waits for your yes" in scene.reason("news")
    assert all(request.seat != "scanner" for request in scene.script.asked[paid:])
    (request,) = open_asks(scene.store, scene.now)
    assert record_answer(scene.store, request["ask_id"], True, scene.now)
    scene.until(ny(WEDNESDAY, 9))
    assert scene.get("forecast:plain-2")["version"] == "SCANNER_V2-new"


def test_an_unexpected_error_is_told_at_the_end_and_stops_nothing_else(scene, monkeypatch):
    recheck, news = engine.recheck, engine.ask_news
    monkeypatch.setattr(engine, "recheck", lambda *args: {}["gone"])
    monkeypatch.setattr(engine, "ask_news", lambda *args: 1 / 0)
    with pytest.raises(MorningFailed, match="news: ZeroDivisionError") as failed:
        scene.tick(ny(MONDAY, 7))
    assert failed.value.finished == ["facts", "value"]
    assert isinstance(failed.value.errors["news"], ZeroDivisionError)
    assert scene.tick(ny(MONDAY, 7, 35)) == ["forecast:plain-1"]
    with pytest.raises(MorningFailed):
        scene.tick(ny(MONDAY, 7, 36))
    with pytest.raises(MorningFailed) as failed:  # The news is still wanted, but not waited for.
        scene.tick(ny(MONDAY, 8))
    assert set(failed.value.errors) == {"news"} and failed.value.finished == ["steady", "memo"]
    monkeypatch.setattr(engine, "ask_news", news)
    with pytest.raises(MorningFailed) as failed:
        scene.tick(ny(MONDAY, 9))
    assert set(failed.value.errors) == {"recheck"}
    assert failed.value.finished == ["news", "prices", "grades", "reviews"]
    assert scene.states()["recheck"] == "due" and scene.states()["done"] == "later"
    monkeypatch.setattr(engine, "recheck", recheck)
    assert scene.tick(ny(MONDAY, 9, 6)) == ["recheck", "done"]


def test_a_state_that_cannot_be_worked_out_stops_no_other_step(scene, monkeypatch):
    monkeypatch.setattr(engine, "memo_reasons", lambda *args: 1 / 0)
    scene.until(ny(MONDAY, 7))  # Before its time it is not even tried.
    assert scene.states()["memo"] == "later" and "went wrong" in scene.reason("memo")
    with pytest.raises(MorningFailed) as failed:
        scene.tick(ny(MONDAY, 8))
    assert set(failed.value.errors) == {"memo"} and failed.value.finished == ["steady"]
    assert scene.states()["memo"] == "due" and scene.states()["judges"] == "later"


def test_a_day_is_not_complete_when_the_second_calculation_differs(scene, monkeypatch):
    monkeypatch.setattr(engine, "recheck", lambda *args: ["The account of Monday differs."])
    scene.until(ny(MONDAY, 9, 10))
    done = scene.get("done")
    assert done["missed"] == [] and not done["complete"]


def test_a_difference_is_told_once_and_spoils_one_day(monkeypatch):
    """The separate check looks back over ten days, so it finds the same one again and again."""
    scene, found = Scene(seats=()), {}
    monkeypatch.setattr(engine, "recheck", lambda store, market, day: found[day])
    for n in range(12):
        day = MONDAY + n * DAY
        found[day] = ["An old one.", *(["A new one."] if n == 3 else [])]
        scene.clock.set(ny(day, 7, 0))
        scene.tick(ny(day, 7))
        scene.tick(ny(day, 9))
    told = {record["_key"]: record["differences"] for record in scene.store.all("LOOP_RECHECK")}
    assert {key: texts for key, texts in told.items() if texts} == {
        f"loop:{MONDAY}:recheck": ["An old one."],
        f"loop:{THURSDAY}:recheck": ["A new one."],
        # Ten days say nothing of it. If it is still there, it is time to tell it again.
        f"loop:{MONDAY + 11 * DAY}:recheck": ["An old one."]}


def test_only_a_difference_that_is_told_makes_a_day_incomplete(monkeypatch):
    scene = Scene(ny(WEDNESDAY, 7, 0), seats=("scanner",))  # Nothing is missed on these days.
    monkeypatch.setattr(engine, "recheck", lambda *args: ["The account of Monday differs."])
    scene.until(ny(THURSDAY, 9))
    assert [done["complete"] for done in scene.store.all("LOOP_DONE")] == [False, True]


def test_a_day_is_not_closed_before_the_one_before_it(scene, monkeypatch):
    scene.until(ny(MONDAY, 7, 40))
    prices = Loop._prices
    monkeypatch.setattr(Loop, "_prices", lambda self, day: 1 / 0 if day == MONDAY
                        else prices(self, day))
    scene.clock.set(ny(WEDNESDAY, 7, 5))
    with pytest.raises(MorningFailed):
        scene.loop.morning("timer")
    assert scene.get("done", TUESDAY) is None and scene.get("prices", TUESDAY) is None


def test_an_error_about_an_earlier_day_does_not_stop_today_or_keep_that_day_open(
        scene, monkeypatch):
    scene.until(ny(MONDAY, 7, 40))
    scene.clock.set(ny(TUESDAY, 7))
    monkeypatch.setattr(engine, "memo_reasons", lambda *args: {}["gone"])
    prices = Loop._prices
    monkeypatch.setattr(Loop, "_prices", lambda *args: 1 / 0)
    with pytest.raises(MorningFailed) as failed:
        scene.loop.morning("timer")
    assert set(failed.value.errors) == {f"{MONDAY}:done"}
    assert failed.value.finished == ["facts", "value", "news", "forecast:plain-1"]
    monkeypatch.setattr(Loop, "_prices", prices)
    assert scene.loop.morning("timer") == [f"{MONDAY}:done"]
    assert "memo" in scene.get("done", MONDAY)["missed"]


# --- Unlock schedules -------------------------------------------------------------------------


def test_unlock_schedules_are_downloaded_weekly_and_once_a_day(scene):
    scene.market.down = True
    scene.until(ny(MONDAY, 7, 30))
    assert scene.downloads == [tuple(SLUGS)]
    scene.market.down = False
    scene.until(ny(TUESDAY, 9))
    assert len(scene.downloads) == 1


def test_a_failed_download_leaves_the_coin_unknown_and_is_tried_the_next_day(monkeypatch):
    monkeypatch.setattr(engine, "fetch_schedules", partial(fetch_schedules, sleep=lambda _: None))
    scene, asked = Scene(ny(MONDAY, 7, 0)), []

    def answer(request):
        asked.append(request.url.path)
        return httpx.Response(404)

    scene.loop.unlock_client = schedule_client(httpx.MockTransport(answer))
    scene.until(ny(TUESDAY, 7))
    assert len(asked) == 2 * len(SLUGS)
    assert scene.get("facts", MONDAY)["coins"]["SOL"]["unlock"]["status"] == "unknown"


# --- Lessons and the weekly review ------------------------------------------------------------


def lessons_that_end():
    """A Saturday with four lessons, two of which end after Sunday. The first one was right on the
    only morning that is graded, and the second one was wrong."""
    scene, monday = Scene(ny(SUNDAY - DAY, 7, 0), seats=("scanner",), market=Walk), SUNDAY + DAY
    good = scene.lesson(SUNDAY - DAY, "vol90", ends=monday)
    bad = scene.lesson(SUNDAY - DAY, "ret7", n=2, ends=monday)
    scene.lesson(SUNDAY - DAY, "ret28", n=3)
    scene.lesson(SUNDAY - DAY, "ret90", n=4)
    scene.script.says[f"{SUNDAY}:weekly"] = {"lessons": [
        {"feature": feature, "part": part, "says": "beat", "why": "It will go on."}
        for feature, part in (("ret28", "top"), ("dvol30", "top"), ("high20", "bottom"),
                              ("reading", "top"))]}
    scene.until(ny(SUNDAY - DAY, 10))
    sheet = scene.get("facts")["coins"]
    jumpy = sorted(COINS, key=lambda coin: sheet[coin]["vol90"])[-11:]
    grown = [coin for coin in sorted(COINS, key=lambda coin: sheet[coin]["ret7"])[-11:]
             if coin not in jumpy]
    moves = {coin: -0.1 if coin in jumpy else 0.1 if coin in grown else 0.0 for coin in COINS}
    scene.store.put("LOOP_GRADE", f"loop:{SUNDAY - DAY}:grade:7:plain-1", {
        "day": str(SUNDAY - DAY), "horizon": 7, "arm": "plain-1", "median": 0.0, "score": 0.5,
        "graded": 33, "coins": {coin: {"move": move, "right": 0.5}
                                for coin, move in moves.items()}}, scene.now)
    return scene, good, bad


def test_lessons_end_without_a_gap_and_the_weekly_review_fills_the_free_places():
    scene, good, bad = lessons_that_end()
    monday = SUNDAY + DAY
    scene.until(ny(SUNDAY, 9))
    ends = {end["lesson_id"]: end for end in scene.store.all("LOOP_LESSON_END")}
    assert set(ends) == {good.lesson_id, bad.lesson_id}
    assert (ends[good.lesson_id]["result"], ends[good.lesson_id]["day"]) == ("renew", str(SUNDAY))
    assert ends[bad.lesson_id]["result"] == "drop"
    new = {record["feature"]: record for record in scene.store.all("LOOP_LESSON")[4:]}
    assert set(new) == {"vol90", "dvol30", "high20"}  # Five places, two running, one renewed.
    assert new["vol90"]["renews"] == good.lesson_id and new["dvol30"]["renews"] is None
    assert {record["day"] for record in new.values()} == {str(monday)}
    scene.until(ny(monday, 9))
    assert len(scene.get("forecast:lessons-1")["lessons_shown"]) == 5
    review = next(r for r in scene.script.asked if r.call == f"{SUNDAY}:weekly")
    assert "2 of 5 places are free" in review.prompt
    assert not any(lesson.why in request.prompt for lesson in (good, bad)
                   for request in scene.script.asked)


def test_no_lesson_goes_on_once_the_lessons_have_failed(monkeypatch):
    scene, *_ = lessons_that_end()
    monkeypatch.setattr(engine, "lessons_on", lambda view: False)
    before = len(scene.store.all("LOOP_LESSON"))
    scene.until(ny(SUNDAY, 9, 10))
    assert [end["result"] for end in scene.store.all("LOOP_LESSON_END")] == ["drop", "drop"]
    assert len(scene.store.all("LOOP_LESSON")) == before
    assert "did not pass their test" in scene.reason("weekly")


def test_a_lesson_that_ended_during_an_outage_is_closed_afterwards(scene):
    scene.until(ny(MONDAY, 9))
    lesson = scene.lesson(TUESDAY, ends=WEDNESDAY)
    scene.clock.set(ny(THURSDAY, 7, 0))
    scene.until(ny(THURSDAY, 9))
    end = scene.store.get(f"loop:lesson:{lesson.lesson_id}:end")
    assert (end["day"], end["result"], end["graded"]) == (str(THURSDAY), "drop", 0)
    assert "lessons" in scene.get("done", TUESDAY)["missed"]
    scene.until(ny(THURSDAY + DAY, 9))
    assert len(scene.store.all("LOOP_LESSON_END")) == 1


def test_the_weekly_review_is_not_bought_without_a_free_place_or_a_grade():
    scene = Scene(ny(SUNDAY - DAY, 6, 0), seats=("scanner",))
    scene.tick()
    scene.clock.set(ny(SUNDAY, 7, 0))
    scene.until(ny(SUNDAY, 9))
    assert scene.states()["weekly"] == "not needed" and "graded" in scene.reason("weekly")

    scene = Scene(ny(SUNDAY - DAY, 6, 0), seats=("scanner",))
    for n, feature in enumerate(("vol90", "ret7", "ret28", "ret90", "dvol30"), 1):
        scene.lesson(SUNDAY - DAY, feature, n=n)
    scene.until(ny(SUNDAY, 9))
    assert scene.states()["weekly"] == "not needed" and "places" in scene.reason("weekly")
    assert f"{SUNDAY}:weekly" not in scene.script.calls

    scene = Scene(ny(SUNDAY - DAY, 6, 0), seats=("scanner",))
    for n, feature in enumerate(("vol90", "ret7", "ret28", "ret90", "dvol30"), 1):
        scene.lesson(SUNDAY - DAY, feature, n=n, ends=SUNDAY + DAY if n == 1 else None)
    scene.until(ny(SUNDAY, 9, 10))  # The place of the one that ends today is free.
    assert scene.states()["weekly"] == "done" and f"{SUNDAY}:weekly" in scene.script.calls


def test_a_review_without_lessons_is_bought_only_once():
    scene = Scene(ny(SUNDAY - DAY, 6, 0), seats=("scanner",))
    scene.script.says[f"{SUNDAY}:weekly"] = {"lessons": []}
    scene.until(ny(SUNDAY, 12))
    assert scene.states()["weekly"] == "done" and scene.store.all("LOOP_LESSON") == []
    assert scene.script.calls.count(f"{SUNDAY}:weekly") == 1


# --- Practice memos ---------------------------------------------------------------------------


def practising(start=MONDAY - 2 * DAY, **changes):
    """Two mornings are on record before the first practice day of the week."""
    scene = Scene(ny(start, 7, 0), **changes)
    scene.until(ny(TUESDAY, 7, 30))
    return scene


def test_both_judges_get_the_same_pair_and_each_does_one_a_day():
    scene = practising()
    assert scene.states()["practice"] == "later"
    scene.until(ny(TUESDAY, 9))
    (pair,) = scene.store.all("LOOP_PRACTICE")
    assert (pair["n"], pair["a"]["day"], pair["b"]["day"]) == (1, str(MONDAY - DAY), str(MONDAY))
    version = scene.versions["judge_lead"]
    assert f"practice:1:a:judge_lead:{version}:{TUESDAY}" in scene.script.calls
    answers = scene.store.all("LOOP_PRACTICE_ANSWER")
    assert [(a["seat"], a["memo"]) for a in answers] == [
        ("judge_lead", "a"), ("judge_lead", "b"), ("judge_second", "a"), ("judge_second", "b")]
    assert answers[0]["_key"] == f"loop:practice:1:a:judge_lead:{version}"
    assert [a["caught"] for a in answers if a["caught"] is not None] == [True, True]
    assert [a["false_alarm"] for a in answers if a["false_alarm"] is not None] == [False, False]
    assert not any(r.web for r in scene.script.asked if r.call.startswith("practice:"))
    scene.until(ny(WEDNESDAY, 9))
    assert len(scene.store.all("LOOP_PRACTICE_ANSWER")) == 4
    scene.until(ny(THURSDAY, 9))
    assert [pair["n"] for pair in scene.store.all("LOOP_PRACTICE")] == [1, 2]


def test_practice_comes_after_the_steady_part_the_memo_and_the_judges():
    """It is the first thing to go when the money or the time runs out (design section 10)."""
    scene = Scene(ny(MONDAY - 2 * DAY, 7, 0), calendar=releases(MONDAY))
    scene.script.ideas[str(TUESDAY)] = [{}]

    scene.script.says[f"{TUESDAY}:memo"] = lambda _: scene.clock.move(minutes=12) and None
    scene.until(ny(TUESDAY, 7, 40))
    assert scene.tick(ny(TUESDAY, 8, 0)) == [] and scene.states()["practice"] == "later"
    scene.until(ny(TUESDAY, 10))
    asked = [call for call in scene.script.calls if str(TUESDAY) in call and "forecast" not in call]
    first = next(n for n, call in enumerate(asked) if call.startswith("practice:"))
    assert asked[:first] == [f"{TUESDAY}:news", f"{TUESDAY}:memo", *(
        f"{TUESDAY}-SOL:{seat}" for seat in JUDGES)]
    assert scene.fills("steady")[-1].at < ny(TUESDAY, 9, 0) and scene.get("done")["complete"]


def test_a_judge_that_is_done_for_today_does_not_go_on_while_the_other_tries_again():
    """The first pair was on Saturday. On Tuesday there are mornings enough for two more."""
    scene = practising(start=MONDAY - 5 * DAY)
    second = f"practice:2:a:judge_second:{scene.versions['judge_second']}:{TUESDAY}"
    scene.script.says[second] = SeatError("OVERLOADED", True)
    scene.until(ny(TUESDAY, 8, 30))
    assert scene.script.calls.count(second) > 1
    assert [(a["seat"], a["n"], a["memo"]) for a in scene.store.all("LOOP_PRACTICE_ANSWER")][4:] \
        == [("judge_lead", 2, "a"), ("judge_lead", 2, "b")]


def test_a_failed_connection_does_not_use_up_a_pair_and_a_useless_answer_does():
    scene = practising()
    lead, second = (f"practice:1:{memo}:{seat}:{scene.versions[seat]}:{TUESDAY}"
                    for memo, seat in (("a", "judge_lead"), ("a", "judge_second")))
    scene.script.says |= {lead: SeatError("REFUSED", False), second: {"answer": "maybe"},
                          f"{second}:again": {"answer": "maybe"}}
    scene.until(ny(TUESDAY, 9))
    assert scene.get("done")["missed"] == ["practice"]
    answers = {(a["seat"], a["memo"]): a for a in scene.store.all("LOOP_PRACTICE_ANSWER")}
    assert set(answers) == {("judge_second", "a"), ("judge_second", "b")}
    assert answers["judge_second", "a"]["answer"] is None
    scene.until(ny(THURSDAY, 9))
    done = [(a["seat"], a["n"], a["memo"]) for a in scene.store.all("LOOP_PRACTICE_ANSWER")]
    assert done[2:] == [("judge_lead", 1, "a"), ("judge_lead", 1, "b"),
                        ("judge_second", 2, "a"), ("judge_second", 2, "b")]


def test_practice_needs_a_writer_two_mornings_and_a_judge_without_a_result():
    scene = practising(seats=("scanner", "judge_lead"))
    scene.until(ny(TUESDAY, 9))
    assert scene.states()["practice"] == "not set up" and "writer" in scene.reason("practice")
    assert scene.get("done")["complete"]
    scene = practising(start=MONDAY)
    scene.until(ny(TUESDAY, 9))
    assert scene.states()["practice"] == "not needed" and "two" in scene.reason("practice")
    scene = Scene(ny(MONDAY - 2 * DAY, 7, 0)).tested()
    scene.until(ny(TUESDAY, 9))
    assert scene.states()["practice"] == "not needed" and "result" in scene.reason("practice")


def test_a_pair_that_could_not_be_written_is_missed_and_tried_on_the_next_practice_day():
    scene = practising()
    nothing = {f"practice:1:a:write:{TUESDAY}{end}": {} for end in ("", ":again")}
    scene.script.says |= nothing
    scene.until(ny(TUESDAY, 9))
    assert scene.get("done")["missed"] == ["practice"] and not scene.store.all("LOOP_PRACTICE")
    assert Counter(scene.script.calls)[f"practice:1:a:write:{TUESDAY}"] == 1
    scene.until(ny(THURSDAY, 9))
    assert len(scene.store.all("LOOP_PRACTICE_ANSWER")) == 4


# --- Two at once ------------------------------------------------------------------------------


@pytest.mark.parametrize("processes", [1, 2])
def test_two_passes_at_once_repeat_nothing(processes):
    scene = Scene()
    scene.script.ideas[str(MONDAY)] = [{}]
    loops = [scene.loop]
    if processes == 2:
        scene.restart()
    loops.append(scene.loop)
    for minute in range(5, 135, 5):
        scene.clock.set(ny(MONDAY, 7, 0) + minute * MINUTE)
        failed = []

        def one(loop, failed=failed):
            try:
                loop.hourly()
                loop.morning("timer")
            except Exception as error:
                failed.append(error)

        threads = [threading.Thread(target=one, args=(loop,)) for loop in loops]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert failed == []
    assert set(Counter(scene.script.calls).values()) == {1}
    assert len(scene.fills("steady")) == 2 and scene.get("done")["complete"]


# --- For the page and the rehearsal -----------------------------------------------------------


def test_the_page_reads_the_same_steps(scene):
    scene.tested().script.ideas[str(MONDAY)] = [{}]
    for at in (ny(MONDAY, 7, 2), ny(MONDAY, 7, 20), ny(MONDAY, 8, 8), ny(MONDAY, 10),
               ny(TUESDAY, 9)):
        scene.until(at)
        shown = page_data(scene.store, scene.now, scene.versions)["steps"]
        assert [step["state"] for step in shown] == [
            step.state for step in steps(scene.store, scene.today, scene.now, scene.versions)]
        assert all(step["reason"] for step in shown if step["state"] not in ("done", "due"))
    assert steps(scene.store, THURSDAY, scene.now, scene.versions)[0].state == "later"
    assert steps(MemoryStore(), MONDAY, scene.now, scene.versions) == []


def test_a_seat_that_is_set_up_after_the_day_has_ended_makes_no_step_due():
    """The settings changed at noon. This day is finished, so nothing on the page may wait."""
    scene = Scene(ny(MONDAY - 2 * DAY, 7, 0))
    scene.until(ny(MONDAY, 9))
    scene.restart(["scanner"])
    scene.until(ny(TUESDAY, 9))
    assert scene.get("done") and scene.states()["practice"] == "not set up"
    scene.clock.set(ny(TUESDAY, 12))
    scene.restart()
    assert scene.tick() == [] and scene.states()["practice"] == "not needed"
    assert scene.reason("practice") == "The day was finished without it."
    assert not {"due", "later"} & set(scene.states().values())


@pytest.mark.parametrize("ahead", ["nothing", "releases", "an unlock"])
def test_the_made_up_answers_pass_every_check(ahead):
    """On many different sheets. An answer that our code sends back has a call of its own."""
    for number in range(12):
        day = MONDAY + number * DAY
        sheets = {day - n * DAY: facts_sheet(day - n * DAY) for n in range(3)}
        for each, sheet in sheets.items():
            if ahead == "releases":
                sheet["calendar"]["next_14_days"] = [
                    {"date": str(each + n * DAY), "kind": "CPI", "label": f"CPI number {n}"}
                    for n in (0, 5, 14)]
            if ahead == "an unlock":
                sheet["coins"]["ARB"]["unlock"] = {
                    "status": "scheduled", "next_large": str(each + 9 * DAY), "share": 0.08}
        clock, facts = Clock(ny(day, 7)), sheets[day]
        answers = ScriptedAnswers()
        desk = Desk(MemoryStore(), {name: ScriptedSeat(answers) for name in SEATS}, clock.now,
                    every_version)
        news = ask_news(day, facts, desk)
        back = [{"idea_id": f"{day - 3 * DAY}-SOL", "draft": {"coin": "SOL"}, "waits": []}]
        trade = {"idea_id": f"{day - DAY}-ADA", "coin": "ADA", "view": "Cheap.", "breaks_if": [
            "The Bitcoin reading falls to 0%."], "bought_at": str(clock.now()), "ends": str(day),
            "bought_price": "100", "exit_price": "90", "target": "120"}
        assert news["items"] and not news["dropped"]
        assert ask_forecast(day, "plain-1", facts, news, [], [trade], desk)["forecasts"]
        memo = ask_memo(day, facts, news, ["It is Monday."], None, back, [], ["ADA"], desk)
        assert "SOL" in [idea["draft"]["coin"] for idea in memo["ideas"]]
        for idea in memo["ideas"]:
            assert idea["problems"] == [] and idea["draft"]["coin"] != "ADA"
            sheet = packet(to_idea(day, idea["draft"]), facts)
            assert ask_judge("judge_lead", day, idea["idea_id"], sheet, desk, web=True,
                             priority="memo").errors == ()
        pair = write_pair(number + 1, day - 2 * DAY, day - DAY, sheets, day, desk)
        for name in "ab":
            verdict = ask_judge("judge_second", day, name, pair[name]["packet"], desk, web=False,
                                priority="practice")
            planted = pair[name]["planted"]
            assert caught(verdict.errors, planted) if planted else not verdict.errors
        week = {"grades": [], "forecasts": {}, "facts": {}, "ideas": [], "lessons": {}}
        ask_review(day, week, [], desk)
        assert not [call for call in answers.calls if call.endswith(":again")]


# --- Many days --------------------------------------------------------------------------------


def test_twelve_days_including_a_clock_change_grade_themselves():
    """And a week more, so that the ten-day test can say yes to all five promises."""
    first = date(2027, 3, 8)
    scene = Scene(ny(first, 6, 0), market=Walk, calendar=MacroCalendar.load(),
                  answers=ScriptedAnswers())
    scene.until(ny(first + 11 * DAY, 10))
    days = [first + n * DAY for n in range(12)]
    assert date(2027, 3, 14) in days
    for day in days:
        done = scene.get("done", day)
        assert done["missed"] == [] and done["complete"], day
        assert scene.get("facts", day)["_at"] == ny(day, 7)
        assert scene.get("forecast:plain-1", day)["_at"] < reference_time(day)
        for horizon in (1, 7):
            grade = scene.get(f"grade:{horizon}:plain-1", day)
            assert (grade is not None) == (day + horizon * DAY <= days[-1]), (day, horizon)
            assert grade is None or grade["graded"] == 33
        hours = {check["hour"] for check in scene.store.all("LOOP_HOUR")}
        assert reference_time(day).isoformat() in hours
    assert len(scene.store.all("LOOP_HOUR")) == 11 * 24 + 4  # From 06:00 to 10:00.
    assert not [call for call in scene.script.calls if call.endswith(":again")]
    # A lesson, so that some sheets for the judges are written while there is one.
    scene.lesson(scene.today + DAY, "dvol30", "bottom", n=9)
    scene.until(ny(first + 18 * DAY, 10))
    found = acceptance(scene.store, scene.now)
    assert found.pop("first_clean_day") == first
    assert len(found) == 5 and all(promise["ok"] for promise in found.values()), found


class ScriptedAnswers:
    """The made-up answers of a rehearsal, with a count of the calls."""

    def __init__(self, trouble=None):
        self.asked, self.trouble = [], trouble

    @property
    def calls(self):
        return [request.call for request in self.asked]

    def __call__(self, request):
        self.asked.append(request)
        return self.trouble(request) if self.trouble else made_up(request)


@pytest.mark.parametrize(("seed", "tested"), [(1, True), (2, True), (3, False)])
def test_random_outages_and_answers_break_nothing(seed, tested):
    """Coinbase, the AI and the process fail at random, and answers are often of no use. Judges
    without a passed mistake test get practice memos, and no idea gets money."""
    rng = random.Random(seed)

    def trouble(request):
        luck = rng.random()
        if luck < 0.08:
            raise SeatError("OVERLOADED", rng.random() < 0.7)
        if luck < 0.12:
            return rng.choice(({}, {"items": 5}, {"ideas": [{}], "view": "x"}, {"answer": "yes"}))
        if luck < 0.16:
            scene.clock.move(minutes=rng.randrange(1, 90))  # A slow one.
        if 0.16 < luck < 0.18:
            raise Crash
        if request.seat in JUDGES and request.web and luck > 0.5:
            return says("fund")
        return made_up(request)

    scene = Scene(ny(MONDAY, 6, 0), market=partial(Walk, drift={"BTC": 0.0006}), calendar=releases(
        *(MONDAY + n * DAY for n in range(0, 40, 2))), answers=ScriptedAnswers(trouble))
    if tested:
        scene.tested()
    end = ny(MONDAY + 12 * DAY, 10)
    seen = MONDAY
    while scene.now < end:
        luck = rng.random()
        if luck < 0.01:
            scene.market.down = not scene.market.down
        elif luck < 0.02:
            scene.restart()
        elif luck < 0.025:
            scene.clock.move(hours=rng.choice((2, 5, 30)))
            scene.restart()
        elif scene.market.down and luck < 0.3:
            scene.market.down = False
        if scene.is_time():
            began = scene.now
            try:
                scene.tick()
            except Crash:
                scene.restart()
            else:
                if scene.now == began and not scene.market.down:
                    agrees(scene)
        if scene.today > seen:
            seen = scene.today
            nothing_is_wrong(scene)
        scene.clock.move(minutes=5 - scene.now.minute % 5)
    nothing_is_wrong(scene)
    assert len(scene.store.all("LOOP_DONE")) >= 10
    assert bool(scene.fills()) == tested == (not scene.store.all("LOOP_PRACTICE"))


def agrees(scene):
    """What is still due after a pass is only what a pass could not do."""
    due = {name.split(":")[0] for name, state in scene.states().items() if state == "due"}
    assert due <= {"news", "forecast", "memo", "judges", "weekly", "practice"}


def nothing_is_wrong(scene):
    store, records = scene.store, {}
    for kind, text, _ in store._rows.values():
        records.setdefault(kind, []).append(json.loads(text)["data"])
    # Every day is closed, in order, and no step is both done and missed.
    closed = [record["day"] for record in records.get("LOOP_DONE", [])]
    assert closed == sorted(set(closed))
    for key, (kind, _, _) in store._rows.items():
        if kind == "LOOP_MISSED":
            assert key.replace("missed:", "") not in store._rows, key
    # No answer is paid for twice.
    ended = Counter(key.rsplit(":", 2)[0] for key in store._rows if key.startswith("loop:ai:")
                    and key.endswith(":done"))
    assert set(ended.values()) <= {1}
    # A forecast is stored in time or not at all.
    for forecast in store.all("LOOP_FORECAST"):
        day = date.fromisoformat(forecast["_key"].split(":")[1])
        assert run_time(day) <= forecast["_at"] < reference_time(day)
    # Money needs two clear answers of fund, and every gate at that hour.
    cash = D(100_000)
    opened = {}
    for fill in scene.fills() + scene.fills("steady"):
        assert fill.qty > 0
    for fill in map(from_record, store.all("LOOP_FILL")):
        cash += fill.qty * fill.price * (1 if fill.side == "sell" else -1) - fill.cost
        assert cash >= 0
        if fill.part == "steady":
            continue
        if fill.side == "sell":
            del opened[fill.idea_id]
            continue
        decision = store.get(f"loop:idea:{fill.idea_id}:decision")
        verdicts = [store.get(f"loop:idea:{fill.idea_id}:judge:{seat}") for seat in JUDGES]
        assert decision["result"] == "fund" and decision["_at"] < fill.at
        assert fill.at < run_time(loop_day(decision["_at"]) + DAY)
        assert all(said["answer"] == "fund" and said["questions"] == CLEAN for said in verdicts)
        assert fill.coin not in (*STEADY_COINS, *opened.values()) and len(opened) < 3
        sheet = store.get(f"loop:{loop_day(fill.at)}:facts")
        assert sheet["market"]["btc_reading"] >= 0.5 and not sheet["calendar"]["event_today"]
        opened[fill.idea_id] = fill.coin
    bought = Counter((fill.at.date(), fill.coin) for fill in scene.fills("steady", "buy"))
    assert all(times <= 2 for times in bought.values())
    # The separate calculation agrees with everything that was recorded.
    assert [record["differences"] for record in records.get("LOOP_RECHECK", [])
            if record["differences"]] == []
