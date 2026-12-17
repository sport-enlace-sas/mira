from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
async def test_missing_secrets_leave_server_and_auditor_untouched(monkeypatch):
    from fastapi import FastAPI

    from mira.web_ci.service import configure

    app = FastAPI()
    for name in ("MIRA_WEB_RAILWAY_TOKEN", "MIRA_WEB_RUNNER_TOKEN", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    before = len(app.routes)
    assert configure(app, Mock(), Mock()) is None
    assert len(app.routes) == before
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("MIRA_WEB_RAILWAY_TOKEN", "project")
    monkeypatch.setenv("MIRA_WEB_RUNNER_TOKEN", "runner")
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    assert configure(app, Mock(), Mock()) is None
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "test-environment")
    assert configure(app, None, Mock()) is None
    monkeypatch.delenv("MIRA_WEB_CHECKPOINT_REVISION", raising=False)
    recovery = configure(app, Mock(), Mock())
    assert recovery is not None
    assert len(app.routes) == before
    assert not recovery.worker.railway.configured
    await recovery.client.aclose()
    monkeypatch.setenv("MIRA_WEB_CHECKPOINT_REVISION", "key@2026-12-16T21:21:43.265Z")
    enabled = configure(app, Mock(), Mock())
    assert enabled is not None and enabled.worker.railway.configured
    await enabled.client.aclose()
    assert any(r.path == "/github/ci/web" for r in app.routes)


@pytest.mark.parametrize("mismatch", [{"id": 456}, {"run_attempt": 2}])
async def test_current_pr_rechecks_attempt_before_admission(mismatch, caplog):
    import httpx

    from mira.web_ci.queue import Run
    from mira.web_ci.service import Current

    run = Run(123, 1, 12, "a" * 40, "b" * 40, "c" * 40)
    record = SimpleNamespace(installation_id=45)
    db = Mock()
    db.get_repo.return_value = record
    auth = Mock()
    auth.get_installation_token = AsyncMock(return_value="app")

    def respond(request):
        assert request.headers["Authorization"] == "Bearer app"
        assert request.url.path.endswith("/actions/runs/123")
        return httpx.Response(
            200,
            json={
                "id": run.run_id,
                "run_attempt": run.attempt,
                "status": "pending",
                "conclusion": None,
                "head_sha": run.source,
                "event": "pull_request",
                "path": ".github/workflows/pr-quality-gate.yml",
                **mismatch,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert not await Current(client, db, auth)(run)
    auth.get_installation_token.assert_awaited_once_with(45)
    assert "reason=workflow_attempt" in caplog.text


@pytest.mark.parametrize(
    "job_name",
    [
        "railway-web / MIRA / Web tests",
        "railway-shadow / MIRA / Web tests",
        "railway-web / MIRA / Quality tests",
        "railway-shadow / MIRA / Quality tests",
    ],
)
async def test_web_result_is_bound_to_completed_attempt_and_runner(job_name):
    import httpx

    from mira.web_ci.queue import Run
    from mira.web_ci.service import Current

    run = Run(1001, 2, 12, "a" * 40, "b" * 40, "c" * 40)
    db = Mock()
    db.get_repo.return_value = SimpleNamespace(installation_id=12)
    auth = Mock()
    auth.get_installation_token = AsyncMock(return_value="app")
    job = {
        "name": job_name,
        "run_id": 1001,
        "run_attempt": 2,
        "head_sha": run.source,
        "status": "completed",
        "conclusion": "success",
        "runner_id": 7,
        "labels": [run.label],
    }
    jobs = [job]

    def respond(request):
        assert request.url.path.endswith("/actions/runs/1001/attempts/2/jobs")
        assert request.headers["Authorization"] == "Bearer app"
        return httpx.Response(200, json={"jobs": jobs})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        current = Current(client, db, auth)
        assert await current.conclusion(run, 7) == "success"
        job["steps"] = [{"name": "Transfer Web tests to GitHub", "conclusion": "success"}]
        assert await current.conclusion(run, 7) == "fallback"
        job.pop("steps")
        job["conclusion"] = "failure"
        assert await current.conclusion(run, 7) == "failure"
        for change in (
            {"name": "Unrelated / MIRA / Web tests"},
            {"name": "Unrelated / MIRA / Quality tests"},
            {"name": job_name + " (other)"},
            {"status": "in_progress"},
            {"run_attempt": 1},
            {"runner_id": 8},
            {"labels": ["other"]},
            {"head_sha": run.revision},
            {"run_id": 2},
        ):
            jobs = [job | change]
            assert await current.conclusion(run, 7) is None
        jobs = [job, job]
        assert await current.conclusion(run, 7) is None


@pytest.mark.parametrize("workflow_status", ["in_progress", "queued", "pending"])
async def test_official_plan_and_policy_for_the_attempt_are_required(
    workflow_status, caplog, monkeypatch
):
    import httpx

    from mira.web_ci.queue import Run
    from mira.web_ci.service import Current

    run = Run(123, 1, 12, "a" * 40, "b" * 40, "c" * 40)
    db = Mock()
    db.get_repo.return_value = SimpleNamespace(installation_id=12)
    auth = Mock()
    auth.get_installation_token = AsyncMock(return_value="private-app-token")
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    repo = {"full_name": "sport-enlace-sas/gannar-monorepo"}
    identity = {"run_id": run.run_id, "run_attempt": run.attempt, "head_sha": run.source}
    jobs = [
        {**identity, "name": "PR source policy", "status": "completed", "conclusion": "success"},
        {
            **identity,
            "name": "Select quality suites",
            "status": "completed",
            "conclusion": "failure",
        },
        {
            **identity,
            "name": "railway-shadow / MIRA / Reserve Railway",
            "status": "in_progress",
            "conclusion": None,
        },
    ]

    workflow = {"id": run.run_id, "status": workflow_status, "conclusion": None}

    def respond(request):
        if request.url.path.endswith("/actions/runs/123"):
            return httpx.Response(
                200,
                json={
                    "run_attempt": 1,
                    **workflow,
                    "head_sha": run.source,
                    "event": "pull_request",
                    "path": ".github/workflows/pr-quality-gate.yml",
                },
            )
        if request.url.path.endswith("/attempts/1/jobs"):
            return httpx.Response(200, json={"jobs": jobs})
        return httpx.Response(
            200,
            json={
                "state": "open",
                "draft": False,
                "merge_commit_sha": run.revision,
                "head": {"repo": repo, "sha": run.source},
                "base": {"ref": "dev", "repo": repo, "sha": run.base},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        current = Current(client, db, auth)
        assert not await current(run)
        jobs[1]["conclusion"] = "success"
        assert await current(run)
        for job in jobs:
            for field, value in (("run_attempt", 2), ("run_id", 999), ("head_sha", run.revision)):
                job[field] = value
                assert not await current(run)
                job[field] = identity[field]
        for status in ("completed", "cancelled", "waiting", "secret-diagnostic-input", None):
            workflow["status"] = status
            assert not await current(run)
        workflow.update(status=workflow_status, conclusion="cancelled")
        assert not await current(run)
        workflow["conclusion"] = None
        for status in ("queued", "pending"):
            jobs[2]["status"] = status
            assert not await current(run)
        jobs[2]["status"] = "in_progress"
        # Other hosted suites can keep the workflow in progress after the
        # reservation expires. Only this attempt's reservation is relevant.
        for reason in ("failure", "cancelled", "timed_out", "skipped"):
            jobs[2].update(status="completed", conclusion=reason)
            assert not await current(run)
        jobs[2].update(name="railway-web / MIRA / Reserve Railway", conclusion="success")
        assert await current(run)
        for prefix in ("railway-web", "railway-shadow"):
            for suite in ("Web", "Quality"):
                jobs.append(
                    {
                        **identity,
                        "name": f"{prefix} / MIRA / {suite} tests",
                        "status": "completed",
                        "conclusion": "skipped",
                    }
                )
                assert not await current(run)
                jobs.pop()
        jobs.append(dict(jobs[2]))
        assert not await current(run)
        jobs.pop()
        jobs[2].update(name="MIRA / Reserve Railway", status="in_progress", conclusion=None)
        assert await current(run)
        jobs[2].update(name="Unrelated / MIRA / Reserve Railway")
        assert not await current(run)
        jobs.pop()
        assert not await current(run)
        assert run.label in caplog.text
        assert "reason=workflow_status" in caplog.text
        assert "reason=workflow_status status=waiting" in caplog.text
        assert "reason=reservation_status conclusion=timed_out" in caplog.text
        assert "reason=reservation_pending" in caplog.text
        assert "reason=plan" in caplog.text
        assert "private-app-token" not in caplog.text
        assert "secret-diagnostic-input" not in caplog.text


@pytest.mark.parametrize("next_status", ["in_progress", "cancelled", "timed_out", "run_cancelled"])
async def test_pending_reservation_requires_live_confirmation(monkeypatch, next_status):
    import httpx

    from mira.web_ci.admission import REPO
    from mira.web_ci.queue import Run
    from mira.web_ci.service import Current

    # GitHub can still show the workflow as pending while the reusable job starts.
    # https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency
    run = Run(50093662214, 1, 1489, "a" * 40, "b" * 40, "c" * 40)
    db = Mock()
    db.get_repo.return_value = SimpleNamespace(installation_id=12)
    auth = Mock()
    auth.get_installation_token = AsyncMock(return_value="app")
    sleep = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleep)
    identity = {"run_id": run.run_id, "run_attempt": run.attempt, "head_sha": run.source}
    jobs = [
        {**identity, "name": name, "status": "completed", "conclusion": "success"}
        for name in ("PR source policy", "Select quality suites")
    ]
    reads = 0

    def respond(request):
        nonlocal reads
        if request.url.path.endswith(f"/actions/runs/{run.run_id}"):
            reads += 1
            cancelled = reads == 2 and next_status == "run_cancelled"
            return httpx.Response(
                200,
                json={
                    "id": run.run_id,
                    "run_attempt": run.attempt,
                    "head_sha": run.source,
                    "status": "completed" if cancelled else "pending",
                    "conclusion": "cancelled" if cancelled else None,
                    "event": "pull_request",
                    "path": ".github/workflows/pr-quality-gate.yml",
                },
            )
        if request.url.path.endswith("/attempts/1/jobs"):
            status, conclusion = "pending", None
            if reads == 2:
                assert next_status != "run_cancelled"
                status, conclusion = (
                    ("in_progress", None)
                    if next_status == "in_progress"
                    else ("completed", next_status)
                )
            reserve = {
                **identity,
                "name": "railway-web / MIRA / Reserve Railway",
                "status": status,
                "conclusion": conclusion,
            }
            return httpx.Response(200, json={"jobs": [*jobs, reserve]})
        assert request.url.path.endswith("/pulls/1489")
        assert next_status == "in_progress"
        repo = {"full_name": REPO}
        return httpx.Response(
            200,
            json={
                "state": "open",
                "draft": False,
                "merge_commit_sha": run.revision,
                "head": {"repo": repo, "sha": run.source},
                "base": {"ref": "dev", "repo": repo, "sha": run.base},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await Current(client, db, auth)(run) is (next_status == "in_progress")
    assert reads == 2
    sleep.assert_awaited_once()


async def test_runner_authentication_requires_explicit_opt_in_and_refreshes(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from mira.web_ci.service import configure

    app = FastAPI()
    for key in ("MIRA_WEB_RUNNER_APP", "MIRA_WEB_RUNNER_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MIRA_WEB_RAILWAY_TOKEN", "project")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "test-environment")
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    auth = Mock()
    auth.get_installation_token = AsyncMock(side_effect=["first", "second"])
    db = Mock()
    db.get_repo.return_value = SimpleNamespace(installation_id=123)
    assert configure(app, auth, db) is None
    monkeypatch.setenv("MIRA_WEB_CHECKPOINT_REVISION", "key@2026-12-16T21:21:43.265Z")
    monkeypatch.setenv("MIRA_WEB_RUNNER_APP", "1")
    pilot = configure(app, auth, db)
    assert pilot is not None
    seen = []

    def respond(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(404)

    async with pilot.client, httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runner = pilot.worker.runners
        runner.client = client
        assert await runner.status(1) is None
        assert await runner.status(2) is None
    assert seen == ["Bearer first", "Bearer second"]
    auth.get_installation_token.assert_awaited_with(123)
    monkeypatch.setenv("MIRA_WEB_RUNNER_TOKEN", "other")
    assert configure(FastAPI(), auth, db) is None
