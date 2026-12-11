"""history_evidence.py - has any attribute of any game changed? Evidence from the raw snapshots (M6).

    python src/history_evidence.py               # every landed store page in data/raw/appdetails/
    python src/history_evidence.py --raw <dir>   # another raw folder

docs/design.md, section 3 ("Evidence of change") pastes its output.

The ingest step lands one store page per panel app per UTC day and never
overwrites a file (docs/pipeline.md), so data/raw/appdetails/ IS our snapshot
history, even though load.py keeps only the newest page per app (type 1). This
script reads those files (read-only), puts one row per landed page into an
in-memory SQLite table, and runs ONE query (CHANGES_SQL, printed below its
result) that compares every attribute of dim_game with the same app's previous
snapshot (LAG over retrieved_at). It never touches data/steam_catalog.db.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

from db import RAW_DIR

FILE_RE = re.compile(r"^(\d{8}T\d{6}Z)_(\d+)\.json$")

CREATE = "CREATE TABLE snap (appid INTEGER, retrieved_at TEXT, success INTEGER, data TEXT)"
INSERT = "INSERT INTO snap VALUES (?, ?, ?, ?)"

OVERVIEW_SQL = """
SELECT COUNT(*) AS pages, COUNT(DISTINCT appid) AS apps,
       COUNT(DISTINCT substr(retrieved_at, 1, 8)) AS days,
       MIN(retrieved_at) AS first, MAX(retrieved_at) AS last,
       (SELECT COUNT(*) FROM (SELECT appid FROM snap WHERE success = 1
                              GROUP BY appid HAVING COUNT(*) >= 2)) AS apps_with_2plus_pages
FROM snap
"""

# One row per (attribute, app, snapshot) where the value differs from the app's previous snapshot.
CHANGES_SQL = """
WITH x AS (
    SELECT appid, retrieved_at,
           json_extract(data, '$.name')                          AS store_name,
           json_extract(data, '$.type')                          AS app_type,
           json_extract(data, '$.release_date.date')             AS release_date_text,
           json_extract(data, '$.release_date.coming_soon')      AS coming_soon,
           json_extract(data, '$.is_free')                       AS is_free,
           json_extract(data, '$.price_overview.initial')        AS price_initial_cents,
           json_extract(data, '$.price_overview.discount_percent') AS discount_percent,
           json_extract(data, '$.platforms.windows')             AS platform_windows,
           json_extract(data, '$.platforms.mac')                 AS platform_mac,
           json_extract(data, '$.platforms.linux')               AS platform_linux,
           (SELECT group_concat(id, ',') FROM (SELECT CAST(json_extract(value, '$.id') AS INTEGER) AS id
                                               FROM json_each(data, '$.genres') ORDER BY 1)) AS genre_ids,
           (SELECT group_concat(value, ' | ') FROM (SELECT value FROM json_each(data, '$.developers') ORDER BY 1))
                                                                 AS developers,
           (SELECT group_concat(value, ' | ') FROM (SELECT value FROM json_each(data, '$.publishers') ORDER BY 1))
                                                                 AS publishers
    FROM snap WHERE success = 1
),
l AS (
    SELECT x.*,
           ROW_NUMBER() OVER w AS k,
           LAG(store_name) OVER w AS p_store_name, LAG(app_type) OVER w AS p_app_type,
           LAG(release_date_text) OVER w AS p_release_date_text, LAG(coming_soon) OVER w AS p_coming_soon,
           LAG(is_free) OVER w AS p_is_free, LAG(price_initial_cents) OVER w AS p_price_initial_cents,
           LAG(discount_percent) OVER w AS p_discount_percent,
           LAG(platform_windows) OVER w AS p_platform_windows, LAG(platform_mac) OVER w AS p_platform_mac,
           LAG(platform_linux) OVER w AS p_platform_linux, LAG(genre_ids) OVER w AS p_genre_ids,
           LAG(developers) OVER w AS p_developers, LAG(publishers) OVER w AS p_publishers
    FROM x
    WINDOW w AS (PARTITION BY appid ORDER BY retrieved_at)
),
changes AS (
              SELECT 'store_name' AS attribute, appid, retrieved_at, p_store_name AS before, store_name AS after FROM l WHERE k > 1 AND p_store_name IS NOT store_name
    UNION ALL SELECT 'app_type', appid, retrieved_at, p_app_type, app_type FROM l WHERE k > 1 AND p_app_type IS NOT app_type
    UNION ALL SELECT 'release_date (text)', appid, retrieved_at, p_release_date_text, release_date_text FROM l WHERE k > 1 AND p_release_date_text IS NOT release_date_text
    UNION ALL SELECT 'coming_soon', appid, retrieved_at, p_coming_soon, coming_soon FROM l WHERE k > 1 AND p_coming_soon IS NOT coming_soon
    UNION ALL SELECT 'is_free', appid, retrieved_at, p_is_free, is_free FROM l WHERE k > 1 AND p_is_free IS NOT is_free
    UNION ALL SELECT 'price_initial_cents', appid, retrieved_at, p_price_initial_cents, price_initial_cents FROM l WHERE k > 1 AND p_price_initial_cents IS NOT price_initial_cents
    UNION ALL SELECT 'discount_percent (not in dim_game)', appid, retrieved_at, p_discount_percent, discount_percent FROM l WHERE k > 1 AND p_discount_percent IS NOT discount_percent
    UNION ALL SELECT 'platform_windows', appid, retrieved_at, p_platform_windows, platform_windows FROM l WHERE k > 1 AND p_platform_windows IS NOT platform_windows
    UNION ALL SELECT 'platform_mac', appid, retrieved_at, p_platform_mac, platform_mac FROM l WHERE k > 1 AND p_platform_mac IS NOT platform_mac
    UNION ALL SELECT 'platform_linux', appid, retrieved_at, p_platform_linux, platform_linux FROM l WHERE k > 1 AND p_platform_linux IS NOT platform_linux
    UNION ALL SELECT 'genres (ids)', appid, retrieved_at, p_genre_ids, genre_ids FROM l WHERE k > 1 AND p_genre_ids IS NOT genre_ids
    UNION ALL SELECT 'developers', appid, retrieved_at, p_developers, developers FROM l WHERE k > 1 AND p_developers IS NOT developers
    UNION ALL SELECT 'publishers', appid, retrieved_at, p_publishers, publishers FROM l WHERE k > 1 AND p_publishers IS NOT publishers
),
attributes(attribute) AS (VALUES ('store_name'), ('app_type'), ('release_date (text)'), ('coming_soon'),
                                 ('is_free'), ('price_initial_cents'), ('discount_percent (not in dim_game)'),
                                 ('platform_windows'), ('platform_mac'), ('platform_linux'), ('genres (ids)'),
                                 ('developers'), ('publishers'))
SELECT a.attribute,
       (SELECT COUNT(*) FROM l WHERE k > 1)                              AS snapshot_pairs,
       COUNT(c.appid)                                                   AS changes,
       COUNT(DISTINCT c.appid)                                          AS apps_changed,
       MIN(CASE WHEN c.appid IS NOT NULL
                THEN c.appid || ' @' || c.retrieved_at || ': ' || COALESCE(c.before, 'NULL') || ' -> ' || COALESCE(c.after, 'NULL') END)
                                                                        AS example
FROM attributes AS a LEFT JOIN changes AS c ON c.attribute = a.attribute
GROUP BY a.attribute
ORDER BY apps_changed DESC, a.attribute
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Evidence of attribute change in the landed store pages.")
    parser.add_argument("--raw", type=Path, default=RAW_DIR)
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    folder = args.raw / "appdetails"
    con = sqlite3.connect(":memory:")
    con.execute(CREATE)
    rows, skipped = [], 0
    for path in sorted(folder.glob("*.json")):
        m = FILE_RE.match(path.name)
        if not m:
            skipped += 1
            continue
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            skipped += 1
            continue
        entry = body.get(m.group(2)) or {}
        rows.append((int(m.group(2)), m.group(1), int(bool(entry.get("success"))),
                     json.dumps(entry.get("data") or {})))
    con.executemany(INSERT, rows)
    pages, apps, days, first, last, two = con.execute(OVERVIEW_SQL).fetchone()
    print(f"landed store pages: {pages:,} for {apps} apps on {days} UTC day(s) ({first} .. {last}); "
          f"{two} apps have 2+ pages; {skipped} file(s) skipped")
    print(f"\n{'attribute':<36}{'pairs':>7}{'changes':>9}{'apps':>6}  example (appid @retrieved_at: before -> after)")
    for attribute, pairs, changes, apps_changed, example in con.execute(CHANGES_SQL):
        print(f"{attribute:<36}{pairs:>7}{changes:>9}{apps_changed:>6}  {(example or '-')[:110]}")
    print("\n'pairs' = consecutive snapshots of the same app compared; 'apps' = apps with at least one change.")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
