# Pipeline — Steam Catalog Trends by Release Year

M5: the pipeline runs on a schedule, without anyone watching, and says loudly when it is not right.

```bash
python src/run_pipeline.py                 # fetch, load, clean, validate
python src/run_pipeline.py --skip-ingest   # rebuild from landed raw data (no network)
python src/monitor.py                      # is it healthy?
```

> **Status at the `m5` tag (2026-11-30), honestly:** the code, the drills and the schedule file are
> done, but the schedule was only installed on 2026-11-30 at 13:40 Istanbul time, a few hours before
> the deadline. The submitted run log therefore has **no scheduled runs** yet, the missed-run
> demonstration has not been done, and `monitor.py` reports four ALARMs (pasted in section 4). The
> schedule keeps running after the tag; the evidence below will be completed for M6.

## 1. The graph

```mermaid
flowchart LR
    S[(Steam APIs<br/>app list · store page · reviews)] -->|src/ingest.py| R[/data/raw/<br/>landed JSON, never overwritten/]
    R -->|src/load.py<br/>full reload, guarded upsert| M2[(M2 tables<br/>data/steam_catalog.db)]
    M2 -->|src/clean.py<br/>full rebuild| C[(cleaned layer + views<br/>same database)]
    C -->|src/build_serving.py<br/>M6, one transaction| SV[(serving layer<br/>star, same database)]
    SV -->|src/validate_serving.py<br/>M6, read-only| VS{{serving checks}}
    SV -->|src/build_training.py<br/>M7, one transaction| TT[(train_game_day<br/>same database)]
    TT -->|src/validate_training.py<br/>M7, read-only| VT{{training checks}}
    TT -->|src/train_model.py<br/>M7, last step| MD[/models/next_day_reviews.joblib + .json<br/>docs/model_report.md blocks/]
    C -->|src/validate.py<br/>read-only| V{{PASS / INFO / WARN / STOP}}
    RUN[src/run_pipeline.py] -. runs each step as a process,<br/>logs every step .-> L[(data/pipeline_log.db<br/>pipeline_run)]
    MON[src/monitor.py<br/>own schedule] -. reads, read-only .-> L
    MON -. reads, read-only .-> M2
```

| Step | Input | Output | Can be rebuilt from |
|---|---|---|---|
| `src/ingest.py` | Steam APIs, `.env`, the landed files (to know what is missing) | new files in `data/raw/{applist,appdetails,appreviews}/`, named `<UTC arrival time>_<ref>.json` | **nothing** — the endpoints only return the present (section 2, *The source's memory*). Raw data is the one thing to back up. |
| `src/load.py` | every file in `data/raw/` retrieved up to the run time (+ the ingest window) | the 12 M2 tables (`app`, `app_detail`, `review_snapshot`, …) | `data/raw/` (`--skip-ingest`, `--fresh`) |
| `src/clean.py` | the M2 tables, `data/mappings/*.csv`, `src/clean_config.py` | the 7 `*_clean` tables, the 4 mapping tables, the views | the M2 tables (it rebuilds everything every run) |
| `src/build_serving.py` (M6) | the cleaned layer and its views | the 5 serving tables (`docs/design.md`) | the cleaned layer (full rebuild, one transaction) |
| `src/validate_serving.py` (M6) | serving + cleaned layer (read-only) | PASS / INFO / WARN / STOP; exit 1 on STOP | — (writes nothing) |
| `src/build_training.py` (M7) | the serving layer (`fact_game_snapshot`, `dim_game`, `dim_date`) | `train_game_day` (one row per game per target day) + `training_build` (the run id) | the serving layer (full rebuild, one transaction) |
| `src/validate_training.py` (M7) | training table + serving layer (read-only) | PASS / INFO / WARN / STOP; exit 1 on STOP | — (writes nothing) |
| `src/validate.py` | the cleaned layer (read-only) | PASS / INFO / WARN / STOP lines; exit 1 on STOP | — (writes nothing) |
| `src/train_model.py` (M7, last) | `train_game_day` (read-only) | `models/next_day_reviews.joblib`, `models/next_day_reviews.json` (the card), the generated blocks of `docs/model_report.md` | the training table (deterministic; skipped when nothing changed) |
| `src/run_pipeline.py` | — | one `pipeline_run` row per step that ran | — (the log is evidence: back it up, do not rebuild it) |
| `src/monitor.py` | `pipeline_run` + M2 tables (read-only) | PASS / ALARM lines; exit 1 on ALARM | — (writes nothing) |

## 2. Design decisions

| Decision | Our choice | Why |
|---|---|---|
| Schedule | every 6 h (00:07, 06:07, 12:07, 18:07 UTC) | Review counts are a *snapshot* source: we keep one snapshot per app per UTC day. A daily job would lose the whole day whenever the laptop is off at that hour; four chances a day mean a day is only lost if all four are missed. Three of the four runs normally fetch nothing (they are cheap), so the source is still asked for each app once a day. |
| Ingestion: where each run starts | **store pages and reviews:** every panel app that has no landed response for the run's UTC day yet (the source's equivalent of "the files we have not downloaded yet"). **App list:** apps modified since the last *complete* app-list retrieval in `data/raw/applist/`, minus the overlap (`if_modified_since`), once a day | Derived from what is landed, not from a state file, so it cannot drift from `data/raw/`. A run that failed halfway, or was missed, leaves apps "due"; the next run of the same day fetches exactly those. |
| Overlap | app list: **48 h** (`APPLIST_OVERLAP_HOURS`); per-app sources: none needed (the key is the day) | Delay table below: a change is in the app list within ~1 minute, and Steam does not back-date `last_modified`. 48 h covers a whole missed day plus clock differences; re-fetching is free of side effects (guarded upsert). The cost is small: ~4,800 apps changed in 48 h ≈ one page. |
| Bounds per run | `MAX_APPS_PER_RUN=400` apps (≈ 800 requests at 1.6 s, well under ~200 requests / 5 min); `MAX_APPLIST_PAGES=20`; `REQUEST_DELAY_SECONDS=1.6`; retries with backoff (M1) | Apps beyond the cap stay due: a WARN names how many, the next run fetches them. More than 20 app-list pages (1 M entries, ~5× the catalogue) means something is wrong: exit 1. |
| The panel | the apps already landed in `data/raw/appdetails/` + `data/raw/appreviews/` (the M1 sample). Only with an empty `data/raw/` is a new sample of `MAX_APPS` drawn | A time series needs the *same* apps every day. Re-sampling from a catalogue that grows every day would change the sample. |
| Loading | **full reload** of all raw files on every run | Simple and correct: every run gives the same tables from the same files, whatever happened before. Today: **2.0 s** for 204 files (19 MB). Cost grows with the files: ~1 ms per store/review file and the app-list pages. With 300 apps that is ~600 files a day ≈ 220 k files a year ≈ **~4–5 min per load after one year**. We consider it acceptable while a load stays under ~10 min (the timeout is 30 min, the interval 6 h): about two years at 300 apps. After that: an incremental load with a manifest table written in the same transaction. |
| Version rule | **`retrieved_at`** (the arrival time in the file name) | Steam's store and review responses carry no version stamp. Every upsert is guarded: `ON CONFLICT … DO UPDATE … WHERE excluded.retrieved_at > <table>.retrieved_at` (7 upserts in `src/load.py`), so a re-read older file can never undo a newer version. Within one load the newest file per key is chosen in Python, never by read order. |
| Entities (genres, developers, …) | built from **every** landed store page, not only the newest per app | So a rebuild from scratch keeps a genre that no current page lists any more (an app leaving Early Access) — the same as the incremental database — and the M3 mapping rows that reference it stay valid. |
| Cleaning | **full rebuild** of the cleaned layer every run | Every flag is computed on the whole history, so how the runs happened to be split cannot change a flag. Old flags *can* change as history grows: the IQR fences (`unusual_high`) are computed over all snapshots, so a new day can move a fence. |
| The clock | `--run-time` (default: now, UTC, to the minute), passed by the runner to every step | `ingest.py`: which UTC day is due, whether the app list is due. `load.py`: which files belong to the run (retrieved ≤ run time + the ingest window of 2 h — the files that run's own ingest lands). `validate.py`: freshness and volume. `clean.py` accepts it but no rule reads a clock (every time-relative rule uses the row's own `retrieved_at`). `monitor.py` has its own `--now`. `datetime.now()` appears only in that default and in wall-clock log stamps (`started_at`, `finished_at`, and the raw file names, which record when a file *arrived*). |
| Backfill | `python src/run_pipeline.py --skip-ingest` (after fixing a cleaning rule); `--skip-ingest --fresh --run-time T` to rebuild the database as the run at `T` left it | Everything after raw is rebuilt from raw, so there is no period to "replace": nothing can be duplicated. See section 3. |
| One run at a time | `data/pipeline.lock` (`O_CREAT | O_EXCL`), removed in `finally`; SIGTERM is turned into an exception so the lock is removed on shutdown | A lock older than all timeouts together (4 h 35 min since M7: build_training and validate_training 10 min each, train_model 30 min) cannot belong to a live run (its timeouts would have stopped it): it is a leftover of a power cut, and is removed with a message instead of blocking every run for ever. |

### How late our data arrives

Measured on the landed raw files: for each app-list page, the time each record describes (`last_modified`) against the time the page arrived (`retrieved_at`), from the `app` table (`src/load.py` stores both).

```sql
SELECT retrieved_at AS page_retrieved_at, COUNT(*) AS apps,
       ROUND(MIN((julianday(retrieved_at) - julianday(last_modified_at)) * 1440), 1) AS min_delay_min,
       SUM(julianday(retrieved_at) - julianday(last_modified_at) < 1.0 / 24) AS modified_last_hour,
       SUM(julianday(retrieved_at) - julianday(last_modified_at) < 1)        AS modified_last_24h,
       SUM(julianday(retrieved_at) - julianday(last_modified_at) < 2)        AS modified_last_48h,
       SUM(last_modified_at > retrieved_at)                                  AS modified_after_retrieval
FROM app GROUP BY retrieved_at ORDER BY retrieved_at;
```

| page_retrieved_at | apps | min_delay_min | modified_last_hour | modified_last_24h | modified_last_48h | modified_after_retrieval |
|---|---|---|---|---|---|---|
| 2026-10-03T11:38:10Z | 50,000 | 1.4 | 6 | 103 | 238 | 0 |
| 2026-10-03T11:38:13Z | 50,000 | 0.8 | 9 | 204 | 482 | 0 |
| 2026-10-03T11:38:16Z | 50,000 | 0.1 | 17 | 422 | 958 | 0 |
| 2026-10-03T11:38:17Z | 40,242 | 1.0 | 80 | 1,640 | 3,111 | 0 |

- **App list:** apps modified 0.1–1.4 minutes before the request are already in the list, so a change arrives within about a minute; none is dated after the retrieval. 2,369 apps changed in the last 24 h and 4,789 in the last 48 h, so a 48 h "modified since" request is about one page. Earlier values are revised in place (name, price change number, `last_modified`): the app list only has the current version, which is why the version rule is `retrieved_at`.
- **Store pages and review summaries:** neither response has a time of its own. The record describes the moment it was retrieved, so the delay is 0 by construction: there is nothing that can "arrive late". Review totals are cumulative and Steam revises them (deleted reviews, reviews moved between positive and negative), which is why every day is its own snapshot row instead of an update.
- **Not yet measured:** how often Steam revises a total downwards needs at least two snapshot days per app; at the tag there is only one (2026-10-03). The query to run once the schedule has collected a week:

```sql
WITH d AS (SELECT app_key, snapshot_date, total_reviews,
                  LAG(total_reviews) OVER (PARTITION BY app_key ORDER BY snapshot_date) AS previous
           FROM review_snapshot)
SELECT COUNT(*) AS day_pairs, SUM(total_reviews < previous) AS went_down, SUM(total_reviews = previous) AS same,
       SUM(total_reviews > previous) AS went_up
FROM d WHERE previous IS NOT NULL;
```

### The source's memory

- **Store pages and review summaries keep no history.** They answer "now" only. A UTC day on which no run succeeded is lost for good — nothing can fetch it later. With four runs a day this takes a ≥ 18–24 h outage covering a whole UTC day (e.g. the laptop off from 00:00 to 24:00 UTC). How we notice: `ingest.py` prints `WARN: no snapshot was landed on N UTC day(s) (first .. last) … lost for good` on the next run, and `monitor.py` raises the completeness ALARM for that day (and the freshness ALARM after 36 h).
- **The app list remembers everything as its current state.** `if_modified_since` works for any date, so an outage of any length is healed by the next app-list request (only intermediate versions in between are not seen — fine for a type-1 catalogue table). A failed pagination is not "complete", so the next run asks again from the same point.
- **The sample size of a day is bounded:** with more than `MAX_APPS_PER_RUN` apps due, the rest are fetched by the next run of the same day; only if the *last* run of a UTC day still leaves apps due are those apps' snapshots lost for that day (named in the WARN and in the completeness ALARM).

## 3. Operations

- **Install the schedule** (one machine; see section 4):
  - macOS / Linux: `crontab -e`, paste the two lines of [`ops/crontab.txt`](../ops/crontab.txt) with your repository path; `crontab -l` to check.
  - Windows: `powershell -ExecutionPolicy Bypass -File ops\register_tasks.ps1` registers both tasks (S4U = runs whether logged on or not; *do not start a new instance*; missed runs are not caught up) and exports them to `ops/task_scheduler.xml` and `ops/task_scheduler_monitor.xml` — commit those. Delete the files of the scheduler you do not use.
  - Both need the virtual environment in `.venv/` (README, *How to run*) and `.env` with `STEAM_API_KEY`.
- **Run by hand:** `python src/run_pipeline.py` (counts as `manual` in the log; only `--scheduled` runs count toward the seven days).
- **Rebuild / backfill:** after changing a cleaning rule or a mapping CSV, `python src/run_pipeline.py --skip-ingest`: load, clean and validate rebuild everything after raw, so the change applies to the whole history and nothing is duplicated. To rebuild the database from scratch as the run at time `T` left it: `python src/run_pipeline.py --skip-ingest --fresh --run-time T` (the current database is kept as `data/steam_catalog.before-<time>.db`). Two runs with the same `--run-time` on the same raw data give identical tables (all 23 tables compared by sha256 — `db.table_fingerprints()`; checked on two fresh builds).
- **Failure drills:** `PIPELINE_DRILL=fail:<step>` or `hang:<step>` (off by default; `src/db.py`, `drill_point()`), `--timeout SECONDS`, `ops/drill_old_file.py`. Never set `PIPELINE_DRILL` in the schedule.
- **Exit codes** (the runner passes on the failing step's code):

| Code | Meaning |
|---|---|
| 0 | every step succeeded |
| 1 | a step failed: request failures after retries, an empty or unexpected response, a load or clean rolled back, a STOP in `validate.py` |
| 2 | `ingest.py`: missing / wrong API key (authentication) or bad configuration; `validate.py`: database missing |
| 75 | another run holds the lock: nothing was run |
| 124 | a step did not finish within its timeout and was stopped |
| 130 / 143 | interrupted (Ctrl+C) / terminated (shutdown, SIGTERM): the step is logged with that code |
| `monitor.py` 1 | at least one ALARM |

- **Logs:** the run log `data/pipeline_log.db` (table `pipeline_run`: `run_id, run_time, step, started_at, finished_at, exit_code` + `trigger` (`scheduled` / `manual`), `skip_ingest`, `rows_added`, `detail` = the step's `SUMMARY:` line). Everything the steps print: `logs/pipeline.log`, `logs/monitor.log`. All three are git-ignored; `pipeline_log.db` is submitted separately.
- **Timeouts:** ingest 2 h, load 30 min, clean 30 min, validate 10 min (`STEPS` in `src/run_pipeline.py`, with the reason).

## 4. Evidence

### The schedule

- Machine: Yasin Gündoğan's Mac (macOS, cron), time zone Europe/Istanbul (UTC+3, no DST); installed on 2026-11-30 at 13:40 local (`crontab -l` shows the two lines of `ops/crontab.txt`); first scheduled run due 2026-11-30T12:07Z, after the submission deadline.
- Interval: every 6 h at 00:07 / 06:07 / 12:07 / 18:07 UTC; `monitor.py` 20 minutes after each.

### The run log

`python src/monitor.py --summary` prints the summary (`RUN_LOG_SUMMARY` and `FAILURES_BY_STEP` in `src/monitor.py`):

Output at the tag (2026-11-30). The submitted `pipeline_log.db` was started fresh on this machine on 2026-11-30 (the drill rows of 2026-11-28, quoted under Drills, were in an earlier copy of the run log):

```
run log summary (RUN_LOG_SUMMARY in src/monitor.py):
  trigger   first_run          last_run            runs  days  span_d  full_ok  failed
  manual    2026-11-30T10:38Z  2026-11-30T10:42Z      2     1     0.0        0       1

failed steps by cause (FAILURES_BY_STEP):
  manual    src/ingest.py     exit 2    x1   2026-11-30T10:42Z .. 2026-11-30T10:42Z  e.g. rows_added=0 status=CONFIG_ERROR
```

Failures and their causes: one, not a drill — `ac30a75f` (2026-11-30T10:42Z), `src/ingest.py` exit 2, `CONFIG_ERROR`: `.env` with `STEAM_API_KEY` was missing on this machine; the runner stopped and ran no later step. No scheduled runs yet: **the seven days of scheduled operation are not met at this tag.**

### Missed runs

What to do (once, during the seven days): turn the computer off (or disable the task) so that **two or more runs in a row** are missed, *including the first run of a UTC day* — e.g. off from 02:00 to 11:00 Istanbul time misses 03:07 and 09:07 (00:07 and 06:07 UTC). Then:

1. As soon as the computer is back on, **before the next scheduled run**: `python src/monitor.py --calendar 3` → today shows `0` apps (`<- incomplete`). This is the "before".
2. Let the 15:07 (12:07 UTC) run happen. It fetches every panel app for the day.
3. `python src/monitor.py --calendar 3` again → today has all apps; `monitor.py` shows `ALARM no gap > 7 h …: 1 gap(s): …T18:07Z -> …T12:07Z (18.0 h)`.

**Not done at this tag:** the schedule was installed on the day of the deadline, so no scheduled run could be missed and recovered yet. The procedure above is what we will run during the first week of the schedule.

### Drills

Each drill once, by hand (they are `manual` runs and do not count toward the seven days). In a terminal at the repository root (PowerShell: `$env:PIPELINE_DRILL="fail:src/load.py"` … `Remove-Item Env:PIPELINE_DRILL`).

| # | Drill | Command | Expected (seen when we tested the code against a local copy of the endpoints) |
|---|---|---|---|
| 1 | Credential failure | `STEAM_API_KEY=wrong python src/run_pipeline.py` (and `STEAM_API_KEY= …` for a missing key). Use the default run time (now): with `--run-time` on a day whose apps are already landed and the app list not due, ingest sends no request, so a wrong key is not seen | `ingest.py` exits 2 (`ABORTED - authentication failure: HTTP 403 …` / `Configuration error`); `PIPELINE FAILED at src/ingest.py (exit 2)`; one row in the log |
| 2 | A step that fails | `PIPELINE_DRILL=fail:src/load.py python src/run_pipeline.py --skip-ingest` (also `fail:src/clean.py`) | the error is raised *inside* the transaction, after the app list is written: `STATUS: FAILED - rolled back`; runner exit 1; the log shows `src/load.py` exit 1 and nothing after it; all 23 tables have the same sha256 before and after |
| 3 | A step that hangs | `PIPELINE_DRILL=hang:src/clean.py python src/run_pipeline.py --skip-ingest --timeout 20` | `[runner] stopped after the 20 s timeout -> exit 124`; logged with exit 124, detail `timed out` |
| 4 | Two runs at once | terminal 1: `PIPELINE_DRILL=hang:src/validate.py DRILL_HANG_SECONDS=60 python src/run_pipeline.py --skip-ingest`; terminal 2, meanwhile: `python src/run_pipeline.py --skip-ingest` | terminal 2: `PIPELINE NOT STARTED: another run is in progress - run … pid …`, exit 75, no row in the log |
| 5 | Missed runs | section above | gap ALARM; the next run fetches the whole day; completeness before / after |
| 6 | An old file re-loaded | `python ops/drill_old_file.py` | an older-stamped copy with different values does **not** change `review_snapshot` / `app_detail`; the control (a newer-stamped copy) does: `newer version wins, whatever the load order: YES` |

Done on 2026-11-28 on the scheduling Mac (manual runs, `--run-time` = now). Last lines of each command:

```
# 1 credential failure: STEAM_API_KEY=wrong-key-drill python src/run_pipeline.py
RESULT: ABORTED - authentication failure: HTTP 403 from applist (applist page 1). Check STEAM_API_KEY. For the store endpoints a 403 can also mean your IP is blocked for sending too many requests: wait a while and raise REQUEST_DELAY_SECONDS. Not retrying.
PIPELINE FAILED at src/ingest.py (exit 2) - later steps not run · run d483a45f · run time 2026-11-28T12:32Z
# 1b missing key: STEAM_API_KEY= python src/run_pipeline.py
Configuration error: STEAM_API_KEY is not set. Copy .env.example to .env and put your key in it (see README), or export the variable in your shell.
PIPELINE FAILED at src/ingest.py (exit 2) - later steps not run · run 0f45f99e · run time 2026-11-28T12:32Z
# 2 a step that fails: PIPELINE_DRILL=fail:src/load.py python src/run_pipeline.py --skip-ingest
error:               OperationalError: injected failure (PIPELINE_DRILL=fail:src/load.py)
STATUS: FAILED - rolled back, nothing from this run was written
PIPELINE FAILED at src/load.py (exit 1) - later steps not run · run fb07f5c6 · run time 2026-11-28T12:32Z
#   all 23 tables hashed before and after: 89f8295648ababfb = 89f8295648ababfb (unchanged)
# 3 a step that hangs: PIPELINE_DRILL=hang:src/clean.py python src/run_pipeline.py --skip-ingest --timeout 20
[runner] stopped after the 20 s timeout -> exit 124
PIPELINE FAILED at src/clean.py (exit 124) - later steps not run · run ab2da2a2 · run time 2026-11-28T12:32Z
# 4 two runs at once: terminal 2 while a run (hang:src/validate.py, 30 s) held the lock
PIPELINE NOT STARTED: another run is in progress - run ff266822 run_time 2026-11-28T12:32Z pid 91767 since 2026-11-28T12:32:36Z (0 min ago). Exit 75, no step was run.
# 6 an old file re-loaded: python ops/drill_old_file.py (temporary copy; writes no pipeline_run row)
  in the database      total_positive=0 (retrieved 2026-10-03T11:42:08Z), price_initial_cents=None (retrieved 2026-10-03T11:42:08Z)
  drill: copy 1 s OLDER   load exit 0; total_positive=0 (retrieved 2026-10-03T11:42:08Z), price_initial_cents=None -> unchanged (expected unchanged): OK
  control: copy 1 s NEWER  load exit 0; total_positive=1000 (retrieved 2026-10-03T11:42:09Z), price_initial_cents=12345 -> changed (expected changed): OK
newer version wins, whatever the load order: YES
```

The `pipeline_run` rows they produced (`SELECT run_id, run_time, step, exit_code, detail FROM pipeline_run WHERE trigger = 'manual' ORDER BY started_at;`, detail cut to 90 characters). `b06dc87d` is the rebuild before the drills, `ff266822` the run that held the lock in drill 4; the run that exited 75 has no row:

```
b06dc87d|2026-11-28T12:32Z|src/load.py|0|rows_added=0 files=204 review_snapshot=+0 app=+0 app_detail=+0 seconds=0.9 status=COMPLETE
b06dc87d|2026-11-28T12:32Z|src/clean.py|0|cleaned_rows=190711 tables=7 undecided=0 status=COMPLETE
b06dc87d|2026-11-28T12:32Z|src/validate.py|0|22 checks: 18 PASS · 1 INFO · 3 WARN · 0 STOP | feed fresh: newest snapshot <= 36 h before
d483a45f|2026-11-28T12:32Z|src/ingest.py|2|rows_added=0 files=0 applist_apps=0 due=0 still_due=0 lost_days=55 failed=0 status=EXIT 2
0f45f99e|2026-11-28T12:32Z|src/ingest.py|2|rows_added=0 status=CONFIG_ERROR
fb07f5c6|2026-11-28T12:32Z|src/load.py|1|rows_added=0 files=204 review_snapshot=+0 app=+0 app_detail=+0 seconds=0.7 status=FAILED
ab2da2a2|2026-11-28T12:32Z|src/load.py|0|rows_added=0 files=204 review_snapshot=+0 app=+0 app_detail=+0 seconds=0.8 status=COMPLETE
ab2da2a2|2026-11-28T12:32Z|src/clean.py|124|timed out
ff266822|2026-11-28T12:32Z|src/load.py|0|rows_added=0 files=204 review_snapshot=+0 app=+0 app_detail=+0 seconds=0.8 status=COMPLETE
ff266822|2026-11-28T12:32Z|src/clean.py|0|cleaned_rows=190711 tables=7 undecided=0 status=COMPLETE
ff266822|2026-11-28T12:32Z|src/validate.py|0|22 checks: 18 PASS · 1 INFO · 3 WARN · 0 STOP | feed fresh: newest snapshot <= 36 h before
```

**Each `monitor.py` check, made to ALARM once** (record the line):

| Check | How we made it ALARM |
|---|---|
| last success | `python src/monitor.py --now <2 days after the last run>` → `ALARM last success <= 13 h ago` |
| gaps | the missed-run demonstration (18 h gap) |
| completeness | the same demonstration, before the recovery run on the next day (`--now`), or any lost UTC day; on the first day of the schedule the 55 days since the M1 run were reported by `ingest.py` as lost |
| freshness | `python src/monitor.py --now <2 days after the last run>` → `ALARM freshness: … apps stale` |

```
monitor.py at 2026-11-28T12:33Z
ALARM last success <= 13 h ago                                           no run has ever completed all four steps
ALARM no gap > 7 h between scheduled runs (last 2 days)                  no scheduled run since 2026-11-26T12:33Z
ALARM completeness: every panel app on every day (last 7 complete days)  7 of 7 day(s) incomplete (2026-11-21 .. 2026-11-27, 100 apps expected): 2026-11-21 0/100, 2026-11-22 0/100, 2026-11-23 0/100, 2026-11-24 0/100, 2026-11-25 0/100, 2026-11-26 0/100, 2026-11-27 0/100
ALARM freshness: every app's newest snapshot <= 36 h before now          100 of 100 apps stale; newest snapshot of all 2026-10-03T11:42:08Z; e.g. 4604320 (2026-10-03T11:38:18Z), 1026810 (2026-10-03T11:38:20Z), 398710 (2026-10-03T11:38:23Z)

```

Taken on 2026-11-28, before the schedule was installed: no run had completed all four steps (only `--skip-ingest` rebuilds and drills), no scheduled run existed, and the newest snapshot was the M1 run of 2026-10-03. These four ALARMs are real but not from the missed-run demonstration; after a week of runs, add the gap and completeness ALARMs from that demonstration (section above).

### Warnings reviewed (no permanent WARNs)

- `usable review score per release year` — fired on every run (2021, 2022, 2025, 2026 have > 50 % of games below 10 reviews): a property of a small random sample of mostly small new games (cleaning report I-15, I-01), not a fault. **Downgraded to `INFO`** (still printed every run, not counted as a WARN).
- `no unusual_high review counts` — fired on every run for ELEX, Timberman and Life is Strange: Reunion, reviewed and kept in cleaning report I-16. **Fixed:** the check now WARNs only for an `unusual_high` app that is *not* in `REVIEWED_UNUSUAL_HIGH_APPIDS` (`src/clean_config.py`).
- New in M5: freshness from the run time (feed and per app, 36 h), volume (snapshot rows of the run's day vs the median of the previous 7 days; WARN at 0 or > 10×). On a healthy schedule all three pass; on a `--skip-ingest` rebuild of old raw data they WARN, correctly.

### monitor.py on the day we tagged

```
monitor.py at 2026-11-30T10:42Z
ALARM last success <= 13 h ago                                           no run has ever completed all four steps; latest run 2026-11-30T10:42Z ended with src/ingest.py exit 2
ALARM no gap > 7 h between scheduled runs (last 2 days)                  no scheduled run since 2026-11-28T10:42Z
ALARM completeness: every panel app on every day (last 7 complete days)  7 of 7 day(s) incomplete (2026-11-23 .. 2026-11-29, 100 apps expected): 2026-11-23 0/100, 2026-11-24 0/100, 2026-11-25 0/100, 2026-11-26 0/100, 2026-11-27 0/100, 2026-11-28 0/100, 2026-11-29 0/100
ALARM freshness: every app's newest snapshot <= 36 h before now          100 of 100 apps stale; newest snapshot of all 2026-10-03T11:42:08Z; e.g. 4604320 (2026-10-03T11:38:18Z), 1026810 (2026-10-03T11:38:20Z), 398710 (2026-10-03T11:38:23Z)

4 checks: 0 PASS · 4 ALARM
```

All four ALARMs are true: no run has fetched new data since the M1 run of 2026-10-03, and no scheduled run exists yet. `monitor.py` exits 1 — it does what it should.

## 5. What can still go wrong

- **A whole UTC day missed is lost for good** (the source keeps no history). We notice it (WARN + ALARM) but cannot repair it. The only protection is more chances per day, or a second machine.
- **The schedule runs on one laptop.** Laptop off, asleep, or out of battery → missed runs. `monitor.py` runs on the *same* laptop, so when the laptop is off nobody is told until it is back on: the dead man's switch is only as good as the machine. A check on another machine (or a phone reminder) would close that gap.
- **The `.env` key expires or is revoked:** loud (exit 2), but every run fails until someone fixes it.
- **Steam changes a response format** without breaking the checks we have (e.g. `query_summary` stays but `total_reviews` changes meaning). `validate.py` would catch impossible counts, not plausible-but-wrong ones.
- **Steam rate-limits or blocks the IP** (HTTP 403 on the store endpoints is treated like an authentication error: exit 2, no retries). The next runs try again; days can be lost if it lasts all day.
- **The panel is whatever was landed first.** If someone lands a few apps by hand into `data/raw/`, they join the panel silently. Removed or delisted apps stay due and count as incomplete every day (`success=false` responses still count as landed, so only apps whose requests *fail* stay due).
- **Load and disk grow with every day** (full reload; ~2 MB of store pages per 100 apps per day). Past about two years at 300 apps the full reload should become incremental.
- **Clock and time zone:** cron uses the machine's time zone. If the machine's zone changes (travel, daylight saving on another machine), the runs move away from 00/06/12/18 UTC; the run log (UTC) shows it.
- **A hot journal** after a power cut during load/clean: `monitor.py` (read-only) reports `could not be checked … journal` until the next pipeline run rolls it back. A stale lock is removed automatically after 4 h 35 min — until then runs exit 75 (visible in `logs/pipeline.log`, and as a last-success ALARM).
- **Snapshot day vs arrival time:** a snapshot belongs to the UTC day its file *arrived*. A run started at 23:59 UTC would land on the next day; the schedule avoids that, a hand-started run near midnight does not.

## M7: when the model is retrained

`src/train_model.py` is the **last step of every pipeline run** (after `validate.py`, so it only ever sees a table that
passed every check), but it **refits only when something changed**: the card stores the sha256 of the training table
and of the model code (`model_config.py`, `model_lib.py`, `train_model.py`); when both equal the current ones it prints
`STATUS: COMPLETE (unchanged)` and keeps the model and card. Why:

- The schedule runs every 6 h, but `train_game_day` changes once a day (one new snapshot day per panel game). Refitting
  four times on the same table would only rewrite the run id in the card.
- Refitting on every new day is what we want: the newest days are the test week, and the model and baselines follow
  the panel's newest level. A model that is never retrained would keep forecasting December's levels.
- The fit is deterministic and takes seconds (grid × rolling origins × nested origins), so there is no reason for a
  separate schedule. `--force` refits anyway (e.g. after a scikit-learn upgrade).
- `run_pipeline.py --db <other file>` (drills, tests) writes the model next to that file and never touches the
  committed model, card or report.
- `build_training.py` and `train_model.py` get the runner's `--run-id`; the card's `built_from_run_id` is the run whose
  `build_training.py` step built the table it was trained on.
