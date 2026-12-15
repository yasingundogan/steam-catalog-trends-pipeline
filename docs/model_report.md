# Model Report — Steam Catalog Trends: tomorrow's new reviews per game

> **Before the m7 tag (delete this box when done).** Every block between `<!-- card:… -->` markers is
> **written by `src/train_model.py`** from the model card on each run; do not edit them by hand. They fill in on the
> first pipeline run that has at least 11 target days (the scheduled machine has them; the repository's own M1 raw
> data has one day, so a clone without the team's raw zip stops at `train_model.py` with that message).
> On the scheduled machine, on the day you tag:
> 1. `python src/run_pipeline.py --skip-ingest` → the blocks, `models/next_day_reviews.json` and `.joblib` are rewritten.
> 2. `python src/validate_training.py --prove-stops` → paste its output into section 2 (the drill block).
> 3. Read the generated numbers and write the four sentences marked **✎** (sections 6, 7, 8 and 11). They may only
>    repeat numbers that are in the card.
> 4. Commit `docs/model_report.md` and both `models/` files together with the code, then tag.

Every number in this report is in [`models/next_day_reviews.json`](../models/next_day_reviews.json) (the model card),
written by `src/train_model.py` in the pipeline run the card names (`built_from_run_id`). Rules and grids are in
[`src/model_config.py`](../src/model_config.py).

## 1. The problem card

| Row | Answer |
|---|---|
| Unit | One **panel game × one UTC snapshot day *d*** (the target day). The panel is the 100 games sampled at M1 and fetched every day since 2026-11-30 (`docs/pipeline.md`). |
| Target | `target_new_reviews` = `total_reviews(d) − total_reviews(d−1)`: the reviews the game gains between its snapshots of *d−1* and *d*, as each day's run fetched them. Rules: the cleaned counts of the serving layer (`fact_game_snapshot.total_reviews` not NULL, i.e. trusted by cleaning, `ok` or `unusual_high`); the game is released by *d−2* (`is_released`) and has usable counts on *d*, *d−1* and *d−2*. It can be negative (Steam removes reviews). |
| Prediction time and horizon | When the snapshot of *d−1* has landed: the first scheduled run of *d−1* (12:07 UTC, 15:07 in Istanbul). Horizon: the next snapshot, **one day ahead**. |
| Known at that time | Every snapshot of the game up to *d−1* (its total reviews, so its daily increments), its age, its store page, and the calendar of *d* (weekday, US holiday, the winter window). **Not known:** *d*'s snapshot, whether a sale or a launch event starts on *d* (no source in the pipeline), anything Steam revises later. |
| Decision it serves | The team's check before the M8 figures: each day, a game whose new reviews are far from the forecast is looked at — a review bomb, a sale spike, or an ingestion problem for that one app (counts frozen or reset). The forecast sets what "far" means. |
| Cost of errors | Not symmetric. Forecasting too high on a quiet day, or too low on a busy one, makes a *missed* anomaly or a *false* look. A missed problem (a frozen feed, a bombed game) puts wrong numbers in the M8 report; a false alarm costs a minute of a person's time. So a missed anomaly is worse. We keep the forecast's error symmetric (MAE, below) and put the asymmetry in the alert threshold, which is set in reviews from the forecast's MAE. |
| Baselines to beat | Named before any model: (1) **game level** — the game's median daily new reviews on the training rows; (2) **persistence** — the same as yesterday; (3) **last-week mean** — the mean daily increase over the last ≤ 7 days. |

**Events.** The target is not rare, but most rows are zero (small games get no review on most days), and the rows are
not independent: one day's news moves every game. The independent occasions are the **target days** (generated
below), which is why the interval in section 9 resamples days.

## 2. The training table

`src/build_training.py` builds `train_game_day` from the serving layer (M6) as a pipeline step after
`validate_serving.py`, in one transaction (drop, recreate, insert, commit; a failure keeps the previous table), and
records the run in `training_build`. Grain, written in the `CREATE TABLE` comment of `sql/training_schema.sql`:
**one row per (game_key, target_day)**. Every feature is read from the snapshot of `date(target_day, '-1 day')` —
the calendar day, joined on the date, never the previous row — and the row records `feature_day` (*d−1*), `lag_day`
(*d−2*) and `window_start_day` (oldest snapshot in [*d−8*, *d−2*]). No statistic over rows is computed in this step.
No value is formatted into SQL (the only parameter, the window length, is bound).

<!-- card:training -->
*(written by `train_model.py` on the first run with enough days)*
<!-- /card:training -->

STOP checks — `src/validate_training.py`, its own pipeline step right after the build. Each re-derives the answer
in Python from `fact_game_snapshot`, independently of the build's SQL:

| Check | What it compares | Level |
|---|---|---|
| every target row is a valid unit | each (game, *d*) has usable counts on *d*, *d−1*, *d−2* in the fact table and was released by *d−2*; the date key is *d*'s | STOP |
| every feature from the time it claims | `feature_day = d−1`, `lag_day = d−2`, window inside [*d−8*, *d−2*] and `window_days` equal to its length; target, lag-1, total and age equal the fact table's values on those days; calendar columns equal `dim_date` | STOP |
| one row per unit | no (game_key, target_day) twice | STOP |
| every eligible unit present | every eligible game-day of the fact table is in the table | STOP |
| build record matches the table | one `training_build` row with the table's row count | STOP |
| enough days for `train_model.py` | ≥ 11 target days (7 test + 3 fit + 1 origin) | WARN |

**Failure drill.** `TRAINING_DRILL=lag_over_rows` makes the build take "yesterday" from the previous **row**
(`LAG()` over the game's snapshots) instead of the calendar. Across a gap — the M1 day 2026-10-03 followed by
2026-11-30, or any day the schedule missed — the feature then comes from weeks before the target.
`TRAINING_DRILL=phantom_target` adds one row for a day on which the game has no snapshot.
`python src/validate_training.py --prove-stops` runs the whole pipeline on a temporary copy for each drill:

```
✎ paste the output of: python src/validate_training.py --prove-stops
```

(On a test copy both drills stopped the pipeline: `lag_over_rows` with `STOP every feature from the time it claims
… whose feature_day / lag_day / window is not the calendar day it should be` and the runner's
`PIPELINE FAILED at src/validate_training.py (exit 1)`, exit code 1.)

## 3. Leakage audit

| Feature | Comes from (table, column) | Becomes known at | Known by the prediction time? | Fitted on |
|---|---|---|---|---|
| `lag1_anom` = lag-1 increase − game level | `fact_game_snapshot.total_reviews` on *d−1* and *d−2* (`lag1_new_reviews`); level below | the snapshot of *d−1* (12:07 UTC *d−1*) | **Yes** | level: training rows |
| `mean7_anom` = last-week mean − game level | `total_reviews` on *d−1* and `window_start_day` (≤ *d−2*) (`mean7_new_reviews`) | the snapshot of *d−1* | **Yes** | level: training rows |
| `log_level` = log(1 + game level) | the game's **median** target on the training rows | after the last training day | **Yes**: every training day is before every test day; inside a development origin it is refitted on that origin's fit days only | training rows |
| `log_total_reviews` | `total_reviews` on *d−1* | the snapshot of *d−1* | **Yes** | not fitted |
| `log_age_days` | `fact_game_snapshot.age_days` on *d−1* = *d−1* − `dim_game.release_date` | the snapshot of *d−1* | **Almost**: the release date is the *latest* store page's (`dim_game` is type 1, design.md §3); a game re-dated after *d−1* would get a corrected age for past days. NULL without a full date | imputer median: training rows |
| `target_is_weekend`, `target_is_holiday`, `target_in_winter_window` | `dim_date` of *d* (weekday, US federal holidays, 20 Dec–2 Jan) | years ahead (a calendar) | **Yes** | not fitted |
| *(row selection)* `is_released` by *d−2* | `fact_game_snapshot.is_released` (from `dim_game.coming_soon`, `release_date`) | the snapshot of *d−2* | **Almost**: computed from the latest store page (type 1), same caveat as the age | not fitted |
| *(row selection)* usable counts | `review_counts_flag` via the serving layer (`total_reviews` NULL if untrusted) | each snapshot | **Almost**: `clean.py`'s outlier fence (`unusual_high`) is computed over all snapshots, test days included — but both `ok` and `unusual_high` are kept, so the fence never removes a row; only rule-based problems (negative, inconsistent counts) do | not fitted (rule) |

Every **statistic** used to build a feature, the target or the forecast:

| Statistic | Where it is fitted |
|---|---|
| game level (median per game) and its fallback (overall median, for a game with no training rows) | training rows (`LevelAnomalyModel.fit`); inside each development origin, that origin's fit days |
| `SimpleImputer(median)` for `log_age_days` | training rows (inside the Pipeline) |
| `StandardScaler` means and standard deviations | training rows (inside the Pipeline) |
| ridge / Huber coefficients | training rows (inside the Pipeline) |
| guard ranges (min/max of `lag1_new_reviews`, `mean7_new_reviews`) | training rows |
| loss, penalty, feature set | rolling origins on the training days (section 5) |
| which baseline is "best" (for section 9) | nested rolling origins on the training days, never the test days |
| the target itself | no statistic: a difference of two counts of one game |

**Arrival.** Review counts arrive once a day and are never re-fetched: each day's file is what the run of that day saw,
and the feature uses the value stored for *d−1*. Steam revises counts later (removed reviews, off-topic filtering);
the revision shows up in a later day's increment, never backwards — so the table holds what had arrived, not what is
true now. One **Almost**: if two files exist for the same app and UTC day (a manual re-run), `load.py` keeps the
later retrieval, which may be later than 12:07 UTC; the scheduled runs fetch an app only once per day.

**Features removed, and why.**

| Removed | Why |
|---|---|
| `recommendations_total`, `metacritic_score` (app_detail) | taken from the *latest* store page: known now, not at *d−1* — a leak |
| `discount_percent` (app_detail) | the latest page's discount, a one-day picture (M3 §8): today's sale, not *d*'s — a leak; a daily price history would make it usable (section 11) |
| price, `is_free`, genres, platforms (dim_game) | constant per game in a type-1 dimension, so the game level already absorbs them; and the latest page, not the page at *d−1* |
| `share_pct`, `review_score` on *d−1* | the positive share describes how good reviews are, not how many arrive; kept out to keep the model small (it would be known in time) |
| a per-game **mean over all rows** as the level | the Week 11 starter's leak (a statistic fitted on test rows); replaced by the training-rows median |
| `total_reviews(d)` or any column of *d*'s snapshot | the target's own day |

## 4. Baselines and evaluation design

- **Baselines** (fitted on training rows only, scored with the same metric in the same tables): game level, persistence,
  last-week mean (section 1). Only the game level is fitted; the other two read the row's own history.
- **Split: by time.** The card is a forecast of tomorrow from the past, so the last **7 target days** are the final test
  set (a full week: every weekday once) and every earlier day is training. Never shuffled. The panel is the same 100
  games on both sides, which matches use (the pipeline forecasts the same panel).
- **Development scheme: rolling origins** on the training days only: each of the last 4 training days is predicted by
  a model fitted on all days before it (expanding window, ≥ 3 fit days). Used for every choice: loss, penalty,
  feature set, and which baseline is the best.
- **Final test set**: looked at once, after every choice was fixed; its dates are in the card (`test_window`) and in
  the block below.
- **Metric: MAE** in reviews per game-day, chosen before the model. The decision compares a game's new reviews with
  the forecast *in reviews*; MAE is that error, in that unit, and it is not dominated by the three games with hundreds
  of reviews a day the way RMSE would be. Because the metric is MAE, the level is a **median**, not a mean.

## 5. Models and tuning

One model, `LevelAnomalyModel` (`src/model_lib.py`), saved as one object:
**forecast = game level + Pipeline(SimpleImputer(median) → StandardScaler → Ridge | HuberRegressor)** fitted on the
**anomaly** (target − game level). The regression's zero is the level baseline, so each coefficient is an adjustment
to it. The level, the imputer, the scaler, the regression and the guard ranges are all fitted inside `fit`, on the
rows passed to it.

Settings, all chosen on the training days by the rolling origins of section 4 (lowest mean MAE; ties to the first in
the grid):

| Setting | Grid |
|---|---|
| loss | `ridge` (squared, Week 11) · `huber` (robust, ε = 1.35) |
| penalty α | ridge 0.01 … 10,000 (7 values) · huber 0.0001 … 100 (4 values) |
| feature set | `history` (lag1_anom, mean7_anom) · `history+context` (+ log_level, log_total_reviews, log_age_days, three calendar flags) |

**Guard** (recommended, used): when `lag1_new_reviews` or `mean7_new_reviews` is outside its training range, the
forecast is the game level; the number of test rows that fell back is in the card. The reported model *is* the guarded
one; the unguarded score is shown beside it, and the interval in section 9 is the guarded model's.

**Nested.** The rolling-origin results in section 8 are nested: inside each development origin the setting is chosen
again, by up to 3 inner origins on that origin's fit days only.

<!-- card:tuning -->
*(written by `train_model.py` on the first run with enough days)*
<!-- /card:tuning -->

## 6. Diagnosis

<!-- card:diagnosis -->
*(written by `train_model.py` on the first run with enough days)*
<!-- /card:diagnosis -->

The rules the generated line applies, in this order (Week 11, Segment 2): **too little information** if the ceiling
(section 7) is above 0.95 of the level baseline's error; **too much variance** if the model's error relative to the level
baseline is below 0.85 × that ratio on the test days (it beats the level far more on its own rows than on new days —
the days themselves differ, so raw training vs test errors are read against the baseline's) or a coefficient changes
sign between development origins; **a few rows decide everything** if a coefficient
moves by more than half without the game with the highest level; otherwise none of the three.

✎ *One paragraph: name the diagnosis, with the evidence above (which number shows it), and the remedy the model already
has or would need (penalty → variance; Huber → a few rows; more data → too little information).*

## 7. The ceiling

The target has a time order and a per-game level, so we estimate φ: how much of today's deviation from the game's
level carries over from yesterday's, on the training rows (levels from the training rows). Under the lecture's
assumptions the best possible error relative to the level baseline is √(1 − φ²). The three games with hundreds of
reviews a day can dominate φ, so it is reported with and without the game with the highest level. `r` of each
history feature with the anomaly is the second estimate (a linear model on the strongest one alone cannot beat
√(1 − r²) of the baseline's error).

<!-- card:ceiling -->
*(written by `train_model.py` on the first run with enough days)*
<!-- /card:ceiling -->

✎ *One or two sentences reading the results against the ceiling: which φ describes the period the model will face, and
whether the gap left is worth a model at all.*

## 8. Results

<!-- card:results -->
*(written by `train_model.py` on the first run with enough days)*
<!-- /card:results -->

✎ *One sentence: the model against the best baseline, read with section 9.*

## 9. Uncertainty

Paired comparison of the model with the best baseline (chosen on the training days): the difference of their MAE on
the same test rows, with a 95 % interval from a bootstrap that resamples **whole test days**
(`model_lib.paired_bootstrap`, 10,000 resamples, seed 10). Days, not rows, because one day's news (a sale, a holiday,
a Steam outage) moves every game at once: rows of one day are not independent, days are. With 7 test days the
interval is wide; that is the honest size of this test set.

<!-- card:uncertainty -->
*(written by `train_model.py` on the first run with enough days)*
<!-- /card:uncertainty -->

## 10. The model card

[`models/next_day_reviews.json`](../models/next_day_reviews.json), next to the fitted object
`models/next_day_reviews.joblib` (load it with `src/model_lib.py` on the path). Written by `train_model.py` on every
run that changes the training table or the model code. Key fields:

<!-- card:card -->
*(written by `train_model.py` on the first run with enough days)*
<!-- /card:card -->

The card also holds every development score, the nested origins, every coefficient, the fitted statistics, φ and the
package versions. `built_from_run_id` is the run whose `build_training.py` step built the table; that run's
`build_training.py` and `train_model.py` steps are in `data/pipeline_log.db`.

## 11. What would change the answer

| Change | Why it could help | What we would do first |
|---|---|---|
| **More days** | 7 test days make a wide interval; φ and the penalty are estimated from a few weeks | keep the schedule running; the step retrains on every new day, and at M8 the test week is a later one |
| **Sales and events as data** | the largest daily jumps on Steam come with sales (Winter Sale from late December) and launches; the model has no feature for them | a dated `data/mappings/steam_events.csv` into `dim_date.domain_period` (design.md §8), then an `in_sale` flag for *d* |
| **A daily price history** | a discount on *d* is the most plausible cause of a spike; today only the latest page's discount exists | a type 2 / daily price fact from the stored store pages (design.md §3, the M7 trigger) |
| **A bigger panel** | 100 games, most with no review on most days; three games carry most of the signal | raise `MAX_APPS` for new panel members (the current panel stays) |
| **A different question** | if a game-day's count is mostly zero, "will it get any review tomorrow?" (classification, recall at a fixed alert rate) may serve the check better than a count | try it on the same table, same split |

✎ *One sentence: which of these we would do first, given the results above.*
