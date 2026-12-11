"""Checks that the serving layer agrees with the cleaned layer (M6), before anyone reads it.

Runs in run_pipeline.py right after src/build_serving.py (and before validate.py):

    python src/validate_serving.py                 # checks data/steam_catalog.db (read-only)
    python src/validate_serving.py --prove-stops   # each STOP check made to fail once, through the pipeline

Every check compares the serving tables with an answer computed independently
from the cleaned layer, so that a rule applied in one place and not the other
shows up. A row count alone is not enough (opposite errors cancel), so each
record is also checked to appear exactly once and to have its dimension rows.

Levels: STOP (exit 1, the serving layer must not be read) · WARN (worth a look,
the pipeline goes on) · INFO (a known, stable property, printed every run) · PASS. The database is opened read-only; every value
reaches SQL through a placeholder.

--prove-stops: for each drill in serving_config.DRILLS it copies the database to
a temporary folder, runs the whole pipeline on the copy (run_pipeline.py
--skip-ingest --db <copy>, with SERVING_DRILL=<drill>) and records which check
said STOP and the runner's exit code. The real database and run log are not touched.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import serving_config as cfg
from db import DB_PATH, REPO_ROOT, add_run_time_argument, connect, drill_point, format_run_time, now_run_time


@dataclass
class Result:
    level: str
    name: str
    detail: str


def one(con, sql, params=()):
    row = con.execute(sql, params).fetchone()
    return row[0] if row else None


FLAGS = {"score_flags": json.dumps(list(cfg.TRUSTED_SCORE_FLAGS)),
         "count_flags": json.dumps(list(cfg.TRUSTED_COUNT_FLAGS))}

# ------------------------------------------------------------------ SQL (static)
# 1 Reconciliation (got, expected)
RECON_FACT = "SELECT (SELECT COUNT(*) FROM fact_game_snapshot), (SELECT COUNT(*) FROM review_snapshot_clean)"
RECON_GAMES = """
SELECT (SELECT COUNT(*) FROM dim_game),
       (SELECT COUNT(*) FROM (SELECT app_key FROM app_detail_clean UNION SELECT app_key FROM review_snapshot_clean))
"""
RECON_BRIDGE = """
SELECT (SELECT COUNT(*) FROM bridge_game_genre),
       (SELECT COUNT(*) FROM app_genre
        WHERE app_key IN (SELECT app_key FROM app_detail_clean UNION SELECT app_key FROM review_snapshot_clean))
"""
RECON_TRUSTED = """
SELECT (SELECT COALESCE(SUM(trusted_reviews), 0) FROM fact_game_snapshot),
       (SELECT COALESCE(SUM(total_reviews), 0) FROM review_snapshot_clean
        WHERE review_score_flag  IN (SELECT value FROM json_each(:score_flags))
          AND review_counts_flag IN (SELECT value FROM json_each(:count_flags))
          AND total_reviews > 0)
"""

# 2 Each core record exactly once: one cleaned snapshot (app, UTC day) = one fact row
DUPLICATE_RECORDS = """
SELECT COUNT(*) FROM (SELECT g.steam_appid, f.snapshot_date
                      FROM fact_game_snapshot AS f JOIN dim_game AS g ON g.game_key = f.game_key
                      GROUP BY g.steam_appid, f.snapshot_date HAVING COUNT(*) > 1)
"""
DUPLICATE_GENRES = """
SELECT COUNT(*) FROM (SELECT g.steam_appid, n.steam_genre_id
                      FROM bridge_game_genre AS b
                      JOIN dim_game AS g ON g.game_key = b.game_key
                      JOIN dim_genre AS n ON n.genre_key = b.genre_key
                      GROUP BY g.steam_appid, n.steam_genre_id HAVING COUNT(*) > 1)
"""

# 3 No record without its dimension row
CORE_WITHOUT_FACT = """
SELECT COUNT(*) FROM review_snapshot_clean AS c JOIN app_clean AS a ON a.app_key = c.app_key
WHERE NOT EXISTS (SELECT 1 FROM fact_game_snapshot AS f JOIN dim_game AS g ON g.game_key = f.game_key
                  WHERE g.steam_appid = a.steam_appid AND f.snapshot_date = c.snapshot_date)
"""
FACT_WITHOUT_GAME = """
SELECT COUNT(*) FROM fact_game_snapshot AS f
WHERE NOT EXISTS (SELECT 1 FROM dim_game AS g WHERE g.game_key = f.game_key)
"""
FACT_WITHOUT_DATE = """
SELECT COUNT(*) FROM fact_game_snapshot AS f
WHERE NOT EXISTS (SELECT 1 FROM dim_date AS d
                  WHERE d.date_key = f.snapshot_date_key AND d.local_date = f.snapshot_date)
"""
GAME_WITHOUT_DATE = """
SELECT COUNT(*) FROM dim_game AS g
WHERE g.release_date IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM dim_date AS d
                  WHERE d.date_key = g.release_date_key AND d.local_date = g.release_date)
"""
BRIDGE_WITHOUT_DIM = """
SELECT COUNT(*) FROM bridge_game_genre AS b
WHERE NOT EXISTS (SELECT 1 FROM dim_game AS g WHERE g.game_key = b.game_key)
   OR NOT EXISTS (SELECT 1 FROM dim_genre AS n WHERE n.genre_key = b.genre_key)
"""

# 4 One current row per entity (type 1: one dim_game row per appid; the
#   latest-snapshot rule: exactly one is_latest row per game with snapshots)
GAME_VERSIONS = "SELECT COUNT(*) FROM (SELECT steam_appid FROM dim_game GROUP BY steam_appid HAVING COUNT(*) > 1)"
LATEST_NOT_ONE = """
SELECT COUNT(*) FROM (SELECT game_key FROM fact_game_snapshot
                      GROUP BY game_key HAVING SUM(is_latest) <> 1
                          OR MAX(CASE WHEN is_latest = 1 THEN snapshot_date END) <> MAX(snapshot_date))
"""

# 5 Additive parts agree: per release year, SUM(trusted_positive) / SUM(trusted_reviews)
#   on the latest day from the serving layer = the same share computed from the cleaned
#   layer, with the rules written out again in the core query.
SERVING_SHARE = """
SELECT COALESCE(g.release_year, -1), SUM(f.trusted_positive), SUM(f.trusted_reviews), SUM(f.is_trusted_share)
FROM fact_game_snapshot AS f JOIN dim_game AS g ON g.game_key = f.game_key
WHERE f.is_latest = 1
GROUP BY 1 ORDER BY 1
"""
CORE_SHARE = """
WITH latest AS (
    SELECT r.*, ROW_NUMBER() OVER (PARTITION BY r.app_key ORDER BY r.snapshot_date DESC) AS rn
    FROM review_snapshot_clean AS r
)
SELECT COALESCE(d.release_year, -1),
       SUM(CASE WHEN ok THEN l.total_positive ELSE 0 END),
       SUM(CASE WHEN ok THEN l.total_reviews ELSE 0 END),
       SUM(ok)
FROM (SELECT l.*, (l.review_score_flag  IN (SELECT value FROM json_each(:score_flags))
                   AND l.review_counts_flag IN (SELECT value FROM json_each(:count_flags))
                   AND l.total_reviews > 0) AS ok
      FROM latest AS l WHERE l.rn = 1) AS l
LEFT JOIN app_detail_clean AS d ON d.app_key = l.app_key
GROUP BY 1 ORDER BY 1
"""
SHARE_PARTS = """
SELECT COUNT(*) FROM fact_game_snapshot
WHERE is_trusted_share = 1 AND abs(share_pct - 100.0 * trusted_positive / trusted_reviews) > 1e-9
"""

# 6 Calendar: contiguous, and the fixed-date holidays are there (Jan 1, Jul 4, Dec 25)
CALENDAR_GAPS = """
SELECT (SELECT COUNT(*) FROM dim_date),
       CAST(julianday(MAX(local_date)) - julianday(MIN(local_date)) AS INTEGER) + 1
FROM dim_date
"""
MISSING_FIXED_HOLIDAYS = """
SELECT COUNT(*) FROM dim_date
WHERE strftime('%m-%d', local_date) IN ('01-01', '07-04', '12-25') AND is_holiday = 0
"""
WORKING_DAY_WRONG = """
SELECT COUNT(*) FROM dim_date WHERE is_working_day <> (NOT is_weekend AND NOT is_holiday)
"""

# WARN: coverage (information)
COVERAGE_LATEST = """
SELECT SUM(is_released), SUM(is_released AND is_trusted_share) FROM fact_game_snapshot WHERE is_latest = 1
"""
INCOMPLETE_DAYS = """
SELECT COUNT(*), (SELECT COUNT(DISTINCT snapshot_date) FROM fact_game_snapshot)
FROM (SELECT snapshot_date FROM fact_game_snapshot GROUP BY snapshot_date
      HAVING COUNT(*) < (SELECT COUNT(DISTINCT game_key) FROM fact_game_snapshot))
"""


def got_expected(con, level_name, sql, params=()):
    got, expected = con.execute(sql, params).fetchone()
    return Result("PASS" if got == expected else "STOP", level_name, f"{got:,} = {expected:,}"
                  if got == expected else f"{got:,} vs {expected:,} expected")


def zero(con, name, sql, what):
    n = one(con, sql)
    return Result("PASS" if n == 0 else "STOP", name, f"{n} {what}")


def run_checks(db_path: Path) -> list:
    con = connect(db_path, readonly=True)
    try:
        results = [
            got_expected(con, "reconciliation: fact rows = cleaned snapshots", RECON_FACT),
            got_expected(con, "reconciliation: dim_game rows = sampled apps", RECON_GAMES),
            got_expected(con, "reconciliation: bridge rows = genre listings", RECON_BRIDGE),
            got_expected(con, "reconciliation: trusted reviews = core under the filter", RECON_TRUSTED, FLAGS),
        ]
        dup, dup_g = one(con, DUPLICATE_RECORDS), one(con, DUPLICATE_GENRES)
        results.append(Result("PASS" if dup + dup_g == 0 else "STOP", "each record exactly once",
                              f"{dup} (app, day) in the fact more than once; {dup_g} (app, genre) in the bridge"))
        parts = {"cleaned snapshots without a fact row": one(con, CORE_WITHOUT_FACT),
                 "fact rows without dim_game": one(con, FACT_WITHOUT_GAME),
                 "fact rows without their dim_date day": one(con, FACT_WITHOUT_DATE),
                 "release dates without dim_date": one(con, GAME_WITHOUT_DATE),
                 "bridge rows without a dimension": one(con, BRIDGE_WITHOUT_DIM)}
        bad = {k: v for k, v in parts.items() if v}
        results.append(Result("PASS" if not bad else "STOP", "no record without its dimension row",
                              f"{len(parts)} checks, 0 missing" if not bad
                              else "; ".join(f"{v} {k}" for k, v in bad.items())))
        versions, latest = one(con, GAME_VERSIONS), one(con, LATEST_NOT_ONE)
        results.append(Result("PASS" if versions + latest == 0 else "STOP", "one current row per game",
                              f"{versions} appid(s) with more than one dim_game row; "
                              f"{latest} game(s) without exactly one is_latest row on its newest day"))
        serving = {r[0]: r[1:] for r in con.execute(SERVING_SHARE)}
        core = {r[0]: r[1:] for r in con.execute(CORE_SHARE, FLAGS)}
        differ = sorted(y for y in set(serving) | set(core) if serving.get(y) != core.get(y))
        parts_bad = one(con, SHARE_PARTS)
        weighted = [(y, 100.0 * p / n) for y, (p, n, _) in sorted(core.items()) if n]
        results.append(Result(
            "PASS" if not differ and not parts_bad else "STOP", "additive parts agree with the core",
            f"{len(core)} release years: SUM(trusted_positive)/SUM(trusted_reviews) = core share in every year"
            f" (e.g. {weighted[0][0]}: {weighted[0][1]:.2f} %)" if not differ and not parts_bad and weighted
            else f"{len(differ)} year(s) differ: " + ", ".join(
                f"{'no year' if y == -1 else y} serving {serving.get(y)} vs core {core.get(y)}" for y in differ[:4])
            + (f"; {parts_bad} share_pct not equal to its parts" if parts_bad else "")))
        rows, days = con.execute(CALENDAR_GAPS).fetchone()
        missing_h, wrong_w = one(con, MISSING_FIXED_HOLIDAYS), one(con, WORKING_DAY_WRONG)
        ok = rows == days and missing_h == 0 and wrong_w == 0
        results.append(Result("PASS" if ok else "STOP", "calendar complete, holidays present",
                              f"{rows:,} rows for {days:,} days; {missing_h} Jan 1 / Jul 4 / Dec 25 not a holiday; "
                              f"{wrong_w} wrong is_working_day"))
        released, trusted = con.execute(COVERAGE_LATEST).fetchone()
        incomplete, n_days = con.execute(INCOMPLETE_DAYS).fetchone()
        # INFO, not WARN: about 40 % of released games have fewer than 10 reviews on every
        # run (M4 F-03); a WARN that fires every run stops being read (docs/pipeline.md 4).
        # The day-completeness line below is the one that changes suddenly: that one WARNs.
        results.append(Result("INFO" if (released or 0) > (trusted or 0) else "PASS",
                              "coverage: released games with a trusted share (latest day)",
                              f"{trusted or 0} of {released or 0}; {(released or 0) - (trusted or 0)} not valid "
                              f"(fewer than 10 reviews) - information, M4 F-03"))
        results.append(Result("WARN" if incomplete else "PASS", "coverage: snapshot days with every game",
                              f"{n_days - incomplete} of {n_days} day(s) complete"))
        return results
    finally:
        con.close()


# ------------------------------------------------------------ --prove-stops
EXPECTED_STOP = {
    "drop_row": "reconciliation: fact rows = cleaned snapshots",
    "boundary_dup": "each record exactly once",
    "short_calendar": "no record without its dimension row",
    "no_latest": "one current row per game",
    "filter_mismatch": "additive parts agree with the core",
    "drop_holiday": "calendar complete, holidays present",
}
assert set(EXPECTED_STOP) == set(cfg.DRILLS)


def prove_stops(db_path: Path, run_time: str) -> int:
    failures = 0
    with tempfile.TemporaryDirectory(prefix="m6_drill_") as tmp:
        for drill, check in EXPECTED_STOP.items():
            copy = Path(tmp) / "drill.db"
            shutil.copyfile(db_path, copy)
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            env[cfg.DRILL_ENV] = drill
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "src" / "run_pipeline.py"), "--skip-ingest", "--run-time", run_time,
                 "--db", str(copy), "--log-db", str(Path(tmp) / "log.db"), "--lock", str(Path(tmp) / "lock")],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
            stops = [l for l in proc.stdout.splitlines() if l.startswith("STOP")]
            said = any(check in l for l in stops)
            last = [l for l in proc.stdout.splitlines() if l.startswith("PIPELINE")][-1:] or ["(no runner line)"]
            ok = said and proc.returncode != 0
            failures += not ok
            print(f"{'OK  ' if ok else 'FAIL'} {drill:<16} {cfg.DRILLS[drill]}")
            for l in stops:
                print(f"       {l}")
            print(f"       runner: {last[0]}  -> exit {proc.returncode}")
            copy.unlink()
    print(f"\n{len(EXPECTED_STOP) - failures}/{len(EXPECTED_STOP)} STOP checks failed when the build was broken")
    return 0 if failures == 0 else 1


# ------------------------------------------------------------------------ main
def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Check the serving layer against the cleaned layer.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"database (default: {DB_PATH})")
    add_run_time_argument(parser)
    parser.add_argument("--prove-stops", action="store_true",
                        help="break the build once per STOP check (on temporary copies) and run the pipeline")
    args = parser.parse_args()
    run_time = format_run_time(args.run_time or now_run_time())
    drill_point("src/validate_serving.py")
    if not args.db.is_file():
        print(f"{args.db} does not exist - run python src/run_pipeline.py --skip-ingest")
        return 2
    if args.prove_stops:
        return prove_stops(args.db, run_time)
    try:
        results = run_checks(args.db)
    except Exception as exc:                            # noqa: BLE001 - a missing table is a STOP, not a crash
        print(f"STOP  serving layer readable  {type(exc).__name__}: {exc} - run python src/build_serving.py")
        print("SUMMARY: checks=0 status=STOP (serving layer not readable)")
        return 1
    width = max(len(r.name) for r in results)
    for r in results:
        print(f"{r.level:<5} {r.name:<{width}}  {r.detail}")
    levels = [r.level for r in results]
    counts = (f"{len(results)} serving checks: {levels.count('PASS')} PASS · {levels.count('INFO')} INFO · "
              f"{levels.count('WARN')} WARN · "
              f"{levels.count('STOP')} STOP")
    print(f"\n{counts}")
    print("STATUS: STOP - do not read the serving layer" if "STOP" in levels else "STATUS: OK")
    stopped = [r.name for r in results if r.level == "STOP"]
    print(f"SUMMARY: {counts}" + (f" | {'; '.join(stopped)}" if stopped else ""))
    return 1 if "STOP" in levels else 0


if __name__ == "__main__":
    sys.exit(main())
