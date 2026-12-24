"""The simulated account: dollars, holdings and trading costs, worked out from its fills.

A ``Book`` is rebuilt from the recorded fills whenever it is needed. ``buy`` and ``sell`` change
the book and return the fill for the caller to record. Anything impossible (selling more than is
held, spending more than there is, the same fill twice) raises and leaves the book as it was.
"""

from datetime import datetime
from decimal import Decimal

from catalyst_lab.loop.days import loop_day
from catalyst_lab.loop.model import Fill
from catalyst_lab.loop.rules import FEE, SPREADS

ZERO = Decimal(0)
PARTS = ("steady", "ideas")


def side_cost(dvol30: float | None) -> Decimal:
    """The cost of one trade as a share of its size: the fee plus the spread for a coin with this
    30-day median dollar volume. An unknown volume pays the widest spread."""
    if dvol30 is not None:
        for least, spread in SPREADS:
            if dvol30 >= least:
                return FEE + spread
    return FEE + SPREADS[-1][1]


class Book:
    def __init__(self, start_cash: Decimal):
        self.start_cash = self.cash = start_cash
        self.fills: list[Fill] = []
        self._held = {part: {} for part in PARTS}
        self._open = {}  # idea_id -> the fill that bought it

    @classmethod
    def from_fills(cls, start_cash: Decimal, fills) -> "Book":
        """The account after ``fills``, which come in the order they were recorded."""
        book = cls(start_cash)
        for fill in fills:
            book._apply(fill)
        return book

    # --- What it holds ------------------------------------------------------------------------
    def held(self, part: str) -> dict[str, Decimal]:
        """Quantity per coin. Coins that were sold out are left out."""
        return dict(self._held[part])

    def open_ideas(self) -> dict[str, Fill]:
        """Bought and not yet sold: idea id -> the fill that bought it."""
        return dict(self._open)

    def value(self, prices: dict[str, Decimal | None]) -> Decimal | None:
        """Cash plus holdings, or None when a held coin has no price."""
        worth = [_worth(held, prices) for held in self._held.values()]
        return None if None in worth else self.cash + sum(worth)

    def gain(self, part: str, prices: dict[str, Decimal | None], since: datetime | None,
             prices_then: dict[str, Decimal | None] | None = None) -> Decimal | None:
        """Dollars one part made after ``since`` (None: from the start), sold or not, after costs.

        That is what it holds now, plus its sales and minus its buys and costs after ``since``,
        minus what it held at ``since``. Fills at ``since`` itself count as before it.
        ``prices_then`` are the prices at ``since``; they are needed only for coins this part held
        at that moment. None when a price that is needed is missing.
        """
        after, worth_then = self.fills, ZERO
        if since is not None:
            before = Book.from_fills(self.start_cash, [f for f in self.fills if f.at <= since])
            after = [f for f in self.fills if f.at > since]
            worth_then = _worth(before.held(part), prices_then or {})
        worth_now = _worth(self._held[part], prices)
        if worth_now is None or worth_then is None:
            return None
        return worth_now - worth_then + sum(_cash(f) for f in after if f.part == part)

    # --- Trading ------------------------------------------------------------------------------
    def buy(self, part, coin, dollars, price, cost_rate, at, idea_id, reason,
            *, fill_id=None) -> Fill:
        """Spend ``dollars`` on ``coin``. The cost comes on top, from cash."""
        if dollars <= 0 or price <= 0:
            raise ValueError("A buy needs dollars and a price above zero")
        return self._trade(part, coin, "buy", dollars / price, price, dollars * cost_rate, at,
                           idea_id, reason, fill_id)

    def sell(self, part, coin, qty, price, cost_rate, at, idea_id, reason,
             *, fill_id=None) -> Fill:
        """Sell ``qty`` of ``coin``. An idea is always sold whole."""
        if qty <= 0 or price <= 0:
            raise ValueError("A sale needs a quantity and a price above zero")
        return self._trade(part, coin, "sell", qty, price, qty * price * cost_rate, at, idea_id,
                           reason, fill_id)

    def write_off(self, idea_id, at, reason) -> Fill:
        """Close an open idea at a price of zero and without a cost: its coin cannot be sold any
        more. ``sell`` refuses that price, so a price that is missing can never pass for one."""
        bought = self._open.get(idea_id)
        if bought is None:
            raise ValueError(f"{idea_id} is not open")
        return self._trade("ideas", bought.coin, "sell", bought.qty, ZERO, ZERO, at, idea_id,
                           reason, None)

    def _trade(self, part, coin, side, qty, price, cost, at, idea_id, reason, fill_id):
        """A fill is named after what caused it: ``<idea>:buy``, ``<idea>:sell`` or
        ``<loop day>:steady:<coin>``. A second steady fill in one loop day (a protection sale
        after the morning's trade) needs a ``fill_id`` of its own."""
        if fill_id is None:
            fill_id = f"{idea_id}:{side}" if part == "ideas" else f"{loop_day(at)}:{part}:{coin}"
        fill = Fill(fill_id, part, coin, side, qty, price, cost, at, idea_id, reason)
        self._apply(fill)
        return fill

    def _apply(self, fill):
        held = self._held[fill.part]
        have = held.get(fill.coin, ZERO)
        left = have + fill.qty if fill.side == "buy" else have - fill.qty
        cash = self.cash + _cash(fill)
        if any(fill.fill_id == other.fill_id for other in self.fills):
            raise ValueError(f"{fill.fill_id} is already in the book")
        if left < 0:
            raise ValueError(f"{fill.fill_id}: cannot sell more {fill.coin} than is held")
        if cash < 0:
            raise ValueError(f"{fill.fill_id}: not enough cash")
        if fill.part == "ideas":
            self._apply_idea(fill)
        self.cash = cash
        self.fills.append(fill)
        if left:
            held[fill.coin] = left
        else:
            held.pop(fill.coin, None)

    def _apply_idea(self, fill):
        if fill.idea_id is None:
            raise ValueError(f"{fill.fill_id}: which idea is this for?")
        if fill.side == "buy":
            self._open[fill.idea_id] = fill
            return
        bought = self._open.get(fill.idea_id)
        if bought is None or (bought.coin, bought.qty) != (fill.coin, fill.qty):
            raise ValueError(f"{fill.fill_id}: an idea is sold whole, once, after it was bought")
        del self._open[fill.idea_id]


def _cash(fill):
    """What a fill does to cash."""
    size = fill.qty * fill.price
    return (-size if fill.side == "buy" else size) - fill.cost


def _worth(held, prices):
    worth = ZERO
    for coin, qty in held.items():
        price = prices.get(coin)
        if price is None:
            return None
        worth += qty * price
    return worth
