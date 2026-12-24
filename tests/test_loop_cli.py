"""The commands: what they refuse, how the service runs and stops, and a rehearsal."""

import ast
import contextlib
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, date, datetime, timedelta
from functools import cache, partial
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import psycopg
import pytest
from anthropic import Anthropic, Timeout
from psycopg import sql

from catalyst_lab import cli as main_cli
from catalyst_lab import localdb
from catalyst_lab.authorization import RiskRepository
from catalyst_lab.history_bars import HistoryBarError
from catalyst_lab.loop import cli, engine, rehearsal
from catalyst_lab.loop.desk import Desk, every_version
from catalyst_lab.loop.engine import MorningFailed
from catalyst_lab.loop.seats import (
    PROMPTS,
    ScriptedSeat,
    SeatError,
    SeatRequest,
    reserved_cost,
    version_id,
)
from catalyst_lab.loop.store import LoopStore, MemoryStore
from catalyst_lab.loop.trader import from_record
from catalyst_lab.managed_store import ManagedStore
from tests.loop_kit import Clock, FakeMarket

ROOT = Path(__file__).resolve().parents[1]
DAY, HOUR = timedelta(days=1), timedelta(hours=1)
PASSPHRASE = "a long passphrase for tests"
KEY = "test-key-that-opens-nothing"
SECRET = "postgres://somebody:hidden@somewhere"
SEAT = {"provider": "claude", "model": "test-model", "prices": {"input": "4", "output": "20"}}
RISING = {"BTC": 0.0005, "ETH": 0.0005}


def seats(**changes):
    return json.dumps({"scanner": {**SEAT, **changes}})


def ny(day, clock):
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=cli.NEW_YORK).astimezone(UTC)


# --- A ledger and a world of its own ------------------------------------------------------------


@pytest.fixture(scope="module")
def cluster():
    with tempfile.TemporaryDirectory(prefix="catalyst-cli-", dir="/tmp") as directory:
        localdb.start(Path(directory))
        try:
            yield Path(directory)
        finally:
            localdb.stop(Path(directory))


@pytest.fixture
def ledger(cluster):
    """A new ledger with nothing in it. ``url`` gives the connection for a role."""
    name = "test_" + uuid4().hex

    def url(role="catalyst_risk", database=name):
        return localdb.connection_url(cluster, role).replace("dbname=catalyst_lab",
                                                             f"dbname={database}")

    def owner(statement):
        with psycopg.connect(url("lab_owner"), autocommit=True) as conn:
            return conn.execute(statement)

    with psycopg.connect(url("lab_owner", "postgres"), autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE catalyst_lab").format(
            sql.Identifier(name)))
    yield SimpleNamespace(url=url, owner=owner, env={"LOOP_DATABASE_URL": url()})
    with psycopg.connect(url("lab_owner", "postgres"), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def records(ledger):
    return LoopStore(ManagedStore(RiskRepository(ledger.url())))


@pytest.fixture
def world(monkeypatch):
    """A clock and prices that a test controls, and nothing from the web."""
    clock = Clock(ny("2026-12-28", "08:05"))
    market = FakeMarket(clock, drift=RISING)
    monkeypatch.setattr(cli, "_now", clock.now)
    monkeypatch.setattr(cli, "CLOCKS_APART", timedelta(days=9999))
    monkeypatch.setattr(cli, "_market", lambda env, now: market)
    monkeypatch.setattr(engine, "fetch_schedules", lambda client, coins: {
        "source": "test", "coins": {coin: {"slug": coin, "error": None, "unlocks": []}
                                    for coin in coins}})
    return clock


def run(monkeypatch, env, *words):
    """One command as a person would type it. Only ``env`` is in its environment."""
    monkeypatch.setattr(cli.os, "environ", env)
    monkeypatch.setattr(cli.signal, "signal", lambda *_: None)  # pytest keeps its own.
    monkeypatch.setattr(cli, "LEDGER_WAIT", 0)
    cli.main(list(words))


def refusal(monkeypatch, env, *words):
    with pytest.raises(SystemExit) as refused:
        run(monkeypatch, env, *words)
    assert isinstance(refused.value.code, str)
    return refused.value.code


# --- What serve and tick refuse -----------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "APCA_API_KEY_ID", "APCA_API_SECRET_KEY", "ALPACA_API_KEY", "TYPESAFE_API_KEY",
    "MANAGED_DATABASE_URL", "JEV_WORKER_DATABASE_URL", "MANAGED_OPERATOR_TOKEN",
    "OPERATOR_DATABASE_PASSWORD"])
@pytest.mark.parametrize("command", ["serve", "tick"])
def test_serve_refuses_any_broker_key_in_its_environment(monkeypatch, name, command):
    said = refusal(monkeypatch, {"LOOP_DATABASE_URL": "x", name: "do-not-repeat"}, command)
    assert name in said and "do-not-repeat" not in said


def test_wrong_settings_are_told_without_a_secret(monkeypatch):
    assert "LOOP_DATABASE_URL is not set" in refusal(monkeypatch, {}, "serve")
    env = {"LOOP_DATABASE_URL": SECRET, "LOOP_OWNER_PASSPHRASE": "short"}
    said = refusal(monkeypatch, env, "serve")
    assert "LOOP_OWNER_PASSPHRASE" in said and "short" not in said and "hidden" not in said


@pytest.mark.parametrize("command", ["serve", "tick", "status"])
def test_made_up_answers_cannot_enter_a_real_ledger(monkeypatch, ledger, world, command):
    env = {**ledger.env, "LOOP_SEATS_JSON": seats(provider="scripted")}
    assert "only for a rehearsal" in refusal(monkeypatch, env, command)
    assert "unknown provider" in refusal(
        monkeypatch, {**ledger.env, "LOOP_SEATS_JSON": seats(provider="other")}, command)
    assert records(ledger).get("loop:start") is None


@pytest.mark.parametrize("command", ["serve", "tick"])
def test_a_ledger_of_a_rehearsal_is_refused(monkeypatch, ledger, world, command):
    records(ledger).put("LOOP_START", "loop:start", {"start_cash": "1", "rehearsal": True},
                        world.now())
    assert "rehearsal" in refusal(monkeypatch, ledger.env, command, *(
        ["--port", "0"] if command == "serve" else []))


@pytest.mark.parametrize("command", ["serve", "tick"])
def test_serve_refuses_to_start_twice(monkeypatch, ledger, world, command):
    with records(ledger).alone() as alone:
        assert alone
        assert "running already" in refusal(monkeypatch, ledger.env, command)
    assert records(ledger).get("loop:start") is None


def test_a_ledger_that_cannot_be_used_says_what_to_do(monkeypatch, ledger, world):
    def said(url):
        text = refusal(monkeypatch, {"LOOP_DATABASE_URL": url}, "status")
        assert "hidden" not in text and "socket" not in text
        return text

    assert "does not answer" in said("host=/nowhere user=catalyst_risk password=hidden")
    assert "not a connection string" in said("hidden words")
    assert "catalyst_risk" in said(ledger.url("catalyst_app"))
    assert "dev-init" in said(ledger.url(database="postgres"))
    ledger.owner("ALTER TABLE lab.schema_migrations DISABLE TRIGGER ALL")
    ledger.owner("INSERT INTO lab.schema_migrations(version) VALUES (99)")
    assert "newer than this program" in said(ledger.url())
    ledger.owner("DELETE FROM lab.schema_migrations WHERE version>=31")
    assert "ledger-migrate" in said(ledger.url())


def test_a_clock_that_is_wrong_stops_it(monkeypatch, ledger):
    monkeypatch.setattr(cli, "_now", lambda: datetime.now(UTC) + timedelta(minutes=3))
    assert "3 minutes apart" in refusal(monkeypatch, ledger.env, "tick")
    assert records(ledger).get("loop:start") is None
    monkeypatch.setattr(cli, "_now", lambda: datetime.now(UTC) - timedelta(minutes=1))
    cli._check_clock(RiskRepository(ledger.url()))


# --- Seats ----------------------------------------------------------------------------------------


def test_the_client_never_repeats_a_call_by_itself(monkeypatch):
    env = {"LOOP_DATABASE_URL": "x", "ANTHROPIC_API_KEY": KEY, "LOOP_SEATS_JSON": seats()}
    filled, versions = cli._seats(cli._settings(env), env)
    client = filled["scanner"]._client
    assert client.max_retries == 0 and client.api_key == KEY
    assert (client.timeout.connect, client.timeout.read) == (5, 5 * 60)
    assert list(versions) == ["scanner"] and "test-model" not in versions["scanner"]


@contextlib.contextmanager
def silent_provider(sends):
    """A provider behind a socket file: it takes a request, sends these bytes and then says nothing
    more, with the line still open. Gives the way to it and the lines so far."""
    lines = []

    def serve(door):
        with contextlib.suppress(OSError):  # The door is closed at the end.
            while True:
                line, _ = door.accept()
                lines.append(line)
                line.recv(100_000)
                line.sendall(sends)

    with tempfile.TemporaryDirectory(prefix="silent-") as directory, \
            socket.socket(socket.AF_UNIX) as door:
        door.bind(f"{directory}/door")
        door.listen()
        worker = threading.Thread(target=serve, args=(door,))
        worker.start()
        try:
            yield httpx2.HTTPTransport(uds=f"{directory}/door"), lines
        finally:
            door.shutdown(socket.SHUT_RDWR)
            worker.join(10)
            for line in lines:
                line.close()
    assert not worker.is_alive()


BEGUN = (b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n"
         b'event: ping\ndata: {"type": "ping"}\n\n')


@pytest.mark.parametrize("sends", [b"", BEGUN], ids=["before an answer", "in the middle of one"])
def test_a_provider_that_falls_silent_is_given_up_and_may_be_tried_again(monkeypatch, sends):
    """A thousandth of the real time. What the call cost is not known, so all that was set aside
    for it counts."""
    monkeypatch.setattr(cli, "AI_TIMEOUT", Timeout(cli.AI_TIMEOUT.read / 1000, connect=5))
    env = {"LOOP_DATABASE_URL": "x", "ANTHROPIC_API_KEY": KEY, "LOOP_SEATS_JSON": seats()}
    day, store, clock = date(2026, 12, 28), MemoryStore(), Clock()
    request = SeatRequest(
        call=f"{day}:news", seat="scanner", system="-", prompt="-", web=False, max_tokens=1000,
        schema={"type": "object", "properties": {}, "required": [],
                "additionalProperties": False}, other_model_ok=False, prompt_version="V1")
    with silent_provider(sends) as (way, lines):
        monkeypatch.setattr(cli, "Anthropic", partial(
            Anthropic, base_url="http://provider.test", http_client=httpx2.Client(transport=way)))
        filled, _ = cli._seats(cli._settings(env), env)
        desk = Desk(store, filled, clock.now, every_version)
        began = time.monotonic()
        with pytest.raises(SeatError) as given_up:
            desk.ask(day, request, "forecast")
        assert 0.25 < time.monotonic() - began < 5 and len(lines) == 1
        clock.move(minutes=5)
        with pytest.raises(SeatError):  # The second try goes out.
            desk.ask(day, request, "forecast")
        assert len(lines) == 2
    reserved = reserved_cost(request, filled["scanner"].config.prices)
    error = given_up.value
    assert (error.code, error.again, error.cost_usd) == ("TIMED_OUT", True, reserved)
    assert reserved > 0 and desk.spent(day) == 2 * reserved


def test_without_a_key_a_seat_is_not_set_up():
    env = {"LOOP_DATABASE_URL": "x", "LOOP_SEATS_JSON": seats()}
    assert cli._seats(cli._settings(env), env) == ({}, {})


# --- One pass by hand, and the commands that only read --------------------------------------------


def test_without_a_key_the_steady_part_still_runs(monkeypatch, ledger, world, capsys):
    env = {**ledger.env, "LOOP_SEATS_JSON": seats()}
    run(monkeypatch, env, "tick")
    assert capsys.readouterr().out.splitlines() == [
        "The hourly check ran.", "Done now: Morning facts, Account value and Steady part."]
    store = records(ledger)
    assert {fill.coin for fill in map(from_record, store.all("LOOP_FILL"))} == {"BTC", "ETH"}
    assert store.get("loop:2026-12-28:touched")["by"] == "person"
    assert store.get("loop:2026-12-28:missed:news")["reason"] == "The scanner is not set up."

    run(monkeypatch, env, "tick")
    assert capsys.readouterr().out.splitlines() == [
        "No step was finished. The command status tells what is open, and why."]


def test_a_step_that_goes_wrong_is_named_without_its_words(monkeypatch, ledger, world, capsys):
    def broken(*_):
        raise ValueError(SECRET)

    monkeypatch.setattr(engine, "build_facts", broken)
    said = refusal(monkeypatch, ledger.env, "tick")
    assert said == "Something went wrong: Morning facts (ValueError)."
    assert "hidden" not in capsys.readouterr().out


def test_reading_commands_write_nothing(monkeypatch, ledger, world, capsys):
    for command in ("status", "acceptance", "recheck"):
        run(monkeypatch, ledger.env, command)
        assert "not started" in capsys.readouterr().out
    assert records(ledger).get("loop:start") is None

    run(monkeypatch, ledger.env, "tick")
    capsys.readouterr()

    def count():
        return ledger.owner("SELECT count(*) FROM lab.managed_events").fetchone()

    before = count()
    run(monkeypatch, ledger.env, "status")
    said = capsys.readouterr().out
    assert said.startswith("Steps of Monday, 28 December 2026. It is 08:05 in New York.\n")
    assert "done         Steady part\n" in said
    assert "missed       News. The scanner is not set up.\n" in said
    assert "later        08:00 prices. It starts at 09:05.\n" in said
    with monkeypatch.context() as early:
        early.setattr(cli, "steps", lambda *_: [])
        run(early, ledger.env, "status")
    assert "It begins at 07:00." in capsys.readouterr().out
    run(monkeypatch, ledger.env, "acceptance")
    said = capsys.readouterr().out
    assert said.count("Too early to say.") >= 1 and "untouched" not in said
    run(monkeypatch, ledger.env, "recheck")
    assert "agrees" in capsys.readouterr().out
    assert count() == before


def test_no_command_can_answer_a_request(monkeypatch, ledger, world, capsys):
    with pytest.raises(SystemExit):
        run(monkeypatch, {}, "--help")
    said = capsys.readouterr().out
    assert "{serve,tick,status,acceptance,recheck,rehearse}" in said
    for module in (cli, rehearsal):
        tree = ast.parse(Path(module.__file__).read_text())
        named = {getattr(node, field, None) for node in ast.walk(tree)
                 for field in ("id", "attr", "name", "value")}
        assert not {"record_answer", "LOOP_ANSWER"} & {name for name in named
                                                       if isinstance(name, str)}


def test_the_project_command_knows_the_loop(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["catalyst-lab", "loop", "--help"])
    with pytest.raises(SystemExit) as ended:
        main_cli.main()
    assert ended.value.code == 0 and "rehearse" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["catalyst-lab", "--help"])
    with pytest.raises(SystemExit):
        main_cli.main()
    assert "loop" in capsys.readouterr().out


# --- The timer ------------------------------------------------------------------------------------


def until(true, seconds=5):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "It took too long"
        time.sleep(0.005)


@pytest.fixture
def timer():
    timer = cli.Timer(lambda: ny("2026-12-28", "07:12"), every=0.01)
    yield timer
    timer.stop(5)


@pytest.mark.parametrize("error, where", [
    (psycopg.OperationalError(SECRET), ""),
    (MorningFailed({"facts": ValueError(SECRET), "2026-12-27:done": KeyError(SECRET)}, []),
     " (Morning facts and Closing the day)")])
def test_a_crash_in_the_morning_thread_does_not_stop_the_hours(timer, caplog, error, where):
    hours, errors = [], [error]

    def morning():
        if errors:
            raise errors[0]
        return ["news"]

    with caplog.at_level(logging.INFO):
        timer.start(lambda: hours.append(1), morning)
        until(lambda: len(hours) > 5 and timer.status()["problems"])
    assert timer.status() == {"alive": True, "problems": [
        f"The morning run ran into a problem at 07:12 New York time{where}. It is tried again "
        "every minute."]}
    assert type(error).__name__ in caplog.text or "facts: ValueError" in caplog.text
    assert "hidden" not in caplog.text

    errors.clear()
    until(lambda: timer.status() == {"alive": True, "problems": []})


def test_a_thread_that_does_not_move_is_not_alive(timer, monkeypatch):
    """Only the clock tells. A pass of the morning can take hours, as long as each AI call in it
    begins and ends."""
    waiting = threading.Event()

    def morning():
        while not waiting.wait(0.01):
            timer.now()  # The clock is read before and after every call.

    timer.start(lambda: None, morning)
    monkeypatch.setitem(cli.PATIENCE, "hours", 0.2)
    monkeypatch.setitem(cli.PATIENCE, "morning", 0.2)
    time.sleep(0.4)
    assert timer.status() == {"alive": True, "problems": []}
    monkeypatch.setattr(timer, "now", lambda: None)
    until(lambda: not timer.status()["alive"])
    assert timer.status()["problems"] == ["The morning run has not moved for 0 minutes."]
    waiting.set()


def test_a_thread_that_has_ended_is_not_alive(timer, monkeypatch):
    monkeypatch.setattr(threading, "excepthook", lambda args: None)

    def gone():
        raise GeneratorExit

    timer.start(gone, lambda: None)
    until(lambda: not timer.status()["alive"])
    assert timer.status()["problems"] == ["The hourly check has ended."]


def test_patience_is_longer_than_the_longest_ai_call():
    assert cli.PATIENCE["morning"] > 40 * 60 and cli.PATIENCE["hours"] >= 15 * 60


@pytest.mark.parametrize("usable", [True, False])
def test_after_a_stop_nothing_new_begins_and_what_was_paid_is_kept(timer, monkeypatch, usable):
    """The answer of a call under way is still recorded. No other call is bought, not even to send
    back an answer that cannot be used."""
    store, clock = MemoryStore(), Clock(ny("2026-12-28", "07:05"))
    timer._now, asked, answered = clock.now, threading.Event(), threading.Event()
    monkeypatch.setattr(engine, "fetch_schedules", lambda client, coins: {"coins": {}})

    def slowly(request):
        asked.set()
        assert answered.wait(5)
        return rehearsal.made_up(request) if usable else {"items": None}

    seat = ScriptedSeat(slowly)
    versions = {"scanner": version_id(seat.config, PROMPTS["scanner"])}
    loop = cli._loop(store, {"scanner": seat}, versions, timer, None, FakeMarket(clock), 1000)
    timer.start(loop.hourly, lambda: loop.morning("timer"))
    assert asked.wait(20)
    assert not timer.stop(0.05)  # The call is still running.
    answered.set()
    assert timer.stop(5)
    assert seat.calls == 1
    assert store.get("loop:ai:2026-12-28:news:1:done")
    assert store.get("loop:2026-12-28:news") is None

    # The next start uses the answer, and does not pay for it again.
    again = cli.Timer(clock.now)
    loop = cli._loop(store, {"scanner": seat}, versions, again, None, FakeMarket(clock), 1000)
    assert ("news" in loop.morning("timer")) is usable
    assert [request.call for request in seat.requests[1:] if ":news" in request.call] == (
        [] if usable else ["2026-12-28:news:again"])


@pytest.fixture
def place(ledger):
    """What ``serve`` holds on the ledger, and a function that cuts its connection."""
    store = records(ledger)

    def cut():
        ledger.owner("""SELECT pg_terminate_backend(pid) FROM pg_locks
            WHERE locktype='advisory' AND database=(SELECT oid FROM pg_database
                                                    WHERE datname=current_database())""")
        until(lambda: _is_free(store))

    with contextlib.suppress(psycopg.Error), contextlib.ExitStack() as held:
        assert held.enter_context(store.alone())
        yield store, cli._Place(store, RiskRepository(ledger.url()), held), cut


def test_the_place_is_taken_again_after_a_lost_connection(place):
    store, place, cut = place
    assert place.keep()
    for _ in range(2):
        cut()
        assert place.keep()
        assert not _is_free(store)
        assert place.keep()


def test_another_loop_in_its_place_is_noticed(place):
    """Two of them would go on side by side for ever, the older one perhaps with old settings."""
    store, place, cut = place
    cut()
    with store.alone() as another:
        assert another
        assert not place.keep()
    assert place.keep()


def test_a_ledger_that_is_away_is_not_another_loop(place, monkeypatch, caplog):
    def away():
        raise psycopg.OperationalError(SECRET)

    _, place, _ = place
    monkeypatch.setattr(place, "_holder", away)
    assert place.keep()
    assert "OperationalError" in caplog.text and "hidden" not in caplog.text


def _is_free(store):
    with store.alone() as alone:
        return alone


def test_the_log_never_holds_the_words_of_an_error(capsys):
    root = logging.getLogger()
    before = root.handlers[:], root.level
    root.handlers.clear()
    try:
        cli._start_log()
        try:
            raise ValueError(SECRET)
        except ValueError:
            logging.getLogger("uvicorn.error").error("Exception in ASGI application\n",
                                                     exc_info=True)
        said = capsys.readouterr().err
    finally:
        root.handlers[:], root.level = before
    assert "Exception in ASGI application: ValueError" in said
    assert "hidden" not in said and "Traceback" not in said


# --- The service as it really runs ----------------------------------------------------------------

SERVICE = """
import os, signal, threading, time
from datetime import UTC, datetime, timedelta
import httpx
from catalyst_lab.loop import cli, engine
from tests.loop_kit import Clock, FakeMarket

ahead = datetime.fromisoformat(os.environ.pop("START")) - datetime.now(UTC)
cli._now = lambda: datetime.now(UTC) + ahead
cli.CLOCKS_APART, cli.STOP_SECONDS = timedelta(days=9999), 2
calling = threading.Event()


class World(FakeMarket):
    def __init__(self):
        super().__init__(Clock(cli._now()))
        self.clock.now = cli._now


class Hangs:
    def __init__(self, **settings):
        pass

    def __getattr__(self, name):
        return self

    def __call__(self, **request):
        calling.set()
        time.sleep(600)


cli._market = lambda env, now: World()
cli.Anthropic = Hangs
engine.fetch_schedules = lambda client, coins: {"coins": {}}


def owner():
    assert calling.wait(40)
    here = "http://127.0.0.1:" + os.environ["PORT"]
    with httpx.Client(base_url=here, trust_env=False, headers={"origin": here}) as web:
        print(web.get("/health").json(), web.get("/").status_code)
        signed_in = web.post("/signin", data={"passphrase": os.environ["LOOP_OWNER_PASSPHRASE"]})
        print(signed_in.status_code, "server" in signed_in.headers)
        page = web.get("/").text
        print("Did it run?" in page, "Rehearsal" in page)
    print("STOPPING", time.time(), flush=True)
    os.kill(os.getpid(), signal.SIGTERM)


threading.Thread(target=owner, daemon=True).start()
cli.main(["serve", "--port", os.environ["PORT"]])
"""


def test_it_stops_in_time_while_an_ai_call_is_running(ledger):
    env = {**ledger.env, "PATH": os.environ["PATH"], "PORT": "18473",
           "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}", "PYTHONDONTWRITEBYTECODE": "1",
           "LOOP_OWNER_PASSPHRASE": PASSPHRASE, "LOOP_SEATS_JSON": seats(),
           "ANTHROPIC_API_KEY": KEY, "START": ny("2026-12-28", "07:05").isoformat()}
    ended = subprocess.run([sys.executable, "-c", SERVICE], env=env, capture_output=True,
                           text=True, timeout=55)
    took, said = time.time(), ended.stdout.splitlines()
    assert ended.returncode == 0, ended.stderr
    assert said[:3] == ["{'ok': True} 303", "303 False", "True False"], ended.stderr
    assert took - float(said[3].split()[1]) < 10
    assert "an AI call was still running" in ended.stderr and "Traceback" not in ended.stderr
    assert PASSPHRASE not in ended.stderr and KEY not in ended.stderr

    store = records(ledger)
    assert store.get("loop:2026-12-28:facts") and store.get("loop:2026-12-28:news") is None
    assert store.get("loop:ai:2026-12-28:news:1:start")["reserved_usd"]
    assert _is_free(store)


# --- A rehearsal ----------------------------------------------------------------------------------

LAST = date(2026, 12, 22)
SHAPES = {"1Hour": HOUR, "1Day": DAY}


class PastReader:
    """Coinbase's candles, as ``CoinbaseCandleReader`` returns them."""

    def __init__(self):
        self.market = FakeMarket(Clock(datetime(2026, 12, 24, 12, tzinfo=UTC)), drift=RISING)
        self.reads = []

    def bars(self, symbol, start, end, timeframe, *, pause):
        self.reads.append((symbol, timeframe))
        coin = symbol.removesuffix("/USD")
        if timeframe == "1Hour":
            return [_row(bar.start, bar, 1) for bar in self.market.hours(coin, start, end)]
        days = (end - start).days
        return [_row(datetime(bar.day.year, bar.day.month, bar.day.day, tzinfo=UTC), bar,
                     bar.volume, bar.close)
                for bar in self.market.daily(coin, (end - DAY).date(), days)]


def _row(at, bar, volume, opened=None):
    return {"t": at.isoformat(), "o": str(opened or bar.open), "h": str(bar.high),
            "l": str(bar.low), "c": str(bar.close), "v": str(volume)}


@cache
def past():
    return PastReader()


@pytest.fixture
def coinbase(monkeypatch):
    monkeypatch.setattr(cli, "_now", lambda: datetime(2026, 12, 24, 6, tzinfo=UTC))
    monkeypatch.setattr(cli, "_reader", lambda env: past())


def test_a_rehearsal_of_three_days_runs_from_start_to_end(monkeypatch, coinbase, capsys):
    # A connection that cannot work shows that no ledger is touched.
    run(monkeypatch, {"LOOP_DATABASE_URL": SECRET}, "rehearse", "--days", "3")
    said = capsys.readouterr().out
    lines = said.splitlines()
    for day in ("Sunday, 20 December 2026", "Monday, 21 December 2026",
                "Tuesday, 22 December 2026"):
        assert day in lines
    assert lines.count("  Missed: nothing.") == 3
    assert "Done: Morning facts, Account value, News, Forecast without lessons, Steady part" in said
    assert "Bitcoin" in said and "in cash" in said
    summary = lines[lines.index("Summary") + 1:]
    assert len(summary) >= 5
    assert all(line.startswith("Rehearsal, made-up answers: ") for line in summary)
    assert summary[0].endswith(
        "Days from 20 December 2026 to 22 December 2026: 3. Complete: 3.")
    assert any("mistake test" in line for line in summary)
    assert any("The separate check agrees" in line for line in summary)


def test_each_coin_is_read_once_and_the_future_stays_hidden():
    reader = PastReader()
    trial = rehearsal.Rehearsal(LAST, LAST, reader)
    candles = trial.market.hours("BTC", trial.now() - DAY, trial.now() + DAY)
    assert candles[-1].start == trial.now() - HOUR and len(candles) == 24
    trial.at += 12 * HOUR
    assert len(trial.market.hours("BTC", trial.now() - DAY, trial.now() + DAY)) == 24
    assert len(trial.market.hours("BTC", trial.now() - 9 * DAY, trial.now())) == 9 * 24
    assert reader.reads == [("BTC/USD", "1Hour")]


def test_ideas_get_paper_money_in_a_rehearsal():
    """Chance decides what the judges say. On this Monday both said fund."""
    monday = date(2026, 11, 30)
    trial = rehearsal.Rehearsal(monday, monday, past())
    trial.run(monday)
    bought, = (fill for fill in trial.store.all("LOOP_FILL") if fill["part"] == "ideas")
    assert bought["side"] == "buy" and not trial.failed
    assert any("Both judges said fund" in line for line in trial.told(monday))
    assert trial.store.get(f"loop:{monday}:done")["complete"]


@pytest.mark.parametrize("words, part", [
    (["--days", "0"], "at least one day"),
    (["--days", "2", "--start", "2026-12-22"], "2026-12-22"),
    (["--days", "2", "--start", "2026-09-30"], "2026-10-01"),
    (["--days", "2", "--page"], "LOOP_OWNER_PASSPHRASE")])
def test_a_rehearsal_refuses_days_it_knows_too_little_about(monkeypatch, coinbase, words, part):
    assert part in refusal(monkeypatch, {}, "rehearse", *words)


def test_a_rehearsal_can_be_looked_at_afterwards(monkeypatch, coinbase, capsys):
    shown = {}

    def show(app, args):
        from fastapi.testclient import TestClient

        web = TestClient(app, base_url="http://localhost", headers={"origin": "http://localhost"})
        assert web.post("/signin", data={"passphrase": PASSPHRASE}).status_code == 200
        shown["page"] = web.get("/").text

    monkeypatch.setattr(cli, "_show", show)
    run(monkeypatch, {"LOOP_OWNER_PASSPHRASE": PASSPHRASE}, "rehearse", "--days", "1", "--page",
        "--port", "0")
    assert "Rehearsal. Made-up AI answers on past prices." in shown["page"]
    assert "Tuesday, 22 December 2026" in shown["page"] or "22 December 2026" in shown["page"]


def test_the_page_of_a_rehearsal_stays_on_its_last_day(monkeypatch, coinbase, capsys):
    """Someone may look at it for hours. The day after it was never played, so it missed nothing."""
    shown = []
    monkeypatch.setattr(cli, "create_loop_app", lambda store, settings, versions, now, status: now)
    monkeypatch.setattr(cli, "_show", lambda now, args: shown.append(now))
    run(monkeypatch, {"LOOP_OWNER_PASSPHRASE": PASSPHRASE}, "rehearse", "--days", "1", "--page",
        "--port", "0")
    began, clock = shown[0](), time.monotonic
    assert ny("2026-12-23", "06:05") <= began < ny("2026-12-23", "06:07")
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock() + 20 * 60)
    assert timedelta(minutes=20) <= shown[0]() - began < timedelta(minutes=22)
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock() + 5 * 60 * 60)
    assert ny("2026-12-23", "06:58") <= shown[0]() < ny("2026-12-23", "07:00")


@pytest.mark.parametrize("command", ["serve", "rehearse"])
def test_a_port_in_use_is_told_before_anything_begins(monkeypatch, ledger, world, coinbase, capsys,
                                                      command):
    env = {**ledger.env, "LOOP_OWNER_PASSPHRASE": PASSPHRASE}
    with socket.create_server(("127.0.0.1", 0)) as other:
        port = str(other.getsockname()[1])
        said = refusal(monkeypatch, env, command, "--port", port, *(
            ["--page"] if command == "rehearse" else []))
    assert port in said and "--port" in said
    assert "A rehearsal:" not in capsys.readouterr().out
    assert records(ledger).get("loop:start") is None


def test_a_rehearsal_tells_what_the_hourly_check_and_the_separate_check_said():
    """Also in the summary, when the last check no longer looks back that far."""
    trial = rehearsal.Rehearsal(LAST, LAST, past())
    hour = {"hour": trial.at.isoformat(), "problems": ["SOL was approved and was not bought."],
            "waiting": {}, "no_price": [], "no_candle": [], "value": "100000",
            "steady_gain": "0", "ideas_gain": "0"}
    trial.store.put("LOOP_HOUR", "loop:hour:2026-12-22T12", hour, trial.at)
    trial.store.put("LOOP_RECHECK", f"loop:{LAST}:recheck",
                    {"differences": ["The grade of SOL is wrong."]}, trial.at)
    said = trial.told(LAST)
    assert "  At 07:00: SOL was approved and was not bought." in said
    assert "  The separate check found: The grade of SOL is wrong." in said
    summary = "\n".join(trial.summary(LAST, LAST))
    assert "The grade of SOL is wrong." in summary and "agrees" not in summary


def test_a_rehearsal_tells_that_a_coin_without_a_price_was_lost():
    """Not that it was sold for nothing at a price of zero."""
    trial = rehearsal.Rehearsal(LAST, LAST, past())
    why = "Coinbase has had no price for SOL for 7 days, so the account counts it as lost."
    fill = {"part": "ideas", "coin": "SOL", "qty": "20", "idea_id": f"{LAST - 9 * DAY}-SOL"}
    for name, side, price, cost, reason in (
            ("LTC", "buy", "90", "11.7", "The judges said yes."), ("SOL", "sell", "0", "0", why)):
        trial.store.put("LOOP_FILL", f"loop:fill:{name}", {
            **fill, "coin": name, "fill_id": name, "side": side, "price": price, "cost": cost,
            "at": trial.at.isoformat(), "reason": reason}, trial.at)
    assert [line for line in trial.told(LAST) if "Trade" in line] == [
        "  Trade at 07:00: bought $1,800 of LTC at $90.00, cost $11.70. The judges said yes.",
        f"  Trade lost at 07:00: SOL. {why}"]


def test_a_step_that_keeps_going_wrong_is_told_once_in_words(monkeypatch):
    def broken(*_):
        raise ValueError(SECRET)

    monkeypatch.setattr(engine, "build_facts", broken)
    trial = rehearsal.Rehearsal(LAST, LAST, past())
    trial.run(LAST)
    said = trial.told(LAST)
    assert [line for line in said if "wrong" in line] == [
        "  Went wrong from 07:05 on: Morning facts (ValueError)."]
    missed = next(line for line in said if "Missed:" in line)
    assert "Morning facts. " in missed and "  " not in missed.strip()


def test_an_idea_that_no_judge_saw_did_not_pass_every_check():
    trial = rehearsal.Rehearsal(LAST, LAST, past())
    trial.store.put("LOOP_DECISION", f"loop:idea:{LAST}-SOL:decision", {
        "idea_id": f"{LAST}-SOL", "coin": "SOL", "kind": "strength", "result": "not_judged",
        "answers": {seat: None for seat in rehearsal.JUDGES}, "gates": [],
        "expected_gain": None, "steady_coin": False}, trial.at)
    told = [line for line in trial.told(LAST) if "Idea, SOL" in line]
    assert told == ["  Idea, SOL: it was incomplete, so it was not judged and does not count."]


def test_ctrl_c_ends_a_command_without_a_page_of_code(monkeypatch, coinbase, capsys):
    def stopped(*_, **__):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "Rehearsal", stopped)
    with pytest.raises(SystemExit) as ended:
        run(monkeypatch, {}, "rehearse")
    assert ended.value.code == 130 and "Stopped." in capsys.readouterr().out


def test_coinbase_being_down_stops_a_rehearsal_at_once(monkeypatch, coinbase):
    def down(*_, **__):
        raise HistoryBarError("COINBASE_HTTP_403")

    monkeypatch.setattr(cli, "_reader", lambda env: SimpleNamespace(bars=down))
    said = refusal(monkeypatch, {}, "rehearse", "--days", "1")
    assert "Coinbase" in said and "COINBASE_HTTP_403" in said
