"""Prices, unlock schedules, the economic calendar and the frozen morning sheet. No network: the
readers get made-up answers."""

import inspect
import json
import math
import statistics
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import httpx
import pytest

from catalyst_lab.history_bars import CoinbaseCandleReader, HistoryBarError
from catalyst_lab.loop import market as market_module
from catalyst_lab.loop.facts import build_facts
from catalyst_lab.loop.market import CoinbaseMarket, Market, MarketDown
from catalyst_lab.loop.model import DayBar, HourBar
from catalyst_lab.loop.rules import COINS
from catalyst_lab.loop.store import MemoryStore
from catalyst_lab.loop.unlocks import (
    HOST,
    SLUGS,
    ScheduleError,
    Unlock,
    UnlockBook,
    fetch_schedules,
    load_handcheck,
    parse_schedule,
    schedule_client,
)
from catalyst_lab.regime_gate import MacroCalendar
from tests.loop_kit import START, Clock, FakeMarket, facts_sheet

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
NOW = datetime(2026, 12, 28, 12, 5, tzinfo=UTC)
TODAY = date(2026, 12, 28)


# --- Prices -----------------------------------------------------------------------------------


class Reader:
    """Coinbase's reader with made-up candles: the open is the hour or day of the month."""

    def __init__(self, clock, gone=(), fail=()):
        self.clock, self.gone, self.fail, self.asked = clock, set(gone), list(fail), []

    def bars(self, symbol, start, end, timeframe, *, pause=None):
        pause()
        self.asked.append((symbol, start, end, timeframe))
        if self.fail:
            raise self.fail.pop(0)
        step, rows, at = {"1Hour": HOUR, "1Day": DAY}[timeframe], [], start
        while at < end:
            if at not in self.gone and at <= self.clock.now():
                level = 100 + (at.hour if step == HOUR else at.day)
                rows.append({"t": at.isoformat(), "o": str(level), "h": str(level + 2),
                             "l": str(level - 2), "c": str(level + 1), "v": "10"})
            at += step
        return rows


@pytest.fixture
def slept():
    return []


@pytest.fixture
def coinbase(slept):
    def make(**how):
        clock = Clock(NOW)
        reader = Reader(clock, **how)
        return CoinbaseMarket(reader, clock.now, sleep=slept.append), reader, clock

    return make


def test_the_fake_market_and_the_real_one_have_the_same_methods():
    for name in ("daily", "hour_open", "hours"):
        wanted = list(inspect.signature(getattr(Market, name)).parameters)
        assert list(inspect.signature(getattr(FakeMarket, name)).parameters) == wanted
        assert list(inspect.signature(getattr(CoinbaseMarket, name)).parameters) == wanted


def test_daily_gives_finished_days_in_order_and_leaves_gaps_out(coinbase):
    market, _, _ = coinbase(gone=[datetime(2026, 12, 25, tzinfo=UTC)])
    bars = market.daily("SOL", TODAY, 5)  # The 28th is still running.
    assert [bar.day.day for bar in bars] == [24, 26, 27]
    assert bars[-1] == DayBar(date(2026, 12, 27), D(129), D(125), D(128), D(10))


def test_hours_gives_finished_hours_only(coinbase):
    market, _, _ = coinbase()
    bars = market.hours("SOL", NOW.replace(hour=9, minute=0), NOW + DAY)
    assert [bar.start.hour for bar in bars] == [9, 10, 11]
    assert bars[0] == HourBar(NOW.replace(hour=9, minute=0), D(109), D(111), D(107), D(110))
    # Asking from the middle of an hour starts with the next one.
    assert market.hours("SOL", NOW.replace(hour=9, minute=1), NOW)[0].start.hour == 10


def test_the_price_at_an_hour_is_the_open_of_the_candle_that_starts_then(coinbase):
    market, reader, _ = coinbase()
    assert market.hour_open("SOL", NOW.replace(minute=0)) == D(112)  # Still running.
    assert market.hour_open("SOL", NOW.replace(hour=8, minute=0)) == D(108)
    # A time inside an hour means that hour.
    assert market.hour_open("SOL", NOW.replace(hour=8, minute=5)) == D(108)
    asked = len(reader.asked)
    assert market.hour_open("SOL", NOW.replace(hour=13, minute=0)) is None  # Not started.
    assert len(reader.asked) == asked


def test_an_hour_without_a_candle_has_no_price_and_is_no_error(coinbase):
    market, _, _ = coinbase(gone=[NOW.replace(minute=0), NOW.replace(hour=8, minute=0)])
    assert market.hour_open("YFI", NOW.replace(minute=0)) is None
    assert market.hour_open("YFI", NOW.replace(hour=8, minute=0)) is None


def test_finished_candles_are_read_once_and_running_ones_every_time(coinbase):
    market, reader, _ = coinbase()
    first = market.daily("SOL", TODAY - DAY, 300)
    assert market.daily("SOL", TODAY - DAY, 300) == first
    assert market.daily("SOL", TODAY - DAY, 20) == first[-20:]
    assert len(reader.asked) == 1
    market.daily("SOL", TODAY - DAY, 310)  # Only the ten days not seen yet.
    assert reader.asked[-1][2] - reader.asked[-1][1] == 10 * DAY
    asked = len(reader.asked)
    for _ in range(2):
        market.hour_open("SOL", NOW.replace(minute=0))
    assert len(reader.asked) == asked + 2


def test_two_coins_are_never_mixed_up_in_memory(coinbase):
    market, reader, _ = coinbase()
    same_for_all, closes = reader.bars, {"SOL/USD": "128", "ADA/USD": "126"}
    reader.bars = lambda symbol, *a, **k: [
        {**row, "c": closes[symbol]} for row in same_for_all(symbol, *a, **k)]
    for _ in range(2):  # The second time from memory.
        assert market.daily("SOL", TODAY - DAY, 1)[0].close == D(128)
        assert market.daily("ADA", TODAY - DAY, 1)[0].close == D(126)
    assert len(reader.asked) == 2


def test_a_candle_that_has_just_ended_is_used_but_not_kept(coinbase):
    market, reader, clock = coinbase()
    clock.set(NOW.replace(minute=1))
    for _ in range(2):  # Coinbase may still correct the 11:00 candle at 12:01.
        assert len(market.hours("SOL", NOW.replace(hour=11, minute=0), NOW)) == 1
    assert len(reader.asked) == 2
    clock.set(NOW.replace(minute=20))
    for _ in range(2):
        assert len(market.hours("SOL", NOW.replace(hour=11, minute=0), NOW)) == 1
    assert len(reader.asked) == 3


def test_a_missing_candle_is_looked_for_again(coinbase):
    late = datetime(2026, 12, 27, tzinfo=UTC)
    market, reader, _ = coinbase(gone=[late])
    assert len(market.daily("SOL", TODAY - DAY, 3)) == 2
    reader.gone.clear()
    assert len(market.daily("SOL", TODAY - DAY, 3)) == 3
    assert reader.asked[-1][1:3] == (late, late + DAY)


def test_what_is_kept_in_memory_is_bounded(coinbase, monkeypatch):
    monkeypatch.setattr(market_module, "MAX_KEPT", 25)
    market, _, _ = coinbase()
    for coin in ("SOL", "ADA", "YFI"):
        assert len(market.daily(coin, TODAY - DAY, 20)) == 20
        assert len(market._kept) <= 25


def test_passing_errors_are_tried_again_politely(coinbase, slept):
    fail = [HistoryBarError(code) for code in
            ("COINBASE_HTTP_429", "COINBASE_HTTP_503", "COINBASE_CONNECTION_ERROR")]
    market, reader, _ = coinbase(fail=fail)
    assert market.hour_open("SOL", NOW.replace(minute=0)) == D(112)
    assert len(reader.asked) == 4
    waits = [pause for pause in slept if pause >= 1]
    assert waits == sorted(waits) and len(waits) == 3
    assert len(slept) == 7  # And a short pause before each of the four requests.


def test_coinbase_that_cannot_be_read_is_down_not_empty(coinbase):
    market, reader, _ = coinbase(fail=[HistoryBarError("COINBASE_HTTP_503")] * 9)
    with pytest.raises(MarketDown) as down:
        market.daily("SOL", TODAY - DAY, 5)
    assert down.value.code == "COINBASE_HTTP_503" and len(reader.asked) == 4
    market, reader, _ = coinbase(fail=[HistoryBarError("COINBASE_INVALID_JSON")])
    with pytest.raises(MarketDown):
        market.daily("SOL", TODAY - DAY, 5)
    assert len(reader.asked) == 1  # Trying again would not help.


@pytest.mark.parametrize("price", ["0", "-1", "NaN", "None"])
def test_an_impossible_price_is_never_used(coinbase, price):
    market, reader, _ = coinbase()
    good = reader.bars
    reader.bars = lambda *a, **k: [{**row, "o": price} for row in good(*a, **k)]
    with pytest.raises(MarketDown):
        market.hour_open("SOL", NOW.replace(minute=0))


def test_the_real_reader_reads_whole_days_in_pages():
    pages = []

    def answer(request):
        params = request.url.params
        assert params["granularity"] == "86400" and request.url.path == "/products/SOL-USD/candles"
        first, last = (datetime.fromisoformat(params[name]) for name in ("start", "end"))
        days = (last - first).days + 1
        pages.append(days)
        return httpx.Response(200, json=[
            [int((first + n * DAY).timestamp()), 1, 4, 2, 3.5, 9] for n in range(days)][::-1])

    market = CoinbaseMarket(CoinbaseCandleReader(transport=httpx.MockTransport(answer)),
                            lambda: NOW, sleep=lambda seconds: None)
    bars = market.daily("SOL", TODAY - DAY, 367)
    assert sorted(pages) == [67, 300]
    assert len(bars) == 367 and bars[0].day == TODAY - 367 * DAY
    assert bars[-1] == DayBar(TODAY - DAY, D(4), D(1), D("3.5"), D(9))


def test_a_coin_that_coinbase_does_not_list_has_no_candles_and_the_sheet_goes_on():
    """Coinbase answers 404 for it. Taken for an outage, that would stop every morning for ever."""
    asked = []

    def answer(request):
        coin, params = request.url.path.split("/")[2].removesuffix("-USD"), request.url.params
        asked.append(coin)
        if coin == "YFI":
            return httpx.Response(404, json={"message": "NotFound"})
        step = int(params["granularity"])
        first, last = (int(datetime.fromisoformat(params[name]).timestamp())
                       for name in ("start", "end"))
        return httpx.Response(200, json=[[at, 1, 4, 2, 3, 9]
                                         for at in range(first, last + 1, step)])

    market = CoinbaseMarket(CoinbaseCandleReader(transport=httpx.MockTransport(answer)),
                            lambda: NOW, sleep=lambda seconds: None)
    assert market.daily("YFI", TODAY - DAY, 7) == []
    assert market.hours("YFI", NOW - DAY, NOW) == []
    assert market.hour_open("YFI", NOW) is None and market.hour_open("YFI", NOW - DAY) is None
    assert asked == ["YFI"] * 4  # It is an answer, so there is no other try.
    made = sheet(market)
    gone = made["coins"].pop("YFI")
    assert gone["price"] is gone["close"] is gone["reading"] is None and gone["days_listed"] == 0
    assert "price:YFI" in made["missing"]
    assert all(coin["price"] == "2" and coin["close"] == "3" for coin in made["coins"].values())


# --- Unlock schedules -------------------------------------------------------------------------

FIRST = date(2024, 1, 18)
WHO = {"Sale": "publicSale", "Growth": "noncirculating", "Team": "insiders",
       "Investors": "privateSale"}


def stamp(day):
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


def schedule(*unlocks, days=400, start=100):
    """A made-up document in DefiLlama's format: ``start`` coins of the sale on day 0, then
    ``(day number, label, coins)`` all at once. ``days`` days of daily totals are written out."""
    totals = {label: [0.0] * days for label in WHO}
    totals["Sale"] = [float(start)] * days
    events = [{"timestamp": stamp(FIRST), "noOfTokens": [start], "category": "publicSale",
               "unlockType": "cliff", "kind": "scheduled"}]
    for number, label, coins in unlocks:
        events.append({"timestamp": stamp(FIRST + number * DAY) + 63948, "noOfTokens": [coins],
                       "category": WHO[label], "unlockType": "cliff", "kind": "scheduled"})
        for later in range(number + 1, days):  # The daily totals follow a day later.
            totals[label][later] += coins
    return {
        "metadata": {"events": events},
        "categories": {category: [label] for label, category in WHO.items()},
        "documentedData": {"data": [
            {"label": label, "data": [{"timestamp": stamp(FIRST + n * DAY), "unlocked": amount}
                                      for n, amount in enumerate(amounts)]}
            for label, amounts in totals.items()]},
    }


def test_a_large_unlock_counts_insiders_and_private_investors_only():
    document = schedule((200, "Team", 4), (200, "Investors", 2), (200, "Growth", 50),
                        (300, "Growth", 90))
    assert parse_schedule(document) == [
        Unlock(day=FIRST + 200 * DAY, share=pytest.approx(0.06))]


def test_unlocks_in_the_first_30_days_and_under_5_percent_are_ignored():
    assert parse_schedule(schedule((30, "Team", 50))) == []
    assert [u.day for u in parse_schedule(schedule((31, "Team", 50)))] == [FIRST + 31 * DAY]
    assert parse_schedule(schedule((200, "Team", 4.99))) == []
    assert len(parse_schedule(schedule((200, "Team", 5)))) == 1  # Exactly 5% counts.


def test_the_share_is_of_what_was_unlocked_the_day_before():
    # 100 at first, 100 more on day 100, so 20 on day 200 is a tenth; then 220 are out.
    found = parse_schedule(schedule((100, "Growth", 100), (200, "Team", 20), (300, "Team", 22)))
    assert [round(unlock.share, 6) for unlock in found] == [0.1, 0.1]


def test_the_day_before_is_the_day_before_even_when_the_totals_rise_at_once():
    # Solana's and Chainlink's totals rise on the day of the event, most others a day later.
    document = schedule((200, "Team", 20))
    for series in document["documentedData"]["data"]:
        amounts = [point["unlocked"] for point in series["data"]]
        for point, amount in zip(series["data"], [*amounts[1:], amounts[-1]], strict=True):
            point["unlocked"] = amount
    assert [round(unlock.share, 6) for unlock in parse_schedule(document)] == [0.2]


def test_a_day_without_a_total_keeps_the_last_one():
    document = schedule((200, "Team", 20))
    del document["documentedData"]["data"][0]["data"][199]  # The sale's 100 coins.
    assert [round(unlock.share, 6) for unlock in parse_schedule(document)] == [0.2]


def test_the_30_days_count_from_the_first_coins_not_from_the_first_line():
    # Nothing is out until day 51.
    assert parse_schedule(schedule((50, "Growth", 100), (81, "Team", 50), start=0)) == []
    late = parse_schedule(schedule((50, "Growth", 100), (82, "Team", 50), start=0))
    assert [unlock.day for unlock in late] == [FIRST + 82 * DAY]


def test_a_yearly_unlock_like_ondos_is_found_after_the_daily_totals_end():
    document = schedule((365, "Team", 30), (365, "Investors", 10), days=500)
    document["metadata"]["events"] += [
        {"timestamp": 1800206748, "noOfTokens": [coins], "category": category,
         "unlockType": "cliff", "kind": "scheduled"}
        for coins, category in ((21.0, "insiders"), (7, "privateSale"), (30, "noncirculating"))]
    assert parse_schedule(document)[-1] == Unlock(date(2027, 1, 17), pytest.approx(0.2))


def test_steady_vesting_is_not_a_large_unlock():
    document = schedule()
    document["metadata"]["events"].append({
        "timestamp": stamp(FIRST + 60 * DAY), "noOfTokens": [0, 7], "category": "insiders",
        "unlockType": "linear", "kind": "scheduled"})
    for n, point in enumerate(document["documentedData"]["data"][2]["data"]):
        point["unlocked"] = max(0, n - 60) * 1.0  # One coin a day.
    assert parse_schedule(document) == []


def test_times_written_as_text_are_read():
    document = schedule((200, "Team", 6))
    for event in document["metadata"]["events"]:
        event["timestamp"] = str(event["timestamp"])
    assert len(parse_schedule(document)) == 1


def broken(change):
    document = schedule((200, "Team", 6))
    change(document)
    return document


@pytest.mark.parametrize("document", [
    None, [], {}, {"message": "not found"},
    broken(lambda d: d.pop("metadata")),
    broken(lambda d: d["metadata"].pop("events")),
    broken(lambda d: d["metadata"].update(events={})),
    broken(lambda d: d.pop("documentedData")),
    broken(lambda d: d["documentedData"].update(data=[])),
    broken(lambda d: d.pop("categories")),
    broken(lambda d: d["documentedData"]["data"][0].update(data=[])),
    broken(lambda d: d["documentedData"]["data"][0]["data"][5].update(unlocked=None)),
    broken(lambda d: d["documentedData"]["data"][0]["data"][5].update(unlocked=float("nan"))),
    broken(lambda d: d["documentedData"]["data"][0]["data"][5].pop("unlocked")),
    broken(lambda d: d["metadata"]["events"][1].update(unlockType="CLIFF")),
    broken(lambda d: d["metadata"]["events"][1].update(category="team")),
    broken(lambda d: d["metadata"]["events"][1].pop("category")),
    broken(lambda d: d["metadata"]["events"][1].update(noOfTokens=[])),
    broken(lambda d: d["metadata"]["events"][1].update(noOfTokens=[None])),
    broken(lambda d: d["metadata"]["events"][1].update(noOfTokens="6")),
    broken(lambda d: d["metadata"]["events"][1].update(timestamp="2026-01-17")),
    broken(lambda d: d["metadata"]["events"][1].update(timestamp=1800206748000)),
])
def test_a_document_that_is_not_understood_is_never_no_unlocks(document):
    with pytest.raises(ScheduleError):
        parse_schedule(document)


def test_an_unlock_in_the_totals_without_an_event_is_not_passed_over():
    # The events went missing, or were filed under nobody, but the insiders' total still jumps.
    for change in (lambda d: d["metadata"]["events"].pop(),
                   lambda d: d["metadata"]["events"][1].update(category="Uncategorized")):
        with pytest.raises(ScheduleError, match="UNLOCK_WITHOUT_EVENT"):
            parse_schedule(broken(change))


def test_a_small_event_does_not_hide_a_large_one_that_is_missing():
    # Investors' 2 coins are told; the team's 50 on the same day are filed under nobody.
    document = schedule((200, "Team", 50), (200, "Investors", 2))
    assert [round(unlock.share, 6) for unlock in parse_schedule(document)] == [0.52]
    document["metadata"]["events"][1].update(category="Uncategorized")
    with pytest.raises(ScheduleError, match="UNLOCK_WITHOUT_EVENT"):
        parse_schedule(document)


def test_steady_vesting_beside_an_event_is_not_a_missing_event():
    document = schedule((200, "Team", 24))
    for n, point in enumerate(document["documentedData"]["data"][3]["data"]):
        point["unlocked"] = max(0, n - 59) * 1.0  # Investors, one coin a day: 140 by day 199.
    assert [round(unlock.share, 6) for unlock in parse_schedule(document)] == [0.1]


@pytest.mark.parametrize("group", ["insiders", "privateSale"])
def test_a_group_whose_dates_are_not_known_is_never_no_unlocks(group):
    # Hyperliquid's file names "Core Contributors (TBD)" and gives no day for their coins.
    document = schedule()
    document["categories"][group].append("Team (TBD)")
    with pytest.raises(ScheduleError, match="INSIDERS_WITHOUT_DATES"):
        parse_schedule(document)
    document = schedule()
    document["categories"]["noncirculating"].append("Reserve (TBD)")  # Does not count anyway.
    document["categories"]["staking"] = []
    assert parse_schedule(document) == []


def test_what_the_events_leave_out_in_the_first_30_days_does_not_matter():
    document = schedule((10, "Team", 50), (200, "Team", 15))
    document["metadata"]["events"].pop(1)
    assert [round(unlock.share, 6) for unlock in parse_schedule(document)] == [0.1]


def test_totals_that_start_after_the_events_are_refused():
    # A shortened history would move the first unlock, and hide what comes 30 days after it.
    document = schedule((200, "Team", 6))
    for series in document["documentedData"]["data"]:
        series["data"] = series["data"][190:]
    with pytest.raises(ScheduleError, match="EVENT_BEFORE_THE_TOTALS"):
        parse_schedule(document)


def test_every_one_of_the_33_coins_has_a_slug_or_a_hand_check_entry():
    assert set(SLUGS) | set(load_handcheck()) == set(COINS)
    assert not set(SLUGS) & set(load_handcheck())


def test_the_hand_check_says_why_and_where():
    entries = load_handcheck()
    assert len(entries) == 9
    for coin, entry in entries.items():
        assert set(entry) == {"coin", "status", "reason", "sources", "checked"}
        assert entry["coin"] == coin and entry["status"] in ("none_known", "unknown")
        assert len(entry["reason"]) > 40 and entry["checked"] == "2026-12-24"
        assert entry["sources"] and all(url.startswith("https://") for url in entry["sources"])


def saved(at, **coins):
    """A stored week of schedules. A coin is given its unlocks, or None when it was unreadable."""
    return {"_at": at, "coins": {
        coin: {"slug": "x", "error": None if unlocks is not None else "HTTP_404",
               "unlocks": [{"day": day, "share": share} for day, share in unlocks or []]}
        for coin, unlocks in coins.items()}}


def test_a_coin_with_no_schedule_and_no_hand_check_is_unknown():
    book = UnlockBook.from_records([], {}, NOW)
    assert book.status("SOL") == book.status("WIF") == "unknown"
    assert book.next_large("SOL", TODAY) is None


def test_a_schedule_says_what_is_ahead():
    book = UnlockBook.from_records([saved(
        NOW - DAY, SOL=[], AVAX=[("2021-01-23", 0.9)],
        ONDO=[("2026-01-17", 0.29), ("2027-01-17", 0.19), ("2028-01-17", 0.14)])], {}, NOW)
    assert book.status("SOL") == book.status("AVAX") == "none_known"
    assert book.status("ONDO") == "scheduled"
    assert book.next_large("ONDO", TODAY) == Unlock(date(2027, 1, 17), 0.19)
    # The day of the unlock itself still counts as ahead.
    assert book.next_large("ONDO", date(2027, 1, 17)).day == date(2027, 1, 17)
    assert book.next_large("ONDO", date(2027, 1, 18)).day == date(2028, 1, 17)


def test_an_unlock_is_ahead_until_its_day_is_over():
    records = [saved(NOW, ONDO=[("2027-01-17", 0.19)])]
    for at, status in ((datetime(2027, 1, 17, 23, 59, tzinfo=UTC), "scheduled"),
                       (datetime(2027, 1, 18, tzinfo=UTC), "none_known")):
        book = UnlockBook.from_records([{**records[0], "_at": at - DAY}], {}, at)
        made = build_facts(at.date(), at, Closes([]), book, MacroCalendar.load())
        assert made["coins"]["ONDO"]["unlock"]["status"] == book.status("ONDO") == status
        assert (made["coins"]["ONDO"]["unlock"]["next_large"] == "2027-01-17") == (
            status == "scheduled")


def test_a_schedule_older_than_14_days_is_stale():
    ondo = [("2027-01-17", 0.19)]
    fresh = UnlockBook.from_records([saved(NOW - 14 * DAY, SOL=[], ONDO=ondo)], {}, NOW)
    assert (fresh.status("SOL"), fresh.status("ONDO")) == ("none_known", "scheduled")
    old = UnlockBook.from_records(
        [saved(NOW - 14 * DAY - timedelta(seconds=1), SOL=[], ONDO=ondo)], {}, NOW)
    assert old.status("SOL") == old.status("ONDO") == "stale"
    assert old.next_large("ONDO", TODAY).day == date(2027, 1, 17)  # Known, so an open trade
    # can still be sold in time.


def test_an_unreadable_week_falls_back_to_the_last_good_one_and_then_goes_stale():
    good, bad = saved(NOW - 13 * DAY, SOL=[]), saved(NOW - 6 * DAY, SOL=None)
    assert UnlockBook.from_records([bad, good], {}, NOW).status("SOL") == "none_known"
    assert UnlockBook.from_records([bad, good], {}, NOW + 2 * DAY).status("SOL") == "stale"
    assert UnlockBook.from_records([bad], {}, NOW).status("SOL") == "unknown"


def test_the_newest_schedule_wins_whatever_the_order():
    old, new = saved(NOW - 8 * DAY, SOL=[]), saved(NOW - DAY, SOL=[("2027-02-01", 0.2)])
    for records in ([old, new], [new, old]):
        assert UnlockBook.from_records(records, {}, NOW).status("SOL") == "scheduled"


def test_a_hand_checked_coin_keeps_its_answer():
    checks = {"WIF": {"status": "none_known"}, "BONK": {"status": "unknown"}}
    book = UnlockBook.from_records([saved(NOW, SOL=[])], checks, NOW)
    assert (book.status("WIF"), book.status("BONK")) == ("none_known", "unknown")


def answering(answers):
    """A client whose answers come from ``answers(slug)``, plus the slugs it was asked for."""
    asked = []

    def answer(request):
        slug = request.url.path.removeprefix("/emissions/")
        asked.append(slug)
        return answers(slug)

    return schedule_client(httpx.MockTransport(answer)), asked


def test_schedules_are_fetched_and_stored_small():
    client, asked = answering(lambda slug: httpx.Response(200, json=(
        schedule((200, "Team", 6)) if slug == "ondo-finance" else schedule())))
    fetched = fetch_schedules(client, sleep=lambda seconds: None)
    assert sorted(asked) == sorted(SLUGS.values())
    store = MemoryStore()
    store.put("LOOP_UNLOCKS", "loop:unlocks:2026-W53", fetched, NOW)
    book = UnlockBook.from_records(store.all("LOOP_UNLOCKS"), load_handcheck(), NOW)
    assert book.next_large("ONDO", FIRST) == Unlock(FIRST + 200 * DAY, 0.06)
    assert book.status("SOL") == "none_known"
    assert len(json.dumps(fetched)) < 10_000


def test_one_unreadable_schedule_does_not_stop_the_rest():
    slept = []

    def answers(slug):
        if slug == "solana":
            return httpx.Response(404)
        if slug == "uniswap":
            return httpx.Response(503)
        return httpx.Response(200, text="<html>" if slug == "sushi" else json.dumps(schedule()))

    client, asked = answering(answers)
    coins = fetch_schedules(client, sleep=slept.append)["coins"]
    assert {coin: entry["error"] for coin, entry in coins.items() if entry["error"]} == {
        "SOL": "HTTP_404", "UNI": "HTTP_503", "SUSHI": "INVALID_JSON"}
    assert asked.count("solana") == 1 and asked.count("uniswap") == 3 and slept


def test_a_failed_download_leaves_every_coin_unknown_and_due_again():
    def refuse(request):
        raise httpx.ConnectError("no route")

    nothing = fetch_schedules(schedule_client(httpx.MockTransport(refuse)), sleep=lambda _: None)
    book = UnlockBook.from_records([{**nothing, "_at": START}], load_handcheck(), START)
    assert {book.status(coin) for coin in SLUGS} == {"unknown"}
    assert book.due() == list(SLUGS)


def test_a_dead_site_is_not_tried_again_for_every_coin():
    """Each of its tries can take a minute, and the morning waits for the schedules."""
    def answers(slug):
        if slug == SLUGS[coins[2]]:
            raise httpx.ConnectTimeout("silence")
        return httpx.Response(200, json=schedule())

    coins, slept = tuple(SLUGS), []
    client, asked = answering(answers)
    entries = fetch_schedules(client, sleep=slept.append)["coins"]
    assert asked == [SLUGS[coins[0]], SLUGS[coins[1]], *[SLUGS[coins[2]]] * 3]
    assert len(slept) == 3 + 2 and tuple(entries) == coins
    assert [entries[coin]["error"] for coin in coins] == [
        None, None, *["CONNECTION_ERROR"] * (len(coins) - 2)]
    assert entries[coins[-1]] == {"slug": SLUGS[coins[-1]], "error": "CONNECTION_ERROR",
                                  "unlocks": []}
    book = UnlockBook.from_records([{"coins": entries, "_at": START}], {}, START)
    assert book.due() == list(coins[2:])


def test_only_the_coins_that_are_due_are_downloaded_again():
    client, asked = answering(lambda slug: httpx.Response(
        500 if slug == "solana" else 200, text=json.dumps(schedule())))
    first = {**fetch_schedules(client, sleep=lambda _: None), "_at": START}
    later = START + 6 * DAY
    assert UnlockBook.from_records([first], {}, later).due() == ["SOL"]
    asked.clear()
    second = {**fetch_schedules(client, ["SOL"], sleep=lambda _: None), "_at": later}
    assert set(asked) == {"solana"} and set(second["coins"]) == {"SOL"}
    book = UnlockBook.from_records([first, second], {}, START + 7 * DAY)
    assert book.due() == list(SLUGS)


@pytest.mark.parametrize("method,url", [
    ("POST", f"https://{HOST}/emissions/solana"),
    ("GET", "https://example.com/emissions/solana"),
    ("GET", f"http://{HOST}/emissions/solana"),
    ("GET", f"https://{HOST}/other/solana"),
    ("GET", f"https://{HOST}/emissions/../secrets"),
])
def test_the_schedule_client_can_do_nothing_else(method, url):
    client, asked = answering(lambda slug: httpx.Response(200))
    with pytest.raises(ScheduleError, match="REQUEST_NOT_ALLOWED"):
        client.request(method, url)
    assert asked == []


# --- The economic calendar --------------------------------------------------------------------


def test_the_calendar_covers_2027():
    calendar = MacroCalendar.load()
    assert calendar.covers_through == date(2027, 12, 31)
    dates = {"CPI": [], "FOMC": []}
    for kind, at, _ in calendar.events:
        if at >= datetime(2027, 1, 1, tzinfo=UTC):
            dates[kind].append((at.month, at.day))
    assert dates["CPI"] == [(1, 13), (2, 11), (3, 10), (4, 13), (5, 12), (6, 10), (7, 14),
                            (8, 11), (9, 14), (10, 14), (11, 10), (12, 10)]
    # No decision comes out of the October 26-27 meeting: it is about strategy only.
    assert dates["FOMC"] == [(1, 27), (3, 17), (4, 28), (6, 9), (7, 28), (9, 15), (11, 17)]


# --- The morning sheet ------------------------------------------------------------------------


class Schedule:
    """An unlock book with one large unlock and one unknown coin."""

    def status(self, coin):
        return {"ONDO": "scheduled", "WIF": "unknown", "YFI": "stale"}.get(coin, "none_known")

    def next_large(self, coin, after):
        return Unlock(date(2027, 1, 17), 0.1885) if coin == "ONDO" else None


def sheet(market=None, day=TODAY, now=NOW, calendar=None):
    return build_facts(day, now, market or FakeMarket(Clock(now)), Schedule(),
                       calendar or MacroCalendar.load())


def some_coins(now=NOW, **how):
    """The fake market with a few coins only, because building a year of hours takes time."""
    return FakeMarket(Clock(now), coins=("BTC", "ETH", "SOL", "XRP"), **how)


def shape(value):
    if isinstance(value, dict):
        return {key: shape(inner) for key, inner in value.items()}
    return None


def test_the_sheet_has_the_agreed_shape_and_can_be_stored():
    made = sheet()
    assert shape(made) == shape(facts_sheet(TODAY))
    assert json.loads(json.dumps(made, allow_nan=False)) == made
    assert (made["day"], made["frozen_at"]) == ("2026-12-28", NOW.isoformat())
    assert list(made["coins"]) == list(COINS)


class Closes:
    """A market with exactly these daily closes, the last one yesterday's."""

    def __init__(self, closes, last_day=TODAY - DAY, volume=1000):
        self.bars = [DayBar(last_day - (len(closes) - 1 - n) * DAY, D(close) * 2, D(close) / 2,
                            D(close), D(volume)) for n, close in enumerate(closes)]

    def daily(self, coin, last_day, count):
        return [bar for bar in self.bars if last_day - count * DAY < bar.day <= last_day]

    def hour_open(self, coin, at):
        return D("0.00000012")


def test_the_numbers_match_a_hand_worked_case():
    closes = [100] * 337 + list(range(101, 131))  # Flat, then one more each day up to 130.
    coin = sheet(Closes(closes))["coins"]["SOL"]
    assert coin["price"] == "0.00000012" and coin["close"] == "130"
    assert coin["ret1"] == pytest.approx(130 / 129 - 1, abs=1e-6)
    assert coin["ret7"] == pytest.approx(130 / 123 - 1, abs=1e-6)
    assert coin["ret28"] == pytest.approx(130 / 102 - 1, abs=1e-6)
    assert coin["ret90"] == pytest.approx(0.3)
    returns = [0.0] * 60 + [math.log(n / (n - 1)) for n in range(101, 131)]
    assert coin["vol90"] == pytest.approx(statistics.stdev(returns), abs=1e-6)
    assert coin["dvol30"] == pytest.approx(115_500)  # The middle of 101,000 to 130,000.
    assert coin["high20"] == 1.0 and coin["reading"] == 1.0
    assert coin["days_listed"] == 367  # At least: the sheet looks back no further.
    lower = sheet(Closes([100] * 366 + [80]))["coins"]["SOL"]
    assert lower["high20"] == 0.8 and lower["reading"] == 0.0
    # Twenty days count, the last one included: the 200 is 21 and then 20 days back.
    assert sheet(Closes([200] + [100] * 20))["coins"]["SOL"]["high20"] == 1.0
    assert sheet(Closes([200] + [100] * 19))["coins"]["SOL"]["high20"] == 0.5


def test_the_sheet_uses_only_finished_days():
    market = some_coins()
    expected = market.daily("SOL", TODAY - DAY, 2)
    made = sheet(market)["coins"]["SOL"]
    assert made["close"] == str(expected[-1].close)
    assert made["ret1"] == pytest.approx(float(expected[-1].close / expected[0].close) - 1,
                                         abs=1e-6)
    market.shift("SOL", datetime(2026, 12, 28, tzinfo=UTC), 1.5)  # Only today moves.
    moved = sheet(market)["coins"]["SOL"]
    assert moved["close"] == made["close"] and moved["ret1"] == made["ret1"]
    assert D(moved["price"]) > D(made["price"]) * D("1.4")


def test_a_late_run_in_the_new_york_evening_uses_the_day_that_has_ended_by_then():
    late = datetime(2026, 12, 29, 1, 30, tzinfo=UTC)  # 20:30 on the 28th in New York.
    market = some_coins(late)
    made = sheet(market, now=late)
    assert made["day"] == "2026-12-28"
    assert made["coins"]["SOL"]["close"] == str(market.daily("SOL", TODAY, 1)[0].close)


def test_a_coin_that_has_not_traded_yet_this_hour_has_its_last_price():
    """At 07:05 a coin with few trades often has none since 07:00."""
    market = some_coins()
    hour = NOW.replace(minute=0)
    [before] = market.hours("SOL", hour - HOUR, hour)
    assert sheet(market)["coins"]["SOL"]["price"] == str(market.hour_open("SOL", hour))
    market.drop_hour("SOL", hour)
    made = sheet(market)
    assert made["coins"]["SOL"]["price"] == str(before.close)
    assert "price:SOL" not in made["missing"]


def test_a_coin_with_no_trade_since_an_hour_ago_has_no_price_and_the_rest_do():
    market = FakeMarket(Clock(NOW))
    for hour in (NOW.replace(minute=0), NOW.replace(minute=0) - HOUR):
        market.drop_hour("YFI", hour)
    made = sheet(market)
    assert made["coins"]["YFI"]["price"] is None and "price:YFI" in made["missing"]
    assert made["coins"]["YFI"]["close"] is not None
    assert all(made["coins"][coin]["price"] for coin in COINS if coin != "YFI")
    assert "price:SOL" not in made["missing"]


def test_a_missing_day_gives_unknown_never_a_guess():
    closes = Closes([100] * 367)
    closes.bars.pop()  # Yesterday has no candle.
    coin = sheet(closes)["coins"]["SOL"]
    assert [coin[name] for name in ("close", "ret1", "ret90", "high20", "reading")] == [None] * 5
    closes = Closes([100] * 367)
    del closes.bars[-8]  # Seven days ago has none.
    coin = sheet(closes)["coins"]["SOL"]
    assert coin["ret7"] is None and coin["ret1"] == 0.0
    assert coin["reading"] is None and coin["high20"] is None


def test_a_new_coin_has_only_the_numbers_it_can_have():
    made = sheet(Closes([100 + n % 2 for n in range(19)]))
    coin = made["coins"]["SOL"]
    assert coin["days_listed"] == 19
    assert coin["vol90"] is coin["dvol30"] is coin["high20"] is coin["reading"] is None
    assert coin["ret7"] is not None and coin["ret28"] is None
    assert coin["side_cost"] == 0.006
    assert {"vol90:SOL", "dvol30:SOL", "reading:SOL", "ret28:SOL"} <= set(made["missing"])
    older = sheet(Closes([100 + n % 2 for n in range(21)]))["coins"]["SOL"]
    assert None not in (older["vol90"], older["dvol30"], older["high20"])
    ten = sheet(Closes([100 + n % 2 for n in range(10)]))["coins"]["SOL"]
    assert (ten["days_listed"], ten["ret1"] is None, ten["ret7"] is None) == (10, False, False)
    assert ten["ret28"] is ten["vol90"] is ten["dvol30"] is ten["high20"] is None
    gap = Closes([100] * 30)
    del gap.bars[5]
    assert sheet(gap)["coins"]["SOL"]["days_listed"] == 30  # Counted from its first day.
    none = sheet(Closes([]))["coins"]["SOL"]
    assert none["days_listed"] == 0 and none["close"] is None


def test_btc_reading_before_is_yesterdays():
    market = some_coins(drift={"BTC": 0.0005})
    today = sheet(market)
    before = sheet(market, day=TODAY - DAY, now=NOW - DAY)
    assert today["market"]["btc_reading_before"] == before["market"]["btc_reading"]
    # A fall on the last day alone changes today's reading and not the one before.
    made = sheet(Closes([100 + n for n in range(366)] + [1]))["market"]
    assert (made["btc_reading"], made["btc_reading_before"]) == (0.0, 1.0)
    assert made["btc_move_1d"] == pytest.approx(1 / 465 - 1, abs=1e-6)
    short = sheet(Closes(range(100, 466)))
    assert short["market"]["btc_reading"] == 1.0
    assert short["market"]["btc_reading_before"] is None
    assert "reading_before:BTC" in short["missing"]


def test_bitcoin_and_ether_keep_their_own_readings():
    made = sheet(some_coins(drift={"BTC": -0.001, "ETH": 0.001}))
    assert (made["market"]["btc_reading"], made["market"]["eth_reading"]) == (0.0, 1.0)


def test_an_outage_half_way_stops_the_sheet_and_the_next_try_goes_on(coinbase):
    market, reader, _ = coinbase()
    works, coins_read = reader.bars, []

    def half_way(symbol, *args, **how):
        if symbol == "HYPE/USD":
            how["pause"]()
            raise HistoryBarError("COINBASE_HTTP_503")
        coins_read.append(symbol)
        return works(symbol, *args, **how)

    reader.bars = half_way
    with pytest.raises(MarketDown):
        sheet(market)
    assert 0 < len(set(coins_read)) < len(COINS)
    reader.bars, reader.asked = works, []
    made = sheet(market)
    assert all(made["coins"][coin]["close"] for coin in COINS)
    days = [symbol for symbol, _, _, timeframe in reader.asked if timeframe == "1Day"]
    assert not set(days) & set(coins_read)  # What was read before the outage is not read again.


def test_when_coinbase_is_down_the_sheet_is_not_built():
    market = some_coins()
    market.down = True
    with pytest.raises(MarketDown):
        sheet(market)


def test_costs_follow_volume():
    market = some_coins(volume={"BTC": 200_000_000, "ETH": 20_000_000, "SOL": 2_000_000,
                                "XRP": 500_000})
    coins = sheet(market)["coins"]
    assert [coins[coin]["side_cost"] for coin in ("BTC", "ETH", "SOL", "XRP")] == [
        0.0030, 0.0035, 0.0045, 0.0060]


def test_unlocks_are_on_the_sheet_and_unknown_ones_are_missing():
    made = sheet(Closes([100] * 367))
    assert made["coins"]["ONDO"]["unlock"] == {
        "status": "scheduled", "next_large": "2027-01-17", "share": 0.1885}
    assert made["coins"]["SOL"]["unlock"] == {
        "status": "none_known", "next_large": None, "share": None}
    assert [code for code in made["missing"] if code.startswith("unlock:")] == [
        "unlock:WIF", "unlock:YFI"]


def test_the_sheet_lists_releases():
    def calendar_on(day):
        noon = datetime(day.year, day.month, day.day, 17, 0, tzinfo=UTC)
        return sheet(Closes([]), day=day, now=noon)["calendar"]

    release = calendar_on(date(2027, 1, 13))
    assert (release["event_today"], release["event_yesterday"]) == (True, False)
    assert [(event["date"], event["kind"]) for event in release["next_14_days"]] == [
        ("2027-01-13", "CPI"), ("2027-01-27", "FOMC")]
    assert release["next_14_days"][0]["label"] == "CPI for December 2026"
    sooner = calendar_on(date(2027, 1, 12))["next_14_days"]  # The 27th is 15 days away.
    assert [event["date"] for event in sooner] == ["2027-01-13"]
    late = sheet(Closes([]), day=date(2027, 1, 13),  # 20:30 in New York on the 13th.
                 now=datetime(2027, 1, 14, 1, 30, tzinfo=UTC))["calendar"]
    assert (late["event_today"], late["event_yesterday"]) == (True, False)
    after = calendar_on(date(2027, 1, 14))
    assert (after["event_today"], after["event_yesterday"]) == (False, True)
    assert not release["expired"]


def test_the_sheet_lists_every_release_that_an_idea_of_today_can_meet():
    """Bought by tomorrow morning and held as long as allowed, it can end 29 days from now."""
    def dates(day):
        noon = datetime(day.year, day.month, day.day, 17, 0, tzinfo=UTC)
        ahead = sheet(Closes([]), day=day, now=noon)["calendar"]
        return [[event["date"] for event in ahead[name]]
                for name in ("next_14_days", "after_14_days")]

    # CPI on 13 January, 11 February and 10 March, the Fed on 27 January and 17 March.
    assert dates(date(2026, 12, 23)) == [[], ["2027-01-13"]]
    assert dates(date(2027, 1, 12)) == [["2027-01-13"], ["2027-01-27"]]
    assert dates(date(2027, 1, 13)) == [["2027-01-13", "2027-01-27"], ["2027-02-11"]]
    assert dates(date(2027, 2, 9)) == [["2027-02-11"], ["2027-03-10"]]
    assert dates(date(2027, 2, 16)) == [[], ["2027-03-10", "2027-03-17"]]
    assert dates(date(2027, 2, 15)) == [[], ["2027-03-10"]]  # The 17th is 30 days away.


def test_an_expired_calendar_is_said_and_missing():
    over = date(2028, 1, 1)
    made = sheet(Closes([]), day=over, now=datetime(2028, 1, 1, 12, 0, tzinfo=UTC))
    assert made["calendar"]["expired"] and "calendar" in made["missing"]


def test_the_last_covered_day_already_counts_as_expired():
    """What is approved that day can still be bought the next morning before 07:00."""
    for day, expired in ((date(2027, 12, 30), False), (date(2027, 12, 31), True)):
        at = datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC)
        assert sheet(Closes([]), day=day, now=at)["calendar"]["expired"] is expired


def test_the_clock_change_does_not_move_the_sheet():
    # 07:00 in New York is 11:00 UTC from 14 March 2027.
    at = datetime(2027, 3, 14, 11, 0, tzinfo=UTC)
    market = some_coins(START)
    market.clock.set(at)
    made = sheet(market, day=date(2027, 3, 14), now=at)
    sol = made["coins"]["SOL"]
    assert sol["price"] == str(market.hour_open("SOL", at))
    assert sol["close"] == str(market.daily("SOL", date(2027, 3, 13), 1)[0].close)
    assert not [code for code in made["missing"] if code.endswith(":SOL")]
