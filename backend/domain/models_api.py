from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import model_store
from domain.history import observations
from domain.model_inputs import NewModelCandidate, NewModelReview, NewTrialBatch, PublishModel

router = APIRouter(prefix="/scrap-models", tags=["裁耗模型换版评审"])


@router.post("/trial-batches", status_code=201)
def create_trial_batch(body: NewTrialBatch, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return model_store.create_trial_batch(
            conn, [sample.model_dump() for sample in body.samples], body.note, actor["username"],
        )


@router.get("/trial-batches", dependencies=[Depends(allow("admin", "operator", "viewer"))])
def trial_batches():
    with transaction() as conn:
        return model_store.list_batches(conn)


@router.get("/trial-batches/{batch_id}", dependencies=[Depends(allow("admin", "operator", "viewer"))])
def trial_batch(batch_id: int):
    with transaction() as conn:
        return model_store.get_batch(conn, batch_id)


@router.post("/candidates", status_code=201)
def create_candidate(body: NewModelCandidate, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return model_store.create_candidate(conn, observations(conn), body.code, actor["username"])


@router.get("/versions", dependencies=[Depends(allow("admin", "operator", "viewer"))])
def versions():
    with transaction() as conn:
        return model_store.list_versions(conn)


@router.post("/reviews", status_code=201)
def open_review(body: NewModelReview, actor=Depends(allow("admin"))):
    with transaction() as conn:
        baseline = model_store.active_version(conn)
        review = model_store.open_review(
            conn, body.candidate_version, baseline, body.trial_batch_id, actor["username"],
        )
        model_store.run_review(conn, review["id"])
        return model_store.get_review(conn, review["id"])


@router.post("/reviews/{review_id}/rerun")
def rerun_review(review_id: int, _user=Depends(allow("admin"))):
    with transaction() as conn:
        model_store.run_review(conn, review_id)
        return model_store.get_review(conn, review_id)


@router.get("/reviews", dependencies=[Depends(allow("admin", "operator", "viewer"))])
def reviews():
    with transaction() as conn:
        return model_store.list_reviews(conn)


@router.get("/reviews/{review_id}", dependencies=[Depends(allow("admin", "operator", "viewer"))])
def review_detail(review_id: int):
    with transaction() as conn:
        return model_store.get_review(conn, review_id)


@router.post("/activate")
def activate(body: PublishModel, _user=Depends(allow("admin"))):
    with transaction() as conn:
        return model_store.publish_version(conn, body.candidate_version)
