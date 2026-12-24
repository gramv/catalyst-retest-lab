"""How much was lost, and whether a type of idea is losing (design sections 3, 8 and 13).

Losses are shares of the account and never below zero. The caller compares them with the limits
in ``rules``.
"""

import random
from decimal import Decimal
from statistics import quantiles

from catalyst_lab.loop.rules import RANGE, RANGE_DRAWS, TYPE_MIN_IDEAS


def _share(lost: Decimal, account: Decimal) -> float:
    return float(max(lost, Decimal(0)) / account)


def day_loss(value_at_run: Decimal, value_now: Decimal) -> float:
    """What the whole account lost since the latest morning run that succeeded."""
    return _share(value_at_run - value_now, value_at_run)


def steady_fall(gains: list[Decimal], account: Decimal) -> float:
    """How far the steady part is below its best point now.

    ``gains`` is its running gain (``Book.gain``) over time, the latest last, since the start or
    the owner's last restart. The gain was zero at that moment, so a part that only ever lost is
    measured from zero.
    """
    if not gains:
        return 0.0
    return _share(max(Decimal(0), *gains) - gains[-1], account)


def learning_loss(gain: Decimal, account_at_start: Decimal) -> float:
    """What the learning part lost since it started or was last restarted by the owner.
    ``account_at_start`` is the value of the whole account at that moment."""
    return _share(-gain, account_at_start)


def losing_type(results: list[float], seed: str) -> bool:
    """True when a type of idea lost more than bad luck explains: enough counted results, and the
    whole 90% range of their average is below zero. The same results and seed give the same
    answer. Asked again after every new idea, it also stops types that would break even: about 1 in
    6 of them by the 40th idea, and 1 in 4 by the 100th."""
    if len(results) < TYPE_MIN_IDEAS:
        return False
    rng, count = random.Random(seed), len(results)
    averages = [sum(rng.choices(results, k=count)) / count for _ in range(RANGE_DRAWS)]
    above = round((1 - RANGE) / 2, 6)  # The share of the averages above the range: one in 20.
    top_of_range = quantiles(averages, n=round(1 / above))[-1]
    return top_of_range < 0
