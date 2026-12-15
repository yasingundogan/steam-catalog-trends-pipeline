-- =============================================================================
-- Steam catalogue database - training table (Milestone M7)
--
-- Built ONLY by src/build_training.py from the serving layer (sql/serving_schema.sql),
-- never from raw or the cleaned layer. Every run drops and recreates these two
-- tables inside ONE transaction, so a failed build leaves the previous version.
--
-- No foreign keys into the serving layer: build_serving.py drops and recreates the
-- serving tables on every run, and a foreign key from here would block it (the same
-- reason the serving layer has none into the cleaned layer). src/validate_training.py
-- checks every row against the serving layer instead.
--
-- No statistic over several rows is computed here (no means, medians, scalers):
-- each row only uses its own game's snapshots up to the feature day. Every fitted
-- statistic is fitted by src/train_model.py on the training rows only.
-- Every table is STRICT. Problem card and leakage audit: docs/model_report.md.
-- =============================================================================


-- train_game_day: one row per prediction = one panel game x one UTC target day d
-- (grain: game_key, target_day), for every game-day where the game has usable review
-- counts on d, d-1 and d-2 and was released by d-2.
-- Target: total_reviews(d) - total_reviews(d-1).
-- Every feature is as of the snapshot of d-1 (feature_day), taken from the CALENDAR
-- (date(target_day, '-1 day')), never from the previous row; lag_day = d-2 and
-- window_start_day record where the history features came from, so that
-- validate_training.py can compare them with the target's time.
CREATE TABLE train_game_day (
    game_key                 INTEGER NOT NULL,                 -- dim_game.game_key
    target_day               TEXT    NOT NULL,                 -- d, UTC snapshot day 'YYYY-MM-DD'
    target_date_key          INTEGER NOT NULL,                 -- dim_date.date_key of d
    feature_day              TEXT    NOT NULL,                 -- d-1: the snapshot every feature is as of
    lag_day                  TEXT    NOT NULL,                 -- d-2: start of the lag-1 difference
    window_start_day         TEXT    NOT NULL,                 -- oldest snapshot in [d-8, d-2]: start of the week window
    window_days              INTEGER NOT NULL,                 -- 1..7 (checked by validate_training.py, not here:
                                                               --  a broken build must reach the check)
    target_new_reviews       INTEGER NOT NULL,                 -- TARGET: total(d) - total(d-1)
    lag1_new_reviews         INTEGER NOT NULL,                 -- total(d-1) - total(d-2)
    mean7_new_reviews        REAL    NOT NULL,                 -- (total(d-1) - total(window_start)) / window_days
    total_reviews_feature    INTEGER NOT NULL,                 -- total(d-1)
    age_days_feature         INTEGER,                          -- d-1 minus release date; NULL without a full date
    target_weekday_num       INTEGER NOT NULL CHECK (target_weekday_num BETWEEN 0 AND 6),
    target_is_weekend        INTEGER NOT NULL CHECK (target_is_weekend IN (0, 1)),
    target_is_holiday        INTEGER NOT NULL CHECK (target_is_holiday IN (0, 1)),
    target_in_winter_window  INTEGER NOT NULL CHECK (target_in_winter_window IN (0, 1)),
    release_cohort           TEXT    NOT NULL,                 -- for slicing results, not a feature
    PRIMARY KEY (game_key, target_day)
) STRICT;


-- training_build: one row, the build that made train_game_day. train_model.py copies
-- built_by_run_id into the model card (built_from_run_id) and the sha256 to decide
-- whether the table changed since the card was written.
CREATE TABLE training_build (
    built_by_run_id   TEXT,                 -- run_id of the pipeline run (NULL when run by hand)
    run_time          TEXT    NOT NULL,
    row_count         INTEGER NOT NULL,
    first_target_day  TEXT,
    last_target_day   TEXT,
    sha256            TEXT    NOT NULL,
    drill             TEXT
) STRICT;
