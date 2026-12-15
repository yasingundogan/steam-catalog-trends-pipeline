"""Checks from OUTSIDE the pipeline (M5): is it running, and is the data complete?

Run from the repository root - on its own schedule, a few minutes after each
pipeline run (ops/crontab.txt), so it still runs when the pipeline's schedule breaks:

    python src/monitor.py                          # now (UTC)
    python src/monitor.py --now 2026-11-20T09:30Z  # as if it were that time
    python src/monitor.py --summary                # + the run-log summary for docs/pipeline.md
    python src/monitor.py --calendar 10            # + snapshots per UTC day, last 10 days incl. today

It reads the run log (data/pipeline_log.db) and the database (data/steam_catalog.db)
READ-ONLY, prints one line per check - PASS or ALARM with a short detail - and
exits 1 if any check raises an ALARM (0 otherwise). A missing run log or
database is an ALARM, not a crash.

Checks
1 last success   the last full run (ingest ... validate, every step exit 0) is recent enough
2 gaps           no gap between consecutive scheduled runs is longer than allowed
3 completeness   every panel app has a review snapshot for every UTC day, checked
                 against a calendar of days (data the pipeline lost for good)
4 freshness      every panel app's newest snapshot is recent, measured from --now

Every value reaches SQL through a placeholder.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from db import DB_PATH, LOG_DB_PATH, connect, format_run_time, now_run_time, parse_run_time

# ----------------------------------------------------------------- thresholds
# The schedule (ops/crontab.txt) runs the pipeline every 6 hours, at 00:07, 06:07,
# 12:07 and 18:07 UTC, and monitor.py 20 minutes after each run.

# 1 Last success: 2 x the 6 h interval (one failed or missed run is tolerated, the
#   second raises the alarm) + 1 h for a slow run.
LAST_SUCCESS_MAX_HOURS = 13
# A full run has an ingest step and ends with validate.py, every step exit 0 (a --skip-ingest
# run is not a full run). M6 added build_serving.py and validate_serving.py, so a full run
# has 6 steps from M6 on and had 4 before: the rule names the first and last step instead
# of counting steps, so older runs in the log still count. M7 adds build_training.py and
# validate_training.py before validate.py and train_model.py after it; MAX(exit_code) = 0 still
# requires every step that ran, train_model.py included, to succeed.

# 2 Gaps: the interval (6 h) + 1 h of slack for a run that started late (laptop just
#   woke up). Anything longer means at least one scheduled run did not happen.
MAX_GAP_HOURS = 7
#   Look at the last 2 days: long enough that every gap is reported on ~8 monitor
#   runs in a row, short enough that an old, explained gap does not alarm for ever.
GAP_WINDOW_DAYS = 2

# 3 Completeness: the last 7 COMPLETE UTC days (today is still being fetched, so it
#   is left to the freshness check), but never before the first scheduled run.
COMPLETENESS_DAYS = 7

# 4 Freshness: one snapshot per app per UTC day, fetched by the first run of the day.
#   Just before the next day's first run the newest is ~24 h old; one missed run adds
#   6 h; 6 h more slack -> 36 h. The same value as validate.py (clean_config.py).
FRESHNESS_MAX_HOURS = 36

# ------------------------------------------------------------------ SQL (static)
LAST_SUCCESS = """
SELECT MAX(run_time) AS last_success,
       ROUND((julianday(:now) - julianday(MAX(run_time))) * 24, 1) AS hours_ago
FROM (SELECT run_id, run_time FROM pipeline_run
      WHERE run_time <= :now
      GROUP BY run_id
      HAVING SUM(step = 'src/ingest.py') = 1 AND SUM(step = 'src/validate.py') = 1
         AND MAX(exit_code) = 0)
"""
LAST_RUN = """
SELECT run_time, step, exit_code, detail FROM pipeline_run
WHERE run_time <= :now ORDER BY run_time DESC, started_at DESC LIMIT 1
"""
# Scheduled runs in the window, plus the last one before it (so a gap that started
# before the window is still seen), and the gap to each from the previous one.
GAPS = """
WITH runs AS (
    SELECT DISTINCT run_time FROM pipeline_run
    WHERE trigger = 'scheduled' AND run_time <= :now
      AND run_time >= COALESCE((SELECT MAX(run_time) FROM pipeline_run
                                WHERE trigger = 'scheduled' AND run_time < :since), :since)
)
SELECT previous_run, run_time, hours_since FROM (
    SELECT LAG(run_time) OVER (ORDER BY run_time) AS previous_run, run_time,
           ROUND((julianday(run_time) - julianday(LAG(run_time) OVER (ORDER BY run_time))) * 24, 1)
               AS hours_since
    FROM runs)
WHERE hours_since > :max_gap_hours
ORDER BY run_time
"""
SCHEDULED_RUNS_IN_WINDOW = """
SELECT COUNT(DISTINCT run_time) FROM pipeline_run
WHERE trigger = 'scheduled' AND run_time >= :since AND run_time <= :now
"""
FIRST_SCHEDULED_RUN = "SELECT MIN(run_time) FROM pipeline_run WHERE trigger = 'scheduled'"

PANEL_SIZE = "SELECT COUNT(DISTINCT app_key) FROM review_snapshot"
# Calendar of expected days, LEFT JOIN the snapshots: days with fewer apps than the panel.
COMPLETENESS = """
WITH RECURSIVE periods(p) AS (
    SELECT :first_period
    UNION ALL
    SELECT date(p, '+1 day') FROM periods WHERE p < :last_period
)
SELECT p AS period, COUNT(r.app_key) AS entities
FROM periods LEFT JOIN review_snapshot AS r ON r.snapshot_date = p
GROUP BY p
HAVING COUNT(r.app_key) < :expected_entities
ORDER BY p
"""
# The same calendar without the filter, for evidence (--calendar): before / after a recovery.
CALENDAR = """
WITH RECURSIVE periods(p) AS (
    SELECT :first_period
    UNION ALL
    SELECT date(p, '+1 day') FROM periods WHERE p < :last_period
)
SELECT p AS period, COUNT(r.app_key) AS entities, MIN(r.retrieved_at), MAX(r.retrieved_at)
FROM periods LEFT JOIN review_snapshot AS r ON r.snapshot_date = p
GROUP BY p ORDER BY p
"""
FRESHNESS = """
SELECT a.steam_appid, MAX(r.retrieved_at) AS latest
FROM review_snapshot AS r JOIN app AS a ON a.app_key = r.app_key
GROUP BY a.steam_appid
HAVING MAX(r.retrieved_at) < strftime('%Y-%m-%dT%H:%M:%SZ', :now, :minus_hours)
ORDER BY latest, a.steam_appid
"""
FEED_LATEST = "SELECT MAX(retrieved_at) FROM review_snapshot"

RUN_LOG_SUMMARY = """
WITH runs AS (
    SELECT run_id, MIN(run_time) AS run_time, MIN(trigger) AS trigger,
           MAX(exit_code) AS worst,
           SUM(step = 'src/ingest.py') = 1 AND SUM(step = 'src/validate.py') = 1 AS full_run
    FROM pipeline_run GROUP BY run_id
)
SELECT trigger,
       MIN(run_time) AS first_run, MAX(run_time) AS last_run, COUNT(*) AS runs,
       COUNT(DISTINCT substr(run_time, 1, 10)) AS days_with_runs,
       ROUND(julianday(MAX(run_time)) - julianday(MIN(run_time)), 1) AS days_covered,
       SUM(worst = 0 AND full_run) AS full_ok, SUM(worst <> 0) AS failed
FROM runs GROUP BY trigger ORDER BY trigger DESC
"""
FAILURES_BY_STEP = """
SELECT trigger, step, exit_code, COUNT(*) AS n, MIN(run_time) AS first, MAX(run_time) AS last,
       MAX(detail) AS example_detail
FROM pipeline_run WHERE exit_code <> 0
GROUP BY trigger, step, exit_code ORDER BY trigger DESC, step, exit_code
"""


class Check:
    def __init__(self, name: str):
        self.name, self.alarm, self.detail = name, False, ""

    def result(self, alarm: bool, detail: str) -> "Check":
        self.alarm, self.detail = alarm, detail
        return self


def open_ro(path: Path):
    try:
        return connect(path, readonly=True)
    except (FileNotFoundError, sqlite3.Error):
        return None


def iso(t: datetime) -> str:
    """For comparisons with retrieved_at in the main database (to the second)."""
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def rt(t: datetime) -> str:
    """For comparisons with run_time in the run log: the same text form (YYYY-MM-DDTHH:MMZ),
    so that comparing the strings compares the times."""
    return format_run_time(t)


# --------------------------------------------------------------------- checks
def check_last_success(log, now: datetime) -> Check:
    c = Check(f"last success <= {LAST_SUCCESS_MAX_HOURS} h ago")
    last, hours = log.execute(LAST_SUCCESS, {"now": rt(now)}).fetchone()
    latest = log.execute(LAST_RUN, {"now": rt(now)}).fetchone()
    tail = (f"; latest run {latest[0]} ended with {latest[1]} exit {latest[2]}" if latest and latest[2]
            else "")
    if last is None:
        return c.result(True, "no run has ever completed every step" + tail)
    return c.result(hours > LAST_SUCCESS_MAX_HOURS, f"last full success {last} = {hours} h before "
                    f"{format_run_time(now)}{tail}")


def check_gaps(log, now: datetime) -> Check:
    c = Check(f"no gap > {MAX_GAP_HOURS} h between scheduled runs (last {GAP_WINDOW_DAYS} days)")
    since = rt(now - timedelta(days=GAP_WINDOW_DAYS))
    gaps = log.execute(GAPS, {"now": rt(now), "since": since, "max_gap_hours": MAX_GAP_HOURS}).fetchall()
    n = log.execute(SCHEDULED_RUNS_IN_WINDOW, {"since": since, "now": rt(now)}).fetchone()[0]
    if n == 0:
        return c.result(True, f"no scheduled run since {since}")
    if gaps:
        return c.result(True, f"{len(gaps)} gap(s): " + ", ".join(f"{p} -> {r} ({h} h)" for p, r, h in gaps))
    return c.result(False, f"{n} scheduled run(s) since {since}, no gap > {MAX_GAP_HOURS} h")


def check_completeness(db, log, now: datetime) -> Check:
    c = Check(f"completeness: every panel app on every day (last {COMPLETENESS_DAYS} complete days)")
    expected = db.execute(PANEL_SIZE).fetchone()[0]
    first_run = log.execute(FIRST_SCHEDULED_RUN).fetchone()[0] if log is not None else None
    last_day = (now - timedelta(days=1)).date()
    first_day = now.date() - timedelta(days=COMPLETENESS_DAYS)
    if first_run is not None:
        first_day = max(first_day, parse_run_time(first_run).date())
    if expected == 0:
        return c.result(True, "no review snapshot in the database")
    if first_day > last_day:
        return c.result(False, f"no complete day since the schedule started ({first_run})")
    short = db.execute(COMPLETENESS, {"first_period": first_day.isoformat(), "last_period": last_day.isoformat(),
                                      "expected_entities": expected}).fetchall()
    days = (last_day - first_day).days + 1
    if short:
        return c.result(True, f"{len(short)} of {days} day(s) incomplete ({first_day} .. {last_day}, "
                        f"{expected} apps expected): " + ", ".join(f"{p} {n}/{expected}" for p, n in short[:10])
                        + (" ..." if len(short) > 10 else ""))
    return c.result(False, f"{days} day(s) {first_day} .. {last_day}: all {expected} apps every day")


def check_freshness(db, now: datetime) -> Check:
    c = Check(f"freshness: every app's newest snapshot <= {FRESHNESS_MAX_HOURS} h before now")
    stale = db.execute(FRESHNESS, {"now": iso(now), "minus_hours": f"-{FRESHNESS_MAX_HOURS} hours"}).fetchall()
    expected = db.execute(PANEL_SIZE).fetchone()[0]
    feed = db.execute(FEED_LATEST).fetchone()[0]
    if stale:
        return c.result(True, f"{len(stale)} of {expected} apps stale; newest snapshot of all {feed}; "
                        "e.g. " + ", ".join(f"{a} ({t})" for a, t in stale[:3]))
    return c.result(feed is None, f"all {expected} apps fresh; newest snapshot {feed}")


def guarded(name: str, check, *args) -> Check:
    """A database error is an ALARM for that check, never a crash of the monitor."""
    try:
        return check(*args)
    except sqlite3.Error as exc:
        hint = (" - an interrupted run left a journal; the next pipeline run rolls it back"
                if "readonly" in str(exc) else "")
        return Check(name).result(True, f"could not be checked: {exc}{hint}")


# ---------------------------------------------------------------------- main
def print_summary(log) -> None:
    print("\nrun log summary (RUN_LOG_SUMMARY in src/monitor.py):")
    print(f"  {'trigger':<10}{'first_run':<19}{'last_run':<19}{'runs':>5}{'days':>6}{'span_d':>8}"
          f"{'full_ok':>9}{'failed':>8}")
    for row in log.execute(RUN_LOG_SUMMARY):
        print(f"  {row[0]:<10}{row[1]:<19}{row[2]:<19}{row[3]:>5}{row[4]:>6}{row[5]:>8}{row[6]:>9}{row[7]:>8}")
    print("\nfailed steps by cause (FAILURES_BY_STEP):")
    for trigger, step, code, n, first, last, detail in log.execute(FAILURES_BY_STEP):
        print(f"  {trigger:<10}{step:<17} exit {code:<4} x{n:<3} {first} .. {last}  e.g. {(detail or '')[:80]}")


def print_calendar(db, now: datetime, days: int) -> None:
    expected = db.execute(PANEL_SIZE).fetchone()[0]
    first = (now.date() - timedelta(days=days - 1)).isoformat()
    print(f"\nreview snapshots per UTC day (CALENDAR in src/monitor.py), {expected} panel apps expected:")
    print(f"  {'day':<12}{'apps':>6}  first retrieved        last retrieved")
    for day, n, lo, hi in db.execute(CALENDAR, {"first_period": first, "last_period": now.date().isoformat()}):
        mark = "" if n >= expected else "   <- incomplete" + (" (today, still running)" if day == now.date().isoformat() else "")
        print(f"  {day:<12}{n:>6}  {lo or '-':<22} {hi or '-':<22}{mark}")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Checks from outside the pipeline.")
    parser.add_argument("--now", type=parse_run_time, default=None, metavar="YYYY-MM-DDTHH:MMZ",
                        help="the time to judge against, UTC (default: now)")
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"database (default: {DB_PATH})")
    parser.add_argument("--log-db", type=Path, default=LOG_DB_PATH, help=f"run log (default: {LOG_DB_PATH})")
    parser.add_argument("--summary", action="store_true", help="also print the run-log summary")
    parser.add_argument("--calendar", type=int, default=0, metavar="DAYS",
                        help="also print snapshots per UTC day for the last DAYS days, today included")
    args = parser.parse_args()
    now = args.now or now_run_time()

    log, db = open_ro(args.log_db), open_ro(args.db)
    checks = []
    try:
        if log is None:
            checks.append(Check("run log readable").result(True, f"{args.log_db} missing or unreadable"))
        else:
            checks += [guarded("last success", check_last_success, log, now),
                       guarded("gaps", check_gaps, log, now)]
        if db is None:
            checks.append(Check("database readable").result(True, f"{args.db} missing or unreadable"))
        else:
            checks += [guarded("completeness", check_completeness, db, log, now),
                       guarded("freshness", check_freshness, db, now)]

        print(f"monitor.py at {format_run_time(now)}")
        width = max(len(c.name) for c in checks)
        for c in checks:
            print(f"{'ALARM' if c.alarm else 'PASS':<6}{c.name:<{width}}  {c.detail}")
        alarms = sum(c.alarm for c in checks)
        print(f"\n{len(checks)} checks: {len(checks) - alarms} PASS · {alarms} ALARM")
        if args.summary and log is not None:
            print_summary(log)
        if args.calendar and db is not None:
            print_calendar(db, now, args.calendar)
    finally:
        for con in (log, db):
            if con is not None:
                con.close()
    return 1 if alarms else 0


if __name__ == "__main__":
    sys.exit(main())
