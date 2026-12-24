"""Shared stand-ins for the learning loop's tests: a clock, a market and a morning sheet.

Prices are made up but repeatable: an hourly walk per coin, from which the daily candles are
built, so hours and days always agree.
"""

import copy
import math
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from functools import cache

from catalyst_lab.loop.book import side_cost
from catalyst_lab.loop.model import DayBar, HourBar
from catalyst_lab.loop.rules import COINS

START = datetime(2026, 12, 28, 11, 0, tzinfo=UTC)  # A Monday, 06:00 in New York.
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
PAST_DAYS = 420
AHEAD_DAYS = 130


class Clock:
    def __init__(self, start=START):
        self.at = start

    def now(self):
        return self.at

    def set(self, at):
        self.at = at
        return at

    def move(self, **step):
        self.at += timedelta(**step)
        return self.at


@cache
def _walk(seed, coin, first, hours, drift, wobble):
    rng = random.Random(f"{seed}:{coin}")
    level = math.log(10 ** rng.uniform(-3, 4))
    levels = [level]
    for _ in range(hours):
        level += drift + rng.gauss(0, wobble)
        levels.append(level)
    return tuple(math.exp(value) for value in levels)


def _price(value):
    return D(f"{value:.8g}")


class FakeMarket:
    """The ``Market`` the loop reads, without a network.

    ``drift`` gives a coin a steady push per hour, for example ``{"BTC": 0.0005}`` for a rising
    trend. ``drop_hour`` removes a candle, ``set_hour`` replaces one, and ``shift`` multiplies
    every price of a coin from a moment on.
    """

    def __init__(self, clock, *, seed=1, drift=None, coins=COINS, volume=None):
        self.clock, self.seed, self.coins = clock, seed, tuple(coins)
        self.drift, self.volume = dict(drift or {}), dict(volume or {})
        start = clock.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        self.first = start - PAST_DAYS * DAY
        self.hours_made = (PAST_DAYS + AHEAD_DAYS) * 24
        self.dropped, self.replaced, self.shifts = set(), {}, []
        self.days_made = {}  # (coin, day) -> DayBar or None, until a test changes a price.
        self.down = False

    # --- What a test can change ---------------------------------------------------------------
    def drop_hour(self, coin, at):
        self.dropped.add((coin, at))
        self.days_made.clear()

    def set_hour(self, coin, at, open, high, low, close):
        self.replaced[coin, at] = HourBar(at, D(str(open)), D(str(high)), D(str(low)),
                                          D(str(close)))
        self.days_made.clear()

    def shift(self, coin, at, factor):
        self.shifts.append((coin, at, float(factor)))
        self.days_made.clear()

    # --- What the loop reads ------------------------------------------------------------------
    def _bar(self, coin, at):
        if (coin, at) in self.dropped or coin not in self.coins:
            return None
        if (coin, at) in self.replaced:
            return self.replaced[coin, at]
        index = int((at - self.first) / HOUR)
        if not 0 <= index < self.hours_made:
            return None
        walk = _walk(self.seed, coin, self.first, self.hours_made, self.drift.get(coin, 0.0),
                     0.004)
        factor = math.prod(f for c, since, f in self.shifts if c == coin and at >= since)
        before, after = walk[index] * factor, walk[index + 1] * factor
        return HourBar(at, _price(before), _price(max(before, after) * 1.001),
                       _price(min(before, after) * 0.999), _price(after))

    def _check(self):
        if self.down:
            from catalyst_lab.loop.market import MarketDown

            raise MarketDown("TEST_MARKET_DOWN")

    def hour_open(self, coin, at):
        self._check()
        bar = self._bar(coin, at) if at <= self.clock.now() else None
        return bar.open if bar else None

    def hours(self, coin, start, end):
        self._check()
        bars, at = [], start
        while at < end:
            bar = self._bar(coin, at) if at + HOUR <= self.clock.now() else None
            if bar:
                bars.append(bar)
            at += HOUR
        return bars

    def daily(self, coin, last_day, count):
        self._check()
        bars = []
        for back in range(count - 1, -1, -1):
            day = last_day - timedelta(days=back)
            start = datetime(day.year, day.month, day.day, tzinfo=UTC)
            if start + DAY > self.clock.now():
                continue
            if (coin, day) not in self.days_made:
                self.days_made[coin, day] = self._day(coin, day, start)
            if self.days_made[coin, day]:
                bars.append(self.days_made[coin, day])
        return bars

    def _day(self, coin, day, start):
        hours = [bar for h in range(24) if (bar := self._bar(coin, start + h * HOUR))]
        if not hours:
            return None
        close, dollars = hours[-1].close, D(str(self.volume.get(coin, 20_000_000)))
        return DayBar(day, max(b.high for b in hours), min(b.low for b in hours), close,
                      dollars / close)


def facts_sheet(day=date(2026, 12, 28), **changes):
    """A complete, ordinary morning sheet. ``changes`` are merged in, for example
    ``facts_sheet(coins={"SOL": {"reading": None}}, market={"btc_reading": 0.4})``."""
    rng = random.Random(day.toordinal())
    coins = {}
    for number, coin in enumerate(COINS):
        price, dvol30 = D(str(100 + number)), round(10 ** rng.uniform(5.5, 9), 2)
        coins[coin] = {
            "price": str(price), "close": str(price), "ret1": round(rng.gauss(0, 0.03), 4),
            "ret7": round(rng.gauss(0, 0.08), 4), "ret28": round(rng.gauss(0, 0.2), 4),
            "ret90": round(rng.gauss(0, 0.3), 4), "vol90": round(rng.uniform(0.02, 0.09), 4),
            "dvol30": dvol30, "high20": round(rng.uniform(.7, 1), 4),
            "reading": rng.randrange(11) / 10, "days_listed": 900,
            "side_cost": float(side_cost(dvol30)),
            "unlock": {"status": "none_known", "next_large": None, "share": None},
        }
    sheet = {
        "day": day.isoformat(),
        "frozen_at": datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC).isoformat(),
        "missing": [], "coins": coins,
        "market": {"btc_reading": 0.7, "btc_reading_before": 0.7, "eth_reading": 0.6,
                   "btc_move_1d": 0.01},
        "calendar": {"expired": False, "event_today": False, "event_yesterday": False,
                     "next_14_days": [], "after_14_days": []},
    }
    return _merged(sheet, changes)


def _merged(base, changes):
    out = copy.deepcopy(base)
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merged(out[key], value)
        else:
            out[key] = value
    return out
