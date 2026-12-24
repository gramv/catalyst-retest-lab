"""Data shared between the loop's modules. Plain values only: no behaviour, no clock."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True)
class DayBar:
    """A finished day, 00:00 to 24:00 UTC."""

    day: date
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class HourBar:
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True)
class Idea:
    idea_id: str  # "<memo day>-<coin>"
    day: date
    coin: str
    kind: str  # One of rules.IDEA_TYPES.
    entry_max: Decimal
    exit_price: Decimal
    target: Decimal
    hold_days: int
    chance: float  # The scanner's own. Never shown to a judge.
    draft: dict  # The whole memo entry as stored.


@dataclass(frozen=True)
class Fill:
    fill_id: str
    part: str  # "steady" or "ideas"
    coin: str
    side: str  # "buy" or "sell"
    qty: Decimal
    price: Decimal
    cost: Decimal  # Dollars: fee and spread.
    at: datetime
    idea_id: str | None
    reason: str


@dataclass(frozen=True)
class Verdict:
    seat: str
    answer: str  # "fund", "wait" or "reject"
    chance: float
    errors: tuple[dict, ...]
    missing_evidence: str
    # new_on_coinbase, binance_notice, removal_notice. None: it could not be looked up.
    questions: dict[str, bool | None]
    reasons: str
    wait: dict | None  # {"kind": "at_or_below" | "at_or_above" | "date", "value": str}


@dataclass(frozen=True)
class Gate:
    name: str
    ok: bool
    reason: str


@dataclass(frozen=True)
class Followed:
    # NOT_YET, NEVER_BOUGHT, OPEN, EXIT_HIT, TARGET_HIT, TIME_UP or UNKNOWN
    status: str
    bought_at: datetime | None = None
    bought_price: Decimal | None = None
    closed_at: datetime | None = None
    closed_price: Decimal | None = None
    result: float | None = None  # Per 1.00 at risk, after costs.


@dataclass(frozen=True)
class StepState:
    name: str  # "facts", "forecast:plain-1", ...
    state: str  # "done", "due", "later", "missed", "not set up" or "not needed"
    reason: str  # Plain English for the owner. Empty when there is nothing to say.
