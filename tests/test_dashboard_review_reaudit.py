"""A rolling deployment must honor manual work accepted by the head-only dashboard."""

import time
from contextlib import closing

import pytest

from mira.dashboard.db import AppDatabase
from tests import test_review_admission as admission
from tests.test_review_admission import PR, enqueue

version_db = admission.version_db


@pytest.mark.parametrize(
    "finish", ["completed", "failed", "retryable", "private", "restarted", "cancelled", "automatic"]
)
def test_legacy_request_during_a_running_exact_review(version_db, finish):
    db = version_db
    assert enqueue(db)
    active = db.claim_next_review_job()
    assert active and not active.force_full_review

    manual = finish != "automatic"
    assert db.enqueue_review_job(
        owner=PR.owner,
        repo=PR.repo,
        pr_number=PR.number,
        head_sha=PR.head_sha,
        pr_url=PR.url,
        pr_title=PR.title,
        installation_id=20,
        is_private=True,
        manual_since=time.time() if manual else None,
        reaudit=manual,
    )
    legacy = db.claim_next_review_job()
    assert legacy and not legacy.snapshot_data

    # A webhook repeats the same immutable pair while both workers have a claim.
    enqueue(db)
    enqueue(db)
    assert db.get_review_job(active.id).status == "running"
    assert db.get_review_job(legacy.id).status == "superseded"
    assert db.claim_next_review_job() is None

    if finish == "private":
        db.finish_private_review_job(active.id)
    elif finish == "restarted":
        with closing(AppDatabase(db._url, admin_password="test-password")) as restarted:
            assert restarted.recover_interrupted_review_jobs() == 1
    elif finish == "cancelled":
        assert db.cancel_review_job(active.id)
        db.complete_review_job_cancellation(active.id)
        assert db.claim_next_review_job() is None
        assert db.resume_review_job(active.id)
    else:
        db.finish_review_job(
            active.id,
            error="previous attempt failed" if finish in {"failed", "retryable"} else "",
            retry=finish == "retryable",
        )

    follow_up = db.claim_next_review_job()
    if manual:
        assert follow_up is not None, "the accepted manual re-audit must survive its predecessor"
        assert (follow_up.id, follow_up.base_sha, follow_up.head_sha) == (
            active.id,
            PR.base_sha,
            PR.head_sha,
        )
        assert bool(follow_up.force_full_review) == (finish != "cancelled")
        assert not follow_up.publish_on_return
        assert follow_up.attempts == 1
        db.finish_review_job(follow_up.id)
    else:
        assert follow_up is None

    enqueue(db)
    assert db.claim_next_review_job() is None
