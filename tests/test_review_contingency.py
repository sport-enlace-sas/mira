"""Focused regressions for explicit review and test admission."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from mira.config import MiraConfig
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.dashboard.routers import contingency
from mira.platforms.github.pr_target import PullTarget
from mira.test_runner import TestRunner

TARGET = PullTarget(
    "sport-enlace-sas",
    "gannar-monorepo",
    42,
    "a" * 40,
    "b" * 40,
    "dev",
    "Test PR",
    3,
    True,
    False,
    False,
    "reviewer",
    "",
    frozenset(),
)


def test_manual_link_queues_and_reaudits_same_sha(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setattr(api, "_require_admin", lambda request: None)
    monkeypatch.setattr(contingency, "_resolve", AsyncMock(return_value=TARGET))
    monkeypatch.setattr(contingency, "load_config", lambda: MiraConfig())
    from types import SimpleNamespace

    body = contingency.ReviewRequest(url=TARGET.url)
    request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id=1)))

    import asyncio

    import pytest
    from fastapi import HTTPException

    async def scenario():
        first = await contingency.queue_manual_review(body, request)
        assert first["head_sha"] == TARGET.head
        job = db.claim_next_review_job()
        assert job is not None and job.force_full_review
        assert job.head_sha == TARGET.head
        with pytest.raises(HTTPException) as active:
            await contingency.queue_manual_review(
                body.model_copy(update={"reaudit": True}), request
            )
        assert active.value.status_code == 409
        db.finish_review_job(job.id)
        with pytest.raises(HTTPException) as duplicate:
            await contingency.queue_manual_review(body, request)
        assert duplicate.value.status_code == 409
        await contingency.queue_manual_review(body.model_copy(update={"reaudit": True}), request)
        rerun = db.claim_next_review_job()
        assert rerun is not None and rerun.id == job.id and rerun.force_full_review

    asyncio.run(scenario())


def test_manual_rejects_other_hosts_before_resolving(monkeypatch):
    admin = api._app_db.create_user("contingencyadmin", "password", is_admin=True)
    token = api._app_db.create_session(admin.id)
    resolve = AsyncMock()
    monkeypatch.setattr(contingency, "resolve_pull", resolve)
    with TestClient(api.app, cookies={"mira_session": token}) as client:
        result = client.post(
            "/api/review-jobs/manual",
            json={"url": "https://github.com@elsewhere.invalid/org/repo/pull/1"},
        )
    assert result.status_code == 422
    resolve.assert_not_called()


def test_test_runner_submits_pinned_snapshot_without_secrets(monkeypatch):
    client = MagicMock()
    s3 = MagicMock()
    key = "gannar-ci/base/head.zip"
    snapshot = MagicMock(return_value=key)
    monkeypatch.setattr("mira.test_runner.prepare_snapshot", snapshot)
    client.start_build.return_value = {"build": {"id": "test:1", "buildStatus": "IN_PROGRESS"}}
    runner = TestRunner(client, "gannar-tests", s3, "snapshots")

    result = runner.start(TARGET, "request-id", "workspace-gannar-bo", "mira:1", "secret-token")

    assert result["id"] == "test:1"
    snapshot.assert_called_once_with(s3, "snapshots", TARGET, "secret-token")
    kwargs = client.start_build.call_args.kwargs
    assert kwargs["sourceLocationOverride"] == f"snapshots/{key}"
    assert kwargs["idempotencyToken"] == "request-id"
    assert all("secret-token" not in arg["value"] for arg in kwargs["environmentVariablesOverride"])
    assert {arg["name"]: arg["value"] for arg in kwargs["environmentVariablesOverride"]}[
        "MIRA_CI_HEAD"
    ] == TARGET.head


def test_unconfigured_tests_do_not_invoke_runner(monkeypatch):
    monkeypatch.delenv("MIRA_CI_CODEBUILD_PROJECT", raising=False)
    monkeypatch.delenv("MIRA_CI_SOURCE_BUCKET", raising=False)
    assert TestRunner.configured() is None


def test_forked_review_never_admitted_from_github_metadata():
    import asyncio

    import pytest

    from mira.platforms.github.pr_target import PullRequestUnavailable, resolve_pull

    auth = MagicMock()
    auth.get_pull = AsyncMock(
        return_value={"head": {"repo": {"id": 1}}, "base": {"repo": {"id": 2}}}
    )
    with pytest.raises(PullRequestUnavailable):
        asyncio.run(
            resolve_pull(auth, TARGET.owner, TARGET.repo, TARGET.number, TARGET.installation)
        )


def test_draft_tests_do_not_prepare_source(monkeypatch):
    import pytest

    from mira.test_runner import TestRunnerError

    snapshot = MagicMock()
    monkeypatch.setattr("mira.test_runner.prepare_snapshot", snapshot)
    with pytest.raises(TestRunnerError) as error:
        TestRunner(MagicMock(), "gannar-tests", MagicMock(), "snapshots").start(
            replace(TARGET, draft=True), "request", "", "mira:1", "token"
        )
    assert error.value.status_code == 409
    snapshot.assert_not_called()


def test_finished_reaudit_stays_at_top_of_advisory_jobs(tmp_path, monkeypatch):
    from mira.dashboard import db as dashboard_db

    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    clock = 100.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: clock)
    args = {
        "owner": TARGET.owner,
        "repo": TARGET.repo,
        "pr_number": TARGET.number,
        "head_sha": TARGET.head,
        "pr_url": TARGET.url,
        "pr_title": TARGET.title,
        "installation_id": TARGET.installation,
        "is_private": TARGET.private,
    }
    assert db.enqueue_review_job(**args)
    original = db.claim_next_review_job()
    assert original is not None
    db.finish_review_job(original.id)

    clock = 200.0
    assert db.enqueue_review_job(**(args | {"pr_number": TARGET.number + 1}))
    newer = db.claim_next_review_job()
    assert newer is not None
    db.finish_review_job(newer.id)

    clock = 300.0
    assert db.enqueue_review_job(**args, manual_since=clock, reaudit=True)
    rerun = db.claim_next_review_job()
    assert rerun is not None and rerun.id == original.id
    db.finish_review_job(rerun.id)

    [latest] = db.list_review_jobs(limit=1, prioritize_active=True)
    assert latest.id == original.id and latest.status == "completed"
    assert latest.created_at == 100.0
