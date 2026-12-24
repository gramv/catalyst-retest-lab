"""What counts as proof, and what needs the owner's yes (design sections 6, 7, 8, 13, 15 and 16).

Everything here is worked out from the append-only records, every time. Nothing is remembered
between calls, so the same records always give the same answer and nothing can be taken back.

Every function takes the store, or a transaction that the caller already has open: inside
``store.transaction()`` hand in the transaction, because the ledger's lock is held by it. Each
change of state is one transaction with a fixed key, so a crash or a second call changes nothing.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import fmean

from catalyst_lab.loop.days import NEW_YORK, loop_day
from catalyst_lab.loop.gates import JUDGES
from catalyst_lab.loop.practice import standing
from catalyst_lab.loop.rules import (
    ASK_AGAIN_DAYS,
    ASK_DAYS,
    BACKGROUND_DAYS,
    CLEAN_DAYS,
    CLEAN_UNTOUCHED,
    GRADED_SHARE,
    GROW_MIN_IDEAS,
    GROWN_TIMES,
    HOLDING_MIN_DAYS,
    IDEA_RISK,
    IDEA_SIZE,
    IDEA_TYPES,
    MAX_OPEN,
    MAX_ROUNDS,
    OUTCOME_DAYS,
    PRACTICE_PAIRS,
    PRACTICE_WEEKDAYS,
    REVIEW_DAYS,
    STEADY_STOP,
)
from catalyst_lab.loop.skill_test import (
    Morning,
    judge_lessons,
    judge_scanner,
    make_groups,
    rival_sides,
    side,
)

DAY = timedelta(days=1)


@dataclass(frozen=True)
class Arm:
    name: str  # "plain-<n>" or "lessons-<n>", n counting the scanner's approved versions.
    version: str
    lessons: bool  # Does it see the active lessons?
    role: str  # "official", "challenger" or "background"


class _View:
    """The records as one call sees them: each kind is read once."""

    def __init__(self, tx):
        self._tx, self._seen = tx, {}
        self.get, self.last = tx.get, tx.last

    def all(self, kind):
        if kind not in self._seen:
            self._seen[kind] = self._tx.all(kind)
        return self._seen[kind]

    def put(self, kind, key, body, at):
        self._seen.pop(kind, None)
        return self._tx.put(kind, key, body, at)


@contextmanager
def _view(store):
    if isinstance(store, _View):
        yield store
    elif hasattr(store, "transaction"):
        with store.transaction() as tx:
            yield _View(tx)
    else:
        yield _View(store)


# --- Requests to the owner ----------------------------------------------------------------------


def ask(store, what: str, detail: dict, question: str, now: datetime) -> str:
    """The id of the owner's request for this one change. A new one opens when it was never asked,
    when the last request ran out, or some weeks after a clear no; never after a yes."""
    with _view(store) as view:
        same = [(request, answer) for request, answer in _asked(view)
                if (request["what"], request["detail"]) == (what, detail)]
        if same and not _ask_again(*same[-1], now):
            return same[-1][0]["ask_id"]
        ask_id = ":".join([what, *map(str, detail.values()), str(len(same) + 1)])
        view.put("LOOP_ASK", f"loop:ask:{ask_id}", {
            "ask_id": ask_id, "what": what, "detail": detail, "question": question,
            "expires": now + ASK_DAYS * DAY}, now)
        return ask_id


def _ask_again(request, answer, now):
    if answer is None:
        return not _open(request, now)
    return not answer["yes"] and now >= answer["_at"] + ASK_AGAIN_DAYS * DAY


def _open(request, now):
    return now < datetime.fromisoformat(request["expires"])


def _asked(view):
    """Every request so far, with the owner's answer to it or None."""
    answers = {answer["ask_id"]: answer for answer in view.all("LOOP_ANSWER")}
    return [(request, answers.get(request["ask_id"])) for request in view.all("LOOP_ASK")]


def open_asks(store, now: datetime) -> list[dict]:
    """The requests that wait for a yes or no."""
    with _view(store) as view:
        return [request for request, answer in _asked(view)
                if answer is None and _open(request, now) and _stands(view, request, now)]


def _stands(view, request, now) -> bool:
    """Is there still a reason for this request? The seat or scanner that it names may have a newer
    version by now, and the ideas may have lost what growing was asked for."""
    what, detail = request["what"], request["detail"]
    latest, today = _latest(view, detail.get("seat", "scanner")), loop_day(now)
    if latest is None:
        return True
    if what == "new_version":
        return detail["number"] > latest["n"]
    if what == "lessons_take_over":
        return detail["arm"] in _names(latest["n"])
    if what == "grow":
        return detail == _growth(view, today) and bool(_growth_results(view, today))
    return True  # A pause outlives the scanner.


def record_answer(store, ask_id: str, yes: bool, now: datetime) -> bool:
    """Record the owner's own answer. False, and no change, when that request is not one of
    ``open_asks``: unknown, answered, out of time or without its reason. Only the signed-in page
    may call this."""
    if not isinstance(yes, bool):
        raise TypeError("An answer is True or False")
    with _view(store) as view:
        if ask_id not in {request["ask_id"] for request in open_asks(view, now)}:
            return False
        return view.put("LOOP_ANSWER", f"loop:ask:{ask_id}:answer",
                        {"ask_id": ask_id, "yes": yes}, now)


def approved(store, what: str, detail: dict) -> bool:
    """Did the owner say yes to exactly this change?"""
    return _yes(store, what, detail) is not None


def _yes(store, what, detail) -> dict | None:
    with _view(store) as view:
        return next((answer for request, answer in _asked(view) if answer and answer["yes"]
                     and (request["what"], request["detail"]) == (what, detail)), None)


# --- Versions -----------------------------------------------------------------------------------


def note_versions(store, versions: dict[str, str], day: date, now: datetime) -> None:
    """Record the version each seat has in the settings. The first one a seat ever has is the
    owner's own act of setting it up. Any other one waits for a yes, also when the seat goes back
    to a version it had before: that yes was for another change."""
    with _view(store) as view:
        for seat, version in versions.items():
            earlier = [record for record in view.all("LOOP_SEAT") if record["seat"] == seat]
            if earlier and earlier[-1]["version"] == version:
                continue
            number = len(earlier) + 1
            change = {"seat": seat, "number": number, "version": version}
            if earlier and not approved(view, "new_version", change):
                ask(view, "new_version", change,
                    _version_question(view, seat, version, day, now), now)
                continue
            view.put("LOOP_SEAT", f"loop:seat:{seat}:{number}", {
                "seat": seat, "version": version, "n": number,
                "how": "yes" if earlier else "first", "day": day}, now)


def version_approved(store, seat: str, version: str) -> bool:
    with _view(store) as view:
        latest = _latest(view, seat)
        return latest is not None and latest["version"] == version


def _latest(view, seat, day=date.max) -> dict | None:
    """The version a seat had on ``day``: the last one recorded by then."""
    return next((record for record in reversed(view.all("LOOP_SEAT"))
                 if record["seat"] == seat and _date(record["day"]) <= day), None)


# --- The scanners -------------------------------------------------------------------------------


def arms(store, day: date) -> list[Arm]:
    """The scanners that forecast on ``day``, the official one first. A yes to a takeover and a
    failed review count from the next morning, so a day never changes scanners halfway.

    Only recorded versions are known here. A version in the settings that is still waiting for a
    yes is refused by the desk, which asks ``version_approved``.
    """
    with _view(store) as view:
        seat = _latest(view, "scanner", day)
        if seat is None:
            return []
        plain, lessons = _names(seat["n"])
        takeover = _takeover_day(view, lessons)
        if takeover and day >= takeover:
            out = [Arm(lessons, seat["version"], True, "official")]
            if day < takeover + BACKGROUND_DAYS * DAY:
                out.append(Arm(plain, seat["version"], False, "background"))
            return out
        out = [Arm(plain, seat["version"], False, "official")]
        failed = _final(view, "lessons", lessons, "FAIL")
        if _had_a_lesson(view, _date(seat["day"]), day) and not (
                failed and _date(failed["day"]) < day):
            out.append(Arm(lessons, seat["version"], True, "challenger"))
        return out


def lessons_on(store) -> bool:
    """False once the lessons experiment has failed for this version of the scanner."""
    with _view(store) as view:
        seat = _latest(view, "scanner")
        return seat is None or not _final(view, "lessons", _names(seat["n"])[1], "FAIL")


def _names(number) -> tuple[str, str]:
    return f"plain-{number}", f"lessons-{number}"


def _had_a_lesson(view, first: date, last: date) -> bool:
    """Was a lesson active on any morning from ``first`` to ``last``?"""
    return any(_date(lesson["day"]) <= last and first < _date(lesson["ends"])
               for lesson in view.all("LOOP_LESSON"))


def _takeover_day(view, arm) -> date | None:
    """The first morning after the owner's yes to this scanner taking over."""
    yes = _yes(view, "lessons_take_over", {"arm": arm})
    return loop_day(yes["_at"]) + DAY if yes else None


def not_holding(store, day: date) -> bool:
    """After a takeover: did the old scanner score higher on the background mornings that are
    graded for both? False while there are too few of them to say."""
    with _view(store) as view:
        seat = _latest(view, "scanner", day)
        old, new = _names(seat["n"]) if seat else (None, None)
        takeover = _takeover_day(view, new)
        if takeover is None:
            return False
        before, after = _both_scores(
            view, old, new, takeover, min(day, takeover + (BACKGROUND_DAYS - 1) * DAY))
        return len(before) >= HOLDING_MIN_DAYS and fmean(before) > fmean(after)


def _both_scores(view, old, new, first, last) -> tuple[list[float], list[float]]:
    """The scores of two scanners on the mornings that are graded for both."""
    scores = {(grade["arm"], grade["day"]): grade["score"] for grade in _grades(view)
              if first <= _date(grade["day"]) <= last}
    days = [day for arm, day in scores if arm == old and (new, day) in scores]
    return [scores[old, day] for day in days], [scores[new, day] for day in days]


# --- Rounds and reviews -------------------------------------------------------------------------


def first_clean_day(store) -> date | None:
    """The first day of the earliest ten days in a row that all finished complete, with at least
    nine of them started by the timer. No round starts before it."""
    with _view(store) as view:
        done = {_date(record["day"]): record for record in view.all("LOOP_DONE")
                if record["complete"]}
        for first in sorted(done):
            run = [done.get(first + n * DAY) for n in range(CLEAN_DAYS)]
            if all(run) and sum(
                    record["started_by"] == "timer" for record in run) >= CLEAN_UNTOUCHED:
                return first
        return None


def start_rounds(store, day: date, now: datetime) -> None:
    """Record the first round of every experiment that may start. It counts from the first clean
    day, or from the first forecast of its own scanner if that came later. A scanner that took
    over starts again on the day it did. A second round is started by ``run_review``."""
    with _view(store) as view:
        started = {(r["experiment"], r["arm"]) for r in view.all("LOOP_ROUND")}
        waiting = [each for each in _experiments(view, day) if each[:2] not in started]
        clean = first_clean_day(view) if waiting else None
        if clean is None:
            return
        for experiment, arm, against in waiting:
            since = max(clean, _takeover_day(view, arm) or clean)
            mornings = sorted(_key_day(record) for record in view.all("LOOP_FORECAST")
                              if record["arm"] == arm and since <= _key_day(record) <= day)
            first = next((morning for morning in mornings if _sheet(view, morning)), None)
            if first:
                _start_round(view, experiment, arm, against, 1, first, now)


def _experiments(view, day) -> list[tuple[str, str, str | None]]:
    """The experiments that are open to these scanners: name, scanner, and its rival if any."""
    names = {arm.role: arm.name for arm in arms(view, day)}
    out = [("scanner", names["official"], None)] if names else []
    if "challenger" in names:
        out.append(("lessons", names["challenger"], names["official"]))
    return out


def _start_round(view, experiment, arm, against, number, first_day, now):
    coins = _sheet(view, first_day)["coins"]
    view.put("LOOP_ROUND", f"loop:round:{experiment}:{arm}:{number}", {
        "experiment": experiment, "arm": arm, "against": against, "round": number,
        "first_day": first_day, "groups": make_groups(
            {coin: row["vol90"] for coin, row in coins.items()},
            {coin: row["dvol30"] for coin, row in coins.items()})}, now)


def due_reviews(store, day: date) -> list[dict]:
    """The reviews to run today, at most the next one of each experiment. Nothing is due without
    today's morning sheet, because a second round would need its groups."""
    with _view(store) as view:
        if _sheet(view, day) is None:
            return []
        due = []
        for experiment, arm, against in _experiments(view, day):
            rounds = [r for r in view.all("LOOP_ROUND")
                      if (r["experiment"], r["arm"]) == (experiment, arm)]
            if not rounds:
                continue
            done = [r for r in view.all("LOOP_REVIEW") if (r["experiment"], r["arm"], r["round"])
                    == (experiment, arm, rounds[-1]["round"])]
            if len(done) == len(REVIEW_DAYS) or any(r["result"] != "NOT_YET" for r in done):
                continue
            review_day = REVIEW_DAYS[len(done)]
            if _mornings(view, rounds[-1], review_day, day):
                due.append({"experiment": experiment, "arm": arm, "against": against,
                            "round": rounds[-1]["round"], "review_day": review_day})
        return due


def run_review(store, due: dict, day: date, now: datetime) -> dict:
    """Run one of ``due_reviews`` and record it, once. The last review of the last round ends in a
    pass or a fail. The last one of an earlier round, without either, starts the next round today.
    The shuffles take seconds, so do not call this inside a transaction."""
    name, review_day = f"{due['experiment']}:{due['arm']}:{due['round']}", due["review_day"]
    key = f"loop:review:{name}:{review_day}"
    with _view(store) as view:
        done = view.get(key)
        if done:
            return done
        this_round = view.get(f"loop:round:{name}")
        mornings = _mornings(view, this_round, review_day, day)
    if mornings is None:
        raise ValueError(f"The review {name}:{review_day} is not due")

    judge = judge_lessons if this_round["against"] else judge_scanner
    found = judge(*mornings, this_round["groups"], review_day, f"{name}:{review_day}")
    undecided = review_day == REVIEW_DAYS[-1] and found["result"] == "NOT_YET"
    next_round = undecided and due["round"] < MAX_ROUNDS
    if undecided and not next_round:
        found["result"] = "FAIL"
    with _view(store) as view:
        new = view.put("LOOP_REVIEW", key, {
            "experiment": due["experiment"], "arm": due["arm"], "round": due["round"],
            "review_day": review_day, "day": day, **found}, now)
        if new and next_round:
            _start_round(view, due["experiment"], due["arm"], this_round["against"],
                         due["round"] + 1, day, now)
        return view.get(key)


def _mornings(view, this_round, review_day, day) -> list[list[Morning]] | None:
    """The graded mornings that a review on ``day`` uses, one list for each scanner it compares,
    or None while the review is not due.

    On time, those are the round's mornings whose outcome was known the day before: the first 21
    for day 28. Every day of waiting lets one more in. A morning counts only when every scanner
    compared has a graded forecast.
    """
    first = _date(this_round["first_day"])
    if (day - first).days < review_day:
        return None
    names = [name for name in (this_round["arm"], this_round["against"]) if name]
    sheets = {sheet["day"]: sheet for sheet in view.all("LOOP_FACTS")}
    forecasts = {(record["arm"], str(_key_day(record))): record["forecasts"]
                 for record in view.all("LOOP_FORECAST")}
    grades = {(grade["arm"], grade["day"]): grade for grade in _grades(view)}
    days = [str(first + n * DAY) for n in range((day - first).days - OUTCOME_DAYS)]
    graded = [d for d in days if d in sheets and all(
        (name, d) in forecasts and (name, d) in grades for name in names)]
    if len(graded) < GRADED_SHARE * (review_day - OUTCOME_DAYS):
        return None
    return [[_morning(d, forecasts[name, d], grades[name, d], sheets[d]) for d in graded]
            for name in names]


def _morning(day, forecasts, grade, sheet) -> Morning:
    moves = {coin: row["move"] for coin, row in grade["coins"].items()}
    known = {coin: move for coin, move in moves.items() if move is not None}
    return Morning(_date(day), side({coin: chances["p7"] for coin, chances in forecasts.items()}),
                   {**dict.fromkeys(moves), **side(known)}, rival_sides(sheet))


def _grades(view) -> list[dict]:
    """The grades that the experiments count: the longer period, with at least one coin known."""
    return [grade for grade in view.all("LOOP_GRADE")
            if grade["horizon"] == OUTCOME_DAYS and grade["graded"]]


def _final(view, experiment, arm, result) -> dict | None:
    """The review that ended this scanner's experiment with ``result``, if one did."""
    return next((review for review in view.all("LOOP_REVIEW") if (
        review["experiment"], review["arm"], review["result"]) == (experiment, arm, result)), None)


# --- Pauses and money ---------------------------------------------------------------------------


def add_pause(store, scope: str, reason: str, now: datetime) -> None:
    """Pause ``steady``, ``ideas`` or ``type:<kind>`` and ask the owner about restarting it.
    ``reason`` is a sentence the owner reads. Nothing happens if it is paused already."""
    with _view(store) as view:
        number = 1 + sum(pause["scope"] == scope for pause in view.all("LOOP_PAUSE"))
        _restart(scope, number)  # Refuses a scope that nobody could restart.
        if scope in _paused(view):
            return
        view.put("LOOP_PAUSE", f"loop:pause:{scope}:{number}",
                 {"scope": scope, "reason": reason, "n": number}, now)
        _ask_restarts(view, now)


def pauses(store) -> dict[str, str]:
    """What is paused now, and why. ``scanner`` is there while the official scanner's experiment
    has failed: that stops money for new ideas until another scanner takes its place."""
    with _view(store) as view:
        out = {scope: pause["reason"] for scope, pause in _paused(view).items()}
        official = arms(view, _latest_morning(view))[:1]
        if official and _final(view, "scanner", official[0].name, "FAIL"):
            out["scanner"] = (
                "The scanner failed its forecasting test, so new ideas get no paper money until "
                "you approve a replacement. Its forecasts go on. To replace it, give the scanner "
                "another AI model or effort in LOOP_SEATS_JSON. The question for your yes then "
                "appears on this page.")
        return out


def _latest_morning(view) -> date:
    """Today, for a question without a clock: the latest morning on record."""
    latest = view.last("LOOP_FACTS")
    return _date(latest["day"]) if latest else date.max


def _paused(view) -> dict[str, dict]:
    """The pauses that the owner has not ended, by scope."""
    latest = {pause["scope"]: pause for pause in view.all("LOOP_PAUSE")}
    return {scope: pause for scope, pause in latest.items()
            if not approved(view, *_restart(scope, pause["n"]))}


def _restart(scope, number) -> tuple[str, dict]:
    """The change that ends one pause. A yes to it says nothing about a later pause."""
    if scope in ("steady", "ideas"):
        return f"restart_{scope}", {"pause": number}
    kind = scope.removeprefix("type:")
    if scope == kind or kind not in IDEA_TYPES:
        raise ValueError(f"Nothing called {scope!r} can be paused")
    return "restart_type", {"kind": kind, "pause": number}


def _ask_restarts(view, now):
    for scope, pause in _paused(view).items():
        ask(view, *_restart(scope, pause["n"]), _restart_question(scope, pause["reason"], now),
            now)


def restarted_at(store, scope: str) -> datetime | None:
    """When the owner last restarted this: its count of losses starts again there."""
    with _view(store) as view:
        ended = [_yes(view, *_restart(scope, pause["n"])) for pause in view.all("LOOP_PAUSE")
                 if pause["scope"] == scope]
        return max((yes["_at"] for yes in ended if yes), default=None)


def money_problem(store, kind: str) -> str | None:
    """Why an idea of this type gets no money now, in words for the owner."""
    paused = pauses(store)
    return next((paused[scope] for scope in ("scanner", "ideas", f"type:{kind}")
                 if scope in paused), None)


def judges_passed(store, versions: dict[str, str]) -> bool:
    """Have both judges, in the versions they have now, passed the mistake test?"""
    with _view(store) as view:
        answers = view.all("LOOP_PRACTICE_ANSWER")
    return all(seat in versions and standing(answers, seat, versions[seat])["result"] == "PASS"
               for seat in JUDGES)


def is_grown(store) -> bool:
    """Did the owner say yes to larger ideas for the scanner in charge? A new version, and one with
    lessons that takes over, has not passed its own test yet, so it starts at the normal size."""
    with _view(store) as view:
        change = _growth(view, _latest_morning(view))
        return change is not None and approved(view, "grow", change)


def _growth(view, day) -> dict | None:
    """The change that growing would be on ``day``: larger ideas for that day's official scanner.
    ``arm`` is there only when it is the one with lessons."""
    official = arms(view, day)[:1]
    if not official:
        return None
    change = {"scanner": _latest(view, "scanner", day)["n"]}
    return {**change, "arm": official[0].name} if official[0].lessons else change


def raise_asks(store, day: date, now: datetime) -> None:
    """Open every request that the records call for today, except for new versions: those come
    from the settings, through ``note_versions``."""
    with _view(store) as view:
        _ask_restarts(view, now)
        names = {arm.role: arm.name for arm in arms(view, day)}
        if not names:
            return
        better = _final(view, "lessons", names.get("challenger"), "PASS")
        if better:
            since = _both_scores(view, names["official"], better["arm"],
                                 _date(better["day"]) - OUTCOME_DAYS * DAY, day)
            ask(view, "lessons_take_over", {"arm": better["arm"]},
                _takeover_question(view, better, since, now), now)
        results = _growth_results(view, day)
        if results:
            versions = {seat["seat"]: seat["version"] for seat in view.all("LOOP_SEAT")}
            ask(view, "grow", _growth(view, day),
                _grow_question(results, judges_passed(view, versions), now), now)


def _growth_results(view, day) -> list[float]:
    """The results of the finished ideas, when they are a reason to ask about growing: the official
    scanner passed its test, new ideas are not paused, and there are enough, which made money."""
    official = arms(view, day)[:1]
    if not official or "ideas" in _paused(view) or not _final(
            view, "scanner", official[0].name, "PASS"):
        return []
    results = _counted_results(view, official[0].name)
    return results if len(results) >= GROW_MIN_IDEAS and fmean(results) > 0 else []


def _counted_results(view, arm) -> list[float]:
    """The results of the finished ideas that this scanner wrote, funded or not. Another scanner's
    ideas prove nothing about this one, and an idea that was brought back already has a result,
    from its first decision."""
    own = {idea["idea_id"] for memo in view.all("LOOP_MEMO") if memo["arm"] == arm
           for idea in memo["ideas"] if not idea["back_again"]}
    return [followed["result"] for followed in view.all("LOOP_FOLLOWED")
            if followed["idea_id"] in own and followed["result"] is not None]


# --- What the owner reads -----------------------------------------------------------------------

SEAT_WORDS = {
    "scanner": "the scanner, which makes the forecasts and writes the trading memos,",
    "judge_lead": "the lead judge", "judge_second": "the second judge",
    "writer": "the writer of the practice memos"}
TYPE_WORDS = {
    "strength": "strength continuing", "event": "news or a scheduled event",
    "pressure": "sellers under pressure", "mispriced": "mispriced against similar coins"}


def _version_question(view, seat, version, day, now):
    yes, no = "A yes puts it to work.", "A no keeps it out."
    back = "until the old version is put back."
    if seat == "scanner":
        yes += " Its forecasting test then starts from day zero, with and without lessons."
        if "scanner" in pauses(view):
            yes += " The old scanner failed its test, which stopped the money for new ideas. A "\
                   "yes ends that stop too."
        if is_grown(view):
            yes += f" New ideas go back to {_percent(IDEA_SIZE)} of the account each, because "\
                   "the new scanner has proved nothing yet."
        no += f" There are then no forecasts and no trading memos {back}"
    elif seat in JUDGES:
        weeks = PRACTICE_PAIRS // len(PRACTICE_WEEKDAYS)
        yes += {
            "GOING": " It must then pass the mistake test before any new idea gets paper money. "
                     f"That takes about {weeks} weeks.",
            "PASS": " It has already passed the mistake test, so new ideas can get paper money at "
                    "once, if the other judge has passed too.",
            "FAIL": " It has already failed the mistake test, so no new idea gets paper money "
                    "while it is there.",
        }[standing(view.all("LOOP_PRACTICE_ANSWER"), seat, version)["result"]]
        no += f" Ideas are then not judged, and none gets paper money, {back}"
    else:
        no += f" No new practice memos are then written {back}"
    return " ".join([
        f"On {_words(day)} {SEAT_WORDS[seat]} had a different AI model or new instructions. That "
        "makes it a new version, and it does nothing until you say yes.",
        yes, no, _ends(now)])


def _restart_question(scope, reason, now):
    if scope == "steady":
        stopped = "The steady part is paused and holds only cash."
        yes = ("A yes lets it buy Bitcoin and Ether again by its fixed rule. Its "
               f"{_percent(STEADY_STOP)} protection then counts from that moment.")
        no = "A no keeps it in cash."
    elif scope == "ideas":
        stopped = "New ideas get no paper money for now."
        yes = "A yes lets them get it again. The count of losses then starts from zero."
        no = "A no keeps the money away. Forecasts, judging and grading go on either way."
    else:
        words = TYPE_WORDS[scope.removeprefix("type:")]
        stopped = f"New ideas of the type \"{words}\" get no paper money for now."
        yes = "A yes lets them get it again. The count of their results then starts from zero."
        no = "A no keeps the money away. They are still judged and graded either way."
    return " ".join([stopped, reason, yes, no, _ends(now)])


def _takeover_question(view, review, since, now):
    more = f"{review['score'] * 100:.1f}"
    old, new = since  # The scores on the mornings that the test did not use.
    known = len(old) >= HOLDING_MIN_DAYS
    return " ".join([
        "The scanner that reads the weekly lessons passed its test against the one that does not, "
        f"on {_words(_date(review['day']))}. "
        f"It was right about {more} more times in every 100, over {review['mornings']} mornings. "
        "This can also mean that the lessons only moved it toward one kind of coin. The page "
        "shows any such lean.",
        *([f"On the {len(old)} mornings graded since then, it was right {fmean(new) * 100:.1f} "
           f"times in every 100, and the present scanner {fmean(old) * 100:.1f} times."]
          if known else []),
        *(["The gain has not held since then."] if known and fmean(old) > fmean(new) else []),
        "A yes puts it in charge from the next morning. It then writes the trading memos, and its "
        "own forecasting test starts from day zero. The present scanner goes on forecasting for "
        f"{BACKGROUND_DAYS} days, and the page says so if it does better. A yes cannot be undone: "
        "the present scanner could then only come back as a new version, from day zero.",
        *([f"New ideas go back to {_percent(IDEA_SIZE)} of the account each, until the scanner in "
           "charge has passed a test of its own and you say yes to larger ideas again."]
          if is_grown(view) else []),
        *(["The present scanner failed its own test, which stopped the money for new ideas. A yes "
           "ends that stop too."] if "scanner" in pauses(view) else []),
        "A no keeps the present scanner in charge.", _ends(now)])


def _grow_question(results, tested, now):
    size, risk = IDEA_SIZE, IDEA_RISK
    return " ".join([
        f"The scanner passed its forecasting test, and its {len(results)} finished ideas made "
        f"{fmean(results):.2f} for every 1.00 at risk on average, after costs. That counts ideas "
        "that got no money too.",
        f"A yes raises each new idea from {_percent(size)} to {_percent(size * GROWN_TIMES)} of "
        f"the account, and what one idea may lose from {_percent(risk)} to "
        f"{_percent(risk * GROWN_TIMES)}. With {MAX_OPEN} ideas open, that is up to "
        f"{_percent(size * GROWN_TIMES * MAX_OPEN)} of the account instead of "
        f"{_percent(size * MAX_OPEN)}.",
        *([] if tested else [
            "Both judges have to pass the mistake test before any idea gets paper money. That has "
            "not happened yet, so for now a yes changes nothing."]),
        "A no keeps the present size. Skill in forecasting does not prove that the trades will "
        "go on making money.", _ends(now)])


def _ends(now):
    end = (now + ASK_DAYS * DAY).astimezone(NEW_YORK)
    return (f"This question ends on {_words(end)} at {end:%H:%M} New York time. No answer by then "
            "counts as a no.")


def _words(day):
    return f"{day.day} {day:%B %Y}"


def _percent(share):
    return f"{float(share) * 100:g}%"


# --- Small helpers ------------------------------------------------------------------------------


def _date(text) -> date:
    return date.fromisoformat(text)


def _key_day(record) -> date:
    """The loop day in a record's key, ``loop:<day>:...``. A forecast has no field for it."""
    return _date(record["_key"].split(":")[1])


def _sheet(view, day) -> dict | None:
    return view.get(f"loop:{day}:facts")
