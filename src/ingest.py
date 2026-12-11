

"""Land raw Steam responses in data/raw/ (M1), healing itself after missed runs (M5).

Run from the repository root (normally through python src/run_pipeline.py):

    python src/ingest.py                              # run time = now (UTC)
    python src/ingest.py --run-time 2026-11-20T06:07Z

What one run fetches (docs/pipeline.md, section 2):
- App list (IStoreService/GetAppList), once a day: when the last COMPLETE app-list
  retrieval landed in data/raw/applist/ is at least APPLIST_EVERY_HOURS before the
  run time, the apps modified since that retrieval minus an overlap of
  APPLIST_OVERLAP_HOURS (if_modified_since). With no complete retrieval yet, the
  whole list. At most MAX_APPLIST_PAGES pages: more is a loud failure.
- Store page + review summary of every PANEL app that has no landed response for
  the run's UTC day yet. The panel is the set of apps already landed in
  data/raw/appdetails/ and data/raw/appreviews/ (the M1 sample); with none, a
  reproducible sample of MAX_APPS apps is drawn from the full app list. At most
  MAX_APPS_PER_RUN apps per run; the rest stay due and the next run fetches them.
  So a run that was missed, or stopped halfway, is healed by the next run of the same day.
- The source's memory: both store endpoints return only the CURRENT state. A UTC
  day on which no run succeeded cannot be fetched later. Such days are named in a
  WARN line (and src/monitor.py raises an ALARM for them).

Exit codes: 0 healthy (WARN lines may appear) · 1 a request or source failed
(retries exhausted, empty or unexpected response) · 2 authentication or
configuration error · 130 interrupted.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from db import add_run_time_argument, drill_point, format_run_time, now_run_time

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")  # does not override variables already set in the shell

log = logging.getLogger("ingest")


# --------------------------------------------------------------------------- errors
class ConfigError(Exception):
    """Missing or invalid configuration."""


class AuthError(Exception):
    """HTTP 401/403: stop immediately, never retry."""


class RequestFailed(Exception):
    """A request gave up (retries exhausted or a non-retryable status)."""


class FatalSourceError(Exception):
    """A source we cannot continue without (the app list) returned something unusable."""


# ------------------------------------------------------------------------- config
@dataclass
class Config:
    api_key: str
    applist_url: str
    appdetails_url: str
    appreviews_url: str
    raw_dir: Path
    timeout: float
    max_retries: int
    backoff_base: float
    backoff_max: float
    delay: float
    max_apps: int
    seed: int
    page_size: int
    max_apps_per_run: int
    applist_overlap_hours: float
    max_applist_pages: int
    applist_every_hours: float


def _number(name: str, default, cast):
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = cast(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if value < 0:
        raise ConfigError(f"{name} must not be negative, got {raw!r}")
    return value


def load_config() -> Config:
    api_key = os.environ.get("STEAM_API_KEY", "").strip()
    if not api_key or api_key == "your-key-here":
        raise ConfigError(
            "STEAM_API_KEY is not set. Copy .env.example to .env and put your key in it "
            "(see README), or export the variable in your shell."
        )
    raw_dir = Path(os.environ.get("RAW_DATA_DIR", "data/raw"))
    if not raw_dir.is_absolute():
        raw_dir = REPO_ROOT / raw_dir
    return Config(
        api_key=api_key,
        applist_url=os.environ.get(
            "STEAM_APPLIST_URL", "https://api.steampowered.com/IStoreService/GetAppList/v1/"
        ),
        appdetails_url=os.environ.get(
            "STEAM_APPDETAILS_URL", "https://store.steampowered.com/api/appdetails"
        ),
        appreviews_url=os.environ.get(
            "STEAM_REVIEWS_URL", "https://store.steampowered.com/appreviews"
        ).rstrip("/"),
        raw_dir=raw_dir,
        timeout=_number("REQUEST_TIMEOUT", 30, float),
        max_retries=_number("MAX_RETRIES", 5, int),
        backoff_base=_number("BACKOFF_BASE_SECONDS", 5, float),
        backoff_max=_number("BACKOFF_MAX_SECONDS", 120, float),
        delay=_number("REQUEST_DELAY_SECONDS", 1.6, float),
        max_apps=_number("MAX_APPS", 300, int),
        seed=_number("SAMPLE_SEED", 42, int),
        page_size=_number("APPLIST_PAGE_SIZE", 50000, int),
        max_apps_per_run=_number("MAX_APPS_PER_RUN", 400, int),
        applist_overlap_hours=_number("APPLIST_OVERLAP_HOURS", 48, float),
        max_applist_pages=_number("MAX_APPLIST_PAGES", 20, int),
        applist_every_hours=_number("APPLIST_EVERY_HOURS", 23, float),
    )


# -------------------------------------------------------------------------- stats
@dataclass
class SourceStats:
    name: str
    requested: int = 0   # logical requests (apps for store sources, pages for the app list)
    saved: int = 0       # raw files written
    ok: int = 0          # saved and passed the sanity check
    retries: int = 0
    unusable: list = field(default_factory=list)  # unexpected content: saved if JSON, not saved if not JSON
    failed: list = field(default_factory=list)    # nothing saved


# ---------------------------------------------------------------------- raw files
def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def save_raw(directory: Path, stem: str, ext: str, content: bytes) -> Path:
    """Write bytes exactly as received. Never overwrites: 'xb' fails if the file exists."""
    directory.mkdir(parents=True, exist_ok=True)
    suffix = 0
    while True:
        name = f"{stem}.{ext}" if suffix == 0 else f"{stem}_{suffix}.{ext}"
        path = directory / name
        try:
            with open(path, "xb") as fh:
                fh.write(content)
            return path
        except FileExistsError:
            suffix += 1


# ------------------------------------------------------------------------ HTTP
class Fetcher:
    """GET with timeout, bounded retries and exponential backoff."""

    def __init__(self, cfg: Config, session: requests.Session):
        self.cfg = cfg
        self.session = session

    def _wait_time(self, attempt: int, retry_after) -> float:
        delay = min(self.cfg.backoff_max, self.cfg.backoff_base * 2 ** (attempt - 1))
        if retry_after is not None:
            delay = max(delay, min(retry_after, self.cfg.backoff_max))
        return delay + random.uniform(0, 1)  # small jitter

    def get(self, url: str, params: dict, stats: SourceStats, ctx: str) -> requests.Response:
        attempts = self.cfg.max_retries + 1
        for attempt in range(1, attempts + 1):
            retry_after = None
            try:
                resp = self.session.get(url, params=params, timeout=self.cfg.timeout)
            except (requests.Timeout, requests.ConnectionError) as exc:
                # Log only the exception type: the message can contain the full URL (and key).
                reason = type(exc).__name__
            else:
                code = resp.status_code
                if code in (401, 403):
                    raise AuthError(
                        f"HTTP {code} from {stats.name} ({ctx}). Check STEAM_API_KEY. "
                        "For the store endpoints a 403 can also mean your IP is blocked for "
                        "sending too many requests: wait a while and raise REQUEST_DELAY_SECONDS. "
                        "Not retrying."
                    )
                if code == 200:
                    return resp
                if code == 429 or code >= 500:
                    reason = f"HTTP {code}"
                    try:
                        retry_after = float(resp.headers.get("Retry-After", ""))
                    except ValueError:
                        retry_after = None
                else:
                    raise RequestFailed(f"HTTP {code} (not retried)")

            if attempt == attempts:
                raise RequestFailed(f"{reason}; gave up after {attempts} attempts")
            wait = self._wait_time(attempt, retry_after)
            stats.retries += 1
            log.warning("%s: %s, retry %d/%d in %.1fs", ctx, reason, attempt, self.cfg.max_retries, wait)
            time.sleep(wait)
        raise RequestFailed("no attempts made")  # not reachable; keeps type checkers happy


# ------------------------------------------------------------------- source: app list
def ingest_applist(fetcher: Fetcher, cfg: Config, stats: SourceStats, since: datetime | None = None) -> list:
    """Page through GetAppList, saving every page raw. Returns the list of app dicts.

    since: only apps modified since then (if_modified_since); None = the whole list.
    """
    apps: list = []
    last_appid = 0
    page = 0
    while True:
        page += 1
        if page > cfg.max_applist_pages:
            raise FatalSourceError(
                f"app list needs more than MAX_APPLIST_PAGES={cfg.max_applist_pages} pages "
                f"({len(apps):,} apps so far) - stopping instead of an unbounded catch-up")
        stats.requested += 1
        params = {"key": cfg.api_key, "max_results": cfg.page_size, "last_appid": last_appid}
        if since is not None:
            params["if_modified_since"] = int(since.timestamp())
        try:
            resp = fetcher.get(cfg.applist_url, params, stats, f"applist page {page}")
        except RequestFailed as exc:
            raise FatalSourceError(f"app list page {page} failed: {exc}") from None
        if not resp.content.strip():
            raise FatalSourceError(f"app list page {page} returned an empty body")

        save_raw(cfg.raw_dir / "applist", f"{utc_stamp()}_p{page:03d}", "json", resp.content)
        stats.saved += 1

        # Parsing happens only after the raw response is on disk.
        try:
            payload = resp.json()
        except ValueError:
            raise FatalSourceError(f"app list page {page} is not valid JSON") from None
        body = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(body, dict):
            raise FatalSourceError(f"app list page {page} has an unexpected structure")
        page_apps = body.get("apps") or []
        if page == 1 and not page_apps:
            # With a 48 h overlap an empty "modified since" list is not plausible on Steam
            # (thousands of apps change every day), so it is a failure, not "no news".
            raise FatalSourceError("app list is empty on the first page"
                                   + (f" (modified since {since:%Y-%m-%dT%H:%MZ})" if since else ""))
        stats.ok += 1
        apps.extend(page_apps)
        log.info("applist page %d: %d apps (total %d)", page, len(page_apps), len(apps))

        if not body.get("have_more_results"):
            break
        next_id = body.get("last_appid")
        if not isinstance(next_id, int) or next_id <= last_appid:
            raise FatalSourceError(f"app list pagination is stuck at last_appid={next_id!r}")
        last_appid = next_id
    return apps


def choose_sample(apps: list, cfg: Config) -> list:
    """Reproducible random sample (same SAMPLE_SEED + same list -> same apps). 0 = all."""
    usable = sorted((a for a in apps if isinstance(a, dict) and "appid" in a), key=lambda a: a["appid"])
    if cfg.max_apps == 0 or cfg.max_apps >= len(usable):
        return usable
    return random.Random(cfg.seed).sample(usable, cfg.max_apps)


# --------------------------------------------------- M5: what is already landed
LANDED_RE = re.compile(r"^(\d{8})T\d{6}Z_(\d+)(?:_\d+)?\.json$")     # <stamp>_<appid>[_n].json
PAGE_RE = re.compile(r"^(\d{8}T\d{6}Z)_p\d{3}(?:_\d+)?\.json$")       # <stamp>_pNNN[_n].json


def landed_days(directory: Path) -> dict:
    """{appid: {'YYYY-MM-DD', ...}} for every landed per-app file (from the file names only)."""
    days: dict = {}
    for path in directory.glob("*.json") if directory.is_dir() else ():
        found = LANDED_RE.match(path.name)
        if found:
            d = found.group(1)
            days.setdefault(int(found.group(2)), set()).add(f"{d[:4]}-{d[4:6]}-{d[6:]}")
    return days


def last_complete_applist(directory: Path) -> datetime | None:
    """Retrieval time of the newest app-list page that ended a pagination
    (no have_more_results), i.e. the last COMPLETE app-list retrieval. None if none."""
    pages = sorted((p for p in directory.glob("*.json") if PAGE_RE.match(p.name)), reverse=True) \
        if directory.is_dir() else []
    for path in pages:
        try:
            body = json.loads(path.read_bytes()).get("response", {})
        except (ValueError, AttributeError):
            continue                     # a damaged page is not a completed retrieval
        if isinstance(body, dict) and "apps" in body and not body.get("have_more_results"):
            stamp = PAGE_RE.match(path.name).group(1)
            return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return None


def lost_days(review_days: dict, day: str) -> list:
    """UTC days before `day`, after the last earlier day with any review snapshot,
    on which no snapshot at all was landed. The endpoints keep no history: lost for good."""
    earlier = sorted({d for ds in review_days.values() for d in ds if d < day})
    if not earlier:
        return []
    first, last = date.fromisoformat(earlier[-1]) + timedelta(days=1), date.fromisoformat(day)
    return [(first + timedelta(days=i)).isoformat() for i in range((last - first).days)]


# ----------------------------------------------------- sources: appdetails / appreviews
def validate_details(payload, appid) -> str | None:
    entry = payload.get(str(appid)) if isinstance(payload, dict) else None
    if not isinstance(entry, dict):
        return "unexpected structure (no entry for this appid)"
    if not entry.get("success"):
        return "success=false (no store data for this appid)"
    if not isinstance(entry.get("data"), dict) or not entry["data"]:
        return "success=true but data is empty"
    return None


def validate_reviews(payload, appid) -> str | None:
    if not isinstance(payload, dict) or not payload.get("success"):
        return "success is not 1 (unexpected response)"
    if not isinstance(payload.get("query_summary"), dict):
        return "query_summary is missing (response format may have changed)"
    return None


def fetch_and_land(fetcher, url, params, directory, appid, stats, validate) -> str:
    """Fetch one response; save it raw if it is JSON, then check it. Returns ok / unusable / failed."""
    stats.requested += 1
    try:
        resp = fetcher.get(url, params, stats, f"{stats.name} {appid}")
    except RequestFailed as exc:
        stats.failed.append((appid, str(exc)))
        return "failed"
    if not resp.content.strip():
        stats.failed.append((appid, "empty response body (nothing saved)"))
        return "failed"
    try:
        payload = resp.json()
    except ValueError:
        # an HTML error page landed as .json would stop every later load; not saved, so the app stays due
        stats.unusable.append((appid, "response is not valid JSON (nothing saved)"))
        return "unusable"

    save_raw(directory, f"{utc_stamp()}_{appid}", "json", resp.content)
    stats.saved += 1

    problem = validate(payload, appid)
    if problem:
        stats.unusable.append((appid, problem))
        return "unusable"
    stats.ok += 1
    return "ok"


def ingest_apps(fetcher: Fetcher, cfg: Config, due: list, details: SourceStats, reviews: SourceStats):
    """due: [(appid, needs_details, needs_reviews)] - fetch only what is not landed for the day yet."""
    total = len(due)
    for i, (appid, need_d, need_r) in enumerate(due, 1):
        d = r = "already landed today"
        if need_d:
            d = fetch_and_land(
                fetcher, cfg.appdetails_url, {"appids": appid, "cc": "us", "l": "english"},
                cfg.raw_dir / "appdetails", appid, details, validate_details,
            )
        if need_r:
            r = fetch_and_land(
                fetcher, f"{cfg.appreviews_url}/{appid}",
                {"json": 1, "num_per_page": 0, "language": "all", "purchase_type": "all"},
                cfg.raw_dir / "appreviews", appid, reviews, validate_reviews,
            )
        log.info("[%d/%d] appid=%s details=%s reviews=%s", i, total, appid, d, r)
        time.sleep(cfg.delay)


# ----------------------------------------------------------------------- summary
def print_summary(stats_list, started, outcome, total_apps, sample_size, cfg):
    finished = utc_stamp()
    line = "=" * 72
    print(f"\n{line}\nRUN SUMMARY   started {started}   finished {finished}")
    print(f"raw directory: {cfg.raw_dir}")
    print(f"app-list entries fetched: {total_apps}   panel apps fetched this run: {sample_size} "
          f"(MAX_APPS_PER_RUN={cfg.max_apps_per_run}; first sample: MAX_APPS={cfg.max_apps}, SAMPLE_SEED={cfg.seed})")
    print(f"\n{'source':<12}{'requests':>9}{'saved':>7}{'ok':>7}{'unusable':>10}{'failed':>8}{'retries':>9}")
    for s in stats_list:
        print(f"{s.name:<12}{s.requested:>9}{s.saved:>7}{s.ok:>7}{len(s.unusable):>10}{len(s.failed):>8}{s.retries:>9}")
    print("\n'saved' = raw files written. 'unusable' = unexpected content (saved if JSON, not saved if not) "
          "(e.g. success=false for non-game ids).\n'failed' = nothing saved.")
    for s in stats_list:
        for label, items in (("FAILED", s.failed), ("UNUSABLE", s.unusable)):
            if items:
                print(f"\n{s.name} {label} (first 10 of {len(items)}):")
                for appid, why in items[:10]:
                    print(f"  appid {appid}: {why}")
    print(f"\nRESULT: {outcome}\n{line}")


# -------------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(description="Land raw Steam responses in data/raw/.")
    add_run_time_argument(parser)
    args = parser.parse_args()
    run_time = args.run_time or now_run_time()
    day = run_time.strftime("%Y-%m-%d")

    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    drill_point("src/ingest.py")
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        print("SUMMARY: rows_added=0 status=CONFIG_ERROR")
        return 2

    started = utc_stamp()
    applist = SourceStats("applist")
    details = SourceStats("appdetails")
    reviews = SourceStats("appreviews")
    total_apps = sample_size = 0
    outcome, code = "HEALTHY - all sources fetched, no failures", 0
    warnings: list = []

    detail_days = landed_days(cfg.raw_dir / "appdetails")
    review_days = landed_days(cfg.raw_dir / "appreviews")
    panel = sorted(set(detail_days) | set(review_days))
    last_list = last_complete_applist(cfg.raw_dir / "applist")
    since = (last_list - timedelta(hours=cfg.applist_overlap_hours)) if (last_list and panel) else None
    log.info("run time %s (snapshot day %s); panel %d apps; app list %s", format_run_time(run_time), day,
             len(panel), f"modified since {since:%Y-%m-%dT%H:%MZ} (last complete {last_list:%Y-%m-%dT%H:%MZ}"
             f" - {cfg.applist_overlap_hours:g} h overlap)" if since else "complete (no earlier complete list)")

    list_due = last_list is None or not panel or \
        (run_time - last_list) >= timedelta(hours=cfg.applist_every_hours)
    if not list_due:
        log.info("app list not due: last complete retrieval %s is less than %g h before the run time",
                 f"{last_list:%Y-%m-%dT%H:%MZ}", cfg.applist_every_hours)

    lost = lost_days(review_days, day)
    if lost:
        warnings.append(f"WARN: no snapshot was landed on {len(lost)} UTC day(s) ({lost[0]} .. {lost[-1]}). "
                        "The store endpoints return only the current state, so those days are lost for good.")
    due_left = 0
    try:
        with requests.Session() as session:
            fetcher = Fetcher(cfg, session)
            apps = ingest_applist(fetcher, cfg, applist, since) if list_due else []
            total_apps = len(apps)
            if not panel:
                panel = sorted(a["appid"] for a in choose_sample(apps, cfg))
                log.info("no panel landed yet: sampled %d of %d apps (MAX_APPS=%d, SAMPLE_SEED=%d)",
                         len(panel), total_apps, cfg.max_apps, cfg.seed)
            due = [(a, day not in detail_days.get(a, ()), day not in review_days.get(a, ()))
                   for a in panel]
            due = [d for d in due if d[1] or d[2]]
            if len(due) > cfg.max_apps_per_run:
                due_left = len(due) - cfg.max_apps_per_run
                warnings.append(f"WARN: {len(due)} apps due for {day}; this run fetches "
                                f"MAX_APPS_PER_RUN={cfg.max_apps_per_run}, the next run fetches the other {due_left}.")
                due = due[:cfg.max_apps_per_run]
            sample_size = len(due)
            log.info("%d of %d panel apps due for %s (%d already landed today)",
                     len(due), len(panel), day, len(panel) - len(due) - due_left)
            ingest_apps(fetcher, cfg, due, details, reviews)
        if details.failed or reviews.failed:
            outcome, code = "COMPLETED WITH FAILURES - see failed lists above", 1
        elif not panel:
            outcome, code = "PROBLEM - nothing was sampled", 1
    except AuthError as exc:
        outcome, code = f"ABORTED - authentication failure: {exc}", 2
    except FatalSourceError as exc:
        outcome, code = f"ABORTED - {exc}", 1
    except KeyboardInterrupt:
        outcome, code = "INTERRUPTED by user - partial run, files saved so far are kept", 130

    print_summary([applist, details, reviews], started, outcome, total_apps, sample_size, cfg)
    for line in warnings:
        print(line)
    saved = applist.saved + details.saved + reviews.saved
    print(f"SUMMARY: rows_added={details.ok + reviews.ok} files={saved} applist_apps={total_apps} "
          f"due={sample_size} still_due={due_left} lost_days={len(lost)} "
          f"failed={len(details.failed) + len(reviews.failed)} status={'OK' if code == 0 else f'EXIT {code}'}")
    return code


if __name__ == "__main__":
    sys.exit(main())
