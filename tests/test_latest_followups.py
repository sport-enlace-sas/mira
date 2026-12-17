"""Only an eligible, current PR revision can spend AI or publish follow-ups."""

import json
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.ai.store import AIStore
from mira.core.finding_work import _consume_finding, process_claim, queue_records
from mira.core.report_delivery import attempt_report_delivery
from mira.core.saved_finding_verifier import FindingCitationMismatch
from mira.exceptions import ReviewSnapshotChanged
from tests import test_finding_queue as findings
from tests import test_review_admission as admission
from tests.test_finding_work import draft

version_db = admission.version_db
PR = admission.PR
RETARGET = replace(PR, base_sha=admission.BASE_B)


@pytest.fixture
def followups(version_db, tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    store = AIStore(version_db, tmp_path / "ai")
    assert admission.enqueue(version_db)
    parent = version_db.claim_next_review_job()
    version_db.finish_review_job(parent.id)
    return store, parent.id


def _report(pr=PR):
    return {
        "pr": asdict(pr),
        "installation_id": 20,
        "technical_duration_ms": 100,
        "diagram_requested": False,
        "messages": [{"role": "user", "content": "Summarize the change."}],
        "product_format": 1,
    }


def _group(store, job, *, attach=True, candidates=("a",)):
    manifest, context, records = findings.admission(
        "audit", repo="repo", number=5, job=job, head="a", base="1", candidates=candidates
    )
    context.update(pr=asdict(PR), installation_id=20, initial_comment_id=91)
    store.enqueue_finding_verifications(manifest, context, records)
    if attach:
        store.attach_finding_delivery("audit", comment_id=91)


@pytest.mark.parametrize("invalid", ["orphan", "superseded", "historical", "observation", "pair"])
def test_followups_require_an_admitted_current_pair(followups, invalid):
    store, job = followups
    if invalid == "orphan":
        job += 10
    elif invalid == "superseded":
        store.execute("UPDATE mira_review_jobs SET status='superseded'")
    elif invalid == "historical":
        store.execute("UPDATE mira_review_jobs SET historical=1")
    elif invalid == "observation":
        # A rolling deployment may not have updated the historical flag yet.
        store.execute(
            "INSERT INTO mira_review_pr_observations VALUES('github','acme','repo',5,?,?,1,101)",
            (PR.head_sha, RETARGET.base_sha),
        )
    report = _report(RETARGET if invalid == "pair" else PR)
    store.enqueue_review_report(job, report)
    assert store.claim_review_report() is None
    assert not store.review_report_delivery_allowed(job, report)
    assert store.review_report_summaries([job])[job]["attempts"] == 0
    if invalid != "pair":
        assert store.review_report_is_historical(job)
        _group(store, job)
        assert not store.finding_group_is_current("audit")
        assert store.pending_finding_publications() == []
        for lane in ("any", "current", "new_current", "history"):
            assert store.claim_finding_verification(lane=lane) is None


def test_newer_native_admission_wins_until_the_next_live_observation(followups):
    store, job = followups
    store.enqueue_review_report(job, _report())
    _group(store, job)
    assert admission.enqueue(store.db, RETARGET, 101)
    newer = store.db.claim_next_review_job()
    store.db.finish_review_job(newer.id)
    store.enqueue_review_report(newer.id, _report(RETARGET))
    # Legacy installations can have multiple completed, nonhistorical jobs.
    store.execute("UPDATE mira_review_jobs SET historical=0")
    assert store.claim_review_report()[0] == newer.id
    assert not store.claim_review_report()
    assert not store.finding_group_is_current("audit")
    assert not store.claim_finding_verification(lane="current")
    assert not store.claim_finding_verification()
    assert not store.pending_finding_publications()
    assert admission.observe(store.db, PR, time.time())
    store.execute("UPDATE mira_review_jobs SET historical=0")
    assert store.claim_review_report()[0] == job
    assert store.claim_finding_verification()["job_id"] == job


@pytest.mark.parametrize("grouped", [True, False])
def test_retarget_pauses_publications_and_restores_existing_receipts(followups, grouped):
    store, job = followups
    _group(store, job)
    candidate = store.claim_finding_verification()
    assert store.finish_finding_verification(
        "audit", "a", candidate["claim_token"], {"disposition": "confirmed"}
    )
    claim = store.claim_finding_review if grouped else store.claim_finding_thread
    assert admission.observe(store.db, RETARGET, time.time())
    assert claim() is None
    assert admission.observe(store.db, PR, time.time())
    [publication] = store.pending_finding_publications()
    delivery = claim()
    token = delivery["claim_token"]
    now = time.time()
    assert admission.observe(store.db, RETARGET, now)
    assert not store.is_finding_publication_current("audit", publication["generation"])
    store.release_finding_publication("audit", publication["generation"])
    assert not store.pending_finding_publications()
    if grouped:
        assert not store.is_finding_review_current("audit", token, 1)
        assert store.finish_finding_review("audit", token, {"a": {"status": "superseded"}})
    else:
        assert not store.is_finding_thread_current("audit", "a", token)
        assert store.finish_finding_thread("audit", "a", token, {"status": "superseded"})
    assert claim() is None
    assert admission.observe(store.db, PR, now + 1)
    returned = claim()
    assert returned["manifest_id"] == "audit"
    receipt = {"status": "posted", "review_id": 99}
    if grouped:
        assert store.finish_finding_review("audit", returned["claim_token"], {"a": receipt})
    else:
        assert store.finish_finding_thread("audit", "a", returned["claim_token"], receipt)
    assert admission.observe(store.db, RETARGET, now + 2)
    assert admission.observe(store.db, PR, now + 3)
    assert claim() is None
    assert store.finding_thread_deliveries("audit")["a"]["review_id"] == 99


@pytest.mark.parametrize("late_attach", [True, False])
def test_restoration_reassigns_an_unsent_thread_from_a_legacy_orphan(
    followups, monkeypatch, late_attach
):
    store, job = followups
    _group(store, job)
    candidate = store.claim_finding_verification()
    assert store.finish_finding_verification(
        "audit", "a", candidate["claim_token"], {"disposition": "confirmed"}
    )
    # Before the upgrade, a newer orphan could take the pending thread for
    # the same head and candidate, even if its job was no longer present.
    with monkeypatch.context() as legacy:
        legacy.delenv("MIRA_LATEST_ONLY")
        store.enqueue_finding_verifications(
            *findings.admission(
                "orphan", repo="repo", number=5, job=job + 10, head="a", base="1", candidates=("a",)
            )
        )
        if not late_attach:
            store.attach_finding_delivery("orphan", comment_id=92)
        orphan = store.claim_finding_verification()
        assert store.finish_finding_verification(
            "orphan", "a", orphan["claim_token"], {"disposition": "confirmed"}
        )
    if late_attach:
        store.attach_finding_delivery("orphan", comment_id=92)
    else:
        assert admission.observe(store.db, PR, time.time())
    claim = store.claim_finding_review()
    assert claim and claim["manifest_id"] == "audit"


def test_supersession_fences_claims_and_recovery(followups):
    store, job = followups
    _group(store, job, attach=False, candidates=("a", "b"))
    assert not store.claim_finding_verification()
    store.execute(
        "INSERT INTO mira_review_pr_observations VALUES('github','acme','repo',5,?,?,1,101)",
        (PR.head_sha, RETARGET.base_sha),
    )
    assert store.recover_finding_delivery_targets() == 0
    now = time.time()
    assert admission.observe(store.db, PR, now)
    assert store.recover_finding_delivery_targets() == 1
    first = store.claim_finding_verification(lane="new_current")
    second = store.claim_finding_verification(lane="current")
    assert admission.observe(store.db, RETARGET, now + 1)
    keys = "audit", "a", first["claim_token"]
    assert not store.renew_finding_claim(*keys, lease_seconds=300)
    assert not store.retry_finding_verification(*keys, "timeout", delay=0)
    assert not store.finish_finding_verification(
        "audit", "b", second["claim_token"], {"disposition": "confirmed"}
    )
    store.execute("UPDATE ai_finding_candidates SET lease_until=0")
    assert not store.claim_finding_verification()
    assert admission.observe(store.db, PR, now + 2)
    assert store.claim_finding_verification()["attempt"] == 2


@pytest.mark.parametrize("before_start", [True, False])
async def test_stale_verifier_releases_ownership_without_retrying(followups, before_start):
    store, job = followups
    _group(store, job)
    claim = store.claim_finding_verification()
    now = time.time()
    if before_start:
        assert admission.observe(store.db, RETARGET, now)

    async def verify():
        if before_start:
            pytest.fail("A stale claim reached the verifier")
        assert admission.observe(store.db, RETARGET, now)
        raise ReviewSnapshotChanged

    await process_claim(store, claim, verify)
    [item] = store.finding_verification_detail("audit")["items"]
    assert item["status"] == "queued" and not item["error"]
    assert item["history"][0]["outcome"] == "superseded"
    assert not store.claim_finding_verification()
    assert admission.observe(store.db, PR, now + 1)
    resumed = store.claim_finding_verification()
    assert resumed["claim_token"] != claim["claim_token"]
    await process_claim(store, resumed, AsyncMock(side_effect=FindingCitationMismatch("invalid")))
    [item] = store.finding_verification_detail("audit")["items"]
    assert item["status"] == "queued" and item["history"][1]["outcome"] == "retry"


async def test_verification_session_checks_the_claim_after_waiting(followups, monkeypatch):
    from mira.ai.runtime import FlowProvider
    from mira.config import LLMConfig

    store, job = followups
    _group(store, job)
    claim = store.claim_finding_verification()
    claim["context"]["scope"] = {}
    claim["candidate"] = next(iter(queue_records([draft()]).values()))
    llm = FlowProvider(SimpleNamespace(), LLMConfig(), "self_critique", {})
    monkeypatch.setattr("mira.llm.create_llm", lambda config: llm)
    ownership = []

    async def verify(*args, **kwargs):
        ownership.append(llm.shared["is_historical"]())
        store.execute("UPDATE ai_finding_candidates SET lease_until=0")
        store.claim_finding_verification()
        ownership.append(llm.shared["is_historical"]())
        raise ReviewSnapshotChanged

    monkeypatch.setattr("mira.core.saved_finding_verifier.verify_saved_finding", verify)
    await _consume_finding(store, SimpleNamespace(get_installation_token=AsyncMock()), claim)
    assert ownership == [False, True]
    [item] = store.finding_verification_detail("audit")["items"]
    assert (item["status"], item["attempt"]) == ("running", 2)


@pytest.mark.parametrize("stage", ["before", "interrupted", "generated"])
async def test_stale_report_resumes_without_repeating_inference(followups, stage):
    store, job = followups
    store.enqueue_review_report(job, _report())
    claim = store.claim_review_report()
    now = time.time()
    if stage == "before":
        assert admission.observe(store.db, RETARGET, now)

    async def generate(messages):
        if stage == "before":
            pytest.fail("A stale report reached the model")
        assert admission.observe(store.db, RETARGET, now)
        if stage == "interrupted":
            raise ReviewSnapshotChanged
        return json.dumps({"summary": "Saved summary"})

    await attempt_report_delivery(
        store, *claim, None, SimpleNamespace(walkthrough=generate), can_continue=lambda: True
    )
    assert not store.claim_review_report()
    assert admission.observe(store.db, PR, now + 1)
    resumed = store.claim_review_report()
    assert resumed and resumed[2]["messages"] == _report()["messages"]
    assert not resumed[2].get("failures")
    llm = SimpleNamespace(
        walkthrough=AsyncMock(return_value=json.dumps({"summary": "New summary"}))
    )
    await attempt_report_delivery(store, *resumed, None, llm)
    assert store.review_report_detail(job)["summary"] == (
        "Saved summary" if stage == "generated" else "New summary"
    )
    assert llm.walkthrough.await_count == int(stage != "generated")


@pytest.mark.parametrize("retarget", [True, False])
async def test_report_stops_after_waiting_for_the_publication_lock(
    followups, monkeypatch, retarget
):
    store, job = followups
    store.enqueue_review_report(job, {**_report(), "summary": "Ready", "comment_id": 99})

    @asynccontextmanager
    async def locked(_name):
        if retarget:
            assert admission.observe(store.db, RETARGET, time.time())
        else:
            # A restart can issue a new attempt for the same exact pair.
            store.recover_review_reports()
            assert store.claim_review_report()[1] == 2
        yield

    monkeypatch.setattr(store, "session_lock", locked)
    provider = SimpleNamespace(edit_audit_comment=AsyncMock(return_value=True))
    await attempt_report_delivery(store, *store.claim_review_report(), provider, None)
    provider.edit_audit_comment.assert_not_awaited()
    assert store.review_report_detail(job)["summary"] == "Ready"
    assert not store.claim_review_report()
