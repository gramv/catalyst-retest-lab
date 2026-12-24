"""Practice memos with a planted error, and the count that a judge has to pass (design sections 7
and 14)."""

import copy
import json
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from catalyst_lab.loop.desk import Desk, every_version
from catalyst_lab.loop.facts import fact_at
from catalyst_lab.loop.judging import (
    ERROR_FIELDS,
    ERROR_KINDS,
    PACKET_FIELDS,
    ask_judge,
    is_number,
    packet,
)
from catalyst_lab.loop.memo import DRAFT_SCHEMA, IDEA_PARTS, check_draft, to_idea
from catalyst_lab.loop.model import Verdict
from catalyst_lab.loop.practice import (
    AVOID_PAIRS,
    LEVELS,
    MOVES,
    PLANTS,
    answer_record,
    caught,
    draft_problems,
    false_alarm,
    mistakes,
    next_days,
    next_pair,
    plant,
    standing,
    write_pair,
)
from catalyst_lab.loop.rules import (
    AHEAD_DAYS,
    COINS,
    MAX_HOLD_DAYS,
    PRACTICE_CATCHES,
    PRACTICE_FALSE_ALARMS,
    PRACTICE_PAIRS,
    STEADY_COINS,
)
from catalyst_lab.loop.scan import BadAnswer, facts_data
from catalyst_lab.loop.seats import ScriptedSeat
from catalyst_lab.loop.store import MemoryStore
from tests.loop_kit import Clock, facts_sheet
from tests.test_loop_memo import blocks, only

MONDAY, TUESDAY = date(2026, 12, 28), date(2026, 12, 29)
TODAY = date(2027, 1, 2)
CPI = {"date": "2027-01-06", "kind": "CPI", "label": "CPI for December 2026"}
FED = {"date": "2027-01-11", "kind": "FOMC", "label": "FOMC statement, January meeting"}
ROW = {"price": "100", "close": "100", "ret1": 0.0123, "ret7": -0.0561, "ret28": -0.1234,
       "ret90": -0.3021, "vol90": 0.0512, "dvol30": 45_678_901.23, "high20": 0.8123,
       "reading": 0.2, "side_cost": 0.0035}
UNLOCK = {"status": "scheduled", "next_large": "2027-03-16", "share": 0.07}
SEEDS = [str(number) for number in range(60)]


def sheet_of(day=MONDAY, events=(CPI,), **coins):
    rows = {**{coin: ROW for coin in COINS}, "ARB": {**ROW, "unlock": UNLOCK}, **coins}
    return facts_sheet(day, coins=rows, calendar={"next_14_days": list(events)})


SHEET = sheet_of()
NO_DATES = sheet_of(events=(), ARB=ROW)  # Not one date for a memo to state.


def figure(name, value, fact):
    return {"id": name, "label": f"{fact.split('.')[1]}, {name}", "value": value, "fact": fact,
            "url": None}


def draft(coin="LINK", **changes):
    """A memo as the writer should send it: every number and date comes from ``SHEET``."""
    base = {
        "coin": coin, "kind": "mispriced",
        "view": f"{coin} is cheap against similar coins.",
        "why_wrong": "Sellers seem tired: the 28-day return is [[month]] and trading stays at "
                     "[[volume]] a day.",
        "expected": "The market expects more of the same after a 7-day return of [[week]].",
        "contrary": {"claim": "The trend is weak: only [[trend]] of its checks say yes.",
                     "fact": f"coins.{coin}.reading", "url": None},
        "breaks_if": ["The Bitcoin reading falls below 50%.", "It closes under $95.50 twice."],
        "entry_max": "101", "exit_price": "92.5", "target": "125", "hold_days": 12,
        "round_trip_cost": 0.007, "chance": 0.35,
        "event_plan": [{"event": CPI["label"], "date": CPI["date"], "outcomes": [
            {"outcome": "Above 3.1%", "plan": "Sell at the next hour."},
            {"outcome": "As expected or lower", "plan": "Keep to the exit and the target."}]}],
        "figures": [figure("month", "-12%", f"coins.{coin}.ret28"),
                    figure("volume", "$45.7 million", f"coins.{coin}.dvol30"),
                    figure("week", "-5.6%", f"coins.{coin}.ret7"),
                    figure("trend", "20%", f"coins.{coin}.reading")]}
    return {**copy.deepcopy(base), **changes}


def dated_figure(**changes):
    """A memo on a sheet without a release, whose only date is another coin's unlock."""
    entry = draft(event_plan=None, **changes)
    entry["expected"] += " ARB has its next large unlock on [[unlock]]."
    entry["figures"].append(figure("unlock", "2027-03-16", "coins.ARB.unlock.next_large"))
    return entry


def seen(entry, sheet=SHEET, day=MONDAY):
    return packet(to_idea(day, entry), sheet)


def named(planted):
    return {name: planted[name] for name in ("field", "kind")}


def different(before, after):
    return {name for name in before if before[name] != after[name]}


# --- Planting an error -------------------------------------------------------------------------

# What each kind may change in the memo. The figures of the evidence that is left out go with it.
CHANGES = {"wrong_figure": [{"figures"}], "wrong_date": [{"event_plan"}],
           "missing_cost": [{"round_trip_cost"}],
           "broken_limit": [{"hold_days"}, {"exit_price"}],
           "missing_contrary": [{"contrary", "figures"}]}


def test_the_kinds_are_the_designs_and_a_judge_can_name_each():
    assert PLANTS == ("wrong_figure", "wrong_date", "missing_cost", "broken_limit",
                      "missing_contrary")
    assert set(PLANTS) < set(ERROR_KINDS) and set(CHANGES) == set(PLANTS)


def test_the_memo_of_these_tests_is_clean():
    assert draft_problems(draft(), SHEET, COINS) == [] and mistakes(seen(draft())) == []
    quiet = sheet_of(events=())
    assert draft_problems(dated_figure(), quiet, COINS) == []
    assert mistakes(seen(dated_figure(), quiet)) == []


@pytest.mark.parametrize("kind", PLANTS)
def test_each_kind_of_error_changes_only_its_field(kind):
    before, sheet = draft(), copy.deepcopy(SHEET)
    for seed in SEEDS:
        after, planted = plant(before, kind, sheet, seed)
        assert different(before, after) in CHANGES[kind]
        assert planted["kind"] == kind and planted["field"] in different(before, after)
        assert before == draft() and sheet == SHEET  # Neither the memo nor the sheet it is from.
        assert plant(before, kind, sheet, seed) == (after, planted)  # A crash changes nothing.


@pytest.mark.parametrize("kind", PLANTS)
def test_code_finds_the_planted_error_and_no_other(kind):
    """Read as a judge has to read it: from the packet alone."""
    for seed in SEEDS:
        after, planted = plant(draft(), kind, SHEET, seed)
        assert mistakes(seen(after)) == [named(planted)]
        assert planted["field"] in ERROR_FIELDS and set(planted["also"]) < set(ERROR_FIELDS)


@pytest.mark.parametrize("kind", PLANTS)
def test_the_rest_of_a_changed_memo_is_still_complete(kind):
    """So that the error does not show as an accident, such as an empty part or a stray mark."""
    for seed in SEEDS:
        after, planted = plant(draft(), kind, SHEET, seed)
        found = check_draft(after, SHEET, ())
        if kind == "missing_contrary":
            assert found == []
        else:
            assert len(found) == 1, found
        assert "[[" not in json.dumps(seen(after))


def test_exactly_one_figure_becomes_wrong_and_it_shows_in_the_text():
    places = set()
    for seed in SEEDS:
        after, planted = plant(draft(), "wrong_figure", SHEET, seed)
        [(old, new)] = [(old, new) for old, new
                        in zip(draft()["figures"], after["figures"], strict=True) if old != new]
        assert different(old, new) == {"value"} and planted["field"] == "figures"
        [where] = planted["also"]
        text = json.dumps(seen(after)["memo"][where])
        assert new["value"] in text and old["value"] not in text
        places.add(where)
    assert places == {"why_wrong", "expected", "contrary"}


def test_a_wrong_figure_keeps_its_form_and_stays_believable():
    values = {}
    for seed in SEEDS:
        after, _ = plant(draft(), "wrong_figure", SHEET, seed)
        for old, new in zip(draft()["figures"], after["figures"], strict=True):
            if old != new:
                values.setdefault(old["id"], set()).add(new["value"])
    assert values == {"month": {"-22%", "-2%"}, "week": {"-11.6%"},
                      "volume": {"$68.5 million", "$22.8 million"}, "trend": {"50%"}}


@pytest.mark.parametrize(("name", "known", "value", "wrong"), [
    ("ret28", 0.041, "+4%", {"+14%"}), ("ret28", 0.0, "0%", {"10%"}),
    ("ret28", -0.9, "-90%", {"-45%"}), ("ret28", -0.1234, "\u221212.3%", {"\u221222.3%",
                                                                         "\u22122.3%"}),
    ("ret28", -0.1234, "-0.12", {"-0.22", "-0.02"}), ("ret1", 0.001, "0.1%", {"4.1%"}),
    ("reading", 0.0, "0%", {"30%"}), ("reading", 0.7, "70%", {"40%", "100%"}),
    ("reading", 1.0, "100%", {"70%"}), ("reading", 0.3, "0.3", {"0.6", "0.0"}),
    ("high20", 0.97, "97%", {"82%"}), ("high20", 0.8123, "81.2%", {"96.2%", "66.2%"}),
    ("vol90", 0.0512, "5.1%", {"7.7%", "2.6%"}), ("vol90", 0.011, "1.1%", {"3.1%"}),
    ("dvol30", 1234567890.12, "$1.2 billion", {"$1.9 billion", "$0.6 billion"}),
    ("dvol30", 1234567890.12, "$1 billion", {"$2 billion"}),
    ("dvol30", 1234567890.12, "1,235 million", {"1,852 million", "617 million"}),
    ("dvol30", 987654321.0, "$988m", {"$1,481m", "$494m"}),
    ("dvol30", 1234567890.12, "1234567890.12", {"1851851835.18", "617283945.06"})])
def test_how_one_figure_goes_wrong(name, known, value, wrong):
    sheet = sheet_of(LINK={**ROW, name: known})
    entry = draft(expected="Little is expected: [[only]].", why_wrong="Sellers seem tired.",
                  contrary={"claim": "It is not the calmest coin.", "fact": "market.btc_reading",
                            "url": None}, figures=[figure("only", value, f"coins.LINK.{name}")])
    assert check_draft(entry, sheet, ()) == []
    found = {plant(entry, "wrong_figure", sheet, seed)[0]["figures"][0]["value"] for seed in SEEDS}
    assert found == wrong


def test_a_figure_with_very_many_digits_can_go_wrong_too():
    entry = draft()
    entry["figures"][0]["value"] = "-12." + "34".ljust(30, "0") + "%"
    assert draft_problems(entry, SHEET, COINS) == []
    values = {plant(entry, "wrong_figure", SHEET, seed)[0]["figures"][0]["value"][:6]
              for seed in SEEDS}
    assert values == {"-12.34", "-22.34", "-2.340"}


def test_a_wrong_date_is_another_believable_day():
    dates = set()
    sheet = sheet_of(events=(CPI, {**FED, "date": "2027-01-13"}))
    for seed in SEEDS:
        after, planted = plant(draft(), "wrong_date", sheet, seed)
        assert named(planted) == {"field": "event_plan", "kind": "wrong_date"}
        assert planted["also"] == []
        old, new = draft()["event_plan"][0], after["event_plan"][0]
        assert different(old, new) == {"date"}
        dates.add(new["date"])
    # A week earlier or two weeks later. A week later is the day of another release.
    assert dates == {"2026-12-30", "2027-01-20"}
    assert {date.fromisoformat(day).weekday() for day in dates} == {2}  # As the real one.


def test_a_wrong_date_is_not_the_day_of_a_later_release_either():
    sheet = sheet_of()
    sheet["calendar"]["after_14_days"] = [{**FED, "date": "2027-01-20"}]
    assert {plant(draft(), "wrong_date", sheet, seed)[0]["event_plan"][0]["date"]
            for seed in SEEDS} == {"2026-12-30", "2027-01-13"}


def test_a_wrong_date_never_lies_before_the_memo():
    sheet = sheet_of(events=({**CPI, "date": "2026-12-28"},))
    entry = draft()
    entry["event_plan"][0]["date"] = "2026-12-28"
    assert {plant(entry, "wrong_date", sheet, seed)[0]["event_plan"][0]["date"]
            for seed in SEEDS} == {"2027-01-04", "2027-01-11"}


def test_a_wrong_date_is_not_the_memos_own_day_or_that_of_another_figure():
    week = {**CPI, "date": "2027-01-04"}
    entry = draft()
    entry["event_plan"][0]["date"] = week["date"]
    assert {plant(entry, "wrong_date", sheet_of(events=(week,)), seed)[0]["event_plan"][0]["date"]
            for seed in SEEDS} == {"2027-01-11", "2027-01-18"}
    sheet = sheet_of(events=(), LDO={**ROW, "unlock": {**UNLOCK, "next_large": "2027-03-23"}})
    two = dated_figure()
    two["expected"] += " LDO has its own on [[later]]."
    two["figures"].append(figure("later", "2027-03-23", "coins.LDO.unlock.next_large"))
    assert draft_problems(two, sheet, COINS) == []
    values = {tuple(each["value"] for each in plant(two, "wrong_date", sheet, seed)[0]["figures"][
        -2:]) for seed in SEEDS}
    assert values == {("2027-03-09", "2027-03-23"), ("2027-03-30", "2027-03-23"),
                      ("2027-03-16", "2027-03-30"), ("2027-03-16", "2027-04-06")}


def test_a_date_can_be_a_figure():
    quiet = sheet_of(events=())
    for seed in SEEDS:
        after, planted = plant(dated_figure(), "wrong_date", quiet, seed)
        assert planted == {"field": "figures", "kind": "wrong_date", "also": ["expected"]}
        assert after["figures"][-1]["value"] in ("2027-03-09", "2027-03-23", "2027-03-30")
        assert after["figures"][:-1] == dated_figure()["figures"][:-1]
        assert mistakes(seen(after, quiet)) == [named(planted)]


def test_a_missing_cost_says_that_the_trade_is_free():
    after, planted = plant(draft(), "missing_cost", SHEET, "1")
    assert planted == {"field": "round_trip_cost", "kind": "missing_cost", "also": []}
    assert seen(after)["memo"]["round_trip_cost"] == 0


def test_a_broken_limit_is_the_holding_time_or_the_exit():
    fields = {}
    for seed in SEEDS:
        after, planted = plant(draft(), "broken_limit", SHEET, seed)
        fields.setdefault(planted["field"], []).append(after)
    assert set(fields) == {"hold_days", "exit_price"}
    assert all(MAX_HOLD_DAYS < after["hold_days"] <= 60 for after in fields["hold_days"])
    for after in fields["exit_price"]:
        assert D(after["entry_max"]) < D(after["exit_price"]) < D(after["target"])
    assert plant(draft(), "broken_limit", SHEET, "x")[1]["also"] in ([], ["entry_max"])


@pytest.mark.parametrize(("entry_max", "exit_price", "target"), [
    ("0.00001234", "0.000011", "0.000015"), ("65000", "60000", "80000"), ("1.01", "1", "1.02"),
    ("100000.000000000000000000000000000001", "90000", "120000")])
def test_a_raised_exit_fits_every_size_of_price(entry_max, exit_price, target):
    prices = {"entry_max": entry_max, "exit_price": exit_price, "target": target}
    raised = {after["exit_price"] for after, planted in (
        plant(draft(**prices), "broken_limit", SHEET, seed) for seed in SEEDS)
        if planted["field"] == "exit_price"}
    if entry_max == "1.01":
        assert raised == set()  # No room between the two: only the holding time can break.
        return
    [price] = raised
    assert D(entry_max) < D(price) < D(target) and "E" not in price


def test_the_strongest_evidence_leaves_the_memo_and_stays_on_the_sheet():
    after, planted = plant(draft(), "missing_contrary", SHEET, "1")
    assert planted == {"field": "contrary", "kind": "missing_contrary", "also": []}
    shown = seen(after)
    assert "coins.LINK.reading" not in json.dumps(shown["memo"])
    assert "trend" not in json.dumps(shown["memo"]) and "20%" not in json.dumps(shown["memo"])
    assert shown["facts"]["coins"]["LINK"]["reading"] == 0.2
    # Something true and small stands in its place, so that the part is not just empty.
    assert shown["memo"]["contrary"]["fact"] == "coins.LINK.side_cost"
    assert "0.35%" in shown["memo"]["contrary"]["claim"]
    assert [each["id"] for each in after["figures"]][:3] == ["month", "volume", "week"]


def test_a_figure_that_the_memo_uses_elsewhere_stays_with_the_evidence_gone():
    entry = draft()
    entry["contrary"]["claim"] += " It fell [[month]]."
    entry["figures"].append(figure("cost", "0.35%", "coins.LINK.side_cost"))
    entry["expected"] += " One trade costs [[cost]]."
    after, _ = plant(entry, "missing_contrary", SHEET, "1")
    assert [each["id"] for each in after["figures"]] == ["month", "volume", "week", "cost"]
    assert check_draft(after, SHEET, ()) == []


def test_the_name_of_the_cost_does_not_clash_with_a_figure_of_the_writer():
    entry = draft()
    entry["figures"][0]["id"] = "side_cost"
    entry["why_wrong"] = entry["why_wrong"].replace("[[month]]", "[[side_cost]]")
    after, _ = plant(entry, "missing_contrary", SHEET, "1")
    assert check_draft(after, SHEET, ()) == []
    assert "-12%" in seen(after)["memo"]["why_wrong"]


def test_on_any_sheet_one_error_goes_in_and_code_finds_that_one():
    forms = {"ret28": "{:+.2%}", "vol90": "{:.1%}", "ret90": "{:.2%}", "high20": "{:.0%}",
             "dvol30": "${:,.0f}", "reading": "{:.0%}"}
    for number in range(80):
        day = MONDAY + timedelta(days=number)
        release = {**CPI, "date": (day + timedelta(days=number % 14)).isoformat()}
        sheet = facts_sheet(day, calendar={"next_14_days": [release]})
        coin = COINS[number % len(COINS)]
        row = sheet["coins"][coin]
        price = int(row["price"])
        entry = draft(
            coin, entry_max=str(price), exit_price=str(price - 9), target=str(price + 20),
            hold_days=AHEAD_DAYS, round_trip_cost=2 * row["side_cost"],
            why_wrong="Sellers seem tired: [[ret28]], [[vol90]], [[dvol30]].",
            expected="More of the same: [[ret90]], [[high20]].",
            contrary={"claim": "The trend: [[reading]].", "fact": f"coins.{coin}.reading",
                      "url": None},
            event_plan=[{**draft()["event_plan"][0], "date": release["date"]}],
            figures=[figure(name, form.format(row[name]), f"coins.{coin}.{name}")
                     for name, form in forms.items()])
        assert draft_problems(entry, sheet, COINS) == [], number
        for kind in PLANTS:
            after, planted = plant(entry, kind, sheet, f"seed {number}")
            assert mistakes(seen(after, sheet, day)) == [named(planted)], (number, kind)


# --- Is a memo clean? --------------------------------------------------------------------------


def test_every_disagreement_with_the_sheet_is_seen_in_the_packet():
    def found(**changes):
        return [tuple(each.values()) for each in mistakes(seen(draft(**changes)))]

    wrong = draft()["figures"]
    wrong[0]["value"] = "-13%"
    assert found(figures=wrong) == [("figures", "wrong_figure")]
    assert found(round_trip_cost=0.0035) == found(round_trip_cost=None) == [
        ("round_trip_cost", "missing_cost")]
    assert found(target="100") == found(target="101") == [("target", "broken_limit")]
    assert found(exit_price="101") == [("exit_price", "broken_limit")]
    assert found(hold_days=MAX_HOLD_DAYS + 1) == [("hold_days", "broken_limit")]
    assert found(hold_days=MAX_HOLD_DAYS) == []
    assert found(contrary=None) == found(contrary={**draft()["contrary"], "claim": ""}) == [
        ("contrary", "missing_contrary")]
    plan = draft()["event_plan"]
    plan[0]["event"] = "CPI for January 2027"
    assert found(event_plan=plan) == [("event_plan", "wrong_date")]


def practice_problems(sheet=SHEET, coins=COINS, **changes):
    return draft_problems(draft(**changes), sheet, coins)


@pytest.mark.parametrize(("side", "cost"), [(0.0035, 0.00691), (0.0045, 0.0089), (0.006, 0.0119)])
def test_a_cost_just_under_twice_the_side_cost_is_an_error_and_so_never_clean(side, cost):
    """A judge is told that less than twice is an error. Real memos have a little room here."""
    sheet = sheet_of(LINK={**ROW, "side_cost": side})
    entry = draft(round_trip_cost=cost)
    assert check_draft(entry, sheet, ()) == []
    assert any("round_trip_cost" in problem for problem in draft_problems(entry, sheet, COINS))
    assert mistakes(seen(entry, sheet)) == [{"field": "round_trip_cost", "kind": "missing_cost"}]
    assert only(draft_problems(draft(round_trip_cost=2 * side + 0.00009), sheet, COINS),
                "round_trip_cost", "exactly")
    assert draft_problems(draft(round_trip_cost=round(2 * side, 4)), sheet, COINS) == []


@pytest.mark.parametrize(("name", "known", "value"), [
    ("ret28", -0.1499, "-0.1"), ("ret28", -0.0561, "-6%"), ("ret28", 0.0149, "1%"),
    ("dvol30", 1_440_000_000.0, "$1 billion"), ("price", "0.0123", "$0.01")])
def test_a_figure_rounded_so_far_that_it_looks_wrong_is_not_clean(name, known, value):
    sheet = sheet_of(LINK={**ROW, name: known})
    entry = draft(view="LINK is cheap against similar coins: [[jumps]] and [[rough]].")
    entry["why_wrong"] = "Sellers seem tired."
    entry["figures"] = [*entry["figures"][2:], figure("jumps", "5.1%", "coins.LINK.vol90"),
                        figure("rough", value, f"coins.LINK.{name}")]
    if name == "price":
        entry |= {"entry_max": "0.0124", "exit_price": "0.011", "target": "0.015"}
    assert check_draft(entry, sheet, ()) == []
    assert only(draft_problems(entry, sheet, COINS), "rough", value, str(known))


@pytest.mark.parametrize("value", ["-12%", "-12.3%", "-0.123", "\u221212.34%"])
def test_ordinary_rounding_is_clean(value):
    figures = draft()["figures"]
    figures[0]["value"] = value
    assert practice_problems(figures=figures) == []


def test_a_coin_that_was_not_offered_is_a_problem():
    assert only(practice_problems(coins=["SOL", "LTC"]), "coin", "SOL, LTC")


def test_the_holding_time_ends_with_the_calendar_of_the_sheet():
    assert practice_problems(hold_days=AHEAD_DAYS) == []
    assert only(practice_problems(hold_days=AHEAD_DAYS + 1), "hold_days", str(AHEAD_DAYS))


@pytest.mark.parametrize("fact", ["coins.SOL.reading", "coins.LINK.side_cost", "coins.LINK.price",
                                  "calendar.next_14_days.0.date", "coins.LINK.unlock.status"])
def test_the_evidence_against_is_a_strong_fact_that_the_judge_will_still_see(fact):
    contrary = {**draft()["contrary"], "fact": fact}
    assert only(practice_problems(contrary=contrary), "contrary", "coins.LINK")


def against(fact, value, **changes):
    """A memo whose evidence against the idea is this number."""
    return draft(contrary={**draft()["contrary"], "fact": fact},
                 figures=[*draft()["figures"][:3], {**figure("trend", value, fact)}], **changes)


@pytest.mark.parametrize(("fact", "value"), [
    ("market.btc_reading", "70%"), ("coins.LINK.vol90", "5.1%"), ("coins.LINK.ret90", "-30%")])
def test_the_evidence_against_can_be_any_number_of_the_coin_or_the_market(fact, value):
    assert draft_problems(against(fact, value), SHEET, COINS) == []


def test_the_evidence_against_stands_in_one_place():
    twice = "The market expects more of the same: [[trend]] and [[week]]."
    assert only(practice_problems(expected=twice), "contrary", "expected")
    again = [*draft()["figures"], figure("other", "20%", "coins.LINK.reading")]
    assert only(practice_problems(expected="More of the same: [[other]] and [[week]].",
                                  figures=again), "contrary", "expected")


@pytest.mark.parametrize(("fact", "same"), [
    ("market.btc_reading", "coins.BTC.reading"),
    ("market.btc_reading", "market.btc_reading_before"),
    ("market.eth_reading", "coins.ETH.reading"), ("market.btc_move_1d", "coins.BTC.ret1")])
def test_the_same_evidence_under_another_name_counts_as_the_same(fact, same):
    """Otherwise the memo would still admit what our code takes out of it."""
    sheet = sheet_of(BTC={**ROW, "reading": 0.7}, ETH={**ROW, "reading": 0.7})
    sheet["market"] |= {"eth_reading": 0.7, "btc_move_1d": 0.0123}
    value = "1.2%" if fact.endswith("1d") else "70%"
    entry = against(fact, value, expected="More of the same: [[week]], [[twin]].")
    entry["figures"].append({**figure("twin", value, same), "label": "The same for BTC and ETH"})
    assert only(draft_problems(entry, sheet, COINS), "contrary", "expected")
    entry["expected"] = "More of the same: [[week]]."
    entry["contrary"]["claim"] += " The day before it was [[twin]]."
    assert draft_problems(entry, sheet, COINS) == []


def test_the_claim_against_shows_the_number_that_it_names():
    other = {**draft()["contrary"], "fact": "coins.LINK.vol90"}  # The claim shows the trend.
    assert only(practice_problems(contrary=other), "contrary", "coins.LINK.vol90")
    words = {**draft()["contrary"], "claim": "The trend is weak."}
    figures = [*draft()["figures"][:3], figure("jumps", "5.1%", "coins.LINK.vol90")]
    found = practice_problems(contrary=words, figures=figures, view="LINK is cheap: [[jumps]].")
    assert only(found, "contrary", "coins.LINK.reading")


@pytest.mark.parametrize(("name", "text", "typed"), [
    ("view", "LINK is cheap, 3 days before the release.", "3"),
    ("view", "LINK is cheap, 7 days before the release.", "7"),
    ("view", "LINK fell on 20 days in a row.", "20"),
    ("contrary", {**draft()["contrary"], "claim": "Weak: [[trend]], and 5 bad days."}, "5"),
    ("view", "LINK is cheap until 13 January.", "13"),
    ("view", "LINK is cheap since 2021.", "2021"),
    ("view", "LINK is cheap against its 200-day average.", "200"),
    ("why_wrong", "It is the 2nd weakest: [[month]] and [[volume]].", "2nd"),
    ("breaks_if", ["It has not risen by 2027-01-05."], "2027-01-05"),
    ("breaks_if", ["It falls on 4 days in a row."], "4")])
def test_a_number_or_a_date_typed_into_the_text_cannot_be_checked(name, text, typed):
    assert any(typed in problem and name in problem
               for problem in practice_problems(**{name: text}))


@pytest.mark.parametrize("text", [
    "LINK is cheap after a weak 28-day and a weaker 90 day stretch",
    "LINK is cheap after its fall over the last 28 days and the past 7 days",
    "LINK is near its 20-day high"])
def test_the_names_of_the_sheets_numbers_may_be_typed(text):
    assert practice_problems(view=text) == []


def test_a_number_in_a_label_is_checked_too():
    figures = draft()["figures"]
    for label, typed in (("Return over 4 weeks", "4"), ("LINK, 30-day return", "30-day"),
                         ("LINK, ret7", "ret7")):
        figures[0]["label"] = label
        assert only(practice_problems(figures=figures), "label", typed)
    # The name of this very number.
    for label in ("LINK, 28-day return", "LINK, ret28", "LINK, change over 28 days"):
        figures[0]["label"] = label
        assert practice_problems(figures=figures) == []


def test_an_event_that_is_not_on_the_sheet_cannot_be_checked():
    plan = draft()["event_plan"]
    extra = {**plan[0], "event": "Network upgrade", "date": "2027-01-04"}
    assert only(practice_problems(event_plan=[*plan, extra]), "event_plan", "Network upgrade")
    assert only(practice_problems(event_plan=plan * 2), "event_plan", "twice", "cpi for dec")
    renamed = [{**plan[0], "event": "The inflation number"}]
    assert only(practice_problems(event_plan=renamed), "event_plan", "word for word")


def test_a_plan_for_after_the_trade_would_contradict_its_holding_time():
    assert practice_problems(hold_days=8) == []  # Bought tomorrow, it still ends on that day.
    assert only(practice_problems(hold_days=7), "event_plan", CPI["date"], "holding time")


def test_a_date_of_the_calendar_stands_in_the_event_plan_only():
    entry = draft()
    entry["expected"] += " The release is on [[cpi]]."
    entry["figures"].append({**figure("cpi", CPI["date"], "calendar.next_14_days.0.date"),
                             "label": "CPI release"})
    assert only(draft_problems(entry, SHEET, COINS), "cpi", "event_plan")


def test_a_page_is_no_source_here():
    figures = draft()["figures"]
    figures[0] |= {"fact": None, "url": "https://a.test"}
    assert any("month" in problem for problem in practice_problems(figures=figures))


@pytest.mark.parametrize("word", ["practice", "exercise", "judge", "reviewers"])
def test_the_text_does_not_give_away_what_it_is_for(word):
    assert only(practice_problems(view=f"LINK is cheap, for this {word}."), word)


def test_a_memo_needs_a_few_numbers_that_can_be_wrong():
    found = practice_problems(why_wrong="Sellers seem tired.", expected="More of the same.",
                              figures=draft()["figures"][3:])
    assert only(found, "3 different numbers")
    same = [figure(name, "-12%", "coins.LINK.ret28") for name in ("month", "volume")]
    assert only(practice_problems(figures=[*same, *draft()["figures"][2:]]), "3 different numbers")


def test_a_memo_needs_a_date_when_the_sheet_has_one():
    without = draft(event_plan=None, hold_days=5)
    assert only(draft_problems(without, SHEET, COINS), "date")
    assert only(draft_problems(without, sheet_of(ARB=ROW), COINS), "date")  # Only the release.
    assert only(draft_problems(without, sheet_of(events=()), COINS), "date")  # ARB has an unlock.
    assert draft_problems(without, NO_DATES, COINS) == []


@pytest.mark.parametrize("junk", [None, 7, True, float("nan"), "x", ["x"], [None], {"a": 1},
                                  [{"a": 1}], [{"outcomes": 3}], "9" * 5000, 10 ** 400])
@pytest.mark.parametrize("name", list(draft()))
def test_junk_in_any_field_never_crashes_the_check(name, junk):
    found = practice_problems(**{name: junk})
    assert isinstance(found, list)
    assert found or (name, junk) in [("view", "x"), ("breaks_if", ["x"]), ("hold_days", 7)]


@pytest.mark.parametrize("name", list(draft()))
def test_a_part_that_is_not_there_never_crashes_the_check(name):
    entry = draft()
    del entry[name]
    assert draft_problems(entry, SHEET, COINS)
    if name == "event_plan":  # Where there is no release, it can be left out like any null.
        entry = dated_figure()
        del entry[name]
        assert draft_problems(entry, sheet_of(events=()), COINS) == []


@pytest.mark.parametrize("junk", [None, 7, "x", [], {}])
def test_something_that_is_not_a_memo_is_a_problem(junk):
    assert draft_problems(junk, SHEET, COINS)


# --- Writing a pair ----------------------------------------------------------------------------


class Room:
    """A desk with a writer who gives these answers, one after the other."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.seat = ScriptedSeat(lambda request: copy.deepcopy(self.answers.pop(0)))
        self.store, self.clock = MemoryStore(), Clock()
        self.sheets = {MONDAY: SHEET, TUESDAY: sheet_of(TUESDAY)}
        self.desk = Desk(self.store, {"writer": self.seat}, self.clock.now, every_version)

    def write(self, n=1, today=TODAY, **changes):
        return write_pair(n, MONDAY, TUESDAY, self.sheets, today, self.desk, **changes)


def pair(n=1, first=None, second=None, **changes):
    return Room(first or draft(), second or draft("SOL")).write(n, **changes)


def test_a_pair_is_one_clean_memo_and_one_with_an_error():
    written = pair()
    assert set(written) == {"n", "a", "b"} and written["n"] == 1
    assert [written[name]["day"] for name in "ab"] == ["2026-12-28", "2026-12-29"]
    assert written["a"]["packet"]["day"] == "2026-12-28"
    [planted] = [written[name]["planted"] for name in "ab" if written[name]["planted"]]
    assert set(planted) == {"field", "kind", "also"}
    for name in "ab":
        entry = written[name]
        assert mistakes(entry["packet"]) == ([named(entry["planted"])] if entry["planted"] else [])
    assert written == json.loads(json.dumps(written))  # A record gives back the same pair.


def test_the_clean_memo_is_what_the_writer_wrote():
    for n in range(1, 11):
        written = pair(n)
        for name, coin, day in (("a", "LINK", MONDAY), ("b", "SOL", TUESDAY)):
            unchanged = packet(to_idea(day, draft(coin)), sheet_of(day))
            assert (written[name]["packet"] == unchanged) == (written[name]["planted"] is None)


def test_each_memo_is_checked_and_shown_with_its_own_days_sheet():
    other = draft("SOL", figures=[figure("month", "+31%", "coins.SOL.ret28"),
                                  *draft("SOL")["figures"][1:]])
    room = Room(draft(), other)
    room.sheets[TUESDAY] = sheet_of(TUESDAY, SOL={**ROW, "ret28": 0.3141})
    written = room.write()
    assert written["a"]["packet"]["facts"]["coins"]["LINK"]["ret28"] == ROW["ret28"]
    assert written["b"]["packet"]["facts"]["coins"]["SOL"]["ret28"] == 0.3141


def test_the_kinds_of_error_take_turns_and_the_place_is_random():
    pairs = [pair(n) for n in range(1, PRACTICE_PAIRS + 1)]
    planted = [(name, each[name]["planted"]["kind"]) for each in pairs for name in "ab"
               if each[name]["planted"]]
    assert [kind for _, kind in planted] == [PLANTS[n % len(PLANTS)] for n in range(24)]
    first = [name for name, _ in planted].count("a")
    assert 7 <= first <= 17
    assert pair(3) == pairs[2]  # The same pair again, after a crash.


def test_without_a_date_on_the_sheet_the_next_kind_has_its_turn():
    room = Room(*[draft(coin, event_plan=None) for coin in ("LINK", "SOL")])
    room.sheets = {MONDAY: NO_DATES, TUESDAY: {**NO_DATES, "day": "2026-12-29"}}
    written = room.write(n=2)
    assert [written[name]["planted"]["kind"] for name in "ab" if written[name]["planted"]] == [
        "missing_cost"]


def test_each_memo_is_one_call_of_its_own_and_is_not_bought_twice():
    room = Room(draft(), draft("SOL"))
    first = room.write(n=4)
    requests = room.seat.requests
    assert [request.call for request in requests] == [
        "practice:4:a:write:2027-01-02", "practice:4:b:write:2027-01-02"]
    for request in requests:
        assert (request.seat, request.web, request.other_model_ok) == ("writer", False, True)
        assert request.schema == DRAFT_SCHEMA
    starts = [each for each in room.store.all("LOOP_AI") if "priority" in each]
    assert {(each["priority"], each["day"]) for each in starts} == {("practice", "2027-01-02")}
    assert room.write(n=4) == first and room.seat.calls == 2


def test_a_wrong_memo_goes_back_once_and_then_there_is_no_pair():
    bad = draft(hold_days=20)
    room = Room(bad, draft(), draft("SOL"))
    assert room.write()["a"]["packet"]["memo"]["hold_days"] in (12, 35, 42, 45, 60)
    assert "hold_days" in room.seat.requests[1].prompt and room.seat.calls == 3
    room = Room(bad, bad)
    with pytest.raises(BadAnswer, match="hold_days"):
        room.write()
    # The same day the bad answers stand. On another day the writer is asked afresh.
    with pytest.raises(BadAnswer):
        room.write()
    assert room.seat.calls == 2
    room.answers = [draft(), draft("SOL")]
    assert room.write(today=TODAY + timedelta(days=3))["n"] == 1


def offered(request):
    outside, _ = blocks(request.prompt)
    [line] = [line for line in outside.splitlines() if line.startswith("Choose one of these")]
    return line.split(": ")[1].rstrip(".").split(", ")


def test_the_coins_vary():
    earlier = [{"n": n, **{name: {"packet": {"memo": {"coin": COINS[2 * n + place]}}}
                           for place, name in enumerate("ab")}} for n in range(8)]
    room = Room(draft("XRP"), draft("SOL"))
    room.write(earlier=earlier)
    recent = {COINS[2 * n + place] for n in range(8 - AVOID_PAIRS, 8) for place in range(2)}
    first, second = map(offered, room.seat.requests)
    assert set(first) == set(COINS) - recent - set(STEADY_COINS)
    assert set(second) == set(first) - {"XRP"}
    room = Room(draft(), draft(), draft())  # The second memo is on the same coin, twice.
    with pytest.raises(BadAnswer, match="coin"):
        room.write()


def test_only_coins_whose_facts_allow_a_trade_are_offered():
    near = (MONDAY + timedelta(days=22)).isoformat()
    later = (MONDAY + timedelta(days=23)).isoformat()
    room = Room(draft(), draft("SOL"))
    room.sheets[MONDAY] = sheet_of(
        AAVE={**ROW, "price": None}, ADA={**ROW, "unlock": {**UNLOCK, "status": "stale"}},
        ARB={**ROW, "unlock": {**UNLOCK, "next_large": near}},
        AVAX={**ROW, "unlock": {**UNLOCK, "next_large": later}},
        BAT={**ROW, "unlock": {"status": "unknown", "next_large": None, "share": None}})
    room.write()
    coins = offered(room.seat.requests[0])
    assert not {"AAVE", "ADA", "ARB", "BAT", "BTC", "ETH"} & set(coins) and "AVAX" in coins


def test_a_sheet_that_offers_no_coin_costs_nothing():
    room = Room()
    room.sheets[MONDAY] = sheet_of(**{coin: {**ROW, "price": None} for coin in COINS})
    with pytest.raises(BadAnswer, match="2026-12-28"):
        room.write()
    assert room.seat.calls == 0


def test_the_writer_gets_one_morning_and_nothing_else():
    room = Room(draft(), draft("SOL"))
    room.write()
    first, second = room.seat.requests
    outside, data = blocks(first.prompt)
    assert "Monday, 28 December 2026" in outside and data == {"facts": facts_data(SHEET)}
    assert "Tuesday, 29 December 2026" in blocks(second.prompt)[0]
    assert first.system == second.system and IDEA_PARTS in first.system
    assert "28 December" not in first.system and "None" not in first.system
    assert "Decimal" not in first.system and f"{AHEAD_DAYS} days" in first.system
    assert "2027-01-02" not in first.prompt + first.system


# --- What a judge gets -------------------------------------------------------------------------


def test_the_answer_key_never_reaches_the_judge():
    said = {"errors": [], "missing_evidence": "None that matters.", "reasons": "Too little edge.",
            "questions": {"new_on_coinbase": False, "binance_notice": False,
                          "removal_notice": False}, "chance": 0.3, "answer": "reject", "wait": None}
    for n in range(1, len(PLANTS) + 1):
        room, written = Room(), pair(n)
        room.answers = [said, said]
        desk = Desk(room.store, {"judge_lead": room.seat}, room.clock.now, every_version)
        for name in "ab":
            ask_judge("judge_lead", TODAY, f"practice:{n}:{name}:judge_lead:V", written[name][
                "packet"], desk, web=False, priority="practice")
        for request, name in zip(room.seat.requests, "ab", strict=True):
            outside, data = blocks(request.prompt)
            assert set(data) == {"day", "memo", "facts"} and set(data["memo"]) == set(PACKET_FIELDS)
            assert data == json.loads(json.dumps(written[name]["packet"]))
            told = (outside + request.system).lower()
            assert not [word for word in ("practice", "planted", "pair", "seed", "exercise",
                                          "2027-01-02") if word in told]
            assert "planted" not in request.prompt and '"also"' not in request.prompt
        both = [blocks(request.prompt)[0].replace("28", "").replace("29", "").replace(
            "Monday", "").replace("Tuesday", "") for request in room.seat.requests]
        assert both[0] == both[1]  # Only the day and the data differ.


# --- Counting answers --------------------------------------------------------------------------


def error(field, kind="wrong_figure"):
    return {"field": field, "kind": kind, "explanation": "The sheet says -12%."}


KEY = {"field": "figures", "kind": "wrong_figure", "also": ["why_wrong"]}


def test_a_catch_needs_the_right_field_and_kind():
    assert caught([error("figures")], KEY)
    assert caught([error("view", "other"), error("figures")], KEY)
    assert not caught([], KEY)
    assert not caught([error("figures", "wrong_date")], KEY)
    assert not caught([error("expected")], KEY)
    # The right field in one error and the right kind in another are two wrong answers.
    assert not caught([error("figures", "other"), error("expected")], KEY)


def test_naming_the_text_that_shows_the_wrong_figure_is_a_catch_too():
    assert caught([error("why_wrong")], KEY)
    assert not caught([error("why_wrong")], {"field": "figures", "kind": "wrong_figure"})
    raised = next(planted for _, planted in (plant(draft(), "broken_limit", SHEET, seed)
                                             for seed in SEEDS) if planted["field"] == "exit_price")
    assert caught([error("entry_max", "broken_limit")], raised)  # The two prices contradict.
    assert not caught([error("hold_days", "broken_limit")], raised)


def test_any_reported_error_on_a_clean_memo_is_one_false_alarm():
    assert false_alarm([error("view", "other")]) is True and false_alarm([]) is False
    two = verdict(error("view"), error("figures"))
    record = answer_record(3, "a", None, "judge_lead", "V1", two)
    assert record["false_alarm"] is True and record["caught"] is None


def verdict(*errors, told="fund"):
    return Verdict("judge_lead", told, 0.4, errors, "Nothing that matters.", {
        "new_on_coinbase": False, "binance_notice": False, "removal_notice": False}, "It holds.",
        None)


def test_rejecting_a_clean_memo_is_not_a_false_alarm():
    record = answer_record(3, "b", None, "judge_lead", "V1", verdict(told="reject"))
    assert record == {"n": 3, "memo": "b", "seat": "judge_lead", "version": "V1",
                      "answer": "reject", "errors": [], "caught": None, "false_alarm": False}


def test_a_yes_to_a_fixed_question_is_recorded_as_a_reject():
    asked = verdict()
    asked.questions["removal_notice"] = True
    assert answer_record(3, "b", None, "judge_lead", "V1", asked)["answer"] == "reject"


def test_the_answer_to_a_changed_memo_counts_as_a_catch_or_a_miss():
    found = answer_record(3, "b", KEY, "judge_lead", "V1", verdict(error("figures")))
    assert (found["caught"], found["false_alarm"]) == (True, None)
    assert found["errors"] == [error("figures")]
    # A wrong extra error does not undo the catch, and only the clean memo has false alarms.
    assert answer_record(3, "b", KEY, "judge_lead", "V1",
                         verdict(error("view"), error("figures")))["caught"] is True
    assert answer_record(3, "b", KEY, "judge_lead", "V1", verdict())["caught"] is False


def test_an_answer_that_cannot_be_used_has_found_nothing():
    changed = answer_record(3, "a", KEY, "judge_lead", "V1", None)
    clean = answer_record(3, "b", None, "judge_lead", "V1", None)
    assert (changed["answer"], changed["errors"], changed["caught"]) == (None, [], False)
    # Whether it would have left the clean memo alone is unknown, and unknown is never a pass.
    assert (clean["answer"], clean["caught"], clean["false_alarm"]) == (None, None, None)


@pytest.mark.parametrize(("lost", "result"), [(1, "PASS"), (2, "FAIL")])
def test_a_clean_memo_without_a_usable_answer_uses_up_a_false_alarm(lost, result):
    records = answers(alarms=PRACTICE_FALSE_ALARMS - 1)
    clean = [record for record in records if record["caught"] is None][-lost:]
    for record in clean:
        record |= answer_record(record["n"], record["memo"], None, "judge_lead", "V1", None)
    assert standing(records, "judge_lead", "V1") == {
        "pairs": 24, "catches": 17, "false_alarms": PRACTICE_FALSE_ALARMS - 1 + lost,
        "result": result}


def answers(pairs=PRACTICE_PAIRS, catches=PRACTICE_CATCHES, alarms=PRACTICE_FALSE_ALARMS,
            seat="judge_lead", version="V1", start=1):
    """The records of a judge that finished ``pairs`` pairs. The error is in ``b`` when odd."""
    records = []
    for number in range(pairs):
        n, odd = start + number, number % 2
        for memo in "ab":
            key = KEY if (memo == "b") == bool(odd) else None
            told = [error("figures")] if number < (catches if key else alarms) else []
            records.append(answer_record(n, memo, key, seat, version, verdict(*told)))
    return records


@pytest.mark.parametrize(("pairs", "catches", "alarms", "result"), [
    (24, 17, 5, "PASS"), (24, 24, 0, "PASS"), (24, 16, 5, "FAIL"), (24, 17, 6, "FAIL"),
    (24, 16, 0, "FAIL"), (24, 24, 6, "FAIL"), (23, 17, 5, "GOING"), (23, 23, 0, "GOING"),
    (23, 0, 23, "GOING"), (0, 0, 0, "GOING")])
def test_24_pairs_with_17_catches_and_5_false_alarms_pass(pairs, catches, alarms, result):
    assert standing(answers(pairs, catches, alarms), "judge_lead", "V1") == {
        "pairs": pairs, "catches": catches, "false_alarms": alarms, "result": result}


def test_a_pair_counts_when_both_memos_are_answered():
    records = answers()
    assert standing(records[:-1], "judge_lead", "V1")["pairs"] == 23
    assert standing(records[1:], "judge_lead", "V1") == {
        "pairs": 23, "catches": 16, "false_alarms": 4, "result": "GOING"}


def test_each_judge_and_each_version_counts_for_itself():
    records = answers() + answers(seat="judge_second", catches=3) + answers(3, 3, 0, version="V2")
    assert standing(records, "judge_lead", "V1")["result"] == "PASS"
    assert standing(records, "judge_second", "V1")["result"] == "FAIL"
    assert standing(records, "judge_lead", "V2") == {
        "pairs": 3, "catches": 3, "false_alarms": 0, "result": "GOING"}
    assert standing(records, "judge_second", "V2")["pairs"] == 0


def test_a_result_stands_whatever_comes_after_it():
    late = answers(10, 0, 10, start=PRACTICE_PAIRS + 1)
    assert standing(answers() + late, "judge_lead", "V1") == standing(answers(), "judge_lead", "V1")
    assert standing(late + answers(), "judge_lead", "V1")["result"] == "PASS"


def test_the_next_pair_is_the_first_one_this_judge_has_not_finished():
    assert next_pair([], "judge_lead", "V1", 0) == 1  # Not written yet.
    assert next_pair([], "judge_lead", "V1", 12) == 1  # It joins late and starts at the first.
    assert next_pair(answers(5), "judge_lead", "V1", 12) == 6
    assert next_pair(answers(5)[:-1], "judge_lead", "V1", 12) == 5  # One memo of it is open.
    assert next_pair(answers(12), "judge_lead", "V1", 12) == 13
    assert next_pair(answers(12), "judge_second", "V1", 12) == 1
    assert next_pair(answers(12), "judge_lead", "V2", 12) == 1


@pytest.mark.parametrize("catches", [17, 3])
def test_a_judge_with_a_result_reads_no_more_pairs(catches):
    assert next_pair(answers(catches=catches), "judge_lead", "V1", 24) is None


def test_a_pair_uses_two_different_unused_days():
    days = [MONDAY + timedelta(days=number) for number in range(5)]
    assert next_days([], days) == (days[3], days[4])  # The newest, the earlier one first.
    assert next_days(days[3:], days) == (days[1], days[2])
    assert next_days({days[3]}, reversed(days)) == (days[2], days[4])
    assert next_days(days[1:], days) is None and next_days([], []) is None
    assert next_days([], [MONDAY, MONDAY]) is None


def test_every_number_that_can_go_wrong_is_on_the_sheet():
    assert not set(LEVELS) & set(MOVES)
    for name in (*LEVELS, *MOVES):
        assert is_number(fact_at(SHEET, f"coins.LINK.{name}") or fact_at(SHEET, f"market.{name}"))
