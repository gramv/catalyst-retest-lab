"""The steady part's fixed rule: ten yes/no checks and a target size (design section 3).

The loop never changes this rule. Its checks compare finished 00:00 UTC closes; the latest one is
part of every average.
"""

from decimal import Decimal

from catalyst_lab.loop.rules import (
    AVERAGES,
    LOOKBACKS,
    STEADY_COINS,
    STEADY_FULL,
    STEADY_MIN_TRADE,
)

CLOSES_NEEDED = max(*AVERAGES, *LOOKBACKS) + 1


def reading(closes: list[Decimal]) -> float | None:
    """The share of "yes" answers, or None with too few closes.

    ``closes`` holds one close per day, oldest first, ending with the latest finished day. A
    price equal to the one it is compared with counts as "no".
    """
    if len(closes) < CLOSES_NEEDED:
        return None
    last = closes[-1]
    yes = sum(last * days > sum(closes[-days:]) for days in AVERAGES)
    yes += sum(last > closes[-1 - days] for days in LOOKBACKS)
    return yes / (len(AVERAGES) + len(LOOKBACKS))


def targets(readings: dict[str, float | None]) -> dict[str, Decimal | None]:
    """The share of the account each steady coin should hold. None: unknown, so leave it alone."""
    goal = {}
    for coin in STEADY_COINS:
        value = readings.get(coin)
        # Through text, so that a reading of 0.1 is exactly a tenth.
        goal[coin] = None if value is None else STEADY_FULL * Decimal(str(value))
    return goal


def trades(targets: dict[str, Decimal | None], held: dict[str, Decimal],
           value: Decimal) -> dict[str, Decimal]:
    """Dollars to buy (above zero) or sell (below zero) per coin.

    ``held`` is in dollars at today's prices and ``value`` is the whole account. A target of zero
    asks for exactly the dollars held; sell the whole quantity then, since dividing dollars by a
    price can round to a hair more than is held.
    """
    wanted = {}
    for coin, share in targets.items():
        if share is None:
            continue
        difference = share * value - held.get(coin, Decimal(0))
        if abs(difference) >= STEADY_MIN_TRADE * value:
            wanted[coin] = difference
    return wanted
