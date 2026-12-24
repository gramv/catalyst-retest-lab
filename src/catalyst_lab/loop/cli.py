"""The commands of the learning loop: ``catalyst-lab loop --help``.

``serve`` runs three things in one process: the hour and the morning, each in a thread of its own,
and the owner's page. No command can answer a request to the owner: only the page can. Whatever
is told or logged about an error here is its short name. Its text could hold a connection string,
a key or an AI's words.
"""

import argparse
import contextlib
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import httpx
import psycopg
import uvicorn
from anthropic import Anthropic, Timeout
from psycopg.conninfo import conninfo_to_dict

from catalyst_lab.authorization import RiskRepository
from catalyst_lab.cloud_config import ALPACA_ENDPOINT_NAMES, JOBS_FORBIDDEN
from catalyst_lab.config import SCHEMA_VERSION
from catalyst_lab.history_bars import CoinbaseCandleReader
from catalyst_lab.loop.days import NEW_YORK, loop_day, run_time
from catalyst_lab.loop.desk import Desk
from catalyst_lab.loop.engine import Loop, MorningFailed, steps
from catalyst_lab.loop.market import CoinbaseMarket, MarketDown
from catalyst_lab.loop.page import create_loop_app, listed
from catalyst_lab.loop.recheck import acceptance, recheck
from catalyst_lab.loop.rehearsal import Rehearsal, failed_words, words
from catalyst_lab.loop.reviews import version_approved
from catalyst_lab.loop.scan import long_date
from catalyst_lab.loop.seats import PROMPTS, make_seats, version_id
from catalyst_lab.loop.settings import LoopSettings
from catalyst_lab.loop.store import ALONE_LOCK, LoopStore
from catalyst_lab.loop.unlocks import schedule_client
from catalyst_lab.managed_ops import wait_for_database
from catalyst_lab.managed_store import ManagedStore
from catalyst_lab.regime_gate import CALENDAR_FILE, MacroCalendar

DAY = timedelta(days=1)
LEDGER_ROLE = "catalyst_risk"
LEDGER_WAIT = 60  # Seconds. In the cloud the database can start after this program.
CLOCKS_APART = timedelta(minutes=2)
EVERY = 60  # Seconds between two passes.
# Seconds without a sign of life after which a thread is stuck. The morning gives one before and
# after every AI call, and one call may honestly take 30 minutes.
PATIENCE = {"hours": 15 * 60, "morning": 45 * 60}
STOP_SECONDS = 20  # The host kills the process 30 seconds after the stop signal.
# Seconds. While the provider works on an answer it sends signs of life, however long that takes. So
# five minutes without a byte mean that the connection is dead, and waiting for the rest of the
# call's time would only use up the morning.
AI_TIMEOUT = Timeout(5 * 60, connect=5)
OLD_NAMES = {"MANAGED_DATABASE_URL", *JOBS_FORBIDDEN, *ALPACA_ENDPOINT_NAMES}
BROKER_PREFIXES = ("APCA_", "ALPACA_")
THREAD_WORDS = {"hours": "The hourly check", "morning": "The morning run"}
PROMISES = {
    "untouched": "At least nine of ten days finish without anyone touching them",
    "nothing_lost": "Stopping it halfway loses nothing and repeats nothing",
    "no_lesson_seen": "No judge ever sees a lesson",
    "forecasts": "Every forecast is stored in time and graded when it ends",
    "same_grades": "A separate calculation gives the same grades"}
log = logging.getLogger(__name__)


class Refused(Exception):
    """A command that cannot do its work. The text tells a person what to do, without a secret."""


class Stopping(BaseException):
    """The process is about to end. No ``except Exception`` may take it for an error."""


def _now() -> datetime:
    return datetime.now(UTC)


# --- What every command needs ---------------------------------------------------------------------


def _settings(env) -> LoopSettings:
    try:
        return LoopSettings.from_env(env)
    except ValueError as error:  # Its words come from settings.py and hold no value.
        raise Refused(f"{error}. See docs/LEARNING-LOOP.md.") from None


def _refuse_old_secrets(env) -> None:
    held = sorted(name for name in env if name in OLD_NAMES or name.startswith(BROKER_PREFIXES))
    if held:
        raise Refused("The learning loop never runs next to a broker key or a secret of the old "
                      f"engine. Remove these from its environment: {', '.join(held)}.")


def _seats(settings, env) -> tuple[dict, dict[str, str]]:
    """The seats that are set up, and their versions. A seat without its key is left out."""
    key, clients = env.get("ANTHROPIC_API_KEY"), {}
    if key and any(config.provider == "claude" for config in settings.seats.values()):
        clients["claude"] = Anthropic(api_key=key, max_retries=0, timeout=AI_TIMEOUT)
    try:
        seats = make_seats(settings, clients)
    except ValueError as error:
        raise Refused(f"LOOP_SEATS_JSON: {error}.") from None
    return seats, {name: version_id(seat.config, PROMPTS[name]) for name, seat in seats.items()}


def _ledger(url) -> tuple[LoopStore, RiskRepository]:
    try:
        conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        raise Refused("LOOP_DATABASE_URL is not a connection string.") from None
    try:
        wait_for_database(url, max_seconds=LEDGER_WAIT)
    except ValueError:
        raise Refused("The ledger does not answer. Check that the database runs, and the address, "
                      "name and password in LOOP_DATABASE_URL.") from None
    repo = RiskRepository(url, reuse_connections=True)
    _check_schema(repo)
    return LoopStore(ManagedStore(repo)), repo


def _check_schema(repo) -> None:
    with repo.connect() as conn:
        role = conn.execute("SELECT current_user AS role").fetchone()["role"]
        if role != LEDGER_ROLE:
            raise Refused(f"LOOP_DATABASE_URL must use the role {LEDGER_ROLE}.")
    try:
        with repo.connect() as conn:
            version = conn.execute(
                "SELECT max(version) AS v FROM lab.schema_migrations").fetchone()["v"]
    except psycopg.errors.UndefinedTable:
        version = None
    if version is None:
        raise Refused("This database holds no ledger yet. Make a local one with: "
                      "./run catalyst-lab dev-init")
    if version < SCHEMA_VERSION:
        raise Refused(f"The ledger is older than this program: version {version}, and it needs "
                      f"{SCHEMA_VERSION}. Back it up, then run: ./run catalyst-lab ledger-migrate")
    if version > SCHEMA_VERSION:
        raise Refused(f"The ledger is newer than this program: version {version}, and the program "
                      f"knows {SCHEMA_VERSION}. Update the program.")


def _check_clock(repo) -> None:
    with repo.connect() as conn:
        apart = abs(_now() - conn.execute("SELECT now() AS at").fetchone()["at"])
    if apart > CLOCKS_APART:
        raise Refused("The clock here and the ledger's clock are "
                      f"{round(apart / timedelta(minutes=1))} minutes apart. Every step depends "
                      "on the time. Set the clock first.")


def _transport(env) -> httpx.HTTPTransport:
    """The price and unlock readers ignore the environment, so a proxy has to be named here."""
    return httpx.HTTPTransport(proxy=env.get("HTTPS_PROXY") or env.get("https_proxy") or None)


def _reader(env) -> CoinbaseCandleReader:
    return CoinbaseCandleReader(transport=_transport(env))


def _market(env, now) -> CoinbaseMarket:
    return CoinbaseMarket(_reader(env), now)


def _loop(store, seats, versions, timer, unlock_client, market, start_cash) -> Loop:
    """After a stop, no step and no AI call begins. The answer of a call under way is still
    recorded, because it is paid."""
    def approved(seat, version):
        timer.now()
        return version_approved(store, seat, version)

    start = store.get("loop:start")
    if start and start["rehearsal"]:
        raise Refused("This ledger was started by a rehearsal. The real loop needs a ledger of "
                      "its own.")
    return Loop(store, market, Desk(store, seats, timer.sign, approved), versions, unlock_client,
                MacroCalendar.load(), timer.now, start_cash)


@contextlib.contextmanager
def _at_work(env, timer):
    """All that ``serve`` and ``tick`` check before they change anything. Gives the settings, the
    versions of the seats, the store, the place on the ledger, and a function that makes the
    loop."""
    settings = _settings(env)
    _refuse_old_secrets(env)
    seats, versions = _seats(settings, env)
    store, repo = _ledger(settings.database_url)
    _check_clock(repo)
    with contextlib.ExitStack() as held:
        if not held.enter_context(store.alone()):
            raise Refused("The learning loop is running already on this ledger. Stop that one "
                          "first.")
        yield settings, versions, store, _Place(store, repo, held), lambda: _loop(
            store, seats, versions, timer, schedule_client(_transport(env)),
            _market(env, timer.now), settings.start_cash)


# --- The timer ------------------------------------------------------------------------------------


class Timer:
    """Calls the hour and the morning once a minute, each in its own thread. An error in one is
    logged by its short name, told on the page and tried again. It never stops the other one."""

    def __init__(self, now: Callable[[], datetime], every: float = EVERY):
        self._now, self._every = now, every
        self._stop, self._threads = threading.Event(), {}
        self._signs, self._problems = {}, {}  # By the name of the thread.

    def sign(self) -> datetime:
        """The time. Asking for it is a sign of life."""
        self._signs[threading.current_thread().name] = time.monotonic()
        return self._now()

    def now(self) -> datetime:
        """The time, for whatever would begin or write something. After a stop nothing does."""
        if self._stop.is_set():
            raise Stopping
        return self.sign()

    def start(self, hours: Callable, morning: Callable) -> None:
        for name, work in (("hours", hours), ("morning", morning)):
            self._signs[name] = time.monotonic()
            self._threads[name] = threading.Thread(
                target=self._run, args=(name, work), name=name, daemon=True)
        for thread in self._threads.values():
            thread.start()

    def stop(self, seconds: float) -> bool:
        """Begin nothing new, and wait for what is running. False if it did not end in time."""
        self._stop.set()
        end = time.monotonic() + seconds
        for thread in self._threads.values():
            thread.join(max(0, end - time.monotonic()))
        return not any(thread.is_alive() for thread in self._threads.values())

    def _run(self, name, work):
        while not self._stop.is_set():
            self._signs[name] = time.monotonic()
            try:
                finished = work()
                self._problems.pop(name, None)
                if isinstance(finished, list) and finished:
                    log.info("Done: %s", _done_words(finished))
            except Stopping:
                return
            except Exception as error:
                where = _went_wrong(error)
                self._problems[name] = (
                    f"{THREAD_WORDS[name]} ran into a problem at "
                    f"{self._now().astimezone(NEW_YORK):%H:%M} New York time"
                    f"{f' ({where})' if where else ''}. It is tried again every minute.")
                log.error("%s: %s", THREAD_WORDS[name], _short_name(error))
            self._stop.wait(self._every - time.time() % self._every)

    def status(self) -> dict:
        """What the page and its health check need to know."""
        alive, problems = True, []
        for name, thread in self._threads.items():
            silent = time.monotonic() - self._signs[name]
            if not thread.is_alive():
                alive = False
                problems.append(f"{THREAD_WORDS[name]} has ended.")
            elif silent > PATIENCE[name]:
                alive = False
                problems.append(f"{THREAD_WORDS[name]} has not moved for {silent // 60:.0f} "
                                "minutes.")
            if name in self._problems:
                problems.append(self._problems[name])
        return {"alive": alive, "problems": problems}


def _done_words(names) -> str:
    return listed(dict.fromkeys(map(words, names)))


def _went_wrong(error) -> str:
    return _done_words(error.errors) if isinstance(error, MorningFailed) else ""


def _short_name(error) -> str:
    return str(error) if isinstance(error, MorningFailed) else type(error).__name__


# --- serve ----------------------------------------------------------------------------------------


def serve(args, env):
    """Run the loop and its page until a stop signal."""
    for each in (signal.SIGTERM, signal.SIGINT):
        signal.signal(each, _end)
    timer = Timer(_now)
    with _at_work(env, timer) as (settings, versions, store, place, make_loop):
        web = uvicorn.Server(_web(None, args))
        socket = _socket(web.config)  # First: a port in use must not begin the ledger.
        loop = make_loop()
        web.config.app = create_loop_app(store, settings, versions, _now, timer.status)
        _start_log()
        # In a thread of its own, so that it leaves the signals alone.
        page = threading.Thread(target=web.run, args=([socket],), name="page", daemon=True)
        code = 0
        try:
            timer.start(loop.hourly, lambda: loop.morning("timer"))
            page.start()
            log.info("The learning loop runs. Its page is at http://%s:%s",
                     *socket.getsockname()[:2])
            _say_what_is_missing(settings, versions)
            while alone := place.keep():
                page.join(EVERY)
                if not page.is_alive():
                    break
            log.error("%s, so everything stops.", "The page ended by itself" if alone else
                      "Another loop has taken the place of this one on the ledger")
            code = 1
        except SystemExit:
            pass
        web.should_exit = True
        if timer.stop(STOP_SECONDS):
            log.info("Stopped.")
        else:
            log.warning("Stopped before everything had ended, most likely because an AI call was "
                        "still running. The next start goes on from the records.")
        page.join(2)
        logging.shutdown()
        os._exit(code)  # An AI call, or a page still being sent, cannot hold up the end.


def _end(*_):
    """The first stop signal ends the wait in ``serve``. Later ones change nothing."""
    for each in (signal.SIGTERM, signal.SIGINT):
        signal.signal(each, signal.SIG_IGN)
    raise SystemExit(0)


def _socket(web: uvicorn.Config):
    try:
        return web.bind_socket()
    except (SystemExit, OverflowError):
        raise Refused(f"The page cannot be at {web.host}, port {web.port}. Choose another place "
                      "with --host or --port.") from None


def _web(app, args) -> uvicorn.Config:
    return uvicorn.Config(app, host=args.host, port=args.port, access_log=False,
                          server_header=False, log_config=None, log_level="warning",
                          proxy_headers=False, timeout_graceful_shutdown=5)


def _say_what_is_missing(settings, versions):
    if not settings.owner_passphrase:
        log.warning("LOOP_OWNER_PASSPHRASE is not set, so nobody can sign in to the page.")
    missing = [name for name in PROMPTS if name not in versions]
    if missing:
        log.warning("These AI seats are not set up: %s. Everything else runs.", ", ".join(missing))


class _Place:
    """The one place for a loop on the ledger. It ends with its connection, so it has to be looked
    after. ``held`` keeps that connection."""

    def __init__(self, store, repo, held):
        self._store, self._repo, self._held = store, repo, held
        self._ours = self._holder()

    def keep(self) -> bool:
        """Take the place again if it was lost. False once another loop is in it."""
        try:
            with contextlib.ExitStack() as again:
                if again.enter_context(self._store.alone()):
                    self._ours = self._holder()
                    self._held.push(again.pop_all())
                    log.warning("The connection that keeps a second loop away was lost. It is "
                                "back.")
            return self._holder() in (self._ours, None)
        except Exception as error:
            log.warning("The ledger did not answer: %s", type(error).__name__)
            return True

    def _holder(self) -> dict | None:
        """The connection that holds the place now."""
        with self._repo.connect() as conn:
            return conn.execute(
                """SELECT pid, backend_start FROM pg_locks JOIN pg_stat_activity USING (pid)
                WHERE locktype='advisory' AND granted AND objid=%s AND pg_locks.database=(
                    SELECT oid FROM pg_database WHERE datname=current_database())""",
                (ALONE_LOCK,)).fetchone()


class _ShortErrors(logging.Filter):
    """Libraries log whole errors. Here only the name of the error is kept."""

    def filter(self, record):
        if record.exc_info:
            record.msg = f"{record.getMessage().strip()}: {record.exc_info[0].__name__}"
            record.args, record.exc_info, record.exc_text = (), None, None
        return True


def _start_log():
    handler = logging.StreamHandler()
    handler.addFilter(_ShortErrors())
    logging.basicConfig(level=logging.WARNING, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    logging.getLogger("psycopg").setLevel(logging.ERROR)  # Its warnings quote errors in full.
    threading.excepthook = lambda ended: log.error(
        "The thread %s ended: %s", ended.thread and ended.thread.name, ended.exc_type.__name__)


# --- The other commands ---------------------------------------------------------------------------


def tick(args, env):
    """One pass of the hour and the morning, by hand."""
    timer = Timer(_now)
    with _at_work(env, timer) as (*_, make_loop):
        loop = make_loop()
        said = ["The hourly check ran."] if loop.hourly() else []
        try:
            finished, failed = loop.morning("person"), None
        except MorningFailed as error:
            finished, failed = error.finished, error
        if finished:
            said.append(f"Done now: {_done_words(finished)}.")
        print("\n".join(said or [
            "No step was finished. The command status tells what is open, and why."]))
        if failed:
            raise Refused(f"Something went wrong: {failed_words(failed)}.")


def _to_read(env):
    settings = _settings(env)
    _, versions = _seats(settings, env)
    store, _ = _ledger(settings.database_url)
    started = store.get("loop:start") is not None
    if not started:
        print("The learning loop has not started yet on this ledger.")
    return store if started else None, versions


def status(args, env):
    """How far today's steps have come."""
    store, versions = _to_read(env)
    if store:
        now = _now()
        day = loop_day(now)
        print(f"Steps of {long_date(day)}. It is {now.astimezone(NEW_YORK):%H:%M} in New York.")
        found = steps(store, day, now, versions)
        if not found:
            print("The first day of the loop has not begun. It begins at 07:00.")
        for step in found:
            print(f"{step.state:<12} {words(step.name)}{step.reason and f'. {step.reason}'}")


def ten_days(args, env):
    """The ten-day test."""
    store, _ = _to_read(env)
    if store:
        found = acceptance(store, _now())
        for name, promise in PROMISES.items():
            verdict = {True: "Yes. ", False: "No. ", None: ""}[found[name]["ok"]]
            print(f"{promise}: {verdict}{found[name]['text']}")
        first = found["first_clean_day"]
        print(f"The first of ten clean days: {long_date(first) if first else 'not found yet'}.")


def check_again(args, env):
    """The separate calculation for the last ten days."""
    store, _ = _to_read(env)
    if store:
        try:
            found = recheck(store, _market(env, _now), loop_day(_now()))
        except MarketDown as error:
            raise Refused(f"Coinbase's prices cannot be read right now ({error.code}).") from None
        print("\n".join(found or ["The separate check agrees with the last ten days."]))


def rehearse(args, env):
    """The whole loop on past days, with real prices and made-up answers."""
    first, last = _days_to_rehearse(args)
    settings = _settings({**env, "LOOP_DATABASE_URL": "none", "LOOP_SEATS_JSON": "{}"})
    if args.page and not settings.owner_passphrase:
        raise Refused("--page needs LOOP_OWNER_PASSPHRASE, with at least 20 characters.")
    if args.page:
        _socket(_web(None, args)).close()  # A port in use is told now, not after the rehearsal.
    trial = Rehearsal(first, last, _reader(env))
    print("A rehearsal: real past prices, made-up AI answers. The first day takes a minute, "
          "because it reads a year of prices.\n", flush=True)
    try:
        for n in range(args.days):
            trial.run(first + n * DAY)
            print("\n".join(trial.told(first + n * DAY)), end="\n\n", flush=True)
        print("\n".join(("Summary", *trial.summary(first, last))), flush=True)
    except MarketDown as error:
        raise Refused(f"Coinbase's past prices cannot be read right now ({error.code}).") from None
    if args.page:
        ended, since = trial.now(), time.monotonic()
        over = run_time(last + DAY) - timedelta(minutes=1)  # The next day was never played.
        _show(create_loop_app(
            trial.store, settings, trial.versions,
            lambda: min(ended + timedelta(seconds=time.monotonic() - since), over),
            lambda: {"alive": True, "problems": []}), args)


def _days_to_rehearse(args) -> tuple[date, date]:
    if args.days < 1:
        raise Refused("A rehearsal needs at least one day.")
    over, known = loop_day(_now()) - DAY, MacroCalendar.load().covers_through - DAY
    begins = max(date.fromisoformat(kind["from"])
                 for kind in json.loads(CALENDAR_FILE.read_text())["coverage"].values())
    first = args.start or over - (args.days - 1) * DAY
    last = first + (args.days - 1) * DAY
    if first < begins or last > known:
        raise Refused("The calendar of releases in the code covers rehearsals from "
                      f"{begins} to {known}. Choose days in between.")
    if last > over:
        raise Refused(f"A rehearsal needs days that are over. The latest is {over}.")
    return first, last


def _show(app, args):
    print(f"\nThe page of this rehearsal: http://{args.host}:{args.port} (stop it with Ctrl-C)",
          flush=True)
    uvicorn.Server(_web(app, args)).run()


# --- The command line -----------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="catalyst-lab loop", description="The learning loop. Simulated money only.")
    commands = parser.add_subparsers(required=True)
    for name, run in (("serve", serve), ("tick", tick), ("status", status),
                      ("acceptance", ten_days), ("recheck", check_again), ("rehearse", rehearse)):
        command = commands.add_parser(name, help=run.__doc__, description=run.__doc__)
        command.set_defaults(run=run)
        if name in ("serve", "rehearse"):
            command.add_argument("--host", default="127.0.0.1", help="where the page listens")
            command.add_argument("--port", type=int, default=8080)
        if name == "rehearse":
            command.add_argument("--days", type=int, default=3)
            command.add_argument("--start", type=date.fromisoformat, metavar="YYYY-MM-DD",
                                 help="the first day; without it, the latest days that are over")
            command.add_argument("--page", action="store_true",
                                 help="show the page of the rehearsal afterwards")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        args.run(args, os.environ)
    except Refused as refused:
        sys.exit(str(refused))
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(130)
    except Exception as error:
        if args.run is rehearse:
            raise  # It holds no secret, and whoever rehearses wants to see where it broke.
        sys.exit(f"It stopped because of an error: {type(error).__name__}.")


if __name__ == "__main__":
    main()
