"""The hourly work, the steady part's daily trade and the account, from made-up prices."""

import json
import random
import tempfile
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from catalyst_lab import localdb
from catalyst_lab.authorization import RiskRepository
from catalyst_lab.loop.book import Book
from catalyst_lab.loop.days import NEW_YORK, loop_day, run_time
from catalyst_lab.loop.gates import JUDGES
from catalyst_lab.loop.market import MarketDown
from catalyst_lab.loop.model import Fill, HourBar
from catalyst_lab.loop.reviews import (
    add_pause,
    ask,
    open_asks,
    pauses,
    record_answer,
)
from catalyst_lab.loop.rules import COINS, PRACTICE_PAIRS
from catalyst_lab.loop.scan import check_forecast
from catalyst_lab.loop.store import LoopStore, MemoryStore
from catalyst_lab.loop.trader import (
    account,
    book,
    from_record,
    open_trades,
    run_hour,
    to_record,
    trade_steady,
)
from catalyst_lab.loop.unlocks import UnlockBook
from catalyst_lab.managed_store import ManagedStore
from tests.loop_kit import Clock, FakeMarket, facts_sheet

HOUR, DAY = timedelta(hours=1), timedelta(days=1)
LATE = timedelta(minutes=5)  # When the hourly work runs.
MONDAY = date(2026, 12, 28)
NEXT = MONDAY + 7 * DAY
CENT = D("0.01")
CLEAN = {"new_on_coinbase": False, "binance_notice": False, "removal_notice": False}
UNKNOWN_LOSS = "Today's loss cannot be worked out, so nothing is bought."
VERSIONS = {"scanner": "SCANNER_V1-aaa", "judge_lead": "JUDGE_V1-bbb",
            "judge_second": "JUDGE_V1-ccc"}


def ny(day, hour, minute=5):
    """A New York time on a calendar day."""
    return datetime.combine(day, time(hour, minute), NEW_YORK).astimezone(UTC)


def floor(at):
    return at.replace(minute=0)


class Still(FakeMarket):
    """Every coin costs 100 dollars all day, except where a test says otherwise."""

    def __init__(self, clock):
        super().__init__(clock)
        self.levels = []

    def level(self, coin, at, price):
        """From ``at`` on, every candle of ``coin`` is flat at ``price``."""
        self.levels.append((coin, at, D(str(price))))

    def _bar(self, coin, at):
        if (coin, at) in self.dropped:
            return None
        if (coin, at) in self.replaced:
            return self.replaced[coin, at]
        price = next((price for c, since, price in reversed(self.levels)
                      if c == coin and at >= since), D(100))
        return HourBar(at, price, price, price, price)


class Scene:
    """A ledger, a market and the records that the morning would have written.

    SOL costs 100. The ordinary idea buys up to 101, with the exit at 92 and the target at 120, and
    passes every gate. Every coin costs 0.3% a side.
    """

    def __init__(self, store=None, market=None, first=MONDAY):
        self.clock = Clock(ny(first, 6))
        self.market = market or Still(self.clock)
        self.market.clock = self.clock
        self.store = store or MemoryStore()
        self.schedules = {}  # coin -> days of its large unlocks. Read just now.
        self.read_at = None
        self.put("LOOP_START", "loop:start", {"start_cash": "100000", "rehearsal": True})

    @property
    def now(self):
        return self.clock.now()

    def put(self, kind, key, body):
        assert self.store.put(kind, key, body, self.now), key

    # --- The hour -----------------------------------------------------------------------------
    def unlocks(self):
        coins = {coin: {"error": None, "unlocks": [
            {"day": str(day), "share": 0.2} for day in self.schedules.get(coin, ())]}
            for coin in COINS}
        return UnlockBook.from_records([{"_at": self.read_at or self.now, "coins": coins}], {},
                                       self.now)

    def hour(self, at=None):
        """Run the hour of ``at``, without the hours before it."""
        self.clock.set(at or self.now)
        return run_hour(self.store, self.market, self.unlocks(), self.now)

    def until(self, at):
        """Run every hour after this one, each at five past, up to ``at``."""
        got = None
        while floor(self.now) + HOUR + LATE <= at:
            got = self.hour(floor(self.now) + HOUR + LATE)
        return got

    # --- What the morning records -------------------------------------------------------------
    def morning(self, day=MONDAY, value=True, **changes):
        self.until(ny(day, 7))
        self.clock.set(max(self.now, ny(day, 7, 6)))
        coins = {coin: {"dvol30": 200e6} for coin in COINS}
        for coin, change in changes.pop("coins", {}).items():
            coins[coin] = {**coins[coin], **change}
        self.put("LOOP_FACTS", f"loop:{day}:facts", facts_sheet(day, coins=coins, **changes))
        if value:
            self.put("LOOP_VALUE", f"loop:{day}:value",
                     account(self.store, self.market, self.now))

    def judges(self, result="PASS"):
        """Both judges are set up and have finished their mistake test."""
        self.seats()
        self.practice(result)

    def seats(self):
        for seat, version in VERSIONS.items():
            self.put("LOOP_SEAT", f"loop:seat:{seat}:1", {
                "seat": seat, "version": version, "n": 1, "how": "first", "day": MONDAY})

    def practice(self, result="PASS"):
        for seat in JUDGES:
            for n in range(1, PRACTICE_PAIRS + 1):
                for memo in "ab":
                    planted = memo == "a"
                    key = f"loop:practice:{n}:{memo}:{seat}:{VERSIONS[seat]}"
                    self.put("LOOP_PRACTICE_ANSWER", key, {
                        "n": n, "memo": memo, "seat": seat, "version": VERSIONS[seat],
                        "answer": "reject", "errors": [],
                        "caught": result == "PASS" if planted else None,
                        "false_alarm": None if planted else False})

    def ideas(self, *ideas, day=MONDAY, at=None):
        """The memo of ``day`` with these ideas, both judges' answers and the decisions."""
        if at:
            self.until(at)
            self.clock.set(at)
        entries = [idea_entry(day, **idea) for idea in ideas]
        self.put("LOOP_MEMO", f"loop:{day}:memo", {
            "arm": "plain-1", "reasons": ["It is Monday."], "view": "-", "no_trade_reason": None,
            "ideas": [entry for entry, _ in entries]})
        for entry, said in entries:
            self.decide(entry, **said)
        return [entry["idea_id"] for entry, _ in entries]

    def decide(self, entry, lead, second, chances, waits, gates):
        idea_id, answers = entry["idea_id"], dict(zip(JUDGES, (lead, second), strict=True))
        for (seat, answer), chance in zip(answers.items(), chances, strict=True):
            if answer:
                self.put("LOOP_VERDICT", f"loop:idea:{idea_id}:judge:{seat}", {
                    "idea_id": idea_id, "seat": seat, "version": VERSIONS[seat],
                    "answer": answer, "chance": chance, "errors": [], "missing_evidence": "-",
                    "questions": CLEAN, "reasons": "-", "wait": waits.get(seat)})
        said = list(answers.values())
        result = next((told for told in ("reject", "wait") if told in said),
                      "not_judged" if None in said else "fund")
        self.put("LOOP_DECISION", f"loop:idea:{idea_id}:decision", {
            "idea_id": idea_id, "coin": entry["draft"]["coin"], "kind": entry["draft"]["kind"],
            "result": result, "answers": answers, "expected_gain": None,
            "steady_coin": entry["draft"]["coin"] in ("BTC", "ETH"),
            "gates": [{"name": name, "ok": False, "reason": "-"} for name in gates]})

    def forecast(self, *ideas, day=MONDAY, arm="plain-1", broken=True):
        """An official forecast that calls these ideas broken, or says that they are not."""
        self.put("LOOP_FORECAST", f"loop:{day}:forecast:{arm}", {
            "arm": arm, "forecasts": {}, "lessons_shown": [], "open_ideas": [
                {"idea_id": idea_id, "broken": broken, "condition": "The estate sells more.",
                 "fact": None, "url": "https://example.org/a"} for idea_id in ideas]})

    def bought(self, *ideas, day=MONDAY):
        """A morning whose ideas were all bought at 09:00."""
        self.judges()
        self.morning(day)
        out = self.ideas(*(ideas or [{}]), day=day, at=ny(day, 8, 40))
        got = self.hour(ny(day, 9))
        assert [fill.idea_id for fill in self.fills()] == out and got["problems"] == []
        return out

    # --- What was recorded --------------------------------------------------------------------
    def fills(self, side=None):
        return [fill for fill in map(from_record, self.store.all("LOOP_FILL"))
                if side in (None, fill.side)]

    def sold(self):
        """The only sale so far."""
        (fill,) = self.fills("sell")
        return fill

    def result(self, idea_id):
        return self.store.get(f"loop:idea:{idea_id}:followed")

    def yes(self):
        """The owner says yes to the only open request."""
        (request,) = open_asks(self.store, self.now)
        assert record_answer(self.store, request["ask_id"], True, self.now)


def idea_entry(day, coin="SOL", kind="strength", entry_max="101", exit_price="92", target="120",
               hold_days=12, lead="fund", second="fund", chances=(0.6, 0.6), waits=None, gates=(),
               problems=(), back_again=None):
    draft = {"coin": coin, "kind": kind, "entry_max": entry_max, "exit_price": exit_price,
             "target": target, "hold_days": hold_days, "chance": 0.7,
             "view": "The seller has sold [[sold]] of its coins.",
             "breaks_if": ["The seller buys back [[sold]].", "The reading falls below 50%."],
             "figures": [{"id": "sold", "label": "Sold", "value": "82%", "fact": None,
                          "url": "https://example.org/a"}]}
    entry = {"idea_id": f"{day}-{coin}", "draft": draft, "problems": list(problems),
             "judged": not problems, "back_again": back_again}
    return entry, {"lead": lead, "second": second, "chances": chances, "waits": waits or {},
                   "gates": gates}


def near(text, amount):
    """The same to the cent."""
    return abs(D(text) - D(str(amount))) < CENT


@pytest.fixture
def scene():
    return Scene()


# --- One hour, once ---------------------------------------------------------------------------


def test_a_quiet_hour_is_recorded_once_and_then_only_read_back(scene):
    got = scene.hour(ny(MONDAY, 7))
    assert got == {"hour": "2026-12-28T12:00:00+00:00", "problems": [], "waiting": {},
                   "no_price": [], "no_candle": [], "value": "100000", "steady_gain": "0",
                   "ideas_gain": "0"}
    scene.market.down = True  # Nothing is read for an hour that is done.
    assert scene.hour(ny(MONDAY, 7, 59)) == got
    assert [r["_key"] for r in scene.store.all("LOOP_HOUR")] == ["loop:hour:2026-12-28T12"]


def test_with_coinbase_down_nothing_is_recorded_and_the_hour_is_still_to_do(scene):
    (idea,) = scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, 100, 90, 95)
    scene.market.down = True
    before = len(scene.store.all("LOOP_HOUR"))
    with pytest.raises(MarketDown):
        scene.hour(ny(MONDAY, 10))
    assert len(scene.store.all("LOOP_HOUR")) == before and scene.fills("sell") == []
    scene.market.down = False
    scene.hour(ny(MONDAY, 10, 6))
    assert (scene.sold().idea_id, scene.sold().price) == (idea, D(92))


def test_no_price_is_read_while_the_ledger_is_locked():
    class Watched(MemoryStore):
        locked = False

        @contextmanager
        def transaction(self):
            with super().transaction() as tx:
                self.locked = True
                try:
                    yield tx
                finally:
                    self.locked = False

    class Wary(Still):
        def _check(self):
            assert not store.locked
            self.reads = getattr(self, "reads", 0) + 1

    store = Watched()
    scene = Scene(store, Wary(Clock()))
    scene.bought()
    trade_steady(store, scene.market, MONDAY, scene.now)
    account(store, scene.market, scene.now)
    assert scene.market.reads > 5


def test_a_second_run_that_finishes_first_is_not_repeated(scene):
    """Both read the same prices, and only one of them trades."""
    scene.judges()
    scene.morning(coins={"BTC": {"reading": 0.5}, "ETH": {"reading": 0.5}})
    scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.clock.set(ny(MONDAY, 9))
    read, inner = scene.market.hour_open, []

    def meanwhile(coin, at):
        if not inner:
            inner.append(None)
            inner.append(run_hour(scene.store, scene.market, scene.unlocks(), scene.now))
            inner.append(trade_steady(scene.store, scene.market, MONDAY, scene.now))
        return read(coin, at)

    scene.market.hour_open = meanwhile
    assert run_hour(scene.store, scene.market, scene.unlocks(), scene.now) == inner[1]
    assert trade_steady(scene.store, scene.market, MONDAY, scene.now) == inner[2]
    assert [fill.fill_id for fill in scene.fills()] == [
        "2026-12-28-SOL:buy", "2026-12-28:steady:BTC", "2026-12-28:steady:ETH"]


def test_an_idea_decided_while_the_prices_are_read_waits_for_the_next_hour(scene):
    scene.bought({"coin": "LTC"})
    scene.until(ny(MONDAY + DAY, 8))
    read = scene.market.hour_open

    def meanwhile(coin, at):
        if scene.store.get(f"loop:{MONDAY + DAY}:memo") is None:
            scene.ideas({}, {"coin": "ADA", "second": "wait", "waits": {
                "judge_second": {"kind": "at_or_below", "value": "95"}}}, day=MONDAY + DAY)
        return read(coin, at)

    scene.clock.set(ny(MONDAY + DAY, 9))
    scene.market.hour_open = meanwhile
    got = scene.hour()
    assert got["problems"] == got["no_price"] == []
    assert got["waiting"] == {f"{MONDAY + DAY}-SOL": "It was approved after this hour began."}
    assert len(scene.fills()) == 1 and scene.store.all("LOOP_FOLLOWED") == []


def finish_first(scene, step):
    """Another run finishes ``step`` while this one reads its prices, and then they fall."""
    read, begun = scene.market.hour_open, []

    def meanwhile(coin, at):
        if not begun:
            begun.append(True)
            step()
            crash(scene, scene.now, 50)
        return read(coin, at)

    scene.market.hour_open = meanwhile


def test_an_hour_that_another_run_finished_meanwhile_is_only_read(scene):
    with_steady(scene)
    scene.clock.set(ny(MONDAY, 9))
    done = []
    finish_first(scene, lambda: done.append((scene.hour(), len(scene.store._rows))))
    assert (scene.hour(), len(scene.store._rows)) == done[0]


def test_a_steady_trade_that_another_run_finished_meanwhile_is_only_read(scene):
    scene.morning(coins={"BTC": {"reading": 1.0}, "ETH": {"reading": 1.0}})
    scene.until(ny(MONDAY, 8))
    scene.clock.set(ny(MONDAY, 8, 6))

    def trade():
        return trade_steady(scene.store, scene.market, MONDAY, scene.now)

    done = []
    finish_first(scene, lambda: done.append((trade(), len(scene.store._rows))))
    assert (trade(), len(scene.store._rows)) == done[0]
    assert len(scene.fills()) == 2


def busy_hour(store=None):
    """The scene just before an hour in which nearly everything happens."""
    scene, tuesday = Scene(store), MONDAY + DAY
    scene.bought({}, {"coin": "ADA"}, {"coin": "XRP"})
    scene.morning(tuesday, coins={"BTC": {"reading": 1.0}, "ETH": {"reading": 1.0}})
    eight = floor(ny(tuesday, 8))
    scene.market.level("LTC", eight, 102)
    scene.market.level("LTC", eight + HOUR, 100)
    scene.ideas({"coin": "LTC"}, {"coin": "UNI", "lead": "wait", "waits": {
        "judge_lead": {"kind": "at_or_below", "value": "50"}}}, day=tuesday, at=ny(tuesday, 7, 50))
    with_steady(scene, tuesday)
    for coin in ("SOL", "ADA", "XRP", "UNI", "BTC", "ETH"):
        scene.market.set_hour(coin, eight, 100, 100, 15, 15)
        scene.market.level(coin, eight + HOUR, 15)
    scene.market.drop_hour("ADA", eight)  # Closed by the 3% limit instead of its exit.
    scene.clock.set(ny(tuesday, 9))
    return scene


def test_a_crash_after_any_write_loses_nothing_and_repeats_nothing(monkeypatch):
    whole = busy_hour()
    before = len(whole.store._rows)
    whole.hour()
    writes = len(whole.store._rows) - before
    # Three ideas and both steady coins sold, both limits, two pauses with their requests, the wait
    # that was met, three results and the hour itself.
    assert writes == 16 and len(whole.store.all("LOOP_FOLLOWED")) == 3
    assert list(whole.hour()["waiting"]) == [f"{MONDAY + DAY}-LTC"]
    for fatal in range(1, writes + 1):
        scene = busy_hour()
        put, count = MemoryStore._Transaction.put, []

        def failing(self, *args, put=put, count=count, fatal=fatal):
            count.append(None)
            if len(count) == fatal:
                raise KeyboardInterrupt
            return put(self, *args)

        with monkeypatch.context() as patch:
            patch.setattr(MemoryStore._Transaction, "put", failing)
            with pytest.raises(KeyboardInterrupt):
                scene.hour()
        assert len(scene.store._rows) == before
        scene.hour()
        assert scene.store._rows == whole.store._rows


# --- Buying -----------------------------------------------------------------------------------


def test_an_approved_idea_is_bought_at_the_next_hour(scene):
    scene.judges()
    scene.morning()
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 1))
    got = scene.hour(ny(MONDAY, 8, 5))
    assert got["ideas_gain"] == "0" and got["problems"] == []
    assert got["waiting"] == {idea: "It was approved after this hour began."}
    got = scene.hour(ny(MONDAY, 9))
    (fill,) = scene.fills()
    assert fill == Fill(f"{idea}:buy", "ideas", "SOL", "buy", D(25), D(100), D("7.5"),
                        floor(ny(MONDAY, 9)), idea, fill.reason)
    assert near(got["value"], "99992.50") and near(got["ideas_gain"], "-7.50")
    assert got["problems"] == [] and got["waiting"] == {}
    scene.until(ny(MONDAY, 23))
    assert len(scene.fills()) == 1


def test_a_far_exit_makes_the_trade_smaller(scene):
    scene.judges()
    scene.morning()
    scene.ideas({"exit_price": "80", "target": "160"}, at=ny(MONDAY, 8, 40))
    scene.hour(ny(MONDAY, 9))
    (fill,) = scene.fills()
    lost = fill.qty * fill.price + fill.cost - fill.qty * 80 * (1 - D("0.003"))
    assert lost <= 250 and near(lost, 250)


def test_it_waits_for_a_price_worth_paying_until_the_next_morning(scene):
    scene.judges()
    scene.morning()
    scene.market.level("SOL", floor(ny(MONDAY, 8)), 102)
    scene.market.level("SOL", floor(ny(MONDAY, 14)), 101)
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    got = scene.until(ny(MONDAY, 13))
    assert got["problems"] == [] and scene.fills() == []
    assert got["waiting"] == {
        idea: "The price, 102, is above the highest price worth paying, 101."}
    assert scene.hour(ny(MONDAY, 14))["waiting"] == {}
    assert [(fill.price, fill.at) for fill in scene.fills()] == [
        (D(101), floor(ny(MONDAY, 14)))]


def test_an_approval_ends_with_the_next_morning_and_that_is_told_once(scene):
    scene.judges()
    scene.morning()
    scene.market.level("SOL", floor(ny(MONDAY, 8)), 102)
    scene.market.level("SOL", run_time(MONDAY + DAY), 100)
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    got = scene.until(ny(MONDAY + DAY, 6))
    assert list(got["waiting"]) == [idea] and got["problems"] == []
    got = scene.hour(ny(MONDAY + DAY, 7))
    assert got["waiting"] == {} and got["problems"] == [
        "SOL was approved and was not bought. The approval ended with the next morning. The last "
        "reason: The price, 102, is above the highest price worth paying, 101."]
    assert scene.fills() == [] and scene.result(idea) is None
    got = scene.hour(ny(MONDAY + DAY, 8))
    assert got["waiting"] == {} and got["problems"] == []
    assert scene.fills() == [] and scene.result(idea)["status"] == "NEVER_BOUGHT"


def test_an_approval_that_no_hour_could_use_is_told_too(scene):
    scene.judges()
    scene.morning()
    scene.until(ny(MONDAY + DAY, 6))
    scene.ideas({}, at=ny(MONDAY + DAY, 6, 20))
    got = scene.hour(ny(MONDAY + DAY, 7))
    assert got["problems"] == [
        "SOL was approved and was not bought. The approval ended with the next morning."]
    assert scene.hour(ny(MONDAY + DAY, 8))["problems"] == [] and scene.fills() == []


@pytest.mark.parametrize("said", [
    {"lead": "reject"}, {"second": "wait", "waits": {
        "judge_second": {"kind": "at_or_above", "value": "105"}}}, {"second": None}])
def test_one_judge_is_not_enough(scene, said):
    scene.judges()
    scene.morning()
    scene.ideas(said, at=ny(MONDAY, 8, 40))
    got = scene.hour(ny(MONDAY, 9))
    assert got["problems"] == [] and got["waiting"] == {} and scene.fills() == []


def test_no_money_before_both_judges_passed_their_test(scene):
    scene.judges(result="FAIL")
    scene.morning()
    (idea,) = scene.ideas({"gates": ["judges_tested"]}, at=ny(MONDAY, 8, 40))
    got = scene.hour(ny(MONDAY, 9))
    assert got["waiting"] == {idea: "The judges have not both passed the mistake test."}
    assert got["problems"] == [] and scene.fills() == []


def test_bitcoin_ideas_are_followed_without_money(scene):
    scene.judges()
    scene.morning()
    (idea,) = scene.ideas({"coin": "BTC", "gates": ["followed_only"]}, at=ny(MONDAY, 8, 40))
    scene.market.set_hour("BTC", floor(ny(MONDAY, 9)), 100, 121, 100, 121)
    for hour in (9, 10):  # It never waits for money, so there is nothing to tell when it ends.
        got = scene.hour(ny(MONDAY, hour))
        assert got["problems"] == [] and got["waiting"] == {} and scene.fills() == []
    assert scene.result(idea)["status"] == "TARGET_HIT"


def test_every_gate_is_checked_again_and_not_taken_from_the_decision(scene):
    """At the decision a limit stopped ADA and nothing stopped SOL. Now it is the other way."""
    scene.judges()
    scene.morning()
    sol, _ = scene.ideas({"kind": "event"}, {"coin": "ADA", "gates": ["day_limit"]},
                         at=ny(MONDAY, 8, 40))
    add_pause(scene.store, "type:event", "It lost too much.", scene.now)
    got = scene.hour(ny(MONDAY, 9))
    assert got["waiting"] == {sol: "It lost too much."} and got["problems"] == []
    assert [fill.coin for fill in scene.fills()] == ["ADA"]


def test_the_gain_is_worked_out_from_the_price_of_the_hour(scene):
    """The target is 108 and the exit 92, at a chance of 60%. At 100 the gain is 1.60%, and 1.20%
    is needed. At 101, still a price worth paying, it is 0.6 of 101."""
    scene.judges()
    scene.morning()
    _, ada = scene.ideas({"target": "108"}, {"coin": "ADA", "target": "108"},
                         at=ny(MONDAY, 8, 40))
    scene.market.level("ADA", floor(ny(MONDAY, 9)), 101)
    assert scene.hour(ny(MONDAY, 9))["waiting"] == {
        ada: "The expected gain is 0.59% and at least 1.20% is needed."}
    assert [fill.coin for fill in scene.fills()] == ["SOL"]


@pytest.mark.parametrize(("release", "told"), [
    (0, "The idea was written on the day of an inflation release"),
    (1, "Today is an inflation release"), (2, None)])
def test_releases_of_both_days_of_an_approval_count(scene, release, told):
    """The price is worth paying from midnight on. The idea is from Monday, and it is Tuesday."""
    scene.judges()
    scene.morning(calendar={"event_today": release == 0, "next_14_days": [
        {"date": str(MONDAY + release * DAY), "name": "CPI"}]})
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.market.level("SOL", floor(ny(MONDAY, 9)), 105)
    midnight = floor(ny(MONDAY + DAY, 0))
    scene.market.level("SOL", midnight, 100)
    scene.until(ny(MONDAY, 23))
    assert scene.fills() == []
    got = scene.hour(ny(MONDAY + DAY, 0))
    scene.until(ny(MONDAY + DAY, 9))
    assert [fill.at for fill in scene.fills()] == ([] if told else [midnight])
    assert got["waiting"][idea].startswith(told) if told else got["waiting"] == {}


def test_the_best_idea_goes_first_when_places_are_short(scene):
    scene.bought({"coin": "LTC"})
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    # The lower of the two chances counts, so ADA is the weakest.
    ids = scene.ideas({"coin": "ADA", "chances": (0.95, 0.5)}, {"chances": (0.7, 0.8)},
                      {"coin": "XRP", "chances": (0.6, 0.6)}, day=tuesday, at=ny(tuesday, 8, 40))
    got = scene.hour(ny(tuesday, 9))
    assert [fill.idea_id for fill in scene.fills("buy")][1:] == [ids[1], ids[2]]
    assert got["waiting"] == {ids[0]: "3 ideas are already open."} and got["problems"] == []


def full_book(scene, *ideas):
    """Tuesday at 09:00. Three trades are open, and the new ideas have to wait."""
    scene.bought({"coin": "LTC"}, {"coin": "XRP"}, {"coin": "UNI"})
    tuesday = MONDAY + DAY
    scene.morning(tuesday)
    ids = scene.ideas(*(ideas or [{}]), day=tuesday, at=ny(tuesday, 8, 40))
    assert scene.hour(ny(tuesday, 9))["waiting"] == dict.fromkeys(ids, "3 ideas are already open.")
    return ids


def leaves(scene, coin, hour):
    """The trade in ``coin`` reaches its target, so its place is free at ``hour`` on Tuesday."""
    scene.market.set_hour(coin, floor(ny(MONDAY + DAY, hour)) - HOUR, 100, 121, 100, 100)


def test_a_place_that_comes_free_is_used_at_the_price_of_that_hour(scene):
    """The trade starts later than the plan, so both end differently. Its size, its holding time
    and its price are its own. Its exit and its target are those of the memo."""
    tuesday = MONDAY + DAY
    (idea,) = full_book(scene, {"hold_days": 1})
    leaves(scene, "LTC", 12)
    scene.market.level("SOL", floor(ny(tuesday, 12)), 98)
    assert list(scene.until(ny(tuesday, 11))["waiting"]) == [idea]
    got = scene.hour(ny(tuesday, 12))
    assert got["waiting"] == {} and got["problems"] == []
    buy = scene.fills()[-1]
    assert (buy.idea_id, buy.price, buy.at) == (idea, D(98), floor(ny(tuesday, 12)))
    assert near(buy.qty * 98, D(got["value"]) * D("0.025") + buy.cost * D("0.025"))
    scene.until(ny(tuesday + DAY, 9))  # The plan is over: it began at 09:00.
    assert scene.result(idea)["bought_at"] == floor(ny(tuesday, 9)).isoformat()
    assert (scene.result(idea)["bought_price"], scene.result(idea)["status"]) == ("100", "TIME_UP")
    assert idea in book(scene.store).open_ideas()
    scene.until(ny(tuesday + DAY, 12))
    assert (scene.fills()[-1].side, scene.fills()[-1].at) == ("sell", floor(ny(tuesday + DAY, 12)))


def test_the_best_of_the_waiting_ideas_gets_the_place(scene):
    good, best = full_book(scene, {"chances": (0.6, 0.6)}, {"coin": "ADA", "chances": (0.7, 0.7)})
    leaves(scene, "LTC", 11)
    got = scene.until(ny(MONDAY + DAY, 11))
    assert scene.fills()[-1].idea_id == best
    assert got["waiting"] == {good: "3 ideas are already open."}


def test_a_second_idea_for_a_coin_waits_until_the_first_trade_is_sold(scene):
    first, *_ = scene.bought({}, {"coin": "ADA"})
    tuesday = MONDAY + DAY
    scene.morning(tuesday)
    (second,) = scene.ideas({}, day=tuesday, at=ny(tuesday, 8, 40))
    assert scene.until(ny(tuesday, 10))["waiting"] == {second: "An idea in SOL is already open."}
    scene.schedules = {"SOL": [tuesday + 7 * DAY]}  # Sells the first one. The sheet is older.
    scene.hour(ny(tuesday, 11))
    assert [(fill.idea_id, fill.side) for fill in scene.fills()[-2:]] == [
        (first, "sell"), (second, "buy")]


@pytest.mark.parametrize(("low", "high", "status", "told"), [
    (92, 100, "EXIT_HIT", "The price reached the exit price first."),
    (100, 120, "TARGET_HIT", "The price reached the target first.")])
def test_an_approval_ends_when_the_plan_is_over(scene, low, high, status, told):
    """There is a place from 11:00 on, and the price is worth paying. But by its own plan the idea
    was bought at 09:00 and has been sold since."""
    tuesday = MONDAY + DAY
    (idea,) = full_book(scene)
    leaves(scene, "LTC", 11)
    scene.market.set_hour("SOL", floor(ny(tuesday, 10)), 100, high, low, 100)
    got = scene.until(ny(tuesday, 11))
    assert got["waiting"] == {} and got["problems"] == [
        f"SOL was approved and was not bought. {told} The last reason: 3 ideas are already open."]
    assert scene.result(idea)["status"] == status
    assert scene.until(ny(tuesday, 20))["problems"] == []
    assert idea not in {fill.idea_id for fill in scene.fills()}


@pytest.mark.parametrize("before", [103, 100])
def test_one_price_at_the_exit_ends_an_idea_that_was_not_bought(scene, before):
    """Whether by its plan it still waits for its price or is bought already. It ends in that hour,
    and stays so when the price is back and even when that candle is gone."""
    tuesday = MONDAY + DAY
    scene.market.level("SOL", floor(ny(tuesday, 9)), before)
    scene.bought({"coin": "LTC"}, {"coin": "XRP"}, {"coin": "UNI"})
    scene.morning(tuesday)
    (idea,) = scene.ideas({}, day=tuesday, at=ny(tuesday, 8, 40))
    leaves(scene, "LTC", 12)
    scene.market.set_hour("SOL", floor(ny(tuesday, 11)), 92, 100, 92, 100)
    scene.market.level("SOL", floor(ny(tuesday, 12)), 100)
    assert list(scene.until(ny(tuesday, 10))["waiting"]) == [idea]
    got = scene.hour(ny(tuesday, 11))
    (told,) = got["problems"]
    assert "The price reached the exit price first. The last reason: " in told
    assert got["waiting"] == {}
    scene.market.drop_hour("SOL", floor(ny(tuesday, 11)))
    got = scene.hour(ny(tuesday, 12))
    assert got["problems"] == [] and got["waiting"] == {}
    assert idea not in {fill.idea_id for fill in scene.fills()}


def test_a_price_at_the_exit_from_before_the_decision_does_not_end_the_approval(scene):
    scene.judges()
    scene.morning()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 8)), 90, 100, 90, 100)
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 3))
    assert list(scene.hour(ny(MONDAY, 8))["waiting"]) == [idea]
    scene.hour(ny(MONDAY, 9))
    assert [fill.at for fill in scene.fills()] == [floor(ny(MONDAY, 9))]


def test_after_an_outage_an_idea_is_bought_at_the_price_of_the_running_hour(scene):
    """By its plan it was bought at 09:00. The money starts at 11:00."""
    scene.judges()
    scene.morning()
    scene.hour(ny(MONDAY, 8))
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.market.level("SOL", floor(ny(MONDAY, 11)), 101)
    got = scene.hour(ny(MONDAY, 11))
    assert got["problems"] == ["The hourly checks did not run for 2 hours before this one."]
    assert [(fill.idea_id, fill.price, fill.at) for fill in scene.fills()] == [
        (idea, D(101), floor(ny(MONDAY, 11)))]
    scene.market.set_hour("SOL", floor(ny(MONDAY, 11)), 101, 120, 101, 118)
    scene.hour(ny(MONDAY, 12))
    assert scene.sold().price == D(120)
    assert (scene.result(idea)["bought_at"], scene.result(idea)["bought_price"]) == (
        floor(ny(MONDAY, 9)).isoformat(), "100")


@pytest.mark.parametrize("seen", [True, False])
def test_an_approval_that_ended_in_an_outage_is_told_once(scene, seen):
    """With ``seen`` it was already waiting for a lower price when the checks stopped."""
    scene.judges()
    scene.morning()
    scene.hour(ny(MONDAY, 8))
    scene.market.level("SOL", floor(ny(MONDAY, 9)), 102)
    scene.market.level("SOL", floor(ny(MONDAY, 10)), 100)
    scene.ideas({}, at=ny(MONDAY, 8, 40))
    if seen:
        assert len(scene.hour(ny(MONDAY, 9))["waiting"]) == 1
    _, told = scene.hour(ny(MONDAY + DAY, 9))["problems"]
    assert told.startswith("SOL was approved and was not bought. The approval ended with the next")
    assert ("The price, 102, is above" in told) == seen
    assert scene.hour(ny(MONDAY + DAY, 10))["problems"] == [] and scene.fills() == []


def test_no_candle_means_no_buy_this_hour(scene):
    scene.judges()
    scene.morning()
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.market.drop_hour("SOL", floor(ny(MONDAY, 9)))
    got = scene.hour(ny(MONDAY, 9))
    assert got["waiting"] == {idea: "There is no price for this hour."}
    assert got["problems"] == [] and scene.fills() == []
    assert scene.hour(ny(MONDAY, 10))["waiting"] == {}
    assert scene.fills()[0].at == floor(ny(MONDAY, 10))


@pytest.mark.parametrize(("late", "bought"), [("100", True), ("102", True), ("92", False)])
def test_a_candle_that_comes_late_decides_the_plan_and_not_the_price(scene, late, bought):
    """The candle of 09:00 is there only at 10:00. By then its price cannot be traded at any more,
    but if it was at the exit, the idea was wrong."""
    scene.judges()
    scene.morning()
    nine = floor(ny(MONDAY, 9))
    scene.market.set_hour("SOL", nine, late, late, late, late)
    scene.market.drop_hour("SOL", nine)
    scene.market.level("SOL", nine + HOUR, 101)
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.hour(ny(MONDAY, 9))
    scene.market.dropped.clear()
    scene.hour(ny(MONDAY, 10))
    assert [(fill.price, fill.at) for fill in scene.fills()] == [(D(101), nine + HOUR)] * bought
    scene.market.set_hour("SOL", nine + HOUR, 101, 120, 101, 118)
    scene.hour(ny(MONDAY, 11))
    assert (scene.result(idea)["status"], scene.result(idea)["bought_price"]) == {
        "100": ("TARGET_HIT", "100"), "102": ("TARGET_HIT", "101"), "92": ("NEVER_BOUGHT", None)}[
        late]


def test_the_hour_names_the_coins_without_a_price_or_a_finished_candle(scene):
    scene.bought({}, {"coin": "ADA"}, {"coin": "XRP"})
    ten = floor(ny(MONDAY, 10))
    scene.market.drop_hour("SOL", ten)
    scene.market.drop_hour("LTC", ten)  # Nothing needs LTC.
    scene.market.drop_hour("ADA", ten - HOUR)
    got = scene.hour(ny(MONDAY, 10))
    assert (got["no_price"], got["no_candle"]) == (["SOL"], ["ADA"])
    got = scene.hour(ny(MONDAY, 11))
    assert (got["no_price"], got["no_candle"]) == ([], ["SOL"])


def test_an_idea_that_was_bought_and_sold_is_not_bought_again(scene):
    """An unlock that was announced since the morning sheet sells it. Every gate would still
    pass, and by its own plan the idea is open."""
    (idea,) = scene.bought()
    scene.schedules = {"SOL": [MONDAY + 7 * DAY]}
    scene.hour(ny(MONDAY, 10))
    assert scene.sold().idea_id == idea
    scene.schedules = {}
    got = scene.until(ny(MONDAY + DAY, 8))
    assert len(scene.fills()) == 2 and got["problems"] == [] and got["waiting"] == {}
    assert all(not record["waiting"] for record in scene.store.all("LOOP_HOUR")[-20:])


def test_an_idea_with_any_trade_is_done(scene):
    """However its trades came into the ledger."""
    scene.judges()
    scene.morning()
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    other = Book(D(100_000))
    for fill in (other.buy("ideas", "SOL", D(100), D(100), D(0), floor(scene.now), idea, "-"),
                 other.sell("ideas", "SOL", D(1), D(100), D(0), floor(scene.now), idea, "-")):
        scene.put("LOOP_FILL", f"loop:fill:{fill.fill_id}", to_record(fill))
    got = scene.hour(ny(MONDAY, 9))
    assert len(scene.fills()) == 2 and got["waiting"] == {} and got["problems"] == []


@pytest.mark.parametrize("known_at", [0, 1])
def test_what_came_after_the_hour_began_does_not_buy_at_its_price(scene, known_at):
    """The owner ends a pause at 11:00 or one minute later, and the check of 11:00 comes after."""
    scene.judges()
    scene.morning()
    add_pause(scene.store, "ideas", "The ideas lost too much.", scene.now)
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    assert scene.until(ny(MONDAY, 10))["waiting"] == {idea: "The ideas lost too much."}
    scene.clock.set(ny(MONDAY, 11, known_at))
    scene.yes()
    scene.hour(ny(MONDAY, 11))
    scene.hour(ny(MONDAY, 12))
    assert [fill.at for fill in scene.fills()] == [floor(ny(MONDAY, 11 + known_at))]


def test_a_yes_to_growing_after_the_hour_began_does_not_change_its_size(scene):
    scene.judges()
    scene.morning()
    scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.clock.set(ny(MONDAY, 9, 1))
    asked = ask(scene.store, "grow", {"scanner": 1}, "Grow?", scene.now)
    scene.put("LOOP_ANSWER", f"loop:ask:{asked}:answer", {"ask_id": asked, "yes": True})
    scene.hour(ny(MONDAY, 9))
    assert near(scene.fills()[0].qty * 100, 2500)


def test_judges_that_pass_after_the_hour_began_count_from_the_next_one(scene):
    scene.seats()
    scene.morning()
    (idea,) = scene.ideas({"gates": ["judges_tested"]}, at=ny(MONDAY, 8, 40))
    scene.clock.set(ny(MONDAY, 9, 1))
    scene.practice()
    assert scene.hour(ny(MONDAY, 9))["waiting"] == {
        idea: "The judges have not both passed the mistake test."}
    scene.hour(ny(MONDAY, 10))
    assert [fill.at for fill in scene.fills()] == [floor(ny(MONDAY, 10))]


def test_a_tested_judge_that_takes_over_after_the_hour_began_counts_from_the_next_one(scene):
    scene.judges()
    seat = {"seat": "judge_lead", "how": "first", "day": MONDAY}
    scene.put("LOOP_SEAT", "loop:seat:judge_lead:2", seat | {"version": "untested", "n": 2})
    scene.morning()
    (idea,) = scene.ideas({"gates": ["judges_tested"]}, at=ny(MONDAY, 8, 40))
    scene.clock.set(ny(MONDAY, 9, 1))
    scene.put("LOOP_SEAT", "loop:seat:judge_lead:3",
              seat | {"version": VERSIONS["judge_lead"], "n": 3})
    assert scene.hour(ny(MONDAY, 9))["waiting"] == {
        idea: "The judges have not both passed the mistake test."}
    scene.hour(ny(MONDAY, 10))
    assert [fill.at for fill in scene.fills()] == [floor(ny(MONDAY, 10))]


def test_an_idea_is_bought_once_even_when_its_candle_is_gone_later(scene):
    """Without that candle, 10:00 looks like its first hour. The rest of the hour goes on."""
    idea, other, _ = scene.bought({}, {"coin": "ADA"}, {"coin": "XRP"})
    nine = floor(ny(MONDAY, 9))
    for coin in ("SOL", "XRP"):
        scene.market.drop_hour(coin, nine)
    scene.market.set_hour("ADA", nine, 100, 100, 91, 95)
    scene.forecast(idea)  # Sold at 10:00, before the ideas to buy are looked at.
    assert scene.hour(ny(MONDAY, 10))["problems"] == []
    assert len(scene.fills("buy")) == 3
    assert [fill.idea_id for fill in scene.fills("sell")] == [other, idea]


def test_the_size_follows_the_account(scene):
    scene.judges()
    with_steady(scene)
    scene.market.level("BTC", floor(ny(MONDAY, 9)), 200)
    scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.hour(ny(MONDAY, 9))
    assert near(scene.fills()[-1].qty * 100, D("109940") * D("0.025"))


# With the second amount, the cash covers the trade and not its cost.
@pytest.mark.parametrize("spent", [98_000, 97_213])
def test_not_enough_cash_waits_until_there_is_enough(scene, spent):
    scene.judges()
    scene.morning(value=False)
    fill = Book(D(100_000)).buy("steady", "BTC", D(spent), D(100), D("0.003"),
                                floor(scene.now), None, "-", fill_id="test")
    scene.put("LOOP_FILL", "loop:fill:test", to_record(fill))
    scene.put("LOOP_VALUE", f"loop:{MONDAY}:value",
              account(scene.store, scene.market, scene.now))
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    got = scene.hour(ny(MONDAY, 9))
    assert got["waiting"] == {idea: "There was not enough cash to buy SOL."}
    assert got["problems"] == [] and len(scene.fills()) == 1
    assert near(got["value"], 100_000 - spent * D("0.003"))
    sale = book(scene.store).sell("steady", "BTC", fill.qty, D(100), D("0.003"),
                                  floor(scene.now), None, "-", fill_id="sale")
    scene.put("LOOP_FILL", "loop:fill:sale", to_record(sale))
    assert scene.hour(ny(MONDAY, 10))["waiting"] == {}
    assert (scene.fills()[-1].idea_id, scene.fills()[-1].at) == (idea, floor(ny(MONDAY, 10)))


def test_after_a_yes_to_growing_an_idea_gets_twice_as_much(scene):
    scene.judges()
    asked = ask(scene.store, "grow", {"scanner": 1}, "Grow?", scene.now)
    scene.put("LOOP_ANSWER", f"loop:ask:{asked}:answer", {"ask_id": asked, "yes": True})
    scene.morning()
    scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.hour(ny(MONDAY, 9))
    assert near(scene.fills()[0].qty * 100, 5000)


# --- Exits, targets and holding time ----------------------------------------------------------


def test_an_exit_fills_at_the_exit_price_and_agrees_with_the_result(scene):
    (idea,) = scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, 100, 91, 95)  # The hour it was bought.
    got = scene.hour(ny(MONDAY, 10))
    sale = scene.sold()
    assert (sale.fill_id, sale.price, sale.qty, sale.at) == (
        f"{idea}:sell", D(92), D(25), floor(ny(MONDAY, 10)))
    # 2,300 back less 6.90, after 2,500 and 7.50.
    assert near(got["ideas_gain"], "-214.40") and near(got["value"], "99785.60")
    result = scene.result(idea)
    assert (result["status"], result["closed_price"]) == ("EXIT_HIT", "92")
    assert result["result"] == pytest.approx(-214.40 / (25 * 8))


def test_a_candle_that_opens_below_the_exit_fills_at_its_open(scene):
    scene.bought()
    scene.hour(ny(MONDAY, 10))
    scene.market.set_hour("SOL", floor(ny(MONDAY, 10)), 88, 93, 85, 90)
    scene.market.level("SOL", floor(ny(MONDAY, 11)), 90)
    scene.hour(ny(MONDAY, 11))
    assert scene.sold().price == D(88)


def test_a_target_fills_at_the_target(scene):
    (idea,) = scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, 130, 100, 125)
    scene.hour(ny(MONDAY, 10))
    assert scene.sold().price == D(120) and scene.result(idea)["status"] == "TARGET_HIT"


def test_the_exit_counts_when_both_were_reached_in_one_candle(scene):
    scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, 130, 92, 125)
    scene.hour(ny(MONDAY, 10))
    assert scene.sold().price == D(92) and "exit" in scene.sold().reason


@pytest.mark.parametrize(("low", "high", "price"), [
    ("92", "100", 92), ("92.01", "119.99", None), ("100", "120", 120)])
def test_touching_the_exit_or_the_target_is_enough(scene, low, high, price):
    scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, high, low, 100)
    scene.hour(ny(MONDAY, 10))
    assert [fill.price for fill in scene.fills("sell")] == ([price] if price else [])


def test_a_planned_exit_needs_no_price_at_this_hour(scene):
    scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, 100, 91, 95)
    scene.market.drop_hour("SOL", floor(ny(MONDAY, 10)))
    assert scene.hour(ny(MONDAY, 10))["problems"] == []
    assert scene.sold().price == D(92)


def test_after_an_outage_an_exit_fills_at_the_first_price(scene):
    (idea,) = scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 10)), 100, 100, 90, 95)
    scene.market.level("SOL", floor(ny(MONDAY, 11)), 97)
    got = scene.hour(ny(MONDAY, 13))
    assert (scene.sold().price, scene.sold().at) == (D(97), floor(ny(MONDAY, 13)))
    assert "not checked in time" in scene.sold().reason
    assert got["problems"] == ["The hourly checks did not run for 3 hours before this one."]
    assert scene.result(idea)["closed_price"] == "92"  # The result keeps to the plan.


def test_after_an_outage_even_the_last_candle_gives_no_price_of_its_own(scene):
    scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 12)), 100, 125, 100, 119)
    scene.market.level("SOL", floor(ny(MONDAY, 13)), 118)
    scene.hour(ny(MONDAY, 13))
    assert scene.sold().price == D(118)


def test_an_exit_missed_in_an_outage_is_not_forgotten_when_there_is_no_price_yet(scene):
    scene.bought()
    scene.market.set_hour("SOL", floor(ny(MONDAY, 10)), 100, 100, 90, 95)
    scene.market.level("SOL", floor(ny(MONDAY, 11)), 98)
    for hour in (13, 14):
        scene.market.drop_hour("SOL", floor(ny(MONDAY, hour)))
    told = "SOL has no price this hour, so its sale has to wait."
    assert told in scene.hour(ny(MONDAY, 13))["problems"]
    assert scene.hour(ny(MONDAY, 14))["problems"] == [told] and scene.fills("sell") == []
    assert scene.hour(ny(MONDAY, 15))["problems"] == []
    assert (scene.sold().price, scene.sold().at) == (D(98), floor(ny(MONDAY, 15)))


def test_a_candle_that_came_late_still_counts(scene):
    scene.bought()
    ten = floor(ny(MONDAY, 10))
    scene.market.set_hour("SOL", ten, 100, 100, 90, 95)
    scene.market.drop_hour("SOL", ten)
    scene.until(ny(MONDAY, 11))
    assert scene.fills("sell") == []
    scene.market.dropped.clear()
    scene.hour(ny(MONDAY, 12))
    assert scene.sold().price == D(100)


def test_it_is_sold_when_the_holding_time_is_over(scene):
    (idea,) = scene.bought({"hold_days": 2})
    end = floor(ny(MONDAY + 2 * DAY, 9))
    scene.market.level("SOL", end, 104)
    scene.until(ny(MONDAY + 2 * DAY, 8))
    assert scene.fills("sell") == []
    scene.hour(ny(MONDAY + 2 * DAY, 9))
    assert (scene.sold().price, scene.sold().at) == (D(104), end)
    assert "2 days" in scene.sold().reason and scene.result(idea)["status"] == "TIME_UP"


def test_the_end_of_the_holding_time_waits_for_a_price(scene):
    (idea,) = scene.bought({"hold_days": 1})
    end = floor(ny(MONDAY + DAY, 9))
    scene.market.drop_hour("SOL", end)
    scene.market.set_hour("SOL", end + HOUR, 95, 95, 90, 91)  # Its low is not an exit any more.
    scene.until(ny(MONDAY + DAY, 8))
    assert scene.hour(ny(MONDAY + DAY, 9))["problems"] == [
        "SOL has no price this hour, so its sale has to wait."]
    scene.hour(ny(MONDAY + DAY, 10))
    assert scene.sold().price == D(95) and "holding time" in scene.sold().reason
    assert D(scene.result(idea)["closed_price"]) == D(95)


def test_a_coin_that_stops_trading_is_followed_to_unknown_and_sold_when_it_can_be(scene):
    (idea,) = scene.bought({"hold_days": 1})
    end = floor(ny(MONDAY + DAY, 9))
    for hour in range(30):
        scene.market.drop_hour("SOL", end + hour * HOUR)
    scene.until(ny(MONDAY + 2 * DAY, 8))
    assert scene.result(idea) is None
    got = scene.hour(ny(MONDAY + 2 * DAY, 9))
    assert (scene.result(idea)["status"], scene.result(idea)["result"]) == ("UNKNOWN", None)
    assert (got["value"], got["ideas_gain"], got["steady_gain"]) == (None, None, "0")
    assert scene.until(ny(MONDAY + 2 * DAY, 15))["problems"] == []
    assert scene.sold().at == end + 30 * HOUR


def vanish(market, coin, since, hours=1000):
    """No candle of ``coin`` from the hour of ``since`` on."""
    for hour in range(hours):
        market.drop_hour(coin, floor(since) + hour * HOUR)


LOST = "Coinbase has had no price for SOL for 7 days, so the account counts it as lost."


def test_a_coin_without_a_price_for_seven_days_counts_as_lost(scene):
    (idea,) = scene.bought()
    vanish(scene.market, "SOL", ny(MONDAY, 13))  # Its last candle is that of 12:00.
    got = scene.until(ny(NEXT, 11))
    assert got["value"] is None and scene.fills("sell") == []
    got = scene.hour(ny(NEXT, 12))
    lost, bought = scene.sold(), scene.fills("buy")[0]
    assert (lost.idea_id, lost.qty, lost.price, lost.cost) == (idea, bought.qty, 0, 0)
    assert (lost.at, lost.reason) == (floor(ny(NEXT, 12)), LOST)
    assert (D(got["value"]), D(got["ideas_gain"])) == (D("97492.5"), D("-2507.5"))
    assert got["problems"] == [] and open_trades(scene.store) == []
    # Its place is free, and what became of the idea is still told by its own plan.
    assert scene.result(idea) is None
    scene.until(ny(MONDAY + 13 * DAY, 9))
    assert (scene.result(idea)["status"], scene.result(idea)["result"]) == ("UNKNOWN", None)
    assert len(scene.fills()) == 2


def test_without_any_candle_the_seven_days_count_from_the_purchase(scene):
    scene.bought()
    vanish(scene.market, "SOL", ny(MONDAY, 9))
    scene.until(ny(NEXT, 8))
    assert scene.fills("sell") == []
    scene.hour(ny(NEXT, 9))
    assert (scene.sold().at, scene.sold().price) == (floor(ny(NEXT, 9)), 0)


def test_a_past_that_is_gone_does_not_make_the_seven_days_shorter(scene):
    """On the tenth day Coinbase drops the coin with all its past. The hours that were checked
    still know that it had a price until then."""
    scene.bought({"hold_days": 28})
    tenth = MONDAY + 10 * DAY
    scene.until(ny(tenth, 13))
    vanish(scene.market, "SOL", ny(MONDAY, 0))
    scene.until(ny(tenth + 7 * DAY, 12))
    assert scene.fills("sell") == []
    scene.hour(ny(tenth + 7 * DAY, 13))
    assert (scene.sold().at, scene.sold().reason) == (floor(ny(tenth + 7 * DAY, 13)), LOST)


def test_a_candle_of_an_hour_without_a_price_still_counts(scene):
    """It was traded late in the hour of 12:00, so nobody saw a price at the start. A part of its
    past is kept only in the records of the hours."""
    scene.bought()
    scene.until(ny(MONDAY, 11))
    vanish(scene.market, "SOL", ny(MONDAY, 12))
    scene.hour(ny(MONDAY, 12))
    scene.market.dropped.discard(("SOL", floor(ny(MONDAY, 12))))
    scene.hour(ny(MONDAY, 13))
    vanish(scene.market, "SOL", ny(MONDAY, 0))
    scene.until(ny(NEXT, 11))
    assert scene.fills("sell") == []
    scene.hour(ny(NEXT, 12))
    assert scene.sold().reason == LOST


def test_one_price_starts_the_seven_days_again(scene):
    scene.bought()
    vanish(scene.market, "SOL", ny(MONDAY, 13))
    friday = MONDAY + 4 * DAY
    scene.market.dropped.discard(("SOL", floor(ny(friday, 15))))
    scene.until(ny(friday + 7 * DAY, 14))
    assert scene.fills("sell") == []
    scene.hour(ny(friday + 7 * DAY, 15))
    assert scene.sold().reason == LOST


def test_nothing_is_lost_in_an_hour_without_a_price_for_bitcoin(scene):
    """Then the market is away, not the coin."""
    scene.bought()
    vanish(scene.market, "SOL", ny(MONDAY, 13))
    vanish(scene.market, "BTC", ny(NEXT, 10), hours=5)
    got = scene.until(ny(NEXT, 14))
    assert scene.fills("sell") == [] and got["no_price"] == ["SOL", "BTC"]
    scene.hour(ny(NEXT, 15))
    assert scene.sold().at == floor(ny(NEXT, 15))


def test_a_coin_that_was_lost_while_nothing_ran_is_written_off_in_the_first_hour(scene):
    scene.bought()
    vanish(scene.market, "SOL", ny(MONDAY, 13))
    got = scene.hour(ny(NEXT + DAY, 16))
    assert (scene.sold().at, scene.sold().reason) == (floor(ny(NEXT + DAY, 16)), LOST)
    assert got["problems"] == ["The hourly checks did not run for 198 hours before this one."]


def test_a_sale_that_waits_for_a_price_ends_after_seven_days(scene):
    scene.bought({"hold_days": 1})
    vanish(scene.market, "SOL", ny(MONDAY, 13))
    assert scene.until(ny(NEXT, 11))["problems"] == [
        "SOL has no price this hour, so its sale has to wait.",
        "There was no price for SOL in the last 24 hours, so the account cannot be valued."]
    assert scene.hour(ny(NEXT, 12))["problems"] == [] and scene.sold().reason == LOST


def test_the_steady_part_is_never_written_off(scene):
    scene.judges()
    with_steady(scene)
    vanish(scene.market, "ETH", ny(MONDAY, 13))
    got = scene.until(ny(NEXT + 2 * DAY, 13))
    assert got["value"] is None and scene.fills("sell") == []
    assert set(book(scene.store).held("steady")) == {"BTC", "ETH"}


def test_a_lost_coin_makes_room_for_the_next_idea(scene):
    """Three are open, with far exits, so each is small. While one has no price nothing is bought.
    In the hour in which it counts as lost its place is taken."""
    far = {"exit_price": "80", "hold_days": 28}
    scene.bought({**far}, {"coin": "ADA", **far}, {"coin": "XRP", **far})
    vanish(scene.market, "SOL", ny(MONDAY, 13))
    scene.until(ny(NEXT, 7))
    scene.morning(NEXT)
    (idea,) = scene.ideas({"coin": "LTC"}, day=NEXT, at=ny(NEXT, 8, 40))
    got = scene.until(ny(NEXT, 11))
    assert got["value"] is None and got["waiting"] == {idea: UNKNOWN_LOSS}
    got = scene.hour(ny(NEXT, 12))
    assert scene.sold().reason == LOST and scene.fills()[-1].idea_id == idea
    assert got["waiting"] == {} and D(got["value"]) > 0
    assert limits(scene) == [] and pauses(scene.store) == {}  # 1.2% of the account was lost.


def test_a_loss_of_a_full_place_stops_buying_by_the_ordinary_rules(scene):
    """2.5% of the account in one hour: more than the 2% of one day, and than the 2% that the
    ideas may lose before the owner is asked."""
    scene.bought()
    vanish(scene.market, "SOL", ny(MONDAY, 13))
    scene.until(ny(NEXT, 12))
    assert scene.sold().reason == LOST
    # Compared with the last morning whose value is known.
    assert limits(scene) == [(f"loop:{MONDAY}:limit:2", 2)]
    assert set(pauses(scene.store)) == {"ideas"}
    tuesday = NEXT + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    (idea,) = scene.ideas({"coin": "LTC"}, day=tuesday, at=ny(tuesday, 8, 40))
    assert "The ideas lost 2.5%" in scene.hour(ny(tuesday, 9))["waiting"][idea]
    scene.clock.set(ny(tuesday, 9, 30))
    scene.yes()
    scene.hour(ny(tuesday, 10))
    assert scene.fills()[-1].idea_id == idea


def test_many_reasons_to_sell_in_one_hour_make_one_sale(scene):
    (idea,) = scene.bought({"hold_days": 1})
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    scene.forecast(idea, day=tuesday)
    scene.schedules = {"SOL": [tuesday + 3 * DAY]}
    scene.put("LOOP_LIMIT", f"loop:{tuesday}:limit:3", {"level": 3, "loss": 0.03, "at": scene.now})
    scene.market.set_hour("SOL", floor(ny(tuesday, 7)), 100, 130, 90, 99)
    assert scene.hour(ny(tuesday, 8))["problems"] == []
    assert scene.sold().price == D(92) and "exit price" in scene.sold().reason


def test_an_unlock_is_the_reason_before_a_broken_condition(scene):
    (idea,) = scene.bought()
    scene.until(ny(MONDAY + DAY, 7))
    scene.morning(MONDAY + DAY)
    scene.forecast(idea, day=MONDAY + DAY)
    scene.schedules = {"SOL": [MONDAY + 4 * DAY]}
    scene.hour(ny(MONDAY + DAY, 8))
    assert "large unlock" in scene.sold().reason


def test_many_reasons_without_a_price_are_told_once(scene):
    (idea,) = scene.bought({"hold_days": 1})
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    scene.forecast(idea, day=tuesday)
    scene.schedules = {"SOL": [tuesday + 3 * DAY]}
    scene.until(ny(tuesday, 7))
    scene.put("LOOP_LIMIT", f"loop:{tuesday}:limit:3", {"level": 3, "loss": 0.03, "at": scene.now})
    scene.market.drop_hour("SOL", floor(ny(tuesday, 8)))
    assert scene.hour(ny(tuesday, 8))["problems"] == [
        "SOL has no price this hour, so its sale has to wait."]
    assert scene.fills("sell") == []


# --- Unlocks and broken conditions ------------------------------------------------------------


def test_a_newly_announced_unlock_sells_when_its_window_opens(scene):
    (idea,) = scene.bought()
    scene.schedules = {"SOL": [date(2027, 1, 8)]}  # The window opens on 1 January, 00:00 UTC.
    midnight = datetime(2027, 1, 1, tzinfo=UTC)
    scene.until(midnight - timedelta(minutes=55))
    assert scene.fills("sell") == []
    scene.hour(midnight + timedelta(minutes=5))
    assert scene.sold().at == midnight and "2027-01-08" in scene.sold().reason
    assert scene.result(idea) is None  # It is followed to the end of its own plan.


def test_an_unlock_window_that_passed_in_an_outage_still_sells(scene):
    scene.bought()
    scene.schedules = {"SOL": [date(2027, 1, 5)]}
    scene.hour(ny(date(2027, 1, 7), 9))
    assert "2027-01-05" in scene.sold().reason


def test_an_unlock_before_the_trade_does_not_sell_it(scene):
    scene.bought()
    scene.schedules = {"SOL": [MONDAY - DAY, date(2027, 6, 1)]}
    scene.until(ny(MONDAY, 12))
    assert scene.fills("sell") == []


def test_an_unknown_or_old_schedule_sells_nothing_and_is_told(scene):
    scene.bought()
    told = ["The unlock schedule of SOL is unknown or out of date. A new unlock could be missed "
            "while the trade is open."]
    scene.read_at = scene.now - 15 * DAY
    assert scene.hour(ny(MONDAY, 10))["problems"] == told
    scene.clock.set(ny(MONDAY, 11))
    nothing = UnlockBook.from_records([], {}, scene.now)
    assert run_hour(scene.store, scene.market, nothing, scene.now)["problems"] == told
    assert scene.fills("sell") == []
    # An old schedule still knows what it knew.
    scene.schedules = {"SOL": [date(2027, 1, 3)]}
    assert scene.hour(ny(MONDAY, 12))["problems"] == told
    assert "2027-01-03" in scene.sold().reason


def test_a_broken_condition_closes_the_trade_and_not_its_result(scene):
    (idea,) = scene.bought()
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    scene.forecast(idea, day=tuesday)
    scene.market.level("SOL", floor(ny(tuesday, 8)), 103)
    scene.hour(ny(tuesday, 8))
    assert scene.sold().price == D(103)
    assert scene.sold().reason.endswith("a written condition has happened: The estate sells more.")
    scene.market.level("SOL", floor(ny(tuesday, 12)), 125)
    assert scene.result(idea) is None
    scene.until(ny(tuesday, 13))
    assert scene.result(idea)["status"] == "TARGET_HIT"


@pytest.mark.parametrize("said", [{"arm": "lessons-1"}, {"broken": False}])
def test_only_the_official_scanner_can_call_a_condition_broken(scene, said):
    (idea,) = scene.bought()
    scene.until(ny(MONDAY + DAY, 7))
    scene.morning(MONDAY + DAY)
    scene.forecast(idea, day=MONDAY + DAY, **said)
    scene.hour(ny(MONDAY + DAY, 8))
    assert scene.fills("sell") == []


def test_a_forecast_from_before_the_trade_does_not_close_it(scene):
    scene.judges()
    scene.morning()
    scene.forecast(f"{MONDAY}-SOL")
    scene.ideas({}, at=ny(MONDAY, 8, 40))
    scene.until(ny(MONDAY, 12))
    assert [fill.side for fill in scene.fills()] == ["buy"]


def test_a_broken_condition_never_sells_at_a_price_from_before_it_was_known(scene):
    """The check of 07:00 is late, and the forecast came in between. The next hour sells."""
    (idea,) = scene.bought()
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 6))
    scene.market.level("SOL", floor(ny(tuesday, 8)), 93)
    scene.clock.set(ny(tuesday, 7, 40))
    scene.forecast(idea, day=tuesday)
    scene.hour(ny(tuesday, 7, 45))
    assert scene.fills("sell") == []
    scene.hour(ny(tuesday, 8))
    assert (scene.sold().price, scene.sold().at) == (D(93), floor(ny(tuesday, 8)))


def test_a_broken_condition_is_not_forgotten_overnight(scene):
    """No candle from the forecast until the next morning, which has no forecast yet."""
    (idea,) = scene.bought()
    tuesday, wednesday = MONDAY + DAY, MONDAY + 2 * DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    scene.forecast(idea, day=tuesday)
    for hour in range(24):
        scene.market.drop_hour("SOL", floor(ny(tuesday, 8)) + hour * HOUR)
    scene.until(ny(wednesday, 7))
    assert scene.fills("sell") == []
    scene.hour(ny(wednesday, 8))
    assert scene.sold().at == floor(ny(wednesday, 8))


# --- One-day limits ---------------------------------------------------------------------------


def with_steady(scene, day=MONDAY, reading=1.0):
    """Both steady coins bought at 08:00 at full size."""
    if scene.store.get(f"loop:{day}:facts") is None:
        scene.morning(day, coins={"BTC": {"reading": reading}, "ETH": {"reading": reading}})
    scene.until(ny(day, 8))
    scene.clock.set(ny(day, 8, 6))
    return trade_steady(scene.store, scene.market, day, scene.now)


def limits(scene):
    return [(r["_key"], r["level"]) for r in scene.store.all("LOOP_LIMIT")]


def test_a_2_percent_day_stops_buying_until_the_next_morning(scene):
    scene.judges()
    with_steady(scene)
    (idea,) = scene.ideas({}, day=MONDAY, at=ny(MONDAY, 8, 40))
    scene.market.level("BTC", floor(ny(MONDAY, 9)), 80)  # 2,000 of 100,000, and 60 in costs.
    scene.market.level("BTC", floor(ny(MONDAY, 10)), 100)
    told = "The account lost too much since the morning run. Nothing new is bought."
    assert scene.hour(ny(MONDAY, 9))["waiting"] == {idea: told}
    assert limits(scene) == [(f"loop:{MONDAY}:limit:2", 2)]
    (record,) = scene.store.all("LOOP_LIMIT")
    assert record["loss"] == pytest.approx(0.0206) and record["at"] == "2026-12-28T14:00:00+00:00"
    # It stays on although the loss is gone, also on a morning that has no value yet.
    tuesday = MONDAY + DAY
    assert scene.until(ny(tuesday, 7))["problems"] == [
        "SOL was approved and was not bought. The approval ended with the next morning. The last "
        f"reason: {told}"]
    scene.morning(tuesday, value=False)
    (idea,) = scene.ideas({"coin": "ADA"}, day=tuesday, at=ny(tuesday, 7, 20))
    assert scene.hour(ny(tuesday, 8))["waiting"] == {idea: told} and len(scene.fills()) == 2
    # A morning whose value is not known has not succeeded either.
    scene.put("LOOP_VALUE", f"loop:{tuesday}:value", {"value": None})
    wednesday = tuesday + DAY
    scene.until(ny(wednesday, 7))
    scene.morning(wednesday)
    scene.ideas({"coin": "XRP"}, day=wednesday, at=ny(wednesday, 8, 40))
    assert scene.hour(ny(wednesday, 9))["problems"] == []
    assert scene.fills()[-1].coin == "XRP" and len(limits(scene)) == 1


def test_a_3_percent_day_closes_ideas_and_not_the_steady_part(scene):
    ids = scene.bought({}, {"coin": "ADA"})
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    with_steady(scene, tuesday)
    scene.market.level("BTC", floor(ny(tuesday, 9)), 65)  # 3,500 of about 100,000.
    scene.market.drop_hour("ADA", floor(ny(tuesday, 9)))
    assert scene.hour(ny(tuesday, 9))["problems"] == [
        "ADA has no price this hour, so its sale has to wait."]
    assert limits(scene) == [(f"loop:{tuesday}:limit:2", 2), (f"loop:{tuesday}:limit:3", 3)]
    assert (scene.sold().idea_id, scene.sold().price) == (ids[0], D(100))
    assert "3%" in scene.sold().reason
    # The limit still counts an hour later, although the loss is gone.
    scene.market.level("BTC", floor(ny(tuesday, 10)), 100)
    scene.hour(ny(tuesday, 10))
    assert [fill.idea_id for fill in scene.fills("sell")] == ids
    assert set(book(scene.store).held("steady")) == {"BTC", "ETH"}
    assert pauses(scene.store) == {}


@pytest.mark.parametrize(("price", "on", "paused"), [
    ("90.31", [], set()), ("90.30", [2], set()), ("85.31", [2], set()), ("85.30", [2, 3], set()),
    ("25.31", [2, 3], set()), ("25.30", [2, 3], {"steady"})])
def test_a_limit_begins_at_exactly_its_share(scene, price, on, paused):
    """200 coins bought at 100, for 60 in costs. So 2,000 of the 100,000 is lost at 90.30, 3,000
    at 85.30 and 15,000 at 25.30."""
    with_steady(scene)
    crash(scene, ny(MONDAY, 9), price)
    scene.hour(ny(MONDAY, 9))
    assert [level for _, level in limits(scene)] == on and set(pauses(scene.store)) == paused


def test_a_limit_belongs_to_the_morning_it_was_measured_from(scene):
    """The 07:00 check can run before the new morning has its value. The new day then still has
    limits of its own."""
    with_steady(scene)
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 6))
    scene.market.level("BTC", run_time(tuesday), 75)
    scene.hour(ny(tuesday, 7))
    assert limits(scene) == [(f"loop:{MONDAY}:limit:2", 2)]
    scene.morning(tuesday)
    scene.market.level("BTC", floor(ny(tuesday, 9)), 50)
    scene.until(ny(tuesday, 9))
    assert limits(scene)[1:] == [(f"loop:{tuesday}:limit:2", 2)]


def test_a_3_percent_day_goes_on_when_the_next_morning_has_no_value(scene):
    """ADA has no price from the crash until Tuesday at 08:00."""
    scene.judges()
    with_steady(scene)
    scene.ideas({"coin": "ADA"}, at=ny(MONDAY, 8, 40))
    scene.hour(ny(MONDAY, 9))
    scene.market.level("BTC", floor(ny(MONDAY, 10)), 60)
    for hour in range(22):
        scene.market.drop_hour("ADA", floor(ny(MONDAY, 10)) + hour * HOUR)
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    assert [level for _, level in limits(scene)] == [2, 3] and scene.fills("sell") == []
    scene.put("LOOP_VALUE", f"loop:{tuesday}:value", {"value": None})
    scene.hour(ny(tuesday, 8))
    assert "3%" in scene.sold().reason and scene.sold().at == floor(ny(tuesday, 8))


def test_an_idea_is_not_bought_while_the_account_has_no_value(scene):
    scene.bought({"coin": "LTC"})
    for hour in range(1, 40):
        scene.market.drop_hour("LTC", floor(ny(MONDAY, 9)) + hour * HOUR)
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    (idea,) = scene.ideas({}, day=tuesday, at=ny(tuesday, 10, 40))
    got = scene.hour(ny(tuesday, 11))
    assert got["value"] is None and len(scene.fills()) == 1
    assert got["waiting"] == {idea: UNKNOWN_LOSS}
    assert scene.until(ny(tuesday, 15))["waiting"] == {idea: UNKNOWN_LOSS}
    assert scene.until(ny(tuesday, 16))["value"] is None
    scene.market.dropped.clear()  # LTC trades again.
    assert scene.hour(ny(tuesday, 17))["waiting"] == {}
    assert scene.fills()[-1].idea_id == idea


def test_a_loss_that_cannot_be_worked_out_buys_and_sells_nothing(scene):
    scene.bought({"coin": "LTC"})
    nine = floor(ny(MONDAY, 9))
    tuesday = MONDAY + DAY
    scene.market.set_hour("LTC", nine, 100, 100, 99, 99)
    for hour in range(1, 40):
        scene.market.drop_hour("LTC", nine + hour * HOUR)
    got = scene.until(ny(tuesday, 7))
    assert got["problems"] == []
    # Its last close in the past 24 hours values it, and nothing more.
    assert near(got["value"], D("99992.5") - 25)
    scene.morning(tuesday)
    scene.ideas({}, day=tuesday, at=ny(tuesday, 8, 40))
    scene.hour(ny(tuesday, 9))
    assert scene.fills()[-1].coin == "SOL"  # The close of 10:00 is 23 hours old.
    got = scene.until(ny(tuesday, 12))
    assert got["value"] is None and got["ideas_gain"] is None and got["steady_gain"] == "0"
    assert got["problems"] == ["There was no price for LTC in the last 24 hours, so the account "
                               "cannot be valued."]
    assert scene.fills("sell") == [] and limits(scene) == []


def test_an_approved_idea_is_not_bought_before_the_morning_has_a_value(scene):
    scene.judges()
    scene.morning(value=False)
    (idea,) = scene.ideas({}, at=ny(MONDAY, 8, 40))
    got = scene.hour(ny(MONDAY, 9))
    assert got["waiting"] == {idea: UNKNOWN_LOSS}
    assert got["problems"] == [] and scene.fills() == []


# --- The steady part's protection -------------------------------------------------------------


def crash(scene, at, price):
    for coin in ("BTC", "ETH"):
        scene.market.level(coin, floor(at), price)


def test_steady_protection_goes_to_cash_and_asks(scene):
    with_steady(scene)
    scene.hour(ny(MONDAY, 8, 10))
    crash(scene, ny(MONDAY, 9), 26)  # 14,800 lost and 60 in costs: 14.86% of the account.
    scene.hour(ny(MONDAY, 9))
    assert pauses(scene.store) == {} and scene.fills("sell") == []
    crash(scene, ny(MONDAY, 10), 25)  # 15.06%
    got = scene.hour(ny(MONDAY, 10))
    assert set(pauses(scene.store)) == {"steady"} and got["problems"] == []
    assert book(scene.store).held("steady") == {}
    assert near(got["value"], 100_000 - 60 - 15_000 - 15)
    (request,) = open_asks(scene.store, scene.now)
    assert request["what"] == "restart_steady" and "best point" in request["question"]
    # The next morning's trade respects it.
    scene.morning(MONDAY + DAY, coins={"BTC": {"reading": 1.0}, "ETH": {"reading": 1.0}})
    scene.clock.set(ny(MONDAY + DAY, 8, 6))
    got = trade_steady(scene.store, scene.market, MONDAY + DAY, scene.now)
    assert got["traded"] == {} and got["skipped"].startswith("The steady part is paused. It fell")


def test_a_protection_sale_waits_for_a_price(scene):
    with_steady(scene)
    crash(scene, ny(MONDAY, 9), 20)
    scene.market.set_hour("ETH", floor(ny(MONDAY, 8)), 100, 100, 20, 20)
    scene.market.drop_hour("ETH", floor(ny(MONDAY, 9)))
    assert "ETH has no price this hour, so its sale has to wait." in scene.hour(
        ny(MONDAY, 9))["problems"]
    assert [fill.coin for fill in scene.fills("sell")] == ["BTC"]
    scene.hour(ny(MONDAY, 10))
    assert [(fill.coin, fill.at) for fill in scene.fills("sell")] == [
        ("BTC", floor(ny(MONDAY, 9))), ("ETH", floor(ny(MONDAY, 10)))]
    assert len({fill.fill_id for fill in scene.fills()}) == 4  # All on one loop day.


def test_the_steady_part_is_measured_from_its_best_point(scene):
    with_steady(scene)
    crash(scene, ny(MONDAY, 9), 200)
    best = D(scene.hour(ny(MONDAY, 9))["value"])
    assert near(best, 119_940)
    # 15% of the account at the best point is 17,991: a fall to 110.045.
    crash(scene, ny(MONDAY, 10), "110.05")
    scene.hour(ny(MONDAY, 10))
    assert pauses(scene.store) == {}
    crash(scene, ny(MONDAY, 11), "110.04")
    scene.hour(ny(MONDAY, 11))
    assert "15.0% of the account" in pauses(scene.store)["steady"]


def test_after_a_yes_the_steady_count_starts_again(scene):
    with_steady(scene)
    crash(scene, ny(MONDAY, 9), 20)
    scene.until(ny(MONDAY, 11))
    assert set(pauses(scene.store)) == {"steady"}
    scene.clock.set(ny(MONDAY, 11, 30))
    scene.yes()
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    assert pauses(scene.store) == {}  # The old loss is not counted twice.
    with_steady(scene, tuesday)
    scene.hour(ny(tuesday, 9))
    start = D(scene.store.get("loop:hour:2026-12-28T16")["value"])
    assert near(start, D(100_000) - 60 - 16_000 - 12)
    # Bought at 20 with a tenth of the account each. A fall by 74% is under 15% of it, 76% is not.
    crash(scene, ny(tuesday, 10), "5.2")
    scene.until(ny(tuesday, 10))
    assert pauses(scene.store) == {}
    crash(scene, ny(tuesday, 11), "4.8")
    scene.until(ny(tuesday, 11))
    assert set(pauses(scene.store)) == {"steady"}
    assert [r["n"] for r in scene.store.all("LOOP_PAUSE")] == [1, 2]
    assert [request["ask_id"] for request in open_asks(scene.store, scene.now)] == [
        "restart_steady:2:1"]


# --- The learning part's pauses ---------------------------------------------------------------


def lose_the_ideas(scene, at, price, coins=("SOL", "ADA", "XRP")):
    """Every open idea opens far below its exit in the candle that ends at ``at``."""
    for coin in coins:
        scene.market.set_hour(coin, floor(at) - HOUR, price, price, price, price)


def test_losing_2_percent_pauses_the_ideas_and_a_yes_starts_the_count_again(scene):
    scene.bought({}, {"coin": "ADA"}, {"coin": "XRP"})
    scene.hour(ny(MONDAY, 10))
    lose_the_ideas(scene, ny(MONDAY, 11), 70)  # 750 each, and costs: 2.3% together.
    scene.hour(ny(MONDAY, 11))
    assert set(pauses(scene.store)) == {"ideas"} and len(scene.fills("sell")) == 3
    assert "2.3% of the account" in pauses(scene.store)["ideas"]
    tuesday, wednesday = MONDAY + DAY, MONDAY + 2 * DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    (idea,) = scene.ideas({"coin": "LTC", "entry_max": "99"}, day=tuesday, at=ny(tuesday, 8, 40))
    assert "The ideas lost 2.3%" in scene.hour(ny(tuesday, 9))["waiting"][idea]
    scene.clock.set(ny(tuesday, 9, 30))
    scene.yes()
    scene.until(ny(wednesday, 7))
    assert pauses(scene.store) == {}
    scene.morning(wednesday)
    scene.ideas({}, {"coin": "ADA"}, {"coin": "XRP"}, day=wednesday, at=ny(wednesday, 8, 40))
    scene.until(ny(wednesday, 9))
    assert len(book(scene.store).open_ideas()) == 3
    lose_the_ideas(scene, ny(wednesday, 11), 80)  # 500 each: 1.5% of the account since the yes.
    scene.until(ny(wednesday, 11))
    assert book(scene.store).open_ideas() == {} and pauses(scene.store) == {}
    thursday = wednesday + DAY
    scene.until(ny(thursday, 7))
    scene.morning(thursday)
    scene.ideas({}, day=thursday, at=ny(thursday, 8, 40))
    scene.until(ny(thursday, 9))
    lose_the_ideas(scene, ny(thursday, 11), 70, ("SOL",))
    scene.until(ny(thursday, 11))
    assert set(pauses(scene.store)) == {"ideas"}
    assert [r["n"] for r in scene.store.all("LOOP_PAUSE")] == [1, 2]


@pytest.mark.parametrize(("first", "then", "again"), [
    ("96.28", None, None), ("96.275", "17.93", False), ("96.275", "17.92", True)])
def test_the_ideas_are_paused_at_exactly_2_percent_and_again_after_a_yes(
        scene, first, then, again):
    """Two trades sold at 62.50 lost 1,899.375 with their costs, and the third 100.625 at 96.275:
    exactly 2,000 of the 100,000. After the yes it is 2% of the 98,000 that were left, or 1,960.
    The third one sold at 17.93 loses 1,959.97, and at 17.92 1,960.22."""
    scene.bought({}, {"coin": "ADA"}, {"coin": "XRP"})
    scene.hour(ny(MONDAY, 10))
    lose_the_ideas(scene, ny(MONDAY, 11), "62.5", ("SOL", "ADA"))
    scene.market.level("XRP", floor(ny(MONDAY, 11)), first)
    scene.hour(ny(MONDAY, 11))
    assert set(pauses(scene.store)) == ({"ideas"} if then else set())
    if then:
        scene.clock.set(ny(MONDAY, 11, 30))
        scene.yes()
        scene.market.level("XRP", floor(ny(MONDAY, 12)), then)
        scene.until(ny(MONDAY, 13))
        assert book(scene.store).open_ideas() == {}
        assert set(pauses(scene.store)) == ({"ideas"} if again else set())


def test_a_pause_leaves_open_trades_alone(scene):
    scene.bought({}, {"coin": "ADA"}, {"coin": "XRP"})
    scene.hour(ny(MONDAY, 10))
    lose_the_ideas(scene, ny(MONDAY, 11), 55, ("SOL", "ADA"))
    scene.hour(ny(MONDAY, 11))
    assert set(pauses(scene.store)) == {"ideas"}
    assert [fill.coin for fill in book(scene.store).open_ideas().values()] == ["XRP"]


def test_nothing_is_bought_in_the_hour_in_which_a_pause_begins(scene):
    """The losses came in two parts, so that no one-day limit is on."""
    scene.bought({}, {"coin": "ADA"}, {"coin": "XRP"})
    scene.hour(ny(MONDAY, 10))
    lose_the_ideas(scene, ny(MONDAY, 11), "62.5", ("SOL", "ADA"))
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday)
    (idea,) = scene.ideas({"coin": "LTC"}, day=tuesday, at=ny(tuesday, 8, 40))
    assert pauses(scene.store) == {}
    scene.market.level("XRP", floor(ny(tuesday, 9)), "96.27")
    told = scene.hour(ny(tuesday, 9))["waiting"][idea]
    assert set(pauses(scene.store)) == {"ideas"} and "The ideas lost 2.0%" in told
    assert len(scene.fills("buy")) == 3 and limits(scene)[1:] == []


def finished(scene, count, result=-1.0, kind="event", first=date(2027, 2, 1), back_again=None):
    """Finished ideas of one type, one per day from ``first``."""
    for n in range(count):
        day = first + n * DAY
        (idea,) = scene.ideas({"kind": kind, "lead": "reject", "back_again": back_again}, day=day)
        scene.put("LOOP_FOLLOWED", f"loop:idea:{idea}:followed", {
            "idea_id": idea, "coin": "SOL", "kind": kind, "status": "EXIT_HIT",
            "bought_at": None, "bought_price": None, "closed_at": None, "closed_price": None,
            "result": result})


def test_a_type_of_idea_is_paused_after_20_losing_results(scene):
    finished(scene, 19)
    finished(scene, 30, None, first=date(2027, 4, 1))  # Never bought: not counted.
    finished(scene, 30, back_again="2026-12-01-SOL", first=date(2027, 6, 1))
    finished(scene, 25, 0.5, "strength", first=date(2027, 8, 1))
    scene.hour(ny(MONDAY, 9))
    assert pauses(scene.store) == {}
    finished(scene, 1, first=date(2027, 3, 1))
    scene.hour(ny(MONDAY, 10))
    paused = pauses(scene.store)
    assert set(paused) == {"type:event"} and "20 finished ideas" in paused["type:event"]
    assert "1.00 for every 1.00" in paused["type:event"]
    assert "It can still be bad luck" in paused["type:event"]
    # After the owner's yes the count begins at zero.
    scene.clock.set(ny(MONDAY, 10, 30))
    scene.yes()
    scene.clock.set(ny(MONDAY, 10, 40))
    finished(scene, 19, first=date(2027, 10, 1))
    scene.hour(ny(MONDAY, 11))
    assert pauses(scene.store) == {}
    finished(scene, 1, first=date(2027, 11, 1))
    scene.hour(ny(MONDAY, 12))
    assert set(pauses(scene.store)) == {"type:event"}


def test_nothing_is_bought_in_the_hour_in_which_its_type_is_paused(scene):
    scene.judges()
    scene.morning()
    (idea,) = scene.ideas({"kind": "event"}, at=ny(MONDAY, 8, 40))
    finished(scene, 20)
    told = scene.hour(ny(MONDAY, 9))["waiting"][idea]
    assert "20 finished ideas" in told and scene.fills() == []


def test_a_paused_type_gets_no_money_and_is_still_followed(scene):
    finished(scene, 20)
    scene.hour(ny(MONDAY, 7))
    scene.judges()
    scene.morning()
    ids = scene.ideas({"kind": "event"}, {"coin": "ADA"}, at=ny(MONDAY, 8, 40))
    scene.until(ny(MONDAY, 9))
    assert [fill.idea_id for fill in scene.fills()] == [ids[1]]
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, 125, 100, 120)
    scene.hour(ny(MONDAY, 10))
    assert scene.result(ids[0])["status"] == "TARGET_HIT"


# --- Waits ------------------------------------------------------------------------------------


def waiting(scene, **waits):
    """An idea decided on Monday at 08:40 that these judges put on hold."""
    said = {name.removeprefix("judge_"): "wait" for name in waits}
    scene.judges()
    scene.morning()
    return scene.ideas({**said, "waits": waits}, at=ny(MONDAY, 8, 40))[0]


def test_a_wait_is_met_once_both_have_come_true(scene):
    lead = {"kind": "at_or_below", "value": "95"}
    second = {"kind": "date", "value": "2026-12-30"}
    idea = waiting(scene, judge_lead=lead, judge_second=second)
    scene.market.set_hour("SOL", floor(ny(MONDAY, 12)), 100, 100, 95, 100)
    key = f"loop:idea:{idea}:wait-met"
    scene.until(ny(date(2026, 12, 29), 23))
    assert scene.store.get(key) is None
    scene.hour(ny(date(2026, 12, 30), 0))
    met = scene.store.get(key)
    assert (met["idea_id"], met["waits"]) == (idea, [lead, second])
    assert met["day"] == "2026-12-29"  # So Wednesday's memo can bring it back.
    scene.until(ny(date(2026, 12, 30), 9))
    assert len(scene.store.all("LOOP_WAIT_MET")) == 1 and scene.fills() == []


def test_a_wait_met_in_the_last_hour_before_seven_belongs_to_the_day_before(scene):
    idea = waiting(scene, judge_second={"kind": "at_or_above", "value": "105"})
    tuesday = MONDAY + DAY
    scene.market.set_hour("SOL", floor(ny(tuesday, 6)), 100, 105, 100, 100)
    scene.until(ny(tuesday, 6))
    assert scene.store.all("LOOP_WAIT_MET") == []
    scene.hour(ny(tuesday, 7))
    met = scene.store.get(f"loop:idea:{idea}:wait-met")
    assert met["day"] == str(MONDAY) and len(met["waits"]) == 1  # The other judge said fund.


def test_a_wait_counts_for_seven_days_only(scene):
    waiting(scene, judge_lead={"kind": "at_or_below", "value": "95"})
    end = ny(MONDAY + 7 * DAY, 8, 40)
    scene.market.set_hour("SOL", floor(end), 100, 100, 95, 100)
    scene.until(ny(MONDAY + 10 * DAY, 9))
    assert scene.store.all("LOOP_WAIT_MET") == []


def test_a_wait_that_was_met_in_an_outage_is_found_afterwards(scene):
    idea = waiting(scene, judge_lead={"kind": "at_or_below", "value": "95"})
    scene.hour(ny(MONDAY, 9))
    scene.market.set_hour("SOL", floor(ny(MONDAY + 3 * DAY, 12)), 100, 100, 95, 100)
    scene.hour(ny(MONDAY + 12 * DAY, 15))
    # It counts for the day it was found on, so that the next memo can use it.
    assert scene.store.get(f"loop:idea:{idea}:wait-met")["day"] == str(MONDAY + 12 * DAY)


# --- Results of every idea --------------------------------------------------------------------


def test_a_rejected_idea_is_followed_to_its_result(scene):
    scene.morning()
    ids = scene.ideas({"lead": "reject"}, {"coin": "ADA", "lead": None, "second": None},
                      at=ny(MONDAY, 8, 40))
    scene.until(ny(MONDAY, 10))
    assert scene.store.all("LOOP_FOLLOWED") == []
    for coin in ("SOL", "ADA"):
        scene.market.set_hour(coin, floor(ny(MONDAY, 10)), 101, 120, 100, 118)
    scene.hour(ny(MONDAY, 11))
    got = scene.result(ids[0])
    # Bought at 100 and sold at 120, at 0.3% a side: (119.64 - 100.30) / 8.
    assert {name: value for name, value in got.items() if name[0] != "_"} == {
        "idea_id": ids[0], "coin": "SOL", "kind": "strength", "status": "TARGET_HIT",
        "bought_at": "2026-12-28T14:00:00+00:00", "bought_price": "100",
        "closed_at": "2026-12-28T15:00:00+00:00", "closed_price": "120",
        "result": pytest.approx(19.34 / 8)}
    assert scene.result(ids[1])["status"] == "TARGET_HIT" and scene.fills() == []
    scene.hour(ny(MONDAY, 12))
    assert len(scene.store.all("LOOP_FOLLOWED")) == 2


def test_a_late_candle_can_still_change_never_bought(scene):
    scene.morning()
    (idea,) = scene.ideas({"lead": "reject"}, at=ny(MONDAY, 8, 40))
    tuesday = MONDAY + DAY
    scene.market.level("SOL", floor(ny(MONDAY, 8)), 105)
    six = floor(ny(tuesday, 6))
    scene.market.set_hour("SOL", six, 101, 105, 101, 105)
    scene.market.drop_hour("SOL", six)
    scene.until(ny(tuesday, 7))
    assert scene.result(idea) is None
    scene.market.dropped.clear()
    scene.market.set_hour("SOL", floor(ny(tuesday, 9)), 105, 125, 105, 120)
    scene.until(ny(tuesday, 10))
    assert scene.result(idea)["status"] == "TARGET_HIT"


def test_a_late_candle_can_still_change_an_end_at_the_exit(scene):
    """10:00 is at the exit. Then the candle of 09:00 comes, and it was worth paying."""
    scene.morning()
    (idea,) = scene.ideas({"lead": "reject"}, at=ny(MONDAY, 8, 40))
    nine = floor(ny(MONDAY, 9))
    scene.market.drop_hour("SOL", nine)
    scene.market.set_hour("SOL", nine + HOUR, 91, 100, 91, 100)
    scene.until(ny(MONDAY, 10))
    assert scene.result(idea) is None
    scene.market.dropped.clear()
    scene.hour(ny(MONDAY, 11))
    assert (scene.result(idea)["status"], scene.result(idea)["closed_price"]) == ("EXIT_HIT", "91")


@pytest.mark.parametrize("hours", [1, 3])
def test_a_result_waits_for_a_late_candle_that_can_change_it(scene, hours):
    """08:00 had a price, so it has a candle. That comes hours after the end of the holding time,
    and it was at the exit."""
    scene.morning()
    (idea,) = scene.ideas({"lead": "reject", "hold_days": 1}, at=ny(MONDAY, 8, 40))
    tuesday = MONDAY + DAY
    eight = floor(ny(tuesday, 8))
    scene.market.set_hour("SOL", eight, 100, 100, 90, 95)
    scene.until(ny(tuesday, 8))
    scene.market.drop_hour("SOL", eight)
    scene.until(ny(tuesday, 8 + hours))
    assert scene.result(idea) is None
    scene.market.dropped.clear()
    scene.hour(ny(tuesday, 9 + hours))
    assert (scene.result(idea)["status"], scene.result(idea)["closed_price"]) == ("EXIT_HIT", "92")


def test_the_price_at_the_end_counts_also_when_its_candle_comes_late(scene):
    scene.morning()
    (idea,) = scene.ideas({"lead": "reject", "hold_days": 1}, at=ny(MONDAY, 8, 40))
    end = floor(ny(MONDAY + DAY, 9))
    scene.market.level("SOL", end, 104)
    scene.market.level("SOL", end + HOUR, 107)
    scene.until(ny(MONDAY + DAY, 8))
    scene.market.drop_hour("SOL", end - HOUR)
    scene.hour(ny(MONDAY + DAY, 9))
    scene.market.drop_hour("SOL", end)
    scene.hour(ny(MONDAY + DAY, 10))
    assert scene.result(idea) is None
    scene.market.dropped.clear()
    scene.hour(ny(MONDAY + DAY, 11))
    assert (scene.result(idea)["status"], scene.result(idea)["closed_price"]) == ("TIME_UP", "104")


def test_a_late_candle_is_waited_for_no_longer_than_a_day(scene):
    scene.morning()
    (idea,) = scene.ideas({"lead": "reject", "hold_days": 1}, at=ny(MONDAY, 8, 40))
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 8))
    scene.market.drop_hour("SOL", floor(ny(tuesday, 8)))
    scene.until(ny(tuesday + DAY, 7))
    assert scene.result(idea) is None
    scene.hour(ny(tuesday + DAY, 8))
    got = scene.result(idea)
    assert (got["status"], got["closed_at"]) == ("TIME_UP", floor(ny(tuesday, 9)).isoformat())


@pytest.mark.parametrize(("price", "status"), [(120, "TARGET_HIT"), (92, "NEVER_BOUGHT")])
def test_candles_that_always_come_late_do_not_hold_a_result_up(scene, price, status):
    """At every check the last finished candle is missing. It is there at the next one."""
    scene.morning()
    (idea,) = scene.ideas({"lead": "reject"}, at=ny(MONDAY, 8, 40))
    begins = floor(ny(MONDAY, 10 if price == 120 else 9))
    scene.market.set_hour("SOL", begins, price, price, price, price)
    for hour in range(9, 13):
        scene.market.dropped.clear()
        scene.market.drop_hour("SOL", floor(ny(MONDAY, hour - 1)))
        scene.hour(ny(MONDAY, hour))
    assert scene.result(idea)["status"] == status


def test_an_idea_that_was_wrong_before_it_was_bought_is_recorded_an_hour_later(scene):
    scene.morning()
    (idea,) = scene.ideas({"lead": "reject"}, at=ny(MONDAY, 8, 40))
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 92, 100, 92, 100)
    scene.hour(ny(MONDAY, 9))
    assert scene.result(idea) is None
    scene.hour(ny(MONDAY, 10))
    assert (scene.result(idea)["status"], scene.result(idea)["result"]) == ("NEVER_BOUGHT", None)


def test_an_incomplete_idea_is_not_followed(scene):
    scene.morning()
    scene.ideas({"lead": None, "second": None, "problems": ["view is empty"]},
                at=ny(MONDAY, 8, 40))
    scene.market.set_hour("SOL", floor(ny(MONDAY, 12)), 100, 125, 100, 120)
    scene.until(ny(MONDAY, 15))
    assert scene.store.all("LOOP_FOLLOWED") == []


def test_a_result_keeps_the_costs_of_its_own_morning(scene):
    scene.bought()
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday, coins={"SOL": {"dvol30": 2e6}})  # Now 0.45% a side.
    scene.market.set_hour("SOL", floor(ny(tuesday, 7)), 100, 120, 100, 120)
    scene.hour(ny(tuesday, 8))
    assert near(scene.sold().cost, 25 * 120 * D("0.0045"))
    assert scene.result(f"{MONDAY}-SOL")["result"] == pytest.approx(19.34 / 8)


# --- Long gaps and the clock change -----------------------------------------------------------


def test_nine_days_down_are_caught_up_in_one_hour(scene):
    ids = scene.bought({"hold_days": 5}, {"coin": "ADA"}, {"coin": "XRP"})
    scene.market.set_hour("ADA", floor(ny(MONDAY + 3 * DAY, 4)), 100, 100, 80, 90)
    scene.market.set_hour("SOL", floor(ny(MONDAY + 7 * DAY, 4)), 100, 130, 80, 90)  # After its end.
    back = ny(MONDAY + 9 * DAY, 15)
    for coin, price in (("SOL", 111), ("ADA", 95), ("XRP", 107)):
        scene.market.level(coin, floor(back) - HOUR, price)
    got = scene.hour(back)
    assert got["problems"] == ["The hourly checks did not run for 221 hours before this one."]
    assert [(fill.idea_id, fill.price) for fill in scene.fills("sell")] == [
        (ids[0], D(111)), (ids[1], D(95))]
    assert "holding time" in scene.fills("sell")[0].reason  # What came after it does not count.
    assert (scene.result(ids[0])["status"], scene.result(ids[1])["status"]) == (
        "TIME_UP", "EXIT_HIT")
    assert [bought.idea_id for bought in book(scene.store).open_ideas().values()] == [ids[2]]


def test_the_clock_change_moves_the_end_of_an_approval_and_repeats_no_hour():
    """On 14 March 2027 the clocks go forward, so 07:00 comes after 23 hours: at 11:00 UTC."""
    saturday = date(2027, 3, 13)
    scene = Scene(first=saturday)
    scene.judges()
    scene.morning(saturday)
    scene.market.level("SOL", floor(ny(saturday, 8)), 102)
    eleven = datetime(2027, 3, 14, 11, tzinfo=UTC)
    scene.market.level("SOL", eleven, 100)
    ids = scene.ideas({}, {"coin": "ADA", "hold_days": 1}, day=saturday, at=ny(saturday, 8, 40))
    scene.until(ny(saturday + 2 * DAY, 12))
    # SOL became cheap enough at 07:00, one hour of the clock after its approval ended.
    assert [(fill.coin, fill.side, fill.at) for fill in scene.fills()] == [
        ("ADA", "buy", datetime(2027, 3, 13, 14, tzinfo=UTC)),
        ("ADA", "sell", datetime(2027, 3, 14, 14, tzinfo=UTC))]  # 24 hours, now 10:00.
    assert scene.result(ids[0])["_at"] == eleven + timedelta(hours=1, minutes=5)
    hours = [record["hour"] for record in scene.store.all("LOOP_HOUR")]
    assert len(hours) == len(set(hours)) == 53  # 07:00 on Saturday to 12:00 on Monday, less one.


# --- The records, the book and the results agree ----------------------------------------------


def a_month(seed, broken=False):
    """Many ideas on moving prices. ``broken``: with outages and hours without a candle."""
    rng = random.Random(seed)
    clock = Clock(ny(MONDAY, 6))
    market = FakeMarket(clock, seed=seed, drift={"BTC": 0.001})
    scene = Scene(market=market)
    scene.judges()
    if broken:
        for coin in COINS:
            for hour in rng.sample(range(24 * 24), 60):
                market.drop_hour(coin, floor(ny(MONDAY, 7)) + hour * HOUR)
    for number in range(23):
        day = MONDAY + number * DAY
        run(scene, ny(day, 7), rng, broken)
        prices = {coin: str(market.hour_open(coin, floor(scene.now)) or 1) for coin in COINS}
        scene.morning(day, coins={
            coin: {"price": prices[coin], "reading": rng.randrange(11) / 10} for coin in COINS})
        run(scene, ny(day, 8), rng, broken)
        scene.clock.move(seconds=20)  # So that these fills are later than the hour's record.
        trade_steady(scene.store, market, day, scene.now)
        chosen = [] if number > 18 else rng.sample([c for c in COINS if market.hour_open(
            c, floor(scene.now))], 3)
        scene.ideas(*({
            "coin": coin, "entry_max": str(D(prices[coin]) * D("1.01")),
            "exit_price": str(D(prices[coin]) * D("0.97")),
            "target": str(D(prices[coin]) * D("1.06")), "hold_days": rng.randint(1, 3),
            "chances": (0.6, round(rng.uniform(0.5, 0.9), 2)),
            "kind": rng.choice(("strength", "event"))} for coin in chosen),
            day=day, at=scene.now + timedelta(minutes=20))
        check(scene)
    return scene


def run(scene, at, rng, broken):
    while floor(scene.now) < floor(at):
        scene.clock.set(floor(scene.now) + HOUR + LATE)
        if not broken or rng.random() > 0.3 or floor(scene.now) == floor(at):
            scene.hour()


def check(scene):
    """The last hour's amounts are those of the fills that were recorded before it."""
    record = scene.store.last("LOOP_HOUR")
    if record["value"] is None:
        return
    total = 100_000 + D(record["steady_gain"]) + D(record["ideas_gain"])
    assert near(record["value"], total)
    fills = [from_record(r) for r in scene.store.all("LOOP_FILL") if r["_at"] <= record["_at"]]
    at = datetime.fromisoformat(record["hour"])
    replayed = Book.from_fills(D(100_000), fills)
    prices = {}
    for part in ("steady", "ideas"):
        for coin in replayed.held(part):
            closes = [bar.close for bar in scene.market.hours(coin, at - DAY, at)]
            prices[coin] = scene.market.hour_open(coin, at) or closes[-1]
    assert near(record["value"], replayed.value(prices))
    assert replayed.cash >= 0


def buys_and_waits(scene):
    """Every approved idea waits from its first hour on, hour after hour, until it is bought or
    until its approval ends, which is told once. Returns the trades that were bought."""
    bought = {fill.idea_id: fill for fill in scene.fills("buy") if fill.part == "ideas"}
    checks = scene.store.all("LOOP_HOUR")
    hours = [datetime.fromisoformat(check["hour"]) for check in checks]
    drafts = {entry["idea_id"]: entry["draft"] for memo in scene.store.all("LOOP_MEMO")
              for entry in memo["ideas"]}
    ends = [[text.split()[0] for text in check["problems"] if "was not bought." in text]
            for check in checks]
    for decision in scene.store.all("LOOP_DECISION"):
        idea_id, coin, buy = decision["idea_id"], decision["coin"], bought.get(decision["idea_id"])
        waited = [n for n, check in enumerate(checks) if idea_id in check["waiting"]]
        if coin in ("BTC", "ETH"):
            assert buy is None and waited == []
            continue
        first = next(n for n, check in enumerate(checks) if check["_at"] > decision["_at"])
        last = first + len(waited)
        end = run_time(loop_day(decision["_at"]) + DAY)
        assert waited == list(range(first, last)) and all(hours[n] < end for n in waited)
        if buy:
            assert decision["_at"] < buy.at == hours[last] < end
            assert D(drafts[idea_id]["exit_price"]) < buy.price <= D(drafts[idea_id]["entry_max"])
        else:
            ends[last].remove(coin)
    assert not any(ends)
    return bought


@pytest.mark.parametrize("seed", [1, 2])
def test_real_trades_earn_what_their_results_say(seed):
    """As far as they were bought when their plan began. The others began later than that."""
    scene = a_month(seed)
    sold = {fill.idea_id: fill for fill in scene.fills("sell") if fill.part == "ideas"}
    bought = buys_and_waits(scene)
    assert len(sold) > 15 and {r["status"] for r in scene.store.all("LOOP_FOLLOWED")} >= {
        "EXIT_HIT", "TARGET_HIT", "TIME_UP"}
    later = 0
    for idea_id, sale in sold.items():
        buy, result = bought[idea_id], scene.result(idea_id)
        if result["bought_at"] != buy.at.isoformat():
            assert result["bought_at"] < buy.at.isoformat() < result["closed_at"]
            later += 1
            continue
        exit_price = D(next(entry["draft"]["exit_price"] for memo in scene.store.all("LOOP_MEMO")
                            for entry in memo["ideas"] if entry["idea_id"] == idea_id))
        earned = buy.qty * (sale.price - buy.price) - buy.cost - sale.cost
        assert D(result["bought_price"]) == buy.price
        assert D(result["closed_price"]) == sale.price
        assert result["result"] == pytest.approx(
            float(earned / (buy.qty * (buy.price - exit_price))))
    assert 0 < later < len(sold) / 2
    assert len(scene.store.all("LOOP_FOLLOWED")) == 57


@pytest.mark.parametrize("seed", [3, 4])
def test_outages_and_missing_candles_never_stop_the_loop(seed):
    scene = a_month(seed, broken=True)
    assert len(scene.fills("sell")) > 10
    for idea_id, fill in book(scene.store).open_ideas().items():
        assert scene.now - fill.at < 5 * DAY, idea_id
    for idea_id, buy in buys_and_waits(scene).items():
        result = scene.result(idea_id)
        assert result is None or result["bought_at"] <= buy.at.isoformat()


def test_the_same_hour_in_the_real_ledger():
    whole = busy_hour()
    whole.hour()
    with tempfile.TemporaryDirectory(prefix="catalyst-trader-", dir="/tmp") as directory:
        root = Path(directory)
        localdb.start(root)
        try:
            scene = busy_hour(LoopStore(ManagedStore(RiskRepository(
                localdb.connection_url(root, "catalyst_risk")))))
            got = scene.hour()
            assert scene.hour() == got == whole.hour()
            for kind in ("LOOP_FILL", "LOOP_LIMIT", "LOOP_PAUSE", "LOOP_ASK", "LOOP_WAIT_MET",
                         "LOOP_FOLLOWED", "LOOP_HOUR", "LOOP_STEADY", "LOOP_VALUE"):
                saved = [[{name: value for name, value in record.items()
                           if name != "_recorded_at"} for record in store.all(kind)]
                         for store in (scene.store, whole.store)]
                assert saved[0] == saved[1] and saved[0], kind
        finally:
            localdb.stop(root)


# --- The steady part's trade ------------------------------------------------------------------


def test_the_steady_part_buys_what_its_readings_ask_for(scene):
    scene.morning(coins={"BTC": {"reading": 0.6}, "ETH": {"reading": 1.0}})
    scene.clock.set(ny(MONDAY, 8, 6))
    got = trade_steady(scene.store, scene.market, MONDAY, scene.now)
    assert got["readings"] == {"BTC": 0.6, "ETH": 1.0} and got["skipped"] is None
    assert {coin: D(share) for coin, share in got["targets"].items()} == {
        "BTC": D("0.06"), "ETH": D("0.10")}
    assert {coin: D(dollars) for coin, dollars in got["traded"].items()} == {
        "BTC": D(6000), "ETH": D(10_000)}
    assert [(fill.fill_id, fill.part, fill.side, fill.qty, fill.cost, fill.at)
            for fill in scene.fills()] == [
        (f"{MONDAY}:steady:BTC", "steady", "buy", D(60), D(18), floor(scene.now)),
        (f"{MONDAY}:steady:ETH", "steady", "buy", D(100), D(30), floor(scene.now))]
    # Once per day, whatever the prices do. Nothing is read for it again.
    scene.market.down = True
    scene.clock.move(hours=5)
    assert trade_steady(scene.store, scene.market, MONDAY, scene.now) == got
    assert len(scene.fills()) == 2 and len(scene.store.all("LOOP_STEADY")) == 1


def test_sales_come_before_buys_and_a_target_of_zero_sells_everything(scene):
    scene.morning(coins={"BTC": {"reading": 0.0}, "ETH": {"reading": 0.7}})
    scene.market.level("ETH", floor(ny(MONDAY, 6)), "0.07")
    with_steady(scene)
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.market.level("BTC", floor(ny(tuesday, 8)), "3")
    scene.market.level("ETH", floor(ny(tuesday, 8)), "0.0689")
    scene.morning(tuesday, coins={"BTC": {"reading": 0.9}, "ETH": {"reading": 0.0}})
    got = with_steady(scene, tuesday)
    assert [(fill.coin, fill.side) for fill in scene.fills()] == [
        ("ETH", "buy"), ("ETH", "sell"), ("BTC", "buy")]
    assert set(book(scene.store).held("steady")) == {"BTC"}
    assert D(got["traded"]["ETH"]) < 0 < D(got["traded"]["BTC"])


# At these prices, dollars divided by the price come out a hair below and above what is held.
@pytest.mark.parametrize(("bought", "sold"), [("219.562", "460.144"), ("121.769", "333.362"),
                                              ("304.065", "587.993"), ("160.466", "527.853")])
def test_a_target_of_zero_leaves_no_crumbs(scene, bought, sold):
    tuesday = MONDAY + DAY
    scene.market.level("BTC", floor(ny(MONDAY, 6)), bought)
    scene.market.level("BTC", floor(ny(tuesday, 8)), sold)
    scene.morning(coins={"BTC": {"reading": 1.0}, "ETH": {"reading": 0.0}})
    with_steady(scene)
    scene.morning(tuesday, coins={"BTC": {"reading": 0.0}, "ETH": {"reading": 0.0}})
    with_steady(scene, tuesday)
    assert len(scene.fills()) == 2 and book(scene.store).held("steady") == {}


def test_a_smaller_target_sells_a_part_and_a_small_difference_nothing(scene):
    with_steady(scene)
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday, coins={"BTC": {"reading": 0.4}, "ETH": {"reading": 1.0}})
    got = with_steady(scene, tuesday)
    assert set(got["traded"]) == {"BTC"} and got["skipped"] is None
    assert near(got["traded"]["BTC"], D("99940") * D("0.04") - 10_000)
    assert near(book(scene.store).held("steady")["BTC"] * 100, D("99940") * D("0.04"))


def test_a_coin_without_a_reading_or_a_price_is_left_alone(scene):
    with_steady(scene)
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday, coins={"BTC": {"reading": None}, "ETH": {"reading": 0.0}})
    scene.market.drop_hour("ETH", floor(ny(tuesday, 8)))
    got = with_steady(scene, tuesday)
    assert got["traded"] == {} and got["targets"]["BTC"] is None
    assert got["skipped"] == ("BTC has no trend reading this morning, so it was left alone. "
                              "ETH has no price this hour, so it was left alone.")
    assert len(scene.fills()) == 2


def test_an_account_that_cannot_be_valued_is_not_traded(scene):
    scene.bought({"coin": "LTC"})
    for hour in range(30):
        scene.market.drop_hour("LTC", floor(ny(MONDAY, 9)) + hour * HOUR)
    tuesday = MONDAY + DAY
    scene.until(ny(tuesday, 7))
    scene.morning(tuesday, coins={"BTC": {"reading": 1.0}})
    scene.clock.set(ny(tuesday, 12))
    got = trade_steady(scene.store, scene.market, tuesday, scene.now)
    assert got["traded"] == {} and "cannot be valued" in got["skipped"]


def test_the_steady_part_never_spends_more_than_there_is(scene):
    scene.morning(coins={"BTC": {"reading": 0.5}, "ETH": {"reading": 1.0}})
    spent = Book(D(100_000)).buy("ideas", "LTC", D(92_000), D(100), D("0.003"), floor(scene.now),
                                 "test", "-")
    scene.put("LOOP_FILL", "loop:fill:test", to_record(spent))
    got = trade_steady(scene.store, scene.market, MONDAY, scene.clock.set(ny(MONDAY, 8, 6)))
    assert set(got["traded"]) == {"BTC"}
    assert got["skipped"] == "There was not enough cash to buy ETH."


def test_the_steady_part_needs_its_sheet_and_coinbase(scene):
    with pytest.raises(ValueError, match="no morning sheet"):
        trade_steady(scene.store, scene.market, MONDAY, scene.now)
    scene.morning()
    scene.market.down = True
    with pytest.raises(MarketDown):
        trade_steady(scene.store, scene.market, MONDAY, scene.now)
    assert scene.store.all("LOOP_STEADY") == scene.store.all("LOOP_FILL") == []


def test_a_crash_in_the_steady_trade_leaves_nothing(scene, monkeypatch):
    scene.morning(coins={"BTC": {"reading": 1.0}, "ETH": {"reading": 1.0}})
    put = MemoryStore._Transaction.put

    def failing(self, kind, *args):
        if kind == "LOOP_STEADY":
            raise KeyboardInterrupt
        return put(self, kind, *args)

    with monkeypatch.context() as patch:
        patch.setattr(MemoryStore._Transaction, "put", failing)
        with pytest.raises(KeyboardInterrupt):
            with_steady(scene)
    assert scene.fills() == []
    assert len(with_steady(scene)["traded"]) == len(scene.fills()) == 2


# --- The account, open trades and stored fills ------------------------------------------------


def test_the_account_adds_up(scene):
    scene.bought()
    trade_steady(scene.store, scene.market, MONDAY, scene.now)
    scene.market.level("SOL", floor(ny(MONDAY, 11)), 110)
    scene.clock.set(ny(MONDAY, 11))
    got = account(scene.store, scene.market, scene.now)
    assert list(got) == ["value", "cash", "steady", "ideas", "steady_gain", "ideas_gain",
                         "prices"]
    assert near(got["ideas"], 2750) and near(got["ideas_gain"], "242.50")
    assert near(got["value"], D(got["cash"]) + D(got["steady"]) + D(got["ideas"]))
    assert near(got["value"], 100_000 + D(got["steady_gain"]) + D(got["ideas_gain"]))
    assert got["prices"]["SOL"] == "110" and json.loads(json.dumps(got)) == got
    assert scene.hour(ny(MONDAY, 11))["value"] == got["value"]


def test_an_account_with_an_unpriced_coin_has_no_value(scene):
    scene.bought()
    for hour in range(26):
        scene.market.drop_hour("SOL", floor(ny(MONDAY, 9)) + hour * HOUR)
    scene.clock.set(ny(MONDAY + DAY, 8))  # The last candle ended 23 hours ago.
    assert near(account(scene.store, scene.market, scene.now)["value"], "99992.50")
    scene.clock.set(ny(MONDAY + DAY, 9))
    got = account(scene.store, scene.market, scene.now)
    assert got["value"] is None
    assert (got["ideas"], got["ideas_gain"], got["prices"]) == (None, None, {})
    assert (got["steady"], got["steady_gain"]) == ("0", "0") and near(got["cash"], "97492.50")


def test_open_trades_are_ready_for_the_scanner(scene):
    (idea,) = scene.bought()
    trades = open_trades(scene.store)
    assert trades == [{
        "idea_id": idea, "coin": "SOL", "view": "The seller has sold 82% of its coins.",
        "breaks_if": ["The seller buys back 82%.", "The reading falls below 50%."],
        "bought_at": "2026-12-28T14:00:00+00:00", "bought_price": "100", "exit_price": "92",
        "target": "120", "ends": "2027-01-09"}]
    assert json.loads(json.dumps(trades)) == trades
    answer = {"market_view": "-", "what_changed": "-", "cash_better": True,
              "forecasts": [{"coin": coin, "p7": 0.5, "p1": 0.5} for coin in COINS],
              "open_ideas": [{"idea_id": idea, "broken": True, "url": None,
                              "condition": trades[0]["breaks_if"][1],
                              "fact": "market.btc_reading"}]}
    assert check_forecast(answer, trades, facts_sheet(MONDAY), None) == []
    scene.market.set_hour("SOL", floor(ny(MONDAY, 9)), 100, 125, 100, 120)
    scene.hour(ny(MONDAY, 10))
    assert open_trades(scene.store) == []


def test_a_fill_is_stored_with_every_digit():
    fill = Book(D(100_000)).buy("ideas", "SHIB", D("2499.99"), D("0.0000071234"), D("0.0035"),
                                datetime(2026, 12, 28, 14, tzinfo=UTC), "2026-12-28-SHIB", "-")
    store = MemoryStore()
    store.put("LOOP_FILL", "loop:fill:test", to_record(fill), fill.at)
    (record,) = store.all("LOOP_FILL")
    assert from_record(record) == fill
    assert record["price"] == "0.0000071234" and record["at"] == "2026-12-28T14:00:00+00:00"
    assert loop_day(fill.at) == MONDAY
