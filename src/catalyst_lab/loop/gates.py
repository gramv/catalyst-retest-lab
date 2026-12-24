"""What must be true before an idea gets paper money, and how much it gets (design sections 5, 13).

Every gate is checked and reported, passed or not. Anything missing or out of date blocks.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from catalyst_lab.loop.book import side_cost
from catalyst_lab.loop.days import loop_day, new_york_date
from catalyst_lab.loop.model import Gate, Idea, Verdict
from catalyst_lab.loop.rules import (
    BTC_GATE,
    GROWN_TIMES,
    IDEA_RISK,
    IDEA_SIZE,
    MAX_OPEN,
    STEADY_COINS,
    UNLOCK_WINDOW_DAYS,
    WORTH_MULTIPLE,
)

JUDGES = {"judge_lead": "The lead judge", "judge_second": "The second judge"}
QUESTIONS = ("new_on_coinbase", "binance_notice", "removal_notice")
# What a gate or a size depends on. The price is this hour's, with a gate of its own. The coin's
# own trend reading decides nothing, and a coin listed for less than a year never has one.
NEEDED = {"vol90": "90-day volatility", "dvol30": "30-day trading volume"}
CENT = Decimal("0.01")


@dataclass(frozen=True)
class GateInputs:
    now: datetime
    price: Decimal | None  # The coin's price at this hour.
    facts: dict  # The latest morning sheet.
    verdicts: dict[str, Verdict]  # By seat name.
    judges_passed: bool  # Both judges passed the mistake test.
    open_coins: frozenset[str]  # Coins of the ideas that are open now.
    paused: str | None  # Why this idea's type or all ideas are paused.
    day_limit: bool  # A one-day loss limit is on.


def expected_gain(chance: float, price: Decimal, target: Decimal, exit_price: Decimal) -> float:
    """The average gain before costs, as a share of the entry price."""
    chance = Decimal(str(chance))  # Through text, so that 0.35 is exactly 0.35.
    return float((chance * (target - price) - (1 - chance) * (price - exit_price)) / price)


def idea_dollars(value: Decimal, price: Decimal, exit_price: Decimal, cost_rate: Decimal,
                 grown: bool) -> Decimal:
    """Dollars to buy, in whole cents: the normal size, or less when a sale at the exit price
    would otherwise lose more than the account may lose on one idea, costs included."""
    if not 0 < exit_price < price:
        raise ValueError("The exit price must be below the price")
    times = GROWN_TIMES if grown else 1
    lost_per_dollar = 1 + cost_rate - exit_price / price * (1 - cost_rate)
    dollars = min(value * IDEA_SIZE, value * IDEA_RISK / lost_per_dollar) * times
    return dollars.quantize(CENT, rounding=ROUND_DOWN)


def buyable(idea: Idea, price: Decimal) -> bool:
    """Cheap enough, and not already at the price that proves the idea wrong."""
    return idea.exit_price < price <= idea.entry_max


def check_gates(idea: Idea, inputs: GateInputs) -> list[Gate]:
    """Every gate, always in this order. An idea is bought only when all of them are ok."""
    coin = inputs.facts["coins"].get(idea.coin, {})
    btc_reading = inputs.facts["market"]["btc_reading"]
    problems = {
        "both_judges": _judges_problem(inputs.verdicts),
        "judges_tested": None if inputs.judges_passed
        else "The judges have not both passed the mistake test.",
        "followed_only": f"{idea.coin} is followed without money: the steady part holds it."
        if idea.coin in STEADY_COINS else None,
        "price": _price_problem(idea, inputs.price),
        "worth_it": _worth_problem(idea, inputs, coin),
        "market": _market_problem(btc_reading),
        "unlock": _unlock_problem(idea, inputs.now, coin.get("unlock", {})),
        "calendar": _calendar_problem(idea, inputs),
        "room": _room_problem(idea, inputs.open_coins),
        "not_paused": inputs.paused,
        "day_limit": "The account lost too much since the morning run. Nothing new is bought."
        if inputs.day_limit else None,
        "facts_complete": _facts_problem(inputs, coin, btc_reading),
    }
    return [Gate(name, problem is None, "Passed." if problem is None else problem)
            for name, problem in problems.items()]


# Each of these returns what is wrong, in words for the owner, or None.


def _judges_problem(verdicts):
    for seat, who in JUDGES.items():
        verdict = verdicts.get(seat)
        if verdict is None:
            return f"{who} has not answered."
        if verdict.answer != "fund":
            return f"{who} said {verdict.answer}."
        if any(verdict.questions.get(name) is not False for name in QUESTIONS):
            return f"{who} did not answer no to all three fixed questions."
    return None


def _price_problem(idea, price):
    if price is None:
        return "There is no price for this hour."
    if price > idea.entry_max:
        return f"The price, {price}, is above the highest price worth paying, {idea.entry_max}."
    if not buyable(idea, price):
        return f"The price, {price}, is already at or below the exit price, {idea.exit_price}."
    return None


def _worth_problem(idea, inputs, coin):
    chances = [inputs.verdicts[seat].chance for seat in JUDGES if seat in inputs.verdicts]
    if len(chances) < len(JUDGES) or inputs.price is None:
        return "The expected gain cannot be worked out without both judges' chances and a price."
    if not all(0 <= chance <= 1 for chance in chances):
        return "A judge's chance of success is not between 0 and 1."
    gain = expected_gain(min(chances), inputs.price, idea.target, idea.exit_price)
    needed = float(WORTH_MULTIPLE * 2 * side_cost(coin.get("dvol30")))  # Two sides: in and out.
    if gain < needed:
        return f"The expected gain is {gain:.2%} and at least {needed:.2%} is needed."
    return None


def _market_problem(btc_reading):
    if btc_reading is None:
        return "The Bitcoin reading is unknown."
    if btc_reading < BTC_GATE:
        return f"The Bitcoin reading is {btc_reading:.0%} and at least {BTC_GATE:.0%} is needed."
    return None


def _unlock_problem(idea, now, unlock):
    if unlock.get("status") not in ("scheduled", "none_known"):
        return "Its unlock schedule is unknown or out of date."
    if unlock.get("next_large") is None:
        return None
    unlock_day = date.fromisoformat(unlock["next_large"])
    window_opens = unlock_day - timedelta(days=UNLOCK_WINDOW_DAYS)
    ends = now.astimezone(UTC) + timedelta(days=idea.hold_days)
    if ends.date() >= window_opens:  # Schedules name UTC days.
        return (f"A large unlock comes on {unlock_day} and the trade could still be open "
                f"{UNLOCK_WINDOW_DAYS} days before it.")
    return None


def _calendar_problem(idea, inputs):
    """An approval lasts past midnight in New York, and the sheet is then still the day before's.
    So the date of the hour counts, and also the day on which the idea was written, which can be
    yesterday."""
    calendar = inputs.facts["calendar"]
    if calendar["expired"]:
        return "The economic calendar has run out."
    releases = {event["date"] for event in calendar["next_14_days"]}
    if calendar["event_today"]:
        releases.add(inputs.facts["day"])
    if calendar["event_yesterday"]:
        releases.add((date.fromisoformat(inputs.facts["day"]) - timedelta(days=1)).isoformat())
    if new_york_date(inputs.now).isoformat() in releases:
        return "Today is an inflation release or a Federal Reserve decision."
    if idea.day.isoformat() in releases:
        return ("The idea was written on the day of an inflation release or a Federal Reserve "
                "decision, so it is not bought after that day either.")
    return None


def _room_problem(idea, open_coins):
    if idea.coin in open_coins:
        return f"An idea in {idea.coin} is already open."
    if len(open_coins) >= MAX_OPEN:
        return f"{MAX_OPEN} ideas are already open."
    return None


def _facts_problem(inputs, coin, btc_reading):
    if inputs.facts["day"] != loop_day(inputs.now).isoformat():
        return f"The morning facts are from {inputs.facts['day']}, not from today."
    missing = [words for name, words in NEEDED.items() if coin.get(name) is None]
    if btc_reading is None:
        missing.append("Bitcoin reading")
    return f"Missing this morning: {', '.join(missing)}." if missing else None
