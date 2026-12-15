# steam-catalog-trends-pipeline
# Steam Catalog Trends by Release Year

## The question

This project looks at how the Steam game catalogue has changed by release year: how many games were released each year and which genres rose or fell. We also want to predict a game's share of positive reviews from its release year, price, genres and platform support. Repeated snapshots of review counts will show how satisfaction and popularity evolve over time. The findings could help a small developer decide which genre and price point to target.

## Data sources

All three come from Steam (Valve Corporation). Full source cards: [docs/sources.md](docs/sources.md).

- **App list** - every app on Steam (`IStoreService/GetAppList`, API key required)
- **App details** - store page data per app (`store.steampowered.com/api/appdetails`)
- **Review summary** - review counts per app (`store.steampowered.com/appreviews`)

Attribution: data provided by Steam / Valve Corporation. Valve and Steam are trademarks of Valve Corporation; this project is not endorsed by or affiliated with Valve (Steam Web API Terms of Use).

Raw data is **not committed** (`data/raw/` is git-ignored) until the terms are confirmed to allow redistribution. Run the script to regenerate it.

## How to run

Requires Python 3.9+.

```bash
git clone <repository-url>
cd <repository-folder>

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env             # Windows: copy .env.example .env
# open .env and set STEAM_API_KEY (free key: https://steamcommunity.com/dev/apikey)

python src/ingest.py
```

Environment variables (all listed in `.env.example`):

| Variable | Meaning | Default |
|---|---|---|
| `STEAM_API_KEY` | Steam Web API key (**required**) | - |
| `MAX_APPS` | Apps fetched per run, `0` = all (many hours) | 300 |
| `SAMPLE_SEED` | Seed for the random sample | 42 |
| `REQUEST_DELAY_SECONDS` | Pause between apps (rate limit ~200 req / 5 min) | 1.6 |
| `REQUEST_TIMEOUT` | Seconds before a request times out | 30 |
| `MAX_RETRIES` | Retries on 429 / 5xx / network errors | 5 |
| `BACKOFF_BASE_SECONDS`, `BACKOFF_MAX_SECONDS` | Exponential backoff settings | 5, 120 |
| `RAW_DATA_DIR` | Output folder | `data/raw` |

Each run saves new files named `<UTC timestamp>_<appid>.json` under `data/raw/applist/`, `data/raw/appdetails/` and `data/raw/appreviews/`. Earlier files are never overwritten. At the end the script prints a run summary (files saved and problems per source). Exit code is `0` if healthy, `1` if there were failures, `2` for authentication or configuration errors.

## How to build the database (M2)

From a fresh clone, with the landed raw data in `data/raw/` (run `python src/ingest.py` first if that folder is empty):

```bash
python src/load.py      # builds data/steam_catalog.db from data/raw/ - never calls the API
python src/load.py      # run it again: 0 new rows, nothing changes (the load is idempotent)
python src/checks.py    # six checks on a temporary copy of the database; prints PASS/FAIL
```

- Needs Python 3.9+ whose SQLite is 3.37 or newer (STRICT tables). Check with `python -c "import sqlite3; print(sqlite3.sqlite_version)"`. `load.py`, `db.py` and `checks.py` use only the standard library.
- Run every command from the repository root. Optional flags: `--db <file>` and `--raw <folder>`.
- `data/steam_catalog.db` is derived data and is **not committed** (`data/*.db` is in `.gitignore`); anyone with the raw data rebuilds it with the commands above.
- `load.py` exits with `0` and `STATUS: COMPLETE`, or with `1` and `STATUS: FAILED - rolled back` (nothing from that run is written). `checks.py` exits with `0` only if all six checks pass.

Run summary of the first load on the M1 data:

```
files read:          204 raw files (2026-10-03T11:38:10Z .. 2026-10-03T11:42:08Z)
                     applist 4 | appdetails 100 | appreviews 100
apps:                190,242 in database (190,242 new this run)
app_details:         100 in database (+100 this run)
genres:              12 in database (12 new this run)
categories:          49 in database (49 new this run)
developers:          107 in database (107 new this run)
publishers:          101 in database (101 new this run)
app links:           genre 283 (+283) | category 508 (+508) | developer 107 (+107) | publisher 101 (+101)
review_snapshots:    100 in database (+100 this run)
superseded:          0 older retrievals of an already-seen key (latest retrieved_at wins)
values cleaned:      46
                           18  app.name: empty text -> NULL
                           27  app_detail.release_date: not a full date (e.g. 'Coming soon', 'Q4 2026') -> NULL
                            1  app_detail.required_age: text -> integer
quarantined:         0 records this run (0 new), 0 in quarantine table
foreign_key_check:   OK
STATUS: COMPLETE
```

The second run prints the same, with `0 new this run` / `+0` on every line.

## Data model

SQLite database built by `src/load.py` from `sql/schema.sql`. All tables are `STRICT`. Every entity has a surrogate key (`*_key INTEGER PRIMARY KEY`) and keeps the source identifier as `NOT NULL UNIQUE`. Every relationship is a declared foreign key, enforced on every connection (`PRAGMA foreign_keys = ON` in `src/db.py`). Every table has `retrieved_at`: the UTC timestamp of the landed raw file the row came from, taken from its file name. Timestamps are ISO 8601 UTC text (`2026-10-03T11:38:18Z`); dates are `YYYY-MM-DD`.

### ER diagram

```mermaid
erDiagram
    APP ||--o| APP_DETAIL : "has store page"
    APP ||--o{ REVIEW_SNAPSHOT : "reviews observed"
    APP_DETAIL ||--o{ APP_GENRE : "listed under"
    GENRE ||--o{ APP_GENRE : "contains"
    APP_DETAIL ||--o{ APP_CATEGORY : "listed under"
    CATEGORY ||--o{ APP_CATEGORY : "contains"
    APP_DETAIL ||--o{ APP_DEVELOPER : "made by"
    DEVELOPER ||--o{ APP_DEVELOPER : "makes"
    APP_DETAIL ||--o{ APP_PUBLISHER : "published by"
    PUBLISHER ||--o{ APP_PUBLISHER : "publishes"

    APP {
        INTEGER app_key PK
        INTEGER steam_appid UK
        TEXT name
        TEXT last_modified_at
        INTEGER price_change_number
        TEXT retrieved_at
    }
    APP_DETAIL {
        INTEGER app_key PK, FK
        TEXT store_name
        TEXT app_type
        INTEGER is_free
        INTEGER required_age
        TEXT release_date
        TEXT release_date_text
        INTEGER coming_soon
        TEXT price_currency
        INTEGER price_initial_cents
        INTEGER price_final_cents
        INTEGER discount_percent
        INTEGER platform_windows
        INTEGER platform_mac
        INTEGER platform_linux
        INTEGER metacritic_score
        INTEGER recommendations_total
        TEXT retrieved_at
    }
    REVIEW_SNAPSHOT {
        INTEGER app_key PK, FK
        TEXT snapshot_date PK
        INTEGER total_positive
        INTEGER total_negative
        INTEGER total_reviews
        INTEGER review_score
        TEXT review_score_desc
        TEXT retrieved_at
    }
    GENRE {
        INTEGER genre_key PK
        INTEGER steam_genre_id UK
        TEXT description
        TEXT retrieved_at
    }
    CATEGORY {
        INTEGER category_key PK
        INTEGER steam_category_id UK
        TEXT description
        TEXT retrieved_at
    }
    DEVELOPER {
        INTEGER developer_key PK
        TEXT name UK
        TEXT retrieved_at
    }
    PUBLISHER {
        INTEGER publisher_key PK
        TEXT name UK
        TEXT retrieved_at
    }
    APP_GENRE {
        INTEGER app_key PK, FK
        INTEGER genre_key PK, FK
        TEXT retrieved_at
    }
    APP_CATEGORY {
        INTEGER app_key PK, FK
        INTEGER category_key PK, FK
        TEXT retrieved_at
    }
    APP_DEVELOPER {
        INTEGER app_key PK, FK
        INTEGER developer_key PK, FK
        TEXT retrieved_at
    }
    APP_PUBLISHER {
        INTEGER app_key PK, FK
        INTEGER publisher_key PK, FK
        TEXT retrieved_at
    }
    QUARANTINE {
        INTEGER quarantine_key PK
        TEXT source
        TEXT source_file UK
        TEXT record_ref UK
        INTEGER steam_appid
        TEXT reason
        TEXT detail
        TEXT retrieved_at
    }
```

(`source_file` + `record_ref` together are unique in `QUARANTINE`.)

### Grain of every table

| Table | One row means |
|---|---|
| `app` | one Steam app in the catalogue (`IStoreService/GetAppList`), latest landed version |
| `app_detail` | the latest retrieved store page of one sampled app (type 1: a newer retrieval overwrites it) |
| `genre` | one Steam store genre (Steam's numeric genre id) |
| `category` | one Steam store category (Steam's numeric category id) |
| `developer` | one developer name |
| `publisher` | one publisher name |
| `app_genre` | one app listed under one genre on its latest store page |
| `app_category` | one app listed under one category on its latest store page |
| `app_developer` | one app credited to one developer on its latest store page |
| `app_publisher` | one app credited to one publisher on its latest store page |
| `review_snapshot` | the review counts of one app on one UTC day (the latest retrieval of that day) |
| `quarantine` | one landed record the loader could not load, with the reason |

### Decisions and findings

**Keys.** Tested on the landed raw files of the 2026-10-03 run before writing the schema:

- `app` - natural key `steam_appid`. 190,242 entries across the 4 app-list pages, **0 duplicated appids**.
- `app_detail` - one store page per app. 100 files, 100 distinct appids, and `data.steam_appid` equals the requested appid in all 100.
- *Does the key always mean the same thing?* The app-list `name` and the store `name` differ for 3 of the 100 apps (e.g. `寻宝猎手Hoard Seeker` vs `Hoard Seeker`): the app list often has the native-language title, the store page (requested with `l=english`) the English one. They are different attributes, so both are kept: `app.name` and `app_detail.store_name`.
- `genre` / `category` - Steam's ids are the natural keys. Each of the 12 genre ids and each of the 49 category ids maps to exactly one description.
- `developer` / `publisher` - Steam gives no id, so the trimmed name is the natural key (107 developers, 101 publishers). No two names differ only by upper/lower case.
- `review_snapshot` - key `(app_key, snapshot_date)`. The M1 run fetched every app once, so there are no duplicates yet. The rule "a later retrieval of the same app on the same day wins, whatever order the files are read in" was tested with extra files in a copy of `data/raw/`.
- *Does every reference resolve?* 100 of 100 store pages and 100 of 100 review responses refer to an appid that is in the app list, so nothing is quarantined.

**Missing values.** What a missing or non-numeric value means in this source, and what the loader does:

- `release_date` - 27 of 100 store pages have no full date: `Coming soon` (11), `To be announced` (9), a year only (`2026` ×3, `2027`), `October 2026`, `November 2026`, `Q4 2026`. All 27 are unreleased games (`coming_soon = 1`): the date is *not announced precisely*, not lost. The loader stores `release_date = NULL`, keeps the original text in `release_date_text` and counts them. Turning partial dates into years is cleaning (M3).
- Price - `price_overview` is missing for 40 apps: 12 free games and 28 unreleased paid games that have no price yet. NULL price means "no price on the store page", **not 0**.
- `app.name` - 18 catalogue entries have an empty name: stored as NULL and counted.
- `required_age` - Steam sends a number, but once the text `"16"`: converted to 16 and counted. Values that cannot be converted would become NULL and be counted.
- `metacritic_score` (1 of 100) and `recommendations_total` (9 of 100) are mostly absent: NULL = not provided by Steam.
- One app has no `publishers` field: it simply has no `app_publisher` row.
- Review counts - 35 apps have 0 reviews; that is a real zero, stored as 0. The positive share is then undefined, so the query uses `NULLIF(…, 0)`.

**Unknown references.** A store page or review response for an appid that is in no landed app list goes to `quarantine` (reason `unknown_app`). It is not dropped and does not crash the load, because it may well be a real app that appeared after the app list was fetched. If a later app list contains the app, the next load loads the record and removes it from quarantine. A store response with `success: false` (no store page) goes to quarantine as `no_store_data`. A raw file that is not valid JSON is treated differently: the landed data is damaged, so the whole load stops and is rolled back (`STATUS: FAILED`). This is what the atomicity check in `src/checks.py` exercises.

**Change over time.** Names, prices, discounts, genres and platforms can change. For M2 these are type 1: the most recently retrieved version wins, decided by `retrieved_at` (and `ON CONFLICT … DO UPDATE … WHERE excluded.retrieved_at >= retrieved_at`, so an older file loaded later can never overwrite newer data). The links of an app (genres, categories, developers, publishers) are re-synced from its winning store page. Review counts are kept as history instead: one `review_snapshot` row per app per day. A studio that renames itself would appear as a new developer, because Steam has no developer id.

**Known issues.**

- Only 100 of the 190,242 catalogue apps have store details and reviews (`MAX_APPS` sample in M1). Results describe that sample; years with 1-3 games are noisy.
- There is a single landing run (2026-10-03), so `review_snapshot` has one day so far.
- `review_score` is 0 for 23 apps that do have reviews. All 23 have fewer than 10 reviews, and Steam writes e.g. `"5 user reviews"` in `review_score_desc` instead of a rating; every app with 10 or more reviews has a score. A score of 0 means "too few reviews", not "worst".
- 3 games have a full release date after the retrieval date (announced dates, `coming_soon = 1`).
- Steam sends genre ids as text (`"23"`) but category ids as numbers; the loader converts both to integers.
- The release-date parser expects English dates (`Oct 17, 2017`), which is what `l=english` returns.
- Developer and publisher names are free text, so one studio could appear under two spellings. None was found in this sample.
- All 100 sampled apps are `type = game`; M1 called `GetAppList` with its default filters, which list games.

### Analytical query

`sql/queries/01_releases_by_year.sql` answers the M0 question "how does the catalogue change by release year?":

```sql
-- Result grain: one row per release year (YYYY), plus one row 'no full date'.
-- app_detail has one row per app, so COUNT(*) per year counts each game once.
-- review_snapshot has one row per app per day: latest_review keeps only each
-- app's most recent snapshot BEFORE the join, so the join cannot multiply games.
-- positive_share_pct = SUM(positive) / SUM(reviews): review-weighted.
WITH latest_review AS (
    SELECT app_key, total_positive, total_reviews,
           ROW_NUMBER() OVER (PARTITION BY app_key ORDER BY snapshot_date DESC) AS rn
    FROM review_snapshot
),
games AS (
    SELECT d.app_key,
           COALESCE(SUBSTR(d.release_date, 1, 4), 'no full date') AS release_year,
           d.coming_soon, d.is_free, d.price_initial_cents,
           r.total_positive, r.total_reviews
    FROM app_detail AS d
    LEFT JOIN latest_review AS r ON r.app_key = d.app_key AND r.rn = 1
    WHERE d.app_type = 'game'
)
SELECT release_year,
       COUNT(*)                                                         AS games,
       SUM(CASE WHEN coming_soon = 1 THEN 1 ELSE 0 END)                 AS not_yet_released,
       SUM(CASE WHEN is_free = 1 THEN 1 ELSE 0 END)                     AS free_games,
       ROUND(AVG(CASE WHEN is_free = 0 THEN price_initial_cents END) / 100.0, 2)
                                                                        AS avg_list_price_usd,
       SUM(CASE WHEN total_reviews > 0 THEN 1 ELSE 0 END)               AS games_with_reviews,
       SUM(total_reviews)                                               AS reviews,
       ROUND(100.0 * SUM(total_positive) / NULLIF(SUM(total_reviews), 0), 1)
                                                                        AS positive_share_pct
FROM games
GROUP BY release_year
ORDER BY release_year;
```

Output:

| release_year | games | not_yet_released | free_games | avg_list_price_usd | games_with_reviews | reviews | positive_share_pct |
|---|---|---|---|---|---|---|---|
| 2013 | 1 | 0 | 0 | 5.99 | 1 | 463 | 83.6 |
| 2015 | 1 | 0 | 0 | 0.99 | 1 | 11158 | 93.1 |
| 2016 | 3 | 0 | 1 | 1.49 | 3 | 727 | 55.3 |
| 2017 | 4 | 0 | 0 | 18.49 | 4 | 19791 | 74.4 |
| 2018 | 7 | 0 | 1 | 2.57 | 7 | 137 | 66.4 |
| 2019 | 3 | 0 | 2 | 0.99 | 3 | 404 | 91.1 |
| 2020 | 5 | 0 | 0 | 9.39 | 5 | 662 | 82.2 |
| 2021 | 6 | 0 | 0 | 6.32 | 6 | 575 | 72.9 |
| 2022 | 9 | 0 | 1 | 8.49 | 8 | 151 | 77.5 |
| 2023 | 1 | 0 | 0 | 4.99 | 1 | 102 | 52.0 |
| 2024 | 10 | 0 | 3 | 7.42 | 10 | 1545 | 70.6 |
| 2025 | 7 | 0 | 2 | 2.79 | 6 | 450 | 76.4 |
| 2026 | 16 | 3 | 0 | 10.14 | 10 | 5930 | 89.1 |
| no full date | 27 | 27 | 2 | NULL | 0 | 0 | NULL |

`sql/queries/02_genre_share_by_year.sql` adds the genre view (one row per release year and genre; a game with several genres is counted in each, and the share divides by the games of that year counted before the genre join).

## Data Quality (M3)

The most important finding is a sentinel: Steam writes `review_score = 0` for every game with fewer than 10 reviews (58 of the 100 sampled games), so 0 means "no score shown", not "worst score"; the cleaned layer turns it into NULL with a flag, and positive-share results only describe the 42 games with a usable score. The 27 games without a full release date are all unreleased (7 still give a year), and the 40 missing prices are all free or unreleased games. Two category ids share one label each, one arrives as an untranslated localisation key, `Free To Play` and `Early Access` are not genres, and two publisher names are misspellings of a developer on the same app: every such decision is a reviewed row in `data/mappings/*.csv`. Three games with unusually many reviews (ELEX, Timberman, Life is Strange: Reunion) are flagged and kept. Full report: [docs/cleaning_report.md](docs/cleaning_report.md); profile: [notebooks/m3_profile.ipynb](notebooks/m3_profile.ipynb).

Build and check everything from a fresh clone with the landed raw data:

```bash
python src/load.py        # raw files -> M2 tables (data/steam_catalog.db)
python src/clean.py       # M2 tables -> cleaned layer + mapping tables; prints flag counts, STATUS
python src/validate.py    # 20 expectations: PASS / WARN / STOP; exits 1 on any STOP
```

- `clean.py` only reads the M2 tables (it fingerprints them before and after every run), rebuilds the cleaned layer in one transaction (a failure rolls everything back), and gives the same tables when run twice. Thresholds are in `src/clean_config.py`, decisions in `data/mappings/`.
- `python src/validate.py --prove-stops` breaks each STOP check once on a temporary copy and confirms it stops; `--run-time 2026-11-20T08:10Z` fixes the time freshness is measured against (M5; it replaced `--as-of`).
- The notebook needs `pip install -r requirements.txt` (pandas, matplotlib, Jupyter) and runs top to bottom on a fresh build: `jupyter nbconvert --to notebook --execute --inplace notebooks/m3_profile.ipynb`.
- For analysis (M4), use the views: `game_clean_v` (one row per sampled game with its latest review snapshot), `app_genre_clean_v` (genres with their `kind`), `app_company_clean_v` (canonical developer / publisher names) and `app_resolved`.

## Exploration (M4)

![2025-26 games: +13 points vs older, but only 8 of 20 are rated](figures/fig5_cohort_comparison.png)

Across the 42 released games with at least 10 reviews, the median game gets 80.9 % positive reviews; cleaning matters, because the raw tables give 75.5 % (games with 1-9 reviews and the `review_score = 0` sentinel pull it down). *Exploratory:* games released in 2025-26 have a higher median share than older ones (+12.7 points, 95 % bootstrap interval +0.4 to +27.4), but only 8 of the 20 released 2025-26 games are rated so far, the gap shrinks to +6 points (interval across zero) among games with 50+ reviews, and it was the largest of about 14 comparisons we looked at, so it is a hypothesis for later snapshots, not a trend. *Exploratory:* neither popularity nor list price is related to the positive share (Spearman 0.11 and 0.08). Full analysis, coverage rules, flag filters and findings table: [docs/eda_report.md](docs/eda_report.md); notebook: [notebooks/m4_eda.ipynb](notebooks/m4_eda.ipynb).

Reproduce everything from a fresh clone with the landed raw data (`pip install -r requirements.txt` first):

```bash
python src/load.py
python src/clean.py
python src/validate.py
jupyter nbconvert --to notebook --execute --inplace notebooks/m4_eda.ipynb
```

- The notebook opens the database read-only, hashes all 23 tables before and after and stops if they differ, and writes the five figures in `figures/`.
- Parameters (flag filters, cohorts, coverage rules, bin widths, bootstrap seed) are in its first code cell; the queries it reuses are `sql/queries/03`-`07`, loaded by name with bound parameters.

## Pipeline (M5)

One command runs every step - ingest -> load -> clean -> validate (M6: build_serving and validate_serving after clean; M7: build_training and validate_training before validate, train_model last) - each as its own process:

```bash
python src/run_pipeline.py                  # fetch, load, clean, validate
python src/run_pipeline.py --skip-ingest    # rebuild from landed raw data (no network)
python src/monitor.py                       # is it healthy?
```

- **Schedule:** every 6 hours (00:07, 06:07, 12:07, 18:07 UTC), `monitor.py` 20 minutes after each run, on Yasin Gündoğan's Mac (macOS, cron, Europe/Istanbul = UTC+3). The schedule is code: [`ops/crontab.txt`](ops/crontab.txt) (cron) or `ops/task_scheduler.xml` (Windows, created by [`ops/register_tasks.ps1`](ops/register_tasks.ps1)).
- **Nothing lost:** each run fetches every panel app that has no snapshot for the UTC day yet, and the app list since the last complete one minus 48 h, so a missed or failed run is healed by the next. Loading is a full reload with guarded upserts (the newest `retrieved_at` wins whatever the load order); cleaning is a full rebuild. Backfill = `python src/run_pipeline.py --skip-ingest` (add `--fresh --run-time T` to rebuild the database as the run at `T` left it).
- **When it fails:** the runner stops at the first failing step and exits with that step's code (124 = timed out, 75 = another run in progress); every step that ran is a row in `pipeline_run` in `data/pipeline_log.db`, and the last line says which step failed. `monitor.py` runs separately, reads the run log and the database read-only, and raises an ALARM (exit 1) for a missing success, a gap between runs, an incomplete day or stale data. Design, operations, evidence and what can still go wrong: [docs/pipeline.md](docs/pipeline.md).

## Serving layer (M6)

Tables designed for the questions, built by the pipeline from the cleaned layer and checked before anyone reads them. Every rule M4 repeated in each query (the flag filter, the latest UTC snapshot, "released on that day", the 10-review and 5-game coverage rules, cohorts, the calendar) is applied once, in the build. It is a star:

- `fact_game_snapshot` - one row per sampled game per UTC snapshot day (review counts with their additive parts `trusted_positive` / `trusted_reviews`, `is_trusted_share`, `is_released`, `is_latest`).
- `dim_game` - one row per sampled game, with its latest cleaned attributes (type 1) and its release cohort.
- `dim_date` - one row per calendar date from the earliest release date to the latest release or snapshot date (weekday, US federal holidays, working days, the winter holiday window).
- `dim_genre` - one row per Steam genre id.
- `bridge_game_genre` - one row per sampled game per Steam genre listed on its latest store page.

Diagram, the five questions it serves, the history decisions, plans, times, the 100x benchmark and the failure drills: [docs/design.md](docs/design.md).

```bash
python src/run_pipeline.py --skip-ingest      # rebuilds core and serving layer, then validates
python src/measure.py                         # sizes, plans and times quoted in docs/design.md
python src/make_bench.py --index-cost         # the 100x answer and the candidate index's cost (scratch DB)
python src/history_evidence.py                # has any game attribute changed? (raw store pages)
python src/validate_serving.py --prove-stops  # each serving STOP check made to fail once (temporary copies)
```

- `src/build_serving.py` runs inside `run_pipeline.py` after `clean.py`, as its own process logged in `pipeline_run`; it drops and recreates the five tables in one transaction (a failure keeps the previous version), reads no clock, and two runs on the same data give the same sha256. `src/validate_serving.py` runs right after it (STOP = exit 1).
- Rules live in `src/serving_config.py`; the drills (`SERVING_DRILL=<name>`) are off by default.

## Model (M7)

We predict **how many new reviews each panel game gets tomorrow** (the change in its total between two daily UTC
snapshots) **for each of the 100 panel games, when today's snapshot has landed**, so the daily check before the M8
figures can flag a game whose day is far from normal (a review bomb, a sale spike, or a broken feed for one app).
Problem card, leakage audit, baselines, tuning, diagnosis, ceiling and results: [docs/model_report.md](docs/model_report.md).

<!-- card:readme -->
*(written by `src/train_model.py` from the model card on the first run with enough days)*
<!-- /card:readme -->

```bash
python src/run_pipeline.py --skip-ingest      # rebuilds serving layer, training table, model and card
cat models/next_day_reviews.json              # every number in docs/model_report.md
python src/validate_training.py --prove-stops # each training STOP drill made to fail once (temporary copies)
```

- `src/build_training.py` (serving layer -> `train_game_day`, one transaction, features from the calendar day before)
  and `src/validate_training.py` (STOP checks) run after `validate_serving.py`; `src/train_model.py` runs last and
  refits only when the training table or the model code changed (docs/pipeline.md, "M7").
- Rules and grids: `src/model_config.py`; the model object: `src/model_lib.py` (load the `.joblib` with it on the path).

## Repository structure

```
.
├── README.md
├── .gitignore              # also ignores the database file (data/*.db)
├── .env.example            # variable names with placeholder values
├── requirements.txt
├── sql/
│   ├── schema.sql          # M2: every table, STRICT, safe to run more than once
│   ├── clean_schema.sql    # M3: cleaned tables, mapping tables and views (STRICT)
│   ├── serving_schema.sql  # M6: the star (fact_game_snapshot, dim_game, dim_date, dim_genre, bridge_game_genre)
│   ├── training_schema.sql # M7: train_game_day (one row per game per target day) + training_build
│   └── queries/            # M2 + M4: analytical queries (grain and flag filter stated at the top)
├── ops/
│   ├── crontab.txt         # M5: the schedule (cron), or task_scheduler.xml on Windows
│   ├── register_tasks.ps1  # M5: registers + exports the Windows tasks
│   ├── run_scheduled.bat   # M5: what Task Scheduler runs (pipeline) ...
│   ├── run_monitor.bat     #     ... and the monitor
│   └── drill_old_file.py   # M5: failure drill "an old file re-loaded"
├── src/
│   ├── run_pipeline.py     # M5: one command: ingest -> load -> clean -> build_serving -> validate_serving -> validate
│   ├── monitor.py          # M5: checks from outside: last success, gaps, completeness, freshness
│   ├── ingest.py           # M1: lands raw API responses in data/raw/ (M5: heals itself after missed runs)
│   ├── db.py               # M2: connect() (foreign keys ON, refuses to create a missing DB); M5: run-time clock, drills
│   ├── load.py             # M2: raw files -> database (idempotent, atomic, parameterised)
│   ├── checks.py           # M2: six checks against a temporary copy of the database
│   ├── clean_config.py     # M3: every cleaning / validation threshold, named and commented
│   ├── clean.py            # M3: M2 tables -> cleaned layer (idempotent, atomic, parameterised)
│   ├── validate.py         # M3: data-quality expectations, PASS / WARN / STOP
│   ├── serving_config.py   # M6: every serving rule (filter, cohorts, calendar, drills) in one place
│   ├── build_serving.py    # M6: cleaned layer -> serving layer, one transaction
│   ├── validate_serving.py # M6: serving layer vs cleaned layer (reconciliation, once, dimensions, additivity, calendar)
│   ├── measure.py          # M6: read-only; every number in docs/design.md
│   ├── make_bench.py       # M6: synthetic 100x serving layer in a scratch database; index cost
│   ├── history_evidence.py # M6: attribute changes across the landed store pages (type 1 / 2 evidence)
│   ├── model_config.py     # M7: the problem, split, grids, guard, bootstrap and drills in one place
│   ├── build_training.py   # M7: serving layer -> training table, one transaction
│   ├── validate_training.py# M7: STOP checks on the training table (+ --prove-stops)
│   ├── model_lib.py        # M7: LevelAnomalyModel (level + Pipeline), baselines, rolling origins, bootstrap
│   ├── train_model.py      # M7: baselines, tuning on training days, one test, model + card + report blocks
│   └── explore.py          # M4: read-only connection, saved queries, figure saving, bootstrap
├── notebooks/
│   ├── m3_profile.ipynb    # M3: profile of the M2 tables, committed with outputs
│   └── m4_eda.ipynb        # M4: exploratory analysis, committed with outputs
├── figures/                # M4: written by notebooks/m4_eda.ipynb
├── models/
│   ├── next_day_reviews.joblib  # M7: the fitted model (written by src/train_model.py)
│   └── next_day_reviews.json    # M7: the model card (every number in docs/model_report.md)
├── data/
│   ├── raw/                # landed responses, exactly as received
│   ├── mappings/           # M3: one CSV per decision table (decided_by, decided_at, note)
│   ├── steam_catalog.db    # built by src/load.py + src/clean.py (not committed)
│   └── pipeline_log.db     # M5: run log, table pipeline_run (not committed; submitted separately)
└── docs/
    ├── sources.md          # data source cards
    ├── cleaning_report.md  # M3: issues register, flags, decisions, validation (+ I-18 from M4)
    ├── pipeline.md         # M5: pipeline design, operations, evidence
    ├── design.md           # M6: serving layer design, history, physical design, validation
    ├── model_report.md     # M7: problem card, leakage audit, evaluation, diagnosis, ceiling, results
    └── eda_report.md       # M4: exploratory analysis report
```

## Status

M7 — model trained by the pipeline since ✎<date of the first run with the M7 steps>; evaluation in [docs/model_report.md](docs/model_report.md).
M6 — serving layer built by the pipeline since 2026-12-11; design justified in [docs/design.md](docs/design.md). (M5: pipeline running on a schedule since 2026-11-30.)

## Team

| Name | GitHub |
|---|---|
| Yasin Gündoğan | @yasingundogan |
| Muhammet Mustafa Sarıbuğa | @se-220717006 |
| Emre Kahraman | @EmreKa-0 |
