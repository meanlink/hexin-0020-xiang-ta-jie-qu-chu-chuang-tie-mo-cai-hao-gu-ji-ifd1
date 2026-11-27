import hashlib
import json

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.history import FEATURES
from domain.scrap_model import check_profile_bounds, predict_bundle, train_bundle

VERSION_FIELDS = (
    "code, state, hyperparams, feature_bounds, training_digest, training_rows, "
    "holdout_rows, metrics, created_by, created_at, activated_at"
)
SAMPLE_FIELDS = (
    "feed_mm", "usable_width_mm", "cross_web_mm", "bevel_mm", "thickness_um", "panels", "loss_mm"
)


def _version_row(conn, code, *, lock=False):
    query = "SELECT * FROM scrap_model_versions WHERE code = %s"
    if lock:
        query += " FOR UPDATE"
    row = conn.execute(query, (code,)).fetchone()
    if row is None:
        raise DomainError(404, "scrap model version not found")
    return row


def list_versions(conn):
    return conn.execute(
        f"SELECT {VERSION_FIELDS} FROM scrap_model_versions ORDER BY created_at DESC, code"
    ).fetchall()


def version_with_artifact(conn, code):
    return _version_row(conn, code)


def active_version(conn, *, lock=False):
    query = "SELECT * FROM scrap_model_versions WHERE state = 'active'"
    if lock:
        query += " FOR UPDATE"
    row = conn.execute(query).fetchone()
    if row is None:
        raise DomainError(409, "no active scrap model version is available")
    return row


def create_candidate(conn, rows, code, actor):
    bundle = train_bundle(rows)
    return conn.execute(
        """INSERT INTO scrap_model_versions (code, state, artifact, hyperparams, feature_bounds,
               training_digest, training_rows, holdout_rows, metrics, created_by)
           VALUES (%s,'candidate',%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING code, state, hyperparams, feature_bounds, training_digest, training_rows,
               holdout_rows, metrics, created_by, created_at, activated_at""",
        (code, bundle["artifact"], Jsonb(bundle["hyperparams"]), Jsonb(bundle["feature_bounds"]),
         bundle["training_digest"], bundle["training_rows"], bundle["holdout_rows"],
         Jsonb(bundle["metrics"]), actor),
    ).fetchone()


def create_trial_batch(conn, samples, note, actor):
    seen = set()
    for sample in samples:
        key = tuple(sample[field] for field in SAMPLE_FIELDS)
        if key in seen:
            raise DomainError(409, "duplicate sample inside the same trial batch")
        seen.add(key)
        match = conn.execute(
            """SELECT 1 FROM scrap_observations
               WHERE feed_mm=%(feed_mm)s AND usable_width_mm=%(usable_width_mm)s
                 AND cross_web_mm=%(cross_web_mm)s AND bevel_mm=%(bevel_mm)s
                 AND thickness_um=%(thickness_um)s AND panels=%(panels)s AND loss_mm=%(loss_mm)s
               LIMIT 1""",
            sample,
        ).fetchone()
        if match:
            raise DomainError(409, "trial sample was already observed by the training history")
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO trial_batches (note, created_by) VALUES (%s,%s) RETURNING id",
            (note, actor),
        )
        batch_id = cursor.fetchone()["id"]
        cursor.executemany(
            """INSERT INTO trial_cut_samples (batch_id, feed_mm, usable_width_mm, cross_web_mm,
                   bevel_mm, thickness_um, panels, loss_mm)
               VALUES (%(batch_id)s,%(feed_mm)s,%(usable_width_mm)s,%(cross_web_mm)s,
                       %(bevel_mm)s,%(thickness_um)s,%(panels)s,%(loss_mm)s)""",
            [{"batch_id": batch_id, **sample} for sample in samples],
        )
    return get_batch(conn, batch_id)


def get_batch(conn, batch_id):
    batch = conn.execute("SELECT * FROM trial_batches WHERE id = %s", (batch_id,)).fetchone()
    if batch is None:
        raise DomainError(404, "trial batch not found")
    samples = conn.execute(
        "SELECT * FROM trial_cut_samples WHERE batch_id = %s ORDER BY id", (batch_id,),
    ).fetchall()
    return {**batch, "samples": samples, "single_panel": sum(1 for s in samples if s["panels"] == 1),
            "seamed_panel": sum(1 for s in samples if s["panels"] == 2)}


def list_batches(conn):
    batches = conn.execute("SELECT * FROM trial_batches ORDER BY id DESC LIMIT 100").fetchall()
    return [get_batch(conn, batch["id"]) for batch in batches]


def assert_estimable(version, samples):
    for sample in samples:
        check_profile_bounds({field: sample[field] for field in FEATURES}, version["feature_bounds"])


def group_metrics(samples, baseline_pred, candidate_pred):
    def block(rows, preds):
        under = sum(1 for row, pred in zip(rows, preds) if pred < row["loss_mm"])
        extra = sum(max(pred - row["loss_mm"], 0) for row, pred in zip(rows, preds))
        return {
            "samples": len(rows),
            "under_reserved": under,
            "under_reserve_rate": round(under / len(rows), 4),
            "average_extra_film_mm": round(extra / len(rows), 3),
        }

    groups = {}
    for panels, label in ((1, "single_panel"), (2, "seamed_panel")):
        rows = [sample for sample in samples if sample["panels"] == panels]
        groups[label] = {
            "baseline": block(rows, [baseline_pred[idx] for idx, s in enumerate(samples) if s["panels"] == panels]),
            "candidate": block(rows, [candidate_pred[idx] for idx, s in enumerate(samples) if s["panels"] == panels]),
        }
    overall = {
        "baseline": block(samples, baseline_pred),
        "candidate": block(samples, candidate_pred),
    }
    return {"groups": groups, "overall": overall}


def evaluate_gate(metrics):
    for label, group in metrics["groups"].items():
        base, cand = group["baseline"], group["candidate"]
        if cand["under_reserve_rate"] > base["under_reserve_rate"]:
            return False, f"{label} under-reserve rate rose from {base['under_reserve_rate']} to {cand['under_reserve_rate']}"
        if cand["average_extra_film_mm"] > base["average_extra_film_mm"]:
            return False, (
                f"{label} average extra film rose from {base['average_extra_film_mm']} mm "
                f"to {cand['average_extra_film_mm']} mm"
            )
    return True, None


def open_review(conn, candidate_code, baseline, batch_id, actor):
    candidate = _version_row(conn, candidate_code, lock=True)
    if candidate["state"] != "candidate":
        raise DomainError(409, "only a candidate model version can be reviewed")
    running = conn.execute(
        "SELECT 1 FROM model_reviews WHERE candidate_version = %s AND state = 'running' FOR UPDATE",
        (candidate_code,),
    ).fetchone()
    if running:
        raise DomainError(409, "this candidate already has a running review")
    batch = get_batch(conn, batch_id)
    if batch["sealed"]:
        raise DomainError(409, "this trial batch is already sealed to another review")
    if batch["single_panel"] < 1 or batch["seamed_panel"] < 1:
        raise DomainError(409, "a trial batch needs both single-panel and seamed samples")
    samples = batch["samples"]
    for version in (candidate, baseline):
        assert_estimable(version, samples)
    sealed_digest = _sealed_digest(samples)
    review = conn.execute(
        """INSERT INTO model_reviews (candidate_version, baseline_version, trial_batch_id,
               state, sealed_digest, created_by)
           VALUES (%s,%s,%s,'running',%s,%s) RETURNING *""",
        (candidate_code, baseline["code"], batch_id, sealed_digest, actor),
    ).fetchone()
    conn.execute("UPDATE trial_batches SET sealed = true WHERE id = %s", (batch_id,))
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO model_review_samples (review_id, sample_no, feed_mm, usable_width_mm,
                   cross_web_mm, bevel_mm, thickness_um, panels, loss_mm)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            [(review["id"], no, *(sample[field] for field in SAMPLE_FIELDS))
             for no, sample in enumerate(samples, 1)],
        )
    return review


def _sealed_digest(samples):
    payload = [{field: sample[field] for field in SAMPLE_FIELDS} for sample in samples]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode()
    ).hexdigest()


def run_review(conn, review_id):
    review = conn.execute("SELECT * FROM model_reviews WHERE id = %s FOR UPDATE", (review_id,)).fetchone()
    if review is None:
        raise DomainError(404, "model review not found")
    if review["state"] != "running":
        return get_review(conn, review_id)
    candidate = _version_row(conn, review["candidate_version"])
    baseline = _version_row(conn, review["baseline_version"])
    stored = conn.execute(
        "SELECT * FROM model_review_samples WHERE review_id = %s ORDER BY sample_no", (review_id,),
    ).fetchall()
    if _sealed_digest(stored) != review["sealed_digest"]:
        raise DomainError(500, "sealed trial samples were altered")
    baseline_pred, candidate_pred = [], []
    try:
        for sample in stored:
            profile = {field: sample[field] for field in FEATURES}
            baseline_pred.append(predict_bundle(baseline, profile))
            candidate_pred.append(predict_bundle(candidate, profile))
    except DomainError as exc:
        return _finish_review(conn, review, stored, baseline_pred, candidate_pred, failed=True, reason=exc.detail)
    metrics = group_metrics(stored, baseline_pred, candidate_pred)
    metrics["candidate_version"] = candidate["code"]
    metrics["baseline_version"] = baseline["code"]
    passed, reason = evaluate_gate(metrics)
    return _finish_review(
        conn, review, stored, baseline_pred, candidate_pred,
        failed=not passed, reason=reason, metrics=metrics,
    )


def _finish_review(conn, review, stored, baseline_pred, candidate_pred, *, failed, reason, metrics=None):
    with conn.cursor() as cursor:
        cursor.executemany(
            "UPDATE model_review_samples SET baseline_pred_mm=%s, candidate_pred_mm=%s "
            "WHERE review_id=%s AND sample_no=%s",
            [(baseline_pred[idx] if idx < len(baseline_pred) else None,
              candidate_pred[idx] if idx < len(candidate_pred) else None,
              review["id"], sample["sample_no"]) for idx, sample in enumerate(stored)],
        )
    state = "failed" if failed else "passed"
    return conn.execute(
        """UPDATE model_reviews SET state=%s, metrics=%s, failure_reason=%s, completed_at=now(),
               decided_by=created_by
           WHERE id=%s RETURNING *""",
        (state, Jsonb(metrics), reason, review["id"]),
    ).fetchone()


def get_review(conn, review_id):
    review = conn.execute("SELECT * FROM model_reviews WHERE id = %s", (review_id,)).fetchone()
    if review is None:
        raise DomainError(404, "model review not found")
    samples = conn.execute(
        "SELECT * FROM model_review_samples WHERE review_id = %s ORDER BY sample_no", (review_id,),
    ).fetchall()
    return {**review, "samples": samples}


def list_reviews(conn):
    return conn.execute("SELECT * FROM model_reviews ORDER BY id DESC LIMIT 100").fetchall()


def publish_version(conn, candidate_code):
    review_row = conn.execute(
        "SELECT * FROM model_reviews WHERE candidate_version = %s ORDER BY id DESC LIMIT 1",
        (candidate_code,),
    ).fetchone()
    if review_row is None:
        raise DomainError(409, "candidate has never been evaluated against sealed trial samples")
    if review_row["state"] != "passed":
        raise DomainError(409, "the latest review for this candidate did not pass")
    candidate = _version_row(conn, candidate_code, lock=True)
    if candidate["state"] != "candidate":
        raise DomainError(409, "only a candidate model version can be published")
    current = conn.execute(
        "SELECT * FROM scrap_model_versions WHERE state = 'active' FOR UPDATE"
    ).fetchone()
    if current is None:
        baseline = _version_row(conn, review_row["baseline_version"])
        if baseline["state"] != "active":
            conn.execute(
                "UPDATE model_reviews SET state='returned', failure_reason=%s, "
                "completed_at=COALESCE(completed_at, now()) WHERE id = %s",
                ("comparison version was replaced before publication; re-evaluate the candidate",
                 review_row["id"]),
            )
            raise DomainError(
                409, "comparison version was replaced; the candidate is returned for re-evaluation",
            )
        raise DomainError(409, "no active scrap model version is available")
    if review_row["baseline_version"] != current["code"]:
        conn.execute(
            "UPDATE model_reviews SET state='returned', failure_reason=%s, "
            "completed_at=COALESCE(completed_at, now()) WHERE id = %s",
            ("comparison version was replaced before publication; re-evaluate the candidate", review_row["id"]),
        )
        raise DomainError(409, "comparison version was replaced; the candidate is returned for re-evaluation")
    conn.execute(
        "UPDATE scrap_model_versions SET state='retired' WHERE code = %s", (current["code"],),
    )
    conn.execute(
        """UPDATE model_reviews
              SET state='returned',
                  failure_reason='comparison version was replaced; candidate returned for re-evaluation',
                  completed_at=COALESCE(completed_at, now())
            WHERE state = 'passed' AND baseline_version = %s AND candidate_version <> %s""",
        (current["code"], candidate_code),
    )
    return conn.execute(
        """UPDATE scrap_model_versions SET state='active', activated_at=now()
           WHERE code = %s RETURNING code, state, hyperparams, feature_bounds, training_digest,
               training_rows, holdout_rows, metrics, created_by, created_at, activated_at""",
        (candidate_code,),
    ).fetchone()
