"""Private settings, read once from the environment. Nothing here is printed or recorded, except
the provider, model and effort of an AI seat, which are stored with each of its answers.

* ``LOOP_DATABASE_URL`` (required): the ledger, as the ``catalyst_risk`` role.
* ``LOOP_OWNER_PASSPHRASE`` (required to show the page): at least 20 characters.
* ``LOOP_START_CASH`` (optional): the simulated account's first dollars, default 100000.
* ``LOOP_SEATS_JSON`` (optional): who sits where, for example
  ``{"scanner": {"provider": "claude", "model": "...", "effort": "high",
  "prices": {"input": "4", "output": "20"}}}``. Prices are dollars per million tokens;
  ``search`` is dollars per web search. A seat left out is "not set up", which is not an error.
  The lead judge must come from another company than the scanner (design section 5).
"""

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

SEATS = ("scanner", "judge_lead", "judge_second", "writer")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PASSPHRASE_MIN = 20
# What reading and writing the cache costs, against the input price. Claude's list says 1.25 for
# the 5 minutes that we ask for, and at most a tenth. For anyone else the guess is a high one.
CACHE_PRICES = {"claude": (Decimal("0.1"), Decimal("1.25"))}
UNKNOWN_CACHE = Decimal(1), Decimal(2)


@dataclass(frozen=True)
class SeatConfig:
    name: str
    provider: str
    model: str
    effort: str
    prices: dict[str, Decimal]  # input, output, cache_read, cache_write, search


@dataclass(frozen=True)
class LoopSettings:
    database_url: str = field(repr=False)
    owner_passphrase: str | None = field(default=None, repr=False)
    start_cash: Decimal = Decimal("100000")
    seats: dict[str, SeatConfig] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        url = env.get("LOOP_DATABASE_URL", "").strip()
        if not url:
            raise ValueError("LOOP_DATABASE_URL is not set")
        passphrase = env.get("LOOP_OWNER_PASSPHRASE") or None
        if passphrase is not None and len(passphrase) < PASSPHRASE_MIN:
            raise ValueError(f"LOOP_OWNER_PASSPHRASE needs at least {PASSPHRASE_MIN} characters")
        cash = _money(env.get("LOOP_START_CASH") or "100000", "LOOP_START_CASH")
        if cash <= 0:
            raise ValueError("LOOP_START_CASH must be above zero")
        return cls(url, passphrase, cash, _seats(env.get("LOOP_SEATS_JSON") or "{}"))


def _money(value, name):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{name} must be a number") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{name} must be a number that is not below zero")
    return amount


def _seats(text):
    try:
        raw = json.loads(text)
    except ValueError:
        raise ValueError("LOOP_SEATS_JSON is not valid JSON") from None
    if not isinstance(raw, dict):
        raise ValueError("LOOP_SEATS_JSON must be an object")
    seats = {}
    for name, entry in raw.items():
        if name not in SEATS or not isinstance(entry, dict):
            raise ValueError(f"LOOP_SEATS_JSON: unknown seat {name!r}")
        provider, model = entry.get("provider"), entry.get("model")
        effort, prices = entry.get("effort", "high"), entry.get("prices")
        if not provider or not model or effort not in EFFORTS or not isinstance(prices, dict):
            raise ValueError(f"LOOP_SEATS_JSON: {name} needs provider, model, effort and prices")
        if "input" not in prices or "output" not in prices:
            raise ValueError(f"LOOP_SEATS_JSON: {name} needs input and output prices")
        amounts = {key: _money(value, f"{name} price {key}") for key, value in prices.items()}
        read, write = CACHE_PRICES.get(str(provider), UNKNOWN_CACHE)
        seats[name] = SeatConfig(name, str(provider), str(model), effort, {
            "cache_read": amounts["input"] * read, "cache_write": amounts["input"] * write,
            "search": Decimal("0.01"), **amounts})
    scanner, lead = seats.get("scanner"), seats.get("judge_lead")
    if scanner and lead and scanner.provider == lead.provider:
        raise ValueError("LOOP_SEATS_JSON: judge_lead needs another company's AI than scanner. "
                         "Leave it out until there is one")
    return seats
