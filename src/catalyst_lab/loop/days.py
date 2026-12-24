"""New York days and hours. A loop day runs from one 07:00 run to the next (design section 12).

07:00 and 08:00 exist on every New York day: the clocks change at 02:00.
"""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
RUN_AT = time(7, 0)
REFERENCE_AT = time(8, 0)
HOUR = timedelta(hours=1)


def _aware(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise ValueError("A time needs its time zone")
    return at


def loop_day(now: datetime) -> date:
    """The New York date of the latest 07:00 at or before ``now``."""
    local = _aware(now).astimezone(NEW_YORK)
    return local.date() if local.time() >= RUN_AT else local.date() - timedelta(days=1)


def run_time(day: date) -> datetime:
    return datetime.combine(day, RUN_AT, NEW_YORK).astimezone(UTC)


def reference_time(day: date) -> datetime:
    """08:00 in New York: the price every forecast of ``day`` is measured from."""
    return datetime.combine(day, REFERENCE_AT, NEW_YORK).astimezone(UTC)


def new_york_date(at: datetime) -> date:
    return _aware(at).astimezone(NEW_YORK).date()


def first_day(started_at: datetime) -> date:
    """The loop's first day: the date it was started on. Started before 07:00, the loop waits for
    07:00, and the loop day that is still running then is none of its days."""
    return new_york_date(started_at)


def hour_floor(at: datetime) -> datetime:
    return _aware(at).astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def due_hours(after: datetime, now: datetime) -> list[datetime]:
    """Every full UTC hour later than ``after`` and not later than ``now``."""
    hour, last = hour_floor(after) + HOUR, hour_floor(now)
    hours = []
    while hour <= last:
        hours.append(hour)
        hour += HOUR
    return hours
