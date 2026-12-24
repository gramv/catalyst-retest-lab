"""The hourly work, the steady part's daily trade and the account (design sections 8, 12, 13, 16).

Everything is worked out from the records and from prices, every time. All prices are read first.
Then one transaction writes whatever the hour or the trade leads to, together with its own record.
So a crash loses all of it or nothing, and a second call finds the record and changes nothing.
``MarketDown`` passes through, before anything was written.

A coin trades only at the price at the start of the hour, or at its idea's own exit or target. To
value a holding, and for nothing else, its last close in the past 24 hours will do. An idea whose
coin has no price for a week is closed at zero.
"""

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import fmean

from catalyst_lab.loop.book import PARTS, Book, side_cost
from catalyst_lab.loop.days import HOUR, hour_floor, loop_day, new_york_date, run_time
from catalyst_lab.loop.follow import follow
from catalyst_lab.loop.gates import (
    JUDGES,
    GateInputs,
    check_gates,
    expected_gain,
    idea_dollars,
)
from catalyst_lab.loop.judging import answer, render, wait_met
from catalyst_lab.loop.market import Market
from catalyst_lab.loop.memo import to_idea
from catalyst_lab.loop.model import Fill, Followed, HourBar, Idea, Verdict
from catalyst_lab.loop.protect import day_loss, learning_loss, losing_type, steady_fall
from catalyst_lab.loop.reviews import (
    add_pause,
    arms,
    is_grown,
    judges_passed,
    money_problem,
    pauses,
    restarted_at,
)
from catalyst_lab.loop.rules import (
    DAY_CLOSE_IDEAS,
    DAY_STOP_BUYING,
    IDEA_TYPES,
    LEARNING_STOP,
    LOST_AFTER_DAYS,
    STEADY_COINS,
    STEADY_STOP,
    UNLOCK_WINDOW_DAYS,
    WAIT_DAYS,
)
from catalyst_lab.loop.steady import targets, trades
from catalyst_lab.loop.unlocks import UnlockBook

DAY = timedelta(days=1)  # 24 hours: every time here is UTC.
ZERO = Decimal(0)
# The levels of LOOP_LIMIT, 2 and 3, each with the loss that sets it off.
LIMITS = {round(share * 100): share for share in (DAY_STOP_BUYING, DAY_CLOSE_IDEAS)}


# --- The account ----------------------------------------------------------------------------------


def to_record(fill: Fill) -> dict:
    """The fields of ``LOOP_FILL``. Amounts are text, with every digit."""
    return {name: _text(value) if isinstance(value, Decimal) else value
            for name, value in asdict(fill).items()}


def from_record(record: dict) -> Fill:
    return Fill(record["fill_id"], record["part"], record["coin"], record["side"],
                Decimal(record["qty"]), Decimal(record["price"]), Decimal(record["cost"]),
                datetime.fromisoformat(record["at"]), record["idea_id"], record["reason"])


def book(store) -> Book:
    """The simulated account after every recorded fill. ``store`` may be an open transaction."""
    return Book.from_fills(Decimal(store.get("loop:start")["start_cash"]),
                           map(from_record, store.all("LOOP_FILL")))


def account(store, market: Market, now: datetime) -> dict:
    """The fields of ``LOOP_VALUE``, for the caller to record. ``prices`` holds the coins that the
    account owns. An amount that needs a coin without any price in 24 hours is None."""
    owned, hour = book(store), hour_floor(now)
    prices = _Prices(market, dict.fromkeys(_coins(owned), hour), hour)
    return {"value": _text(owned.value(prices.worth)), "cash": _text(owned.cash),
            **{part: _text(_dollars(owned.held(part), prices.worth)) for part in PARTS},
            **_gains(owned, prices),
            "prices": {coin: _text(price) for coin, price in prices.worth.items()}}


def open_trades(store) -> list[dict]:
    """The open ideas as the news session and the scanners read them."""
    opened, decided, out = book(store).open_ideas(), _decided(store), []
    for idea_id, bought in opened.items():
        idea = decided[idea_id].idea
        figures = idea.draft["figures"]
        out.append({
            "idea_id": idea_id, "coin": idea.coin, "view": render(idea.draft["view"], figures),
            "breaks_if": [render(text, figures) for text in idea.draft["breaks_if"]],
            "bought_at": bought.at.isoformat(), "bought_price": _text(bought.price),
            "exit_price": _text(idea.exit_price), "target": _text(idea.target),
            "ends": new_york_date(_time_up(bought, idea)).isoformat()})
    return out


def _coins(owned: Book) -> list[str]:
    return [coin for part in PARTS for coin in owned.held(part)]


def _dollars(held, prices):
    if any(coin not in prices for coin in held):
        return None
    return sum((qty * prices[coin] for coin, qty in held.items()), ZERO)


def _gains(owned, prices):
    """What each part made since the very start, sold or not, after costs."""
    return {f"{part}_gain": _text(owned.gain(part, prices.worth, None)) for part in PARTS}


def _time_up(bought, idea) -> datetime:
    return bought.at + idea.hold_days * DAY


# --- What is read before the first write ----------------------------------------------------------


class _Prices:
    """Each coin's finished candles from its start on, and at least the last 24 hours. The running
    hour comes last, with its open repeated as its high, low and close. A coin that was not read
    has none: only an idea decided since then can ask for it, and nothing is due for it yet."""

    def __init__(self, market: Market, starts: dict[str, datetime], hour: datetime):
        self.hour, self.bars = hour, defaultdict(list)
        for coin, start in starts.items():
            self.bars[coin] = list(market.hours(coin, min(start, hour - DAY), hour))
            price = market.hour_open(coin, hour)
            if price is not None:
                self.bars[coin].append(HourBar(hour, price, price, price, price))
        self.worth = {coin: bars[-1].close for coin, bars in self.bars.items()
                      if bars and bars[-1].start >= hour - DAY}
        # For the separate check, which reads these lists and never the words of an hour.
        self.no_price = [coin for coin in starts if self.now(coin) is None]
        self.no_candle = [coin for coin in starts
                          if all(bar.start != hour - HOUR for bar in self.bars[coin])]

    def now(self, coin: str) -> Decimal | None:
        """The price to trade at, or None when the coin has no candle this hour."""
        bars = self.bars[coin]
        return bars[-1].open if bars and bars[-1].start == self.hour else None


class _AtTheStart:
    """The records as they were when the hour began, for what must not come later than its price."""

    def __init__(self, tx, hour):
        self._tx, self._hour = tx, hour

    def get(self, key):
        record = self._tx.get(key)
        return record if record and record["_at"] <= self._hour else None

    def all(self, kind):
        return [record for record in self._tx.all(kind) if record["_at"] <= self._hour]

    def last(self, kind):
        record = self._tx.last(kind)
        if record and record["_at"] > self._hour:
            record = next(reversed(self.all(kind)), None)
        return record


@dataclass(frozen=True)
class _Decided:
    idea: Idea
    decision: dict  # Its LOOP_DECISION.
    back_again: bool  # Brought back after a "wait".

    @property
    def at(self) -> datetime:
        return self.decision["_at"]


def _decided(tx) -> dict[str, _Decided]:
    """Every idea with a decision, by id. An idea with problems is left out: it is recorded, and
    neither bought nor followed."""
    written = {entry["idea_id"]: (_day(memo), entry) for memo in tx.all("LOOP_MEMO")
               for entry in memo["ideas"] if not entry["problems"]}
    out = {}
    for decision in tx.all("LOOP_DECISION"):
        if decision["idea_id"] in written:
            day, entry = written[decision["idea_id"]]
            out[decision["idea_id"]] = _Decided(
                to_idea(day, entry["draft"]), decision, bool(entry["back_again"]))
    return out


# --- The hour -------------------------------------------------------------------------------------


def run_hour(store, market: Market, unlocks: UnlockBook, now: datetime) -> dict:
    """Do the work of the hour that ``now`` falls in, once, and return its ``LOOP_HOUR`` fields.

    An hour that is recorded already is only read back. With Coinbase down nothing is recorded, so
    the hour is still to be done. The caller waits until the hour's candles are published.
    """
    key = f"loop:hour:{_hour_name(hour_floor(now))}"
    done = store.get(key)
    if done is None:
        with store.transaction() as tx:
            starts = _Hour(tx, unlocks, now).candles_needed()
        prices = _Prices(market, starts, hour_floor(now))
        with store.transaction() as tx:
            if tx.get(key) is None:
                tx.put("LOOP_HOUR", key, _Hour(tx, unlocks, now).run(prices), now)
            done = tx.get(key)
    return _fields(done)


class _Hour:
    """One hour's work, inside one transaction."""

    def __init__(self, tx, unlocks, now):
        self.tx, self.unlocks, self.now, self.hour = tx, unlocks, now, hour_floor(now)
        self.book, self.decided = book(tx), _decided(tx)
        self.sheet = tx.last("LOOP_FACTS")  # Its volumes set the costs.
        self.hours = tx.all("LOOP_HOUR")
        # The last hour that was checked. Before the first one: the hour the ledger began in.
        self.last = datetime.fromisoformat(self.hours[-1]["hour"]) if self.hours \
            else hour_floor(tx.get("loop:start")["_at"])
        self.problems, self.waiting = [], {}
        # The approved ideas that the last hour left to this one, each with its reason.
        self.left = self.hours[-1]["waiting"] if self.hours else {}
        followed = {record["idea_id"] for record in tx.all("LOOP_FOLLOWED")}
        met = {record["idea_id"] for record in tx.all("LOOP_WAIT_MET")}
        self.unfinished = {idea_id: each for idea_id, each in self.decided.items()
                           if idea_id not in followed}
        # One day more than a wait lasts, for a late candle. After an outage it is checked once.
        self.on_hold = {idea_id: each for idea_id, each in self.decided.items()
                        if each.decision["result"] == "wait" and idea_id not in met
                        and self.last <= each.at + (WAIT_DAYS + 1) * DAY}

    def candles_needed(self) -> dict[str, datetime]:
        """The coins that matter this hour, each with the first candle to read. With an open idea
        Bitcoin is one of them: it tells a coin that is gone from a market that is away."""
        opened = self.book.open_ideas()
        starts = dict.fromkeys(_coins(self.book), self.hour)
        for coin, start in [
                *((bought.coin, bought.at) for bought in opened.values()),
                *([("BTC", self.hour)] if opened else []),
                *((each.idea.coin, hour_floor(each.at))
                  for each in (*self.unfinished.values(), *self.on_hold.values()))]:
            starts[coin] = min(start, starts.get(coin, start))
        return starts

    def run(self, prices: _Prices) -> dict:
        self.prices = prices
        missed = round((self.hour - self.last) / HOUR) - 1
        if missed > 0:
            self.problems.append(f"The hourly checks did not run for {missed} "
                                 f"hour{'s' * (missed > 1)} before this one.")
        self.followed = {idea_id: self._follow(each, self.hour)
                         for idea_id, each in self.unfinished.items()}
        self._lost_coins()
        self._own_plans()
        self._unlock_windows()
        self._broken_conditions()
        loss_known, limited = self._one_day_limits()
        self._steady_protection()
        self._learning_protection()
        self._losing_types()
        self._buy(loss_known, limited)
        self._waits()
        self._results()
        return {"hour": self.hour, "problems": list(dict.fromkeys(self.problems)),
                "waiting": self.waiting, "no_price": prices.no_price,
                "no_candle": prices.no_candle,
                "value": _text(self.book.value(prices.worth)), **_gains(self.book, prices)}

    # --- Trading --------------------------------------------------------------------------------

    def _open(self):
        """The open trades with their ideas, as they are at this moment."""
        return [(bought, self.decided[idea_id].idea)
                for idea_id, bought in self.book.open_ideas().items()]

    def _sell(self, held: Fill, reason, price=None):
        """Sell an idea at this hour's price, unless its own plan names another one. Without a
        price it stays open, and the next hour finds the same reason again."""
        price = price or self._price_to_sell(held.coin)
        if price:
            self._record(self.book.sell("ideas", held.coin, held.qty, price,
                                        _cost(self.sheet, held.coin), self.hour, held.idea_id,
                                        reason))

    def _price_to_sell(self, coin):
        price = self.prices.now(coin)
        if price is None:
            self.problems.append(f"{coin} has no price this hour, so its sale has to wait.")
        return price

    def _record(self, fill):
        _put_fill(self.tx, fill, self.now)

    # --- Sales ----------------------------------------------------------------------------------

    def _lost_coins(self):
        """Close a trade whose coin has had no price for a week while Bitcoin has one now. Until
        then the account has no value, so this also lets the ideas go on. The steady part keeps
        its coins, whatever happens."""
        if self.prices.now("BTC") is None:
            return
        for idea_id, bought in self.book.open_ideas().items():
            if self.prices.now(bought.coin) is None \
                    and self.hour - self._last_price(bought) >= LOST_AFTER_DAYS * DAY:
                self._record(self.book.write_off(
                    idea_id, self.hour, f"Coinbase has had no price for {bought.coin} for "
                    f"{LOST_AFTER_DAYS} days, so the account counts it as lost."))

    def _last_price(self, bought) -> datetime:
        """The last hour since the purchase in which the coin had a price. Coinbase can drop a coin
        with all its past. Then the hours that were checked still know what they saw: a price at
        their start, or the candle of the hour before."""
        last = [bought.at, *(bar.start for bar in self.prices.bars[bought.coin][-1:])]
        for record in reversed(self.hours):
            hour = datetime.fromisoformat(record["hour"])
            if bought.coin not in record["no_price"]:
                return max(*last, hour)
            if bought.coin not in record["no_candle"]:
                return max(*last, hour - HOUR)
        return max(last)

    def _own_plans(self):
        """The exit, the target and the holding time. A candle that was not checked in time, after
        an outage or because it came late, no longer gives its own price."""
        for bought, idea in self._open():
            time_up = _time_up(bought, idea)
            hit = next((bar for bar in self.prices.bars[idea.coin]
                        if bought.at <= bar.start < min(time_up, self.hour)
                        and (bar.low <= idea.exit_price or bar.high >= idea.target)), None)
            if hit:
                is_exit = hit.low <= idea.exit_price  # The exit counts before the target.
                reason = f"The price reached the exit price, {_text(idea.exit_price)}." \
                    if is_exit else f"The price reached the target, {_text(idea.target)}."
                if hit.start == self.last == self.hour - HOUR:
                    self._sell(bought, reason, min(hit.open, idea.exit_price) if is_exit
                               else idea.target)
                else:
                    self._sell(bought, f"{reason} That hour was not checked in time, so it was "
                                       "sold at the first price after it.")
            elif self.hour >= time_up:
                self._sell(bought, f"Its longest holding time, {idea.hold_days} "
                                   f"day{'s' * (idea.hold_days > 1)}, is over.")

    def _unlock_windows(self):
        """Sell when the days before a large unlock have begun. What is not known sells nothing."""
        for bought, idea in self._open():
            if self.unlocks.status(idea.coin) in ("unknown", "stale"):
                self.problems.append(
                    f"The unlock schedule of {idea.coin} is unknown or out of date. A new unlock "
                    "could be missed while the trade is open.")
            unlock = self.unlocks.next_large(idea.coin, bought.at.date())
            if unlock and self.hour.date() >= unlock.day - UNLOCK_WINDOW_DAYS * DAY:
                self._sell(bought, f"A large unlock is due on {unlock.day}, and the "
                                   f"{UNLOCK_WINDOW_DAYS} days before it have begun.")

    def _broken_conditions(self):
        """Sell what the official scanner called broken, normally this morning. An earlier morning
        still counts while its sale had to wait for a price or for the system to come back. A
        forecast from after the start of this hour cannot sell at a price from before it."""
        forecasts = self.tx.all("LOOP_FORECAST") if self.book.open_ideas() else []
        for bought, _ in self._open():
            told = next((idea for forecast in forecasts for idea in forecast["open_ideas"]
                         if idea["idea_id"] == bought.idea_id and idea["broken"]
                         and bought.at < forecast["_at"] <= self.hour
                         and self._is_official(forecast)), None)
            if told:
                self._sell(bought, "Closed early, because a written condition has happened: "
                                   f"{told['condition']}")

    def _is_official(self, forecast):
        return [arm.name for arm in arms(self.tx, _day(forecast))[:1]] == [forecast["arm"]]

    # --- Limits and pauses ----------------------------------------------------------------------

    def _one_day_limits(self) -> tuple[bool, bool]:
        """Compare the account with the latest morning whose value is known. A limit belongs to
        that morning, so it ends when a newer morning has a value. Returns whether the loss is
        known, and whether a limit is on."""
        value = self.book.value(self.prices.worth)
        if value is None:
            unpriced = [coin for coin in _coins(self.book) if coin not in self.prices.worth]
            self.problems.append(
                f"There was no price for {', '.join(dict.fromkeys(unpriced))} in the last 24 "
                "hours, so the account cannot be valued.")
        morning = next((record for record in reversed(self.tx.all("LOOP_VALUE"))
                        if record["value"] is not None), None)
        if morning is None:
            return False, False
        keys = {level: f"loop:{_day(morning)}:limit:{level}" for level in LIMITS}
        if value is not None:
            loss = day_loss(Decimal(morning["value"]), value)
            for level, share in LIMITS.items():
                if loss >= share:
                    self.tx.put("LOOP_LIMIT", keys[level],
                                {"level": level, "loss": loss, "at": self.hour}, self.now)
        if self.tx.get(keys[max(LIMITS)]):
            for bought, _ in self._open():
                self._sell(bought, f"The account lost {DAY_CLOSE_IDEAS:.0%} or more since the "
                                   "morning run, so every idea is closed.")
        return value is not None, any(self.tx.get(key) for key in keys.values())

    def _count(self, scope, field) -> list[tuple[Decimal, Decimal]]:
        """What one count of losses covers: the gain and the value of the account, hour by hour.
        It begins with the last hour before the owner's restart, or with the very start. An hour in
        which either was unknown is left out."""
        restarted = restarted_at(self.tx, scope)
        points = [(ZERO, self.book.start_cash)]
        for record in self.hours:
            if None in (record[field], record["value"]):
                continue
            point = (Decimal(record[field]), Decimal(record["value"]))
            before = restarted is not None and record["_at"] <= restarted
            points = [point] if before else [*points, point]
        return points

    def _steady_protection(self):
        gain = self.book.gain("steady", self.prices.worth, None)
        if gain is not None:
            points = self._count("steady", "steady_gain")
            start, (best, value) = points[0][0], max(points, key=lambda point: point[0])
            fall = steady_fall([best - start, gain - start], value)
            if fall >= STEADY_STOP:
                add_pause(self.tx, "steady", f"It fell {fall:.1%} of the account from its best "
                                             "point.", self.now)
        paused = pauses(self.tx).get("steady")
        for coin, qty in self.book.held("steady").items() if paused else ():
            price = self._price_to_sell(coin)
            if price:  # Its id differs from the morning trade's, which can be on the same day.
                self._record(self.book.sell(
                    "steady", coin, qty, price, _cost(self.sheet, coin), self.hour, None,
                    f"The steady part is paused. {paused}",
                    fill_id=f"{_hour_name(self.hour)}:steady:{coin}"))

    def _learning_protection(self):
        gain = self.book.gain("ideas", self.prices.worth, None)
        if gain is not None:
            start, value = self._count("ideas", "ideas_gain")[0]
            loss = learning_loss(gain - start, value)
            if loss >= LEARNING_STOP:
                add_pause(self.tx, "ideas", f"The ideas lost {loss:.1%} of the account since they "
                                            "began or were last restarted.", self.now)

    def _losing_types(self):
        """An idea that was brought back has a result already, from its first decision."""
        back_again = {idea_id for idea_id, each in self.decided.items() if each.back_again}
        counted = [record for record in self.tx.all("LOOP_FOLLOWED")
                   if record["result"] is not None and record["idea_id"] not in back_again]
        for kind in IDEA_TYPES:
            restarted = restarted_at(self.tx, f"type:{kind}")
            own = [record for record in counted if record["kind"] == kind
                   and (restarted is None or record["_at"] > restarted)]
            if not own or self.hours and own[-1]["_at"] < self.hours[-1]["_at"]:
                continue  # Nothing new since the last hour, so the answer is the same.
            results = [record["result"] for record in own]
            if losing_type(results, f"type:{kind}"):
                add_pause(self.tx, f"type:{kind}",
                          f"Its {len(results)} finished ideas lost {-fmean(results):.2f} for "
                          "every 1.00 at risk on average, after costs. It can still be bad luck: "
                          "over time, this rule also stops about 1 in 5 types that would break "
                          "even.", self.now)

    # --- New ideas ------------------------------------------------------------------------------

    def _buy(self, loss_known, limited):
        """Buy the approved ideas that pass every gate at this hour's price, the best first. The
        others wait for the next hour, for as long as their approval lasts.

        What can allow a purchase counts only if it was there when the hour began: a yes from the
        owner, or the mistake test. The price is from that moment. What forbids one counts at once.
        """
        ready = []
        for idea_id, each in self._approved():
            coin = each.idea.coin
            if each.at >= self.hour:
                self.waiting[idea_id] = "It was approved after this hour began."
            elif ended := self._approval_ended(each):
                last = self.left.get(idea_id)
                self.problems.append(f"{coin} was approved and was not bought. {ended}"
                                     + (f" The last reason: {last}" if last else ""))
            elif not loss_known:
                self.waiting[idea_id] = "Today's loss cannot be worked out, so nothing is bought."
            elif self.prices.now(coin) is None:
                self.waiting[idea_id] = "There is no price for this hour."
            else:
                ready.append(each)
        if not ready:
            return
        value, before = self.book.value(self.prices.worth), _AtTheStart(self.tx, self.hour)
        versions = {record["seat"]: record["version"] for record in before.all("LOOP_SEAT")}
        tested, grown = judges_passed(before, versions), is_grown(before)
        paused = {kind: money_problem(self.tx, kind) or money_problem(before, kind)
                  for kind in {each.idea.kind for each in ready}}
        verdicts = {each.idea.idea_id: _verdicts(self.tx, each.idea.idea_id) for each in ready}

        def gain(each):
            chance = min((verdict.chance for verdict in verdicts[each.idea.idea_id].values()),
                         default=0)
            return expected_gain(chance, self.prices.now(each.idea.coin), each.idea.target,
                                 each.idea.exit_price)

        for each in sorted(ready, key=gain, reverse=True):
            idea = each.idea
            price, cost = self.prices.now(idea.coin), _cost(self.sheet, idea.coin)
            gates = check_gates(idea, GateInputs(
                now=self.hour, price=price, facts=self.sheet, verdicts=verdicts[idea.idea_id],
                judges_passed=tested, paused=paused[idea.kind], day_limit=limited,
                open_coins=frozenset(self.book.held("ideas"))))
            stopped = [gate.reason for gate in gates if not gate.ok]
            if stopped:
                self.waiting[idea.idea_id] = " ".join(stopped)
                continue
            dollars = idea_dollars(value, price, idea.exit_price, cost, grown)
            if not _affordable(self.book, dollars, cost):
                self.waiting[idea.idea_id] = _no_cash(idea.coin)
                continue
            self._record(self.book.buy("ideas", idea.coin, dollars, price, cost, self.hour,
                                       idea.idea_id, "Both judges said fund, and every check "
                                       "passed."))

    def _approved(self):
        """The ideas that can still be bought, or whose approval ends in this hour: those that the
        last hour left waiting, and those decided since it began. An idea with any trade is done,
        and one in Bitcoin or Ether never gets money."""
        traded = {fill.idea_id for fill in self.book.fills}
        return [(idea_id, each) for idea_id, each in self.unfinished.items()
                if each.decision["result"] == "fund" and not each.decision["steady_coin"]
                and idea_id not in traded and (idea_id in self.left or each.at >= self.last)]

    def _approval_ended(self, each) -> str | None:
        """Why an idea cannot be bought any more: it is the next morning, or its own plan is over.
        A price at the exit ends it in the same hour, also when its plan has it as bought."""
        price, status = self.prices.now(each.idea.coin), self.followed[each.idea.idea_id].status
        if self.hour >= run_time(loop_day(each.at) + DAY):
            return "The approval ended with the next morning."
        if status == "TARGET_HIT":
            return "The price reached the target first."
        if status not in ("NOT_YET", "OPEN") or price and price <= each.idea.exit_price:
            return "The price reached the exit price first."
        return None

    # --- What became of every idea --------------------------------------------------------------

    def _follow(self, each, hour) -> Followed:
        """By its own plan, whatever the money did, and at the costs of its own morning. So the
        result never changes."""
        sheet = self.tx.get(f"loop:{each.idea.day}:facts")
        return follow(each.idea, each.at, self.prices.bars[each.idea.coin],
                      _cost(sheet, each.idea.coin), hour)

    def _waits(self):
        """What the judges were waiting for, once all of it has come true."""
        for idea_id, each in self.on_hold.items():
            waits = [verdict.wait for verdict in _verdicts(self.tx, idea_id).values()
                     if answer(verdict) == "wait"]
            if waits and all(wait_met(wait, each.at, self.prices.bars[each.idea.coin], self.hour)
                             for wait in waits):
                # The candle that met it ended now: at 07:00 it still belongs to the day before.
                self.tx.put("LOOP_WAIT_MET", f"loop:idea:{idea_id}:wait-met", {
                    "idea_id": idea_id, "day": loop_day(self.hour - HOUR), "waits": waits},
                    self.now)

    def _results(self):
        for idea_id, found in self.followed.items():
            each = self.unfinished[idea_id]
            if found.status in ("NOT_YET", "OPEN"):
                continue
            if not self.prices.bars[each.idea.coin]:
                found = Followed("UNKNOWN")  # Without a listing its whole past is gone as well.
            late = self._late_candles(each)
            if found.status == "NEVER_BOUGHT":
                late.append(self.hour - HOUR)
            if any(self._follow(each, hour) != found for hour in late):
                continue  # It ended after that hour, so the candle can still change the end.
            self.tx.put("LOOP_FOLLOWED", f"loop:idea:{idea_id}:followed", {
                "idea_id": idea_id, "coin": each.idea.coin, "kind": each.idea.kind,
                "status": found.status, "bought_at": found.bought_at,
                "bought_price": _text(found.bought_price), "closed_at": found.closed_at,
                "closed_price": _text(found.closed_price), "result": found.result}, self.now)

    def _late_candles(self, each) -> list[datetime]:
        """The hours since the decision whose finished candle is still to come: each had a price
        when it was checked. After a day a candle is not waited for any more."""
        there = {bar.start for bar in self.prices.bars[each.idea.coin]}
        priced = [datetime.fromisoformat(record["hour"]) for record in self.hours
                  if each.idea.coin not in record["no_price"]]
        return [hour for hour in priced
                if max(each.at, self.hour - DAY) < hour and hour not in there]


def _verdicts(tx, idea_id) -> dict[str, Verdict]:
    records = {seat: tx.get(f"loop:idea:{idea_id}:judge:{seat}") for seat in JUDGES}
    return {seat: Verdict(
        seat=seat, answer=record["answer"], chance=record["chance"],
        errors=tuple(record["errors"]), missing_evidence=record["missing_evidence"],
        questions=record["questions"], reasons=record["reasons"], wait=record["wait"])
        for seat, record in records.items() if record}


# --- The steady part ------------------------------------------------------------------------------


def trade_steady(store, market: Market, day: date, now: datetime) -> dict:
    """Bring the steady part to the sizes that the sheet of ``day`` asks for, once per day, and
    return the ``LOOP_STEADY`` fields. It trades at the start of the hour that ``now`` falls in, so
    the caller waits until that hour's candles are published: a coin without a price is left alone
    for the whole day. ``skipped`` says what was not traded and why."""
    key, hour = f"loop:{day}:steady", hour_floor(now)
    done = store.get(key)
    if done is None:
        prices = _Prices(market, dict.fromkeys((*STEADY_COINS, *_coins(book(store))), hour), hour)
        with store.transaction() as tx:
            if tx.get(key) is None:
                tx.put("LOOP_STEADY", key, _steady_trades(tx, prices, day, now), now)
            done = tx.get(key)
    return _fields(done)


def _steady_trades(tx, prices, day, now) -> dict:
    sheet, owned = tx.get(f"loop:{day}:facts"), book(tx)
    if sheet is None:
        raise ValueError(f"There is no morning sheet for {day}")
    readings = {coin: sheet["coins"][coin]["reading"] for coin in STEADY_COINS}
    goal, traded = targets(readings), {}
    skipped = _left_alone(tx, owned, prices, goal)
    able = {coin: share for coin, share in goal.items() if coin not in skipped}
    held = owned.held("steady")
    wanted = trades(able, {coin: held.get(coin, ZERO) * prices.now(coin) for coin in able},
                    owned.value(prices.worth)) if able else {}
    for coin, dollars in sorted(wanted.items(), key=lambda item: item[1]):  # Sales come first.
        price, cost = prices.now(coin), _cost(sheet, coin)
        about = (prices.hour, None, f"The trend reading of {coin} is {readings[coin]:.0%}, so the "
                 f"steady part holds {goal[coin]:.1%} of the account in it.")
        fill_id = f"{day}:steady:{coin}"
        if dollars < 0:  # With a target of zero, all of it. A quotient could round to more.
            qty = -dollars / price if goal[coin] else held[coin]
            fill = owned.sell("steady", coin, qty, price, cost, *about, fill_id=fill_id)
        elif _affordable(owned, dollars, cost):
            fill = owned.buy("steady", coin, dollars, price, cost, *about, fill_id=fill_id)
        else:
            skipped[coin] = _no_cash(coin)
            continue
        _put_fill(tx, fill, now)
        traded[coin] = _text(dollars)
    return {"readings": readings,
            "targets": {coin: _text(share) for coin, share in goal.items()}, "traded": traded,
            "skipped": " ".join(dict.fromkeys(skipped.values())) or None}


def _left_alone(tx, owned, prices, goal) -> dict[str, str]:
    """The steady coins that cannot be traded now, each with the reason."""
    paused = pauses(tx).get("steady")
    if paused:
        return dict.fromkeys(goal, f"The steady part is paused. {paused}")
    if owned.value(prices.worth) is None:
        return dict.fromkeys(goal, "The account cannot be valued, because a coin it holds had no "
                                   "price in the last 24 hours.")
    reasons = {}
    for coin, share in goal.items():
        if share is None:
            reasons[coin] = f"{coin} has no trend reading this morning, so it was left alone."
        elif prices.now(coin) is None:
            reasons[coin] = f"{coin} has no price this hour, so it was left alone."
    return reasons


# --- Small helpers --------------------------------------------------------------------------------


def _put_fill(tx, fill, now):
    tx.put("LOOP_FILL", f"loop:fill:{fill.fill_id}", to_record(fill), now)


def _affordable(owned, dollars, cost) -> bool:
    return 0 < dollars * (1 + cost) <= owned.cash


def _no_cash(coin):
    return f"There was not enough cash to buy {coin}."


def _cost(sheet: dict | None, coin) -> Decimal:
    """The cost of one trade by the coin's volume on this sheet. Unknown: the highest."""
    return side_cost(sheet["coins"][coin]["dvol30"] if sheet else None)


def _hour_name(hour: datetime) -> str:
    return f"{hour:%Y-%m-%dT%H}"


def _day(record: dict) -> date:
    """The loop day in a record's key, ``loop:<day>:...``."""
    return date.fromisoformat(record["_key"].split(":")[1])


def _fields(record: dict) -> dict:
    return {name: value for name, value in record.items() if not name.startswith("_")}


def _text(amount: Decimal | None) -> str | None:
    """Every digit, and never "1.2E-7"."""
    return None if amount is None else format(amount, "f")
