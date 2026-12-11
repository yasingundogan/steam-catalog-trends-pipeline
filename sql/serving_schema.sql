-- =============================================================================
-- Steam catalogue database - serving layer (Milestone M6)
--
-- A star: one fact table (fact_game_snapshot), the dimensions its questions slice
-- by (dim_game, dim_date, dim_genre) and one bridge for the many-to-many genre
-- listing (bridge_game_genre). Design, grains and the questions behind them:
-- docs/design.md.
--
-- Built ONLY by src/build_serving.py from the cleaned layer (sql/clean_schema.sql),
-- never from raw. Every run drops and recreates these five tables inside ONE
-- transaction (BEGIN ... COMMIT), so a failed build leaves the previous version.
-- That is why this file has plain CREATE TABLE (no IF NOT EXISTS): the build has
-- just dropped them.
--
-- Foreign keys point only INSIDE the serving layer: clean.py rebuilds the cleaned
-- tables with DELETE + INSERT, and a foreign key from here into them would block it.
-- Validation that the serving layer agrees with the cleaned layer is in
-- src/validate_serving.py.
--
-- No index beyond the primary keys and UNIQUE constraints: docs/design.md, section 4
-- (measured). A candidate index is created only with build_serving.py --extra-index,
-- AFTER the inserts, for the cost measurement in src/make_bench.py.
-- Every table is STRICT.
-- =============================================================================


-- dim_date: one row per calendar date from the earliest release date to the latest
-- release or snapshot date of the sampled games.
-- local_date is the store's calendar date for release dates (no time zone on the
-- store page) and the UTC day for snapshot dates (the pipeline's day): see design.md 2.
CREATE TABLE dim_date (
    date_key        INTEGER PRIMARY KEY,          -- 20261003
    local_date      TEXT    NOT NULL UNIQUE,      -- '2026-10-03'
    year            INTEGER NOT NULL,
    quarter         INTEGER NOT NULL CHECK (quarter BETWEEN 1 AND 4),
    month           INTEGER NOT NULL CHECK (month BETWEEN 1 AND 12),
    day             INTEGER NOT NULL CHECK (day BETWEEN 1 AND 31),
    weekday         TEXT    NOT NULL CHECK (weekday IN ('Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat')),
    weekday_num     INTEGER NOT NULL CHECK (weekday_num BETWEEN 0 AND 6),   -- 0 = Sunday (strftime %w)
    is_weekend      INTEGER NOT NULL CHECK (is_weekend IN (0, 1)),
    is_holiday      INTEGER NOT NULL CHECK (is_holiday IN (0, 1)),          -- US federal holiday (or its observed day)
    holiday_name    TEXT,
    is_working_day  INTEGER NOT NULL CHECK (is_working_day IN (0, 1)),
    domain_period   TEXT,                                                   -- e.g. 'winter_holidays' (serving_config.DOMAIN_PERIODS)
    CHECK ((is_holiday = 1) = (holiday_name IS NOT NULL))
) STRICT;


-- dim_game: one row per sampled game (an app with a store page or a review snapshot),
-- with its latest cleaned attributes (type 1: design.md, section 3).
-- game_key is the core surrogate app_key, so it is stable across rebuilds.
CREATE TABLE dim_game (
    game_key             INTEGER PRIMARY KEY,         -- = app_clean.app_key
    steam_appid          INTEGER NOT NULL UNIQUE,     -- the source id
    resolved_appid       INTEGER NOT NULL,            -- app_resolved: identity decisions (data/mappings/app_identity.csv)
    store_name           TEXT,
    has_store_page       INTEGER NOT NULL CHECK (has_store_page IN (0, 1)),
    app_type             TEXT,
    release_date         TEXT,                        -- YYYY-MM-DD, only when the day is known
    release_date_key     INTEGER REFERENCES dim_date (date_key),   -- NULL when there is no full date
    release_year         INTEGER,                     -- full or partial date
    release_precision    TEXT NOT NULL,               -- day / month / quarter / year / none
    release_date_flag    TEXT,
    release_cohort       TEXT NOT NULL,               -- serving_config.RELEASE_COHORTS
    coming_soon          INTEGER,                     -- as on the latest store page
    is_free              INTEGER,
    price_initial_cents  INTEGER,                     -- list price, USD cents; NULL = no trusted price
    price_flag           TEXT,
    platform_windows     INTEGER,
    platform_mac         INTEGER,
    platform_linux       INTEGER,
    is_indie             INTEGER NOT NULL CHECK (is_indie IN (0, 1)),
    genre_count          INTEGER NOT NULL             -- genres of kind 'genre' on the latest store page
) STRICT;


-- dim_genre: one row per Steam genre id, with its cleaned label and what it describes.
CREATE TABLE dim_genre (
    genre_key       INTEGER PRIMARY KEY,              -- = genre_clean.genre_key
    steam_genre_id  INTEGER NOT NULL UNIQUE,
    genre           TEXT,
    kind            TEXT                               -- genre / business_model / release_status (genre_kind.csv)
) STRICT;


-- bridge_game_genre: one row per sampled game per Steam genre listed on its latest store page.
CREATE TABLE bridge_game_genre (
    game_key   INTEGER NOT NULL REFERENCES dim_game (game_key),
    genre_key  INTEGER NOT NULL REFERENCES dim_genre (genre_key),
    PRIMARY KEY (game_key, genre_key)
) STRICT;


-- fact_game_snapshot: one row per sampled game per UTC snapshot day.
-- Additivity (design.md, section 2):
--   total_* and trusted_* review counts are cumulative: SEMI-ADDITIVE (sum across
--   games on one day, never across days); is_* columns are ADDITIVE counts of games;
--   share_pct, review_score and age_days are NON-ADDITIVE (share_pct is stored with
--   its parts trusted_positive / trusted_reviews).
CREATE TABLE fact_game_snapshot (
    game_key           INTEGER NOT NULL REFERENCES dim_game (game_key),
    snapshot_date_key  INTEGER NOT NULL REFERENCES dim_date (date_key),
    snapshot_date      TEXT    NOT NULL,              -- UTC day, as in review_snapshot_clean (degenerate key)
    total_positive     INTEGER,                       -- cleaned counts; NULL = not trusted by cleaning
    total_negative     INTEGER,
    total_reviews      INTEGER,
    has_reviews        INTEGER NOT NULL CHECK (has_reviews IN (0, 1)),
    is_trusted_share   INTEGER NOT NULL CHECK (is_trusted_share IN (0, 1)),   -- the quality filter, applied once
    trusted_positive   INTEGER NOT NULL CHECK (trusted_positive >= 0),        -- = total_positive if trusted, else 0
    trusted_reviews    INTEGER NOT NULL CHECK (trusted_reviews >= 0),         -- = total_reviews  if trusted, else 0
    share_pct          REAL,                          -- 100 * trusted_positive / trusted_reviews; NULL if not trusted
    review_score       INTEGER,                       -- Steam's 1-9 score, only when trusted
    is_released        INTEGER NOT NULL CHECK (is_released IN (0, 1)),        -- released on the snapshot day
    age_days           INTEGER,                       -- snapshot day - release date; NULL without a full date
    is_latest          INTEGER NOT NULL CHECK (is_latest IN (0, 1)),          -- the game's newest snapshot
    PRIMARY KEY (game_key, snapshot_date_key),
    CHECK (trusted_positive <= trusted_reviews),
    CHECK ((is_trusted_share = 1) = (share_pct IS NOT NULL))
) STRICT;
