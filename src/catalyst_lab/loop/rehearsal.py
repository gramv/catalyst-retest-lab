"""Made-up AI answers for rehearsals and tests: no network, no key and no cost. And ``Rehearsal``,
the whole loop on the prices of past days, in memory and without waiting.

Every answer is built from what the request itself holds, so it passes the same checks as a real
one. Nothing in it is an opinion: chance picks the coins and the answers. The same request always
gets the same answer, so a rehearsal can be repeated.
"""

import json
import random
import re
from bisect import bisect_left
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from catalyst_lab.history_bars import HistoryBarError
from catalyst_lab.loop.days import NEW_YORK, loop_day, run_time
from catalyst_lab.loop.desk import Desk
from catalyst_lab.loop.engine import Loop, MorningFailed
from catalyst_lab.loop.gates import JUDGES, QUESTIONS
from catalyst_lab.loop.lessons import FEATURES, PARTS, SAYS
from catalyst_lab.loop.market import CoinbaseMarket, MarketDown
from catalyst_lab.loop.page import (
    OUTCOME_WORDS,
    at_risk,
    change,
    coin_name,
    dated,
    dollars,
    listed,
    page_data,
    percent,
    price_words,
    step_words,
)
from catalyst_lab.loop.practice import mistakes
from catalyst_lab.loop.recheck import recheck
from catalyst_lab.loop.reviews import version_approved
from catalyst_lab.loop.rules import (
    AHEAD_DAYS,
    COINS,
    HOUR_GRACE_MINUTES,
    IDEA_TYPES,
    PRACTICE_PAIRS,
    STEADY_COINS,
)
from catalyst_lab.loop.scan import long_date
from catalyst_lab.loop.seats import (
    PROMPTS,
    Page,
    ScriptedSeat,
    SeatReply,
    SeatRequest,
    version_id,
)
from catalyst_lab.loop.settings import SEATS
from catalyst_lab.loop.store import MemoryStore
from catalyst_lab.loop.unlocks import SLUGS
from catalyst_lab.regime_gate import MacroCalendar

BLOCK = re.compile(r"<data>\n(.*?)\n</data>", re.DOTALL)
UNLOCK_DAY = re.compile(r"next (\d{4}-\d{2}-\d{2})")
HOLD_DAYS = AHEAD_DAYS - 1  # Every release on the sheet then falls inside the holding time.
LEAST_SHOWN = Decimal("0.10")  # Percent, or millions of dollars.
NEEDED = ("price", "vol90", "dvol30", "high20", "reading")  # The numbers a made-up idea uses.
DAY = timedelta(days=1)
OFTEN = timedelta(minutes=5)  # Between two looks at the clock while the morning runs.
MORNING = time(7, 5), time(9, 35)  # In New York. Later in the day only the hours count.
MARGIN = timedelta(days=20)  # Read beyond what is asked for first, so that once is enough.


def made_up(request: SeatRequest) -> dict | SeatReply:
    """An answer to any request of the loop. It fits ``seats.ScriptedSeat`` and, as the client of
    the provider "scripted", ``seats.make_seats``."""
    data, rng = data_of(request), random.Random(request.call)
    if request.seat in JUDGES:
        return verdict(data, rng)
    if request.seat == "writer":
        offered = re.search(r"Choose one of these coins: (.*)\.", request.prompt)[1]
        return draft(data["facts"], rng, offered.split(", "))
    step = request.call.split(":")[1]
    return {"news": _news, "forecast": _forecast, "memo": _memo, "weekly": _lessons}[step](
        request.call[:10], data, rng)


def data_of(request: SeatRequest) -> dict:
    """The facts, the packet or the week that the request holds. Lessons, and an earlier answer
    that went back, come after it."""
    return json.loads(BLOCK.search(request.prompt)[1])


def _news(day, data, rng):
    url, coin = f"https://example.org/made-up/{day}", rng.choice(COINS)
    items = [{"what": f"Made up: the developers of {coin} moved their next vote by a day.",
              "coins": [coin], "when": day, "url": url}]
    return SeatReply({"items": items}, "made-up", "made-up", (Page(url, "Made up", None),), {},
                     Decimal(0))


def _forecast(day, data, rng):
    def chance():
        return round(min(max(rng.gauss(0.5, 0.05), 0.3), 0.7), 3)

    ideas = []
    for idea in data["open_ideas"]:
        broken = rng.random() < 0.03
        ideas.append({"idea_id": idea["idea_id"], "broken": broken, "url": None,
                      "condition": idea["breaks_if"][0] if broken else None,
                      "fact": "market.btc_reading" if broken else None})
    return {"market_view": "Made up: a market like any other.", "cash_better": rng.random() < 0.5,
            "what_changed": "Made up: nothing that matters.",
            "forecasts": [{"coin": coin, "p7": chance(), "p1": chance()} for coin in COINS],
            "open_ideas": ideas}


def _memo(day, data, rng):
    back = [earlier["draft"]["coin"] for earlier in data["may_come_back"]]
    fresh = [coin for coin in COINS if coin not in (*STEADY_COINS, *back, *data["open_coins"])]
    wanted = [[coin] for coin in back] + [fresh] * rng.choice((0, 1, 1, 2))
    ideas = []
    for coins in wanted:
        left = [coin for coin in coins if coin not in {idea["coin"] for idea in ideas}]
        idea = draft(data["facts"], rng, left)
        ideas += [idea] if idea else []
    return {"view": "Made up: some coins are worth a try and most are not.", "ideas": ideas[:3],
            "no_trade_reason": None if ideas else "Made up: nothing is clearly mispriced."}


def _lessons(day, data, rng):
    return {"lessons": [{"feature": rng.choice(FEATURES), "part": rng.choice(PARTS),
                         "says": rng.choice(SAYS), "why": "Made up: chance picked this one."}
                        for _ in range(rng.choice((0, 1, 2)))]}


def draft(facts: dict, rng: random.Random, coins, **changes) -> dict | None:
    """A complete idea in one of ``coins``, with every number from the sheet in the request. It
    also holds what a practice memo needs. None when the sheet knows too little about them."""
    rows = _rows(facts)
    able = [coin for coin in coins if _is_usable(rows[coin])]
    if not able:
        return None
    coin = rng.choice(able)
    row, price = rows[coin], Decimal(rows[coin]["price"])
    figures = [
        _figure("jumps", f"{coin}, one ordinary day's move", row["vol90"], f"coins.{coin}.vol90"),
        _figure("volume", f"{coin}, trading a day", f"${row['dvol30']} million",
                f"coins.{coin}.dvol30"),
        _figure("high", f"{coin}, share of its recent high", row["high20"],
                f"coins.{coin}.high20"),
        _figure("trend", f"{coin}, trend reading", row["reading"], f"coins.{coin}.reading")]
    expected = "The market expects more of the same, with the close at [[high]] of its recent high."
    releases = [line.split(" ", 1) for line in facts["calendar"]["next_14_days"]]
    other = next((name for name in COINS if UNLOCK_DAY.search(rows[name]["unlock"])), None)
    if not releases and other:  # A practice memo needs one date from the sheet.
        expected += f" The next large unlock of {other} comes on [[unlock]]."
        figures.append(_figure("unlock", f"{other}, next large unlock",
                               UNLOCK_DAY.search(rows[other]["unlock"])[1],
                               f"coins.{other}.unlock.next_large"))
    return {
        "coin": coin, "kind": rng.choice(IDEA_TYPES),
        "view": f"Made up: {coin} is worth more than it costs.",
        "why_wrong": "Sellers seem tired: [[volume]] change hands a day, and one ordinary day's "
                     "move is [[jumps]].",
        "expected": expected,
        "contrary": {"claim": "The trend says little for it: [[trend]] of its checks say yes.",
                     "fact": f"coins.{coin}.reading", "url": None},
        "breaks_if": ["The Bitcoin reading falls to 0%."],
        "entry_max": _times(price, "1.02"), "exit_price": _times(price, "0.9"),
        "target": _times(price, "1.25"), "hold_days": HOLD_DAYS,
        "round_trip_cost": float(2 * _share(row["side_cost"])), "chance": 0.4,
        "event_plan": [{"event": what.split(": ", 1)[1], "date": day, "outcomes": [
            {"outcome": "Better than expected", "plan": "Keep to the exit and the target."},
            {"outcome": "Worse than expected", "plan": "Keep to the exit and the target."}]}
            for day, what in releases] or None,
        "figures": figures, **changes}


def verdict(packet: dict, rng: random.Random) -> dict:
    """A judge that reports every planted error and nothing else."""
    errors = [{**found, "explanation": "Made up: this does not agree with the sheet."}
              for found in mistakes(packet)]
    said = "reject" if errors else rng.choice(("fund", "fund", "wait", "reject"))
    price = Decimal(packet["facts"]["coins"][packet["memo"]["coin"]]["price"])
    return {"errors": errors, "missing_evidence": "Made up: nothing that matters.",
            "questions": dict.fromkeys(QUESTIONS, False), "answer": said,
            "reasons": "Made up: chance picked this answer.", "chance": 0.5,
            "wait": {"kind": "at_or_below", "value": _times(price, "0.98")}
            if said == "wait" else None}


def _rows(facts) -> dict[str, dict[str, str]]:
    names = facts["columns"].split(" | ")
    rows = [dict(zip(names, line.split(" | "), strict=True)) for line in facts["coins"]]
    return {row["coin"]: row for row in rows}


def _is_usable(row) -> bool:
    """Every number is known, and has two digits or more as the sheet shows it."""
    return "unknown" not in [row[name] for name in NEEDED] and not UNLOCK_DAY.search(
        row["unlock"]) and min(_share(row["vol90"]) * 100, Decimal(row["dvol30"])) >= LEAST_SHOWN


def _figure(name, label, value, fact):
    return {"id": name, "label": label, "value": value, "fact": fact, "url": None}


def _share(percent) -> Decimal:
    return Decimal(percent.rstrip("%")) / 100


def _times(price, factor) -> str:
    """Six digits are enough for a made-up price, and never "1.2E-7"."""
    return format(Decimal(f"{price * Decimal(factor):.6g}"), "f")


# --- A rehearsal ----------------------------------------------------------------------------------


class PastCandles:
    """Reads each coin's past from Coinbase once, and answers from memory after that. It takes the
    place of ``CoinbaseCandleReader``."""

    def __init__(self, reader, until: datetime):
        self._reader, self._until, self._kept = reader, until, {}
        self.problem = None  # The code of the latest read, if it failed.

    def bars(self, symbol, start, end, timeframe, *, pause):
        since, times, rows = self._kept.get((symbol, timeframe), (self._until, [], []))
        if start < since:
            since, self.problem = start - MARGIN, None
            try:
                rows = self._reader.bars(symbol, since, self._until, timeframe, pause=pause)
            except HistoryBarError as error:
                self.problem = str(error)
                raise
            times = [datetime.fromisoformat(row["t"]) for row in rows]
            self._kept[symbol, timeframe] = since, times, rows
        return rows[bisect_left(times, start):bisect_left(times, end)]


class Rehearsal:
    """The real loop with past prices, a clock that jumps from one due minute to the next and
    made-up answers. Everything stays in memory. Call ``run`` for each day, in order."""

    def __init__(self, first: date, last: date, reader):
        self.at = run_time(first)
        self.store, self.failed = MemoryStore(), {}  # What went wrong today: words -> first time.
        self._past = PastCandles(reader, run_time(last + DAY))
        self.market = CoinbaseMarket(self._past, self.now)
        seats = {name: ScriptedSeat(made_up) for name in SEATS}
        self.versions = {name: version_id(seat.config, PROMPTS[name])
                         for name, seat in seats.items()}
        self._let_the_judges_pass(self.at - DAY)
        desk = Desk(self.store, seats, self.now, lambda seat, version: version_approved(
            self.store, seat, version))
        self._loop = Loop(self.store, self.market, desk, self.versions, None,
                          MacroCalendar.load(), self.now, Decimal(100_000), rehearsal=True)

    def now(self) -> datetime:
        return self.at

    def _let_the_judges_pass(self, at):
        """As if both had done the mistake test: without it no idea gets any paper money."""
        for seat in JUDGES:
            for n in range(1, PRACTICE_PAIRS + 1):
                for memo, caught, false_alarm in (("a", True, None), ("b", None, False)):
                    version = self.versions[seat]
                    self.store.put(
                        "LOOP_PRACTICE_ANSWER", f"loop:practice:{n}:{memo}:{seat}:{version}",
                        {"n": n, "memo": memo, "seat": seat, "version": version,
                         "answer": "reject", "errors": [], "caught": caught,
                         "false_alarm": false_alarm}, at)

    def run(self, day: date) -> None:
        """One day of the loop. ``MarketDown`` ends the rehearsal: a price that is missing now
        will not come later."""
        nothing = {coin: {"slug": slug, "error": None, "unlocks": []}
                   for coin, slug in SLUGS.items()}
        self.store.put("LOOP_UNLOCKS", f"loop:unlocks:{day}",
                       {"source": "none: a rehearsal", "coins": nothing}, run_time(day))
        self.failed = {}
        for self.at in _due_minutes(day):
            self._loop.hourly()
            try:
                self._loop.morning("timer")
            except MorningFailed as error:
                self.failed.setdefault(failed_words(error), self.at)
            if self._past.problem:
                raise MarketDown(self._past.problem)

    def told(self, day: date) -> list[str]:
        """What the day brought, in plain words. Call it right after ``run``."""
        data = page_data(self.store, self.at, self.versions)
        return [long_date(day), *(f"  {dated(line)}" for line in (
            *_steps_told(data["steps"]),
            *(f"Went wrong from {_clock(at)} on: {what}." for what, at in self.failed.items()),
            *(f"The separate check found: {text}" for text in data["differences"]),
            *_ideas_told(self.store, day), *_trades_told(self.store, day),
            *(f"At {_clock(note['at'])}: {note['text']}"
              for note in reversed(data["hour"]["notes"])),
            *_results_told(self.store, day), _account_told(data["money"])))]

    def summary(self, first: date, last: date) -> list[str]:
        """The end of the story. Every line says that the answers were made up."""
        done, fills = self.store.all("LOOP_DONE"), self.store.all("LOOP_FILL")
        ideas = [idea for memo in self.store.all("LOOP_MEMO") for idea in memo["ideas"]]
        bought = [fill for fill in fills if fill["part"] == "ideas" and fill["side"] == "buy"]
        money = page_data(self.store, self.at, self.versions)["money"]
        # The last check looks back ten days. What it no longer sees was told on its own day.
        found = dict.fromkeys(text for check in (
            *self.store.all("LOOP_RECHECK"),
            {"differences": recheck(self.store, self.market, last)})
            for text in check["differences"])
        return [f"Rehearsal, made-up answers: {line}" for line in (
            f"Days from {_long(first)} to {_long(last)}: {(last - first).days + 1}. "
            f"Complete: {sum(record['complete'] for record in done)}.",
            f"Ideas written: {len(ideas)}. Ideas bought: {len(bought)}. "
            f"Trades in all: {len(fills)}.",
            f"The account went from {dollars(money['start_cash'])} to "
            f"{dollars(money['value'], cents=True)}. The steady part: "
            f"{change(money['steady_gain'])}. Ideas: {change(money['ideas_gain'])}.",
            *(found or ["The separate check agrees with every grade, trade and result."]),
            "Prices were real. Chance picked every forecast, idea and answer, so no result here "
            "says anything about skill.",
            "Both judges were treated as if they had passed the mistake test, so that ideas "
            "could get paper money.",
            "The dates of coin unlocks were left out.")]


def _due_minutes(day: date) -> Iterator[datetime]:
    at, end = run_time(day) + OFTEN, run_time(day + DAY)
    while at < end:
        first, last = MORNING
        if at.minute == HOUR_GRACE_MINUTES or first <= at.astimezone(NEW_YORK).time() <= last:
            yield at
        at += OFTEN


def words(name) -> str:
    """A step's name in words. ``morning`` puts the day before the last step of an earlier day."""
    return step_words(name.partition(":")[2] if name[0].isdigit() else name)


def failed_words(failed: MorningFailed) -> str:
    """The steps that went wrong and the kinds of error. Never the text of one."""
    return "; ".join(dict.fromkeys(f"{words(name)} ({type(error).__name__})"
                                   for name, error in failed.errors.items()))


def _clock(at) -> str:
    return f"{at.astimezone(NEW_YORK):%H:%M}"


def _steps_told(steps):
    def named(*states):
        return [step for step in steps if step["state"] in states]

    yield f"Done: {', '.join(step['name'] for step in named('done')) or 'nothing'}."
    late = named("missed", "due", "later")
    yield f"Missed: {'' if late else 'nothing.'}" + " ".join(
        f"{step['name']}.{step['reason'] and f' {step['reason']}'}" for step in late)
    if idle := named("not needed", "not set up"):
        yield f"Not needed: {', '.join(step['name'] for step in idle)}."


def _of_day(records, day, field=None) -> list[dict]:
    return [record for record in records if day == loop_day(
        datetime.fromisoformat(record[field]) if field else record["_at"])]


def _ideas_told(store, day):
    for memo in _of_day(store.all("LOOP_MEMO"), day):
        yield f"Ideas in the memo: {len(memo['ideas'])}. Why today: {' '.join(memo['reasons'])}"
    for made in _of_day(store.all("LOOP_DECISION"), day):
        if not made["gates"]:
            yield (f"Idea, {coin_name(made['coin'])}: it was incomplete, so it was not judged and "
                   "does not count.")
            continue
        said = listed(f"{who.lower()} said {made['answers'][seat] or 'nothing'}"
                       for seat, who in JUDGES.items())
        stopped = " ".join(gate["reason"] for gate in made["gates"] if not gate["ok"])
        yield f"Idea, {coin_name(made['coin'])}: {said}. " + (
            f"No money now. {stopped}" if stopped else "Every check passed.")


def _trades_told(store, day):
    trades = _of_day(store.all("LOOP_FILL"), day, "at")
    if not trades:
        yield "Trades: none."
    for fill in trades:
        price, at = Decimal(fill["price"]), _clock(datetime.fromisoformat(fill["at"]))
        if not price:
            yield f"Trade lost at {at}: {coin_name(fill['coin'])}. {fill['reason']}"
            continue
        yield (f"Trade at {at}: {'bought' if fill['side'] == 'buy' else 'sold'} "
               f"{dollars(Decimal(fill['qty']) * price)} of {coin_name(fill['coin'])} at "
               f"{price_words(price)}, cost {dollars(Decimal(fill['cost']), cents=True)}. "
               f"{fill['reason']}")


def _results_told(store, day):
    for ended in _of_day(store.all("LOOP_FOLLOWED"), day):
        result = "" if ended["result"] is None else f" It {at_risk(ended['result'])}."
        yield (f"Result, {ended['idea_id']}: "
               f"{OUTCOME_WORDS[ended['status']]}{result}")
    for grade in _of_day(store.all("LOOP_GRADE"), day):
        right = "no price to grade it" if grade["score"] is None else \
            f"right {percent(grade['score'], 1)} of the time"
        yield (f"{step_words('forecast:' + grade['arm'])} of {grade['day']}, {grade['horizon']} "
               f"day{'s' if grade['horizon'] > 1 else ''}: {right}.")


def _account_told(money) -> str:
    today = "" if money["today"] is None else f" Since the morning: {change(money['today'])}."
    return (f"Account: {dollars(money['value'], cents=True)}, with {dollars(money['cash'])} in "
            f"cash, {dollars(money['steady'])} in the steady part and {dollars(money['ideas'])} "
            f"in ideas.{today}")


def _long(day) -> str:
    return f"{day.day} {day:%B %Y}"
