"""measure.py - every number in docs/design.md, section 4, reproducible (M6).

    python src/measure.py                 # data/steam_catalog.db + data/pipeline_log.db
    python src/measure.py --db x.db       # another database

Read-only: it opens the database (and the run log) with mode=ro and never changes
them. Paste its output into docs/design.md, section 4, from a fresh
python src/run_pipeline.py --skip-ingest build.

It prints: the file size and the rows of every table, the indexes, the growth of
the fact table (rows per snapshot day) and of the largest table (from the run log),
when each reaches 100x, and for every question of design.md section 1 its query
plan and its time (median of 5 runs after a warm-up). It also runs the M4 query for
Q2 against the cleaned layer and checks that the serving version gives the same answer.

The SQL of every question is the same text as in docs/design.md. No value is
formatted into SQL: the only string joined to a query is the constant prefix
"EXPLAIN QUERY PLAN ", and table names come from the static db.COUNT_SQL.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import statistics
import sys
import time
from pathlib import Path

from db import COUNT_SQL, DB_PATH, LOG_DB_PATH, connect

# ------------------------------------------------------------- the questions
QUERIES = {
    "Q1 games, coverage and review-weighted share by release year": """
SELECT COALESCE(CAST(g.release_year AS TEXT), 'no year')                      AS release_year,
       COUNT(*)                                                               AS games,
       SUM(f.is_released)                                                     AS released,
       SUM(f.is_released AND f.is_trusted_share)                              AS rated,
       ROUND(100.0 * SUM(f.is_released AND f.is_trusted_share) / NULLIF(SUM(f.is_released), 0), 1)
                                                                              AS coverage_pct,
       ROUND(100.0 * SUM(f.trusted_positive) / NULLIF(SUM(f.trusted_reviews), 0), 1)
                                                                              AS weighted_share_pct
FROM fact_game_snapshot AS f
JOIN dim_game AS g ON g.game_key = f.game_key
WHERE f.is_latest = 1
GROUP BY g.release_year
ORDER BY g.release_year IS NULL, g.release_year""",

    "Q2 median positive share of a typical game by release cohort": """
WITH s AS (
    SELECT g.release_cohort, f.share_pct,
           ROW_NUMBER() OVER (PARTITION BY g.release_cohort ORDER BY f.share_pct) AS rn,
           COUNT(*)     OVER (PARTITION BY g.release_cohort)                      AS n
    FROM fact_game_snapshot AS f
    JOIN dim_game AS g ON g.game_key = f.game_key
    WHERE f.is_latest = 1 AND f.is_released = 1 AND f.is_trusted_share = 1
)
SELECT release_cohort,
       MAX(n)                                                                 AS rated_games,
       ROUND(AVG(CASE WHEN rn IN ((n + 1) / 2, (n + 2) / 2) THEN share_pct END), 1) AS median_share_pct,
       MAX(n) >= 5                                                            AS meets_group_rule
FROM s
GROUP BY release_cohort
ORDER BY release_cohort""",

    "Q3 genre share of each release year": """
WITH year_games AS (
    SELECT release_year, COUNT(*) AS games
    FROM dim_game WHERE release_date IS NOT NULL
    GROUP BY release_year
)
SELECT g.release_year, n.genre,
       COUNT(*)                                     AS games_in_genre,
       y.games                                      AS games_that_year,
       ROUND(100.0 * COUNT(*) / y.games, 1)         AS share_of_year_pct
FROM dim_game AS g
JOIN bridge_game_genre AS b ON b.game_key = g.game_key
JOIN dim_genre AS n         ON n.genre_key = b.genre_key
JOIN year_games AS y        ON y.release_year = g.release_year
WHERE g.release_date IS NOT NULL AND n.kind = 'genre'
GROUP BY g.release_year, n.genre_key, n.genre, y.games
ORDER BY g.release_year, games_in_genre DESC, n.genre""",

    "Q4 release calendar: weekday, holidays and the winter window": """
SELECT d.weekday_num, d.weekday,
       COUNT(*)                                     AS released_games,
       SUM(d.is_holiday)                            AS on_us_holiday,
       SUM(d.domain_period IS 'winter_holidays')    AS in_winter_window,
       SUM(NOT d.is_working_day)                    AS on_non_working_day
FROM dim_game AS g
JOIN dim_date AS d ON d.date_key = g.release_date_key
WHERE g.coming_soon = 0 AND g.release_date_flag = 'ok'
GROUP BY d.weekday_num, d.weekday
ORDER BY d.weekday_num""",

    "Q5 (M7) rated games and share per snapshot day and cohort": """
SELECT d.local_date                                 AS snapshot_day,
       g.release_cohort,
       SUM(f.is_released)                           AS released,
       SUM(f.is_released AND f.is_trusted_share)    AS rated,
       ROUND(100.0 * SUM(f.trusted_positive) / NULLIF(SUM(f.trusted_reviews), 0), 1) AS weighted_share_pct
FROM fact_game_snapshot AS f
JOIN dim_game AS g ON g.game_key = f.game_key
JOIN dim_date AS d ON d.date_key = f.snapshot_date_key
GROUP BY d.date_key, g.release_cohort
ORDER BY d.date_key, g.release_cohort""",
}

# Q2 as M4 wrote it, against the cleaned layer: every rule repeated in the query.
Q2_CORE = """
WITH games AS (
    SELECT CASE WHEN release_year <= 2019 THEN 'up to 2019'
                WHEN release_year <= 2022 THEN '2020-22'
                WHEN release_year <= 2024 THEN '2023-24'
                WHEN release_year <= 2026 THEN '2025-26'
                ELSE '2027 on' END                    AS release_cohort,
           100.0 * total_positive / total_reviews     AS share_pct
    FROM game_clean_v
    WHERE app_type = 'game' AND coming_soon = 0
      AND review_score_flag = 'ok'
      AND review_counts_flag IN ('ok', 'unusual_high')
),
s AS (
    SELECT release_cohort, share_pct,
           ROW_NUMBER() OVER (PARTITION BY release_cohort ORDER BY share_pct) AS rn,
           COUNT(*)     OVER (PARTITION BY release_cohort)                      AS n
    FROM games
)
SELECT release_cohort, MAX(n),
       ROUND(AVG(CASE WHEN rn IN ((n + 1) / 2, (n + 2) / 2) THEN share_pct END), 1),
       MAX(n) >= 5
FROM s GROUP BY release_cohort ORDER BY release_cohort"""

TABLES = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
INDEXES = """
SELECT name, tbl_name, sql IS NULL AS automatic FROM sqlite_master
WHERE type = 'index' ORDER BY tbl_name, name
"""
FACT_PER_DAY = """
SELECT COUNT(*), COUNT(DISTINCT snapshot_date), MIN(snapshot_date), MAX(snapshot_date)
FROM fact_game_snapshot
"""
FACT_DAY_COUNTS = "SELECT COUNT(*) FROM fact_game_snapshot GROUP BY snapshot_date ORDER BY snapshot_date"
LOAD_RUNS = """
SELECT run_time, detail FROM pipeline_run
WHERE step = 'src/load.py' AND exit_code = 0 AND trigger = 'scheduled'
ORDER BY run_time
"""
APP_ADDED = re.compile(r"\bapp=\+(\d+)")


def plan(con, sql):
    # a constant prefix joined to a constant query: no value is formatted into SQL
    return " | ".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + sql))


def timed(con, sql, n=5):
    """Median of n runs, in milliseconds, after one warm-up run."""
    con.execute(sql).fetchall()
    runs = []
    for _ in range(n):
        t = time.perf_counter()
        con.execute(sql).fetchall()
        runs.append(time.perf_counter() - t)
    return statistics.median(runs) * 1000


def growth(con, log_db: Path, counts: dict) -> None:
    rows, days, first, last = con.execute(FACT_PER_DAY).fetchone()
    print("\ngrowth")
    if days:
        per_day = statistics.median([r[0] for r in con.execute(FACT_DAY_COUNTS)])
        print(f"  fact_game_snapshot: {rows:,} rows over {days} snapshot day(s) ({first} .. {last}); "
              f"median {per_day:,.0f} rows per day")
        need = 99 * rows / per_day
        print(f"  fact_game_snapshot at 100x ({100 * rows:,} rows): in {need:,.0f} days "
              f"(~{need / 365.25:.1f} years) at {per_day:,.0f} rows/day")
    largest = max(counts, key=counts.get)
    print(f"  largest table: {largest} ({counts[largest]:,} rows)")
    added = []
    if log_db.is_file():
        log = sqlite3.connect(f"file:{log_db.resolve().as_posix()}?mode=ro", uri=True)
        try:
            for run_time, detail in log.execute(LOAD_RUNS):
                m = APP_ADDED.search(detail or "")
                if m:
                    added.append((run_time[:10], int(m.group(1))))
        except sqlite3.Error:
            pass
        finally:
            log.close()
    if largest == "app" and added:
        per_day_app = {}
        for day, n in added:
            per_day_app[day] = per_day_app.get(day, 0) + n
        daily = statistics.median(per_day_app.values())
        print(f"  app: {sum(per_day_app.values()):,} rows added by scheduled loads over {len(per_day_app)} day(s); "
              f"median {daily:,.0f} per day (from pipeline_run)")
        print("  app at 100x: " + (f"in {99 * counts['app'] / daily:,.0f} days (~{99 * counts['app'] / daily / 365.25:,.0f} years)"
                                    if daily else "never at the current rate (0 new apps per day)"))
    else:
        print(f"  {largest}: growth not measurable from this run log (no scheduled load with app=+N); "
              f"see docs/design.md 4")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sizes, plans and times quoted in docs/design.md.")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--log-db", type=Path, default=LOG_DB_PATH)
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if not args.db.exists():
        print(f"measure: {args.db} not found", file=sys.stderr)
        return 1
    con = connect(args.db, readonly=True)
    try:
        print(f"SQLite {sqlite3.sqlite_version} | {args.db.name}: {args.db.stat().st_size / 1e6:.1f} MB "
              f"({con.execute('PRAGMA page_count').fetchone()[0]:,} pages of "
              f"{con.execute('PRAGMA page_size').fetchone()[0]:,} B)")
        counts = {}
        for (name,) in con.execute(TABLES).fetchall():
            if name in COUNT_SQL:
                counts[name] = con.execute(COUNT_SQL[name]).fetchone()[0]
                print(f"  {name:28s} {counts[name]:>12,} rows")
            else:
                print(f"  {name:28s} {'(not in db.COUNT_SQL)':>12}")
        for name, table, automatic in con.execute(INDEXES):
            print(f"  index {name} on {table}{' (automatic: PRIMARY KEY / UNIQUE)' if automatic else ''}")
        growth(con, args.log_db, counts)

        for name, sql in QUERIES.items():
            rows = con.execute(sql).fetchall()
            print(f"\n{name}\n  plan: {plan(con, sql)}\n  time: {timed(con, sql):.2f} ms (median of 5)"
                  f"\n  rows: {len(rows)}")
            if name.startswith("Q2"):
                core = con.execute(Q2_CORE).fetchall()
                print(f"  result: {rows}")
                print(f"  same answer as the M4 query on the cleaned layer: {'YES' if core == rows else 'NO'}"
                      f" | core time: {timed(con, Q2_CORE):.2f} ms | core plan: {plan(con, Q2_CORE)}")
            if name.startswith("Q4"):
                print(f"  result: {rows}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
