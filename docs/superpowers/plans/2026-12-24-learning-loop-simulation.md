# Learning Loop, Step 1 (Simulation) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One service that, every day and by itself, scans 33 coins, forecasts, judges ideas, trades a simulated account, grades everything on new days and asks the owner before adding risk or changing a rule.

**Architecture:** A new package, `catalyst_lab.loop`, made of small modules: pure rules (no clock, no network), a few adapters (prices, unlock schedules, AI), and one engine that decides which steps are due and records each step once. Records go into the existing append-only ledger table `lab.managed_events` under `LOOP_*` kinds, so there is no database change and the old engine is not touched. One process serves the owner's page and runs the timer in two threads: an hourly one that never calls an AI, and a morning one that does.

**Tech Stack:** Python ≥3.12, PostgreSQL through the existing `ManagedStore`, FastAPI, httpx, the official `anthropic` SDK (new dependency), pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-23-learning-loop-restart-design.md` (approved 2026-12-24). Read it first. Section numbers below refer to it. If this plan and the spec disagree, the spec wins; say so.

## Global Constraints

- Paper only. No module in `loop/` may import a broker client, hold a broker key or name an order endpoint.
- Do not change the behaviour of any existing module. Allowed edits outside `loop/` are listed in the tasks.
- Code runs the loop. AI answers only when called and cannot start, skip, repeat or edit a step (§16).
- Every step is recorded once, under a fixed key for its day. Running it again finishes what is missing (§16).
- A missing price, schedule or answer gives "unknown". It never counts as a pass and is never filled with a guess.
- Money and prices are `Decimal`. Chances, readings and scores are `float`. Times are timezone-aware UTC.
- Pure modules take `now` as an argument. Only `cli.py` and `page.py` may read the system clock.
- Model names live in private settings and are stored with every answer. No model name in code, tests, docs or commits.
- Nothing typed by an AI, read from a file or read from the web can record an owner's yes (§16).
- All numbers come from `rules.py`. No rule number may be repeated as a literal in another module.
- Text the owner reads is plain English: short sentences, no code names.
- ruff clean (line length 100). Tests never touch the network. Run tests with `./run pytest <path> -q` as a non-root user, because PostgreSQL refuses root.
- Every commit message ends with the two attribution lines in use on this branch.

## Review Focus

The five failures most likely to bite that the spec only implies. Each has a test in the task named.

1. **The process dies after an AI call was paid for but before its step was recorded.** The answer must be reused, not bought again; a call with no recorded end must still count against the spending limits (Task 4).
2. **The clocks change on 14 March 2027.** 07:00 and 08:00 stay New York times, a 7-day outcome still runs 08:00 to 08:00, and no hour runs twice (Tasks 1 and 6).
3. **A coin trades so rarely that an hour has no candle.** No buy that hour, no crash, its grade is "unknown", and the other coins are still graded (Tasks 2, 5 and 6).
4. **The scanner copies web text or a lesson into its memo**, including instructions aimed at the judge. The judge's packet carries only listed fields, as data, and a memo that quotes a lesson is not judged (Task 9).
5. **The owner clicks yes twice, from an old page, or after 14 days.** Exactly one answer counts and an expired request stays a no (Tasks 11 and 13).

## Builder's decisions

The spec leaves these open or silent. They are choices, not tested results.

| Topic | Decision |
|---|---|
| Price at an hour | The open of the Coinbase one-hour candle that starts at that hour. No candle, no price. Only the morning sheet then takes the last trade of the hour before: at 07:05 a coin with few trades often has none since 07:00, and without a price no idea in it could be checked |
| Simulated account | Starts at 100,000 dollars. All sizes are shares of it |
| Spread per side, by 30-day median dollar volume | 100M and up 0.05%, 10M and up 0.10%, 1M and up 0.20%, below or unknown 0.35% |
| Steady part | Trades a coin only when its target and holding differ by at least 0.5% of the account |
| Idea size | The smaller of 2.5% of the account and the size that loses 0.25% at the exit price, costs included |
| Spending order | Practice may use up to 60% of each limit; memos, judges and the weekly review 85%; news and forecasts 100% |
| Tries | At most three per AI call, at least five minutes apart |
| News | Forecasts stop waiting for news at 07:35 |
| Calendar trigger | The memo is written the morning after an inflation release or Federal Reserve decision |
| Missed memo day | The trigger carries over to the next morning only |
| Weekly review | Sunday. Practice pairs: Tuesday, Thursday and Saturday |
| Practice memos | Judged without web access, so the test repeats exactly |
| Late review | A review waits until at least 90% of the mornings it covers are graded |
| Answer served by another model | News, weekly review and practice writing accept it. Forecasts, memos and judges do not, because a new model is a new version |
| Hourly work | Starts five minutes past the hour, so that the hour's candles are published. It still trades at the hour's opening price, which was fixed before the decision could use anything later |
| Unlock files | Each coin is downloaded again when its last readable copy is seven days old, and a failed one the next morning. Insiders listed without dates make a coin "unknown" (Hyperliquid today) |
| Unlock window | Opens at 00:00 UTC, seven days before the unlock's UTC day |
| Price at or below the exit | Never bought: the idea is already proven wrong. One hourly price there, before the idea was bought, ends it, even if the price comes back |
| Buying later in the day | An approval lasts until the next 07:00 run. Every hour, all gates are checked again with that hour's price, and the idea is bought in the first hour in which all of them pass. So a full book, a pause or an hour without a price delays a purchase and does not end it. The approval ends early once the idea's own plan has ended (`follow()` says it was never bought, sold or over) |
| Money and result can differ | The result of an idea is always that of its first plan: the first hour with a price worth paying. The money trade may start later, or close early. Both are shown |
| Release days | An idea written on the day of an inflation release or Federal Reserve decision is not bought after midnight either: it was written before the news |
| Back after an outage | Sales happen at the price at the start of the running hour, like every other trade |
| The loop's first day | The New York date it was started on. Started before 07:00, it waits for 07:00 and nothing counts as missed |
| A difference found by the separate check | Told once, on the day it is found. That day is not complete. It does not spoil the nine days after it |
| Clean days for the experiments | `reviews.first_clean_day`: ten complete days in a row, at least nine untouched. The ten-day test asks for more and can pass later |
| Time for one AI call | News 15 minutes, everything else 30. Then it is given up, counted at what was set aside for it, and may be tried again. A connection that falls fully silent is given up after five minutes of silence |
| A coin Coinbase no longer lists | Has no candles and no price. The other coins go on. While an idea's coin has no price, the account's value is unknown after a day and nothing new is bought. After seven days without a price, while Bitcoin has one, the trade is closed at a price of zero: the account counts it as lost, its place is free, and the page says so. The steady part's coins are never written off |
| A late candle | An hour that had a price when it was checked must get a candle. A result waits for it, at most 24 hours, and only if it could still change the end. An hour without a price is not waited for |
| No candle of a coin is left | An unfinished idea in it becomes `UNKNOWN` with `bought_at` null, a day after its approval ended |
| Missing facts | Only what a gate or a size uses can block: this hour's price, 90-day volatility, 30-day volume, the Bitcoin reading, unlock status and calendar |
| Steady part's 15% | Its fall from its best point, as a share of the account's value at that best point |
| Lessons review | A pass also needs a higher score with lessons than without |
| AI records | Costs in `LOOP_AI`, whole answers and pages apart in `LOOP_AI_TEXT` |
| A broken condition | Shown by one saved source: a news item of that morning, or a place on that morning's sheet |
| A wrong answer about an open idea | After the second try the trade stays open and the 33 forecasts still count |
| Incomplete ideas, and ideas that quote a lesson | Recorded with their problems. Not judged, not followed, not counted |
| Results that count (growing, pausing a type) | Complete ideas only, funded or not. An idea brought back after "wait" is shown apart and never counted |
| A caught practice error | The right kind, in the right field or in the text that shows the same wrong number or date |
| A judge without a usable practice answer | On a changed memo a miss, on a clean one a false alarm. A failed connection is neither: another day tries again |
| The old version after a change | Only the lessons takeover runs the old scanner for 28 days. A replaced AI model is no longer in the settings, so it cannot be called |
| When the scanner fails | The page says that a replacement is needed. The request opens once the settings hold one |
| Growing after a yes | Idea size doubles (5% each, 0.5% at risk). Still three open. The yes belongs to the scanner in charge: a new version, or the scanner with lessons when it takes over, starts at the normal size and needs its own test and its own yes |
| Prices of the AI's cache | Left out of the settings, reading costs a tenth of the input price and writing 1.25 times as much for Claude. For any other company the guess is a high one |
| The two judges' companies | The settings refuse a lead judge from the scanner's company |

**Not in this plan:** the Alpaca paper account (step 2), the second company's AI connection (written when the owner picks one; until then that judge is shown as "not set up" and no idea gets paper money), and writing a new improved scanner version (first possible after day 28).

## File Structure

```
src/catalyst_lab/loop/
  rules.py       every number, the coin list, the names of steps
  model.py       shared data types (below)
  days.py        New York days and hours
  store.py       record-once ledger access, plus an in-memory twin for tests
  settings.py    private settings from the environment
  market.py      Coinbase daily and hourly prices
  unlocks.py     unlock schedules + unlocks_handcheck_v1.json
  facts.py       the frozen morning sheet
  steady.py      the ten yes/no checks and target sizes
  book.py        the simulated account, trading costs
  protect.py     one-day limits, 15% protection, pauses
  gates.py       the money gates and idea size
  follow.py      what happened to an idea, funded or not
  trader.py      hourly work and the steady trade
  seats.py       what an AI seat is; the scripted stand-in
  claude_seat.py the Anthropic connection
  desk.py        paid AI calls: once only, limits, tries
  scan.py        news session and the two forecasts
  memo.py        memo days, the memo, completeness checks
  judging.py     what a judge sees and how answers count
  practice.py    practice memos with planted errors
  grading.py     forecast grades
  skill_test.py  groups, shuffles, simple rules
  lessons.py     weekly review, fixed-form lessons
  reviews.py     experiments, day 28/56/84 reviews, requests to the owner
  engine.py      which steps are due; the morning
  recheck.py     the separate calculation of grades; ten-day acceptance
  page.py, page.html   the owner's page, sign-in, yes/no
  cli.py         serve, tick, status, acceptance, recheck, rehearse
tests/loop_kit.py       fake prices, clock and AI for all loop tests
tests/test_loop_*.py    one file per module or pair of modules
```

### Shared types (`model.py`, created in Task 1; every task uses these)

```python
@dataclass(frozen=True)
class DayBar:            # a finished 00:00-24:00 UTC day
    day: date; high: Decimal; low: Decimal; close: Decimal; volume: Decimal
@dataclass(frozen=True)
class HourBar:
    start: datetime; open: Decimal; high: Decimal; low: Decimal; close: Decimal
@dataclass(frozen=True)
class Idea:
    idea_id: str         # "<memo day>-<coin>"
    day: date; coin: str; kind: str
    entry_max: Decimal; exit_price: Decimal; target: Decimal; hold_days: int
    chance: float        # the scanner's own; never shown to a judge
    draft: dict          # the whole memo entry as stored
@dataclass(frozen=True)
class Fill:
    fill_id: str; part: str          # "steady" or "ideas"
    coin: str; side: str             # "buy" or "sell"
    qty: Decimal; price: Decimal; cost: Decimal   # cost in dollars, fee + spread
    at: datetime; idea_id: str | None; reason: str
@dataclass(frozen=True)
class Verdict:
    seat: str; answer: str           # "fund", "wait" or "reject"
    chance: float; errors: tuple[dict, ...]; missing_evidence: str
    questions: dict[str, bool]       # new_on_coinbase, binance_notice, removal_notice
    reasons: str; wait: dict | None  # {"kind": "at_or_below"|"at_or_above"|"date", "value": str}
@dataclass(frozen=True)
class Gate:
    name: str; ok: bool; reason: str
@dataclass(frozen=True)
class Followed:
    status: str          # NOT_YET, NEVER_BOUGHT, OPEN, EXIT_HIT, TARGET_HIT, TIME_UP, UNKNOWN
    bought_at: datetime | None; bought_price: Decimal | None
    closed_at: datetime | None; closed_price: Decimal | None
    result: float | None # per 1.00 at risk, after costs
@dataclass(frozen=True)
class StepState:
    name: str            # "facts", "forecast:plain-1", ...
    state: str           # "done", "due", "later", "missed", "not set up" or "not needed"
    reason: str          # plain English for the owner, empty when there is nothing to say
```

### Record keys (`D` is the New York date of the 07:00 run)

| Kind | Key |
|---|---|
| `LOOP_START` | `loop:start` |
| `LOOP_FACTS`, `LOOP_NEWS`, `LOOP_VALUE`, `LOOP_PRICES`, `LOOP_STEADY`, `LOOP_MEMO`, `LOOP_DONE` | `loop:D:facts`, `news`, `value`, `prices`, `steady`, `memo`, `done` |
| `LOOP_FORECAST` | `loop:D:forecast:<arm>` |
| `LOOP_MISSED`, `LOOP_TOUCHED` | `loop:D:missed:<step>`, `loop:D:touched` |
| `LOOP_GRADE` | `loop:D:grade:<1 or 7>:<arm>` |
| `LOOP_AI`, `LOOP_AI_TEXT` | `loop:ai:<call>:<try>:start`, `:done`, `:failed`; `:text` |
| `LOOP_FILL` | `loop:fill:<fill_id>` |
| `LOOP_HOUR` | `loop:hour:<UTC hour>` |
| `LOOP_PACKET`, `LOOP_VERDICT`, `LOOP_DECISION`, `LOOP_WAIT_MET`, `LOOP_FOLLOWED` | `loop:idea:<id>:packet`, `judge:<seat>`, `decision`, `wait-met`, `followed` |
| `LOOP_LIMIT` | `loop:D:limit:<2 or 3>` |
| `LOOP_LESSON`, `LOOP_LESSON_END` | `loop:lesson:<id>`, `loop:lesson:<id>:end` |
| `LOOP_PRACTICE`, `LOOP_PRACTICE_ANSWER` | `loop:practice:<n>`, `loop:practice:<n>:<a or b>:<seat>:<version>` |
| `LOOP_SEAT` | `loop:seat:<seat>:<n>` |
| `LOOP_ROUND`, `LOOP_REVIEW` | `loop:round:<experiment>:<arm>:<round>`, `loop:review:<experiment>:<arm>:<round>:<28, 56 or 84>` |
| `LOOP_UNLOCKS`, `LOOP_RECHECK` | `loop:unlocks:D`, `loop:D:recheck` |
| `LOOP_PAUSE`, `LOOP_ASK`, `LOOP_ANSWER` | `loop:pause:<scope>:<n>`, `loop:ask:<ask_id>`, `loop:ask:<ask_id>:answer` |

### What the records hold

Every module that writes or reads a record uses these fields. Prices and dollars are text, so that nothing is rounded.

| Kind | Fields |
|---|---|
| `LOOP_START` | `start_cash`, `rehearsal: bool` |
| `LOOP_FACTS` | the morning sheet (Task 2) |
| `LOOP_NEWS` | `items: [{"what", "coins", "when", "url"}]`, `dropped: int` |
| `LOOP_VALUE` | `value`, `cash`, `steady`, `ideas` (what each part holds, in dollars), `steady_gain`, `ideas_gain`, `prices: {coin: text}`; the account at the morning run |
| `LOOP_PRICES` | `prices: {coin: text or null}` at 08:00 New York, for all 33 coins, read once that hour's candle is finished |
| `LOOP_FORECAST` | `arm`, `version`, `market_view`, `cash_better`, `what_changed`, `forecasts: {coin: {"p7", "p1"}}`, `open_ideas: [{"idea_id", "broken", "condition", "fact", "url"}]`, `lessons_shown: [lesson_id]` |
| `LOOP_GRADE` | `day`, `horizon` (1 or 7), `arm`, and what `grading.grade` returns |
| `LOOP_STEADY` | `readings`, `targets`, `traded: {coin: dollars}`, `skipped: text or null` |
| `LOOP_MEMO` | `arm`, `reasons: [text]`, `view`, `no_trade_reason`, `ideas: [{"idea_id", "draft", "problems": [text], "judged": bool, "back_again": idea_id or null}]` |
| `LOOP_PACKET` | `packet` (Task 9) |
| `LOOP_VERDICT` | `idea_id`, `seat`, `version`, `answer`, `chance`, `errors`, `missing_evidence`, `questions`, `reasons`, `wait` |
| `LOOP_DECISION` | `idea_id`, `coin`, `kind`, `result`: `fund`, `wait`, `reject` or `not_judged`, `answers: {seat: answer or null}`, `gates: [{"name", "ok", "reason"}]`, `expected_gain`, `steady_coin: bool` |
| `LOOP_WAIT_MET` | `idea_id`, `day` (the loop day it was met in), `waits: [{"kind", "value"}]` |
| `LOOP_FOLLOWED` | `idea_id`, `coin`, `kind`, `status`, `bought_at`, `bought_price`, `closed_at`, `closed_price`, `result` (null when it does not count) |
| `LOOP_FILL` | the fields of `Fill`; `part` is `steady` or `ideas`; `reason` is plain English |
| `LOOP_HOUR` | `hour`, `problems: [text]`, `waiting: {idea id: text}`, `no_price: [coin]`, `no_candle: [coin]`, and after that hour's trades: `value`, `steady_gain`, `ideas_gain` (each `Book.gain` since the very start; text, or null when a price is missing) |
| `LOOP_LIMIT` | `level` (2 or 3), `loss`, `at` |
| `LOOP_LESSON` | the fields of `Lesson`, `renews: lesson_id or null` |
| `LOOP_LESSON_END` | `lesson_id`, `day`, `result`: `renew` or `drop`, `right`, `graded` |
| `LOOP_PRACTICE` | `n`, `a` and `b`: each `{"day", "packet", "planted": {"field", "kind", "also": [field]} or null}` |
| `LOOP_PRACTICE_ANSWER` | `n`, `memo`: `a` or `b`, `seat`, `version`, `answer`, `errors`, `caught: bool or null`, `false_alarm: bool or null` |
| `LOOP_SEAT` | `seat`, `version`, `n`, `how`: `first` or `yes`, `day` |
| `LOOP_ROUND` | `experiment`: `scanner` or `lessons`, `arm`, `against: arm or null`, `round` (1 or 2), `first_day`, `groups` |
| `LOOP_REVIEW` | `experiment`, `arm`, `round`, `review_day`, `day`, and what `judge_scanner` or `judge_lessons` returns; `result` is final here (`PASS`, `FAIL`, `NOT_YET`) |
| `LOOP_PAUSE` | `scope`: `steady`, `ideas` or `type:<kind>`, `reason`, `n` |
| `LOOP_ASK` | `ask_id`, `what`, `detail: dict`, `question` (plain English), `expires` |
| `LOOP_ANSWER` | `ask_id`, `yes: bool` |
| `LOOP_MISSED` | `step`, `reason` |
| `LOOP_TOUCHED` | `by` |
| `LOOP_RECHECK` | `differences: [text]`, without those that a `LOOP_RECHECK` of the ten days before already holds |
| `LOOP_DONE` | `day`, `started_by`: `timer` or `person`, `missed: [step]`, `complete: bool` |

A **version** is `version_id(seat settings, PROMPTS[seat])`: one per seat, for everything that seat is told. A new model, effort or instruction makes a new one.

An **arm** is one of the scanners that forecast every morning: `plain-<n>` or `lessons-<n>`, where `n` counts the scanner's approved versions. The plain one is official until the owner says yes to the one with lessons.

---

## Task 1: Ground: rules, days, records, settings

**Files:**
- Create: `src/catalyst_lab/loop/{__init__,rules,model,days,store,settings}.py`, `tests/loop_kit.py`
- Test: `tests/test_loop_ground.py`

**Interfaces:**
- Produces, `rules.py`: `VERSION = "LEARNING_LOOP_V1"`, `COINS` (AAVE ADA ARB AVAX BAT BCH BONK BTC CRV DOGE DOT ETH FIL GRT HYPE LDO LINK LTC ONDO PAXG PEPE POL RENDER SHIB SKY SOL SUSHI TRUMP UNI WIF XRP XTZ YFI), `STEADY_COINS`, and the constants `STEADY_FULL 0.10`, `AVERAGES (20, 50, 100, 150, 200)`, `LOOKBACKS (28, 56, 90, 180, 365)`, `STEADY_MIN_TRADE 0.005`, `STEADY_STOP 0.15`, `IDEA_SIZE 0.025`, `IDEA_RISK 0.0025`, `MAX_OPEN 3`, `MAX_HOLD_DAYS 28`, `BTC_GATE 0.5`, `WORTH_MULTIPLE 2`, `IDEA_TYPES ("strength", "event", "pressure", "mispriced")`, `FEE 0.0025`, `SPREADS`, `DAY_STOP_BUYING 0.02`, `DAY_CLOSE_IDEAS 0.03`, `LEARNING_STOP 0.02`, `TYPE_MIN_IDEAS 20`, `AI_DAY_USD 15`, `AI_MONTH_USD 250`, `AI_SHARES {"practice": 0.60, "memo": 0.85, "forecast": 1.0}`, `REVIEW_DAYS (28, 56, 84)`, `REVIEW_LIMITS (2.96, 2.10, 1.71)`, `SHUFFLES 5000`, `GRADED_SHARE 0.9`, `ROUND_DAYS 84`, `MAX_ROUNDS 2`, `LESSON_DAYS 28`, `MAX_LESSONS 5`, `PRACTICE_PAIRS 24`, `PRACTICE_CATCHES 17`, `PRACTICE_FALSE_ALARMS 5`, `ASK_DAYS 14`, `WAIT_DAYS 7`, `UNLOCK_SHARE 0.05`, `UNLOCK_MIN_AGE_DAYS 30`, `UNLOCK_WINDOW_DAYS 7`, `UNLOCK_STALE_DAYS 14`, `BIG_MOVE 0.08`, `BACKGROUND_DAYS 28`, `CLEAN_DAYS 10`, `CLEAN_UNTOUCHED 9`.
- Produces, `days.py`: `loop_day(now) -> date` (New York date of the latest 07:00 at or before `now`), `run_time(day) -> datetime`, `reference_time(day) -> datetime` (08:00 New York), `hour_floor(now) -> datetime`, `due_hours(after, now) -> list[datetime]`.
- Produces, `store.py`: `LoopStore(managed_store)` and `MemoryStore()` with the same methods: `get(key) -> dict | None`; `put(kind, key, body, at) -> bool` (False and no change if the key exists; the first write wins); `all(kind) -> list[dict]` in write order; `once(kind, key, make, at) -> tuple[dict, bool]` (`make()` runs outside any transaction and only when the key is missing); `transaction()` yielding an object with `get`, `put` and `all` under one lock; `alone()` (a context manager that yields False if another process holds the loop). Each returned body carries `_key`, `_at` and `_recorded_at`.
- Produces, `settings.py`: `LoopSettings.from_env(env) -> LoopSettings` with `database_url` (`LOOP_DATABASE_URL`), `owner_passphrase` (`LOOP_OWNER_PASSPHRASE`, at least 20 characters, never in `repr`), `start_cash` (`LOOP_START_CASH`, default 100000) and `seats: dict[str, SeatConfig]` from `LOOP_SEATS_JSON`; `SeatConfig(name, provider, model, effort, prices)`. Seat names: `scanner`, `judge_lead`, `judge_second`, `writer` (practice memos). A seat that is absent is "not set up", which is not an error.
- Produces, `tests/loop_kit.py`: `Clock(start)` with `now()`, `move(**timedelta)`; `FakeMarket(seed, start, coins=COINS)` implementing Task 2's `Market` with repeatable prices, plus `drop_hour(coin, at)` and `set_hour(coin, at, open, high, low, close)`; `facts_sheet(day, **changes)` returning a complete valid sheet in Task 2's format.

- [ ] **Step 1: Write the failing tests** in `tests/test_loop_ground.py`

```python
def test_the_day_starts_at_seven_in_new_york_in_winter_and_summer():
    assert loop_day(datetime(2026, 12, 24, 11, 59, tzinfo=UTC)) == date(2026, 12, 23)
    assert loop_day(datetime(2026, 12, 24, 12, 0, tzinfo=UTC)) == date(2026, 12, 24)
    assert loop_day(datetime(2027, 6, 1, 11, 0, tzinfo=UTC)) == date(2027, 6, 1)

def test_eight_oclock_follows_the_clock_change():
    assert reference_time(date(2027, 3, 13)) == datetime(2027, 3, 13, 13, 0, tzinfo=UTC)
    assert reference_time(date(2027, 3, 14)) == datetime(2027, 3, 14, 12, 0, tzinfo=UTC)
    hours = due_hours(datetime(2027, 3, 14, 5, tzinfo=UTC), datetime(2027, 3, 14, 9, 30, tzinfo=UTC))
    assert hours == [datetime(2027, 3, 14, h, tzinfo=UTC) for h in (6, 7, 8, 9)]

def test_a_step_is_recorded_once_and_the_first_write_wins(any_store):   # both stores
    assert any_store.put("LOOP_NEWS", "loop:2026-12-24:news", {"n": 1}, NOW)
    assert not any_store.put("LOOP_NEWS", "loop:2026-12-24:news", {"n": 2}, NOW)
    assert any_store.get("loop:2026-12-24:news")["n"] == 1

def test_make_is_not_called_again_and_a_failed_make_records_nothing(any_store):
    with pytest.raises(RuntimeError):
        any_store.once("LOOP_NEWS", "k", failing, NOW)
    assert any_store.get("k") is None
    body, created = any_store.once("LOOP_NEWS", "k", lambda: {"n": 1}, NOW)
    again, second = any_store.once("LOOP_NEWS", "k", failing, NOW)
    assert (created, second, again["n"]) == (True, False, 1)

def test_a_failed_transaction_leaves_nothing(any_store): ...      # put, raise, get is None
def test_a_second_process_cannot_hold_the_loop(any_store): ...    # nested alone() yields False
def test_the_passphrase_is_never_printed(): assert SECRET not in repr(LoopSettings.from_env(ENV))
def test_a_missing_seat_is_not_an_error(): assert "judge_lead" not in LoopSettings.from_env(ENV).seats
def test_the_list_has_33_coins(): assert len(set(COINS)) == len(COINS) == 33
def test_nothing_in_the_loop_can_reach_a_broker(): ...
    # parse every loop/*.py with ast: no import of alpaca, paper_execution, managed_broker,
    # managed_execution, broker_runtime, execution; no "alpaca.markets" text
```

- [ ] **Step 2: Run them.** `./run pytest tests/test_loop_ground.py -q`. Expected: import errors.
- [ ] **Step 3: Implement** the five modules and the kit to the interfaces above. `LoopStore` uses `ManagedStore.event` inside `ManagedStore.transaction` after its own existence check; `alone()` uses a session-level advisory lock with a number different from 719172026.
- [ ] **Step 4: Run the tests and `./run ruff check src tests`.** Expected: all pass, clean.
- [ ] **Step 5: Commit** "Learning loop: rules, days, records and settings".

## Task 2: Prices, unlocks, calendar and the frozen morning sheet

**Files:**
- Create: `loop/market.py`, `loop/unlocks.py`, `loop/unlocks_handcheck_v1.json`, `loop/facts.py`
- Modify: `src/catalyst_lab/macro_calendar_v1.json` (add dates), `src/catalyst_lab/history_bars.py` (`COINBASE_GRANULARITY` gains `"1Day": 86400`)
- Test: `tests/test_loop_facts.py`; update the pinned dates in `tests/test_regime_gate.py`

**Interfaces:**
- Consumes: Task 1.
- Produces, `market.py`: `Market` protocol: `daily(coin, last_day: date, count: int) -> list[DayBar]` (ascending, finished days only, gaps left out), `hour_open(coin, at) -> Decimal | None`, `hours(coin, start, end) -> list[HourBar]` (finished hours only). `CoinbaseMarket(reader, now: Callable)`. Raises `MarketDown(code)` when Coinbase cannot be read, which is different from "no candle".
- Produces, `unlocks.py`: `parse_schedule(document) -> list[Unlock]`, `Unlock(day, share)`; `UnlockBook.from_records(records, handcheck, now)`, `.status(coin) -> "scheduled" | "none_known" | "unknown" | "stale"`, `.next_large(coin, after: date) -> Unlock | None`; `fetch_schedules(client) -> dict` stored as `LOOP_UNLOCKS` `loop:unlocks:D`; `SLUGS: dict[str, str]`.
- Produces, `facts.py`: `build_facts(day, now, market, unlocks, calendar) -> dict`:

```python
{"day": "2026-12-24", "frozen_at": iso, "missing": [str],
 "coins": {coin: {"price": str|None, "close": str|None, "ret1": float|None, "ret7":…, "ret28":…,
   "ret90":…, "vol90": float|None, "dvol30": float|None, "high20": float|None,
   "reading": float|None, "days_listed": int, "side_cost": float,
   "unlock": {"status": str, "next_large": "YYYY-MM-DD"|None, "share": float|None}}},
 "market": {"btc_reading": float|None, "btc_reading_before": float|None, "eth_reading": float|None,
   "btc_move_1d": float|None},
 "calendar": {"expired": bool, "event_today": bool, "event_yesterday": bool,
   "next_14_days": [{"date": str, "kind": str, "label": str}]}}
```

  `vol90` is the sample standard deviation of daily log returns over 90 days (at least 20), `dvol30` the median of close × volume over 30 days (at least 20), `high20` the close divided by the highest close of the last 20 days. `side_cost` is `FEE` plus the spread tier.

- [ ] **Step 1: Failing tests**

```python
def test_a_large_unlock_counts_insiders_and_private_investors_only():
    # 100 unlocked at start, day 0; day 200: insiders 4 + privateSale 2 + noncirculating 50
    assert parse_schedule(doc)[0] == Unlock(day=DAY_200, share=pytest.approx(0.06))
def test_unlocks_in_the_first_30_days_and_under_5_percent_are_ignored(): ...
def test_a_coin_with_no_schedule_and_no_hand_check_is_unknown(): ...
def test_a_schedule_older_than_14_days_is_stale(): ...
def test_every_one_of_the_33_coins_has_a_slug_or_a_hand_check_entry(): ...
def test_the_calendar_covers_2027():
    calendar = MacroCalendar.load()
    assert calendar.covers_through == date(2027, 12, 31)
    # CPI: 13 Jan, 11 Feb, 10 Mar, 13 Apr, 12 May, 10 Jun, 14 Jul, 11 Aug, 14 Sep, 14 Oct, 10 Nov, 10 Dec
    # Fed: 27 Jan, 17 Mar, 28 Apr, 9 Jun, 28 Jul, 15 Sep, 17 Nov (the 26-27 October meeting announces no decision)
def test_the_sheet_uses_only_finished_days(): ...          # a candle for the running UTC day is not used
def test_a_coin_with_no_candle_this_hour_has_no_price_and_the_rest_do(): ...
def test_btc_reading_before_is_yesterdays(): ...
def test_when_coinbase_is_down_the_sheet_is_not_built():   # MarketDown propagates; nothing guessed
def test_costs_follow_volume():  # 200M 0.0030, 20M 0.0035, 2M 0.0045, 0.5M and None 0.0060
```

- [ ] **Step 2:** Run, expect import errors. **Step 3:** Implement. Calendar sources to cite in the file: the White House "Principal Federal Economic Indicators for 2027" schedule and the Federal Reserve's meeting calendar, both read 2026-12-24; keep the "must be extended" note and the tentative marks.
- [ ] **Step 4: Hand check.** For ADA, BCH, BONK, PAXG, PEPE, RENDER, SHIB, WIF and XRP, find a primary source for whether insiders or private investors have a large unlock ahead. Write `{"coin", "status": "none_known" | "unknown", "reason", "sources": [url], "checked": "2026-12-24"}`. If the evidence is not clear, the status is `unknown`.
- [ ] **Step 5:** Run `tests/test_loop_facts.py tests/test_regime_gate.py tests/test_history_test.py`, ruff, commit "Learning loop: prices, unlocks, calendar and the morning sheet".

## Task 3: The steady part, the simulated account and the protections

**Files:** Create `loop/steady.py`, `loop/book.py`, `loop/protect.py`. Test: `tests/test_loop_money.py`

**Interfaces:**
- Produces, `steady.py`: `reading(closes: list[Decimal]) -> float | None` (needs 366 closes), `targets(readings: dict[str, float | None]) -> dict[str, Decimal | None]`, `trades(targets, held: dict[str, Decimal], value: Decimal) -> dict[str, Decimal]` (signed dollars; nothing for a coin with no reading).
- Produces, `book.py`: `side_cost(dvol30: float | None) -> Decimal`; `Book.from_fills(start_cash, fills)` with `.cash`, `.held(part) -> dict[str, Decimal]` (quantity), `.value(prices) -> Decimal | None`, `.gain(part, prices, since: datetime | None) -> Decimal | None`, `.open_ideas() -> dict[str, Fill]`; `buy(part, coin, dollars, price, cost_rate, at, idea_id, reason) -> Fill`, `sell(part, coin, qty, …) -> Fill`. A buy is priced at `price`, with `cost = dollars × cost_rate` taken from cash. `value` is None if a held coin has no price.
- Produces, `protect.py`: `day_loss(value_at_run, value_now) -> float`; `steady_fall(gains: list[Decimal], account: Decimal) -> float` (the fall of the steady part's running gain from its best point, as a share of the account); `learning_loss(gain, account_at_start) -> float`; `losing_type(results: list[float], seed: str) -> bool` (at least 20 results and the 95th percentile of 5,000 resampled averages below zero).

- [ ] **Step 1: Failing tests**

```python
def test_reading_counts_the_ten_checks():
    assert reading(rising(366)) == 1.0 and reading(falling(366)) == 0.0
    assert reading(rising(365)) is None
def test_reading_matches_a_hand_worked_mixed_case(): ...   # one series, expected value worked in the comment
def test_target_is_ten_percent_at_a_full_reading(): assert targets({"BTC": 0.1, "ETH": 1.0}) == {"BTC": D("0.01"), "ETH": D("0.10")}
def test_a_small_difference_is_left_alone():               # held 9.6%, target 10% -> no trade; 9.5% -> trade
def test_an_unknown_reading_trades_nothing_and_sells_nothing(): ...
def test_cash_and_costs_add_up():                          # buy 10,000 at 0.003, price unchanged: value = 100,000 - 30
def test_the_two_parts_are_counted_apart(): ...
def test_value_is_unknown_when_a_held_coin_has_no_price(): ...
def test_nineteen_bad_results_do_not_pause_a_type_and_twenty_do(): ...
def test_twenty_mixed_results_do_not_pause_a_type(): ...
def test_steady_fall_is_measured_from_its_best_point():    # gains 0, 5000, -10000 on 100,000 -> 0.15
```

- [ ] **Step 2:** Run, expect failure. **Step 3:** Implement. **Step 4:** Run, ruff. **Step 5:** Commit "Learning loop: steady part, simulated account and protections".

## Task 4: AI seats, the Anthropic connection and paid calls

**Files:** Create `loop/seats.py`, `loop/claude_seat.py`, `loop/desk.py`. Modify `pyproject.toml`, `uv.lock`, `deploy/requirements.managed.txt` (regenerate with the `uv export` command in its header). Test: `tests/test_loop_seats.py`, `tests/test_loop_desk.py`

**Interfaces:**
- Produces, `seats.py`: `SeatRequest(call: str, seat: str, system: str, prompt: str, schema: dict, web: bool, max_tokens: int, other_model_ok: bool, prompt_version: str)` (it refuses a schema the provider would refuse); `Page(url, title, text: str | None)`; `SeatReply(data: dict, model: str, served_model: str, pages: tuple[Page, ...], usage: dict, cost_usd: Decimal)`; `SeatError(code: str, again: bool, cost_usd: Decimal = 0)`; `Seat` protocol `ask(request) -> SeatReply`; `ScriptedSeat(answers: Callable[[SeatRequest], dict])`; `version_id(config: SeatConfig, prompt_version: str) -> str`.
- Produces, `claude_seat.py`: `ClaudeSeat(config, client)`.
- Produces, `desk.py`: `Desk(store, seats, now, approved)` where `approved(seat, version_id) -> bool` allows nothing by default and `every_version` is for tests and rehearsals, `.ask(day, request, priority) -> SeatReply` with `priority` one of `practice`, `memo`, `forecast`; `.spent(day) -> Decimal`, `.spent_month(day) -> Decimal`; raises `Blocked(code)` with `SEAT_NOT_SET_UP`, `VERSION_NOT_APPROVED`, `DAY_LIMIT`, `MONTH_LIMIT`, `NO_TRIES_LEFT`, `TRY_LATER`.
- Rules for `ClaudeSeat`: re-read the `claude-api` skill before writing it. Official SDK, streamed, final message collected; `output_config` with `format` (JSON schema) and an explicit `effort`; no forced tool choice; no sampling settings; web access through the server-side search and fetch tools, continuing on `pause_turn` with every earlier paused reply kept; the JSON is read from the last text block; `refusal`, `max_tokens` and `schema_enforcement_failed` become a `SeatError`; server-side fallbacks only when `other_model_ok`; if the served model differs and that flag is off, the answer is a `SeatError`; cost from the usage numbers and the prices in settings, doubled when another model served it.
- Rules for `Desk`: write `:start` with the reserved cost before the call; reserved cost = the request's `max_tokens` at the output price plus a fixed allowance for input and searches per request kind; a start with no end counts at its reserved cost; a recorded `:done` is returned without a new call.

- [ ] **Step 1: Failing tests** (the SDK is tested through a fake client object; no network)

```python
def test_a_paid_answer_is_reused_after_a_crash():        # Review Focus 1
    desk.ask(DAY, request, "memo"); Desk(store, seats, now).ask(DAY, request, "memo")
    assert seat.calls == 1
def test_a_call_that_never_ended_still_counts():         # seat raises KeyboardInterrupt
    assert Desk(store, seats, now).spent(DAY) == reserved
def test_practice_stops_first_then_memos_then_forecasts():
    # spent 9.01 of 15: practice blocked, memo allowed; 12.76: memo blocked, forecast allowed; 15: all blocked
def test_the_month_limit_blocks_forecasts_too(): ...
def test_three_tries_five_minutes_apart(): ...           # TRY_LATER, then NO_TRIES_LEFT
def test_a_model_that_was_not_approved_is_not_called(): ...  # LOOP_START pins version ids; Task 11 adds approved ones
def test_an_answer_from_another_model_is_refused_for_forecasts(): ...
def test_paused_turns_are_continued_with_every_earlier_reply(): ...
def test_refusal_cut_short_and_wrong_format_become_errors(): ...
def test_opened_pages_are_kept_with_their_addresses(): ...
def test_the_key_never_appears_in_an_error_or_a_record(): ...
```

- [ ] **Step 2:** Run, expect failure. **Step 3:** Add the dependency, regenerate the pinned list, implement. **Step 4:** Run these plus `tests/test_local_stack.py tests/test_build_release.py`, ruff. **Step 5:** Commit "Learning loop: AI seats and spending limits".

## Task 5: Gates, idea size and following an idea

**Files:** Create `loop/gates.py`, `loop/follow.py`. Test: `tests/test_loop_ideas.py`

**Interfaces:**
- Consumes: Tasks 1 and 2 (`Market`, facts sheet), `book.side_cost`.
- Produces, `gates.py`: `expected_gain(chance, price, target, exit_price) -> float`; `idea_dollars(value, price, exit_price, cost_rate, grown: bool) -> Decimal`; `GateInputs(now, price, facts, verdicts: dict[str, Verdict], judges_passed: bool, open_coins: frozenset[str], paused: str | None, day_limit: bool)`; `check_gates(idea, inputs) -> list[Gate]`, always the same names in the same order: `both_judges`, `judges_tested`, `followed_only` (BTC and ETH), `price`, `worth_it`, `market`, `unlock`, `calendar`, `room`, `not_paused`, `day_limit`, `facts_complete`.
- Produces, `follow.py`: `follow(idea, decided_at, hours: list[HourBar], cost_rate, now) -> Followed`. It buys at the first hour after `decided_at` whose open is at or below `entry_max` and above the exit price, up to but not including the next morning's 07:00 run. An open at or below the exit price before that is `NEVER_BOUGHT` at once. From the hour it bought: if a candle's low reaches the exit, it sells at the lower of that candle's open and the exit price; else if the high reaches the target, at the target; the exit is checked first. At `hold_days` it sells at the first open at or after that time, or is `UNKNOWN` if there is none within 24 hours. `result = (sold × (1 − cost) − bought × (1 + cost)) / (bought − exit_price)`.

- [ ] **Step 1: Failing tests**

```python
def test_worth_it_uses_the_lower_judge_and_twice_the_cost():
    # price 100, target 120, exit 92, side cost 0.004 -> round trip 0.008, needed 0.016
    # chances 0.60 and 0.35: 0.35*0.20 - 0.65*0.08 = 0.018 -> pass; 0.34: 0.0152 -> fail
def test_size_loses_a_quarter_percent_at_most():
    # exit 4% away, side cost 0.003, account 100,000 -> 2,500; exit 20% away -> loss at exit is 250 or less
def test_every_missing_fact_blocks():                     # parametrised: reading, unlock unknown, stale, calendar expired, price None
def test_the_trade_must_end_before_the_unlock_week():     # unlock in 20 days: hold 12 passes, 13 fails
def test_no_buying_on_release_days(): ...
def test_bitcoin_and_ether_are_followed_only(): ...
def test_one_judge_is_not_enough(): ...                   # missing, wait, reject, or a "yes" to a fixed question
def test_the_exit_comes_first_in_the_same_hour(): ...
def test_a_gap_fills_at_the_worse_price(): ...
def test_never_cheap_enough_is_never_bought(): ...        # and result is None
def test_hours_without_a_candle_are_skipped(): ...        # Review Focus 3
def test_the_result_after_costs_matches_a_hand_worked_case(): ...
```

- [ ] **Step 2:** Run, expect failure. **Step 3:** Implement. **Step 4:** Run, ruff. **Step 5:** Commit "Learning loop: money gates and following every idea".

## Task 6: Grades and the skill test

**Files:** Create `loop/grading.py`, `loop/skill_test.py`. Test: `tests/test_loop_grading.py`

**Interfaces:**
- Produces, `grading.py`: `grade(forecast: dict[str, float], start: dict[str, str | None], end: dict[str, str | None]) -> dict` with `median` (of the coins that have both prices), `coins: {coin: {"move": float | None, "right": 1.0 | 0.5 | 0.0 | None}}`, `score: float | None`, `graded: int`. A forecast's side is its sign against the scanner's own middle chance that day; being exactly at a middle counts half.
- Produces, `skill_test.py`: `side(values: dict[str, float]) -> dict[str, int]`; `make_groups(vol90, dvol30) -> list[list[str]]` (three by calmness, each split in two by volume; earlier groups take the extra coin; a coin missing either number goes with the highest volatility and smallest volume); `Morning(day, sides: dict[str, int], moved: dict[str, int | None], rivals: dict[str, dict[str, int]])`; `RIVALS = ("calm", "large", "near_high", "last_month_weak")` with `rival_sides(facts) -> dict`; `shuffle_test(mornings, groups, seed, shuffles) -> Shuffled(score, mean, sd, distance)`; `judge_scanner(mornings, groups, review_day, seed) -> dict` with `result` one of `PASS`, `FAIL`, `NOT_YET`; `judge_lessons(...)`, the same test on the difference of the two scanners' sides, without rivals; `lean(mornings) -> dict[str, float]` (share of placements shared with each simple rule).
- One shuffle is one swap of whole forecast histories within each group for the whole round. Build the 33×33 table of average agreement first, then each shuffle is 33 look-ups; plain Python is fast enough and numpy is not a dependency.

- [ ] **Step 1: Failing tests**

```python
def test_a_seven_day_grade_across_the_clock_change(): ...          # Review Focus 2: 8 March to 15 March, 08:00 both ends
def test_a_missing_price_is_unknown_and_the_rest_are_graded():     # Review Focus 3
def test_the_middle_coin_counts_half(): ...
def test_groups_are_6_5_6_5_6_5(): ...
def test_shuffles_match_every_possible_swap_on_a_small_case():     # 2 groups of 3: compare mean and sd with all 36 swaps
def test_a_perfect_scanner_passes_and_a_backwards_one_fails(): ...
def test_beating_the_shuffles_is_not_enough_without_beating_the_simple_rules(): ...
def test_day_28_never_fails_anyone(): ...
def test_the_same_records_give_the_same_answer(): ...              # seed comes from the round's key
def test_two_identical_scanners_are_not_yet(): ...                 # sd is zero: no division, NOT_YET
```

- [ ] **Step 2:** Run, expect failure. **Step 3:** Implement. **Step 4:** Run, ruff; 5,000 shuffles over 77 mornings must take under 5 seconds. **Step 5:** Commit "Learning loop: grades and the skill test".

## Task 7: News and the two forecasts

**Files:** Create `loop/scan.py`. Test: `tests/test_loop_scan.py`

**Interfaces:**
- Consumes: `Desk`, `SeatRequest`, facts sheet, `lessons.shown(...)` text lines (Task 8), open ideas.
- Produces: `ask_news(day, facts, desk, open_ideas=()) -> dict` (the fields of `LOOP_NEWS`; the session looks up whether a condition of an open idea has happened); `ask_forecast(day, arm: str, facts, news: dict | None, lesson_lines: list[str], open_ideas: list[dict], desk) -> dict` (`market_view`, `cash_better`, `what_changed`, `forecasts`, `open_ideas`); `check_forecast(data, open_ideas, facts, news) -> list[str]`; `BadAnswer(problems)`, raised when the second answer is still wrong. `open_ideas` holds `{"idea_id", "coin", "view", "breaks_if": [text], "bought_at", "bought_price", "exit_price", "target", "ends"}`. Calls are named `<day>:news` and `<day>:forecast:<arm>`. Without news the forecast is made from the facts alone, and the prompt says so.
- Both arms send the same text except for the lessons block. No web access for forecasts. A news item whose address was not among the opened or returned pages is dropped and counted. The prompt follows §4: market first, then what changed and who must act, then every coin, then open ideas; it says that 50% is a normal answer.

- [ ] **Step 1: Failing tests**

```python
def test_the_two_scanners_get_the_same_facts_except_the_lessons(): ...   # diff of the two prompts is the lessons block only
def test_a_forecast_needs_all_33_coins_and_real_chances(): ...           # missing, extra, 1.2, NaN -> problems listed
def test_forecasts_never_ask_for_the_web(): assert request.web is False
def test_news_without_a_page_behind_it_is_dropped(): ...
def test_an_idea_can_only_be_called_broken_by_its_own_written_condition_and_a_saved_source(): ...
def test_web_text_is_marked_as_data(): ...    # news appears only inside the JSON data block
```

- [ ] Steps 2 to 5: run and see it fail, implement, run and ruff, commit "Learning loop: news session and two scanners".

## Task 8: Lessons

**Files:** Create `loop/lessons.py`. Test: `tests/test_loop_lessons.py`

**Interfaces:**
- Produces: `FEATURES = ("vol90", "dvol30", "high20", "ret7", "ret28", "ret90", "reading")`; `Lesson(lesson_id, feature, part: "top"|"bottom", says: "beat"|"lag", why, day, ends)`; `to_record(lesson) -> dict`, `from_record(dict) -> Lesson`; `ask_review(day, week: dict, active, desk) -> list[Lesson]` (call `<day>:weekly`; an unusable lesson is left out, never repaired) where `week` holds last week's grades, rejected ideas and their results, and the biggest moves missed; lessons start the day after the review and get the ids `L-<day>-<number>`; `accept(proposed, active) -> list[Lesson]` (free places only, five at most, no repeat of an active feature and part); `lesson_day_right(lesson, facts, grade) -> bool | None` (more than half of that third of the coins were on the predicted side over 7 days); `close(days: list[bool | None]) -> dict` with `result` (`renew` only if right on more than half of its graded days, else `drop`), `right` and `graded`; `renewed(lesson, day) -> Lesson` (a new id and 28 new days); `shown(lessons, days_so_far: dict[str, list[bool | None]]) -> list[str]`, one line per lesson, written by code, starting with its id and ending "Not proven."; `moves(grade: dict) -> dict[str, float | None]` from a `LOOP_GRADE`.

- [ ] **Step 1: Failing tests**

```python
def test_only_fixed_form_lessons_are_accepted(): ...
def test_a_sixth_lesson_waits(): ...
def test_right_half_the_time_is_dropped_and_right_more_often_is_renewed(): ...   # 10 of 20 drop, 11 of 20 renew
def test_a_day_with_no_grade_does_not_count(): ...
def test_every_shown_lesson_says_not_proven(): ...
def test_a_lesson_ends_after_28_days(): ...
```

- [ ] Steps 2 to 5 as above; commit "Learning loop: lessons that can be graded".

## Task 9: The memo and the judges

**Files:** Create `loop/memo.py`, `loop/judging.py`. Test: `tests/test_loop_memo.py`, `tests/test_loop_judging.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 4, 7; lesson lines from Task 8 for the leak check.
- Produces, `memo.py`: `memo_reasons(day, facts, waits_met: list[str], carried: list[str]) -> list[str]`; `ask_memo(day, facts, news, reasons, forecast, back_again: list[dict], lesson_lines: list[str], open_coins: list[str], desk) -> dict` (web allowed, call `<day>:memo`) with `view`, `no_trade_reason` and `ideas` as in `LOOP_MEMO`; `check_draft(draft, facts, pages) -> list[str]`; `render(text, figures) -> str`; `to_idea(day, draft) -> Idea`. The answer goes back once with all its problems (`ask_checked`); an idea that is still incomplete is stored with `judged: false`. `back_again` holds earlier ideas whose judge named a price or date that has now been met: `{"idea_id", "draft", "waits": [{"kind", "value"}]}`. At most one idea per coin in a memo.
- A draft has: `coin`, `kind`, `view`, `why_wrong`, `expected`, `contrary` (`claim`, `url` or `fact`), `breaks_if` (1 to 4 conditions), `entry_max`, `exit_price`, `target`, `hold_days`, `round_trip_cost`, `event_plan` (a plan per outcome, or null), `chance`, and `figures: [{"id", "label", "value", "fact" | "url"}]`. Prose refers to figures as `[[id]]`; `render` fills them in. A figure with a `fact` path must equal the sheet.
- Produces, `judging.py`: `PACKET_FIELDS` (the approved list; no author, `chance`, lessons or past results); `packet(idea, facts) -> dict`; `quotes_a_lesson(packet, lesson_lines) -> bool` (a lesson id or any six words in a row); `ask_judge(seat, day, call, packet, desk, *, web: bool, priority: str) -> Verdict` (calls `<idea_id>:<seat>` and, for practice, see Task 12; a verdict that is still not usable after the second answer raises `BadAnswer` from `scan.py`); `answer(verdict) -> str` (a "yes" to a fixed question turns any answer into `reject`); `ERROR_KINDS = ("wrong_figure", "wrong_date", "missing_cost", "broken_limit", "missing_contrary", "other")` and `ERROR_FIELDS`, the names a judge may report; `result(verdicts: dict[str, Verdict | None]) -> str` (`reject` if any judge rejects, else `wait` if any waits, else `fund` if both fund, else `not_judged`); `wait_met(wait, decided_at, hours, now) -> bool`.

- [ ] **Step 1: Failing tests**

```python
def test_memo_days():  # Monday; reading 0.5 crossed either way; move of 8.1% but not 8.0%; a met wait; the day after a release; none -> []
def test_an_empty_memo_is_normal(): ...
def test_each_missing_part_is_named(): ...               # parametrised over every required field
def test_exit_below_entry_below_target(): ...
def test_a_figure_that_differs_from_the_sheet_is_a_problem(): ...
def test_an_incomplete_idea_goes_back_once_only(): ...
def test_the_judge_sees_only_listed_fields():
    draft["secret_note"] = "PLANTED"; draft["chance"] = 0.71
    text = json.dumps(packet(to_idea(DAY, draft), facts))
    assert "PLANTED" not in text and "0.71" not in text and "lesson" not in text.lower()
def test_a_memo_that_quotes_a_lesson_is_not_judged(): ...          # Review Focus 4
def test_instructions_in_web_text_stay_inside_the_data_block(): ... # Review Focus 4
def test_a_yes_to_any_fixed_question_rejects(): ...
def test_wait_is_met_by_price_or_date_within_seven_days_only(): ...
```

- [ ] Steps 2 to 5 as above; commit "Learning loop: trading memo and judges".

## Task 10: Practice memos

**Files:** Create `loop/practice.py`. Test: `tests/test_loop_practice.py`

**Interfaces:**
- Consumes: `memo.check_draft`, `judging.packet`, `ask_judge`, `Desk`.
- Produces: `PLANTS = ("wrong_figure", "wrong_date", "missing_cost", "broken_limit", "missing_contrary")`; `plant(draft, kind, sheet, seed) -> tuple[dict, dict]` (the changed draft and `{"field", "kind", "also"}`); `write_pair(n, day_a, day_b, sheets: dict[date, dict], today, desk, earlier=()) -> dict` (the fields of `LOOP_PRACTICE`; the `writer` seat writes one memo per day, calls `practice:<n>:<a or b>:write:<today>`; `earlier` holds the `LOOP_PRACTICE` records so far, so that coins vary; code checks every figure; one is planted; order is random from the seed; kinds of error take turns); `next_days(used, saved) -> tuple[date, date] | None`; `next_pair(answers, seat, version, written: int) -> int | None` (the first pair this judge has not finished; a judge that joins late starts at pair 1; None once it has a result); `caught(errors, planted) -> bool`; `false_alarm(errors) -> bool`; `answer_record(n, memo, planted, seat, version, verdict or None) -> dict` (the fields of `LOOP_PRACTICE_ANSWER`); `standing(answers, seat, version) -> dict` with `pairs`, `catches`, `false_alarms`, `result` one of `PASS`, `FAIL`, `GOING`.

- [ ] **Step 1: Failing tests**

```python
def test_each_kind_of_error_changes_only_its_field(): ...      # parametrised over PLANTS; the fact sheet is unchanged
def test_a_pair_uses_two_different_unused_days(): ...
def test_a_catch_needs_the_right_field_and_kind(): ...
def test_any_reported_error_on_a_clean_memo_is_one_false_alarm(): ...
def test_rejecting_a_clean_memo_is_not_a_false_alarm(): ...
def test_24_pairs_with_17_catches_and_5_false_alarms_pass(): ...  # 16/5 and 17/6 fail; 23 pairs is GOING
def test_the_answer_key_never_reaches_the_judge(): ...
```

- [ ] Steps 2 to 5 as above; commit "Learning loop: practice memos for the judges".

## Task 11: Experiments, reviews and requests to the owner

**Files:** Create `loop/reviews.py`. Test: `tests/test_loop_reviews.py`

**Interfaces:**
- Consumes: Tasks 1, 3, 6, 8 and 10 through records in the store. Everything here is worked out from the records each time; nothing is remembered between calls.
- Versions: `note_versions(store, versions: dict[str, str], day, now)` (the first version a seat ever has is recorded as `first`, because setting up a seat is the owner's own act; any other one opens a request, and is recorded as `yes` once that request is approved); `version_approved(store, seat, version) -> bool` (only the seat's latest recorded version; this is what `Desk` gets).
- Arms: `Arm(name, version, lessons: bool, role: "official"|"challenger"|"background")`; `arms(store, day) -> list[Arm]`, official first. The arm with lessons starts on the first morning with an active lesson, and stops when the lessons experiment fails. After a yes to `lessons_take_over` it is official and the plain one is `background` for 28 days. An unapproved scanner version means no arms at all, which the page shows in red. `lessons_on(store) -> bool`: false once the lessons experiment has failed for this scanner version, so no weekly review is bought.
- Rounds and reviews: `first_clean_day(store) -> date | None` (first day of the earliest ten days in a row whose `LOOP_DONE` is `complete`, at least nine of them started by the timer); `start_rounds(store, day, now)`; `due_reviews(store, day) -> list[dict]`; `run_review(store, due, day, now) -> dict`. A round counts from the first clean day for the first scanner version (from the arm's own first morning, if that is later) and from the arm's first morning for later ones. A review on day 28, 56 or 84 uses mornings 1 to 21, 49 or 77. If fewer than 90% of that number are graded it waits, and each day of waiting adds one morning to what it may use. After a pass or a fail there are no more reviews in that experiment. `NOT_YET` on day 84 starts round 2 on the day of that review, with new groups; `NOT_YET` on day 84 of round 2 is a `FAIL`.
- After the arm with lessons takes over, the scanner experiment starts again for it, from that day.
- Requests: `ask(store, what, detail, question, now) -> str` (returns the open one if the same thing is already asked; asks again only when the last one expired, or 28 days after a clear no; ids are `<what>[:<target>]:<n>`); `open_asks(store, now) -> list[dict]`; `record_answer(store, ask_id, yes, now) -> bool`; `approved(store, what, detail) -> bool`; `raise_asks(store, day, now)`, which opens whatever is due. What can be asked: `grow`, `restart_steady`, `restart_ideas`, `restart_type`, `lessons_take_over`, `new_version`. `record_answer` is called only by `page.py`; a test asserts that by scanning imports and calls.
- Pauses: `add_pause(store, scope, reason, now)` (nothing if that scope is already paused); `pauses(store) -> dict[str, str]` (scope to reason, until a yes to its restart; also `scanner` while the official scanner's experiment has failed); `restarted_at(store, scope) -> datetime | None`, from when its count starts again; `money_problem(store, kind) -> str | None`, why an idea of this type gets no money.
- `judges_passed(store, versions) -> bool`: both judges' current versions have a practice result of `PASS`.
- Results follow the table in §7. `grow` is asked only after a `PASS` of the official scanner, with at least 20 counted ideas whose average is above zero, no pause on ideas, and not grown already. `is_grown(store) -> bool`. `not_holding(store, day) -> bool`: over the background days that are graded for both, at least seven, the old scanner's average score is higher.

- [ ] **Step 1: Failing tests**

```python
def test_day_28_uses_the_first_21_mornings(): ...
def test_a_review_waits_for_90_percent_of_its_mornings(): ...
def test_round_two_uses_only_its_own_days_and_new_groups(): ...
def test_a_failed_scanner_stops_money_for_new_ideas_but_not_forecasts(): ...
def test_growing_is_not_asked_without_20_ideas_that_made_money(): ...
def test_a_request_expires_after_14_days_and_stays_a_no(): ...        # Review Focus 5
def test_a_second_answer_changes_nothing(): ...                       # Review Focus 5
def test_a_yes_covers_only_the_named_change(): ...                    # yes to one version does not approve another
def test_a_new_model_in_settings_is_not_used_until_a_yes(): ...       # and starts at day zero after it
def test_restarting_ideas_starts_the_loss_count_again(): ...
def test_after_a_takeover_the_old_scanner_runs_28_more_days(): ...   # and not_holding is reported if it scores higher
def test_a_replacement_starts_with_and_without_lessons_at_day_zero(): ...
```

- [ ] Steps 2 to 5 as above; commit "Learning loop: experiments, reviews and owner requests".

## Task 12: The hourly work and the morning

**Files:** Create `loop/trader.py`, `loop/engine.py`. Test: `tests/test_loop_trader.py`, `tests/test_loop_engine.py`

**Interfaces:**
- Consumes: everything above.
- Produces, `trader.py`: `run_hour(store, market, unlocks: UnlockBook, now) -> dict` (the fields of `LOOP_HOUR`), `trade_steady(store, market, day, now) -> dict` (the fields of `LOOP_STEADY`), `account(store, market, now) -> dict` (the fields of `LOOP_VALUE`), `book(store) -> Book`, `to_record(fill)`, `from_record(record)`, `open_trades(store) -> list[dict]` (what `ask_forecast` needs as `open_ideas`).
- Produces, `engine.py`: `Loop(store, market, desk, versions, unlock_client, calendar, now, start_cash, rehearsal=False)`; `.hourly() -> bool`; `.morning(started_by: "timer" | "person") -> list[str]` (names of steps finished in this pass); `steps(store, day, now, versions) -> list[StepState]`, which reads records only, for the page.
- `Loop` records `LOOP_START` when the ledger has none, and raises `ValueError` when the recorded `rehearsal` differs from its own. The recorded `start_cash` counts, never a later setting.

**The hour** (`.hourly()`, called every minute, does something once per hour)
- It works on the hour `H` that contains `now`, from `HOUR_GRACE_MINUTES` past, if `H` has no `LOOP_HOUR` yet. If Coinbase is down it records nothing and is tried again the next minute.
- All prices are read before the first write. Fills, pauses, limits and the `LOOP_HOUR` record are written in one `store.transaction()`. One lock inside `Loop` keeps the hour and the steady trade from running at the same time; `store.alone()` keeps out a second process.
- Order: (1) exits, targets and holding time of open trades; (2) sales because an unlock window opened; (3) sales because this morning's official forecast named a broken condition; (4) one-day limits; (5) the steady part's 15%; (6) the learning part's 2% and losing types; (7) new buys; (8) waits; (9) results of followed ideas.
- An open trade is checked on the finished candles since the last recorded hour. With no gap (one candle) an exit fills at the exit price, or at the candle's open if lower, and a target at the target; if both were reached the exit counts. After a gap, a trade whose exit or target was reached in between is sold at the price at `H`. A sale because of time, an unlock, a broken condition or a limit happens at the price at `H`, and waits for the next hour if the coin has no candle.
- A holding is valued at the price at `H`; a coin without a candle at its last close in the past 24 hours. That is for valuing only, never for a trade.
- The 2% of the learning part and the 15% of the steady part start at the last `LOOP_HOUR` at or before `restarted_at`, or at the very start: each gain since then is the gain now minus the gain in that record. The best point of the steady part is the highest such gain in any `LOOP_HOUR` since, and the 15% is a share of the account's value in that same record. An hour whose gain is unknown is left out.
- When both judges said "wait", the wait is met once both have come true, each within its own seven days.
- A loss that cannot be worked out (a held coin without any price in 24 hours) means that nothing is bought that hour. It never sells anything by itself.
- The one-day limits compare the account now with the latest `LOOP_VALUE`. A `LOOP_LIMIT` counts until a newer `LOOP_VALUE` exists. At 3% every open idea is sold, never the steady part.
- An idea is bought at the first hour after its `LOOP_DECISION` was written (`fund`), before the next 07:00, when every gate passes with that hour's price, as long as `follow()` says `NOT_YET` or `OPEN`. It is bought once: an idea with any fill is never bought again. Best expected gain first. Its size follows the account's value at `H`; not enough cash means no buy that hour. Its exit and target are the memo's, and its holding time counts from its own purchase.
- `waiting` holds every approved idea that was not bought in this hour and may still be, with the reason in plain words. When an approval ends without a purchase, `problems` says so once, with the last reason.
- `no_price` lists the coins the hour needed that had no candle for `H` yet. `no_candle` lists those whose finished candle of the hour before was not there. The separate check reads these two lists, never the texts.
- Costs come from the coin's 30-day volume on the latest sheet. A followed idea keeps the costs of the sheet of its own day, so that its result never changes.
- Every decided idea is followed with `follow()` from the time of its `LOOP_DECISION`, funded or not, judged or not, Bitcoin and Ether included. The result is recorded once it is final, `NEVER_BOUGHT` one hour later than `follow()` first says it.

**The morning** (`.morning()`, called every minute, does whatever is due and not done)
- `D = loop_day(now)`. Every earlier day since the loop's first day (`days.first_day(started_at)`) without a `LOOP_DONE` is closed first, oldest first: whatever was due and is not done is recorded as `LOOP_MISSED`, then `LOOP_DONE` by the rule below. Nothing of an earlier day is done late, except grades and prices, which come from finished candles.
- Steps in this order. A step that waits for its time or for another try does not hold up later steps, except where it says "needs".

| Step | When | Rule |
|---|---|---|
| `facts` | from 07:05 | Notes the seat versions and lets reviews open requests, downloads the unlock files that are due, builds the sheet. Coinbase down: tried again every minute |
| `value` | needs facts | `account()` at the same hour |
| `news` | needs facts | A failure never stops the forecasts. From 07:35 the forecasts go first and both go without it. News that comes after 08:00 still helps the memo: it then waits for the steady part's turn, and so does the last try after two that failed |
| `forecast:<arm>` | needs facts, before 08:00 | Waits for news until `NEWS_WAIT_MINUTES` past 07:00. The clock is read again just before the write: 08:00 or later means missed, never filled in |
| `steady` | needs facts, from 08:00 | `trade_steady` |
| `memo` | needs facts, from 08:05, after the steady part's turn | Only when `memo_reasons` gives one, or a memo day was missed the day before. If that day has no sheet, only its weekday is known |
| `judges` | needs memo, from 08:05, after the steady part's turn | Packet first, then each judge that is set up. Never one judge's answer in the other's request. Ideas that the day's AI limit leaves without a judge are judged the next morning, once. The step is then done, with a note |
| `decision` | needs judges | One `LOOP_DECISION` per idea. A judge that is missing, not approved or out of tries has no answer, and the idea is `not_judged` |
| `prices` | from 09:05 | The 08:00 prices of `D`, from the finished candle |
| `grades` | needs prices | Every forecast whose period has ended, also of earlier days |
| `lessons` | needs grades | Ends lessons after 28 days, renews or drops them |
| `weekly` | Sunday, needs lessons | Only while `lessons_on` |
| `practice` | Tuesday, Thursday, Saturday, from 08:05, after the steady part, memo, judges and decisions | One pair for each judge that has no result yet. At the day's AI limit it goes on on the next practice day, and the step is done, with a note |
| `reviews` | needs grades | Starts rounds, runs reviews, opens requests |
| `recheck` | needs grades | Task 14's separate calculation over the last days |
| `done` | when nothing is left to do or to try | `complete` is true when no step was missed and the recheck found no difference. A seat that is not set up is not a missed step, except the scanner |

- `Blocked("TRY_LATER")` and a `SeatError` that may pass leave the step due. `NO_TRIES_LEFT`, a limit reached, `BadAnswer` or an error that cannot pass make it missed at once. Only judges and practice are put off instead when the day's limit is what stopped them. The reason names what stopped the last try.
- A practice call is named `practice:<n>:<a or b>:<seat>:<version>:<D>`: a new version never gets an old answer, and a day with a failed connection does not use up the pair. `BadAnswer` is recorded with `answer_record(..., None)`. A `SeatError` or `Blocked` records nothing. `next_days` gets only days before `D`.
- `ask_news` gets `open_trades(store)`. The weekly review is not bought when all five places are taken after today's lessons have ended, or when no forecast has been graded in the past week.
- A wait that was met in loop day `D - 1` is offered to the memo of `D`. If that memo was missed, it is offered once more on `D + 1`, and never after. An idea that was itself brought back is never offered again.
- An idea with `problems` gets a `LOOP_DECISION` of `not_judged` and nothing else: no packet, no judge, no following. `money_problem` and the pause for a type count only ideas whose `back_again` is null.
- The scanner forecasts only while `version_approved(store, "scanner", versions["scanner"])`. Otherwise its steps are missed, with that reason.
- A day counts as touched by a person when any pass on it was started by one (`LOOP_TOUCHED`, `loop:D:touched`).

- [ ] **Step 1: Failing tests** (`MemoryStore`, `FakeMarket`, `ScriptedSeat`, fake clock)

```python
def test_a_full_quiet_day(): ...                 # every step done; one forecast of 33, two once there is a lesson; no fills except steady
def test_stopping_at_every_point_loses_and_repeats_nothing():
    # run one Monday with an idea; then again, raising after the k-th write for every k, restarting each time;
    # the final records equal the uninterrupted run (ignoring times) and the AI was paid the same number of times
def test_a_forecast_finished_at_0801_is_missed_and_never_filled_in(): ...
def test_a_late_start_at_noon_trades_steady_and_marks_forecasts_missed(): ...
def test_no_ai_key_still_runs_steady_exits_and_limits(): ...
def test_an_approved_idea_is_bought_at_the_next_hour_and_expires_at_the_next_morning(): ...
def test_a_rejected_idea_is_followed_to_its_result(): ...
def test_the_best_idea_goes_first_when_places_are_short(): ...
def test_a_2_percent_day_stops_buying_and_3_percent_closes_ideas_but_not_steady(): ...
def test_limits_stay_on_until_a_morning_succeeds(): ...
def test_an_exit_during_a_three_hour_outage_fills_at_the_first_price_after(): ...
def test_a_newly_announced_unlock_sells_when_its_window_opens(): ...
def test_a_broken_condition_with_a_saved_page_closes_the_trade_early(): ...  # the followed result keeps the first plan
def test_a_wait_that_is_met_comes_back_once_through_both_judges(): ...       # a second wait on it does not
def test_a_missed_memo_day_carries_to_the_next_morning_only(): ...
def test_steady_protection_goes_to_cash_and_asks(): ...
def test_twelve_days_including_a_clock_change_grade_themselves(): ...
```

- [ ] Steps 2 to 5 as above, running the ledger-backed store once in `test_a_full_quiet_day`; commit "Learning loop: the hour and the morning".

## Task 13: The owner's page

**Files:** Create `loop/page.py`, `loop/page.html`. Test: `tests/test_loop_page.py`

**Interfaces:**
- Produces: `create_loop_app(store, settings, versions, now, status: Callable[[], dict]) -> FastAPI` with `GET /health` (open; says only whether the timer is alive), `GET /signin`, `POST /signin`, `POST /signout`, `GET /` and `POST /answer`; `page_data(store, now, versions) -> dict`, separate from the HTML so it can be tested.
- Sign-in: the passphrase, compared in constant time; five wrong tries lock sign-in for 15 minutes; a signed, http-only, same-site-strict cookie for 12 hours, marked secure unless the host is local. `POST /answer` needs the cookie and a one-use form token bound to that request id.
- The page shows, in this order (§9): did every step run (missed in red, with the reason); money (value, steady, ideas, cash, and why cash); waiting for your yes or no; today's forecasts beside how past ones did against the simple rules; ideas with both judges' answers and what happened next, including rejected ones; the experiments, days left, versions and rounds tried, any lean; the judges' practice score; trades closed early today and why; lessons, each marked "not proven"; "gain not holding" where it applies; AI cost today and this month. No scripts and no outside resources. All text escaped.

- [ ] **Step 1: Failing tests**

```python
def test_nothing_is_shown_without_signing_in(): ...
def test_wrong_passphrases_lock_the_door(): ...
def test_answering_needs_a_fresh_form(): ...                 # no cookie, no token, reused token, token of another request
def test_an_expired_request_cannot_be_approved(): ...        # Review Focus 5
def test_a_missed_step_is_red_the_same_day(): ...
def test_ai_text_is_escaped(): ...                           # an idea view holding <script> comes out as text
def test_a_rehearsal_is_labelled_on_every_page(): ...
def test_the_page_says_why_the_money_is_in_cash(): ...
```

- [ ] Steps 2 to 5 as above. Then open it in a browser with a rehearsal's records at phone and desktop width and fix what looks wrong. Commit "Learning loop: the owner's page".

## Task 14: The separate calculation and the ten-day test

**Files:** Create `loop/recheck.py`. Test: `tests/test_loop_recheck.py`

**Interfaces:**
- Produces: `recheck(store, market, day) -> list[str]` (differences in plain English, empty when all agree; what was graded or closed in the ten days up to `day`) and `acceptance(store, now) -> dict` with one entry per line of §10 step 1 (`ok`, `text`) and `first_clean_day`.
- `acceptance` also names an idea that was decided on without both judges' answers on record, unless its decision is `not_judged`.
- `recheck` reads only `store.all(kind)` and prices, imports nothing from `grading`, `follow`, `gates`, `skill_test`, `book`, `trader` or `reviews`, and is written from the spec and the record table by someone who has not read them. It recomputes forecast grades, idea results and the account value.
- In a real run `acceptance` also checks that the ledger's own time for each forecast is before 08:00 New York and within 60 seconds of the stored time.

- [ ] **Step 1: Failing tests**

```python
def test_a_correct_run_has_no_differences(): ...             # records from Task 12's twelve-day run
def test_a_changed_grade_is_found(): ...                     # also a changed idea result and a changed fill
def test_ten_days_with_one_touched_pass_and_with_two_fail(): ...
def test_a_planted_lesson_phrase_in_any_packet_fails(): ...
def test_a_forecast_stored_after_eight_fails(): ...
def test_recheck_does_not_borrow_the_code_it_checks(): ...   # ast scan of imports
```

- [ ] Steps 2 to 5 as above; commit "Learning loop: separate check and ten-day test".

## Task 15: Running it

**Files:** Create `loop/cli.py`, `docs/LEARNING-LOOP.md`. Modify `src/catalyst_lab/cli.py` (a `loop` branch like `history-test`), `src/catalyst_lab/cloud_entry.py` (components `loop` and `parked`), `src/catalyst_lab/cloud_runtime.py` and `cloud_config.py` (the ops service while the old engine is parked), `.railway/railway.ts`, `README.md` (a short pointer). Test: `tests/test_loop_cli.py`, plus the existing cloud tests.

**The commands** (`catalyst-lab loop ...`, private settings from the environment)
- `serve`: checks the settings, refuses any broker key or old engine secret by name, checks that the ledger is there and new enough, compares its clock with the ledger's (`SELECT now()`) and stops if they are more than two minutes apart, holds `store.alone()` (a second one stops with a clear message), refuses a ledger that a rehearsal started, then runs the hours thread, the morning thread and the page. Each thread wakes every minute. An error in one is logged by its short name, shown on the page and tried again; it never stops the other one. A stop signal lets a running write finish.
- `tick`: one pass of the hour and the morning, counted as touched by a person. Refused while `serve` runs.
- `status`: today's steps in plain words. `acceptance`: the ten-day test. `recheck`: the separate calculation for the last ten days. These three only read.
- `rehearse --days N [--start YYYY-MM-DD]`: the whole loop in memory, with real past prices, a clock that jumps from one due minute to the next and made-up AI answers. It prints what happened each day and says "rehearsal, made-up answers" on every line of its summary. `--page` serves the page from it afterwards, labelled as a rehearsal. It never touches a ledger. Both judges start as if they had passed the mistake test, so that ideas get paper money and the whole path is used; the summary says so.
- `python -m catalyst_lab.loop.cli serve --host :: --port 8080` works as well: the cloud image starts it that way. `::` listens on IPv4 and IPv6, because the cloud's private network can use either.
- No command can answer a request to the owner.
- The Anthropic client is made here, only when a seat in the settings needs it and `ANTHROPIC_API_KEY` is set: `max_retries=0`, and five minutes of silence end the connection. Without a key the seat is "not set up" and everything else runs.

**Where it runs** (Railway, the project's present host)
- `.railway/railway.ts` gets a service `loop` (one copy, no overlap, `/health`, the `catalyst_risk` connection by reference, `LOOP_OWNER_PASSPHRASE`, `LOOP_SEATS_JSON` and `ANTHROPIC_API_KEY` kept with `preserve()`), and one constant, `OLD_ENGINE_PARKED = true`.
- Leaving a service out of that file deletes it with its secrets and its disk. So a parked `trader` and `jobs` stay in the file and only start `cloud_entry parked`, which says so and ends with 0. No broker or old AI call is made. The public page stays as it is, without a "next run": it gets `EXPERIMENT_ENGINE_PARKED=1`. The service `loop` has a small empty disk, only because the cloud then stops the old copy before it starts the new one; two copies can never hold the ledger.
- `ops` keeps the backups, the audit checkpoints and the disk alarms. While the old engine is parked it asks the loop's `/health` instead of the trader's status (`CLOUD_ENGINE_PARKED=1`), alarms when the loop does not answer, and does not ask for the old nightly scorecard.
- With `OLD_ENGINE_PARKED = false` the file means exactly what it means today, plus the loop. The existing tests run that way.

- [ ] **Step 1: Failing tests**

```python
def test_serve_refuses_to_start_twice(): ...
def test_serve_refuses_any_broker_key_in_its_environment(): ...
def test_a_crash_in_the_morning_thread_does_not_stop_the_hours(): ...
def test_made_up_answers_cannot_enter_a_real_ledger(): ...
def test_no_command_can_answer_a_request(): ...
def test_without_a_key_the_steady_part_still_runs(): ...
def test_a_rehearsal_of_three_days_runs_from_start_to_end(): ...
def test_parking_the_old_engine_keeps_its_secrets_and_disks(): ...
def test_parked_ops_backs_up_and_watches_the_loop(): ...
```

- [ ] **Step 2:** Run, expect failure. **Step 3:** Implement. **Step 4:** Run the whole suite (`./run pytest -q`) and compare with the starting point: 8 failures and 11 errors existed before this work; add none.
- [ ] **Step 5:** Run `./run catalyst-lab loop rehearse --days 12`, then `serve` against a local database without an AI key, sign in, and confirm that the steady part trades and the missed AI steps are red.
- [ ] **Step 6:** Commit "Learning loop: run it", push, update the pull request.

## After the build

1. Whole-branch review by a fresh reviewer against the spec, then fix what it finds.
2. The owner enters the Anthropic key in the secure form and chooses where it runs. One real morning is run and its cost checked against the estimate in §10.
3. The ten-day test (§10 step 1) starts. It cannot be shortened: it needs ten new mornings.
