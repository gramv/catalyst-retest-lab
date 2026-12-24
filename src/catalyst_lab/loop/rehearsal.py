"""Made-up AI answers for rehearsals and tests: no network, no key and no cost.

Every answer is built from what the request itself holds, so it passes the same checks as a real
one. Nothing in it is an opinion: chance picks the coins and the answers. The same request always
gets the same answer, so a rehearsal can be repeated.
"""

import json
import random
import re
from decimal import Decimal

from catalyst_lab.loop.gates import JUDGES, QUESTIONS
from catalyst_lab.loop.lessons import FEATURES, PARTS, SAYS
from catalyst_lab.loop.practice import mistakes
from catalyst_lab.loop.rules import AHEAD_DAYS, COINS, IDEA_TYPES, STEADY_COINS
from catalyst_lab.loop.seats import Page, SeatReply, SeatRequest

BLOCK = re.compile(r"<data>\n(.*?)\n</data>", re.DOTALL)
UNLOCK_DAY = re.compile(r"next (\d{4}-\d{2}-\d{2})")
HOLD_DAYS = AHEAD_DAYS - 1  # Every release on the sheet then falls inside the holding time.
LEAST_SHOWN = Decimal("0.10")  # Percent, or millions of dollars.
NEEDED = ("price", "vol90", "dvol30", "high20", "reading")  # The numbers a made-up idea uses.


def made_up(request: SeatRequest) -> dict | SeatReply:
    """An answer to any request of the loop. It fits ``seats.ScriptedSeat`` and, as the client of
    the provider "scripted", ``seats.make_seats``."""
    data, rng = data_of(request), random.Random(request.call)
    if request.seat in JUDGES:
        return verdict(data, rng)
    if request.seat == "writer":
        offered = re.search(r"Choose one of these coins: (.*)\.", request.prompt)[1]
        return draft(data["facts"], rng, offered.split(", "))
    step = request.call.split(":")[1]
    return {"news": _news, "forecast": _forecast, "memo": _memo, "weekly": _lessons}[step](
        request.call[:10], data, rng)


def data_of(request: SeatRequest) -> dict:
    """The facts, the packet or the week that the request holds. Lessons, and an earlier answer
    that went back, come after it."""
    return json.loads(BLOCK.search(request.prompt)[1])


def _news(day, data, rng):
    url, coin = f"https://example.org/made-up/{day}", rng.choice(COINS)
    items = [{"what": f"Made up: the developers of {coin} moved their next vote by a day.",
              "coins": [coin], "when": day, "url": url}]
    return SeatReply({"items": items}, "made-up", "made-up", (Page(url, "Made up", None),), {},
                     Decimal(0))


def _forecast(day, data, rng):
    def chance():
        return round(min(max(rng.gauss(0.5, 0.05), 0.3), 0.7), 3)

    ideas = []
    for idea in data["open_ideas"]:
        broken = rng.random() < 0.03
        ideas.append({"idea_id": idea["idea_id"], "broken": broken, "url": None,
                      "condition": idea["breaks_if"][0] if broken else None,
                      "fact": "market.btc_reading" if broken else None})
    return {"market_view": "Made up: a market like any other.", "cash_better": rng.random() < 0.5,
            "what_changed": "Made up: nothing that matters.",
            "forecasts": [{"coin": coin, "p7": chance(), "p1": chance()} for coin in COINS],
            "open_ideas": ideas}


def _memo(day, data, rng):
    back = [earlier["draft"]["coin"] for earlier in data["may_come_back"]]
    fresh = [coin for coin in COINS if coin not in (*STEADY_COINS, *back, *data["open_coins"])]
    wanted = [[coin] for coin in back] + [fresh] * rng.choice((0, 1, 1, 2))
    ideas = []
    for coins in wanted:
        left = [coin for coin in coins if coin not in {idea["coin"] for idea in ideas}]
        idea = draft(data["facts"], rng, left)
        ideas += [idea] if idea else []
    return {"view": "Made up: some coins are worth a try and most are not.", "ideas": ideas[:3],
            "no_trade_reason": None if ideas else "Made up: nothing is clearly mispriced."}


def _lessons(day, data, rng):
    return {"lessons": [{"feature": rng.choice(FEATURES), "part": rng.choice(PARTS),
                         "says": rng.choice(SAYS), "why": "Made up: chance picked this one."}
                        for _ in range(rng.choice((0, 1, 2)))]}


def draft(facts: dict, rng: random.Random, coins, **changes) -> dict | None:
    """A complete idea in one of ``coins``, with every number from the sheet in the request. It
    also holds what a practice memo needs. None when the sheet knows too little about them."""
    rows = _rows(facts)
    able = [coin for coin in coins if _is_usable(rows[coin])]
    if not able:
        return None
    coin = rng.choice(able)
    row, price = rows[coin], Decimal(rows[coin]["price"])
    figures = [
        _figure("jumps", f"{coin}, one ordinary day's move", row["vol90"], f"coins.{coin}.vol90"),
        _figure("volume", f"{coin}, trading a day", f"${row['dvol30']} million",
                f"coins.{coin}.dvol30"),
        _figure("high", f"{coin}, share of its recent high", row["high20"],
                f"coins.{coin}.high20"),
        _figure("trend", f"{coin}, trend reading", row["reading"], f"coins.{coin}.reading")]
    expected = "The market expects more of the same, with the close at [[high]] of its recent high."
    releases = [line.split(" ", 1) for line in facts["calendar"]["next_14_days"]]
    other = next((name for name in COINS if UNLOCK_DAY.search(rows[name]["unlock"])), None)
    if not releases and other:  # A practice memo needs one date from the sheet.
        expected += f" The next large unlock of {other} comes on [[unlock]]."
        figures.append(_figure("unlock", f"{other}, next large unlock",
                               UNLOCK_DAY.search(rows[other]["unlock"])[1],
                               f"coins.{other}.unlock.next_large"))
    return {
        "coin": coin, "kind": rng.choice(IDEA_TYPES),
        "view": f"Made up: {coin} is worth more than it costs.",
        "why_wrong": "Sellers seem tired: [[volume]] change hands a day, and one ordinary day's "
                     "move is [[jumps]].",
        "expected": expected,
        "contrary": {"claim": "The trend says little for it: [[trend]] of its checks say yes.",
                     "fact": f"coins.{coin}.reading", "url": None},
        "breaks_if": ["The Bitcoin reading falls to 0%."],
        "entry_max": _times(price, "1.02"), "exit_price": _times(price, "0.9"),
        "target": _times(price, "1.25"), "hold_days": HOLD_DAYS,
        "round_trip_cost": float(2 * _share(row["side_cost"])), "chance": 0.4,
        "event_plan": [{"event": what.split(": ", 1)[1], "date": day, "outcomes": [
            {"outcome": "Better than expected", "plan": "Keep to the exit and the target."},
            {"outcome": "Worse than expected", "plan": "Keep to the exit and the target."}]}
            for day, what in releases] or None,
        "figures": figures, **changes}


def verdict(packet: dict, rng: random.Random) -> dict:
    """A judge that reports every planted error and nothing else."""
    errors = [{**found, "explanation": "Made up: this does not agree with the sheet."}
              for found in mistakes(packet)]
    said = "reject" if errors else rng.choice(("fund", "fund", "wait", "reject"))
    price = Decimal(packet["facts"]["coins"][packet["memo"]["coin"]]["price"])
    return {"errors": errors, "missing_evidence": "Made up: nothing that matters.",
            "questions": dict.fromkeys(QUESTIONS, False), "answer": said,
            "reasons": "Made up: chance picked this answer.", "chance": 0.5,
            "wait": {"kind": "at_or_below", "value": _times(price, "0.98")}
            if said == "wait" else None}


def _rows(facts) -> dict[str, dict[str, str]]:
    names = facts["columns"].split(" | ")
    rows = [dict(zip(names, line.split(" | "), strict=True)) for line in facts["coins"]]
    return {row["coin"]: row for row in rows}


def _is_usable(row) -> bool:
    """Every number is known, and has two digits or more as the sheet shows it."""
    return "unknown" not in [row[name] for name in NEEDED] and not UNLOCK_DAY.search(
        row["unlock"]) and min(_share(row["vol90"]) * 100, Decimal(row["dvol30"])) >= LEAST_SHOWN


def _figure(name, label, value, fact):
    return {"id": name, "label": label, "value": value, "fact": fact, "url": None}


def _share(percent) -> Decimal:
    return Decimal(percent.rstrip("%")) / 100


def _times(price, factor) -> str:
    """Six digits are enough for a made-up price, and never "1.2E-7"."""
    return format(Decimal(f"{price * Decimal(factor):.6g}"), "f")
