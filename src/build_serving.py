"""Build the serving layer (sql/serving_schema.sql) from the cleaned layer (M6).

Run from the repository root, after python src/clean.py (run_pipeline.py does it):

    python src/build_serving.py                  # rebuilds the serving tables in data/steam_catalog.db
    python src/build_serving.py --db x.db        # another database
    python src/build_serving.py --extra-index    # + the candidate index (cost measurement only, make_bench.py)

Pipeline: raw -> M2 tables (load.py) -> cleaned layer (clean.py) -> serving layer
(this script) -> validate_serving.py -> validate.py.

How it behaves
- Reads ONLY the cleaned layer and its views (app_clean, app_detail_clean,
  review_snapshot_clean, genre_clean, app_genre_clean_v, app_resolved). Never
  data/raw/, never the API, never a notebook.
- Applies every rule of src/serving_config.py once: the quality filter
  (is_trusted_share), the clock (UTC snapshot day, store calendar release date),
  the coverage rule as columns (is_trusted_share, is_released - nothing is
  filtered out), the latest-snapshot rule (is_latest), the cohorts and the calendar.
- One transaction: the five serving tables are dropped, recreated and filled
  inside BEGIN ... COMMIT. If anything fails, the previous serving layer stays.
- Reproducible: no clock is read (--run-time is accepted because the runner passes
  it, but no rule uses it); keys come from the cleaned layer, rows are inserted in
  key order. Two runs on the same data give identical tables (sha256 printed).
- Parameterised: every value reaches SQL through a ? or :name placeholder.
- Exit 0 with STATUS: COMPLETE, or 1 with STATUS: FAILED - rolled back.

Failure drills (docs/design.md, section 5): SERVING_DRILL=<name> builds a broken
serving layer on purpose (names in serving_config.DRILLS). Off by default. In a
drill, foreign-key enforcement is switched off for the build, so that a broken
reference reaches validate_serving.py instead of being stopped here first.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
import traceback
from datetime import date, timedelta
from pathlib import Path

import serving_config as cfg
from db import (DB_PATH, REPO_ROOT, SERVING_TABLES, add_run_time_argument, connect, drill_point,
                format_run_time, now_run_time, row_counts)

SERVING_SCHEMA_PATH = REPO_ROOT / "sql" / "serving_schema.sql"


class BuildError(Exception):
    """Something we refuse to build a serving layer from. The whole run is rolled back."""


# ------------------------------------------------------------------ SQL (static)
# Children first: a DROP of a parent with foreign keys on deletes its rows first.
DROP_SQL = (
    "DROP TABLE IF EXISTS fact_game_snapshot",
    "DROP TABLE IF EXISTS bridge_game_genre",
    "DROP TABLE IF EXISTS dim_game",
    "DROP TABLE IF EXISTS dim_genre",
    "DROP TABLE IF EXISTS dim_date",
)

CLEANED_PRESENT = """
SELECT COUNT(*) FROM sqlite_master
WHERE name IN ('app_clean', 'app_detail_clean', 'review_snapshot_clean', 'genre_clean',
               'app_genre_clean_v', 'app_resolved')
"""

# The sampled games: every app with a store page or a review snapshot.
SAMPLED_APPS = "SELECT app_key FROM app_detail_clean UNION SELECT app_key FROM review_snapshot_clean"

# Calendar range: earliest to latest date any question needs (release dates of the
# sampled games and snapshot days). No clock involved.
DATE_RANGE = """
SELECT MIN(d), MAX(d) FROM (
    SELECT release_date AS d FROM app_detail_clean WHERE release_date IS NOT NULL
    UNION ALL
    SELECT snapshot_date FROM review_snapshot_clean
)
"""

# Appendix B.1, with the range bound as parameters. Dates here are already
# calendar dates (no time of day), so there is nothing to convert.
INSERT_DIM_DATE = """
WITH RECURSIVE d(x) AS (
    SELECT date(:first)
    UNION ALL
    SELECT date(x, '+1 day') FROM d WHERE x < date(:last)
)
INSERT INTO dim_date (date_key, local_date, year, quarter, month, day, weekday, weekday_num,
                      is_weekend, is_holiday, holiday_name, is_working_day, domain_period)
SELECT CAST(strftime('%Y%m%d', x) AS INTEGER), x,
       CAST(strftime('%Y', x) AS INTEGER),
       (CAST(strftime('%m', x) AS INTEGER) + 2) / 3,
       CAST(strftime('%m', x) AS INTEGER),
       CAST(strftime('%d', x) AS INTEGER),
       CASE strftime('%w', x) WHEN '0' THEN 'Sun' WHEN '1' THEN 'Mon' WHEN '2' THEN 'Tue'
            WHEN '3' THEN 'Wed' WHEN '4' THEN 'Thu' WHEN '5' THEN 'Fri' ELSE 'Sat' END,
       CAST(strftime('%w', x) AS INTEGER),
       strftime('%w', x) IN ('0', '6'),
       0, NULL, 0, NULL
FROM d
ORDER BY x
"""
SET_HOLIDAY = "UPDATE dim_date SET is_holiday = 1, holiday_name = :name WHERE local_date = :day"
SET_PERIOD = "UPDATE dim_date SET domain_period = :name WHERE local_date = :day"
SET_WORKING_DAY = "UPDATE dim_date SET is_working_day = (NOT is_weekend AND NOT is_holiday)"

INSERT_DIM_GENRE = """
INSERT INTO dim_genre (genre_key, steam_genre_id, genre, kind)
SELECT genre_key, steam_genre_id, description, kind FROM genre_clean ORDER BY genre_key
"""

GAME_SOURCE = """
SELECT a.app_key,
       a.steam_appid,
       COALESCE(res.resolved_appid, a.steam_appid)            AS resolved_appid,
       d.store_name,
       d.app_key IS NOT NULL                                  AS has_store_page,
       d.app_type,
       d.release_date,
       d.release_year,
       COALESCE(d.release_precision, 'none')                  AS release_precision,
       d.release_date_flag,
       d.coming_soon,
       d.is_free,
       d.price_initial_cents,
       d.price_flag,
       d.platform_windows, d.platform_mac, d.platform_linux,
       EXISTS (SELECT 1 FROM app_genre_clean_v AS g
               WHERE g.app_key = a.app_key AND g.kind = 'genre' AND g.genre = 'Indie') AS is_indie,
       (SELECT COUNT(*) FROM app_genre_clean_v AS g
        WHERE g.app_key = a.app_key AND g.kind = 'genre')     AS genre_count
FROM app_clean AS a
LEFT JOIN app_detail_clean AS d ON d.app_key = a.app_key
LEFT JOIN app_resolved AS res ON res.app_key = a.app_key
WHERE a.app_key IN (SELECT app_key FROM app_detail_clean UNION SELECT app_key FROM review_snapshot_clean)
ORDER BY a.app_key
"""
INSERT_DIM_GAME = """
INSERT INTO dim_game (game_key, steam_appid, resolved_appid, store_name, has_store_page, app_type,
                      release_date, release_date_key, release_year, release_precision, release_date_flag,
                      release_cohort, coming_soon, is_free, price_initial_cents, price_flag,
                      platform_windows, platform_mac, platform_linux, is_indie, genre_count)
VALUES (:app_key, :steam_appid, :resolved_appid, :store_name, :has_store_page, :app_type,
        :release_date, :release_date_key, :release_year, :release_precision, :release_date_flag,
        :release_cohort, :coming_soon, :is_free, :price_initial_cents, :price_flag,
        :platform_windows, :platform_mac, :platform_linux, :is_indie, :genre_count)
"""

INSERT_BRIDGE = """
INSERT INTO bridge_game_genre (game_key, genre_key)
SELECT ag.app_key, ag.genre_key
FROM app_genre AS ag
JOIN dim_game AS g ON g.game_key = ag.app_key
ORDER BY ag.app_key, ag.genre_key
"""

# The fact. One row per row of review_snapshot_clean. The quality filter, the
# released-on-the-day rule, the age and the latest-snapshot rule are applied HERE,
# once; the flag lists are bound as JSON arrays.
INSERT_FACT = """
WITH r AS (
    SELECT s.*,
           (s.review_score_flag  IN (SELECT value FROM json_each(:score_flags))
            AND s.review_counts_flag IN (SELECT value FROM json_each(:count_flags))
            AND s.total_reviews > 0) AS trusted
    FROM review_snapshot_clean AS s
),
f AS (
    SELECT r.app_key AS game_key,
           CAST(strftime('%Y%m%d', r.snapshot_date) AS INTEGER) AS snapshot_date_key,
           r.snapshot_date,
           r.total_positive, r.total_negative, r.total_reviews,
           COALESCE(r.total_reviews, 0) > 0                                     AS has_reviews,
           r.trusted                                                           AS is_trusted_share,
           CASE WHEN r.trusted THEN r.total_positive ELSE 0 END                AS trusted_positive,
           CASE WHEN r.trusted THEN r.total_reviews ELSE 0 END                 AS trusted_reviews,
           CASE WHEN r.trusted THEN 100.0 * r.total_positive / r.total_reviews END AS share_pct,
           CASE WHEN r.trusted THEN r.review_score END                         AS review_score,
           (g.coming_soon = 0 AND (g.release_date IS NULL OR g.release_date <= r.snapshot_date))
                                                                               AS is_released,
           ROW_NUMBER() OVER (PARTITION BY r.app_key ORDER BY r.snapshot_date DESC) = 1 AS is_latest,
           g.release_date
    FROM r
    JOIN dim_game AS g ON g.game_key = r.app_key
)
INSERT INTO fact_game_snapshot (game_key, snapshot_date_key, snapshot_date, total_positive, total_negative,
                                total_reviews, has_reviews, is_trusted_share, trusted_positive,
                                trusted_reviews, share_pct, review_score, is_released, age_days, is_latest)
SELECT game_key, snapshot_date_key, snapshot_date, total_positive, total_negative, total_reviews,
       has_reviews, is_trusted_share, trusted_positive, trusted_reviews, share_pct, review_score,
       COALESCE(is_released, 0),
       CASE WHEN is_released AND release_date IS NOT NULL
            THEN CAST(julianday(snapshot_date) - julianday(release_date) AS INTEGER) END,
       is_latest
FROM f
ORDER BY game_key, snapshot_date_key
"""

# --extra-index: the one candidate index measured in docs/design.md 4 (not kept:
# no query needs it at our size). Created AFTER the inserts (Week 9 lab, 5.3).
EXTRA_INDEX_SQL = "CREATE INDEX ix_fact_latest ON fact_game_snapshot (is_latest, game_key)"

# Drills: static statements, applied only when SERVING_DRILL names them.
DRILL_SQL = {
    "drop_row": """DELETE FROM fact_game_snapshot
                   WHERE game_key = (SELECT MIN(game_key) FROM fact_game_snapshot)
                     AND snapshot_date_key = (SELECT MIN(snapshot_date_key) FROM fact_game_snapshot
                                              WHERE game_key = (SELECT MIN(game_key) FROM fact_game_snapshot))""",
    "boundary_dup": """INSERT INTO fact_game_snapshot
                       SELECT game_key, CAST(strftime('%Y%m%d', date(snapshot_date, '+1 day')) AS INTEGER),
                              snapshot_date, total_positive, total_negative, total_reviews, has_reviews,
                              is_trusted_share, trusted_positive, trusted_reviews, share_pct, review_score,
                              is_released, age_days, 0
                       FROM fact_game_snapshot
                       WHERE game_key = (SELECT MIN(game_key) FROM fact_game_snapshot) AND is_latest = 1""",
    "short_calendar": "DELETE FROM dim_date WHERE date_key = (SELECT MAX(date_key) FROM dim_date)",
    "no_latest": """UPDATE fact_game_snapshot SET is_latest = 0
                    WHERE game_key = (SELECT MIN(game_key) FROM fact_game_snapshot)""",
}

DUMP_SERVING = {
    "dim_date": "SELECT * FROM dim_date ORDER BY date_key",
    "dim_game": "SELECT * FROM dim_game ORDER BY game_key",
    "dim_genre": "SELECT * FROM dim_genre ORDER BY genre_key",
    "bridge_game_genre": "SELECT * FROM bridge_game_genre ORDER BY game_key, genre_key",
    "fact_game_snapshot": "SELECT * FROM fact_game_snapshot ORDER BY game_key, snapshot_date_key",
}


# --------------------------------------------------------------- calendar rules
def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-th (1-based) weekday (Mon=0) of a month; n = -1 for the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def us_holidays(year: int) -> list:
    """US federal holidays of one year, by their rules (5 U.S.C. 6103), with the
    observed day for fixed-date holidays that fall on a weekend (Sat -> Fri, Sun -> Mon)."""
    fixed = [("New Year's Day", date(year, 1, 1)),
             ("Juneteenth National Independence Day", date(year, 6, 19)),
             ("Independence Day", date(year, 7, 4)),
             ("Veterans Day", date(year, 11, 11)),
             ("Christmas Day", date(year, 12, 25))]
    floating = [("Birthday of Martin Luther King, Jr.", nth_weekday(year, 1, 0, 3)),
                ("Washington's Birthday", nth_weekday(year, 2, 0, 3)),
                ("Memorial Day", nth_weekday(year, 5, 0, -1)),
                ("Labor Day", nth_weekday(year, 9, 0, 1)),
                ("Columbus Day", nth_weekday(year, 10, 0, 2)),
                ("Thanksgiving Day", nth_weekday(year, 11, 3, 4))]
    days = []
    for name, day in fixed + floating:
        if year < cfg.HOLIDAY_FIRST_YEAR.get(name, 0):
            continue
        days.append((name, day))
        if (name, day) in fixed and day.weekday() in (5, 6):
            observed = day - timedelta(days=1) if day.weekday() == 5 else day + timedelta(days=1)
            days.append((f"{name} (observed)", observed))
    return days


def holiday_rows(first: date, last: date, drill: str) -> list:
    rows = []
    for year in range(first.year - 1, last.year + 2):     # observed days can cross a year boundary
        for name, day in us_holidays(year):
            if first <= day <= last:
                if drill == "drop_holiday" and name == "Christmas Day":
                    continue
                rows.append({"name": name, "day": day.isoformat()})
    return sorted(rows, key=lambda r: (r["day"], r["name"]))


def period_rows(first: date, last: date) -> list:
    rows = []
    day = first
    while day <= last:
        for name, (m1, d1), (m2, d2) in cfg.DOMAIN_PERIODS:
            md = (day.month, day.day)
            inside = (m1, d1) <= md <= (m2, d2) if (m1, d1) <= (m2, d2) else (md >= (m1, d1) or md <= (m2, d2))
            if inside:
                rows.append({"name": name, "day": day.isoformat()})
                break
        day += timedelta(days=1)
    return rows


def cohort_of(year) -> str:
    if year is None:
        return cfg.NO_YEAR_COHORT
    for label, first, last in cfg.RELEASE_COHORTS:
        if first <= year <= last:
            return label
    return cfg.OTHER_COHORT


# ------------------------------------------------------------------- build
def schema_statements(text: str):
    """Split sql/serving_schema.sql into statements, to run them inside our own
    transaction (executescript() would commit first)."""
    buffer = ""
    for line in text.splitlines(keepends=True):
        if not buffer.strip() and (line.strip().startswith("--") or not line.strip()):
            continue
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer.strip()
            buffer = ""
    if buffer.strip():
        raise BuildError("sql/serving_schema.sql ends with an incomplete statement")


def build(con, drill: str, extra_index: bool) -> dict:
    """Drop, recreate and fill the serving tables. Runs inside the caller's transaction."""
    if con.execute(CLEANED_PRESENT).fetchone()[0] != 6:
        raise BuildError("the cleaned layer is missing - run python src/clean.py first")
    for sql in DROP_SQL:
        con.execute(sql)
    drill_point("src/build_serving.py")      # M5 failure drill (off by default): fails after the drops
    for statement in schema_statements(SERVING_SCHEMA_PATH.read_text(encoding="utf-8")):
        con.execute(statement)

    first, last = con.execute(DATE_RANGE).fetchone()
    if first is None:
        raise BuildError("no release date and no snapshot in the cleaned layer: nothing to serve")
    first_d, last_d = date.fromisoformat(first), date.fromisoformat(last)
    con.execute(INSERT_DIM_DATE, {"first": first, "last": last})
    holidays = holiday_rows(first_d, last_d, drill)
    con.executemany(SET_HOLIDAY, holidays)
    con.executemany(SET_PERIOD, period_rows(first_d, last_d))
    con.execute(SET_WORKING_DAY)
    if drill == "short_calendar":
        con.execute(DRILL_SQL[drill])

    con.execute(INSERT_DIM_GENRE)
    cursor = con.execute(GAME_SOURCE)
    cols = [c[0] for c in cursor.description]
    game_rows = []
    for row in cursor.fetchall():
        g = dict(zip(cols, row))
        g["release_date_key"] = int(g["release_date"].replace("-", "")) if g["release_date"] else None
        g["release_cohort"] = cohort_of(g["release_year"])
        game_rows.append(g)
    con.executemany(INSERT_DIM_GAME, game_rows)
    con.execute(INSERT_BRIDGE)

    score_flags = list(cfg.TRUSTED_SCORE_FLAGS)
    if drill == "filter_mismatch":
        score_flags.append("missing_too_few_reviews")
    con.execute(INSERT_FACT, {"score_flags": json.dumps(score_flags),
                              "count_flags": json.dumps(list(cfg.TRUSTED_COUNT_FLAGS))})
    if drill in ("drop_row", "boundary_dup", "no_latest"):
        con.execute(DRILL_SQL[drill])
    if extra_index:
        con.execute(EXTRA_INDEX_SQL)
    return {"date_range": (first, last), "holidays": len(holidays)}


def fingerprint(con) -> str:
    digest = hashlib.sha256()
    for table in SERVING_TABLES:
        for row in con.execute(DUMP_SERVING[table]):
            digest.update(repr(row).encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


def run(db_path: Path, extra_index: bool = False) -> int:
    drill = os.environ.get(cfg.DRILL_ENV, "").strip()
    if drill and drill not in cfg.DRILLS:
        print(f"{cfg.DRILL_ENV}={drill!r} is not a drill; known: {', '.join(cfg.DRILLS)}")
        return 2
    if not Path(db_path).is_file():
        print(f"{db_path} does not exist - run python src/run_pipeline.py --skip-ingest")
        print("SUMMARY: rows_added=0 status=FAILED (no database)")
        return 1
    print(f"build_serving.py - serving layer in {db_path}")
    if drill:
        print(f"DRILL: {cfg.DRILL_ENV}={drill} - {cfg.DRILLS[drill]}; foreign keys OFF for this build")
    con = connect(db_path)
    error, info, counts, digest = "", {}, {}, ""
    started = time.perf_counter()
    try:
        if drill:
            con.execute("PRAGMA foreign_keys = OFF")   # outside the transaction: SQLite ignores it inside
        try:
            with con:                                   # ONE transaction: commit on success, roll back on error
                con.execute("BEGIN")
                info = build(con, drill, extra_index)
                if not drill:
                    problems = con.execute("PRAGMA foreign_key_check").fetchall()
                    if problems:
                        raise BuildError(f"foreign key check reported {len(problems)} violation(s)")
        except Exception as exc:                        # noqa: BLE001 - reported, and rolled back
            error = f"{type(exc).__name__}: {exc}"
            if not isinstance(exc, (BuildError, sqlite3.Error)):
                traceback.print_exc()
        counts = {t: n for t, n in row_counts(con).items() if t in SERVING_TABLES}
        if len(counts) == len(SERVING_TABLES):
            digest = fingerprint(con)
    finally:
        con.close()
    seconds = time.perf_counter() - started

    for table in SERVING_TABLES:
        print(f"  {table + ':':<22}{counts.get(table, 0):>8,} rows")
    if not error:
        print(f"  calendar: {info['date_range'][0]} .. {info['date_range'][1]}, "
              f"{info['holidays']} US federal holiday days (incl. observed)")
        if extra_index:
            print("  extra index: ix_fact_latest (created after the inserts; measurement only)")
    print(f"  serving sha256: {digest[:16] or 'n/a'}  ({seconds:.2f} s)")
    if error:
        print(f"error: {error}")
        print("STATUS: FAILED - rolled back, the serving layer is as it was before this run")
    else:
        print("STATUS: COMPLETE")
    print(f"SUMMARY: rows_added=0 fact_rows={counts.get('fact_game_snapshot', 0)} "
          f"games={counts.get('dim_game', 0)} dates={counts.get('dim_date', 0)} "
          f"sha256={digest[:12] or 'n/a'} seconds={seconds:.3f}"
          f"{' drill=' + drill if drill else ''} status={'FAILED' if error else 'COMPLETE'}")
    return 1 if error else 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Build the serving layer from the cleaned layer.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"database file (default: {DB_PATH})")
    parser.add_argument("--extra-index", action="store_true",
                        help="also create the candidate index ix_fact_latest (cost measurement only)")
    add_run_time_argument(parser)
    args = parser.parse_args()
    print(f"run time: {format_run_time(args.run_time or now_run_time())} (no serving rule depends on it)")
    return run(args.db, args.extra_index)


if __name__ == "__main__":
    sys.exit(main())
