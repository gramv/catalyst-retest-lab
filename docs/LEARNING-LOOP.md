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
up". Leave out `judge_lead` for now. It has to be the AI of another company than the scanner's, and
this program has no connection to a second company yet. Until it has one, ideas are only followed,
without money.

```json
{"scanner": {"provider": "claude", "model": "NAME-OF-THE-MODEL", "effort": "high",
             "prices": {"input": "4", "output": "20"}}}
```

`effort` is `low`, `medium`, `high`, `xhigh` or `max`. Start with `medium` or `high`: the two
highest cost more and take longer, and their answers can still be cut off in the middle. Prices are
dollars per million tokens; take them from the provider's price list. `cache_read`, `cache_write`
and `search` (dollars per web search) are optional. Without them the program counts a tenth of the
input price, 1.25 times the input price, and one cent. Check them against the list too. A new model
or effort is a new version, and it waits for your yes on the page.

Your account at the AI provider has to allow web search. The newest models also need an account that
keeps data for 30 days, which is the normal setting. Without that they refuse every question.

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

`/health` answers 200 while both timers run and 503 when one is stuck. On any address but your own
computer's, signing in works only over https.

## In the cloud

`.railway/railway.ts` describes the whole project for one host, Railway. It has four disks, and
Railway's trial allows three, so it needs a paid plan. In that file `OLD_ENGINE_PARKED` is `true`:
the old engine (the service `trader`) and its nightly work (`jobs`) stay there with their secrets
and disks, but do nothing. The service `loop` is this program. The image starts it with
`python -m catalyst_lab.loop.cli serve --host :: --port 8080`, because Railway's private network
can be IPv6 only.

Your computer needs Railway's command line program (5.42.1 or newer) and Node (22 or newer). Work
in the project's folder. Do this once:

```
npm install --prefix .railway --no-package-lock
railway login
```

### If the old engine runs there today

Run `railway link` once and choose that project. Then, in this order:

1. **Empty the old engine.** Once it is parked, nothing watches its paper positions. Stop new
   purchases, and wait until the second command prints `"open_positions": []`.

   ```
   railway ssh --service ops -- python -m catalyst_lab.managed_ops operator pause --reason loop-takes-over
   railway ssh --service ops -- python -m catalyst_lab.cloud_runtime positions
   ```

2. **Make a backup.** It must say `"result": "MATCH"`. Its `schema_version` must be the
   `SCHEMA_VERSION` in `src/catalyst_lab/config.py`. If it is lower, stop here: the ledger has to
   be migrated first (the rules are at the top of `src/catalyst_lab/cloud_provision.py`).

   ```
   railway ssh --service ops -- python -m catalyst_lab.cloud_entry backup
   ```

3. **Upload the new code, before you change anything else.** The next command makes a clean copy in
   a new folder outside the project and prints one upload command per service. It refuses while you
   have changes that are not committed. Run the upload commands of `trader`, `ops`, `jobs` and
   `experiment` (the public page). Older code of `ops` does not know the new setting and would
   stop: no backup and no alarm.

   ```
   ./run python scripts/cloud_release.py --out /a/new/folder
   ```

4. **Look, then apply.** `railway config plan` only looks. It should add the service `loop` and its
   disk, and change `trader`, `jobs`, `ops` and `experiment`. The health check of `trader` goes,
   because a parked program cannot answer one. **No service, disk or variable may be removed.** If
   one would be, stop. Otherwise run `railway config apply`. If `trader` still runs the old engine
   afterwards, run `railway redeploy --service trader`.

5. **Enter the three private values** of the service `loop`. Paste each one and press Enter; you
   will not see it. `LOOP_SEATS_JSON` has to be on one line. Leave out a name whose value you do not
   have yet.

   ```
   for name in LOOP_OWNER_PASSPHRASE LOOP_SEATS_JSON ANTHROPIC_API_KEY; do
     echo "$name:"; read -rs value
     printf %s "$value" | railway variable set "$name" --service loop --skip-deploys --stdin
   done; unset value
   ```

6. **Upload the loop** with its command from step 3.

7. **Give it an address:** `railway domain --service loop --port 8080`. Railway adds the https.

8. **Check.** `https://YOUR-ADDRESS/health` says `{"ok":true}`. `railway logs --service ops` shows
   `old_engine=PARKED` and then `alarms=NONE`. `LEARNING_LOOP_NOT_RUNNING` there means that the loop
   does not answer; between steps 4 and 6 that is normal. In Railway, `trader` shows "Completed".
   Then sign in.

After you change a private value later, run `railway redeploy --service loop`.

### If you never had the old engine there

Only the database, the service `provision` (once, it makes the ledger) and `loop` have to run. `ops`
is not needed, but without it there is no daily backup and no alarm. The file makes the other
services too, and `trader` and `ops` hold the passwords, but `trader`, `jobs` and `experiment` stay
empty: you upload nothing to them. This way was tried with a local database, not yet on a new
Railway project.

1. `railway init --name catalyst-retest-lab`, then `railway config apply`. This makes the database
   and the empty services.
2. Make the passwords. The script also wants a place for a key of the old engine. The loop never
   uses that file.

   ```
   mkdir -p -m 700 ~/catalyst-private
   python3 scripts/cloud_secrets.py --agent-token-file ~/catalyst-private/agent-token
   ```

3. `CATALYST_PROVISION=initial railway config apply` adds `provision`. Make the clean copy as in
   step 3 above and run the upload command of `provision`. `railway logs --service provision` must
   show `"result": "PROVISIONED"`.
4. `railway config apply` again. It may remove `provision` and nothing else.
5. Upload `ops` if you want it, then do steps 5 to 8 above. Without it, skip its log in step 8.
   `trader` shows no "Completed", because nothing was uploaded to it.

### Stop it, or go back to the old engine

- **Stop the loop:** `railway down --service loop`. Its records and private values stay. Missed
  forecasts are never filled in, and `ops` reports that the loop does not run. To start it again,
  upload it again.
- **Go back:** set `OLD_ENGINE_PARKED` to `false` in `.railway/railway.ts` and commit it. In
  `railway config plan` only two variables may be removed: `CLOUD_ENGINE_PARKED` of `ops` and
  `EXPERIMENT_ENGINE_PARKED` of `experiment`. Then run `railway config apply`. The old engine buys
  again only after you end the pause of step 1:

  ```
  railway ssh --service ops -- python -m catalyst_lab.managed_ops operator resume --reason old-engine-is-back
  ```

  The loop goes on beside it until you stop it, but `ops` then watches the old engine only.

### When the disk of `ops` fills up

Once a week `ops` writes a full copy of the ledger's log, for checks, and it never deletes one. The
web pages that the AI read are in it, so the disk of 4 GB can be full after three to ten months.
`ops` reports `OPS_VOLUME_LOW` while a fifth of it is still free. Then make the disk larger in
Railway. Do not delete files there by hand: they are checked as one chain, and a gap counts as
damage.

### Who can reach the page

Anyone who finds the address sees the sign-in. Five wrong passphrases without a right one between
them, from anyone, lock it for 15 minutes, for you too. Whoever is signed in stays signed in, and
the loop itself goes on. So keep the address to yourself. `railway redeploy --service loop` ends the
lock, and signs everyone out.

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
   A missed step says why. If the day's limit for AI spending stops the judges, they go on the next
   morning, and the step says so.
2. **The hourly check.** The page says when the last one ran. If it says that the timer has
   stopped, start `serve` again.
3. **Questions for you.** Restarts, larger sizes and new versions wait for your yes. Nothing happens
   if you do not answer.
4. **The judges.** Both need 24 pairs of practice memos before any idea gets money, so for weeks
   ideas are only followed, without money. That is normal.
5. **The scores.** A few mornings prove nothing. The first test of the scanner is after 28 days. If
   it fails its test, new ideas get no money and nothing replaces it by itself. Give it another
   model or effort in `LOOP_SEATS_JSON`. The question for your yes then appears on the page.

After ten days, run `acceptance`.

## What it can never do

- Trade real money, or send an order anywhere. There is no broker code in it.
- Raise its own limits or sizes. It can only lower its risk by itself. More needs your yes.
- Let an AI change code, records, limits or results. An answer is only data that code checks.
- Fill in a missed forecast later, or change a record. The ledger only adds.
- Spend more on AI than its limits: $15 a day and $250 a month, by its own count.
