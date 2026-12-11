"""make_bench.py - the 100x answer, measured instead of guessed (M6, docs/design.md section 4).

    python src/make_bench.py                      # 100 snapshot days of the current panel (= 100x the fact)
    python src/make_bench.py --days 100 --games 100   # also 100x more games (1M fact rows)
    python src/make_bench.py --index-cost         # + build time and file size with / without the candidate index

Never touches data/steam_catalog.db: it reads it (read-only) and writes only to a
scratch database in a temporary folder, deleted at the end.

1. Synthetic fact: the current serving tables, copied into a scratch database and
   multiplied - each game gets <days> daily snapshots ending on its real snapshot
   day (only the newest is_latest = 1, counts unchanged), and the games are copied
   <games> times under new keys. That is how our data grows: one row per panel game
   per day (docs/pipeline.md), and more games if MAX_APPS grows.
2. For every question of measure.py: plan and time (median of 5) without and with
   the candidate index ix_fact_latest (created after the inserts, as the build would).
3. --index-cost: on a temporary COPY of the real database, the build step
   (build_serving.py) timed 3x without and 3x with --extra-index, and the file size
   after VACUUM each time.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from build_serving import EXTRA_INDEX_SQL, SERVING_SCHEMA_PATH, schema_statements
from db import DB_PATH, REPO_ROOT
from measure import QUERIES, plan, timed

COPY_DIM_DATE = "INSERT INTO dim_date SELECT * FROM src.dim_date ORDER BY date_key"
COPY_DIM_GENRE = "INSERT INTO dim_genre SELECT * FROM src.dim_genre ORDER BY genre_key"
COPY_DIM_GAME = """
INSERT INTO dim_game
SELECT game_key + :k * :offset, steam_appid + :k * :offset, resolved_appid + :k * :offset, store_name,
       has_store_page, app_type, release_date, release_date_key, release_year, release_precision,
       release_date_flag, release_cohort, coming_soon, is_free, price_initial_cents, price_flag,
       platform_windows, platform_mac, platform_linux, is_indie, genre_count
FROM src.dim_game ORDER BY game_key
"""
COPY_BRIDGE = """
INSERT INTO bridge_game_genre SELECT game_key + :k * :offset, genre_key FROM src.bridge_game_genre
"""
# One copy of the newest snapshot of every game, :back days earlier.
COPY_FACT = """
INSERT INTO fact_game_snapshot
SELECT game_key + :k * :offset,
       CAST(strftime('%Y%m%d', date(snapshot_date, '-' || :back || ' days')) AS INTEGER),
       date(snapshot_date, '-' || :back || ' days'),
       total_positive, total_negative, total_reviews, has_reviews, is_trusted_share,
       trusted_positive, trusted_reviews, share_pct, review_score, is_released,
       CASE WHEN age_days IS NOT NULL THEN age_days - :back END,
       :back = 0
FROM src.fact_game_snapshot WHERE is_latest = 1
"""
MAX_KEY = "SELECT MAX(steam_appid) FROM src.dim_game"
COUNT_FACT = "SELECT COUNT(*) FROM fact_game_snapshot"
SECONDS = re.compile(r"seconds=([0-9.]+)")


def build_scratch(src_db: Path, scratch: Path, days: int, games: int) -> int:
    con = sqlite3.connect(f"file:{scratch.as_posix()}", uri=True)     # uri=True so ATTACH can say mode=ro
    con.execute("ATTACH DATABASE ? AS src", (f"file:{src_db.resolve().as_posix()}?mode=ro",))
    with con:
        for statement in schema_statements(SERVING_SCHEMA_PATH.read_text(encoding="utf-8")):
            con.execute(statement)
        con.execute(COPY_DIM_DATE)
        con.execute(COPY_DIM_GENRE)
        offset = 10 ** len(str(con.execute(MAX_KEY).fetchone()[0]))
        for k in range(games):
            con.execute(COPY_DIM_GAME, {"k": k, "offset": offset})
            con.execute(COPY_BRIDGE, {"k": k, "offset": offset})
            for back in range(days):
                con.execute(COPY_FACT, {"k": k, "offset": offset, "back": back})
    con.execute("DETACH DATABASE src")
    n = con.execute(COUNT_FACT).fetchone()[0]
    con.close()
    return n


def bench_queries(scratch: Path) -> None:
    con = sqlite3.connect(scratch)
    try:
        before = {name: (plan(con, sql), timed(con, sql)) for name, sql in QUERIES.items()}
        t = time.perf_counter()
        con.execute(EXTRA_INDEX_SQL)
        index_s = time.perf_counter() - t
        con.commit()
        after = {name: (plan(con, sql), timed(con, sql)) for name, sql in QUERIES.items()}
    finally:
        con.close()
    print(f"candidate index: {EXTRA_INDEX_SQL}  (created in {index_s * 1000:.1f} ms)")
    for name in QUERIES:
        (p0, t0), (p1, t1) = before[name], after[name]
        print(f"\n{name}\n  without index: {t0:8.2f} ms | {p0}\n  with index:    {t1:8.2f} ms | {p1}")


def index_cost(src_db: Path, tmp: Path, runs: int = 3) -> None:
    copy = tmp / "cost.db"
    shutil.copyfile(src_db, copy)
    print(f"\nindex cost on a copy of {src_db.name} (build_serving.py, {runs} runs each, VACUUM before measuring size)")
    for label, extra in (("without ix_fact_latest", []), ("with ix_fact_latest", ["--extra-index"])):
        times = []
        for _ in range(runs):
            proc = subprocess.run([sys.executable, str(REPO_ROOT / "src" / "build_serving.py"), "--db", str(copy)] + extra,
                                  capture_output=True, text=True, encoding="utf-8")
            if proc.returncode != 0:
                print(proc.stdout)
                raise SystemExit("build_serving.py failed on the copy")
            times.append(float(SECONDS.findall(proc.stdout)[-1]))
        con = sqlite3.connect(copy)
        con.execute("VACUUM")
        pages = con.execute("PRAGMA page_count").fetchone()[0]
        con.close()
        print(f"  {label:<24} build median {statistics.median(times) * 1000:7.1f} ms "
              f"(runs: {', '.join(f'{t * 1000:.0f}' for t in times)}) | file {copy.stat().st_size:,} B ({pages:,} pages)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic 100x serving layer in a scratch database.")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--days", type=int, default=100, help="daily snapshots per game (default 100)")
    parser.add_argument("--games", type=int, default=1, help="copies of the game panel (default 1)")
    parser.add_argument("--index-cost", action="store_true", help="also measure the index's build cost and size")
    args = parser.parse_args()
    if not args.db.is_file():
        print(f"{args.db} not found - run python src/run_pipeline.py --skip-ingest", file=sys.stderr)
        return 1
    print(f"SQLite {sqlite3.sqlite_version} | source {args.db.name} (read-only)")
    with tempfile.TemporaryDirectory(prefix="m6_bench_") as tmp:
        scratch = Path(tmp) / "bench.db"
        t = time.perf_counter()
        n = build_scratch(args.db, scratch, args.days, args.games)
        print(f"scratch: {n:,} fact rows ({args.days} days x {args.games} panel copies) built in "
              f"{time.perf_counter() - t:.1f} s, {scratch.stat().st_size / 1e6:.1f} MB")
        bench_queries(scratch)
        if args.index_cost:
            index_cost(args.db, Path(tmp))
    return 0


if __name__ == "__main__":
    sys.exit(main())
