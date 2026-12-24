"""Grades one morning's forecasts against what the coins did (design section 15).

``start`` and ``end`` are the prices at 08:00 New York on the forecast's day and on the day its
period ends. A coin missing either price is "unknown": it has no part in the median or the score.
"""

from decimal import Decimal
from statistics import median

from catalyst_lab.loop.skill_test import side


def _move(start: str | None, end: str | None) -> float | None:
    return None if start is None or end is None else float(Decimal(end) / Decimal(start) - 1)


def grade(forecast: dict[str, float], start: dict[str, str | None],
          end: dict[str, str | None]) -> dict:
    """The score is the share of graded coins placed on the right side of the median. A coin that
    is the middle one, in the forecast or in the outcome, counts half."""
    moves = {coin: _move(start.get(coin), end.get(coin))
             for coin in sorted({*forecast, *start, *end})}
    known = {coin: move for coin, move in moves.items() if move is not None}
    # The scanner's own middle is that of its whole list, graded or not.
    moved, placed = side(known), side(forecast)
    right = {coin: (1 + placed[coin] * moved[coin]) / 2 for coin in known if coin in placed}
    return {
        "median": median(known.values()) if known else None,
        "coins": {coin: {"move": move, "right": right.get(coin)} for coin, move in moves.items()},
        "score": sum(right.values()) / len(right) if right else None,
        "graded": len(right),
    }
