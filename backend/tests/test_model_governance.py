"""End-to-end checks for scrap-model version governance.

Run against a live stack (API + worker + Postgres + Redis), e.g. the docker compose
environment, with BASE_URL / credentials supplied through the environment:

    BASE_URL=http://127.0.0.1:18369 python -m tests.test_model_governance
"""
import io
import json
import os
import pickle
import time
import urllib.error
import urllib.request

import psycopg
from psycopg.types.json import Jsonb

from domain.history import observations
from domain.scrap_model import ARTIFACT_MAGIC, ConstantOffsetModel, load_artifact, train_bundle
from core.db import transaction

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:19369")
ADMIN_PW = os.environ.get("ADMIN_PASSWORD", "admin-hexin-demo")
OPERATOR_PW = os.environ.get("OPERATOR_PASSWORD", "operator-hexin-demo")
VIEWER_PW = os.environ.get("VIEWER_PASSWORD", "viewer-hexin-demo")
PASS, FAIL = [], []


def call(method, path, token=None, body=None, expect=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as resp:
            payload = json.loads(resp.read() or b"null")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw or b"null")
        except json.JSONDecodeError:
            payload = {"raw": raw.decode(errors="replace")[:300]}
        status = exc.code
    if expect is not None and status != expect:
        raise AssertionError(f"{method} {path} -> {status}, wanted {expect}: {payload}")
    return status, payload


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"{'ok  ' if condition else 'FAIL'} {name} {detail}")


def login(role, password):
    _, payload = call("POST", "/auth/login", body={"username": role, "password": password})
    return payload["access_token"]


def wait_job(token, job_id, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, job = call("GET", f"/jobs/{job_id}", token)
        if job["status"] != "queued":
            return job
        time.sleep(0.2)
    raise AssertionError(f"job {job_id} stuck in queue")


def insert_degraded_candidate(code, shift=60.0):
    """Insert a candidate that systematically under-predicts by a fixed offset."""
    with transaction() as conn:
        bundle = train_bundle(observations(conn))
        inner = load_artifact(bundle["artifact"])
        buffer = io.BytesIO()
        buffer.write(ARTIFACT_MAGIC)
        pickle.dump(ConstantOffsetModel(inner, shift), buffer)
        conn.execute(
            """INSERT INTO scrap_model_versions (code, state, artifact, hyperparams, feature_bounds,
                   training_digest, training_rows, holdout_rows, metrics, created_by)
               VALUES (%s,'candidate',%s,%s,%s,%s,%s,%s,%s,'test-harness')""",
            (code, buffer.getvalue(), Jsonb(bundle["hyperparams"]), Jsonb(bundle["feature_bounds"]),
             bundle["training_digest"], bundle["training_rows"], bundle["holdout_rows"],
             Jsonb({**bundle["metrics"], "note": "deliberately shifted downward for gate testing"})),
        )


def main():
    admin = login("admin", ADMIN_PW)
    operator = login("operator", OPERATOR_PW)
    viewer = login("viewer", VIEWER_PW)

    _, versions = call("GET", "/scrap-models/versions", admin)
    baseline_code = next(v["code"] for v in versions if v["state"] == "active")
    check("baseline model exists and is active", bool(baseline_code), baseline_code)

    status, _ = call("POST", "/scrap-models/candidates", viewer, {"code": "MODEL-X"}, expect=403)
    check("viewer cannot create candidates", status == 403)

    single = {"feed_mm": 1500, "usable_width_mm": 900, "cross_web_mm": 480,
              "bevel_mm": 120, "thickness_um": 110, "panels": 1, "loss_mm": 70}
    seamed = {"feed_mm": 2600, "usable_width_mm": 1180, "cross_web_mm": 615,
              "bevel_mm": 165, "thickness_um": 105, "panels": 2, "loss_mm": 140}
    seamed_b = {"feed_mm": 3400, "usable_width_mm": 1180, "cross_web_mm": 590,
                "bevel_mm": 60, "thickness_um": 98, "panels": 2, "loss_mm": 150}

    status, _ = call("POST", "/scrap-models/trial-batches", admin,
                     {"note": "single only", "samples": [single, dict(single, loss_mm=71)]}, expect=422)
    check("batch without both panel kinds rejected", status == 422)

    status, payload = call("POST", "/scrap-models/trial-batches", admin,
                           {"note": "valid sealed batch", "samples": [single, seamed, seamed_b]},
                           expect=201)
    batch_id = payload["id"]
    check("trial batch created with both panel kinds",
          status == 201 and payload["sealed"] is False
          and payload["single_panel"] == 1 and payload["seamed_panel"] == 2)

    status, _ = call("POST", "/scrap-models/trial-batches", admin,
                     {"samples": [dict(single, cross_web_mm=9999), seamed]}, expect=422)
    check("panel wider than usable web rejected", status == 422)

    status, _ = call("POST", "/scrap-models/trial-batches", admin,
                     {"samples": [single, seamed, dict(seamed)]}, expect=409)
    check("duplicate sample inside a batch rejected", status == 409)

    status, cand_a = call("POST", "/scrap-models/candidates", admin,
                          {"code": "MODEL-CAND-A"}, expect=201)
    check("candidate A trained from current history",
          status == 201 and cand_a["state"] == "candidate", f"rows={cand_a['training_rows']}")
    _, call_b = call("POST", "/scrap-models/candidates", admin, {"code": "MODEL-CAND-B"}, expect=201)
    check("candidate B trained from current history", call_b["state"] == "candidate")
    _, call_c = call("POST", "/scrap-models/candidates", admin, {"code": "MODEL-CAND-C"}, expect=201)
    check("candidate C available for later interruption test", call_c["state"] == "candidate")
    status, _ = call("POST", "/scrap-models/candidates", admin, {"code": "MODEL-CAND-A"}, expect=409)
    check("duplicate version code rejected", status == 409)

    oob_single = dict(single, feed_mm=99999)
    oob_seamed = dict(seamed, feed_mm=99999)
    _, oob_batch = call("POST", "/scrap-models/trial-batches", admin,
                        {"note": "out of range", "samples": [oob_single, oob_seamed]}, expect=201)
    status, payload = call("POST", "/scrap-models/reviews", admin,
                           {"candidate_version": "MODEL-CAND-A", "trial_batch_id": oob_batch["id"]},
                           expect=409)
    check("review fails when a version cannot estimate a sample", status == 409, payload.get("detail", ""))

    status, review_a = call("POST", "/scrap-models/reviews", admin,
                            {"candidate_version": "MODEL-CAND-A", "trial_batch_id": batch_id}, expect=201)
    check("review completed against the active baseline", status == 201,
          f"state={review_a['state']}")
    _, batch_after = call("GET", f"/scrap-models/trial-batches/{batch_id}", admin)
    check("batch sealed after review opens", batch_after["sealed"] is True)
    check("review holds per-sample predictions for both versions",
          all(s["baseline_pred_mm"] is not None and s["candidate_pred_mm"] is not None
              for s in review_a["samples"]))
    check("review covers single and seamed groups",
          set(review_a["metrics"]["groups"]) == {"single_panel", "seamed_panel"})

    status, _ = call("POST", "/scrap-models/reviews", admin,
                     {"candidate_version": "MODEL-CAND-B", "trial_batch_id": batch_id}, expect=409)
    check("sealed batch cannot back a second review", status == 409)

    status, same = call("POST", f"/scrap-models/reviews/{review_a['id']}/rerun", admin)
    check("rerun of a finished review is idempotent", status == 200 and same["id"] == review_a["id"])

    single2 = dict(single, feed_mm=2100, loss_mm=95)
    seamed2 = dict(seamed, bevel_mm=220, loss_mm=155)
    _, batch2 = call("POST", "/scrap-models/trial-batches", admin,
                     {"note": "second sealed batch", "samples": [single2, seamed2]}, expect=201)
    _, review_b = call("POST", "/scrap-models/reviews", admin,
                       {"candidate_version": "MODEL-CAND-B", "trial_batch_id": batch2["id"]}, expect=201)
    check("candidate B has its own sealed review", review_b["baseline_version"] == baseline_code)

    status, activated = call("POST", "/scrap-models/activate", admin,
                             {"candidate_version": "MODEL-CAND-A"}, expect=200)
    check("candidate A published", status == 200 and activated["state"] == "active", activated["code"])
    _, versions_after = call("GET", "/scrap-models/versions", admin)
    states = {v["code"]: v["state"] for v in versions_after}
    check("old baseline retired, unique active version",
          states[baseline_code] == "retired" and states["MODEL-CAND-A"] == "active")

    review_b_before = review_b["state"]
    status, _ = call("POST", "/scrap-models/activate", admin,
                     {"candidate_version": "MODEL-CAND-B"}, expect=409)
    check("candidate whose comparison version was replaced is rejected", status == 409)
    _, review_b_returned = call("GET", f"/scrap-models/reviews/{review_b['id']}", admin)
    check("stale review marked returned for re-evaluation",
          review_b_before == "passed" and review_b_returned["state"] == "returned")

    single3 = dict(single, thickness_um=120, loss_mm=80)
    seamed3 = dict(seamed, feed_mm=3000, loss_mm=130)
    _, batch3 = call("POST", "/scrap-models/trial-batches", admin,
                     {"note": "re-evaluation batch", "samples": [single3, seamed3]}, expect=201)
    _, review_b2 = call("POST", "/scrap-models/reviews", admin,
                        {"candidate_version": "MODEL-CAND-B", "trial_batch_id": batch3["id"]}, expect=201)
    check("re-evaluation compares against the new active version",
          review_b2["baseline_version"] == "MODEL-CAND-A")

    status, queued = call("POST", "/cut-estimates", operator,
                          {"window_code": "WIN-ARC", "window_revision": 1, "roll_code": "ROLL-A12"},
                          expect=202)
    pinned = queued["model_version_code"]
    check("estimate acceptance pins the active version", pinned == "MODEL-CAND-A")

    if review_b2["state"] == "passed":
        call("POST", "/scrap-models/activate", admin, {"candidate_version": "MODEL-CAND-B"}, expect=200)
    job = wait_job(operator, queued["id"])
    check("queued job keeps the pinned version across a swap",
          job["status"] == "succeeded" and job["result"]["model_version_code"] == "MODEL-CAND-A",
          job.get("error", ""))
    _, sheet = call("GET", f"/cut-sheets/{job['result']['sheet_id']}", operator)
    check("cut sheet shows which model version estimated it",
          sheet["model_version_code"] == "MODEL-CAND-A"
          and sheet["metrics"]["model_version_code"] == "MODEL-CAND-A")

    _, versions_now = call("GET", "/scrap-models/versions", admin)
    active_now = next(v["code"] for v in versions_now if v["state"] == "active")
    status, queued2 = call("POST", "/cut-estimates", operator,
                           {"window_code": "WIN-LANE", "window_revision": 1, "roll_code": "ROLL-A12"},
                           expect=202)
    check("new estimates adopt the newly active version",
          queued2["model_version_code"] == active_now, active_now)
    job2 = wait_job(operator, queued2["id"])
    check("second job records its own version",
          job2["status"] == "succeeded" and job2["result"]["model_version_code"] == active_now)

    status, _ = call("POST", "/scrap-models/activate", admin,
                     {"candidate_version": "MODEL-CAND-C"}, expect=409)
    check("candidate without a passing review cannot be published", status == 409)

    insert_degraded_candidate("MODEL-CAND-BAD")
    single4 = dict(single, feed_mm=1800, loss_mm=60)
    seamed4 = dict(seamed, feed_mm=2800, loss_mm=120)
    _, batch4 = call("POST", "/scrap-models/trial-batches", admin,
                     {"note": "gate gatekeeping batch", "samples": [single4, seamed4]}, expect=201)
    status, bad_review = call("POST", "/scrap-models/reviews", admin,
                              {"candidate_version": "MODEL-CAND-BAD", "trial_batch_id": batch4["id"]},
                              expect=201)
    check("degraded candidate fails the review gate",
          bad_review["state"] == "failed" and bool(bad_review["failure_reason"]),
          bad_review.get("failure_reason", ""))
    status, _ = call("POST", "/scrap-models/activate", admin,
                     {"candidate_version": "MODEL-CAND-BAD"}, expect=409)
    check("failed candidate cannot be activated", status == 409)

    single5 = dict(single, thickness_um=95, loss_mm=66)
    seamed5 = dict(seamed, bevel_mm=90, loss_mm=125)
    _, batch5 = call("POST", "/scrap-models/trial-batches", admin,
                     {"note": "interruption batch", "samples": [single5, seamed5]}, expect=201)
    _, interrupted = call("POST", "/scrap-models/reviews", admin,
                          {"candidate_version": "MODEL-CAND-C", "trial_batch_id": batch5["id"]}, expect=201)
    review_id = interrupted["id"]
    conn = psycopg.connect(os.environ["DATABASE_URL"], autocommit=False)
    conn.execute(
        "UPDATE model_reviews SET state='running', completed_at=NULL, metrics=NULL, "
        "failure_reason=NULL, decided_by=NULL WHERE id=%s", (review_id,),
    )
    conn.execute(
        "UPDATE model_review_samples SET baseline_pred_mm=NULL, candidate_pred_mm=NULL "
        "WHERE review_id=%s", (review_id,),
    )
    conn.commit()
    status, resumed = call("POST", f"/scrap-models/reviews/{review_id}/rerun", admin, expect=200)
    check("interrupted review resumes on the sealed samples",
          resumed["state"] == interrupted["state"]
          and resumed["sealed_digest"] == interrupted["sealed_digest"]
          and all(s["baseline_pred_mm"] is not None and s["candidate_pred_mm"] is not None
                  for s in resumed["samples"]))
    conn.execute("UPDATE trial_cut_samples SET loss_mm = loss_mm + 5 WHERE batch_id=%s", (batch5["id"],))
    conn.commit()
    conn.close()
    status, resumed2 = call("POST", f"/scrap-models/reviews/{review_id}/rerun", admin, expect=200)
    check("sealed review is immune to later source-batch changes",
          resumed2["metrics"] == resumed["metrics"]
          and [s["loss_mm"] for s in resumed2["samples"]] == [s["loss_mm"] for s in resumed["samples"]])

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("FAILED:", FAIL)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
