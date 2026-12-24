"""The loop as a whole: every hour's check, and the morning's steps in order (design section 12).

``STEPS`` is the day. ``_Day`` reads from the records how far a day has come, ``Loop`` does what is
due, and the page shows the same states. Whether a step is done is never kept in memory: it is done
when its record ``loop:<day>:<step>`` exists. So the process can stop anywhere and start again, and
two passes at once do no harm. AI calls and price reads run outside any transaction. Then one
transaction writes all that a step led to, together with the step's own record.
"""

import calendar as weekdays
import threading
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cached_property

from catalyst_lab.loop.days import (
    HOUR,
    NEW_YORK,
    REFERENCE_AT,
    RUN_AT,
    first_day,
    hour_floor,
    loop_day,
    reference_time,
    run_time,
)
from catalyst_lab.loop.desk import Blocked, Desk, last_failure
from catalyst_lab.loop.facts import build_facts
from catalyst_lab.loop.gates import JUDGES, GateInputs, check_gates, expected_gain
from catalyst_lab.loop.grading import grade
from catalyst_lab.loop.judging import answer, ask_judge, packet, render, result
from catalyst_lab.loop.lessons import (
    accept,
    ask_review,
    close,
    from_record,
    is_active,
    lesson_day_right,
    renewed,
    shown,
    to_record,
)
from catalyst_lab.loop.market import Market, MarketDown
from catalyst_lab.loop.memo import ask_memo, memo_reasons, to_idea
from catalyst_lab.loop.model import StepState, Verdict
from catalyst_lab.loop.practice import answer_record, next_days, next_pair, write_pair
from catalyst_lab.loop.recheck import recheck
from catalyst_lab.loop.reviews import (
    arms,
    due_reviews,
    judges_passed,
    lessons_on,
    money_problem,
    note_versions,
    raise_asks,
    run_review,
    start_rounds,
    version_approved,
)
from catalyst_lab.loop.rules import (
    AI_TRIES,
    CLEAN_DAYS,
    COINS,
    HORIZONS,
    HOUR_GRACE_MINUTES,
    MAX_LESSONS,
    NEWS_WAIT_MINUTES,
    OUTCOME_DAYS,
    PRACTICE_WEEKDAYS,
    STEADY_COINS,
    WEEKLY_WEEKDAY,
)
from catalyst_lab.loop.scan import BadAnswer, ask_forecast, ask_news
from catalyst_lab.loop.seats import SeatError
from catalyst_lab.loop.trader import LIMITS, account, book, open_trades, run_hour, trade_steady
from catalyst_lab.loop.unlocks import UnlockBook, fetch_schedules, load_handcheck

DAY = timedelta(days=1)
GRACE = timedelta(minutes=HOUR_GRACE_MINUTES)
PRICES_AT = time(REFERENCE_AT.hour, HOUR_GRACE_MINUTES)  # The prices of 08:00 are out.
CANDLE_AT = time(REFERENCE_AT.hour + 1, HOUR_GRACE_MINUTES)  # The 08:00 candle is finished.
STARTED_BY = ("timer", "person")


# --- The day --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Step:
    """One row of the day. ``Loop._<name>`` does the work, and ``_Day._no_<name>``, if there is
    one, says whether there is any."""

    name: str
    starts: time  # In New York.
    needs: tuple[str, ...] = ()  # Waits until these are done, or are known not to come.
    before: time | None = None  # Too late from here on. Otherwise the next 07:00 is the end.
    weekdays: tuple[int, ...] = tuple(range(7))
    priced: bool = False  # Reads this hour's prices, which come some minutes into the hour.
    account: bool = False  # Reads or changes the account, so never while the hour does.
    late: bool = False  # Also done for a day that is over: it needs nothing but old prices.


STEPS = (
    _Step("facts", RUN_AT, priced=True),
    _Step("value", RUN_AT, ("facts",), priced=True, account=True),
    _Step("news", RUN_AT, ("facts",)),  # Too late for the forecasts it still helps the memo.
    _Step("forecast", RUN_AT, ("facts",), before=REFERENCE_AT),  # One for each scanner.
    _Step("steady", REFERENCE_AT, ("facts",), priced=True, account=True),
    # After the steady part, which must not wait for an AI.
    _Step("memo", PRICES_AT, ("facts",)),
    _Step("judges", PRICES_AT, ("memo",)),
    _Step("decision", REFERENCE_AT, ("judges",), priced=True),
    _Step("prices", CANDLE_AT, late=True),
    _Step("grades", CANDLE_AT, ("prices",), late=True),
    _Step("lessons", CANDLE_AT, ("grades",)),
    _Step("weekly", CANDLE_AT, ("lessons",), weekdays=(WEEKLY_WEEKDAY,)),
    _Step("practice", PRICES_AT, ("steady", "memo", "judges", "decision"),
          weekdays=PRACTICE_WEEKDAYS),
    _Step("reviews", CANDLE_AT, ("facts", "grades")),
    _Step("recheck", CANDLE_AT, ("grades",)),
    _Step("done", RUN_AT, late=True),  # Waits for all the others.
)
BY_NAME = {step.name: step for step in STEPS}
OPEN = ("due", "later")
WAITS_FOR = {"facts": "the morning sheet", "steady": "the steady part",
             "memo": "the memo", "judges": "the judges", "decision": "the decision",
             "prices": "the 08:00 prices", "grades": "the grades", "lessons": "the lessons"}

TOO_LATE = f"It was not finished before {REFERENCE_AT:%H:%M}."
NEVER_DONE = "The system did not get to it that day."
WITHOUT = "The day was finished without it."
# Why an AI call was not made. TRY_LATER is missing here: it passes.
BLOCKED = {
    "NO_TRIES_LEFT": f"The AI was tried up to {AI_TRIES} times and gave no answer.",
    "SEAT_NOT_SET_UP": "The AI for this is not set up.",
    "VERSION_NOT_APPROVED": "A new version of the AI for this waits for your yes.",
    "DAY_LIMIT": "Today's limit for AI spending was reached.",
    "MONTH_LIMIT": "This month's limit for AI spending was reached.",
}
# Why an AI call failed: every code of claude_seat.py. These are not tried again, so the owner has
# to know what to do.
FAILED = {
    "KEY_REFUSED": "The AI key was refused. Check ANTHROPIC_API_KEY.",
    "BILLING": "The AI provider wants to be paid first. Check the credit and the spending limit of "
               "your account there.",
    "NOT_ALLOWED": "Your AI key may not use this model. Check at the AI provider what it may use.",
    "MODEL_NOT_FOUND": "The AI provider has no such model. Check its name in LOOP_SEATS_JSON.",
    "OTHER_MODEL": "Another model answered than the one in LOOP_SEATS_JSON, so the answer was not "
                   "used. Check the name there.",
    "REQUEST_REFUSED": "The AI provider did not accept the question. Check the model and the "
                       "effort in LOOP_SEATS_JSON, and that your account there keeps data for 30 "
                       "days, as the newest models need. Otherwise this program has a fault.",
    "REFUSED": "The AI refused to answer.",
}
# And these are, so they are only told once there is no other try or no more time.
FAILED_AGAIN = {
    "RATE_LIMITED": "you had reached the AI provider's limit of questions in a short time",
    "OVERLOADED": "the AI provider was too busy",
    "PROVIDER_DOWN": "the AI provider had a fault",
    "NO_CONNECTION": "the connection to the AI provider failed",
    "TIMED_OUT": "the answer took too long",
    "CUT_SHORT": "the answer was too long and broke off",
    "STOPPED_EARLY": "the answer stopped before its end",
    "PAUSED_TOO_OFTEN": "the answer paused too many times",
    "WRONG_FORMAT": "the answer did not have the form that was asked for",
}
# All that is known about a morning without a sheet.
NO_SHEET = {"market": dict.fromkeys(("btc_reading_before", "btc_reading", "btc_move_1d")),
            "calendar": {"event_yesterday": False}}


def steps(store, day: date, now: datetime, versions: dict[str, str]) -> list[StepState]:
    """How far every step of ``day`` has come, in order, from the records alone. For today it is
    what ``Loop.morning`` goes by. Empty for a day before the loop began. ``versions`` are those
    of the seats that are set up now."""
    with store.transaction() as view:
        return _Day(view, day, now, versions).states()


class _Day:
    """What the records say about one day. It reads inside one transaction and writes nothing."""

    def __init__(self, view, day, now, versions):
        self.view, self.day, self.now, self.versions = view, day, now, versions
        self.over = day < loop_day(now)
        self._known = {}

    def get(self, name, day=None):
        return self.view.get(f"loop:{day or self.day}:{name}")

    # --- States ---------------------------------------------------------------------------------

    def names(self, step: _Step) -> list[str]:
        if step.name != "forecast":
            return [step.name]
        return [f"forecast:{arm.name}" for arm in arms(self.view, self.day)] or ["forecast"]

    def states(self) -> list[StepState]:
        if self.first is None or self.day < self.first:
            return []
        return [self.state(name) for step in STEPS for name in self.names(step)]

    def state(self, name) -> StepState:
        if name not in self._known:
            step = BY_NAME[name.split(":")[0]]
            try:
                found = self._state(step, name)
            except Exception:
                found = self._after_an_error(step)
            self._known[name] = StepState(name, *found)
        return self._known[name]

    def _after_an_error(self, step) -> tuple[str, str]:
        """For today the step itself runs into the error again, and ``morning`` tells about it. A
        step of an earlier day is not done any more, so it must not keep that day open."""
        if self.over and not step.late:
            return "missed", NEVER_DONE
        came = self.now >= _clock(self.day, step.starts)
        return "due" if came else "later", "Something went wrong here. It is tried again."

    def _state(self, step, name) -> tuple[str, str]:
        if done := self.get(name):
            return "done", done.get("note", "")
        if missed := self.get(f"missed:{name}"):
            return "missed", missed["reason"]
        if self.day.weekday() not in step.weekdays:
            return "not needed", f"It runs on {_day_names(step.weekdays)}."
        if step.name == "done":
            waiting = any(self.state(other).state in OPEN for each in STEPS if each != step
                          for other in self.names(each))
            return ("later", "Other steps are not finished yet.") if waiting else ("due", "")
        if self.get("done"):  # Whatever was missed has a record. The settings can change since.
            unwanted = self._unwanted(step)
            return unwanted if unwanted and unwanted[0] != "missed" else ("not needed", WITHOUT)
        if self.over and not step.late:
            return self._unwanted(step) or ("missed", NEVER_DONE)
        return self._today(step, name)

    def _today(self, step, name) -> tuple[str, str]:
        too_late = step.before and self.now >= _clock(self.day, step.before)
        waits_for = next((need for need in step.needs if self.state(need).state in OPEN), None)
        if waits_for and too_late:
            return "missed", f"There was no morning sheet before {step.before:%H:%M}."
        if waits_for:
            return "later", f"It waits for {WAITS_FOR[waits_for]}."
        if unwanted := self._unwanted(step):
            return unwanted
        if too_late:
            return "missed", _with_failure(TOO_LATE, last_failure(self.view, f"{self.day}:{name}"))
        if self.now < _clock(self.day, step.starts):
            return "later", f"It starts at {step.starts:%H:%M}."
        if waiting := self._another_first(step):
            return "later", waiting
        if step.priced and not _prices_are_out(self.now):
            return "later", "It waits for the prices of this hour."
        return "due", ""

    def _another_first(self, step) -> str | None:
        """One AI call can take minutes. So the forecasts wait for the news up to a certain time,
        and from then on the news waits for them. After 08:00 they all wait for the turn of the
        steady part, whatever comes of it."""
        late = self.now >= reference_time(self.day)
        if step.name in ("memo", "judges") or step.name == "news" and late:
            has_turn = self.state("steady").state != "later"
            return None if has_turn else "It waits for the steady part."
        waited = self.now >= run_time(self.day) + timedelta(minutes=NEWS_WAIT_MINUTES)
        if step.name == "forecast" and not waited and self.state("news").state in OPEN \
                and not self._last_news_try():
            return "It waits for the news."
        if step.name == "news":
            if waited and any(self.state(name).state in OPEN
                              for name in self.names(BY_NAME["forecast"])):
                return "It waits for the forecasts."
            return self._last_news_try()
        return None

    def _last_news_try(self) -> str | None:
        """What the news says while its last try waits. An outage in the morning is often short, so
        the design lets the news run later the same day."""
        call = f"{self.day}:news"
        if any(self.view.get(f"loop:ai:{each}:{AI_TRIES - 1}:failed")
               for each in (call, f"{call}:again")):
            return _with_failure("It is tried once more after the steady part.",
                                 last_failure(self.view, call))
        return None

    # --- Steps that are not for every day -------------------------------------------------------

    def _unwanted(self, step) -> tuple[str, str] | None:
        """The state of a step that has no work to do today, or nobody to do it."""
        check = getattr(self, f"_no_{step.name}", None)
        return check() if check else None

    def _no_news(self):
        """Every step of the scanner is missed without it. Its version is noted with the sheet."""
        if "scanner" not in self.versions:
            return "missed", "The scanner is not set up."
        if self.get("facts") and not self.is_ready("scanner"):
            return "missed", "This version of the scanner waits for your yes."
        return None

    _no_forecast = _no_news

    def _no_memo(self):
        if not self.reasons():
            return "not needed", "There is no reason for a memo today."
        return self._no_news()

    def _no_judges(self):
        if not any(idea["judged"] for idea in self.ideas()):
            return "not needed", "There is no idea to judge."
        if not self.judges():
            return "not set up", "No judge is set up, or its new version waits for your yes."
        return None

    def _no_decision(self):
        return None if self.to_decide() else ("not needed", "There is no idea to decide on.")

    def _no_lessons(self):
        return None if self.ending() else ("not needed", "No lesson ends today.")

    def _no_weekly(self):
        if not lessons_on(self.view):
            return "not needed", "The lessons did not pass their test, so there are no new ones."
        if len(self.active(self.day + DAY)) >= MAX_LESSONS:
            return "not needed", f"All {MAX_LESSONS} places for lessons are taken."
        if not self.graded():
            return "not needed", "No forecast was graded in the past week."
        return self._no_news()

    def _no_practice(self):
        if not self.judges():
            return "not set up", "No judge is set up, or its new version waits for your yes."
        if not self.is_ready("writer"):
            return "not set up", ("The writer of the practice memos is not set up, or its new "
                                  "version waits for your yes.")
        answers, pairs = (self.view.all(kind) for kind in ("LOOP_PRACTICE_ANSWER", "LOOP_PRACTICE"))
        if any(loop_day(said["_at"]) == self.day for said in answers):
            return None  # Under way, or stopped just before its end.
        left = [n for seat in self.judges()
                if (n := next_pair(answers, seat, self.versions[seat], len(pairs)))]
        if not left:
            return "not needed", "Every judge has a result already."
        if min(left) > len(pairs) and not self.practice_days(pairs):
            return "not needed", "It needs two earlier mornings that no practice memo is about."
        return None

    # --- What the steps need to know ------------------------------------------------------------

    @cached_property
    def first(self) -> date | None:
        start = self.view.get("loop:start")
        return start and first_day(start["_at"])

    def is_ready(self, seat) -> bool:
        return seat in self.versions and version_approved(self.view, seat, self.versions[seat])

    def judges(self) -> list[str]:
        return [seat for seat in JUDGES if self.is_ready(seat)]

    def ideas(self) -> list[dict]:
        """The ideas for the judges: those that yesterday's limit for AI spending put off, and then
        today's."""
        yesterday = self.day - DAY
        late = self.put_off(yesterday)
        return [*(idea for idea in self._ideas_of(yesterday) if idea["idea_id"] in late),
                *self._ideas_of(self.day)]

    def _ideas_of(self, day) -> list[dict]:
        return (self.get("memo", day) or {"ideas": []})["ideas"]

    def put_off(self, day) -> list[str]:
        """The ideas of that day that wait for their judges until the next morning."""
        return (self.get("judges", day) or {}).get("put_off", [])

    def to_decide(self) -> list[dict]:
        late = self.put_off(self.day)
        return [idea for idea in self.ideas() if idea["idea_id"] not in late]

    def reasons(self) -> list[str]:
        """Why there is a memo today. Yesterday's reasons count once more if they led nowhere."""
        carried = self._reasons(self.day - DAY) if self._memo_was_missed() else []
        return self._reasons(self.day, carried)

    def _reasons(self, day, carried=()):
        waits = [wait["idea_id"] for wait in self._waits_met(day - DAY)]
        return memo_reasons(day, self.get("facts", day) or NO_SHEET, waits, list(carried))

    def _memo_was_missed(self) -> bool:
        """Did yesterday bring no memo, or one with an idea that was never decided on? One that was
        put off is judged today, so it needs no other memo."""
        yesterday = self.day - DAY
        if yesterday < self.first:
            return False
        late = self.put_off(yesterday)
        return self.get("memo", yesterday) is None or not all(
            idea["idea_id"] in late or self.view.get(f"loop:idea:{idea['idea_id']}:decision")
            for idea in self._ideas_of(yesterday))

    def _waits_met(self, day) -> list[dict]:
        """The waits that came true on ``day``. An idea comes back only once."""
        return [wait for wait in self.view.all("LOOP_WAIT_MET")
                if wait["day"] == str(day) and not self._written(wait["idea_id"])["back_again"]]

    def _written(self, idea_id) -> dict:
        """An idea as its memo holds it."""
        return next(idea for idea in self.view.get(f"loop:{idea_id[:10]}:memo")["ideas"]
                    if idea["idea_id"] == idea_id)

    def may_come_back(self) -> list[dict]:
        """The ideas on hold whose wait is over, as ``ask_memo`` needs them."""
        waits = self._waits_met(self.day - DAY)
        if self._memo_was_missed():
            waits = self._waits_met(self.day - 2 * DAY) + waits
        return [{"idea_id": wait["idea_id"], "draft": self._written(wait["idea_id"])["draft"],
                 "waits": wait["waits"]} for wait in waits]

    def limited(self) -> bool:
        """Is a one-day loss limit on? It counts from the latest morning with a known value."""
        morning = next((record for record in reversed(self.view.all("LOOP_VALUE"))
                        if record["value"] is not None), None)
        return morning is not None and any(
            self.get(f"limit:{level}", _key_day(morning)) for level in LIMITS)

    # --- Lessons --------------------------------------------------------------------------------

    def _lessons(self):
        return [from_record(record) for record in self.view.all("LOOP_LESSON")]

    def active(self, day):
        return [lesson for lesson in self._lessons() if is_active(lesson, day)]

    def ending(self):
        """The lessons that nobody sees any more from tomorrow on, and that are not closed."""
        return [lesson for lesson in self._lessons() if lesson.ends <= self.day + DAY
                and not self.view.get(f"loop:lesson:{lesson.lesson_id}:end")]

    def days_so_far(self, lesson) -> list[bool | None]:
        """Was it right, for each of its mornings that is graded?"""
        return [lesson_day_right(lesson, self.get("facts", day), graded)
                for day, graded in sorted(self._week_grades.items()) if is_active(lesson, day)]

    @cached_property
    def _week_grades(self) -> dict[date, dict]:
        """One grade over the longer period for each morning. How the coins moved is the same in
        those of every scanner."""
        return {date.fromisoformat(record["day"]): record for record in self.view.all("LOOP_GRADE")
                if record["horizon"] == OUTCOME_DAYS}

    def lesson_lines(self, arm) -> tuple[list[str], list[str]]:
        """The lessons that this scanner sees today: their ids and their lines."""
        lessons = self.active(self.day) if arm.lessons else []
        return [lesson.lesson_id for lesson in lessons], shown(
            lessons, {lesson.lesson_id: self.days_so_far(lesson) for lesson in lessons})

    def graded(self) -> list[dict]:
        """The official scanner's grades that came in over the past week."""
        return [record for record in self.view.all("LOOP_GRADE")
                if record["graded"] and self._is_recent(record) and record["arm"] in
                [arm.name for arm in arms(self.view, date.fromisoformat(record["day"]))[:1]]]

    def _is_recent(self, record) -> bool:
        return loop_day(record["_at"]) > self.day - OUTCOME_DAYS * DAY

    def week(self, active) -> dict:
        """What the weekly review reads, as ``ask_review`` describes it."""
        grades = self.graded()
        return {
            "grades": grades,
            "forecasts": {record["day"]: self.get(f"forecast:{record['arm']}", record["day"])
                          for record in grades},
            "facts": {record["day"]: self.get("facts", record["day"]) for record in grades},
            "ideas": list(self._ideas_of_the_week()),
            "lessons": {lesson.lesson_id: self.days_so_far(lesson) for lesson in active}}

    def _ideas_of_the_week(self):
        """The ideas that were written or that ended in the past week."""
        for memo in self.view.all("LOOP_MEMO"):
            for idea in memo["ideas"]:
                key, draft = f"loop:idea:{idea['idea_id']}", idea["draft"]
                decision = self.view.get(f"{key}:decision")
                ended = self.view.get(f"{key}:followed")
                if idea["problems"] or not decision or not (
                        self._is_recent(memo) or ended and self._is_recent(ended)):
                    continue
                yield {"idea_id": idea["idea_id"], "coin": draft["coin"], "kind": draft["kind"],
                       "view": render(draft["view"], draft["figures"]),
                       "decision": decision["result"], "status": ended and ended["status"],
                       "result": ended and ended["result"]}

    def practice_days(self, pairs) -> tuple[date, date] | None:
        """The two earlier mornings that the next pair of practice memos is about."""
        used = [date.fromisoformat(pair[name]["day"]) for pair in pairs for name in "ab"]
        saved = [_key_day(record) for record in self.view.all("LOOP_FACTS")]
        return next_days(used, [day for day in saved if day < self.day])


# --- The loop -------------------------------------------------------------------------------------


class MorningFailed(Exception):
    """Steps of one pass ended in an error that nobody expected. Every other step had its turn all
    the same, and the failed ones are tried again in the next pass. ``errors`` has the exception by
    the name of its step, and ``finished`` is what ``morning`` would have returned. The message
    names only the steps and the kinds of error, so it is safe to log."""

    def __init__(self, errors: dict[str, Exception], finished: list[str]):
        super().__init__("; ".join(f"{name}: {type(error).__name__}"
                                   for name, error in errors.items()))
        self.errors, self.finished = errors, finished


class _NotNow(Exception):
    """The step stays due: this hour's prices are not out yet, or the day is over."""


class _TooLate(Exception):
    """The step took too long. The text says so to the owner."""


@dataclass(frozen=True)
class _Record:
    kind: str
    key: str
    body: dict
    at: datetime | None = None  # When its prices were read. None: when it is written.


class Loop:
    """Call ``hourly`` and ``morning`` every minute, each from a thread of its own. ``now`` is the
    clock, and ``versions`` are those of the seats that are set up. ``unlock_client`` comes from
    ``unlocks.schedule_client``."""

    def __init__(self, store, market: Market, desk: Desk, versions: dict[str, str], unlock_client,
                 calendar, now: Callable[[], datetime], start_cash: Decimal,
                 rehearsal: bool = False):
        self.store, self.market, self.desk, self.versions = store, market, desk, dict(versions)
        self.unlock_client, self.calendar, self._now = unlock_client, calendar, now
        self._handcheck = load_handcheck()
        self._account = threading.Lock()  # One at a time: the hour, and steps with the account.
        store.put("LOOP_START", "loop:start", {"start_cash": str(start_cash),
                                               "rehearsal": rehearsal}, now())
        if store.get("loop:start")["rehearsal"] != rehearsal:
            raise ValueError("A rehearsal and the real loop cannot share one ledger")

    # --- Every hour -----------------------------------------------------------------------------

    def hourly(self) -> bool:
        """The check of this hour, once, when its prices are out. True if this call did it. While
        Coinbase is down nothing is recorded, and the next call tries again."""
        with self._account:
            try:
                return self._check_hour(self._now())
            except MarketDown:
                return False

    def _check_hour(self, now) -> bool:
        """The work of ``hourly``, for whoever holds the lock."""
        last = self.store.last("LOOP_HOUR")
        # A later one is there only if the clock was set back.
        if not _prices_are_out(now) or (
                last and datetime.fromisoformat(last["hour"]) >= hour_floor(now)):
            return False
        # A schedule read after the hour began cannot sell at a price from before it.
        run_hour(self.store, self.market, self._unlocks(now, hour_floor(now)), now)
        return True

    def _unlocks(self, now, read_by=None) -> UnlockBook:
        records = [record for record in self.store.all("LOOP_UNLOCKS")
                   if record["_at"] <= (read_by or now)]
        return UnlockBook.from_records(records, self._handcheck, now)

    # --- Every morning --------------------------------------------------------------------------

    def morning(self, started_by: str) -> list[str]:
        """One pass: closes the days that are over, then does whatever is due today. Returns the
        steps it finished, with ``<day>:done`` for an earlier day. A step that has to wait, or that
        may work on another try, is left to the next call. Raises ``MorningFailed`` at the end of
        the pass if a step had an unexpected error."""
        if started_by not in STARTED_BY:
            raise ValueError(f"A pass is started by one of {STARTED_BY}")
        day, first = loop_day(self._now()), first_day(self.store.get("loop:start")["_at"])
        finished, errors = [], {}
        if day < first:
            return []  # It waits for the first 07:00, or the clock was set back.
        for earlier in self._days_to_close(first, day):
            name = f"{earlier}:done"
            self._touch(earlier, started_by)
            try:
                closed = [self._do(step, step.name, earlier) for step in STEPS if step.late][-1]
            except Exception as error:
                closed, errors[name] = False, error
            if not closed:
                break  # The oldest comes first. Today does not wait for it.
            finished.append(name)
        if self.store.get(f"loop:{day}:done") is None:
            self._touch(day, started_by)
            for step in _in_turn(day, self._now()):
                for name in self._names(step, day):
                    if loop_day(self._now()) != day:
                        break
                    try:
                        if self._do(step, name, day):
                            finished.append(name)
                    except Exception as error:
                        errors[name] = error
        if errors:
            raise MorningFailed(errors, finished) from next(iter(errors.values()))
        return finished

    def _touch(self, day, started_by):
        if started_by == "person":
            self.store.put("LOOP_TOUCHED", f"loop:{day}:touched", {"by": started_by}, self._now())

    def _days_to_close(self, first, today) -> list[date]:
        closed = {record["day"] for record in self.store.all("LOOP_DONE")}
        days = [first + n * DAY for n in range((today - first).days)]
        return [day for day in days if str(day) not in closed]

    def _names(self, step, day):
        with self._records(day) as records:
            return records.names(step)

    @contextmanager
    def _records(self, day):
        with self.store.transaction() as tx:
            yield _Day(tx, day, self._now(), self.versions)

    def _do(self, step, name, day) -> bool:
        """Do one step if it is due. True when it is done now."""
        with self._records(day) as records:
            state = records.state(name)
        if state.state == "missed":
            self._miss(day, name, state.reason)
        if state.state != "due":
            return False
        with self._account if step.account else nullcontext():
            try:
                work = getattr(self, f"_{step.name}")
                self._write(step, name, day, work(day, *name.split(":")[1:]))
                return True
            except (MarketDown, _NotNow):
                pass
            except _TooLate as late:
                self._miss(day, name, str(late))
            except (Blocked, SeatError, BadAnswer) as error:
                if not _may_pass(error):
                    self._miss(day, name, _why(error))
        return False

    def _write(self, step, name, day, records):
        with self.store.transaction() as tx:
            now = self._now()
            _check_time(step, day, now)
            if tx.get(f"loop:{day}:{name}") or tx.get(f"loop:{day}:missed:{name}"):
                return  # Another pass was quicker.
            for record in records:
                tx.put(record.kind, record.key, record.body, record.at or now)

    def _miss(self, day, name, reason):
        with self.store.transaction() as tx:
            if tx.get(f"loop:{day}:{name}") is None:
                tx.put("LOOP_MISSED", f"loop:{day}:missed:{name}",
                       {"step": name, "reason": reason}, self._now())

    def _this_hour(self, day) -> datetime:
        """The clock, once this hour's prices are out. Read again by each step that uses them,
        because whatever came before may have taken minutes."""
        now = self._now()
        if loop_day(now) != day or not _prices_are_out(now):
            raise _NotNow
        return now

    def _each(self, parts, work):
        """Let every part have its turn, whatever becomes of the others. Then raise what went
        wrong, and first of all what may still pass: the step is not over before that. The day's
        limit for AI spending is raised only if nothing else went wrong."""
        failed = []
        for part in parts:
            try:
                work(*part)
            except (Blocked, SeatError, BadAnswer) as error:
                failed.append(error)
        if failed:
            raise min(failed, key=lambda error: (not _may_pass(error), _at_day_limit(error)))

    # --- One function per step. Each returns what to record -------------------------------------

    def _facts(self, day):
        now = self._now()
        with self.store.transaction() as tx:
            note_versions(tx, self.versions, day, now)
            raise_asks(tx, day, now)
        key, due = f"loop:unlocks:{day}", self._unlocks(now).due()
        if due and self.store.get(key) is None:
            self.store.put("LOOP_UNLOCKS", key, fetch_schedules(self.unlock_client, due),
                           self._now())
        now = self._this_hour(day)
        return [_Record("LOOP_FACTS", f"loop:{day}:facts", build_facts(
            day, now, self.market, self._unlocks(now), self.calendar), now)]

    def _value(self, day):
        now = self._this_hour(day)
        self._check_hour(now)  # First: a loss up to now still belongs to the day before.
        return [_Record("LOOP_VALUE", f"loop:{day}:value",
                        account(self.store, self.market, now), now)]

    def _news(self, day):
        facts = self.store.get(f"loop:{day}:facts")
        return [_Record("LOOP_NEWS", f"loop:{day}:news",
                        ask_news(day, facts, self.desk, open_trades(self.store)))]

    def _forecast(self, day, name):
        with self._records(day) as records:
            arm = next(arm for arm in arms(records.view, day) if arm.name == name)
            facts, news = records.get("facts"), records.get("news")
            seen, lines = records.lesson_lines(arm)
        said = ask_forecast(day, name, facts, news, lines, open_trades(self.store), self.desk)
        return [_Record("LOOP_FORECAST", f"loop:{day}:forecast:{name}", {
            "arm": name, "version": arm.version, **said, "lessons_shown": seen})]

    def _steady(self, day):
        trade_steady(self.store, self.market, day, self._this_hour(day))
        return []  # It has recorded itself, together with its trades.

    def _memo(self, day):
        """The memo, and the judges' sheet for every idea that is complete."""
        with self._records(day) as records:
            official = arms(records.view, day)[0]
            facts, news = records.get("facts"), records.get("news")
            forecast = records.get(f"forecast:{official.name}")
            reasons, back_again = records.reasons(), records.may_come_back()
            _, lines = records.lesson_lines(official)
            open_coins = list(book(records.view).held("ideas"))
        said = ask_memo(day, facts, news, reasons, forecast, back_again, lines, open_coins,
                        self.desk)
        return [
            _Record("LOOP_MEMO", f"loop:{day}:memo",
                    {"arm": official.name, "reasons": reasons, **said}),
            *(_Record("LOOP_PACKET", f"loop:idea:{idea['idea_id']}:packet",
                      {"packet": packet(to_idea(day, idea["draft"]), facts)})
              for idea in said["ideas"] if idea["judged"])]

    def _judges(self, day):
        """Ideas that the limit for AI spending leaves without a judge are judged the next morning
        (design section 12), and not later than that."""
        with self._records(day) as records:
            left = [(idea["idea_id"], seat) for idea in records.ideas() if idea["judged"]
                    for seat in records.judges()
                    if not records.view.get(f"loop:idea:{idea['idea_id']}:judge:{seat}")]

        def ask(idea_id, seat):
            sheet = self.store.get(f"loop:idea:{idea_id}:packet")["packet"]
            verdict = ask_judge(seat, day, f"{idea_id}:{seat}", sheet, self.desk, web=True,
                                priority="memo")
            with self.store.transaction() as tx:
                now = self._now()
                _check_time(BY_NAME["judges"], day, now)
                tx.put("LOOP_VERDICT", f"loop:idea:{idea_id}:judge:{seat}", {
                    "idea_id": idea_id, "version": self.versions[seat], **asdict(verdict)}, now)

        try:
            self._each(left, ask)
        except Blocked as error:
            if not _at_day_limit(error):
                raise
            return [_step_record(day, "judges", **self._without_judges(day, _why(error)))]
        return [_step_record(day, "judges")]

    def _without_judges(self, day, why) -> dict:
        with self._records(day) as records:
            left = [idea["idea_id"] for idea in records.ideas() if idea["judged"] and not all(
                records.view.get(f"loop:idea:{idea['idea_id']}:judge:{seat}")
                for seat in records.judges())]
        later = [idea_id for idea_id in left if idea_id.startswith(str(day))]
        never = [idea_id for idea_id in left if idea_id not in later]
        said = [why]
        if later:
            said.append(f"The judges go on tomorrow morning with: {_coins(later)}.")
        if never:
            said.append(f"Put off once already, so not judged any more: {_coins(never)}.")
        return {"put_off": later, "note": " ".join(said)}

    def _decision(self, day):
        now = self._this_hour(day)
        with self._records(day) as records:
            ideas = records.to_decide()
        prices = {idea["idea_id"]: self.market.hour_open(idea["draft"]["coin"], hour_floor(now))
                  for idea in ideas if not idea["problems"]}
        with self._records(day) as records:
            return [_step_record(day, "decision"), *(
                _Record("LOOP_DECISION", f"loop:idea:{idea['idea_id']}:decision",
                        self._decided(records, idea, prices.get(idea["idea_id"]), now))
                for idea in ideas)]

    def _decided(self, records, idea, price, now) -> dict:
        """What the judges said together, and which checks would stop a trade now. The hour looks
        at every check again when it buys."""
        idea_id, draft = idea["idea_id"], idea["draft"]
        said = {seat: records.view.get(f"loop:idea:{idea_id}:judge:{seat}") for seat in JUDGES}
        verdicts = {seat: _verdict(record) for seat, record in said.items() if record}
        gates, gain = [], None
        if not idea["problems"]:
            idea = to_idea(date.fromisoformat(idea_id[:10]), draft)
            gates = check_gates(idea, GateInputs(
                now=hour_floor(now), price=price, facts=records.get("facts"), verdicts=verdicts,
                judges_passed=judges_passed(records.view, self.versions),
                open_coins=frozenset(book(records.view).held("ideas")),
                paused=money_problem(records.view, idea.kind), day_limit=records.limited()))
            if verdicts and price:
                chance = min(verdict.chance for verdict in verdicts.values())
                gain = expected_gain(chance, price, idea.target, idea.exit_price)
        coin = draft.get("coin")
        return {"idea_id": idea_id, "coin": coin, "kind": draft.get("kind"),
                "result": result(verdicts),
                "answers": {seat: answer(verdicts[seat]) if seat in verdicts else None
                            for seat in JUDGES},
                "gates": [asdict(gate) for gate in gates], "expected_gain": gain,
                "steady_coin": coin in STEADY_COINS}

    def _prices(self, day):
        start, prices = reference_time(day), {}
        for coin in COINS:
            bars = self.market.hours(coin, start, start + HOUR)
            prices[coin] = format(bars[0].open, "f") if bars else None
        return [_Record("LOOP_PRICES", f"loop:{day}:prices", {"prices": prices})]

    def _grades(self, day):
        """Every forecast whose period has ended by ``day`` and that has no grade yet."""
        with self.store.transaction() as tx:
            prices = {_key_day(record): record["prices"] for record in tx.all("LOOP_PRICES")}
            graded = {record["_key"] for record in tx.all("LOOP_GRADE")}
            forecasts = tx.all("LOOP_FORECAST")
        records = [_step_record(day, "grades")]
        for forecast in forecasts:
            start, arm = _key_day(forecast), forecast["arm"]
            for horizon in HORIZONS:
                key, end = f"loop:{start}:grade:{horizon}:{arm}", start + horizon * DAY
                if end > day or key in graded or not {start, end} <= prices.keys():
                    continue
                chances = {coin: row[f"p{horizon}"] for coin, row in forecast["forecasts"].items()}
                records.append(_Record("LOOP_GRADE", key, {
                    "day": start, "horizon": horizon, "arm": arm,
                    **grade(chances, prices[start], prices[end])}))
        return records

    def _lessons(self, day):
        """Close what ends. A lesson that was right more often than not goes on from tomorrow."""
        records = [_step_record(day, "lessons")]
        with self._records(day) as known:
            go_on = lessons_on(known.view)
            for lesson in known.ending():
                end = close(known.days_so_far(lesson))
                if not go_on:
                    end["result"] = "drop"
                records.append(_Record("LOOP_LESSON_END", f"loop:lesson:{lesson.lesson_id}:end",
                                       {"lesson_id": lesson.lesson_id, "day": day, **end}))
                if end["result"] == "renew":
                    records.append(_lesson_record(renewed(lesson, day + DAY), lesson.lesson_id))
        return records

    def _weekly(self, day):
        with self._records(day) as records:
            active = records.active(day + DAY)
            week = records.week(active)
        proposed = ask_review(day, week, active, self.desk)
        return [_step_record(day, "weekly"),
                *(_lesson_record(lesson, None) for lesson in accept(proposed, active))]

    def _practice(self, day):
        with self._records(day) as records:
            judges = [(day, seat) for seat in records.judges()]
        try:
            self._each(judges, self._practise)
        except Blocked as error:
            if not _at_day_limit(error):
                raise
            return [_step_record(day, "practice", note=(
                f"{_why(error)} The practice memos go on on the next practice day."))]
        return [_step_record(day, "practice")]

    def _practise(self, day, seat):
        """One pair a day for this judge. An answer is recorded as soon as it is there. One that
        cannot be used counts too, but a failed connection leaves the pair for another day."""
        version, answers = self.versions[seat], self.store.all("LOOP_PRACTICE_ANSWER")
        if any((said["seat"], said["version"], said["memo"]) == (seat, version, "b")
               and loop_day(said["_at"]) == day for said in answers):
            return
        pairs = self.store.all("LOOP_PRACTICE")
        n = next_pair(answers, seat, version, len(pairs))
        pair = n and (pairs[n - 1] if n <= len(pairs) else self._new_pair(day, n, pairs))
        for memo in "ab" if pair else "":
            key = f"loop:practice:{n}:{memo}:{seat}:{version}"
            if self.store.get(key):
                continue
            try:
                verdict = ask_judge(seat, day, f"practice:{n}:{memo}:{seat}:{version}:{day}",
                                    pair[memo]["packet"], self.desk, web=False,
                                    priority="practice")
            except BadAnswer:
                verdict = None
            self.store.put("LOOP_PRACTICE_ANSWER", key, answer_record(
                n, memo, pair[memo]["planted"], seat, version, verdict), self._now())

    def _new_pair(self, day, n, pairs) -> dict | None:
        with self._records(day) as records:
            days = records.practice_days(pairs)
            sheets = {each: records.get("facts", each) for each in days or ()}
        if not days:
            return None
        key, pair = f"loop:practice:{n}", write_pair(n, *days, sheets, day, self.desk, pairs)
        self.store.put("LOOP_PRACTICE", key, pair, self._now())
        return self.store.get(key)

    def _reviews(self, day):
        start_rounds(self.store, day, self._now())
        for due in due_reviews(self.store, day):
            run_review(self.store, due, day, self._now())
        raise_asks(self.store, day, self._now())
        return [_step_record(day, "reviews")]

    def _recheck(self, day):
        """The check looks back over many days. Each difference is told on the first of them."""
        found = recheck(self.store, self.market, day)
        with self._records(day) as records:
            told = {text for back in range(1, CLEAN_DAYS + 1)
                    if (before := records.get("recheck", day - back * DAY))
                    for text in before["differences"]}
        return [_Record("LOOP_RECHECK", f"loop:{day}:recheck",
                        {"differences": [text for text in found if text not in told]})]

    def _done(self, day):
        """The end of a day. For a day that is over, whatever nobody did is recorded as missed."""
        with self._records(day) as records:
            missed = [state for state in records.states() if state.state == "missed"]
            checked, touched = records.get("recheck"), records.get("touched")
        return [
            *(_Record("LOOP_MISSED", f"loop:{day}:missed:{state.name}",
                      {"step": state.name, "reason": state.reason}) for state in missed),
            _Record("LOOP_DONE", f"loop:{day}:done", {
                "day": day, "started_by": "person" if touched else "timer",
                "missed": [state.name for state in missed],
                "complete": not missed and bool(checked) and not checked["differences"]})]


# --- Small helpers --------------------------------------------------------------------------------


def _in_turn(day, now) -> list[_Step]:
    """The steps in the order in which a pass takes them. From 08:00 on the news is late, and the
    steady part does not wait for it."""
    order = list(STEPS)
    if now >= reference_time(day):
        order.remove(BY_NAME["news"])
        order.insert(order.index(BY_NAME["memo"]), BY_NAME["news"])
    return order


def _step_record(day, name, **more) -> _Record:
    """For a step whose results are records of their own, or that found nothing to write. The page
    shows its ``note``, if it has one."""
    return _Record("LOOP_STEP", f"loop:{day}:{name}", {"step": name, **more})


def _lesson_record(lesson, renews) -> _Record:
    return _Record("LOOP_LESSON", f"loop:lesson:{lesson.lesson_id}",
                   {**to_record(lesson), "renews": renews})


def _verdict(record) -> Verdict:
    return Verdict(**{field.name: record[field.name] for field in fields(Verdict)})


def _may_pass(error) -> bool:
    """Is another try worth it? The desk decides how many there are, and how far apart."""
    return error.again if isinstance(error, SeatError) else \
        isinstance(error, Blocked) and error.code == "TRY_LATER"


def _at_day_limit(error) -> bool:
    """Did the limit stop the call? That is no failure: practice memos stop first, then trading
    memos (design section 10), and both go on another day."""
    return isinstance(error, Blocked) and error.code == "DAY_LIMIT"


def _why(error) -> str:
    if isinstance(error, BadAnswer):
        return "The AI's answer could not be used, even after it went back once."
    if isinstance(error, SeatError):
        return _with_failure("The AI gave no answer.", error.code)
    return _with_failure(BLOCKED[error.code], error.last)


def _with_failure(reason, code) -> str:
    """The same reason, with what stopped the last try of the AI call, if anything did. What only
    the owner can change is the whole reason."""
    if code is None or code in FAILED:
        return FAILED.get(code, reason)
    unknown = f"something failed that this program does not know ({code})"
    return f"{reason} The last time, {FAILED_AGAIN.get(code, unknown)}."


def _check_time(step, day, now):
    """Refuse what comes too late. Called inside the transaction that writes."""
    if loop_day(now) < day:
        raise _NotNow  # The clock was set back.
    if step.before and now >= _clock(day, step.before):
        raise _TooLate(TOO_LATE)
    if not step.late and loop_day(now) != day:
        raise _TooLate("It was not finished before the next morning.")


def _clock(day, at) -> datetime:
    return datetime.combine(day, at, NEW_YORK)


def _prices_are_out(now) -> bool:
    return now - hour_floor(now) >= GRACE


def _day_names(days) -> str:
    *some, last = [f"{weekdays.day_name[day]}s" for day in days]
    return f"{', '.join(some)} and {last}" if some else last


def _coins(idea_ids) -> str:
    return ", ".join(idea_id[11:] for idea_id in idea_ids)


def _key_day(record) -> date:
    """The loop day in a record's key, ``loop:<day>:...``."""
    return date.fromisoformat(record["_key"].split(":")[1])
