"""Large token unlocks ahead (design section 17).

The free public DefiLlama schedules, read weekly, for 24 coins; a hand check for the other nine.
The rule that was tested: coins released all at once to insiders or private investors, added up
per UTC day, at least 5% of all the coins unlocked by the day before, and more than 30 days after
the first unlock. Steady vesting and coins for treasuries, users or miners do not count.
"""

import json
import math
import re
import time
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from catalyst_lab.loop.rules import (
    UNLOCK_MIN_AGE_DAYS,
    UNLOCK_REFRESH_DAYS,
    UNLOCK_SHARE,
    UNLOCK_STALE_DAYS,
)

HOST = "defillama-datasets.llama.fi"
SOURCE = f"https://{HOST}/emissions/"
SLUGS = {
    "AAVE": "aave", "ARB": "arbitrum-foundation", "AVAX": "avalanche", "BAT": "basic-attention",
    "BTC": "bitcoin", "CRV": "curve-finance", "DOGE": "dogecoin", "DOT": "polkadot-treasury",
    "ETH": "ethereum", "FIL": "filecoin", "GRT": "the-graph", "HYPE": "hyperliquid",
    "LDO": "lido", "LINK": "chainlink", "LTC": "litecoin", "ONDO": "ondo-finance",
    "POL": "polygon-bridge", "SKY": "sky", "SOL": "solana", "SUSHI": "sushi",
    "TRUMP": "official-trump", "UNI": "uniswap", "XTZ": "tezos", "YFI": "yearn",
}
HANDCHECK_FILE = Path(__file__).with_name("unlocks_handcheck_v1.json")
COUNTED = ("insiders", "privateSale")
# Every category seen in DefiLlama's files on 2026-12-24. A new name may be a new word for
# insiders, so it is refused until someone has looked at it.
CATEGORIES = frozenset(COUNTED + (
    "Uncategorized", "airdrop", "burned", "community", "ecosystem", "farming", "launch",
    "liquidity", "liquity", "migration", "noncirculating", "other", "publicSale", "staking"))
RETRY_PAUSES = (2, 6)  # Seconds.
REQUEST_PAUSE = 0.25
NO_CONNECTION = "CONNECTION_ERROR"
DAY = timedelta(days=1)
_PATH = re.compile(r"/emissions/[a-z0-9-]+")


class ScheduleError(Exception):
    """A schedule that could not be read or understood, as a short code. It must never be taken
    for a coin without unlocks."""


@dataclass(frozen=True)
class Unlock:
    day: date  # UTC
    share: float  # Of all the coins unlocked by the day before.


def parse_schedule(document) -> list[Unlock]:
    """The large unlocks in one DefiLlama document, past and future, oldest first."""
    try:
        cliffs, first_event = _cliffs(document["metadata"]["events"])
        days, totals, counted = _totals(document["documentedData"]["data"],
                                        document["categories"])
    except (AttributeError, IndexError, KeyError, OSError, OverflowError, TypeError,
            ValueError) as error:
        raise ScheduleError("SCHEDULE_NOT_UNDERSTOOD") from error
    first = next((day for day, total in zip(days, totals, strict=True) if total > 0), None)
    if first is None:
        raise ScheduleError("NOTHING_UNLOCKED")
    if first_event is not None and first_event < days[0]:
        raise ScheduleError("EVENT_BEFORE_THE_TOTALS")
    _check_no_event_is_missing(days, totals, counted, first, cliffs)
    unlocks = []
    for day in sorted(cliffs):
        if not _old_enough(day, first):
            continue
        before = totals[bisect_left(days, day) - 1]
        if before <= 0:
            raise ScheduleError("NOTHING_UNLOCKED")
        if cliffs[day] / before >= UNLOCK_SHARE:
            unlocks.append(Unlock(day, cliffs[day] / before))
    return unlocks


def _old_enough(day, first):
    return (day - first).days > UNLOCK_MIN_AGE_DAYS


def _cliffs(events):
    """Coins released at once to insiders and private investors, per day; and the day of the
    first event of any kind."""
    if not isinstance(events, list):
        raise ValueError("events must be a list")
    cliffs, first = {}, None
    for event in events:
        kind, category, day = event["unlockType"], event["category"], _day(event["timestamp"])
        if kind not in ("cliff", "linear") or category not in CATEGORIES:
            raise ValueError("an unknown kind of unlock")
        first = day if first is None else min(first, day)
        if kind == "cliff":
            amounts = event["noOfTokens"]
            if not isinstance(amounts, list) or not amounts:
                raise ValueError("no amount")
            coins = sum(_number(amount) for amount in amounts)
            if category in COUNTED:
                cliffs[day] = cliffs.get(day, 0) + coins
    return cliffs, first


def _totals(series, categories):
    """Per day, oldest first: all coins unlocked so far, and the counted groups' part of them.
    A label without a point on a day keeps its last amount."""
    counted_labels = {label for name in COUNTED for label in categories.get(name) or ()}
    # Hyperliquid's file names "Core Contributors (TBD)" and says nothing about when.
    if counted_labels - {entry["label"] for entry in series}:
        raise ScheduleError("INSIDERS_WITHOUT_DATES")
    points = [(entry["label"] in counted_labels,
               {_day(point["timestamp"]): _number(point["unlocked"]) for point in entry["data"]})
              for entry in series]
    if not points or not all(amounts for _, amounts in points):
        raise ValueError("no daily totals")
    days, totals, counted = sorted(set().union(*(amounts for _, amounts in points))), [], []
    last = [0.0] * len(points)
    for day in days:
        last = [amounts.get(day, before)
                for (_, amounts), before in zip(points, last, strict=True)]
        totals.append(sum(last))
        counted.append(sum(amount for (counts, _), amount in zip(points, last, strict=True)
                           if counts))
    return days, totals, counted


def _check_no_event_is_missing(days, totals, counted, first, cliffs):
    """The daily totals must agree with the events: a jump of the counted groups that is still
    large without the events beside it means the events are incomplete or filed under another
    name."""
    for n in range(1, len(days)):
        told = sum(cliffs.get(days[n] + step * DAY, 0) for step in (-1, 0, 1))
        untold = counted[n] - counted[n - 1] - told
        if (_old_enough(days[n], first) and untold > 0
                and untold >= UNLOCK_SHARE * totals[n - 1]):
            raise ScheduleError("UNLOCK_WITHOUT_EVENT")


def _day(timestamp):
    return datetime.fromtimestamp(int(timestamp), UTC).date()


def _number(value):
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError("not a number")
    return value


def load_handcheck(path=HANDCHECK_FILE) -> dict[str, dict]:
    """The coins without a schedule, checked by hand: ``{coin: entry}``."""
    return {entry["coin"]: entry for entry in json.loads(Path(path).read_text())["coins"]}


class UnlockBook:
    def __init__(self, schedules, handcheck, now):
        self._schedules = schedules  # coin -> (when it was read, its large unlocks)
        self._handcheck, self._now = handcheck, now

    @classmethod
    def from_records(cls, records, handcheck, now):
        """``records`` are the stored ``fetch_schedules`` answers. For each coin the newest one
        that could be read counts."""
        schedules = {}
        for record in sorted(records, key=lambda record: record["_at"]):
            for coin, entry in record["coins"].items():
                if entry["error"] is None:
                    schedules[coin] = (record["_at"], [
                        Unlock(date.fromisoformat(unlock["day"]), unlock["share"])
                        for unlock in entry["unlocks"]])
        return cls(schedules, handcheck, now)

    def due(self) -> list[str]:
        """The coins to download now: never read, or not for a week."""
        return [coin for coin in SLUGS if coin not in self._schedules
                or self._now - self._schedules[coin][0] >= UNLOCK_REFRESH_DAYS * DAY]

    def status(self, coin: str) -> str:
        """``scheduled`` (a large unlock is ahead), ``none_known``, ``stale`` or ``unknown``."""
        if coin not in self._schedules:
            return self._handcheck.get(coin, {}).get("status", "unknown")
        read_at, _ = self._schedules[coin]
        if self._now - read_at > UNLOCK_STALE_DAYS * DAY:
            return "stale"
        today = self._now.astimezone(UTC).date()
        return "scheduled" if self.next_large(coin, today) else "none_known"

    def next_large(self, coin: str, after: date) -> Unlock | None:
        """The first large unlock on or after the UTC day ``after``. Also told for a stale
        schedule, so that an open trade can still be sold in time."""
        _, unlocks = self._schedules.get(coin, (None, []))
        return min((unlock for unlock in unlocks if unlock.day >= after),
                   key=lambda unlock: unlock.day, default=None)


class _SchedulesOnly(httpx.BaseTransport):
    """Lets through a GET of one schedule and nothing else."""

    def __init__(self, delegate):
        self._delegate = delegate

    def handle_request(self, request):
        url = request.url
        if (request.method != "GET" or url.scheme != "https" or url.host != HOST
                or url.port not in (None, 443) or url.userinfo or not _PATH.fullmatch(url.path)):
            raise ScheduleError("REQUEST_NOT_ALLOWED")
        return self._delegate.handle_request(request)

    def close(self):
        self._delegate.close()


def schedule_client(transport=None) -> httpx.Client:
    return httpx.Client(timeout=60, follow_redirects=False, trust_env=False,
                        transport=_SchedulesOnly(transport or httpx.HTTPTransport()))


def fetch_schedules(client: httpx.Client, coins=tuple(SLUGS), sleep=time.sleep) -> dict:
    """The large unlocks of these coins, small enough to store. A coin that could not be read has
    a code under ``error``, and stays due. Once the site cannot be reached for one coin, the
    others are not tried: the morning waits for this."""
    entries, unlocks, error = {}, [], None
    for coin in coins:
        slug = SLUGS[coin]
        if error != NO_CONNECTION:
            sleep(REQUEST_PAUSE)
            try:
                unlocks, error = parse_schedule(_read(client, slug, sleep)), None
            except ScheduleError as failure:
                unlocks, error = [], str(failure)
        entries[coin] = {"slug": slug, "error": error, "unlocks": [
            {"day": unlock.day.isoformat(), "share": round(unlock.share, 6)}
            for unlock in unlocks]}
    return {"source": SOURCE, "coins": entries}


def _read(client, slug, sleep):
    for pause in (*RETRY_PAUSES, None):
        try:
            response = client.get(SOURCE + slug)
            code = f"HTTP_{response.status_code}"
        except httpx.HTTPError:
            response, code = None, NO_CONNECTION
        if code == "HTTP_200":
            try:
                return response.json()
            except ValueError:
                raise ScheduleError("INVALID_JSON") from None
        may_pass = code in (NO_CONNECTION, "HTTP_429") or code.startswith("HTTP_5")
        if pause is None or not may_pass:
            raise ScheduleError(code)
        sleep(pause)
