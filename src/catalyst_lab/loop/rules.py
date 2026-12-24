"""Every number the loop uses, in one place (design sections 3 to 17).

Changing any value here is a rule change: it needs the owner's yes and a new ``VERSION``.
Shares of the account and prices are ``Decimal``; chances, readings and scores are ``float``.
"""

from decimal import Decimal as D

VERSION = "LEARNING_LOOP_V1"

COINS = (
    "AAVE", "ADA", "ARB", "AVAX", "BAT", "BCH", "BONK", "BTC", "CRV", "DOGE", "DOT",
    "ETH", "FIL", "GRT", "HYPE", "LDO", "LINK", "LTC", "ONDO", "PAXG", "PEPE", "POL",
    "RENDER", "SHIB", "SKY", "SOL", "SUSHI", "TRUMP", "UNI", "WIF", "XRP", "XTZ", "YFI",
)

# --- The day (section 12) ---------------------------------------------------------------------
HOUR_GRACE_MINUTES = 5  # Builder's choice: by then the hour's candles are published.
NEWS_WAIT_MINUTES = 35  # Builder's choice: forecasts stop waiting for news this long after 07:00.
MEMO_WEEKDAY = 0  # Monday.
WEEKLY_WEEKDAY = 6  # Builder's choice: Sunday.
PRACTICE_WEEKDAYS = (1, 3, 5)  # Builder's choice: Tuesday, Thursday and Saturday.

# --- The morning sheet (sections 12 and 15) ---------------------------------------------------
RETURNS = {"ret1": 1, "ret7": 7, "ret28": 28, "ret90": 90}
VOLATILITY_DAYS = 90
VOLUME_DAYS = 30
HIGH_DAYS = 20
LEAST_DAYS = 20  # Fewer daily moves or volumes than this say too little.
AHEAD_DAYS = 14

# --- The steady part (section 3) --------------------------------------------------------------
STEADY_COINS = ("BTC", "ETH")
STEADY_FULL = D("0.10")  # Of the account, per coin, when all ten checks say yes.
AVERAGES = (20, 50, 100, 150, 200)
LOOKBACKS = (28, 56, 90, 180, 365)
STEADY_MIN_TRADE = D("0.005")  # Builder's choice: smaller differences are left alone.
STEADY_STOP = 0.15  # Of the account, from this part's best point: go to cash and ask.

# --- Ideas (sections 4, 5 and 13) -------------------------------------------------------------
IDEA_TYPES = ("strength", "event", "pressure", "mispriced")
MAX_IDEAS = 3  # Per memo.
IDEA_SIZE = D("0.025")
IDEA_RISK = D("0.0025")
GROWN_TIMES = 2  # Builder's choice: what a yes to growing does to size and risk per idea.
MAX_OPEN = 3
MAX_HOLD_DAYS = 28
BTC_GATE = 0.5
WORTH_MULTIPLE = 2
WAIT_DAYS = 7
SALE_WAIT_HOURS = 24  # With no price for this long after the holding time: unknown.
LOST_AFTER_DAYS = 7  # Without a price for this long, while Bitcoin has one: the trade is lost.
BIG_MOVE = 0.08  # A Bitcoin day that makes the next morning a memo day.

# --- Trading costs, per side (section 16) -----------------------------------------------------
FEE = D("0.0025")
# (30-day median dollar volume at least, spread). Builder's tiers inside the design's range.
SPREADS = (
    (D("100000000"), D("0.0005")),
    (D("10000000"), D("0.0010")),
    (D("1000000"), D("0.0020")),
    (D("0"), D("0.0035")),
)

# --- Protection (sections 8 and 13) -----------------------------------------------------------
DAY_STOP_BUYING = 0.02
DAY_CLOSE_IDEAS = 0.03
LEARNING_STOP = 0.02
TYPE_MIN_IDEAS = 20
RANGE_DRAWS = 5000  # Resamples behind every range of an average.
RANGE = 0.90  # The share of the resamples that the range covers.

# --- Unlocks (section 17) ---------------------------------------------------------------------
UNLOCK_SHARE = 0.05
UNLOCK_MIN_AGE_DAYS = 30
UNLOCK_WINDOW_DAYS = 7
UNLOCK_STALE_DAYS = 14
UNLOCK_REFRESH_DAYS = 7

# --- AI spending, in dollars at list price (section 10) ---------------------------------------
AI_DAY_USD = D("15")
AI_MONTH_USD = D("250")
# Builder's shares: practice memos stop first, then memos and judges, forecasts last.
AI_SHARES = {"practice": D("0.60"), "memo": D("0.85"), "forecast": D("1")}
AI_TRIES = 3
AI_TRY_GAP_MINUTES = 5
CALL_MINUTES = 30  # Then a call is given up, with all its turns.
NEWS_MINUTES = 15  # The forecasts wait for the news.

# --- Experiments (sections 7 and 15) ----------------------------------------------------------
HORIZONS = (1, 7)  # Days a forecast looks ahead; the experiments use the longer one.
OUTCOME_DAYS = 7
REVIEW_DAYS = (28, 56, 84)
REVIEW_LIMITS = (2.96, 2.10, 1.71)  # Standard deviations above the average shuffled score.
SHUFFLES = 5000
JUMPINESS_GROUPS, SIZE_GROUPS = 3, 2
GRADED_SHARE = 0.9  # Of the mornings a review covers. Until then it waits.
HOLDING_MIN_DAYS = 7  # Builder's choice: graded days before "gain not holding" can be said.
ROUND_DAYS = 84
MAX_ROUNDS = 2
BACKGROUND_DAYS = 28
GROW_MIN_IDEAS = 20

# --- Lessons (section 6) ----------------------------------------------------------------------
LESSON_DAYS = 28
MAX_LESSONS = 5
QUOTED_WORDS = 6  # Builder's choice: this many of a lesson's words in a row count as a quote.

# --- The judges' mistake test (section 7) -----------------------------------------------------
PRACTICE_PAIRS = 24
PRACTICE_CATCHES = 17
PRACTICE_FALSE_ALARMS = 5

# --- The judges' three fixed questions (section 14) -------------------------------------------
NEW_LISTING_DAYS = 30
BINANCE_NOTICE_DAYS = 7

# --- The owner and the ten-day test (sections 8, 10 and 16) -----------------------------------
ASK_DAYS = 14
ASK_AGAIN_DAYS = 28  # Builder's choice: how long a clear "no" stands before the same question.
CLEAN_DAYS = 10
CLEAN_UNTOUCHED = 9
