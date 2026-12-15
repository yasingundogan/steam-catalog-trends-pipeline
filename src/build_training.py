"""Build the M7 training table (sql/training_schema.sql) from the serving layer.

Run from the repository root, after build_serving.py (run_pipeline.py does it):

    python src/build_training.py                    # rebuilds train_game_day in data/steam_catalog.db
    python src/build_training.py --db x.db          # another database
    python src/build_training.py --run-id 1a2b3c4d  # the runner passes its run_id (copied into the model card)

Pipeline: ... -> build_serving.py -> validate_serving.py -> build_training.py (this)
-> validate_training.py -> validate.py -> train_model.py.

How it behaves
- Reads ONLY the serving layer (fact_game_snapshot, dim_game, dim_date).
- One row per prediction: one panel game x one UTC target day d (the grain of the
  problem card, docs/model_report.md section 1), for every game-day with usable
  review counts on d, d-1 and d-2, released by d-2.
- "Yesterday" comes from the calendar: every feature is read from the snapshot of
  date(d, '-1 day'), joined on the date, never from the previous row (Week 10, 1.3).
  feature_day, lag_day and window_start_day record where each feature came from.
- No statistic over rows: means, medians, scalers are fitted by train_model.py on
  the training rows only. This step cannot leak the test days into anything.
- One transaction: both tables are dropped, recreated and filled inside BEGIN ...
  COMMIT. If anything fails, the previous training table stays.
- Reproducible: no clock is read (--run-time is recorded, no rule uses it); rows are
  inserted in key order; the sha256 of the table is printed and stored.
- Parameterised: every value reaches SQL through a placeholder.
- Exit 0 with STATUS: COMPLETE, or 1 with STATUS: FAILED - rolled back.

Failure drills (docs/model_report.md, section 2): TRAINING_DRILL=<name> builds a
broken table on purpose (names in model_config.DRILLS). Off by default.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import sys
import time
import traceback
from pathlib import Path

import model_config as cfg
from build_serving import BuildError, schema_statements
from db import (DB_PATH, REPO_ROOT, add_run_time_argument, connect, drill_point,
                format_run_time, now_run_time)

TRAINING_SCHEMA_PATH = REPO_ROOT / "sql" / "training_schema.sql"

# ------------------------------------------------------------------ SQL (static)
DROP_SQL = (
    "DROP TABLE IF EXISTS train_game_day",
    "DROP TABLE IF EXISTS training_build",
)

SERVING_PRESENT = """
SELECT COUNT(*) FROM sqlite_master
WHERE type = 'table' AND name IN ('fact_game_snapshot', 'dim_game', 'dim_date')
"""

# The snapshots a prediction may use: usable cleaned counts (total_reviews is NULL
# when cleaning did not trust them). One CTE shared by both variants below.
_USABLE = """
WITH s AS (
    SELECT game_key, snapshot_date, total_reviews, is_released, age_days
    FROM fact_game_snapshot
    WHERE total_reviews IS NOT NULL
)"""

# The correct build: d-1 and d-2 are CALENDAR days, joined on the date.
_UNITS_CALENDAR = """,
u AS (
    SELECT t.game_key,
           t.snapshot_date                     AS target_day,
           y.snapshot_date                     AS feature_day,
           l.snapshot_date                     AS lag_day,
           t.total_reviews - y.total_reviews   AS target_new_reviews,
           y.total_reviews - l.total_reviews   AS lag1_new_reviews,
           y.total_reviews                     AS total_reviews_feature,
           y.age_days                          AS age_days_feature
    FROM s AS t
    JOIN s AS y ON y.game_key = t.game_key AND y.snapshot_date = date(t.snapshot_date, '-1 day')
    JOIN s AS l ON l.game_key = t.game_key AND l.snapshot_date = date(t.snapshot_date, '-2 day')
    WHERE l.is_released = 1
)"""

# Drill lag_over_rows: the classic mistake - "yesterday" is the previous ROW.
# Across a gap in the snapshots (a missed day, or 2026-10-03 -> 2026-11-30) the
# feature then comes from weeks before the target.
_UNITS_ROWS = """,
r AS (
    SELECT s.*,
           LAG(snapshot_date, 1) OVER w AS prev_day,  LAG(total_reviews, 1) OVER w AS prev_total,
           LAG(age_days, 1)      OVER w AS prev_age,
           LAG(snapshot_date, 2) OVER w AS prev2_day, LAG(total_reviews, 2) OVER w AS prev2_total,
           LAG(is_released, 2)   OVER w AS prev2_released
    FROM s
    WINDOW w AS (PARTITION BY game_key ORDER BY snapshot_date)
),
u AS (
    SELECT game_key, snapshot_date AS target_day, prev_day AS feature_day, prev2_day AS lag_day,
           total_reviews - prev_total AS target_new_reviews, prev_total - prev2_total AS lag1_new_reviews,
           prev_total AS total_reviews_feature, prev_age AS age_days_feature
    FROM r
    WHERE prev2_day IS NOT NULL AND prev2_released = 1
)"""

_INSERT = """,
w AS (
    SELECT u.*,
           COALESCE((SELECT MIN(e.snapshot_date) FROM s AS e
                     WHERE e.game_key = u.game_key AND e.is_released = 1
                       AND e.snapshot_date >= date(u.feature_day, :window_back)
                       AND e.snapshot_date <= u.lag_day),
                    u.lag_day)                                    AS window_start_day   -- lag_day is always in range
    FROM u
),
x AS (
    SELECT w.*,
           CAST(julianday(w.feature_day) - julianday(w.window_start_day) AS INTEGER) AS window_days,
           (SELECT e.total_reviews FROM s AS e
            WHERE e.game_key = w.game_key AND e.snapshot_date = w.window_start_day) AS window_start_total
    FROM w
)
INSERT INTO train_game_day (game_key, target_day, target_date_key, feature_day, lag_day, window_start_day,
                            window_days, target_new_reviews, lag1_new_reviews, mean7_new_reviews,
                            total_reviews_feature, age_days_feature, target_weekday_num, target_is_weekend,
                            target_is_holiday, target_in_winter_window, release_cohort)
SELECT x.game_key, x.target_day, d.date_key, x.feature_day, x.lag_day, x.window_start_day, x.window_days,
       x.target_new_reviews, x.lag1_new_reviews,
       1.0 * (x.total_reviews_feature - x.window_start_total) / x.window_days,
       x.total_reviews_feature, x.age_days_feature,
       d.weekday_num, d.is_weekend, d.is_holiday,
       COALESCE(d.domain_period = 'winter_holidays', 0),
       g.release_cohort
FROM x
JOIN dim_date AS d ON d.local_date = x.target_day
JOIN dim_game AS g ON g.game_key = x.game_key
ORDER BY x.game_key, x.target_day
"""

BUILD_SQL = {
    "calendar": _USABLE + _UNITS_CALENDAR + _INSERT,
    "lag_over_rows": _USABLE + _UNITS_ROWS + _INSERT,
}

# Drill phantom_target: one more row for a day on which the game has no snapshot.
DRILL_PHANTOM = """
INSERT INTO train_game_day
SELECT game_key, date(target_day, '+1 day'), target_date_key + 1, date(feature_day, '+1 day'),
       date(lag_day, '+1 day'), window_start_day, window_days, target_new_reviews, lag1_new_reviews,
       mean7_new_reviews, total_reviews_feature, age_days_feature, target_weekday_num, target_is_weekend,
       target_is_holiday, target_in_winter_window, release_cohort
FROM train_game_day AS t
WHERE NOT EXISTS (SELECT 1 FROM train_game_day AS n
                  WHERE n.game_key = t.game_key AND n.target_day = date(t.target_day, '+1 day'))
ORDER BY target_day DESC, game_key
LIMIT 1
"""

DUMP_TRAINING = "SELECT * FROM train_game_day ORDER BY game_key, target_day"
SUMMARY_SQL = """
SELECT COUNT(*), COUNT(DISTINCT game_key), COUNT(DISTINCT target_day), MIN(target_day), MAX(target_day),
       SUM(target_new_reviews = 0)
FROM train_game_day
"""
INSERT_BUILD = """
INSERT INTO training_build (built_by_run_id, run_time, row_count, first_target_day, last_target_day, sha256, drill)
VALUES (:run_id, :run_time, :rows, :first, :last, :sha256, :drill)
"""


def table_sha256(con) -> str:
    digest = hashlib.sha256()
    for row in con.execute(DUMP_TRAINING):
        digest.update(repr(row).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def build(con, drill: str, run_id, run_time: str) -> dict:
    """Drop, recreate and fill the training tables. Runs inside the caller's transaction."""
    if con.execute(SERVING_PRESENT).fetchone()[0] != 3:
        raise BuildError("the serving layer is missing - run python src/build_serving.py first")
    for sql in DROP_SQL:
        con.execute(sql)
    drill_point("src/build_training.py")     # M5 failure drill (off by default): fails after the drops
    for statement in schema_statements(TRAINING_SCHEMA_PATH.read_text(encoding="utf-8")):
        con.execute(statement)
    variant = "lag_over_rows" if drill == "lag_over_rows" else "calendar"
    con.execute(BUILD_SQL[variant], {"window_back": f"-{cfg.WINDOW_DAYS} day"})
    if drill == "phantom_target":
        con.execute(DRILL_PHANTOM)
    rows, games, days, first, last, zeros = con.execute(SUMMARY_SQL).fetchone()
    sha = table_sha256(con)
    con.execute(INSERT_BUILD, {"run_id": run_id, "run_time": run_time, "rows": rows, "first": first,
                               "last": last, "sha256": sha, "drill": drill or None})
    return {"rows": rows, "games": games, "days": days, "first": first, "last": last,
            "zeros": zeros or 0, "sha256": sha}


def run(db_path: Path, run_id, run_time: str) -> int:
    drill = os.environ.get(cfg.DRILL_ENV, "").strip()
    if drill and drill not in cfg.DRILLS:
        print(f"{cfg.DRILL_ENV}={drill!r} is not a drill; known: {', '.join(cfg.DRILLS)}")
        return 2
    if not Path(db_path).is_file():
        print(f"{db_path} does not exist - run python src/run_pipeline.py --skip-ingest")
        print("SUMMARY: rows_added=0 status=FAILED (no database)")
        return 1
    print(f"build_training.py - training table in {db_path} (run {run_id or 'by hand'})")
    if drill:
        print(f"DRILL: {cfg.DRILL_ENV}={drill} - {cfg.DRILLS[drill]}")
    con = connect(db_path)
    error, info = "", {}
    started = time.perf_counter()
    try:
        try:
            with con:                                   # ONE transaction: commit on success, roll back on error
                con.execute("BEGIN")
                info = build(con, drill, run_id, run_time)
        except Exception as exc:                        # noqa: BLE001 - reported, and rolled back
            error = f"{type(exc).__name__}: {exc}"
            if not isinstance(exc, (BuildError, sqlite3.Error)):
                traceback.print_exc()
    finally:
        con.close()
    seconds = time.perf_counter() - started

    if error:
        print(f"error: {error}")
        print("STATUS: FAILED - rolled back, the training table is as it was before this run")
        print(f"SUMMARY: rows_added=0 status=FAILED{' drill=' + drill if drill else ''}")
        return 1
    zero_pct = 100.0 * info["zeros"] / info["rows"] if info["rows"] else 0.0
    print(f"  train_game_day: {info['rows']:,} rows · {info['games']} games · {info['days']} target days "
          f"({info['first']} .. {info['last']})")
    print(f"  rows with 0 new reviews: {info['zeros']:,} ({zero_pct:.1f} %)")
    print(f"  training sha256: {info['sha256'][:16]}  ({seconds:.2f} s)")
    print("STATUS: COMPLETE")
    print(f"SUMMARY: rows_added=0 training_rows={info['rows']} games={info['games']} days={info['days']} "
          f"first={info['first']} last={info['last']} sha256={info['sha256'][:12]} seconds={seconds:.3f}"
          f"{' drill=' + drill if drill else ''} status=COMPLETE")
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Build the M7 training table from the serving layer.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"database file (default: {DB_PATH})")
    parser.add_argument("--run-id", default=None, help="run_id of the pipeline run (run_pipeline.py passes it)")
    add_run_time_argument(parser)
    args = parser.parse_args()
    run_time = format_run_time(args.run_time or now_run_time())
    print(f"run time: {run_time} (recorded; no training rule depends on it)")
    return run(args.db, args.run_id, run_time)


if __name__ == "__main__":
    sys.exit(main())
