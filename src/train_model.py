"""Train and evaluate the M7 model from the training table; write the model and its card.

Runs last in run_pipeline.py (after validate_training.py and validate.py):

    python src/train_model.py                    # trains if the training table or the code changed
    python src/train_model.py --force            # trains even if nothing changed
    python src/train_model.py --run-id 1a2b3c4d  # the runner passes its run_id

What it does, in this order (docs/model_report.md explains every choice):
1. Reads train_game_day (read-only) and the training_build row: built_from_run_id
   is the run that built the table; a table built by hand (no run id) is refused.
2. Splits by time: the last TEST_DAYS target days are the final test set.
3. On the TRAINING days only: chooses the loss, the penalty and the feature set by
   rolling origins (model_lib.choose); fits the baselines and the model on every
   training row; computes phi and the ceiling; fits the diagnosis refits; and
   reports nested rolling-origin results (the setting re-chosen inside each origin).
4. Evaluates the model and every baseline ONCE on the test days, and the paired
   bootstrap of the difference model - best baseline over test days. The best
   baseline is the one with the lowest rolling-origin MAE on the training days.
5. Writes models/<name>.joblib and models/<name>.json (the card), and rewrites the
   generated blocks of docs/model_report.md from the card (<!-- card:... --> markers),
   so every number in the report equals the card.

Retraining: the pipeline runs every 6 h but the table gains one snapshot day per day.
The card stores the sha256 of the training table and of the model code; when both
are unchanged the step says so and exits 0 without refitting (--force refits).

Reproducible: no clock and no unseeded randomness; ridge and huber are deterministic,
the bootstrap is seeded (model_config.BOOTSTRAP_SEED). Exit 0 / 1.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import traceback
from pathlib import Path

import numpy as np
import pandas as pd

import model_config as cfg
import model_lib as ml
from db import DB_PATH, REPO_ROOT, add_run_time_argument, connect, format_run_time, now_run_time

MODELS_DIR = REPO_ROOT / "models"
REPORT_PATH = REPO_ROOT / "docs" / "model_report.md"
README_PATH = REPO_ROOT / "README.md"
CODE_FILES = ("src/model_config.py", "src/model_lib.py", "src/train_model.py")

ROWS_SQL = "SELECT * FROM train_game_day ORDER BY target_day, game_key"
BUILD_SQL = "SELECT built_by_run_id, run_time, row_count, first_target_day, last_target_day, sha256, drill " \
            "FROM training_build"


class TrainError(Exception):
    """A reason not to write a model or a card."""


def r3(x) -> float:
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), 3) + 0.0


def code_sha256() -> str:
    digest = hashlib.sha256()
    for name in CODE_FILES:
        digest.update((REPO_ROOT / name).read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def load(db_path: Path) -> tuple:
    con = connect(db_path, readonly=True)
    try:
        rows = pd.read_sql_query(ROWS_SQL, con)
        build = con.execute(BUILD_SQL).fetchall()
    finally:
        con.close()
    if len(build) != 1:
        raise TrainError(f"training_build has {len(build)} rows - run python src/build_training.py")
    keys = ("built_by_run_id", "run_time", "row_count", "first_target_day", "last_target_day", "sha256", "drill")
    return rows, dict(zip(keys, build[0]))


def corr(a, b) -> float:
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    if len(a) < 3 or a.std() == 0 or b.std() == 0:
        return float("nan")
    return float(np.corrcoef(a, b)[0, 1])


# ------------------------------------------------------------------ the work
def train(rows: pd.DataFrame, build: dict) -> tuple:
    days = sorted(rows["target_day"].unique())
    need = cfg.TEST_DAYS + cfg.MIN_FIT_DAYS + 1
    if len(days) < need:
        raise TrainError(f"{len(days)} target days in train_game_day; need >= {need} "
                         f"({cfg.TEST_DAYS} test + {cfg.MIN_FIT_DAYS} fit + 1 development origin). "
                         "The schedule adds one per day.")
    test_days = days[-cfg.TEST_DAYS:]
    train_rows = rows[rows["target_day"] < test_days[0]].reset_index(drop=True)
    test_rows = rows[rows["target_day"] >= test_days[0]].reset_index(drop=True)
    y_train, y_test = train_rows[cfg.TARGET].to_numpy(float), test_rows[cfg.TARGET].to_numpy(float)

    # --- 3. everything below until "4." uses training rows only
    setting, dev_scores, dev_origins = ml.choose(train_rows, cfg.DEV_ORIGINS, cfg.MIN_FIT_DAYS)
    model = ml.LevelAnomalyModel(**setting, guard=True).fit(train_rows)

    # nested rolling origins: the setting re-chosen inside each origin, on the days before it
    nested, nested_err = [], {name: [] for name in ("model",) + ml.BASELINES}
    for origin, fit, check in ml.rolling_origins(train_rows, cfg.DEV_ORIGINS, cfg.MIN_FIT_DAYS):
        try:
            inner, _, inner_origins = ml.choose(fit, cfg.INNER_ORIGINS, cfg.INNER_MIN_FIT_DAYS)
        except ValueError:
            continue
        m = ml.LevelAnomalyModel(**inner).fit(fit)
        errs = {"model": ml.mae(check[cfg.TARGET], m.predict(check))}
        for name, pred in ml.baseline_predictions(fit, check).items():
            errs[name] = ml.mae(check[cfg.TARGET], pred)
        for k, v in errs.items():
            nested_err[k].append(v)
        nested.append({"origin": origin, "fit_days": [fit["target_day"].min(), fit["target_day"].max()],
                       "chosen": ml.setting_key(inner), "inner_origins": inner_origins,
                       "mae": {k: r3(v) for k, v in errs.items()}})
    if not nested:
        raise TrainError("no nested origin could choose a setting: too few training days")
    rolling = {k: r3(np.mean(v)) for k, v in nested_err.items()}
    best_baseline = min(ml.BASELINES, key=lambda b: rolling[b])

    # diagnosis refits (training rows only, final setting fixed)
    coef_by_origin = {}
    for origin, fit, _ in ml.rolling_origins(train_rows, cfg.DEV_ORIGINS, cfg.MIN_FIT_DAYS):
        coef_by_origin[origin] = {k: r3(v) for k, v in
                                  ml.LevelAnomalyModel(**setting).fit(fit).coefficients().items()}
    level, fallback = ml.game_level(train_rows)
    top_game = int(level.idxmax())
    without_top = ml.LevelAnomalyModel(**setting).fit(train_rows[train_rows["game_key"] != top_game])
    anomaly = y_train - ml.level_of(train_rows, level, fallback)
    cut = np.quantile(np.abs(anomaly), 0.99)
    without_extreme = ml.LevelAnomalyModel(**setting).fit(train_rows[np.abs(anomaly) <= cut])

    # ceiling: phi of the anomaly from day to day, on training rows
    yesterday = train_rows["lag1_new_reviews"].to_numpy(float) - ml.level_of(train_rows, level, fallback)
    week = train_rows["mean7_new_reviews"].to_numpy(float) - ml.level_of(train_rows, level, fallback)
    keep = (train_rows["game_key"] != top_game).to_numpy()
    phi, phi_wo = corr(anomaly, yesterday), corr(anomaly[keep], yesterday[keep])
    r_feat = {"lag1_anom": corr(anomaly, yesterday), "mean7_anom": corr(anomaly, week)}
    strongest = max(r_feat, key=lambda k: abs(r_feat[k]) if not np.isnan(r_feat[k]) else -1)

    # training errors
    train_pred = {"model": model.predict(train_rows)}
    train_pred.update(ml.baseline_predictions(train_rows, train_rows))
    train_mae = {k: r3(ml.mae(y_train, p)) for k, p in train_pred.items()}

    # --- 4. the final test, once
    test_pred = {"model": model.predict(test_rows),
                 "model_unguarded": model.predict(test_rows, guard=False)}
    test_pred.update(ml.baseline_predictions(train_rows, test_rows))
    test_mae = {k: r3(ml.mae(y_test, p)) for k, p in test_pred.items()}
    fell_back = int(model.outside_range(test_rows).sum())
    err = {k: np.abs(y_test - p) for k, p in test_pred.items()}
    boot = {}
    for b in ml.BASELINES:
        d, lo, hi = ml.paired_bootstrap(test_rows, err["model"], err[b], cfg.BOOTSTRAP_UNIT,
                                        cfg.BOOTSTRAP_N, cfg.BOOTSTRAP_SEED)
        boot[b] = {"difference": r3(d), "low": r3(lo), "high": r3(hi)}
    d_u, lo_u, hi_u = ml.paired_bootstrap(test_rows, err["model_unguarded"], err[best_baseline],
                                          cfg.BOOTSTRAP_UNIT, cfg.BOOTSTRAP_N, cfg.BOOTSTRAP_SEED)

    games_test_only = sorted(set(test_rows["game_key"]) - set(train_rows["game_key"]))
    info = {
        "days": days, "test_days": test_days, "train_rows": train_rows, "test_rows": test_rows,
        "setting": setting, "dev_scores": dev_scores, "dev_origins": dev_origins, "nested": nested,
        "rolling": rolling, "best_baseline": best_baseline, "coef_by_origin": coef_by_origin,
        "coef": {k: r3(v) for k, v in model.coefficients().items()},
        "coef_without_top_game": {k: r3(v) for k, v in without_top.coefficients().items()},
        "coef_without_extreme": {k: r3(v) for k, v in without_extreme.coefficients().items()},
        "top_game": top_game, "top_game_level": r3(level.max()), "extreme_cut": r3(cut),
        "phi": phi, "phi_wo": phi_wo, "r_feat": r_feat, "strongest": strongest,
        "train_mae": train_mae, "test_mae": test_mae, "fell_back": fell_back, "boot": boot,
        "boot_unguarded": {"difference": r3(d_u), "low": r3(lo_u), "high": r3(hi_u)},
        "games_test_only": games_test_only, "level_n_games": int(level.size), "fallback": r3(fallback),
        "imputer_age_median": r3(model.pipeline_.named_steps["impute"].statistics_[
            model.feature_names_.index("log_age_days")]) if "log_age_days" in model.feature_names_ else None,
        "ranges": {k: [r3(a), r3(b)] for k, (a, b) in model.ranges_.items()},
    }
    return model, info


def ceiling_of(phi) -> float:
    return None if phi is None or np.isnan(phi) else r3(np.sqrt(1 - phi ** 2))


def variance_gap(train_ratio, test_ratio) -> bool:
    return train_ratio is not None and test_ratio is not None and train_ratio < 0.85 * test_ratio


def diagnosis_evidence(info: dict) -> list:
    """Facts for the diagnosis paragraph, by the rules in docs/model_report.md section 6."""
    ev = []
    tr, te = info["train_mae"]["model"], info["test_mae"]["model"]
    ltr, lte = info["train_mae"]["game_level"], info["test_mae"]["game_level"]
    # The days themselves differ (a busy test week raises every error), so the model's own gap is read
    # against the level baseline's: variance shows as a model that beats the level far more on the rows
    # it was fitted on than on the test days.
    a, b = (r3(tr / ltr) if ltr else None), (r3(te / lte) if lte else None)
    ev.append(f"model / level baseline MAE: training {tr} / {ltr} = {a}, test {te} / {lte} = {b}"
              + (" (much better on its own rows than on the test days: variance)" if variance_gap(a, b)
                 else " (no large gap)"))
    signs = {}
    for coefs in info["coef_by_origin"].values():
        for f, c in coefs.items():
            signs.setdefault(f, set()).add(np.sign(c))
    flipped = sorted(f for f, s in signs.items() if len(s - {0}) > 1)
    ev.append(f"coefficients that change sign between development origins: {', '.join(flipped) or 'none'}")
    moved = []
    for f, c in info["coef"].items():
        c2 = info["coef_without_top_game"].get(f)
        if c2 is not None and abs(c2 - c) > 0.5 * max(abs(c), 1e-9) and abs(c2 - c) > 0.05:
            moved.append(f"{f} {c} -> {c2}")
    ev.append(f"coefficients that move by > 50 % without the top game ({info['top_game']}): "
              f"{'; '.join(moved) or 'none'}")
    ceil = ceiling_of(info["phi"])
    if ceil is not None:
        ev.append(f"ceiling sqrt(1 - phi^2) = {ceil}"
                  + (" (low ceiling: little information in the history)" if ceil > 0.95 else ""))
    return ev


def suggested_diagnosis(info: dict) -> str:
    """The fixed rules of docs/model_report.md section 6, in order; the report reads them."""
    ceil = ceiling_of(info["phi"])
    ev = diagnosis_evidence(info)
    if ceil is not None and ceil > 0.95:
        return "too little information (ceiling > 0.95 of the level baseline's error)"
    if "variance" in ev[0] or not ev[1].endswith("none"):
        return ("too much variance (the model gains far more over the level on its training rows than on the "
                "test days, or coefficients change sign between origins)")
    if not ev[2].endswith("none"):
        return "a few rows decide everything (coefficients move without the top game)"
    return "none of the three by these rules"


def reading(info: dict, best: str) -> dict:
    """Sentences that read the results against the ceiling and the interval, from the numbers only."""
    m = info["test_mae"]
    ceil = ceiling_of(info["phi"])
    allowed = None if ceil is None else r3(1 - ceil)
    achieved = r3(1 - m["model"] / m["game_level"]) if m["game_level"] else None
    b = info["boot"][best]
    if b["low"] <= 0 <= b["high"]:
        verdict = (f"the interval of model - {best} contains 0: on these {len(info['test_days'])} test days the "
                   f"difference is not established")
    elif b["high"] < 0:
        verdict = f"the model's error is lower than {best}'s, and the interval excludes 0"
    else:
        verdict = f"{best} has the lower error, and the interval excludes 0: the baseline wins"
    return {"allowed_improvement_vs_level": allowed, "achieved_improvement_vs_level": achieved,
            "sentence": f"The ceiling allowed at most {allowed} (a fraction of the level baseline's error) to be "
                        f"removed by any model using the target's own history; the model removed {achieved} on "
                        f"the test days. Against the best baseline ({best}): {verdict}."}


def make_card(model, info: dict, build: dict, run_id, code_sha: str) -> dict:
    s = info["setting"]
    best = info["best_baseline"]
    b = info["boot"][best]
    phi = info["phi"]
    return {
        "name": cfg.MODEL_NAME,
        "target": "target_new_reviews = total_reviews(d) - total_reviews(d-1): the reviews a panel game gains "
                  "between its UTC snapshots of d-1 and d, as each day's run fetched them (cleaned counts; "
                  "games released by d-2 with usable counts on d, d-1 and d-2)",
        "unit": "one row = " + cfg.UNIT,
        "prediction_time": "when the snapshot of d-1 has landed (first pipeline run of d-1, normally 00:07 UTC, later if that run was missed); "
                           "horizon: the next snapshot, one day ahead",
        "built_from_run_id": build["built_by_run_id"],
        "trained_in_run_id": run_id,
        "training_table": {"rows": int(len(info["train_rows"]) + len(info["test_rows"])),
                           "sha256": build["sha256"], "built_run_time": build["run_time"]},
        "code_sha256": code_sha,
        "training_window": [info["days"][0], max(d for d in info["days"] if d < info["test_days"][0])],
        "training_rows": int(len(info["train_rows"])),
        "training_entities": f"{info['train_rows']['game_key'].nunique()} panel games",
        "test_window": [info["test_days"][0], info["test_days"][-1]],
        "test_rows": int(len(info["test_rows"])),
        "test_entities": f"{info['test_rows']['game_key'].nunique()} panel games "
                         f"({len(info['games_test_only'])} not in the training rows)",
        "features": list(cfg.FEATURE_SETS[s["features"]]),
        "model": f"LevelAnomalyModel: forecast = game level (per-game training median) + Pipeline(SimpleImputer"
                 f"(median) -> StandardScaler -> {'Ridge' if s['loss'] == 'ridge' else 'HuberRegressor'}) on "
                 f"the anomaly target - level; guard on",
        "settings": {"loss": s["loss"], "alpha": s["alpha"], "features": s["features"],
                     **({"epsilon": cfg.HUBER_EPSILON} if s["loss"] == "huber" else {})},
        "settings_chosen_by": f"lowest mean MAE over {len(info['dev_origins'])} rolling origins on the training "
                              f"days ({', '.join(info['dev_origins'])}), each predicted by a model fitted on the "
                              f"days before it; grid: {len(info['dev_scores'])} settings (loss x alpha x feature "
                              f"set, model_config.py); ties go to the first in the grid",
        "development_scores": {k: r3(v) for k, v in info["dev_scores"].items()},
        "baselines": {k: ml.BASELINE_TEXT[k] for k in ml.BASELINES},
        "best_baseline": best,
        "best_baseline_chosen_by": "lowest nested rolling-origin MAE on the training days (not the test days)",
        "metrics": {"metric": cfg.METRIC, "unit": "reviews per game-day", "set": "final test",
                    "model": info["test_mae"]["model"],
                    **{k: info["test_mae"][k] for k in ml.BASELINES},
                    "model_unguarded": info["test_mae"]["model_unguarded"]},
        "training_metrics": {"metric": cfg.METRIC, **info["train_mae"]},
        "rolling_origin_metrics": {"metric": cfg.METRIC, "nested": True, "mean_over_origins": info["rolling"],
                                   "origins": info["nested"]},
        "uncertainty": f"model - {best}, paired bootstrap over the {len(info['test_days'])} test days "
                       f"({cfg.BOOTSTRAP_N:,} resamples, seed {cfg.BOOTSTRAP_SEED}): "
                       f"{b['difference']} [{b['low']}, {b['high']}]",
        "uncertainty_detail": {"unit_resampled": cfg.BOOTSTRAP_UNIT, "n": cfg.BOOTSTRAP_N,
                               "seed": cfg.BOOTSTRAP_SEED, "guarded_model_vs": info["boot"],
                               "unguarded_model_vs_best_baseline": info["boot_unguarded"]},
        "guard": f"fall back to the game level when {' or '.join(cfg.GUARD_FEATURES)} is outside its training "
                 f"range; {info['fell_back']} of {len(info['test_rows'])} test rows fell back",
        "guard_ranges": info["ranges"],
        "fitted_statistics": {
            "game_level": f"per-game median of the target over the training rows ({info['level_n_games']} games)",
            "level_fallback": f"overall training median {info['fallback']} (games without training rows)",
            "imputer_median_log_age_days": info["imputer_age_median"],
            "scaler_and_regression": "fitted on the training rows",
            "guard_ranges": "min / max over the training rows",
        },
        "coefficients_standardised": info["coef"],
        "diagnosis": {
            "coefficients_by_origin": info["coef_by_origin"],
            "coefficients_without_top_game": info["coef_without_top_game"],
            "top_game_key": info["top_game"], "top_game_level": info["top_game_level"],
            "coefficients_without_top_1pct_anomalies": info["coef_without_extreme"],
            "top_1pct_cut": info["extreme_cut"],
            "evidence": diagnosis_evidence(info),
            "suggested_by_rules": suggested_diagnosis(info),
        },
        "ceiling": {
            "phi": r3(phi), "ceiling_vs_level": ceiling_of(phi),
            "phi_without_top_game": r3(info["phi_wo"]), "ceiling_without_top_game": ceiling_of(info["phi_wo"]),
            "feature_r_with_anomaly": {k: r3(v) for k, v in info["r_feat"].items()},
            "strongest_feature": info["strongest"],
            "computed_on": "training rows; anomaly = target - game level (training median)",
            "model_vs_level_test": r3(info["test_mae"]["model"] / info["test_mae"]["game_level"])
            if info["test_mae"]["game_level"] else None,
            **reading(info, best),
        },
        "known_limits": [
            "Trained on the released games of the panel sampled at M1: games outside it (other genres, much larger audiences) "
            "are new entities and their errors were never measured.",
            f"The test window is {len(info['test_days'])} days ({info['test_days'][0]} .. {info['test_days'][-1]}); Steam's seasonal sales (Winter Sale "
            "from late December, Summer Sale) and launch weeks are not in the training days, and the model "
            "has no feature for a sale.",
            "Daily review counts are as fetched each day; a later revision by Steam (removed reviews, "
            "off-topic filtering) shows up as an unexpected change, never corrected backwards.",
            "dim_game is type 1: release date and coming_soon are the latest store page's, so a re-dated game "
            "could change which past days count as released.",
            "A snapshot day missed by the schedule removes that day's row and the next day's, for every game.",
        ],
        "versions": {"python": sys.version.split()[0], "numpy": np.__version__, "pandas": pd.__version__,
                     "scikit-learn": __import__("sklearn").__version__},
        "randomness": f"none in the model; bootstrap seed {cfg.BOOTSTRAP_SEED}",
    }


# ------------------------------------------------------------------ report blocks
def md_table(header, rows) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join("" if v is None else str(v) for v in r) + " |" for r in rows]
    return "\n".join(out)


def report_blocks(card: dict) -> dict:
    m, tr, ro = card["metrics"], card["training_metrics"], card["rolling_origin_metrics"]["mean_over_origins"]
    best = card["best_baseline"]
    ub = card["uncertainty_detail"]
    names = ("model",) + ml.BASELINES
    label = {"model": f"model ({card['settings']['loss']}, alpha {card['settings']['alpha']:g}, "
                      f"{card['settings']['features']}, guarded)", **{b: f"baseline: {b}" for b in ml.BASELINES}}
    blocks = {}
    blocks["training"] = (
        f"Built by run `{card['built_from_run_id']}` (training table sha256 "
        f"`{card['training_table']['sha256'][:16]}`): **{card['training_table']['rows']:,} rows**, "
        f"target days **{card['training_window'][0]} .. {card['test_window'][1]}**; "
        f"training {card['training_rows']:,} rows ({card['training_window'][0]} .. {card['training_window'][1]}, "
        f"{card['training_entities']}), test {card['test_rows']:,} rows ({card['test_window'][0]} .. "
        f"{card['test_window'][1]}, {card['test_entities']}).")
    blocks["tuning"] = (
        f"Chosen: **{card['settings']}** — {card['settings_chosen_by']}.\n\n"
        + md_table(("setting", "mean development MAE"),
                   sorted(card["development_scores"].items(), key=lambda kv: kv[1]))
        + "\n\nNested rolling origins (the setting re-chosen inside each origin, on the days before it):\n\n"
        + md_table(("origin", "fit days", "setting chosen inside", "model MAE", "best baseline MAE"),
                   [(o["origin"], f"{o['fit_days'][0]} .. {o['fit_days'][1]}", o["chosen"], o["mae"]["model"],
                     o["mae"][best]) for o in card["rolling_origin_metrics"]["origins"]]))
    coef_rows = [(f, card["coefficients_standardised"][f],
                  *[card["diagnosis"]["coefficients_by_origin"][o].get(f) for o in card["diagnosis"]["coefficients_by_origin"]],
                  card["diagnosis"]["coefficients_without_top_game"].get(f),
                  card["diagnosis"]["coefficients_without_top_1pct_anomalies"].get(f))
                 for f in card["coefficients_standardised"]]
    blocks["diagnosis"] = (
        md_table((card["metrics"]["metric"], "training error", "test error"),
                 [(label[n], tr[n], m[n]) for n in names] + [("model without the guard", "", m["model_unguarded"])])
        + "\n\nCoefficients (standardised; final setting fitted on all training rows, on each origin's fit days, "
          f"without the top game `{card['diagnosis']['top_game_key']}`, and without the 1 % largest anomalies):\n\n"
        + md_table(("feature", "all training rows",
                    *[f"fit before {o}" for o in card["diagnosis"]["coefficients_by_origin"]],
                    "without top game", "without top 1 %"), coef_rows)
        + "\n\nEvidence (generated by `train_model.py`):\n\n"
        + "\n".join(f"- {e}" for e in card["diagnosis"]["evidence"])
        + f"\n\nBy the rules below: **{card['diagnosis']['suggested_by_rules']}**.")
    c = card["ceiling"]
    blocks["ceiling"] = md_table(("quantity (training rows)", "value"), [
        ("φ: correlation of today's anomaly with yesterday's", c["phi"]),
        ("ceiling √(1 − φ²): best possible error / level baseline's error", c["ceiling_vs_level"]),
        (f"φ without the top game ({card['diagnosis']['top_game_key']})", c["phi_without_top_game"]),
        ("ceiling without the top game", c["ceiling_without_top_game"]),
        *[(f"r of {k} with the anomaly", v) for k, v in c["feature_r_with_anomaly"].items()],
        ("model MAE / level-baseline MAE on the test days", c["model_vs_level_test"]),
        ("improvement over the level baseline the ceiling allowed (1 − ceiling)", c["allowed_improvement_vs_level"]),
        ("improvement over the level baseline the model achieved", c["achieved_improvement_vs_level"]),
    ]) + f"\n\n{c['sentence']}"
    blocks["results"] = (
        md_table(("forecast", f"{m['metric']} on the final test set ({card['test_window'][0]} .. "
                              f"{card['test_window'][1]})", "nested rolling-origin MAE (training days)"),
                 [(label[n], m[n], ro[n]) for n in names] + [("model without the guard", m["model_unguarded"], "")])
        + f"\n\nGuard: {card['guard']}. Best baseline (chosen on the training days): **{best}**.")
    blocks["uncertainty"] = (
        f"**{card['uncertainty']}** (negative = the model's error is lower).\n\n"
        + md_table(("model − …", "difference", "95 % interval"),
                   [(b, v["difference"], f"[{v['low']}, {v['high']}]") for b, v in ub["guarded_model_vs"].items()]
                   + [(f"{best} (model without the guard)", ub["unguarded_model_vs_best_baseline"]["difference"],
                       f"[{ub['unguarded_model_vs_best_baseline']['low']}, "
                       f"{ub['unguarded_model_vs_best_baseline']['high']}]")]))
    blocks["readme"] = (
        f"Key line (final test, {card['test_window'][0]} .. {card['test_window'][1]}, MAE in reviews per game-day): "
        f"**model {m['model']} vs best baseline ({best}) {m[best]}**; {card['uncertainty']}. "
        f"Model card: [`models/next_day_reviews.json`](models/next_day_reviews.json), "
        f"built from run `{card['built_from_run_id']}`.")
    blocks["card"] = md_table(("field", "value"), [
        ("built_from_run_id", f"`{card['built_from_run_id']}`"),
        ("training_window", " .. ".join(card["training_window"])),
        ("test_window", " .. ".join(card["test_window"])),
        ("features", ", ".join(card["features"])),
        ("settings", json.dumps(card["settings"])),
        ("metrics", json.dumps(card["metrics"])),
        ("uncertainty", card["uncertainty"]),
        ("guard", card["guard"]),
    ])
    return blocks


BLOCK_RE = re.compile(r"(<!-- card:(\w+) -->\n)(.*?)(\n<!-- /card:\2 -->)", re.S)


def update_report(path: Path, blocks: dict) -> list:
    text = path.read_text(encoding="utf-8")
    done = []

    def sub(mt):
        name = mt.group(2)
        if name not in blocks:
            return mt.group(0)
        done.append(name)
        return mt.group(1) + blocks[name] + mt.group(4)

    new = BLOCK_RE.sub(sub, text)
    if new != text:
        path.write_text(new, encoding="utf-8", newline="\n")
    return done


# ------------------------------------------------------------------ main
def run(args) -> int:
    started = time.perf_counter()
    card_path = args.models_dir / f"{cfg.MODEL_NAME}.json"
    model_path = args.models_dir / f"{cfg.MODEL_NAME}.joblib"
    try:
        rows, build = load(args.db)
        if build["drill"]:
            raise TrainError(f"the training table was built by drill {build['drill']!r} - not training on it")
        if not build["built_by_run_id"]:
            raise TrainError("the training table was built by hand (no run id) - build it through "
                             "python src/run_pipeline.py --skip-ingest, so the card can name the run")
        code_sha = code_sha256()
        if not args.force and card_path.is_file() and model_path.is_file():
            old = json.loads(card_path.read_text(encoding="utf-8"))
            if old.get("training_table", {}).get("sha256") == build["sha256"] and old.get("code_sha256") == code_sha:
                print(f"train_model.py - training table and model code unchanged since run "
                      f"{old.get('built_from_run_id')}: card and model kept ({card_path})")
                print("STATUS: COMPLETE (unchanged)")
                print(f"SUMMARY: rows_added=0 status=UNCHANGED card_run={old.get('built_from_run_id')}")
                return 0
        print(f"train_model.py - {len(rows):,} rows from train_game_day (built by run {build['built_by_run_id']})")
        model, info = train(rows, build)
        card = make_card(model, info, build, args.run_id, code_sha)
    except Exception as exc:                            # noqa: BLE001 - reported; nothing written
        if not isinstance(exc, TrainError):
            traceback.print_exc()
        print(f"error: {type(exc).__name__}: {exc}")
        print("STATUS: FAILED - no model or card written; the previous ones are kept")
        print("SUMMARY: rows_added=0 status=FAILED")
        return 1

    import joblib
    args.models_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, model_path)
    card_path.write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    updated = []
    if args.report is not None:
        blocks = report_blocks(card)
        for path in (args.report, README_PATH):
            if path.is_file():
                updated += [f"{path.name}:{b}" for b in update_report(path, blocks)]

    m = card["metrics"]
    print(f"  split: training {card['training_window'][0]} .. {card['training_window'][1]} "
          f"({card['training_rows']:,} rows) | test {card['test_window'][0]} .. {card['test_window'][1]} "
          f"({card['test_rows']:,} rows)")
    print(f"  chosen on the training days: {card['settings']}")
    print(f"  test MAE: model {m['model']} | " + " | ".join(f"{b} {m[b]}" for b in ml.BASELINES)
          + f" | unguarded {m['model_unguarded']}")
    print(f"  {card['uncertainty']}")
    print(f"  guard: {card['guard']}")
    print(f"  ceiling: phi {card['ceiling']['phi']} -> sqrt(1-phi^2) {card['ceiling']['ceiling_vs_level']}; "
          f"model/level on test {card['ceiling']['model_vs_level_test']}")
    print(f"  wrote {model_path.relative_to(REPO_ROOT) if model_path.is_relative_to(REPO_ROOT) else model_path} "
          f"and {card_path.name}; report blocks updated: {', '.join(updated) or 'none'}")
    print("STATUS: COMPLETE")
    print(f"SUMMARY: rows_added=0 status=COMPLETE model_mae={m['model']} best_baseline={card['best_baseline']} "
          f"baseline_mae={m[card['best_baseline']]} run={card['built_from_run_id']} "
          f"seconds={time.perf_counter() - started:.1f}")
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Train and evaluate the M7 model; write the model and its card.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"database (default: {DB_PATH})")
    parser.add_argument("--run-id", default=None, help="run_id of the pipeline run (run_pipeline.py passes it)")
    parser.add_argument("--models-dir", type=Path, default=MODELS_DIR, help=f"output folder (default: {MODELS_DIR})")
    parser.add_argument("--report", type=Path, default=REPORT_PATH,
                        help="report whose <!-- card:... --> blocks are rewritten from the card (README.md's too)")
    parser.add_argument("--no-report", dest="report", action="store_const", const=None,
                        help="do not touch the report or README.md")
    parser.add_argument("--force", action="store_true", help="train even if nothing changed")
    add_run_time_argument(parser)
    args = parser.parse_args()
    print(f"run time: {format_run_time(args.run_time or now_run_time())} (no training rule depends on it)")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
