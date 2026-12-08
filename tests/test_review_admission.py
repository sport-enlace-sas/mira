"""Regression cases for immutable review versions and lifecycle ordering."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

from mira.config import MiraConfig, ReviewConfig
from mira.dashboard.db import AppDatabase
from mira.models import PRInfo
from mira.platforms import handlers, server
from mira.platforms.github import webhook

HEAD_A, HEAD_B, HEAD_C = (char * 40 for char in "abc")
BASE_A, BASE_B = (char * 40 for char in "12")
PR = PRInfo(
    "Original",
    "",
    "main",
    "feature",
    "https://github.com/acme/repo/pull/5",
    5,
    "acme",
    "repo",
    head_sha=HEAD_A,
    base_sha=BASE_A,
)


def enqueue(db, pr=PR, when=100.0, **options):
    return db.enqueue_review_job(
        owner=pr.owner,
        repo=pr.repo,
        pr_number=pr.number,
        head_sha=pr.head_sha,
        pr_url=pr.url,
        pr_title=pr.title,
        installation_id=20,
        is_private=True,
        snapshot_data=json.dumps(asdict(pr)),
        version_time=when,
        **options,
    )


def observe(db, pr, when, *, eligible=True):
    return db.observe_review_version(
        pr.owner,
        pr.repo,
        pr.number,
        head=pr.head_sha,
        base=pr.base_sha,
        eligible=eligible,
        checked_at=when,
    )


def test_equal_second_out_of_order_force_back_and_reopen_preserve_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: 100.0)
    db = AppDatabase(str(tmp_path / "app.db"))
    assert enqueue(db)
    assert enqueue(db, replace(PR, head_sha=HEAD_C), 101, previous_sha=HEAD_B)
    assert enqueue(db, replace(PR, head_sha=HEAD_B), 101, previous_sha=HEAD_A)
    assert observe(db, replace(PR, head_sha=HEAD_C), 102.1)
    assert not observe(db, replace(PR, head_sha=HEAD_B), 102)
    current = db.claim_next_review_job()
    assert current and current.head_sha == HEAD_C and db.review_publication_allowed(current.id)
    assert db.cancel_review_job(current.id)
    db.complete_review_job_cancellation(current.id)

    # GitHub can force-push back to a pair that was already admitted.
    assert not enqueue(db, PR, 103, previous_sha=HEAD_C)
    assert observe(db, PR, 103.5)
    returned = db.claim_next_review_job()
    assert returned and returned.head_sha == HEAD_A and not returned.historical
    db.finish_review_job(returned.id)

    # Closed → ready at the same pair updates eligibility without resetting the audit.
    assert observe(db, PR, 104, eligible=False)
    assert not enqueue(db, PR, 104, allow_reopen=True)
    assert observe(db, PR, 104.5)
    assert not observe(db, PR, 104.1, eligible=False)
    previous = db.get_review_job(returned.id)
    assert (
        previous
        and previous.status == "completed"
        and previous.attempts == 1
        and not previous.historical
    )
    cancelled = db.get_review_job(current.id)
    assert cancelled and cancelled.status == "cancelled" and cancelled.error == "cancelled_by_user"
    remaining = db.claim_next_review_job()
    assert remaining and remaining.head_sha == HEAD_B and remaining.historical


def test_inflight_observation_cannot_replace_a_newer_foreground_admission(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    db = AppDatabase(str(tmp_path / "app.db"))
    assert enqueue(db)
    now[0] = 101.0
    assert enqueue(db, replace(PR, head_sha=HEAD_B), 101, previous_sha=HEAD_A)
    assert not observe(db, PR, 100.5)
    assert not observe(db, PR, 100.7, eligible=False)
    current = db.claim_next_review_job()
    assert current and current.head_sha == HEAD_B and not current.historical


def test_sqlite_pair_migration_keeps_legacy_rows_and_frozen_payloads_after_restart(tmp_path):
    db_path = str(tmp_path / "app.db")
    db = AppDatabase(db_path)
    legacy_args = {
        "owner": "acme",
        "repo": "repo",
        "pr_number": 5,
        "head_sha": HEAD_A,
        "pr_url": PR.url,
        "pr_title": "Legacy",
        "installation_id": 20,
        "is_private": True,
    }
    assert db.enqueue_review_job(**legacy_args)
    legacy = db.claim_next_review_job()
    assert legacy and legacy.base_sha == ""
    db.finish_review_job(legacy.id)
    assert enqueue(db)
    assert enqueue(db, replace(PR, base_sha=BASE_B, title="Retargeted"), 101)
    db.close()

    restarted = AppDatabase(db_path)
    assert not enqueue(restarted, replace(PR, title="Updated late"), 102)
    assert not restarted.enqueue_review_job(**legacy_args)
    rows = {job.base_sha: job for job in restarted.list_review_jobs()}
    assert set(rows) == {"", BASE_A, BASE_B}
    assert rows[""].id == legacy.id and rows[""].status == "completed"
    old = restarted.get_review_job_request(rows[BASE_A].id)
    assert old and json.loads(old.snapshot_data)["title"] == PR.title and old.historical
    current = restarted.claim_next_review_job()
    assert current and current.base_sha == BASE_B and current.head_sha == HEAD_A


async def test_lifecycle_webhooks_confirm_live_state_and_never_admit_a_draft(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "app.db"))
    config = MiraConfig(review=ReviewConfig(adaptive_audit=True, exact_coverage=True))
    monkeypatch.setattr(webhook, "load_config", lambda: config)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    monkeypatch.setattr(webhook, "handle_pr_review_meta", AsyncMock())
    monkeypatch.setattr(webhook, "_record_pr_contribution", lambda *_: None)
    fake_provider = SimpleNamespace(get_review_snapshot=AsyncMock())
    monkeypatch.setattr(webhook, "create_provider", lambda *_: fake_provider)
    live = {"state": "open", "draft": False, "head": {"sha": HEAD_A}, "base": {"sha": BASE_A}}
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"),
        get_installation_token=AsyncMock(),
        get_pull=AsyncMock(return_value=live),
    )

    def payload(action, *, draft=False, sha=HEAD_A):
        return {
            "action": action,
            "repository": {"name": "repo", "owner": {"login": "acme"}},
            "installation": {"id": 20},
            "pull_request": {
                "draft": draft,
                "number": 5,
                "head": {"sha": sha},
                "base": {"sha": BASE_A},
            },
        }

    ready = BackgroundTasks()
    assert (
        await webhook.dispatch_github_event(
            "pull_request", payload("ready_for_review"), auth, "mira", ready
        )
        == "processing"
    )
    [ready_job] = db.list_review_jobs()
    assert ready_job.base_sha == BASE_A
    await ready()

    close = BackgroundTasks()
    await webhook.dispatch_github_event("pull_request", payload("closed"), auth, "mira", close)
    await close()  # Delayed delivery. GitHub already says open.
    assert not db.get_review_job(ready_job.id).historical

    live["draft"] = True
    draft_event = BackgroundTasks()
    await webhook.dispatch_github_event(
        "pull_request", payload("converted_to_draft", draft=True), auth, "mira", draft_event
    )
    await draft_event()
    assert (
        await webhook.dispatch_github_event(
            "pull_request",
            payload("synchronize", draft=True, sha=HEAD_B),
            auth,
            "mira",
            BackgroundTasks(),
        )
        == "ignored"
    )
    [historical] = db.list_review_jobs()
    assert (
        historical.historical and historical.status == "pending" and historical.id == ready_job.id
    )


async def test_worker_retains_old_pair_and_admits_live_base_drift_as_distinct_job(
    tmp_path, monkeypatch
):
    db = AppDatabase(str(tmp_path / "app.db"))
    assert enqueue(db)
    old = db.claim_next_review_job()
    assert old is not None
    live = replace(PR, base_sha=BASE_B)
    provider = SimpleNamespace(get_pr_info=AsyncMock(return_value=live))

    async def run(*_args, pr_info, publish_guard, snapshot_guard, **_kwargs):
        assert pr_info.base_sha == BASE_A
        assert await snapshot_guard()
        assert not publish_guard()
        return True

    monkeypatch.setattr(handlers, "run_pr_review", run)
    assert await server._run_cancellable_review(
        db, old, provider, "mira", policy=ReviewConfig(adaptive_audit=True, exact_coverage=True)
    )
    current = db.claim_next_review_job()
    assert current and current.id != old.id and current.head_sha == old.head_sha
    assert current.base_sha == BASE_B and db.review_publication_allowed(current.id)


async def test_live_worker_hands_off_changed_base_before_inference(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "app.db"))
    assert enqueue(db)
    old = db.claim_next_review_job(current_only=True)
    live = replace(PR, base_sha=BASE_B)
    provider = SimpleNamespace(get_pr_info=AsyncMock(return_value=live))
    run = AsyncMock()
    monkeypatch.setattr(handlers, "run_pr_review", run)
    policy = ReviewConfig(queue_workers=4, adaptive_audit=True, exact_coverage=True)
    assert not await server._run_cancellable_review(
        db, old, provider, "mira", policy=policy, worker=3
    )
    run.assert_not_awaited()
    assert db.review_historical_delivery_allowed(old.id)
    db.defer_busy_review_job(old.id, to_history=True)
    assert db.get_review_job(old.id).attempts == 0
    assert db.get_review_job(old.id).error == "history_handoff"
    assert db.claim_next_review_job(current_only=True).base_sha == BASE_B
    archived = db.claim_next_review_job(prefer_history=True)
    assert archived.id == old.id and archived.base_sha == BASE_A and archived.historical
    assert not db.review_publication_allowed(archived.id)
    assert db.claim_next_review_job() is None
    db.close()


@pytest.mark.asyncio
async def test_frozen_worker_keeps_review_private_when_github_is_unreachable(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "app.db"))
    assert enqueue(db)
    job = db.claim_next_review_job()
    assert job is not None
    provider = SimpleNamespace(get_pr_info=AsyncMock(side_effect=TimeoutError))

    async def run(
        *_args,
        pr_info,
        publish_guard,
        snapshot_guard,
        historical_delivery_guard,
        private_delivery_guard,
        **_kwargs,
    ):
        assert pr_info.head_sha == HEAD_A and pr_info.base_sha == BASE_A
        assert await snapshot_guard()
        assert private_delivery_guard()
        assert not publish_guard() and not historical_delivery_guard()
        assert db.cancel_review_job(job.id)
        assert not await snapshot_guard()
        assert not private_delivery_guard()
        return True

    monkeypatch.setattr(handlers, "run_pr_review", run)
    assert await server._run_cancellable_review(
        db, job, provider, "mira", policy=ReviewConfig(adaptive_audit=True, exact_coverage=True)
    )
    assert db.get_review_job(job.id).error == "cancelled_by_user"


def test_postgres_pair_migration_keeps_old_key_until_activation_and_preserves_ids():
    dsn = os.environ.get("MIRA_ADMISSION_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Dedicated PostgreSQL database is not configured")
    from psycopg import sql

    from mira.db.postgres import connect

    schema = f"fixture_{uuid4().hex}"
    with connect(dsn) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        scoped_dsn = (
            f"{dsn}{'&' if '?' in dsn else '?'}{urlencode({'options': '-csearch_path=' + schema})}"
        )
        try:
            db = AppDatabase(scoped_dsn)
            with connect(scoped_dsn) as scoped:
                [prior_constraint] = scoped.execute(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid='mira_review_jobs'::regclass AND contype='u'"
                ).fetchone()
                assert prior_constraint == "UNIQUE (platform, owner, repo, pr_number, head_sha)"
                # This is the previous build's conflict target during a rolling start.
                scoped.execute(
                    "INSERT INTO mira_review_jobs (platform,owner,repo,pr_number,head_sha,pr_url) "
                    "VALUES ('github','acme','repo',5,%s,%s) "
                    "ON CONFLICT (platform,owner,repo,pr_number,head_sha) DO NOTHING",
                    (HEAD_A, PR.url),
                )
            [legacy] = db.list_review_jobs()
            assert enqueue(db)
            assert enqueue(db, replace(PR, base_sha=BASE_B), 101)
            assert not enqueue(db)
            rows = db.list_review_jobs()
            assert {job.base_sha for job in rows} == {"", BASE_A, BASE_B}
            assert next(job.id for job in rows if not job.base_sha) == legacy.id
            db.close()
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
