"""The separate calculation and the ten-day test (design section 10).

Most records here are written by hand from the plan's record table, not by the code that the
separate calculation checks. At the end, it is held against runs of the real engine.
"""

import ast
import copy
import json
import random
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from functools import cache, partial
from pathlib import Path
from statistics import mean, median

import pytest

from catalyst_lab.loop import engine
from catalyst_lab.loop import recheck as module
from catalyst_lab.loop.days import reference_time, run_time
from catalyst_lab.loop.market import MarketDown
from catalyst_lab.loop.recheck import acceptance, recheck
from catalyst_lab.loop.rehearsal import draft, made_up
from catalyst_lab.loop.rules import COINS
from catalyst_lab.loop.store import MemoryStore
from tests.loop_kit import Clock, FakeMarket, facts_sheet
from tests.test_loop_engine import Calm, Scene, Walk, engine_data, ny, releases, says

FIRST = date(2026, 12, 28)  # A Monday.
DAY, HOUR, MINUTE = timedelta(days=1), timedelta(hours=1), timedelta(minutes=1)
SEVEN = run_time(FIRST)
DECIDED = SEVEN + HOUR + 20 * MINUTE
BOUGHT = SEVEN + 2 * HOUR  # The first full hour after the decision.
SOL = f"{FIRST}-SOL"
RATE = D("0.0035")  # 0.25% and the spread of a coin that trades 20 million dollars a day.
JUDGES = ("judge_lead", "judge_second")
LINES = ("untouched", "nothing_lost", "no_lesson_seen", "forecasts", "same_grades")


# --- Records by hand --------------------------------------------------------------------------


def put(store, kind, key, body, at):
    assert store.put(kind, f"loop:{key}", body, at), key


def change(store, key, at=None, recorded_at=None, **fields):
    """Rewrite a record, which the ledger itself would never allow."""
    kind, text, recorded = store._rows[f"loop:{key}"]
    packed = json.loads(text)
    packed["data"].update(json.loads(json.dumps(fields, default=str)))
    if at:
        packed["at"], recorded = at.isoformat(), at
    store._rows[f"loop:{key}"] = kind, json.dumps(packed), recorded_at or recorded


def forget(store, key):
    del store._rows[f"loop:{key}"]


def started(rehearsal=False):
    store = MemoryStore()
    put(store, "LOOP_START", "start", {"start_cash": "100000", "rehearsal": rehearsal},
        SEVEN + 5 * MINUTE)
    return store


def sheet(day):
    volumes = dict.fromkeys(COINS, 20_000_000.0) | {"BTC": 2e9, "ETH": 2e8}
    return facts_sheet(day, coins={coin: {"dvol30": v} for coin, v in volumes.items()})


def put_memo(store, coin="SOL", day=FIRST, *, decision="fund", back_again=None, **terms):
    draft = {"coin": coin, "kind": "event", "entry_max": "105", "exit_price": "92",
             "target": "120", "hold_days": 5, **terms}
    idea_id, at = f"{day}-{coin}", run_time(day) + HOUR + 20 * MINUTE
    put(store, "LOOP_MEMO", f"{day}:memo", {
        "arm": "plain-1", "reasons": ["It is Monday"], "view": "", "no_trade_reason": None,
        "ideas": [{"idea_id": idea_id, "draft": draft, "problems": [], "judged": True,
                   "back_again": back_again}]}, at - 10 * MINUTE)
    put(store, "LOOP_PACKET", f"idea:{idea_id}:packet",
        {"packet": {"memo": {"coin": coin, "view": "Sellers are done."}}}, at - 9 * MINUTE)
    put(store, "LOOP_DECISION", f"idea:{idea_id}:decision",
        {"idea_id": idea_id, "coin": coin, "kind": "event", "result": decision, "answers": {},
         "gates": [], "expected_gain": 0.03, "steady_coin": False}, at)
    for seat in JUDGES if decision != "not_judged" else ():
        put(store, "LOOP_VERDICT", f"idea:{idea_id}:judge:{seat}",
            {"idea_id": idea_id, "seat": seat, "answer": decision}, at - 5 * MINUTE)
    return idea_id


def put_followed(store, idea_id, status, bought=None, closed=None, result=None, at=None):
    """``bought`` and ``closed`` are a time and a price each."""
    bought, closed = bought or (None, None), closed or (None, None)
    put(store, "LOOP_FOLLOWED", f"idea:{idea_id}:followed",
        {"idea_id": idea_id, "coin": idea_id[11:], "kind": "event", "status": status,
         "bought_at": bought[0], "bought_price": bought[1], "closed_at": closed[0],
         "closed_price": closed[1], "result": result},
        at or (closed[0] or SEVEN + DAY) + HOUR)


def put_trade(store, part, coin, side, qty, price, hour, *, rate=RATE, idea_id=None, cost=None):
    qty, price = D(str(qty)), D(str(price))
    cost = qty * price * rate if cost is None else D(str(cost))
    fill_id = f"{hour:%Y%m%d%H}-{part}-{coin}-{side}"
    put(store, "LOOP_FILL", f"fill:{fill_id}",
        {"fill_id": fill_id, "part": part, "coin": coin, "side": side, "qty": qty, "price": price,
         "cost": cost, "at": hour, "idea_id": idea_id, "reason": "By the rules"},
        hour + 5 * MINUTE)
    return cost


def put_hours(store, start, end, skip=(), no_price=(), no_candle=(), no_bitcoin=(), **changes):
    """``no_price`` and ``no_candle`` are the hours in which SOL had none, and ``no_bitcoin`` those
    in which Bitcoin had no price."""
    while start < end:
        if start not in skip:
            put(store, "LOOP_HOUR", f"hour:{start.isoformat()}",
                {"hour": start, "problems": [], "waiting": {}, "value": None,
                 "no_price": ["SOL"] * (start in no_price) + ["BTC"] * (start in no_bitcoin),
                 "no_candle": ["SOL"] if start in no_candle else [],
                 "steady_gain": None, "ideas_gain": None, **changes}, start + 5 * MINUTE)
        start += HOUR


def flat(market, coin, start, hours):
    for n in range(hours):
        market.set_hour(coin, start + n * HOUR, 100, 101, 99, 100)


def graded(chances, start, end):
    """The grade of one morning, the way a person would do it with a list."""
    moves = {c: float(D(end[c]) / D(start[c])) - 1 for c in COINS if start[c] and end[c]}
    middle, chance = median(moves.values()), median(chances.values())
    coins = {}
    for coin in COINS:
        right = None
        if coin in moves:
            if moves[coin] == middle or chances[coin] == chance:
                right = 0.5
            else:
                right = 1.0 if (moves[coin] > middle) == (chances[coin] > chance) else 0.0
        coins[coin] = {"move": moves.get(coin), "right": right}
    marks = [row["right"] for row in coins.values() if row["right"] is not None]
    return {"median": middle, "coins": coins, "score": mean(marks), "graded": len(marks)}


class Run:
    """Twelve ordinary days: two scanners of forecasts, steady trades, a funded idea that reaches
    its target and a rejected one that reaches its exit."""

    def __init__(self, days=12):
        self.clock = Clock()
        self.market = FakeMarket(self.clock, drift={"BTC": 0.0005})
        self.clock.set(run_time(FIRST + days * DAY) - MINUTE)
        for coin in ("SOL", "AVAX"):
            flat(self.market, coin, SEVEN, days * 24)
        self.target_hour = SEVEN + 2 * DAY + 5 * HOUR
        self.market.set_hour("SOL", self.target_hour, 100, 125, 99, 110)
        self.exit_hour = SEVEN + 8 * DAY + 5 * HOUR
        self.market.set_hour("AVAX", self.exit_hour, 95, 96, 90, 95)
        self.store = started()
        self.cash, self.held, self.paid = D(100000), defaultdict(D), defaultdict(D)
        for n in range(days):
            self.day(FIRST + n * DAY)

    def trade(self, part, coin, side, qty, price, hour, rate=RATE, idea_id=None):
        cost = put_trade(self.store, part, coin, side, qty, price, hour, rate=rate,
                         idea_id=idea_id)
        sign = 1 if side == "buy" else -1
        self.cash -= sign * qty * price + cost
        self.paid[part] += sign * qty * price + cost
        self.held[part, coin] += sign * qty

    def worth(self, part, hour):
        return sum((qty * self.market.hour_open(coin, hour)
                    for (owner, coin), qty in self.held.items() if owner == part), D(0))

    def day(self, day):
        seven, eight = run_time(day), reference_time(day)
        for n in range(24):
            hour = seven + n * HOUR
            if n == 1:
                self.morning(day, seven)
            if hour == BOUGHT:
                self.trade("ideas", "SOL", "buy", (self.value(hour) * D("0.025")) / 100, D(100),
                           hour, idea_id=SOL)
            if hour == self.target_hour + HOUR:
                self.trade("ideas", "SOL", "sell", self.held["ideas", "SOL"], D(120), hour,
                           idea_id=SOL)
                put_followed(self.store, SOL, "TARGET_HIT", (BOUGHT, "100"),
                             (self.target_hour, "120"), 2.40375)
            if hour == self.exit_hour + HOUR:
                put_followed(self.store, "2027-01-04-AVAX", "EXIT_HIT",
                             (SEVEN + 7 * DAY + 2 * HOUR, "100"), (self.exit_hour, "92"), -1.084)
            put_hours(self.store, hour, hour + HOUR)
            if n == 1:
                self.after_eight(day, eight)
            if n == 2:
                self.after_nine(day, eight)

    def value(self, hour):
        return self.cash + self.worth("steady", hour) + self.worth("ideas", hour)

    def morning(self, day, seven):
        put(self.store, "LOOP_FACTS", f"{day}:facts", sheet(day), seven + 5 * MINUTE)
        steady, ideas = self.worth("steady", seven), self.worth("ideas", seven)
        put(self.store, "LOOP_VALUE", f"{day}:value", {
            "value": self.cash + steady + ideas, "cash": self.cash, "steady": steady,
            "ideas": ideas, "steady_gain": steady - self.paid["steady"],
            "ideas_gain": ideas - self.paid["ideas"],
            "prices": {coin: self.market.hour_open(coin, seven)
                       for (_, coin), qty in self.held.items() if qty}}, seven + 5 * MINUTE)
        put(self.store, "LOOP_NEWS", f"{day}:news", {"items": [], "dropped": 0},
            seven + 10 * MINUTE)
        for arm in ("plain-1", "lessons-1"):
            rng = random.Random(f"{day}{arm}")
            put(self.store, "LOOP_FORECAST", f"{day}:forecast:{arm}", {
                "arm": arm, "version": "v1", "lessons_shown": [], "forecasts": {
                    coin: {"p7": round(rng.random(), 2), "p1": round(rng.random(), 2)}
                    for coin in COINS}}, seven + 20 * MINUTE)

    def after_eight(self, day, eight):
        value, readings, targets, traded = self.value(eight), {}, {}, {}
        wanted = {}
        for coin in ("BTC", "ETH"):
            closes = [bar.close for bar in self.market.daily(coin, day - DAY, 366)]
            above = [closes[-1] > mean(closes[-n:]) for n in (20, 50, 100, 150, 200)]
            higher = [closes[-1] > closes[-1 - n] for n in (28, 56, 90, 180, 365)]
            readings[coin] = sum(above + higher) / 10
            targets[coin] = D(sum(above + higher)) / 100
            price = self.market.hour_open(coin, eight)
            wanted[coin] = targets[coin] * value - self.held["steady", coin] * price, price
        for coin, (dollars, price) in wanted.items():
            if abs(dollars) >= value * D("0.005"):
                traded[coin] = dollars
                self.trade("steady", coin, "buy" if dollars > 0 else "sell", abs(dollars) / price,
                           price, eight, rate=D("0.0030"))
        put(self.store, "LOOP_STEADY", f"{day}:steady", {
            "readings": readings, "targets": targets, "traded": traded, "skipped": None},
            eight + 5 * MINUTE)
        if day == FIRST:
            put_memo(self.store)
        if day == FIRST + 7 * DAY:
            put_memo(self.store, "AVAX", day, decision="reject")

    def after_nine(self, day, eight):
        prices = {coin: self.market.hour_open(coin, eight) for coin in COINS}
        put(self.store, "LOOP_PRICES", f"{day}:prices", {"prices": prices}, eight + 65 * MINUTE)
        for ahead in (1, 7):
            before = day - ahead * DAY
            if before < FIRST:
                continue
            start = self.store.get(f"loop:{before}:prices")["prices"]
            for arm in ("plain-1", "lessons-1"):
                said = self.store.get(f"loop:{before}:forecast:{arm}")["forecasts"]
                chances = {coin: row[f"p{ahead}"] for coin, row in said.items()}
                put(self.store, "LOOP_GRADE", f"{before}:grade:{ahead}:{arm}",
                    {"day": before, "horizon": ahead, "arm": arm,
                     **graded(chances, start, prices)}, eight + 66 * MINUTE)
        put(self.store, "LOOP_RECHECK", f"{day}:recheck", {"differences": []},
            eight + 67 * MINUTE)
        put(self.store, "LOOP_DONE", f"{day}:done", {
            "day": day, "started_by": "timer", "missed": [], "complete": True},
            eight + 68 * MINUTE)


@cache
def _twelve_days():
    return Run()


@pytest.fixture
def run():
    """A copy, so that a test can change what it likes."""
    made, new = _twelve_days(), object.__new__(Run)
    new.store, new.market = MemoryStore(), copy.deepcopy(made.market)
    new.store._rows.update(made.store._rows)
    new.clock = new.market.clock
    new.target_hour, new.today = made.target_hour, FIRST + 11 * DAY
    return new


def one_line(lines, *words):
    assert len(lines) == 1, lines
    for word in words:
        assert word in lines[0], lines[0]


# --- The separate calculation: a run without mistakes -----------------------------------------


def test_a_correct_run_has_no_differences(run):
    assert len(run.store.all("LOOP_FILL")) >= 4  # Both steady coins and the idea did trade.
    assert recheck(run.store, run.market, run.today) == []


def test_an_empty_ledger_has_no_differences(run):
    assert recheck(MemoryStore(), run.market, run.today) == []


def test_when_coinbase_is_down_nothing_is_said(run):
    run.market.down = True
    with pytest.raises(MarketDown):
        recheck(run.store, run.market, run.today)


def test_only_the_ten_days_up_to_the_day_are_checked(run):
    change(run.store, f"{FIRST}:grade:1:plain-1", score=0.99)  # Graded on day 2 of 12.
    assert recheck(run.store, run.market, FIRST) == []
    one_line(recheck(run.store, run.market, FIRST + 1 * DAY), "0.99")
    one_line(recheck(run.store, run.market, FIRST + 10 * DAY), "0.99")
    assert recheck(run.store, run.market, FIRST + 11 * DAY) == []


# --- Forecast grades --------------------------------------------------------------------------


def test_a_changed_grade_is_found(run):
    day = FIRST + 3 * DAY
    grade = run.store.get(f"loop:{day}:grade:7:plain-1")
    coins = copy.deepcopy(grade["coins"])
    coins["ADA"]["right"] = 1.0 - coins["ADA"]["right"] if coins["ADA"]["right"] != 0.5 else 1.0
    change(run.store, f"{day}:grade:7:plain-1", coins=coins)
    one_line(recheck(run.store, run.market, run.today), "7-day", "31 December 2026", "ADA",
             "without lessons")


@pytest.mark.parametrize("field, value", [("score", 0.123), ("median", 0.5), ("graded", 32)])
def test_each_part_of_a_grade_is_compared(run, field, value):
    change(run.store, f"{FIRST + 3 * DAY}:grade:1:lessons-1", **{field: value})
    one_line(recheck(run.store, run.market, run.today), "1-day", "with lessons", str(value))


def test_a_changed_move_is_found(run):
    key = f"{FIRST + 3 * DAY}:grade:1:plain-1"
    coins = copy.deepcopy(run.store.get(f"loop:{key}")["coins"])
    coins["XRP"]["move"] += 0.001
    change(run.store, key, coins=coins)
    one_line(recheck(run.store, run.market, run.today), "XRP")


def by_hand(start_day, prices_at_end, chances, **grade):
    """One 7-day grade of 33 coins that all started at 100."""
    clock = Clock(datetime(2027, 3, 1, tzinfo=UTC))
    market, store, end_day = FakeMarket(clock), started(), start_day + 7 * DAY
    clock.set(reference_time(end_day) + 2 * HOUR)
    for coin, price in zip(COINS, prices_at_end, strict=True):
        market.set_hour(coin, reference_time(start_day), 100, 101, 99, 100)
        market.set_hour(coin, reference_time(end_day), price, price, price, price)
    for day, prices in ((start_day, [100] * 33), (end_day, prices_at_end)):
        put(store, "LOOP_PRICES", f"{day}:prices",
            {"prices": {coin: str(p) for coin, p in zip(COINS, prices, strict=True)}},
            reference_time(day) + 65 * MINUTE)
    put(store, "LOOP_FORECAST", f"{start_day}:forecast:plain-1", {
        "arm": "plain-1", "forecasts": {coin: {"p7": chance, "p1": 0.5}
                                        for coin, chance in zip(COINS, chances, strict=True)}},
        run_time(start_day) + 20 * MINUTE)
    put(store, "LOOP_GRADE", f"{start_day}:grade:7:plain-1",
        {"day": start_day, "horizon": 7, "arm": "plain-1", **grade}, clock.now())
    return recheck(store, market, end_day)


@pytest.mark.parametrize("start_day", [date(2027, 1, 4), date(2027, 3, 8)])
def test_a_grade_worked_by_hand_also_across_the_clock_change(start_day):
    # Coin number n ends at 100 + n, so the middle coin is number 16, at +16%. The chances rise
    # with n too, except that the first two are swapped with the last two: 28 right, 4 wrong and
    # the middle one half. (28 + 0.5) / 33.
    numbers = list(range(33))
    chances = [n / 100 for n in [31, 32, *numbers[2:31], 0, 1]]
    right = [0.0, 0.0] + [1.0] * 14 + [0.5] + [1.0] * 14 + [0.0, 0.0]
    coins = {coin: {"move": n / 100, "right": right[n]}
             for n, coin in enumerate(COINS)}
    good = {"median": 0.16, "coins": coins, "score": 28.5 / 33, "graded": 33}
    ends = [100 + n for n in numbers]
    assert by_hand(start_day, ends, chances, **good) == []
    one_line(by_hand(start_day, ends, chances, **{**good, "score": 29 / 33}), "0.8788", "0.8636")


def test_a_coin_exactly_at_the_middle_chance_counts_half():
    # Everyone gets the same chance: all 33 are at the scanner's own middle.
    coins = {coin: {"move": n / 100, "right": 0.5} for n, coin in enumerate(COINS)}
    assert by_hand(date(2027, 1, 4), [100 + n for n in range(33)], [0.5] * 33, median=0.16,
                   coins=coins, score=0.5, graded=33) == []


def test_a_stored_price_that_differs_from_the_market_is_found(run):
    day = FIRST + 11 * DAY
    prices = run.store.get(f"loop:{day}:prices")["prices"]
    change(run.store, f"{day}:prices", prices={**prices, "ADA": "123.5"})
    lines = recheck(run.store, run.market, run.today)
    assert any("123.5" in line and "08:00" in line and "ADA" in line for line in lines)


def test_a_price_that_is_missing_now_is_not_a_difference(run):
    run.market.drop_hour("ADA", reference_time(FIRST + 5 * DAY))
    assert recheck(run.store, run.market, run.today) == []


def test_a_price_that_was_missing_then_stays_unknown(run):
    end = FIRST + 11 * DAY
    prices = {**run.store.get(f"loop:{end}:prices")["prices"], "ADA": None}
    change(run.store, f"{end}:prices", prices=prices)
    for ahead in (1, 7):
        start = end - ahead * DAY
        for arm in ("plain-1", "lessons-1"):
            said = run.store.get(f"loop:{start}:forecast:{arm}")["forecasts"]
            fresh = graded({coin: row[f"p{ahead}"] for coin, row in said.items()},
                           run.store.get(f"loop:{start}:prices")["prices"], prices)
            assert fresh["graded"] == 32 and fresh["coins"]["ADA"]["right"] is None
            change(run.store, f"{start}:grade:{ahead}:{arm}", **fresh)
    assert recheck(run.store, run.market, run.today) == []


def test_a_grade_without_its_forecast_or_prices_is_found(run):
    forget(run.store, f"{FIRST + 3 * DAY}:forecast:plain-1")
    lines = recheck(run.store, run.market, run.today)
    assert len(lines) == 2 and all("no stored forecast" in line for line in lines)


# --- What became of an idea -------------------------------------------------------------------


def followed(candles=(), dropped=(), days=8, *, terms=None, back_again=None, seen=None,
             skip=(), no_price=(), no_candle=(), **record):
    """What the second calculation says about one idea in SOL. Every hour is quiet at 100, except
    for ``candles``: hours after the first one it can be bought in, then open, high, low, close.
    The result was recorded five minutes after the hour ``seen``."""
    clock = Clock()
    market, store = FakeMarket(clock), started()
    clock.set(SEVEN + days * DAY)
    flat(market, "SOL", SEVEN, days * 24)
    for n, *candle in candles:
        market.set_hour("SOL", BOUGHT + n * HOUR, *candle)
    for n in dropped:
        market.drop_hour("SOL", BOUGHT + n * HOUR)
    put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), SEVEN + 5 * MINUTE)
    # A later sheet with higher costs. The idea keeps those of its own day.
    put(store, "LOOP_FACTS", f"{FIRST + DAY}:facts",
        facts_sheet(FIRST + DAY, coins={"SOL": {"dvol30": 500_000.0}}), SEVEN + DAY + 5 * MINUTE)
    put_memo(store, decision="reject", back_again=back_again, **(terms or {}))
    put_hours(store, SEVEN, clock.now(), skip=set(map(at, skip)),
              no_price=set(map(at, no_price)), no_candle=set(map(at, no_candle)))
    put_followed(store, SOL, at=clock.now() - HOUR if seen is None else at(seen) + 5 * MINUTE,
                 **record)
    return recheck(store, market, FIRST + days * DAY)


def at(n):
    return BOUGHT + n * HOUR


QUIET = (100, 101, 99, 100)
OUTCOMES = {  # A sale is dated at the start of the hour it was made in.
    # (92 x 0.9965 - 100 x 1.0035) / 8
    "exit": dict(candles=[(3, 100, 101, 91, 95)], status="EXIT_HIT", bought=(at(0), "100"),
                 closed=(at(3), "92"), result=-1.084),
    "exit is touched exactly": dict(
        candles=[(3, 100, 101, 92, 95)], status="EXIT_HIT", bought=(at(0), "100"),
        closed=(at(3), "92"), result=-1.084),
    # (90 x 0.9965 - 100.35) / 8
    "gap through the exit": dict(
        candles=[(3, 90, 95, 88, 95)], status="EXIT_HIT", bought=(at(0), "100"),
        closed=(at(3), "90"), result=-1.333125),
    "exit first in the same hour": dict(
        candles=[(3, 100, 125, 91, 100)], status="EXIT_HIT", bought=(at(0), "100"),
        closed=(at(3), "92"), result=-1.084),
    # (120 x 0.9965 - 100.35) / 8
    "target": dict(candles=[(3, 100, 125, 99, 110)], status="TARGET_HIT",
                   bought=(at(0), "100"), closed=(at(3), "120"), result=2.40375),
    "a gap above the target still sells at the target": dict(
        candles=[(3, 130, 135, 129, 130)], status="TARGET_HIT", bought=(at(0), "100"),
        closed=(at(3), "120"), result=2.40375),
    "exit in the hour it was bought": dict(
        candles=[(0, 100, 101, 91, 95)], status="EXIT_HIT", bought=(at(0), "100"),
        closed=(at(0), "92"), result=-1.084),
    # (100 x 0.9965 - 100.35) / 8, five days later to the hour.
    "time is up": dict(status="TIME_UP", bought=(at(0), "100"), closed=(at(120), "100"),
                       result=-0.0875),
    "the hour that time is up in opens first": dict(
        candles=[(120, 98, 99, 80, 90)], status="TIME_UP", bought=(at(0), "100"),
        closed=(at(120), "98"), result=(98 * 0.9965 - 100.35) / 8),
    "time is up and an hour has no candle": dict(
        dropped=[120, 121], status="TIME_UP", bought=(at(0), "100"), closed=(at(122), "100"),
        result=-0.0875),
    "no price for a day after its time": dict(
        dropped=range(120, 145), status="UNKNOWN", bought=(at(0), "100")),
    "never cheap enough": dict(
        candles=[(n, 106, 107, 100, 106) for n in range(22)], status="NEVER_BOUGHT"),
    "cheap enough in the third hour": dict(
        candles=[(0, 106, 107, 100, 106), (1, 105.5, 107, 100, 106), (2, 105, 107, 100, 106),
                 (5, 100, 125, 99, 110)], status="TARGET_HIT", bought=(at(2), "105"),
        closed=(at(5), "120"), result=(120 * 0.9965 - 105 * 1.0035) / 13),
    "no candle in the first hour": dict(
        dropped=[0], candles=[(3, 100, 101, 91, 95)], status="EXIT_HIT", bought=(at(1), "100"),
        closed=(at(3), "92"), result=-1.084),
    "a price at the exit before it was bought ends it": dict(
        candles=[(0, 92, 93, 90, 92), (3, 100, 125, 99, 110)], status="NEVER_BOUGHT"),
    "too dear and then below the exit": dict(
        candles=[(0, 106, 107, 91, 91), (1, 91, 101, 91, 100)], status="NEVER_BOUGHT"),
    # A low inside an hour that was too dear to buy in says nothing. Only its first price counts.
    "too dear, down to the exit and back": dict(
        candles=[(0, 106, 107, 91, 100), (3, 100, 125, 99, 110)], status="TARGET_HIT",
        bought=(at(1), "100"), closed=(at(3), "120"), result=2.40375),
}


@pytest.mark.parametrize("case", OUTCOMES.values(), ids=OUTCOMES)
def test_an_idea_ends_the_way_its_plan_says(case):
    assert followed(**case) == []


WRONG = {
    "another price": dict(OUTCOMES["exit"], closed=(at(3), "92.5")),
    "another result": dict(OUTCOMES["exit"], result=-1.0),
    "another end": dict(OUTCOMES["exit first in the same hour"], status="TARGET_HIT",
                        closed=(at(3), "120"), result=2.40375),
    "a later end": dict(OUTCOMES["exit"], closed=(at(4), "92")),
    "a later start": dict(OUTCOMES["exit"], bought=(at(1), "100")),
    "never bought": dict(candles=[(3, 100, 101, 91, 95)], status="NEVER_BOUGHT"),
    "bought all the same": dict(OUTCOMES["never cheap enough"], status="TIME_UP",
                                bought=(at(0), "106"), closed=(at(120), "100"), result=-0.4),
    "a result that was left out": dict(OUTCOMES["exit"], result=None),
    "bought after a price below the exit": dict(
        candles=[(0, 91, 93, 90, 92), (3, 100, 125, 99, 110)], status="TARGET_HIT",
        bought=(at(1), "100"), closed=(at(3), "120"), result=2.40375),
    "no result where there is one": dict(OUTCOMES["exit"], status="TIME_UP"),
    "unknown although there was a price": dict(status="UNKNOWN", bought=(at(0), "100")),
}


@pytest.mark.parametrize("case", WRONG.values(), ids=WRONG)
def test_a_changed_idea_result_is_found(case):
    one_line(followed(**case), "SOL", "28 December 2026")


@pytest.mark.parametrize("dropped", [[0], [3]])
def test_an_idea_whose_candle_is_gone_now_cannot_be_checked(dropped):
    assert followed(**dict(OUTCOMES["exit"], dropped=dropped)) == []


def test_a_price_that_ended_an_idea_may_be_gone_now():
    """The record says neither when nor at what price it ended, so a gap before the second
    calculation's own purchase leaves it open."""
    ended = dict(candles=[(1, 100, 101, 91, 95)], status="NEVER_BOUGHT")
    assert followed(**ended, dropped=[0]) == []
    one_line(followed(**ended, dropped=[2]), "never bought")


def test_a_result_is_unknown_without_a_purchase_only_when_no_candle_is_left():
    assert followed(status="UNKNOWN", dropped=range(-2, 200)) == []
    one_line(followed(status="UNKNOWN", dropped=range(5)), "unknown")
    one_line(followed(status="UNKNOWN", bought=(at(0), "100"), dropped=range(1, 5)), "unknown")


def test_an_idea_brought_back_may_go_without_a_result():
    without = dict(OUTCOMES["exit"], result=None)
    assert followed(**without, back_again="2026-12-21-SOL") == []
    assert len(followed(**without)) == 1


def test_a_result_does_not_wait_for_a_candle_that_nobody_could_expect():
    """Its time was up in an hour without a price, and an hour later that hour had no candle
    either. So the price of the next hour counted. The candle came after that."""
    late = dict(candles=[(120, 98, 99, 97, 98), (121, 97, 98, 96, 97)], seen=121,
                status="TIME_UP", bought=(at(0), "100"), closed=(at(121), "97"),
                result=(97 * 0.9965 - 100.35) / 8)
    assert followed(**late, no_price=[120], no_candle=[121]) == []
    assert followed(**late, skip=[120], no_candle=[121]) == []  # That hour was not checked.
    for known in (dict(no_price=[120]), dict(no_candle=[121]), dict(skip=[120]), {}):
        one_line(followed(**late, **known), "ended differently", "09:00 on 2 January 2027 for 98")
    # An hour earlier the same thing changes nothing, and neither does it a day later.
    one_line(followed(**late, no_price=[119], no_candle=[120]), "ended differently")
    one_line(followed(**{**late, "seen": 145}, no_price=[120], no_candle=[121]),
             "ended differently")


# --- Trades -----------------------------------------------------------------------------------


def traded(candles=(), dropped=(), skip=(), sale=None, hours=30, qty=25, *, price=100,
           terms=None, before=None, sale_rate=RATE, bought=0, no_price=(), no_candle=(),
           no_bitcoin=(), problems=(), day=FIRST + DAY, decision="fund", **buy):
    """What the second calculation says about one idea in SOL that was bought with money: 2.5% of
    100,000 dollars at 100. All hours are counted from the first one it can be bought in. ``sale``
    is an hour and a price."""
    clock = Clock()
    market, store = FakeMarket(clock), started()
    clock.set(BOUGHT + hours * HOUR + 10 * MINUTE)
    flat(market, "SOL", SEVEN, hours + 3)
    for n, *candle in candles:
        market.set_hour("SOL", at(n), *candle)
    for n in dropped:
        market.drop_hour("SOL", at(n))
    put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), SEVEN + 5 * MINUTE)
    put_memo(store, decision=decision, **(terms or {}))
    put_hours(store, SEVEN, at(hours) + HOUR, skip=set(map(at, skip)), problems=problems,
              no_price=set(map(at, no_price)), no_candle=set(map(at, no_candle)),
              no_bitcoin=set(map(at, no_bitcoin)))
    if before:
        before(store)
    put_trade(store, "ideas", "SOL", "buy", qty, price, at(bought), idea_id=SOL, **buy)
    if sale:
        put_trade(store, "ideas", "SOL", "sell", qty, sale[1], at(sale[0]), idea_id=SOL,
                  rate=sale_rate)
    return recheck(store, market, day)


def test_a_right_buy_and_every_right_sale_agree():
    assert traded() == []
    assert traded([(3, 100, 101, 91, 95)], sale=(4, 92)) == []
    assert traded([(3, 90, 95, 88, 95)], sale=(4, 90)) == []
    assert traded([(3, 100, 125, 99, 110), (4, 111, 112, 110, 111)], sale=(4, 120)) == []
    assert traded([(3, 100, 125, 91, 110)], sale=(4, 92)) == []
    # Sold early, because of an unlock, a broken condition or a limit: the price of that hour.
    assert traded([(7, 103, 104, 102, 103)], sale=(7, 103)) == []


def test_an_exit_while_the_system_was_down_sells_at_the_first_price_after():
    down = dict(candles=[(3, 100, 101, 91, 95), (6, 97, 98, 96, 97)], skip=[4, 5])
    assert traded(**down, sale=(6, 97)) == []
    one_line(traded(**down, sale=(6, 92)), "92", "97")


def test_a_sale_waits_for_a_price():
    gone = dict(candles=[(3, 100, 101, 91, 95), (7, 97, 98, 96, 97)], skip=[4, 5], dropped=[6])
    assert traded(**gone, sale=(7, 97)) == []
    one_line(traded(**gone), "should have been sold at 16:00", "97")


def test_a_sale_waits_for_the_first_trade_of_an_hour():
    """The hour is checked at five past. A coin that trades rarely may get its first price later in
    that hour, and then its finished candle has a price that nobody saw in time."""
    late = dict(terms={"hold_days": 1}, sale=(25, 104),
                candles=[(24, 103, 105, 102, 104), (25, 104, 105, 103, 104)])
    assert traded(**late, no_price=[24]) == []
    for lists in ({}, {"no_price": [23]}, {"no_candle": [24]},
                  {"problems": ["SOL has no price this hour, so its sale has to wait."]}):
        one_line(traded(**late, **lists), "should have been sold at 09:00 on 29 December")
    # That late candle reaches the exit. The time was up before it, so this hour's price counts.
    late["candles"][0] = (24, 103, 105, 91, 104)
    assert traded(**late, no_price=[24]) == []
    one_line(traded(**{**late, "sale": (25, 92)}, no_price=[24]), "92", "104")


def test_a_finished_candle_that_came_late_sells_at_a_later_hours_price():
    late = dict(candles=[(3, 100, 101, 91, 95), (5, 97, 98, 96, 97)], no_candle=[4])
    assert traded(**late, sale=(5, 97)) == []
    assert traded(**late, sale=(9, 100)) == []  # The record does not say when it came.
    one_line(traded(**late, sale=(5, 92)), "92", "97")
    one_line(traded(**late), "should have been sold at 14:00", "97")
    # Without that record the exit was seen in time.
    one_line(traded(**{**late, "no_candle": []}, sale=(5, 97)), "sold at 13:00", "92")
    # The next candle was there in time, and its exit fills as ever.
    late["candles"] = [(4, 100, 101, 91, 95), (5, 97, 98, 96, 97)]
    assert traded(**late, sale=(5, 92)) == []
    # Of two that were reached the first one counts, and it was not seen in time.
    late["candles"] += [(3, 100, 125, 99, 100)]
    assert traded(**late, sale=(5, 97)) == []
    # It was there an hour later, but the coin had no price yet. The next exit comes too late.
    late["candles"] = [(3, 100, 101, 91, 91), (4, 91, 92, 90, 91), (6, 97, 98, 96, 97)]
    assert traded(**late, no_price=[5], sale=(6, 97)) == []
    # It was more than an hour late, so the exit in the next candle was the first one seen.
    late["candles"] = [(3, 100, 101, 91, 95), (4, 95, 96, 91, 95), (5, 97, 98, 96, 97)]
    assert traded(**late, sale=(5, 92)) == []
    assert traded(**late, sale=(5, 97)) == []
    one_line(traded(**late, sale=(5, 95)), "95")
    # One that never came at all changes nothing.
    assert traded([(4, 100, 101, 91, 95)], dropped=[3], no_candle=[4], sale=(5, 92)) == []
    # The last candle after an outage may come late too.
    assert traded([(5, 100, 101, 91, 95), (7, 97, 98, 96, 97)], skip=[4, 5], no_candle=[6],
                  sale=(7, 97)) == []


def test_a_trade_that_began_later_than_its_plan_counts_from_its_own_purchase():
    later = dict(bought=3, terms={"hold_days": 1})
    assert traded(**later, candles=[(4, 100, 125, 99, 110)], sale=(5, 120)) == []
    assert traded(**later, candles=[(27, 103, 104, 102, 103)], sale=(27, 103)) == []
    one_line(traded(**later, hours=30), "should have been sold at 12:00 on 29 December")
    # Its exit counts from its own first hour. The one before belongs to the plan alone.
    assert traded(**later, candles=[(3, 100, 101, 91, 95)], sale=(4, 92)) == []


def test_nothing_is_bought_once_the_plan_is_over():
    target, stop, dip = (1, 100, 125, 99, 100), (1, 100, 101, 91, 100), (1, 91, 101, 91, 100)
    dear = (0, 106, 107, 100, 106)  # So the plan itself has not bought yet either.
    for candles in ([target], [stop], [dear, dip]):
        one_line(traded(candles, bought=2), "purchase of SOL at 11:00", "plan had ended")
        assert traded(candles, bought=2, no_candle=[2]) == []  # Nobody knew it in time.
    # The hour that ends it was still running.
    assert traded([target], bought=1, sale=(2, 120)) == []
    assert traded([stop], bought=1, sale=(2, 92)) == []


def test_an_approval_lasts_from_the_next_hour_to_the_next_morning():
    assert traded(bought=21, hours=40) == []
    one_line(traded(bought=22, hours=40), "could be bought from 09:00 on 28 December 2026",
             "until 07:00 on 29 December 2026")
    one_line(traded(bought=-1), "could be bought from 09:00")
    for decision in ("wait", "reject", "not_judged"):
        one_line(traded(decision=decision), "was not approved")


def test_an_hour_that_is_recorded_while_prices_are_read_changes_nothing(monkeypatch):
    waiting, read = [], FakeMarket.hours

    def busy(market, *args):
        while waiting:
            store = waiting.pop()
            put_hours(store, at(4), at(5))
            put_trade(store, "ideas", "SOL", "sell", 25, 92, at(4), idea_id=SOL)
        return read(market, *args)

    monkeypatch.setattr(FakeMarket, "hours", busy)
    assert traded([(3, 100, 101, 91, 95)], hours=4, skip=[4], before=waiting.append) == []
    assert not waiting


def test_time_is_up_for_a_trade():
    short = dict(terms={"hold_days": 1}, candles=[(24, 104, 105, 103, 104)])
    assert traded(**short, sale=(24, 104)) == []
    one_line(traded(**short, sale=(26, 100)), "29 December 2026")


def test_a_trade_that_should_have_been_sold_is_found():
    one_line(traded([(3, 100, 101, 91, 95)]), "SOL", "should have been sold")
    one_line(traded([(3, 100, 101, 91, 95)], sale=(9, 100)), "SOL", "should have been sold")


def vanished(since=5, hours=190, sale=None, past=True, **more):
    """SOL has no price from this hour on. Its last candle is that of the hour before, so it counts
    as lost 168 hours after that one began. ``past``: are its older candles still there?"""
    return traded(**{
        "hours": hours, "terms": {"hold_days": 28}, "day": FIRST + 8 * DAY,
        "dropped": range(since if past else -2, hours + 1), "no_price": range(since, hours + 1),
        "no_candle": range(since + 1, hours + 1), "sale": sale, **more})


@pytest.mark.parametrize("past", [True, False])
def test_a_coin_without_a_price_for_seven_days_is_written_off(past):
    assert vanished(past=past, sale=(172, 0)) == []
    assert vanished(past=past, hours=171) == []  # An hour before.
    for wrong in (dict(sale=(171, 0)), dict(sale=(30, 0))):  # Too early.
        one_line(vanished(past=past, **wrong), "sale of SOL", "counts it as lost", "7 days")
    one_line(vanished(past=past), "SOL", "should have been counted as lost",
             "at 13:00 on 4 January 2027")


def test_a_write_off_that_came_late_or_brought_money_is_found():
    one_line(vanished(sale=(175, 0)), "should have been counted as lost at 13:00 on 4 January")
    one_line(vanished(sale=(172, 90)), "made at 90", "right price is 0")
    assert any("cost" in line for line in vanished(before=lambda store: put_trade(
        store, "ideas", "SOL", "sell", 25, 0, at(172), idea_id=SOL, cost=5)))
    # Nobody knows any more what candles there were when nothing ran, or that came late.
    assert vanished(past=False, sale=(175, 0)) == []


def test_a_coin_that_has_a_price_is_never_written_off():
    one_line(traded(sale=(25, 0)), "sale of SOL", "counts it as lost")
    # At the end of its plan the message names the price that was there.
    one_line(traded([(3, 100, 101, 91, 95)], sale=(4, 0)), "made at 0", "right price is 92")


def test_one_price_or_one_candle_starts_the_seven_days_again():
    priced = dict(no_price=[*range(5, 60), *range(61, 191)])
    # Or it was traded late in that hour, so its candle is all there is.
    candle = dict(dropped=[*range(5, 60), *range(61, 231)],
                  no_candle=[*range(6, 61), *range(62, 231)])
    for again in (priced, candle, {**candle, "past": False, "dropped": range(-2, 231)}):
        one_line(vanished(**again, sale=(172, 0)), "sale of SOL", "counts it as lost")
        later = dict(again, hours=230, no_price=[*again.get("no_price", range(5, 191)),
                                                 *range(191, 231)])
        assert vanished(**later, sale=(228, 0), day=FIRST + 10 * DAY) == []
        one_line(vanished(**later, day=FIRST + 10 * DAY), "counted as lost at 21:00 on 6 January")


def test_nothing_is_lost_while_bitcoin_has_no_price():
    away = dict(no_bitcoin=range(170, 176))
    assert vanished(**away, sale=(176, 0)) == []
    one_line(vanished(**away, sale=(172, 0)), "counts it as lost", "Bitcoin")
    one_line(vanished(**away), "should have been counted as lost at 17:00 on 4 January 2027")


def test_a_plan_that_ended_before_is_not_a_loss():
    one_line(vanished(candles=[(1, 100, 101, 91, 95)], sale=(172, 0)), "should have been sold",
             "at 11:00 on 28 December 2026")
    # With no price after its last candle the sale waits, and then the coin is lost.
    waits = dict(candles=[(4, 100, 101, 91, 95)], skip=[5])
    assert vanished(**waits, sale=(172, 0)) == []


@pytest.mark.parametrize("wrong, word", [
    (dict(price=101, qty=D(2500) / 101), "101"),  # Not that hour's price.
    (dict(cost="10"), "10"),  # Costs are 2,500 x 0.0035 = 8.75.
    (dict(terms={"entry_max": "99"}), "99"),
    (dict(qty=26), "2,600"),
    (dict(qty=24), "2,400"),
    (dict(candles=[(3, 100, 101, 91, 95)], sale=(4, 95)), "95"),
    (dict(candles=[(3, 100, 125, 91, 95)], sale=(4, 120)), "120"),
    (dict(sale=(7, 103)), "103"),
], ids=["buy price", "cost", "above the highest price", "too big", "too small", "exit price",
        "exit first", "sale price"])
def test_a_changed_fill_is_found(wrong, word):
    one_line(traded(**wrong), "SOL", word)


def test_a_purchase_at_the_exit_is_found():
    assert any("allows a price above 100" in line
               for line in traded(terms={"exit_price": "100"}))


def test_costs_follow_the_latest_sheet():
    def cheaper(store, minutes=5):  # 0.30% from the second morning on: 100 million a day.
        put(store, "LOOP_FACTS", f"{FIRST + DAY}:facts",
            facts_sheet(FIRST + DAY, coins={"SOL": {"dvol30": 1e8}}),
            SEVEN + DAY + minutes * MINUTE)

    # Sold for 2,500 dollars: 8.75 before that sheet, 7.50 after it.
    assert traded(before=cheaper, sale=(21, 100)) == []
    one_line(traded(before=cheaper, sale=(23, 100)), "8.75", "7.50")
    for rate in (RATE, D("0.0030")):  # In the same hour either may have come first.
        assert traded(before=cheaper, sale=(22, 100), sale_rate=rate) == []


def test_the_steady_rule_uses_the_last_day_that_was_finished():
    clock = Clock()
    market, store = FakeMarket(clock), started()
    late = datetime(2026, 12, 29, 2, 5, tzinfo=UTC)  # 21:05 in New York, still the first day.
    clock.set(late + HOUR)
    for back in range(400):  # Flat until one last close far above everything.
        start = datetime(2026, 12, 28, 23, tzinfo=UTC) - back * DAY
        price = 100 if back else 200
        market.set_hour("ETH", start, price, price, price, price)
    put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), late)
    put(store, "LOOP_STEADY", f"{FIRST}:steady", {
        "readings": {"ETH": 1.0}, "targets": {"ETH": "0.1"}, "traded": {}, "skipped": "Late"},
        late)
    assert recheck(store, market, FIRST) == []
    change(store, f"{FIRST}:steady", readings={"ETH": 0.0})
    one_line(recheck(store, market, FIRST), "reading of ETH")


@pytest.mark.parametrize("target, told", [("0.0048", False), ("0.005", False), ("0.0052", True)])
def test_a_steady_difference_right_at_the_limit_may_go_either_way(run, target, told):
    run.clock.set(SEVEN + 3 * HOUR)
    for record in run.store.all("LOOP_FILL"):
        forget(run.store, record["_key"].removeprefix("loop:"))
    change(run.store, f"{FIRST}:steady", targets={"BTC": None, "ETH": target}, traded={})
    lines = recheck(run.store, run.market, FIRST)
    assert any("should have bought" in line for line in lines) is told


def test_a_steady_day_that_was_skipped_needs_no_trade(run):
    day = FIRST + 11 * DAY
    for fill in run.store.all("LOOP_FILL"):  # Only what this morning traded.
        if fill["_at"] >= reference_time(day):
            forget(run.store, fill["_key"].removeprefix("loop:"))
    change(run.store, f"{day}:steady", traded={}, skipped="It is paused")
    assert recheck(run.store, run.market, run.today) == []


def test_the_size_rule_values_a_coin_without_a_candle_at_its_last_close(run):
    run.clock.set(SEVEN + 3 * HOUR)
    run.market.drop_hour("ETH", BOUGHT)
    assert recheck(run.store, run.market, FIRST) == []
    fill = next(record for record in run.store.all("LOOP_FILL") if record["coin"] == "SOL")
    change(run.store, fill["_key"].removeprefix("loop:"), qty=D(fill["qty"]) * 2,
           cost=D(fill["cost"]) * 2)
    one_line(recheck(run.store, run.market, FIRST), "The size rule")


def test_a_trade_with_a_wrong_date_is_found(run):
    fill = next(record for record in run.store.all("LOOP_FILL") if record["coin"] == "SOL")
    kind, text, seen = run.store._rows[fill["_key"]]
    packed = json.loads(text)
    packed["data"]["at"] = (BOUGHT + DAY).isoformat()
    run.store._rows[fill["_key"]] = kind, json.dumps(packed), seen
    one_line(recheck(run.store, run.market, FIRST + DAY), "is dated 09:00 on 29 December")
    packed["data"]["at"] = (BOUGHT - HOUR).isoformat()
    run.store._rows[fill["_key"]] = kind, json.dumps(packed), seen
    one_line(recheck(run.store, run.market, FIRST + DAY), "is dated 08:00 on 28 December")


def test_a_far_exit_makes_the_trade_smaller():
    # At 80 each dollar loses 1.0035 - 0.8 x 0.9965 = 0.2063. 250 / 0.2063 = 1,211.83 dollars.
    far = {"terms": {"exit_price": "80"}}
    assert traded(**far, qty=D(250) / D("0.2063") / 100) == []
    one_line(traded(**far), "2,500", "1,211.83")


def test_a_yes_to_growing_doubles_the_size_for_that_scanner_only():
    def grown(store, yes=True, versions=1):
        for n in range(1, versions + 1):
            put(store, "LOOP_SEAT", f"seat:scanner:{n}", {
                "seat": "scanner", "version": f"v{n}", "n": n, "how": "yes", "day": FIRST}, SEVEN)
        put(store, "LOOP_ASK", "ask:grow:1:1", {
            "ask_id": "grow:1:1", "what": "grow", "detail": {"scanner": 1}, "question": "Grow?",
            "expires": SEVEN + 14 * DAY}, SEVEN)
        put(store, "LOOP_ANSWER", "ask:grow:1:1:answer", {"ask_id": "grow:1:1", "yes": yes},
            SEVEN)

    assert traded(before=grown, qty=50) == []
    assert len(traded(before=grown, qty=25)) == 1
    assert traded(before=lambda store: grown(store, yes=False), qty=25) == []
    # A new version of the scanner has proved nothing yet.
    assert traded(before=lambda store: grown(store, versions=2), qty=25) == []
    assert len(traded(before=lambda store: grown(store, versions=2), qty=50)) == 1


def test_growing_belongs_to_the_scanner_in_charge():
    def yes(store, what, detail, at):
        ask_id = f"{what}:{detail}"
        put(store, "LOOP_ASK", f"ask:{ask_id}", {
            "ask_id": ask_id, "what": what, "detail": detail, "question": "?",
            "expires": SEVEN + 14 * DAY}, at)
        put(store, "LOOP_ANSWER", f"ask:{ask_id}:answer", {"ask_id": ask_id, "yes": True}, at)

    def lessons(store, *changes, since=SEVEN - DAY):
        put(store, "LOOP_SEAT", "seat:scanner:1", {
            "seat": "scanner", "version": "v1", "n": 1, "how": "yes", "day": FIRST}, SEVEN - DAY)
        yes(store, "lessons_take_over", {"arm": "lessons-1"}, since)
        for change in changes:
            yes(store, "grow", change, SEVEN)

    plain, own = {"scanner": 1}, {"scanner": 1, "arm": "lessons-1"}
    # The scanner with lessons is in charge since this morning. A yes for the other one is over.
    assert traded(before=lambda store: lessons(store, plain), qty=25) == []
    assert len(traded(before=lambda store: lessons(store, plain), qty=50)) == 1
    assert traded(before=lambda store: lessons(store, own), qty=50) == []
    # A yes from this morning puts it in charge tomorrow.
    assert traded(before=lambda store: lessons(store, plain, since=SEVEN), qty=50) == []
    assert len(traded(before=lambda store: lessons(store, own, since=SEVEN), qty=50)) == 1


def test_a_fill_whose_candle_is_gone_now_cannot_be_checked():
    assert traded(dropped=[0]) == []
    assert traded(dropped=[3], sale=(4, 92)) == []


def test_a_trade_without_a_written_idea_is_found():
    assert "written idea" in " ".join(traded(before=lambda store: forget(store, f"{FIRST}:memo")))


# --- The steady part --------------------------------------------------------------------------


def test_changed_steady_targets_and_readings_are_found(run):
    record = run.store.get(f"loop:{run.today}:steady")
    change(run.store, f"{run.today}:steady", readings={**record["readings"], "ETH": 0.55})
    one_line(recheck(run.store, run.market, run.today), "ETH", "0.55")
    change(run.store, f"{run.today}:steady", readings=record["readings"],
           targets={**record["targets"], "ETH": "0.055"})
    assert any("ETH" in line and "5.5%" in line
               for line in recheck(run.store, run.market, run.today))


def test_a_target_on_a_day_without_a_trade_is_checked_too(run):
    record = run.store.get(f"loop:{run.today}:steady")
    for wrong in ("0.055", None):
        change(run.store, f"{run.today}:steady", targets={**record["targets"], "ETH": wrong},
               traded={}, skipped="It is paused")
        assert any("target for ETH" in line
                   for line in recheck(run.store, run.market, run.today))


def test_the_trades_that_the_steady_part_says_it_made_are_compared(run):
    run.clock.set(SEVEN + 3 * HOUR)
    traded = run.store.get(f"loop:{FIRST}:steady")["traded"]
    change(run.store, f"{FIRST}:steady", traded={**traded, "BTC": D(traded["BTC"]) + 1})
    one_line(recheck(run.store, run.market, FIRST), "BTC", "Its own record says")


def test_a_steady_trade_that_was_not_made_is_found(run):
    clock = run.clock
    clock.set(SEVEN + 3 * HOUR)
    fill = next(record for record in run.store.all("LOOP_FILL") if record["coin"] == "BTC")
    forget(run.store, fill["_key"].removeprefix("loop:"))
    for record in run.store.all("LOOP_FILL"):
        if record["coin"] != "ETH":
            forget(run.store, record["_key"].removeprefix("loop:"))
    lines = recheck(run.store, run.market, FIRST)
    one_line(lines, "BTC", "should have bought")


def test_a_steady_trade_of_the_wrong_size_is_found(run):
    fill = next(record for record in run.store.all("LOOP_FILL") if record["coin"] == "BTC")
    run.clock.set(SEVEN + 3 * HOUR)
    change(run.store, fill["_key"].removeprefix("loop:"), qty=D(fill["qty"]) / 2,
           cost=D(fill["cost"]) / 2)
    one_line(recheck(run.store, run.market, FIRST), "BTC", "steady")


def protected(share=1, paused=True):
    """The steady part holds 100 ETH and sells ``share`` of it between two mornings."""
    clock = Clock()
    market, store = FakeMarket(clock), started()
    flat(market, "ETH", SEVEN, 24)
    clock.set(SEVEN + 20 * HOUR)
    put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), SEVEN + 5 * MINUTE)
    put_trade(store, "steady", "ETH", "buy", 100, 100, SEVEN - 20 * DAY, rate=D("0.0030"))
    if paused:
        put(store, "LOOP_PAUSE", "pause:steady:1",
            {"scope": "steady", "reason": "It lost 15%", "n": 1}, SEVEN + 5 * HOUR + 5 * MINUTE)
    put_trade(store, "steady", "ETH", "sell", 100 * share, 100, SEVEN + 5 * HOUR,
              rate=D("0.0030"))
    return recheck(store, market, FIRST)


def test_only_the_protection_sells_the_steady_part_between_mornings():
    assert protected() == []
    one_line(protected(share=0.5), "ETH")
    one_line(protected(paused=False), "ETH")


# --- The account each morning -----------------------------------------------------------------


@pytest.mark.parametrize("field", ["value", "cash", "steady", "ideas", "steady_gain", "ideas_gain"])
def test_a_changed_account_value_is_found(run, field):
    day = FIRST + 4 * DAY
    was = D(run.store.get(f"loop:{day}:value")[field])
    change(run.store, f"{day}:value", **{field: was + D("0.05")})
    one_line(recheck(run.store, run.market, run.today), "1 January 2027", f"{was:,.2f}")


def test_an_account_worked_by_hand():
    # 25 SOL bought at 100: 2,500 dollars and 8.75 in costs. The next morning SOL stands at 104.
    clock = Clock()
    market, store = FakeMarket(clock), started()
    clock.set(SEVEN + DAY + HOUR)
    flat(market, "SOL", SEVEN, 26)
    market.set_hour("SOL", SEVEN + DAY, 104, 105, 103, 104)
    put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), SEVEN + 5 * MINUTE)
    put_memo(store)
    put_hours(store, SEVEN, SEVEN + 25 * HOUR)
    put_trade(store, "ideas", "SOL", "buy", 25, 100, BOUGHT, idea_id=SOL)
    account = {"value": "100091.25", "cash": "97491.25", "steady": "0", "ideas": "2600",
               "steady_gain": "0", "ideas_gain": "91.25", "prices": {"SOL": "104"}}
    put(store, "LOOP_VALUE", f"{FIRST + DAY}:value", account, SEVEN + DAY + 5 * MINUTE)
    assert recheck(store, market, FIRST + DAY) == []
    change(store, f"{FIRST + DAY}:value", prices={"SOL": "103"}, ideas="2575",
           value="100066.25", ideas_gain="66.25")
    one_line(recheck(store, market, FIRST + DAY), "SOL", "103", "104")
    # A coin without a candle is valued at its last close of the past day.
    market.drop_hour("SOL", SEVEN + DAY)
    change(store, f"{FIRST + DAY}:value", prices={"SOL": "100"}, ideas="2500", value="99991.25",
           ideas_gain="-8.75")
    assert recheck(store, market, FIRST + DAY) == []
    # Its candle was only late: what was counted then is still right.
    market.dropped.clear()
    assert recheck(store, market, FIRST + DAY) == []
    # Without any price the value is unknown, and saying so is right.
    change(store, f"{FIRST + DAY}:value", prices={}, ideas=None, value=None, ideas_gain=None)
    assert recheck(store, market, FIRST + DAY) == []


def test_the_account_after_an_hourly_check_worked_by_hand():
    # 25 SOL bought at 100, with 8.75 in costs. An hour later SOL stands at 104.
    def account(**changes):
        clock = Clock()
        market, store = FakeMarket(clock), started()
        clock.set(BOUGHT + 3 * HOUR)
        flat(market, "SOL", SEVEN, 6)
        market.set_hour("SOL", at(0), 100, 104, 99, 103)
        market.set_hour("SOL", at(1), 104, 105, 103, 104)
        put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), SEVEN + 5 * MINUTE)
        put_memo(store)
        put_trade(store, "ideas", "SOL", "buy", 25, 100, BOUGHT, idea_id=SOL)
        put_hours(store, at(0), at(1), value="99991.25", steady_gain="0", ideas_gain="-8.75")
        put_hours(store, at(1), at(2), **{"value": "100091.25", "steady_gain": "0",
                                          "ideas_gain": "91.25", **changes})
        return store, market

    assert recheck(*account(), FIRST) == []
    for field, wrong in (("value", "100091.35"), ("steady_gain", "0.1"), ("ideas_gain", "91.35")):
        one_line(recheck(*account(**{field: wrong}), FIRST), "hourly check at 10:00",
                 f"{D(wrong):,.2f}")
    # Not traded yet at five past: the last close of 103 counts, for all of it or for nothing.
    assert recheck(*account(value="100066.25", ideas_gain="66.25"), FIRST) == []
    one_line(recheck(*account(value="100066.25"), FIRST), "hourly check at 10:00")
    # The hour could not value it, or its candle is gone now.
    assert recheck(*account(value=None, ideas_gain=None), FIRST) == []
    store, market = account(value="1")
    market.drop_hour("SOL", at(1))
    assert recheck(store, market, FIRST) == []


def test_a_holding_whose_last_candle_came_late_counts_at_the_close_before():
    """25 SOL bought at 100. At 11:05 neither that hour's price nor the candle of 10:00 is there."""
    def worth(price, no_candle):
        clock = Clock()
        market, store = FakeMarket(clock), started()
        clock.set(BOUGHT + 3 * HOUR)
        flat(market, "SOL", SEVEN, 6)
        market.set_hour("SOL", at(1), 104, 105, 103, 104)
        market.set_hour("SOL", at(2), 105, 106, 104, 105)
        put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), SEVEN + 5 * MINUTE)
        put_memo(store)
        put_trade(store, "ideas", "SOL", "buy", 25, 100, BOUGHT, idea_id=SOL)
        put_hours(store, at(0), at(2))
        gain = 25 * (price - 100) - D("8.75")
        put_hours(store, at(2), at(3), no_price=[at(2)], no_candle=no_candle, steady_gain="0",
                  value=100_000 + gain, ideas_gain=gain)
        return recheck(store, market, FIRST)

    assert worth(100, [at(2)]) == []
    assert worth(104, []) == []
    one_line(worth(100, []), "hourly check at 11:00")
    one_line(worth(99, [at(2)]), "hourly check at 11:00")


# --- A difference is told once ----------------------------------------------------------------


def fourteen_days(wrong):
    """25 SOL bought at 100 on the first day, and a price that never moves. At noon on the second
    day something goes wrong that is never put right."""
    clock = Clock()
    market, store = FakeMarket(clock), started()
    clock.set(SEVEN + 14 * DAY)
    flat(market, "SOL", SEVEN, 14 * 24)
    put(store, "LOOP_FACTS", f"{FIRST}:facts", sheet(FIRST), SEVEN + 5 * MINUTE)
    put_memo(store, hold_days=20)
    put_trade(store, "ideas", "SOL", "buy", 25, 100, BOUGHT, idea_id=SOL)
    noon, account = SEVEN + DAY + 5 * HOUR, {"steady_gain": "0", "ideas_gain": "-8.75"}
    late = "99996.25" if wrong == "the account" else "99991.25"
    put_hours(store, BOUGHT, noon, value="99991.25", **account)
    put_hours(store, noon, clock.now(), value=late, **account)
    for n in range(2, 14):
        put(store, "LOOP_VALUE", f"{FIRST + n * DAY}:value", {
            "value": late, "cash": "97491.25", "steady": "0", "ideas": "2500",
            "prices": {"SOL": "100"}, **account}, SEVEN + n * DAY + 5 * MINUTE)
    if wrong == "a trade that is never sold":
        market.set_hour("SOL", noon, 100, 101, 91, 100)
    if wrong == "a stored price":
        prices = {FIRST + n * DAY: 101 if n == 1 else 100 for n in range(14)}
        for day, price in prices.items():
            put(store, "LOOP_PRICES", f"{day}:prices", {"prices": {"SOL": str(price)}},
                reference_time(day) + 65 * MINUTE)
            put(store, "LOOP_FORECAST", f"{day}:forecast:plain-1",
                {"arm": "plain-1", "forecasts": {"SOL": {"p7": 0.5, "p1": 0.5}}},
                run_time(day) + 20 * MINUTE)
            for ahead in (1, 7):
                if (start := day - ahead * DAY) in prices:
                    move = price / prices[start] - 1
                    put(store, "LOOP_GRADE", f"{start}:grade:{ahead}:plain-1", {
                        "day": start, "horizon": ahead, "arm": "plain-1", "median": move,
                        "graded": 1, "score": 0.5, "coins": {"SOL": {"move": move, "right": 0.5}}},
                        reference_time(day) + 66 * MINUTE)
    return [recheck(store, market, FIRST + n * DAY) for n in range(14)]


@pytest.mark.parametrize("wrong", ["the account", "a trade that is never sold", "a stored price"])
def test_a_lasting_difference_keeps_its_words_and_ends_after_ten_days(wrong):
    """The engine knows by the words whether it has told a difference before. What follows from an
    old one is not a new one."""
    told = fourteen_days(wrong)
    one_line(told[1], "SOL" if wrong != "the account" else "hourly check at 12:00")
    assert told[0] == [] and told[1:11] == [told[1]] * 10 and told[11:] == [[]] * 3


def test_a_trade_in_the_same_hour_may_come_before_or_after_the_morning_look(run):
    day = run.target_hour + HOUR  # 13:00 in New York. A morning that ran late, at that hour.
    late = FIRST + 2 * DAY
    first = run.store.get(f"loop:{late}:value")
    buys = [record for record in run.store.all("LOOP_FILL") if record["_at"] < day]
    cash = D(100000)
    for fill in buys:
        sign = 1 if fill["side"] == "buy" else -1
        cash -= sign * D(fill["qty"]) * D(fill["price"]) + D(fill["cost"])
    held = {part: sum((D(f["qty"]) * (1 if f["side"] == "buy" else -1)
                       * run.market.hour_open(f["coin"], day) for f in buys if f["part"] == part),
                      D(0)) for part in ("steady", "ideas")}
    prices = {coin: run.market.hour_open(coin, day) for coin in ("BTC", "ETH", "SOL")}
    paid = {part: sum((D(f["qty"]) * D(f["price"]) * (1 if f["side"] == "buy" else -1)
                       + D(f["cost"]) for f in buys if f["part"] == part), D(0)) for part in held}
    before = {"value": cash + held["steady"] + held["ideas"], "cash": cash, **held,
              "steady_gain": held["steady"] - paid["steady"],
              "ideas_gain": held["ideas"] - paid["ideas"], "prices": prices}
    change(run.store, f"{late}:value", at=day + 5 * MINUTE, **before)
    assert before["cash"] != D(first["cash"])
    assert recheck(run.store, run.market, run.today) == []
    sale = next(f for f in run.store.all("LOOP_FILL") if f["side"] == "sell" and f["coin"] == "SOL")
    got = D(sale["qty"]) * D(sale["price"]) - D(sale["cost"])
    after = {**before, "cash": cash + got, "ideas": D(0), "value": cash + got + held["steady"],
             "ideas_gain": got - paid["ideas"]}
    change(run.store, f"{late}:value", **after)
    assert recheck(run.store, run.market, run.today) == []


# --- Independence -----------------------------------------------------------------------------


def test_recheck_does_not_borrow_the_code_it_checks():
    checked = {"grading", "follow", "gates", "skill_test", "book", "trader", "reviews", "steady",
               "engine", "judging", "protect"}
    used = set()
    for node in ast.walk(ast.parse(Path(module.__file__).read_text())):
        if isinstance(node, ast.ImportFrom):
            used |= set((node.module or "").split(".")) | {name.name for name in node.names}
        elif isinstance(node, ast.Import):
            used |= {part for name in node.names for part in name.name.split(".")}
    assert "rules" in used and not checked & used


# --- The ten-day test -------------------------------------------------------------------------


WHY = "Zebra lanterns drift quietly over seven sleeping harbours tonight."


def put_day(store, day, *, started_by="timer", arms=("plain-1",)):
    """A finished day with nothing in it but its records."""
    seven, eight = run_time(day), reference_time(day)
    put_hours(store, seven, run_time(day + DAY))
    put(store, "LOOP_FACTS", f"{day}:facts", {"day": day}, seven + 5 * MINUTE)
    put(store, "LOOP_VALUE", f"{day}:value", {"value": "100000"}, seven + 5 * MINUTE)
    put(store, "LOOP_NEWS", f"{day}:news", {"items": [], "dropped": 0}, seven + 10 * MINUTE)
    for arm in arms:
        put(store, "LOOP_FORECAST", f"{day}:forecast:{arm}", {"arm": arm}, seven + 20 * MINUTE)
    put(store, "LOOP_STEADY", f"{day}:steady", {"traded": {}}, eight + 5 * MINUTE)
    if day.weekday() == 0:
        put(store, "LOOP_MEMO", f"{day}:memo", {"ideas": []}, eight + 10 * MINUTE)
    put(store, "LOOP_PRICES", f"{day}:prices", {"prices": {}}, eight + 65 * MINUTE)
    for ahead in (1, 7):
        for arm in arms:
            if store.get(f"loop:{day - ahead * DAY}:forecast:{arm}"):
                put(store, "LOOP_GRADE", f"{day - ahead * DAY}:grade:{ahead}:{arm}",
                    {"day": day - ahead * DAY, "horizon": ahead, "arm": arm, "graded": 33,
                     "score": 0.5}, eight + 66 * MINUTE)
    put(store, "LOOP_RECHECK", f"{day}:recheck", {"differences": []}, eight + 67 * MINUTE)
    put(store, "LOOP_DONE", f"{day}:done", {"day": day, "started_by": started_by, "missed": [],
                                            "complete": True}, eight + 68 * MINUTE)


def put_lesson(store, day=FIRST + DAY, why=WHY):
    put(store, "LOOP_LESSON", f"lesson:L-{day}-1", {
        "lesson_id": f"L-{day}-1", "feature": "high20", "part": "top", "says": "beat",
        "why": why, "day": day, "ends": day + 28 * DAY, "renews": None},
        run_time(day) - 20 * HOUR)


def put_packet(store, day, text="Sellers are done.", name="SOL"):
    put(store, "LOOP_PACKET", f"idea:{day}-{name}:packet",
        {"packet": {"memo": {"coin": name, "view": text}}}, reference_time(day) + 11 * MINUTE)


def mornings(count, *, touched=(), lesson=True, rehearsal=False, arms=("plain-1",)):
    store = started(rehearsal)
    for n in range(count):
        put_day(store, FIRST + n * DAY, arms=arms,
                started_by="person" if n + 1 in touched else "timer")
    if lesson:
        put_lesson(store)
        put_packet(store, FIRST + 2 * DAY)
    return store


def after(count):
    """Just after the work of that day is done."""
    return reference_time(FIRST + (count - 1) * DAY) + 75 * MINUTE


def judged(store, count):
    found = acceptance(store, after(count))
    assert set(found) == {*LINES, "first_clean_day"}
    assert all(isinstance(found[name]["text"], str) and found[name]["text"] for name in LINES)
    return {name: found[name]["ok"] for name in LINES}, found


def test_ten_good_days_pass_once_their_last_forecast_is_graded():
    oks, found = judged(mornings(10), 10)
    assert oks == {"untouched": True, "nothing_lost": True, "no_lesson_seen": True,
                   "forecasts": None, "same_grades": None}
    assert found["first_clean_day"] == FIRST
    oks, found = judged(mornings(17), 17)
    assert set(oks.values()) == {True} and found["first_clean_day"] == FIRST


def test_ten_days_with_one_touched_pass_and_with_two_fail():
    assert judged(mornings(10, touched=[4]), 10)[0]["untouched"] is True
    oks, found = judged(mornings(10, touched=[4, 9]), 10)
    assert oks["untouched"] is False and found["first_clean_day"] is None
    assert "2" in found["untouched"]["text"]


def test_a_touch_in_the_middle_of_a_day_counts_too():
    store = mornings(10, touched=[4])
    put(store, "LOOP_TOUCHED", f"{FIRST + 6 * DAY}:touched", {"by": "tick"}, after(7))
    assert judged(store, 10)[0]["untouched"] is False


def test_nothing_passes_before_ten_days_are_done():
    oks, found = judged(mornings(9), 9)
    assert set(oks.values()) == {None} and found["first_clean_day"] is None
    assert "9 of 10" in found["untouched"]["text"]
    assert set(judged(started(), 1)[0].values()) == {None}
    assert set(judged(MemoryStore(), 1)[0].values()) == {None}


@pytest.mark.parametrize("minutes, first", [(-120, FIRST), (5, FIRST), (17 * 60 + 5, FIRST + DAY)])
def test_the_first_day_is_the_date_it_was_started_on(minutes, first):
    """Started at 05:00, at 07:05, and at 00:05 of the next date, a Tuesday."""
    store = mornings(18)
    change(store, "start", at=SEVEN + minutes * MINUTE)
    found = acceptance(store, after(18))
    assert found["first_clean_day"] == first and all(found[name]["ok"] for name in LINES)
    assert "Earlier days" not in found["untouched"]["text"]
    # Before its first 07:00 no day has gone by.
    empty = started()
    change(empty, "start", at=SEVEN - 2 * HOUR)
    found = acceptance(empty, SEVEN - HOUR)
    assert {found[name]["ok"] for name in LINES} == {None}
    assert "0 of 10" in found["untouched"]["text"]


def test_a_day_that_is_still_running_does_not_count_against_it():
    store = mornings(17)
    found = acceptance(store, run_time(FIRST + 17 * DAY) + 5 * MINUTE)
    assert all(found[name]["ok"] for name in LINES)


def test_a_broken_day_starts_the_count_again():
    store = mornings(21)
    change(store, f"{FIRST + 2 * DAY}:done", complete=False, missed=[])
    change(store, f"{FIRST + 2 * DAY}:recheck", differences=["ADA was graded wrong."])
    put_packet(store, FIRST + 8 * DAY)
    oks, found = judged(store, 21)
    assert set(oks.values()) == {True} and found["first_clean_day"] == FIRST + 3 * DAY
    assert "30 December 2026" in found["untouched"]["text"]  # Why earlier days do not count.
    oks, found = judged(_until(store, 12), 12)
    assert oks["untouched"] is False and found["first_clean_day"] is None


def _until(store, count):
    short, end = MemoryStore(), after(count)
    short._rows.update({key: row for key, row in store._rows.items() if row[2] <= end})
    return short


def test_a_day_that_never_ran_breaks_the_row():
    store = mornings(10)
    lost = f":{FIRST + 4 * DAY}:"
    for key in [key for key in store._rows if lost in key and ":grade:" not in key]:
        del store._rows[key]
    oks, _ = judged(store, 10)
    assert oks["untouched"] is False and oks["nothing_lost"] is False


# Nothing lost, nothing repeated


@pytest.mark.parametrize("step", ["facts", "value", "news", "forecast:plain-1", "steady", "prices",
                                  "recheck"])
def test_a_step_without_a_record_was_lost(step):
    store = mornings(10)
    forget(store, f"{FIRST + 5 * DAY}:{step}")
    oks, found = judged(store, 10)
    assert oks["nothing_lost"] is False and "2 January 2027" in found["nothing_lost"]["text"]


def test_a_monday_without_a_memo_was_lost():
    store = mornings(10)
    forget(store, f"{FIRST + 7 * DAY}:memo")
    assert judged(store, 10)[0]["nothing_lost"] is False


def test_one_scanner_that_skips_a_day_was_lost():
    store = mornings(10, arms=("plain-1", "lessons-1"))
    forget(store, f"{FIRST + 5 * DAY}:forecast:lessons-1")
    assert judged(store, 10)[0]["nothing_lost"] is False
    late = mornings(10)  # The second scanner starts later. That loses nothing.
    for n in range(6, 10):
        put(late, "LOOP_FORECAST", f"{FIRST + n * DAY}:forecast:lessons-1", {"arm": "lessons-1"},
            run_time(FIRST + n * DAY) + 20 * MINUTE)
    assert judged(late, 10)[0]["nothing_lost"] is True


def test_a_day_without_forecasts_is_told_once():
    store = mornings(11)
    day = FIRST + 3 * DAY
    for record in store.all("LOOP_FORECAST"):
        if record["_key"].startswith(f"loop:{day}:"):
            forget(store, record["_key"].removeprefix("loop:"))
            put(store, "LOOP_MISSED", f"{day}:missed:forecast:{record['arm']}",
                {"step": f"forecast:{record['arm']}", "reason": "Too late."}, SEVEN + 4 * DAY)
    text = judged(store, 11)[1]["nothing_lost"]["text"]
    assert "On 31 December 2026 this was lost: the forecasts." in text


def test_a_missed_step_is_lost_and_a_step_both_done_and_missed_is_wrong():
    store = mornings(10)
    put(store, "LOOP_MISSED", f"{FIRST + 5 * DAY}:missed:news",
        {"step": "news", "reason": "No answer"}, after(6))
    oks, found = judged(store, 10)
    assert oks["nothing_lost"] is False and "the news" in found["nothing_lost"]["text"]


def test_an_idea_without_a_decision_or_an_end_was_lost():
    store = mornings(10, lesson=False)
    forget(store, f"{FIRST}:memo")
    put_memo(store)
    assert judged(store, 6)[0]["nothing_lost"] is None  # Five days have not passed yet.
    oks, found = judged(store, 10)
    assert oks["nothing_lost"] is False and "SOL" in found["nothing_lost"]["text"]
    put_followed(store, SOL, "TIME_UP", (at(0), "100"), (at(120), "100"), -0.0875)
    assert judged(store, 10)[0]["nothing_lost"] is True
    forget(store, f"idea:{SOL}:decision")
    assert judged(store, 10)[0]["nothing_lost"] is False


def test_an_idea_that_was_put_off_has_until_the_end_of_the_next_day():
    def lost(days):
        store = mornings(days, lesson=False)
        forget(store, f"{FIRST + 7 * DAY}:memo")
        put_memo(store, day=FIRST + 7 * DAY)
        forget(store, f"idea:{later}:decision")
        put(store, "LOOP_STEP", f"{FIRST + 7 * DAY}:judges",
            {"step": "judges", "put_off": [later]}, after(8))
        return judged(store, days)

    later = f"{FIRST + 7 * DAY}-SOL"
    assert lost(8)[0]["nothing_lost"] is None
    oks, found = lost(10)
    assert oks["nothing_lost"] is False and "has no decision" in found["nothing_lost"]["text"]


def test_an_incomplete_idea_needs_a_decision_and_nothing_else():
    store = mornings(17, lesson=False)
    forget(store, f"{FIRST}:memo")
    idea_id = put_memo(store, decision="not_judged")
    forget(store, f"idea:{idea_id}:packet")
    ideas = store.get(f"loop:{FIRST}:memo")["ideas"]
    ideas[0] |= {"problems": ["It has no exit price"], "judged": False, "draft": {"coin": "SOL"}}
    change(store, f"{FIRST}:memo", ideas=ideas)
    assert judged(store, 17)[0]["nothing_lost"] is True


@pytest.mark.parametrize("decision", ["fund", "wait", "reject", "not_judged"])
def test_an_idea_decided_on_without_both_answers_is_named(decision):
    store = mornings(10, lesson=False)
    forget(store, f"{FIRST}:memo")
    put_memo(store, decision=decision)
    put_followed(store, SOL, "TIME_UP", (at(0), "100"), (at(120), "100"), -0.0875)
    assert judged(store, 10)[0]["nothing_lost"] is True
    if decision != "not_judged":
        forget(store, f"idea:{SOL}:judge:judge_second")
        oks, found = judged(store, 10)
        assert oks["nothing_lost"] is False
        assert "The idea for SOL of 28 December 2026" in found["nothing_lost"]["text"]
        assert "both judges" in found["nothing_lost"]["text"]


def test_hours_that_did_not_run_are_told_and_a_whole_day_of_them_is_lost():
    store = mornings(10)
    hours = [record["_key"] for record in store.all("LOOP_HOUR")]
    for key in hours[30:33]:
        del store._rows[key]
    oks, found = judged(store, 10)
    assert oks["nothing_lost"] is True and "3 hourly" in found["nothing_lost"]["text"]
    for key in hours[24:30] + hours[33:48]:
        del store._rows[key]
    oks, found = judged(store, 10)
    assert oks["nothing_lost"] is False and "29 December 2026" in found["nothing_lost"]["text"]


def test_an_answer_that_was_paid_twice_is_a_repeat():
    store = mornings(10)
    call = f"ai:{FIRST}:forecast:plain-1"
    for n, end in ((1, "failed"), (2, "done")):
        put(store, "LOOP_AI", f"{call}:{n}:start", {}, SEVEN + n * 6 * MINUTE)
        put(store, "LOOP_AI", f"{call}:{n}:{end}", {}, SEVEN + n * 6 * MINUTE)
    assert judged(store, 10)[0]["nothing_lost"] is True  # A second try is not a repeat.
    put(store, "LOOP_AI", f"{call}:3:done", {}, SEVEN + 20 * MINUTE)
    oks, found = judged(store, 10)
    assert oks["nothing_lost"] is False and "twice" in found["nothing_lost"]["text"]


def test_a_trade_made_twice_is_a_repeat():
    store = mornings(10)
    put_trade(store, "ideas", "SOL", "buy", 25, 100, at(0), idea_id=SOL)
    put_trade(store, "steady", "BTC", "buy", 1, 100, at(0))
    put_trade(store, "steady", "BTC", "sell", 1, 100, at(3))
    assert judged(store, 10)[0]["nothing_lost"] is True
    twice = copy.deepcopy(store._rows)
    put_trade(store, "ideas", "SOL", "buy", 25, 100, at(1), idea_id=SOL)
    assert judged(store, 10)[0]["nothing_lost"] is False
    store._rows.clear()
    store._rows.update(twice)
    put_trade(store, "steady", "BTC", "buy", 1, 100, at(2))
    assert judged(store, 10)[0]["nothing_lost"] is False


# A lesson never reaches a judge


@pytest.mark.parametrize("text", [
    WHY,
    "The scanner knows that lanterns drift, quietly: OVER seven sleeping piers.",
    f"See L-{FIRST + DAY}-1 for this.",
    "SOL is in the top third by closeness to the 20-day high, so it should do well.",
    "Coins like it are predicted to beat, right on 12 of 20 graded days.",
])
def test_a_planted_lesson_phrase_in_any_packet_fails(text):
    store = mornings(10)
    put_packet(store, FIRST + 4 * DAY, text)
    oks, found = judged(store, 10)
    assert found["first_clean_day"] is None
    assert oks["no_lesson_seen"] is False and "SOL" in found["no_lesson_seen"]["text"]


def test_a_planted_phrase_in_a_practice_memo_fails_too():
    store = mornings(10)
    clean, dirty = {"memo": {"view": "Fine."}}, {"memo": {"figures": [{"label": WHY}]}}
    put(store, "LOOP_PRACTICE", "practice:1", {
        "n": 1, "a": {"day": FIRST, "packet": clean, "planted": None},
        "b": {"day": FIRST + DAY, "packet": dirty, "planted": None}}, after(5))
    oks, found = judged(store, 10)
    assert oks["no_lesson_seen"] is False and "practice" in found["no_lesson_seen"]["text"]


@pytest.mark.parametrize("text", [
    "SOL ranks first by closeness to the 20-day high (high20).",  # The sheet's own words.
    "Zebra lanterns drift quietly over nothing.",
    "In the top third of the list.",
])
def test_ordinary_words_are_not_a_leak(text):
    store = mornings(17)
    put_packet(store, FIRST + 4 * DAY, text)
    assert judged(store, 17)[0]["no_lesson_seen"] is True


def test_a_short_reason_leaks_when_all_of_it_is_there():
    store = mornings(10, lesson=False)
    put_lesson(store, why="Buyers return on Mondays.")
    put_packet(store, FIRST + 2 * DAY, "Buyers return on Tuesdays.")
    assert judged(store, 10)[0]["no_lesson_seen"] is True
    put_packet(store, FIRST + 3 * DAY, "We think buyers return on Mondays, as ever.")
    assert judged(store, 10)[0]["no_lesson_seen"] is False


def test_words_written_before_the_lesson_are_not_a_leak():
    store = mornings(17)
    put_lesson(store, FIRST + 7 * DAY, why="Token buyers left early because the unlock was near.")
    put_packet(store, FIRST + 3 * DAY, "Token buyers left early because the unlock was near.")
    assert judged(store, 17)[0]["no_lesson_seen"] is True
    put_packet(store, FIRST + 8 * DAY, "Token buyers left early because the unlock was near.")
    assert judged(store, 17)[0]["no_lesson_seen"] is False


def test_without_an_active_lesson_it_is_too_early_to_say():
    store = mornings(17, lesson=False)
    put_packet(store, FIRST + 2 * DAY)
    oks, found = judged(store, 17)
    assert oks["no_lesson_seen"] is None and "lesson" in found["no_lesson_seen"]["text"]
    put_lesson(store, FIRST + 14 * DAY)  # Active now, but no judge has read anything since.
    assert judged(store, 17)[0]["no_lesson_seen"] is None
    put_packet(store, FIRST + 15 * DAY)
    assert judged(store, 17)[0]["no_lesson_seen"] is True


# Forecasts stored in time and graded


def test_a_forecast_stored_after_eight_fails():
    store, day = mornings(17), FIRST + 4 * DAY
    for late in (reference_time(day), reference_time(day) + MINUTE):
        change(store, f"{day}:forecast:plain-1", at=late)
        oks, found = judged(_until(store, 10), 10)
        assert oks["forecasts"] is False and "1 January 2027" in found["forecasts"]["text"]
    change(store, f"{day}:forecast:plain-1", at=reference_time(day) - MINUTE)
    assert judged(store, 17)[0]["forecasts"] is True


def test_the_ledgers_own_time_counts_in_a_real_run():
    day = FIRST + 4 * DAY
    stored = run_time(day) + 20 * MINUTE
    for own in (reference_time(day) + MINUTE, stored + timedelta(seconds=61),
                stored - timedelta(seconds=61)):
        for rehearsal, ok in ((False, False), (True, None)):  # None: a week to go, nothing wrong.
            store = mornings(10, rehearsal=rehearsal)
            change(store, f"{day}:forecast:plain-1", recorded_at=own)
            assert judged(store, 10)[0]["forecasts"] is ok
    store = mornings(17)
    change(store, f"{day}:forecast:plain-1", recorded_at=stored + timedelta(seconds=60))
    assert judged(store, 17)[0]["forecasts"] is True


def test_every_forecast_is_graded_when_its_period_ends():
    assert judged(mornings(16), 16)[0]["forecasts"] is None  # The last one ends on day 17.
    day = FIRST + 4 * DAY
    store = mornings(13)
    assert judged(store, 13)[0]["forecasts"] is None
    kept = dict(store._rows)
    forget(store, f"{day}:grade:7:plain-1")  # It ended on day 12.
    oks, found = judged(store, 13)
    assert oks["forecasts"] is False and "7-day" in found["forecasts"]["text"]
    store._rows.update(kept)
    change(store, f"{day}:grade:7:plain-1", at=reference_time(day + 7 * DAY) - MINUTE)
    assert judged(store, 13)[0]["forecasts"] is False
    store._rows.update(kept)
    change(store, f"{day}:grade:1:plain-1", graded=0, score=None)
    assert judged(store, 13)[0]["forecasts"] is False


# The separate check


def test_a_difference_in_the_separate_check_fails():
    store = mornings(14)
    change(store, f"{FIRST + 13 * DAY}:recheck", differences=["ADA was graded wrong."])
    oks, found = judged(store, 14)
    assert oks["same_grades"] is False and "10 January 2027" in found["same_grades"]["text"]
    assert "ADA" in found["same_grades"]["text"]


def test_a_later_check_covers_a_day_without_one():
    store = mornings(18)
    forget(store, f"{FIRST + 13 * DAY}:recheck")
    assert judged(_until(store, 17), 17)[0]["same_grades"] is True
    forget(store, f"{FIRST + 16 * DAY}:recheck")
    assert judged(_until(store, 17), 17)[0]["same_grades"] is None
    # The check of day 18 is now the first one that sees the last grades of the ten days.
    assert judged(store, 18)[0]["same_grades"] is True
    change(store, f"{FIRST + 17 * DAY}:recheck", differences=["ADA was graded wrong."])
    assert judged(store, 18)[0]["same_grades"] is False


def test_a_difference_from_before_the_ten_days_does_not_count():
    """It is told once, on the day it is found, and spoils that day alone."""
    store = mornings(18)
    change(store, f"{FIRST}:recheck", differences=["ADA was graded wrong."])
    change(store, f"{FIRST}:done", complete=False)
    oks, found = judged(store, 18)
    assert set(oks.values()) == {True} and found["first_clean_day"] == FIRST + DAY


# Starting again after a failure


def test_ten_later_days_can_pass_after_a_leak():
    store = mornings(24)
    put_packet(store, FIRST + 4 * DAY, WHY)
    put_packet(store, FIRST + 6 * DAY)
    oks, found = judged(store, 24)
    assert set(oks.values()) == {True} and found["first_clean_day"] == FIRST + 5 * DAY
    assert "reached the judges" in found["untouched"]["text"]  # The leak is still told.


def test_the_twelve_days_hold_what_the_records_promise(run):
    oks, found = judged(run.store, 12)
    assert oks == {"untouched": True, "nothing_lost": True, "no_lesson_seen": None,
                   "forecasts": None, "same_grades": None}
    assert found["first_clean_day"] == FIRST


# --- The real engine ----------------------------------------------------------------------------


class LateCoins:
    """Coins that are first traded at a quarter past, so an hourly check finds no price for them,
    and finished candles that are published at a quarter past. Later both look like any other.
    Both can happen to one hour of a coin: then nobody knows that it was traded at all."""

    late, candles_late = {}, {}  # coin -> the share of its hours

    def is_late(self, coin, at):
        return random.Random(f"{coin} {at}").random() < self.late.get(coin, 0)

    def has_late_candle(self, coin, at):
        return random.Random(f"candle {coin} {at}").random() < self.candles_late.get(coin, 0)

    def hour_open(self, coin, at):
        if self.is_late(coin, at) and self.clock.now() < at + 15 * MINUTE:
            return None
        return super().hour_open(coin, at)

    def hours(self, coin, start, end):
        published = self.clock.now() - HOUR - 15 * MINUTE
        return [bar for bar in super().hours(coin, start, end)
                if bar.start <= published or not self.has_late_candle(coin, bar.start)]


class LateCalm(LateCoins, Calm):
    pass


class LateWalk(LateCoins, Walk):
    pass


@pytest.fixture(scope="module")
def twelve():
    """Twelve days with every kind of end: a target, an exit, a holding time that has to wait for a
    price, a loss of 3% that closes the ideas, and six hours in which nothing ran."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(engine, "fetch_schedules", lambda client, coins: client(coins))
        days = [FIRST + n * DAY for n in range(12)]
        scene = Scene(ny(FIRST, 6, 0), market=LateCalm, calendar=releases(days[3]))
        scene.tested()
        scene.script.ideas = {
            str(days[0]): [{"coin": "SOL"}, {"coin": "XRP", "hold_days": 2},
                           {"coin": "LINK", "hold_days": 1}],
            str(days[4]): [{"coin": "ADA"}, {"coin": "DOT"},
                           {"coin": "LTC", "entry_max": "99", "hold_days": 3}]}
        for coin, day, hour, price in (
                ("LINK", 1, 3, 104), ("LINK", 1, 11, 103), ("SOL", 2, 15, 125), ("BTC", 3, 12, 110),
                ("ADA", 5, 11, 90), ("BTC", 8, 14, 60), ("ETH", 8, 14, 60)):
            scene.market.level(coin, ny(days[day], hour, 0), price)
        scene.until(ny(days[0], 20))
        scene.market.late = {"LINK": 1}
        scene.until(ny(days[1], 11, 30))
        scene.market.late = {}
        scene.until(ny(days[5], 20))
        scene.clock.move(hours=6)
        scene.restart()
        scene.until(ny(days[-1], 10))
        yield scene


def test_the_engine_and_the_separate_calculation_agree_on_every_day(twelve):
    ends = {record["status"] for record in twelve.store.all("LOOP_FOLLOWED")}
    assert ends == {"TARGET_HIT", "EXIT_HIT", "TIME_UP", "NEVER_BOUGHT"}
    sales = " ".join(fill.reason for fill in twelve.fills(side="sell"))
    assert len(twelve.fills(side="sell")) == 5
    assert all(words in sales for words in ("target", "exit price", "holding time", "lost 3%"))
    assert twelve.problems().count("LINK has no price this hour, so its sale has to wait.") == 3
    assert any("did not run for 6 hours" in text for text in twelve.problems())
    assert len(twelve.fills("steady")) == 5
    for n in range(12):
        day = FIRST + n * DAY
        assert twelve.get("recheck", day)["differences"] == [], day  # As the engine asked it.
        assert recheck(twelve.store, twelve.market, day) == [], day


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_random_days_of_the_engine_hold_no_difference(seed, monkeypatch):
    """Three ideas every morning with near exits and targets, so that all places are often taken.
    Prices and candles that come late, and outages, all at random."""
    monkeypatch.setattr(engine, "fetch_schedules", lambda client, coins: client(coins))
    monkeypatch.setattr(engine, "memo_reasons", lambda *args: ["A test."])
    rng, others = random.Random(seed), sorted(set(COINS) - {"BTC", "ETH"})

    def planned(request, coins):
        idea = draft(engine_data(request)["facts"], rng, coins)
        most = float(idea["entry_max"]) * rng.uniform(0.97, 1)
        for field, low, high in (("entry_max", 1, 1), ("exit_price", 0.94, 0.97),
                                 ("target", 1.04, 1.07)):
            idea[field] = format(D(f"{most * rng.uniform(low, high):.6g}"), "f")
        return idea | {"hold_days": rng.choice((1, 2, 3, 5))}

    def answers(request):
        if request.seat.startswith("judge") and request.web:
            return says("fund", 0.95)
        answer = made_up(request)
        if ":memo" in request.call:
            rng.shuffle(others)
            answer |= {"ideas": [planned(request, others[n::3]) for n in range(3)],
                       "no_trade_reason": None}
        return answer

    scene = Scene(ny(FIRST, 6, 0), answers=answers, calendar=releases(FIRST + 4 * DAY),
                  market=LateWalk)
    scene.market.drift = {"BTC": 0.0006}
    scene.market.late, scene.market.candles_late = (dict.fromkeys(others, n) for n in (0.3, 0.2))
    scene.tested()
    while scene.now < ny(FIRST + 9 * DAY, 10):
        scene.until(scene.now + rng.randrange(5, 40) * HOUR)
        scene.clock.move(hours=rng.choice((1, 3, 8)))
        scene.restart()
    assert len(scene.fills(side="sell")) >= 3
    waited = [text for check in scene.store.all("LOOP_HOUR") for text in check["waiting"].values()]
    assert "3 ideas are already open." in waited and "There is no price for this hour." in waited
    plans = {record["idea_id"]: record["bought_at"] for record in scene.store.all("LOOP_FOLLOWED")}
    assert any(fill.at.isoformat() != plans.get(fill.idea_id, fill.at.isoformat())
               for fill in scene.fills(side="buy"))  # Money that came later than the plan.
    for n in range(10):
        assert recheck(scene.store, scene.market, FIRST + n * DAY) == [], n


@pytest.mark.parametrize("morning_first", [True, False])
def test_the_steady_part_may_trade_and_be_stopped_in_one_hour(morning_first, monkeypatch):
    """The morning's trade and that hour's check may come in either order."""
    monkeypatch.setattr(engine, "fetch_schedules", lambda client, coins: client(coins))
    scene = Scene(ny(FIRST, 7, 0))
    for coin in ("BTC", "ETH"):
        scene.market.level(coin, ny(FIRST + DAY, 8, 0), 20)
    scene.until(ny(FIRST + DAY, 7, 30))
    scene.clock.set(ny(FIRST + DAY, 8, 10))
    first, second = partial(scene.loop.morning, "timer"), scene.loop.hourly
    for part in (first, second) if morning_first else (second, first):
        part()
        scene.clock.move(seconds=20)
    assert [record["scope"] for record in scene.store.all("LOOP_PAUSE")] == ["steady"]
    assert len(scene.fills("steady")) == (6 if morning_first else 4)
    assert recheck(scene.store, scene.market, scene.today) == []


CHECKED = {  # kind -> the fields that are worked out again
    "LOOP_GRADE": ("coins", "median", "score", "graded"),
    "LOOP_PRICES": ("prices",),
    "LOOP_FOLLOWED": ("status", "bought_at", "bought_price", "closed_at", "closed_price", "result"),
    "LOOP_FILL": ("qty", "price", "cost", "at"),
    "LOOP_STEADY": ("readings", "targets", "traded"),
    "LOOP_VALUE": ("value", "cash", "steady", "ideas", "steady_gain", "ideas_gain", "prices"),
    "LOOP_HOUR": ("value", "steady_gain", "ideas_gain"),
}


def other(value):
    """Another value of the same kind: a hundredth more, an hour later, or another end."""
    if value in ("TARGET_HIT", "EXIT_HIT", "TIME_UP", "NEVER_BOUGHT"):
        return "TIME_UP" if value != "TIME_UP" else "EXIT_HIT"
    try:
        return str(datetime.fromisoformat(value) + HOUR).replace(" ", "T")
    except (TypeError, ValueError):
        number = D(str(value)) * D("1.01") + (0 if D(str(value)) else D("0.02"))
        return str(number) if isinstance(value, str) else float(number)


def places(value, way=()):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from places(inner, (*way, key))
    elif value is not None:
        yield way


@pytest.mark.parametrize(("kind", "field"), [
    (kind, field) for kind, fields in CHECKED.items() for field in fields])
def test_every_changed_number_of_the_engine_is_found(twelve, kind, field):
    """One change at a time, on records of the last ten days."""
    rows, last = twelve.store._rows, FIRST + 11 * DAY
    spots = [(record["_key"], way) for record in twelve.store.all(kind)
             if record["_at"] >= run_time(last - 9 * DAY) for way in places(record[field])]
    assert spots
    for key, way in random.Random(f"{kind} {field}").sample(spots, min(len(spots), 8)):
        kept = rows[key]
        packed = json.loads(kept[1])
        spot, path = packed["data"], (field, *way)
        for step in path[:-1]:
            spot = spot[step]
        spot[path[-1]] = other(spot[path[-1]])
        rows[key] = kept[0], json.dumps(packed), kept[2]
        try:
            assert recheck(twelve.store, twelve.market, last), (key, path)
        finally:
            rows[key] = kept
    assert recheck(twelve.store, twelve.market, last) == []
