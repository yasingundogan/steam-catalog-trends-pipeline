"""Every rule the serving layer applies once (M6), named and commented in one place.

src/build_serving.py applies these when it builds the serving tables, and
src/validate_serving.py re-derives the same answers from the cleaned layer to
check them. Change a rule here, run python src/run_pipeline.py --skip-ingest,
and every question answered from the serving layer changes with it.
docs/design.md, section 2, lists the rules and where each M4 query repeated them.
"""

from __future__ import annotations

# ------------------------------------------------------------ quality filter
# A game's positive share is trusted on a snapshot day when Steam shows a score
# (at least 10 reviews: review_score_flag = 'ok') and its counts are usable
# ('ok', or 'unusual_high' = the reviewed popular games, kept). This is the
# M4 reported filter (docs/eda_report.md, section 4, "Flag filter").
TRUSTED_SCORE_FLAGS = ("ok",)
TRUSTED_COUNT_FLAGS = ("ok", "unusual_high")

# ------------------------------------------------------------ coverage rule
# A group median (a release cohort, a year) is reported only when at least this
# many games in it have a trusted share (docs/eda_report.md, "Coverage rules").
# The serving layer never drops a row for it: queries return meets_group_rule.
MIN_GAMES_PER_GROUP = 5

# ---------------------------------------------------------------- cohorts
# M4 grouped release years into four cohorts because single years hold 1-16 games.
# (label, first year, last year), inclusive; checked in order, first match wins.
# Years outside every range get OTHER_COHORT; games without a year get NO_YEAR_COHORT.
RELEASE_COHORTS = (
    ("up to 2019", 0, 2019),
    ("2020-22", 2020, 2022),
    ("2023-24", 2023, 2024),
    ("2025-26", 2025, 2026),
)
OTHER_COHORT = "2027 on"
NO_YEAR_COHORT = "no year"

# ---------------------------------------------------------------- calendar
# Which place the dates describe: the store pages are requested in English with
# prices in USD, i.e. Steam's US store, and Valve is a US company. Release dates
# are the store's calendar date (no time of day, no time zone); snapshot dates are
# the UTC day of the pipeline (docs/pipeline.md). So the holidays in dim_date are
# US federal holidays, computed from their rules (src/build_serving.py, us_holidays).
# The first year in which each holiday exists (Juneteenth became federal in 2021).
HOLIDAY_FIRST_YEAR = {"Juneteenth National Independence Day": 2021}

# Domain periods that strftime cannot know. The winter holiday window is the one
# M4 examined (docs/eda_report.md, section 5: Christmas holidays and Steam's Winter
# Sale window, 20 December - 2 January). (name, (month, day) first, (month, day) last),
# a window that crosses New Year is written with first > last.
DOMAIN_PERIODS = (
    ("winter_holidays", (12, 20), (1, 2)),
)

# ------------------------------------------------------------- drills (M6)
# Off by default. SERVING_DRILL=<name> makes src/build_serving.py build a broken
# serving layer on purpose, so that each STOP check in src/validate_serving.py is
# seen to fail once (docs/design.md, section 5). Never set it in the schedule.
DRILL_ENV = "SERVING_DRILL"
DRILLS = {
    "drop_row":        "one cleaned snapshot is left out of the fact table",
    "boundary_dup":    "one snapshot is also filed under the next day (a BETWEEN-style boundary error)",
    "short_calendar":  "dim_date ends one day too early",
    "no_latest":       "the latest-snapshot rule is lost for one game",
    "filter_mismatch": "the build trusts games with 1-9 reviews, the core rule does not",
    "drop_holiday":    "Christmas Day is left out of the holiday list",
}
