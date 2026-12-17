import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

REPO = "sport-enlace-sas/gannar-monorepo"
REF = REPO + "/.github/workflows/"
ISSUER = "https://token.actions.githubusercontent.com"


def claims():
    return {
        "iss": ISSUER,
        "aud": "mira-web-ci",
        "exp": int(time.time()) + 60,
        "iat": int(time.time()),
        "repository": REPO,
        "repository_id": "1162929952",
        "repository_owner_id": "110053408",
        "workflow_ref": REF + "pr-quality-gate.yml@refs/pull/12/merge",
        "job_workflow_ref": REF + "mira-web.yml@refs/heads/dev",
        "base_ref": "dev",
        "event_name": "pull_request",
        "runner_environment": "github-hosted",
        "ref": "refs/pull/12/merge",
        "sha": "c" * 40,
        "run_id": "789",
        "run_attempt": "2",
    }


def test_oidc_binds_repository_workflow_event_and_attempt(monkeypatch):
    from mira.web_ci import admission as api

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        api.keys, "get_signing_key_from_jwt", lambda _: SimpleNamespace(key=key.public_key())
    )

    def verify(**overrides):
        token = jwt.encode(claims() | overrides, key, algorithm="RS256")
        return api.verify(token, "a" * 40, "b" * 40)

    run = verify()
    assert run.pr == 12 and run.label == "mira-web-789-2" and run.revision == "c" * 40
    for change in [
        {"repository_id": "2"},
        {"event_name": "push"},
        {"base_ref": "main"},
        {"aud": "different"},
        {"exp": 0},
        {"sha": "bad"},
        {"ref": "refs/heads/dev"},
        {"workflow_ref": REF + "other.yml@refs/pull/12/merge"},
        {"job_workflow_ref": REF + "mira-web.yml@refs/heads/malicious"},
        {"runner_environment": "self-hosted"},
    ]:
        with pytest.raises((jwt.InvalidTokenError, ValueError)):
            verify(**change)


def test_current_pr_requires_live_merge_and_internal_head():
    from mira.web_ci.admission import matches
    from mira.web_ci.queue import Run

    run = Run(1, 1, 12, "a" * 40, "b" * 40, "c" * 40)
    pr = {
        "state": "open",
        "draft": False,
        "merge_commit_sha": run.revision,
        "head": {"repo": {"full_name": REPO}, "sha": run.source},
        "base": {"ref": "dev", "repo": {"full_name": REPO}, "sha": run.base},
    }
    assert matches(run, pr)
    for override in [
        {"draft": True},
        {"state": "closed"},
        {"merge_commit_sha": "0" * 40},
        {"base": {**pr["base"], "sha": "0" * 40}},
        {"head": {**pr["head"], "repo": None}},
        {"head": {**pr["head"], "repo": {"full_name": "fork/other"}}},
    ]:
        assert not matches(run, pr | override)


async def test_api_rejects_unauthenticated_dispatch_and_returns_queue_state(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from mira.dashboard.auth import AuthMiddleware
    from mira.web_ci import admission as api
    from mira.web_ci.queue import Run

    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=Mock())
    queue = Mock()
    queue.enqueue.return_value = "queued"
    api.mount(app, queue, AsyncMock(return_value=True))
    data = {"source": "a" * 40, "base": "b" * 40}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        for auth in ["", "Bearer invalid"]:
            resp = await client.post("/github/ci/web", headers={"Authorization": auth}, json=data)
            assert resp.status_code == 401
        queue.enqueue.assert_not_called()
        run = Run(1, 1, 12, "a" * 40, "b" * 40, "c" * 40)
        monkeypatch.setattr(api, "verify", lambda *_: run)
        resp = await client.post(
            "/github/ci/web", headers={"Authorization": "Bearer test"}, json=data
        )
        assert resp.json() == {"state": "queued"}
        queue.enqueue.assert_called_once_with(run)


async def test_queued_reservation_is_not_superseded_or_dispatched(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from mira.web_ci import admission as api
    from mira.web_ci.queue import Run
    from mira.web_ci.service import Current

    run = Run(9, 2, 1489, "a" * 40, "b" * 40, "c" * 40)
    monkeypatch.setattr(api, "verify", lambda *_: run)
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    current = Current(Mock(), Mock(), Mock())
    current.installation_token = AsyncMock(return_value="app")
    current._rejection = AsyncMock(
        side_effect=["reservation_pending"] * 2 + ["workflow_attempt", None]
    )
    app = FastAPI()
    queue = Mock()
    queue.enqueue.return_value = "starting"
    api.mount(app, queue, current.admission)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        for state in ["queued", "superseded", "starting"]:
            response = await client.post(
                "/github/ci/web",
                headers={"Authorization": "Bearer test"},
                json={"source": run.source, "base": run.base},
            )
            assert response.json() == {"state": state}
            if state != "starting":
                queue.enqueue.assert_not_called()
    queue.enqueue.assert_called_once_with(run)
