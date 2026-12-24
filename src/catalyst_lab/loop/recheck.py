"""The separate calculation, and the ten-day test (design section 10, step 1).

``recheck`` works out from prices and the written rules what the loop recorded, and names every
difference. It is written from the design and shares no code with the modules it checks, so that
one misreading cannot hide in both. ``acceptance`` says what the records of ten days prove.

A candle that was there then and is gone now is not a difference. Stored 08:00 prices are compared
with the market where both have one, and every grade is made from the stored ones. A coin that
trades rarely often has no price yet when an hour is checked, and gets one later in that hour. A
finished candle can come late as well. The record of the hour lists the coins of both kinds.

The loop tells a difference on one day only, and knows it by its words. So a difference is always
worded the same, and belongs to the one moment at which something went wrong.
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from itertools import pairwise, product
from statistics import mean, median

from catalyst_lab.loop.days import (
    HOUR,
    NEW_YORK,
    due_hours,
    first_day,
    hour_floor,
    loop_day,
    reference_time,
    run_time,
)
from catalyst_lab.loop.lessons import FEATURES, WORDS, from_record, is_active, shown
from catalyst_lab.loop.model import Followed
from catalyst_lab.loop.rules import (
    AVERAGES,
    CLEAN_DAYS,
    CLEAN_UNTOUCHED,
    FEE,
    GROWN_TIMES,
    HORIZONS,
    HOUR_GRACE_MINUTES,
    IDEA_RISK,
    IDEA_SIZE,
    LOOKBACKS,
    LOST_AFTER_DAYS,
    MEMO_WEEKDAY,
    QUOTED_WORDS,
    SALE_WAIT_HOURS,
    SPREADS,
    STEADY_COINS,
    STEADY_FULL,
    STEADY_MIN_TRADE,
)

DAY = timedelta(days=1)
PARTS = ("steady", "ideas")
JUDGES = ("judge_lead", "judge_second")
# How far two right answers may lie apart.
ROUNDING = 1e-6  # For shares, scores and results.
CENT = D("0.01")
# Of the account. The rules do not say which of the trades in one hour is sized first, and each
# one lowers the account by its costs.
SIZE_SLACK = D("0.0001")
LEDGER_GAP = timedelta(seconds=60)  # Between the loop's own time and the ledger's.
CHECKED = ("LOOP_FACTS", "LOOP_FORECAST", "LOOP_PRICES", "LOOP_GRADE", "LOOP_MEMO", "LOOP_DECISION",
           "LOOP_FOLLOWED", "LOOP_FILL", "LOOP_HOUR", "LOOP_STEADY", "LOOP_VALUE", "LOOP_PAUSE",
           "LOOP_SEAT", "LOOP_ASK", "LOOP_ANSWER")


# --- Words ----------------------------------------------------------------------------------------


def _day(day):
    return f"{day.day} {day:%B %Y}"


def _when(at):
    local = at.astimezone(NEW_YORK)
    return f"{local:%H:%M} on {_day(local.date())}"


def _dollars(amount):
    return "unknown" if amount is None else f"{amount:,.2f}"


def _few(items, most=5):
    items = list(items)
    more = f" and {len(items) - most} more" if len(items) > most else ""
    return ", ".join(items[:most]) + more


def _told(sentences, most=3):
    more = f" And {len(sentences) - most} more." if len(sentences) > most else ""
    return " ".join(sentences[:most]) + more


# --- Reading records ------------------------------------------------------------------------------


def _key_day(record) -> date:
    return date.fromisoformat(record["_key"].split(":")[1])


def _number(text):
    return None if text is None else D(str(text))


def _time(text):
    return None if text is None else datetime.fromisoformat(text).astimezone(UTC)


def _close(one, other, slack=ROUNDING):
    if one is None or other is None:
        return one is other
    return abs(one - other) <= slack


@dataclass(frozen=True)
class _Trade:
    part: str
    coin: str
    side: str
    qty: D
    price: D
    cost: D
    at: datetime
    idea_id: str | None
    # When it was recorded: in the hour whose prices it used, and at the same moment as the record
    # of the check or of the morning trade that made it.
    seen: datetime

    @classmethod
    def read(cls, record):
        return cls(*(record[name] for name in ("part", "coin", "side")),
                   *(D(record[name]) for name in ("qty", "price", "cost")),
                   _time(record["at"]), record["idea_id"], record["_at"])

    @property
    def hour(self):
        return hour_floor(self.seen)

    @property
    def sign(self):
        return 1 if self.side == "buy" else -1

    @property
    def dollars(self):
        return self.qty * self.price

    def __str__(self):
        owner = "The steady part's" if self.part == "steady" else "The"
        what = "purchase" if self.side == "buy" else "sale"
        return f"{owner} {what} of {self.coin} at {_when(self.hour)}"


@dataclass(frozen=True)
class _Terms:
    """What an idea promised when it was written."""

    coin: str
    day: date
    entry_max: D
    exit_price: D
    target: D
    hold: timedelta
    back_again: bool

    def __str__(self):
        return f"The idea for {self.coin} of {_day(self.day)}"


class _Prices:
    """One read per coin covers the days under check. Anything older, and the hour that is still
    running, is asked for on its own."""

    def __init__(self, market, start, end):
        self._market, self._start, self._end = market, start, end
        self._read, self._alone = {}, {}

    def _bars(self, coin):
        if coin not in self._read:
            self._read[coin] = {bar.start: bar for bar in
                                self._market.hours(coin, self._start, self._end)}
        return self._read[coin]

    def open(self, coin, hour):
        if bar := self._bars(coin).get(hour):
            return bar.open
        if (coin, hour) not in self._alone:
            self._alone[coin, hour] = self._market.hour_open(coin, hour)
        return self._alone[coin, hour]

    def day_before(self, coin, hour):
        """The candles of the 24 hours before ``hour``, the latest one first."""
        bars = self._bars(coin)
        return [bars[at] for n in range(1, DAY // HOUR + 1) if (at := hour - n * HOUR) in bars]


# --- The second calculation -----------------------------------------------------------------------


def recheck(store, market, day: date) -> list[str]:
    """One plain sentence or two per difference, for what was graded, finished, traded or counted
    in the ten days up to and including ``day``. Empty when everything agrees. ``MarketDown``
    passes through."""
    if not store.all("LOOP_START"):
        return []
    second = _Second(store, market, day)
    return [*second.grades(), *second.ideas(), *second.trades(), *second.sales(),
            *second.steady(), *second.prices_counted(), *second.accounts()]


class _Second:
    def __init__(self, store, market, day):
        self.first, self.until = day - (CLEAN_DAYS - 1) * DAY, run_time(day + DAY)
        self.market = market
        self.prices = _Prices(market, run_time(self.first - max(HORIZONS) * DAY), self.until)
        self.start_cash = D(store.all("LOOP_START")[0]["start_cash"])
        # Read together: the hourly check may write while the prices are being read.
        with store.transaction() as view:
            self.records = {kind: [record for record in view.all(kind)
                                   if record["_at"] < self.until] for kind in CHECKED}
        self.sheets = self.records["LOOP_FACTS"]
        self.made = [_Trade.read(record) for record in self.records["LOOP_FILL"]]
        self.written = {idea["idea_id"]: (_key_day(record), idea)
                        for record in self.records["LOOP_MEMO"] for idea in record["ideas"]}
        self.decided = {record["idea_id"]: record for record in self.records["LOOP_DECISION"]}
        self.ran = {_time(record["hour"]) for record in self.records["LOOP_HOUR"]}
        # As coin and hour: no price yet when that hour was checked, and no finished candle of
        # that hour yet when the next one was.
        self.no_price = {(coin, _time(record["hour"])) for record in self.records["LOOP_HOUR"]
                         for coin in record["no_price"]}
        self.came_late = {(coin, _time(record["hour"]) - HOUR)
                          for record in self.records["LOOP_HOUR"] for coin in record["no_candle"]}

    def _recent(self, kind):
        return [record for record in self.records[kind] if self._is_recent(record["_at"])]

    def _is_recent(self, at):
        return loop_day(at) >= self.first

    # --- Forecast grades

    def grades(self):
        said = {(_key_day(record), record["arm"]): record["forecasts"]
                for record in self.records["LOOP_FORECAST"]}
        stored = {_key_day(record): record["prices"] for record in self.records["LOOP_PRICES"]}
        for record in self._recent("LOOP_PRICES"):
            yield from self._stored_prices(_key_day(record), record["prices"])
        for record in self._recent("LOOP_GRADE"):
            day, ahead, arm = date.fromisoformat(record["day"]), record["horizon"], record["arm"]
            scanner = "with lessons" if arm.startswith("lessons") else "without lessons"
            name = f"The {ahead}-day forecasts of {_day(day)} by the scanner {scanner}"
            start, end = stored.get(day), stored.get(day + ahead * DAY)
            if (day, arm) not in said:
                yield f"{name} were graded, but there is no stored forecast."
                continue
            if start is None or end is None:
                yield f"{name} were graded, but the 08:00 prices were not stored."
                continue
            chances = {coin: row[f"p{ahead}"] for coin, row in said[day, arm].items()}
            differences = _unlike(record, _grade(chances, start, end))
            if differences:
                yield f"{name} are graded differently. {' '.join(differences)}"

    def _stored_prices(self, day, stored):
        for coin, text in stored.items():
            price = self.prices.open(coin, reference_time(day)) if text else None
            if price is not None and price != D(text):
                yield (f"The price of {coin} at 08:00 on {_day(day)} is stored as {text}. The "
                       f"market says {price}.")

    # --- What became of an idea

    def ideas(self):
        for record in self._recent("LOOP_FOLLOWED"):
            idea_id = record["idea_id"]
            terms, decided = self._terms(idea_id), self.decided.get(idea_id)
            if terms is None or decided is None:
                yield (f"The idea {idea_id} has a result, but no complete written idea or no "
                       "decision.")
                continue
            first, expires = _approval(decided)
            theirs = Followed(record["status"], _time(record["bought_at"]),
                              _number(record["bought_price"]), _time(record["closed_at"]),
                              _number(record["closed_price"]), record["result"])
            mine = [self._follow(terms, first, expires, unseen)
                    for unseen in self._unseen(terms.coin, record["_at"])]
            if not any(self._agrees(terms, first, theirs, one) for one in mine):
                yield (f"{terms} ended differently. The record says: {_ending(theirs)}. The second "
                       f"calculation says: {_ending(mine[0])}.")

    def _unseen(self, coin, at) -> list[list[datetime]]:
        """The hours whose candles may have been missing when a result was recorded: none of them,
        or the last ones. A result waits for the candle of an hour that had a price when it was
        checked. Of any other hour nobody could know that its candle was still to come."""
        hours = sorted(hour for name, hour in self.came_late
                       if name == coin and at - DAY < hour < at
                       and (hour not in self.ran or (coin, hour) in self.no_price))
        return [hours[n:] for n in range(len(hours), -1, -1)]

    def _terms(self, idea_id):
        day, idea = self.written.get(idea_id, (None, None))
        if idea is None or idea["problems"]:
            return None
        draft = idea["draft"]
        return _Terms(draft["coin"], day, *(D(str(draft[name])) for name in
                                            ("entry_max", "exit_price", "target")),
                      draft["hold_days"] * DAY, idea["back_again"] is not None)

    def _follow(self, terms, first, expires, unseen) -> Followed:
        """Bought at the first hour that is cheap enough, before the next morning. If that first
        one is at the exit or below it, the idea was wrong before anybody bought it."""
        bars = [bar for bar in self.market.hours(terms.coin, first, expires + terms.hold)
                if bar.start not in unseen]
        buy = next((bar for bar in bars
                    if bar.start < expires and bar.open <= terms.entry_max), None)
        if buy is None or buy.open <= terms.exit_price:
            return Followed("NEVER_BOUGHT")
        time_up = buy.start + terms.hold
        for bar in bars:
            if buy.start <= bar.start < time_up and (sold := _sold_in(bar, terms)):
                return self._ended(terms, buy, bar.start, *sold)
        for hour in (time_up + n * HOUR for n in range(SALE_WAIT_HOURS)):
            if hour not in unseen and (price := self.prices.open(terms.coin, hour)) is not None:
                return self._ended(terms, buy, hour, "TIME_UP", price)
        return Followed("UNKNOWN", buy.start, buy.open)

    def _ended(self, terms, buy, hour, status, price):
        """After costs, which stay those of the sheet of the idea's own day."""
        sheet = next((one for one in self.sheets if _key_day(one) == terms.day), None)
        cost = _rate(sheet, terms.coin)
        result = (price * (1 - cost) - buy.open * (1 + cost)) / (buy.open - terms.exit_price)
        return Followed(status, buy.start, buy.open, hour, price, float(result))

    def _agrees(self, terms, first, theirs, mine):
        def gone(hour):
            return self.prices.open(terms.coin, hour) is None

        if theirs == Followed("UNKNOWN"):  # Right for a coin whose whole past is gone.
            return not self.market.hours(terms.coin, first, self.until)
        if (theirs.bought_at, theirs.bought_price) != (mine.bought_at, mine.bought_price):
            if theirs.bought_at is None:  # Perhaps for a price at the exit that is gone now.
                return any(gone(hour) and (terms.coin, hour) not in self.came_late
                           for hour in due_hours(first - HOUR, mine.bought_at - HOUR))
            return gone(theirs.bought_at)
        if (theirs.status, theirs.closed_at, theirs.closed_price) == (
                mine.status, mine.closed_at, mine.closed_price):
            # An idea that was brought back never counts, so it may be stored without a result.
            return _close(theirs.result, mine.result) or (
                theirs.result is None and terms.back_again)
        return theirs.closed_at is not None and gone(theirs.closed_at)

    # --- Trades with money

    def trades(self):
        for n, trade in enumerate(self.made):
            if not self._is_recent(trade.seen):
                continue
            costs = [trade.dollars * rate for rate in self._rates(trade)]
            if not any(_close(trade.cost, cost, CENT) for cost in costs):
                yield (f"{trade} cost {_dollars(trade.cost)} dollars. The rules give "
                       f"{_dollars(costs[0])}.")
            if trade.at != trade.hour:
                yield f"{trade} is dated {_when(trade.at)}."
            if trade.part == "steady" or trade.side == "buy":
                yield from _priced(trade, self.prices.open(trade.coin, trade.hour))
            if trade.part == "ideas" and trade.side == "buy":
                yield from self._idea_buy(n, trade)

    def _rates(self, trade):
        """The sheet of the same hour may have come just before or just after the trade."""
        before = [sheet for sheet in self.sheets if sheet["_at"] < trade.hour][-1:]
        same = [sheet for sheet in self.sheets if hour_floor(sheet["_at"]) == trade.hour]
        return [_rate(sheet, trade.coin) for sheet in (before + same) or [None]]

    def _idea_buy(self, n, trade):
        terms, decided = self._terms(trade.idea_id), self.decided.get(trade.idea_id)
        if terms is None:
            yield f"{trade} belongs to no complete written idea."
            return
        if decided is None or decided["result"] != "fund":
            yield f"{trade} was not approved. Both judges have to say fund."
            return
        first, expires = _approval(decided)
        if not first <= trade.hour < expires:
            yield (f"{trade} came at the wrong time. The idea could be bought from {_when(first)} "
                   f"until {_when(expires)}.")
            return
        if self._plan_was_over(terms, first, trade.hour):
            yield f"{trade} came too late: the idea's own plan had ended before."
        if not terms.exit_price < trade.price <= terms.entry_max:
            yield (f"{trade} was made at {trade.price}. The idea allows a price above "
                   f"{terms.exit_price} and up to {terms.entry_max}.")
            return
        rate, out = trade.cost / trade.dollars, terms.exit_price / trade.price
        lost = (1 + rate) - out * (1 - rate)  # Of each dollar, when it is sold at the exit.
        times = GROWN_TIMES if self._grown(trade.seen) else 1
        share = times * min(IDEA_SIZE, IDEA_RISK / lost)
        values = self._values(self.made[:n], trade.hour)
        if values and not any(_close(trade.dollars, share * value, SIZE_SLACK * value)
                              for value in values):
            yield (f"{trade} was for {_dollars(trade.dollars)} dollars. The size rule gives "
                   f"{_dollars(share * values[0])}.")

    def _plan_was_over(self, terms, first, hour):
        """Had the idea reached its exit or its target already, as the candles showed that were
        there in time? The money may start later than the plan, but not after its end."""
        bars = [bar for bar in self.market.hours(terms.coin, first, hour)
                if bar.start < hour - HOUR or (terms.coin, bar.start) not in self.came_late]
        cheap = next((bar.start for bar in bars if bar.open <= terms.entry_max), hour)
        return any(bar.start >= cheap and _sold_in(bar, terms) for bar in bars)

    def _grown(self, at):
        """Had the owner said yes to larger ideas, for the scanner in charge at that moment? A new
        version starts at the normal size, and so does the scanner with lessons when it takes
        over, which is the morning after the yes."""
        versions = [record["n"] for record in self.records["LOOP_SEAT"]
                    if record["seat"] == "scanner" and record["_at"] <= at]
        if not versions:
            return False
        change, lessons = {"scanner": versions[-1]}, f"lessons-{versions[-1]}"
        if any(loop_day(yes) < loop_day(at)
               for yes in self._yeses("lessons_take_over", {"arm": lessons})):
            change["arm"] = lessons
        return any(yes <= at for yes in self._yeses("grow", change))

    def _yeses(self, what, detail) -> list[datetime]:
        """When the owner said yes to exactly this change."""
        asked = {record["ask_id"] for record in self.records["LOOP_ASK"]
                 if (record["what"], record["detail"]) == (what, detail)}
        return [answer["_at"] for answer in self.records["LOOP_ANSWER"]
                if answer["yes"] and answer["ask_id"] in asked]

    def sales(self):
        """Every idea bought with money is sold when its written plan ends it, or earlier. All of
        that plan counts from the purchase, which can come later than the one that is graded."""
        for n, buy in enumerate(self.made):
            if buy.part != "ideas" or buy.side != "buy":
                continue
            sale = next((trade for trade in self.made[n:] if trade.side == "sell"
                         and trade.idea_id == buy.idea_id), None)
            terms = self._terms(buy.idea_id)
            if terms is None or sale and not self._is_recent(sale.seen):
                continue
            hours = {hour for hour in self.ran
                     if hour > buy.hour and (not sale or hour < sale.hour)}
            hours = sorted(hours | {buy.hour} | ({sale.hour} if sale else set()))
            bars = {bar.start: bar for bar in
                    self.market.hours(buy.coin, buy.hour, hours[-1])}
            found = [*self._sale(terms, buy, sale, hours, bars)]
            if found and sale:  # Nothing says when a late candle came. It may have been after that.
                found = self._sale(terms, buy, sale, hours, {
                    at: bar for at, bar in bars.items() if (buy.coin, at) not in self.came_late})
            yield from found

    def _sale(self, terms, buy, sale, hours, bars):
        hour, price = self._plan_ends(terms, hours, bars)
        lost = self._lost_at(buy, hours, bars)
        if lost and not (hour and hour < lost):
            hour, price = lost, D(0)
        if hour and (sale is None or hour < sale.hour):
            if not (price or bars) and sale and not sale.price:
                return  # Its whole past is gone, and with it the candle that the week began with.
            if self._is_recent(hour):
                end = f"sold at {_when(hour)}, for {price} each" if price else (
                    f"counted as lost at {_when(hour)}, after {LOST_AFTER_DAYS} days without a "
                    "price")
                yield (f"The trade in {buy.coin} that was bought at {_when(buy.hour)} should have "
                       f"been {end}.")
        elif hour:
            yield from _priced(sale, price)
        elif sale and not sale.price:
            yield (f"{sale} counts it as lost. That takes {LOST_AFTER_DAYS} days in a row without "
                   "a price, and an hour in which Bitcoin has one.")
        elif sale and (sale.hour - HOUR in bars
                       or (sale.coin, sale.hour - HOUR) in self.came_late):
            # Without that candle, and without that word, an exit cannot be ruled out.
            yield from _priced(sale, self.prices.open(sale.coin, sale.hour))

    def _plan_ends(self, terms, hours, bars):
        """The first of the hours that ran, from the one it was bought in, at which the exit, the
        target or the holding time sells, and the price. An hour that follows a gap sells at its
        own price, and so does one that had to wait for a price or for a late candle, which is
        taken to be there at the next check."""
        late, due = [], False
        for before, hour in pairwise(hours):
            starts = late + due_hours(before - HOUR, hour - HOUR)
            late = [hour - HOUR] if (terms.coin, hour - HOUR) in self.came_late else []
            found = [(start, sold[1]) for start in starts if start in bars and start not in late
                     and (sold := _sold_in(bars[start], terms))]
            if found and not due and found[0][0] == before == hour - HOUR:
                return hour, found[0][1]
            due = due or bool(found) or hour >= hours[0] + terms.hold
            price = self.prices.open(terms.coin, hour)
            if due and price is not None and (terms.coin, hour) not in self.no_price:
                return hour, price
        return None, None

    def _lost_at(self, buy, hours, bars):
        """The first of the hours that ran at which the coin had been without a price for seven
        days, while Bitcoin had one. A price counts if it was seen then, at the start of an hour
        or in the finished candle of the hour before, or if it can be seen now."""
        last, candles = buy.hour, sorted(bars, reverse=True)
        for hour in hours[1:]:
            while candles and candles[-1] < hour:
                last = max(last, candles.pop())
            if (buy.coin, hour) not in self.no_price:
                last = hour
            elif (buy.coin, hour - HOUR) not in self.came_late:
                last = max(last, hour - HOUR)
            elif hour - last >= LOST_AFTER_DAYS * DAY and ("BTC", hour) not in self.no_price:
                return hour
        return None

    # --- The steady part

    def steady(self):
        by_rule = set()  # The moments of the morning trades.
        for record in self._recent("LOOP_STEADY"):
            yield from self._steady_targets(record)
            coins = record["traded"] if record["skipped"] else STEADY_COINS
            if coins:
                by_rule.add(record["_at"])
                yield from self._steady_trades(record, coins)
        stopped = [record["_at"] for record in self.records["LOOP_PAUSE"]
                   if record["scope"] == "steady"]
        for n, trade in enumerate(self.made):
            if trade.part != "steady" or trade.seen in by_rule or not self._is_recent(trade.seen):
                continue
            held = _account(self.start_cash, self.made[:n])[1]["steady", trade.coin]
            if (trade.side, trade.qty) != ("sell", held) or not any(
                    at <= trade.seen for at in stopped):
                yield (f"{trade} has no reason in the rules. Apart from its morning trade, this "
                       "part only sells everything, once its losses have stopped it.")

    def _steady_targets(self, record):
        day = _key_day(record)
        sheet = next((one for one in self.sheets if _key_day(one) == day), record)
        for coin in STEADY_COINS:
            reading = self._reading(coin, sheet["_at"].astimezone(UTC).date() - DAY)
            noted, target = record["readings"].get(coin), _number(record["targets"].get(coin))
            if None not in (reading, noted) and not _close(reading, noted):
                yield (f"The reading of {coin} on {_day(day)} is stored as {noted}. The second "
                       f"calculation gives {reading}.")
            known = noted if None in (reading, noted) else reading
            right = None if known is None else STEADY_FULL * D(str(known))
            if not _close(target, right, D(str(ROUNDING))):
                yield (f"The steady part's target for {coin} on {_day(day)} is stored as "
                       f"{_share(target)}. The second calculation gives {_share(right)}.")

    def _reading(self, coin, last):
        """Ten checks on the finished days up to ``last``. A day without a close leaves it
        unknown."""
        count = max(*AVERAGES, *LOOKBACKS) + 1
        closes = {bar.day: bar.close for bar in self.market.daily(coin, last, count)}
        if len(closes) < count:
            return None
        back = [closes[last - n * DAY] for n in range(count)]
        checks = [back[0] > mean(back[:n]) for n in AVERAGES]
        checks += [back[0] > back[n] for n in LOOKBACKS]
        return mean(map(float, checks))

    def _steady_trades(self, record, coins):
        at, hour, did = record["_at"], hour_floor(record["_at"]), defaultdict(D)
        for trade in self.made:
            if trade.part == "steady" and trade.seen == at:
                did[trade.coin] += trade.sign * trade.dollars
        before = [trade for trade in self.made if trade.seen < at
                  or trade.seen == at and trade.part != "steady"]
        values, held = self._values(before, hour), _account(self.start_cash, before)[1]
        for coin in coins:
            target, price = _number(record["targets"].get(coin)), self.prices.open(coin, hour)
            noted = _number(record["traded"].get(coin)) or D(0)
            wanted = [] if None in (target, price) else [
                (target * value - held["steady", coin] * price, value) for value in values]
            if wanted and not any(_is_steady_rule(did[coin], *each) for each in wanted):
                dollars, value = wanted[0]
                right = dollars if abs(dollars) >= STEADY_MIN_TRADE * value else D(0)
                yield (f"The steady part {_moved(did[coin])} {coin} at {_when(hour)}. By its rule "
                       f"it should have {_moved(right)} {coin}.")
            elif not _close(did[coin], noted, CENT):
                yield (f"The steady part {_moved(did[coin])} {coin} at {_when(hour)}. Its own "
                       f"record says that it {_moved(noted)} {coin}.")

    # --- The account

    def _price_sets(self, held, hour):
        """Every set of prices that these holdings may have been counted at in that hour, the
        likely one first."""
        coins = list(dict.fromkeys(coin for (_, coin), qty in held.items() if qty))
        return [dict(zip(coins, prices, strict=True)) for prices in
                product(*(self._counted_at(coin, hour) for coin in coins))]

    def _counted_at(self, coin, hour):
        """What a holding may have been counted at, never a trade: the price of the hour, or the
        last close if the coin had not traded yet in that hour. A candle that came late may have
        been missing."""
        found = [self.prices.open(coin, hour)]
        for bar in self.prices.day_before(coin, hour):
            found.append(bar.close)
            if (coin, bar.start) not in self.came_late:
                break
        return [price for price in dict.fromkeys(found) if price is not None] or [None]

    def _values(self, trades, hour):
        """What the account may have been worth. Empty when something held has no price."""
        cash, held, _ = _account(self.start_cash, trades)
        values = [_worth(cash, held, prices, PARTS) for prices in self._price_sets(held, hour)]
        return [value for value in values if value is not None]

    def prices_counted(self):
        for record in self._recent("LOOP_VALUE"):
            hour = hour_floor(record["_at"])
            for coin, price in _prices_of(record).items():
                market = self.prices.open(coin, hour) if price is not None else None
                if market is not None and price not in self._counted_at(coin, hour):
                    yield (f"The account on the morning of {_day(_key_day(record))} counts {coin} "
                           f"at {price}. The market says {market}.")

    def accounts(self):
        """The account at every look at it: each morning, and after each hourly check, which the
        loss limits go by. One wrong trade shows in every later look, so only the first wrong one
        in a row is told."""
        looks = sorted(self.records["LOOP_VALUE"] + self.records["LOOP_HOUR"],
                       key=lambda record: record["_at"])
        recent = [record for record in looks if self._is_recent(record["_at"])]
        earlier = map(self._look, reversed(looks[:len(looks) - len(recent)]))
        before = next((found for found in earlier if found is not None), "")
        for found in map(self._look, recent):
            if found and not before:
                yield found
            before = before if found is None else found

    def _look(self, record):
        """What is wrong with the account in this record, in words. None when it cannot be
        checked: an hour that could not value it says so itself, and one may have no candle now for
        something it held."""
        hour = hour_floor(record["_at"])
        if record["_key"].endswith(":value"):
            name = f"on the morning of {_day(_key_day(record))}"
            unlike = self._unlike_account(record, lambda held: [_prices_of(record)])
        elif record["value"] is None:
            return None
        else:
            name = f"after the hourly check at {_when(hour)}"
            unlike = self._unlike_account(record, lambda held: self._price_sets(held, hour))
            held = _account(self.start_cash, [t for t in self.made if t.hour <= hour])[1]
            if unlike and any(self.prices.open(coin, hour) is None
                              for (_, coin), qty in held.items() if qty):
                return None
        return f"The account {name} differs. {' '.join(unlike)}" if unlike else ""

    def _unlike_account(self, record, price_sets):
        """Nothing says whether a trade of the same hour came before or after the look at the
        account, so it may agree at any point in that hour. ``price_sets`` gives the prices to try
        for what is held."""
        hour, found = hour_floor(record["_at"]), []
        before = [trade for trade in self.made if trade.hour < hour]
        same = [trade for trade in self.made if trade.hour == hour]
        for n in range(len(same) + 1):
            cash, held, paid = _account(self.start_cash, before + same[:n])
            for prices in price_sets(held):
                unlike = _unlike_amounts(record, cash, held, paid, prices)
                if not unlike:
                    return []
                found.append(unlike)
        return min(found, key=len)


def _unlike_amounts(record, cash, held, paid, prices):
    steady, ideas = (_worth(D(0), held, prices, [part]) for part in PARTS)
    mine = {
        "value": ("The total", _worth(cash, held, prices, PARTS)), "cash": ("Cash", cash),
        "steady": ("The steady part", steady), "ideas": ("The ideas", ideas),
        "steady_gain": ("The gain of the steady part",
                        None if steady is None else steady - paid["steady"]),
        "ideas_gain": ("The gain of the ideas", None if ideas is None else ideas - paid["ideas"])}
    return [f"{name} is stored as {_dollars(_number(record[field]))} dollars and should be "
            f"{_dollars(right)}." for field, (name, right) in mine.items()
            if field in record and not _close(_number(record[field]), right, CENT)]


def _is_steady_rule(did, wanted, value):
    """The whole difference, or nothing if that is small. Right at the limit either will do."""
    slack, least = SIZE_SLACK * value, STEADY_MIN_TRADE * value
    return (abs(wanted) >= least - slack and _close(did, wanted, slack)
            or abs(wanted) <= least + slack and _close(did, 0, slack))


def _approval(decided):
    """From when and until when an idea can be bought: from the first full hour after its decision
    until the next morning."""
    return hour_floor(decided["_at"]) + HOUR, run_time(loop_day(decided["_at"]) + DAY)


def _prices_of(record):
    return {coin: _number(text) for coin, text in record["prices"].items()}


def _grade(chances, start, end):
    """Which side of the middle coin each coin ended on, against the side it was put on."""
    moves = {coin: D(end[coin]) / D(start[coin]) - 1 for coin in chances
             if start.get(coin) and end.get(coin)}
    middle, middle_chance = median(moves.values()) if moves else None, median(chances.values())
    rights = {}
    for coin, chance in chances.items():
        if coin not in moves:
            rights[coin] = None
        elif chance == middle_chance or moves[coin] == middle:
            rights[coin] = 0.5
        else:
            rights[coin] = float((chance > middle_chance) == (moves[coin] > middle))
    counted = [right for right in rights.values() if right is not None]
    return {"median": None if middle is None else float(middle), "graded": len(counted),
            "score": mean(counted) if counted else None,
            "coins": {coin: {"move": float(moves[coin]) if coin in moves else None,
                             "right": right} for coin, right in rights.items()}}


def _unlike(record, mine):
    found = [f"The {name} is stored as {_short(record[field])} and should be {_short(mine[field])}."
             for field, name in (("score", "score"), ("median", "middle move"),
                                 ("graded", "number of graded coins"))
             if not _close(record[field], mine[field])]
    coins = [coin for coin, right in mine["coins"].items()
             if any(not _close(record["coins"].get(coin, {}).get(part), right[part])
                    for part in ("move", "right"))]
    return found + ([f"Different for {_few(coins)}."] if coins else [])


def _share(target):
    return "unknown" if target is None else f"{target:.1%} of the account"


def _short(number):
    return "unknown" if number is None else f"{number:.4g}"


def _rate(sheet, coin):
    """The cost of one side of a trade. An unknown volume costs as much as a small one."""
    volume = D(str(sheet["coins"][coin]["dvol30"] or 0)) if sheet else D(0)
    return FEE + next(spread for least, spread in SPREADS if volume >= least)


def _sold_in(bar, terms):
    """How the written plan sells in this hour, if it does. The exit always comes first."""
    if bar.low <= terms.exit_price:
        return "EXIT_HIT", min(bar.open, terms.exit_price)
    if bar.high >= terms.target:
        return "TARGET_HIT", terms.target
    return None


def _ending(followed):
    if followed.status == "NEVER_BOUGHT":
        return "never bought"
    how = {"EXIT_HIT": "sold at its exit", "TARGET_HIT": "sold at its target",
           "TIME_UP": "sold when its time was up"}.get(followed.status, "no end that is known")
    words = f"bought at {_when(followed.bought_at)} for {followed.bought_price}, {how}" \
        if followed.bought_at else how
    if followed.closed_at:
        words += f" at {_when(followed.closed_at)} for {followed.closed_price}"
    return f"{words}, result {_short(followed.result)}"


def _priced(trade, right):
    if right is not None and trade.price != right:
        yield f"{trade} was made at {trade.price}. The right price is {right}."


def _moved(dollars):
    if not dollars:
        return "traded no"
    return f"{'bought' if dollars > 0 else 'sold'} {_dollars(abs(dollars))} dollars of"


def _account(cash, trades):
    """Cash, quantities by part and coin, and what each part has paid in so far."""
    held, paid = defaultdict(D), dict.fromkeys(PARTS, D(0))
    for trade in trades:
        held[trade.part, trade.coin] += trade.sign * trade.qty
        paid[trade.part] += trade.sign * trade.dollars + trade.cost
    return cash - sum(paid.values()), held, paid


def _worth(cash, held, prices, parts):
    """None when something is held that has no price."""
    owned = {key: qty for key, qty in held.items() if qty and key[0] in parts}
    if any(prices.get(coin) is None for _, coin in owned):
        return None
    return cash + sum(qty * prices[coin] for (_, coin), qty in owned.items())


# --- The ten-day test -----------------------------------------------------------------------------

STEPS = {"facts": "the morning sheet", "value": "the value of the account", "news": "the news",
         "steady": "the steady part", "prices": "the 08:00 prices", "recheck": "the separate check",
         "done": "the end of the day", "memo": "the memo", "judges": "the judges",
         "decision": "the decision", "grades": "the grades", "lessons": "the lessons",
         "weekly": "the weekly review", "practice": "the practice memos",
         "reviews": "the reviews"}
EVERY_DAY = ("facts", "value", "news", "steady", "prices", "recheck", "done")
LINES = ("untouched", "nothing_lost", "no_lesson_seen", "forecasts", "same_grades")
READ = ("LOOP_FACTS", "LOOP_VALUE", "LOOP_NEWS", "LOOP_FORECAST", "LOOP_STEADY", "LOOP_MEMO",
        "LOOP_PRICES", "LOOP_GRADE", "LOOP_RECHECK", "LOOP_DONE", "LOOP_MISSED", "LOOP_TOUCHED",
        "LOOP_HOUR", "LOOP_VERDICT", "LOOP_DECISION", "LOOP_FOLLOWED", "LOOP_FILL", "LOOP_AI",
        "LOOP_LESSON", "LOOP_PACKET", "LOOP_PRACTICE", "LOOP_STEP")


def acceptance(store, now: datetime) -> dict:
    """The five promises of step 1, one entry each in the design's order: ``untouched``,
    ``nothing_lost``, ``no_lesson_seen``, ``forecasts`` and ``same_grades``. ``ok`` is None while
    it is too early to say. The ten days are the earliest ten in a row that nothing speaks
    against, and ``first_clean_day`` is the first of them. Without such days it is None, and the
    entries are about the last ten."""
    start = store.get("loop:start")
    if start is None:
        return _too_early([], "The loop has not started yet.")
    proof = _Proof(store, now, start["rehearsal"])
    first, today = first_day(start["_at"]), loop_day(now)
    count = (today - first).days + (f"loop:{today}:done" in proof.records)
    days = [first + n * DAY for n in range(count)]
    if count < CLEAN_DAYS:
        return _too_early(proof.lines(days) if days else [],
                          f"Too early to say. {proof.in_a_row(days)} of {CLEAN_DAYS} days in a row "
                          "are done.")
    before = ""
    for n in range(count - CLEAN_DAYS + 1):
        lines = proof.lines(days[n:n + CLEAN_DAYS])
        failed = [text for ok, text in lines if ok is False]
        if not failed:
            ok, text = lines[0]
            return _found([(ok, text + before), *lines[1:]], days[n])
        before = f" Earlier days did not pass. {' '.join(failed)}"
    return _found(lines, None)


def _found(lines, first_clean_day):
    return {**{name: {"ok": ok, "text": text}
               for name, (ok, text) in zip(LINES, lines, strict=True)},
            "first_clean_day": first_clean_day}


def _too_early(lines, text):
    """Before ten days are done nothing has passed. What went wrong already is still told."""
    broken = [(None, text), *((ok, said) if ok is False else (None, text)
                              for ok, said in lines[1:])]
    return _found(broken if lines else [(None, text)] * len(LINES), None)


class _Proof:
    def __init__(self, store, now, rehearsal):
        self.now, self.rehearsal = now, rehearsal
        with store.transaction() as view:  # Read together, because the loop may be running.
            self.kinds = {kind: view.all(kind) for kind in READ}
        self.records = {record["_key"]: record for kind in READ for record in self.kinds[kind]}
        self.lessons = [(record["_at"], from_record(record), _signs(record))
                        for record in self.kinds["LOOP_LESSON"]]
        self.sheets = list(self._read_sheets())
        self.ran = {_time(record["hour"]) for record in self.kinds["LOOP_HOUR"]}
        self.touched = {_key_day(record) for record in self.kinds["LOOP_TOUCHED"]} | {
            _key_day(record) for record in self.kinds["LOOP_DONE"]
            if record["started_by"] == "person"}

    def _get(self, key):
        return self.records.get(f"loop:{key}")

    def lines(self, days) -> list[tuple[bool | None, str]]:
        return [self.untouched(days), self.nothing_lost(days), self.no_lesson_seen(days),
                self.forecasts(days), self.same_grades(days)]

    # --- At least nine finish without anyone touching them

    def _complete(self, day):
        done = self._get(f"{day}:done")
        return done is not None and done["complete"]

    def in_a_row(self, days):
        """How many of the latest days are complete, back to the last one that is not."""
        broken = [n for n, day in enumerate(days, 1) if not self._complete(day)]
        return len(days) - max(broken, default=0)

    def untouched(self, days):
        broken = [day for day in days if not self._complete(day)]
        touched = [day for day in days if day in self.touched]
        span = f"From {_day(days[0])} to {_day(days[-1])}"
        if broken:
            return False, (f"{span}, these days were not complete: {_few(map(_day, broken))}. "
                           f"Good days in a row since then: {self.in_a_row(days)}.")
        return len(touched) <= CLEAN_DAYS - CLEAN_UNTOUCHED, (
            f"{span}, every day was complete. Days on which a person started work: {len(touched)}. "
            f"Allowed: {CLEAN_DAYS - CLEAN_UNTOUCHED}.")

    # --- Stopping it halfway loses nothing and repeats nothing

    def nothing_lost(self, days):
        wrong = [*self._lost_steps(days), *self._lost_ideas(days), *self._repeats(days)]
        if wrong:
            return False, _told(wrong)
        missing = sum(len(self._due(day) - self.ran) for day in days)
        note = f" {missing} hourly checks did not run. The next one after a gap catches up." \
            if missing else ""
        return True, f"Every step of every day has its one record.{note}"

    def _lost_steps(self, days):
        arms = defaultdict(set)
        for record in self.kinds["LOOP_FORECAST"]:
            arms[record["arm"]].add(_key_day(record))
        for day in days:
            steps = EVERY_DAY + (("memo",) if day.weekday() == MEMO_WEEKDAY else ())
            lost = [STEPS[step] for step in steps if not self._get(f"{day}:{step}")]
            forecast = "a forecast"
            if not any(day in seen for seen in arms.values()):
                forecast = "the forecasts"
                lost.append(forecast)
            elif any(min(seen) < day < max(seen) and day not in seen for seen in arms.values()):
                lost.append("the forecasts of one scanner")
            missed = [record["step"] for record in self.kinds["LOOP_MISSED"]
                      if _key_day(record) == day]
            lost += [STEPS.get(step, forecast) for step in missed]
            if not self._due(day) & self.ran:
                lost.append("all hourly checks")
            if lost:
                yield f"On {_day(day)} this was lost: {', '.join(dict.fromkeys(lost))}."
            both = [step for step in missed if self._get(f"{day}:{step}")]
            if both:
                yield f"On {_day(day)} a step is recorded both as done and as missed."

    def _due(self, day):
        """The hours of that day whose check should have run by now."""
        start, now = run_time(day), self.now - timedelta(minutes=HOUR_GRACE_MINUTES)
        return {start, *due_hours(start, min(now, run_time(day + DAY) - HOUR))}

    def _lost_ideas(self, days):
        for day in days:
            memo = self._get(f"{day}:memo")
            # Those that the limit for AI spending stopped are judged the next morning.
            late = (self._get(f"{day}:judges") or {}).get("put_off", [])
            for idea in memo["ideas"] if memo else []:
                key = f"idea:{idea['idea_id']}"
                name = f"The idea for {idea['draft'].get('coin')} of {_day(day)}"
                decided = self._get(f"{key}:decision")
                if not decided:
                    if idea["idea_id"] not in late or self.now >= run_time(day + 2 * DAY):
                        yield f"{name} has no decision."
                elif decided["result"] != "not_judged" and not all(
                        self._get(f"{key}:judge:{seat}") for seat in JUDGES):
                    yield f"{name} was decided on without the answers of both judges on record."
                elif idea["judged"] and not self._get(f"{key}:packet"):
                    yield f"{name} was judged, but the judges' sheet was not kept."
                elif not idea["problems"] and not self._get(f"{key}:followed"):
                    # It can be bought until the next morning, and its last sale can wait a day.
                    # Two hours more for the hourly check that writes it down.
                    end = (run_time(loop_day(decided["_at"]) + DAY)
                           + idea["draft"]["hold_days"] * DAY
                           + (SALE_WAIT_HOURS + 2) * HOUR)
                    if self.now > end:
                        yield f"{name} is over, but its result was never recorded."

    def _repeats(self, days):
        start, end = run_time(days[0]), run_time(days[-1] + DAY)
        fills = [record for record in self.kinds["LOOP_FILL"] if start <= record["_at"] < end]
        answered = Counter(record["_key"].rsplit(":", 2)[0] for record in self.kinds["LOOP_AI"]
                           if record["_key"].endswith(":done") and start <= record["_at"] < end)
        if twice := [call for call, times in answered.items() if times > 1]:
            yield f"AI answers that were paid for twice: {len(twice)}."
        traded = Counter((record["idea_id"], record["side"], record["coin"]) for record in fills
                         if record["part"] == "ideas")
        # The steady part buys once a morning. A second sale can be its own protection.
        traded.update((loop_day(record["_at"]), "buy", record["coin"]) for record in fills
                      if record["part"] == "steady" and record["side"] == "buy")
        for (_, side, coin), times in traded.items():
            if times > 1:
                yield (f"{coin} was {'bought' if side == 'buy' else 'sold'} {times} times for one "
                       "decision.")

    # --- A phrase from the lessons never reaches a judge

    def _read_sheets(self):
        """For every sheet a judge was given: when, its name, whether it holds words from a lesson
        that existed then, and whether a lesson was active."""
        sheets = [(record["_at"], f"the idea {record['_key'].split(':')[2]}", record["packet"])
                  for record in self.kinds["LOOP_PACKET"]]
        sheets += [(record["_at"], f"practice pair {record['n']}", record[memo]["packet"])
                   for record in self.kinds["LOOP_PRACTICE"] for memo in ("a", "b")]
        for at, name, packet in sheets:
            text = " ".join(_texts(packet))
            quotes, known = _runs(text), [one for one in self.lessons if one[0] <= at]
            leaked = any(lesson.lesson_id.lower() in text.lower() or signs & quotes
                         or _whole(lesson.why, text) for _, lesson, signs in known)
            yield at, name, leaked, any(is_active(lesson, loop_day(at)) for _, lesson, _ in known)

    def no_lesson_seen(self, days):
        """Every sheet since the first of the days, to this moment. It proves something only once
        a lesson was active while a sheet was written."""
        sheets = [sheet for sheet in self.sheets if sheet[0] >= run_time(days[0])]
        leaks = [name for _, name, leaked, _ in sheets if leaked]
        tested = sum(active for *_, active in sheets)
        if leaks:
            return False, ("Words from a lesson reached the judges. The sheets are those of "
                           f"{_few(dict.fromkeys(leaks))}.")
        if not tested:
            return None, ("Too early to say. No judge's sheet has been written yet while a lesson "
                          "was active.")
        return True, (f"No judge's sheet holds words from a lesson. Sheets written while a lesson "
                      f"was active: {tested}.")

    # --- Every forecast is stored before its period starts and graded when it ends

    def _times(self, record):
        """The loop's own time and the ledger's. A rehearsal's clock is made up, so there only the
        first one says anything."""
        return [record["_at"]] if self.rehearsal else [record["_at"], record["_recorded_at"]]

    def forecasts(self, days):
        forecasts = [record for record in self.kinds["LOOP_FORECAST"]
                     if days[0] <= _key_day(record) <= days[-1]]
        wrong, waiting = [], 0
        for record in forecasts:
            day, times = _key_day(record), self._times(record)
            if max(times) >= reference_time(day):
                wrong.append(f"A forecast of {_day(day)} was stored at 08:00 or later.")
            elif max(times) - min(times) > LEDGER_GAP:
                wrong.append(f"For a forecast of {_day(day)} the ledger's own time is more than a "
                             "minute away from the loop's.")
            for ahead in HORIZONS:
                grade = self._get(f"{day}:grade:{ahead}:{record['arm']}")
                ends = day + ahead * DAY
                name = f"A {ahead}-day forecast of {_day(day)}"
                if grade is None and self.now < run_time(ends + DAY):
                    waiting += 1
                elif grade is None or not grade["graded"]:
                    wrong.append(f"{name} was not graded.")
                elif min(self._times(grade)) < reference_time(ends):
                    wrong.append(f"{name} was graded before its period ended.")
        if wrong:
            return False, _told(wrong)
        if waiting or not forecasts:
            return None, (f"Too early to say. {len(forecasts)} forecasts were stored in time, and "
                          f"{waiting} grades are still to come.")
        return True, (f"All {len(forecasts)} forecasts were stored before 08:00 and graded when "
                      "their periods ended.")

    # --- A separate calculation gives the same grades

    def same_grades(self, days):
        """The last forecasts are graded a week after the tenth day, so the check must reach that
        far. Each check looks back over ten days, so a later one covers a day without one. It says
        only what no check has said before: a difference from before these days is not told again,
        and does not count against them."""
        last = days[-1] + max(HORIZONS) * DAY
        checks = {_key_day(record): record["differences"] for record in self.kinds["LOOP_RECHECK"]}
        end = min((day for day in checks if day >= last), default=last)
        found = [day for day in checks if days[0] <= day <= end and checks[day]]
        if found:
            return False, (f"The separate calculation found differences on {_few(map(_day, found))}"
                           f". The first one: {checks[found[0]][0]}")
        reached = max(checks, default=days[0] - DAY)
        gaps = [day for day in (days[0] + n * DAY for n in range((last - days[0]).days + 1))
                if not any(day <= check < day + CLEAN_DAYS * DAY for check in checks)]
        if gaps:
            return None, (f"Too early to say. The last grades of these days come on {_day(last)}, "
                          f"and the separate calculation has reached {_day(reached)}.")
        return True, "The separate calculation gives the same grades and results every day."


def _texts(value):
    """Every piece of text in a judge's sheet, in its order."""
    if isinstance(value, dict):
        for name, inside in value.items():
            yield name
            yield from _texts(inside)
    elif isinstance(value, list):
        for inside in value:
            yield from _texts(inside)
    elif value is not None:
        yield str(value)


def _words(text):
    """Lower case, without punctuation. Every number is the same word, because a lesson's record
    changes from day to day."""
    return [re.sub(r"\d+", "#", word) for word in re.findall(r"\w+", text.lower())]


def _runs(text):
    words = _words(text)
    return {tuple(words[n:n + QUOTED_WORDS]) for n in range(len(words) - QUOTED_WORDS + 1)}


def _whole(why, text):
    """A reason too short for a run of words counts when all of it is there."""
    words = _words(why)
    return 0 < len(words) < QUOTED_WORDS and f" {' '.join(words)} " in f" {' '.join(_words(text))} "


def _signs(record):
    """The runs of words that give a lesson away: from its reason and from its line as a scanner
    sees it, with and without graded days. A feature's own name is on every sheet, so it says
    nothing."""
    lesson = from_record(record)
    lines = shown([lesson], {}) + shown([lesson], {lesson.lesson_id: [True]})
    names = set().union(*(_runs(f"by {WORDS[name]} ({name})") for name in FEATURES))
    return set().union(*map(_runs, [lesson.why, *lines])) - names
