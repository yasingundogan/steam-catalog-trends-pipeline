# Serving Layer Design — Steam Catalog Trends by Release Year

Milestone M6 · Lifecycle stage: STORE, designed for the questions ·
Build: [`src/build_serving.py`](../src/build_serving.py) · Schema: [`sql/serving_schema.sql`](../sql/serving_schema.sql) ·
Rules: [`src/serving_config.py`](../src/serving_config.py) · Checks: [`src/validate_serving.py`](../src/validate_serving.py) ·
Numbers: [`src/measure.py`](../src/measure.py), [`src/make_bench.py`](../src/make_bench.py), [`src/history_evidence.py`](../src/history_evidence.py)

> **Before the `m6` tag — delete this box afterwards.** Every output pasted below comes from a fresh
> `python src/run_pipeline.py --skip-ingest --fresh --run-time 2026-12-11T12:07Z` build of the raw data that is in the
> repository (the M1 landing: 100 apps, one snapshot day). The scheduled machine has daily snapshots since
> 2026-11-30. On that machine, on the day we tag, run the commands in section 4 (*measure.py output*), section 3
> (*Evidence of change*) and section 5 (`--prove-stops`) and replace the four pasted blocks; then update the
> numbers in the tables that quote them (rows, rows per day, the 100× date, the change counts).

## 1. The questions

Taken from the M4 report ([eda_report.md](eda_report.md)) and the question we plan to model in M7. Every M4 query
repeated the same five rules; the column on the right says which.

| # | Question (for a non-programmer) | Asked how often, by whom | Rules the core query repeats |
|---|---|---|---|
| Q1 | For each release year: how many sampled games, how many are released, how many have a review share we trust, and what share of their reviews is positive? | every pipeline run (README table, monitor of coverage); every time the M4 notebook runs | **filter** (score `ok`, counts `ok`/`unusual_high`) · **clock** (latest UTC snapshot per game) · **coverage** (≥ 10 reviews; released on the day) · history (latest store page) |
| Q2 | What share of its reviews is positive for the *typical* game of each release cohort (2013-19, 2020-22, 2023-24, 2025-26)? — the M4 headline (F-04, F-05) | the report and the notebook; the M7 baseline | filter · clock · coverage (≥ 10 reviews; group rule ≥ 5 games) · **cohort calendar** · history |
| Q3 | Which genres make up each release year's games? (M0 question, `02_genre_share_by_year.sql`) | the report; once per run for the README | genre *kind* (`genre_kind.csv`: Free To Play and Early Access are not genres) · denominator before the many-to-many join · history (genres on the latest page) |
| Q4 | On which weekdays, holidays and seasons are games released? (M4 F-07, figure 3, Christmas window) | the report | **calendar** (weekday, US holidays, the 20 Dec - 2 Jan window — strftime knows none of the last two) · filter (`release_date_flag = 'ok'`, released) |
| Q5 | **M7:** day by day, how many released games in each cohort have reached 10 reviews, and how positive are they? (M4 "forward to modelling": what predicts reaching 10 reviews; compare games at the same age) | every day the schedule adds a snapshot; the M7 training table | filter · clock (UTC snapshot day) · coverage (released *on that day*) · **semi-additivity** (sum across games within a day, never across days) |

The queries that answer them today, against the core (cleaned) tables:

- **Q1** — `sql/queries/01_releases_by_year.sql` + `06_coverage_by_year.sql` (two queries, each with its own `latest_review` CTE, flag filter and `coming_soon` rule).
- **Q2** — `sql/queries/04_key_number_clean.sql` per cohort, i.e. `game_clean_v` + the flag filter bound as JSON + a cohort `CASE` written in the notebook. The full text is `Q2_CORE` in `src/measure.py` (shown side by side in section 4).
- **Q3** — `sql/queries/02_genre_share_by_year.sql` (on the M2 tables: it counted Free To Play and Early Access as genres) and the M4 notebook's `app_genre_clean_v` filter `kind = 'genre'`.
- **Q4** — `sql/queries/07_releases_by_month.sql` + pandas in the notebook for the weekday and a hand-typed list of Christmas dates.
- **Q5** — no query yet: M4 had one snapshot. It would need the flag filter, `ROW_NUMBER()` per game per day, the release-date-vs-snapshot rule and a cohort `CASE` again.

**What this table decided.** All five questions repeat the same filter and the same "latest snapshot / released on
that day" rules → they go into the fact table once (`is_trusted_share`, `trusted_*`, `is_released`, `is_latest`).
Q1, Q2, Q3 and Q5 slice by attributes of the game (release year, cohort, genre, price, platforms) → a game dimension.
Q4 groups by date attributes the raw data does not carry (US holidays, the winter window) → a date dimension.
Q3 needs the game ↔ genre many-to-many → a bridge with a genre dimension. Q5 needs one row per game **per day** →
that is the fact's grain.

## 2. The design

```mermaid
erDiagram
    DIM_DATE ||--o{ FACT_GAME_SNAPSHOT : "snapshot_date_key"
    DIM_DATE ||--o{ DIM_GAME : "release_date_key (NULL = no full date)"
    DIM_GAME ||--o{ FACT_GAME_SNAPSHOT : "game_key"
    DIM_GAME ||--o{ BRIDGE_GAME_GENRE : "game_key"
    DIM_GENRE ||--o{ BRIDGE_GAME_GENRE : "genre_key"

    FACT_GAME_SNAPSHOT {
        INTEGER game_key PK, FK
        INTEGER snapshot_date_key PK, FK
        TEXT snapshot_date "UTC day"
        INTEGER total_positive "semi-additive"
        INTEGER total_negative "semi-additive"
        INTEGER total_reviews "semi-additive"
        INTEGER has_reviews "additive"
        INTEGER is_trusted_share "additive"
        INTEGER trusted_positive "semi-additive, numerator"
        INTEGER trusted_reviews "semi-additive, denominator"
        REAL share_pct "non-additive"
        INTEGER review_score "non-additive"
        INTEGER is_released "additive"
        INTEGER age_days "non-additive"
        INTEGER is_latest "additive"
    }
    DIM_GAME {
        INTEGER game_key PK "= app_key"
        INTEGER steam_appid UK
        INTEGER resolved_appid
        TEXT store_name
        TEXT release_date
        INTEGER release_date_key FK
        INTEGER release_year
        TEXT release_cohort
        INTEGER coming_soon
        INTEGER is_free
        INTEGER price_initial_cents
        INTEGER platform_windows_mac_linux
        INTEGER is_indie
        INTEGER genre_count
    }
    DIM_DATE {
        INTEGER date_key PK "20261003"
        TEXT local_date UK
        INTEGER year_quarter_month_day
        TEXT weekday
        INTEGER is_weekend
        INTEGER is_holiday
        TEXT holiday_name
        INTEGER is_working_day
        TEXT domain_period
    }
    DIM_GENRE {
        INTEGER genre_key PK
        INTEGER steam_genre_id UK
        TEXT genre
        TEXT kind
    }
    BRIDGE_GAME_GENRE {
        INTEGER game_key PK, FK
        INTEGER genre_key PK, FK
    }
```

(`platform_windows_mac_linux` and `year_quarter_month_day` stand for three and four columns; full list in `sql/serving_schema.sql`.)

| Table | Grain (one sentence) | Built from | Rebuilt |
|---|---|---|---|
| `fact_game_snapshot` | One row per sampled game per UTC snapshot day. | `review_snapshot_clean` + `dim_game` | every run, one transaction |
| `dim_game` | One row per sampled game, with its latest cleaned attributes. | `app_clean`, `app_detail_clean`, `app_resolved`, `app_genre_clean_v` | every run |
| `dim_date` | One row per calendar date from the earliest release date to the latest release or snapshot date. | recursive CTE over that range + US holiday rules + `DOMAIN_PERIODS` | every run |
| `dim_genre` | One row per Steam genre id. | `genre_clean` | every run |
| `bridge_game_genre` | One row per sampled game per Steam genre listed on its latest store page. | `app_genre` ⋈ `dim_game` | every run |

The grain sentence is also the comment above each `CREATE TABLE`, and `PRIMARY KEY (game_key, snapshot_date_key)`
enforces the fact's grain: a second row for the same game and day cannot be inserted.

| Column | Table | Additive / semi-additive / non-additive | Stored with |
|---|---|---|---|
| `total_positive`, `total_negative`, `total_reviews` | fact | **semi-additive**: cumulative counts — sum across games on one day, never across days (summing two days counts every review twice) | — |
| `trusted_positive`, `trusted_reviews` | fact | **semi-additive** (as above); 0 when the share is not trusted, so they can be summed without a filter | they *are* the parts of the share |
| `share_pct` | fact | **non-additive** (a ratio) | `trusted_positive` / `trusted_reviews`: a coarser share is `SUM(trusted_positive) / SUM(trusted_reviews)` (review-weighted); a typical-game share is the median of `share_pct` (Q2) |
| `review_score` | fact | **non-additive** (an ordinal 1-9 label) | `trusted_positive`, `trusted_reviews` (Steam derives it from them) |
| `age_days` | fact | **non-additive** (a duration at one snapshot) | `snapshot_date_key`, `dim_game.release_date_key` |
| `has_reviews`, `is_trusted_share`, `is_released`, `is_latest` | fact | **additive** (0/1: summing counts games) | — |
| `price_initial_cents` | dim_game | **non-additive** (a price; averaged or medianed, never summed) | — |
| `genre_count` | dim_game | non-additive (an attribute) | `bridge_game_genre` |

**Rules applied in the build** (`src/serving_config.py`, applied once in `src/build_serving.py`):

| Rule | Where it was repeated before | Where it is now |
|---|---|---|
| **Quality filter**: share trusted only with `review_score_flag = 'ok'` and `review_counts_flag IN ('ok', 'unusual_high')` and reviews > 0 | queries 04, 05, the notebook (JSON params every time) | `fact.is_trusted_share`, `trusted_positive`, `trusted_reviews`, `share_pct` |
| **Clock**: a snapshot belongs to its UTC day (the pipeline's day, docs/pipeline.md); a release date is the store's calendar date, no time zone, nothing to convert | every query's `ROW_NUMBER() … ORDER BY snapshot_date DESC` | `fact.snapshot_date_key` (UTC day), `dim_game.release_date_key` (store date); `fact.is_latest` = the game's newest snapshot |
| **Coverage**, as columns, not filters: a game counts on a day if it is released that day; its share is valid with ≥ 10 reviews; a group needs ≥ 5 valid games | `coming_soon = 0` and flag filters in every query; the 5-game rule in pandas | `fact.is_released` (`coming_soon = 0` and release date ≤ snapshot day), `fact.is_trusted_share`; Q2 returns `meets_group_rule` instead of dropping cohorts. Nothing is filtered out of the fact |
| **Calendar**: weekday, US federal holidays (and observed days), working days, the winter holiday window | pandas `dt.dayofweek`, a hand-typed list of five dates | `dim_date` |
| **Cohorts**: release years grouped as in M4 | a `CASE` in the notebook | `dim_game.release_cohort` |
| **Genre kind**: Free To Play / Early Access are not genres | `app_genre_clean_v` + `kind = 'genre'`; query 02 forgot it | `dim_genre.kind`, `dim_game.is_indie`, `dim_game.genre_count` |
| **History**: the latest store page wins (type 1, section 3) | every join to `app_detail_clean` | `dim_game` |
| **Identity**: an appid decided to be the same game as another (`app_identity.csv`) | `app_resolved` view | `dim_game.resolved_appid` |

**Which place the calendar describes.** The store pages are requested in English with prices in USD — Steam's US
store — and Valve is a US company, so `dim_date` carries **US federal holidays** (computed from their rules in
`us_holidays()`, with the observed weekday for fixed holidays on a weekend; Juneteenth from 2021). The domain
period that matters for game releases is the Christmas holidays / Steam Winter Sale window that M4 examined
(20 December - 2 January, `domain_period = 'winter_holidays'`). We did **not** encode Steam's sale and Next Fest
dates: they move every year and we have no source for past years in the repository (section 6).

### Star or not

A star, because the questions need each part of it:

- **`dim_game`**: Q1, Q2, Q3 and Q5 slice by release year and cohort; Q2/M7 by price, `is_free`, platforms and Indie. Without it, every question joins `app_detail_clean`, `app_resolved` and the genre view and repeats the cohort `CASE`.
- **`dim_date`**: Q4 groups release dates by weekday, holiday and the winter window, and Q5 groups snapshots by day; holidays and the window are what `strftime` cannot compute.
- **`dim_genre` + `bridge_game_genre`**: Q3 is a many-to-many question. The bridge keeps the fact at its grain (a genre join on the fact would repeat a game once per genre — the fan-out M2 warned about in query 02).
- **One fact, not two.** The per-game-per-day snapshot answers all five questions; a separate "latest" table would be a second grain of the same facts, so the latest snapshot is a flag (`is_latest`) instead.
- **No conformed dimension yet**: there is one fact table. When M7 adds its training table, it will point at the same `dim_game` and `dim_date`.

## 3. History

The question for every attribute: *if it changed tomorrow, should last month's analysis change with it?*

| Entity | Attribute | Type 1 / 2 | Why |
|---|---|---|---|
| game | `store_name` | 1 | a title edit or a translation (e.g. `寻宝猎手Hoard Seeker` → `Hoard Seeker`, M2) is not a different game; no question groups by name |
| game | `app_type` | 1 | every sampled app is `game`; a change would be a Steam correction |
| game | `release_date`, `release_year`, `release_precision`, `release_date_flag` | 1 | a date that becomes known ("Coming soon" → a day) or is corrected replaces *missing or wrong* information: the game always belonged to its real year, and last month's cohort counts should be fixed, not kept. The time-dependent part — *was it released on that day?* — is in the fact (`is_released`, computed per snapshot day from the release date), not in a dimension version |
| game | `release_cohort` | 1 | derived from `release_year` |
| game | `coming_soon` | 1 | the latest page's status; history of the status is the fact's `is_released` per day |
| game | `is_free` | 1 (for now) | M4 uses it as a descriptor; a paid game that goes free-to-play would be a real business-model change → **type 2 if it ever happens** (none seen, below) |
| game | `price_initial_cents` (list price) | 1 (for now) | M4 used the list price on one day (F-06: no relation to the share). **M7 trigger:** if price becomes a predictor *at the age of the snapshot*, a list-price change must not rewrite earlier rows → type 2, built from the raw store pages (we keep them all). Discounts are not in the dimension at all: they change daily and are a one-day picture (M3 §8) |
| game | `platform_windows`, `_mac`, `_linux` | 1 | a port adds a platform; the questions describe what the game is now |
| game | `is_indie`, `genre_count` (and the bridge) | 1 | Steam's genre tags describe the game; a re-tag is a classification correction. Early Access leaving is a `release_status` kind, excluded from both |
| game | `resolved_appid` | 1 | an identity decision made by a person (`app_identity.csv`); a new decision applies to the whole history on purpose |
| genre | `genre`, `kind` | 1 | labels and our own classification decisions; a corrected label should change every report |
| date | every attribute | — | a calendar does not change; a corrected holiday rule rebuilds the whole table |

No attribute is type 2 today, so there is no versioned dimension, no `valid_from` / `valid_to`, and "one current
version per entity" is enforced as *one `dim_game` row per appid* (`UNIQUE (steam_appid)`) and *one `is_latest`
row per game*, both checked in section 5.

### Evidence of change

`load.py` keeps only the newest store page per app, but `ingest.py` lands one store page per panel app per UTC day
and never overwrites one (docs/pipeline.md), so `data/raw/appdetails/` is a full snapshot history. `src/history_evidence.py`
puts every landed page into an in-memory table and compares each attribute with the same app's previous page
(`LAG … OVER (PARTITION BY appid ORDER BY retrieved_at)`); the query is `CHANGES_SQL` in that file. Its core:

```sql
WITH x AS (SELECT appid, retrieved_at, json_extract(data, '$.name') AS store_name,
                  json_extract(data, '$.release_date.coming_soon') AS coming_soon,
                  json_extract(data, '$.price_overview.initial') AS price_initial_cents, ...   -- 13 attributes
           FROM snap WHERE success = 1),
l AS (SELECT x.*, ROW_NUMBER() OVER w AS k, LAG(store_name) OVER w AS p_store_name, ...
      FROM x WINDOW w AS (PARTITION BY appid ORDER BY retrieved_at)),
changes AS (SELECT 'store_name' AS attribute, appid, retrieved_at, p_store_name AS before, store_name AS after
            FROM l WHERE k > 1 AND p_store_name IS NOT store_name
            UNION ALL ...)
SELECT attribute, snapshot_pairs, COUNT(*) AS changes, COUNT(DISTINCT appid) AS apps_changed, MIN(example) ...
```

Result (`python src/history_evidence.py`):

```
landed store pages: 100 for 100 apps on 1 UTC day(s) (20261003T113818Z .. 20261003T114208Z); 0 apps have 2+ pages; 0 file(s) skipped

attribute                             pairs  changes  apps  example (appid @retrieved_at: before -> after)
app_type                                  0        0     0  -
coming_soon                               0        0     0  -
developers                                0        0     0  -
discount_percent (not in dim_game)        0        0     0  -
genres (ids)                              0        0     0  -
is_free                                   0        0     0  -
platform_linux                            0        0     0  -
platform_mac                              0        0     0  -
platform_windows                          0        0     0  -
price_initial_cents                       0        0     0  -
publishers                                0        0     0  -
release_date (text)                       0        0     0  -
store_name                                0        0     0  -

'pairs' = consecutive snapshots of the same app compared; 'apps' = apps with at least one change.
```

**What it says.** In the raw data in the repository every app has exactly one store page (the M1 run), so no change
*can* be observed yet: this is the "we can't know yet" result, not "nothing changed". The schedule has been landing a
page per app per day since 2026-11-30, so the snapshots exist and the same command answers the question on the
scheduled machine (box at the top). We expect `discount_percent` to change often (sales), `coming_soon` and the
release date for the 2026 games that get released, and the rest rarely; the decisions above already say what each
change does. If `is_free` or the list price change for any app, we revisit those two lines (type 2 for M7).

### Changes of identity

- **New version or new entity?** A Steam appid is never reused for another product, and a remaster or a "Reunion"
  edition gets its own appid (in our sample, *Life is Strange: Reunion* is appid 2624870, a store page of its own) — so a new appid is a **new entity**, and the
  same appid with a new name is the **same game, new attribute value** (type 1 above).
- The one place where two appids may be one game is `data/mappings/app_identity.csv` (M3, method `name_key`). All 9
  decisions there are `separate`, so `resolved_appid = steam_appid` for every game today. If a person decides `same`,
  both games keep their own `dim_game` rows and facts (nothing is merged silently), and `resolved_appid` shows the
  break to a reader: group by `resolved_appid` to treat them as one game, by `steam_appid` to see each store page.

## 4. Physical design

### Size and growth

| Table | Rows | Grows by |
|---|---|---|
| `app` / `app_clean` (largest) | 190,242 | new apps in Steam's catalogue: the app list is loaded with `if_modified_since`; measurable from `pipeline_run` (`app=+N` of scheduled loads) — not in this run log (no scheduled run here) |
| `fact_game_snapshot` | 100 | one row per panel game per UTC day: **100 rows/day** (median of the snapshot days) |
| `dim_date` | 4,769 | one row per day as snapshots advance (plus the range of new release dates) |
| `dim_game`, `bridge_game_genre`, `dim_genre` | 100 / 283 / 12 | only if the panel (`MAX_APPS`) grows |
| database file | 33.9 MB | ~all of it is the 190 k-app catalogue (`app`, `app_clean`); the serving layer is < 1 % |

**The 100× question.** The fact reaches 100× its current size (10,000 rows) after **99 more snapshot days** at 100 rows/day (about 3 months). On the scheduled machine, which already has
~11 days (~1,100 rows), 100× is ~110,000 rows: about **3 years** at the same rate. Raising the panel to 300 apps (README) triples the rate. The catalogue
table reaches 100× **never** at any plausible rate: Steam has ~190 k apps after 20 years; 100× would be 19 M apps.

### Questions and plans

From `python src/measure.py` (full output at the end of this section). Times are the median of 5 runs after a warm-up.

| Question | Plan | What it means | Time (ms) |
|---|---|---|---|
| Q1 | `SCAN f` · `SEARCH g USING INTEGER PRIMARY KEY` · `USE TEMP B-TREE FOR GROUP BY / ORDER BY` | reads every fact row once, finds each game by its key, sorts the ~15 groups in a temporary b-tree | 0.06 |
| Q2 | `SCAN f` · `SEARCH g USING INTEGER PRIMARY KEY` · 3 × `USE TEMP B-TREE` (window sort, group) | same scan; the median's `ROW_NUMBER() OVER (PARTITION BY cohort ORDER BY share_pct)` sorts the 42 trusted rows | 0.10 |
| Q2 on the core (M4 query) | `SCAN a USING COVERING INDEX` (190 k `app_clean` rows, via `app_resolved`) · `MATERIALIZE latest` · `AUTOMATIC PARTIAL COVERING INDEX` | the core version walks the whole catalogue through the identity view and builds a temporary index for every run | **13.66** (same answer: YES) |
| Q3 | `SCAN dim_game` · `SCAN b` · `SEARCH g/n USING INTEGER PRIMARY KEY` · `AUTOMATIC COVERING INDEX (release_year)` | the bridge is scanned once; SQLite builds a throw-away index on the 15-row year CTE itself | 0.27 |
| Q4 | `SCAN g` · `SEARCH d USING INTEGER PRIMARY KEY` · temp b-trees | 100 games, each finds its release day by key | 0.05 |
| Q5 | `SCAN f` · `SEARCH g` · `SEARCH d USING INTEGER PRIMARY KEY` · `USE TEMP B-TREE FOR GROUP BY` | full fact scan, both dimensions by key | 0.08 |

**Core vs serving, side by side (Q2).** `measure.py` runs the M4 query (`Q2_CORE`: `game_clean_v`, the flags, the
cohort `CASE`) and the serving query and compares the results: identical —
`2020-22: 8 games, 74.3 %` · `2023-24: 10, 62.0 %` · `2025-26: 8, 87.6 %` · `up to 2019: 16, 78.0 %` (the M4 report's
table, §3), every cohort `meets_group_rule = 1`. The serving query has none of the rules in its text and is ~130× faster.

### Indexes

No index beyond the primary keys and UNIQUE constraints. We measured the one candidate — the index Q1 and Q2 would
use to skip the non-latest snapshots — on a synthetic copy (`src/make_bench.py`) and on a copy of the real database
(`--index-cost`):

| Index | For query | Plan before → after | Time before → after | Build time and size, without → with |
|---|---|---|---|---|
| `ix_fact_latest ON fact_game_snapshot (is_latest, game_key)` (candidate, **not kept**) | Q1, Q2 (`WHERE f.is_latest = 1`) | `SCAN f` → `SEARCH f USING INDEX ix_fact_latest (is_latest=?)` | today (100 rows): 0.06 / 0.10 ms, nothing to gain · 100× (10 k rows): Q1 0.45 → 0.06 ms, Q2 0.46 → 0.07 ms · 10,000× (1 M rows): Q1 58.5 → 5.5 ms, Q2 59.4 → 7.6 ms; Q3-Q5 unchanged | build step on a copy of the real DB: 67 → 69 ms (median of 3); file after VACUUM 33,198,080 → 33,202,176 B (+1 page); at 1 M rows the `CREATE INDEX` alone takes 383 ms |

**Decision.** At our size, and even at 100× (≈ 3 years of daily snapshots), Q1/Q2 take under half a millisecond
without the index: it would save 0.4 ms per query and cost a page and a few ms on every run. We would create it
(after the inserts, in `build_serving.py`, as `--extra-index` already does) when Q1 or Q2 passes ~**50 ms** — the
1 M-row bench, about a 10,000× panel-days product (e.g. 1,000 apps for ~3 years) — or as soon as the serving layer
feeds a page that runs Q1/Q2 on every load. No other index helps: Q3 and Q4 do not touch the fact, Q5 reads every row.

### The storage choice

SQLite stays. The whole database is 33.9 MB, the serving layer is < 1 % of it, the build step takes ~0.07 s inside
a 6-hourly batch, every question answers in under 0.3 ms, and there is one writer (the scheduled pipeline) and a
handful of readers (notebook, measure.py, monitor.py) — the case SQLite is made for, with transactions that give
the "one transaction, previous version on failure" guarantee for free. **At 100×** (10 k fact rows) nothing changes:
the bench measures 0.45 ms for Q1. **At 10,000×** (1 M rows, 70 MB scratch database) Q1/Q2 reach ~60 ms (5-8 ms with
the index) and **Q5 — the M7 question, a full scan grouped by day and cohort — takes 790 ms with or without an
index**; that is the query that would make us change first: a pre-aggregated `agg_cohort_day` serving table (one
row per cohort per day, built from the fact in the same transaction), and only after that a columnar engine
(DuckDB on Parquet) for scans of tens of millions of rows. We did not try DuckDB: the measured times do not need it.

### Views or tables

| Object | Table or view | Why |
|---|---|---|
| `fact_game_snapshot`, `dim_game`, `dim_date`, `dim_genre`, `bridge_game_genre` | **tables** | rebuilt by the pipeline and checked by `validate_serving.py` before anyone reads them; a view would recompute on every read and could not be checked first (Q2 through the core views takes 13.7 ms vs 0.10 ms) |
| `game_clean_v`, `app_genre_clean_v`, `app_company_clean_v`, `app_resolved` (M3) | views, unchanged | core-side helpers the build reads once per run; kept so the M4 notebook still runs unchanged |

### measure.py output

`python src/run_pipeline.py --skip-ingest --fresh --run-time 2026-12-11T12:07Z`, then `python src/measure.py`:

```
SQLite 3.53.1 | steam_catalog.db: 33.9 MB (8,268 pages of 4,096 B)
  app                               190,242 rows
  app_category                          508 rows
  app_clean                         190,242 rows
  app_detail                            100 rows
  app_detail_clean                      100 rows
  app_developer                         107 rows
  app_genre                             283 rows
  app_identity                            9 rows
  app_publisher                         101 rows
  bridge_game_genre                     283 rows
  category                               49 rows
  category_clean                         49 rows
  category_label                          3 rows
  company_match                           5 rows
  developer                             107 rows
  developer_clean                       107 rows
  dim_date                            4,769 rows
  dim_game                              100 rows
  dim_genre                              12 rows
  fact_game_snapshot                    100 rows
  genre                                  12 rows
  genre_clean                            12 rows
  genre_kind                             12 rows
  publisher                             101 rows
  publisher_clean                       101 rows
  quarantine                              0 rows
  review_snapshot                       100 rows
  review_snapshot_clean                 100 rows
  index sqlite_autoindex_app_1 on app (automatic: PRIMARY KEY / UNIQUE)
  index ix_app_category_category on app_category
  index sqlite_autoindex_app_clean_1 on app_clean (automatic: PRIMARY KEY / UNIQUE)
  index ix_app_developer_developer on app_developer
  index ix_app_genre_genre on app_genre
  index sqlite_autoindex_app_identity_1 on app_identity (automatic: PRIMARY KEY / UNIQUE)
  index ix_app_publisher_publisher on app_publisher
  index sqlite_autoindex_bridge_game_genre_1 on bridge_game_genre (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_category_1 on category (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_category_clean_1 on category_clean (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_company_match_1 on company_match (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_developer_1 on developer (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_dim_date_1 on dim_date (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_dim_game_1 on dim_game (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_dim_genre_1 on dim_genre (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_fact_game_snapshot_1 on fact_game_snapshot (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_genre_1 on genre (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_genre_clean_1 on genre_clean (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_publisher_1 on publisher (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_quarantine_1 on quarantine (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_review_snapshot_1 on review_snapshot (automatic: PRIMARY KEY / UNIQUE)
  index sqlite_autoindex_review_snapshot_clean_1 on review_snapshot_clean (automatic: PRIMARY KEY / UNIQUE)

growth
  fact_game_snapshot: 100 rows over 1 snapshot day(s) (2026-10-03 .. 2026-10-03); median 100 rows per day
  fact_game_snapshot at 100x (10,000 rows): in 99 days (~0.3 years) at 100 rows/day
  largest table: app (190,242 rows)
  app: growth not measurable from this run log (no scheduled load with app=+N); see docs/design.md 4

Q1 games, coverage and review-weighted share by release year
  plan: SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  time: 0.06 ms (median of 5)
  rows: 15

Q2 median positive share of a typical game by release cohort
  plan: CO-ROUTINE s | CO-ROUTINE (subquery-3) | CO-ROUTINE (subquery-4) | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-4) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-3) | SCAN s | USE TEMP B-TREE FOR GROUP BY
  time: 0.10 ms (median of 5)
  rows: 4
  result: [('2020-22', 8, 74.3, 1), ('2023-24', 10, 62.0, 1), ('2025-26', 8, 87.6, 1), ('up to 2019', 16, 78.0, 1)]
  same answer as the M4 query on the cleaned layer: YES | core time: 13.66 ms | core plan: CO-ROUTINE s | CO-ROUTINE (subquery-7) | CO-ROUTINE (subquery-8) | CO-ROUTINE app_resolved | SCAN a USING COVERING INDEX sqlite_autoindex_app_clean_1 | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | SEARCH i USING INDEX sqlite_autoindex_app_identity_1 (steam_appid=?) LEFT-JOIN | MATERIALIZE latest | CO-ROUTINE (subquery-9) | SCAN r USING INDEX sqlite_autoindex_review_snapshot_clean_1 | USE TEMP B-TREE FOR LAST TERM OF ORDER BY | SCAN (subquery-9) | SCAN res | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | SEARCH a USING INTEGER PRIMARY KEY (rowid=?) | BLOOM FILTER ON l (app_key=? AND rn=? AND review_score_flag=?) | SEARCH l USING AUTOMATIC PARTIAL COVERING INDEX (app_key=? AND rn=? AND review_score_flag=?) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-8) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-7) | SCAN s | USE TEMP B-TREE FOR GROUP BY

Q3 genre share of each release year
  plan: CO-ROUTINE year_games | SCAN dim_game | USE TEMP B-TREE FOR GROUP BY | SCAN b | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH n USING INTEGER PRIMARY KEY (rowid=?) | BLOOM FILTER ON y (release_year=?) | SEARCH y USING AUTOMATIC COVERING INDEX (release_year=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  time: 0.27 ms (median of 5)
  rows: 79

Q4 release calendar: weekday, holidays and the winter window
  plan: SCAN g | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  time: 0.05 ms (median of 5)
  rows: 7
  result: [(0, 'Sun', 3, 0, 1, 3), (1, 'Mon', 15, 3, 2, 3), (2, 'Tue', 8, 0, 0, 0), (3, 'Wed', 12, 0, 0, 0), (4, 'Thu', 15, 2, 1, 2), (5, 'Fri', 14, 1, 1, 1), (6, 'Sat', 3, 0, 0, 3)]

Q5 (M7) rated games and share per snapshot day and cohort
  plan: SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
  time: 0.08 ms (median of 5)
  rows: 6
```

`python src/make_bench.py --index-cost` (100×) and `python src/make_bench.py --games 100` (10,000×):

```
SQLite 3.53.1 | source steam_catalog.db (read-only)
scratch: 10,000 fact rows (100 days x 1 panel copies) built in 0.0 s, 1.0 MB
candidate index: CREATE INDEX ix_fact_latest ON fact_game_snapshot (is_latest, game_key)  (created in 4.2 ms)

Q1 games, coverage and review-weighted share by release year
  without index:     0.47 ms | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  with index:        0.06 ms | SEARCH f USING INDEX ix_fact_latest (is_latest=?) | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY

Q2 median positive share of a typical game by release cohort
  without index:     0.49 ms | CO-ROUTINE s | CO-ROUTINE (subquery-3) | CO-ROUTINE (subquery-4) | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-4) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-3) | SCAN s | USE TEMP B-TREE FOR GROUP BY
  with index:        0.08 ms | CO-ROUTINE s | CO-ROUTINE (subquery-3) | CO-ROUTINE (subquery-4) | SEARCH f USING INDEX ix_fact_latest (is_latest=?) | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-4) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-3) | SCAN s | USE TEMP B-TREE FOR GROUP BY

Q3 genre share of each release year
  without index:     0.21 ms | CO-ROUTINE year_games | SCAN dim_game | USE TEMP B-TREE FOR GROUP BY | SCAN b | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH n USING INTEGER PRIMARY KEY (rowid=?) | BLOOM FILTER ON y (release_year=?) | SEARCH y USING AUTOMATIC COVERING INDEX (release_year=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  with index:        0.19 ms | CO-ROUTINE year_games | SCAN dim_game | USE TEMP B-TREE FOR GROUP BY | SCAN b | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH n USING INTEGER PRIMARY KEY (rowid=?) | BLOOM FILTER ON y (release_year=?) | SEARCH y USING AUTOMATIC COVERING INDEX (release_year=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY

Q4 release calendar: weekday, holidays and the winter window
  without index:     0.04 ms | SCAN g | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  with index:        0.04 ms | SCAN g | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY

Q5 (M7) rated games and share per snapshot day and cohort
  without index:     5.34 ms | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
  with index:        5.24 ms | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY

index cost on a copy of steam_catalog.db (build_serving.py, 3 runs each, VACUUM before measuring size)
  without ix_fact_latest   build median    67.0 ms (runs: 88, 67, 67) | file 33,198,080 B (8,105 pages)
  with ix_fact_latest      build median    69.0 ms (runs: 69, 69, 71) | file 33,202,176 B (8,106 pages)
```

```
SQLite 3.53.1 | source steam_catalog.db (read-only)
scratch: 1,000,000 fact rows (100 days x 100 panel copies) built in 2.0 s, 70.2 MB
candidate index: CREATE INDEX ix_fact_latest ON fact_game_snapshot (is_latest, game_key)  (created in 383.2 ms)

Q1 games, coverage and review-weighted share by release year
  without index:    56.89 ms | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  with index:        5.48 ms | SEARCH f USING INDEX ix_fact_latest (is_latest=?) | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY

Q2 median positive share of a typical game by release cohort
  without index:    56.81 ms | CO-ROUTINE s | CO-ROUTINE (subquery-3) | CO-ROUTINE (subquery-4) | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-4) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-3) | SCAN s | USE TEMP B-TREE FOR GROUP BY
  with index:        7.47 ms | CO-ROUTINE s | CO-ROUTINE (subquery-3) | CO-ROUTINE (subquery-4) | SEARCH f USING INDEX ix_fact_latest (is_latest=?) | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-4) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-3) | SCAN s | USE TEMP B-TREE FOR GROUP BY

Q3 genre share of each release year
  without index:    15.08 ms | CO-ROUTINE year_games | SCAN dim_game | USE TEMP B-TREE FOR GROUP BY | SCAN b | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH n USING INTEGER PRIMARY KEY (rowid=?) | BLOOM FILTER ON y (release_year=?) | SEARCH y USING AUTOMATIC COVERING INDEX (release_year=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  with index:       14.52 ms | CO-ROUTINE year_games | SCAN dim_game | USE TEMP B-TREE FOR GROUP BY | SCAN b | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH n USING INTEGER PRIMARY KEY (rowid=?) | BLOOM FILTER ON y (release_year=?) | SEARCH y USING AUTOMATIC COVERING INDEX (release_year=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY

Q4 release calendar: weekday, holidays and the winter window
  without index:     3.47 ms | SCAN g | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  with index:        3.34 ms | SCAN g | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY

Q5 (M7) rated games and share per snapshot day and cohort
  without index:   741.65 ms | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
  with index:      754.75 ms | SCAN f | SEARCH g USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
```

## 5. Validation

`src/validate_serving.py` runs as its own pipeline step right after `build_serving.py` (and before `validate.py`).
Every check compares the serving layer with an answer computed from the cleaned layer.

| Check | Level | What it caught when we broke the build on purpose | Runner exit code |
|---|---|---|---|
| Reconciliation: fact rows = cleaned snapshots; `dim_game` = sampled apps; bridge = genre listings; `SUM(trusted_reviews)` = core reviews under the filter | STOP | `drop_row` (one snapshot left out): `99 vs 100 expected`, `41,524 vs 41,987` | 1 (`PIPELINE FAILED at src/validate_serving.py`) |
| Each record exactly once: no (appid, UTC day) twice in the fact, no (appid, genre) twice in the bridge | STOP | `boundary_dup` (a snapshot also filed under the next day, as `BETWEEN` on a boundary would): `1 (app, day) in the fact more than once` — the row count also moved (101 vs 100), but only this check says *which* error | 1 |
| No record without its dimension row: every cleaned snapshot has a fact row; every fact key in `dim_game` and `dim_date` (with the same day); every release date in `dim_date`; bridge keys in both dims | STOP | `short_calendar` (dim_date one day short): `1 release dates without dim_date` — the row counts were all still right | 1 |
| One current row per game: one `dim_game` row per appid; exactly one `is_latest` row per game, on its newest day | STOP | `no_latest` (latest rule lost for one game): `1 game(s) without exactly one is_latest row` | 1 |
| Additive parts agree: per release year, `SUM(trusted_positive) / SUM(trusted_reviews)` on the latest day = the review-weighted share computed from `review_snapshot_clean` with the rules written out again; `share_pct` = its parts | STOP | `filter_mismatch` (the build trusts games with 1-9 reviews): `9 year(s) differ: 2017 serving (14729, 19791, 4) vs core (14728, 19790, 3) …` | 1 |
| Calendar complete, holidays present: one row per day of the range; every 1 Jan / 4 Jul / 25 Dec a holiday; `is_working_day` consistent | STOP | `drop_holiday` (Christmas left out of the list): `13 Jan 1 / Jul 4 / Dec 25 not a holiday` | 1 |
| Coverage: released games with a trusted share on the latest day | INFO | 42 of 70 (28 with < 10 reviews) on every run — M4 F-03, a property of the sample; INFO so that it is printed but does not become a permanent WARN (docs/pipeline.md 4) | — |
| Coverage: snapshot days with every game | WARN | the line that changes suddenly (a day with missing snapshots); 1 of 1 complete | — |

**The drills.** `SERVING_DRILL=<name>` (off by default, `src/serving_config.py`) makes `build_serving.py` build the
broken version; in a drill the build also turns foreign-key enforcement off, because otherwise the schema itself
would refuse `short_calendar` first (the normal build runs `PRAGMA foreign_key_check` and fails). One command runs
all six through the whole pipeline on temporary copies (the real database and run log are not touched):
`python src/validate_serving.py --prove-stops --run-time 2026-12-11T12:07Z`.

```
OK   drop_row         one cleaned snapshot is left out of the fact table
       STOP  reconciliation: fact rows = cleaned snapshots               99 vs 100 expected
       STOP  reconciliation: trusted reviews = core under the filter     41,524 vs 41,987 expected
       STOP  no record without its dimension row                         1 cleaned snapshots without a fact row
       STOP  additive parts agree with the core                          1 year(s) differ: 2013 serving None vs core (387, 463, 1)
       runner: PIPELINE FAILED at src/validate_serving.py (exit 1) - later steps not run · run 03e23422 · run time 2026-12-11T12:07Z  -> exit 1
OK   boundary_dup     one snapshot is also filed under the next day (a BETWEEN-style boundary error)
       STOP  reconciliation: fact rows = cleaned snapshots               101 vs 100 expected
       STOP  reconciliation: trusted reviews = core under the filter     42,450 vs 41,987 expected
       STOP  each record exactly once                                    1 (app, day) in the fact more than once; 0 (app, genre) in the bridge
       STOP  no record without its dimension row                         1 fact rows without their dim_date day
       runner: PIPELINE FAILED at src/validate_serving.py (exit 1) - later steps not run · run caa5151e · run time 2026-12-11T12:07Z  -> exit 1
OK   short_calendar   dim_date ends one day too early
       STOP  no record without its dimension row                         1 release dates without dim_date
       runner: PIPELINE FAILED at src/validate_serving.py (exit 1) - later steps not run · run 63b60226 · run time 2026-12-11T12:07Z  -> exit 1
OK   no_latest        the latest-snapshot rule is lost for one game
       STOP  one current row per game                                    0 appid(s) with more than one dim_game row; 1 game(s) without exactly one is_latest row on its newest day
       STOP  additive parts agree with the core                          1 year(s) differ: 2013 serving None vs core (387, 463, 1)
       runner: PIPELINE FAILED at src/validate_serving.py (exit 1) - later steps not run · run a20e0c6b · run time 2026-12-11T12:07Z  -> exit 1
OK   filter_mismatch  the build trusts games with 1-9 reviews, the core rule does not
       STOP  reconciliation: trusted reviews = core under the filter     42,095 vs 41,987 expected
       STOP  additive parts agree with the core                          9 year(s) differ: 2017 serving (14729, 19791, 4) vs core (14728, 19790, 3), 2018 serving (91, 137, 7) vs core (90, 136, 6), 2019 serving (368, 404, 3) vs core (366, 399, 2), 2020 serving (544, 662, 5) vs core (539, 653, 3)
       runner: PIPELINE FAILED at src/validate_serving.py (exit 1) - later steps not run · run f55bdee3 · run time 2026-12-11T12:07Z  -> exit 1
OK   drop_holiday     Christmas Day is left out of the holiday list
       STOP  calendar complete, holidays present                         4,769 rows for 4,769 days; 13 Jan 1 / Jul 4 / Dec 25 not a holiday; 0 wrong is_working_day
       runner: PIPELINE FAILED at src/validate_serving.py (exit 1) - later steps not run · run fa9fb122 · run time 2026-12-11T12:07Z  -> exit 1

6/6 STOP checks failed when the build was broken
```

**A failed build keeps the previous version.** `PIPELINE_DRILL=fail:src/build_serving.py python src/run_pipeline.py --skip-ingest`
raises an error *after* the five `DROP TABLE`s: `STATUS: FAILED - rolled back`, runner exit 1, and the sha256 of the
five serving tables is the same before and after (`9e84c42a163685f7` = `9e84c42a163685f7`).

**Reproducible.** Two `--fresh --skip-ingest` builds with `--run-time 2026-12-11T12:07Z` print the same serving
sha256 (`adefbeb5fa9acfb8`, in `build_serving.py`'s output and its `pipeline_run` row).

Validation output on the build above (`python src/validate_serving.py`):

```
PASS  reconciliation: fact rows = cleaned snapshots               100 = 100
PASS  reconciliation: dim_game rows = sampled apps                100 = 100
PASS  reconciliation: bridge rows = genre listings                283 = 283
PASS  reconciliation: trusted reviews = core under the filter     41,987 = 41,987
PASS  each record exactly once                                    0 (app, day) in the fact more than once; 0 (app, genre) in the bridge
PASS  no record without its dimension row                         5 checks, 0 missing
PASS  one current row per game                                    0 appid(s) with more than one dim_game row; 0 game(s) without exactly one is_latest row on its newest day
PASS  additive parts agree with the core                          15 release years: SUM(trusted_positive)/SUM(trusted_reviews) = core share in every year (e.g. 2013: 83.59 %)
PASS  calendar complete, holidays present                         4,769 rows for 4,769 days; 0 Jan 1 / Jul 4 / Dec 25 not a holiday; 0 wrong is_working_day
INFO  coverage: released games with a trusted share (latest day)  42 of 70; 28 not valid (fewer than 10 reviews) - information, M4 F-03
PASS  coverage: snapshot days with every game                     1 of 1 day(s) complete

11 serving checks: 10 PASS · 1 INFO · 0 WARN · 0 STOP
STATUS: OK
SUMMARY: 11 serving checks: 10 PASS · 1 INFO · 0 WARN · 0 STOP
```

## 6. What this design doesn't handle

| Question or case | Why | What we would change first |
|---|---|---|
| Price, `is_free` or genre **as they were on a past day** (M7 at a fixed age) | `dim_game` is type 1: it holds the latest store page | a type 2 `dim_game` for `price_initial_cents` and `is_free`, built with `LAG` from the raw store pages (all kept) through a new core table of page snapshots; facts would then point to the version valid on the snapshot day (half-open intervals) |
| Daily discounts and sales | not in the serving layer (one-day picture) | a `fact_game_price_day` at the same grain if a question needs it |
| Steam's own sales, Next Fest and other store events by year | dates move every year; no source for past years in the repository | a `data/mappings/steam_events.csv` (dated, sourced) loaded into `dim_date.domain_period` |
| Regional release calendars | the store's date is the US store's calendar date; a game released at midnight UTC+9 shows the US day | nothing until a question needs it |
| Questions about the whole catalogue (190 k apps) | the fact covers the 100 sampled games; `app` has no review data | a larger panel (`MAX_APPS`) — the design holds; the index above becomes worth it around 1 M fact rows |
| Q5 at 10,000× (790 ms) | full scan grouped by day | a pre-aggregated `agg_cohort_day` table in the same build, then DuckDB/Parquet |
| Snapshot day vs local day | a snapshot is filed under the UTC day it arrived (docs/pipeline.md); "Monday in Istanbul" is not asked | if a local-day question appears, convert `retrieved_at` with the zone's rules in Python and add a `local_snapshot_date_key` |
