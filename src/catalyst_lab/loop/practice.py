"""Practice memos: can a judge find a planted error, and leave a clean memo alone? (design sections
7 and 14)

An AI writes two memos from two past mornings. Code checks both against their sheets, then changes
one detail in one of them. Because it holds only what the sheet shows, a memo that nobody changed
has no error for a judge to report. What was planted is stored beside the packet, never in it.
"""

import copy
import json
import random
import re
from collections.abc import Collection
from datetime import date, timedelta
from decimal import Decimal, localcontext

from catalyst_lab.loop.desk import Desk, ask_checked
from catalyst_lab.loop.facts import fact_at
from catalyst_lab.loop.judging import (
    MARK,
    PACKET_FIELDS,
    answer,
    date_of,
    is_number,
    packet,
    price_of,
)
from catalyst_lab.loop.memo import (
    DRAFT_SCHEMA,
    IDEA_PARTS,
    OWN_LEVELS,
    SCALES,
    SMALL_ROUNDING,
    TYPED,
    VALUE,
    check_draft,
    same_value,
    to_idea,
)
from catalyst_lab.loop.model import Verdict
from catalyst_lab.loop.rules import (
    AHEAD_DAYS,
    HIGH_DAYS,
    MAX_HOLD_DAYS,
    PRACTICE_CATCHES,
    PRACTICE_FALSE_ALARMS,
    PRACTICE_PAIRS,
    RETURNS,
    STEADY_COINS,
    UNLOCK_WINDOW_DAYS,
    VOLATILITY_DAYS,
    VOLUME_DAYS,
)
from catalyst_lab.loop.scan import COLUMNS, BadAnswer, facts_data, long_date, meanings
from catalyst_lab.loop.seats import ANSWER_TOKENS, PROMPTS, SeatRequest, data_block

DAY = timedelta(days=1)
PLANTS = ("wrong_figure", "wrong_date", "missing_cost", "broken_limit", "missing_contrary")

# Builder's choices. A wrong figure is moved far enough to change the case and stays believable.
LEVELS = {name: Decimal(step) for name, step in {  # From 0 to 1, moved by this much.
    "reading": "0.3", "btc_reading": "0.3", "btc_reading_before": "0.3", "eth_reading": "0.3",
    "high20": "0.15"}.items()}
MOVES = {name: Decimal(least) for name, least in {  # Moved by half, and by this much at least.
    "ret1": "0.04", "btc_move_1d": "0.04", "ret7": "0.06", "ret28": "0.10", "ret90": "0.15",
    "vol90": "0.02", "dvol30": "0"}.items()}
CLEARLY = Decimal("0.75")  # Of that move has to be left after rounding.
DATE_MOVES = tuple(days * DAY for days in (-7, 7, 14))  # The same weekday, as a release would be.
LONG_HOLDS = tuple(MAX_HOLD_DAYS + days for days in (7, 14, 17, 32))
LEAST_FIGURES = 3  # That could go wrong, so that a judge has something to compare.
AVOID_PAIRS = 5  # The coins of this many earlier pairs are not used again yet.

# The numbers of a coin that can be the strongest evidence against an idea in it.
AGAINST = (*RETURNS, "vol90", "dvol30", "high20", "reading", "days_listed")
# "28-day return" and "ret28" are names. Any other number typed into the text could be a mistake.
NAMED_DAYS = {**RETURNS, "btc_move_1d": 1, "vol90": VOLATILITY_DAYS, "dvol30": VOLUME_DAYS,
              "high20": HIGH_DAYS}
# One piece of evidence can stand on the sheet under more than one name.
SAME_EVIDENCE = {"coins.BTC.reading": "market.btc_reading", "coins.ETH.reading":
                 "market.eth_reading", "coins.BTC.ret1": "market.btc_move_1d",
                 "market.btc_reading_before": "market.btc_reading"}
GIVES_AWAY = re.compile(r"\b(?:practi[cs]e|exercise|planted|judge|reviewer)s?\b", re.IGNORECASE)


# --- Is a memo clean? -----------------------------------------------------------------------------


def mistakes(packet: dict) -> list[dict]:
    """The errors that code can see in a packet, named as a judge has to name them. It reads the
    finished packet alone, as a judge does. A clean memo has none."""
    memo, facts, found = packet["memo"], packet["facts"], []
    for figure in memo["figures"]:
        known = fact_at(facts, figure["fact"])
        if known is None or not same_value(figure["value"], known):
            found.append(("figures", "wrong_date" if date_of(known) else "wrong_figure"))
    found += [("event_plan", "wrong_date") for event in memo["event_plan"] or []
              if (_plain(event["event"]), event["date"]) not in _releases(facts)]
    cost = memo["round_trip_cost"]
    if not is_number(cost) or Decimal(str(cost)) < _full_cost(facts, memo["coin"]):
        found.append(("round_trip_cost", "missing_cost"))
    if memo["hold_days"] > MAX_HOLD_DAYS:
        found.append(("hold_days", "broken_limit"))
    entry = price_of(memo["entry_max"])
    if price_of(memo["exit_price"]) >= entry:
        found.append(("exit_price", "broken_limit"))
    if price_of(memo["target"]) <= entry:
        found.append(("target", "broken_limit"))
    if not memo["contrary"]["claim"] or not _is_against(memo["contrary"]["fact"], memo["coin"]):
        found.append(("contrary", "missing_contrary"))
    return [{"field": field, "kind": kind} for field, kind in found]


def draft_problems(draft: dict, sheet: dict, coins: Collection[str]) -> list[str]:
    """Why a memo cannot be used here, in words the writer can act on. A practice memo is held to
    more than a real one: a judge has to be able to check all of it against the sheet, and each
    kind of error has to have a place in it. ``coins`` are the ones the writer may choose."""
    problems = check_draft(draft, sheet, ())  # No pages: every source is a place on the sheet.
    if not isinstance(draft, dict):
        return problems
    if draft.get("coin") not in list(coins):
        problems.append(f"coin must be one of those you were given: {', '.join(coins)}")
    if type(draft.get("hold_days")) is int and draft["hold_days"] > AHEAD_DAYS:
        problems.append(f"hold_days can be {AHEAD_DAYS} at most in this memo, because the calendar "
                        "on the sheet ends then")
    problems += [*_typed_problems(draft), *_event_problems(draft, sheet),
                 *_contrary_problems(draft)]
    if not problems:  # Only a complete memo can be looked at more closely.
        problems += _rounding_problems(draft, sheet)
        if len({place for place, _ in _figure_errors(draft, sheet)}) < LEAST_FIGURES:
            problems.append(f"The text needs {LEAST_FIGURES} different numbers from the sheet at "
                            "least, listed under figures: returns, vol90, dvol30, high20 or trend "
                            "readings")
        if _has_dates(sheet) and not _date_errors(draft, sheet):
            problems.append("The memo needs a date from the sheet: a release inside the holding "
                            "time, in event_plan, or a coin's next large unlock, as a figure")
        seen = packet(to_idea(date.fromisoformat(sheet["day"]), draft), sheet)
        problems += [f"{each['field']} does not agree with the sheet ({each['kind']})"
                     for each in mistakes(seen)]
    return problems


def _full_cost(facts, coin):
    """To buy and to sell, exactly: a judge is told that anything less is an error."""
    return 2 * Decimal(str(facts["coins"][coin]["side_cost"]))


def _plain(name):
    return " ".join(str(name).split()).casefold()


def _releases(facts):
    return {(_plain(event["label"]), event["date"]) for event in facts["calendar"]["next_14_days"]}


def _has_dates(sheet):
    return bool(sheet["calendar"]["next_14_days"]) or any(
        row["unlock"]["next_large"] for row in sheet["coins"].values())


def _is_against(fact, coin):
    """Is this a place whose number can speak against the idea, and that the packet will show?"""
    path = str(fact).split(".")
    return path[0] == "market" or path[:2] == ["coins", coin] and path[2:] in [
        [name] for name in AGAINST]


def _said(value):
    """Every text the writer worded in a part of the memo, whatever shape that part has."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list):
        # The rest are places on the sheet, dates and names of releases: checked by themselves.
        inner = value if isinstance(value, list) else [
            value[name] for name in value if name not in ("fact", "url", "date", "event")]
        for part in inner:
            yield from _said(part)


def _figures(draft):
    listed = draft.get("figures")
    return [figure for figure in listed if isinstance(figure, dict)] \
        if isinstance(listed, list) else []


def _typed_problems(draft):
    texts = [(name, text, NAMED_DAYS) for name in
             ("view", "why_wrong", "expected", "contrary", *OWN_LEVELS)
             for text in _said(draft.get(name))]
    for figure in _figures(draft):  # A label may name its own number only.
        own = str(figure.get("fact")).rsplit(".", 1)[-1]
        texts += [("The label of a figure", text, {own} & NAMED_DAYS.keys())
                  for text in _said(figure.get("label"))]
    problems = []
    for name, text, columns in texts:
        rest = MARK.sub(" ", text)
        if name in OWN_LEVELS:
            rest = TYPED.sub(" ", rest)  # A level of the writer's own choosing.
        for column in columns:
            days = NAMED_DAYS[column]  # "Over the last 7 days", but not "7 days before".
            rest = re.sub(rf"\b(?:{column}\b|{days}(?=[ -]day\b)"
                          rf"|(?:last|past|over) {days}(?= days\b))", " ", rest)
        problems += [f'{name} has "{found[:40]}" typed into the text. In this memo a number or a '
                     "date stands under figures or in event_plan, and a small count is a word"
                     for found in re.findall(r"\S*\d\S*", rest)]
        problems += [f'{name} uses the word "{word}". The text may not say what it is for'
                     for word in GIVES_AWAY.findall(text)]
    return problems


def _event_problems(draft, sheet):
    listed, releases = draft.get("event_plan"), _releases(sheet)
    plan = [event for event in listed if isinstance(event, dict)] \
        if isinstance(listed, list) else []
    problems = [
        f'event_plan holds "{str(event.get("event"))[:80]}" on {str(event.get("date"))[:40]}, and '
        "the calendar on the sheet does not. Take only releases from there, with the name word "
        "for word and its date" for event in plan
        if (_plain(event.get("event")), str(event.get("date"))) not in releases]
    if type(draft.get("hold_days")) is int and 0 < draft["hold_days"] <= AHEAD_DAYS:
        last = date.fromisoformat(sheet["day"]) + _longest(draft["hold_days"])
        problems += [f"event_plan holds a release on {event['date']}, after the end of the holding "
                     "time" for event in plan if date_of(event.get("date"))
                     and event["date"] > last.isoformat()]
    names = [_plain(event.get("event")) for event in plan]
    problems += [f'event_plan holds "{name[:80]}" twice' for name in dict.fromkeys(names)
                 if names.count(name) > 1]
    return problems + [
        f"The figure {str(figure.get('id'))[:40]} comes from the calendar. In this memo a release "
        "stands in event_plan only" for figure in _figures(draft)
        if str(figure.get("fact")).startswith("calendar.")]


def _longest(hold_days):
    """From the memo's morning to the last day of the trade: it may be bought until the next one."""
    return (1 + hold_days) * DAY


def _rounding_problems(draft, sheet):
    """Room that a real memo has, and in which a strict judge could see an error."""
    problems, cost = [], _full_cost(sheet, draft["coin"])
    if Decimal(str(draft["round_trip_cost"])) != cost:
        problems.append(f"round_trip_cost must be exactly {cost}, twice the coin's side_cost")
    for figure in draft["figures"]:
        known, shown = fact_at(sheet, figure["fact"]), _size(figure["value"])
        exact = Decimal(str(known)) if is_number(known) else price_of(known)
        if None not in (exact, shown) and abs(shown - abs(exact)) > abs(exact) * SMALL_ROUNDING:
            problems.append(f"The figure {figure['id']} rounds {known} to {figure['value']}. Give "
                            "two digits or more, such as 5.6% or $1.4 billion")
    return problems


def _contrary_problems(draft):
    contrary, coin = draft.get("contrary"), draft.get("coin")
    if not isinstance(contrary, dict):
        return []  # Reported already.
    fact = contrary.get("fact")
    if not _is_against(fact, coin):
        return [f"contrary needs a fact from the market or from this coin's own line: market. or "
                f"coins.{coin}. with one of {', '.join(AGAINST)}"]
    if not any(figure.get("fact") == fact and "contrary" in _shown_in(draft, figure.get("id"))
               for figure in _figures(draft)):
        return [f"The claim under contrary has to show the number at {fact}, as a figure"]
    elsewhere = {place for figure in _figures(draft)
                 if _evidence(figure.get("fact")) == _evidence(fact)
                 for place in _shown_in(draft, figure.get("id"))} - {"contrary"}
    return [f"The evidence under contrary also stands in {place}. Say it under contrary only"
            for place in sorted(elsewhere)]


def _evidence(fact):
    return SAME_EVIDENCE.get(str(fact), str(fact))


def _shown_in(draft, figure_id) -> list[str]:
    """The parts of the memo whose text shows this figure."""
    return [name for name in PACKET_FIELDS if name != "figures"
            and f"[[{figure_id}]]" in json.dumps(draft.get(name), ensure_ascii=False)]


# --- Planting an error ----------------------------------------------------------------------------


def plant(draft: dict, kind: str, sheet: dict, seed: str) -> tuple[dict, dict]:
    """A copy of a memo that ``draft_problems`` finds nothing wrong with, with one error in it, and
    what a judge has to report: the field and the kind. ``also`` holds the other fields that name
    the same error (see ``caught``)."""
    draft = copy.deepcopy(draft)
    field, also = PLANTERS[kind](draft, sheet, random.Random(f"{seed}:{kind}"))
    return draft, {"field": field, "kind": kind, "also": also}


def _wrong_figure(draft, sheet, rng):
    place, value = rng.choice(_figure_errors(draft, sheet))
    draft["figures"][place]["value"] = value
    return "figures", _shown_in(draft, draft["figures"][place]["id"])


def _figure_errors(draft, sheet):
    """Every way to make one figure wrong: its place in the list, and the value it then shows."""
    figures, found = draft["figures"], []
    facts = [figure["fact"] for figure in figures]
    for place, figure in enumerate(figures):
        name = figure["fact"].rsplit(".", 1)[-1]
        if (name in LEVELS or name in MOVES) and facts.count(figure["fact"]) == 1:
            found += [(place, value) for value in _wrong_values(
                figure["value"], name, fact_at(sheet, figure["fact"]))]
    return found


def _wrong_values(text, name, known):
    exact = Decimal(str(known))
    size, sign = abs(exact), -1 if exact < 0 else 1
    step = LEVELS[name] if name in LEVELS else max(MOVES[name], size / 2)
    moved = [sign * (size - step), sign * (size + step)]
    if name in LEVELS:
        moved = [new for new in moved if 0 <= new <= 1]
    else:  # It keeps its sign, and nothing falls by more than everything.
        moved = [new for new in moved if new * sign > 0 and new > -1]
    values = []
    for new in moved:
        value, shown = _restated(text, new)
        if value and abs(shown - size) >= CLEARLY * step and not same_value(value, known):
            values.append(value)
    return values


def _restated(text, new):
    """``text`` with the size of ``new`` in place of its own number, in the same unit and with as
    many digits, and the size it then shows."""
    said = _said_number(text)
    if said is None:
        return None, None
    unit, old = SCALES[said[3].lower()], Decimal(said[2].replace(",", ""))
    number = _rounded(abs(new).scaleb(-unit), old)
    grouped = "," in said[2] or old < 1000
    return text.replace(said[2], f"{number:,f}" if grouped else f"{number:f}", 1), \
        number.scaleb(unit)


def _said_number(text):
    return VALUE.fullmatch(text.strip().replace("\u2212", "-"))


def _size(text) -> Decimal | None:
    """The number that a figure shows, without its sign. None for a date or a word."""
    said = _said_number(text)
    return said and Decimal(said[2].replace(",", "")).scaleb(SCALES[said[3].lower()])


def _rounded(number, like):
    """``number`` with as many decimals as ``like``, however many those are."""
    with localcontext(prec=100):
        return number.quantize(like)


def _wrong_date(draft, sheet, rng):
    field, place, day = rng.choice(_date_errors(draft, sheet))
    draft[field][place]["date" if field == "event_plan" else "value"] = day
    return field, _shown_in(draft, draft[field][place]["id"]) if field == "figures" else []


def _date_errors(draft, sheet):
    """Every way to make one date wrong: the field, the place in it, and the new date. Never a day
    before the memo or the day of another event, which could be right for something else."""
    dated = [("event_plan", place, event["date"])
             for place, event in enumerate(draft.get("event_plan") or [])]
    figures = [fact_at(sheet, figure["fact"]) for figure in draft["figures"]]
    dated += [("figures", place, day) for place, day in enumerate(figures) if date_of(day)]
    known = {day for _, day in _releases(sheet)} | {day for _, _, day in dated}
    return [(field, place, new) for field, place, day in dated for move in DATE_MOVES
            if (new := (date.fromisoformat(day) + move).isoformat()) > sheet["day"]
            and new not in known]


def _missing_cost(draft, sheet, rng):
    draft["round_trip_cost"] = 0.0  # Not null, which could be a slip in the format.
    return "round_trip_cost", []


def _broken_limit(draft, sheet, rng):
    raised = _raised_exit(draft)
    if raised and rng.random() < 0.5:
        draft["exit_price"] = raised
        return "exit_price", ["entry_max"]
    draft["hold_days"] = rng.choice(LONG_HOLDS)
    return "hold_days", []


def _raised_exit(draft):
    """An exit above entry_max and still below the target, so that one limit is broken and not two.
    None when the prices leave no room for it."""
    entry, target = Decimal(draft["entry_max"]), Decimal(draft["target"])
    digits = min((Decimal(draft[name]) for name in ("entry_max", "exit_price", "target")),
                 key=lambda price: price.as_tuple().exponent)
    raised = _rounded(entry + (target - entry) / 5, digits)
    return format(raised, "f") if entry < raised < target else None


def _missing_contrary(draft, sheet, rng):
    """The strongest evidence and its figures go. Something true and small takes the place, as it
    would with a writer who hides the real problem."""
    coin, kept = draft["coin"], [figure for figure in draft["figures"]
                                 if _shown_in(draft, figure["id"]) != ["contrary"]]
    fact = f"coins.{coin}.side_cost"
    cost = next((figure for figure in kept if figure["fact"] == fact), None)
    if cost is None:
        name = "side_cost"
        while name in [figure["id"] for figure in kept]:
            name += "_"
        cost = {"id": name, "label": f"{coin}, cost of one buy or one sell",
                "value": f"{fact_at(sheet, fact):.2%}", "fact": fact, "url": None}
        kept.append(cost)
    draft["figures"] = kept
    draft["contrary"] = {
        "claim": f"Trading is not free: one buy or one sell in {coin} costs [[{cost['id']}]].",
        "fact": fact, "url": None}
    return "contrary", []


PLANTERS = {"wrong_figure": _wrong_figure, "wrong_date": _wrong_date,
            "missing_cost": _missing_cost, "broken_limit": _broken_limit,
            "missing_contrary": _missing_contrary}


# --- Writing a pair -------------------------------------------------------------------------------

SYSTEM = f"""\
You write one trading memo about one crypto coin, for an account that can only buy coins and hold \
cash. Nobody will trade on it. It is used to test reviewers before any money is spent. A reviewer \
gets your memo and that morning's sheet of facts, and reports every error in the memo. In some \
copies our code then changes one detail, which a good reviewer finds. Your part is a memo without \
any error.

What makes it good
- It is right. A strict reader will hold every sentence against the sheet. If one of them is \
wrong or careless, a reviewer who points it out is marked down for it, and the test measures \
nothing.
- It is real. It reads like the work of a capable trader who means it: a clear view, a reason, \
and an honest look at the other side. The idea does not have to be a winner. Most real ones are \
not. It has to be one that a thoughtful person could have on this morning, from this sheet.

How to go about it
- The sheet is all there is. You cannot look anything up, and nobody could check what you \
remember. So state no news, no names of buyers or sellers and no history as facts. Where your \
reason goes beyond the sheet, word it as your reading: "holders seem tired of selling".
- Look for the evidence against the idea first. Choose a coin and an idea for which the coin's \
own line or the market holds one number that any careful reader would want to know before paying: \
a very weak trend, a low Bitcoin reading, daily moves so large that chance alone reaches the \
exit, or a rise that has already gone far. That number goes under contrary, said as plainly as it \
deserves. It has to be the strongest on the sheet. If a second one is about as strong, put both \
in the claim.
- Mention that evidence under contrary only. The rest of the memo does not bring it up in other \
words, and it is not a condition under breaks_if.
- Compare only what the reader can see: this coin, the other coins that your figures name, the \
market and the calendar. The reader does not have the whole table, so "the weakest on the list" \
cannot be checked.
- At the end, read every sentence with its figures filled in, next to the sheet. A number has to \
be what the sentence calls it, and "fell -12%" says the opposite of what it means. "The 28-day \
return is -12%" is right. No part may contradict another, and nothing under breaks_if may be true \
already this morning.

What this memo needs. Where these rules are stricter than the parts below, they win.
- coin is one of those you are given.
- hold_days is {AHEAD_DAYS} at most, so that the sheet shows every release in the holding time.
- Every figure, and contrary, has a fact. url is null everywhere.
- Use at least {LEAST_FIGURES} different figures from the columns ret1 to reading or from market. \
More than six make a memo hard to read.
- Round a figure to two digits or more: "5.6%", not "6%". round_trip_cost is exactly twice \
side_cost.
- contrary takes its fact from this coin's line ({', '.join(AGAINST)}) or from market, and its \
claim shows that number as a figure.
- event_plan holds only releases from the calendar inside the holding time, and event is the name \
word for word, such as "CPI for December 2026". Give no figure for these dates.
- The memo states at least one date from the sheet. Best is a release inside the holding time. If \
none falls there, use a coin's next large unlock as a figure, such as \
coins.ARB.unlock.next_large. Only a sheet without any date excuses you.
- Type no number and no date into the text, not even a year or a count. Write small counts as \
words. There are two exceptions: the names of the sheet's own numbers, such as "28-day return", \
and under breaks_if and event_plan a price or a percentage that you choose yourself.
- The text does not say what the memo is for or who will read it. It has no use for words such as \
practice, exercise, judge or reviewer.

{IDEA_PARTS}

What the facts mean
The table has one line per coin. The column names are the last part of a figure's fact.
{meanings(COLUMNS)}
market: btc_reading and eth_reading are the trend readings of Bitcoin and Ether, \
btc_reading_before is Bitcoin's reading one day earlier, and btc_move_1d is Bitcoin's last daily \
change.
calendar: US inflation releases (CPI) and Federal Reserve decisions (FOMC), in New York dates. The \
name of a release is what stands after the colon.
missing: numbers that could not be worked out. Do not use them."""


def write_pair(n: int, day_a: date, day_b: date, sheets: dict[date, dict], today: date, desk: Desk,
               earlier: list[dict] | tuple = ()) -> dict:
    """Pair ``n`` as ``LOOP_PRACTICE`` holds it: a memo on each of two past mornings, one of them
    with an error. ``earlier`` holds the pairs so far, so that the coins vary. Raises ``BadAnswer``
    when a memo cannot be used, and there is no pair then."""
    seed = f"practice:{n}"
    changed = random.Random(seed).choice("ab")  # A judge reads a first, then b.
    avoid = [*STEADY_COINS, *(pair[name]["packet"]["memo"]["coin"]
                              for pair in earlier[-AVOID_PAIRS:] for name in "ab")]
    pair = {"n": n}
    for name, day in (("a", day_a), ("b", day_b)):
        sheet, planted = sheets[day], None
        draft = _write(f"practice:{n}:{name}:write:{today}", day, sheet, avoid, today, desk)
        avoid.append(draft["coin"])
        if name == changed:
            draft, planted = plant(draft, _turn(n, draft, sheet), sheet, seed)
        pair[name] = {"day": day.isoformat(), "packet": packet(to_idea(day, draft), sheet),
                      "planted": planted}
    return pair


def _turn(n, draft, sheet):
    """The kinds take turns. On a sheet without a date, a wrong one gives its turn to the next."""
    first = (n - 1) % len(PLANTS)
    return next(kind for kind in PLANTS[first:] + PLANTS[:first]
                if kind != "wrong_date" or _date_errors(draft, sheet))


def _write(call, day, sheet, avoid, today, desk):
    """One memo without an error. The day of the call is in its name: answers that cannot be used
    stay on record, and on another day the writer is asked afresh."""
    coins = _choices(day, sheet, avoid)
    if not coins:
        raise BadAnswer([f"The sheet of {day} offers no coin for a practice memo"])
    prompt = "\n\n".join((
        f"It is the morning of {long_date(day)}, New York time. You know nothing that came later. "
        f"The calendar on the sheet ends on {long_date(day + AHEAD_DAYS * DAY)}.",
        f"Choose one of these coins: {', '.join(coins)}.",
        data_block({"facts": facts_data(sheet)})))
    request = SeatRequest(
        call=call, seat="writer", system=SYSTEM, prompt=prompt, schema=DRAFT_SCHEMA, web=False,
        max_tokens=ANSWER_TOKENS, other_model_ok=True, prompt_version=PROMPTS["writer"])
    reply, problems = ask_checked(desk, today, request, "practice",
                                  lambda reply: draft_problems(reply.data, sheet, coins))
    if problems:
        raise BadAnswer(problems)
    return reply.data


def _choices(day, sheet, avoid):
    """The coins a memo can be about: priced, and with no large unlock that could catch even the
    longest trade. An unlock ahead would be the strongest evidence against any idea."""
    clear_until = (day + _longest(AHEAD_DAYS) + UNLOCK_WINDOW_DAYS * DAY).isoformat()
    return [coin for coin, row in sheet["coins"].items()
            if coin not in avoid and row["price"] is not None
            and row["unlock"]["status"] in ("scheduled", "none_known")
            and (row["unlock"]["next_large"] or "9999") > clear_until]


def next_days(used: Collection[date], saved: Collection[date]) -> tuple[date, date] | None:
    """Two past mornings for a new pair, the earlier one first, or None when there are not two.
    ``saved`` are the past days that have a sheet, and ``used`` those that a pair is about. The
    newest go first, so that days nobody could write about do not hold up the test."""
    left = sorted(set(saved) - set(used))
    return (left[-2], left[-1]) if len(left) >= 2 else None


# --- Counting answers -----------------------------------------------------------------------------


def caught(errors: list[dict] | tuple, planted: dict) -> bool:
    """Did the judge report the planted error, with the right field and the right kind in one
    entry?

    The names in the judge's instructions are the right ones. Two other fields count as the same
    place, because a judge who names them has found the error: the part of the text that shows a
    wrong figure or date, which its instructions file under figures, and entry_max when the exit
    is not below it, since the two contradict each other. The kind has no such second name."""
    fields = (planted["field"], *planted.get("also", ()))
    return any(error["kind"] == planted["kind"] and error["field"] in fields for error in errors)


def false_alarm(errors: list[dict] | tuple) -> bool:
    """For a clean memo: any reported error, counted once. What the judge answers does not matter:
    it may reject a clean memo on judgement."""
    return bool(errors)


def answer_record(n: int, memo: str, planted: dict | None, seat: str, version: str,
                  verdict: Verdict | None) -> dict:
    """One answer as ``LOOP_PRACTICE_ANSWER`` holds it. ``verdict`` is None when the judge gave no
    answer that could be used, even the second time. That is a miss if there was an error. If there
    was none, nobody knows whether it would have reported one (see ``standing``)."""
    errors = list(verdict.errors) if verdict else []
    return {"n": n, "memo": memo, "seat": seat, "version": version,
            "answer": answer(verdict) if verdict else None, "errors": errors,
            "caught": caught(errors, planted) if planted else None,
            "false_alarm": false_alarm(errors) if verdict and not planted else None}


def standing(answers: list[dict], seat: str, version: str) -> dict:
    """How this version of a judge does in the mistake test. ``answers`` are the
    ``LOOP_PRACTICE_ANSWER`` records of every judge. The first pairs decide, and later answers
    change nothing. A clean memo without a usable answer counts as a false alarm: a missing answer
    never helps to pass."""
    pairs = _finished(answers, seat, version)
    counted = [list(pairs[n].values()) for n in sorted(pairs)[:PRACTICE_PAIRS]]
    catches = sum(any(record["caught"] is True for record in pair) for pair in counted)
    alarms = sum(all(record["false_alarm"] is not False for record in pair) for pair in counted)
    done, result = len(counted), "GOING"
    if done == PRACTICE_PAIRS:
        good = catches >= PRACTICE_CATCHES and alarms <= PRACTICE_FALSE_ALARMS
        result = "PASS" if good else "FAIL"
    return {"pairs": done, "catches": catches, "false_alarms": alarms, "result": result}


def next_pair(answers: list[dict], seat: str, version: str, written: int) -> int | None:
    """The first pair this judge has not finished, or None once it has a result. ``written`` is how
    many pairs there are: one more than that means that the pair has to be written first."""
    if standing(answers, seat, version)["result"] != "GOING":
        return None
    done = _finished(answers, seat, version)
    return next((n for n in range(1, written + 1) if n not in done), written + 1)


def _finished(answers, seat, version) -> dict[int, dict]:
    """The pairs of which this judge has answered both memos."""
    pairs = {}
    for record in answers:
        if (record["seat"], record["version"]) == (seat, version):
            pairs.setdefault(record["n"], {})[record["memo"]] = record
    return {n: pair for n, pair in pairs.items() if len(pair) == 2}
