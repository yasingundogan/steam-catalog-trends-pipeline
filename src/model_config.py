"""Every rule of the M7 model, named and commented in one place.

src/build_training.py, src/validate_training.py and src/train_model.py read these.
Change a rule here, run python src/run_pipeline.py --skip-ingest, and the training
table, the model, its card and the generated parts of docs/model_report.md change
with it. docs/model_report.md explains why each value is what it is.
"""

from __future__ import annotations

# ------------------------------------------------------------- the problem
# One prediction = one panel game x one UTC snapshot day d (the target day).
# Target: the reviews the game gains between its snapshot on d-1 and its snapshot
# on d (total_reviews(d) - total_reviews(d-1), as each day's run fetched it).
# Prediction time: when the snapshot of d-1 has landed (the first run of d-1,
# normally 00:07 UTC, later if the laptop was off); horizon: the next snapshot, one day ahead.
MODEL_NAME = "next_day_reviews"
TARGET = "target_new_reviews"
UNIT = "one panel game x one UTC snapshot day d (target_day)"

# How far back the "last week" feature looks: the oldest snapshot at most this many
# days before d-1 (so the window is 1-7 days; cumulative counts make gaps harmless).
WINDOW_DAYS = 7

# ------------------------------------------------------------ the split
# Time split: the last TEST_DAYS target days are the final test set, looked at once.
# A week, so every weekday is in it once.
TEST_DAYS = 7
# Development scheme on the training days only: rolling origins. Each of the last
# DEV_ORIGINS training days is predicted by a model fitted on the days before it.
DEV_ORIGINS = 4
# An origin needs at least this many fit days before it (otherwise it is skipped).
MIN_FIT_DAYS = 3
# Nested: inside each development origin the setting is re-chosen with up to this
# many inner origins, each with at least INNER_MIN_FIT_DAYS days before it.
INNER_ORIGINS = 3
INNER_MIN_FIT_DAYS = 2

# ------------------------------------------------------------ the metric
# MAE in reviews per game-day: the decision (section 1 of the report) compares a
# game's new reviews with what was expected in reviews, so an error of 10 reviews
# costs the same whichever game it is on.
METRIC = "MAE"

# ------------------------------------------------------------ the model
# Every setting below is chosen on the training days with the development scheme
# (train_model.choose); none is chosen by looking at the test days.
FEATURE_SETS = {
    # the target's own recent history, as anomalies from the game's level
    "history": ("lag1_anom", "mean7_anom"),
    # + size, age and the calendar of the target day
    "history+context": ("lag1_anom", "mean7_anom", "log_level", "log_total_reviews", "log_age_days",
                        "target_is_weekend", "target_is_holiday", "target_in_winter_window"),
}
# (loss, penalty grid). ridge = squared loss + L2; huber = robust loss + L2 (Week 11).
LOSS_GRID = {
    "ridge": (0.01, 0.1, 1.0, 10.0, 100.0, 1000.0, 10000.0),
    "huber": (0.0001, 0.01, 1.0, 100.0),
}
HUBER_EPSILON = 1.35          # scikit-learn's default: 95 % efficiency on normal errors
HUBER_MAX_ITER = 2000

# The guard: when lag1_new_reviews or mean7_new_reviews lies outside the range seen
# in the training rows, the model answers with the game's level instead (counted).
GUARD_FEATURES = ("lag1_new_reviews", "mean7_new_reviews")

# ------------------------------------------------------------ uncertainty
# Paired bootstrap of MAE(model) - MAE(best baseline), resampling whole test DAYS:
# one day's news (a sale, a holiday, a Steam outage) moves every game at once, so
# rows of one day are not independent; days are.
BOOTSTRAP_UNIT = "target_day"
BOOTSTRAP_N = 10_000
BOOTSTRAP_SEED = 10

# ------------------------------------------------------------- drills (M7)
# Off by default. TRAINING_DRILL=<name> makes src/build_training.py build a broken
# training table on purpose, so that a STOP check in src/validate_training.py is
# seen to fail (docs/model_report.md, section 2). Never set it in the schedule.
DRILL_ENV = "TRAINING_DRILL"
DRILLS = {
    "lag_over_rows":  "'yesterday' is the previous ROW of the game (LAG over the snapshots), not the calendar day",
    "phantom_target": "one row predicts a day on which the game has no snapshot",
}
