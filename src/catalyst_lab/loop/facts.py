"""The frozen morning sheet: the only market facts the scanner, the judges and the gates see
(design section 12). Pure: prices, unlocks, calendar and time are handed in.

A number that cannot be worked out is None and named under ``missing``, for example "price:YFI".
A day without a candle makes the numbers that need that day None; nothing is filled in.
"""

import math
from datetime import UTC, date, datetime, timedelta
from statistics import median, stdev

from catalyst_lab.loop.book import side_cost
from catalyst_lab.loop.days import HOUR, hour_floor, new_york_date
from catalyst_lab.loop.market import Market
from catalyst_lab.loop.rules import (
    AHEAD_DAYS,
    AVERAGES,
    COINS,
    HIGH_DAYS,
    LEAST_DAYS,
    LOOKBACKS,
    MAX_HOLD_DAYS,
    RETURNS,
    VOLATILITY_DAYS,
    VOLUME_DAYS,
)
from catalyst_lab.loop.steady import reading
from catalyst_lab.loop.unlocks import UnlockBook
from catalyst_lab.regime_gate import MacroCalendar

DAY = timedelta(days=1)
READING_DAYS = max(*AVERAGES, *LOOKBACKS) + 1
HISTORY_DAYS = READING_DAYS + 1  # One more, for yesterday's reading.
DIGITS = 6
SHEET_PARTS = ("coins", "market", "calendar")  # Where a fact can be found.


def build_facts(day: date, now: datetime, market: Market, unlocks: UnlockBook,
                calendar: MacroCalendar) -> dict:
    """The sheet for the loop day ``day``. ``MarketDown`` passes through: no sheet, no guess."""
    last_day = now.astimezone(UTC).date() - DAY
    coins, missing, reading_before = {}, [], None
    for coin in COINS:
        bars = market.daily(coin, last_day, HISTORY_DAYS)
        closes = {bar.day: bar.close for bar in bars}
        price = _last_price(market, coin, now)
        numbers = {"price": None if price is None else _plain(price),
                   **_numbers(bars, closes, last_day)}
        missing += [f"{name}:{coin}" for name, value in numbers.items() if value is None]
        unlock = _unlock(unlocks, coin, last_day + DAY)
        if unlock["status"] in ("unknown", "stale"):
            missing.append(f"unlock:{coin}")
        if coin == "BTC":
            reading_before = _reading(closes, last_day - DAY)
            if reading_before is None:
                missing.append("reading_before:BTC")
        coins[coin] = {
            **numbers,
            # HISTORY_DAYS means "at least that": the sheet looks back no further.
            "days_listed": (last_day - bars[0].day).days + 1 if bars else 0,
            "side_cost": float(side_cost(numbers["dvol30"])),
            "unlock": unlock,
        }
    releases = _releases(day, now, calendar)
    if releases["expired"]:
        missing.append("calendar")
    return {
        "day": day.isoformat(), "frozen_at": now.astimezone(UTC).isoformat(),
        "missing": missing, "coins": coins,
        "market": {"btc_reading": coins["BTC"]["reading"], "btc_reading_before": reading_before,
                   "eth_reading": coins["ETH"]["reading"], "btc_move_1d": coins["BTC"]["ret1"]},
        "calendar": releases,
    }


def _numbers(bars, closes, last_day):
    close = closes.get(last_day)
    last_20 = _unbroken(closes, last_day, HIGH_DAYS)
    return {
        "close": None if close is None else _plain(close),
        **{name: _return(close, closes.get(last_day - back * DAY))
           for name, back in RETURNS.items()},
        "vol90": _volatility(closes, last_day),
        "dvol30": _volume(bars, last_day),
        "high20": _round(close / max(last_20)) if last_20 else None,
        "reading": _reading(closes, last_day),
    }


def _return(close, earlier):
    return None if close is None or earlier is None else _round(close / earlier - 1)


def _volatility(closes, last_day):
    """The spread of the daily moves (sample standard deviation of log returns)."""
    days = [last_day - back * DAY for back in range(VOLATILITY_DAYS)]
    moves = [math.log(closes[day] / closes[day - DAY]) for day in days
             if day in closes and day - DAY in closes]
    return _round(stdev(moves)) if len(moves) >= LEAST_DAYS else None


def _volume(bars, last_day):
    """The middle day's trading in dollars."""
    dollars = [bar.close * bar.volume for bar in bars
               if bar.day > last_day - VOLUME_DAYS * DAY]
    return round(float(median(dollars)), 2) if len(dollars) >= LEAST_DAYS else None


def _reading(closes, last_day):
    return reading(_unbroken(closes, last_day, READING_DAYS))


def _unbroken(closes, last_day, count):
    """The closes of the ``count`` days ending with ``last_day``, or none of them if one is
    missing: counting back over a gap would compare with the wrong day."""
    days = [last_day - back * DAY for back in range(count - 1, -1, -1)]
    return [closes[day] for day in days] if all(day in closes for day in days) else []


def _unlock(unlocks, coin, today):
    ahead = unlocks.next_large(coin, today)
    return {"status": unlocks.status(coin),
            "next_large": ahead.day.isoformat() if ahead else None,
            "share": ahead.share if ahead else None}


def _releases(day, now, calendar):
    events = [{"date": new_york_date(at).isoformat(), "kind": kind, "label": label}
              for kind, at, label in calendar.events]
    dates = {event["date"] for event in events}

    def between(first, last):
        days = {(day + n * DAY).isoformat() for n in range(first, last + 1)}
        return [event for event in events if event["date"] in days]

    return {
        # An approval given today can last until tomorrow's run, so tomorrow must be known too.
        "expired": calendar.expired(now) or day + DAY > calendar.covers_through,
        "event_today": day.isoformat() in dates,
        "event_yesterday": (day - DAY).isoformat() in dates,
        "next_14_days": between(0, AHEAD_DAYS),  # And today.
        # The others that a trade can still meet: it may be bought until tomorrow morning.
        "after_14_days": between(AHEAD_DAYS + 1, 1 + MAX_HOLD_DAYS),
    }


def _round(value):
    return round(float(value), DIGITS)


def _last_price(market, coin, now):
    """The price at this hour. A coin with few trades often has none yet a few minutes into the
    hour. Then it is the last trade of the hour before."""
    hour = hour_floor(now)
    price = market.hour_open(coin, hour)
    if price is None and (before := market.hours(coin, hour - HOUR, hour)):
        price = before[-1].close
    return price


def _plain(price):
    return format(price, "f")  # Never "1.2E-7".


def fact_at(facts: dict, path: str) -> str | float | bool | None:
    """What the sheet holds at a place such as "coins.SOL.ret28" or "calendar.next_14_days.0.date".
    None when there is no such place, or nothing is known there."""
    steps = path.split(".") if isinstance(path, str) else [None]
    value = facts if steps[0] in SHEET_PARTS else None
    for step in steps:
        if isinstance(value, list):
            value = {str(place): item for place, item in enumerate(value)}
        value = value.get(step) if isinstance(value, dict) else None
    return None if isinstance(value, dict | list) else value
