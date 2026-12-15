"""One command for the whole pipeline: ingest -> load -> clean -> build_serving -> validate_serving
-> build_training -> validate_training -> validate -> train_model (M5; M6 added the serving
layer and its checks, M7 the training table, its checks and the model).

Run from anywhere (it works in the repository root itself):

    python src/run_pipeline.py                      # fetch, load, clean, serve, validate
    python src/run_pipeline.py --skip-ingest        # rebuild from the landed raw data, no network
    python src/run_pipeline.py --skip-ingest --fresh --run-time 2026-11-20T06:07Z
                                                    # backfill: rebuild the database from scratch,
                                                    # as the run at that time left it
    python src/run_pipeline.py --scheduled          # what ops/crontab.txt runs

What it guarantees
- Every step is a separate process (subprocess.run with this Python), so a crash
  in a step cannot take the runner down with it.
- It stops at the first step that exits non-zero and exits with THAT step's code.
  A step that does not finish within its timeout is stopped and counts as 124.
- Every step that ran - failed or not - is one row in pipeline_run in
  data/pipeline_log.db (a separate database: a rebuild may delete the main one).
  A step that did not run has no row.
- One clock: --run-time (default: now, UTC, to the minute) is passed to every
  step. datetime.now() is used only for that default and for started_at / finished_at.
- One run at a time: a lock file (data/pipeline.lock) created with O_CREAT | O_EXCL
  and removed in a finally block. A second run exits 75 without running any step.
- The last line says whether the run succeeded, and which step failed if it did not.

Exit codes: 0 every step succeeded · 1 a step failed (its own code is passed on:
1 failure, 2 configuration / authentication error in ingest or a missing database)
· 75 another run is in progress · 124 a step timed out · 130/143 interrupted / terminated.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from db import (DB_PATH, INGEST_TIMEOUT_SECONDS, LOCK_PATH, LOG_DB_PATH, REPO_ROOT, add_run_time_argument,
                connect, format_run_time, now_run_time, utc_iso_now)

# (step, timeout in seconds). Ingest: ~300 panel apps x 2 requests x ~2.5 s = ~25 min
# on a full day; 2 h leaves room for backoff on 429s. The others take seconds today
# (load ~2 s, clean ~5 s, validate ~1 s); 30 / 30 / 10 min is far above that and
# still catches a step that hangs. M6: build_serving ~0.2 s, validate_serving ~0.1 s
# today; 10 min each. M7: build_training / validate_training ~1 s, 10 min each;
# train_model ~1 min (grid x origins x nested), 30 min. Sum = 4 h 20 min < the 6 h interval.
STEPS = (
    ("src/ingest.py", INGEST_TIMEOUT_SECONDS),
    ("src/load.py", 30 * 60),
    ("src/clean.py", 30 * 60),
    ("src/build_serving.py", 10 * 60),       # M6: serving layer, after cleaning ...
    ("src/validate_serving.py", 10 * 60),    # M6: ... checked before anyone reads it
    ("src/build_training.py", 10 * 60),      # M7: training table from the serving layer ...
    ("src/validate_training.py", 10 * 60),   # M7: ... STOP checks before training
    ("src/validate.py", 10 * 60),
    ("src/train_model.py", 30 * 60),         # M7: model + card; skips the fit if nothing changed
)
# M7: these steps get --run-id, so the training table and the model card name the run.
RUN_ID_STEPS = ("src/build_training.py", "src/train_model.py")
EXIT_TIMEOUT = 124
EXIT_LOCKED = 75

# A lock older than every timeout together (+ 15 min) cannot belong to a live run:
# that run would have been stopped by its timeouts. Such a lock is left behind by a
# power cut or a kill -9, and is removed (with a message) instead of blocking forever.
STALE_LOCK_SECONDS = sum(t for _, t in STEPS) + 15 * 60

CREATE_LOG = """
CREATE TABLE IF NOT EXISTS pipeline_run (
    run_id       TEXT    NOT NULL,     -- one per run, uuid4().hex[:8]
    run_time     TEXT    NOT NULL,     -- the pipeline's clock, ISO 8601 UTC (YYYY-MM-DDTHH:MMZ)
    step         TEXT    NOT NULL,     -- e.g. 'src/load.py'
    started_at   TEXT    NOT NULL,     -- wall clock, ISO 8601 UTC
    finished_at  TEXT    NOT NULL,
    exit_code    INTEGER NOT NULL,     -- 124 = timed out
    trigger      TEXT    NOT NULL CHECK (trigger IN ('scheduled', 'manual')),
    skip_ingest  INTEGER NOT NULL CHECK (skip_ingest IN (0, 1)),
    rows_added   INTEGER,              -- from the step's SUMMARY line (NULL if it reports none)
    detail       TEXT,                 -- the step's SUMMARY line, or why it failed
    PRIMARY KEY (run_id, step)
) STRICT
"""
INSERT_LOG = """
INSERT INTO pipeline_run (run_id, run_time, step, started_at, finished_at, exit_code,
                          trigger, skip_ingest, rows_added, detail)
VALUES (:run_id, :run_time, :step, :started_at, :finished_at, :exit_code,
        :trigger, :skip_ingest, :rows_added, :detail)
"""
SUMMARY_RE = re.compile(r"^SUMMARY:\s*(.*)$")
ROWS_RE = re.compile(r"\brows_added=(\d+)")


# ------------------------------------------------------------------ the lock
class Locked(Exception):
    """Another run holds the lock."""


def acquire_lock(path: Path, run_id: str, run_time: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
                holder = path.read_text(encoding="utf-8", errors="replace").strip()
            except FileNotFoundError:
                continue                       # released in between: try again
            if attempt == 1 and age > STALE_LOCK_SECONDS:
                print(f"WARNING: removing a stale lock ({age / 3600:.1f} h old, longer than every "
                      f"timeout together): {holder}")
                path.unlink(missing_ok=True)
                continue
            raise Locked(f"{holder} ({age / 60:.0f} min ago)") from None
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"run {run_id} run_time {run_time} pid {os.getpid()} since {utc_iso_now()}\n")
        return
    raise Locked("could not create the lock file")


# ------------------------------------------------------------------- steps
def step_command(step: str, args, run_time: str, run_id: str) -> list:
    cmd = [sys.executable, str(REPO_ROOT / step), "--run-time", run_time]
    if args.db is not None and step != "src/ingest.py":
        cmd += ["--db", str(args.db)]
    if step in RUN_ID_STEPS:
        cmd += ["--run-id", run_id]
    if step == "src/train_model.py" and args.db is not None:
        # another database (a drill copy, a test): never overwrite the committed model,
        # card or report - write next to that database instead.
        cmd += ["--models-dir", str(Path(args.db).resolve().parent / "models"), "--no-report"]
    return cmd


def run_step(cmd: list, timeout: float) -> tuple:
    """Run one step as its own process. Returns (exit_code, output text)."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    try:
        proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired as exc:   # subprocess.run has already killed the step
        out = (exc.output or b"").decode("utf-8", errors="replace")
        return EXIT_TIMEOUT, out + f"\n[runner] stopped after the {timeout:.0f} s timeout -> exit {EXIT_TIMEOUT}\n"
    code = proc.returncode
    if code < 0:                               # killed by a signal (POSIX): report 128 + signal
        code = 128 - code
    return code, proc.stdout.decode("utf-8", errors="replace")


def summary_of(output: str, code: int) -> tuple:
    """(rows_added, detail) from the step's last SUMMARY line."""
    lines = [m.group(1) for m in map(SUMMARY_RE.match, output.splitlines()) if m]
    detail = lines[-1] if lines else None
    rows = ROWS_RE.search(detail or "")
    if code == EXIT_TIMEOUT:
        detail = f"timed out{' - last summary: ' + detail if detail else ''}"
    elif detail is None:
        tail = [l for l in output.strip().splitlines() if l.strip()][-1:] or ["no output"]
        detail = f"no SUMMARY line; last output: {tail[0][:300]}"
    return (int(rows.group(1)) if rows else None), detail[:1000]


def record(log_db: Path, row: dict) -> None:
    con = connect(log_db, create=True)         # the run log is the runner's own database
    try:
        with con:
            con.execute(CREATE_LOG)
            con.execute(INSERT_LOG, row)
    finally:
        con.close()


def move_database_aside(db: Path) -> None:
    """--fresh: keep the current database as a backup and let load.py build a new one."""
    if db.is_file():
        backup = db.with_name(f"{db.stem}.before-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.db")
        db.rename(backup)
        print(f"[runner] --fresh: moved {db.name} to {backup.name}; load.py builds a new database")


# -------------------------------------------------------------------- main
def _terminate(signum, frame):                 # cron / Task Scheduler / shutdown sends SIGTERM:
    raise SystemExit(128 + signum)             # turn it into an exception so `finally` removes the lock


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Run ingest -> load -> clean -> build_serving -> validate_serving -> build_training -> validate_training -> validate -> train_model.")
    add_run_time_argument(parser)
    parser.add_argument("--skip-ingest", action="store_true",
                        help="run everything except ingestion, from the landed raw data (no network)")
    parser.add_argument("--fresh", action="store_true",
                        help="move the current database aside first, so load.py rebuilds it from scratch")
    parser.add_argument("--scheduled", action="store_true",
                        help="mark the run as started by the schedule (ops/crontab.txt passes it)")
    parser.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                        help="one timeout for every step instead of the defaults (failure drills)")
    parser.add_argument("--db", type=Path, default=None, help=f"main database (default: {DB_PATH})")
    parser.add_argument("--log-db", type=Path, default=LOG_DB_PATH, help=f"run log (default: {LOG_DB_PATH})")
    parser.add_argument("--lock", type=Path, default=LOCK_PATH, help=f"lock file (default: {LOCK_PATH})")
    args = parser.parse_args()

    run_id = uuid.uuid4().hex[:8]
    run_time = format_run_time(args.run_time or now_run_time())
    steps = [s for s in STEPS if not (args.skip_ingest and s[0] == "src/ingest.py")]
    trigger = "scheduled" if args.scheduled else "manual"

    signal.signal(signal.SIGTERM, _terminate)
    try:
        acquire_lock(args.lock, run_id, run_time)
    except Locked as exc:
        print(f"PIPELINE NOT STARTED: another run is in progress - {exc}. Exit {EXIT_LOCKED}, no step was run.")
        return EXIT_LOCKED

    failed = None
    try:
        print(f"[runner] run {run_id} · run time {run_time} · {trigger}"
              f"{' · --skip-ingest' if args.skip_ingest else ''} · steps: {', '.join(s for s, _ in steps)}",
              flush=True)
        if args.fresh:
            move_database_aside(args.db or DB_PATH)
        for step, timeout in steps:
            timeout = args.timeout or timeout
            started = utc_iso_now()
            print(f"\n[runner] {started} start {step} (timeout {timeout:.0f} s)", flush=True)
            try:
                code, output = run_step(step_command(step, args, run_time, run_id), timeout)
                rows, detail = summary_of(output, code)
            except (SystemExit, KeyboardInterrupt) as exc:      # the runner itself was stopped
                code = exc.code if isinstance(exc, SystemExit) else 130
                record(args.log_db, {"run_id": run_id, "run_time": run_time, "step": step,
                                     "started_at": started, "finished_at": utc_iso_now(), "exit_code": code,
                                     "trigger": trigger, "skip_ingest": int(args.skip_ingest),
                                     "rows_added": None, "detail": "runner terminated while the step ran"})
                print(f"\nPIPELINE FAILED at {step} (runner terminated, exit {code})")
                raise
            finished = utc_iso_now()
            sys.stdout.write(output if output.endswith("\n") else output + "\n")
            record(args.log_db, {"run_id": run_id, "run_time": run_time, "step": step, "started_at": started,
                                 "finished_at": finished, "exit_code": code, "trigger": trigger,
                                 "skip_ingest": int(args.skip_ingest), "rows_added": rows, "detail": detail})
            print(f"[runner] {finished} {step} exit {code}", flush=True)
            if code != 0:
                failed = (step, code)
                break
    finally:
        args.lock.unlink(missing_ok=True)

    if failed:
        print(f"\nPIPELINE FAILED at {failed[0]} (exit {failed[1]}) - later steps not run · "
              f"run {run_id} · run time {run_time}")
        return failed[1]
    print(f"\nPIPELINE OK - {len(steps)} step(s) succeeded · run {run_id} · run time {run_time}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
