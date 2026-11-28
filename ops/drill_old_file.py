"""Failure drill "an old file re-loaded" (docs/pipeline.md, section 4): the newer value must stay.

Run from the repository root, after the database is built:

    python ops/drill_old_file.py

Works on a TEMPORARY COPY of data/steam_catalog.db; the real database and
data/raw/ are never changed. For the app whose review summary and store page
were landed last:

1 drill    re-land a copy of its newest files with a time stamp 1 second OLDER and
           different values (total_positive + 1000, a price of 123.45 USD), then
           run src/load.py with only those files. The guarded upsert
           (WHERE excluded.retrieved_at > <table>.retrieved_at) must keep the newer values.
2 control  the same files with a stamp 1 second NEWER: now the values must change,
           which shows the drill could have failed.

Exit 0 if both behave as expected, 1 otherwise.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from db import DB_PATH, RAW_DIR, connect  # noqa: E402

NAME_RE = re.compile(r"^(\d{8}T\d{6}Z)_(\d+)\.json$")
STAMP = "%Y%m%dT%H%M%SZ"
READ = """
SELECT r.total_positive, r.retrieved_at, d.price_initial_cents, d.retrieved_at
FROM app AS a
JOIN review_snapshot AS r ON r.app_key = a.app_key AND r.snapshot_date = ?
JOIN app_detail AS d ON d.app_key = a.app_key
WHERE a.steam_appid = ?
"""


def newest(folder: Path):
    files = sorted((p for p in folder.glob("*.json") if NAME_RE.match(p.name)), key=lambda p: p.name)
    return files[-1]


def reland(src: Path, folder: Path, seconds: int, change) -> None:
    """Copy src into folder with its own time stamp moved by `seconds`, values changed."""
    payload = json.loads(src.read_bytes())
    change(payload)
    stamp_text, appid = NAME_RE.match(src.name).groups()
    stamp = datetime.strptime(stamp_text, STAMP).replace(tzinfo=timezone.utc) + timedelta(seconds=seconds)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{stamp.strftime(STAMP)}_{appid}.json").write_text(json.dumps(payload), encoding="utf-8")


def values(db: Path, day: str, appid: int):
    con = connect(db, readonly=True)
    try:
        return con.execute(READ, (day, appid)).fetchone()
    finally:
        con.close()


def load(db: Path, raw: Path) -> int:
    return subprocess.run([sys.executable, str(REPO / "src" / "load.py"), "--db", str(db), "--raw", str(raw),
                           "--run-time", "2099-12-31T00:00Z"], capture_output=True, text=True).returncode


def main() -> int:
    if not DB_PATH.is_file():
        print(f"{DB_PATH} does not exist - run python src/run_pipeline.py --skip-ingest first")
        return 2
    review = newest(RAW_DIR / "appreviews")
    stamp_text, appid = NAME_RE.match(review.name).groups()
    appid = int(appid)
    details = sorted(p for p in (RAW_DIR / "appdetails").glob(f"*_{appid}.json") if NAME_RE.match(p.name))[-1]
    stamp = datetime.strptime(stamp_text, STAMP).replace(tzinfo=timezone.utc)
    day = stamp.strftime("%Y-%m-%d")

    def bump_reviews(p):
        p["query_summary"]["total_positive"] = p["query_summary"].get("total_positive", 0) + 1000

    def change_price(p):
        data = p[str(appid)]["data"]
        data["price_overview"] = {"currency": "USD", "initial": 12345, "final": 12345, "discount_percent": 0}
        data["is_free"] = False

    results = []
    with tempfile.TemporaryDirectory(prefix="m5_drill_") as tmp:
        work = Path(tmp)
        db = work / "copy.db"
        shutil.copyfile(DB_PATH, db)
        before = values(db, day, appid)
        print(f"app {appid}, snapshot day {day}")
        print(f"  in the database      total_positive={before[0]} (retrieved {before[1]}), "
              f"price_initial_cents={before[2]} (retrieved {before[3]})")

        for label, delta, expect_change in (("drill: copy 1 s OLDER ", -1, False),
                                            ("control: copy 1 s NEWER", +1, True)):
            raw = work / f"raw_{'old' if delta < 0 else 'new'}"
            reland(review, raw / "appreviews", delta, bump_reviews)
            reland(details, raw / "appdetails", delta, change_price)
            code = load(db, raw)
            after = values(db, day, appid)
            changed = (after[0], after[2]) != (before[0], before[2])
            ok = code == 0 and changed == expect_change
            results.append(ok)
            print(f"  {label}  load exit {code}; total_positive={after[0]} (retrieved {after[1]}), "
                  f"price_initial_cents={after[2]} -> {'changed' if changed else 'unchanged'} "
                  f"(expected {'changed' if expect_change else 'unchanged'}): {'OK' if ok else 'FAIL'}")
            if delta < 0:
                before = after   # the control starts from the state the drill left

    print("\nnewer version wins, whatever the load order: " + ("YES" if all(results) else "NO"))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
