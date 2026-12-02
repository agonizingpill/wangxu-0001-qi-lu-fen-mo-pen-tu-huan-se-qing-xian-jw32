"""Fit an interpretable color-transition model from calibration coupons."""
from hashlib import sha256
import json
from statistics import median

from sklearn.compose import ColumnTransformer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from core.errors import DomainError
from domain.grade_policy import CONTAMINATION_THRESHOLD, MIN_TRAINING_COUNT

FEATURES = ("previous_color", "target_color", "purge_seconds", "specks", "color_delta", "residue_mg")


def vector(row):
    return [row[key] for key in FEATURES]


def fit(history):
    """Train the current logistic model once and return it with its corpus digest."""
    labels = [row["contaminated"] for row in history]
    if len(history) < MIN_TRAINING_COUNT or len(set(labels)) < 2:
        raise DomainError(409, "Insufficient labelled calibration coupons")
    transform = ColumnTransformer([
        ("color_pairs", OneHotEncoder(handle_unknown="error"), [0, 1]),
        ("measurements", StandardScaler(), [2, 3, 4, 5]),
    ])
    model = make_pipeline(transform, LogisticRegression(C=1.0, max_iter=250, random_state=19))
    model.fit([vector(row) for row in history], labels)
    digest = sha256(json.dumps(history, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return model, digest


def probabilities(model, coupons):
    if not coupons:
        return []
    return [float(row[1]) for row in model.predict_proba([vector(coupon) for coupon in coupons])]


def score(history, coupon):
    labels = [row["contaminated"] for row in history]
    if len(history) < MIN_TRAINING_COUNT or len(set(labels)) < 2:
        raise DomainError(409, "Insufficient labelled calibration coupons")
    categories = [{row[key] for row in history} for key in FEATURES[:2]]
    if any(coupon[key] not in values for key, values in zip(FEATURES[:2], categories, strict=True)):
        raise DomainError(409, "Color outside the calibration corpus")
    model, digest = fit(history)
    return probabilities(model, [coupon])[0], digest


def reference_rows(conn):
    return conn.execute(
        """
        SELECT sample_id,previous_color,target_color,purge_seconds,specks,color_delta,residue_mg,contaminated
        FROM pigment_history ORDER BY sample_id
        """
    ).fetchall()


def same_direction(history, previous_color, target_color):
    rows = [row for row in history
            if row["previous_color"] == previous_color and row["target_color"] == target_color]
    if not rows:
        raise DomainError(409, "No reference coupons cover this color direction")
    return rows


def duration_window(history, previous_color, target_color):
    """The purge span the same-direction reference coupons actually cover."""
    rows = same_direction(history, previous_color, target_color)
    return min(row["purge_seconds"] for row in rows), max(row["purge_seconds"] for row in rows)


def trial_coupon(rows, previous_color, target_color, purge_seconds):
    """A planning coupon: the direction's central measurements at a trial purge.

    Before the round exists there is no real coupon, so the same-direction
    references contribute their median residue, specks and color difference and
    only the purge duration is varied.
    """
    return {
        "previous_color": previous_color,
        "target_color": target_color,
        "purge_seconds": purge_seconds,
        "specks": median(row["specks"] for row in rows),
        "color_delta": median(row["color_delta"] for row in rows),
        "residue_mg": median(row["residue_mg"] for row in rows),
    }


def sweep(history, previous_color, target_color):
    """Risk for every whole second of the same-direction purge span."""
    rows = same_direction(history, previous_color, target_color)
    low, high = duration_window(history, previous_color, target_color)
    model, digest = fit(history)
    durations = list(range(low, high + 1))
    coupons = [trial_coupon(rows, previous_color, target_color, seconds) for seconds in durations]
    return durations, probabilities(model, coupons), digest


def choose_purge_duration(history, previous_color, target_color):
    """Shortest same-direction purge whose estimated risk is under the live threshold.

    Returns ``(None, best_risk, None)`` when the whole span stays at or above
    the threshold, which defers the changeover instead of booking it.
    """
    durations, risks, digest = sweep(history, previous_color, target_color)
    for seconds, probability in zip(durations, risks, strict=True):
        if probability < CONTAMINATION_THRESHOLD:
            return seconds, probability, digest
    return None, max(risks), None


def planned_risk(history, previous_color, target_color, purge_seconds):
    """Risk evidence for an already chosen duration, re-recorded on reschedule."""
    rows = same_direction(history, previous_color, target_color)
    model, digest = fit(history)
    return probabilities(model, [trial_coupon(rows, previous_color, target_color, purge_seconds)])[0], digest
