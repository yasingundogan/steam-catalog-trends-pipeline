"""STOP checks on the M7 training table, before train_model.py may read it.

Runs in run_pipeline.py right after src/build_training.py:

    python src/validate_training.py                 # checks data/steam_catalog.db (read-only)
    python src/validate_training.py --prove-stops   # each drill made to fail once, through the pipeline

Every check compares train_game_day with an answer derived independently, in Python,
from the serving layer's fact table (fact_game_snapshot), so a rule applied in the
build and not here (or the other way round) shows up.

STOP checks (exit 1, the table must not be trained on):
  1 every target row is a valid unit of the serving layer
  2 every feature comes from the time it claims (feature_day = target_day - 1 day,
    lag_day = target_day - 2 days, the week window inside [d-8, d-2]) and its value
    equals the serving layer's value on that day
  3 one row per unit (game_key, target_day)
  4 every eligible unit is in the table (none missing)
INFO: size, date range, share of zero targets, days available for train_model.py.

--prove-stops: for each drill in model_config.DRILLS it copies the database to a
temporary folder, runs the whole pipeline on the copy (run_pipeline.py --skip-ingest
--db <copy>, with TRAINING_DRILL=<drill>) and records which check said STOP and the
runner's exit code. The real database, run log and model are not touched.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import model_config as cfg
from db import DB_PATH, REPO_ROOT, add_run_time_argument, connect, drill_point, format_run_time, now_run_time


@dataclass
class Result:
    level: str
    name: str
    detail: str


# ------------------------------------------------------------------ SQL (static)
FACT_SQL = """
SELECT f.game_key, f.snapshot_date, f.total_reviews, f.is_released, f.age_days
FROM fact_game_snapshot AS f
JOIN dim_game AS g ON g.game_key = f.game_key
"""
DATES_SQL = "SELECT local_date, date_key, weekday_num, is_weekend, is_holiday, domain_period FROM dim_date"
TRAIN_SQL = """
SELECT game_key, target_day, target_date_key, feature_day, lag_day, window_start_day, window_days,
       target_new_reviews, lag1_new_reviews, mean7_new_reviews, total_reviews_feature, age_days_feature,
       target_weekday_num, target_is_weekend, target_is_holiday, target_in_winter_window
FROM train_game_day
"""
DUP_SQL = "SELECT COUNT(*) FROM (SELECT 1 FROM train_game_day GROUP BY game_key, target_day HAVING COUNT(*) > 1)"
BUILD_SQL = "SELECT built_by_run_id, row_count, sha256, drill FROM training_build"

CHECK_UNIT = "every target row is a valid unit"
CHECK_TIME = "every feature from the time it claims"
CHECK_ONE = "one row per unit"
CHECK_ALL = "every eligible unit present"


def iso(d: date) -> str:
    return d.isoformat()


def day_before(day: str, n: int) -> str:
    return iso(date.fromisoformat(day) - timedelta(days=n))


def examples(items, k=3) -> str:
    items = sorted(set(items))
    return ", ".join(f"{g}@{d}" for g, d in items[:k]) + (" ..." if len(items) > k else "")


def run_checks(db_path: Path) -> list:
    con = connect(db_path, readonly=True)
    try:
        fact = {}
        for game, day, total, released, age in con.execute(FACT_SQL):
            fact[(game, day)] = (total, released, age)
        dates = {r[0]: r[1:] for r in con.execute(DATES_SQL)}
        cols = ("game_key", "target_day", "target_date_key", "feature_day", "lag_day", "window_start_day",
                "window_days", "target", "lag1", "mean7", "total_feature", "age_feature", "weekday_num",
                "is_weekend", "is_holiday", "in_winter")
        rows = [dict(zip(cols, r)) for r in con.execute(TRAIN_SQL)]
        dup = con.execute(DUP_SQL).fetchone()[0]
        build = con.execute(BUILD_SQL).fetchall()
    finally:
        con.close()

    usable = {k: v for k, v in fact.items() if v[0] is not None}

    def eligible(game, day):
        """The unit rule, written again from the problem card: counts on d, d-1, d-2; released by d-2."""
        d1, d2 = (game, day_before(day, 1)), (game, day_before(day, 2))
        return (game, day) in usable and d1 in usable and d2 in usable and usable[d2][1] == 1

    results = []
    # 1 valid units
    invalid = [(r["game_key"], r["target_day"]) for r in rows if not eligible(r["game_key"], r["target_day"])]
    bad_key = [(r["game_key"], r["target_day"]) for r in rows
               if r["target_day"] not in dates or dates[r["target_day"]][0] != r["target_date_key"]]
    results.append(Result("PASS" if not invalid and not bad_key else "STOP", CHECK_UNIT,
                          f"{len(invalid)} row(s) not a game-day with usable counts on d, d-1, d-2 in "
                          f"fact_game_snapshot (released by d-2); {len(bad_key)} with a wrong date key"
                          + (f" - e.g. {examples(invalid + bad_key)}" if invalid or bad_key else "")))

    # 2 features from the claimed time, with the claimed values
    wrong_time, wrong_value = [], []
    for r in rows:
        g, d = r["game_key"], r["target_day"]
        if (r["feature_day"] != day_before(d, 1) or r["lag_day"] != day_before(d, 2)
                or not (day_before(d, cfg.WINDOW_DAYS + 1) <= r["window_start_day"] <= r["lag_day"])
                or (date.fromisoformat(r["feature_day"]) - date.fromisoformat(r["window_start_day"])).days
                != r["window_days"]):
            wrong_time.append((g, d))
            continue
        t, y, l, w = (usable.get((g, x)) for x in (d, r["feature_day"], r["lag_day"], r["window_start_day"]))
        if None in (t, y, l, w):
            wrong_value.append((g, d))
            continue
        cal = dates.get(d)
        expected = (t[0] - y[0], y[0] - l[0], y[0], y[2])
        got = (r["target"], r["lag1"], r["total_feature"], r["age_feature"])
        mean_ok = abs(r["mean7"] - (y[0] - w[0]) / r["window_days"]) < 1e-9
        cal_ok = cal is not None and (r["weekday_num"], r["is_weekend"], r["is_holiday"], r["in_winter"]) == \
            (cal[1], cal[2], cal[3], int(cal[4] == "winter_holidays"))
        if got != expected or not mean_ok or not cal_ok:
            wrong_value.append((g, d))
    results.append(Result("PASS" if not wrong_time and not wrong_value else "STOP", CHECK_TIME,
                          f"{len(wrong_time)} row(s) whose feature_day / lag_day / window is not the calendar day "
                          f"it should be (d-1, d-2, within [d-{cfg.WINDOW_DAYS + 1}, d-2]); {len(wrong_value)} whose "
                          f"values differ from the serving layer on those days"
                          + (f" - e.g. {examples(wrong_time + wrong_value)}" if wrong_time or wrong_value else "")))

    # 3 one row per unit
    results.append(Result("PASS" if dup == 0 else "STOP", CHECK_ONE, f"{dup} (game_key, target_day) duplicated"))

    # 4 completeness
    expected_units = {(g, d) for (g, d) in usable if eligible(g, d)}
    present = {(r["game_key"], r["target_day"]) for r in rows}
    missing = expected_units - present
    results.append(Result("PASS" if not missing else "STOP", CHECK_ALL,
                          f"{len(present & expected_units):,} of {len(expected_units):,} eligible game-days"
                          + (f"; missing e.g. {examples(missing)}" if missing else "")))

    # build record
    ok_build = len(build) == 1 and build[0][1] == len(rows)
    results.append(Result("PASS" if ok_build else "STOP", "build record matches the table",
                          f"{len(build)} training_build row(s); run {build[0][0] if build else '-'}"
                          + (f"; drill {build[0][3]}" if build and build[0][3] else "")))

    # INFO
    days = sorted({r["target_day"] for r in rows})
    zeros = sum(1 for r in rows if r["target"] == 0)
    results.append(Result("INFO", "size", f"{len(rows):,} rows · {len({r['game_key'] for r in rows})} games · "
                          f"{len(days)} target days" + (f" ({days[0]} .. {days[-1]})" if days else "")
                          + f" · {zeros:,} rows with 0 new reviews"
                          + (f" ({100 * zeros / len(rows):.1f} %)" if rows else "")))
    need = cfg.TEST_DAYS + cfg.MIN_FIT_DAYS + 1
    results.append(Result("PASS" if len(days) >= need else "WARN", "enough days for train_model.py",
                          f"{len(days)} target days; train_model.py needs >= {need} "
                          f"({cfg.TEST_DAYS} test + {cfg.MIN_FIT_DAYS} fit + 1 development origin)"))
    return results


# ------------------------------------------------------------ --prove-stops
EXPECTED_STOP = {
    "lag_over_rows": CHECK_TIME,
    "phantom_target": CHECK_UNIT,
}
assert set(EXPECTED_STOP) == set(cfg.DRILLS)


def prove_stops(db_path: Path, run_time: str) -> int:
    failures = 0
    with tempfile.TemporaryDirectory(prefix="m7_drill_") as tmp:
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
    print(f"\n{len(EXPECTED_STOP) - failures}/{len(EXPECTED_STOP)} drills stopped the pipeline at validate_training.py")
    return 0 if failures == 0 else 1


# ------------------------------------------------------------------------ main
def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="STOP checks on the M7 training table.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"database (default: {DB_PATH})")
    add_run_time_argument(parser)
    parser.add_argument("--prove-stops", action="store_true",
                        help="break the build once per drill (on temporary copies) and run the pipeline")
    args = parser.parse_args()
    run_time = format_run_time(args.run_time or now_run_time())
    drill_point("src/validate_training.py")
    if not args.db.is_file():
        print(f"{args.db} does not exist - run python src/run_pipeline.py --skip-ingest")
        return 2
    if args.prove_stops:
        return prove_stops(args.db, run_time)
    try:
        results = run_checks(args.db)
    except Exception as exc:                            # noqa: BLE001 - a missing table is a STOP, not a crash
        print(f"STOP  training table readable  {type(exc).__name__}: {exc} - run python src/build_training.py")
        print("SUMMARY: checks=0 status=STOP (training table not readable)")
        return 1
    width = max(len(r.name) for r in results)
    for r in results:
        print(f"{r.level:<5} {r.name:<{width}}  {r.detail}")
    levels = [r.level for r in results]
    counts = (f"{len(results)} training checks: {levels.count('PASS')} PASS · {levels.count('INFO')} INFO · "
              f"{levels.count('WARN')} WARN · {levels.count('STOP')} STOP")
    print(f"\n{counts}")
    print("STATUS: STOP - do not train on this table" if "STOP" in levels else "STATUS: OK")
    stopped = [r.name for r in results if r.level == "STOP"]
    print(f"SUMMARY: {counts}" + (f" | {'; '.join(stopped)}" if stopped else ""))
    return 1 if "STOP" in levels else 0


if __name__ == "__main__":
    sys.exit(main())
