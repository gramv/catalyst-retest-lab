"""Forecast grades and the skill test (design section 15)."""

import itertools
import random
import statistics
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from catalyst_lab.loop import skill_test
from catalyst_lab.loop.days import reference_time
from catalyst_lab.loop.grading import grade
from catalyst_lab.loop.rules import COINS, REVIEW_DAYS, REVIEW_LIMITS, SHUFFLES
from catalyst_lab.loop.skill_test import (
    RIVALS,
    Morning,
    Shuffled,
    judge_lessons,
    judge_scanner,
    lean,
    make_groups,
    rival_sides,
    shuffle_test,
    side,
)
from tests.loop_kit import Clock, FakeMarket, facts_sheet

FIRST = date(2027, 1, 4)
SMALL = [["A", "B", "C"], ["D", "E", "F"]]
GROUPS = [list(COINS[start::6]) for start in range(6)]


def half_and_half(rng, coins=COINS):
    """A random day: as many coins above the middle as below, and one in the middle."""
    marks = [1] * (len(coins) // 2) + [-1] * (len(coins) // 2) + [0] * (len(coins) % 2)
    rng.shuffle(marks)
    return dict(zip(coins, marks, strict=True))


def guesses(count, seed="guess"):
    rng = random.Random(seed)
    return [half_and_half(rng) for _ in range(count)]


def made_up(count, *, right=1.0, seed="days", rivals=None):
    """Mornings where the scanner copies the outcome for a share ``right`` of the coins and
    says the opposite for the rest. The simple rules guess unless ``rivals`` names one."""
    rng = random.Random(seed)
    out = []
    for number in range(count):
        moved = half_and_half(rng)
        sides = {coin: mark if rng.random() < right else -mark for coin, mark in moved.items()}
        rules = {rule: half_and_half(rng) for rule in RIVALS}
        for rule, copies in (rivals or {}).items():
            rules[rule] = dict({"outcome": moved, "scanner": sides}[copies])
        out.append(Morning(FIRST + timedelta(days=number), sides, moved, rules))
    return out


def plain_score(mornings, holder=None):
    """The score as the design words it. ``holder[coin]`` is whose forecasts the coin is given."""
    days = []
    for morning in mornings:
        marks = [0.5 + morning.sides[holder[coin] if holder else coin] * moved / 2
                 for coin, moved in morning.moved.items() if moved is not None]
        if marks:
            days.append(statistics.fmean(marks))
    return statistics.fmean(days)


# --- Grades -----------------------------------------------------------------------------------


def test_a_grade_by_hand():
    out = grade({"A": 0.70, "B": 0.60, "C": 0.50, "D": 0.40, "E": 0.30},
                dict.fromkeys("ABCDE", "100"),
                {"A": "110", "B": "90", "C": "101", "D": "80", "E": "120"})
    # Moves +10%, -10%, +1%, -20%, +20%: C is the middle coin, and also the middle forecast.
    assert out["median"] == pytest.approx(0.01)
    assert out["coins"]["B"] == {"move": pytest.approx(-0.10), "right": 0.0}
    assert {coin: row["right"] for coin, row in out["coins"].items()} == {
        "A": 1.0, "B": 0.0, "C": 0.5, "D": 1.0, "E": 0.0}
    assert (out["score"], out["graded"]) == (0.5, 5)


def test_a_seven_day_grade_across_the_clock_change():
    clock = Clock(datetime(2027, 3, 1, 12, 0, tzinfo=UTC))
    market = FakeMarket(clock)
    begin, end = reference_time(date(2027, 3, 8)), reference_time(date(2027, 3, 15))
    assert (begin, end) == (datetime(2027, 3, 8, 13, tzinfo=UTC),
                            datetime(2027, 3, 15, 12, tzinfo=UTC))
    for number, coin in enumerate(COINS):  # The last coin gains most, but only at 08:00 sharp.
        market.set_hour(coin, begin, 100, 100, 100, 100)
        market.set_hour(coin, end, 100 + number, 200, 50, 100)
    clock.set(end)
    prices = [{coin: str(market.hour_open(coin, at)) for coin in COINS} for at in (begin, end)]
    out = grade({coin: number / 100 for number, coin in enumerate(COINS)}, *prices)
    assert out["graded"] == 33 and out["median"] == pytest.approx(0.16)
    assert out["score"] == pytest.approx(32.5 / 33)  # All right; the middle coin counts half.


def test_a_missing_price_is_unknown_and_the_rest_are_graded():
    forecast = {"A": 0.7, "B": 0.6, "C": 0.5, "D": 0.4, "E": 0.3}
    start = {"A": "100", "B": None, "C": "100", "D": "100", "E": "100"}
    end = {"A": "110", "B": "150", "C": "100", "D": "90"}  # E is not even listed.
    out = grade(forecast, start, end)
    assert out["coins"]["B"] == out["coins"]["E"] == {"move": None, "right": None}
    # The middle move is the middle of A, C and D. The middle forecast is still that of all five.
    assert out["median"] == 0.0
    assert [out["coins"][coin]["right"] for coin in "ACD"] == [1.0, 0.5, 1.0]
    assert (out["score"], out["graded"]) == (pytest.approx(2.5 / 3), 3)


def test_the_middle_coin_counts_half():
    start = dict.fromkeys("ABC", "1")
    end = {"A": "3", "B": "2", "C": "1"}
    assert grade({"A": 0.6, "B": 0.9, "C": 0.1}, start, end)["coins"]["B"]["right"] == 0.5
    # Exactly at the scanner's own middle counts half too, for as many coins as share it.
    flat = grade(dict.fromkeys("ABC", 0.5), start, end)
    assert {row["right"] for row in flat["coins"].values()} == {0.5} and flat["score"] == 0.5


def test_no_prices_means_no_score():
    out = grade({"A": 0.6, "B": 0.4}, {"A": None, "B": "1"}, {"A": "1", "B": None})
    assert (out["median"], out["score"], out["graded"]) == (None, None, 0)
    assert out["coins"]["A"] == {"move": None, "right": None}


def test_a_coin_without_a_forecast_still_counts_for_the_middle():
    out = grade({"A": 0.6, "B": 0.4}, dict.fromkeys("ABC", "10"), {"A": "11", "B": "12", "C": "13"})
    assert out["median"] == pytest.approx(0.2)
    assert out["coins"]["C"] == {"move": pytest.approx(0.3), "right": None}
    assert (out["score"], out["graded"]) == (0.25, 2)  # A wrong, B the middle coin.


def test_very_small_prices_are_exact():
    out = grade({"A": 0.6, "B": 0.5, "C": 0.4}, dict.fromkeys("ABC", "0.00000401"),
                {"A": "0.00000403", "B": "0.00000402", "C": "0.00000401"})
    assert out["coins"]["A"]["move"] == float(D("0.00000403") / D("0.00000401") - 1)
    assert out["score"] == pytest.approx(2.5 / 3)


# --- Sides, simple rules and groups -----------------------------------------------------------


def test_sides_are_taken_against_the_middle():
    assert side({"A": 0.9, "B": 0.5, "C": 0.1}) == {"A": 1, "B": 0, "C": -1}
    assert side({"A": 0.9, "B": 0.5, "C": 0.4, "D": 0.1}) == {"A": 1, "B": 1, "C": -1, "D": -1}
    assert side({"A": 0.9, "B": 0.5, "C": 0.5, "D": 0.5}) == {"A": 1, "B": 0, "C": 0, "D": 0}
    assert side({}) == {}


def test_each_simple_rule_picks_its_own_top_half():
    numbers = {"vol90": 0.05, "dvol30": 5e6, "high20": 0.9, "ret28": 0.0}
    calm = {**numbers, "vol90": 0.02}
    large = {**numbers, "dvol30": 9e8}
    near_high = {**numbers, "high20": 1.0}
    weak = {**numbers, "ret28": -0.4}
    facts = {"coins": {"CALM": calm, "LARGE": large, "NEAR": near_high, "WEAK": weak,
                       "PLAIN": numbers}}
    out = rival_sides(facts)
    assert tuple(out) == RIVALS
    assert {rule: [coin for coin, mark in marks.items() if mark == 1]
            for rule, marks in out.items()} == {
        "calm": ["CALM"], "large": ["LARGE"], "near_high": ["NEAR"], "last_month_weak": ["WEAK"]}


def test_a_coin_with_a_missing_number_is_on_neither_side_of_that_rule_only():
    facts = facts_sheet(coins={"SOL": {"vol90": None}})
    out = rival_sides(facts)
    assert out["calm"]["SOL"] == 0 and set(out["calm"]) == set(COINS)
    others = [mark for coin, mark in out["calm"].items() if coin != "SOL"]
    assert sorted(others) == [-1] * 16 + [1] * 16
    assert out["large"] == rival_sides(facts_sheet())["large"]


def test_groups_are_6_5_6_5_6_5():
    rng = random.Random(3)
    vol90 = {coin: rng.random() for coin in COINS}
    dvol30 = {coin: rng.random() for coin in COINS}
    groups = make_groups(vol90, dvol30)
    assert [len(group) for group in groups] == [6, 5, 6, 5, 6, 5]
    assert sorted(coin for group in groups for coin in group) == sorted(COINS)
    # Groups come as jumpy, middle, calm, and inside each as small, large.
    for number in (0, 2):
        jumpier = groups[number] + groups[number + 1]
        calmer = groups[number + 2] + groups[number + 3]
        assert min(vol90[coin] for coin in jumpier) > max(vol90[coin] for coin in calmer)
    for number in (0, 2, 4):
        assert max(dvol30[coin] for coin in groups[number]) \
            < min(dvol30[coin] for coin in groups[number + 1])
    shuffled = rng.sample(COINS, len(COINS))
    assert make_groups({coin: vol90[coin] for coin in shuffled}, dvol30) == groups


def test_earlier_groups_take_the_extra_coin():
    coins = COINS[:32]
    groups = make_groups({coin: n for n, coin in enumerate(coins)}, dict.fromkeys(coins, 1.0))
    assert [len(group) for group in groups] == [6, 5, 6, 5, 5, 5]


def test_groups_do_not_depend_on_the_order_of_the_records():
    """The ledger returns the coins in another order. Equal and missing numbers must not care."""
    vol90 = {coin: None if number % 7 == 0 else 0.05 for number, coin in enumerate(COINS)}
    dvol30 = {coin: None if number % 5 == 0 else 1e6 for number, coin in enumerate(COINS)}
    groups = make_groups(vol90, dvol30)
    for seed in range(5):
        order = random.Random(seed).sample(COINS, len(COINS))
        assert make_groups({coin: vol90[coin] for coin in order},
                           {coin: dvol30[coin] for coin in reversed(order)}) == groups


@pytest.mark.parametrize("missing", ["vol90", "dvol30", "both"])
def test_a_coin_missing_a_number_goes_with_the_jumpiest_and_smallest(missing):
    vol90 = {coin: 0.01 * (n + 1) for n, coin in enumerate(COINS)}
    dvol30 = {coin: 1e6 * (n + 1) for n, coin in enumerate(COINS)}
    lone = COINS[0]  # With its numbers it is the calmest coin.
    assert lone not in make_groups(vol90, dvol30)[0]
    if missing != "dvol30":
        vol90[lone] = None
    if missing != "vol90":
        dvol30[lone] = None
    assert lone in make_groups(vol90, dvol30)[0]


# --- The shuffle ------------------------------------------------------------------------------


def small_case(known=1.0):
    rng = random.Random("small")
    coins = [coin for group in SMALL for coin in group]
    return [Morning(FIRST + timedelta(days=number), half_and_half(rng, coins),
                    {coin: mark if rng.random() < known else None
                     for coin, mark in half_and_half(rng, coins).items()}, {})
            for number in range(9)]


@pytest.mark.parametrize("known", [1.0, 0.6])
def test_shuffles_match_every_possible_swap_on_a_small_case(known):
    mornings = small_case(known)
    scores = []
    for first in itertools.permutations(SMALL[0]):
        for second in itertools.permutations(SMALL[1]):
            holder = dict(zip(SMALL[0] + SMALL[1], first + second, strict=True))
            scores.append(plain_score(mornings, holder))
    assert len(scores) == 36
    out = shuffle_test(mornings, SMALL, "small", 40_000)
    assert out.score == pytest.approx(plain_score(mornings))
    assert out.mean == pytest.approx(statistics.fmean(scores), abs=0.002)
    assert out.sd == pytest.approx(statistics.pstdev(scores), rel=0.02)
    assert out.distance == pytest.approx((out.score - out.mean) / out.sd)


def test_the_score_is_the_average_of_the_daily_grades():
    """Each day weighs the same, however many of its coins have a known outcome."""
    rng = random.Random("prices")
    mornings, daily = [], []
    for number in range(12):
        forecast = {coin: rng.random() for coin in COINS}
        start = {coin: "100" for coin in COINS}
        end = {coin: None if rng.random() < number / 12 else str(rng.randint(50, 150))
               for coin in COINS}
        out = grade(forecast, start, end)
        moved = side({coin: row["move"] for coin, row in out["coins"].items()
                      if row["move"] is not None})
        mornings.append(Morning(FIRST + timedelta(days=number), side(forecast), moved, {}))
        daily.append(out["score"])
    assert shuffle_test(mornings, GROUPS, "s", 10).score == pytest.approx(statistics.fmean(daily))


def test_a_day_with_no_known_outcome_does_not_count():
    mornings = made_up(20, right=0.6)
    empty = Morning(FIRST + timedelta(days=99), mornings[0].sides, dict.fromkeys(COINS),
                    mornings[0].rivals)
    assert shuffle_test([*mornings, empty], GROUPS, "s", 500) \
        == shuffle_test(mornings, GROUPS, "s", 500)
    assert judge_scanner([*mornings, empty], GROUPS, 28, "s")["mornings"] == 20


def test_swaps_stay_inside_their_group():
    """Forecasts that differ only between groups are the same after every swap."""
    sides = {coin: 1 if number < 3 else -1 for number, group in enumerate(GROUPS)
             for coin in group}
    mornings = [Morning(m.day, sides, m.moved, {}) for m in made_up(20)]
    out = shuffle_test(mornings, GROUPS, "s", 200)
    assert out.sd == 0.0 and out.distance is None and out.mean == out.score


def test_a_coin_outside_every_group_is_an_error():
    with pytest.raises(ValueError, match="group"):
        shuffle_test(made_up(3), GROUPS[:-1], "s", 10)


def test_a_missing_forecast_is_an_error_and_not_half_right():
    whole = made_up(3)
    partly = [Morning(m.day, {coin: mark for coin, mark in m.sides.items() if coin != "SOL"},
                      m.moved, m.rivals) for m in whole]
    with pytest.raises(ValueError, match="no forecast"):
        judge_scanner(partly, GROUPS, 28, "s")
    for pair in ((partly, whole), (whole, partly), (partly, partly)):
        with pytest.raises(ValueError, match="no forecast"):
            judge_lessons(*pair, GROUPS, 28, "s")


def test_the_same_records_give_the_same_answer():
    mornings = made_up(21, right=0.55)
    first = shuffle_test(mornings, GROUPS, "loop:round:scanner:1", 2000)
    assert first == shuffle_test(mornings[::-1], GROUPS, "loop:round:scanner:1", 2000)
    assert first != shuffle_test(mornings, GROUPS, "loop:round:scanner:2", 2000)


def test_the_answer_does_not_drift_between_machines_or_python_versions():
    """Fixed numbers. The method itself was checked against a separate numpy version."""
    out = shuffle_test(made_up(77, right=0.55), GROUPS, "loop:round:scanner:1", SHUFFLES)
    assert (out.score, out.mean, out.sd, out.distance) == pytest.approx(
        (0.5373868555686737, 0.5048215663124754, 0.009752480596115401, 3.3391801127161083),
        rel=1e-12)


# --- The verdict on the scanner ---------------------------------------------------------------


@pytest.mark.parametrize("review_day", REVIEW_DAYS)
def test_a_perfect_scanner_passes_and_a_backwards_one_fails(review_day):
    count = review_day - 7
    out = judge_scanner(made_up(count), GROUPS, review_day, "s")
    assert out["result"] == "PASS" and out["mornings"] == count
    assert out["score"] == pytest.approx(32.5 / 33)
    # A swap gives about one coin in six its own forecasts back, so the average is above a half.
    assert 0.5 < out["average"] < 0.6
    assert out["limit"] == REVIEW_LIMITS[REVIEW_DAYS.index(review_day)] < out["distance"]
    assert out["distance"] == pytest.approx((out["score"] - out["average"]) / out["spread"])
    assert set(out["rivals"]) == set(out["lean"]) == set(RIVALS)
    backwards = judge_scanner(made_up(count, right=0.0), GROUPS, review_day, "s")
    assert backwards["result"] == ("NOT_YET" if review_day == 28 else "FAIL")


def test_beating_the_shuffles_is_not_enough_without_beating_the_simple_rules():
    strong = made_up(49, right=0.8)
    assert judge_scanner(strong, GROUPS, 56, "s")["result"] == "PASS"
    beaten = judge_scanner(made_up(49, right=0.8, rivals={"near_high": "outcome"}), GROUPS, 56, "s")
    assert beaten["distance"] > beaten["limit"]
    assert beaten["rivals"]["near_high"] > beaten["score"] and beaten["result"] == "NOT_YET"
    level = judge_scanner(made_up(49, right=0.8, rivals={"calm": "scanner"}), GROUPS, 56, "s")
    assert level["rivals"]["calm"] == level["score"] and level["result"] == "NOT_YET"


def test_the_simple_rules_are_scored_on_the_same_known_outcomes():
    rng = random.Random("holes")
    mornings = [Morning(m.day, m.sides, {coin: mark if rng.random() < 0.8 else None
                                         for coin, mark in m.moved.items()}, m.rivals)
                for m in made_up(21, right=0.6)]
    out = judge_scanner(mornings, GROUPS, 28, "s")
    for rule in RIVALS:
        as_scanner = [Morning(m.day, m.rivals[rule], m.moved, {}) for m in mornings]
        assert out["rivals"][rule] == pytest.approx(plain_score(as_scanner))


def test_day_28_never_fails_anyone():
    for right in (0.0, 0.2, 0.4, 0.5):
        assert judge_scanner(made_up(21, right=right), GROUPS, 28, "s")["result"] == "NOT_YET"


def test_a_review_makes_at_least_5000_swaps():
    better, worse = made_up(21, right=0.6), made_up(21, right=0.5)
    assert SHUFFLES >= 5000
    test = shuffle_test(better, GROUPS, "s", SHUFFLES)
    out = judge_scanner(better, GROUPS, 28, "s")
    assert (out["average"], out["spread"], out["distance"]) == (test.mean, test.sd, test.distance)
    gaps = [Morning(b.day, {coin: b.sides[coin] - w.sides[coin] for coin in COINS}, b.moved, {})
            for b, w in zip(better, worse, strict=True)]
    test = shuffle_test(gaps, GROUPS, "s", SHUFFLES)
    out = judge_lessons(better, worse, GROUPS, 28, "s")
    assert (out["average"], out["spread"]) == (pytest.approx(test.mean - 0.5), test.sd)


@pytest.mark.parametrize(("review_day", "distance", "result"), [
    (28, 2.96, "PASS"), (28, 2.95, "NOT_YET"), (28, -0.01, "NOT_YET"),
    (56, 2.10, "PASS"), (56, 2.09, "NOT_YET"), (56, 0.0, "NOT_YET"), (56, -0.01, "FAIL"),
    (84, 1.71, "PASS"), (84, 1.70, "NOT_YET"), (84, 0.0, "NOT_YET"), (84, -0.01, "FAIL")])
def test_the_limits_of_each_review_day(monkeypatch, review_day, distance, result):
    monkeypatch.setattr(skill_test, "shuffle_test", lambda *_: Shuffled(
        0.9 + distance / 100, 0.9, 0.01, distance))
    assert judge_scanner(made_up(5), GROUPS, review_day, "s")["result"] == result
    assert judge_lessons(made_up(5), made_up(5), GROUPS, review_day, "s")["result"] == result


def test_lessons_that_made_the_score_lower_never_pass(monkeypatch):
    for score, result in ((0.49, "NOT_YET"), (0.5, "NOT_YET"), (0.51, "PASS")):
        monkeypatch.setattr(skill_test, "shuffle_test", lambda *_, score=score: Shuffled(
            score, score - 0.05, 0.01, 5.0))
        assert judge_lessons(made_up(5), made_up(5), GROUPS, 84, "s")["result"] == result


def test_nothing_graded_is_not_yet():
    for review_day in REVIEW_DAYS:
        out = judge_scanner([], GROUPS, review_day, "s")
        assert (out["result"], out["score"], out["distance"]) == ("NOT_YET", None, None)
        assert out["mornings"] == 0 and set(out["rivals"].values()) == {None}
        assert judge_lessons([], [], GROUPS, review_day, "s")["result"] == "NOT_YET"


def test_a_scanner_that_never_takes_a_side_is_not_yet():
    flat = [Morning(m.day, dict.fromkeys(COINS, 0), m.moved, m.rivals) for m in made_up(77)]
    out = judge_scanner(flat, GROUPS, 84, "s")
    assert (out["result"], out["score"], out["spread"]) == ("NOT_YET", 0.5, 0.0)
    assert out["distance"] is None and set(out["lean"].values()) == {None}


def test_lean_is_the_share_of_placements_shared_with_each_rule():
    marks = guesses(1)[0]
    against = {coin: -mark for coin, mark in marks.items()}
    half = {coin: mark if number % 2 else -mark for number, (coin, mark) in
            enumerate((coin, mark) for coin, mark in marks.items() if mark)}
    rules = {"calm": marks, "large": against, "near_high": half,
             "last_month_weak": dict.fromkeys(COINS, 0)}
    out = lean([Morning(FIRST, marks, dict.fromkeys(COINS, 1), rules)])
    assert out == {"calm": 1.0, "large": 0.0, "near_high": 0.5, "last_month_weak": None}


# --- The verdict on the lessons ---------------------------------------------------------------


def test_two_identical_scanners_are_not_yet():
    mornings = made_up(77, right=0.6)
    for review_day in REVIEW_DAYS:
        out = judge_lessons(mornings, mornings, GROUPS, review_day, "s")
        assert out["result"] == "NOT_YET" and out["distance"] is None
        assert (out["score"], out["average"], out["spread"]) == (0.0, 0.0, 0.0)


def test_lessons_that_help_pass_and_lessons_that_harm_fail():
    better, worse = made_up(49, right=0.7), made_up(49, right=0.5)
    assert [m.moved for m in better] == [m.moved for m in worse]  # The same days.
    out = judge_lessons(better, worse, GROUPS, 56, "s")
    assert out["result"] == "PASS" and out["mornings"] == 49
    assert out["score"] == pytest.approx(plain_score(better) - plain_score(worse))
    assert out["rivals"] == {}  # The gap need not beat the simple rules.
    assert judge_lessons(worse, better, GROUPS, 56, "s")["result"] == "FAIL"
    assert judge_lessons(worse[:21], better[:21], GROUPS, 28, "s")["result"] == "NOT_YET"


def test_only_mornings_with_both_forecasts_are_compared():
    better, worse = made_up(49, right=0.7), made_up(49, right=0.5)
    out = judge_lessons(better[2:], worse[:-3], GROUPS, 56, "s")
    assert out["mornings"] == 44
    assert out["score"] == pytest.approx(plain_score(better[2:-3]) - plain_score(worse[2:-3]))


def test_the_lessons_lean_counts_only_what_the_lessons_changed():
    calm = guesses(1)[0]
    plain = {coin: -mark for coin, mark in calm.items()}
    tilted = dict(plain)
    changed = [coin for coin, mark in calm.items() if mark][:4]
    for coin in changed:
        tilted[coin] = calm[coin]
    rules = {"calm": calm, "large": plain, "near_high": calm, "last_month_weak": calm}
    moved = guesses(1, "moved")[0]
    out = judge_lessons([Morning(FIRST, tilted, moved, rules)],
                        [Morning(FIRST, plain, moved, rules)], GROUPS, 28, "s")
    assert out["lean"]["calm"] == 1.0 and out["lean"]["large"] == 0.0


# --- Speed ------------------------------------------------------------------------------------


def test_a_full_review_takes_seconds_not_minutes():
    mornings = made_up(77, right=0.55)
    begin = time.perf_counter()
    shuffle_test(mornings, GROUPS, "s", SHUFFLES)
    assert time.perf_counter() - begin < 5
