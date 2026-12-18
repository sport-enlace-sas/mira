import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from mira.web_ci.queue import Run

RUN = Run(100, 3, 28, "a" * 40, "b" * 40, "c" * 40)


@pytest.mark.parametrize("tail", ["RUNNING", "CREATING", "DESTROYED"])
async def test_sandbox_history_follows_pages_before_deciding_capacity(monkeypatch, tail):
    from mira.web_ci.railway import Railway

    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "review")
    cursors = []

    def respond(request):
        body = json.loads(request.content)
        assert "after:$after" in body["query"].replace(" ", "")
        assert "endCursor" in body["query"]
        assert body["variables"]["env"] == "review"
        cursor = body["variables"].get("after")
        if not cursor:
            assert body["variables"] == {"env": "review"}
        cursors.append(cursor)
        last = cursor == "cursor-100"
        nodes = (
            [{"id": "vm", "status": tail}]
            if last
            else [{"id": str(i), "status": "DESTROYED"} for i in range(100)]
        )
        page = {
            "edges": [{"node": node} for node in nodes],
            "pageInfo": {"hasNextPage": not last, "endCursor": "cursor-100"},
        }
        return httpx.Response(200, json={"data": {"sandboxes": page}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        railway = Railway(client, "project")
        assert await railway.live() == ({} if tail == "DESTROYED" else {"vm": tail})
        assert await railway.empty() is (tail == "DESTROYED")
        assert cursors == [None, "cursor-100"] * 2


@pytest.mark.parametrize("cursor", [None, "", "repeated"])
async def test_sandbox_history_never_accepts_partial_inventory(cursor):
    from mira.web_ci.railway import Railway

    requests = []

    def respond(request):
        requests.append(request)
        assert len(requests) <= 2
        page = {"edges": [], "pageInfo": {"hasNextPage": True, "endCursor": cursor}}
        return httpx.Response(200, json={"data": {"sandboxes": page}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(RuntimeError, match="Cannot confirm sole sandbox"):
            await Railway(client, "project").empty()
        assert len(requests) == (2 if cursor else 1)


async def test_destroy_reports_provider_start_only_for_the_confirmed_sandbox(monkeypatch):
    from mira.web_ci.railway import Railway

    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "review")
    sandbox = {"id": "vm", "status": "RUNNING", "createdAt": "2026-12-17T01:47:07.946Z"}
    mutation = {"id": "vm", "status": "DESTROYED", "createdAt": sandbox["createdAt"]}

    def respond(request):
        request_data = json.loads(request.content)
        if "sandboxDestroy(" in request_data["query"]:
            assert "createdAt" in request_data["query"]
            assert request_data["variables"] == {"id": "vm", "env": "review"}
            sandbox["status"] = "DESTROYED"
            return httpx.Response(200, json={"data": {"sandboxDestroy": mutation}})
        page = {"edges": [{"node": sandbox}], "pageInfo": {"hasNextPage": False}}
        return httpx.Response(200, json={"data": {"sandboxes": page}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        railway = Railway(client, "project")
        assert await railway.destroy("vm") == datetime(2026, 12, 17, 1, 47, 7, 946000, tzinfo=UTC)
        assert await railway.destroy("vm") is None
        for timestamp in (None, "not a timestamp", "2026-12-17T01:47:07"):
            mutation["createdAt"] = timestamp
            sandbox["status"] = "RUNNING"
            assert await railway.destroy("vm") is None


@pytest.mark.parametrize("still_listed", [0, 2, 100])
async def test_destroy_polls_only_inventory_until_confirmed_or_bounded(monkeypatch, still_listed):
    from unittest.mock import AsyncMock

    from mira.web_ci.railway import Railway

    # A successful destroy can precede the sandbox disappearing from the list.
    # https://docs.railway.com/sandboxes
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "review")
    sleep = AsyncMock()
    monkeypatch.setattr("asyncio.sleep", sleep)
    mutations = 0
    confirmations = 0
    start = datetime(2026, 12, 17, 4, 13, tzinfo=UTC)

    def respond(request):
        nonlocal mutations, confirmations
        data = json.loads(request.content)
        if "sandboxDestroy(" in data["query"]:
            mutations += 1
            assert mutations == 1
            assert data["variables"] == {"id": "owned", "env": "review"}
            retired = {"id": "owned", "status": "DESTROYED", "createdAt": start.isoformat()}
            return httpx.Response(200, json={"data": {"sandboxDestroy": retired}})
        assert "sandboxes(" in data["query"]
        assert data["variables"] == {"env": "review"}
        if mutations:
            confirmations += 1
        edges = [{"node": {"id": "other", "status": "RUNNING"}}]
        if confirmations <= still_listed:
            edges.append({"node": {"id": "owned", "status": "RUNNING"}})
        page = {"edges": edges, "pageInfo": {"hasNextPage": False}}
        return httpx.Response(200, json={"data": {"sandboxes": page}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        railway = Railway(client, "project")
        if still_listed == 100:
            with pytest.raises(RuntimeError, match="removal unconfirmed"):
                await railway.destroy("owned")
            assert 2 <= confirmations <= 5
        else:
            assert await railway.destroy("owned") == start
            assert confirmations == still_listed + 1
        assert mutations == 1
        assert sleep.await_count == confirmations - 1
        assert sum(call.args[0] for call in sleep.await_args_list) <= 15


async def test_create_is_bounded_isolated_and_scoped_to_the_reviewer(monkeypatch):
    from mira.web_ci.railway import Railway

    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "test-environment")

    def respond(request):
        assert request.headers["Project-Access-Token"] == "project"
        body = json.loads(request.content)
        assert "sandboxCreate" in body["query"]
        assert body["variables"]["input"] == {
            "environmentId": "test-environment",
            "template": {"name": "mira-web-v2-9c1297bcf6be"},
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
        # The GitHub job allows 110 minutes. The runner gets three extra minutes
        # and the outer Railway command can outlive its watchdog by one minute.
        assert "timeout -k 10s 113m runuser" in payload["command"]
        assert payload["timeoutSec"] == 114 * 60 and payload["wait"] is False
        assert "runuser" in payload["command"]
        assert "if test -S /var/run/docker.sock" in payload["command"]
        assert "command -v git" in payload["command"]
        assert "sha256sum" in payload["command"]
        assert "statistics/tx_bytes" in payload["command"]
        assert "apt-get" not in payload["command"]
        assert "curl " not in payload["command"]
        assert "ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/mira-web/restore.sh" in payload["command"]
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


async def test_checkpoint_requires_a_unique_pinned_environment_image(monkeypatch):
    from mira.web_ci.railway import Railway

    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "production")
    monkeypatch.setenv("MIRA_WEB_CHECKPOINT_REVISION", "pinned@2026-12-16T21:21:43.265Z")
    image = {
        "key": "mira-web-v2-9c1297bcf6be",
        "id": "pinned",
        "environmentId": "production",
        "createdAt": "2026-12-16T21:21:43.265Z",
    }
    images = [image]

    def respond(request):
        payload = json.loads(request.content)
        assert "sandboxCheckpoints(" in payload["query"]
        assert payload["variables"] == {"env": "production"}
        return httpx.Response(200, json={"data": {"sandboxCheckpoints": images}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        r = Railway(client, "project")
        await r.verify_checkpoint()
        for images in (
            [],
            [image, image],
            [{**image, "createdAt": "2026-12-16T21:21:44.265Z"}],
            [{**image, "id": "new"}],
            [{**image, "key": "other"}],
            [{**image, "environmentId": "other"}],
        ):
            with pytest.raises(RuntimeError):
                await r.verify_checkpoint()
        images = [image]
        monkeypatch.delenv("MIRA_WEB_CHECKPOINT_REVISION")
        with pytest.raises(RuntimeError):
            await Railway(client, "project").verify_checkpoint()


async def test_restored_guest_is_checked_without_registration_secrets(caplog):
    from unittest.mock import AsyncMock

    from mira.web_ci.railway import Railway

    async with httpx.AsyncClient() as client:
        r = Railway(client, "sealed-token")
        check = AsyncMock(return_value={"exitCode": 0, "running": False})
        r.shell = check
        await r.verify_guest("vm")
        assert check.call_args.args == ("vm", "POST", "/http/exec")
        data = check.call_args.kwargs["json"]
        assert data["wait"] is True and 20 <= data["timeoutSec"] <= 30
        assert data["timeoutSec"] + 10 < check.call_args.kwargs["timeout"] <= 45
        assert not data.get("env")
        cmd = data["command"]
        for term in (
            ".credentials",
            ".runner",
            "_work",
            "sha256sum",
            "mira-web-pnpm",
            "mira-web-modules",
            "inputs.sha256",
            "docker.sock",
        ):
            assert term in cmd
        assert "JIT_CONFIG" not in cmd and "sealed-token" not in cmd
        subprocess.run(["bash", "-n"], input=cmd, text=True, check=True)
        for bad in ({}, {"exitCode": 1}, {"exitCode": 0, "timedOut": True}, {"running": True}):
            check.return_value = {**bad, "stderr": "private-output"}
            with pytest.raises(RuntimeError):
                await r.verify_guest("vm")
        assert "preflight timeout" in caplog.text
        assert "preflight incomplete" in caplog.text
        assert "preflight rejected" in caplog.text
        assert "private-output" not in caplog.text and "sealed-token" not in caplog.text
        assert check.await_count == 5


def test_checkpoint_recipe_and_cache_handoff(tmp_path):
    from mira.web_ci.railway import BOOTSTRAP

    root = Path(__file__).resolve().parents[1] / "deploy"
    recipe = (root / "prepare-web-checkpoint.sh").read_text()
    hook = root / "restore-web-cache.sh"
    assert hashlib.sha256(hook.read_bytes()).hexdigest() + "  restore.sh" in BOOTSTRAP
    installed = (root / "prepare-web-modules.sh").read_text()
    assert (
        "9c1297bcf6be32701673e4aa88e0707122c0abb32e401d9373dd40ff11695179" in installed
        and "9c1297bcf6be32701673e4aa88e0707122c0abb32e401d9373dd40ff11695179" in BOOTSTRAP
    )
    for flag in ("--offline", "--frozen-lockfile", "--ignore-scripts", "--ignore-pnpmfile"):
        assert flag in installed
    assert not any(
        x in installed for x in ("JIT_CONFIG", "git clone", "GITHUB_TOKEN", "RAILWAY_TOKEN")
    )
    for script in (recipe, installed, hook.read_text(), BOOTSTRAP):
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
    for marker in (
        "sha256sum -c",
        "sha512sum -c",
        "pnpm-lock.yaml",
        "--config.ignore-scripts=true",
        "fetch",
    ):
        assert marker in recipe
    assert all(
        x not in recipe for x in ("JIT_CONFIG", "git clone", "GITHUB_TOKEN", "RAILWAY_TOKEN")
    )
    home = tmp_path / "home"
    seed = home / "mira-web-pnpm" / "data" / "pnpm" / "store"
    seed.mkdir(parents=True)
    (seed / "pkg").write_text("pinned")
    temp = home / "_work" / "_temp"
    temp.mkdir(parents=True)
    env = {"HOME": str(home), "RUNNER_TEMP": str(temp)}
    assert subprocess.run(["bash", str(hook)], env={**env, "RUNNER_TEMP": "/tmp"}).returncode
    assert subprocess.run(["bash", str(hook)], env=env).returncode
    assert seed.exists()
    modules = home / "mira-web-modules"
    (modules / "node_modules").mkdir(parents=True)
    (modules / "inputs.sha256").write_text("protected")
    (modules / "node_modules" / "pkg").write_text("ready")
    subprocess.run(["bash", str(hook)], env=env, check=True)
    assert (temp / "mira-web-modules/node_modules/pkg").read_text() == "ready"
    assert not modules.exists()
    assert (temp / "mira-web-pnpm/data/pnpm/store/pkg").read_text() == "pinned"
    assert not seed.exists()
    assert subprocess.run(["bash", str(hook)], env=env).returncode


def test_quality_per_job_keepers_have_distinct_state_and_private_control_sockets(tmp_path):
    from mira.web_ci.railway import QUALITY_NS

    # Run just the guest launcher with a local stand-in for the privileged
    # mapping step. Real namespaces and Docker are exercised in Railway.
    stub = tmp_path / "socket-keeper.py"
    stub.write_text(
        """import os, signal, socket, sys
from pathlib import Path
root=Path(next(x.split('=',1)[1] for x in sys.argv if x.startswith('--state-dir=')))
root.mkdir()
sock=socket.socket(socket.AF_UNIX)
sock.bind(str(root/'api.sock'))
(root/'holder').write_text(str(os.getpid()))
signal.pause()
"""
    )
    setup = """
set -eu
runuser() {
  shift 3
  if [ "$1" = mkdir ]; then "$@"; return; fi
  exec python3 socket-keeper.py "$@"
}
"""
    script = setup + QUALITY_NS.replace("/home/miraweb", str(tmp_path))
    script += """
test ! -e .quality-ns/api.sock
test "$(find .quality-ns -name api.sock -type s | wc -l)" = 12
for i in $(seq 1 12); do
  test -S ".quality-ns/$i/api.sock"
  test -s ".quality-ns/$i/holder"
done
"""
    subprocess.run(["sh", "-s"], cwd=tmp_path, input=script, text=True, check=True, timeout=16)


async def test_quality_checkpoint_requires_the_exact_seed_and_isolated_user_namespace(monkeypatch):
    from unittest.mock import AsyncMock

    from mira.web_ci.railway import Railway

    name = "mira-quality-v3-20261217"
    stamp = "2026-12-17T17:00:00Z"
    seed = {"key": name, "id": name, "environmentId": "prod", "createdAt": stamp}
    monkeypatch.setenv("MIRA_WEB_CHECKPOINT_REVISION", f"{name}@{stamp}")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "prod")
    async with httpx.AsyncClient() as client:
        rail = Railway(client, "test")
        rail.graphql = AsyncMock(return_value={"sandboxCheckpoints": [seed]})
        await rail.verify_checkpoint()
        rail.graphql.return_value = {"sandboxCreate": {"id": "vm"}}
        assert await rail.create() == "vm"
        assert rail.graphql.call_args.kwargs["input"]["template"] == {"name": name}
        rail.shell = AsyncMock(return_value={"exitCode": 0})
        await rail.verify_guest("vm")
        check = rail.shell.call_args.kwargs["json"]["command"]
        assert "/opt/mira-quality/" in check and "JIT_CONFIG" not in check
        rail.shell.return_value = {"running": True}
        await rail.launch("vm", "example-jit")
        script = rail.shell.call_args.kwargs["json"]["command"]
        assert "example-jit" not in script
        assert "rootlesskit" in script and "env -i" in script
        assert "setpriv --no-new-privs" in script and "usermod" not in script
        assert script.index("rootlesskit") < script.index("./run.sh")
        assert "trap " in script and 'kill "$keeper"' in script
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        rail.graphql.return_value = {"sandboxCheckpoints": [{**seed, "createdAt": stamp + "1"}]}
        with pytest.raises(RuntimeError):
            await rail.verify_checkpoint()


def test_offline_container_seed_uses_only_digest_pinned_images():
    import re

    recipe = (Path(__file__).resolve().parents[1] / "deploy/prepare-quality-images.sh").read_text()
    subprocess.run(["bash", "-n"], input=recipe, text=True, check=True)
    assert len(set(re.findall(r"@sha256:[0-9a-f]{64}", recipe))) == 5
    assert "dockerd --rootless" in recipe
    assert "docker.sock:/var/run" not in recipe
    assert "JIT_CONFIG" not in recipe
    assert "common.tar" in recipe and "postgres.tar" in recipe
