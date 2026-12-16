import json

import httpx
import pytest

from mira.web_ci.queue import Run

RUN = Run(100, 3, 28, "a" * 40, "b" * 40, "c" * 40)


async def test_create_is_bounded_isolated_and_scoped_to_the_reviewer(monkeypatch):
    from mira.web_ci.railway import Railway

    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "test-environment")

    def respond(request):
        assert request.headers["Project-Access-Token"] == "project"
        body = json.loads(request.content)
        assert "sandboxCreate" in body["query"]
        assert body["variables"]["input"] == {
            "environmentId": "test-environment",
            "idleTimeoutMinutes": 2,
            "networkIsolation": "ISOLATED",
            "resources": {"cpu": 24, "memoryGB": 24},
        }
        return httpx.Response(200, json={"data": {"sandboxCreate": {"id": "vm"}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await Railway(client, "project").create() == "vm"


async def test_ambiguous_create_and_existing_vm_are_never_retried(monkeypatch):
    from mira.web_ci.railway import Railway

    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "same-environment")
    calls = []

    def respond(request):
        q = json.loads(request.content)["query"]
        calls.append(q)
        if "sandboxCreate" in q:
            raise httpx.ReadTimeout("uncertain")
        return httpx.Response(
            200,
            json={
                "data": {
                    "sandboxes": {
                        "edges": [{"node": {"id": "other", "status": "RUNNING"}}],
                        "pageInfo": {"hasNextPage": False},
                    }
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        r = Railway(client, "project")
        assert not await r.empty()
        with pytest.raises(httpx.ReadTimeout):
            await r.create()
        assert len(calls) == 2


async def test_gateway_runs_one_unprivileged_runner_without_admin_tokens():
    from mira.web_ci.railway import Railway

    events = []

    def respond(request):
        events.append(request.url.path)
        assert "org-token" not in str(request.content)
        if request.url.path == "/api/v1/shell-sessions":
            assert request.headers["Project-Access-Token"] == "project-secret"
            assert json.loads(request.content)["instanceId"] == "sandbox-id"
            return httpx.Response(
                200, json={"baseUrl": "https://ssh.railway.com:2226", "token": "shell"}
            )
        assert request.headers["Authorization"] == "Bearer shell"
        assert "Project-Access-Token" not in request.headers
        payload = json.loads(request.content)
        assert "project-secret" not in str(payload)
        assert payload["timeoutSec"] <= 1380 and payload["wait"] is False
        assert "runuser" in payload["command"]
        assert "if test -S /var/run/docker.sock" in payload["command"]
        assert "command -v git" in payload["command"]
        assert "sha256sum" in payload["command"]
        assert "statistics/tx_bytes" in payload["command"]
        assert "libicu" in payload["command"]
        assert 'apt-get install --no-install-recommends -y -qq "$icu" zstd' in payload["command"]
        assert payload["command"].index(" zstd") < payload["command"].index("./run.sh")
        assert "1000000000" in payload["command"]
        assert "--no-new-privs" in payload["command"]
        assert "abc123" not in payload["command"]
        assert payload["env"] == {"JIT_CONFIG": "abc123"}
        return httpx.Response(200, json={"sessionName": "runner", "running": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await Railway(client, "project-secret").launch("sandbox-id", "abc123")
    assert events == ["/api/v1/shell-sessions", "/http/exec"]


async def test_jit_requires_dedicated_group_and_trusted_workflow():
    from mira.web_ci.admission import WORKFLOW
    from mira.web_ci.github import Runners

    group = {
        "id": 11,
        "name": "mira-web",
        "visibility": "selected",
        "restricted_to_workflows": False,
        "allows_public_repositories": False,
        "selected_workflows": [WORKFLOW],
    }

    def respond(request):
        url = request.url.path
        assert request.headers["Authorization"] == "Bearer org-token"
        if url.endswith("/runner-groups"):
            return httpx.Response(200, json={"runner_groups": [group]})
        if url.endswith("/11/repositories"):
            return httpx.Response(
                200, json={"total_count": 1, "repositories": [{"id": 1162929952}]}
            )
        assert url.endswith("/generate-jitconfig")
        assert json.loads(request.content) == {
            "name": RUN.label,
            "runner_group_id": 11,
            "labels": [RUN.label],
            "work_folder": "_work",
        }
        return httpx.Response(201, json={"runner": {"id": 124}, "encoded_jit_config": "single"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        gh = Runners(client, "org-token")
        with pytest.raises(RuntimeError):
            await gh.group()
        group["restricted_to_workflows"] = True
        assert await gh.jit(RUN, await gh.group()) == (124, "single")


async def test_reconcile_only_the_runner_for_this_reservation():
    from mira.web_ci.github import Runners

    def respond(request):
        assert request.url.params["name"] == RUN.label
        return httpx.Response(
            200,
            json={
                "total_count": 2,
                "runners": [
                    {"id": 123, "name": "other", "labels": []},
                    {"id": 456, "name": RUN.label, "labels": [{"name": RUN.label}]},
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await Runners(client, "org").lookup(RUN) == 456
