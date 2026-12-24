# The learning loop

**Simulated money only.** No broker, no order, no real money.

## What it does, in one minute

- Every morning at 07:00 New York time, code saves the prices of 33 coins. An AI scanner reads the
  news and says which coins will do better than the middle one over the next day and week.
- Some mornings the scanner also writes trading ideas. Two AI judges look for reasons to say no.
  An idea gets simulated money only if both say yes and every check in code passes.
- A steady part holds Bitcoin and Ether while their trend is up. It needs no AI.
- Every hour, code looks at the prices, sells what reached its exit or target, and watches the loss
  limits.
- When a period ends, code grades the forecasts and ideas. Lessons and new versions are tested
  against the plain scanner. Whatever does not help is dropped.

Code runs everything. The AI only answers when it is called. The full rules are in the
[design](superpowers/specs/2026-12-23-learning-loop-restart-design.md).

## What it needs

- A PostgreSQL ledger of this project, used through the role `catalyst_risk`.
- A way out to Coinbase's public prices and DefiLlama's public unlock dates. Both are free and need
  no key. If `HTTPS_PROXY` is set, it is used.
- For the AI parts, an Anthropic key. Without it the steady part, the hourly check and the page
  still run, and the AI steps are recorded as missed.

It refuses to start when it finds a broker key or a secret of the old engine in its environment. It
names them and never shows their values.

## Settings

All of them come from the environment. Nothing secret belongs in this repository.

| Setting | Needed | Example |
| --- | --- | --- |
| `LOOP_DATABASE_URL` | yes | `host=/path/to/socket port=55437 dbname=catalyst_lab user=catalyst_risk` |
| `LOOP_OWNER_PASSPHRASE` | to sign in to the page | any words you choose, at least 20 characters |
| `LOOP_START_CASH` | no | `100000`, which is also the default. Only the first start reads it |
| `LOOP_SEATS_JSON` | for the AI parts | see below |
| `ANTHROPIC_API_KEY` | for seats with the provider `claude` | a key from your Anthropic account |

`LOOP_SEATS_JSON` says who does which AI job. The seats are `scanner`, `judge_lead`, `judge_second`
and `writer` (it writes the practice memos that test the judges). A seat you leave out is "not set
up".

```json
{"scanner": {"provider": "claude", "model": "NAME-OF-THE-MODEL", "effort": "high",
             "prices": {"input": "4", "output": "20"}}}
```

`effort` is `low`, `medium`, `high`, `xhigh` or `max`. Prices are dollars per million tokens; take
them from the provider's price list. `cache_read`, `cache_write` and `search` (dollars per web
search) are optional. A new model or effort is a new version, and it waits for your yes on the page.

## Commands

Start each one with `./run catalyst-lab loop`.

| Command | What it does |
| --- | --- |
| `serve` | Runs the loop and its page until you stop it. `--host` and `--port` say where the page is; without them, http://127.0.0.1:8080 |
| `tick` | Does once, by hand, whatever is due now. The day then counts as touched by a person. Not while `serve` runs |
| `status` | Shows how far today's steps have come |
| `acceptance` | Shows the ten-day test: does the loop turn by itself? |
| `recheck` | Calculates the last ten days again in a separate way and names every difference |
| `rehearse` | Plays past days in memory, with real prices and made-up AI answers |

`status`, `acceptance` and `recheck` only read. No command can answer a question that the loop asks
you. Only the page can, after you sign in.

## Run it on your own computer

```
./run catalyst-lab dev-init
export LOOP_DATABASE_URL="host=$HOME/.local/share/catalyst-retest-lab/dev/socket port=55437 dbname=catalyst_lab user=catalyst_risk"
read -rs LOOP_OWNER_PASSPHRASE && export LOOP_OWNER_PASSPHRASE
./run catalyst-lab loop serve
```

The third line waits for you to type the passphrase. Open http://127.0.0.1:8080 and sign in.
Ctrl-C stops it: a write that has begun is finished, nothing new begins, and the program ends
within about 25 seconds. An AI call still running then is lost, but its cost is counted. The next
start goes on from the records. Two loops cannot run on one ledger.

In the cloud, the image starts it with
`python -m catalyst_lab.loop.cli serve --host 0.0.0.0 --port 8080`. The page needs https there.
`/health` answers 200 while both timers run and 503 when one is stuck.

## Rehearse

```
./run catalyst-lab loop rehearse --days 3
./run catalyst-lab loop rehearse --start 2026-11-02 --days 14 --page
```

This needs no ledger and no AI key. It uses real past prices and a clock that jumps, so three days
take less than a minute. Without `--start` it plays the latest days that are over. It prints what
each day brought. `--page` then shows the page, and needs `LOOP_OWNER_PASSPHRASE`.

Chance picks every answer, so the results say nothing about skill. Both judges count as tested, so
that ideas can get simulated money, and the dates of coin unlocks are left out.

## What to look at in the first days

1. **Did it run?** At the top of the page. By about 09:30 every step should be done or not needed.
   A missed step says why.
2. **The hourly check.** The page says when the last one ran. If it says that the timer has
   stopped, start `serve` again.
3. **Questions for you.** Restarts, larger sizes and new versions wait for your yes. Nothing happens
   if you do not answer.
4. **The judges.** They need 24 pairs of practice memos before any idea gets money, so for weeks
   ideas are only followed, without money. That is normal.
5. **The scores.** A few mornings prove nothing. The first test of the scanner is after 28 days.

After ten days, run `acceptance`.

## What it can never do

- Trade real money, or send an order anywhere. There is no broker code in it.
- Raise its own limits or sizes. It can only lower its risk by itself. More needs your yes.
- Let an AI change code, records, limits or results. An answer is only data that code checks.
- Fill in a missed forecast later, or change a record. The ledger only adds.
- Spend more on AI than its limits: $15 a day and $250 a month, by its own count.
