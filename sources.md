# Data source cards

Three endpoints of the same provider (Valve / Steam). 

---

## 1. Steam app list

```
source_name: Steam app list (IStoreService/GetAppList)
provider: Valve Corporation (Steamworks Web API)
url: https://api.steampowered.com/IStoreService/GetAppList/v1/
     docs: https://partner.steamgames.com/doc/webapi
access_method: REST API (JSON), free Web API key required
licence: none (limited API licence, all other rights reserved - see terms_notes)
terms_notes: Steam Web API Terms of Use (https://steamcommunity.com/dev/apiterms, last updated
             July 2010): no open licence; a limited licence to use the API and show Steam Data
             to end users for personal use, all other rights reserved. Max 100,000 Web API
             calls per day. Must not suggest endorsement by or affiliation with Valve;
             Valve/Steam names are Valve trademarks. On termination all copies must be deleted.
             So raw data is NOT committed (data/raw/ is in .gitignore) and only aggregates
             are reported, for a course project.
update_cadence: continuously (new apps are added daily)
coverage: all apps in the Steam catalogue at retrieval time; paginated with
          last_appid / have_more_results
record_meaning: one row = one Steam app (appid, name, ...) - includes non-game items
join_key: appid (joins to: appdetails, appreviews)
first_retrieved: 2026-10-03T11:38:10Z
known_issues: |
  - Not every appid is a game (software, DLC, demos, videos may appear).
  - Large response (tens of thousands of apps per page); the key must never be logged or committed.
```

## 2. Steam store app details

```
source_name: Steam Store - app details
provider: Valve Corporation (Steam Store, unofficial/undocumented API)
url: https://store.steampowered.com/api/appdetails?appids=<appid>
access_method: HTTP/JSON, no key required
licence: none (store endpoints; no separate terms page - treated like card 1)
terms_notes: as card 1 (Steam Web API Terms of Use). Raw data is not committed.
update_cadence: daily
coverage: one request per appid; this project uses a reproducible random sample
          (MAX_APPS, SAMPLE_SEED), requested with cc=us, l=english
record_meaning: one response = store page details of one app (name, type, release date,
                price, genres, platforms, ...)
join_key: appid (joins to: appreviews, app list)
first_retrieved: 2026-10-03T11:38:18Z
known_issues: |
  - Rate limit of about 200 requests per 5 minutes per IP; the script throttles
    (REQUEST_DELAY_SECONDS) and backs off on 429/5xx.
  - Some appids return "success": false (no store page); these are saved and reported as "unusable".
  - Some ids are not games (type is not "game").
  - release_date is free text (sometimes just "Coming soon").
  - Text fields contain HTML remnants.
  - Fields such as Metacritic score are mostly missing.
  - A 403 from the store endpoint can mean the IP was temporarily blocked.
```

## 3. Steam store review summary

```
source_name: Steam Store - review summary
provider: Valve Corporation (Steam Store, undocumented endpoint)
url: https://store.steampowered.com/appreviews/<appid>?json=1&num_per_page=0
access_method: HTTP/JSON, no key required
licence: none (store endpoints; no separate terms page - treated like card 1)
terms_notes: as card 1 (Steam Web API Terms of Use). Raw data is not committed.
update_cadence: continuously (review counts change over time)
coverage: one request per sampled appid, language=all, purchase_type=all;
          num_per_page=0 returns only the summary (query_summary)
record_meaning: one response = review summary of one app (positive / negative / total
                reviews, review score and description)
join_key: appid (joins to: appdetails, app list)
first_retrieved: 2026-10-03T11:38:18Z
known_issues: |
  - The endpoint is undocumented, so its structure may change without notice; the script
    reports responses without "success" or "query_summary" as unusable.
  - Review counts are a snapshot; repeated runs are needed to see change over time.
```

---

## How often we ask (M5)

The pipeline is scheduled every 6 hours (`ops/crontab.txt`), but each source is asked about each app **at most once per UTC day**: a run fetches only the panel apps that have no landed response for that day yet, so normally only the first run of the day sends store requests and the other three send none. The app list is requested once a day, and only for the apps modified since the last complete list minus 48 h (`if_modified_since`). Requests stay throttled (`REQUEST_DELAY_SECONDS = 1.6`, under the ~200 requests / 5 min store limit) and capped (`MAX_APPS_PER_RUN`). This matches the sources' cadence (store pages and review counts change daily; the catalogue continuously) — this is allowed by the Steam Web API terms (card 1): at most ~2 app-list requests a day, far below the 100,000 calls/day limit; the store endpoints get at most one request per panel app per day, throttled.

**Memory of the sources:** the store page and review endpoints return only the current state — a UTC day without a successful run cannot be fetched later. The app list returns the current state of every app for any `if_modified_since`, so it can always catch up. Details: [docs/pipeline.md](pipeline.md), section 2.
