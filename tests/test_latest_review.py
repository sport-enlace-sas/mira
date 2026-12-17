"""Only the current GitHub head and base may consume review capacity."""

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.config import ReviewConfig
from mira.platforms import handlers, server
from tests import test_review_admission as admission

version_db = admission.version_db
PR = admission.PR
B = replace(PR, head_sha=admission.HEAD_B)
C = replace(PR, head_sha=admission.HEAD_C)
RETARGET = replace(C, base_sha=admission.BASE_B)


def test_latest_only_drops_old_and_delayed_jobs_and_keeps_evidence(version_db, monkeypatch):
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    db = version_db
    assert admission.enqueue(db, PR)
    old = db.claim_next_review_job()
    frozen = old.snapshot_data
    assert admission.enqueue(db, B, 101)
    assert not db.is_review_job_current(old.id)
    assert not db.review_historical_delivery_allowed(old.id)
    db.finish_review_job(old.id, error="late failure", retry=True)
    db.complete_review_job_cancellation(old.id)
    assert admission.enqueue(db, RETARGET, 103)
    # Two delayed webhooks, including the same head on a different base.
    assert admission.enqueue(db, C, 102)
    assert not admission.enqueue(db, PR, 100)
    jobs = db.list_review_jobs(prioritize_active=True)
    assert len(jobs) == 4
    assert [(j.head_sha, j.base_sha) for j in jobs if j.status == "pending"] == [
        (RETARGET.head_sha, RETARGET.base_sha)
    ]
    assert all(j.historical and j.status == "superseded" for j in jobs[1:])
    assert db.get_review_job_request(old.id).snapshot_data == frozen
    assert db.get_review_job(old.id).attempts == 1
    assert not db.retry_review_job(old.id)
    assert not db.resume_review_job(old.id)
    assert db.claim_next_review_job(prefer_history=True).base_sha == RETARGET.base_sha
    assert not db.has_claimable_review_jobs()
    assert db.claim_next_review_job() is None


def test_latest_only_retires_existing_handoff_on_restart_and_restores_only_live_pair(
    version_db, monkeypatch
):
    db = version_db
    monkeypatch.delenv("MIRA_LATEST_ONLY", raising=False)
    assert admission.enqueue(db, PR)
    old = db.claim_next_review_job()
    assert admission.enqueue(db, B, 101)
    db.defer_busy_review_job(old.id, to_history=True, preserve_attempt=True)
    live = db.claim_next_review_job()
    assert live.head_sha == B.head_sha
    db.finish_review_job(live.id)
    assert db.get_review_job(old.id).error == "history_handoff"
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    assert not db.has_claimable_review_jobs()
    assert db.recover_interrupted_review_jobs() == 0
    assert db.get_review_job(old.id).status == "superseded"
    assert db.list_review_jobs(limit=1, prioritize_active=True)[0].id == live.id
    assert not db.claim_next_review_job(prefer_history=True)
    now = time.time() + 1
    assert admission.observe(db, PR, now)
    assert not admission.observe(db, B, now - 0.1)
    restored = db.claim_next_review_job()
    assert restored.id == old.id and not restored.historical
    assert db.get_review_job(live.id).status == "completed"
    assert db.get_review_job(live.id).historical
    assert not db.claim_next_review_job()


def test_latest_only_force_push_back_waits_for_old_worker_cleanup(version_db, monkeypatch):
    db = version_db
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    assert admission.enqueue(db, PR)
    old = db.claim_next_review_job()
    assert admission.enqueue(db, B, 101)
    assert admission.observe(db, PR, time.time() + 1)
    assert not db.is_review_job_current(old.id)
    assert db.claim_next_review_job() is None
    db.complete_review_job_cancellation(old.id)
    returned = db.claim_next_review_job()
    assert returned.id == old.id
    assert db.cancel_review_job(old.id)
    db.complete_review_job_cancellation(old.id)
    assert admission.observe(db, B, time.time() + 2)
    assert admission.observe(db, PR, time.time() + 3)
    assert db.get_review_job(old.id).error == "cancelled_by_user"
    assert db.claim_next_review_job() is None


async def test_latest_only_worker_discovers_missed_base_change_before_inference(
    version_db, monkeypatch
):
    db = version_db
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    assert admission.enqueue(db, C)
    old = db.claim_next_review_job()
    provider = SimpleNamespace(get_pr_info=AsyncMock(return_value=RETARGET))
    run = AsyncMock()
    monkeypatch.setattr(handlers, "run_pr_review", run)
    policy = ReviewConfig(queue_workers=4, adaptive_audit=True, exact_coverage=True)
    await server._run_cancellable_review(db, old, provider, "mira", policy=policy, worker=4)
    run.assert_not_awaited()
    assert db.get_review_job(old.id).status == "superseded"
    current = db.claim_next_review_job()
    assert current.base_sha == RETARGET.base_sha and current.head_sha == C.head_sha
    assert not db.claim_next_review_job(prefer_history=True)


async def test_latest_only_session_rejects_a_replaced_claim_without_fallback(
    version_db, tmp_path, monkeypatch
):
    from mira.ai.runtime import AIRuntime
    from mira.ai.store import AIStore
    from mira.config import LLMConfig
    from mira.exceptions import ReviewSnapshotChanged
    from tests.test_ai_vault_flows import FakeProvider, chain, connection

    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    store = AIStore(version_db, tmp_path / "ai")
    cid, credential = connection(store)
    chain(store, cid, models=("primary", "fallback"))
    runtime = AIRuntime(store)
    waiting, stale = asyncio.Event(), asyncio.Event()
    infer = AsyncMock(return_value='{"ok":true}')

    @asynccontextmanager
    async def broker(connection, config, credential_id):
        waiting.set()
        async with store.session_lock(credential_id):
            yield FakeProvider(infer)

    runtime.broker.provider = broker
    llm = runtime.provider(LLMConfig(ai_scenario="self_critique"))
    llm.shared.update(job_id="42", worker=5, finding_verification=True, is_historical=stale.is_set)
    async with asyncio.timeout(6):
        async with store.session_lock(credential):
            task = asyncio.create_task(llm.complete([{"role": "user", "content": "old"}]))
            await waiting.wait()
            stale.set()
        with pytest.raises(ReviewSnapshotChanged):
            await task
    infer.assert_not_awaited()
    (run,) = store.runs("42")
    assert run["status"] == "cancelled" and len(run["steps"]) == 1
    assert runtime.worker_connection_free(cid)


def test_latest_only_cancelled_worker_blocks_only_its_pr_until_release(version_db, monkeypatch):
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    db = version_db
    assert admission.enqueue(db, PR)
    old = db.claim_next_review_job()
    assert admission.enqueue(db, B, 101)
    assert not db.has_claimable_review_jobs()
    assert admission.enqueue(db, replace(PR, repo="other"), 102)
    unrelated = db.claim_next_review_job()
    assert unrelated.repo == "other"
    assert not db.claim_next_review_job()
    db.complete_review_job_cancellation(old.id)
    assert db.claim_next_review_job().head_sha == B.head_sha


async def test_latest_only_webhook_does_not_download_a_superseded_diff(version_db, monkeypatch):
    from mira.platforms.github import webhook

    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    db = version_db
    assert admission.enqueue(db, PR)
    assert admission.enqueue(db, B, 101)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    provider = SimpleNamespace(get_review_snapshot=AsyncMock())
    monkeypatch.setattr(webhook, "create_provider", lambda *_: provider)
    auth = SimpleNamespace(
        get_pull=AsyncMock(
            return_value={"state": "open", "head": {"sha": B.head_sha}, "base": {"sha": B.base_sha}}
        ),
        get_installation_token=AsyncMock(),
    )
    payload = {"installation": {"id": 20}}
    await webhook._capture_admitted_snapshot(PR, auth, payload, ReviewConfig())
    provider.get_review_snapshot.assert_not_awaited()
    await webhook._capture_admitted_snapshot(B, auth, payload, ReviewConfig())
    provider.get_review_snapshot.assert_awaited_once_with(B, fallback_exclusions=None, archive=True)
    assert db.claim_next_review_job().head_sha == B.head_sha


async def test_latest_only_live_observation_recovers_a_missed_push_but_respects_opt_out(
    version_db, monkeypatch
):
    from mira.config import MiraConfig
    from mira.platforms.github import webhook

    db = version_db
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    monkeypatch.delenv("MIRA_LIVE_TRIAL_ID", raising=False)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    policy = ReviewConfig(
        exact_coverage=True, exact_review_strategy="v4", synchronize_debounce_seconds=0
    )
    monkeypatch.setattr(webhook, "load_config", lambda: MiraConfig(review=policy))
    repo = {"full_name": "acme/repo", "name": "repo", "owner": {"login": "acme"}, "private": True}
    payload = {
        "action": "synchronize",
        "installation": {"id": 20},
        "repository": repo,
        "pull_request": {"number": 5, "head": {"sha": PR.head_sha}, "base": {"sha": PR.base_sha}},
    }
    assert admission.enqueue(db, PR)
    live = {
        "number": 5,
        "state": "open",
        "head": {"sha": B.head_sha, "repo": repo},
        "base": {"sha": B.base_sha, "repo": repo},
        "user": {"login": "author"},
    }
    auth = SimpleNamespace(
        get_pull=AsyncMock(return_value=live), get_bot_identity=AsyncMock(return_value="mira")
    )
    await webhook._observe_review_version(auth, payload, "acme", "repo", 5)
    job = db.claim_next_review_job()
    assert job and job.head_sha == B.head_sha and job.base_sha == B.base_sha
    db.finish_review_job(job.id)
    for change in (
        {"body": "@mira ignore"},
        {"labels": [{"name": "mira-paused"}]},
        {"head": {"repo": {"full_name": "user/fork"}, "sha": C.head_sha}},
    ):
        auth.get_pull.return_value = {**live, "head": {"sha": C.head_sha, "repo": repo}, **change}
        await webhook._observe_review_version(auth, payload, "acme", "repo", 5)
        assert not db.has_claimable_review_jobs()
    assert len(db.list_review_jobs()) == 2


async def test_latest_only_observation_never_reactivates_a_paused_pair_or_retires_on_partial_data(
    version_db, monkeypatch
):
    from mira.platforms.github import webhook

    db = version_db
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    assert admission.enqueue(db, PR)
    assert admission.enqueue(db, B, 101)
    payload = {
        "action": "synchronize",
        "installation": {"id": 20},
        "pull_request": {"number": 5, "head": {"sha": PR.head_sha}, "base": {"sha": PR.base_sha}},
    }
    auth = SimpleNamespace(
        get_pull=AsyncMock(return_value={"state": "open", "head": {"sha": PR.head_sha}}),
        get_bot_identity=AsyncMock(return_value="mira"),
    )
    await webhook._observe_review_version(auth, payload, "acme", "repo", 5)
    assert db.has_claimable_review_jobs()
    auth.get_pull.return_value = {
        **payload["pull_request"],
        "state": "open",
        "body": "@mira ignore",
    }
    await webhook._observe_review_version(auth, payload, "acme", "repo", 5)
    assert not db.has_claimable_review_jobs()
    assert admission.observe(db, B, time.time())
    job = db.claim_next_review_job()
    assert job.head_sha == B.head_sha
    provider = SimpleNamespace(
        get_pr_info=AsyncMock(return_value=replace(PR, labels=("mira-paused",)))
    )
    monkeypatch.setattr(handlers, "run_pr_review", AsyncMock())
    await server._run_cancellable_review(
        db, job, provider, "mira", policy=ReviewConfig(adaptive_audit=True, exact_coverage=True)
    )
    assert not db.claim_next_review_job()


async def test_latest_only_keeps_an_explicit_review_rest_and_recovers_late_draft_event(
    version_db, monkeypatch
):
    from mira.config import MiraConfig
    from mira.platforms.github import webhook

    db = version_db
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    policy = ReviewConfig(
        exact_coverage=True, exact_review_strategy="v4", synchronize_debounce_seconds=0
    )
    monkeypatch.setattr(webhook, "load_config", lambda: MiraConfig(review=policy))
    paused = replace(PR, labels=("mira-paused",))
    assert admission.enqueue(db, paused, manual_since=time.time(), resume=True)
    repo = {"full_name": "acme/repo", "name": "repo", "owner": {"login": "acme"}}
    live = {
        "number": 5,
        "state": "open",
        "head": {"sha": PR.head_sha, "repo": repo},
        "base": {"sha": PR.base_sha, "repo": repo},
        "labels": [{"name": "mira-paused"}],
    }
    auth = SimpleNamespace(
        get_pull=AsyncMock(return_value=live), get_bot_identity=AsyncMock(return_value="mira")
    )
    payload = {
        "action": "converted_to_draft",
        "installation": {"id": 20},
        "repository": repo,
        "pull_request": live,
    }
    await webhook._observe_review_version(auth, payload, "acme", "repo", 5)
    job = db.claim_next_review_job()
    assert job and not job.force_full_review
    run = AsyncMock(return_value=True)
    monkeypatch.setattr(handlers, "run_pr_review", run)
    provider = SimpleNamespace(get_pr_info=AsyncMock(return_value=paused))
    await server._run_cancellable_review(db, job, provider, "mira", policy=policy)
    run.assert_awaited_once()
    db.finish_review_job(job.id)
    live["labels"] = []
    live["head"]["sha"] = B.head_sha
    payload["pull_request"] = {**live, "draft": True}
    await webhook._observe_review_version(auth, payload, "acme", "repo", 5)
    next_job = db.claim_next_review_job()
    assert next_job and next_job.head_sha == B.head_sha
