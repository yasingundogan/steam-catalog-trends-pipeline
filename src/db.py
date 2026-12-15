"""Shared database helpers.

Every script (load.py, checks.py, ...) opens the database through connect(),
which turns foreign-key enforcement on immediately after connecting.

SQL in this file is static text only: no value - and no table name - is ever
formatted into a statement. Values always go through ? placeholders.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = REPO_ROOT / "data" / "steam_catalog.db"
RAW_DIR = REPO_ROOT / "data" / "raw"
SCHEMA_PATH = REPO_ROOT / "sql" / "schema.sql"
CLEAN_SCHEMA_PATH = REPO_ROOT / "sql" / "clean_schema.sql"   # M3: cleaned layer + mapping tables
MAPPINGS_DIR = REPO_ROOT / "data" / "mappings"                # M3: committed decision CSVs
LOG_DB_PATH = REPO_ROOT / "data" / "pipeline_log.db"          # M5: run log (NOT the main database)
LOCK_PATH = REPO_ROOT / "data" / "pipeline.lock"              # M5: one run at a time

MIN_SQLITE = (3, 37, 0)  # first version with STRICT tables


def connect(db_path: Path | str = DB_PATH, *, create: bool = False,
            readonly: bool = False) -> sqlite3.Connection:
    """The one way every script opens a database.

    - Foreign-key enforcement is turned on (and verified) on every connection.
    - create=False (the default) refuses to open a file that does not exist:
      a wrong path would otherwise make SQLite create an empty database silently.
      Only src/load.py (which builds the database) and the run-log writer pass create=True.
    - readonly=True opens the file with mode=ro: any write raises sqlite3.OperationalError.
    """
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} is too old: STRICT tables need "
            f"{'.'.join(map(str, MIN_SQLITE))} or newer. Upgrade Python (3.11+) or Anaconda."
        )
    db_path = Path(db_path)
    if not db_path.is_file():
        if not create or readonly:
            raise FileNotFoundError(
                f"{db_path} does not exist - refusing to create an empty database here. "
                "Build it with: python src/run_pipeline.py --skip-ingest"
            )
        db_path.parent.mkdir(parents=True, exist_ok=True)
    if readonly:
        con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys = ON")
    if con.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        con.close()
        raise RuntimeError("could not enable PRAGMA foreign_keys on this connection")
    return con


# ------------------------------------------------------------- M5: the clock
# The pipeline has ONE clock: --run-time (default: now, UTC, to the minute).
# Every decision that depends on time ("today", "since", "older than 30 hours")
# is taken from it. datetime.now() is used only for that default and for wall-clock
# log timestamps (started_at / finished_at, raw file names = when a file arrived).
RUN_TIME_FORMAT = "%Y-%m-%dT%H:%MZ"          # 2026-11-20T08:10Z (the form in the run log)
_RUN_TIME_INPUTS = ("%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M", "%Y-%m-%d")


# The longest the ingest step of one run may take (the runner's timeout for it).
# Files that step lands are stamped with their real arrival time, so they are up to
# this much later than the run time; load.py treats a file retrieved within this
# window after --run-time as part of that run. Must stay below the schedule interval
# (6 h, ops/crontab.txt), so the window never reaches the next run's files.
INGEST_TIMEOUT_SECONDS = 2 * 3600


def parse_run_time(text: str) -> datetime:
    """'2026-11-20T08:10Z' (or with seconds, or a bare date = midnight) -> aware UTC datetime."""
    for fmt in _RUN_TIME_INPUTS:
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"not a UTC run time like 2026-11-20T08:10Z: {text!r}")


def format_run_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(RUN_TIME_FORMAT)


def now_run_time() -> datetime:
    """The default run time: now, truncated to the minute."""
    return datetime.now(timezone.utc).replace(second=0, microsecond=0)


def add_run_time_argument(parser: argparse.ArgumentParser, name: str = "--run-time") -> None:
    parser.add_argument(name, type=parse_run_time, default=None, metavar="YYYY-MM-DDTHH:MMZ",
                        help="the pipeline's clock, UTC (default: now)")


def utc_iso_now() -> str:
    """Wall-clock timestamp for logs only (started_at, finished_at)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------- M5: failure drills
# Off by default. Used only for the failure drills in docs/pipeline.md:
#   PIPELINE_DRILL=fail:src/load.py   -> that step raises a database error before writing
#   PIPELINE_DRILL=hang:src/clean.py  -> that step sleeps for DRILL_HANG_SECONDS (default 600)
# Never set it in the schedule, and never in the commit you tag.
DRILL_ENV = "PIPELINE_DRILL"


def drill_point(step: str) -> None:
    """Call at the start of a step's main(). Does nothing unless PIPELINE_DRILL names this step."""
    drill = os.environ.get(DRILL_ENV, "").strip()
    if not drill:
        return
    action, _, target = drill.partition(":")
    if target.strip() != step:
        return
    if action == "fail":
        print(f"DRILL: {DRILL_ENV}={drill} - raising an injected database error in {step}")
        raise sqlite3.OperationalError(f"injected failure ({DRILL_ENV}={drill})")
    if action == "hang":
        seconds = float(os.environ.get("DRILL_HANG_SECONDS", "600"))
        print(f"DRILL: {DRILL_ENV}={drill} - {step} sleeps {seconds:.0f}s", flush=True)
        time.sleep(seconds)


def apply_schema(con: sqlite3.Connection, schema_path: Path = SCHEMA_PATH) -> None:
    """Run sql/schema.sql (safe to run any number of times)."""
    con.executescript(schema_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- table helpers
# One static statement per table, so counting / dumping never formats a table
# name into SQL. If schema.sql gains a table, add it here: known_tables() fails
# loudly until you do, so no table can silently escape the checks.
COUNT_SQL = {
    "app":             "SELECT COUNT(*) FROM app",
    "app_detail":      "SELECT COUNT(*) FROM app_detail",
    "genre":           "SELECT COUNT(*) FROM genre",
    "category":        "SELECT COUNT(*) FROM category",
    "developer":       "SELECT COUNT(*) FROM developer",
    "publisher":       "SELECT COUNT(*) FROM publisher",
    "app_genre":       "SELECT COUNT(*) FROM app_genre",
    "app_category":    "SELECT COUNT(*) FROM app_category",
    "app_developer":   "SELECT COUNT(*) FROM app_developer",
    "app_publisher":   "SELECT COUNT(*) FROM app_publisher",
    "review_snapshot": "SELECT COUNT(*) FROM review_snapshot",
    "quarantine":      "SELECT COUNT(*) FROM quarantine",
    # M3 - mapping tables (sql/clean_schema.sql, loaded from data/mappings/*.csv)
    "company_match":   "SELECT COUNT(*) FROM company_match",
    "genre_kind":      "SELECT COUNT(*) FROM genre_kind",
    "category_label":  "SELECT COUNT(*) FROM category_label",
    "app_identity":    "SELECT COUNT(*) FROM app_identity",
    # M3 - cleaned tables (built by src/clean.py)
    "app_clean":             "SELECT COUNT(*) FROM app_clean",
    "app_detail_clean":      "SELECT COUNT(*) FROM app_detail_clean",
    "review_snapshot_clean": "SELECT COUNT(*) FROM review_snapshot_clean",
    "developer_clean":       "SELECT COUNT(*) FROM developer_clean",
    "publisher_clean":       "SELECT COUNT(*) FROM publisher_clean",
    "genre_clean":           "SELECT COUNT(*) FROM genre_clean",
    "category_clean":        "SELECT COUNT(*) FROM category_clean",
    # M6 - serving layer (sql/serving_schema.sql, built by src/build_serving.py)
    "dim_date":              "SELECT COUNT(*) FROM dim_date",
    "dim_game":              "SELECT COUNT(*) FROM dim_game",
    "dim_genre":             "SELECT COUNT(*) FROM dim_genre",
    "bridge_game_genre":     "SELECT COUNT(*) FROM bridge_game_genre",
    "fact_game_snapshot":    "SELECT COUNT(*) FROM fact_game_snapshot",
    # M7 - training table (sql/training_schema.sql, built by src/build_training.py)
    "train_game_day":        "SELECT COUNT(*) FROM train_game_day",
    "training_build":        "SELECT COUNT(*) FROM training_build",
}

DUMP_SQL = {
    "app":             "SELECT * FROM app ORDER BY app_key",
    "app_detail":      "SELECT * FROM app_detail ORDER BY app_key",
    "genre":           "SELECT * FROM genre ORDER BY genre_key",
    "category":        "SELECT * FROM category ORDER BY category_key",
    "developer":       "SELECT * FROM developer ORDER BY developer_key",
    "publisher":       "SELECT * FROM publisher ORDER BY publisher_key",
    "app_genre":       "SELECT * FROM app_genre ORDER BY app_key, genre_key",
    "app_category":    "SELECT * FROM app_category ORDER BY app_key, category_key",
    "app_developer":   "SELECT * FROM app_developer ORDER BY app_key, developer_key",
    "app_publisher":   "SELECT * FROM app_publisher ORDER BY app_key, publisher_key",
    "review_snapshot": "SELECT * FROM review_snapshot ORDER BY app_key, snapshot_date",
    "quarantine":      "SELECT * FROM quarantine ORDER BY quarantine_key",
    "company_match":   "SELECT * FROM company_match ORDER BY role_a, name_a, role_b, name_b",
    "genre_kind":      "SELECT * FROM genre_kind ORDER BY steam_genre_id",
    "category_label":  "SELECT * FROM category_label ORDER BY steam_category_id",
    "app_identity":    "SELECT * FROM app_identity ORDER BY steam_appid, related_appid",
    "app_clean":             "SELECT * FROM app_clean ORDER BY app_key",
    "app_detail_clean":      "SELECT * FROM app_detail_clean ORDER BY app_key",
    "review_snapshot_clean": "SELECT * FROM review_snapshot_clean ORDER BY app_key, snapshot_date",
    "developer_clean":       "SELECT * FROM developer_clean ORDER BY developer_key",
    "publisher_clean":       "SELECT * FROM publisher_clean ORDER BY publisher_key",
    "genre_clean":           "SELECT * FROM genre_clean ORDER BY genre_key",
    "category_clean":        "SELECT * FROM category_clean ORDER BY category_key",
    "dim_date":              "SELECT * FROM dim_date ORDER BY date_key",
    "dim_game":              "SELECT * FROM dim_game ORDER BY game_key",
    "dim_genre":             "SELECT * FROM dim_genre ORDER BY genre_key",
    "bridge_game_genre":     "SELECT * FROM bridge_game_genre ORDER BY game_key, genre_key",
    "fact_game_snapshot":    "SELECT * FROM fact_game_snapshot ORDER BY game_key, snapshot_date_key",
    "train_game_day":        "SELECT * FROM train_game_day ORDER BY game_key, target_day",
    "training_build":        "SELECT * FROM training_build",
}

TABLES = tuple(COUNT_SQL)

# M2 tables (sql/schema.sql): src/clean.py only reads them, and proves it by
# fingerprinting them before and after every run.
M2_TABLES = (
    "app", "app_detail", "genre", "category", "developer", "publisher",
    "app_genre", "app_category", "app_developer", "app_publisher",
    "review_snapshot", "quarantine",
)
MAPPING_TABLES = ("company_match", "genre_kind", "category_label", "app_identity")
CLEAN_TABLES = (
    "app_clean", "app_detail_clean", "review_snapshot_clean",
    "developer_clean", "publisher_clean", "genre_clean", "category_clean",
)
# cleaned table -> the M2 table it cleans (same grain, key and row count)
CLEANS = {
    "app_clean": "app",
    "app_detail_clean": "app_detail",
    "review_snapshot_clean": "review_snapshot",
    "developer_clean": "developer",
    "publisher_clean": "publisher",
    "genre_clean": "genre",
    "category_clean": "category",
}
# M6: serving tables (built by src/build_serving.py from the cleaned layer, dims first)
SERVING_TABLES = ("dim_date", "dim_game", "dim_genre", "bridge_game_genre", "fact_game_snapshot")
# M7: training table (built by src/build_training.py from the serving layer)
TRAINING_TABLES = ("train_game_day", "training_build")
assert set(TABLES) == (set(M2_TABLES) | set(MAPPING_TABLES) | set(CLEAN_TABLES) | set(SERVING_TABLES)
                       | set(TRAINING_TABLES))


def known_tables(con: sqlite3.Connection) -> tuple:
    """Tables in the database; raises if one is missing from COUNT_SQL/DUMP_SQL."""
    names = {
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    unknown = names - set(TABLES)
    if unknown:
        raise RuntimeError(f"tables not registered in db.py COUNT_SQL/DUMP_SQL: {sorted(unknown)}")
    return tuple(t for t in TABLES if t in names)


def row_counts(con: sqlite3.Connection) -> dict:
    """{table: row count} for every table in the database."""
    return {t: con.execute(COUNT_SQL[t]).fetchone()[0] for t in known_tables(con)}


def table_fingerprints(con: sqlite3.Connection, tables=None) -> dict:
    """{table: sha256 of its full contents} - equal fingerprints mean identical tables.

    tables: restrict to these registered tables (default: every table in the database).
    """
    present = known_tables(con)
    selected = present if tables is None else tuple(t for t in tables if t in present)
    result = {}
    for t in selected:
        digest = hashlib.sha256()
        for row in con.execute(DUMP_SQL[t]):
            digest.update(repr(row).encode("utf-8"))
            digest.update(b"\n")
        result[t] = digest.hexdigest()
    return result
