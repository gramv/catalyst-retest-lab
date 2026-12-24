"""The owner's page: what ran, what the account holds and why, and the only place where a yes or
a no is recorded (design sections 8, 9 and 16).

``page_data`` works everything out from the records as plain data. ``create_loop_app`` turns it
into one page without scripts and serves it to the owner after signing in. Everything about
signing in lives in memory, so a restart signs the owner out and makes open forms worthless.
"""

import hashlib
import hmac
import re
import secrets
import threading
from base64 import b64encode
from collections.abc import Callable
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cache
from html import escape
from itertools import pairwise
from pathlib import Path
from statistics import fmean
from string import Template
from urllib.parse import parse_qsl, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.requests import ClientDisconnect

from catalyst_lab.loop import lessons as lesson_rules
from catalyst_lab.loop import reviews
from catalyst_lab.loop.days import (
    HOUR,
    NEW_YORK,
    RUN_AT,
    first_day,
    hour_floor,
    loop_day,
    new_york_date,
    reference_time,
    run_time,
)
from catalyst_lab.loop.desk import Desk
from catalyst_lab.loop.gates import JUDGES
from catalyst_lab.loop.judging import price_of, render
from catalyst_lab.loop.practice import standing
from catalyst_lab.loop.reviews import SEAT_WORDS, TYPE_WORDS
from catalyst_lab.loop.rules import (
    AI_DAY_USD,
    AI_MONTH_USD,
    BACKGROUND_DAYS,
    BINANCE_NOTICE_DAYS,
    BTC_GATE,
    CLEAN_DAYS,
    COINS,
    DAY_CLOSE_IDEAS,
    DAY_STOP_BUYING,
    GRADED_SHARE,
    GROW_MIN_IDEAS,
    GROWN_TIMES,
    HIGH_DAYS,
    IDEA_SIZE,
    LOST_AFTER_DAYS,
    MAX_OPEN,
    MAX_ROUNDS,
    NEW_LISTING_DAYS,
    OUTCOME_DAYS,
    PRACTICE_CATCHES,
    PRACTICE_FALSE_ALARMS,
    PRACTICE_PAIRS,
    REVIEW_DAYS,
    ROUND_DAYS,
    STEADY_COINS,
    STEADY_FULL,
)
from catalyst_lab.loop.scan import filled, long_date
from catalyst_lab.loop.seats import address
from catalyst_lab.loop.settings import LoopSettings
from catalyst_lab.loop.skill_test import GUESSING, RIVALS, rival_sides, side

DAY = timedelta(days=1)
ZERO = Decimal(0)

# Builder's choices: how much is shown.
DAYS_SHOWN = 14  # Earlier days, with the steps they missed.
CHART_DAYS = 90
TRADES_SHOWN = 8
IDEAS_SHOWN = 10
ANSWERS_SHOWN = 5
REVIEWS_SHOWN = 6  # Of earlier scanners, per experiment.
LESSONS_SHOWN = 5  # Of those that ended.
ENDS_SHOWN = 5  # Coins at each end of the list of forecasts.
SCORE_MORNINGS = 28
FEW_MORNINGS = 28  # Fewer graded mornings than this are called a small sample.
LEAN_SHOWN = 0.05  # A share of placements this far from a half is called a lean.
HOURS_READ = 25  # Hourly checks: a day of them and the one before.
LATE_AFTER = timedelta(hours=2)  # Without an hourly check, this long after its hour began.

# Builder's choices: the door.
COOKIE = "loop_owner"
VISIT = timedelta(hours=12)
WRONG_TRIES = 5
LOCKED = timedelta(minutes=15)
FORMS_KEPT = 1000
FORM_BYTES, FORM_FIELDS = 4096, 10
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

STEP_WORDS = {
    "facts": "Morning facts", "value": "Account value", "news": "News", "steady": "Steady part",
    "memo": "Trading memo", "judges": "Judges", "decision": "Decisions on ideas",
    "prices": "08:00 prices", "grades": "Grades", "lessons": "Lessons", "weekly": "Weekly review",
    "practice": "Practice memos", "reviews": "Experiment reviews",
    "recheck": "Separate check of the grades", "done": "Closing the day"}
ARM_WORDS = {"plain": "Without lessons", "lessons": "With lessons"}
COIN_WORDS = {"BTC": "Bitcoin", "ETH": "Ether"}
RULE_WORDS = {
    "calm": "the calmest coins", "large": "the largest coins",
    "near_high": f"the coins nearest their {HIGH_DAYS}-day high",
    "last_month_weak": "last month's weakest coins"}
ASK_WORDS = {
    "grow": ("Larger ideas", "Yes, allow larger ideas", "No, keep the size"),
    "restart_steady": ("Restart the steady part", "Yes, restart it", "No, stay in cash"),
    "restart_ideas": ("Money for new ideas again", "Yes, restart it", "No, keep it paused"),
    "restart_type": ("Money for a type of idea again", "Yes, restart it", "No, keep it paused"),
    "lessons_take_over": ("The scanner with lessons takes over", "Yes, put it in charge",
                          "No, keep the present one"),
    "new_version": ("A new version", "Yes, use it", "No, keep it out")}
OUTCOME_WORDS = {
    "TARGET_HIT": "It reached its target.", "EXIT_HIT": "It fell to its exit price.",
    "TIME_UP": "Its time ran out, so it was closed at the price of that hour.",
    "NEVER_BOUGHT": "Its plan never bought it: no price was low enough, or the price fell to the "
                    "exit price first. So it does not count.",
    "UNKNOWN": "The result is unknown, because prices were missing.",
    None: "Still being followed."}
ERROR_WORDS = {
    "wrong_figure": "A wrong number", "wrong_date": "A wrong date",
    "missing_cost": "The trading cost is missing", "broken_limit": "A limit is broken",
    "missing_contrary": "The strongest evidence against it is left out"}
QUESTION_WORDS = {
    "new_on_coinbase": f"It has been on Coinbase for less than {NEW_LISTING_DAYS} days.",
    "binance_notice": "Binance announced a listing or a perpetual future for it in the last "
                      f"{BINANCE_NOTICE_DAYS} days.",
    "removal_notice": "A large exchange has announced that it will remove it."}
FIELD_WORDS = {  # In what our code said to the scanner about an incomplete idea.
    "entry_max": "the highest price worth paying", "exit_price": "the exit price",
    "hold_days": "the holding time", "round_trip_cost": "the trading cost",
    "side_cost": "cost of one trade", "why_wrong": "the reason why the price is wrong",
    "breaks_if": "the list of conditions that would end it", "event_plan": "the plan for events",
    "no_trade_reason": "the reason for no trade"}
RESULT_WORDS = {"PASS": "Passed", "FAIL": "Failed", "NOT_YET": "Not proven"}


# --- What the records say -------------------------------------------------------------------------


class _Records:
    """The records as one page sees them: at one moment, and each kind read once."""

    def __init__(self, tx):
        self.get, self.all, self.last = cache(tx.get), cache(tx.all), cache(tx.last)

    @contextmanager
    def transaction(self):
        yield self


def page_data(store, now: datetime, versions: dict[str, str]) -> dict:
    """Everything the page shows, as plain data. ``versions`` holds the version of every seat in
    the settings. The ledger is only read."""
    with store.transaction() as tx:
        records, day = _Records(tx), loop_day(now)
        start, asks = records.get("loop:start"), _asks(records, now, versions)
        return {
            "now": now, "day": day, "rehearsal": bool(start and start["rehearsal"]),
            "before_first_day": bool(start) and day < first_day(start["_at"]),
            "steps": _steps(records, day, now, versions), "hour": _hour(records, now),
            "differences": _differences(records, day), "days": _days(records, day),
            "money": start and _money(records, start, now, versions),
            "asks": asks, "answers": _answers(records, now),
            "needs_scanner": _needs_scanner(records, asks),
            "scanner_waits": _waits(records, "scanner", versions),
            "scanner_refused": _refused(records, versions),
            "forecast": _forecast(records, day), "scores": _scores(records, day),
            "memo": _latest_memo(records), **_ideas(records, now, versions),
            "results": _results(records), "clean": _clean(records, day),
            "tried": {"versions": sum(seat["seat"] == "scanner" for seat in
                                      records.all("LOOP_SEAT")),
                      "rounds": len(records.all("LOOP_ROUND")),
                      "judges": [sum(seat["seat"] == judge for seat in records.all("LOOP_SEAT"))
                                 for judge in JUDGES]},
            "arms": [arm.name for arm in reviews.arms(records, day)],
            "experiments": _experiments(records, day),
            "not_holding": reviews.not_holding(records, day), "judges": _judges(records, versions),
            "closed": _closed(records, day), **_lessons(records, day),
            "cost": {"day": Desk(records, {}, lambda: now).spent(day),
                     "month": Desk(records, {}, lambda: now).spent_month(day)}}


def _date(text) -> date:
    return date.fromisoformat(text)


def _key_day(record) -> date:
    """The loop day in a record's key, ``loop:<day>:...``."""
    return _date(record["_key"].split(":")[1])


def step_words(name) -> str:
    step, _, arm = name.partition(":")
    if step == "forecast":
        return f"Forecast {ARM_WORDS.get(arm.split('-')[0], '').lower()}".strip()
    return STEP_WORDS.get(step, step.replace("_", " ").capitalize())


def _steps(records, day, now, versions):
    from catalyst_lab.loop.engine import steps

    return [{"name": step_words(step.name), "state": step.state, "reason": step.reason}
            for step in steps(records, day, now, versions)]


def _hour(records, now):
    """The hourly checks of the last 24 hours: the latest, whether the next one should have been
    there by now, how many were left out, and what they had to say."""
    start = records.get("loop:start")
    checks = [(datetime.fromisoformat(check["hour"]), check["problems"])
              for check in records.all("LOOP_HOUR")[-HOURS_READ:]]
    since = checks[-1][0] if checks else start and start["_at"]
    notes, day_ago = {}, hour_floor(now - DAY)
    for hour, problems in checks:
        for problem in problems if hour > day_ago else ():
            notes[problem] = hour  # The same words are shown once, with the last time.
    return {"at": checks[-1][0] if checks else None,
            "late": bool(since) and now - since > LATE_AFTER,
            "left_out": sum(round((after - max(before, day_ago)) / HOUR) - 1
                            for (before, _), (after, _) in pairwise(checks) if after > day_ago),
            "notes": [{"at": hour, "text": text} for text, hour in reversed(notes.items())]}


def _differences(records, day):
    found = records.get(f"loop:{day}:recheck")
    return found["differences"] if found else []


def _days(records, day):
    """The days before ``day``, the latest first."""
    done = {_date(record["day"]): record for record in records.all("LOOP_DONE")}
    out = []
    for back in range(1, DAYS_SHOWN + 1):
        shown = day - back * DAY
        if not done or shown < min(done):
            break
        record = done.get(shown)
        missed = [(step, records.get(f"loop:{shown}:missed:{step}"))
                  for step in (record["missed"] if record else [])]
        out.append({
            "day": shown, "by_hand": bool(record) and record["started_by"] == "person",
            "state": "not closed" if record is None
            else "complete" if record["complete"] else "incomplete",
            "missed": [{"name": step_words(step), "reason": why["reason"] if why else ""}
                       for step, why in missed],
            "differences": _differences(records, shown)})
    return out


# --- Money


def _cash(fill) -> Decimal:
    """What a trade did to the cash."""
    size = Decimal(fill["qty"]) * Decimal(fill["price"])
    return (-size if fill["side"] == "buy" else size) - Decimal(fill["cost"])


def _is_lost(fill) -> bool:
    """Was this trade closed at zero, because its coin had no price for a week?"""
    return not Decimal(fill["price"])


def _in_gain(fill, hour) -> bool:
    """Is this trade in the gains of this hourly check? The clock of a rehearsal jumps, so the
    morning's steady trade can have the same time as the check, but it comes after it."""
    morning = f"{loop_day(hour['_at'])}:steady:{fill['coin']}"
    return fill["_at"] < hour["_at"] or \
        fill["_at"] == hour["_at"] and fill["fill_id"] != morning


def _last_counted(records, bought) -> Decimal:
    """The price that a coin without one was last counted at: that of the latest morning which had
    one, or else what was paid. A trade is written off only after days without a price."""
    return Decimal(next((run["prices"][bought["coin"]]
                         for run in reversed(records.all("LOOP_VALUE"))
                         if run["_at"] > bought["_at"] and run["prices"].get(bought["coin"])),
                        bought["price"]))


def _money(records, start, now, versions):
    """The account at the latest hour whose value is known, with the trades made after it."""
    fills, first_cash = records.all("LOOP_FILL"), Decimal(start["start_cash"])
    known = [hour for hour in records.all("LOOP_HOUR")
             if None not in (hour["value"], hour["steady_gain"], hour["ideas_gain"])]
    latest = known[-1] if known else None
    worth = {part: Decimal(latest[f"{part}_gain"]) if latest else ZERO
             for part in ("steady", "ideas")}
    held, opened = {part: {} for part in worth}, {}
    for fill in fills:
        part, bought = fill["part"], fill["side"] == "buy"
        qty = Decimal(fill["qty"]) if bought else -Decimal(fill["qty"])
        held[part][fill["coin"]] = held[part].get(fill["coin"], ZERO) + qty
        if bought:
            opened[fill["idea_id"]] = fill
        if latest and _in_gain(fill, latest):
            # A gain is what the part holds plus what its trades did to the cash.
            worth[part] -= _cash(fill)
        elif _is_lost(fill):
            worth[part] += qty * _last_counted(records, opened[fill["idea_id"]])
        else:
            worth[part] += qty * Decimal(fill["price"])
    for part in worth:
        if not any(held[part].values()):
            worth[part] = ZERO
    gains = {part: worth[part] + sum(_cash(fill) for fill in fills if fill["part"] == part)
             for part in worth}
    cash = first_cash + sum(map(_cash, fills))
    value, morning = cash + sum(worth.values()), records.get(f"loop:{loop_day(now)}:value")
    return {
        "at": latest and datetime.fromisoformat(latest["hour"]), "value": value, "cash": cash,
        **worth, "steady_gain": gains["steady"], "ideas_gain": gains["ideas"],
        "start_cash": first_cash, "start_day": new_york_date(start["_at"]),
        "today": value - Decimal(morning["value"]) if morning and morning["value"] else None,
        "history": _history(known, first_cash, new_york_date(start["_at"])),
        "steady_coins": [{"coin": coin, "qty": qty} for coin, qty in held["steady"].items()
                         if qty], "open_ideas": _open_ideas(records, fills),
        "why_steady": _why_steady(records, any(held["steady"].values())),
        "why_not_full": _why_steady(records, any(held["steady"].values()), full=False),
        "why_ideas": _why_ideas(records, now, versions),
        "most": _most(reviews.is_grown(records)), "trades": [{
            **{name: fill[name] for name in ("side", "coin", "part", "reason")},
            "at": datetime.fromisoformat(fill["at"]), "price": Decimal(fill["price"]),
            "dollars": Decimal(fill["qty"]) * Decimal(fill["price"]), "lost": _is_lost(fill)}
            for fill in fills[:-TRADES_SHOWN - 1:-1]],
        "trades_left_out": max(0, len(fills) - TRADES_SHOWN)}


def _most(grown) -> dict:
    """The largest share of the account for each part."""
    steady, ideas = STEADY_FULL * len(STEADY_COINS), IDEA_SIZE * MAX_OPEN
    return {"steady": steady, "ideas": ideas * (GROWN_TIMES if grown else 1)}


def _history(hours, first_cash, start_day) -> list[tuple[date, Decimal]]:
    """The last known value of each New York day."""
    days = {start_day: first_cash}
    for hour in hours:
        days[new_york_date(datetime.fromisoformat(hour["hour"]))] = Decimal(hour["value"])
    return list(days.items())[-CHART_DAYS:]


def _drafts(records) -> dict[str, dict]:
    return {idea["idea_id"]: idea.get("draft") or {} for memo in records.all("LOOP_MEMO")
            for idea in memo["ideas"]}


def _open_ideas(records, fills):
    """The ideas that hold money now, with the price at 08:00 if they were held by then."""
    sold = {fill["idea_id"] for fill in fills if fill["side"] == "sell"}
    prices, out = records.last("LOOP_PRICES"), []
    for fill in fills:
        if fill["part"] != "ideas" or fill["idea_id"] in sold:
            continue
        draft, at = _drafts(records).get(fill["idea_id"], {}), datetime.fromisoformat(fill["at"])
        price = prices["prices"].get(fill["coin"]) \
            if prices and reference_time(_key_day(prices)) > at else None
        days = draft.get("hold_days")
        out.append({
            "coin": fill["coin"], "at": at, "paid": Decimal(fill["qty"]) * Decimal(fill["price"]),
            "bought_price": Decimal(fill["price"]), "exit": draft.get("exit_price"),
            "target": draft.get("target"), "view": _prose(draft, "view"),
            "ends": at + days * DAY if type(days) is int else None,
            "price": Decimal(price) if price else None,
            "price_day": _key_day(prices) if price else None})
    return out


def _why_steady(records, holds, full=True) -> list[str]:
    """Why the steady part has its size. ``full``: also name the coins it holds in full size,
    which are no reason for cash."""
    paused, latest = reviews.pauses(records).get("steady"), records.last("LOOP_STEADY")
    if paused:
        return [f"The steady part is paused. {paused}" + holds * (
            " What it still holds is sold at the next hourly price.")]
    if latest is None:
        return ["The steady part has not traded yet."]
    why = [f"{COIN_WORDS[coin]}'s trend reading is {latest['readings'][coin]:.0%}, so the rule "
           f"wants {float(share) * 100:.3g}% of the account in it."
           for coin, share in latest["targets"].items()
           if share is not None and (full or Decimal(share) < STEADY_FULL)]
    return why + ([latest["skipped"]] if latest["skipped"] else [])


def _why_ideas(records, now, versions) -> list[str]:
    """What keeps money away from new ideas now, the longest-lasting reasons first."""
    why = []
    for scope, reason in reviews.pauses(records).items():
        if scope == "ideas":
            why.append(f"New ideas get no paper money for now. {reason}")
        elif scope.startswith("type:"):
            words = TYPE_WORDS[scope.removeprefix("type:")]
            why.append(f"Ideas of the type \"{words}\" get no paper money for now. {reason}")
        elif scope == "scanner":
            why.append(reason)
    judges = [_judge_words(judge) for judge in _judges(records, versions)
              if judge["state"] != "PASS"]
    if judges:
        why.append(f"{' '.join(judges)} No idea gets paper money until both judges have passed "
                   "the mistake test.")
    if any(check["value"] is None for check in records.all("LOOP_HOUR")[-1:]):
        why.append("Today's loss cannot be worked out, because a coin it holds has no price. "
                   "Until it has one, nothing new is bought. If it is the coin of an idea, the "
                   f"account counts it as lost after {LOST_AFTER_DAYS} days without a price.")
    why += _why_limit(records)
    why += _why_today(records.get(f"loop:{loop_day(now)}:facts"))
    memo = _latest_memo(records)
    if memo and not memo["count"]:
        why.append(f"The latest memo, from {_long(memo['day'])}, has no idea. "
                   f"{memo['no_trade_reason'] or ''}".strip())
    return why or ["Nothing stops new ideas today. Money goes only to an idea that both judges "
                   "fund and that passes every check."]


def _why_limit(records) -> list[str]:
    """A one-day limit belongs to the latest morning whose value is known."""
    known = [_key_day(run) for run in records.all("LOOP_VALUE") if run["value"] is not None]
    levels = [limit["level"] for limit in records.all("LOOP_LIMIT")
              if known and _key_day(limit) == known[-1]]
    if not levels:
        return []
    closed = max(levels) == round(DAY_CLOSE_IDEAS * 100)
    lost, sold = (DAY_CLOSE_IDEAS, " Every idea was sold.") if closed else (DAY_STOP_BUYING, "")
    return [f"The account lost {lost:.0%} or more since the morning run.{sold} Nothing new is "
            "bought until the next morning run."]


def _why_today(facts) -> list[str]:
    if facts is None:
        return ["There are no facts for today yet, and without them nothing new is bought."]
    reading, calendar, why = facts["market"]["btc_reading"], facts["calendar"], []
    if reading is None:
        why.append("The Bitcoin reading is unknown, and without it nothing new is bought.")
    elif reading < BTC_GATE:
        why.append(f"The Bitcoin reading is {reading:.0%}. Ideas get money only when it is at "
                   f"least {BTC_GATE:.0%}.")
    if calendar["expired"]:
        why.append("The economic calendar has run out, so nothing new is bought.")
    elif calendar["event_today"]:
        why.append("Today brings an inflation release or a Federal Reserve decision, so nothing "
                   "new is bought.")
    return why


# --- Questions


def _asks(records, now, versions):
    """The open requests. One about a new version counts only while that version is the one in the
    settings, because a yes would put to work whatever is there."""
    return [request for request in reviews.open_asks(records, now)
            if request["what"] != "new_version"
            or versions.get(request["detail"]["seat"]) == request["detail"]["version"]]


def _needs_scanner(records, asks) -> bool:
    """Has the scanner failed its test, with no question open whose yes would replace it?"""
    return "scanner" in reviews.pauses(records) and not any(
        request["what"] == "lessons_take_over" or request["detail"].get("seat") == "scanner"
        for request in asks)


def _refused(records, versions) -> date | None:
    """The day of the owner's no to the scanner in the settings, if that was the last word."""
    asked = [request["ask_id"] for request in records.all("LOOP_ASK")
             if request["what"] == "new_version" and request["detail"]["seat"] == "scanner"
             and request["detail"]["version"] == versions.get("scanner")]
    said = asked and records.get(f"loop:ask:{asked[-1]}:answer")
    return new_york_date(said["_at"]) if said and not said["yes"] else None


def _answers(records, now):
    """The latest requests that were answered or ran out, the newest first."""
    answers = {answer["ask_id"]: answer for answer in records.all("LOOP_ANSWER")}
    out = []
    for request in reversed(records.all("LOOP_ASK")):
        answer, ended = answers.get(request["ask_id"]), datetime.fromisoformat(request["expires"])
        if answer or ended <= now:
            out.append({"what": request["what"], "detail": request["detail"],
                        "yes": answer and answer["yes"], "at": answer["_at"] if answer else ended})
    return sorted(out, key=lambda row: row["at"], reverse=True)[:ANSWERS_SHOWN]


# --- Forecasts


def _waits(records, seat, versions) -> bool:
    """Is another version of this seat in the settings than the one that was approved?"""
    return seat in versions and any(record["seat"] == seat for record in records.all("LOOP_SEAT"))\
        and not reviews.version_approved(records, seat, versions[seat])


def _arm_words(name) -> str:
    return ARM_WORDS[name.split("-")[0]]


def _forecast(records, day):
    """Today's forecasts or, before they are made, yesterday's. The official one comes first."""
    for shown in (day, day - DAY):
        made = {arm.name: records.get(f"loop:{shown}:forecast:{arm.name}")
                for arm in reviews.arms(records, shown)}
        made = {name: record for name, record in made.items() if record}
        if made:
            first, *_ = made.values()
            order = sorted(first["forecasts"], key=lambda coin: (
                -first["forecasts"][coin]["p7"], coin))
            return {"day": shown, "arms": [_arm_words(name) for name in made],
                    **{name: first[name] for name in ("market_view", "cash_better",
                                                      "what_changed")},
                    "rows": [{"coin": coin, "p1": first["forecasts"][coin]["p1"],
                              "p7": [record["forecasts"][coin]["p7"] for record in made.values()]}
                             for coin in order]}
    return None


def _scores(records, day):
    """How the latest graded forecasts did, beside the four simple rules on the same mornings."""
    names = [arm.name for arm in reviews.arms(records, day)]
    grades = {(grade["horizon"], grade["arm"], grade["day"]): grade
              for grade in records.all("LOOP_GRADE") if grade["graded"]}

    def scored(name, horizon):
        days = sorted(d for h, arm, d in grades if (h, arm) == (horizon, name))[-SCORE_MORNINGS:]
        return {d: grades[horizon, name, d] for d in days}

    official = scored(names[0], OUTCOME_DAYS) if names else {}
    next_day = scored(names[0], 1) if names else {}
    if not official and not next_day:
        return None
    rows = [{"name": _arm_words(name), "score": fmean(g["score"] for g in found.values()),
             "mornings": len(found)}
            for name in names if (found := scored(name, OUTCOME_DAYS))]
    right = {rule: [] for rule in RIVALS}
    for d, graded in official.items():
        sheet = records.get(f"loop:{d}:facts")
        moved = side({coin: row["move"] for coin, row in graded["coins"].items()
                      if row["move"] is not None})
        for rule, sides in (rival_sides(sheet) if sheet else {}).items():
            right[rule].append(fmean((1 + sides.get(coin, 0) * mark) / 2
                                     for coin, mark in moved.items()))
    rows += [{"name": f"Always pick {RULE_WORDS[rule]}", "score": fmean(days),
              "mornings": len(days)} for rule, days in right.items() if days]
    return {"mornings": len(official), "rows": rows, "next_day": {
        "mornings": len(next_day),
        "score": fmean(g["score"] for g in next_day.values()) if next_day else None}}


# --- Ideas


def _prose(draft, name) -> str:
    """One text of an idea with its numbers filled in. An incomplete idea can hold anything."""
    text, figures = draft.get(name), draft.get("figures")
    if not filled(text):
        return ""
    return render(text, [figure for figure in figures if isinstance(figure, dict)
                         and {"id", "value"} <= figure.keys()] if isinstance(figures, list)
                  else [])


def _latest_memo(records):
    memos = records.all("LOOP_MEMO")
    return {"day": _key_day(memos[-1]), "count": len(memos[-1]["ideas"]), **{
        name: memos[-1][name] for name in ("reasons", "view", "no_trade_reason")}} \
        if memos else None


def _ideas(records, now, versions):
    """The latest ideas, whatever became of them."""
    written = [(_key_day(memo), idea) for memo in reversed(records.all("LOOP_MEMO"))
               for idea in memo["ideas"]]
    fills = {(fill["idea_id"], fill["side"]): fill for fill in records.all("LOOP_FILL")}
    return {"ideas": [_idea(records, now, versions, day, idea, fills)
                      for day, idea in written[:IDEAS_SHOWN]],
            "ideas_left_out": max(0, len(written) - IDEAS_SHOWN)}


def _idea(records, now, versions, day, idea, fills):
    idea_id, draft = idea["idea_id"], idea["draft"]
    decision = records.get(f"loop:idea:{idea_id}:decision")
    judges_step = records.get(f"loop:{day}:judges") or {}
    followed = records.get(f"loop:idea:{idea_id}:followed")
    bought, sold = (fills.get((idea_id, side)) for side in ("buy", "sell"))
    # An idea in Bitcoin or Ether never gets money, whatever the judges said.
    approved = bool(decision) and decision["result"] == "fund" and not decision["steady_coin"]
    judges = []
    for seat in JUDGES if not idea["problems"] else ():
        verdict = records.get(f"loop:idea:{idea_id}:judge:{seat}") or {}
        judges.append({
            "who": JUDGES[seat], "set_up": seat in versions,
            # The decision rejects when one of the fixed questions has another answer than no.
            "answer": (decision["answers"] if decision else {}).get(seat, verdict.get("answer")),
            **{name: verdict.get(name) for name in ("chance", "reasons", "errors", "wait",
                                                    "missing_evidence")},
            "not_no": {name: yes for name, yes in (verdict.get("questions") or {}).items()
                       if yes is not False}})
    return {
        "idea_id": idea_id, "day": day, "coin": idea_id.rsplit("-", 1)[-1],
        "kind": draft.get("kind"), "view": _prose(draft, "view"),
        **{name: draft.get(name) for name in ("entry_max", "exit_price", "target", "hold_days")},
        "chance": draft.get("chance"), "problems": idea["problems"],
        "back_again": bool(idea["back_again"]), "judges": judges, "decided": bool(decision),
        "decided_on": decision and loop_day(decision["_at"]),
        "put_off": not decision and idea_id in judges_step.get("put_off", ()),
        "blocked": [gate["reason"] for gate in decision["gates"] if not gate["ok"]]
        if decision else [],
        "status": followed["status"] if followed else None,
        "result": followed["result"] if followed else None,
        "approved": approved,
        "approval": _approval(records, now, decision) if approved and not bought else None,
        "late": _late(bought, followed) if bought and followed else None,
        "paid": Decimal(bought["qty"]) * Decimal(bought["price"]) if bought else None,
        "made": _cash(bought) + _cash(sold) if bought and sold else None,
        "lost": bool(sold) and _is_lost(sold)}


def _approval(records, now, decision) -> dict:
    """Until when an approved idea without a trade is still tried, None once that is over, and why
    it was not bought. The hourly checks name it while it waits, and say once that it is over."""
    until, why = run_time(loop_day(decision["_at"]) + DAY), None
    over = f"{decision['coin']} was approved and was not bought. "
    for check in records.all("LOOP_HOUR"):
        if check["_at"] <= decision["_at"]:
            continue
        if decision["idea_id"] in check["waiting"]:
            why = check["waiting"][decision["idea_id"]]
        elif said := [text for text in check["problems"] if text.startswith(over)]:
            return {"until": None, "why": said[0].removeprefix(over)}
    return {"until": until if now < until else None, "why": why}


def _late(bought, followed) -> dict | None:
    """When the money went in and when the idea's own plan did, if the money came later."""
    if not followed["bought_at"]:
        return None
    money, plan = ({"at": datetime.fromisoformat(at), "price": Decimal(price)} for at, price in (
        (bought["at"], bought["price"]), (followed["bought_at"], followed["bought_price"])))
    return {"money": money, "plan": plan} if money["at"] > plan["at"] else None


def _results(records):
    """An idea that was brought back has a result already, from its first decision."""
    again = {idea["idea_id"] for memo in records.all("LOOP_MEMO") for idea in memo["ideas"]
             if idea["back_again"]}
    results = [followed["result"] for followed in records.all("LOOP_FOLLOWED")
               if followed["result"] is not None and followed["idea_id"] not in again]
    return {"count": len(results), "average": fmean(results) if results else None}


def _closed(records, day):
    """The ideas that were sold since yesterday's morning run. One that was closed early because
    the scanner called it broken comes with the scanner's source."""
    fills = records.all("LOOP_FILL")
    bought = {fill["idea_id"]: fill for fill in fills if fill["side"] == "buy"}
    out = []
    for fill in reversed(fills):
        at = datetime.fromisoformat(fill["at"])
        if fill["part"] != "ideas" or fill["side"] != "sell" or at < run_time(day - DAY):
            continue
        first = bought.get(fill["idea_id"])
        broken = _broken(records, first, loop_day(at)) if first else None
        out.append({"coin": fill["coin"], "at": at, "price": Decimal(fill["price"]),
                    "reason": fill["reason"], "lost": _is_lost(fill),
                    "made": _cash(first) + _cash(fill) if first else None,
                    "broken": broken and {name: broken[name] for name in ("condition", "url")}})
    return out


def _broken(records, bought, day) -> dict | None:
    """What the official scanner said when it called this idea broken. The sale can come some days
    later, when the coin had no price."""
    shown = loop_day(datetime.fromisoformat(bought["at"]))
    while shown <= day:
        official = reviews.arms(records, shown)[:1]
        forecast = official and records.get(f"loop:{shown}:forecast:{official[0].name}")
        for row in forecast["open_ideas"] if forecast else ():
            if row["idea_id"] == bought["idea_id"] and row["broken"]:
                return row
        shown += DAY
    return None


# --- Experiments, judges and lessons


def _clean(records, day):
    """How many complete days in a row there are, and the first of the ten that started it all."""
    complete = {_date(done["day"]) for done in records.all("LOOP_DONE") if done["complete"]}
    last, count = day if day in complete else day - DAY, 0
    while last - count * DAY in complete:
        count += 1
    return {"days": count, "first": reviews.first_clean_day(records)}


def _experiments(records, day):
    """The two experiments with forecasts, for the scanner version that is at work."""
    official = [arm.name for arm in reviews.arms(records, day)][:1]
    arms = {"scanner": official[0], "lessons": f"lessons-{official[0].split('-')[1]}"} \
        if official else dict.fromkeys(("scanner", "lessons"))
    out = []
    for name, arm in arms.items():
        held = [record for record in reversed(records.all("LOOP_REVIEW"))
                if record["experiment"] == name]
        own, earlier = ([record for record in held if (record["arm"] == arm) is mine]
                        for mine in (True, False))
        rounds = [record for record in records.all("LOOP_ROUND")
                  if (record["experiment"], record["arm"]) == (name, arm)]
        latest = rounds[-1] if rounds else None
        first = latest and _date(latest["first_day"])
        done = [record for record in own if latest and record["round"] == latest["round"]]
        final = next((record["result"] for record in done if record["result"] != "NOT_YET"), None)
        coming = REVIEW_DAYS[len(done)] if latest and not final and len(done) < len(REVIEW_DAYS) \
            else None
        out.append({
            "name": name, "round": latest and latest["round"], "first_day": first,
            "day": latest and (day - first).days, "review_day": coming,
            "review_date": first + coming * DAY if coming else None, "result": final,
            "follows": final and _follows(records, official[0], name, final), "reviews": own,
            "earlier": earlier[:REVIEWS_SHOWN],
            "earlier_left_out": max(0, len(earlier) - REVIEWS_SHOWN)})
    return out


def _follows(records, official, name, result) -> str | None:
    """What a result leads to (design section 7)."""
    if name == "scanner":
        if result == "FAIL":
            return "New ideas get no money until another scanner takes its place. Its forecasts " \
                "go on."
        return None if reviews.is_grown(records) else (
            f"Once {GROW_MIN_IDEAS} finished ideas have made money, you are asked about larger "
            "ideas.")
    if result == "FAIL":
        return "There are no more lessons for this scanner."
    return "The scanner with lessons is in charge." if official.startswith("lessons") else \
        "You are asked whether the scanner with lessons takes over."


def _judges(records, versions):
    out = []
    for seat, who in JUDGES.items():
        score = standing(records.all("LOOP_PRACTICE_ANSWER"), seat, versions.get(seat, ""))
        state = "not set up" if seat not in versions else "waits for a yes" \
            if _waits(records, seat, versions) else score["result"]
        out.append({"who": who, "state": state,
                    **{name: score[name] for name in ("pairs", "catches", "false_alarms")}})
    return out


def _judge_words(judge) -> str:
    return judge["who"] + {
        "not set up": " is not set up.", "waits for a yes": " is a new version that waits for "
        "your yes.", "FAIL": " failed the mistake test.",
        "GOING": f" has done {judge['pairs']} of {PRACTICE_PAIRS} practice pairs."}[judge["state"]]


def _lessons(records, day):
    made = {record["lesson_id"]: lesson_rules.from_record(record)
            for record in records.all("LOOP_LESSON")}
    grades = {grade["day"]: grade for grade in records.all("LOOP_GRADE")
              if grade["horizon"] == OUTCOME_DAYS and grade["graded"]}

    def so_far(lesson):
        days = [str(lesson.day + n * DAY) for n in range((day - lesson.day).days)]
        return lesson_rules.close([lesson_rules.lesson_day_right(
            lesson, records.get(f"loop:{d}:facts"), grades[d]) for d in days if d in grades])

    ended = records.all("LOOP_LESSON_END")[:-LESSONS_SHOWN - 1:-1]
    return {
        "lessons": [{**_lesson(lesson), "ends": lesson.ends, **so_far(lesson)}
                    for lesson in made.values() if lesson_rules.is_active(lesson, day)],
        "ended_lessons": [{**_lesson(made[end["lesson_id"]]), "ended": _date(end["day"]),
                           **{name: end[name] for name in ("result", "right", "graded")}}
                          for end in ended if end["lesson_id"] in made]}


def _lesson(lesson):
    return {"why": lesson.why, "text": (
        f"Coins in the {lesson.part} third by {lesson_rules.WORDS[lesson.feature]} will "
        f"{lesson.says} the middle coin over the next {OUTCOME_DAYS} days.")}


# --- How things are written -----------------------------------------------------------------------


def _long(day) -> str:
    return f"{day.day} {day:%B %Y}"


def _short(day) -> str:
    return f"{day.day} {day:%b %Y}"


def _when(at, now) -> str:
    """A moment in New York, as people say it."""
    at, today = at.astimezone(NEW_YORK), now.astimezone(NEW_YORK).date()
    day = {today: "today", today - DAY: "yesterday"}.get(at.date(), _long(at.date()))
    return f"{day} at {at:%H:%M}"


def dollars(amount, cents=False) -> str:
    return f"{'\u2212' if amount < 0 else ''}${abs(amount):,.{2 if cents else 0}f}"


def change(amount) -> str:
    return ("+" if amount > 0 else "") + dollars(amount, cents=0 < abs(amount) < 100)


def _made(amount) -> str:
    return f"{'made' if amount >= 0 else 'lost'} {change(abs(amount)).lstrip('+')}"


def price_words(price) -> str:
    """Two decimals, or four digits that say something for a coin worth less than a dollar."""
    if price == 0 or price >= 1:
        return f"${price:,.2f}"
    return f"${price:.{3 - price.adjusted()}f}"


def percent(share, digits=0) -> str:
    return f"{float(share) * 100:.{digits}f}%"


def _count(number, one, many=None) -> str:
    return f"{number:,} {one if number == 1 else many or one + 's'}"


def listed(names) -> str:
    names = list(names)
    return " and ".join(filter(None, (", ".join(names[:-1]), names[-1]))) if names else ""


def coin_name(name) -> str:
    return COIN_WORDS.get(name, name)


def at_risk(result) -> str:
    return f"{'made' if result >= 0 else 'lost'} {abs(result):.2f} for every 1.00 at risk"


def dated(text) -> str:
    """What our code wrote, with its dates and the ids of ideas as people write them."""
    def words(found):
        try:
            day = _long(_date(found[1]))
        except ValueError:  # It can quote an AI, which can write anything.
            return found[0]
        return f"{coin_name(found[2])} of {day}" if found[2] else day

    return re.sub(rf"\b(\d{{4}}-\d\d-\d\d)(?:-({'|'.join(COINS)}))?\b", words, text)


def _plain(text) -> str:
    """What our code said to the scanner, in the owner's words and as a sentence."""
    text = re.sub(rf"\b({'|'.join(FIELD_WORDS)})\b", lambda name: FIELD_WORDS[name[0]], text)
    return f"{text[:1].upper()}{text[1:].rstrip('.')}."


# --- Markup ---------------------------------------------------------------------------------------


class _Html(str):
    """Markup that was made here. Any other text is escaped on its way into a page."""


def _safe(part) -> str:
    if part is None:
        return ""
    if isinstance(part, _Html):
        return part
    if isinstance(part, str):
        return escape(part)
    return "".join(map(_safe, part))


def _tag(name, /, *inside, **attributes) -> _Html:
    marks = "".join(f' {key.rstrip("_").replace("_", "-")}="{escape(str(value))}"'
                    for key, value in attributes.items() if value is not None)
    return _Html(f"<{name}{marks}>{_safe(inside)}{'' if name == 'input' else f'</{name}>'}")


def _p(*inside, **attributes):
    return _tag("p", *inside, **attributes)


def _strong(text):
    return _tag("strong", text)


def _list(items):
    return _tag("ul", [_tag("li", item) for item in items])


def _more(summary, *inside):
    return _tag("details", _tag("summary", summary), *inside)


def _table(head, rows, *, caption=None, adds_up=False):
    """Words in the first column and numbers in the others. ``adds_up``: the last row is a sum."""
    first, *others = head
    return _tag("div", _tag(
        "table", caption and _tag("caption", caption),
        _tag("thead", _tag("tr", _tag("th", first, scope="col"),
                           [_tag("th", name, scope="col", class_="number") for name in others])),
        _tag("tbody", [_tag("tr", _tag("th", row[0], scope="row"),
                            [_tag("td", value, class_="number") for value in row[1:]],
                            class_="sum" if adds_up and row is rows[-1] else None)
                       for row in rows])), class_="table")


def _link(url):
    """A link to a page that an AI named, or its text when it is no web address. Its words are
    the place it leads to: a name before an @ in the address could pretend to be another one."""
    if address(url) is None:
        return str(url)
    return _tag("a", urlsplit(url.strip()).hostname, href=url.strip(), rel="noreferrer noopener")


def _part(title, *inside, name=None):
    return _tag("section", _tag("h2", title), *inside, class_="part", id=name)


# --- The page -------------------------------------------------------------------------------------


def _page(data, status, tokens) -> _Html:
    """The whole page. ``tokens`` holds one form token for each open request."""
    now = data["now"].astimezone(NEW_YORK)
    return _Html("\n").join(map(_safe, (
        _tag("header", _tag("h1", "Learning loop"), _p(
            f"{long_date(now)}, {now:%H:%M} New York time. Paper money only.",
            f" The day of {long_date(data['day'])} runs until {RUN_AT:%H:%M}."
            if data["day"] < now.date() and not data["before_first_day"] else None,
            class_="quiet small")),
        _tag("div", _glance_run(data, status), _glance_money(data), _glance_asks(data),
             class_="glance"),
        _part("Steps today", *_steps_part(data)), _part("Money", *_money_part(data)),
        _part("Waiting for your yes or no", *_asks_part(data, tokens), name="questions"),
        _part("Forecasts", *_forecasts_part(data)), _part("Ideas", *_ideas_part(data)),
        _part("Experiments", *_experiments_part(data)),
        _part("Ideas closed since yesterday morning", *_closed_part(data)),
        _part("Lessons", *_lessons_part(data)), _part("What the AI cost", *_cost_part(data)),
        _tag("form", _tag("button", "Sign out", class_="plain"), method="post",
             action="/signout"))))


def _glance_run(data, status):
    steps, states = data["steps"], [step["state"] for step in data["steps"]]
    missed, left = states.count("missed"), states.count("due") + states.count("later")
    if not status["alive"]:
        wrong, said = True, "No. The timer has stopped, and nothing runs until it is started again."
    elif data["hour"]["late"]:
        wrong, said = True, "Not fully. The hourly check is late."
    elif data["before_first_day"]:
        wrong, said = False, f"Not yet. The first day starts at {RUN_AT:%H:%M}."
    elif missed:
        wrong = True
        said = f"Not fully. {_count(missed, 'step was', 'steps were')} missed today."
    elif not data["days"] and not {"done", "missed"} & set(states):
        wrong, said = False, \
            f"Not yet. The first morning run comes shortly after {RUN_AT:%H:%M}."
    elif left:
        wrong = False
        said = f"No step was missed so far. {_count(left, 'step is', 'steps are')} still to come."
    else:
        wrong, said = False, "Yes. Every step ran today."
    absent = [step["name"] for step in steps if step["state"] == "not set up"]
    yesterday = data["days"][0] if data["days"] else None
    return _tag(
        "section", _tag("h2", "Did it run?"),
        _p(said, class_="answer bad" if wrong else "answer"),
        [_p(problem, class_="bad") for problem in status["problems"]],
        _p("Missed: ", listed(step["name"] for step in steps if step["state"] == "missed"), ".",
           class_="bad") if missed else None,
        _p(_left_out(data["hour"]), class_="bad") if data["hour"]["left_out"] else None,
        _p(f"Not set up yet: {listed(absent)}.") if absent else None,
        yesterday and _p(*_day_words(yesterday, "Yesterday"),
                         class_="bad" if yesterday["state"] == "incomplete" else "quiet"))


def _day_words(day, name):
    """How one earlier day went, in a sentence or two."""
    if day["state"] == "complete":
        return [f"{name}: every step ran."]
    if day["state"] == "not closed":
        return [f"{name}: not closed yet."]
    return [f"{name}: "] + ([f"missed {listed(step['name'] for step in day['missed'])}."]
                            if day["missed"] else []) + (
        [" The separate check found a difference."] if day["differences"] else [])


def _glance_money(data):
    money = data["money"]
    if money is None:
        return _tag("section", _tag("h2", "What does it hold?"),
                    _p("Nothing yet.", class_="answer"),
                    _p("The simulated account opens when the loop first starts."))
    coins = [*(row["coin"] for row in money["steady_coins"]),
             *(row["coin"] for row in money["open_ideas"])]
    share = 1 - money["cash"] / money["value"]
    return _tag(
        "section", _tag("h2", "What does it hold?"),
        _p(f"{dollars(money['value'])}, all in cash" if not coins else
           f"{dollars(money['value'])}, {percent(share, 1)} of it in "
           f"{listed(map(coin_name, coins))}", ".", class_="answer"),
        _p(f"Why the other {percent(1 - share, 1)} is in cash:" if coins else "Why:",
           class_="quiet"),
        _list([*([f"At most {_limit(sum(money['most'].values()))} may ever go into coins."]
                 if coins else []), *money["why_not_full"], money["why_ideas"][0]]))


def _limit(share) -> str:
    return percent(share, 1).replace(".0%", "%")


def _glance_asks(data):
    waiting = len(data["asks"])
    return _tag(
        "section", _tag("h2", "Does it need a yes from you?"),
        _p(f"Yes. {_count(waiting, 'question')} for you.", class_="answer") if waiting else
        _p("No, but the scanner needs a replacement.", class_="answer bad")
        if data["needs_scanner"] else _p("No. Nothing is waiting.", class_="answer"),
        _p(_tag("a", "Read and answer" if waiting else "What to do", href="#questions"))
        if waiting or data["needs_scanner"] else None)


def _steps_part(data):
    groups = (("missed", "Missed"), ("not set up", "Not set up"), ("due", "Due now"),
              ("later", "Later today"), ("done", "Done"), ("not needed", "Not needed today"))
    rows = []
    for state, words in groups:
        steps = [step for step in data["steps"] if step["state"] == state]
        told = [step for step in steps if step["reason"]]
        silent = [step["name"] for step in steps if not step["reason"]]
        if steps:
            rows.append(_tag(
                "div", _tag("dt", words),
                _tag("dd", [_p(_strong(step["name"]), f": {step['reason']}") for step in told],
                     _p(f"{listed(silent)}.") if silent else None),
                class_="bad" if state == "missed" else None))
    if data["before_first_day"]:
        yield _p(f"The first day starts at {RUN_AT:%H:%M}. Until then no step is due.")
    hour = data["hour"]
    checked = f"The latest check was for {_when(hour['at'], data['now'])}." if hour["at"] else \
        "None has run yet."
    rows.append(_tag("div", _tag("dt", "Every hour"), _tag(
        "dd", _p(f"Exits and loss limits. {checked}"),
        _p("The next one is late.", class_="bad") if hour["late"] else None,
        _p(_left_out(hour), class_="bad") if hour["left_out"] else None,
        [_p(f"{_when(note['at'], data['now']).capitalize()}: {dated(note['text'])}")
         for note in hour["notes"]])))
    yield _tag("dl", rows, class_="states")
    if data["differences"]:
        yield _tag("div", _p("The separate check of the grades found a difference:"),
                   _list(map(dated, data["differences"])), class_="alert")
    yield from _days_before(data["days"])


def _left_out(hour) -> str:
    return f"{_count(hour['left_out'], 'hourly check was', 'hourly checks were')} left out in " \
        "the last 24 hours."


def _days_before(days):
    if not days:
        return
    # Yesterday can still be closed.
    bad = [day for n, day in enumerate(days)
           if day["state"] == "incomplete" or n and day["state"] == "not closed"]
    complete = sum(day["state"] == "complete" for day in days)
    yield _tag("h3", f"The {_count(len(days), 'day')} before" if len(days) > 1
               else "The day before")
    yield _p(f"{complete} of {len(days)} ran completely.")
    if bad:
        yield _list([_tag("span", _strong(_long(day["day"])), ": ", _what_went_wrong(day),
                          class_="bad") for day in bad])
    by_hand = [_long(day["day"]) for day in days if day["by_hand"]]
    if by_hand:
        yield _p(f"Started by hand: {listed(by_hand)}.", class_="quiet")


def _what_went_wrong(day) -> str:
    if day["state"] == "not closed":
        return "never closed, so what ran that day is not certain."
    names = {}  # reason -> the steps that were missed for it
    for step in day["missed"]:
        names.setdefault(step["reason"].rstrip("."), []).append(step["name"])
    missed = "; ".join(f"{listed(steps)}{f' ({reason})' if reason else ''}"
                       for reason, steps in names.items())
    return " ".join([*([f"missed {missed}."] if missed else []),
                     *map(dated, day["differences"])])


def _money_part(data):
    money = data["money"]
    if money is None:
        yield _p("There is no account yet.")
        return
    value, most = money["value"], money["most"]
    parts = (("Steady part", "steady"), ("Ideas", "ideas"))
    yield _p("Worth ", _strong(dollars(value)),
             f", priced {_when(money['at'], data['now'])}." if money["at"] else ".",
             f" It {_made(money['today'])} since the morning run."
             if money["today"] is not None else None,
             f" It started with {dollars(money['start_cash'])} on {_long(money['start_day'])}.")
    yield _table(
        ("Where", "Dollars", "Share", "Made so far"),
        [*((words, dollars(money[part]), percent(money[part] / value, 1),
            change(money[f"{part}_gain"])) for words, part in parts),
         ("Cash", dollars(money["cash"]), percent(money["cash"] / value, 1), ""),
         ("Together", dollars(value), "100%", change(value - money["start_cash"]))], adds_up=True)
    yield _p("Made so far counts trading costs, and trades that are still open.",
             class_="quiet small")
    yield _chart(money)
    yield _tag("h3", "Why so much is in cash")
    yield _p(f"At most {_limit(most['steady'])} may go into the steady part and "
             f"{_limit(most['ideas'])} into ideas. The rest always stays in cash.")
    yield _list([*money["why_steady"], *money["why_ideas"]])
    if money["steady_coins"] or money["open_ideas"]:
        yield _tag("h3", "What it holds")
        yield _list([*(_tag("span", _strong(coin_name(row["coin"])),
                            f": {row['qty'].normalize():,.6f}".rstrip("0").rstrip("."),
                            f" {row['coin']} in the steady part.")
                       for row in money["steady_coins"]),
                     *(_held(row) for row in money["open_ideas"])])
    if money["trades"]:
        done = {"buy": "Bought", "sell": "Sold"}
        yield _more("Latest trades", _list([
            (_strong(f"{'Lost' if trade['lost'] else done[trade['side']]} "
                     f"{coin_name(trade['coin'])}"),
             None if trade["lost"] else
             f" for {dollars(trade['dollars'])} at {price_words(trade['price'])}",
             f", {_when(trade['at'], data['now'])}. {dated(trade['reason'])}")
            for trade in money["trades"]]),
            _p(f"{_count(money['trades_left_out'], 'older trade is', 'older trades are')} not "
               "shown.", class_="quiet small") if money["trades_left_out"] else None)


def _held(row):
    exit_price, target = price_of(row["exit"]), price_of(row["target"])
    moved = row["price"] / row["bought_price"] - 1 if row["price"] else None
    return _tag(
        "span", _strong(coin_name(row["coin"])), f": bought for {dollars(row['paid'])} at "
        f"{price_words(row['bought_price'])} on {_long(new_york_date(row['at']))}.",
        f" At 08:00 on {_long(row['price_day'])} it stood at {price_words(row['price'])}, "
        f"{float(moved):+.1%}.".replace("-", "\u2212") if row["price"] else None,
        f" It is sold at {price_words(exit_price)} if it falls, at {price_words(target)} if it "
        "rises"
        if exit_price and target else None,
        f", and on {_long(new_york_date(row['ends']))} at the latest."
        if exit_price and target and row["ends"] else None,
        f" The idea: {row['view']}" if row["view"] else None)


def _chart(money):
    """The value at the end of each day, as a line without scripts. Its words are not inside the
    drawing, so they keep their size on a phone. Resting on a day shows its value."""
    history, start = money["history"], money["start_cash"]
    if len(history) < 2:
        return _p("A line of the value over time starts after two days.", class_="quiet small")
    values = [value for _, value in history]
    low, high = min(*values, start), max(*values, start)
    spread, width = (high - low) or Decimal(1), 1000 / (len(history) - 1)

    def y(value):
        return round(float((high - value) / spread) * 100, 2) if high > low else 50

    points = [(round(n * width, 1), y(value)) for n, value in enumerate(values)]
    drawing = _tag(
        "svg", _tag("path", d=f"M0 {y(start)}H1000", class_="start"),
        _tag("path", d="M" + "L".join(f"{x} {top}" for x, top in points), class_="value"),
        _tag("path", d=f"M{points[-1][0]} {points[-1][1]}h0", class_="last"),
        [_tag("rect", _tag("title", f"{_long(day)}: {dollars(value)}"), y=0, height=100,
              x=round(max(0, (n - .5) * width), 1), width=round(width, 1))
         for n, (day, value) in enumerate(history)],
        viewBox="0 0 1000 100", preserveAspectRatio="none", role="img",
        aria_label=f"Value of the account from {_long(history[0][0])} to {_long(history[-1][0])}: "
                   f"from {dollars(values[0])} to {dollars(values[-1])}, lowest "
                   f"{dollars(min(values))}, highest {dollars(max(values))}.")
    return _tag(
        "figure", _tag("div", _tag("span", dollars(high)), _tag("span", dollars(low)),
                       class_="scale small quiet"), drawing,
        _tag("div", _tag("span", _short(history[0][0])), _tag("span", _short(history[-1][0])),
             class_="ends small quiet"),
        _tag("figcaption", "Value of the account at the end of each day. The dashed line is the "
             f"{dollars(start)} it started with.", class_="key small quiet"), class_="chart")


def _title(what, detail) -> str:
    title = ASK_WORDS[what][0]
    if what == "restart_type":
        return f"{title}: {TYPE_WORDS[detail['kind']]}"
    if what == "new_version":
        return f"{title} of {SEAT_WORDS[detail['seat']].split(',')[0]}"
    return title


def _asks_part(data, tokens):
    if data["needs_scanner"]:
        yield _tag(
            "div", _tag("h3", "The scanner needs a replacement"),
            _p("It failed its forecasting test, so new ideas get no money. Nothing replaces it by "
               "itself. Put another model or effort for the scanner in the settings "
               "(LOOP_SEATS_JSON). The question for your yes then appears here."), class_="alert")
    elif not data["asks"]:
        yield _p("Nothing is waiting.")
    for request in data["asks"]:
        _, yes, no = ASK_WORDS[request["what"]]
        yield _tag(
            "div", _tag("h3", _title(request["what"], request["detail"])), _p(request["question"]),
            _tag("form", _tag("input", type="hidden", name="ask_id", value=request["ask_id"]),
                 _tag("input", type="hidden", name="token", value=tokens[request["ask_id"]]),
                 _tag("div", _tag("button", yes, name="answer", value="yes", class_="main"),
                      _tag("button", no, name="answer", value="no"), class_="buttons"),
                 method="post", action="/answer"), class_="question stack")
    if data["answers"]:
        yield _tag("h3", "Your latest answers")
        yield _list([[_strong(_title(row["what"], row["detail"])), ". ",
                      f"No answer by {_when(row['at'], data['now'])}, which counts as a no."
                      if row["yes"] is None else
                      f"You said {'yes' if row['yes'] else 'no'}, {_when(row['at'], data['now'])}."]
                     for row in data["answers"]])


def _forecasts_part(data):
    if data["scanner_waits"]:
        yield _tag("div", _p(
            "The scanner in the settings is a new version. ",
            "It makes no forecasts until you say yes." if data["scanner_refused"] is None else
            f"You said no to it on {_long(data['scanner_refused'])}. There are no forecasts until "
            "the old version is back in the settings."), class_="alert")
    forecast = data["forecast"]
    if forecast is None:
        yield _p("There is no forecast from today or yesterday.")
    else:
        if forecast["day"] != data["day"]:
            yield _p("Today's forecast is not there. This is the one from yesterday, "
                     f"{_long(forecast['day'])}.")
        yield _p(_strong("The market: "), forecast["market_view"], " ",
                 "The scanner thinks that cash is better now." if forecast["cash_better"] else
                 "The scanner thinks that coins are worth holding now.")
        yield _p(_strong("What changed: "), forecast["what_changed"])
        yield _p(f"The chance that each coin beats the middle coin of the list. {GUESSING:.0%} "
                 "means no view.", class_="quiet")
        rows = [(coin_name(row["coin"]), *map(percent, row["p7"]), percent(row["p1"]))
                for row in forecast["rows"]]
        several = len(forecast["arms"]) > 1
        head = ("Coin", *(f"{OUTCOME_DAYS} days{', ' + arm.lower() if several else ''}"
                          for arm in forecast["arms"]), "1 day")
        yield _tag("div", _table(head, rows[:ENDS_SHOWN], caption="Best chances"),
                   _table(head, rows[-ENDS_SHOWN:], caption="Worst chances"), class_="pair")
        yield _more(f"All {len(rows)} coins", _table(head, rows))
    yield from _scores_part(data["scores"])


def _scores_part(scores):
    yield _tag("h3", "How past forecasts did")
    if scores is None:
        yield _p(f"None is graded yet. The first {OUTCOME_DAYS}-day forecast is graded "
                 f"{OUTCOME_DAYS} days after it was made.")
        return
    next_day, mornings = scores["next_day"], scores["mornings"]
    if scores["rows"]:
        yield _table(("How often right", f"{OUTCOME_DAYS} days", "Mornings"),
                     [(row["name"], percent(row["score"], 1), str(row["mornings"]))
                      for row in scores["rows"]])
        weeks = max(1, mornings // OUTCOME_DAYS)
        yield _p(f"Guessing is right {GUESSING:.0%} of the time. ",
                 f"This is a small sample: {_count(mornings, 'morning')}"
                 if mornings < FEW_MORNINGS else f"These are the latest {mornings} mornings",
                 ". Forecasts of neighbouring mornings cover mostly the same days, so this is "
                 f"about as much as {_count(weeks, 'separate week')}. It proves nothing by itself: "
                 "the experiments below decide.")
    if next_day["mornings"]:
        yield _p(f"The 1-day forecasts were right {percent(next_day['score'], 1)} of the time, "
                 f"over {_count(next_day['mornings'], 'morning')}.")


def _ideas_part(data):
    memo, results = data["memo"], data["results"]
    if memo is None:
        yield _p("No trading memo has been written yet. There is one every Monday, and after "
                 "important days.")
        return
    yield _p(_strong(f"Latest memo, {_long(memo['day'])}: "), memo["view"],
             f" No idea. {memo['no_trade_reason'] or ''}" if not memo["count"] else
             f" It holds {_count(memo['count'], 'idea')}.")
    yield _p(f"Why it was written: {dated(' '.join(memo['reasons']))}", class_="quiet")
    if results["count"]:
        count, average = results["count"], results["average"]
        yield _p(f"{_count(count, 'finished idea')} so far, with or without money. On average "
                 f"{'it' if count == 1 else 'they'} {at_risk(average)}, after costs. ",
                 "That is a small sample and proves nothing." if count < GROW_MIN_IDEAS else
                 "That is not proven either: a small trading profit can take years to prove.")
    for idea in data["ideas"]:
        yield _idea_card(idea, data)
    if data["ideas_left_out"]:
        yield _p(f"{_count(data['ideas_left_out'], 'older idea is', 'older ideas are')} not "
                 "shown.", class_="quiet")


def _idea_card(idea, data):
    kind = TYPE_WORDS.get(idea["kind"], "") if isinstance(idea["kind"], str) else ""
    prices = [price_of(idea[name]) for name in ("entry_max", "exit_price", "target")]
    chance = idea["chance"]
    return _tag(
        "article", _tag("h3", f"{coin_name(idea['coin'])}{': ' + kind if kind else ''}"),
        _p(_long(idea["day"]), ". An earlier idea, brought back after a wait. Its result is not "
           "counted." if idea["back_again"] else ".", class_="quiet small"),
        _p(idea["view"]) if idea["view"] else None,
        _p("The idea was incomplete, so it was not judged and does not count.")
        if idea["problems"] else None,
        [_p(_strong(f"{judge['who']}: "), _judge_said(judge, idea)) for judge in idea["judges"]],
        _p(_strong("What happened: "), _happened(idea, data)) if not idea["problems"] else None,
        _more(
            "Prices and reasons",
            _p(f"Buy at {price_words(prices[0])} or less. Sell at {price_words(prices[1])} if it "
               f"falls, at {price_words(prices[2])} if it rises, or after {idea['hold_days']} "
               "days.")
            if all(prices) else None,
            _p(f"The scanner's own chance of success: {percent(chance)}. The judges do not see "
               "it.") if type(chance) in (int, float) else None,
            _p("What stood in the way when it was approved, on "
               if idea["approved"] else "Why it got no money, as of ",
               f"{_long(idea['decided_on'])}:") if idea["blocked"] else None,
            _list(map(dated, idea["blocked"])) if idea["blocked"] else None,
            _p("What was wrong with it:") if idea["problems"] else None,
            _list(map(_plain, idea["problems"])) if idea["problems"] else None,
            [_judge_reasons(judge) for judge in idea["judges"] if judge["reasons"]]))


def _judge_said(judge, idea):
    if judge["answer"] is None:
        return "Not set up." if not judge["set_up"] else "No answer." if idea["decided"] else \
            "No answer yet."
    chance = f" Its chance of success: {percent(judge['chance'])}." \
        if judge["chance"] is not None else ""
    return f"{judge['answer'].capitalize()}.{_waits_for(judge['wait'])}{chance}"


def _waits_for(wait) -> str:
    if not wait:
        return ""
    kind, value = wait["kind"], wait["value"]
    if kind in ("at_or_below", "at_or_above") and price_of(value):
        return f" It waits for a price {kind.replace('_', ' ')} {price_words(price_of(value))}."
    return f" It waits for {_long(_date(value)) if kind == 'date' else value}."


def _judge_reasons(judge):
    errors = [f"{ERROR_WORDS.get(error['kind'], 'An error')}. {error['explanation']}"
              for error in judge["errors"] or []]
    return [
        _p(_strong(f"{judge['who']}: "), judge["reasons"]),
        _list(("" if yes else "Not found out, which counts like a yes: ")
              + QUESTION_WORDS.get(name, name) for name, yes in judge["not_no"].items())
        if judge["not_no"] else None,
        _p("Errors it found:") if errors else _p("It found no errors."),
        _list(errors) if errors else None,
        _p(f"Evidence that the memo left out: {judge['missing_evidence']}")
        if judge["missing_evidence"] else None]


def _happened(idea, data):
    if not idea["decided"]:
        return "Not decided yet." + (
            " The day's limit for AI spending stopped its judges, so they go on the next morning."
            if idea["put_off"] else "")
    approval, late = idea["approval"], idea["late"]
    money = _not_bought(approval, data["now"]) if approval else \
        "It got no money." if idea["paid"] is None else \
        f"Bought for {dollars(idea['paid'])}." if idea["made"] is None else \
        f"With {dollars(idea['paid'])} in it, the account {_made(idea['made'])}" + (
            ", because Coinbase had no price for its coin any more." if idea["lost"] else ".")
    if late:
        money += f" The money went in later than the plan did: on {_bought(late['money'])}, not " \
            f"on {_bought(late['plan'])}. So the account's result is not that of the plan."
    result = f" The plan {at_risk(idea['result'])}, after costs." \
        if idea["result"] is not None else ""
    return f"{OUTCOME_WORDS.get(idea['status'], idea['status'])}{result} {money}"


def _not_bought(approval, now) -> str:
    why = dated(approval["why"] or "")
    if approval["until"] is None:
        return f"It was approved, but it was not bought. {why}".strip()
    return "It was approved and is not bought yet. " \
        f"{f'The latest hourly check says: {why} ' if why else ''}" \
        f"Code tries every hour until {_when(approval['until'], now)}."


def _bought(trade) -> str:
    at = trade["at"].astimezone(NEW_YORK)
    return f"{_long(at)} at {at:%H:%M} for {price_words(trade['price'])}"


def _experiments_part(data):
    tried, clean = data["tried"], data["clean"]
    if clean["first"] is None:
        yield _p(f"The experiments start after {CLEAN_DAYS} clean days in a row. So far: "
                 f"{min(clean['days'], CLEAN_DAYS)} of {CLEAN_DAYS}.")
    yield _p(f"Tried so far: {_count(tried['versions'], 'version')} of the scanner and "
             f"{_count(tried['rounds'], 'round')} of tests. The more is tried, the more likely "
             "one passes by luck.")
    scanner, lessons = data["experiments"]
    yield _tag("h3", "1. Can the scanner forecast?")
    yield _p(f"Asked: how often is it right about which coins beat the middle coin over "
             f"{OUTCOME_DAYS} days? It has to beat its own forecasts shuffled between similar "
             "coins, and four simple rules.", class_="quiet")
    yield from _experiment(scanner, data)
    yield _tag("h3", "2. Do lessons help?")
    yield _p("Asked: is the scanner that sees the lessons right more often than the one that "
             "does not?", class_="quiet")
    yield _p("Read a pass here with care. Lessons that add nothing pass this test a little more "
             "often than a guessing scanner passes its own: about 1 time in 15 by day 84.",
             class_="quiet")
    if data["not_holding"]:
        yield _tag("div", _p(
            _strong("Gain not holding."), " The old scanner goes on for "
            f"{BACKGROUND_DAYS} days after the one with lessons took over. On those mornings it "
            "has scored higher. Nothing puts the old one back by itself."), class_="alert")
    yield from _experiment(lessons, data)
    if scanner["result"] and lessons["result"]:
        yield _p("Both are decided, so nothing about the scanner is being tested now. Another "
                 "model or effort for it in the settings (LOOP_SEATS_JSON) starts the next test, "
                 "after your yes.")
    yield _tag("h3", "3. Can the judges catch mistakes?")
    yield _p(f"Asked: out of {PRACTICE_PAIRS} pairs of practice memos, does a judge find at least "
             f"{PRACTICE_CATCHES} of the {PRACTICE_PAIRS} planted errors, with false alarms on at "
             f"most {PRACTICE_FALSE_ALARMS} clean memos?", class_="quiet")
    states = {"PASS": "Passed", "FAIL": "Failed", "GOING": "Not finished"}
    yield _table(("Judge", "Pairs done", "Errors found", "False alarms", "Result"), [
        (name, f"{judge['pairs']} of {PRACTICE_PAIRS}", str(judge["catches"]),
         str(judge["false_alarms"]), states.get(judge["state"], judge["state"].capitalize()))
        if judge["state"] != "not set up" else (name, "", "", "", "Not set up")
        for name, judge in zip(("Lead", "Second"), data["judges"], strict=True)])
    lead, second = tried["judges"]
    if lead or second:
        yield _p(f"Tried so far: {_count(lead, 'version')} of the lead judge and {second} of the "
                 "second.")


def _experiment(experiment, data):
    number, day, coming = (experiment[name] for name in ("round", "day", "review_day"))
    if number is None:
        yield _p("Not started.")
    elif experiment["result"]:
        yield _p(_strong(f"{RESULT_WORDS[experiment['result']]}."),
                 f" Round {number} started on {_long(experiment['first_day'])}.",
                 experiment["follows"] and f" {experiment['follows']}")
    else:
        left = (experiment["review_date"] - data["day"]).days if coming else 0
        yield _p(
            _strong("Not proven yet."),
            f" Day {day}{f' of {ROUND_DAYS}' if day <= ROUND_DAYS else ''}, round {number}. ",
            f"The next review is in {_count(left, 'day')}, on {_long(experiment['review_date'])}."
            if left > 0 else f"The review of day {coming} waits until at least {GRADED_SHARE:.0%} "
            "of its mornings are graded." if coming else None)
    if experiment["reviews"]:
        yield _list([_review(record) for record in experiment["reviews"]])
    left_out = experiment["earlier_left_out"]
    if experiment["earlier"]:
        yield _more("Earlier scanners", _list(
            [_review(record, named=True) for record in experiment["earlier"]]),
            _p(f"{_count(left_out, 'older review is', 'older reviews are')} not shown.",
               class_="quiet small") if left_out else None)


def _review(record, named=False):
    """One review in a few sentences, with any lean, also beside a pass. ``named``: which scanner
    it is about, because each one starts at day zero."""
    lessons, score, average = record["experiment"] == "lessons", record["score"], record["average"]
    kind, number = record["arm"].split("-")
    who = f"Version {number}, {ARM_WORDS[kind].lower()}, day" if named else "Day"
    said = [_strong(f"{who} {record['review_day']}, round {record['round']}, "
                    f"{_long(_date(record['day']))}: {RESULT_WORDS[record['result']].lower()}.")]
    if (record["review_day"], record["round"], record["result"]) == (
            REVIEW_DAYS[-1], MAX_ROUNDS, "FAIL") and (record["distance"] or 0) >= 0:
        said.append(" This was the last round, so not proven counts as failed.")
    if score is None or average is None:
        return [*said, " Nothing was graded."]
    said.append(
        f" With lessons it was right {abs(score) * 100:.1f} "
        f"{'more' if score >= 0 else 'fewer'} times in every 100 than without, and "
        f"{abs(average) * 100:.1f} {'more' if average >= 0 else 'fewer'} when shuffled"
        if lessons else
        f" It was right {percent(score, 1)} of the time, and {percent(average, 1)} when "
        "shuffled")
    said.append(f", over {_count(record['mornings'], 'morning')}.")
    if record["distance"] is not None:
        said.append(f" That is {abs(record['distance']):.2f} times the usual swing of luck "
                    f"{'above' if record['distance'] >= 0 else 'below'} the shuffled average. A "
                    f"pass needs {record['limit']:.2f} above it.")
    if record["rivals"]:
        best = max(record["rivals"], key=record["rivals"].get)
        said.append(f" The best simple rule, picking {RULE_WORDS[best]}, was right "
                    f"{percent(record['rivals'][best], 1)} of the time.")
    leans = [f"{RULE_WORDS[rule]} ({percent(share)})" if share > GUESSING else
             f"away from {RULE_WORDS[rule]} ({percent(share)})"
             for rule, share in record["lean"].items()
             if share is not None and abs(share - GUESSING) >= LEAN_SHOWN]
    said.append(f" It leaned toward {listed(leans)}, where {GUESSING:.0%} is no lean. So part of "
                "the score can be that lean and not skill." if leans else
                " It did not lean clearly toward any simple rule.")
    return said


def _closed_part(data):
    if not data["closed"]:
        yield _p("No idea was closed.")
        return
    yield _list([[
        _strong(coin_name(row["coin"])), f", {_when(row['at'], data['now'])}",
        ", without a price. " if row["lost"] else f" at {price_words(row['price'])}. ",
        dated(row["reason"]),
        f" The account {_made(row['made'])}." if row["made"] is not None else None,
        [f" The scanner reported this: {row['broken']['condition']}"
         if row["broken"]["condition"] not in row["reason"] else None, " The scanner's source: ",
         _link(row["broken"]["url"]) if row["broken"]["url"] else "the morning facts", "."]
        if row["broken"] else None] for row in data["closed"]])


def _lessons_part(data):
    yield _p("Predictions from the weekly review. ", _who_sees_them(data), "None is proven: "
             "made-up lessons are also renewed about 4 times in 10.", class_="quiet")
    if not data["lessons"]:
        yield _p("There is no active lesson.")
    else:
        yield _list([[
            _strong(lesson["text"]), " Not proven. ",
            f"Right on {lesson['right']} of {_count(lesson['graded'], 'graded day')}"
            if lesson["graded"] else "No graded day yet",
            f". Ends on {_long(lesson['ends'])}. The reason given: {lesson['why']}"]
            for lesson in data["lessons"]])
    if data["ended_lessons"]:
        yield _more("Lessons that ended", _list([
            f"{lesson['text']} {'Renewed' if lesson['result'] == 'renew' else 'Dropped'} on "
            f"{_long(lesson['ended'])}: right on {lesson['right']} of "
            f"{_count(lesson['graded'], 'graded day')}. Not proven."
            for lesson in data["ended_lessons"]]))


def _who_sees_them(data) -> str:
    test, with_lessons = data["experiments"][1], [
        name.startswith("lessons") for name in data["arms"]]
    if test["result"] == "FAIL":
        return "No scanner sees them any more: the lessons failed their test on " \
            f"{_long(_date(test['reviews'][0]['day']))}, so there are no weekly reviews. "
    if not any(with_lessons):
        return ""
    return "Only one of the two scanners sees them. " if not all(with_lessons) else \
        "The scanner in charge sees them. "


def _cost_part(data):
    yield _table(("AI calls", "Spent", "Limit"), [
        ("Today", dollars(data["cost"]["day"], cents=True), dollars(AI_DAY_USD)),
        (f"{data['day']:%B %Y}", dollars(data["cost"]["month"], cents=True),
         dollars(AI_MONTH_USD))])
    yield _p("Practice memos stop first, then trading memos, and forecasts last. Exits and loss "
             "limits use no AI and never stop. A call that was cut off counts at the most it "
             "could have cost.", class_="quiet small")


# --- The door -------------------------------------------------------------------------------------


class _Door:
    """Signing in and out, and the one-use tokens in the forms. The passphrase itself is not kept
    here. The secret behind the marks is new at every start."""

    def __init__(self, passphrase: str, now: Callable[[], datetime]):
        self._secret, self._now = secrets.token_bytes(32), now
        self._right = self._mark(passphrase)
        self._wrong, self._locked_until = 0, None
        self._ended = set()  # Visits that were signed out.
        self._forms = {}  # token -> (cookie, request id), the oldest first
        self._lock = threading.Lock()

    def _mark(self, text) -> bytes:
        return hmac.new(self._secret, text.encode(), "sha256").hexdigest().encode()

    def locked_until(self) -> datetime | None:
        until = self._locked_until
        return until if until and self._now() < until else None

    def sign_in(self, given: str) -> str | None:
        """A cookie for the right passphrase. None: it was wrong, or the door is locked."""
        with self._lock:
            if self.locked_until():
                return None
            # Marks are compared, so the time this takes says nothing, not even a length.
            if not hmac.compare_digest(self._mark(given), self._right):
                self._wrong += 1
                if self._wrong == WRONG_TRIES:
                    self._wrong, self._locked_until = 0, self._now() + LOCKED
                return None
            self._wrong = 0
        visit = f"{int((self._now() + VISIT).timestamp())}.{secrets.token_urlsafe(16)}"
        return f"{visit}.{self._mark(visit).decode()}"

    def knows(self, cookie: str | None) -> bool:
        visit, _, mark = (cookie or "").rpartition(".")
        return hmac.compare_digest(mark.encode(), self._mark(visit)) \
            and visit not in self._ended and self._now().timestamp() < int(visit.split(".")[0])

    def sign_out(self, cookie: str) -> None:
        self._ended.add(cookie.rpartition(".")[0])

    def token(self, cookie: str, ask_id: str) -> str:
        """For one answer to one request, in the visit that gets it."""
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._forms[token] = cookie, ask_id
            if len(self._forms) > FORMS_KEPT:
                del self._forms[next(iter(self._forms))]
        return token

    def takes(self, token: str, cookie: str, ask_id: str) -> bool:
        """Is this token good for this request? It is used up either way."""
        with self._lock:
            return self._forms.pop(token, None) == (cookie, ask_id)


def _is_local(request) -> bool:
    return request.url.hostname in LOCAL_HOSTS


def _from_here(request) -> bool:
    """Did our own page send this form? Browsers name the page's origin with every form."""
    origin = urlsplit(request.headers.get("origin", ""))
    return bool(origin.netloc) and origin.netloc == request.headers.get("host") \
        and (origin.scheme == "https" or _is_local(request))


async def _form(request: Request) -> dict[str, str]:
    body = b""
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > FORM_BYTES:
                raise HTTPException(413, "This form is too large.")
    except ClientDisconnect:  # Anybody can do that, so it is no error for the log.
        raise HTTPException(400, "This form was not finished.") from None
    try:
        return dict(parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=FORM_FIELDS))
    except ValueError:
        raise HTTPException(400, "This form cannot be read.") from None


# --- The service ----------------------------------------------------------------------------------

SHELL = Path(__file__).with_name("page.html").read_text(encoding="utf-8")
STYLE = SHELL.partition("<style>")[2].partition("</style>")[0]
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'sha256-"
    f"{b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()}'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
    # Other sites are told nothing. With "no-referrer" browsers would also hide the origin of our
    # own forms, which has to be checked.
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000"}


def _shell(main, rehearsal, status_code=200) -> HTMLResponse:
    label = _tag("div", "Rehearsal. Made-up AI answers on past prices. Nothing here is a real "
                 "result.", class_="label", role="note") if rehearsal else ""
    return HTMLResponse(Template(SHELL).substitute(
        title="Learning loop", label=label, main=main), status_code, headers=HEADERS)


def _note(*said) -> _Html:
    return _tag("div", _tag("h1", "Learning loop"), *said, class_="door stack")


def _signin(problem=None) -> _Html:
    return _note(
        _tag("div", _p(problem), class_="alert", role="alert") if problem else None,
        _tag("form", _tag("label", "Passphrase", for_="passphrase"),
             _tag("input", type="password", id="passphrase", name="passphrase", required="",
                  autocomplete="current-password"),
             _tag("button", "Sign in", class_="main"), method="post", action="/signin"))


def create_loop_app(store, settings: LoopSettings, versions: dict[str, str],
                    now: Callable[[], datetime], status: Callable[[], dict]) -> FastAPI:
    """The owner's page as a service. ``versions`` holds ``version_id(...)`` of every seat in the
    settings. ``status()`` says how the timer is: ``{"alive": bool, "problems": [text]}``, with
    problems in words for the owner."""
    door = _Door(settings.owner_passphrase, now) if settings.owner_passphrase else None
    app = FastAPI(title="Learning loop", docs_url=None, redoc_url=None, openapi_url=None)
    started = []  # The first record, once it is there. It never changes.

    def shell(main, status_code=200):
        if not started and (start := store.get("loop:start")):
            started.append(start)
        return _shell(main, bool(started) and started[0]["rehearsal"], status_code)

    def refused(said, status_code):
        return shell(_note(_p(said), _p(_tag("a", "Back to the page", href="/"))), status_code)

    def not_set_up():
        return shell(_note(_p("This page is not set up yet. It needs a passphrase in the private "
                              "settings.")), 503)

    def visit(request):
        """The cookie of a visit that is signed in, or None."""
        cookie = request.cookies.get(COOKIE)
        return cookie if door and door.knows(cookie) else None

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    @app.exception_handler(Exception)
    def broken(request, error):
        """The error itself goes to the log only."""
        return _shell(_note(_p("The page cannot be shown right now. The loop itself may be fine. "
                               "Try again in a minute.")),
                      bool(started) and started[0]["rehearsal"], 500)

    @app.get("/health")
    def health():
        alive = bool(status()["alive"])
        return JSONResponse({"ok": alive}, 200 if alive else 503)

    @app.get("/signin")
    def signin_page(request: Request):
        if door is None:
            return not_set_up()
        return RedirectResponse("/", 303) if visit(request) else shell(_signin())

    @app.post("/signin")
    def signin(request: Request, form: dict = Depends(_form)):  # noqa: B008
        if door is None:
            return not_set_up()
        if not _from_here(request):
            return refused("This did not come from this page. Nothing happened.", 403)
        cookie = door.sign_in(form.get("passphrase", ""))
        until = door.locked_until()
        if until:
            return shell(_signin("Too many wrong tries. Signing in is locked until "
                                 f"{until.astimezone(NEW_YORK):%H:%M} New York time."), 429)
        if cookie is None:
            return shell(_signin("That passphrase is not right."), 401)
        response = RedirectResponse("/", 303)
        response.set_cookie(COOKIE, cookie, max_age=int(VISIT.total_seconds()), httponly=True,
                            samesite="strict", secure=not _is_local(request))
        return response

    @app.post("/signout")
    def signout(request: Request):
        cookie = visit(request)
        if cookie and not _from_here(request):
            return refused("This did not come from this page. Nothing happened.", 403)
        if cookie:
            door.sign_out(cookie)
        response = RedirectResponse("/signin", 303)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/")
    def page(request: Request):
        if door is None:
            return not_set_up()
        cookie = visit(request)
        if cookie is None:
            return RedirectResponse("/signin", 303)
        data = page_data(store, now(), versions)
        return shell(_page(data, status(), {request["ask_id"]: door.token(cookie, request["ask_id"])
                                            for request in data["asks"]}))

    @app.post("/answer")
    def answer(request: Request, form: dict = Depends(_form)):  # noqa: B008
        """The owner's yes or no. It counts from a visit that is signed in, sent by our own page,
        with an unused token for exactly this request while the request is open."""
        if door is None:
            return not_set_up()
        cookie, ask_id = visit(request), form.get("ask_id", "")
        if cookie is None:
            return shell(_signin("Nothing was recorded. Sign in first, then answer again."), 401)
        if not _from_here(request):
            return refused("This did not come from this page. Nothing was recorded.", 403)
        said = {"yes": True, "no": False}.get(form.get("answer"))
        recorded = False
        if door.takes(form.get("token", ""), cookie, ask_id) and said is not None:
            with store.transaction() as tx:
                at = now()
                recorded = ask_id in {ask["ask_id"] for ask in _asks(tx, at, versions)} \
                    and reviews.record_answer(tx, ask_id, said, at)
        if not recorded and any(row["ask_id"] == ask_id for row in store.all("LOOP_ANSWER")):
            return refused("This question has your answer already. This changed nothing.", 409)
        if not recorded:
            return refused("Nothing was recorded. The page was old, or the question is closed. "
                           "Open the page again to see what is still waiting.", 409)
        return RedirectResponse("/#questions", 303)

    return app
