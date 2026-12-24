# Restart design: a paper-trading loop that learns from every new day

**Status: approved by the owner on 24 December 2026. Being built: see `docs/superpowers/plans/2026-12-24-learning-loop-simulation.md`.**
Paper trading only. No part of this design can place a real-money order.

Part 1 is for the owner. Part 2 holds the exact rules for whoever builds it.

---

# Part 1: the design

## 1. What this is for

The owner wants the original idea to work: one AI agent scans the crypto market, a second one judges its
ideas, the results are recorded, and the system learns, adjusts and evolves. It should think like a mature
trader, not like a chart rule.

**Success looks like this**
- The loop runs every day by itself, and shows clearly when it did not.
- Every new day adds graded evidence, including days spent entirely in cash.
- After three to six months a fair test says whether the scanner and the judges have skill. "No" and
  "cannot tell yet" are acceptable answers.

**It would be a failure if** it traded to fill a quota, changed its rules after every good or bad week,
reported luck as learning, or could give itself more risk.

**Not in this design:** real money, short selling or futures, trading on news within minutes, scanning
every two hours, and adding coins to the current list of 33.

## 2. What past data showed

Tested on Coinbase prices after trading costs, and re-checked by separate agents. Numbers in brackets show
how far off the result could be because of luck.

| Idea | Result | Used here as |
|---|---|---|
| Today's trade: buy near a chart low, sell within 24 hours | Lost about 0.28 for every 1.00 at risk [0.23 to 0.32], in strong and weak markets alike | Dropped |
| Slow trend in Bitcoin and Ether: own when up, cash when down | On Bitcoin, about 21% a year better than holding the same average amount since 2016 [8 to 35]. Since 2022 about 12%, which could be luck. It still lost about 5% a year in 2025–26, when holding lost 29% | The steady part |
| Buying new 20-day highs | Small edge, about the size of the costs; lost money in 2025–26 | A simple rival to beat |
| Buying last month's strongest coins | Worse than owning the whole group | Dropped |
| Buying after a market-wide crash | The gain was mostly gone one hour later | Dropped |
| Buying on news read once a day | No rule reliably covered its costs. After sudden rises, about 90% of the move was over within an hour | Never a reason by itself |
| Staying out in the week before a large token unlock | Those coins lagged others by about 4% [3 to 5]. Not proven on these 33 coins alone | A stay-out rule |
| Staying out after a new listing or a Binance notice | Avoided real losses. Rarely applies to these 33 coins | A question the judges must ask |
| Moving money toward whatever worked recently | Looking back 2–6 months did worse. Looking back a year did about as well as an equal split | Dropped |
| Pausing whatever is losing | Smaller worst drop, mostly from holding more cash | Kept, as protection only |
| Daily lessons as they work now | Added nothing. They appear almost every day even in shuffled results | Rebuilt (section 6) |

**What this means.** One slow rule has support, and it may still disappoint. Nothing yet shows that an AI
can pick winning coins. That can only be tested on new days, because AI models may remember old ones.

## 3. The shape: two parts and two judges

```
                  EVERY MORNING, STARTING 07:00 NEW YORK
  STEADY PART                       LEARNING PART
  fixed trend rule                  SCANNER  forecasts for all coins; some days 0–3 ideas
  Bitcoin + Ether                      ↓
       ↓                            JUDGES   two of them try to kill each idea
       ↓                               ↓
       ↓                            CODE     checks the gates, sets the size
       ↓                               ↓
  up to 20% of the account          up to 7.5% of the account     the rest: cash
       └───────────────┬───────────────┘
                       ↓
        PROTECT code checks exits and loss limits every hour
                       ↓
        GRADE   every forecast and every idea, funded or not
                       ↓
        LEARN   lessons and new versions, tested on new days
                       └────────→ back to the scanner
```

### Steady part
- **Rule:** ten yes/no checks on each coin, once a day. Is the price above its 20, 50, 100, 150 and 200-day
  average? Is it above its price 28, 56, 90, 180 and 365 days ago? The share of "yes" answers is the reading.
- **Size:** 10% of the account in each coin at a reading of 100%, and proportionally less below that. With
  both readings at 10%, as on 22 December 2026, it holds 2% of the account.
- **What that would have done:** about 3% a year since January 2022 and roughly nothing since January 2025.
  Its worst drop since 2018 was 13%. Idle cash is counted as earning nothing.
- **A fall like 2–5 December 2026** at a full reading would cost about 5% of the account.
- **Protection:** if this part's losses reach 15% of the account from its best point, it goes to cash and
  asks the owner. That would not have happened since 2018 at this size.
- **The loop cannot change this rule.** Its edge is too slow to see in daily results, so tuning it from them
  would mostly add noise.

### Learning part
The scanner, the judges and the experiments. It starts small and can only grow with the owner's yes.

## 4. How the scanner must think

**Every morning,** in this order:
1. **The market.** Is this a market to be in, or is cash better today?
2. **What changed,** who may be forced to buy or sell, and what is scheduled in the next two weeks.
3. **A forecast for every coin:** the chance that it beats the middle coin of the list over the next 7 days,
   and over the next day.
4. **Open ideas.** Has the reason for any of them broken?

**A full trading memo** is written every Monday, and on mornings after something important happened: the
Bitcoin reading crossed 50%, Bitcoin moved more than 8% in a day, a judge's trigger was met, or a calendar
event arrived. It holds 0 to 3 ideas. **No idea is a normal result.** Each idea must state:
- the view in one sentence
- why the price is wrong, and who is on the other side
- what the market already expects
- the strongest evidence against it, read at the original source
- the price that proves it wrong, which is also the exit
- the target price, the highest price worth paying, and the longest holding time, up to 28 days
- its chance of success

For a known event with an uncertain result, the plan for each outcome is written before the event.

**A trial of this was run on 23 December 2026.** One AI wrote a real memo and another attacked it. The memo
said: no trade, stay in cash, and avoid ONDO before its unlock around 17 January. The attacker agreed, but
found that the memo had left out the strongest evidence against its own Bitcoin idea. It then set four
conditions for relying on the process. This design meets three: search for the best opposing evidence, plan
for known events in advance, and use a judge from another AI company that is tested with planted errors. The
fourth is met in part. The trend rule does run separately and untouched, but at 20% of the account. The
attacker wanted about 7%, so that a fall like December's would cost no more than 2%.

## 5. The judges and the gates

**The judges act as heads of risk.** Their job is to kill the idea.
- **Lead judge:** a strong model from a different company than the scanner's, so the two are less likely to
  share blind spots.
- **Second judge:** Anthropic's Claude, reading the same memo separately.
- Each one lists the errors it found, names the strongest evidence the memo left out, gives its own chance of
  success, and answers **fund**, **wait** or **reject**, with reasons.
- **Either judge can stop an idea.** It gets money only if both say fund.
- They never see who wrote the memo, how confident the scanner is, the lessons, or past results.
- They cannot change a price, a size or a limit.
- **They must earn the job.** No idea gets paper money until both judges pass the mistake test in section 7.
  That takes about eight weeks.

**Code then checks the gates.** All of them must pass before any money is used:
- **Worth it:** using the judges' chances, not the scanner's, the expected gain is at least twice the cost
  of trading.
- **Market:** the Bitcoin reading is at least 50%. This is a cautious choice, not a tested result.
- **Stay out:** the trade must end before the week leading up to a large token unlock.
- **Calendar:** nothing is bought on the day of a US inflation release or a Federal Reserve decision.
- **Size:** 2.5% of the account in each idea, at most three open at once, and one per coin. If the exit price
  is hit, the account loses at most about 0.25%.
- **Missing or out-of-date information blocks the money.** It never counts as a pass.

**An idea that gets no money is still judged, followed and graded** as if it had been bought. The learning
continues even in months spent in cash.

## 6. How it learns

| Speed | What happens | What it can change |
|---|---|---|
| **Daily** | Yesterday's forecasts and ideas are graded | Nothing in the rules |
| **Weekly** | A review of mistakes, rejected ideas and big moves it missed. Each lesson is written as a prediction | Which lessons one of the two scanners sees |
| **Days 28, 56 and 84** | Each version is compared with its rivals on the same days | The version, with the owner's yes |

**Most of the learning comes from forecasts, not trades.** At about two trades a week, a modest edge takes
years to show. Thirty-three graded forecasts a day are much faster.

**Lessons.** Each one says which kind of coin will beat or lag the others over the next week, so code can
grade it. It lasts 28 days and is renewed only if it was right more often than not. At most five are active.
The page marks all of them "not proven", because made-up lessons also get renewed about 4 times in 10.

**Does learning help? This is tested directly.** Each morning two fresh scanner sessions get the same facts.
One also gets the lessons. Both are graded. The one without lessons is the official one until the other wins.

**Evolving.** Only one challenger is tested against each current version at a time, so the results stay
readable. The scanner with lessons goes first. The next idea for improving the scanner therefore waits three
to six months. A new AI model or new instructions count as a new version and start again at day zero.

**Pausing stops the money, never the learning.** A paused type of idea is still forecast, judged and graded.

## 7. The first three experiments

Each is written down before it starts, with one question, one number and fixed dates.

### 1. Can the scanner forecast?
The number is how often it is right about which coins beat the middle coin over 7 days. To pass, it must:
- beat its own forecasts shuffled among coins of similar size and jumpiness
- beat four simple rules on the same days: pick the calmest coins, the largest coins, the coins nearest their
  20-day high, or last month's weakest coins

This is strict for a reason. In past data, just picking the calmest coins was right 53% of the time, and an
ordinary test would have called that skill in about a third of tries.

| The scanner is really | Passes by day 28 | by day 56 | by day 84 | after a second round (day 168) |
|---|---|---|---|---|
| guessing | 0% | 1% | 2% | 3% |
| only leaning toward calm or large coins | 0% | 3–7% | 5–10% | 8–13% |
| right 53% of the time | 1% | 8% | 17% | 27% |
| right 55% | 1% | 17% | 37% | 58% |
| right 57% | 6% | 42% | 67% | 89% |
| right 60% | 16% | 74% | 93% | almost always |

These are simulations on the real prices of these coins since mid-2021, so treat them as rough. A second
agent's own version of nearly the same test gave 45% and 73% by day 84 for the 55% and 57% rows. **Three months will show strong skill
and will usually miss weak skill.** A pass can still be a lean rather than skill: one mix of calm coins and
last week's losers passed about 25% of the time. The page shows any such lean beside a pass.

### 2. Do lessons help?
The number is the gap between the scanner with lessons and the one without, tested the same way. The two will
often agree, so this will probably take longer than experiment 1.

### 3. Can the judges catch mistakes?
Each judge reads 24 pairs of practice memos about past days, three pairs a week. In each pair, one memo is
clean and one has a planted error. To pass, a judge must find at least 17 of the 24 errors and report false
errors on at most 5 of the 24 clean memos. A judge that finds 80% of errors and gives false alarms on 10% of
clean memos passes about 88% of the time. One that finds only half passes at most 3% of the time.

### What each result does

| Experiment | Pass | Not proven | Fail |
|---|---|---|---|
| Scanner | The owner may be asked about growing the learning part | Continue at the same size, for one second round at most | No money for new ideas. A replacement is proposed. Forecasts continue |
| Lessons | The owner is asked whether the scanner with lessons takes over | Same | Lessons stop. Another improvement gets its turn |
| Judges | Ideas may get paper money | – | No paper money until a replacement judge passes |

**Forecasting skill is not profit.** The owner is asked about growing only after at least 20 finished ideas
that made money after costs. The only step that can be asked for is from 7.5% to 15% of the account. Proving
a small trading profit will take longer than this, and could take years.

## 8. Who decides what

| The system may do this alone | It needs the owner's yes |
|---|---|
| Move to cash | Raise any maximum size |
| Close a trade early | Restart something it paused |
| Pause a type of idea | Use a new version or AI model |
| Add, renew or drop a lesson, up to five | Add a new type of idea |
| Skip a day when data is missing | Change a gate, a limit or the steady rule |

Approving this document also approves two things in advance: the steady part buying up to 20% by its fixed
rule without asking each time, and small trades that pass both judges and every gate.

**A yes** counts only when the owner gives it while signed in, for one named change. No answer means no.

**What makes it pause**
- A type of idea is paused after at least 20 finished ideas, if they lost more than bad luck would explain.
- All money for new ideas is paused once the learning part has lost 2% of the account.

**One-day limits.** If the account loses 2% in a day, no new ideas are bought. At 3%, the learning part's
trades are closed. These limits stop the learning part. **They do not stop a loss from Bitcoin and Ether in
the steady part,** which follows its own rule and its own 15% protection.

## 9. What the owner sees

One page, updated every day:
- Did every step run? A missed step shows in red the same day.
- How much is in cash, and why.
- Today's forecasts, and how past ones turned out against the simple rivals.
- Each idea, what the judges said, and what happened next, including rejected ones.
- The open experiments, the days left, and how many versions and rounds have been tried.
- Anything waiting for a yes or no.
- What the AI cost this month.

## 10. Steps, cost and what is needed

1. **The loop turns by itself, in simulation.** It passes if, over ten days in a row:
   - at least nine finish without anyone touching it
   - stopping it halfway loses nothing and repeats nothing
   - a test phrase planted in the lessons never reaches a judge
   - every forecast is stored before its period starts and graded when it ends
   - a separate calculation gives the same grades
2. **Alpaca paper account.** The same decisions also go to the paper account, to see how the prices it would
   really get differ from the simulation.
3. **Reviews** on days 28, 56 and 84. The first versions count from the first of the ten clean days.

**Expected cost:** roughly $100 to $200 a month for AI, estimated from one real memo (about $2.80) and one
real review (about $2.10). AI calls stop at $15 in a day or $250 in a month. Practice memos stop first, then
trading memos, and forecasts last. Exits and loss limits use no AI and never stop.

**Needed from the owner**
- Before step 1: an Anthropic key, entered in a secure form, and a place to run it.
- Before the judges' test can finish: a key for a second AI company.
- Before step 2: the Alpaca paper key.

## 11. Approaches considered

- **A. Repair the current setup.** Everything for paper trading exists, but it needs about 41 commands a day,
  is built around the old judge, and cannot tell whether a judge is any good.
- **B. One daily loop made from the existing parts (recommended, and what this design describes).** Runs
  itself, catches up after a missed step, and tests everything on the same days. It needs new connecting code.
- **C. One AI session runs everything.** Least to build, but the AI being graded would also keep the scores.

**Already decided by the owner:** keep the scan, judge and learn loop; replace the old judge with a stronger
model; accept weeks in cash and trades held for days or weeks; let the system reduce risk alone but never add
it; keep learning from every new day.

**Proposed here, and approved with this document:** approach B, the 20% and 7.5% sizes, the lead judge from a
different company, no paper money for ideas until the judges pass, the 50% market gate, the pause rules, the
review dates and the spending limits.

---

# Part 2: exact rules for the builder

## 12. The day

| New York time | Step | If it is missed |
|---|---|---|
| 07:00 | Code freezes prices, readings, calendar and unlocks. One AI session gathers news with sources. All of it is saved | Runs late the same day with fresh facts |
| By 08:00 | Both scanners' forecasts are stored and locked. They use only the saved facts and news, with no web access | Marked missed. Never filled in later |
| 08:00 | The price every forecast is measured from | – |
| After 08:00 | Steady part trades | Runs late the same day |
| Memo days, after 08:00 | The official scanner writes the memo and may now search the web. Pages used are saved. Then judges, then gates | Runs late the same day, otherwise the next morning |
| Every hour | Exits and loss limits | An exit missed while the system was down fills at the first price after recovery |

- A day runs from one 07:00 run to the next. One-day limits are measured on total account value and stay on
  until a morning run succeeds.
- The steady rule uses the 00:00 UTC close and trades at the morning run. In past data, trading a full day
  late made little difference (about half a percent a year less since 2022 at this size).
- A review needs at least 90% of its mornings graded. Otherwise it moves back until it has them.

## 13. Ideas

- **Types:** strength continuing, news or a scheduled event, sellers under pressure, mispriced against similar
  coins. One type per idea, fixed when written.
- **Incomplete ideas** go back once. If still incomplete, they are recorded and not judged.
- **Buying:** at the next hourly check after both judges say fund and all gates pass. If the price is above the
  highest price worth paying, code keeps checking until the next morning's run, then the approval expires.
- **Worth it:** take the lower of the two judges' chances. Expected gain = chance × (target − entry) −
  (1 − chance) × (entry − exit), as a share of entry. It must be at least twice the round-trip cost.
- **"Wait"** means no money now. The judge names a price or a date. If it is met within 7 days, the next
  morning's memo may bring the idea back once, rewritten with fresh facts, through both judges and all gates.
- **Gates and open trades:** the Bitcoin reading and calendar gates stop new trades only. If a large unlock is
  announced during a trade, code sells when the 7-day window opens.
- **Closing early:** the scanner must name which written condition happened and give a saved source. It is
  shown to the owner the same day.
- **Bitcoin and Ether** ideas are followed without money, because the steady part already holds them.
- **If more ideas pass than there are places,** the highest expected gain goes first.
- **Grading:** one result per idea, from the first decision, using its original entry rule, exits and costs.
  Early and forced closes, and ideas brought back after "wait", are shown separately. An idea whose price was
  never reached is shown but not counted. Results are per 1.00 at risk, after costs.
- **Pause for a type:** at least 20 counted ideas, funded or not, with the 90% range of the average below zero.
- **Pause for the learning part:** losses of 2% of the account since it started or was last restarted. A pause
  stops buying. Open trades keep their own exits. Both this count and the 15% count restart with the owner's yes.

## 14. Judges

- What we send is built from an approved list of fields: the memo without its author or confidence, and a
  sheet of facts checked by code. Today's code removes known bad fields instead, which is how lesson text can
  reach the judge.
- Judges may look things up. Pages used are saved.
- Both must also answer three fixed questions: has the coin been on Coinbase for less than 30 days, has
  Binance announced a listing or perpetual on it in the last 7 days, or has any large exchange announced its
  removal? A "yes" means reject.
- **Practice memos** are written by a separate AI session from a past day's saved facts. Code checks every
  figure. The two memos in a pair cover different days and are judged in separate sessions, in random order.
- **Planted errors** come from a fixed list: a wrong figure, a wrong date, a missing cost, a broken limit, or
  the strongest contrary fact removed from the memo but left in the fact sheet.
- **Scoring is done by code.** The judge reports each error as a field plus a kind of error. A catch is the
  right field and kind. A false alarm is a clean memo with any reported error, counted once per memo.
  Rejecting a clean memo on judgement is not a false alarm.

## 15. How experiments 1 and 2 are measured

- *Outcome:* price at 08:00 New York to the price at 08:00 seven days later, compared with the median of the
  listed coins that have both prices.
- *Score:* the share of coins placed on the right side of the median, averaged by day. A forecast above the
  scanner's own middle chance that day counts as "beats". Only finished forecasts count, so day 28 uses the
  first 21 mornings.
- *Shuffle:* on the first day of the round, sort the coins into three groups by 90-day volatility, and split
  each into two by 30-day median dollar volume. Swap the coins' whole forecast histories at random within each
  group, one swap for the whole round, and score again. Repeat at least 5,000 times. This keeps slow-moving
  views and market-wide moves in the comparison, so overlapping weeks need no other correction.
- *Pass:* the score is at least 2.96, 2.10 or 1.71 standard deviations above the average shuffled score on day
  28, 56 or 84, and above all four simple rules. Each simple rule ranks all coins, and its top half counts as
  "beats". The calm rule uses 90-day volatility.
- *Fail:* the score is below the average shuffled score on day 56 or later, or the second round ends without a
  pass. In simulation this wrongly drops a 55% scanner about 6% of the time and a 53% scanner about 16%.
- *Second round:* only its own 84 days count, with new groups and the same limits.
- *Experiment 2* applies the same shuffle to the difference between the two scanners' forecasts. A pass may
  only mean that the lessons tilted the scanner toward one kind of coin, so the page shows that tilt.
- If the official scanner fails, its replacement starts with and without lessons, and both start at day zero.
- After a new version takes over, the old one runs in the background for 28 days. It does not use the
  challenger's place. The page says "gain not holding" if the old one scores higher over those days.

## 16. Rules that must hold

- Code runs the loop. AI only answers when called, returns a fixed format, and cannot start, skip, repeat or
  edit a step.
- Every step is recorded once under a fixed name for its day. Running it again finishes what is missing.
- Text from the web never reaches code as an instruction. Buying always needs every gate and two separate
  "fund" answers.
- No AI output, file or web text can record an owner's yes. A request expires after 14 days.
- Grades use Coinbase prices. A missing price gives "unknown", never a guess.
- Costs per side are a 0.25% fee plus 0.05% to 0.35% for the spread, by trading volume.
- In simulation, exits use Coinbase price candles. If an exit and a target fall in the same candle, the exit is
  assumed first. A gap through the exit fills at the worse price.
- Model names live in private settings and are stored with every answer.

## 17. Data

- **Unlocks:** the free public DefiLlama schedule, saved weekly. A large unlock is 5% or more of the coins
  already unlocked, counting only insiders and private investors, more than 30 days after the coin's first
  unlock. That is the rule that was tested.
- **Nine coins have no schedule there:** ADA, BCH, BONK, PAXG, PEPE, RENDER, SHIB, WIF and XRP. Each needs a
  hand check in step 1 and is then marked "no large unlocks known" or "unknown". Coins marked "unknown", and
  any schedule more than 14 days old, get no money.
- **Economic calendar:** the project's own file. Its inflation dates end on 31 December 2026, so extend it
  first. An expired calendar blocks new trades.
- No paid data is planned.

## 18. Existing project

- **Reuse:** the append-only ledger, result tracking for unchosen picks, the Coinbase price reader, the nightly
  jobs, the named rule versions and the economic calendar.
- **Leave parked, not deleted:** the old judge, the two-hourly scans, the 24-hour trade plan and the 15-minute
  trade reviews.
- **Before step 2:** a new named set of risk rules is needed. The current ones close the whole account at a 3%
  daily loss and limit crypto trades to 24 hours. Step 1 runs in its own simulation and does not touch them.

**Left to the builder:** storage layout, page layout, how the timer works, how the owner signs in, and how AI
calls are made. Railway is the default place to run, because the project is already set up for it.
