"""Coinbase daily and hourly prices, keyless. The price at an hour is the open of the one-hour
candle that starts then; no candle means no price, which is not the same as Coinbase being down.
A coin that Coinbase does not list, or no longer lists, simply has no candles.
"""

import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from catalyst_lab.history_bars import CoinbaseCandleReader, HistoryBarError
from catalyst_lab.loop.days import HOUR, hour_floor
from catalyst_lab.loop.model import DayBar, HourBar
from catalyst_lab.pick_outcomes import parse_bars
from catalyst_lab.strategies.core import ShadowDataError

DAY = timedelta(days=1)
REQUEST_PAUSE = 0.15  # Seconds before every request.
RETRY_PAUSES = (1, 3, 9)  # Seconds, after an error that may pass.
MAY_PASS = ("HTTP_429", "HTTP_5", "CONNECTION_ERROR")
SETTLED = timedelta(minutes=10)  # Coinbase may still correct a candle that ended just now.
MAX_KEPT = 40_000  # Candles in memory: a year of days and a month of hours for every coin.


class MarketDown(Exception):
    """Coinbase could not be read. ``code`` is a short reason without any response text."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Market(Protocol):
    def daily(self, coin: str, last_day: date, count: int) -> list[DayBar]:
        """The finished days among the ``count`` days ending with ``last_day``, oldest first.
        A day without a candle is left out."""

    def hour_open(self, coin: str, at: datetime) -> Decimal | None:
        """The price at the start of the hour that ``at`` falls in, or None without a candle."""

    def hours(self, coin: str, start: datetime, end: datetime) -> list[HourBar]:
        """The finished hours that start in ``[start, end)``, oldest first, gaps left out."""


class CoinbaseMarket:
    """Finished candles are kept in memory, because one run reads the same ones many times.
    A running candle and a missing one are asked for again every time."""

    def __init__(self, reader: CoinbaseCandleReader, now: Callable[[], datetime],
                 sleep: Callable[[float], None] = time.sleep):
        self._reader, self._now, self._sleep = reader, now, sleep
        self._kept = {}  # (coin, timeframe, start) -> candle, oldest read first
        self._lock = threading.Lock()  # The hourly and the morning thread share one market.

    def daily(self, coin, last_day, count):
        end = datetime(last_day.year, last_day.month, last_day.day, tzinfo=UTC) + DAY
        return [DayBar(bar.start.date(), bar.high, bar.low, bar.close, bar.volume)
                for bar in self._finished(coin, "1Day", DAY, end - count * DAY, end)]

    def hours(self, coin, start, end):
        return [HourBar(bar.start, bar.open, bar.high, bar.low, bar.close)
                for bar in self._finished(coin, "1Hour", HOUR, start, end)]

    def hour_open(self, coin, at):
        at, now = hour_floor(at), self._now()
        if at > now:
            return None
        if at + HOUR > now:  # Still running: its open is final, the rest is not.
            bars = self._fetch(coin, "1Hour", at, at + HOUR)
        else:
            bars = self._finished(coin, "1Hour", HOUR, at, at + HOUR)
        return bars[0].open if bars else None

    def _finished(self, coin, timeframe, step, start, end):
        now, starts, at = self._now(), [], _next_start(start, step)
        while at < end and at + step <= now:
            starts.append(at)
            at += step
        with self._lock:
            found = {at: self._kept[coin, timeframe, at] for at in starts
                     if (coin, timeframe, at) in self._kept}
        unread = [at for at in starts if at not in found]
        if unread:
            bars = self._fetch(coin, timeframe, unread[0], unread[-1] + step)
            found.update((bar.start, bar) for bar in bars)
            self._keep(coin, timeframe, [bar for bar in bars
                                         if bar.start + step + SETTLED <= now])
        return [found[at] for at in starts if at in found]

    def _keep(self, coin, timeframe, bars):
        with self._lock:
            self._kept.update(((coin, timeframe, bar.start), bar) for bar in bars)
            while len(self._kept) > MAX_KEPT:
                del self._kept[next(iter(self._kept))]

    def _fetch(self, coin, timeframe, start, end):
        for pause in (*RETRY_PAUSES, None):
            try:
                bars = parse_bars(self._reader.bars(
                    f"{coin}/USD", start, end, timeframe,
                    pause=lambda: self._sleep(REQUEST_PAUSE)))
                break
            except HistoryBarError as error:
                code = str(error)
                if pause is None or not any(part in code for part in MAY_PASS):
                    raise MarketDown(code) from None
                self._sleep(pause)
            except (ShadowDataError, ArithmeticError, TypeError, ValueError):
                raise MarketDown("COINBASE_BAD_CANDLE") from None
        for bar in bars:
            if not all(p.is_finite() and p > 0 for p in (bar.open, bar.high, bar.low, bar.close)):
                raise MarketDown("COINBASE_BAD_PRICE")
        return bars


def _next_start(at, step):
    """The first candle start at or after ``at``. Hours and UTC days both count from 1970."""
    seconds = step.total_seconds()
    return datetime.fromtimestamp(-(-at.timestamp() // seconds) * seconds, UTC)
