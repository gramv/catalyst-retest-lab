"""Lessons that code can grade, and the weekly review that proposes them (design section 6).

A lesson is a prediction in a fixed form: a third of the coins, by one number on the morning
sheet, will beat or lag the middle coin over the next days. An AI picks the parts, and everything
a scanner is shown about it is written here.
"""

from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from itertools import product

from catalyst_lab.loop.desk import Desk
from catalyst_lab.loop.rules import (
    COINS,
    HIGH_DAYS,
    HORIZONS,
    LESSON_DAYS,
    MAX_LESSONS,
    OUTCOME_DAYS,
    RETURNS,
    VOLATILITY_DAYS,
    VOLUME_DAYS,
)
from catalyst_lab.loop.scan import TEXT, cut, filled, json_object, list_of, long_date, meanings
from catalyst_lab.loop.seats import ANSWER_TOKENS, PROMPTS, SeatRequest, data_block
from catalyst_lab.loop.skill_test import side

FEATURES = ("vol90", "dvol30", "high20", "ret7", "ret28", "ret90", "reading")
PARTS, SAYS = ("top", "bottom"), ("beat", "lag")
WORDS = {
    "vol90": f"{VOLATILITY_DAYS}-day volatility", "dvol30": f"{VOLUME_DAYS}-day trading volume",
    "high20": f"closeness to the {HIGH_DAYS}-day high", "reading": "trend reading",
    **{name: f"{RETURNS[name]}-day return" for name in ("ret7", "ret28", "ret90")}}
# Builder's choices.
WHY_LENGTH = 200  # Characters.
SHOWN_ROWS = 8  # Of each list of hits, misses and moves in a review.
LEANS = {1: "beat", 0: "neither", -1: "lag"}

IDEA_FIELDS = ("idea_id", "coin", "kind", "view", "decision", "status", "result")
DAY = timedelta(days=1)


@dataclass(frozen=True)
class Lesson:
    lesson_id: str  # "L-<first morning>-<number>"
    feature: str
    part: str  # "top" or "bottom" third by that feature.
    says: str  # "beat" or "lag"
    why: str  # An AI wrote it. For the owner only.
    day: date  # The first morning it is shown and graded.
    ends: date  # The first morning it no longer is.


def to_record(lesson: Lesson) -> dict:
    return {**asdict(lesson), "day": lesson.day.isoformat(), "ends": lesson.ends.isoformat()}


def from_record(record: dict) -> Lesson:
    text = {name: record[name] for name in ("lesson_id", "feature", "part", "says", "why")}
    return Lesson(**text, day=date.fromisoformat(record["day"]),
                  ends=date.fromisoformat(record["ends"]))


def is_active(lesson: Lesson, day: date) -> bool:
    return lesson.day <= day < lesson.ends


# --- The weekly review ----------------------------------------------------------------------------

REVIEW_SCHEMA = json_object(lessons=list_of(json_object(
    feature={"type": "string", "enum": list(FEATURES)},
    part={"type": "string", "enum": list(PARTS)}, why=TEXT,
    says={"type": "string", "enum": list(SAYS)})))
REVIEW_SYSTEM = f"""\
You review one week of forecasts for {len(COINS)} crypto coins and decide whether it teaches \
anything that will still be true next month.

How the forecasts work
Every morning a scanner gives each coin a chance of beating the middle coin of the list over the \
next day (p1) and over the next {OUTCOME_DAYS} days (p7). The middle coin is the one with the \
median price change. A forecast is right when the coin ends on the side of the middle coin that \
the scanner leaned to that day. On some mornings the scanner also writes trading ideas. Two judges \
fund an idea, make it wait or reject it, and every judged idea is followed to its end, with or \
without money.

What a lesson is
A prediction that our code can check: one third of the coins will beat, or lag, the middle coin \
over the {OUTCOME_DAYS} days after each morning, for {LESSON_DAYS} days from tomorrow. A morning \
counts as right when more than half of that third did so. A lesson has these parts.
- feature: the number that sorts the coins each morning.
- part: top is the third with the highest numbers, bottom the third with the lowest.
- why: one short sentence of at most {WHY_LENGTH} characters with the cause that will keep \
working. What happened last week is not a cause.
- says: beat or lag.

The features
{meanings(FEATURES)}

What to look at
- How the whole thirds did. The lists below hold only the furthest coins, and those can point the \
other way than the third they stand in.
- What the biggest misses have in common that most coins did not, and whether the biggest hits \
show the opposite.
- The week's biggest moves, and what the forecasts did not see in them.
- Rejected ideas that would have made money, and funded ones that lost it. One idea proves little.
- How the active lessons are doing.

What good work looks like
- Most weeks teach little. One week of prices is mostly chance, days next to each other share most \
of their moves, and about 4 in 10 made-up lessons pass their check. An empty list is a fine answer.
- A good lesson rests on several coins and several days, has a cause that lasts, and adds \
something the scanner does not do already.
- Give no more lessons than there are free places, the best first. Leave out any third that an \
active lesson is about: its own record will decide.

What the data holds
- scores: how often the forecasts of each morning were right.
- thirds: on how many of these mornings more than half of a third beat the middle coin over the \
next {OUTCOME_DAYS} days, and on how many more than half lagged it. This is how a lesson is graded.
- hits and misses: the forecasts, right and wrong, whose coins ended furthest from the middle \
coin, for each length of forecast. After the chance stands the side the scanner leaned to, above \
or below its own middle chance of that day. Each coin is listed once, with the third it stood in \
that morning by every feature.
- biggest_moves: the coins furthest from the middle coin over the last {OUTCOME_DAYS} days.
- ideas: decision is what the judges said together: fund, wait, reject, or not_judged when there \
were not two answers. status is what happened next: EXIT_HIT, TARGET_HIT, TIME_UP, or still OPEN, \
NOT_YET bought, NEVER_BOUGHT or UNKNOWN. result is what it made for each 1.00 at risk after costs, \
and null when there is none.
- active_lessons: each with its record so far."""


def ask_review(day: date, week: dict, active: list[Lesson], desk: Desk) -> list[Lesson]:
    """The usable lessons of this week's review, at most five, starting tomorrow. An unusable one
    is left out, never repaired. ``accept`` decides which of them get a place.

    ``week`` holds plain records, all about the official scanner:

    * ``grades``: the ``LOOP_GRADE`` records, for both horizons, that came in this week
    * ``forecasts`` and ``facts``: the ``LOOP_FORECAST`` and ``LOOP_FACTS`` record of every
      morning in ``grades``, by its date as text
    * ``ideas``: one entry per idea with the fields in ``IDEA_FIELDS``, rejected ones too.
      ``decision`` is the ``result`` of ``LOOP_DECISION``, ``status`` and ``result`` are those of
      ``LOOP_FOLLOWED``, or None
    * ``lessons``: for each active lesson's id, its days so far as ``lesson_day_right`` says
    """
    first = day + DAY
    prompt = "\n\n".join((
        f"Today is {long_date(day)}, in New York. The review covers the forecasts whose results "
        f"came in over the last {OUTCOME_DAYS} days. New lessons start on {long_date(first)}. "
        f"{MAX_LESSONS - len(active)} of {MAX_LESSONS} places are free.",
        data_block(_evidence(week, active))))
    reply = desk.ask(day, SeatRequest(
        call=f"{day}:weekly", seat="scanner", system=REVIEW_SYSTEM, prompt=prompt,
        schema=REVIEW_SCHEMA, web=False, max_tokens=ANSWER_TOKENS, other_model_ok=True,
        prompt_version=PROMPTS["scanner"]), "memo")
    proposed = reply.data.get("lessons")
    usable = [entry for entry in proposed if _is_usable(entry)] \
        if isinstance(proposed, list) else []
    return [Lesson(f"L-{first}-{number}", entry["feature"], entry["part"], entry["says"],
                   cut(entry["why"], WHY_LENGTH), first, first + LESSON_DAYS * DAY)
            for number, entry in enumerate(usable[:MAX_LESSONS], 1)]


def _is_usable(entry) -> bool:
    return (isinstance(entry, dict) and entry.get("feature") in FEATURES
            and entry.get("part") in PARTS and entry.get("says") in SAYS
            and filled(entry.get("why")))


def _evidence(week, active) -> dict:
    grades = sorted(week["grades"], key=lambda grade: (grade["day"], grade["horizon"]))
    hits, misses, latest = {}, {}, []
    for horizon in HORIZONS:
        rows = [_rows(grade, week) for grade in grades if grade["horizon"] == horizon]
        every = [row for day in rows for row in day]
        hits[_length(horizon)] = _biggest(row for row in every if row["right"] == 1)
        misses[_length(horizon)] = _biggest(row for row in every if row["right"] == 0)
        if horizon == OUTCOME_DAYS and rows:
            latest = rows[-1]
    return {"scores": [_score(grade) for grade in grades], "thirds": _whole_thirds(grades, week),
            "hits": hits, "misses": misses,
            "biggest_moves": _biggest(latest),
            "ideas": [{name: idea[name] for name in IDEA_FIELDS} for idea in week["ideas"]],
            "active_lessons": shown(active, week["lessons"])}


def _whole_thirds(grades, week) -> list[str]:
    """How a lesson about each third would have done on the week's mornings."""
    lines, seven = [], [grade for grade in grades if grade["horizon"] == OUTCOME_DAYS]
    for feature, part in product(FEATURES, PARTS):
        beat, lag = ([lesson_day_right(Lesson("", feature, part, says, "", date.min, date.max),
                                       week["facts"][grade["day"]], grade) for grade in seven]
                     for says in SAYS)
        graded = len(beat) - beat.count(None)
        if graded:
            lines.append(f"{feature} {part}: beat on {beat.count(True)} of {graded} mornings, "
                         f"lagged on {lag.count(True)}")
    return lines


def _length(horizon):
    return f"{horizon} day{'s' * (horizon > 1)}"


def _score(grade):
    said = "nothing graded" if grade["score"] is None else \
        f"{grade['score']:.0%} right, {grade['graded']} coins graded"
    return f"{grade['day']}, {_length(grade['horizon'])}: {said}"


def _rows(grade, week) -> list[dict]:
    """Every graded coin of one morning, with the line a review shows about it."""
    day, chance = grade["day"], f"p{grade['horizon']}"
    facts = week["facts"][day]
    chances = {coin: row[chance] for coin, row in week["forecasts"][day]["forecasts"].items()}
    leans = side(chances)
    thirds = {(feature, part): _third(facts, feature, part)
              for feature, part in product(FEATURES, PARTS)}
    rows = []
    for coin, result in grade["coins"].items():
        if result["right"] is None:
            continue
        stood = ", ".join(f"{feature} {_stood(facts, thirds, feature, coin)}"
                          for feature in FEATURES)
        rows.append({
            "coin": coin, "day": day, "right": result["right"],
            "far": abs(result["move"] - grade["median"]),
            "line": f"{coin} on {day}: {chance} {chances[coin]:.2f} ({LEANS[leans[coin]]}), moved "
                    f"{result['move']:+.1%}, middle coin {grade['median']:+.1%}. {stood}"})
    return rows


def _stood(facts, thirds, feature, coin):
    if facts["coins"][coin][feature] is None:
        return "unknown"
    parts = [part for part in PARTS if coin in thirds[feature, part]]
    return parts[0] if parts else "middle"


def _biggest(rows) -> list[str]:
    """The lines about the coins that ended furthest from the middle one, each coin once."""
    chosen = {}
    for row in sorted(rows, key=lambda row: (-row["far"], row["coin"], row["day"])):
        chosen.setdefault(row["coin"], row["line"])
    return list(chosen.values())[:SHOWN_ROWS]


# --- Places ---------------------------------------------------------------------------------------


def accept(proposed: list[Lesson], active: list[Lesson]) -> list[Lesson]:
    """The proposed lessons that get a free place, first come first served. Only one lesson at a
    time may be about the same third."""
    taken, accepted = {(lesson.feature, lesson.part) for lesson in active}, []
    for lesson in proposed:
        about = lesson.feature, lesson.part
        if about not in taken and len(active) + len(accepted) < MAX_LESSONS:
            taken.add(about)
            accepted.append(lesson)
    return accepted


def renewed(lesson: Lesson, day: date) -> Lesson:
    """The same lesson for 28 more days, starting on ``day``, with a record of its own."""
    # The numbers after those of a review. Active lessons are about different thirds, so two
    # renewed on one day never get the same one.
    number = MAX_LESSONS + 1 + list(product(FEATURES, PARTS)).index((lesson.feature, lesson.part))
    return replace(lesson, lesson_id=f"L-{day}-{number}", day=day, ends=day + LESSON_DAYS * DAY)


# --- Grading --------------------------------------------------------------------------------------


def moves(grade: dict) -> dict[str, float | None]:
    """What each coin did, from a ``LOOP_GRADE``."""
    return {coin: row["move"] for coin, row in grade["coins"].items()}


def _third(facts, feature, part) -> set[str]:
    """The coins in that third, among those that have the number. Coins tied with the last one in
    it all belong to it, because nothing but their names could tell them apart. When one tie runs
    through both ends of the list, there are no thirds that day."""
    numbers = {coin: row[feature] for coin, row in facts["coins"].items()
               if row[feature] is not None}
    size, ordered = len(numbers) // 3, sorted(numbers.values())
    if not size or ordered[size - 1] == ordered[-size]:
        return set()
    if part == "top":
        return {coin for coin, number in numbers.items() if number >= ordered[-size]}
    return {coin for coin, number in numbers.items() if number <= ordered[size - 1]}


def lesson_day_right(lesson: Lesson, facts: dict | None, grade: dict | None) -> bool | None:
    """Was more than half of the lesson's third on the predicted side of the middle coin?
    ``facts`` is the sheet of that morning and ``grade`` its grade over 7 days. None: nothing in
    that third is graded, that day has no such third, or there is no sheet or grade."""
    if facts is None or grade is None:
        return None
    sides = side({coin: move for coin, move in moves(grade).items() if move is not None})
    known = [sides[coin] for coin in _third(facts, lesson.feature, lesson.part) if coin in sides]
    if not known:
        return None
    return 2 * known.count(1 if lesson.says == "beat" else -1) > len(known)


def close(days: list[bool | None]) -> dict:
    """How a lesson ends: renewed only if it was right on more than half of its graded days."""
    right, graded = days.count(True), len(days) - days.count(None)
    return {"result": "renew" if 2 * right > graded else "drop", "right": right, "graded": graded}


def shown(lessons: list[Lesson], days_so_far: dict[str, list[bool | None]]) -> list[str]:
    """One line per lesson for a scanner. The reason is left out: no AI's words pass from the
    review to a scanner."""
    lines = []
    for lesson in lessons:
        record = close(days_so_far.get(lesson.lesson_id, []))
        so_far = f"right on {record['right']} of {record['graded']} graded days" \
            if record["graded"] else "no graded day yet"
        lines.append(f"{lesson.lesson_id}: coins in the {lesson.part} third by "
                     f"{WORDS[lesson.feature]} ({lesson.feature}) are predicted to {lesson.says}, "
                     f"{so_far}. Not proven.")
    return lines
