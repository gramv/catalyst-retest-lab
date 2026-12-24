"""What became of an idea, funded or not, by its own written plan (design sections 13 and 16).

The same hours always give the same answer, and a finished answer never changes when more hours
arrive.
"""

from datetime import datetime, timedelta
from decimal import Decimal

from catalyst_lab.loop.days import HOUR, loop_day, run_time
from catalyst_lab.loop.gates import buyable
from catalyst_lab.loop.model import Followed, HourBar, Idea
from catalyst_lab.loop.rules import SALE_WAIT_HOURS

DAY = timedelta(days=1)  # 24 hours: every time here is UTC.


def follow(idea: Idea, decided_at: datetime, hours: list[HourBar], cost_rate: Decimal,
           now: datetime) -> Followed:
    """Follow ``idea`` from ``decided_at`` to ``now``.

    ``hours`` holds the coin's candles in time order; hours without one are simply absent. The
    hour that is still running may be the last of them: only its open is used, so the caller may
    repeat the open as its high, low and close.

    * It buys at the first open after ``decided_at`` that is low enough, before the next morning's
      07:00 run. If that open is at or below the exit price, the idea is proven wrong already and
      is never bought, even if the price comes back.
    * From the hour it was bought, a finished candle that reaches the exit sells at the exit
      price, or at the candle's open if that is lower. One that only reaches the target sells at
      the target.
    * ``hold_days`` times 24 hours after buying it sells at the next open. With no candle in the
      24 hours after that moment the result is unknown.

    ``closed_at`` is the start of the hour it was sold in.
    """
    next_run = run_time(loop_day(decided_at) + DAY)
    seen = [bar for bar in hours if bar.start <= now]
    entry = next((bar for bar in seen
                  if decided_at < bar.start < next_run and bar.open <= idea.entry_max), None)
    if entry is None:
        return Followed("NEVER_BOUGHT" if now >= next_run else "NOT_YET")
    if not buyable(idea, entry.open):
        return Followed("NEVER_BOUGHT")
    time_up = entry.start + idea.hold_days * DAY
    too_late = time_up + SALE_WAIT_HOURS * HOUR

    def closed(status, bar, price):
        earned = price * (1 - cost_rate) - entry.open * (1 + cost_rate)
        return Followed(status, entry.start, entry.open, bar.start, price,
                        float(earned / (entry.open - idea.exit_price)))

    for bar in seen:
        if bar.start < entry.start:
            continue
        if bar.start >= too_late:
            break
        if bar.start >= time_up:
            return closed("TIME_UP", bar, bar.open)
        if bar.start + HOUR > now:
            break  # Still running: what it has reached so far can be overtaken by its low.
        if bar.low <= idea.exit_price:
            return closed("EXIT_HIT", bar, min(bar.open, idea.exit_price))
        if bar.high >= idea.target:
            return closed("TARGET_HIT", bar, idea.target)
    return Followed("UNKNOWN" if now >= too_late else "OPEN", entry.start, entry.open)
