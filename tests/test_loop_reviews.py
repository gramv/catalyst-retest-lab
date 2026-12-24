"""Experiments, reviews, requests to the owner, pauses and versions, from made-up records."""

import ast
import json
import random
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import fmean
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

import catalyst_lab
from catalyst_lab import localdb
from catalyst_lab.authorization import RiskRepository
from catalyst_lab.loop import reviews, skill_test
from catalyst_lab.loop.days import run_time
from catalyst_lab.loop.grading import grade
from catalyst_lab.loop.reviews import (
    Arm,
    add_pause,
    approved,
    arms,
    ask,
    due_reviews,
    first_clean_day,
    is_grown,
    judges_passed,
    lessons_on,
    money_problem,
    not_holding,
    note_versions,
    open_asks,
    pauses,
    raise_asks,
    record_answer,
    restarted_at,
    run_review,
    start_rounds,
    version_approved,
)
from catalyst_lab.loop.rules import COINS, GROW_MIN_IDEAS, REVIEW_DAYS
from catalyst_lab.loop.skill_test import RIVALS, make_groups, rival_sides, side
from catalyst_lab.loop.store import LoopStore, MemoryStore
from catalyst_lab.managed_store import ManagedStore
from tests.loop_kit import facts_sheet

FIRST = date(2027, 1, 4)  # A Monday.
DAY = timedelta(days=1)
VERSIONS = {"scanner": "SCANNER_V1-aaa", "judge_lead": "JUDGE_V1-bbb",
            "judge_second": "JUDGE_V1-ccc", "writer": "WRITER_V1-ddd"}
NEW = "SCANNER_V1-eee"


def after(days):
    return FIRST + days * DAY


def at(day, hour=9, minute=15):
    """A New York time on a loop day."""
    return run_time(day) + timedelta(hours=hour - 7, minutes=minute)


NOW = at(FIRST)


def moves(day):
    """What the coins really did in the 7 days after ``day``."""
    rng = random.Random(f"moves:{day}")
    return {coin: rng.gauss(0, 0.08) for coin in COINS}


class Life:
    """A store filled one morning after another, the way the engine fills it."""

    def __init__(self, store=None, first=FIRST):
        self.store = store or MemoryStore()
        self.day = first  # The next morning.
        self.versions = dict(VERSIONS)
        self.skill = {}  # Scanner name -> the share of coins it places right. Default 0.6.
        self.copies = {}  # Scanner name -> the scanner whose forecasts it repeats.
        self.calm_is_right = False  # The calmest-coins rule knows every outcome.
        self.unpriced = set()  # Days whose outcome never becomes known.
        self.silent = set()  # (day, scanner) without a forecast.
        self.ran = []  # Every review, in order.
        self.twice = False  # Do every step again, which must change nothing.

    def facts(self, day):
        sheet = facts_sheet(day)
        if self.calm_is_right:
            ranked = sorted(COINS, key=moves(day).get)
            for number, coin in enumerate(ranked):
                sheet["coins"][coin]["vol90"] = 0.09 - number / 1000
        self.store.put("LOOP_FACTS", f"loop:{day}:facts", sheet, at(day, 7))

    def forecast(self, day, arm):
        if (day, arm) in self.silent:
            return
        rng = random.Random(f"{day}:{self.copies.get(arm, arm)}")
        right = self.skill.get(self.copies.get(arm, arm), 0.6)
        chances = {coin: 0.5 + mark * (1 if rng.random() < right else -1) * rng.uniform(.01, .2)
                   for coin, mark in side(moves(day)).items()}
        self.store.put("LOOP_FORECAST", f"loop:{day}:forecast:{arm}", {
            "arm": arm, "version": "-", "lessons_shown": [],
            "forecasts": {coin: {"p7": chance, "p1": 0.5} for coin, chance in chances.items()},
        }, at(day, 7, 45))

    def grades(self, day, now):
        for arm in ("plain-1", "lessons-1", "plain-2", "lessons-2"):
            forecast = self.store.get(f"loop:{day}:forecast:{arm}")
            if forecast is None:
                continue
            start = dict.fromkeys(COINS, "100")
            end = {coin: None if day in self.unpriced else f"{100 * (1 + move):.6f}"
                   for coin, move in moves(day).items()}
            for horizon in (1, 7):
                chances = {coin: row[f"p{horizon}"]
                           for coin, row in forecast["forecasts"].items()}
                self.store.put("LOOP_GRADE", f"loop:{day}:grade:{horizon}:{arm}", {
                    "day": day, "horizon": horizon, "arm": arm, **grade(chances, start, end)},
                    now)

    def review_step(self, day):
        now = at(day)
        start_rounds(self.store, day, now)
        for due in due_reviews(self.store, day):
            self.ran.append(run_review(self.store, due, day, now))
        raise_asks(self.store, day, now)

    def morning(self, **done):
        day, now = self.day, at(self.day)
        note_versions(self.store, self.versions, day, at(day, 7))
        self.facts(day)
        if version_approved(self.store, "scanner", self.versions["scanner"]):
            for arm in arms(self.store, day):
                self.forecast(day, arm.name)
        self.grades(day - 7 * DAY, now)
        self.review_step(day)
        if self.twice:
            rows = dict(self.store._rows)
            note_versions(self.store, self.versions, day, now)
            self.review_step(day)
            assert self.store._rows == rows
        self.store.put("LOOP_DONE", f"loop:{day}:done", {
            "day": day, "started_by": "timer", "missed": [], "complete": True, **done}, now)
        self.day += DAY

    def run(self, days):
        for _ in range(days):
            self.morning()
        return self

    def until(self, day):
        """Every morning before ``day``."""
        return self.run((day - self.day).days)

    # --- Shortcuts --------------------------------------------------------------------------
    def lesson(self, day, lesson_id="L1"):
        self.store.put("LOOP_LESSON", f"loop:lesson:{lesson_id}", {
            "lesson_id": lesson_id, "feature": "vol90", "part": "bottom", "says": "beat",
            "why": "-", "day": day, "ends": day + 28 * DAY, "renews": None}, at(day - DAY))

    def ideas(self, results, day=FIRST, arm="plain-1", kind="strength", back_again=None):
        """A memo with one finished idea per result. None: an idea that does not count."""
        ids = [f"{day}-{arm}-{number}" for number in range(len(results))]
        self.store.put("LOOP_MEMO", f"loop:{day}:memo:{arm}", {"arm": arm, "ideas": [
            {"idea_id": idea_id, "judged": True, "back_again": back_again} for idea_id in ids]},
            NOW)
        for idea_id, result in zip(ids, results, strict=True):
            self.store.put("LOOP_FOLLOWED", f"loop:idea:{idea_id}:followed", {
                "idea_id": idea_id, "coin": "SOL", "kind": kind, "status": "TIME_UP",
                "result": result}, NOW)

    def review(self, experiment, arm, result, day, review_day=56, number=1):
        self.store.put("LOOP_REVIEW", f"loop:review:{experiment}:{arm}:{number}:{review_day}", {
            "experiment": experiment, "arm": arm, "round": number, "review_day": review_day,
            "day": day, "result": result, "score": 0.03, "mornings": 49}, at(day))

    def the_ask(self, what, now):
        """The one open request of this kind."""
        found = [request for request in open_asks(self.store, now) if request["what"] == what]
        assert len(found) == 1, [request["ask_id"] for request in found]
        return found[0]

    def answer(self, what, yes, now):
        assert record_answer(self.store, self.the_ask(what, now)["ask_id"], yes, now)

    def count(self, kind):
        return len(self.store.all(kind))


class Verdicts:
    """Stands in for the skill test: gives the results a test wants, and keeps what each review
    was handed."""

    def __init__(self, monkeypatch, **wanted):
        self.wanted, self.seen = wanted, {}
        monkeypatch.setattr(reviews, "judge_scanner", self._scanner)
        monkeypatch.setattr(reviews, "judge_lessons", self._lessons)

    def _scanner(self, mornings, groups, review_day, seed):
        return self._answer(seed, [mornings], groups, review_day)

    def _lessons(self, with_lessons, without, groups, review_day, seed):
        return self._answer(seed, [with_lessons, without], groups, review_day)

    def _answer(self, seed, mornings, groups, review_day):
        assert seed.endswith(f":{review_day}")
        self.seen[seed] = SimpleNamespace(mornings=mornings, groups=groups)
        return {"result": self.wanted.get(seed, "NOT_YET"), "score": 0.03,
                "mornings": len(mornings[0])}

    def days(self, seed):
        return [morning.day for morning in self.seen[seed].mornings[0]]


@pytest.fixture
def verdicts(monkeypatch):
    return Verdicts(monkeypatch)


@pytest.fixture
def life():
    return Life()


@pytest.fixture(scope="module")
def own_cluster():
    with tempfile.TemporaryDirectory(prefix="catalyst-reviews-", dir="/tmp") as directory:
        root = Path(directory)
        localdb.start(root)
        try:
            yield root
        finally:
            localdb.stop(root)


@pytest.fixture
def ledger(own_cluster):
    """A real ledger with nothing in it: this module reads every record of a kind."""
    name = "test_" + uuid4().hex
    admin = localdb.connection_url(own_cluster, "lab_owner").replace(
        "dbname=catalyst_lab", "dbname=postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE catalyst_lab").format(
            sql.Identifier(name)))
    yield LoopStore(ManagedStore(RiskRepository(localdb.connection_url(
        own_cluster, "catalyst_risk").replace("dbname=catalyst_lab", "dbname=" + name))))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(params=["memory", "ledger"])
def any_store(request):
    return MemoryStore() if request.param == "memory" else request.getfixturevalue("ledger")


# --- Requests to the owner ----------------------------------------------------------------------


def test_the_same_thing_is_asked_once_while_it_is_open(any_store):
    first = ask(any_store, "restart_type", {"kind": "event", "pause": 1}, "Restart?", NOW)
    again = ask(any_store, "restart_type", {"pause": 1, "kind": "event"}, "Restart?", NOW + DAY)
    other = ask(any_store, "restart_type", {"kind": "event", "pause": 2}, "Restart?", NOW + DAY)
    assert (first, again, other) == (
        "restart_type:event:1:1", "restart_type:event:1:1", "restart_type:event:2:1")
    waiting = open_asks(any_store, NOW + DAY)
    assert [request["ask_id"] for request in waiting] == [first, other]
    assert (waiting[0]["question"], waiting[0]["detail"]) == (
        "Restart?", {"kind": "event", "pause": 1})
    assert datetime.fromisoformat(waiting[0]["expires"]) == NOW + 14 * DAY


def test_a_request_expires_after_14_days_and_stays_a_no(any_store):
    ask_id = ask(any_store, "grow", {"scanner": 1}, "Grow?", NOW)
    last_moment = NOW + 14 * DAY - timedelta(seconds=1)
    assert [request["ask_id"] for request in open_asks(any_store, last_moment)] == [ask_id]
    assert open_asks(any_store, NOW + 14 * DAY) == []
    assert not record_answer(any_store, ask_id, True, NOW + 14 * DAY)
    assert any_store.all("LOOP_ANSWER") == []
    assert not approved(any_store, "grow", {"scanner": 1})
    # It may be asked again, and the old request still cannot be answered.
    again = ask(any_store, "grow", {"scanner": 1}, "Grow?", NOW + 14 * DAY)
    assert (ask_id, again) == ("grow:1:1", "grow:1:2")
    assert not record_answer(any_store, ask_id, True, NOW + 15 * DAY)
    assert record_answer(any_store, again, True, NOW + 15 * DAY)
    assert approved(any_store, "grow", {"scanner": 1})


@pytest.mark.parametrize("first", [True, False])
def test_a_second_answer_changes_nothing(any_store, first):
    ask_id = ask(any_store, "grow", {"scanner": 1}, "Grow?", NOW)
    assert record_answer(any_store, ask_id, first, NOW + DAY)
    for yes in (True, False):
        assert not record_answer(any_store, ask_id, yes, NOW + 2 * DAY)
    assert [answer["yes"] for answer in any_store.all("LOOP_ANSWER")] == [first]
    assert approved(any_store, "grow", {"scanner": 1}) is first
    assert open_asks(any_store, NOW + 2 * DAY) == []


def test_a_clear_no_stands_for_28_days_and_a_yes_for_good(life):
    def again(now, scanner=1):
        return ask(life.store, "grow", {"scanner": scanner}, "Grow?", now)

    first = again(NOW)
    said_no = NOW + 3 * DAY
    assert record_answer(life.store, first, False, said_no)
    assert again(said_no + 28 * DAY - timedelta(seconds=1)) == first
    second = again(said_no + 28 * DAY)
    assert second != first
    assert record_answer(life.store, second, True, said_no + 29 * DAY)
    assert again(said_no + 400 * DAY) == second
    assert open_asks(life.store, said_no + 400 * DAY) == []


@pytest.mark.parametrize("yes", ["no", "yes", 1, 0, None])
def test_only_a_real_yes_or_no_is_an_answer(life, yes):
    ask_id = ask(life.store, "grow", {"scanner": 1}, "Grow?", NOW)
    with pytest.raises(TypeError):
        record_answer(life.store, ask_id, yes, NOW)
    assert life.store.all("LOOP_ANSWER") == [] and open_asks(life.store, NOW)


def test_a_request_nobody_made_cannot_be_answered(life):
    assert not record_answer(life.store, "grow:1:1", True, NOW)
    assert not approved(life.store, "grow", {"scanner": 1})


def test_only_the_page_can_record_an_answer():
    package = Path(catalyst_lab.__file__).parent
    for path in sorted(package.rglob("*.py")):
        text = path.read_text()
        if "record_answer" not in text and "LOOP_ANSWER" not in text:
            continue
        tree = ast.parse(text)
        names = {getattr(node, "id", None) or getattr(node, "attr", None)
                 or getattr(node, "name", None) for node in ast.walk(tree)}
        writers = {function.name for function in ast.walk(tree)
                   if isinstance(function, ast.FunctionDef) for call in ast.walk(function)
                   if isinstance(call, ast.Call)
                   and getattr(call.func, "attr", "") not in ("all", "last")
                   and any(getattr(arg, "value", None) == "LOOP_ANSWER" for arg in
                           [*call.args, *(keyword.value for keyword in call.keywords)])}
        where = path.relative_to(package).as_posix()
        if where == "loop/reviews.py":
            assert writers == {"record_answer"}
            assert not any(isinstance(node, ast.Call) and getattr(node.func, "id", "")
                           == "record_answer" for node in ast.walk(tree))
        else:
            assert not writers, where
            assert where == "loop/page.py" or "record_answer" not in names, where


# --- Versions -----------------------------------------------------------------------------------


def test_the_first_version_of_a_seat_is_recorded_and_used(any_store):
    assert not version_approved(any_store, "scanner", VERSIONS["scanner"])
    for _ in range(2):
        note_versions(any_store, {"scanner": VERSIONS["scanner"]}, FIRST, NOW)
    note_versions(any_store, VERSIONS, FIRST + DAY, NOW + DAY)  # Three more seats are set up.
    assert [(r["seat"], r["n"], r["how"], r["day"]) for r in any_store.all("LOOP_SEAT")] == [
        ("scanner", 1, "first", "2027-01-04"), ("judge_lead", 1, "first", "2027-01-05"),
        ("judge_second", 1, "first", "2027-01-05"), ("writer", 1, "first", "2027-01-05")]
    assert all(version_approved(any_store, seat, version) for seat, version in VERSIONS.items())
    assert not version_approved(any_store, "judge_lead", VERSIONS["judge_second"])
    assert open_asks(any_store, NOW + DAY) == []


def test_a_new_model_in_settings_is_not_used_until_a_yes(any_store):
    note_versions(any_store, VERSIONS, FIRST, NOW)
    changed = {**VERSIONS, "scanner": NEW}
    for back in range(3):
        note_versions(any_store, changed, after(5 + back), at(after(5 + back)))
    assert not version_approved(any_store, "scanner", NEW)
    assert [arm.name for arm in arms(any_store, after(7))] == ["plain-1"]
    (request,) = open_asks(any_store, at(after(7)))
    assert record_answer(any_store, request["ask_id"], True, at(after(7), 15))
    assert not version_approved(any_store, "scanner", NEW)  # Recorded by the next morning.
    note_versions(any_store, changed, after(8), at(after(8), 7))
    assert version_approved(any_store, "scanner", NEW)
    assert not version_approved(any_store, "scanner", VERSIONS["scanner"])
    assert any_store.all("LOOP_SEAT")[-1]["how"] == "yes"
    assert arms(any_store, after(8)) == [Arm("plain-2", NEW, False, "official")]
    assert [arm.name for arm in arms(any_store, after(7))] == ["plain-1"]  # The past stays.


def test_a_yes_covers_only_the_named_change(life):
    store = life.store
    note_versions(store, VERSIONS, FIRST, NOW)
    note_versions(store, {**VERSIONS, "scanner": NEW}, after(1), at(after(1)))
    third = {**VERSIONS, "scanner": "SCANNER_V1-fff"}
    note_versions(store, third, after(2), at(after(2)))
    first, second = open_asks(store, at(after(2)))
    assert record_answer(store, first["ask_id"], True, at(after(2), 10))
    note_versions(store, third, after(3), at(after(3)))
    assert not version_approved(store, "scanner", "SCANNER_V1-fff")
    assert life.count("LOOP_SEAT") == 4
    # The version that was named may be used once the settings hold it.
    note_versions(store, {**VERSIONS, "scanner": NEW}, after(4), at(after(4)))
    assert version_approved(store, "scanner", NEW)
    # Nor does it cover the same version for another seat, or a yes to grow.
    note_versions(store, {**VERSIONS, "scanner": NEW, "writer": NEW}, after(5), at(after(5)))
    assert not version_approved(store, "writer", NEW) and not is_grown(store)


def test_going_back_to_an_old_version_needs_a_yes_of_its_own(life):
    store, old = life.store, VERSIONS["scanner"]
    for number, version in enumerate([old, NEW, old, NEW]):
        day = after(number)
        note_versions(store, {"scanner": version}, day, at(day))
        assert version_approved(store, "scanner", version) is (number == 0)
        if number:
            life.answer("new_version", True, at(day, 10))
            note_versions(store, {"scanner": version}, day, at(day, 11))
            assert version_approved(store, "scanner", version)
    assert [record["n"] for record in store.all("LOOP_SEAT")] == [1, 2, 3, 4]
    assert arms(store, after(3))[0].name == "plain-4"


def test_a_request_that_can_no_longer_change_anything_is_closed(life):
    """The settings change twice, and then the first new version comes back. Its old request was
    for another change, so only the new one may stay open."""
    store, third = life.store, "SCANNER_V1-fff"
    for number, version in enumerate([VERSIONS["scanner"], NEW, third]):
        note_versions(store, {"scanner": version}, after(number), at(after(number)))
    old, wanted = open_asks(store, at(after(2)))
    assert record_answer(store, wanted["ask_id"], True, at(after(2), 12))
    note_versions(store, {"scanner": third}, after(3), at(after(3)))
    assert version_approved(store, "scanner", third)
    assert open_asks(store, at(after(3))) == []
    assert not record_answer(store, old["ask_id"], True, at(after(3)))
    note_versions(store, {"scanner": NEW}, after(4), at(after(4)))
    assert life.the_ask("new_version", at(after(4)))["detail"]["number"] == 3


def test_requests_about_a_replaced_scanner_are_closed(life):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    life.lesson(FIRST)
    life.review("scanner", "plain-1", "PASS", after(56))
    life.review("lessons", "lessons-1", "PASS", after(56))
    life.ideas([0.5] * 20)
    changed = {**VERSIONS, "scanner": NEW}
    note_versions(life.store, changed, after(57), at(after(57)))
    raise_asks(life.store, after(57), at(after(57)))
    add_pause(life.store, "type:event", "News ideas lost money.", at(after(57)))
    waiting = {request["what"]: request["ask_id"] for request in
               open_asks(life.store, at(after(57)))}
    assert set(waiting) == {"new_version", "grow", "lessons_take_over", "restart_type"}
    assert record_answer(life.store, waiting["new_version"], True, at(after(57), 12))
    note_versions(life.store, changed, after(58), at(after(58)))
    assert life.the_ask("restart_type", at(after(58)))  # A pause outlives the scanner.
    assert len(open_asks(life.store, at(after(58)))) == 1
    for what in ("grow", "lessons_take_over"):
        assert not record_answer(life.store, waiting[what], True, at(after(58)))
    raise_asks(life.store, after(100), at(after(100)))  # All of them have run out.
    assert life.the_ask("restart_type", at(after(100)))
    assert life.count("LOOP_ASK") == len(waiting) + 1
    # Every seat counts its own versions.
    note_versions(life.store, {**changed, "judge_lead": "JUDGE_V1-new"}, after(101),
                  at(after(101)))
    assert life.the_ask("new_version", at(after(101)))["detail"]["seat"] == "judge_lead"


# --- The scanners -------------------------------------------------------------------------------


def test_no_recorded_scanner_means_no_scanners(life):
    assert arms(life.store, FIRST) == []
    note_versions(life.store, {"writer": "W"}, FIRST, NOW)
    assert arms(life.store, FIRST) == []
    raise_asks(life.store, FIRST, NOW)
    start_rounds(life.store, FIRST, NOW)
    life.facts(FIRST)
    assert due_reviews(life.store, FIRST) == [] and pauses(life.store) == {}
    assert not is_grown(life.store) and not not_holding(life.store, FIRST)
    assert first_clean_day(life.store) is None and lessons_on(life.store)


def test_the_scanner_with_lessons_starts_with_the_first_active_lesson(life):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    life.lesson(after(7))
    assert [arm.name for arm in arms(life.store, after(6))] == ["plain-1"]
    both = [Arm("plain-1", VERSIONS["scanner"], False, "official"),
            Arm("lessons-1", VERSIONS["scanner"], True, "challenger")]
    assert arms(life.store, after(7)) == both
    assert arms(life.store, after(60)) == both  # It goes on when no lesson is active.


def test_lessons_stop_the_day_after_their_experiment_fails(life):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    life.lesson(FIRST)
    life.review("scanner", "plain-1", "FAIL", after(60))  # Not the lessons' experiment.
    assert lessons_on(life.store) and len(arms(life.store, after(61))) == 2
    life.review("lessons", "lessons-1", "NOT_YET", after(62), review_day=28)
    assert lessons_on(life.store)
    life.review("lessons", "lessons-1", "FAIL", after(63))
    assert not lessons_on(life.store)
    assert [arm.name for arm in arms(life.store, after(63))] == ["plain-1", "lessons-1"]
    assert [arm.name for arm in arms(life.store, after(64))] == ["plain-1"]


def test_lessons_that_fail_do_not_stop_the_money(life, verdicts):
    life.lesson(FIRST)
    verdicts.wanted = {"lessons:lessons-1:1:56": "FAIL"}
    life.run(58)
    assert not lessons_on(life.store) and pauses(life.store) == {}


def test_a_replacement_starts_with_and_without_lessons_at_day_zero(life, verdicts):
    life.lesson(FIRST)
    verdicts.wanted = {"scanner:plain-1:1:56": "FAIL", "lessons:lessons-1:1:56": "FAIL"}
    life.run(60)
    assert not lessons_on(life.store) and "scanner" in pauses(life.store)
    life.versions["scanner"] = NEW
    life.morning()
    assert life.the_ask("new_version", at(after(60)))
    life.answer("new_version", True, at(after(60), 12))
    life.lesson(after(61), "L2")
    life.run(1)
    assert [(arm.name, arm.role) for arm in arms(life.store, after(61))] == [
        ("plain-2", "official"), ("lessons-2", "challenger")]
    assert lessons_on(life.store) and pauses(life.store) == {}
    rounds = [r for r in life.store.all("LOOP_ROUND") if r["arm"].endswith("-2")]
    assert [(r["experiment"], r["against"], r["round"], r["first_day"]) for r in rounds] == [
        ("scanner", None, 1, str(after(61))), ("lessons", "plain-2", 1, str(after(61)))]


def test_an_old_lesson_does_not_start_a_new_scanner_with_lessons(life):
    note_versions(life.store, {"scanner": "A"}, FIRST, NOW)
    life.lesson(FIRST)  # Active for 28 days, so until the morning of day 27.
    for number, start in ((2, 27), (3, 28)):
        day = after(start)
        note_versions(life.store, {"scanner": f"V{number}"}, day, at(day))
        life.answer("new_version", True, at(day))
        note_versions(life.store, {"scanner": f"V{number}"}, day, at(day))
    assert [arm.name for arm in arms(life.store, after(27))] == ["plain-2", "lessons-2"]
    assert [arm.name for arm in arms(life.store, after(28))] == ["plain-3"]


# --- The first clean days and the rounds --------------------------------------------------------


def done(store, day, by="timer", complete=True):
    store.put("LOOP_DONE", f"loop:{day}:done", {
        "day": day, "started_by": by, "missed": [], "complete": complete}, at(day))


def test_ten_clean_days_in_a_row_with_one_touched(life):
    for number in range(10):
        assert first_clean_day(life.store) is None
        done(life.store, after(number), "person" if number == 4 else "timer")
    assert first_clean_day(life.store) == FIRST


@pytest.mark.parametrize("change, expected", [
    ({3: {"complete": False}}, 4), ({3: None}, 4),
    ({3: {"by": "person"}, 5: {"by": "person"}}, 4), ({}, 0)])
def test_the_ten_days_start_again_after_a_bad_one(life, change, expected):
    for number in range(20):
        how = change.get(number, {})
        if how is not None:
            done(life.store, after(number), **how)
    assert first_clean_day(life.store) == after(expected)


def test_the_first_round_counts_from_the_first_clean_day(life, verdicts):
    life.morning()
    life.morning(complete=False)
    life.lesson(after(6))
    life.run(10)  # Days 2 to 11 are clean, which the morning of day 12 sees.
    assert life.count("LOOP_ROUND") == 0
    life.run(3)
    rounds = life.store.all("LOOP_ROUND")
    assert [(r["_key"], r["against"], r["first_day"]) for r in rounds] == [
        ("loop:round:scanner:plain-1:1", None, str(after(2))),
        ("loop:round:lessons:lessons-1:1", "plain-1", str(after(6)))]
    coins = facts_sheet(after(2))["coins"]
    assert rounds[0]["groups"] == make_groups({c: row["vol90"] for c, row in coins.items()},
                                              {c: row["dvol30"] for c, row in coins.items()})
    assert rounds[0]["groups"] != rounds[1]["groups"]


def test_a_round_starts_with_the_first_forecast_that_exists(life):
    life.silent = {(after(12), "plain-2"), (after(13), "plain-2")}
    life.run(12)
    life.versions["scanner"] = NEW
    note_versions(life.store, life.versions, after(12), at(after(12), 7))
    life.answer("new_version", True, at(after(12), 7, 5))
    life.run(4)
    assert life.store.get("loop:round:scanner:plain-2:1")["first_day"] == str(after(14))


def test_nothing_counts_before_the_loop_has_run_clean(life):
    life.morning()
    life.versions["scanner"] = NEW
    life.morning()
    life.answer("new_version", True, at(after(1), 12))
    for _ in range(12):
        life.morning(complete=False)
    assert life.count("LOOP_ROUND") == 0


# --- Reviews ------------------------------------------------------------------------------------


def test_day_28_uses_the_first_21_mornings(life, verdicts):
    life.run(28)
    assert life.ran == []
    life.morning()
    (review,) = life.ran
    assert (review["experiment"], review["arm"], review["round"], review["review_day"],
            review["day"], review["result"], review["mornings"]) == (
        "scanner", "plain-1", 1, 28, str(after(28)), "NOT_YET", 21)
    seed = "scanner:plain-1:1:28"
    assert verdicts.days(seed) == [after(number) for number in range(21)]
    morning, day = verdicts.seen[seed].mornings[0][3], after(3)
    chances = life.store.get(f"loop:{day}:forecast:plain-1")["forecasts"]
    assert morning.sides == side({coin: row["p7"] for coin, row in chances.items()})
    assert morning.moved == side(moves(day))
    assert morning.rivals == rival_sides(facts_sheet(day)) and set(morning.rivals) == set(RIVALS)
    assert verdicts.seen[seed].groups == life.store.get("loop:round:scanner:plain-1:1")["groups"]


def test_reviews_come_on_days_28_56_and_84(life, verdicts):
    life.run(85)
    assert [(r["review_day"], r["day"], r["mornings"]) for r in life.ran] == [
        (28, str(after(28)), 21), (56, str(after(56)), 49), (84, str(after(84)), 77)]


def test_a_coin_without_an_outcome_is_unknown_in_the_test(life, verdicts, monkeypatch):
    real = grade
    monkeypatch.setattr(f"{__name__}.grade", lambda chances, start, end: real(
        chances, start, {**end, "SOL": None}))
    life.run(29)
    morning = verdicts.seen["scanner:plain-1:1:28"].mornings[0][0]
    others = {coin: move for coin, move in moves(FIRST).items() if coin != "SOL"}
    assert morning.moved == {**side(others), "SOL": None}


def test_a_review_waits_for_90_percent_of_its_mornings(life, verdicts):
    life.unpriced = {after(5), after(9), after(14)}  # 18 of 21 are graded; 19 are needed.
    life.run(29)
    assert life.ran == []
    life.morning()
    (review,) = life.ran
    assert (review["day"], review["mornings"]) == (str(after(29)), 19)
    # The day of waiting let one more morning in.
    assert verdicts.days("scanner:plain-1:1:28")[-1] == after(21)
    life.until(after(57))
    assert [r["day"] for r in life.ran] == [str(after(29)), str(after(56))]


def test_two_lost_mornings_do_not_hold_a_review_up(life, verdicts):
    life.unpriced, life.silent = {after(5)}, {(after(9), "plain-1")}
    life.run(29)
    assert [(r["day"], r["mornings"]) for r in life.ran] == [(str(after(28)), 19)]


def test_a_long_outage_moves_a_review_back(life, verdicts):
    life.unpriced = {after(number) for number in range(10, 50)}
    life.run(80)
    # Day 28 needs 19 graded mornings: 10 before the outage and 9 after it.
    assert [(r["review_day"], r["day"]) for r in life.ran] == [(28, str(after(66)))]


def test_a_day_ahead_grade_never_counts_for_a_review(life, verdicts):
    life.run(28)
    rows = life.store._rows
    for key in [key for key in rows if ":grade:7:" in key]:
        del rows[key]
    assert life.count("LOOP_GRADE") == 21
    life.morning()
    assert life.ran == []


def test_the_lessons_experiment_needs_both_scanners(life, verdicts):
    life.lesson(FIRST)
    life.silent = {(after(4), "plain-1"), (after(11), "lessons-1"), (after(12), "plain-1")}
    life.run(29)
    assert [r["arm"] for r in life.ran] == ["plain-1"]  # 19 mornings. Together they have 18.
    life.morning()
    assert [(r["experiment"], r["mornings"]) for r in life.ran] == [
        ("scanner", 19), ("lessons", 19)]
    with_lessons, without = verdicts.seen["lessons:lessons-1:1:28"].mornings
    assert [m.day for m in with_lessons] == [m.day for m in without]
    assert with_lessons[0].sides != without[0].sides
    chances = life.store.get(f"loop:{FIRST}:forecast:lessons-1")["forecasts"]
    assert with_lessons[0].sides == side({coin: row["p7"] for coin, row in chances.items()})


@pytest.mark.parametrize("result", ["PASS", "FAIL"])
def test_a_pass_or_a_fail_ends_the_experiment(life, verdicts, result):
    verdicts.wanted = {"scanner:plain-1:1:56": result}
    life.run(100)
    assert [r["review_day"] for r in life.ran] == [28, 56]
    assert life.count("LOOP_ROUND") == 1


def test_round_two_uses_only_its_own_days_and_new_groups(life, verdicts):
    life.run(84 + 29)
    first, second = life.store.all("LOOP_ROUND")
    assert (second["round"], second["first_day"], second["against"]) == (2, str(after(84)), None)
    assert second["groups"] != first["groups"]
    seed = "scanner:plain-1:2:28"
    assert verdicts.days(seed) == [after(84 + number) for number in range(21)]
    assert verdicts.seen[seed].groups == second["groups"]


def test_a_late_last_review_starts_round_two_on_its_own_day(life, verdicts):
    life.unpriced = {after(number) for number in range(60, 70)}
    life.run(90)
    assert life.ran[-1]["review_day"] == 84
    assert life.store.all("LOOP_ROUND")[-1]["first_day"] == life.ran[-1]["day"] != str(after(84))


def test_no_pass_in_round_two_is_a_fail(life, verdicts):
    life.lesson(FIRST)
    life.run(84 * 2 + 1)
    for experiment, arm in (("scanner", "plain-1"), ("lessons", "lessons-1")):
        results = [r["result"] for r in life.ran if r["experiment"] == experiment]
        assert results == ["NOT_YET"] * 5 + ["FAIL"]
        assert life.store.get(f"loop:review:{experiment}:{arm}:2:84")["result"] == "FAIL"
    assert life.count("LOOP_ROUND") == 4
    assert not lessons_on(life.store) and "scanner" in pauses(life.store)
    life.run(30)
    assert len(life.ran) == 12


def test_a_review_is_not_due_without_a_morning_sheet(life, verdicts):
    life.run(28)
    note_versions(life.store, life.versions, after(28), at(after(28)))
    assert due_reviews(life.store, after(28)) == []
    life.facts(after(28))
    assert len(due_reviews(life.store, after(28))) == 1


def test_a_review_is_recorded_once_and_never_early(life, verdicts):
    life.run(28)
    due = {"experiment": "scanner", "arm": "plain-1", "against": None, "round": 1,
           "review_day": 28}
    with pytest.raises(ValueError):
        run_review(life.store, due, after(27), at(after(27)))
    assert life.count("LOOP_REVIEW") == 0
    life.morning()
    verdicts.wanted = {"scanner:plain-1:1:28": "PASS"}  # A second look would say otherwise.
    again = run_review(life.store, due, after(28), at(after(28), 12))
    assert again == life.ran[0] and life.count("LOOP_REVIEW") == 1


def test_the_same_records_give_the_same_review(monkeypatch):
    monkeypatch.setattr(skill_test, "SHUFFLES", 200)
    one, other = Life(), Life()
    for life in (one, other):
        life.skill = {"plain-1": 0.52}
        life.run(57)
    assert one.ran == other.ran and len(one.ran) == 2
    assert one.ran[0]["distance"] is not None


# --- After a takeover ---------------------------------------------------------------------------


def taken_over(life, verdicts):
    """The lessons pass on day 28 and the owner says yes that afternoon."""
    life.lesson(FIRST)
    verdicts.wanted = {"lessons:lessons-1:1:28": "PASS"}
    life.run(29)
    life.answer("lessons_take_over", True, at(after(28), 15))
    return after(29)


def test_after_a_takeover_the_old_scanner_runs_28_more_days(life, verdicts):
    takeover = taken_over(life, verdicts)
    assert [arm.role for arm in arms(life.store, after(28))] == ["official", "challenger"]
    in_charge = Arm("lessons-1", VERSIONS["scanner"], True, "official")
    old = Arm("plain-1", VERSIONS["scanner"], False, "background")
    assert arms(life.store, takeover) == [in_charge, old]
    assert arms(life.store, takeover + 27 * DAY) == [in_charge, old]
    assert arms(life.store, takeover + 28 * DAY) == [in_charge]


def test_a_yes_before_seven_counts_from_that_same_morning(life):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    life.lesson(FIRST)
    life.review("lessons", "lessons-1", "PASS", after(28), review_day=28)
    raise_asks(life.store, after(28), at(after(28)))
    life.answer("lessons_take_over", True, run_time(after(29)) - timedelta(minutes=1))
    assert [arms(life.store, after(n))[0].name for n in (28, 29)] == ["plain-1", "lessons-1"]


@pytest.mark.parametrize("old, new, expected", [
    (0.9, 0.5, True), (0.5, 0.9, False), (0.6, 0.6, False)])
def test_a_gain_that_does_not_hold_is_reported(life, verdicts, old, new, expected):
    life.skill = {"plain-1": new, "lessons-1": old}  # The other way round before the takeover.
    takeover = taken_over(life, verdicts)
    assert not not_holding(life.store, after(28))
    life.skill = {"plain-1": old, "lessons-1": new}
    life.copies = {"plain-1": "lessons-1"} if old == new else {}  # Equal is not higher.
    life.until(takeover + 13 * DAY)  # Six background mornings are graded.
    assert not not_holding(life.store, life.day)
    life.morning()
    assert not_holding(life.store, takeover + 13 * DAY) is expected
    life.run(60)
    assert not_holding(life.store, life.day) is expected
    assert not not_holding(life.store, takeover + 5 * DAY)  # Too few mornings by then.


def test_the_scanner_that_took_over_is_tested_from_that_day(life, verdicts):
    takeover = taken_over(life, verdicts)
    life.run(1)
    assert life.store.all("LOOP_ROUND")[-1]["_key"] == "loop:round:scanner:lessons-1:1"
    assert life.store.all("LOOP_ROUND")[-1]["first_day"] == str(takeover)
    life.until(takeover + 60 * DAY)
    after_it = [r for r in life.ran if r["day"] >= str(takeover)]
    assert [(r["experiment"], r["arm"], r["review_day"]) for r in after_it] == [
        ("scanner", "lessons-1", 28), ("scanner", "lessons-1", 56)]
    assert verdicts.days("scanner:lessons-1:1:28")[0] == takeover


def test_a_no_to_the_takeover_leaves_everything_as_it_was(life, verdicts):
    life.lesson(FIRST)
    verdicts.wanted = {"lessons:lessons-1:1:28": "PASS"}
    life.run(29)
    life.answer("lessons_take_over", False, at(after(28), 15))
    life.run(5)
    assert [arm.name for arm in arms(life.store, life.day)] == ["plain-1", "lessons-1"]
    assert open_asks(life.store, at(life.day)) == []


def test_the_takeover_question_says_that_there_is_no_way_back(life, verdicts):
    life.lesson(FIRST)
    verdicts.wanted = {"lessons:lessons-1:1:28": "PASS"}
    life.run(29)
    question = life.the_ask("lessons_take_over", at(after(28)))["question"]
    assert "cannot be undone" in question and "2.5%" not in question
    assert f"on {after(28).day} {after(28):%B %Y}" in question  # When the test was.
    assert "since then" not in question  # One morning says nothing yet.


@pytest.mark.parametrize("plain, lessons, held", [(0.9, 0.5, False), (0.5, 0.9, True)])
def test_a_takeover_question_that_comes_back_says_how_both_did_since(
        life, verdicts, plain, lessons, held):
    life.lesson(FIRST)
    verdicts.wanted = {"lessons:lessons-1:1:28": "PASS"}
    life.until(after(21))  # The test on day 28 uses these mornings.
    life.skill = {"plain-1": plain, "lessons-1": lessons}
    life.until(after(43))  # The first question ran out unanswered.
    question = life.the_ask("lessons_take_over", at(after(42)))["question"]
    assert life.count("LOOP_ASK") == 2
    both = [fmean(grade["score"] for grade in life.store.all("LOOP_GRADE")
                  if (grade["arm"], grade["horizon"]) == (arm, 7) and grade["day"] >= str(
                      after(21))) for arm in ("lessons-1", "plain-1")]
    assert ("On the 15 mornings graded since then, it was right {:.1f} times in every 100, and "
            "the present scanner {:.1f} times.").format(*(100 * each for each in both)) in question
    assert ("The gain has not held since then." in question) is not held


def test_a_failed_scanner_keeps_its_stop_until_the_morning_another_takes_over(life, verdicts):
    life.lesson(FIRST)
    verdicts.wanted = {"scanner:plain-1:1:56": "FAIL", "lessons:lessons-1:1:56": "PASS"}
    life.run(57)
    question = life.the_ask("lessons_take_over", at(after(56)))["question"]
    assert "failed its own test" in question
    life.answer("lessons_take_over", True, at(after(56), 15))
    assert "scanner" in pauses(life.store)  # Today's ideas are still the failed scanner's.
    life.morning()
    assert pauses(life.store) == {}


# --- Pauses and money ---------------------------------------------------------------------------


def test_a_failed_scanner_stops_money_for_new_ideas_but_not_forecasts(life, verdicts):
    verdicts.wanted = {"scanner:plain-1:1:56": "FAIL"}
    life.run(56)
    assert pauses(life.store) == {} and money_problem(life.store, "event") is None
    life.morning()
    assert list(pauses(life.store)) == ["scanner"]
    for kind in ("strength", "event", "pressure", "mispriced"):
        assert money_problem(life.store, kind) == pauses(life.store)["scanner"]
    life.run(3)
    assert life.store.get(f"loop:{after(59)}:forecast:plain-1")
    assert open_asks(life.store, at(after(59))) == []  # No restart: it needs a replacement.
    reason = pauses(life.store)["scanner"]
    assert "LOOP_SEATS_JSON" in reason and "The question for your yes then appears" in reason
    with pytest.raises(ValueError):
        add_pause(life.store, "scanner", "-", at(after(59)))


def test_what_a_pause_stops(life):
    add_pause(life.store, "steady", "The steady part fell 15%.", NOW)
    assert money_problem(life.store, "event") is None
    add_pause(life.store, "type:event", "News ideas lost money.", NOW)
    assert money_problem(life.store, "event") == "News ideas lost money."
    assert money_problem(life.store, "strength") is None
    add_pause(life.store, "ideas", "The ideas lost 2% of the account.", NOW)
    assert money_problem(life.store, "event") == "The ideas lost 2% of the account."
    assert money_problem(life.store, "strength") == "The ideas lost 2% of the account."
    assert pauses(life.store) == {
        "steady": "The steady part fell 15%.", "type:event": "News ideas lost money.",
        "ideas": "The ideas lost 2% of the account."}


def test_a_pause_asks_at_once_and_a_second_one_changes_nothing(any_store):
    for reason in ("The ideas lost 2.1%.", "The ideas lost 2.4%."):
        add_pause(any_store, "ideas", reason, NOW)
    assert [(p["scope"], p["n"]) for p in any_store.all("LOOP_PAUSE")] == [("ideas", 1)]
    assert pauses(any_store) == {"ideas": "The ideas lost 2.1%."}
    (request,) = open_asks(any_store, NOW)
    assert request["what"] == "restart_ideas" and "The ideas lost 2.1%." in request["question"]


@pytest.mark.parametrize("scope", ["type:luck", "type:", "money", ""])
def test_only_what_can_be_restarted_can_be_paused(life, scope):
    with pytest.raises(ValueError):
        add_pause(life.store, scope, "-", NOW)
    assert life.store.all("LOOP_PAUSE") == []


@pytest.mark.parametrize("scope, what", [
    ("steady", "restart_steady"), ("ideas", "restart_ideas"), ("type:event", "restart_type")])
def test_restarting_ideas_starts_the_loss_count_again(any_store, scope, what):
    add_pause(any_store, scope, "It lost too much.", NOW)
    assert restarted_at(any_store, scope) is None
    (request,) = open_asks(any_store, NOW)
    assert request["what"] == what
    yes_at = NOW + timedelta(days=2, minutes=7)
    assert record_answer(any_store, request["ask_id"], True, yes_at)
    assert pauses(any_store) == {} and restarted_at(any_store, scope) == yes_at
    # That yes ended one pause. A later one needs its own.
    later = yes_at + 40 * DAY
    add_pause(any_store, scope, "It lost too much again.", later)
    assert pauses(any_store) == {scope: "It lost too much again."}
    assert restarted_at(any_store, scope) == yes_at
    (request,) = open_asks(any_store, later)
    assert record_answer(any_store, request["ask_id"], False, later)
    assert scope in pauses(any_store) and restarted_at(any_store, scope) == yes_at
    assert [p["n"] for p in any_store.all("LOOP_PAUSE")] == [1, 2]
    # The latest yes is the one that counts.
    raise_asks(any_store, FIRST, later + 28 * DAY)
    (request,) = open_asks(any_store, later + 28 * DAY)
    assert record_answer(any_store, request["ask_id"], True, later + 29 * DAY)
    assert restarted_at(any_store, scope) == later + 29 * DAY and pauses(any_store) == {}


def test_a_yes_restarts_only_the_pause_it_names(life):
    for scope in ("ideas", "type:event", "type:strength"):
        add_pause(life.store, scope, "It lost too much.", NOW)
    ids = {request["detail"].get("kind"): request["ask_id"]
           for request in open_asks(life.store, NOW)}
    assert record_answer(life.store, ids["event"], True, NOW)
    assert set(pauses(life.store)) == {"ideas", "type:strength"}
    assert restarted_at(life.store, "type:strength") is None


def test_a_pause_is_asked_about_again_when_the_request_ran_out(life):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    add_pause(life.store, "ideas", "The ideas lost 2%.", NOW)
    for days, expected in ((13, 1), (14, 2)):
        raise_asks(life.store, after(days), NOW + days * DAY)
        assert life.count("LOOP_ASK") == expected
    assert len(open_asks(life.store, NOW + 14 * DAY)) == 1


# --- Growing ------------------------------------------------------------------------------------


def grow_asked(life, day=None):
    day = day or after(60)
    raise_asks(life.store, day, at(day))
    return [request for request in open_asks(life.store, at(day)) if request["what"] == "grow"]


def ready_to_grow(life, results=(0.5, -0.4) * 10, **ideas):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    life.review("scanner", "plain-1", "PASS", after(56))
    life.ideas(results, **ideas)
    return life


def test_growing_is_asked_after_a_pass_and_20_ideas_that_made_money(life):
    (request,) = grow_asked(ready_to_grow(life))
    for words in ("20 finished ideas", "0.05 for every 1.00 at risk", "from 2.5% to 5%",
                  "from 0.25% to 0.5%", "up to 15% of the account instead of 7.5%"):
        assert words in request["question"]
    assert not is_grown(life.store)
    assert record_answer(life.store, request["ask_id"], True, at(after(61)))
    assert is_grown(life.store)
    assert grow_asked(life, after(90)) == [] and life.count("LOOP_ASK") == 1


@pytest.mark.parametrize("results", [
    [0.5] * (GROW_MIN_IDEAS - 1), [0.5] * (GROW_MIN_IDEAS - 1) + [None] * 5,
    [0.4, -0.4] * 10, [0.4, -0.5] * 20, []])
def test_growing_is_not_asked_without_20_ideas_that_made_money(life, results):
    assert grow_asked(ready_to_grow(life, results)) == []


def test_growing_is_not_asked_without_a_pass_of_the_official_scanner(life):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    life.lesson(FIRST)
    life.ideas([0.5] * 20)
    life.review("scanner", "plain-1", "NOT_YET", after(56))
    life.review("lessons", "lessons-1", "PASS", after(56))
    assert grow_asked(life) == []
    life.review("scanner", "plain-1", "PASS", after(84), review_day=84)
    assert len(grow_asked(life, after(84))) == 1


def test_growing_is_not_asked_while_ideas_are_paused(life):
    ready_to_grow(life)
    add_pause(life.store, "ideas", "The ideas lost 2%.", at(after(59)))
    assert grow_asked(life) == []
    life.answer("restart_ideas", True, at(after(60)))
    assert len(grow_asked(life)) == 1


def test_an_idea_that_was_brought_back_counts_once(life):
    """Design section 13: one result per idea, from the first decision."""
    ready_to_grow(life, [0.5] * 19)
    life.ideas([0.5] * 5, day=after(8), back_again=f"{FIRST}-plain-1-0")
    assert grow_asked(life) == []
    life.ideas([0.5], day=after(9))
    (request,) = grow_asked(life)
    assert "20 finished ideas" in request["question"]


def test_the_scanner_that_took_over_earns_the_larger_size_itself(life):
    """It has not passed its own forecasting test yet, and the ideas so far were not its own."""
    (request,) = grow_asked(ready_to_grow(life))
    assert record_answer(life.store, request["ask_id"], True, at(after(60)))
    life.lesson(FIRST)
    life.review("lessons", "lessons-1", "PASS", after(60))
    raise_asks(life.store, after(60), at(after(60)))
    assert "go back to 2.5%" in life.the_ask("lessons_take_over", at(after(60)))["question"]
    life.answer("lessons_take_over", True, at(after(60)))
    life.facts(after(60))
    assert is_grown(life.store)  # Until the morning on which the other one starts.
    life.facts(after(61))
    assert not is_grown(life.store)
    life.review("scanner", "lessons-1", "PASS", after(120))
    assert grow_asked(life, after(120)) == []  # The 20 ideas were the other scanner's.
    life.ideas([0.5] * 20, day=after(70), arm="lessons-1")
    (request,) = grow_asked(life, after(120))
    assert record_answer(life.store, request["ask_id"], True, at(after(120)))
    assert is_grown(life.store)


def test_the_question_about_growing_says_when_a_yes_changes_nothing_yet(life):
    (request,) = grow_asked(ready_to_grow(life))
    assert "Both judges have to pass the mistake test" in request["question"]
    life.answer("grow", False, at(after(60)))
    for seat in ("judge_lead", "judge_second"):
        practise(life.store, seat, VERSIONS[seat])
    (request,) = grow_asked(life, after(89))
    assert "mistake test" not in request["question"]


def test_growing_cannot_be_approved_once_its_reason_is_gone(life):
    (request,) = grow_asked(ready_to_grow(life, [0.1] * 20))
    now = at(after(61))
    add_pause(life.store, "ideas", "The ideas lost 2%.", now)
    assert not record_answer(life.store, request["ask_id"], True, now)
    life.answer("restart_ideas", True, now)
    assert life.the_ask("grow", now) == request  # The same one: it was never answered.
    life.ideas([-1.0] * 5, day=after(8))
    assert open_asks(life.store, now) == []
    assert not record_answer(life.store, request["ask_id"], True, now)
    assert not is_grown(life.store)


def test_another_scanner_does_not_inherit_what_the_old_one_proved(life):
    (request,) = grow_asked(ready_to_grow(life))
    assert record_answer(life.store, request["ask_id"], True, at(after(60)))
    changed = {**VERSIONS, "scanner": NEW}
    note_versions(life.store, changed, after(70), at(after(70)))
    assert "go back to 2.5%" in life.the_ask("new_version", at(after(70)))["question"]
    assert is_grown(life.store)
    life.answer("new_version", True, at(after(70)))
    note_versions(life.store, changed, after(71), at(after(71)))
    assert not is_grown(life.store)
    life.review("scanner", "plain-2", "PASS", after(130))
    assert grow_asked(life, after(130)) == []  # The 20 ideas were the old scanner's.
    life.ideas([0.5] * 20, day=after(131), arm="plain-2")
    assert len(grow_asked(life, after(132))) == 1


# --- The judges ---------------------------------------------------------------------------------


def practise(store, seat, version, pairs=24, catches=17, alarms=5):
    """What this judge answered: one memo with a planted error and one clean one per pair."""
    for n in range(1, pairs + 1):
        for memo, found in (("a", {"caught": n <= catches, "false_alarm": None}),
                            ("b", {"caught": None, "false_alarm": n <= alarms})):
            store.put("LOOP_PRACTICE_ANSWER", f"loop:practice:{n}:{memo}:{seat}:{version}",
                      {"n": n, "memo": memo, "seat": seat, "version": version, **found}, NOW)


def test_both_judges_must_have_passed_in_their_present_versions(life):
    assert not judges_passed(life.store, VERSIONS)
    practise(life.store, "judge_lead", VERSIONS["judge_lead"])
    assert not judges_passed(life.store, VERSIONS)
    practise(life.store, "judge_second", VERSIONS["judge_second"], pairs=23)
    assert not judges_passed(life.store, VERSIONS)
    practise(life.store, "judge_second", VERSIONS["judge_second"])
    assert judges_passed(life.store, VERSIONS)
    assert not judges_passed(life.store, {**VERSIONS, "judge_lead": "JUDGE_V1-new"})
    practise(life.store, "judge_lead", "JUDGE_V1-new", catches=16)
    assert not judges_passed(life.store, {**VERSIONS, "judge_lead": "JUDGE_V1-new"})
    assert not judges_passed(life.store, {"judge_second": VERSIONS["judge_second"]})
    assert not judges_passed(life.store, {})


# --- What the owner reads -----------------------------------------------------------------------


def test_every_question_says_what_yes_and_no_do_and_when_it_ends(life):
    note_versions(life.store, VERSIONS, FIRST, NOW)
    life.lesson(FIRST)
    life.review("scanner", "plain-1", "PASS", after(56))
    life.review("lessons", "lessons-1", "PASS", after(56))
    life.ideas([0.5] * 20)
    now = at(after(57), 8, 10)
    raise_asks(life.store, after(57), now)
    for scope in ("steady", "ideas", "type:strength", "type:pressure", "type:event",
                  "type:mispriced"):
        add_pause(life.store, scope, "It lost too much.", now)
    note_versions(life.store, dict.fromkeys(VERSIONS, NEW), after(57), now)
    waiting = life.store.all("LOOP_ASK")  # Growing is no longer open: the ideas are paused.
    assert {request["what"] for request in waiting} == {
        "grow", "restart_steady", "restart_ideas", "restart_type", "lessons_take_over",
        "new_version"} and len(waiting) == 12
    for request in waiting:
        question = request["question"]
        assert "A yes " in question and "A no " in question
        assert question.endswith("This question ends on 16 March 2027 at 09:10 New York time. No "
                                 "answer by then counts as a no.")
        for code in ("_", "plain-", "lessons-", "LOOP", "-eee", "None", "  ", "arm ", "0000"):
            assert code not in question, question
        assert all(part[0].isupper() for part in question.split(". ")), question


@pytest.mark.parametrize("answered, expected", [
    ({"pairs": 0}, "It must then pass the mistake test"),
    ({"catches": 17}, "It has already passed the mistake test"),
    ({"catches": 16}, "It has already failed the mistake test")])
def test_the_question_about_a_judge_says_how_it_did_before(life, answered, expected):
    """A judge that comes back keeps its result, so a yes can bring the money back at once."""
    note_versions(life.store, VERSIONS, FIRST, NOW)
    practise(life.store, "judge_lead", "JUDGE_V1-new", **answered)
    note_versions(life.store, {**VERSIONS, "judge_lead": "JUDGE_V1-new"}, after(1), at(after(1)))
    question = life.the_ask("new_version", at(after(1)))["question"]
    assert expected in question and question.count("mistake test") == 1


# --- Broken off, repeated, and on a real ledger -------------------------------------------------


class Died(BaseException):
    """The process ended here."""


class Fragile(MemoryStore):
    """Dies at a chosen write."""

    left = None

    @contextmanager
    def transaction(self):
        with super().transaction() as tx:
            yield SimpleNamespace(get=tx.get, all=tx.all, last=tx.last,
                                  put=lambda *record: self._put(tx, record))

    def _put(self, tx, record):
        if self.left is not None:
            self.left -= 1
            if self.left < 0:
                raise Died
        return tx.put(*record)


def the_day_of_everything(life):
    """A morning step on which a round ends and the next one starts, a takeover and a restart
    are asked, and a new version waits."""
    day = life.day
    note_versions(life.store, {**VERSIONS, "scanner": NEW, "writer": NEW}, day, at(day))
    add_pause(life.store, "ideas", "The ideas lost 2%.", at(day))
    life.review_step(day)


def test_stopping_at_every_write_loses_and_repeats_nothing(monkeypatch):
    Verdicts(monkeypatch, **{"lessons:lessons-1:1:84": "PASS"})
    life = Life(Fragile())
    life.lesson(FIRST)
    life.run(84)
    life.facts(life.day)
    life.grades(life.day - 7 * DAY, at(life.day))
    rows, before = life.store._rows, dict(life.store._rows)
    the_day_of_everything(life)
    expected = dict(rows)
    new = [key for key in rows if key not in before]
    assert {key.split(":")[1] for key in new} == {"ask", "pause", "review", "round"}
    the_day_of_everything(life)
    assert rows == expected  # A second call changes nothing.
    for write in range(len(new)):
        rows.clear()
        rows.update(before)
        life.store.left = write
        with pytest.raises(Died):
            the_day_of_everything(life)
        life.store.left = None
        assert ("loop:review:scanner:plain-1:1:84" in rows) == (
            "loop:round:scanner:plain-1:2" in rows)
        assert ("loop:pause:ideas:1" in rows) == ("loop:ask:restart_ideas:1:1" in rows)
        the_day_of_everything(life)
        assert rows == expected, write


def test_the_ledger_gives_the_same_answers(ledger, monkeypatch):
    monkeypatch.setattr(skill_test, "SHUFFLES", 50)
    lives = [Life(), Life(ledger)]
    lives[0].lesson(after(2))
    lives[0].run(28)
    with ledger.transaction() as tx:  # One by one, these would take ten seconds.
        for key, (kind, packed, recorded) in lives[0].store._rows.items():
            tx.put(kind, key, json.loads(packed)["data"], recorded)
    lives[1].day = lives[0].day
    for life in lives:
        life.morning()
        life.ideas([0.5] * 20)
        add_pause(life.store, "type:event", "News ideas lost money.", at(after(28)))
    for kind in ("LOOP_SEAT", "LOOP_ROUND", "LOOP_REVIEW", "LOOP_ASK", "LOOP_PAUSE"):
        memory, real = ([{key: value for key, value in record.items() if key != "_recorded_at"}
                         for record in life.store.all(kind)] for life in lives)
        assert memory == real and memory, kind
    assert arms(lives[0].store, after(28)) == arms(ledger, after(28))


def test_every_function_works_inside_a_transaction_of_the_caller(ledger):
    """The hourly work reads, pauses and trades in one transaction. A second connection would
    wait for its lock for ever."""
    note_versions(ledger, VERSIONS, FIRST, NOW)
    with ledger.transaction() as tx:
        assert money_problem(tx, "event") is None and not is_grown(tx)
        add_pause(tx, "type:event", "News ideas lost money.", NOW)
        assert money_problem(tx, "event") == "News ideas lost money."
        assert restarted_at(tx, "type:event") is None and len(open_asks(tx, NOW)) == 1
        assert version_approved(tx, "scanner", VERSIONS["scanner"]) and len(arms(tx, FIRST)) == 1
    with pytest.raises(RuntimeError), ledger.transaction() as tx:
        add_pause(tx, "ideas", "The ideas lost 2%.", NOW)
        raise RuntimeError("the trade after it failed")
    assert list(pauses(ledger)) == ["type:event"]


def test_a_year_of_records_is_answered_quickly(monkeypatch):
    life = Life()
    Verdicts(monkeypatch)
    life.lesson(FIRST)
    monkeypatch.setattr(Life, "review_step", lambda self, day: None)
    life.run(364)
    life.facts(life.day)
    life.ideas([0.5] * 100)
    store, day, now = life.store, life.day, at(life.day)
    start_rounds(store, FIRST + 20 * DAY, now)
    calls = {
        "arms": lambda: arms(store, day), "pauses": lambda: pauses(store),
        "money": lambda: money_problem(store, "event"), "clean": lambda: first_clean_day(store),
        "due": lambda: due_reviews(store, day), "rounds": lambda: start_rounds(store, day, now),
        "asks": lambda: raise_asks(store, day, now), "holding": lambda: not_holding(store, day),
    }
    assert len(calls["due"]()) == 2
    life.review("lessons", "lessons-1", "PASS", after(200))
    raise_asks(store, after(200), at(after(200)))
    life.answer("lessons_take_over", True, at(after(200)))
    life.lesson(day, "L2")
    start_rounds(store, day, now)
    assert len(calls["due"]()) == 1 and store.all("LOOP_ROUND")[-1]["arm"] == "lessons-1"
    for name, call in calls.items():
        taken = []
        for _ in range(3):
            started = time.perf_counter()
            call()
            taken.append(time.perf_counter() - started)
        assert min(taken) < 1, name


# --- The whole life -----------------------------------------------------------------------------


def test_a_whole_life(monkeypatch):
    """With the real skill test: from the first morning to a replacement that fails."""
    monkeypatch.setattr(skill_test, "SHUFFLES", 400)
    life = Life()
    store, life.twice = life.store, True

    # Two days that do not count, then ten clean ones, of which one was started by hand.
    life.morning(complete=False)
    life.morning(started_by="person")
    life.morning(complete=False)
    life.calm_is_right = True  # The scanner is good, and a simple rule is better.
    life.skill = {"plain-1": 0.62}
    life.copies = {"lessons-1": "plain-1"}  # The lessons change nothing at first.
    life.run(3)
    life.morning(started_by="person")
    life.lesson(after(7))
    life.until(after(14))
    assert first_clean_day(store) == after(3)
    assert [(r["arm"], r["first_day"]) for r in store.all("LOOP_ROUND")] == [
        ("plain-1", str(after(3))), ("lessons-1", str(after(7)))]

    # Round 1: three reviews without a result, for both experiments.
    life.until(after(92))
    assert [(r["experiment"], r["review_day"], r["day"], r["result"]) for r in life.ran] == [
        (experiment, review_day, str(after(first + review_day)), "NOT_YET")
        for review_day in REVIEW_DAYS for experiment, first in (("scanner", 3), ("lessons", 7))]
    assert life.ran[0]["distance"] > life.ran[0]["limit"]  # Only the simple rule stopped it.
    assert life.ran[0]["rivals"]["calm"] > 0.98  # The middle coin counts half.
    assert [(r["round"], r["first_day"]) for r in store.all("LOOP_ROUND")][2:] == [
        (2, str(after(87))), (2, str(after(91)))]
    assert open_asks(store, at(after(91))) == [] and pauses(store) == {}

    # Round 2: the simple rule stops working and the scanner passes. The owner lets it grow.
    life.calm_is_right = False
    life.ideas([0.6, -0.3] * 11)
    life.copies = {}
    life.skill = {"plain-1": 0.62, "lessons-1": 0.62}
    while not life.ran[-1]["result"] == "PASS" and life.day < after(172):
        life.morning()
    passed = life.ran[-1]
    assert (passed["experiment"], passed["round"], passed["result"]) == ("scanner", 2, "PASS")
    now = at(life.day - DAY, 20)
    assert not is_grown(store)
    life.answer("grow", True, now)
    assert is_grown(store) and open_asks(store, now) == []

    # The lessons start to help, and the scanner that reads them takes over.
    life.skill["lessons-1"] = 0.9
    while not life.ran[-1]["experiment"] == "lessons" or life.ran[-1]["result"] != "PASS":
        assert life.day < after(176)
        life.morning()
    now = at(life.day - DAY, 20)
    life.answer("lessons_take_over", True, now)
    takeover = life.day
    life.run(10)
    assert [(arm.name, arm.role) for arm in arms(store, takeover)] == [
        ("lessons-1", "official"), ("plain-1", "background")]
    assert not is_grown(store)  # That was for the scanner without lessons.

    # The gain does not hold.
    life.skill = {"plain-1": 0.9, "lessons-1": 0.55}
    life.run(25)
    assert not_holding(store, life.day)
    assert [arm.name for arm in arms(store, life.day)] == ["lessons-1"]
    assert store.all("LOOP_ROUND")[-1]["first_day"] == str(takeover)

    # A new version waits for its yes, without forecasts, and starts at day zero.
    life.versions["scanner"] = NEW
    life.run(2)
    assert not version_approved(store, "scanner", NEW)
    assert store.get(f"loop:{life.day - DAY}:forecast:lessons-1") is None
    life.answer("new_version", True, at(life.day - DAY, 20))
    life.lesson(life.day + 3 * DAY, "L2")
    life.skill = {"plain-2": 0.3, "lessons-2": 0.3}
    start = life.day
    life.run(57)
    assert store.get("loop:round:scanner:plain-2:1")["first_day"] == str(start)
    assert store.get("loop:round:lessons:lessons-2:1")["first_day"] == str(start + 3 * DAY)
    assert not is_grown(store)

    # It is worse than guessing: no more money for its ideas, and it goes on forecasting.
    assert store.get("loop:review:scanner:plain-2:1:28")["result"] == "NOT_YET"
    failed = store.get("loop:review:scanner:plain-2:1:56")
    assert (failed["result"], failed["day"]) == ("FAIL", str(start + 56 * DAY))
    assert "failed its forecasting test" in money_problem(store, "strength")
    life.run(3)
    assert store.get(f"loop:{life.day - DAY}:forecast:plain-2")
    assert [r["review_day"] for r in life.ran if r["arm"] == "plain-2"] == [28, 56]
