"""The steady rule, the simulated account and the protections (design sections 3, 8, 13, 16)."""

import random
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from catalyst_lab.loop.book import Book, side_cost
from catalyst_lab.loop.protect import day_loss, learning_loss, losing_type, steady_fall
from catalyst_lab.loop.rules import DAY_CLOSE_IDEAS, DAY_STOP_BUYING, LEARNING_STOP, STEADY_STOP
from catalyst_lab.loop.steady import reading, targets, trades

AT = datetime(2026, 12, 28, 13, 0, tzinfo=UTC)  # 08:00 in New York.
HOUR = timedelta(hours=1)
CASH = D(100_000)
RATE = D("0.003")


def rising(count):
    return [D(100 + n) for n in range(count)]


def falling(count):
    return rising(count)[::-1]


# --- The steady rule --------------------------------------------------------------------------


def test_reading_counts_the_ten_checks():
    assert reading(rising(366)) == 1.0 and reading(falling(366)) == 0.0
    assert reading(rising(365)) is None


def test_reading_matches_a_hand_worked_mixed_case():
    # 266 days at 100, then 99 days at 50, and today 70.
    # Averages: the 20 and 50-day ones are 51.0 and 50.4, so yes. The 100-day one is
    #   (99 x 50 + 70) / 100 = 50.2, yes. The 150-day one is (50 x 100 + 5,020) / 150 = 66.8, yes.
    #   The 200-day one is (100 x 100 + 5,020) / 200 = 75.1, no.
    # Days ago: 28, 56 and 90 days ago it was 50, yes. 180 and 365 days ago it was 100, no.
    closes = [D(100)] * 266 + [D(50)] * 99 + [D(70)]
    assert reading(closes) == 0.7


def test_reading_looks_back_exactly_the_named_number_of_days():
    # Flat at 100, today 101, and one spike to 200 exactly 28 days ago. That fails the 28-day
    # check, the 50-day average (102.02) and the 100-day average (101.01). A day later than that
    # it fails only the two averages.
    closes = [D(100)] * 365 + [D(101)]
    assert reading(closes) == 1.0
    closes[-1 - 28] = D(200)
    assert reading(closes) == 0.7
    closes[-1 - 28], closes[-1 - 27] = D(100), D(200)
    assert reading(closes) == 0.8


def test_an_average_covers_today_and_the_days_just_before_it():
    # Flat at 100, today 101, and one spike to 200. A spike 20 days ago is outside the 20-day
    # average and fails only the 50 and 100-day ones; 19 days ago it fails that one too.
    for days_ago, expected in ((19, 0.7), (20, 0.8), (49, 0.8), (50, 0.9), (99, 0.9), (100, 1.0)):
        closes = [D(100)] * 365 + [D(101)]
        closes[-1 - days_ago] = D(200)
        assert reading(closes) == expected, days_ago


def test_a_price_that_only_equals_the_past_is_not_above_it():
    assert reading([D(100)] * 400) == 0.0


def test_older_closes_change_nothing():
    assert reading([D(1_000_000)] * 50 + rising(366)) == 1.0


def test_target_is_ten_percent_at_a_full_reading():
    assert targets({"BTC": 0.1, "ETH": 1.0}) == {"BTC": D("0.01"), "ETH": D("0.10")}


def test_every_reading_gives_a_target_without_float_dust():
    for tenths in range(11):
        assert targets({"BTC": tenths / 10, "ETH": None}) == {"BTC": D(tenths) / 100, "ETH": None}


def test_only_bitcoin_and_ether_ever_get_a_target():
    assert targets({"BTC": 1.0, "SOL": 1.0}) == {"BTC": D("0.1"), "ETH": None}


def test_a_small_difference_is_left_alone():
    goal = {"BTC": D("0.10")}
    assert trades(goal, {"BTC": D(9_600)}, CASH) == {}
    assert trades(goal, {"BTC": D(9_500)}, CASH) == {"BTC": D(500)}
    assert trades(goal, {"BTC": D(10_400)}, CASH) == {}
    assert trades(goal, {"BTC": D(10_500)}, CASH) == {"BTC": D(-500)}


def test_going_to_zero_sells_exactly_what_is_held():
    held = {"BTC": D("3123.456789")}
    assert trades({"BTC": D(0), "ETH": D("0.02")}, held, CASH) == {
        "BTC": D("-3123.456789"), "ETH": D(2_000)}


def test_an_unknown_reading_trades_nothing_and_sells_nothing():
    goal = targets({"BTC": None, "ETH": 0.5})
    assert trades(goal, {"BTC": D(9_000)}, CASH) == {"ETH": D(5_000)}


# --- Costs ------------------------------------------------------------------------------------


@pytest.mark.parametrize("volume, cost", [
    (200e6, "0.0030"), (100e6, "0.0030"), (99_999_999.0, "0.0035"), (20e6, "0.0035"),
    (2e6, "0.0045"), (0.5e6, "0.0060"), (0.0, "0.0060"), (None, "0.0060")])
def test_costs_follow_volume(volume, cost):
    assert side_cost(volume) == D(cost)


# --- The simulated account --------------------------------------------------------------------


def buy(book, part="steady", coin="BTC", dollars=D(10_000), price=D(100), at=AT, idea_id=None,
        **more):
    return book.buy(part, coin, dollars, price, RATE, at, idea_id, "test", **more)


def sell(book, part="steady", coin="BTC", qty=D(100), price=D(100), at=AT + 24 * HOUR,
         idea_id=None, **more):
    return book.sell(part, coin, qty, price, RATE, at, idea_id, "test", **more)


def test_cash_and_costs_add_up():
    book = Book(CASH)
    fill = buy(book)
    assert (fill.qty, fill.price, fill.cost, fill.side) == (D(100), D(100), D(30), "buy")
    assert book.cash == CASH - 10_000 - 30
    assert book.value({"BTC": D(100)}) == CASH - 30
    sold = sell(book, price=D(110))
    assert sold.cost == D(33)
    assert book.cash == book.value({}) == CASH - 30 + 1_000 - 33
    assert book.held("steady") == {}


def test_the_same_fills_give_the_same_book():
    book = Book(CASH)
    fills = [buy(book, dollars=D(1_000), price=D(7)),
             buy(book, "ideas", "SOL", D(2_500), D(33), idea_id="2026-12-28-SOL"),
             sell(book, qty=D(50), price=D(11))]
    again = Book.from_fills(CASH, fills)
    assert again.cash == book.cash
    assert [again.held(p) for p in ("steady", "ideas")] == [
        book.held(p) for p in ("steady", "ideas")]
    assert again.open_ideas() == book.open_ideas() == {"2026-12-28-SOL": fills[1]}


def test_the_two_parts_are_counted_apart():
    book = Book(CASH)
    buy(book, coin="ETH", dollars=D(5_000), price=D(50))
    buy(book, "ideas", "ETH", D(1_000), D(50), idea_id="2026-12-28-ETH")
    assert book.held("steady") == {"ETH": D(100)} and book.held("ideas") == {"ETH": D(20)}
    prices = {"ETH": D(60)}
    assert book.gain("steady", prices, None) == D(1_000) - 15
    assert book.gain("ideas", prices, None) == D(200) - 3
    assert book.value(prices) == CASH + D(1_000) - 15 + D(200) - 3
    with pytest.raises(ValueError):
        sell(book, coin="ETH", qty=D(120))  # The steady part cannot sell what ideas hold.


def test_value_is_unknown_when_a_held_coin_has_no_price():
    book = Book(CASH)
    buy(book)
    assert book.value({}) is None and book.value({"BTC": None}) is None
    assert book.gain("steady", {}, None) is None
    assert book.gain("ideas", {}, None) == 0  # It holds nothing, so nothing is missing.


def test_a_sale_never_exceeds_what_is_held_and_changes_nothing_when_refused():
    book = Book(CASH)
    with pytest.raises(ValueError):
        sell(book, qty=D(1))
    buy(book)
    cash = book.cash
    with pytest.raises(ValueError):
        sell(book, qty=D("100.0000001"))
    assert book.cash == cash and book.held("steady") == {"BTC": D(100)}


def test_an_idea_is_sold_whole_and_once():
    book, idea = Book(CASH), "2026-12-28-SOL"
    bought = buy(book, "ideas", "SOL", D(2_500), D(30), idea_id=idea)
    with pytest.raises(ValueError):
        sell(book, "ideas", "SOL", bought.qty / 2, idea_id=idea)
    with pytest.raises(ValueError):
        sell(book, "ideas", "SOL", bought.qty, idea_id="2026-12-21-SOL")
    buy(book, "ideas", "WIF", D(2_500), D(30), idea_id="2026-12-28-WIF")
    with pytest.raises(ValueError):  # The same quantity, but of the other idea's coin.
        sell(book, "ideas", "WIF", bought.qty, idea_id=idea)
    sold = sell(book, "ideas", "SOL", bought.qty, idea_id=idea)
    assert (bought.fill_id, sold.fill_id) == (f"{idea}:buy", f"{idea}:sell")
    assert list(book.open_ideas()) == ["2026-12-28-WIF"] and "SOL" not in book.held("ideas")
    with pytest.raises(ValueError):
        sell(book, "ideas", "SOL", bought.qty, idea_id=idea)


def test_an_idea_fill_needs_its_idea():
    with pytest.raises(ValueError):
        buy(Book(CASH), "ideas", "SOL")


def test_a_second_steady_fill_in_one_loop_day_needs_its_own_name():
    # The ledger keeps the first record under a name, so a second fill would vanish silently.
    book = Book(CASH)
    late = datetime(2026, 12, 29, 6, 0, tzinfo=UTC)  # 01:00 in New York, still the day before.
    assert buy(book).fill_id == "2026-12-28:steady:BTC"
    with pytest.raises(ValueError):
        sell(book, at=late)
    assert sell(book, at=late, fill_id="2026-12-28:protect:BTC").fill_id.endswith("protect:BTC")


@pytest.mark.parametrize("dollars, price", [(0, 100), (-5, 100), (1_000, 0), (99_900, 100)])
def test_a_buy_needs_money_and_a_price(dollars, price):
    book = Book(CASH)
    with pytest.raises(ValueError):  # 99,900 fits the cash but its cost does not.
        buy(book, dollars=D(dollars), price=D(price))
    assert book.cash == CASH and book.held("steady") == {}


def test_the_last_dollar_can_be_spent_and_not_one_cent_more():
    book = Book(D(10_030))
    buy(book)  # 10,000 and 30 of costs.
    assert book.cash == 0
    with pytest.raises(ValueError):
        buy(Book(D("10029.99")))


@pytest.mark.parametrize("qty, price", [(0, 100), (-5, 100), (5, 0), (5, -100)])
def test_a_sale_needs_a_quantity_and_a_price(qty, price):
    book = Book(CASH)
    buy(book)
    with pytest.raises(ValueError):
        sell(book, qty=D(qty), price=D(price))
    assert book.held("steady") == {"BTC": D(100)}


def test_an_idea_can_be_written_off_whole_and_once():
    book, idea = Book(CASH), "2026-12-28-SOL"
    bought = buy(book, "ideas", "SOL", D(2_500), D(30), idea_id=idea)
    buy(book)
    lost = book.write_off(idea, AT + HOUR, "gone")
    assert (lost.fill_id, lost.side, lost.coin, lost.qty) == (f"{idea}:sell", "sell", "SOL",
                                                              bought.qty)
    assert (lost.price, lost.cost, lost.at, lost.reason) == (0, 0, AT + HOUR, "gone")
    assert book.cash == CASH - D("2507.5") - 10_030  # Nothing comes back.
    assert book.open_ideas() == {} and book.held("ideas") == {}
    assert book.gain("ideas", {}, None) == D("-2507.5")
    again = Book.from_fills(CASH, book.fills)
    assert (again.cash, again.open_ideas()) == (book.cash, {})
    for never_open in (idea, "2026-12-28-WIF", "2026-12-28:steady:BTC"):
        with pytest.raises(ValueError):
            book.write_off(never_open, AT + 2 * HOUR, "gone")
    assert book.held("steady") == {"BTC": D(100)}


def test_everything_can_be_sold_while_going_through_the_list():
    book = Book(CASH)
    for coin in ("SOL", "WIF"):
        buy(book, "ideas", coin, D(1_000), idea_id=coin)
    for idea, bought in book.open_ideas().items():
        sell(book, "ideas", bought.coin, bought.qty, idea_id=idea)
    assert book.open_ideas() == {}
    buy(book)
    for coin, qty in book.held("steady").items():
        sell(book, coin=coin, qty=qty)
    assert book.held("steady") == {}


def test_gain_since_a_restart_counts_only_what_came_after():
    book = Book(CASH)
    restart = AT + 48 * HOUR
    buy(book)                                                   # 100 coins at 100, cost 30.
    sell(book, price=D(80))                                     # -2,000, cost 24. Now in cash.
    assert book.gain("steady", {}, None) == D(-2_054)
    assert book.gain("steady", {}, restart) == 0
    buy(book, dollars=D(8_000), price=D(80), at=restart + HOUR)  # 100 coins at 80, cost 24.
    assert book.gain("steady", {"BTC": D(90)}, restart) == D(1_000) - 24
    assert book.gain("steady", {"BTC": D(90)}, None) == D(1_000) - 24 - 2_054


def test_gain_since_a_restart_values_what_was_open_at_that_moment():
    book, idea = Book(CASH), "2026-12-28-SOL"
    restart = AT + 5 * HOUR
    bought = buy(book, "ideas", "SOL", D(2_000), D(20), idea_id=idea)  # 100 coins at 20.
    now, then = {"SOL": D(16)}, {"SOL": D(18)}
    assert book.gain("ideas", now, restart, then) == D(-200)  # From 18 to 16.
    assert book.gain("ideas", now, restart) is None           # Its price then is not known.
    sell(book, "ideas", "SOL", bought.qty, D(15), idea_id=idea)
    assert book.gain("ideas", {}, restart, then) == D(-300) - D("4.5")


def test_gains_of_both_parts_always_add_up_to_the_value():
    rng, book, at = random.Random(5), Book(CASH), AT
    price = {"BTC": D(50_000), "ETH": D(3_000), "SOL": D(90), "WIF": D("0.31")}
    middle = middle_price = None
    for step in range(60):
        at += HOUR
        price = {c: p * D(str(round(1 + rng.gauss(0, 0.03), 4))) for c, p in price.items()}
        coin = rng.choice(["BTC", "ETH"])
        have = book.held("steady").get(coin)
        if have and rng.random() < 0.5:
            sell(book, coin=coin, qty=have / 2, price=price[coin], at=at, fill_id=f"s{step}")
        else:
            buy(book, coin=coin, dollars=D(700), price=price[coin], at=at, fill_id=f"s{step}")
        if step in (10, 11):
            buy(book, "ideas", ("SOL", "WIF")[step - 10], price=price[("SOL", "WIF")[step - 10]],
                dollars=D(2_500), at=at, idea_id=f"i{step}")
        if step == 30:
            middle, middle_price = at, dict(price)
        if step == 40:
            sell(book, "ideas", "SOL", book.open_ideas()["i10"].qty, price["SOL"], at, "i10")
    dust = D("1e-15")
    whole = sum(book.gain(part, price, None) for part in ("steady", "ideas"))
    assert abs(CASH + whole - book.value(price)) < dust
    for part in ("steady", "ideas"):
        early = Book.from_fills(CASH, [f for f in book.fills if f.at <= middle])
        assert abs(early.gain(part, middle_price, None)
                   + book.gain(part, price, middle, middle_price)
                   - book.gain(part, price, None)) < dust


def test_a_book_refuses_the_same_fill_twice():
    fill = buy(Book(CASH))
    with pytest.raises(ValueError):
        Book.from_fills(CASH, [fill, fill])
    with pytest.raises(ValueError):
        Book.from_fills(CASH, [replace(fill, side="sell")])


# --- Protections ------------------------------------------------------------------------------


def test_the_loss_of_a_day_is_exact_at_the_limits():
    assert day_loss(CASH, D(98_000)) == DAY_STOP_BUYING
    assert day_loss(CASH, D(97_000)) == DAY_CLOSE_IDEAS
    assert day_loss(CASH, D("98000.01")) < DAY_STOP_BUYING
    assert day_loss(CASH, D(101_000)) == 0.0


def test_steady_fall_is_measured_from_its_best_point():
    assert steady_fall([D(0), D(5_000), D(-10_000)], CASH) == STEADY_STOP
    assert steady_fall([D(0), D(5_000), D(-10_000), D(4_000)], CASH) == 0.01
    assert steady_fall([D(100), D(200)], CASH) == 0.0


def test_a_part_that_only_lost_is_measured_from_its_start():
    assert steady_fall([D(-3_000), D(-15_000)], CASH) == STEADY_STOP
    assert steady_fall([], CASH) == 0.0


def test_the_learning_part_loss_is_a_share_of_the_account():
    assert learning_loss(D(-2_000), CASH) == LEARNING_STOP
    assert learning_loss(D(-1_999), CASH) < LEARNING_STOP
    assert learning_loss(D(500), CASH) == 0.0


def test_nineteen_bad_results_do_not_pause_a_type_and_twenty_do():
    assert not losing_type([-1.0] * 19, "strength")
    assert losing_type([-1.0] * 20, "strength")


def test_twenty_mixed_results_do_not_pause_a_type():
    assert not losing_type([-1.0, 0.9] * 10, "strength")  # -0.05 on average is well inside luck.
    assert not losing_type([1.0] * 20, "strength")


def test_losing_type_agrees_with_the_usual_range():
    assert losing_type([-1.0] * 60 + [1.0] * 40, "event")            # -0.20: clearly below.
    assert not losing_type([-1.0] * 55 + [1.0] * 45, "event")        # -0.10: not clear.


def spread_around(middle):
    """50 results evenly spread from 0.49 below ``middle`` to 0.49 above it."""
    return [middle + n / 100 for n in range(-49, 50, 2)]


def test_the_range_is_the_middle_90_percent():
    # The average of these results varies by 0.041, so the 90% range ends 0.067 above it, the
    # 80% range 0.052 and the 95% range 0.080.
    assert not losing_type(spread_around(-0.060), "event")
    assert losing_type(spread_around(-0.074), "event")


def test_a_range_that_ends_at_zero_is_not_below_zero():
    assert not losing_type([-1.0] + [0.0] * 19, "event")


def test_a_close_call_does_not_change_when_it_is_asked_again():
    close = spread_around(-0.067)  # Other seeds disagree about this one.
    assert len({losing_type(close, str(seed)) for seed in range(12)}) == 2
    assert len({losing_type(close, "event") for _ in range(12)}) == 1


def test_losing_type_is_repeatable_and_quick():
    rng = random.Random(3)
    results = [rng.gauss(-0.1, 1.2) for _ in range(200)]
    began = time.perf_counter()
    first = losing_type(results, "pressure")
    assert time.perf_counter() - began < 1
    assert all(losing_type(results, "pressure") == first for _ in range(3))


def test_the_loop_day_of_a_fill_follows_new_york():
    book = Book(CASH)
    fill = buy(book, at=datetime(2026, 12, 28, 11, 59, tzinfo=UTC))  # 06:59 in New York.
    assert fill.fill_id == f"{date(2026, 12, 27)}:steady:BTC"
