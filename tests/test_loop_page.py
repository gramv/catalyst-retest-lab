"""The owner's page: what it shows, who may see it, and the one place where a yes counts."""

import asyncio
import base64
import hashlib
import json
import random
import re
import sys
import time
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from catalyst_lab.loop import reviews
from catalyst_lab.loop.days import NEW_YORK
from catalyst_lab.loop.grading import grade
from catalyst_lab.loop.model import StepState
from catalyst_lab.loop.page import create_loop_app, page_data
from catalyst_lab.loop.reviews import add_pause, approved, ask, open_asks
from catalyst_lab.loop.rules import COINS
from catalyst_lab.loop.settings import LoopSettings
from catalyst_lab.loop.store import MemoryStore
from tests.loop_kit import Clock, facts_sheet

TODAY = date(2027, 1, 12)  # A Tuesday.
DAY = timedelta(days=1)
SECRET = "correct horse battery staple"
VERSIONS = {"scanner": "SCANNER_V1-aaa", "judge_lead": "JUDGE_V1-bbb",
            "judge_second": "JUDGE_V1-ccc", "writer": "WRITER_V1-ddd"}
JUDGES = ("judge_lead", "judge_second")
HOME = "https://loop.example"


def at(day, hour=9, minute=15):
    """A New York time."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=NEW_YORK)


NOW = at(TODAY)


# --- Made-up records ------------------------------------------------------------------------------


class World:
    """A store with the records that a test needs, in the shapes of the plan's record table."""

    def __init__(self, started=TODAY - 5 * DAY, rehearsal=False):
        self.store = MemoryStore()
        self.put("LOOP_START", "loop:start", at(started, 6, 30),
                 start_cash="100000", rehearsal=rehearsal)

    def put(self, kind, key, when, /, **body):
        assert self.store.put(kind, key, body, when), key

    def seats(self, day=TODAY - 5 * DAY, **versions):
        for seat, version in (versions or VERSIONS).items():
            number = 1 + sum(r["seat"] == seat for r in self.store.all("LOOP_SEAT"))
            self.put("LOOP_SEAT", f"loop:seat:{seat}:{number}", at(day, 7, 5), seat=seat,
                     version=version, n=number, how="first" if number == 1 else "yes", day=day)

    def facts(self, day=TODAY, **changes):
        self.store.put("LOOP_FACTS", f"loop:{day}:facts", facts_sheet(day, **changes),
                       at(day, 7, 6))

    def value(self, day=TODAY, value="100000", prices=None):
        self.put("LOOP_VALUE", f"loop:{day}:value", at(day, 7, 6), value=value, cash=value,
                 steady="0", ideas="0", steady_gain="0", ideas_gain="0", prices=prices or {})

    def hour(self, day=TODAY, hour=9, value="100000", steady_gain="0", ideas_gain="0",
             problems=(), waiting=None):
        moment = at(day, hour, 0)
        self.put("LOOP_HOUR", f"loop:hour:{moment.astimezone(UTC).isoformat()}", at(day, hour, 5),
                 hour=moment, problems=list(problems), waiting=waiting or {}, no_price=[],
                 no_candle=[], value=value, steady_gain=steady_gain, ideas_gain=ideas_gain)

    def fill(self, side, coin, qty, price, cost, when, part="ideas", idea_id=None, reason="-"):
        fill_id = f"{idea_id or part + ':' + coin + ':' + when.isoformat()}:{side}"
        self.put("LOOP_FILL", f"loop:fill:{fill_id}", when, fill_id=fill_id, part=part, coin=coin,
                 side=side, qty=qty, price=price, cost=cost, at=when, idea_id=idea_id,
                 reason=reason)

    def forecast(self, day=TODAY, arm="plain-1", chances=None, **body):
        chances = chances or {coin: 0.4 + n / 200 for n, coin in enumerate(COINS)}
        self.put("LOOP_FORECAST", f"loop:{day}:forecast:{arm}", at(day, 7, 40), **{
            "arm": arm, "version": "-", "market_view": "A falling market.", "cash_better": True,
            "what_changed": "Little.", "open_ideas": [], "lessons_shown": [],
            "forecasts": {coin: {"p7": p, "p1": 0.5} for coin, p in chances.items()}, **body})

    def grade(self, day, arm="plain-1", horizon=7, chances=None, moves=None):
        rng = random.Random(f"{day}{arm}{horizon}")
        chances = chances or {coin: rng.random() for coin in COINS}
        moves = moves or {coin: rng.gauss(0, 0.05) for coin in COINS}
        end = {coin: None if move is None else f"{100 * (1 + move):.6f}"
               for coin, move in moves.items()}
        self.put("LOOP_GRADE", f"loop:{day}:grade:{horizon}:{arm}", at(day + horizon * DAY),
                 day=day, horizon=horizon, arm=arm,
                 **grade(chances, dict.fromkeys(moves, "100"), end))

    def done(self, day, missed=(), complete=None, started_by="timer"):
        for step in missed:
            self.store.put("LOOP_MISSED", f"loop:{day}:missed:{step}", {
                "step": step, "reason": "No answer after three tries."}, at(day, 12))
        self.put("LOOP_DONE", f"loop:{day}:done", at(day, 13), day=day, started_by=started_by,
                 missed=list(missed), complete=not missed if complete is None else complete)

    def memo(self, day, *ideas, view="The market is weak.", reason=None):
        """``ideas`` come from ``idea``."""
        self.put("LOOP_MEMO", f"loop:{day}:memo", at(day, 8, 30), arm="plain-1",
                 reasons=["It is Monday, the day of the weekly memo."], view=view,
                 no_trade_reason=reason, ideas=[{"idea_id": f"{day}-{entry['draft']['coin']}",
                                                 **entry} for entry in ideas])

    def judged(self, idea_id, lead="reject", second="reject", gates=(), result=None,
               when=None, steady_coin=False, **verdict):
        """Both answers and the decision. None: that judge did not answer."""
        answers = dict(zip(JUDGES, (lead, second), strict=True))
        for seat, said in answers.items():
            if said:
                self.put("LOOP_VERDICT", f"loop:idea:{idea_id}:judge:{seat}", at(TODAY, 8, 50), **{
                    "idea_id": idea_id, "seat": seat, "version": VERSIONS[seat], "answer": said,
                    "chance": 0.31, "errors": [], "missing_evidence": "Nothing that matters.",
                    "questions": {}, "reasons": f"The {seat[6:]} reasons.",
                    "wait": {"kind": "at_or_below", "value": "1.10"} if said == "wait" else None,
                    **verdict})
        said = list(answers.values())
        result = result or next((r for r in ("reject", "wait") if r in said),
                                "fund" if None not in said else "not_judged")
        self.put("LOOP_DECISION", f"loop:idea:{idea_id}:decision",
                 when or at(date.fromisoformat(idea_id[:10]), 8, 55),
                 idea_id=idea_id, coin=idea_id.rsplit("-", 1)[1], kind="pressure", result=result,
                 answers=answers, expected_gain=0.02, steady_coin=steady_coin,
                 gates=[{"name": name, "ok": ok, "reason": why} for name, ok, why in gates])

    def followed(self, idea_id, status="TIME_UP", result=0.5, when=NOW, **body):
        self.put("LOOP_FOLLOWED", f"loop:idea:{idea_id}:followed", when, **{
            "idea_id": idea_id, "coin": idea_id.rsplit("-", 1)[1], "kind": "pressure",
            "status": status, "bought_at": at(TODAY, 9, 0), "bought_price": "1.2",
            "closed_at": when, "closed_price": "1.4", "result": result, **body})

    def round(self, first_day, experiment="scanner", arm="plain-1", number=1):
        self.put("LOOP_ROUND", f"loop:round:{experiment}:{arm}:{number}", at(first_day),
                 experiment=experiment, arm=arm, against=None, round=number, first_day=first_day,
                 groups=[])

    def review(self, day, result="NOT_YET", review_day=28, experiment="scanner", arm="plain-1",
               number=1, **body):
        self.put("LOOP_REVIEW", f"loop:review:{experiment}:{arm}:{number}:{review_day}", at(day),
                 **{"experiment": experiment, "arm": arm, "round": number, "day": day,
                    "review_day": review_day, "result": result, "score": 0.53, "average": 0.505,
                    "spread": 0.01, "distance": 2.5, "limit": 2.96, "mornings": 21,
                    "rivals": {"calm": 0.52, "large": 0.5, "near_high": 0.49,
                               "last_month_weak": 0.48},
                    "lean": {"calm": 0.71, "large": 0.52, "near_high": 0.5,
                             "last_month_weak": None}, **body})

    def lesson(self, day, lesson_id="L-1", days=28, **body):
        self.put("LOOP_LESSON", f"loop:lesson:{lesson_id}", at(day - DAY), **{
            "lesson_id": lesson_id, "feature": "vol90", "part": "top", "says": "lag",
            "why": "Jumpy coins fall harder.", "day": day, "ends": day + days * DAY,
            "renews": None, **body})

    def practice(self, seat, pairs, caught=True, alarm=False):
        for n in range(1, pairs + 1):
            for memo, body in (("a", {"caught": caught, "false_alarm": None}),
                               ("b", {"caught": None, "false_alarm": alarm})):
                key = f"loop:practice:{n}:{memo}:{seat}:{VERSIONS[seat]}"
                self.put("LOOP_PRACTICE_ANSWER", key, NOW, n=n, memo=memo, seat=seat,
                         version=VERSIONS[seat], answer="reject", errors=[], **body)

    def paid(self, day, dollars, call):
        self.put("LOOP_AI", f"loop:ai:{call}:1:start", at(day, 7, 10), **{
            "call": call, "try": 1, "day": day, "seat": "scanner", "priority": "forecast",
            "reserved_usd": "4.00", "version": "-"})
        if dollars:
            self.put("LOOP_AI", f"loop:ai:{call}:1:done", at(day, 7, 12), **{
                "call": call, "try": 1, "usage": {}, "cost_usd": dollars, "model": "test-model",
                "served_model": "test-model"})

    def data(self, now=NOW, versions=VERSIONS):
        return page_data(self.store, now, versions)


def idea(coin="SOL", problems=(), back_again=None, **changes):
    return {"draft": {
        "coin": coin, "kind": "pressure", "view": "Sellers are nearly done at [[p]].",
        "why_wrong": "-", "expected": "-", "contrary": {"claim": "-", "fact": None, "url": None},
        "breaks_if": ["The estate moves more coins."], "entry_max": "1.25", "exit_price": "1.00",
        "target": "1.60", "hold_days": 14, "round_trip_cost": 0.007, "event_plan": None,
        "chance": 0.55, "figures": [{"id": "p", "label": "price", "value": "$1.20",
                                     "fact": "coins.SOL.price", "url": None}], **changes},
        "problems": list(problems), "judged": not problems, "back_again": back_again}


@pytest.fixture
def steps(monkeypatch):
    """Today's steps as the engine would give them. A test may change the list."""
    found = [StepState("facts", "done", ""), StepState("forecast:plain-1", "done", ""),
             StepState("steady", "done", "")]
    monkeypatch.setitem(sys.modules, "catalyst_lab.loop.engine", SimpleNamespace(
        steps=lambda store, day, now, versions: list(found)))
    return found


@pytest.fixture(autouse=True)
def _steps(steps):
    return steps


@pytest.fixture
def world():
    made = World()
    made.seats()
    return made


# --- A browser ------------------------------------------------------------------------------------

VOID = {"meta", "input", "br", "link", "hr"}


class Seen(HTMLParser):
    """What a reader sees: the text, what is red, and the forms."""

    def __init__(self, html):
        super().__init__()
        self.html, self.words, self.wrong, self.forms, self.tags = html, [], [], [], []
        self.links, self._open = [], []
        self.feed(html)
        self.text = " ".join(" ".join(self.words).split())
        self.red = " ".join(" ".join(self.wrong).split())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "form":
            self.forms.append({"action": attrs["action"], "fields": {}, "buttons": {}})
        if tag == "input" and self.forms:
            self.forms[-1]["fields"][attrs["name"]] = attrs.get("value", "")
        if tag == "button" and "name" in attrs:
            self.forms[-1]["buttons"][attrs["value"]] = attrs["name"]
        if tag == "a":
            self.links.append(attrs["href"])
        if tag not in VOID:
            self._open.append((tag, bool({"bad", "alert"} & {*attrs.get("class", "").split()})))

    def handle_endtag(self, tag):
        assert self._open and self._open.pop()[0] == tag, f"</{tag}> closes nothing"

    def handle_data(self, data):
        if any(tag == "style" for tag, _ in self._open):
            return
        self.words.append(data)
        if any(bad for _, bad in self._open):
            self.wrong.append(data)


class Browser:
    def __init__(self, store, *, versions=VERSIONS, passphrase=SECRET, status=None, now=NOW,
                 home=HOME):
        self.clock, self.home = Clock(now), home
        self.status = status or {"alive": True, "problems": []}
        settings = LoopSettings("postgresql://nowhere", passphrase)
        self.app = create_loop_app(store, settings, versions, self.clock.now, lambda: self.status)
        self.http = TestClient(self.app, base_url=home, follow_redirects=False)

    def post(self, path, origin=None, **fields):
        return self.http.post(path, data=fields, headers={"Origin": origin or self.home})

    def sign_in(self, passphrase=SECRET):
        return self.post("/signin", passphrase=passphrase)

    def signed_in(self):
        assert self.sign_in().status_code == 303
        return self

    def open(self, path="/", status=200):
        reply = self.http.get(path)
        assert reply.status_code == status, reply.text
        return Seen(reply.text)

    def question(self):
        """The fields of the first question's form."""
        return next(form for form in self.open().forms if form["action"] == "/answer")["fields"]


def an_ask(world, now=NOW, what="restart_ideas"):
    if what == "restart_ideas":
        add_pause(world.store, "ideas", "New ideas lost 2% of the account.", now)
    return open_asks(world.store, now)[0]["ask_id"]


def answers(world):
    return world.store.all("LOOP_ANSWER")


# --- Who may see it -------------------------------------------------------------------------------


def test_nothing_is_shown_without_signing_in(world):
    world.hour(value="98765")
    ask_id = an_ask(world)
    browser = Browser(world.store)
    assert browser.http.get("/").status_code == 303
    assert browser.http.get("/").headers["location"] == "/signin"
    door = browser.open("/signin")
    assert "98,765" not in door.text and "lost" not in door.text and "Bitcoin" not in door.text
    assert [form["action"] for form in door.forms] == ["/signin"]
    for cookie in ("", "x", "9999999999.a.b", "é.é.é", "9999999999..", "." * 50):
        reply = browser.http.get("/", headers={"Cookie": f"loop_owner={cookie}".encode()})
        assert reply.status_code == 303 and "98,765" not in reply.text
    assert browser.post("/answer", ask_id=ask_id, answer="yes").status_code == 401
    assert not answers(world)
    assert "$98,765" in browser.signed_in().open().text


def test_health_is_open_and_says_one_thing(world):
    browser = Browser(world.store, status={"alive": True, "problems": ["SECRET DETAIL"]})
    reply = browser.http.get("/health")
    assert (reply.status_code, reply.json()) == (200, {"ok": True})
    browser.status = {"alive": False, "problems": []}
    reply = browser.http.get("/health")
    assert (reply.status_code, reply.json()) == (503, {"ok": False})


def test_wrong_passphrases_lock_the_door(world):
    browser = Browser(world.store)
    for _ in range(4):
        assert browser.sign_in("not the passphrase").status_code == 401
    assert browser.sign_in().status_code == 303  # A right one starts the count again.
    for _ in range(4):
        assert browser.sign_in("not the passphrase").status_code == 401
    fifth = browser.sign_in("not the passphrase")
    assert fifth.status_code == 429 and "09:30" in Seen(fifth.text).text
    assert browser.sign_in().status_code == 429
    browser.clock.move(minutes=14, seconds=59)
    assert browser.sign_in().status_code == 429
    browser.clock.move(seconds=1)
    assert browser.sign_in("not the passphrase").status_code == 401  # Five new tries.
    assert browser.sign_in().status_code == 303


def test_a_locked_door_does_not_put_out_an_owner_who_is_inside(world):
    browser = Browser(world.store).signed_in()
    for _ in range(5):
        browser.post("/signin", passphrase="wrong")
    browser.open()


def test_the_cookie_is_kept_from_scripts_and_other_sites_and_ends(world):
    browser = Browser(world.store)
    cookie = browser.sign_in().headers["set-cookie"].lower()
    for part in ("httponly", "samesite=strict", "secure", "max-age=43200", "path=/"):
        assert part in cookie
    browser.clock.move(hours=11, minutes=59)
    browser.open()
    browser.clock.move(minutes=1)
    assert browser.http.get("/").status_code == 303
    for home, safe in (("http://localhost:8080", False), ("http://127.0.0.1:8080", False),
                       ("https://localhost.example", True)):
        said = Browser(world.store, home=home).sign_in().headers["set-cookie"].lower()
        assert ("secure" in said) is safe, home


def test_signing_out_and_a_restart_end_the_visit(world):
    browser = Browser(world.store).signed_in()
    kept = browser.http.cookies["loop_owner"]
    assert browser.post("/signout").status_code == 303
    assert browser.http.get("/").status_code == 303
    again = browser.http.get("/", headers={"Cookie": f"loop_owner={kept}"})
    assert again.status_code == 303  # A copy of the cookie is worth nothing either.
    inside = Browser(world.store).signed_in().http.cookies["loop_owner"]
    restarted = Browser(world.store)
    assert restarted.http.get(
        "/", headers={"Cookie": f"loop_owner={inside}"}).status_code == 303


def test_an_open_sign_in_page_leads_on_when_signed_in(world):
    browser = Browser(world.store).signed_in()
    assert browser.http.get("/signin").headers["location"] == "/"


def test_without_a_passphrase_the_page_is_only_not_set_up(world):
    world.hour(value="98765")
    ask_id = an_ask(world)
    browser = Browser(world.store, passphrase=None)
    for path in ("/", "/signin"):
        seen = browser.open(path, 503)
        assert "not set up" in seen.text and not seen.forms and "98,765" not in seen.text
    for given in ("", "None", SECRET):
        assert browser.sign_in(given).status_code == 503
    assert browser.post("/answer", ask_id=ask_id, answer="yes").status_code == 503
    assert not answers(world) and browser.http.get("/health").json() == {"ok": True}


def test_the_passphrase_is_never_shown_or_logged(world, caplog):
    caplog.set_level(0)
    browser = Browser(world.store)
    texts = [browser.sign_in(SECRET + "x").text, browser.sign_in().text, browser.open().html,
             browser.http.get("/nowhere").text, browser.post("/answer", passphrase=SECRET).text]
    broken = Browser(SimpleNamespace(get=lambda key: 1 / 0))
    broken.http = TestClient(broken.app, base_url=HOME, raise_server_exceptions=False)
    reply = broken.http.get("/signin")
    assert reply.status_code == 500 and "cannot be shown" in reply.text
    assert "division" not in reply.text and reply.headers["cache-control"] == "no-store"
    assert not any(SECRET in text for text in [*texts, reply.text, caplog.text])


def test_a_form_that_is_too_large_or_strange_is_refused(world):
    browser = Browser(world.store)
    assert browser.sign_in("x" * 100_000).status_code == 413
    headers = {"Origin": HOME, "Content-Type": "application/x-www-form-urlencoded"}
    for body in (b"\xff\xfe", b"&".join([b"a=1"] * 500), b"passphrase", b"passphrase=%FF"):
        assert browser.http.post("/signin", content=body, headers=headers).status_code in (
            400, 401)


def test_a_visitor_who_leaves_in_the_middle_of_a_form_causes_no_error(world, caplog):
    """Anybody can do that without signing in, so it may not fill the log."""
    sent, parts = [], [{"type": "http.request", "body": b"pass", "more_body": True},
                       {"type": "http.disconnect"}]

    async def receive():
        return parts.pop(0)

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": "/signin", "raw_path": b"/signin", "query_string": b"",
             "root_path": "", "headers": [(b"host", b"localhost")], "client": ("127.0.0.1", 1),
             "server": ("localhost", 80)}
    asyncio.run(Browser(world.store).app(scope, receive, send))
    assert sent[0]["status"] == 400
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


def test_every_answer_is_private_and_runs_nothing(world):
    browser = Browser(world.store)
    pages = [browser.http.get("/signin"), browser.http.get("/health"), browser.http.get("/x")]
    pages.append(browser.signed_in().http.get("/"))
    for reply in pages:
        headers = reply.headers
        assert headers["cache-control"] == "no-store" and headers["x-frame-options"] == "DENY"
        assert headers["x-content-type-options"] == "nosniff"
        # "no-referrer" would make browsers send "Origin: null" with our own forms.
        assert headers["referrer-policy"] == "same-origin"
        policy = headers["content-security-policy"]
        assert policy.startswith("default-src 'none'; ") and "unsafe" not in policy
        assert "frame-ancestors 'none'" in policy and "script-src" not in policy
    style = re.search(r"<style>(.*?)</style>", pages[-1].text, re.DOTALL)[1]
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    assert f"style-src 'sha256-{digest}'" in pages[-1].headers["content-security-policy"]
    assert "@import" not in style and "url(" not in style
    for tag, attrs in Seen(pages[-1].text).tags:
        assert tag not in ("script", "img", "iframe", "link"), tag
        assert "style" not in attrs and not any(name.startswith("on") for name in attrs)


# --- A yes or a no --------------------------------------------------------------------------------


def test_a_yes_is_recorded_once_and_shown(world):
    ask_id = an_ask(world)
    browser = Browser(world.store).signed_in()
    seen = browser.open()
    assert "New ideas lost 2% of the account." in seen.text
    form = next(form for form in seen.forms if form["action"] == "/answer")
    assert form["buttons"] == {"yes": "answer", "no": "answer"}
    reply = browser.post("/answer", **form["fields"], answer="yes")
    assert reply.status_code == 303
    assert [(a["ask_id"], a["yes"]) for a in answers(world)] == [(ask_id, True)]
    assert approved(world.store, "restart_ideas", {"pause": 1})
    after = browser.open()
    assert "You said yes" in after.text
    assert not [form for form in after.forms if form["action"] == "/answer"]


def test_a_no_is_a_no(world):
    an_ask(world)
    browser = Browser(world.store).signed_in()
    assert browser.post("/answer", **browser.question(), answer="no").status_code == 303
    assert [a["yes"] for a in answers(world)] == [False]
    assert "You said no" in browser.open().text


def test_answering_needs_a_fresh_form(world):
    ask_id = an_ask(world)
    other = ask(world.store, "restart_steady", {"pause": 1}, "Restart the steady part?", NOW)
    browser = Browser(world.store).signed_in()
    forms = {form["fields"]["ask_id"]: form["fields"] for form in browser.open().forms
             if form["action"] == "/answer"}
    assert set(forms) == {ask_id, other}
    good = forms[ask_id]

    stranger = Browser(world.store)  # No cookie.
    assert stranger.post("/answer", **good, answer="yes").status_code == 401
    no_token = browser.post("/answer", ask_id=ask_id, answer="yes")
    assert no_token.status_code == 409 and "Nothing was recorded" in no_token.text
    for token in ("", "x", "é"):
        assert browser.post("/answer", ask_id=ask_id, token=token,
                            answer="yes").status_code == 409
    swapped = {**good, "token": forms[other]["token"]}  # A token of another request.
    assert browser.post("/answer", **swapped, answer="yes").status_code == 409
    assert not answers(world)

    second_visit = Browser(world.store)
    second_visit.app, second_visit.http = browser.app, TestClient(
        browser.app, base_url=HOME, follow_redirects=False)
    second_visit.signed_in()  # A token belongs to the visit that got it.
    assert second_visit.post("/answer", **good, answer="yes").status_code == 409
    assert not answers(world)

    fresh = browser.question()
    assert browser.post("/answer", **fresh, answer="yes").status_code == 303
    assert browser.post("/answer", **fresh, answer="no").status_code == 409  # Used up.
    assert [a["yes"] for a in answers(world)] == [True]


def test_only_a_clear_yes_or_no_counts(world):
    an_ask(world)
    browser = Browser(world.store).signed_in()
    for said in ("", "YES", "true", "1", "on"):
        assert browser.post("/answer", **browser.question(), answer=said).status_code == 409
    assert browser.post("/answer", **browser.question()).status_code == 409
    assert not answers(world)


def test_an_answer_from_another_site_is_refused(world):
    an_ask(world)
    browser = Browser(world.store).signed_in()
    for origin in ("https://evil.example", "http://loop.example", "null", "https://loop.example.evil.example",
                   "https://loop.example:444"):
        reply = browser.post("/answer", origin, **browser.question(), answer="yes")
        assert reply.status_code == 403, origin
        assert browser.post("/signin", origin, passphrase=SECRET).status_code == 403
    without = browser.http.post("/answer", data={**browser.question(), "answer": "yes"})
    assert without.status_code == 403
    assert not answers(world)
    browser.open()


def test_clicking_yes_on_two_open_pages_counts_once(world):
    an_ask(world)
    browser = Browser(world.store).signed_in()
    first, second = browser.question(), browser.question()
    assert browser.post("/answer", **first, answer="yes").status_code == 303
    late = browser.post("/answer", **second, answer="no")
    assert late.status_code == 409 and "has your answer already" in late.text
    assert [a["yes"] for a in answers(world)] == [True]


def test_a_double_tap_is_not_told_that_nothing_was_recorded(world):
    """The browser shows only the reply to the second tap."""
    an_ask(world)
    browser = Browser(world.store).signed_in()
    fields = browser.question()
    assert browser.post("/answer", **fields, answer="yes").status_code == 303
    again = browser.post("/answer", **fields, answer="yes")
    assert "has your answer already" in again.text and "Nothing was recorded" not in again.text
    assert len(answers(world)) == 1


def test_an_expired_request_cannot_be_approved(world):
    an_ask(world)
    browser = Browser(world.store, now=NOW + 14 * DAY - timedelta(minutes=5)).signed_in()
    fields = browser.question()
    browser.clock.move(minutes=5)
    reply = browser.post("/answer", **fields, answer="yes")
    assert reply.status_code == 409 and "Nothing was recorded" in reply.text
    assert not answers(world)
    after = browser.open()
    assert not [form for form in after.forms if form["action"] == "/answer"]
    assert "counts as a no" in after.text


def test_a_new_version_is_asked_about_only_while_it_is_in_the_settings(world):
    newer = {**VERSIONS, "scanner": "SCANNER_V1-new"}
    reviews.note_versions(world.store, newer, TODAY, NOW)
    assert len(open_asks(world.store, NOW)) == 1
    assert not world.data()["asks"]  # The settings went back to the old one.
    assert [request["what"] for request in world.data(versions=newer)["asks"]] == ["new_version"]
    browser = Browser(world.store, versions=newer).signed_in()
    assert browser.post("/answer", **browser.question(), answer="yes").status_code == 303
    assert [a["yes"] for a in answers(world)] == [True]


# --- Did it run? ----------------------------------------------------------------------------------


def glance(seen):
    """The three answers at the top, up to the first section."""
    return seen.text.split("Steps today")[0]


def test_a_missed_step_is_red_the_same_day(world, steps):
    world.hour()
    steps.append(StepState("news", "missed", "The web search gave no answer."))
    steps.append(StepState("practice", "later", ""))
    seen = Browser(world.store).signed_in().open()
    assert "1 step was missed today" in seen.red
    assert "News" in seen.red and "The web search gave no answer." in seen.red
    assert "Practice memos" not in seen.red and "1 step was missed" in glance(seen)


def test_a_failed_scanner_says_what_replaces_it(world):
    """Nothing replaces it by itself (design section 7: a replacement is proposed)."""
    world.facts()
    world.round(TODAY - 60 * DAY)
    world.review(TODAY - 4 * DAY, "FAIL", 56)
    seen = Browser(world.store).signed_in().open()
    assert "No, but the scanner needs a replacement." in glance(seen)
    assert "Nothing is waiting" not in seen.text
    for words in ("The scanner needs a replacement", "LOOP_SEATS_JSON", "The question for your yes "
                  "then appears here"):
        assert words in seen.text, words
    # Once there is another one in the settings, the question about it takes that place.
    versions = {**VERSIONS, "scanner": "SCANNER_V1-second"}
    reviews.note_versions(world.store, versions, TODAY, NOW)
    seen = Browser(world.store, versions=versions).signed_in().open()
    assert "Yes. 1 question for you." in glance(seen)
    assert "needs a replacement" not in seen.text


def test_a_quiet_day_has_nothing_red(world):
    world.hour()
    world.facts()
    seen = Browser(world.store).signed_in().open()
    assert seen.red == "" and "Every step ran today" in glance(seen)


def test_steps_have_the_owners_names(world, steps):
    steps[:] = [StepState(name, "done", "") for name in (
        "facts", "value", "news", "forecast:plain-3", "forecast:lessons-3", "steady", "memo",
        "judges", "decision", "prices", "grades", "lessons", "weekly", "practice", "reviews",
        "recheck", "done")]
    names = [step["name"] for step in world.data()["steps"]]
    assert names[:5] == ["Morning facts", "Account value", "News", "Forecast without lessons",
                         "Forecast with lessons"]
    assert len(set(names)) == len(names) and not any(name[0].islower() for name in names)


def test_steps_that_are_waiting_or_not_set_up_are_not_called_missed(world, steps):
    world.hour()
    steps += [StepState("memo", "due", "Waiting for another try."),
              StepState("judges", "not set up", "The lead judge is not set up."),
              StepState("weekly", "not needed", "It is not Sunday.")]
    seen = Browser(world.store).signed_in().open()
    assert seen.red == "" and "No step was missed so far" in glance(seen)
    assert "The lead judge is not set up." in seen.text and "Waiting for another try." in seen.text


def test_a_stopped_timer_is_red(world):
    world.hour()
    seen = Browser(world.store, status={"alive": False, "problems": [
        "The morning work failed at 08:10 and is tried again."]}).signed_in().open()
    assert "The timer has stopped" in seen.red and "failed at 08:10" in seen.red
    assert "ran today" not in glance(seen)


def test_an_hourly_check_that_is_late_is_red(world):
    world.hour(hour=7, problems=["SOL had no price this hour."])
    fine = Browser(world.store, now=at(TODAY, 8, 59)).signed_in().open()
    assert "07:00" in fine.text and "SOL had no price this hour." in fine.text and not fine.red
    late = Browser(world.store, now=at(TODAY, 9, 1)).signed_in().open()  # 08:00 was left out.
    assert "hourly check" in late.red
    assert world.data(at(TODAY, 9, 1))["hour"]["late"] is True


def test_hours_that_were_left_out_are_red_for_a_day(world):
    world.hour(TODAY - 2 * DAY, 9, problems=["Too long ago."])
    world.hour(TODAY - DAY, 9, problems=["Just too long ago."])
    world.hour(TODAY - DAY, 10, problems=["SOL has no price this hour."])
    world.hour(TODAY - DAY, 14, problems=["SOL has no price this hour.", "Three were left out."])
    for hour in range(24):
        world.hour(TODAY - DAY if hour < 9 else TODAY, (hour + 15) % 24)
        if hour + 15 == 33:
            break
    hour = world.data()["hour"]
    assert hour["left_out"] == 3 and hour["late"] is False
    assert hour["notes"] == [{"at": at(TODAY - DAY, 14, 0), "text": "Three were left out."},
                             {"at": at(TODAY - DAY, 14, 0), "text": "SOL has no price this hour."}]
    seen = Browser(world.store).signed_in().open()
    assert "3 hourly checks were left out" in glance(seen) and "3 hourly checks" in seen.red


def test_a_long_outage_counts_only_the_last_day(world):
    world.hour(TODAY - 4 * DAY, 9)
    world.hour(TODAY, 9)
    assert world.data()["hour"]["left_out"] == 23  # From 10:00 yesterday to 08:00.


def test_the_days_before_are_shown_with_what_they_missed(world):
    world.hour()
    world.done(TODAY - 4 * DAY)
    world.done(TODAY - 3 * DAY, missed=["news", "forecast:plain-1"])
    world.done(TODAY - 2 * DAY, complete=False)
    world.put("LOOP_RECHECK", f"loop:{TODAY - 2 * DAY}:recheck", NOW,
              differences=["The grade of 3 January differs."])
    days = world.data()["days"]
    assert [day["day"] for day in days] == [TODAY - n * DAY for n in (1, 2, 3, 4)]
    assert [day["state"] for day in days] == ["not closed", "incomplete", "incomplete", "complete"]
    assert days[2]["missed"][0] == {"name": "News", "reason": "No answer after three tries."}
    seen = Browser(world.store).signed_in().open()
    assert "The grade of 3 January differs." in seen.red
    assert "Forecast without lessons" in seen.red


def test_an_older_day_that_was_never_closed_is_red(world):
    world.hour()
    world.done(TODAY - 3 * DAY)
    seen = Browser(world.store).signed_in().open()
    assert "10 January 2027" in seen.red and "never closed" in seen.red
    assert seen.text.count("never closed") == 1  # Yesterday can still be closed.
    assert "1 of 3" in seen.text


def test_a_reason_that_several_missed_steps_share_is_said_once(world):
    world.hour()
    world.done(TODAY - DAY, missed=["facts", "news", "forecast:plain-1"])
    world.put("LOOP_MISSED", f"loop:{TODAY - 2 * DAY}:missed:memo", NOW, step="memo",
              reason="The limit of the day was reached.")
    world.done(TODAY - 2 * DAY, missed=["news", "memo"])
    text = Browser(world.store).signed_in().open().text
    assert ("missed Morning facts, News and Forecast without lessons (No answer after three "
            "tries).") in text
    assert ("missed News (No answer after three tries); Trading memo (The limit of the day was "
            "reached).") in text


def test_after_midnight_the_page_says_which_day_it_is_about(world):
    world.value(TODAY - DAY, "99000")
    world.hour(TODAY, 2)
    night = Browser(world.store, now=at(TODAY, 2, 10)).signed_in().open()
    assert "The day of Monday, 11 January 2027 runs until 07:00." in glance(night)
    assert "$1,000 since the morning run" in night.text
    assert "runs until 07:00" not in Browser(world.store).signed_in().open().text


def test_before_the_first_step_is_done_nothing_has_started(steps):
    steps[:] = [StepState("facts", "later", "It waits for the prices of this hour.")]
    seen = Browser(World(started=TODAY).store, now=at(TODAY, 7, 2)).signed_in().open()
    assert "Not yet. The first morning run comes shortly after 07:00." in glance(seen)


def test_started_before_seven_the_page_says_when_the_first_day_starts(steps):
    steps.clear()  # The day before is none of the loop's days, so the engine has no steps for it.
    world = World(started=TODAY)  # At 06:30.
    seen = Browser(world.store, now=at(TODAY, 6, 45)).signed_in().open()
    assert "Not yet. The first day starts at 07:00." in glance(seen) and not seen.red
    assert "The first day starts at 07:00. Until then no step is due." in seen.text
    assert "The day of Monday" not in seen.text and "missed" not in seen.text
    steps[:] = [StepState("facts", "later", "It waits for the prices of this hour.")]
    seen = Browser(world.store, now=at(TODAY, 7, 0)).signed_in().open()
    assert "The first day starts" not in seen.text


def test_a_rehearsal_is_labelled_on_every_page(steps):
    world = World(rehearsal=True)
    world.seats()
    an_ask(world)
    browser = Browser(world.store)
    pages = [browser.http.get("/signin"), browser.sign_in("wrong"),
             browser.post("/answer", ask_id="x")]
    browser.signed_in()
    pages += [browser.http.get("/"), browser.post("/answer", ask_id="x", answer="yes")]
    for reply in pages:
        assert "Rehearsal" in Seen(reply.text).text, reply.status_code
    assert "Rehearsal" not in Seen(Browser(World().store).http.get("/signin").text).text


def test_an_empty_ledger_and_a_first_day_can_be_shown(steps):
    steps[:] = [StepState("facts", "later", "")]
    data = page_data(MemoryStore(), NOW, {})
    assert data["money"] is None and data["asks"] == [] and data["days"] == []
    seen = Browser(MemoryStore(), versions={}).signed_in().open()
    assert "first" in glance(seen) and not seen.red
    world = World(started=TODAY)
    money = world.data(at(TODAY, 6, 45), {})["money"]
    assert money["value"] == money["cash"] == D(100000) and money["at"] is None
    seen = Browser(world.store, versions={}, now=at(TODAY, 6, 45)).signed_in().open()
    assert "$100,000" in seen.text and not seen.red


# --- Money ----------------------------------------------------------------------------------------


def test_the_parts_add_up_also_after_a_trade_that_came_later_than_the_hour(world):
    # 0.05 BTC at 88,000 = 4,400, cost 13.20. An hour later it is worth 4,500 at 90,000.
    world.fill("buy", "BTC", "0.05", "88000", "13.20", at(TODAY, 8, 6), part="steady")
    world.hour(hour=9, value="100086.80", steady_gain="86.80")
    money = world.data()["money"]
    assert (money["value"], money["cash"], money["steady"], money["ideas"]) == (
        D("100086.80"), D("95586.80"), D("4500"), D("0"))
    # Then 1 ETH at 3,000, cost 9, before the next hour.
    world.fill("buy", "ETH", "1", "3000", "9", at(TODAY, 9, 6), part="steady")
    money = world.data()["money"]
    assert (money["value"], money["cash"], money["steady"]) == (
        D("100077.80"), D("92577.80"), D("7500"))
    assert [row["coin"] for row in money["steady_coins"]] == ["BTC", "ETH"]


def test_the_mornings_trade_comes_after_an_hourly_check_of_the_same_moment(world):
    # A rehearsal's clock jumps. 0.05 BTC at 88,000 = 4,400, and the check of 08:00 saw none of it.
    day, moment = TODAY - DAY, at(TODAY, 8, 5)
    world.fill("buy", "BTC", "0.05", "88000", "13.20", at(day, 8, 5), part="steady")
    world.hour(hour=8, value="100086.80", steady_gain="86.80")
    world.put("LOOP_FILL", f"loop:fill:{TODAY}:steady:BTC", moment, part="steady", coin="BTC",
              side="buy", qty="0.01", price="90000", cost="2.70", at=at(TODAY, 8, 0), reason="-",
              fill_id=f"{TODAY}:steady:BTC", idea_id=None)
    money = world.data()["money"]
    assert (money["value"], money["cash"], money["steady"]) == (
        D("100084.10"), D("94684.10"), D("5400"))
    assert money["steady_gain"] == D("84.10")
    # What a check sells itself is in its own gain.
    world.put("LOOP_FILL", f"loop:fill:{TODAY}T14:steady:BTC", at(TODAY, 9, 5), part="steady",
              coin="BTC", side="sell", qty="0.06", price="90000", cost="16.20",
              at=at(TODAY, 9, 0), reason="-", fill_id=f"{TODAY}T14:steady:BTC", idea_id=None)
    world.hour(hour=9, value="100067.90", steady_gain="67.90")
    money = world.data()["money"]
    assert money["value"] == money["cash"] == D("100067.90")


def test_the_ideas_part_is_counted_apart(world):
    world.memo(TODAY - DAY, idea("SOL"))
    bought = f"{TODAY - DAY}-SOL"
    world.fill("buy", "SOL", "2000", "1.20", "8.40", at(TODAY - DAY, 9, 5), idea_id=bought,
               reason="Both judges said fund.")
    world.put("LOOP_PRICES", f"loop:{TODAY}:prices", at(TODAY, 9, 6), prices={"SOL": "1.32"})
    world.hour(value="100231.60", ideas_gain="231.60")  # Worth 2,640 now.
    money = world.data()["money"]
    assert (money["ideas"], money["steady"], money["cash"]) == (D(2640), D(0), D("97591.60"))
    (held,) = money["open_ideas"]
    assert (held["coin"], held["paid"], held["exit"], held["target"]) == (
        "SOL", D(2400), "1.00", "1.60")
    assert held["ends"] == at(TODAY - DAY, 9, 5) + 14 * DAY and held["price"] == D("1.32")
    seen = Browser(world.store).signed_in().open()
    assert "SOL" in glance(seen) and "+10.0%" in seen.text
    world.fill("sell", "SOL", "2000", "1.32", "9.24", at(TODAY, 9, 7), idea_id=bought,
               reason="It reached its target.")
    money = world.data()["money"]
    assert money["open_ideas"] == [] and money["ideas"] == 0
    assert money["cash"] == money["value"] == D("100222.36")


def test_an_hour_without_a_price_falls_back_to_the_last_known_value(world):
    # 0.1 BTC for 8,000 and a cost of 24 is worth 7,024 at 08:00: 1,000 less.
    world.fill("buy", "BTC", "0.1", "80000", "24", at(TODAY - DAY, 8, 6), part="steady")
    world.hour(hour=8, value="99000", steady_gain="-1000")
    world.hour(hour=9, value=None, steady_gain=None, problems=["BTC had no price for a day."])
    money = world.data()["money"]
    assert money["value"] == D(99000) and money["at"] == at(TODAY, 8, 0)
    assert "today at 08:00" in Browser(world.store).signed_in().open().text


def test_the_value_over_time_has_one_point_a_day(world):
    for back in (3, 2, 1):
        for hour in (8, 20):
            world.hour(TODAY - back * DAY, hour, value=str(100000 - 100 * back + hour))
    world.hour(value=None)
    world.hour(hour=10, value="100500")
    history = world.data()["money"]["history"]
    assert history[-4:] == [(TODAY - 3 * DAY, D(99720)), (TODAY - 2 * DAY, D(99820)),
                            (TODAY - DAY, D(99920)), (TODAY, D(100500))]
    html = Browser(world.store).signed_in().open().html
    assert "<svg" in html and 'role="img"' in html


REASONS = {
    "scanner": ("The scanner failed its forecasting test",),
    "paused": ("New ideas lost 2% of the account.",),
    "judge missing": ("The second judge is not set up",),
    "judges in training": ("The lead judge", "3 of 24"),
    "market": ("Bitcoin reading is 40%", "50%"),
    "market unknown": ("Bitcoin reading is unknown",),
    "release": ("inflation release or a Federal Reserve decision",),
    "calendar": ("calendar has run out",),
    "limit": ("lost 2%", "until the next morning run"),
    "limit 3": ("lost 3%", "sold"),
    "no value": ("loss cannot be worked out", "nothing new is bought",
                 "counts it as lost after 7 days without a price"),
    "no facts": ("no facts for today",),
    "no idea": ("Nothing is mispriced.",),
}


@pytest.mark.parametrize("case", REASONS)
def test_the_page_says_why_the_money_is_in_cash(case, world):
    versions = dict(VERSIONS)
    world.hour()
    world.value()
    if case not in ("judges in training", "judge missing"):
        for seat in JUDGES:
            world.practice(seat, 24)
    if case != "no facts":
        world.facts(market={"btc_reading": {"market": 0.4, "market unknown": None}.get(case, 0.7)},
                    calendar={"event_today": case == "release", "expired": case == "calendar"})
    if case == "scanner":
        world.review(TODAY - DAY, "FAIL", 56)
    if case == "paused":
        an_ask(world)
    if case == "judge missing":
        del versions["judge_second"]
    if case == "judges in training":
        world.practice("judge_lead", 3)
    if case == "no value":
        world.hour(hour=10, value=None, ideas_gain=None)
    if case.startswith("limit"):
        level = 3 if case.endswith("3") else 2
        world.put("LOOP_LIMIT", f"loop:{TODAY}:limit:{level}", at(TODAY, 9, 5), level=level,
                  loss=0.021, at=at(TODAY, 9, 0))
    if case == "no idea":
        world.memo(TODAY - DAY, reason="Nothing is mispriced.")
    why = " ".join(world.data(versions=versions)["money"]["why_ideas"])
    seen = Browser(world.store, versions=versions).signed_in().open()
    for words in REASONS[case]:
        assert words in why and words in seen.text


def test_a_limit_ends_with_the_next_morning_whose_value_is_known(world):
    world.value(TODAY - 2 * DAY)
    world.value(TODAY - DAY)
    world.put("LOOP_LIMIT", f"loop:{TODAY - DAY}:limit:2", at(TODAY - DAY, 15), level=2,
              loss=0.021, at=at(TODAY - DAY, 15))
    assert any("lost 2%" in why for why in world.data()["money"]["why_ideas"])
    world.value(value=None)
    assert any("lost 2%" in why for why in world.data()["money"]["why_ideas"])
    world.value(TODAY + DAY)
    assert not any("lost 2%" in why for why in world.data()["money"]["why_ideas"])


def test_the_steady_part_explains_its_size(world):
    world.put("LOOP_STEADY", f"loop:{TODAY}:steady", at(TODAY, 8, 6),
              readings={"BTC": 0.1, "ETH": None}, targets={"BTC": "0.01", "ETH": None},
              traded={"BTC": "1000"}, skipped="ETH has no trend reading this morning.")
    why = " ".join(world.data()["money"]["why_steady"])
    assert "Bitcoin's trend reading is 10%, so the rule wants 1% of the account in it." in why
    assert "ETH has no trend reading this morning." in why and "Ether's" not in why
    add_pause(world.store, "steady", "It lost 15% of the account.", NOW)
    why = " ".join(world.data()["money"]["why_steady"])
    assert "paused" in why and "It lost 15% of the account." in why


def test_the_first_answer_says_how_much_is_in_cash_and_why(world):
    world.value()
    world.facts()
    world.put("LOOP_STEADY", f"loop:{TODAY}:steady", at(TODAY, 8, 6),
              readings={"BTC": 1.0, "ETH": 0.1}, targets={"BTC": "0.10", "ETH": "0.01"},
              traded={}, skipped=None)
    world.fill("buy", "BTC", "0.1", "100000", "0", at(TODAY, 8, 6), part="steady")
    world.fill("buy", "ETH", "1200.5", "1", "0", at(TODAY, 8, 6), part="steady")
    world.hour()
    seen = Browser(world.store).signed_in().open()
    top = glance(seen)
    assert "$100,000, 11.2% of it in Bitcoin and Ether." in top
    assert "Why the other 88.8% is in cash:" in top
    assert "At most 27.5% may ever go into coins." in top
    assert "Ether's trend reading is 10%" in top
    # Bitcoin has its full size, so it is no reason for cash.
    assert "Bitcoin's trend" not in top and "Bitcoin's trend reading is 100%" in seen.text
    assert "1,200.5 ETH in the steady part." in seen.text


def test_trades_are_newest_first_and_capped(world):
    for n in range(12):
        world.fill("buy", "BTC", "0.01", str(80000 + n), "2", at(TODAY - DAY, 8 + n), "steady",
                   reason=f"Trade number {n}.")
    money = world.data()["money"]
    assert [trade["reason"] for trade in money["trades"][:2]] == ["Trade number 11.",
                                                                 "Trade number 10."]
    left_out = money["trades_left_out"]
    assert left_out == 12 - len(money["trades"]) > 0
    assert f"{left_out} older trades are not shown" in Browser(
        world.store).signed_in().open().text


# --- Forecasts ------------------------------------------------------------------------------------


def test_todays_forecasts_are_sorted_and_shown_beside_each_other(world):
    world.lesson(TODAY - 2 * DAY)
    world.forecast()
    world.forecast(arm="lessons-1", chances=dict.fromkeys(COINS, 0.5))
    forecast = world.data()["forecast"]
    assert forecast["day"] == TODAY and forecast["arms"] == ["Without lessons", "With lessons"]
    assert [row["coin"] for row in forecast["rows"]] == list(reversed(COINS))
    assert forecast["rows"][0]["p7"] == [pytest.approx(0.56), 0.5]
    assert "A falling market." in Browser(world.store).signed_in().open().text


def test_before_todays_forecast_yesterdays_is_named_as_such(world):
    world.forecast(TODAY - DAY)
    assert world.data()["forecast"]["day"] == TODAY - DAY
    text = Browser(world.store).signed_in().open().text
    assert "Today's forecast is not there" in text and "yesterday" in text


def test_a_scanner_that_the_owner_refused_waits_for_the_old_one(world):
    """The question comes back only after weeks, so nothing on the page may wait for a yes."""
    versions = {**VERSIONS, "scanner": "SCANNER_V1-second"}
    reviews.note_versions(world.store, versions, TODAY, NOW - 2 * DAY)
    (request,) = open_asks(world.store, NOW)
    reviews.record_answer(world.store, request["ask_id"], False, NOW - DAY)
    seen = Browser(world.store, versions=versions).signed_in().open()
    assert "You said no to it on 11 January 2027. There are no forecasts until the old version " \
        "is back in the settings." in seen.red
    assert "until you say yes" not in seen.text
    assert "said no" not in Browser(world.store).signed_in().open().red


def test_a_scanner_that_waits_for_a_yes_is_red(world):
    newer = {**VERSIONS, "scanner": "SCANNER_V1-new"}
    reviews.note_versions(world.store, newer, TODAY, NOW)
    seen = Browser(world.store, versions=newer).signed_in().open()
    assert "no forecasts until you say yes" in seen.red


def test_past_forecasts_stand_beside_the_simple_rules(world):
    # Worked by hand: four coins, two of them placed right, so 50%. The calmest-coins rule wants
    # A and B, which are the two that beat the middle: 100%.
    day = TODAY - 8 * DAY
    coins = ("AAVE", "ADA", "ARB", "AVAX")
    sheet = facts_sheet(day)
    sheet["coins"] = {coin: {**sheet["coins"][coin], "vol90": 0.02 + n / 100}
                      for n, coin in enumerate(coins)}
    world.store.put("LOOP_FACTS", f"loop:{day}:facts", sheet, at(day, 7))
    world.grade(day, chances=dict(zip(coins, (0.6, 0.4, 0.6, 0.4), strict=True)),
                moves=dict(zip(coins, (0.05, 0.04, -0.01, -0.02), strict=True)))
    world.grade(TODAY - 2 * DAY, horizon=1)
    scores = world.data()["scores"]
    assert scores["mornings"] == 1
    assert scores["rows"][0]["name"] == "Without lessons" and scores["rows"][0]["score"] == 0.5
    assert next(row["score"] for row in scores["rows"] if "calmest" in row["name"]) == 1.0
    assert len(scores["rows"]) == 5 and scores["next_day"]["mornings"] == 1
    text = Browser(world.store).signed_in().open().text
    assert "small sample" in text and "1 morning" in text


def test_grades_without_any_known_coin_are_left_out(world):
    world.grade(TODAY - 8 * DAY, moves=dict.fromkeys(COINS))
    assert world.data()["scores"] is None
    Browser(world.store).signed_in().open()


# --- Ideas ----------------------------------------------------------------------------------------


def test_a_rejected_idea_shows_both_answers_and_what_happened_next(world):
    world.memo(TODAY - 3 * DAY, idea("SOL"), idea("LDO", chance=0.6))
    rejected, waiting = (f"{TODAY - 3 * DAY}-{coin}" for coin in ("SOL", "LDO"))
    world.judged(rejected, "fund", "reject", missing_evidence="The estate holds more.", errors=[
        {"field": "figures", "kind": "wrong_figure", "explanation": "The price was 1.30."}],
        gates=[("both_judges", False, "The second judge said reject."),
               ("price", True, "Passed.")])
    world.judged(waiting, "wait", "fund")
    world.followed(rejected, "TARGET_HIT", 1.25)
    sol, ldo = world.data()["ideas"]
    assert [judge["answer"] for judge in sol["judges"]] == ["fund", "reject"]
    assert sol["blocked"] == ["The second judge said reject."] and sol["result"] == 1.25
    assert sol["view"] == "Sellers are nearly done at $1.20." and ldo["status"] is None
    text = Browser(world.store).signed_in().open().text
    for words in ("The lead reasons.", "The second reasons.", "The estate holds more.",
                  "The price was 1.30.", "reached its target", "made 1.25", "at or below $1.10",
                  "Still being followed"):
        assert words in text, words


def approved_idea(world, coin="SOL", **changes):
    idea_id = f"{TODAY}-{coin}"
    world.memo(TODAY, idea(coin))
    world.judged(idea_id, "fund", "fund", **changes)
    return idea_id


def test_an_approved_idea_that_is_not_bought_yet_says_why_and_until_when(world):
    """A check that was closed at the decision can open later, so it does not end the approval."""
    idea_id = approved_idea(world, gates=[("day_limit", False, "The account lost too much.")])

    def shown(hour, minute=15, day=TODAY):
        now = at(day, hour, minute)
        return world.data(now)["ideas"][0]["approval"], Browser(
            world.store, now=now).signed_in().open().text

    until = at(TODAY + DAY, 7, 0)
    world.hour(TODAY, 8)  # From before the decision.
    approval, text = shown(8, 58)
    assert approval == {"until": until, "why": None}
    assert ("Still being followed. It was approved and is not bought yet. Code tries every hour "
            "until 13 January 2027 at 07:00.") in text
    assert "It got no money" not in text and "Why it got no money" not in text
    assert "What stood in the way when it was approved, on 12 January 2027:" in text
    world.hour(TODAY, 9, waiting={idea_id: "It was approved after this hour began."})
    world.hour(TODAY, 10, waiting={idea_id: "There is no price for this hour.",
                                   f"{TODAY}-UNI": "3 ideas are already open."})
    approval, text = shown(10)
    assert approval == {"until": until, "why": "There is no price for this hour."}
    assert ("It was approved and is not bought yet. The latest hourly check says: There is no "
            "price for this hour. Code tries every hour until 13 January 2027 at 07:00.") in text
    assert "already open" not in text and "until today at 07:00." in shown(2, day=TODAY + DAY)[1]
    # From 07:00 on nothing is bought any more, also before the check of that hour has said so.
    approval, text = shown(7, 2, TODAY + DAY)
    assert approval == {"until": None, "why": "There is no price for this hour."}
    assert ("It was approved, but it was not bought. There is no price for this hour.") in text


def test_an_approval_that_ended_without_a_trade_says_why(world):
    first = f"{TODAY - DAY}-SOL"
    world.memo(TODAY - DAY, idea("SOL"))
    world.judged(first, "fund", "fund", when=at(TODAY - DAY, 8, 55))
    unlock = "A large unlock comes on {} and the trade could be open."
    world.hour(TODAY - DAY, 10, waiting={first: unlock.format("2027-01-20")},
               problems=["SOL has no price."])
    why = f"The approval ended with the next morning. The last reason: {unlock}"
    world.hour(TODAY, 7, problems=[
        f"SOL was approved and was not bought. {why.format('2027-01-20')}"])
    second = approved_idea(world)
    world.hour(TODAY, 9, waiting={second: "It was approved after this hour began."})
    ended = "SOL was approved and was not bought. The price reached the target first."
    world.hour(TODAY, 10, problems=[ended])
    now = at(TODAY, 10)
    today, before = world.data(now)["ideas"]
    assert before["approval"] == {"until": None, "why": why.format("2027-01-20")}
    assert today["approval"] == {"until": None, "why": "The price reached the target first."}
    text = Browser(world.store, now=now).signed_in().open().text
    why = why.format("20 January 2027")
    assert f"It was approved, but it was not bought. {why}" in text
    assert f"Today at 07:00: SOL was approved and was not bought. {why}" in text
    assert "it was not bought. The price reached the target first." in text


def test_an_approved_idea_in_bitcoin_is_never_waited_for(world):
    approved_idea(world, "BTC", steady_coin=True, gates=[
        ("followed_only", False, "BTC is followed without money: the steady part holds it.")])
    assert world.data()["ideas"][0]["approval"] is None
    text = Browser(world.store).signed_in().open().text
    assert "It got no money." in text and "the steady part holds it." in text


def test_a_trade_that_began_later_than_its_plan_says_so(world):
    """The result is that of the plan, from the first price worth paying. Both are shown."""
    idea_id = approved_idea(world)
    world.fill("buy", "SOL", "1000", "1.24", "4", at(TODAY, 11, 0), idea_id=idea_id)
    assert world.data(at(TODAY, 12))["ideas"][0]["approval"] is None
    now = at(TODAY + 3 * DAY, 12)
    world.followed(idea_id, "TARGET_HIT", 1.9, now, bought_at=at(TODAY, 10, 0), bought_price="1.20")
    text = Browser(world.store, now=now).signed_in().open().text
    assert ("The money went in later than the plan did: on 12 January 2027 at 11:00 for $1.24, "
            "not on 12 January 2027 at 10:00 for $1.20. So the account's result is not that of "
            "the plan.") in text


def test_a_trade_that_began_with_its_plan_says_nothing_about_it(world):
    idea_id = approved_idea(world)
    world.fill("buy", "SOL", "1000", "1.20", "4", at(TODAY, 9, 0), idea_id=idea_id)
    world.followed(idea_id, "TARGET_HIT", 1.9, bought_at=at(TODAY, 9, 0), bought_price="1.20")
    text = Browser(world.store).signed_in().open().text
    assert "It reached its target." in text and "later than the plan" not in text


def test_an_idea_its_plan_never_bought_does_not_blame_the_price_alone(world):
    """At or below the exit price it is not bought either, however cheap it was."""
    idea_id = approved_idea(world)
    world.followed(idea_id, "NEVER_BOUGHT", None)
    text = Browser(world.store).signed_in().open().text
    assert ("Its plan never bought it: no price was low enough, or the price fell to the exit "
            "price first. So it does not count.") in text


def test_an_idea_that_nobody_could_judge_says_why(world):
    versions = {seat: v for seat, v in VERSIONS.items() if seat != "judge_lead"}
    world.memo(TODAY, idea("SOL"), idea("UNI", problems=["exit_price must be below entry_max"]))
    world.judged(f"{TODAY}-SOL", None, "fund")
    world.put("LOOP_DECISION", f"loop:idea:{TODAY}-UNI:decision", NOW, idea_id=f"{TODAY}-UNI",
              coin="UNI", kind="pressure", result="not_judged", answers={}, gates=[],
              expected_gain=None, steady_coin=False)
    sol, uni = world.data(versions=versions)["ideas"]
    assert sol["judges"][0]["answer"] is None and sol["judges"][1]["answer"] == "fund"
    assert uni["judges"] == [] and uni["problems"]
    text = Browser(world.store, versions=versions).signed_in().open().text
    assert "incomplete" in text
    assert "The exit price must be below the highest price worth paying." in text


def test_ideas_are_newest_first_and_capped(world):
    for back in reversed(range(8)):
        world.memo(TODAY - back * DAY, idea("SOL"), idea("UNI"))
    data = world.data()
    assert data["ideas"][0]["idea_id"] == f"{TODAY}-SOL"
    assert data["ideas_left_out"] == 16 - len(data["ideas"]) > 0
    assert f"{data['ideas_left_out']} older ideas are not shown" in Browser(
        world.store).signed_in().open().text


def test_few_results_are_called_few(world):
    world.memo(TODAY, reason="Nothing is mispriced.")
    for n, result in enumerate((0.5, -1.0, None)):
        world.followed(f"{TODAY - n * DAY}-SOL", result=result)
    results = world.data()["results"]
    assert results == {"count": 2, "average": -0.25}
    text = Browser(world.store).signed_in().open().text
    assert "2 finished ideas" in text and "lost 0.25" in text and "small sample" in text


def test_an_idea_that_was_brought_back_is_shown_apart_and_not_counted(world):
    first, again = TODAY - 6 * DAY, TODAY - 2 * DAY
    world.memo(first, idea())
    world.memo(again, idea(back_again=f"{first}-SOL"))
    for day, result in ((first, -1.0), (again, 2.0)):
        world.judged(f"{day}-SOL", result="fund")
        world.followed(f"{day}-SOL", result=result)
    assert world.data()["results"] == {"count": 1, "average": -1.0}
    text = Browser(world.store).signed_in().open().text
    assert "1 finished idea so far" in text and "it lost 1.00 for every 1.00 at risk" in text
    assert text.count("An earlier idea, brought back after a wait. Its result is not counted.") == 1


def test_an_idea_that_was_put_off_says_why_and_is_dated_by_its_decision(world):
    yesterday = TODAY - DAY
    world.memo(yesterday, idea())
    world.put("LOOP_STEP", f"loop:{yesterday}:judges", at(yesterday), step="judges",
              put_off=[f"{yesterday}-SOL"])
    text = Browser(world.store).signed_in().open().text
    assert "Not decided yet. The day's limit for AI spending stopped its judges, so they go on " \
        "the next morning." in text
    world.judged(f"{yesterday}-SOL", gates=[("market", False, "Bitcoin is weak.")],
                 when=at(TODAY, 8, 55))
    text = Browser(world.store).signed_in().open().text
    assert "Why it got no money, as of 12 January 2027" in text and "Not decided" not in text


def test_a_question_that_a_judge_could_not_answer_is_shown(world):
    """It counts like a yes, so the reject needs that reason on the page."""
    world.memo(TODAY, idea())
    world.judged(f"{TODAY}-SOL", questions={
        "new_on_coinbase": False, "binance_notice": None, "removal_notice": True})
    text = Browser(world.store).signed_in().open().text
    assert "Not found out, which counts like a yes: Binance announced a listing" in text
    assert "A large exchange has announced that it will remove it." in text
    assert "less than 30 days" not in text and "Not found out, which counts like a yes: A " \
        not in text


def test_ai_text_is_escaped(world):
    attack = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    world.forecast(market_view=attack, what_changed=attack)
    world.lesson(TODAY - DAY, why=attack)
    world.memo(TODAY, idea("SOL", view=attack), idea("UNI", problems=[attack]), view=attack,
               reason=attack)
    world.judged(f"{TODAY}-SOL", "wait", "reject", reasons=attack, missing_evidence=attack,
                 errors=[{"field": attack, "kind": attack, "explanation": attack}],
                 wait={"kind": attack, "value": attack}, gates=[("price", False, attack)])
    world.fill("sell", attack, "1", "1", "0", at(TODAY, 9), part="ideas", idea_id=attack,
               reason=attack)
    ask(world.store, "grow", {"scanner": 1}, attack, NOW)
    seen = Browser(world.store, status={"alive": True, "problems": [attack]}).signed_in().open()
    assert not [tag for tag, _ in seen.tags if tag in ("script", "img")]
    assert "<script" not in seen.html and "<img" not in seen.html
    assert seen.text.count("alert(1)") >= 12


def test_a_draft_that_makes_no_sense_does_not_break_the_page(world):
    world.memo(TODAY, idea("SOL", problems=["view is empty"], view=None, figures="none",
                           entry_max=None, exit_price="soon", target=[], hold_days="long",
                           kind=7, chance=None))
    assert "incomplete" in Browser(world.store).signed_in().open().text


def test_a_trade_closed_early_shows_the_condition_and_its_source(world):
    ids = {coin: f"{TODAY - 3 * DAY}-{coin}" for coin in ("SOL", "UNI", "LDO", "ONDO")}
    world.memo(TODAY - 3 * DAY, *(idea(coin) for coin in ("SOL", "UNI", "LDO")))
    for coin, idea_id in ids.items():
        world.fill("buy", coin, "1000", "2", "7", at(TODAY - 3 * DAY, 9, 5), idea_id=idea_id)
    world.forecast(open_ideas=[
        {"idea_id": ids["SOL"], "broken": True, "condition": "The estate moves more coins.",
         "fact": None, "url": "https://news.example/estate"},
        {"idea_id": ids["UNI"], "broken": True, "condition": "Something else.", "fact": None,
         "url": "javascript:alert(1)"},
        {"idea_id": ids["LDO"], "broken": False, "condition": None, "fact": None, "url": None}])
    for coin in ("SOL", "UNI"):
        world.fill("sell", coin, "1000", "1.9", "6.65", at(TODAY, 9, 5), idea_id=ids[coin],
                   reason="A written condition of this idea has happened.")
    world.fill("sell", "LDO", "1000", "2.5", "8.75", at(TODAY - DAY, 20, 5), idea_id=ids["LDO"],
               reason="It reached its target.")
    world.fill("sell", "ONDO", "1000", "2.5", "8.75", at(TODAY - DAY, 5, 5), idea_id=ids["ONDO"],
               reason="Too long ago to be news.")
    closed = {row["coin"]: row for row in world.data()["closed"]}
    assert set(closed) == {"SOL", "UNI", "LDO"}
    assert closed["SOL"]["made"] == D("-113.65")  # 1,900 - 6.65 - 2,000 - 7
    assert closed["SOL"]["broken"]["condition"] == "The estate moves more coins."
    assert closed["LDO"]["broken"] is None
    seen = Browser(world.store).signed_in().open()
    assert "https://news.example/estate" in seen.links
    assert not any(link.startswith("javascript") for link in seen.links)


def test_an_address_that_a_browser_reads_differently_is_no_link(world):
    """Browsers take a backslash for a slash, so this one leads to the first of the two sites."""
    world.memo(TODAY - 3 * DAY, idea())
    idea_id, url = f"{TODAY - 3 * DAY}-SOL", "https://evil.example\\@news.example/estate"
    world.fill("buy", "SOL", "1000", "2", "7", at(TODAY - 3 * DAY, 9, 5), idea_id=idea_id)
    world.forecast(open_ideas=[{"idea_id": idea_id, "broken": True, "condition": "It moved.",
                                "fact": None, "url": url}])
    world.fill("sell", "SOL", "1000", "1.9", "6.65", at(TODAY, 9, 5), idea_id=idea_id,
               reason="A written condition of this idea has happened.")
    seen = Browser(world.store).signed_in().open()
    assert url in seen.text and not any("example" in link for link in seen.links)


LOST = "Coinbase has had no price for SOL for 7 days, so the account counts it as lost."


def test_an_idea_whose_coin_is_gone_is_shown_as_lost(world):
    idea_id = f"{TODAY - 8 * DAY}-SOL"
    world.memo(TODAY - 8 * DAY, idea("SOL"))
    world.judged(idea_id, "fund", "fund", when=at(TODAY - 8 * DAY, 8, 55))
    world.fill("buy", "SOL", "1000", "2", "7", at(TODAY - 8 * DAY, 9, 5), idea_id=idea_id)
    world.fill("sell", "SOL", "1000", "0", "0", at(TODAY, 9, 5), idea_id=idea_id, reason=LOST)
    world.hour(value="97993", ideas_gain="-2007")
    data = world.data()
    (closed,) = data["closed"]
    assert (closed["price"], closed["made"]) == (0, D(-2007))
    assert (data["money"]["ideas"], data["money"]["open_ideas"]) == (0, [])
    text = Browser(world.store).signed_in().open().text
    assert f"Lost SOL , today at 09:05. {LOST}" in text
    assert f"SOL , today at 09:05, without a price. {LOST} The account lost $2,007" in \
        text.split("Ideas closed since")[1]
    assert ("Still being followed. With $2,000 in it, the account lost $2,007, because Coinbase "
            "had no price for its coin any more.") in text
    assert "at $0" not in text and "for $0" not in text and "Sold SOL" not in text


def test_a_lost_coin_leaves_the_account_before_its_value_is_known_again(world):
    """Two coins are gone, and only one of them for a week. The page still counts from the last
    hour in which both had a price."""
    ids = {coin: f"{TODAY - 9 * DAY}-{coin}" for coin in ("SOL", "UNI")}
    for coin, idea_id in ids.items():  # 1,000 dollars each, and 3 of cost.
        world.fill("buy", coin, "10", "100", "3", at(TODAY - 9 * DAY, 9, 5), idea_id=idea_id)
    world.value(TODAY - 8 * DAY, prices={"SOL": "110", "UNI": "100"})
    world.value(TODAY - 7 * DAY, value=None, prices={"UNI": "100"})
    world.hour(TODAY - 8 * DAY, value="100094", ideas_gain="94")
    world.hour(TODAY - DAY, value=None, ideas_gain=None)
    world.fill("sell", "SOL", "10", "0", "0", at(TODAY, 9, 5), idea_id=ids["SOL"], reason=LOST)
    world.hour(value=None, ideas_gain=None)
    money = world.data()["money"]
    assert (money["cash"], money["ideas"], money["value"]) == (D(97994), D(1000), D(98994))
    assert money["ideas_gain"] == D(-1006)
    # The other one follows, and now nothing is held.
    world.fill("sell", "UNI", "10", "0", "0", at(TODAY, 9, 6), idea_id=ids["UNI"], reason=LOST)
    money = world.data()["money"]
    assert (money["ideas"], money["value"], money["ideas_gain"]) == (0, D(97994), D(-2006))


def test_a_condition_that_the_reason_names_already_is_not_repeated(world):
    idea_id = f"{TODAY - 3 * DAY}-SOL"
    world.memo(TODAY - 3 * DAY, idea("SOL"))
    world.fill("buy", "SOL", "1000", "2", "7", at(TODAY - 3 * DAY, 9, 5), idea_id=idea_id)
    world.forecast(open_ideas=[{"idea_id": idea_id, "broken": True, "fact": None,
                                "condition": "The estate moves more coins.",
                                "url": "https://www.sec.gov@evil.example/estate"}])
    world.fill("sell", "SOL", "1000", "1.9", "6.65", at(TODAY, 9, 5), idea_id=idea_id, reason=(
        "Closed early, because a written condition has happened: The estate moves more coins."))
    part = Browser(world.store).signed_in().open().text.split("Ideas closed since")[1]
    assert part.count("The estate moves more coins.") == 1
    # A link is named after the place it leads to, whatever stands before the @.
    assert "The scanner's source: evil.example ." in part and "sec.gov" not in part


def test_dates_and_ids_from_our_own_code_are_written_as_people_write_them(world):
    world.memo(TODAY - DAY, idea("SOL"))
    world.put("LOOP_MEMO", f"loop:{TODAY}:memo", NOW, arm="plain-1", view="-", ideas=[],
              reasons=["What a judge was waiting for has happened: 2027-01-04-DOT."],
              no_trade_reason="-")
    world.judged(f"{TODAY - DAY}-SOL", gates=[
        ("unlock", False, "A large unlock comes on 2027-01-20 and the trade could be open.")])
    world.fill("buy", "SOL", "1", "2", "1", NOW, idea_id=f"{TODAY - DAY}-SOL",
               reason="It names 2027-02-31.")
    world.put("LOOP_RECHECK", f"loop:{TODAY}:recheck", NOW,
              differences=["The account on the morning of 2027-01-11 differs."])
    text = Browser(world.store).signed_in().open().text
    assert "waiting for has happened: DOT of 4 January 2027." in text
    assert "A large unlock comes on 20 January 2027 and" in text
    # Such a reason can say "today", which was the day of the idea.
    assert "Why it got no money, as of 11 January 2027:" in text
    assert "on the morning of 11 January 2027 differs." in text
    assert "It names 2027-02-31." in text  # No such day: an AI can write anything.


# --- Experiments, judges and lessons --------------------------------------------------------------


def test_before_ten_clean_days_no_experiment_has_started(world):
    for back in (5, 4, 3, 2, 1):
        world.done(TODAY - back * DAY, missed=["news"] if back == 4 else ())
    data = world.data()
    assert data["clean"] == {"days": 3, "first": None}
    assert [e["round"] for e in data["experiments"]] == [None, None]
    text = Browser(world.store).signed_in().open().text
    assert "3 of 10" in text and "Not started" in text


def test_a_running_experiment_shows_the_day_and_the_next_review(world):
    first = TODAY - 30 * DAY
    world.round(first)
    world.review(TODAY - 2 * DAY)
    scanner = world.data()["experiments"][0]
    assert (scanner["round"], scanner["day"], scanner["review_day"]) == (1, 30, 56)
    assert scanner["review_date"] == first + 56 * DAY and scanner["result"] is None
    assert scanner["reviews"][0]["result"] == "NOT_YET"
    text = Browser(world.store).signed_in().open().text
    for words in ("Day 30 of 84", "26 days", "Not proven", "53.0%", "calmest coins", "71%"):
        assert words in text, words


def test_a_review_that_waits_for_graded_mornings_says_so(world):
    world.round(TODAY - 31 * DAY)
    scanner = world.data()["experiments"][0]
    assert (scanner["review_day"], scanner["review_date"]) == (28, TODAY - 3 * DAY)
    assert "90% of its mornings are graded" in Browser(world.store).signed_in().open().text


def test_a_pass_still_shows_its_lean(world):
    world.round(TODAY - 60 * DAY)
    world.review(TODAY - 4 * DAY, "PASS", 56)
    assert world.data()["experiments"][0]["result"] == "PASS"
    text = Browser(world.store).signed_in().open().text
    assert "Passed" in text and "lean" in text and "71%" in text


def test_reviews_of_other_scanners_stand_apart_and_are_named(world):
    """All of them are "day 28, round 1" of something."""
    world.round(TODAY - 100 * DAY)
    world.review(TODAY - 72 * DAY, "FAIL", score=0.462)
    world.seats(TODAY - 60 * DAY, scanner="SCANNER_V1-second")
    world.round(TODAY - 60 * DAY, arm="plain-2")
    world.review(TODAY - 32 * DAY, "PASS", arm="plain-2", score=0.605)
    scanner = world.data()["experiments"][0]
    assert [review["arm"] for review in scanner["reviews"]] == ["plain-2"]
    assert [review["arm"] for review in scanner["earlier"]] == ["plain-1"]
    text = Browser(world.store).signed_in().open().text
    now, earlier = text.split("1. Can the scanner forecast?")[1].split("Earlier scanners")[:2]
    assert "Passed." in now and "60.5%" in now and "46.2%" not in now and "failed" not in now
    assert earlier.strip().startswith("Version 1, without lessons, day 28, round 1, ")
    assert "46.2%" in earlier


@pytest.mark.parametrize(("name", "result", "words"), [
    ("scanner", "PASS", "Once 20 finished ideas have made money, you are asked about larger ideas"),
    ("scanner", "FAIL", "New ideas get no money until another scanner takes its place"),
    ("lessons", "PASS", "You are asked whether the scanner with lessons takes over"),
    ("lessons", "FAIL", "There are no more lessons")])
def test_a_result_says_what_follows_from_it(world, name, result, words):
    arm = "plain-1" if name == "scanner" else "lessons-1"
    world.lesson(TODAY - 60 * DAY, days=90)
    world.round(TODAY - 60 * DAY, name, arm)
    assert words not in Browser(world.store).signed_in().open().text
    world.review(TODAY - 4 * DAY, result, 56, name, arm)
    assert words in Browser(world.store).signed_in().open().text


def test_a_last_round_without_a_pass_says_why_it_failed(world):
    """The score can be above luck and still not enough."""
    world.round(TODAY - 90 * DAY, number=2)
    world.review(TODAY - 6 * DAY, "FAIL", 84, number=2, distance=1.27, limit=1.71)
    last = "This was the last round, so not proven counts as failed."
    assert last in Browser(world.store).signed_in().open().text
    below = World()
    below.seats()
    below.round(TODAY - 60 * DAY)
    below.review(TODAY - 4 * DAY, "FAIL", 56, distance=-0.4)
    assert last not in Browser(below.store).signed_in().open().text


def test_the_lessons_experiment_warns_about_luck(world):
    world.lesson(TODAY - 40 * DAY, days=60)
    world.round(TODAY - 40 * DAY)
    world.round(TODAY - 40 * DAY, "lessons", "lessons-1")
    world.review(TODAY - 12 * DAY, experiment="lessons", arm="lessons-1", score=0.012,
                 average=0.001, rivals={})
    lessons = world.data()["experiments"][1]
    assert lessons["round"] == 1 and lessons["reviews"][0]["score"] == 0.012
    text = Browser(world.store).signed_in().open().text
    assert "1 time in 15" in text
    assert "right 1.2 more times in every 100 than without, and 0.1 more when shuffled" in text


def test_a_score_below_the_shuffled_average_is_called_below(world):
    world.round(TODAY - 40 * DAY)
    world.review(TODAY - 12 * DAY, score=0.5, average=0.505, distance=-0.5)
    text = Browser(world.store).signed_in().open().text
    assert "0.50 times the usual swing of luck below the shuffled average" in text


def test_versions_and_rounds_tried_are_counted(world):
    world.round(TODAY - 90 * DAY)
    world.round(TODAY - 6 * DAY, number=2)
    world.seats(TODAY - DAY, scanner="SCANNER_V1-second")
    data = world.data(versions={**VERSIONS, "scanner": "SCANNER_V1-second"})
    assert data["tried"] == {"versions": 2, "rounds": 2, "judges": [1, 1]}
    assert data["experiments"][0]["round"] is None  # The new version starts at day zero.
    text = Browser(world.store).signed_in().open().text
    assert "2 versions" in text and "2 rounds" in text


def test_the_versions_of_the_judges_that_were_tried_are_counted(world):
    """A judge that is replaced until one passes can pass by luck too (design section 9)."""
    for n in (2, 3):
        world.seats(TODAY - DAY, judge_lead=f"JUDGE_V1-{n}")
    assert world.data()["tried"]["judges"] == [3, 1]
    text = Browser(world.store).signed_in().open().text
    assert "Tried so far: 3 versions of the lead judge and 1 of the second." in text


def test_the_judges_practice_score(world):
    world.practice("judge_lead", 9, caught=True, alarm=True)
    versions = {seat: v for seat, v in VERSIONS.items() if seat != "judge_second"}
    lead, second = world.data(versions=versions)["judges"]
    assert (lead["pairs"], lead["catches"], lead["false_alarms"], lead["state"]) == (
        9, 9, 9, "GOING")
    assert second["state"] == "not set up"
    text = Browser(world.store, versions=versions).signed_in().open().text
    assert "9 of 24" in text and "17" in text and "not set up" in text


def test_a_judge_in_a_new_version_waits_for_a_yes(world):
    newer = {**VERSIONS, "judge_lead": "JUDGE_V1-new"}
    reviews.note_versions(world.store, newer, TODAY, NOW)
    assert world.data(versions=newer)["judges"][0]["state"] == "waits for a yes"


def test_every_lesson_is_marked_not_proven(world):
    world.lesson(TODAY - 10 * DAY)
    world.lesson(TODAY - 2 * DAY, "L-2", feature="ret28", part="bottom", says="beat")
    world.lesson(TODAY - 40 * DAY, "L-0")
    world.put("LOOP_LESSON_END", "loop:lesson:L-0:end", at(TODAY - 12 * DAY), lesson_id="L-0",
              day=TODAY - 12 * DAY, result="drop", right=9, graded=20)
    day, coins = TODAY - 9 * DAY, facts_sheet(TODAY - 9 * DAY)["coins"]
    world.facts(day)
    jumpy = sorted(COINS, key=lambda coin: coins[coin]["vol90"])
    world.grade(day, moves={coin: -n / 1000 for n, coin in enumerate(jumpy)})
    data = world.data()
    assert [(row["right"], row["graded"]) for row in data["lessons"]] == [(1, 1), (0, 0)]
    assert data["ended_lessons"][0]["right"] == 9
    text = Browser(world.store).signed_in().open().text
    assert text.count("Not proven.") >= 2 and "4 times in 10" in text
    assert "top third by 90-day volatility" in text and "Jumpy coins fall harder." in text


def test_the_page_knows_which_scanner_sees_the_lessons(world):
    def lessons():
        text = Browser(world.store).signed_in().open().text
        return text.split("Predictions from the weekly review.")[1]

    assert "sees them" not in lessons()  # There is no lesson yet, so there is one scanner.
    world.lesson(TODAY - 60 * DAY, days=90)
    assert "Only one of the two scanners sees them." in lessons()
    world.round(TODAY - 60 * DAY)
    world.round(TODAY - 60 * DAY, "lessons", "lessons-1")
    world.review(TODAY - 4 * DAY, "FAIL", 56, "lessons", "lessons-1")
    assert "No scanner sees them any more: the lessons failed their test on 8 January 2027, so " \
        "there are no weekly reviews." in lessons()
    text = Browser(world.store).signed_in().open().text
    done = "Both are decided, so nothing about the scanner is being tested now."
    assert done not in text
    world.review(TODAY - 3 * DAY, "PASS", 56)
    text = Browser(world.store).signed_in().open().text
    assert done in text and "LOOP_SEATS_JSON" in text


def test_a_scanner_with_lessons_that_took_over_sees_them(world):
    world.lesson(TODAY - 60 * DAY, days=90)
    long_ago = NOW - 40 * DAY
    ask_id = ask(world.store, "lessons_take_over", {"arm": "lessons-1"}, "Shall it?", long_ago)
    world.put("LOOP_ANSWER", f"loop:ask:{ask_id}:answer", long_ago, ask_id=ask_id, yes=True)
    text = Browser(world.store).signed_in().open().text
    assert "The scanner in charge sees them." in text and "Only one of the two" not in text


def test_a_gain_that_does_not_hold_is_said(world, monkeypatch):
    assert "not holding" not in Browser(world.store).signed_in().open().text
    monkeypatch.setattr(reviews, "not_holding", lambda store, day: True)
    assert world.data()["not_holding"] is True
    text = Browser(world.store).signed_in().open().text
    assert "Gain not holding" in text and "Nothing puts the old one back by itself" in text


# --- Costs, speed and words -----------------------------------------------------------------------


def test_the_ai_cost_of_today_and_this_month(world):
    world.paid(TODAY, "1.25", "a")
    world.paid(TODAY, None, "b")  # It never ended, so it counts at what was set aside.
    world.paid(TODAY - DAY, "2.00", "c")
    world.paid(TODAY - 20 * DAY, "50", "last month")
    assert world.data()["cost"] == {"day": D("5.25"), "month": D("7.25")}
    text = Browser(world.store).signed_in().open().text
    assert "$5.25" in text and "$7.25" in text and "$15" in text and "$250" in text


def busy_year(days=365):
    """A year of records in the usual sizes."""
    world = World(started=TODAY - days * DAY)
    first = TODAY - days * DAY
    world.seats(first)
    world.round(TODAY - 60 * DAY)
    coins = ("SOL", "UNI", "LDO", "ONDO", "ARB")
    text = "A plain sentence of a usual length about the market. " * 8
    for n in range(days + 1):
        day = first + n * DAY
        world.facts(day)
        world.value(day, prices={coin: "1.23" for coin in COINS})
        for arm in ("plain-1", "lessons-1"):
            world.forecast(day, arm, market_view=text, what_changed=text)
            for horizon in (1, 7):
                if day + horizon * DAY < TODAY:
                    world.grade(day, arm, horizon)
        for call in range(6):
            world.paid(day, "0.50", f"{day}:{call}")
        if day < TODAY:
            world.done(day)
        if day.weekday() == 0:
            coin = coins[n % len(coins)]
            idea_id = f"{day}-{coin}"
            world.memo(day, idea(coin, view=text), view=text)
            world.judged(idea_id, "fund", "reject", reasons=text)
            world.followed(idea_id, result=0.1 * (n % 5 - 2))
            world.fill("buy", coin, "2000", "1.20", "8", at(day, 10), idea_id=idea_id)
            world.fill("sell", coin, "2000", "1.25", "8", at(day + DAY, 10), idea_id=idea_id)
        if day.weekday() == 6:
            world.lesson(day + DAY, f"L-{n}")
    for seat in JUDGES:
        world.practice(seat, 24)
    for n in range(24 * days):
        moment = at(first, 0, 0).astimezone(UTC) + timedelta(hours=n)
        world.put("LOOP_HOUR", f"loop:hour:{moment.isoformat()}", moment, hour=moment,
                  problems=[], waiting={}, no_price=[], no_candle=[], value=f"{100000 + n}.12",
                  steady_gain="10.12", ideas_gain="3.10")
    return world


class Counting(MemoryStore):
    """Counts how often each kind of record is read whole."""

    def __init__(self, rows):
        super().__init__()
        self._rows, self.reads = rows, Counter()

    @contextmanager
    def transaction(self):
        with super().transaction() as tx:
            read = tx.all

            def counted(kind):
                self.reads[kind] += 1
                return read(kind)

            tx.all = counted
            yield tx


def test_a_year_of_records_is_read_once_and_quickly():
    store = Counting(busy_year().store._rows)
    started = time.perf_counter()
    data = page_data(store, NOW, VERSIONS)
    took = time.perf_counter() - started
    assert store.reads and max(store.reads.values()) == 1, store.reads
    assert "LOOP_AI_TEXT" not in store.reads
    assert took < 5, took  # About a second alone. Machines that run tests are busy.
    assert len(data["money"]["history"]) == 90 and len(data["ideas"]) == 10
    page = Browser(store).signed_in().http.get("/")
    assert len(page.content) < 200_000


CODE_WORDS = re.compile(
    r"\bLOOP_|_V1|plain-\d|lessons-\d|judge_|NOT_YET|NOT_JUDGED|not_judged|TARGET_HIT|EXIT_HIT"
    r"|TIME_UP|NEVER_BOUGHT|entry_max|exit_price|hold_days|dvol30|vol90|ret28|near_high|\bp7\b"
    r"|\bNone\b(?! is| has)|\bTrue\b|\bFalse\b(?! alarms)|Decimal|\bnull\b|\bnan\b|test-model")


def test_the_owner_reads_no_code_names(world, steps):
    steps += [StepState("news", "missed", ""), StepState("judges", "not set up", "")]
    world.hour()
    world.facts()
    world.forecast()
    world.round(TODAY - 30 * DAY)
    world.review(TODAY - 2 * DAY)
    world.lesson(TODAY - 2 * DAY)
    world.grade(TODAY - 8 * DAY)
    world.facts(TODAY - 8 * DAY)
    statuses = ("TIME_UP", "EXIT_HIT", "TARGET_HIT", "NEVER_BOUGHT", "UNKNOWN")
    for back, status in enumerate(statuses, 1):
        world.memo(TODAY - back * DAY, idea("SOL"))
        world.judged(f"{TODAY - back * DAY}-SOL", "fund", "wait")
        world.followed(f"{TODAY - back * DAY}-SOL", status, None)
    world.practice("judge_lead", 24)
    for scope in ("ideas", "steady", "type:pressure"):
        add_pause(world.store, scope, "It lost too much.", NOW)
    for number, version in enumerate(("JUDGE_V1-new",), 2):
        ask(world.store, "new_version", {"seat": "judge_lead", "number": number,
                                         "version": version}, "Use the new lead judge?", NOW)
    seen = Browser(world.store, versions={**VERSIONS, "judge_lead": "JUDGE_V1-new"}
                   ).signed_in().open()
    assert not CODE_WORDS.findall(seen.text)
    assert "\u2014" not in seen.text  # No em dashes.


def test_the_data_is_plain(world):
    world.hour()
    world.memo(TODAY, idea())
    json.dumps(world.data(), default=str)
