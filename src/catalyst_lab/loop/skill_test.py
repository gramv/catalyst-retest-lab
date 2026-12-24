"""Has the scanner skill, or would its forecasts score as well on other coins (design section 15)?

A round's score is compared with the scores the same forecasts get after whole forecast histories
are swapped at random between coins of similar jumpiness and size.

Sides and outcomes are +1 (above the middle), -1 (below) or 0 (exactly in the middle). They are
added up as whole numbers, so equal scores are exactly equal and every machine agrees.
"""

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from statistics import median

from catalyst_lab.loop.rules import (
    JUMPINESS_GROUPS,
    REVIEW_DAYS,
    REVIEW_LIMITS,
    SHUFFLES,
    SIZE_GROUPS,
)

RIVALS = ("calm", "large", "near_high", "last_month_weak")
_RIVAL_NUMBERS = {"calm": ("vol90", -1), "large": ("dvol30", 1), "near_high": ("high20", 1),
                  "last_month_weak": ("ret28", -1)}
GUESSING = 0.5  # The score of a scanner that takes no side.


@dataclass(frozen=True)
class Morning:
    day: date
    sides: dict[str, int]
    moved: dict[str, int | None]  # None, or no entry: the outcome is unknown.
    rivals: dict[str, dict[str, int]]


@dataclass(frozen=True)
class Shuffled:
    """The real score, and the average and spread of the shuffled ones. All None when nothing is
    graded; ``distance`` is also None when every shuffle scores the same."""

    score: float | None
    mean: float | None
    sd: float | None
    distance: float | None


def side(values: Mapping[str, float]) -> dict[str, int]:
    """Where each value lies against the middle one."""
    if not values:
        return {}
    middle = median(values.values())
    return {key: (value > middle) - (value < middle) for key, value in values.items()}


def rival_sides(facts: dict) -> dict[str, dict[str, int]]:
    """What the four simple rules say this morning. A coin whose number is missing is on neither
    side of that rule."""
    coins, out = facts["coins"], {}
    for rule in RIVALS:
        name, sign = _RIVAL_NUMBERS[rule]
        known = {coin: sign * row[name] for coin, row in coins.items() if row[name] is not None}
        out[rule] = {**dict.fromkeys(coins, 0), **side(known)}
    return out


def _split(coins, parts):
    size, extra = divmod(len(coins), parts)
    cuts = [number * size + min(number, extra) for number in range(parts + 1)]
    return [coins[start:end] for start, end in pairwise(cuts)]


def make_groups(vol90: Mapping[str, float | None],
                dvol30: Mapping[str, float | None]) -> list[list[str]]:
    """The groups that forecasts are swapped within: jumpiest coins first, and in each of those
    the smallest first. A coin missing either number counts as the jumpiest and the smallest."""
    coins = sorted({*vol90, *dvol30})
    missing = {coin for coin in coins if vol90.get(coin) is None or dvol30.get(coin) is None}
    by_jumpiness = sorted(coins, key=lambda c: -math.inf if c in missing else -vol90[c])
    return [group for part in _split(by_jumpiness, JUMPINESS_GROUPS) for group in _split(
        sorted(part, key=lambda c: -math.inf if c in missing else dvol30[c]), SIZE_GROUPS)]


def _graded(mornings):
    return [m for m in mornings if any(moved is not None for moved in m.moved.values())]


def _outcomes(mornings):
    """Each day's outcomes, weighted so that every day counts the same however many of its coins
    are known, and the total that stands for a coin always right on every day."""
    known = [sum(moved is not None for moved in m.moved.values()) for m in mornings]
    unit = math.lcm(*known)
    weighted = [{coin: moved * (unit // count) for coin, moved in m.moved.items() if moved}
                for m, count in zip(mornings, known, strict=True)]
    return weighted, unit * len(mornings)


def _agreement(sides, outcomes):
    return sum(day.get(coin, 0) * moved for day, outcome in zip(sides, outcomes, strict=True)
               for coin, moved in outcome.items())


def _tables(mornings, outcomes, groups):
    """For each group, how well every coin's forecasts fit every coin's outcomes over the round."""
    for group in groups:
        yield [[sum(m.sides[giver] * outcome.get(taker, 0)
                    for m, outcome in zip(mornings, outcomes, strict=True))
                for giver in group] for taker in group]


def shuffle_test(mornings: Sequence[Morning], groups: Sequence[Sequence[str]], seed: str,
                 shuffles: int) -> Shuffled:
    mornings = _graded(mornings)
    if not mornings:
        return Shuffled(None, None, None, None)
    grouped = {coin for group in groups for coin in group}
    if any(m.moved.keys() - grouped for m in mornings):
        raise ValueError("A coin is in no group")
    if any(grouped - m.sides.keys() for m in mornings):
        raise ValueError("A coin has no forecast")  # Never counted as half right.
    outcomes, whole = _outcomes(mornings)
    tables = [(table, list(range(len(table)))) for table in _tables(mornings, outcomes, groups)]
    rng = random.Random(seed)
    total = squares = 0
    for _ in range(shuffles):
        fit = 0
        for table, givers in tables:
            rng.shuffle(givers)
            fit += sum(row[giver] for row, giver in zip(table, givers, strict=True))
        total += fit
        squares += fit * fit
    score = GUESSING + _agreement([m.sides for m in mornings], outcomes) / (2 * whole)
    mean = GUESSING + total / (2 * whole * shuffles)
    sd = math.sqrt(shuffles * squares - total * total) / (2 * whole * shuffles)
    return Shuffled(score, mean, sd, (score - mean) / sd if sd else None)


def _result(test, limit, review_day, good_enough):
    if test.distance is None:
        return "NOT_YET"
    if test.distance >= limit and good_enough:
        return "PASS"
    # The first review is too early to fail anyone.
    return "FAIL" if test.distance < 0 and review_day > REVIEW_DAYS[0] else "NOT_YET"


def _limit(review_day):
    return REVIEW_LIMITS[REVIEW_DAYS.index(review_day)]


def _rival_scores(mornings):
    if not mornings:
        return dict.fromkeys(RIVALS)
    outcomes, whole = _outcomes(mornings)
    return {rule: GUESSING + _agreement([m.rivals[rule] for m in mornings], outcomes)
            / (2 * whole) for rule in RIVALS}


def lean(mornings: Sequence[Morning]) -> dict[str, float | None]:
    """The share of placements that each simple rule puts on the same side: 0.5 is no lean. Coins
    that either one leaves in the middle are not counted, and None means there were none."""
    out = {}
    for rule in RIVALS:
        both = [mark * m.rivals[rule].get(coin, 0) for m in mornings
                for coin, mark in m.sides.items()]
        placed = sum(product != 0 for product in both)
        out[rule] = sum(product > 0 for product in both) / placed if placed else None
    return out


def judge_scanner(mornings: Sequence[Morning], groups: Sequence[Sequence[str]], review_day: int,
                  seed: str) -> dict:
    """One review of a scanner. Whether a second round without a pass ends in a fail is decided
    by the caller, who knows the round."""
    mornings, limit = _graded(mornings), _limit(review_day)
    test, rivals = shuffle_test(mornings, groups, seed, SHUFFLES), _rival_scores(mornings)
    beats_rivals = test.score is not None and test.score > max(rivals.values())
    return {"result": _result(test, limit, review_day, beats_rivals), "score": test.score,
            "average": test.mean, "spread": test.sd, "distance": test.distance, "limit": limit,
            "rivals": rivals, "mornings": len(mornings), "lean": lean(mornings)}


def judge_lessons(with_lessons: Sequence[Morning], without: Sequence[Morning],
                  groups: Sequence[Sequence[str]], review_day: int, seed: str) -> dict:
    """The same test on the gap between the two scanners, on mornings that have both forecasts.

    ``score`` is the score with lessons minus the score without, so 0 means no difference, and
    ``average`` is the same gap after shuffling. ``lean`` covers only the placements the lessons
    changed: the share that moved toward each simple rule's side. Lessons that made the score
    lower can never pass, however unlucky the shuffled scores were.
    """
    plain = {m.day: m.sides for m in without}
    gaps = _graded([Morning(m.day, {coin: mark - plain[m.day][coin] for coin, mark
                                    in m.sides.items() if coin in plain[m.day]}, m.moved, m.rivals)
                    for m in with_lessons if m.day in plain])
    test, limit = shuffle_test(gaps, groups, seed, SHUFFLES), _limit(review_day)
    gap = {name: None if value is None else value - GUESSING
           for name, value in (("score", test.score), ("average", test.mean))}
    better = test.score is not None and test.score > GUESSING
    return {"result": _result(test, limit, review_day, better), **gap, "spread": test.sd,
            "distance": test.distance, "limit": limit, "rivals": {}, "mornings": len(gaps),
            "lean": lean(gaps)}
