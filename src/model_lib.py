"""The M7 model as one object, plus the evaluation helpers train_model.py uses.

Kept in its own module so that models/next_day_reviews.joblib can be loaded by any
script that imports it (joblib stores the class by its module name):

    import sys; sys.path.insert(0, "src")
    import joblib, model_lib
    model = joblib.load("models/next_day_reviews.joblib")
    model.predict(rows)          # rows: a DataFrame with the train_game_day columns

Everything that is fitted - the per-game level, the imputer, the scaler, the
regression, the guard's ranges - is fitted inside LevelAnomalyModel.fit, on the
rows passed to it and on nothing else.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, RegressorMixin
from sklearn.impute import SimpleImputer
from sklearn.linear_model import HuberRegressor, Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

import model_config as cfg


# --------------------------------------------------------------- baselines
def game_level(train: pd.DataFrame) -> tuple:
    """Per-game median of the target on the given rows, and the overall median (for a game
    with no rows there). The median, because the metric is MAE."""
    level = train.groupby("game_key")[cfg.TARGET].median()
    return level, float(train[cfg.TARGET].median())


def level_of(rows: pd.DataFrame, level: pd.Series, fallback: float) -> np.ndarray:
    return rows["game_key"].map(level).fillna(fallback).to_numpy(dtype=float)


def baseline_predictions(fit_rows: pd.DataFrame, rows: pd.DataFrame) -> dict:
    """Every baseline's forecast for `rows`; only game_level is fitted (on fit_rows)."""
    level, fallback = game_level(fit_rows)
    return {
        "game_level": level_of(rows, level, fallback),                       # the game's training median
        "persistence": rows["lag1_new_reviews"].to_numpy(dtype=float),        # yesterday's new reviews
        "last_week_mean": rows["mean7_new_reviews"].to_numpy(dtype=float),    # mean of the last <= 7 days
    }


BASELINES = ("game_level", "persistence", "last_week_mean")
BASELINE_TEXT = {
    "game_level": "the game's median daily new reviews on the training rows (overall training median for a "
                  "game without training rows)",
    "persistence": "the same as yesterday: lag1_new_reviews = total(d-1) - total(d-2)",
    "last_week_mean": "the mean of the last <= 7 days: mean7_new_reviews = (total(d-1) - total(window start)) "
                      "/ window_days",
}


# --------------------------------------------------------------- features
def design_matrix(rows: pd.DataFrame, level: np.ndarray, features) -> pd.DataFrame:
    """Row-wise features, every one relative to or alongside the game's level. Nothing fitted here."""
    all_cols = {
        "lag1_anom": rows["lag1_new_reviews"].to_numpy(dtype=float) - level,
        "mean7_anom": rows["mean7_new_reviews"].to_numpy(dtype=float) - level,
        "log_level": np.log1p(np.clip(level, 0, None)),
        "log_total_reviews": np.log1p(np.clip(rows["total_reviews_feature"].to_numpy(dtype=float), 0, None)),
        "log_age_days": np.log1p(np.clip(rows["age_days_feature"].to_numpy(dtype=float), 0, None)),  # NaN kept
        "target_is_weekend": rows["target_is_weekend"].to_numpy(dtype=float),
        "target_is_holiday": rows["target_is_holiday"].to_numpy(dtype=float),
        "target_in_winter_window": rows["target_in_winter_window"].to_numpy(dtype=float),
    }
    return pd.DataFrame({f: all_cols[f] for f in features}, index=rows.index)


# --------------------------------------------------------------- the model
class LevelAnomalyModel(BaseEstimator, RegressorMixin):
    """forecast = game level + Pipeline(imputer -> scaler -> ridge | huber) on the anomaly.

    The level is the per-game training median (the game_level baseline), so the
    regression's zero is the baseline and every coefficient is an adjustment to it.
    guard=True: a row whose GUARD_FEATURES lie outside the training range gets the level.
    """

    def __init__(self, loss="ridge", alpha=1.0, features="history", guard=True):
        self.loss = loss
        self.alpha = alpha
        self.features = features
        self.guard = guard

    def _regressor(self):
        if self.loss == "ridge":
            return Ridge(alpha=self.alpha)
        if self.loss == "huber":
            return HuberRegressor(alpha=self.alpha, epsilon=cfg.HUBER_EPSILON, max_iter=cfg.HUBER_MAX_ITER)
        raise ValueError(f"unknown loss {self.loss!r}")

    def fit(self, rows: pd.DataFrame, y=None):
        y = rows[cfg.TARGET].to_numpy(dtype=float) if y is None else np.asarray(y, dtype=float)
        fit_rows = rows.assign(**{cfg.TARGET: y})
        self.level_, self.fallback_ = game_level(fit_rows)
        level = level_of(rows, self.level_, self.fallback_)
        self.feature_names_ = list(cfg.FEATURE_SETS[self.features])
        self.pipeline_ = Pipeline([
            ("impute", SimpleImputer(strategy="median")),   # log_age_days is NULL without a full release date
            ("scale", StandardScaler()),
            ("regress", self._regressor()),
        ])
        self.pipeline_.fit(design_matrix(rows, level, self.feature_names_), y - level)
        self.ranges_ = {f: (float(rows[f].min()), float(rows[f].max())) for f in cfg.GUARD_FEATURES}
        return self

    def outside_range(self, rows: pd.DataFrame) -> np.ndarray:
        out = np.zeros(len(rows), dtype=bool)
        for f, (lo, hi) in self.ranges_.items():
            v = rows[f].to_numpy(dtype=float)
            out |= (v < lo) | (v > hi)
        return out

    def predict(self, rows: pd.DataFrame, guard=None) -> np.ndarray:
        level = level_of(rows, self.level_, self.fallback_)
        pred = level + self.pipeline_.predict(design_matrix(rows, level, self.feature_names_))
        if self.guard if guard is None else guard:
            pred = np.where(self.outside_range(rows), level, pred)
        return pred

    def coefficients(self) -> dict:
        """Coefficients in standardised units (per one standard deviation of each feature)."""
        reg = self.pipeline_.named_steps["regress"]
        return {f: float(c) for f, c in zip(self.feature_names_, reg.coef_)}


# --------------------------------------------------------------- evaluation
def mae(y, pred) -> float:
    return float(np.mean(np.abs(np.asarray(y, dtype=float) - np.asarray(pred, dtype=float))))


def rolling_origins(rows: pd.DataFrame, n_origins: int, min_fit_days: int):
    """The last n_origins days of `rows`, each with every row before it (expanding window).
    Origins with fewer than min_fit_days fit days are skipped."""
    days = sorted(rows["target_day"].unique())
    for origin in days[-n_origins:]:
        fit = rows[rows["target_day"] < origin]
        if fit["target_day"].nunique() >= min_fit_days:
            yield origin, fit, rows[rows["target_day"] == origin]


def settings_grid():
    for features in cfg.FEATURE_SETS:
        for loss, alphas in cfg.LOSS_GRID.items():
            for alpha in alphas:
                yield {"loss": loss, "alpha": alpha, "features": features}


def setting_key(s: dict) -> str:
    return f"{s['loss']} alpha={s['alpha']:g} features={s['features']}"


def choose(rows: pd.DataFrame, n_origins: int, min_fit_days: int) -> tuple:
    """Score every setting by the mean MAE over rolling origins inside `rows`; return the best
    setting and every score. Everything is fitted inside each origin, on the days before it."""
    folds = list(rolling_origins(rows, n_origins, min_fit_days))
    if not folds:
        raise ValueError("no development origin: too few days")
    scores = {}
    for s in settings_grid():
        errs = [mae(check[cfg.TARGET], LevelAnomalyModel(**s).fit(fit).predict(check)) for _, fit, check in folds]
        scores[setting_key(s)] = (s, float(np.mean(errs)))
    # ties (to 1e-9) go to the setting listed first in the grid: deterministic on every machine
    best = min(scores.values(), key=lambda v: round(v[1], 9))
    return best[0], {k: v[1] for k, v in scores.items()}, [o for o, _, _ in folds]


def paired_bootstrap(rows: pd.DataFrame, err_a, err_b, unit: str, n: int, seed: int) -> tuple:
    """MAE(a) - MAE(b), resampling whole units. Returns (difference, low, high)."""
    rng = np.random.default_rng(seed)
    d = pd.DataFrame({"a": np.asarray(err_a, dtype=float), "b": np.asarray(err_b, dtype=float),
                      "u": rows[unit].to_numpy()})
    sums, counts = d.groupby("u")[["a", "b"]].sum(), d.groupby("u").size()
    a, b, c = sums["a"].to_numpy(), sums["b"].to_numpy(), counts.to_numpy()
    idx = rng.integers(0, len(c), size=(n, len(c)))
    diffs = (a[idx].sum(axis=1) - b[idx].sum(axis=1)) / c[idx].sum(axis=1)
    low, high = np.percentile(diffs, [2.5, 97.5])
    return float(d.a.mean() - d.b.mean()), float(low), float(high)
