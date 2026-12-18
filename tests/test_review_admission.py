"""Regression cases for immutable review versions and lifecycle ordering."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode
from uuid import uuid4

import pytest
import yaml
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


@pytest.fixture
def corporate_policy():
    path = Path(__file__).resolve().parents[1] / "deploy/inlaze-advisory.yaml"
    config = MiraConfig.model_validate(yaml.safe_load(path.read_text()))
    assert config.review.exact_coverage and config.review.full_revalidation_on_synchronize
    assert not config.review.adaptive_audit
    return config


@pytest.fixture(params=["sqlite", "postgres"])
def version_db(request, tmp_path):
    if request.param == "sqlite":
        db = AppDatabase(str(tmp_path / "versions.db"), admin_password="test-password")
        try:
            yield db
        finally:
            db.close()
        return
    dsn = os.getenv("MIRA_ADMISSION_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Dedicated PostgreSQL database is not configured")
    from psycopg import sql

    from mira.db.postgres import connect

    schema = "versions_" + uuid4().hex
    with connect(dsn) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        scoped = (
            f"{dsn}{'&' if '?' in dsn else '?'}{urlencode({'options': '-csearch_path=' + schema})}"
        )
        try:
            db = AppDatabase(scoped, admin_password="test-password")
            try:
                yield db
            finally:
                db.close()
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


async def test_corporate_pushes_retarget_and_close_retain_each_ready_pair(
    version_db, monkeypatch, corporate_policy
):
    db = version_db
    monkeypatch.delenv("MIRA_LIVE_TRIAL_ID", raising=False)
    monkeypatch.setattr(webhook, "load_config", lambda: corporate_policy)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    monkeypatch.setattr(webhook, "handle_pr_review_meta", AsyncMock())
    monkeypatch.setattr(webhook, "_record_pr_contribution", lambda *_: None)
    provider = SimpleNamespace(get_review_snapshot=AsyncMock())
    monkeypatch.setattr(webhook, "create_provider", lambda *_: provider)
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"), get_installation_token=AsyncMock()
    )
    repository = {"owner": {"login": "acme"}, "name": "repo", "full_name": "acme/repo"}

    async def deliver(action, head, base, *, draft=False):
        pr = {
            "number": 5,
            "state": "closed" if action == "closed" else "open",
            "draft": draft,
            "head": {"sha": head},
            "base": {"sha": base},
        }
        auth.get_pull = AsyncMock(return_value=pr)
        payload = {
            "action": action,
            "repository": repository,
            "installation": {"id": 20},
            "pull_request": pr,
        }
        if action == "edited":
            payload["changes"] = {"base": {"ref": {"from": "old-target"}}}
        tasks = BackgroundTasks()
        outcome = await webhook.dispatch_github_event("pull_request", payload, auth, "mira", tasks)
        await tasks()
        return outcome

    await deliver("opened", HEAD_A, BASE_A)
    old = db.claim_next_review_job()
    await deliver("synchronize", HEAD_B, BASE_A)
    assert db.get_review_job(old.id).status == "running"
    assert db.review_historical_delivery_allowed(old.id) and not db.review_publication_allowed(
        old.id
    )
    await deliver("edited", HEAD_B, BASE_B)
    await deliver("converted_to_draft", HEAD_B, BASE_B, draft=True)
    assert await deliver("synchronize", HEAD_C, BASE_B, draft=True) == "ignored"
    await deliver("closed", HEAD_B, BASE_B)
    rows = db.list_review_jobs()
    assert {(j.head_sha, j.base_sha) for j in rows} == {
        (HEAD_A, BASE_A),
        (HEAD_B, BASE_A),
        (HEAD_B, BASE_B),
    }
    assert all(j.historical for j in rows)
    assert all(db.get_review_job_request(j.id).snapshot_data for j in rows)
    assert [call.args[0].head_sha for call in provider.get_review_snapshot.await_args_list] == [
        HEAD_A,
        HEAD_B,
        HEAD_B,
    ]


async def test_corporate_manual_reaudit_and_worker_retarget_keep_their_pairs(
    tmp_path, monkeypatch, corporate_policy
):
    from mira.dashboard import api
    from mira.dashboard.routers import contingency
    from mira.platforms.github.pr_target import PullTarget

    db = AppDatabase(str(tmp_path / "manual.db"))
    monkeypatch.delenv("MIRA_LIVE_TRIAL_ID", raising=False)
    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setattr(contingency, "load_config", lambda: corporate_policy)
    target = PullTarget(
        "acme",
        "repo",
        5,
        HEAD_A,
        BASE_A,
        "main",
        "Audit",
        20,
        True,
        False,
        False,
        "dev",
        "",
        frozenset(),
    )
    contingency.enqueue_resolved_review(target, 100, reaudit=True)
    old = db.claim_next_review_job()
    assert old and (old.head_sha, old.base_sha) == (HEAD_A, BASE_A)
    provider = SimpleNamespace(get_pr_info=AsyncMock(return_value=replace(PR, base_sha=BASE_B)))
    run = AsyncMock(return_value=True)
    monkeypatch.setattr(handlers, "run_pr_review", run)
    assert not await server._run_cancellable_review(
        db, old, provider, "mira", worker=1, policy=corporate_policy.review
    )
    run.assert_not_awaited()
    live = db.claim_next_review_job(current_only=True)
    assert live and (live.head_sha, live.base_sha) == (HEAD_A, BASE_B)
    assert db.review_historical_delivery_allowed(old.id)


@pytest.mark.parametrize("same_head", [False, True])
async def test_corporate_legacy_job_hands_off_only_the_verified_live_pair(
    version_db, monkeypatch, corporate_policy, same_head
):
    db = version_db
    db.enqueue_review_job(
        owner=PR.owner,
        repo=PR.repo,
        pr_number=PR.number,
        head_sha=HEAD_A,
        pr_url=PR.url,
        pr_title=PR.title,
        installation_id=20,
        is_private=True,
        manual_since=100,
        reaudit=True,
    )
    old = db.claim_next_review_job()
    live = replace(PR, head_sha=HEAD_A if same_head else HEAD_B, base_sha=BASE_B)
    provider = SimpleNamespace(get_pr_info=AsyncMock(return_value=live))
    run = AsyncMock(return_value=True)
    monkeypatch.setattr(handlers, "run_pr_review", run)
    assert await server._run_cancellable_review(
        db, old, provider, "mira", policy=corporate_policy.review
    )
    run.assert_not_awaited()
    rows = sorted(db.list_review_jobs(), key=lambda job: job.id)
    assert [(j.head_sha, j.base_sha, j.status) for j in rows] == [
        (HEAD_A, "", "superseded"),
        (live.head_sha, BASE_B, "pending"),
    ]
    transferred = db.get_review_job_request(rows[1].id)
    assert json.loads(transferred.snapshot_data)["base_sha"] == BASE_B
    assert transferred.force_full_review == same_head


@pytest.mark.parametrize("already_pinned,manual", [(False, False), (True, False), (True, True)])
def test_current_pair_admission_fences_a_running_old_worker_even_on_redelivery(
    version_db, already_pinned, manual
):
    db = version_db
    if already_pinned:
        assert enqueue(db)
        done = db.claim_next_review_job()
        db.finish_review_job(done.id)
    assert db.enqueue_review_job(
        owner=PR.owner,
        repo=PR.repo,
        pr_number=PR.number,
        head_sha=HEAD_A,
        pr_url=PR.url,
        pr_title=PR.title,
        installation_id=20,
        is_private=True,
        manual_since=time.time() if manual else None,
        reaudit=manual,
    )
    legacy = db.claim_next_review_job()
    assert legacy and not legacy.snapshot_data
    enqueue(db)
    assert not db.is_review_job_current(legacy.id)
    assert db.get_review_job(legacy.id).status == "superseded"
    pending = db.claim_next_review_job()
    if manual or not already_pinned:
        assert pending and pending.base_sha == BASE_A and pending.force_full_review == manual
    else:
        assert pending is None


async def test_unversioned_thread_reply_keeps_the_existing_learning_mode(monkeypatch):
    from mira.analysis import thread_learning

    monkeypatch.setattr(webhook, "load_config", MiraConfig)
    monkeypatch.delenv("MIRA_LIVE_TRIAL_ID", raising=False)
    auth = SimpleNamespace(get_bot_identity=AsyncMock(return_value="mira"))
    learning = AsyncMock()
    monkeypatch.setattr(thread_learning, "handle_github_thread_learning", learning)
    tasks = BackgroundTasks()
    payload = {
        "action": "created",
        "comment": {"in_reply_to_id": 11, "body": "Human response", "user": {"login": "dev"}},
    }
    assert (
        await webhook.dispatch_github_event(
            "pull_request_review_comment", payload, auth, "mira", tasks
        )
        == "processing"
    )
    await tasks()
    learning.assert_awaited_once()


async def test_corporate_thread_reply_waits_for_the_next_learning_day(
    tmp_path, monkeypatch, corporate_policy
):
    from mira.ai.store import AIStore

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "50")
    monkeypatch.setattr(webhook, "load_config", lambda: corporate_policy)
    monkeypatch.setattr(webhook, "configured_trial", lambda: None)
    db = AppDatabase(str(tmp_path / "feedback.db"), admin_password="test-password")
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    AIStore(db, tmp_path / "ai").save_run(
        {
            "id": "learning",
            "created_at": now,
            "budget_lane": "learning",
            "steps": [{"usage": {"total_tokens": 50}}],
        }
    )
    auth = SimpleNamespace(get_bot_identity=AsyncMock(return_value="mira"))
    payload = {
        "action": "created",
        "repository": {"owner": {"login": PR.owner}, "name": PR.repo},
        "pull_request": {"number": PR.number},
        "installation": {"id": 20},
        "comment": {"id": 12, "in_reply_to_id": 11, "body": "Fixed", "user": {"login": "dev"}},
    }
    tasks = BackgroundTasks()
    for _ in range(2):
        await webhook.dispatch_github_event(
            "pull_request_review_comment", payload, auth, "mira", tasks
        )
    assert not tasks.tasks
    [row] = db.list_thread_feedback()
    assert (row["status"], row["attempts"]) == ("pending", 0)
    assert db.claim_next_thread_feedback() is None
    now += 86400
    job = db.claim_next_thread_feedback()
    assert job and (job.finding_comment_id, job.reply_comment_id, job.attempts) == (11, 12, 1)
    assert db.claim_next_thread_feedback() is None
    db.close()


@pytest.mark.parametrize("command,full", [("review", True), ("review-rest", False)])
async def test_corporate_review_mention_on_paused_pr_uses_pinned_authorized_queue(
    tmp_path, monkeypatch, corporate_policy, command, full
):
    from mira.dashboard import api
    from mira.dashboard.routers import contingency
    from mira.platforms.github import pr_target

    db = AppDatabase(str(tmp_path / "mention.db"), admin_password="test-password")
    monkeypatch.delenv("MIRA_LIVE_TRIAL_ID", raising=False)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setattr(webhook, "load_config", lambda: corporate_policy)
    monkeypatch.setattr(contingency, "load_config", lambda: corporate_policy)
    monkeypatch.setattr(webhook, "create_provider", lambda *_: None)
    monkeypatch.setattr(webhook, "is_command_allowed", AsyncMock(return_value=True))
    direct = AsyncMock()
    monkeypatch.setattr(webhook, "run_pr_command", direct)
    target = pr_target.PullTarget(
        PR.owner,
        PR.repo,
        5,
        HEAD_A,
        BASE_B,
        "main",
        "Audit",
        20,
        True,
        False,
        False,
        "dev",
        "",
        frozenset({"mira-paused"}),
    )
    monkeypatch.setattr(pr_target, "resolve_pull", AsyncMock(return_value=target))
    payload = {
        "installation": {"id": 20},
        "repository": {"owner": {"login": PR.owner}, "name": PR.repo},
        "issue": {"number": 5},
        "comment": {"body": f"@mira {command}", "user": {"login": "dev", "id": 1}},
    }
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"), get_installation_token=AsyncMock()
    )
    await webhook.handle_comment(payload, auth, "mira")
    direct.assert_not_awaited()
    job = db.claim_next_review_job()
    assert (
        job and job.force_full_review == full and (job.base_sha, job.head_sha) == (BASE_B, HEAD_A)
    )


@pytest.mark.parametrize("opt_out", ["label", "description"])
async def test_worker_does_not_auto_admit_a_retarget_across_a_review_opt_out(
    tmp_path, monkeypatch, corporate_policy, opt_out
):
    db = AppDatabase(str(tmp_path / "pause.db"), admin_password="test-password")
    enqueue(db)
    row = db.claim_next_review_job()
    live = replace(
        PR, base_sha=BASE_B, description="@mira ignore" if opt_out == "description" else ""
    )
    if opt_out == "label":
        live.labels = ("mira-paused",)
    provider = SimpleNamespace(get_pr_info=AsyncMock(return_value=live))
    monkeypatch.setattr(handlers, "run_pr_review", AsyncMock(return_value=True))
    assert not await server._run_cancellable_review(
        db, row, provider, "mira", worker=1, policy=corporate_policy.review
    )
    assert db.review_historical_delivery_allowed(row.id)
    assert [j.id for j in db.list_review_jobs()] == [row.id]


def test_only_completed_private_pair_is_requeued_once_when_it_becomes_current(
    version_db, monkeypatch
):
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: 100.0)
    db = version_db
    b = replace(PR, head_sha=HEAD_B)
    enqueue(db)
    a_row = db.claim_next_review_job()
    enqueue(db, b, 101)
    db.finish_private_review_job(a_row.id)
    assert db.get_review_job(a_row.id).status == "completed"
    b_row = db.claim_next_review_job()
    db.finish_review_job(b_row.id)
    observe(db, PR, 110)
    returned = db.claim_next_review_job()
    assert returned and returned.id == a_row.id and not returned.historical
    db.finish_review_job(returned.id)
    for pr, t in ((PR, 111), (b, 112), (PR, 113)):
        observe(db, pr, t)
    assert db.claim_next_review_job() is None

    c = replace(PR, head_sha=HEAD_C)
    enqueue(db, c, 120)
    cancelled = db.claim_next_review_job()
    assert db.cancel_review_job(cancelled.id)
    db.complete_review_job_cancellation(cancelled.id)
    observe(db, b, 130)
    observe(db, c, 131)
    assert db.get_review_job(cancelled.id).status == "cancelled"
    assert db.claim_next_review_job() is None


async def test_private_delivery_without_live_github_retries_with_backoff_and_keeps_its_receipt(
    version_db, monkeypatch, corporate_policy
):
    clock = [100.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: clock[0])
    db = version_db
    enqueue(db)
    row = db.claim_next_review_job()
    db.finish_private_review_job(row.id)
    provider = SimpleNamespace(get_pr_info=AsyncMock(side_effect=OSError("GitHub unavailable")))
    analyze = AsyncMock(return_value=True)
    monkeypatch.setattr(handlers, "run_pr_review", analyze)
    for delay in (10, 20):
        pending = db.get_review_job(row.id)
        assert pending.status == "pending" and pending.next_attempt_at == clock[0] + delay
        assert db.claim_next_review_job() is None
        clock[0] += delay
        retry = db.claim_next_review_job()
        assert retry and retry.id == row.id and retry.publish_on_return
        assert (
            await server._run_cancellable_review(
                db, retry, provider, "mira", policy=corporate_policy.review
            )
            == "completed_privately"
        )
        db.finish_private_review_job(retry.id)
    assert db.get_review_job(row.id).status == "failed"
    assert db.get_review_job_request(row.id).publish_on_return
    clock[0] += 100
    observe(db, PR, clock[0])
    assert not db.has_claimable_review_jobs()
    assert db.retry_review_job(row.id)
    assert db.claim_next_review_job().publish_on_return
    analyze.assert_not_awaited()


def test_exact_progress_write_rechecks_the_job_and_base_inside_the_transaction(version_db):
    from mira.dashboard.db import PRReviewProgress

    db = version_db
    enqueue(db)
    old = db.claim_next_review_job()
    assert db.review_publication_allowed(old.id)
    live = replace(PR, base_sha=BASE_B)
    enqueue(db, live, 101)
    current = db.claim_next_review_job()
    progress = PRReviewProgress(PR.owner, PR.repo, PR.number, ["live"], ["live"], [], 1)
    assert db.save_current_review_progress(current.id, BASE_B, HEAD_A, progress)
    stale = replace(progress, total_paths=["old"], reviewed_paths=["old"])
    assert not db.save_current_review_progress(old.id, BASE_A, HEAD_A, stale)
    assert not db.save_current_review_progress(current.id, BASE_A, HEAD_A, stale)
    assert db.get_pr_review_progress(PR.owner, PR.repo, PR.number).reviewed_paths == ["live"]
    assert db.get_last_reviewed_sha(PR.owner, PR.repo, PR.number) == HEAD_A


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


@pytest.mark.asyncio
async def test_inflight_historical_handoff_frees_current_worker_and_keeps_same_queue_job(
    version_db,
    monkeypatch,
):
    from mira.config import MiraConfig
    from mira.dashboard import api
    from mira.exceptions import ReviewBatchHandoff

    db = version_db
    assert enqueue(db, when=time.time(), review_strategy="v4")
    entered, release, next_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []
    active = PR

    async def get_pr_info(_url):
        return active

    async def run(*_args, pr_info, handoff_requested, **_kwargs):
        calls.append((pr_info.base_sha, pr_info.head_sha))
        if pr_info.head_sha == HEAD_A:
            entered.set()
            await release.wait()
            assert handoff_requested()
            raise ReviewBatchHandoff("saved")
        next_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setattr(server, "configured_trial", lambda: None)
    monkeypatch.setattr(handlers, "run_pr_review", run)
    monkeypatch.setattr(
        "mira.providers.create_provider", lambda *_: SimpleNamespace(get_pr_info=get_pr_info)
    )
    config = MiraConfig(
        review=ReviewConfig(queue_workers=4, adaptive_audit=True, exact_coverage=True)
    )
    auth = SimpleNamespace(get_installation_token=AsyncMock())
    worker = asyncio.create_task(server._consume_review_jobs(auth, "mira", config, worker=1))

    try:
        await asyncio.wait_for(entered.wait(), 4)
        original = next(job for job in db.list_review_jobs() if job.head_sha == HEAD_A)
        active = replace(PR, head_sha=HEAD_B)
        assert enqueue(db, active, time.time(), review_strategy="v4")
        assert db.get_review_job(original.id).status == "running"
        assert db.review_historical_delivery_allowed(original.id)
        release.set()
        await asyncio.wait_for(next_started.wait(), 4)
        assert calls == [(BASE_A, HEAD_A), (BASE_A, HEAD_B)]
        resumed = db.claim_next_review_job(prefer_history=True)
        assert resumed.id == original.id and resumed.historical
        assert (resumed.base_sha, resumed.head_sha, resumed.review_strategy) == (
            BASE_A,
            HEAD_A,
            "v4",
        )
        assert resumed.attempts == 2 and resumed.audit_generation == 0
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
