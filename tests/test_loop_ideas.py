"""The money gates, the size of an idea and what became of it (design sections 5, 12, 13, 16)."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from catalyst_lab.loop.book import Book, side_cost
from catalyst_lab.loop.days import loop_day, run_time
from catalyst_lab.loop.follow import follow
from catalyst_lab.loop.gates import (
    GateInputs,
    buyable,
    check_gates,
    expected_gain,
    idea_dollars,
)
from catalyst_lab.loop.model import Followed, HourBar, Idea, Verdict
from catalyst_lab.loop.rules import COINS, IDEA_RISK, IDEA_SIZE, MAX_OPEN
from tests.loop_kit import Clock, FakeMarket, facts_sheet

DAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 14, 0, tzinfo=UTC)  # 09:00 in New York.
HOUR = timedelta(hours=1)
NAMES = ["both_judges", "judges_tested", "followed_only", "price", "worth_it", "market", "unlock",
         "calendar", "room", "not_paused", "day_limit", "facts_complete"]
CLEAN = {"new_on_coinbase": False, "binance_notice": False, "removal_notice": False}


def idea(**changes):
    base = Idea(idea_id="2026-12-28-SOL", day=DAY, coin="SOL", kind="strength",
                entry_max=D(101), exit_price=D(92), target=D(120), hold_days=12, chance=0.7,
                draft={})
    return replace(base, **changes)


def verdict(seat, answer="fund", chance=0.6, questions=CLEAN):
    return Verdict(seat, answer, chance, (), "", questions, "", None)


def judges(lead=None, second=None):
    return {"judge_lead": lead or verdict("judge_lead"),
            "judge_second": second or verdict("judge_second")}


def inputs(sheet=None, **changes):
    base = GateInputs(now=NOW, price=D(100), facts=sheet or sheet_with(), verdicts=judges(),
                      judges_passed=True, open_coins=frozenset(), paused=None, day_limit=False)
    return replace(base, **changes)


def sheet_with(day=DAY, coin=None, **changes):
    """A sheet on which the SOL idea passes every gate, with ``coin`` changing its SOL entry."""
    sol = {"reading": 0.8, "dvol30": 200e6, **(coin or {})}
    return facts_sheet(day, coins={"SOL": sol}, **changes)


def blocked(an_idea, some_inputs):
    """The gates that do not pass, after checking that all are answered in the fixed order."""
    gates = check_gates(an_idea, some_inputs)
    assert [gate.name for gate in gates] == NAMES
    assert all(gate.reason for gate in gates)
    return [gate.name for gate in gates if not gate.ok]


# --- Worth it and size ------------------------------------------------------------------------


def test_an_ordinary_idea_passes_every_gate():
    assert blocked(idea(), inputs()) == []


def test_expected_gain_is_a_share_of_the_entry_price():
    assert expected_gain(0.35, D(100), D(120), D(92)) == 0.018
    assert expected_gain(0.34, D(100), D(120), D(92)) == 0.0152
    assert expected_gain(0.0, D(100), D(120), D(92)) == -0.08
    assert expected_gain(0.35, D("0.0001"), D("0.00012"), D("0.000092")) == 0.018


def test_worth_it_uses_the_lower_judge_and_twice_the_cost():
    # 2 million dollars a day costs 0.0045 a side, so 0.009 for the round trip: 0.018 is needed.
    # Price 100, target 120, exit 92. At 0.35: 0.35 x 0.20 - 0.65 x 0.08 = 0.018, just enough.
    # At 0.34 it is 0.0152.
    sheet = sheet_with(coin={"dvol30": 2e6})
    for low, expected in ((0.35, []), (0.34, ["worth_it"])):
        for pair in (judges(verdict("judge_lead", chance=low)),
                     judges(second=verdict("judge_second", chance=low))):
            assert blocked(idea(), inputs(sheet, verdicts=pair)) == expected


def test_worth_it_uses_the_price_now_not_the_highest_price_worth_paying():
    pair = judges(verdict("judge_lead", chance=0.33))   # At 100: 0.0124. At 98: 0.0331.
    sheet = sheet_with(coin={"dvol30": 2e6})
    assert blocked(idea(), inputs(sheet, verdicts=pair)) == ["worth_it"]
    assert blocked(idea(), inputs(sheet, verdicts=pair, price=D(98))) == []


def test_the_scanners_own_chance_is_never_used():
    low = judges(verdict("judge_lead", chance=0.1), verdict("judge_second", chance=0.1))
    assert blocked(idea(chance=0.99), inputs(verdicts=low)) == ["worth_it"]
    assert blocked(idea(chance=0.01), inputs()) == []


@pytest.mark.parametrize("chance", [float("nan"), 1.2, -0.1])
def test_a_chance_that_is_no_chance_blocks(chance):
    for pair in (judges(verdict("judge_lead", chance=chance)),
                 judges(second=verdict("judge_second", chance=chance))):
        assert blocked(idea(), inputs(verdicts=pair)) == ["worth_it"]


def loss_at_exit(dollars, price, exit_price, rate):
    book = Book(D(100_000))
    fill = book.buy("ideas", "SOL", dollars, price, rate, NOW, "i", "test")
    book.sell("ideas", "SOL", fill.qty, exit_price, rate, NOW + HOUR, "i", "test")
    return D(100_000) - book.cash


def test_size_loses_a_quarter_percent_at_most():
    rate, account = D("0.003"), D(100_000)
    assert idea_dollars(account, D(100), D(96), rate, False) == 2_500
    # Exit 20% away: each dollar loses 1.003 - 0.8 x 0.997 = 0.2054, so 250 / 0.2054 = 1,217.13.
    small = idea_dollars(account, D(100), D(80), rate, False)
    assert small == D("1217.13")
    assert D("249.99") < loss_at_exit(small, D(100), D(80), rate) <= 250


@pytest.mark.parametrize("price, exit_price", [
    ("100", "99.9"), ("3", "2"), ("0.0000071", "0.000005"), ("61234.5", "1000"), ("7", "6.3")])
def test_size_and_risk_limits_hold_for_any_price(price, exit_price):
    for rate in (D("0.003"), D("0.006")):
        for grown, times in ((False, 1), (True, 2)):
            dollars = idea_dollars(D(83_211), D(price), D(exit_price), rate, grown)
            assert 0 < dollars <= D(83_211) * IDEA_SIZE * times
            lost = loss_at_exit(dollars, D(price), D(exit_price), rate)
            assert lost <= D(83_211) * IDEA_RISK * times


def test_growing_doubles_size_and_risk():
    rate, account = D("0.003"), D(100_000)
    assert idea_dollars(account, D(100), D(96), rate, True) == 5_000
    assert idea_dollars(account, D(100), D(80), rate, True) == D("2434.27")


def test_there_is_no_size_without_an_exit_below_the_price():
    for exit_price in (D(100), D(101)):
        with pytest.raises(ValueError):
            idea_dollars(D(100_000), D(100), exit_price, D("0.003"), False)


# --- Gates ------------------------------------------------------------------------------------


@pytest.mark.parametrize("coin, market, calendar, changes, expected", [
    ({"vol90": None}, {}, {}, {}, "facts_complete"),
    ({"dvol30": None}, {}, {}, {}, "facts_complete"),
    ({}, {"btc_reading": None}, {}, {}, "market facts_complete"),
    ({"unlock": {"status": "unknown"}}, {}, {}, {}, "unlock"),
    ({"unlock": {"status": "stale"}}, {}, {}, {}, "unlock"),
    ({"unlock": {"status": "something new"}}, {}, {}, {}, "unlock"),
    ({}, {}, {"expired": True}, {}, "calendar"),
    ({}, {}, {}, {"price": None}, "price worth_it"),
])
def test_every_missing_fact_blocks(coin, market, calendar, changes, expected):
    sheet = sheet_with(coin=coin, market=market, calendar=calendar)
    assert blocked(idea(), inputs(sheet, **changes)) == expected.split()


def test_a_number_no_gate_uses_does_not_block():
    """A coin with no trade in the first minutes of the morning, or listed for less than a year."""
    assert blocked(idea(), inputs(sheet_with(coin={"price": None, "reading": None}))) == []


def test_a_coin_that_is_not_on_the_sheet_blocks():
    sheet = sheet_with()
    del sheet["coins"]["SOL"]
    assert set(blocked(idea(), inputs(sheet))) == {"unlock", "facts_complete"}


def test_yesterdays_sheet_blocks():
    old = sheet_with(DAY - timedelta(days=1))
    assert blocked(idea(), inputs(old)) == ["facts_complete"]
    # Until the next 07:00 run the sheet is still today's, also after midnight in New York.
    night = datetime(2026, 12, 29, 11, 0, tzinfo=UTC)
    assert blocked(idea(), inputs(now=night)) == []
    assert blocked(idea(), inputs(now=night + HOUR)) == ["facts_complete"]


def with_unlock(days_ahead, status="scheduled"):
    day = None if days_ahead is None else (DAY + timedelta(days=days_ahead)).isoformat()
    return sheet_with(coin={"unlock": {"status": status, "next_large": day, "share": 0.08}})


def test_the_trade_must_end_before_the_unlock_week():
    sheet = with_unlock(20)
    assert blocked(idea(hold_days=12), inputs(sheet)) == []
    assert blocked(idea(hold_days=13), inputs(sheet)) == ["unlock"]
    assert blocked(idea(hold_days=1), inputs(with_unlock(5))) == ["unlock"]
    assert blocked(idea(hold_days=28), inputs(with_unlock(None))) == []


@pytest.mark.parametrize("bought, hold_days, unlock, expected", [
    # The window opens on 10 January, 00:00 UTC, which is 19:00 the evening before in New York.
    ("2026-12-28T23:00", 12, "2027-01-17", []),
    ("2026-12-29T00:00", 12, "2027-01-17", ["unlock"]),
    # Bought at 23:00 in New York and sold 7 times 24 hours later. The clocks change in between,
    # so that is midnight there: the first moment of 17 March, when the window is open.
    ("2027-03-10T04:00", 7, "2027-03-24", ["unlock"]),
    ("2027-03-10T04:00", 7, "2027-03-25", []),
])
def test_the_unlock_week_is_counted_in_utc_days_like_the_schedule(bought, hold_days, unlock,
                                                                   expected):
    now = datetime.fromisoformat(bought).replace(tzinfo=UTC)
    sheet = sheet_with(loop_day(now), coin={
        "unlock": {"status": "scheduled", "next_large": unlock, "share": 0.08}})
    assert blocked(idea(hold_days=hold_days), inputs(sheet, now=now)) == expected


def test_no_buying_on_release_days():
    today = sheet_with(calendar={"event_today": True})
    assert blocked(idea(), inputs(today)) == ["calendar"]


def test_a_release_day_starts_at_midnight_in_new_york():
    # An approval lasts until 07:00 the next morning, so it can reach into a release day while
    # the sheet is still the day before's.
    evening = datetime(2026, 12, 29, 4, 0, tzinfo=UTC)
    release = [{"date": "2026-12-29", "kind": "CPI", "label": "Consumer prices"}]
    eve = sheet_with(calendar={"next_14_days": release})
    assert blocked(idea(), inputs(eve, now=evening)) == []
    assert blocked(idea(), inputs(eve, now=evening + HOUR)) == ["calendar"]


@pytest.mark.parametrize("calendar", [
    {"event_today": True},
    {"next_14_days": [{"date": "2026-12-28", "kind": "CPI", "label": "Consumer prices"}]}])
def test_an_idea_from_a_release_day_stays_blocked_until_its_approval_ends(calendar):
    """It was written before the news. After midnight it is still the same idea."""
    sheet = sheet_with(calendar=calendar)
    midnight = datetime(2026, 12, 29, 5, 0, tzinfo=UTC)
    for hour in range(-15, 7):  # From 09:00 in New York to 06:00 the next morning.
        assert blocked(idea(), inputs(sheet, now=midnight + hour * HOUR)) == ["calendar"]
    gates = {hour: {gate.name: gate.reason for gate in check_gates(
        idea(), inputs(sheet, now=midnight + hour * HOUR))} for hour in (-1, 0)}
    assert gates[-1]["calendar"].startswith("Today is an inflation release")
    assert gates[0]["calendar"].startswith("The idea was written on the day of an inflation")


def test_an_idea_from_a_release_day_that_is_judged_a_day_later_is_not_bought_either():
    sheet = sheet_with(date(2026, 12, 29), calendar={"event_yesterday": True})
    noon = datetime(2026, 12, 29, 17, 0, tzinfo=UTC)
    assert blocked(idea(), inputs(sheet, now=noon)) == ["calendar"]
    assert blocked(idea(day=date(2026, 12, 29)), inputs(sheet, now=noon)) == []


def test_bitcoin_and_ether_are_followed_only():
    for coin in COINS:
        sheet = facts_sheet(DAY, coins={coin: {"dvol30": 200e6}})
        assert blocked(idea(coin=coin), inputs(sheet)) == (
            ["followed_only"] if coin in ("BTC", "ETH") else [])


@pytest.mark.parametrize("pair", [
    {}, {"judge_lead": verdict("judge_lead")}, {"judge_second": verdict("judge_second")},
    {"judge_lead": verdict("judge_lead"), "someone": verdict("someone")}])
def test_one_judge_is_not_enough(pair):
    assert blocked(idea(), inputs(verdicts=pair)) == ["both_judges", "worth_it"]


@pytest.mark.parametrize("seat", ["judge_lead", "judge_second"])
@pytest.mark.parametrize("change", [
    {"answer": "wait"}, {"answer": "reject"}, {"answer": "FUND?"},
    {"questions": {**CLEAN, "new_on_coinbase": True}},
    {"questions": {**CLEAN, "binance_notice": True}},
    {"questions": {**CLEAN, "removal_notice": True}},
    {"questions": {}}, {"questions": {"new_on_coinbase": False, "binance_notice": False}}])
def test_either_judge_can_stop_an_idea(seat, change):
    pair = {**judges(), seat: verdict(seat, **change)}
    assert blocked(idea(), inputs(verdicts=pair)) == ["both_judges"]


def test_untested_judges_get_no_money():
    assert blocked(idea(), inputs(judges_passed=False)) == ["judges_tested"]


def test_the_price_must_be_between_the_exit_and_the_most_worth_paying():
    assert blocked(idea(), inputs(price=D(101))) == []
    assert blocked(idea(), inputs(price=D("101.01"))) == ["price"]
    assert blocked(idea(), inputs(price=D("92.01"))) == []
    assert blocked(idea(), inputs(price=D(92))) == ["price"]
    assert buyable(idea(), D(101)) and not buyable(idea(), D(92))


def test_the_market_gate_is_half_the_checks():
    assert blocked(idea(), inputs(sheet_with(market={"btc_reading": 0.5}))) == []
    assert blocked(idea(), inputs(sheet_with(market={"btc_reading": 0.4}))) == ["market"]


def test_room_is_three_open_and_one_per_coin():
    three = frozenset(["ADA", "XRP", "LINK"])
    assert len(three) == MAX_OPEN
    assert blocked(idea(), inputs(open_coins=three)) == ["room"]
    assert blocked(idea(), inputs(open_coins=frozenset(["ADA", "XRP"]))) == []
    assert blocked(idea(), inputs(open_coins=frozenset(["SOL"]))) == ["room"]


def test_a_pause_and_a_day_limit_stop_buying():
    assert blocked(idea(), inputs(day_limit=True)) == ["day_limit"]
    gates = check_gates(idea(), inputs(paused="Ideas of this type lost too much."))
    assert [(g.name, g.reason) for g in gates if not g.ok] == [
        ("not_paused", "Ideas of this type lost too much.")]


def test_several_problems_are_all_named():
    sheet = sheet_with(coin={"unlock": {"status": "stale"}}, market={"btc_reading": 0.1},
                       calendar={"event_today": True})
    assert blocked(idea(), inputs(sheet, judges_passed=False, day_limit=True)) == [
        "judges_tested", "market", "unlock", "calendar", "day_limit"]


# --- Following an idea ------------------------------------------------------------------------

DECIDED = datetime(2026, 12, 28, 13, 40, tzinfo=UTC)  # 08:40 in New York.
NINE = datetime(2026, 12, 28, 14, 0, tzinfo=UTC)
MUCH_LATER = NINE + timedelta(days=60)
RATE = D("0.003")


def bar(at, open, high=None, low=None, close=None):
    open = D(str(open))
    high, low = (open if v is None else D(str(v)) for v in (high, low))
    return HourBar(at, open, high, low, open if close is None else D(str(close)))


def flat(start, count, price=100):
    return [bar(start + n * HOUR, price) for n in range(count)]


def after_buying(*bars, now=MUCH_LATER, **changes):
    """The idea bought at 09:00 at 100, and then these (open, high, low) candles."""
    hours = [bar(NINE, 100)] + [bar(NINE + (n + 1) * HOUR, *b) for n, b in enumerate(bars)]
    return follow(idea(**changes), DECIDED, hours, RATE, now)


def test_it_is_bought_at_the_first_full_hour_after_the_decision():
    hours = flat(NINE - 2 * HOUR, 4)
    got = follow(idea(), DECIDED, hours, RATE, NINE + 2 * HOUR)
    assert got == Followed("OPEN", NINE, D(100))
    on_the_hour = follow(idea(), NINE, hours, RATE, NINE + 2 * HOUR)
    assert on_the_hour.bought_at == NINE + HOUR


def test_it_waits_for_a_price_worth_paying():
    hours = [bar(NINE, 103, low=100), bar(NINE + HOUR, 101.5), bar(NINE + 2 * HOUR, 101)]
    assert follow(idea(), DECIDED, hours[:2], RATE, NINE + 2 * HOUR) == Followed("NOT_YET")
    got = follow(idea(), DECIDED, hours, RATE, NINE + 3 * HOUR)
    assert (got.status, got.bought_at, got.bought_price) == ("OPEN", NINE + 2 * HOUR, D(101))


def test_never_cheap_enough_is_never_bought():
    morning = run_time(DAY + timedelta(days=1))
    hours = flat(NINE, 22, 105) + flat(morning, 24, 100)  # Cheap only from the next 07:00 on.
    assert hours[21].start == morning - HOUR
    assert follow(idea(), DECIDED, hours, RATE, morning - timedelta(minutes=1)) == Followed(
        "NOT_YET")
    got = follow(idea(), DECIDED, hours, RATE, MUCH_LATER)
    assert got == Followed("NEVER_BOUGHT") and got.result is None


def test_the_last_hour_before_the_next_morning_still_buys():
    last = run_time(DAY + timedelta(days=1)) - HOUR
    got = follow(idea(), DECIDED, [bar(last, 100)], RATE, last + HOUR)
    assert (got.status, got.bought_at) == ("OPEN", last)


def test_a_decision_after_midnight_still_ends_at_the_same_mornings_run():
    decided = datetime(2026, 12, 29, 7, 30, tzinfo=UTC)  # 02:30 in New York.
    morning = run_time(DAY + timedelta(days=1))
    assert follow(idea(), decided, flat(morning, 5), RATE, MUCH_LATER) == Followed("NEVER_BOUGHT")


def test_the_buying_window_follows_the_clock_change():
    # On 14 March 2027 the clocks move, so 07:00 in New York comes at 11:00 UTC, not 12:00.
    decided = datetime(2027, 3, 13, 14, 10, tzinfo=UTC)
    seven = datetime(2027, 3, 14, 11, 0, tzinfo=UTC)
    assert follow(idea(), decided, flat(seven, 5), RATE, seven).status == "NEVER_BOUGHT"
    assert follow(idea(), decided, flat(seven - HOUR, 5), RATE, seven).status == "OPEN"


def test_an_hour_at_or_below_the_exit_ends_the_idea_even_if_the_price_comes_back():
    hours = [bar(NINE, 103), bar(NINE + HOUR, 92), bar(NINE + 2 * HOUR, 95)]
    before = NINE + 59 * timedelta(minutes=1)
    assert follow(idea(), DECIDED, hours, RATE, before) == Followed("NOT_YET")
    for now in (NINE + HOUR, NINE + 2 * HOUR, MUCH_LATER):  # At once, and for good.
        assert follow(idea(), DECIDED, hours, RATE, now) == Followed("NEVER_BOUGHT")
    above = [bar(NINE, "92.01")]
    assert follow(idea(), DECIDED, above, RATE, NINE).status == "OPEN"


def test_only_the_open_of_an_hour_after_the_decision_can_end_an_idea_before_it_is_bought():
    # 09:00 began before the decision. At 10:00 only the low is below the exit.
    hours = [bar(NINE, 90), bar(NINE + HOUR, 103, low=80), bar(NINE + 2 * HOUR, 95)]
    got = follow(idea(), NINE, hours, RATE, NINE + 2 * HOUR)
    assert (got.status, got.bought_at, got.bought_price) == ("OPEN", NINE + 2 * HOUR, D(95))


def test_the_exit_comes_first_in_the_same_hour():
    got = after_buying((100, 125, 91))
    assert (got.status, got.closed_price) == ("EXIT_HIT", D(92))
    in_the_buying_hour = follow(idea(), DECIDED, [bar(NINE, 100, 125, 91)], RATE, MUCH_LATER)
    assert (in_the_buying_hour.status, in_the_buying_hour.closed_at) == ("EXIT_HIT", NINE)


def test_touching_the_exit_or_the_target_is_enough():
    assert after_buying((100, 119.99, 92.01), now=NINE + 3 * HOUR).status == "OPEN"
    assert after_buying((100, 101, 92)).status == "EXIT_HIT"
    assert after_buying((100, 120, 99)).status == "TARGET_HIT"


def test_a_gap_fills_at_the_worse_price():
    down = after_buying((85, 88, 84))
    assert (down.status, down.closed_price) == ("EXIT_HIT", D(85))
    up = after_buying((130, 131, 125))  # The better price is not counted.
    assert (up.status, up.closed_price) == ("TARGET_HIT", D(120))


def test_hours_without_a_candle_are_skipped():
    hours = [bar(NINE + 3 * HOUR, 100), bar(NINE + 9 * HOUR, 100, 101, 91)]
    got = follow(idea(), DECIDED, hours, RATE, MUCH_LATER)
    assert (got.status, got.bought_at, got.closed_at) == (
        "EXIT_HIT", NINE + 3 * HOUR, NINE + 9 * HOUR)
    assert follow(idea(), DECIDED, [], RATE, NINE).status == "NOT_YET"
    assert follow(idea(), DECIDED, [], RATE, MUCH_LATER).status == "NEVER_BOUGHT"


def test_time_up_sells_at_the_first_price_after_the_holding_time():
    ends = NINE + timedelta(days=2)
    hours = flat(NINE, 48) + [bar(ends, 104, 125, 80)]
    got = follow(idea(hold_days=2), DECIDED, hours, RATE, ends)
    assert (got.status, got.closed_at, got.closed_price) == ("TIME_UP", ends, D(104))
    late = follow(idea(hold_days=2), DECIDED, flat(NINE, 48) + [bar(ends + 23 * HOUR, 103)], RATE,
                  MUCH_LATER)
    assert (late.status, late.closed_price) == ("TIME_UP", D(103))


def test_no_price_for_a_day_after_the_holding_time_is_unknown():
    ends = NINE + timedelta(days=2)
    hours = flat(NINE, 48) + [bar(ends + 24 * HOUR, 103)]
    waiting = follow(idea(hold_days=2), DECIDED, hours, RATE, ends + 23 * HOUR)
    assert waiting.status == "OPEN"
    for now in (ends + 24 * HOUR, MUCH_LATER):
        got = follow(idea(hold_days=2), DECIDED, hours, RATE, now)
        assert got == Followed("UNKNOWN", NINE, D(100))


def test_the_holding_time_is_counted_in_days_of_24_hours():
    decided = datetime(2027, 3, 13, 14, 10, tzinfo=UTC)
    bought = datetime(2027, 3, 13, 15, 0, tzinfo=UTC)  # 10:00 the day before the clocks change.
    got = follow(idea(hold_days=1), decided, flat(bought, 30), RATE,
                 bought + 30 * HOUR)
    assert got.closed_at == bought + timedelta(hours=24)


def test_the_result_after_costs_matches_a_hand_worked_case():
    # Bought at 100 with the exit at 92, so 8 is at risk. The target pays 120.
    # 120 x 0.997 - 100 x 1.003 = 119.64 - 100.3 = 19.34, and 19.34 / 8 = 2.4175.
    assert after_buying((100, 120, 99)).result == 2.4175
    # At the exit: 92 x 0.997 - 100.3 = -8.576, and -8.576 / 8 = -1.072.
    assert after_buying((100, 101, 91)).result == -1.072
    # A gap to 85: 84.745 - 100.3 = -15.555, and -15.555 / 8 = -1.944375.
    assert after_buying((85, 86, 84)).result == -1.944375
    assert after_buying((100, 101, 99), now=NINE + 2 * HOUR).result is None


def test_only_the_open_of_the_running_hour_counts():
    # A candle that is not finished can still reach the exit after it reached the target.
    running = NINE + 90 * timedelta(minutes=1)
    assert after_buying((125, 125, 85), now=running).status == "OPEN"
    assert after_buying((125, 125, 85), now=NINE + 2 * HOUR).status == "EXIT_HIT"
    bought = follow(idea(), DECIDED, [bar(NINE, 100, 125, 85)], RATE, NINE)
    assert bought == Followed("OPEN", NINE, D(100))


def test_candles_from_the_future_are_ignored():
    hours = [bar(NINE, 105), bar(NINE + HOUR, 100)]
    assert follow(idea(), DECIDED, hours, RATE, NINE + 59 * timedelta(minutes=1)).status == (
        "NOT_YET")


def test_a_finished_result_never_changes_as_more_hours_arrive():
    seen = set()
    for seed in range(12):
        clock = Clock(DECIDED)
        market = FakeMarket(clock, seed=seed, coins=("SOL",), drift={"SOL": 0.0002 * (seed % 3)})
        clock.set(NINE)
        start = market.hour_open("SOL", NINE)
        an_idea = idea(entry_max=start, exit_price=start * D("0.96"), target=start * D("1.06"),
                       hold_days=5)
        for dropped in range(3, 140, 9):
            market.drop_hour("SOL", NINE + dropped * HOUR)
        final = None
        for step in range(0, 24 * 8):
            now = clock.set(NINE + step * HOUR + timedelta(minutes=2))
            at = NINE + step * HOUR
            hours = market.hours("SOL", NINE - 5 * HOUR, now)
            opened = market.hour_open("SOL", at)
            if opened is not None:
                hours.append(bar(at, opened))
            got = follow(an_idea, DECIDED, hours, side_cost(20e6), now)
            assert final is None or got == final
            if got.result is not None or got.status in ("NEVER_BOUGHT", "UNKNOWN"):
                final = got
        assert final is not None
        seen.add(final.status)
    assert {"EXIT_HIT", "TARGET_HIT", "TIME_UP"} <= seen
