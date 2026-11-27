import hashlib
import io
import json
import pickle
from math import ceil

import numpy as np
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.metrics import mean_pinball_loss
from sklearn.model_selection import train_test_split

from core.errors import DomainError
from domain.history import FEATURES

RANDOM_STATE = 2020
LOSS_QUANTILE = 0.8
CUT_MARK_MM = 5
MIN_TRAINING_ROWS = 45
ARTIFACT_MAGIC = b"HEX-SCRAP-MODEL-1\n"


def training_digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def train_bundle(rows):
    if len(rows) < MIN_TRAINING_ROWS:
        raise DomainError(409, "at least 45 completed cut observations are required")
    data = np.array([[row[field] for field in FEATURES] for row in rows], dtype=float)
    targets = np.array([row["loss_mm"] for row in rows], dtype=float)
    x_train, x_holdout, y_train, y_holdout = train_test_split(
        data, targets, test_size=0.2, random_state=RANDOM_STATE,
    )
    model = GradientBoostingRegressor(
        loss="quantile", alpha=LOSS_QUANTILE, n_estimators=90, max_depth=2,
        min_samples_leaf=6, learning_rate=0.055, random_state=RANDOM_STATE,
    )
    model.fit(x_train, y_train)
    holdout = np.maximum(model.predict(x_holdout), 0)
    bounds = {
        field: {"min": float(data[:, idx].min()), "max": float(data[:, idx].max())}
        for idx, field in enumerate(FEATURES)
    }
    buffer = io.BytesIO()
    buffer.write(ARTIFACT_MAGIC)
    pickle.dump(model, buffer)
    metrics = {
        "algorithm": "gradient_boosting_quantile_regression",
        "loss_quantile": LOSS_QUANTILE,
        "features": list(FEATURES),
        "training_rows": len(y_train),
        "holdout_rows": len(y_holdout),
        "pinball_loss_mm": round(float(mean_pinball_loss(y_holdout, holdout, alpha=LOSS_QUANTILE)), 3),
        "holdout_coverage": round(float(np.mean(y_holdout <= holdout)), 3),
        "observation_digest": training_digest(rows),
    }
    hyperparams = {
        "random_state": RANDOM_STATE,
        "loss_quantile": LOSS_QUANTILE,
        "cut_mark_mm": CUT_MARK_MM,
        "n_estimators": 90,
        "max_depth": 2,
        "min_samples_leaf": 6,
        "learning_rate": 0.055,
    }
    return {
        "artifact": buffer.getvalue(),
        "hyperparams": hyperparams,
        "feature_bounds": bounds,
        "training_digest": metrics["observation_digest"],
        "training_rows": len(y_train),
        "holdout_rows": len(y_holdout),
        "metrics": metrics,
    }


class ConstantOffsetModel:
    """Test-only wrapper shifting a fitted model's predictions by a fixed millimetre offset."""

    def __init__(self, inner=None, shift=0.0):
        self.inner = inner
        self.shift = shift

    def predict(self, x):
        return self.inner.predict(x) - self.shift


def load_artifact(raw):
    if not raw or not raw.startswith(ARTIFACT_MAGIC):
        raise DomainError(500, "stored scrap model artifact is unreadable")
    try:
        return pickle.loads(raw[len(ARTIFACT_MAGIC):])
    except (pickle.PickleError, EOFError) as exc:
        raise DomainError(500, "stored scrap model artifact is unreadable") from exc


def _profile_vector(profile):
    missing = [field for field in FEATURES if field not in profile]
    if missing:
        raise DomainError(422, f"cut profile is missing features: {', '.join(missing)}")
    return np.array([[profile[field] for field in FEATURES]], dtype=float)


def check_profile_bounds(profile, bounds):
    vector = _profile_vector(profile)[0]
    for idx, field in enumerate(FEATURES):
        span = bounds[field]
        if vector[idx] < span["min"] or vector[idx] > span["max"]:
            raise DomainError(409, "physical cut dimensions exceed the measured scrap model's range")


def predict_bundle(version, profile):
    check_profile_bounds(profile, version["feature_bounds"])
    model = load_artifact(version["artifact"])
    predicted = max(float(model.predict(_profile_vector(profile))[0]), 0)
    return ceil(predicted / CUT_MARK_MM) * CUT_MARK_MM
