"""The learning loop's base: rules, New York days, records written once, private settings."""

import ast
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

import catalyst_lab.loop as loop_package
from catalyst_lab import localdb
from catalyst_lab.authorization import RiskRepository
from catalyst_lab.loop.days import (
    due_hours,
    first_day,
    hour_floor,
    loop_day,
    reference_time,
    run_time,
)
from catalyst_lab.loop.rules import COINS, SPREADS
from catalyst_lab.loop.settings import LoopSettings
from catalyst_lab.loop.store import LoopStore, MemoryStore
from catalyst_lab.managed_store import ManagedStore

NOW = datetime(2026, 12, 24, 12, 5, tzinfo=UTC)
SECRET = "a-test-passphrase-that-is-long"
ENV = {"LOOP_DATABASE_URL": "host=/tmp/nowhere", "LOOP_OWNER_PASSPHRASE": SECRET,
       "LOOP_SEATS_JSON": json.dumps({"scanner": {
           "provider": "claude", "model": "test-model", "effort": "high",
           "prices": {"input": "4", "output": "20"}}})}


@pytest.fixture(params=["memory", "ledger"])
def any_store(request):
    if request.param == "memory":
        return MemoryStore()
    cluster = request.getfixturevalue("cluster")
    return LoopStore(ManagedStore(RiskRepository(
        localdb.connection_url(cluster, "catalyst_risk"))))


@pytest.fixture
def key():
    """The ledger is shared by the whole test session, so every test uses its own keys."""
    from uuid import uuid4

    return f"loop:test:{uuid4()}"


def failing():
    raise RuntimeError("the step broke")


# --- Days -------------------------------------------------------------------------------------


def test_the_day_starts_at_seven_in_new_york_in_winter_and_summer():
    assert loop_day(datetime(2026, 12, 24, 11, 59, tzinfo=UTC)) == date(2026, 12, 23)
    assert loop_day(datetime(2026, 12, 24, 12, 0, tzinfo=UTC)) == date(2026, 12, 24)
    assert loop_day(datetime(2027, 6, 1, 10, 59, tzinfo=UTC)) == date(2027, 5, 31)
    assert loop_day(datetime(2027, 6, 1, 11, 0, tzinfo=UTC)) == date(2027, 6, 1)


def test_the_first_day_is_the_new_york_date_of_the_start():
    """Before 07:00 the loop day of the date before is still running. It never becomes a day of
    the loop."""
    early, late = (datetime(2026, 12, 24, hour, minute, tzinfo=UTC)
                   for hour, minute in ((11, 59), (12, 0)))
    assert first_day(early) == first_day(late) == loop_day(late) == date(2026, 12, 24)
    assert first_day(datetime(2026, 12, 25, 4, 59, tzinfo=UTC)) == date(2026, 12, 24)
    assert first_day(datetime(2026, 12, 25, 5, 0, tzinfo=UTC)) == date(2026, 12, 25)
    with pytest.raises(ValueError):
        first_day(datetime(2026, 12, 24, 12, 0))


def test_eight_oclock_follows_the_clock_change():
    assert reference_time(date(2027, 3, 13)) == datetime(2027, 3, 13, 13, 0, tzinfo=UTC)
    assert reference_time(date(2027, 3, 14)) == datetime(2027, 3, 14, 12, 0, tzinfo=UTC)
    assert run_time(date(2027, 11, 7)) == datetime(2027, 11, 7, 12, 0, tzinfo=UTC)
    hours = due_hours(datetime(2027, 3, 14, 5, tzinfo=UTC),
                      datetime(2027, 3, 14, 9, 30, tzinfo=UTC))
    assert hours == [datetime(2027, 3, 14, h, tzinfo=UTC) for h in (6, 7, 8, 9)]


def test_no_hour_is_due_twice_or_early():
    at = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
    assert due_hours(at, at + timedelta(minutes=59)) == []
    assert due_hours(at + timedelta(minutes=30), at + timedelta(hours=1)) == [
        at + timedelta(hours=1)]
    assert hour_floor(at + timedelta(minutes=59)) == at


def test_a_time_without_a_zone_is_refused():
    with pytest.raises(ValueError):
        loop_day(datetime(2026, 12, 24, 12, 0))


# --- Records ----------------------------------------------------------------------------------


def test_a_step_is_recorded_once_and_the_first_write_wins(any_store, key):
    assert any_store.put("LOOP_NEWS", key, {"n": 1}, NOW)
    assert not any_store.put("LOOP_NEWS", key, {"n": 2}, NOW + timedelta(hours=1))
    record = any_store.get(key)
    assert (record["n"], record["_key"], record["_at"]) == (1, key, NOW)


def test_make_is_not_called_again_and_a_failed_make_records_nothing(any_store, key):
    with pytest.raises(RuntimeError):
        any_store.once("LOOP_NEWS", key, failing, NOW)
    assert any_store.get(key) is None
    body, created = any_store.once("LOOP_NEWS", key, lambda: {"n": 1}, NOW)
    again, second = any_store.once("LOOP_NEWS", key, failing, NOW)
    assert (body["n"], created, second, again["n"]) == (1, True, False, 1)


def test_a_failed_transaction_leaves_nothing(any_store, key):
    with pytest.raises(RuntimeError), any_store.transaction() as tx:
        tx.put("LOOP_FILL", key, {"n": 1}, NOW)
        assert tx.get(key)["n"] == 1  # Seen inside the transaction.
        failing()
    assert any_store.get(key) is None


def test_records_come_back_in_the_order_they_were_written(any_store, key):
    kind = "LOOP_TEST_" + key[-8:].upper()
    for n in range(3):
        any_store.put(kind, f"{key}:{n}", {"n": n}, NOW - timedelta(hours=n))
    assert [record["n"] for record in any_store.all(kind)] == [0, 1, 2]
    assert any_store.last(kind)["n"] == 2 and any_store.last("LOOP_NONE") is None


def test_decimals_dates_and_floats_survive(any_store, key):
    any_store.put("LOOP_TEST", key, {"price": D("0.00001234"), "day": date(2026, 12, 24),
                                     "chance": 0.1 + 0.2, "none": None}, NOW)
    record = any_store.get(key)
    assert (record["price"], record["day"]) == ("0.00001234", "2026-12-24")
    assert record["chance"] == 0.1 + 0.2 and record["none"] is None


def test_a_number_that_is_not_a_number_is_never_stored(any_store, key):
    with pytest.raises(ValueError):
        any_store.put("LOOP_TEST", key, {"chance": float("nan")}, NOW)
    assert any_store.get(key) is None


def test_other_kinds_and_keys_are_refused(any_store, key):
    for kind, name in (("STATE", key), ("LOOP_TEST", "somebody-elses-key")):
        with pytest.raises(ValueError):
            any_store.put(kind, name, {}, NOW)


def test_a_second_process_cannot_hold_the_loop(any_store):
    with any_store.alone() as first:
        with any_store.alone() as second:
            assert (first, second) == (True, False)
    with any_store.alone() as later:
        assert later is True


# --- Settings ---------------------------------------------------------------------------------


def test_the_passphrase_and_the_database_are_never_printed():
    shown = repr(LoopSettings.from_env(ENV))
    assert SECRET not in shown and "nowhere" not in shown


def test_a_missing_seat_is_not_an_error():
    seats = LoopSettings.from_env(ENV).seats
    assert "judge_lead" not in seats and seats["scanner"].prices["output"] == D("20")
    assert LoopSettings.from_env({"LOOP_DATABASE_URL": "x"}).seats == {}


def seat(provider, **prices):
    return {"provider": provider, "model": "m", "prices": {"input": "4", "output": "20", **prices}}


def seats_from(**seats):
    return LoopSettings.from_env({"LOOP_DATABASE_URL": "x",
                                  "LOOP_SEATS_JSON": json.dumps(seats)}).seats


def test_the_prices_of_the_cache_are_known_for_claude_and_guessed_high_for_others():
    """Anthropic asks 1.25 times the input price for keeping something 5 minutes, and at most a
    tenth of it for reading it again."""
    made = seats_from(scanner=seat("claude"), judge_lead=seat("other"),
                      judge_second=seat("claude", cache_read="0.2", cache_write="8"))
    kept = {name: (config.prices["cache_read"], config.prices["cache_write"])
            for name, config in made.items()}
    assert kept == {"scanner": (D("0.4"), D("5")), "judge_lead": (D("4"), D("8")),
                    "judge_second": (D("0.2"), D("8"))}


def test_the_lead_judge_cannot_come_from_the_scanners_own_company():
    """Design section 5. The second judge and the writer may."""
    others = {"scanner": seat("claude"), "judge_second": seat("claude"), "writer": seat("claude")}
    assert set(seats_from(**others)) == set(others)
    assert "judge_lead" in seats_from(**others, judge_lead=seat("other"))
    with pytest.raises(ValueError, match="judge_lead needs another company's AI"):
        seats_from(**others, judge_lead=seat("claude"))


@pytest.mark.parametrize("change", [
    {"LOOP_DATABASE_URL": ""}, {"LOOP_OWNER_PASSPHRASE": "too short"},
    {"LOOP_START_CASH": "-5"}, {"LOOP_START_CASH": "NaN"}, {"LOOP_SEATS_JSON": "{"},
    {"LOOP_SEATS_JSON": '{"boss": {}}'}, {"LOOP_SEATS_JSON": '{"scanner": {"provider": "x"}}'},
])
def test_wrong_settings_are_refused_without_repeating_a_secret(change):
    with pytest.raises(ValueError) as refused:
        LoopSettings.from_env({**ENV, **change})
    assert SECRET not in str(refused.value) and "too short" not in str(refused.value)


# --- Rules ------------------------------------------------------------------------------------


def test_the_list_has_33_coins_and_every_volume_has_a_spread():
    assert len(set(COINS)) == len(COINS) == 33
    assert SPREADS[-1][0] == 0 and list(SPREADS) == sorted(SPREADS, reverse=True)


BROKER_MODULES = {
    "alpaca", "broker_runtime", "broker_ledger", "crypto_execution", "execution",
    "managed_broker", "managed_execution", "managed_runtime", "paper_execution",
    "risk_dispatch", "stop_execution", "maker_entry",
}


def test_nothing_in_the_loop_can_reach_a_broker():
    files = sorted(Path(loop_package.__file__).parent.glob("*.py"))
    assert files
    for path in files:
        text = path.read_text()
        assert "alpaca.markets" not in text and "APCA_API" not in text, path.name
        for node in ast.walk(ast.parse(text)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or "", *(f"{node.module}.{a.name}" for a in node.names)]
                if isinstance(node, ast.ImportFrom) else [])
            for name in names:
                parts = name.split(".")
                assert not (parts[0] == "catalyst_lab" and BROKER_MODULES & set(parts)), path.name
