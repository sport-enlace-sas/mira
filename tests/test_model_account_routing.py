"""Model-first routing through the managed runtime, with no live CLI calls."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from contextlib import asynccontextmanager

import pytest

from mira.ai.credentials import ManagedClaude, ManagedCodex
from mira.ai.inference_slots import inference_slots
from mira.ai.models import SCENARIOS, ConnectionInput, FlowInput
from mira.ai.runtime import AIRuntime, FlowExhaustedError
from mira.ai.store import AIStore, Vault
from mira.config import LLMConfig
from mira.dashboard.db import AppDatabase
from mira.exceptions import LLMError, NonRetriableLLMError


@pytest.fixture
def store(tmp_path):
    db = AppDatabase(str(tmp_path / "models.db"), admin_password="only-for-routing-tests")
    try:
        yield AIStore(db, tmp_path / "private")
    finally:
        db._sqlite_conn.close()


def connection(store, name, *, enabled=True, base_url="https://api.openai.com/v1"):
    definition = ConnectionInput(
        name=name, provider="codex-cli", enabled=enabled, base_url=base_url
    )
    return store.save_connection(definition.model_dump(), 1)


def ready_session(store, connection_id, account, *, activate=True, label="first", expires_in=7200):
    claims = {
        "exp": time.time() + expires_in,
        "sub": account,
        "https://api.openai.com/auth": {"chatgpt_account_id": account, "chatgpt_user_id": account},
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    tokens = {
        "account_id": account,
        "access_token": f"test.{payload}.signature",
        "refresh_token": f"synthetic-{account}-{label}",
    }
    vault = Vault(store)
    credential = vault.stage(connection_id, "session", {"tokens": tokens}, 1)
    secret, revision = vault.read(credential)
    vault.update(credential, revision, secret, {"status": "ready"})
    if activate:
        vault.activate(connection_id, credential, 1)
    for model in ("astra", "sol"):
        store.set_state(f"access:{credential}:{model}:off", {"status": "verified"})
    return credential


def model_flow(store, anchor_id):
    flow = FlowInput(
        name="Models",
        nodes=[
            {"id": model, "name": model, "model": model, "connection_id": anchor_id, "timeout": 2}
            for model in ("astra", "sol")
        ],
        edges=[{"source": "astra", "target": "sol"}],
    )
    store.assign(dict.fromkeys(SCENARIOS, store.publish(flow, 1)), 1)


def adaptive_flow(store, anchor, *, alternate=None):
    entries = [("astra", "deep", anchor), ("sol", "routine", alternate or anchor)]
    flow = FlowInput(
        name="Adaptive review",
        routing="adaptive",
        nodes=[
            {
                "id": model,
                "name": model,
                "model": model,
                "routing_profile": profile,
                "connection_id": cid,
                "timeout": 2,
            }
            for model, profile, cid in entries
        ],
        edges=[{"source": "astra", "target": "sol"}],
    )
    store.assign(dict.fromkeys(SCENARIOS, store.publish(flow, 1)), 1)


@pytest.mark.parametrize(
    ("scenario", "model", "profile"),
    [
        ("review", "sol", "routine"),
        ("security", "astra", "deep"),
        ("fix_verification", "astra", "deep"),
        ("identity", "astra", "deep"),
        ("infrastructure", "astra", "deep"),
        ("database", "astra", "deep"),
    ],
)
async def test_adaptive_flow_selects_the_model_for_the_stage(
    store, monkeypatch, scenario, model, profile
):
    anchor = connection(store, "team")
    ready_session(store, anchor, "alpha")
    adaptive_flow(store, anchor)
    called = []

    async def infer(client, _prompt):
        called.append(client.effective_model)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    from mira.core.flow_orchestrator import (
        active_review_group,
        domain_for_path,
        needs_deep_model,
        review_needs_deep_model,
    )
    from mira.models import FileChangeType, FileDiff

    context = active_review_group.set(
        (domain_for_path("src/modules/auth/kyc.py"), 0)
        if scenario == "identity"
        else ("shared", 0)
        if scenario in {"database", "infrastructure"}
        else None
    )
    path = {
        "database": "packages/database/src/schema.ts",
        "infrastructure": "infrastructure/pulumi/main.py",
    }.get(scenario)
    sensitive = review_needs_deep_model.set(
        bool(path and needs_deep_model([FileDiff(path, FileChangeType.MODIFIED)]))
    )
    try:
        stage = "review" if scenario in {"database", "identity", "infrastructure"} else scenario
        await AIRuntime(store).provider(LLMConfig(ai_scenario=stage)).complete([])
    finally:
        review_needs_deep_model.reset(sensitive)
        active_review_group.reset(context)
    assert called == [model]
    assert store.runs()[0]["routing_profile"] == profile


async def test_adaptive_flow_reserves_low_quota_and_skips_sessions_near_expiry(store, monkeypatch):
    anchor = connection(store, "team")
    low = ready_session(store, anchor, "low")
    soon = ready_session(store, anchor, "soon", activate=False)
    ready_session(store, anchor, "healthy", activate=False)
    adaptive_flow(store, anchor)
    now = time.time()
    store.set_state(
        f"account-usage:{low}",
        {
            "status": "ready",
            "checked_at": now - 350,
            "windows": [
                {
                    "scope": "account",
                    "window_minutes": 300,
                    "used_percent": 95,
                    "resets_at": now + 1000,
                },
                {
                    "scope": "account",
                    "window_minutes": 10080,
                    "used_percent": 12,
                    "resets_at": now + 5000,
                },
            ],
        },
    )
    secret, revision = Vault(store).read(soon)
    claims = {"exp": now + 60, "sub": "soon"}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    secret["auth"]["tokens"]["access_token"] = f"test.{payload}.signature"
    Vault(store).update(soon, revision, secret)
    called = []

    async def infer(client, _prompt):
        called.append(client.secret["auth"]["tokens"]["account_id"])
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    await AIRuntime(store).provider(LLMConfig()).complete([])
    assert called == ["healthy"]


@pytest.mark.parametrize("held", ["fair_turn", "credential"])
async def test_adaptive_flow_probes_another_model_before_waiting_for_a_fair_turn(
    store, monkeypatch, held
):
    from mira.ai.review_turns import ReviewTurns

    anchor = connection(store, "team")
    credential = ready_session(store, anchor, "alpha")
    alternate = connection(store, "separate", base_url="https://example.com/v1")
    ready_session(store, alternate, "beta")
    adaptive_flow(store, anchor, alternate=alternate)
    runtime = AIRuntime(store)
    provider = runtime.provider(LLMConfig(ai_scenario="security"))
    provider.shared.update(worker=1, job_id=16)
    turns = runtime._review_turns[credential] = ReviewTurns()
    called = []

    async def infer(client, _prompt):
        called.append(client.effective_model)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    occupied = (
        turns.acquire("other-pr", background=False)
        if held == "fair_turn"
        else store.session_lock(credential)
    )
    async with occupied:
        assert await asyncio.wait_for(provider.complete([]), 1) == '{"ok":true}'
    assert called == ["sol"]
    assert provider.attempted_models == ["sol"]
    assert [step["cause"] for step in store.runs()[0]["steps"]] == ["capacity_busy", ""]


def test_adaptive_flow_keeps_persisted_nodes_readable_by_older_workers(store):
    anchor = connection(store, "team")
    ready_session(store, anchor, "alpha")
    adaptive_flow(store, anchor)
    flow_id = store.assignments()["review"]
    [stored] = store.rows("SELECT data FROM ai_flow_versions WHERE flow_id=?", (flow_id,))
    payload = json.loads(stored[0])
    assert all("routing_profile" not in node for node in payload["nodes"])
    assert store.flow(flow_id)["nodes"][0]["routing_profile"] == "deep"


async def test_adaptive_flow_prefers_the_selected_session_until_its_reserve(store, monkeypatch):
    anchor = connection(store, "team")
    selected = ready_session(store, anchor, "selected")
    alternate = ready_session(store, anchor, "alternate", activate=False)
    adaptive_flow(store, anchor)
    now = time.time()

    def set_quota(identifier, used):
        store.set_state(
            f"account-usage:{identifier}",
            {
                "status": "ready",
                "checked_at": now,
                "windows": [
                    {
                        "scope": "account",
                        "window_minutes": 300,
                        "used_percent": used,
                        "resets_at": now + 1800,
                    }
                ],
            },
        )

    set_quota(selected, 70)
    set_quota(alternate, 10)
    used = []

    async def infer(client, _prompt):
        used.append(client.secret["auth"]["tokens"]["account_id"])
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    runtime = AIRuntime(store)
    review = runtime.provider(LLMConfig())
    review.shared.update(pr_key="example/repo#1", job_id=1)
    await review.complete([])
    set_quota(selected, 95)
    await review.complete([])
    assert used == ["selected", "alternate"]


async def test_same_pr_waits_on_the_starred_session_and_another_pr_can_use_backup(
    store, monkeypatch
):
    anchor = connection(store, "team")
    ready_session(store, anchor, "primary")
    ready_session(store, anchor, "backup", activate=False)
    adaptive_flow(store, anchor)
    runtime = AIRuntime(store)
    started = asyncio.Queue()
    release = asyncio.Event()
    waiting_on_star = asyncio.Event()

    class Trace:
        def observe(self, run):
            if any(
                step["phase"] == "waiting_for_session"
                and step["selection_detail"] == "waiting_for_preferred_session_for_pr"
                for step in run["steps"]
            ):
                waiting_on_star.set()

    async def infer(client, prompt):
        account = client.secret["auth"]["tokens"]["account_id"]
        request = next(
            name for name in ("first-request", "second-request", "different-pr") if name in prompt
        )
        await started.put((request, account))
        if request == "first-request":
            await release.wait()
        return '{"ok":true}'

    async def review(pr_key, name):
        provider = runtime.provider(LLMConfig())
        provider.shared.update(
            pr_key=pr_key, job_id=pr_key, review_strategy="v4", audit_trace=Trace()
        )
        return await provider.complete([{"role": "user", "content": name}])

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    first = asyncio.create_task(review("example/repo#1", "first-request"))
    second = None
    try:
        assert await asyncio.wait_for(started.get(), 5) == ("first-request", "primary")
        second = asyncio.create_task(review("example/repo#1", "second-request"))
        await asyncio.wait_for(waiting_on_star.wait(), 5)
        assert not second.done() and started.empty()
        assert await asyncio.wait_for(review("example/repo#2", "different-pr"), 5) == '{"ok":true}'
        assert await asyncio.wait_for(started.get(), 5) == ("different-pr", "backup")
        release.set()
        assert await asyncio.wait_for(second, 5) == '{"ok":true}'
        assert await asyncio.wait_for(started.get(), 5) == ("second-request", "primary")
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)


@pytest.mark.parametrize("backup_works", [True, False], ids=["account-fallback", "model-fallback"])
async def test_pr_uses_another_account_before_switching_models(store, monkeypatch, backup_works):
    from mira.ai.review_turns import ReviewTurns

    anchor = connection(store, "team")
    primary = ready_session(store, anchor, "star-one")
    ready_session(store, anchor, "backup", activate=False)
    other = connection(store, "separate", base_url="https://example.com/v1")
    ready_session(store, other, "star-two")
    adaptive_flow(store, anchor, alternate=other)
    runtime = AIRuntime(store)
    turns = runtime._review_turns[primary] = ReviewTurns()
    provider = runtime.provider(LLMConfig(ai_scenario="security"))
    provider.shared.update(pr_key="example/repo#7", job_id=7)
    accounts = []

    async def infer(client, _prompt):
        accounts.append((client.effective_model, client.secret["auth"]["tokens"]["account_id"]))
        if client.effective_model == "astra" and not backup_works:
            raise LLMError("claude_usage_limit", model=client.effective_model)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    async with turns.acquire("example/repo#8", background=False):
        assert await asyncio.wait_for(provider.complete([]), 5) == '{"ok":true}'
    expected = [("astra", "backup")]
    if not backup_works:
        expected.append(("sol", "star-two"))
    assert accounts == expected


async def test_pr_can_use_a_healthy_login_when_the_starred_login_is_expiring(store, monkeypatch):
    anchor = connection(store, "team")
    ready_session(store, anchor, "team", expires_in=120)
    ready_session(store, anchor, "team", activate=False, label="healthy")
    adaptive_flow(store, anchor)
    provider = AIRuntime(store).provider(LLMConfig())
    provider.shared["pr_key"] = "example/repo#1"
    used = []

    async def infer(client, _prompt):
        used.append(client.secret["auth"]["tokens"]["refresh_token"])
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    await provider.complete([])
    assert used == ["synthetic-team-healthy"]


async def test_adaptive_flow_does_not_send_a_policy_block_to_another_model(store, monkeypatch):
    anchor = connection(store, "team")
    ready_session(store, anchor, "alpha")
    adaptive_flow(store, anchor)
    called = []

    async def infer(client, _prompt):
        called.append(client.effective_model)
        if client.effective_model == "sol":
            raise NonRetriableLLMError("completion_blocked", protocol="responses")
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    with pytest.raises(FlowExhaustedError) as failure:
        await AIRuntime(store).provider(LLMConfig()).complete([])
    assert called == ["sol"]
    assert failure.value.causes[0]["cause"] == "policy"


@pytest.mark.parametrize("same_connection", [True, False])
async def test_another_account_keeps_the_requested_model(store, monkeypatch, same_connection):
    anchor = connection(store, "Primary")
    sibling = anchor if same_connection else connection(store, "Secondary")
    first = ready_session(store, anchor, "alpha")
    second = ready_session(store, sibling, "beta", activate=not same_connection)
    model_flow(store, anchor)
    calls = []

    async def infer(client, _prompt):
        name = client.secret["auth"]["tokens"]["account_id"]
        calls.append((name, client.effective_model))
        if len(calls) == 1:
            raise LLMError("claude_usage_limit", model=client.effective_model)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    provider = AIRuntime(store).provider(LLMConfig())
    assert await provider.complete([]) == '{"ok":true}'
    assert calls == [("alpha", "astra"), ("beta", "astra")]
    run = store.runs()[0]
    assert [(s["credential_id"], s["connection_id"]) for s in run["steps"]] == [
        (first, anchor),
        (second, sibling),
    ]
    assert run["steps"][-1]["selection_reason"] == "alternate_account"
    assert not provider.fallback_attempted
    assert store.connection(anchor)["active_credential"] == first


@pytest.mark.parametrize("separate_runtimes", [False, True])
async def test_distinct_accounts_are_used_concurrently_before_waiting(
    store, monkeypatch, separate_runtimes
):
    anchor = connection(store, "Primary")
    ready_session(store, anchor, "alpha")
    ready_session(store, anchor, "beta", activate=False)
    model_flow(store, anchor)
    started = asyncio.Queue()
    release = asyncio.Semaphore(0)

    async def infer(client, _prompt):
        await started.put((client.secret["auth"]["tokens"]["account_id"], client.effective_model))
        await release.acquire()
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    runtime = AIRuntime(store)

    async def run(worker):
        provider = (AIRuntime(store) if separate_runtimes else runtime).provider(LLMConfig())
        provider.shared.update(worker=worker, job_id=str(worker))
        return await provider.complete([])

    tasks = [asyncio.create_task(run(i)) for i in (1, 2, 3)]
    try:
        accounts = {await asyncio.wait_for(started.get(), 3) for _ in range(2)}
        assert accounts == {("alpha", "astra"), ("beta", "astra")}
        assert started.empty()
        release.release()
        assert (await asyncio.wait_for(started.get(), 3))[1] == "astra"
    finally:
        for _ in tasks:
            release.release()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_account_selection_excludes_disabled_unverified_and_paid_routes(store, monkeypatch):
    anchor = connection(store, "Subscriptions")
    ready_session(store, anchor, "alpha")
    valid = ready_session(store, connection(store, "Secondary"), "beta")
    denied = ready_session(store, connection(store, "Unverified"), "unknown")
    store.set_state(f"access:{denied}:astra:off", {"status": "denied"})
    ready_session(store, connection(store, "Disabled", enabled=False), "disabled")
    ready_session(
        store, connection(store, "Other origin", base_url="https://example.com/v1"), "other"
    )
    paid = Vault(store).stage(anchor, "session", {"OPENAI_API_KEY": "synthetic-paid-key"}, 1)
    secret, revision = Vault(store).read(paid)
    Vault(store).update(paid, revision, secret, {"status": "ready"})
    store.set_state(f"access:{paid}:astra:off", {"status": "verified"})
    model_flow(store, anchor)
    calls = []

    async def infer(client, _prompt):
        name = (client.secret.get("auth") or {}).get("tokens", {}).get("account_id", "paid")
        calls.append((name, client.effective_model))
        if client.effective_model == "astra":
            raise LLMError("claude_usage_limit", model="astra")
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    provider = AIRuntime(store).provider(LLMConfig())
    await provider.complete([])
    assert calls == [("alpha", "astra"), ("beta", "astra"), ("alpha", "sol")]
    assert valid == store.runs()[0]["steps"][1]["credential_id"]
    assert provider.fallback_attempted


async def test_new_model_tries_listed_then_unknown_ready_account(store, monkeypatch):
    anchor = connection(store, "team")
    primary = ready_session(store, anchor, "alpha")
    listed = ready_session(store, anchor, "listed", activate=False)
    unknown = ready_session(store, anchor, "unknown", activate=False)
    excluded = ready_session(store, anchor, "excluded", activate=False)
    for cred in (listed, unknown, excluded):
        store.set_state(f"access:{cred}:astra:off", {})
    # Native discovery may omit a model that the account can actually run.
    for cred, models in ((listed, ["astra"]), (unknown, ["sol"])):
        store.set_state(
            f"catalog:{cred}",
            {
                "status": "listed",
                "checked_at": time.time(),
                "models": [
                    {"id": model, "status": "listed", "source": "codex:model/list"}
                    for model in models
                ],
            },
        )
    store.set_state(f"access:{excluded}:astra:off", {"status": "denied"})
    model_flow(store, anchor)
    calls = []

    async def infer(client, _prompt):
        account = client.secret["auth"]["tokens"]["account_id"]
        calls.append((account, client.effective_model))
        if account in {"alpha", "listed"}:
            raise LLMError("claude_usage_limit", model="astra")
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    await AIRuntime(store).provider(LLMConfig()).complete([])
    assert calls == [("alpha", "astra"), ("listed", "astra"), ("unknown", "astra")]
    assert store.connection(anchor)["active_credential"] == primary
    assert store.state(f"access:{unknown}:astra:off")["status"] == "verified"


async def test_shared_account_limit_blocks_its_other_models_and_duplicate_logins(
    store, monkeypatch
):
    anchor = connection(store, "team")
    ready_session(store, anchor, "alpha")
    ready_session(store, anchor, "alpha", activate=False, label="second")
    ready_session(store, connection(store, "independent"), "beta")
    model_flow(store, anchor)
    calls = []

    async def infer(client, _prompt):
        account = client.secret["auth"]["tokens"]["account_id"]
        model = client.effective_model
        calls.append((account, model))
        if account == "alpha":
            raise LLMError(
                "codex_exit_failed", exit_code=1, detail="429 account-wide quota exhausted"
            )
        if model == "astra":
            raise LLMError("claude_usage_limit", model=model)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    await AIRuntime(store).provider(LLMConfig()).complete([])
    assert calls == [("alpha", "astra"), ("beta", "astra"), ("beta", "sol")]


@pytest.mark.parametrize("organization_limit", [False, True])
async def test_claude_uses_only_authorized_commercial_credentials(
    store, monkeypatch, organization_limit
):
    def claude_connection(name):
        return store.save_connection(
            ConnectionInput(name=name, provider="claude-cli").model_dump(), 1
        )

    def add(conn, kind, value, *, active):
        vault = Vault(store)
        cred = vault.stage(conn, kind, value, 1)
        secret, rev = vault.read(cred)
        vault.update(cred, rev, secret, {"status": "ready"})
        if active:
            vault.activate(conn, cred, 1)
        store.set_state(f"access:{cred}:astra:off", {"status": "verified"})
        return cred

    anchor = claude_connection("Organization")
    add(anchor, "api_key", "commercial-primary", active=True)
    add(anchor, "oauth_token", "unrelated-personal", active=False)
    add(anchor, "api_key", "commercial-secondary", active=False)
    add(claude_connection("Separate billing"), "api_key", "unrelated-paid", active=True)
    model_flow(store, anchor)
    calls = []

    async def infer(client, _prompt):
        key = client.secret.get("api_key") or "personal"
        calls.append((key, client.effective_model))
        if key == "commercial-primary":
            if organization_limit:
                raise LLMError(
                    "codex_exit_failed", exit_code=1, detail="429 organization-wide quota"
                )
            raise LLMError("claude_usage_limit", model=client.effective_model)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedClaude, "_run_codex", infer)
    runtime = AIRuntime(store)
    assert runtime.review_capacity() == 1
    if organization_limit:
        with pytest.raises(FlowExhaustedError):
            await runtime.provider(LLMConfig()).complete([])
        assert calls == [("commercial-primary", "astra")]
    else:
        await runtime.provider(LLMConfig()).complete([])
        assert calls == [("commercial-primary", "astra"), ("commercial-secondary", "astra")]


async def test_pinned_login_waits_for_its_shared_account_without_borrowing(store, monkeypatch):
    anchor = connection(store, "team")
    primary = ready_session(store, anchor, "alpha")
    alias = ready_session(store, anchor, "alpha", activate=False, label="other-login")
    ready_session(store, anchor, "beta", activate=False)
    model_flow(store, anchor)
    started = asyncio.Queue()
    finish = asyncio.Event()

    async def infer(client, prompt):
        started.put_nowait(client.secret["auth"]["tokens"]["refresh_token"])
        await finish.wait()
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    first = AIRuntime(store).provider(LLMConfig())
    second = AIRuntime(store).provider(LLMConfig())
    run = asyncio.create_task(first._call("complete", [], credential_id=primary))
    pinned = None
    try:
        assert (await asyncio.wait_for(started.get(), 2)).endswith("first")
        pinned = asyncio.create_task(second._call("complete", [], credential_id=alias))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(started.get(), 0.1)
        finish.set()
        assert (await asyncio.wait_for(started.get(), 2)).endswith("other-login")
    finally:
        finish.set()
        await asyncio.gather(*(task for task in (run, pinned) if task), return_exceptions=True)
    assert store.runs()[0]["steps"][0]["selection_reason"] == "pinned_credential"
    assert store.connection(anchor)["active_credential"] == primary


@pytest.mark.parametrize("reset_delta,expected", [(600, "beta"), (-1, "alpha")])
async def test_account_selection_respects_only_current_provider_windows(
    store, monkeypatch, reset_delta, expected
):
    anchor = connection(store, "team")
    primary = ready_session(store, anchor, "alpha")
    ready_session(store, anchor, "beta", activate=False)
    now = time.time()
    store.set_state(
        f"account-usage:{primary}",
        {
            "status": "ready",
            "checked_at": now,
            "windows": [
                {
                    "scope": "account",
                    "window_minutes": 300,
                    "used_percent": 100,
                    "remaining_percent": 0,
                    "resets_at": now + reset_delta,
                }
            ],
        },
    )
    model_flow(store, anchor)
    calls = []

    async def infer(client, _prompt):
        calls.append((client.secret["auth"]["tokens"]["account_id"], client.effective_model))
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    await AIRuntime(store).provider(LLMConfig()).complete([])
    assert calls == [(expected, "astra")]
    if reset_delta > 0:
        assert store.runs()[0]["steps"][0]["selection_detail"] == "preferred_account_quota"


def test_managed_activation_accepts_another_verified_account(store):
    anchor = connection(store, "team")
    primary = ready_session(store, anchor, "alpha")
    ready_session(store, anchor, "beta", activate=False)
    model_flow(store, anchor)
    vault = Vault(store)
    secret, revision = vault.read(primary)
    vault.update(primary, revision, secret, {"status": "auth_blocked"})
    runtime = AIRuntime(store)
    runtime.activate(1)
    assert runtime.managed() and runtime.review_capacity() == 1


@pytest.mark.parametrize("phase", ["before_request", "after_success"])
async def test_deleting_a_secondary_during_review_preserves_the_result(store, monkeypatch, phase):
    anchor = connection(store, "team")
    primary = ready_session(store, anchor, "alpha")
    secondary = ready_session(store, anchor, "beta", activate=False)
    ready_session(store, anchor, "gamma", activate=False)
    store.set_state(f"quota:{primary}:astra", {"until": time.time() + 120})
    model_flow(store, anchor)
    runtime = AIRuntime(store)
    provider = runtime.provider(LLMConfig())
    calls = []
    delete_now, resume = asyncio.Event(), asyncio.Event()

    async def infer(client, _prompt):
        calls.append((client.secret["auth"]["tokens"]["account_id"], client.effective_model))
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    original = runtime.broker.provider

    @asynccontextmanager
    async def during_selection(conn, config, selected_id, **kwargs):
        if selected_id == secondary and phase == "before_request":
            delete_now.set()
            await resume.wait()
        async with original(conn, config, selected_id, **kwargs) as client:
            yield client
        if selected_id == secondary and phase == "after_success":
            delete_now.set()
            await resume.wait()

    monkeypatch.setattr(runtime.broker, "provider", during_selection)
    task = asyncio.create_task(provider.complete([]))
    try:
        await asyncio.wait_for(delete_now.wait(), 3)
        store.delete_credential(anchor, secondary, 1)
        resume.set()
        assert await asyncio.wait_for(task, 3) == '{"ok":true}'
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls == [("gamma" if phase == "before_request" else "beta", "astra")]
    assert store.runs()[0]["steps"][-1]["result"] == "success"
    assert not store.state(f"access:{secondary}:astra:off", {})


async def test_distributed_wait_wakes_for_second_slot_and_releases_all_aliases(store):
    entered = asyncio.Event()
    finish = asyncio.Event()
    choices = [("account-a:0", "alias:0"), ("account-a:1", "alias:1")]

    async def waiter():
        async with inference_slots(store, choices, wait=True):
            entered.set()
            await finish.wait()

    async with store.session_lock("alias:0"):
        async with store.session_lock("alias:1"):
            task = asyncio.create_task(waiter())
            await asyncio.sleep(0.05)
            assert not entered.is_set()
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with (
            store.session_lock("alias:1", wait=False),
            store.session_lock("account-a:1", wait=False),
        ):
            pass


async def test_repeated_model_nodes_keep_model_identity_and_do_not_repeat_failed_inference(
    store, monkeypatch
):
    first, second = connection(store, "First"), connection(store, "Second")
    ready_session(store, first, "alpha")
    ready_session(store, second, "beta")
    nodes = [
        {"id": "primary", "name": "First", "model": "astra", "connection_id": first},
        {"id": "peer", "name": "Second", "model": "astra", "connection_id": second},
        {"id": "fallback", "name": "Fallback", "model": "sol", "connection_id": first},
    ]
    flow = FlowInput(
        name="Equivalent nodes",
        nodes=nodes,
        edges=[{"source": "primary", "target": "peer"}, {"source": "peer", "target": "fallback"}],
    )
    store.assign(dict.fromkeys(SCENARIOS, store.publish(flow, 1)), 1)
    runtime = AIRuntime(store)
    simulation = runtime.provider(LLMConfig())
    await simulation._call("complete", [], mode="simulation", faults={"primary": "quota"})
    assert not simulation.fallback_attempted
    calls = []

    async def infer(client, _prompt):
        calls.append((client.secret["auth"]["tokens"]["account_id"], client.effective_model))
        return "invalid response" if client.effective_model == "astra" else '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    provider = runtime.provider(LLMConfig())
    await provider.complete([])
    assert calls == [("alpha", "astra"), ("beta", "astra"), ("alpha", "sol")]
    assert provider.fallback_attempted


async def test_a_revoked_login_tries_its_sibling_without_changing_model(store, monkeypatch):
    anchor = connection(store, "One account")
    revoked = ready_session(store, anchor, "alpha")
    good = ready_session(store, anchor, "alpha", activate=False, label="second-login")
    model_flow(store, anchor)
    calls = []

    async def infer(client, _prompt):
        token = client.secret["auth"]["tokens"]["refresh_token"]
        calls.append((token, client.effective_model))
        if token.endswith("-first"):
            raise LLMError("codex_auth_failed")
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    provider = AIRuntime(store).provider(LLMConfig())
    assert await provider.complete([]) == '{"ok":true}'
    assert calls[-1] == ("synthetic-alpha-second-login", "astra")
    assert {model for _, model in calls} == {"astra"}
    assert store.credential_metadata(revoked)["status"] == "auth_blocked"
    assert store.credential_metadata(good)["status"] == "ready"
    assert not provider.fallback_attempted


@pytest.mark.parametrize("compact,age,expected", [(True, 0, "medium"), (False, 7200, "high")])
async def test_routing_uses_the_same_effective_effort_as_inference(
    store, monkeypatch, compact, age, expected
):
    anchor = connection(store, "team")
    cred = ready_session(store, anchor, "alpha")
    model = "gpt-6.2-sol"
    flow = FlowInput(
        name="Report",
        nodes=[
            {
                "id": "report",
                "name": "Report",
                "connection_id": anchor,
                "model": model,
                "reasoning_effort": "high",
            }
        ],
        edges=[],
    )
    store.assign(dict.fromkeys(SCENARIOS, store.publish(flow, 1)), 1)
    store.set_state(
        f"catalog:{cred}",
        {
            "checked_at": time.time() - age,
            "status": "listed",
            "models": [{"id": model, "reasoning_efforts": ["medium"]}],
        },
    )
    store.set_state(f"access:{cred}:{model}:high", {"status": "denied" if compact else "verified"})
    store.set_state(f"access:{cred}:{model}:medium", {"status": "verified"})
    used = []

    async def infer(client, _prompt):
        used.append(client.config.reasoning_effort)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    report = AIRuntime(store).provider(LLMConfig()).for_scenario("walkthrough")
    report.shared["compact_report"] = compact
    await report.complete([])
    assert used == [expected]
    assert store.runs()[0]["steps"][0]["configured_effort"] == "high"


async def test_managed_codex_keeps_other_account_available_when_original_connection_is_disabled(
    store, monkeypatch
):
    anchor = connection(store, "Original")
    ready_session(store, anchor, "alpha")
    standby = connection(store, "Standby")
    ready_session(store, standby, "beta")
    model_flow(store, anchor)
    disabled = ConnectionInput(
        name="Original", provider="codex-cli", enabled=False, base_url="https://api.openai.com/v1"
    )
    store.save_connection(disabled.model_dump(), 1, connection_id=anchor)
    calls = []

    async def infer(client, _prompt):
        calls.append((client.secret["auth"]["tokens"]["account_id"], client.effective_model))
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    runtime = AIRuntime(store, codex_parallel_requests=2)
    assert runtime.review_capacity() == 1
    assert runtime.finding_verification_capacity() == 2
    assert await runtime.provider(LLMConfig()).complete([]) == '{"ok":true}'
    assert calls == [("beta", "astra")]


def _review_profiles(store, monkeypatch, *, duplicate=False):
    import hashlib

    anchor = store.save_connection(
        ConnectionInput(name="Native CI", provider="claude-cli").model_dump(), 1
    )
    vault = Vault(store)
    profiles = []
    for account in ("one", "two", "unassigned"):
        auth = {"claudeAiOauth": {"accessToken": account, "refreshToken": "test-" + account}}
        cred = vault.stage(anchor, "session", auth, 1)
        secret, revision = vault.read(cred)
        vault.update(cred, revision, secret, {"status": "ready"})
        member = ("one" if duplicate else account) + "@example.test"
        store.set_state(
            "account-usage:" + cred, {"email": member, "status": "ready", "checked_at": time.time()}
        )
        if account == "one":
            vault.activate(anchor, cred, 1)
        if account != "unassigned":
            profiles.append(hashlib.sha256(f"{cred}:{member}".encode()).hexdigest())
        for model in ("astra", "sol"):
            store.set_state(f"access:{cred}:{model}:off", {"status": "verified"})
    monkeypatch.setenv("MIRA_CLAUDE_REVIEW_PROFILES", ",".join(profiles))
    monkeypatch.setenv("MIRA_CLAUDE_REVIEW_OWNER", "acme")
    adaptive_flow(store, anchor)
    return anchor


@pytest.mark.parametrize("second", ["acme/repo#1", "acme/repo#2"])
async def test_operator_claude_reviews_run_isolated_native_profiles(store, monkeypatch, second):
    anchor = _review_profiles(store, monkeypatch)
    selected = store.connection(anchor)["active_credential"]
    runtime = AIRuntime(store)
    started = asyncio.Queue()
    finish = asyncio.Event()

    async def infer(client, prompt):
        started.put_nowait(
            (client.secret["auth"]["claudeAiOauth"]["accessToken"], client.effective_model)
        )
        await finish.wait()
        return '{"ok":true}'

    async def review(key):
        provider = runtime.provider(LLMConfig())
        provider.shared.update(pr_key=key, job_id="17", review_strategy="v4", worker=1)
        return await provider.complete([])

    monkeypatch.setattr(ManagedClaude, "_run_codex", infer)
    assert runtime.review_capacity() == 2
    tasks = [asyncio.create_task(review("acme/repo#1"))]
    try:
        assert await asyncio.wait_for(started.get(), 3) == ("one", "sol")
        tasks.append(asyncio.create_task(review(second)))
        assert await asyncio.wait_for(started.get(), 3) == ("two", "sol")
    finally:
        finish.set()
        await asyncio.gather(*tasks)
    assert store.connection(anchor)["active_credential"] == selected


def test_claude_review_profiles_are_explicit_and_scoped(store, monkeypatch):
    from mira.ai.account_routing import assigned_review_profiles

    anchor = _review_profiles(store, monkeypatch)
    runtime = AIRuntime(store)
    assert len(assigned_review_profiles(store, store.connection(anchor))) == 2

    def slots(key, scenario="review"):
        client = runtime.provider(LLMConfig()).for_scenario(scenario)
        client.shared.update(pr_key=key, job_id="17", review_strategy="v4")
        return client.batch_slots

    assert slots("acme/repo#1") == 2
    assert slots("acme-copy/repo#1") == slots("") == slots("acme/repo#1", "conversation") == 1
    monkeypatch.delenv("MIRA_CLAUDE_REVIEW_PROFILES")
    assert not assigned_review_profiles(store, store.connection(anchor))
    assert slots("acme/repo#1") == 1


def test_duplicate_native_logins_are_one_review_slot(store, monkeypatch):
    from mira.ai.account_routing import assigned_review_profiles

    anchor = _review_profiles(store, monkeypatch, duplicate=True)
    assert AIRuntime(store).review_capacity() == 1
    for member in store.routing_credentials(anchor):
        store.set_state("account-usage:" + member["id"], {})
    assert not assigned_review_profiles(store, store.connection(anchor))


def _fast_verifier(store, monkeypatch, *, codex_first=False):
    from mira.ai.account_routing import assigned_review_profiles
    from mira.ai.review_turns import ReviewTurns

    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    claude = _review_profiles(store, monkeypatch)
    profiles = sorted(assigned_review_profiles(store, store.connection(claude)))
    codex = connection(store, "code")
    account = ready_session(store, codex, "code")
    # A routine task tries Sol before Astra. Both nodes use authorized test profiles.
    if codex_first:
        adaptive_flow(store, claude, alternate=codex)
    else:
        adaptive_flow(store, codex, alternate=claude)
    runtime = AIRuntime(store)
    provider = runtime.provider(LLMConfig(ai_scenario="self_critique"))
    provider.shared.update(
        pr_key="acme/repo#1489",
        job_id="6237",
        worker=5,
        review_strategy="v4",
        finding_verification=True,
        is_historical=lambda: False,
    )
    runtime._review_turns = {c: ReviewTurns() for c in [*profiles, account]}
    calls = []

    async def call(client, prompt):
        calls.append((type(client).__name__, client.effective_model))
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", call)
    monkeypatch.setattr(ManagedClaude, "_run_codex", call)
    return (
        provider,
        [runtime._review_turns[c] for c in profiles],
        runtime._review_turns[account],
        account,
        calls,
    )


async def _wait_for_verification_turn(turns):
    async with asyncio.timeout(2):
        while not all(getattr(turn, "_verification", None) for turn in turns):
            await asyncio.sleep(0.005)


async def test_busy_claude_rechecks_codex_quota_while_queued(store, monkeypatch):
    provider, accounts, _, account, calls = _fast_verifier(store, monkeypatch, codex_first=True)
    store.set_state(f"quota:{account}:sol", {"until": time.time() + 0.8, "cause": "quota"})
    async with (
        accounts[0].acquire("busy", background=False),
        accounts[1].acquire("busy", background=False),
    ):
        task = asyncio.create_task(provider.complete([]))
        try:
            await _wait_for_verification_turn(accounts)
            assert not calls and not task.done()
            assert await asyncio.wait_for(task, 3) == '{"ok":true}'
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert calls == [("ManagedCodex", "sol")]
    assert not any(a.owner or a._verification for a in accounts)
    assert store.runs()[0]["steps"][-1]["session_wait_ms"] > 0


async def test_first_released_account_takes_the_only_request(store, monkeypatch):
    provider, accounts, codex, _, calls = _fast_verifier(store, monkeypatch)
    async with (
        accounts[0].acquire("a", background=False),
        accounts[1].acquire("b", background=False),
    ):
        async with codex.acquire("c", background=False):
            task = asyncio.create_task(provider.complete([]))
            try:
                await _wait_for_verification_turn([*accounts, codex])
                assert not task.done()
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        assert await asyncio.wait_for(task, 2) == '{"ok":true}'
        assert not any(a._verification for a in accounts)
    assert calls == [("ManagedCodex", "astra")]
    assert provider.shared["fallback"]
    assert not provider.runtime.account_router.demand


async def test_fast_verifier_probes_other_accounts_before_same_pr_wait(store, monkeypatch):
    provider, _, codex, _, calls = _fast_verifier(store, monkeypatch, codex_first=True)
    async with codex.acquire("acme/repo#1489", background=False):
        assert await asyncio.wait_for(provider.complete([]), 2) == '{"ok":true}'
    assert calls == [("ManagedClaude", "astra")]


async def test_cancellation_releases_every_pending_turn(store, monkeypatch):
    provider, accounts, codex, _, calls = _fast_verifier(store, monkeypatch)
    async with (
        accounts[0].acquire("a", background=False),
        accounts[1].acquire("b", background=False),
        codex.acquire("c", background=False),
    ):
        task = asyncio.create_task(provider.complete([]))
        try:
            await _wait_for_verification_turn([*accounts, codex])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
    assert not calls and not provider.runtime.account_router.demand
    assert not any(a.owner or a._verification for a in [*accounts, codex])


async def test_expired_verification_cannot_infer_after_queueing(store, monkeypatch):
    from mira.exceptions import ReviewSnapshotChanged

    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    provider, accounts, codex, _, calls = _fast_verifier(store, monkeypatch)
    async with (
        accounts[0].acquire("a", background=False),
        accounts[1].acquire("b", background=False),
        codex.acquire("c", background=False),
    ):
        task = asyncio.create_task(provider.complete([]))
        try:
            await _wait_for_verification_turn([*accounts, codex])
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        provider.shared["is_historical"] = lambda: True
    with pytest.raises(ReviewSnapshotChanged):
        await asyncio.wait_for(task, 2)
    assert not calls and not any(a.owner or a._verification for a in [*accounts, codex])


async def test_background_indexing_yields_to_granted_finding(store, monkeypatch):
    """Unbound indexing cannot jump the queue by going straight to the CLI lease."""
    from mira.ai.review_turns import ReviewTurns

    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    anchor = _review_profiles(store, monkeypatch)
    runtime = AIRuntime(store)
    active = store.connection(anchor)["active_credential"]
    turns = runtime._review_turns[active] = ReviewTurns()
    provider = runtime.provider(LLMConfig(ai_scenario="indexing"))
    seen = asyncio.Event()

    async def infer(client, prompt):
        seen.set()
        return '{"ok":true}'

    monkeypatch.setattr(ManagedClaude, "_run_codex", infer)
    async with turns.acquire("acme/repo#1489", background=False, verification=True):
        task = asyncio.create_task(provider.complete([]))
        try:
            async with asyncio.timeout(2):
                while not turns.background and not task.done():
                    await asyncio.sleep(0.005)
            assert turns.background and not seen.is_set()
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
    assert await asyncio.wait_for(task, 2) == '{"ok":true}'
    assert seen.is_set()
    assert store.runs()[0]["steps"][-1]["priority"] == "background"


async def test_held_credential_cannot_strand_a_verifier_on_one_account(store, monkeypatch):
    provider, profiles, _, account, calls = _fast_verifier(store, monkeypatch, codex_first=True)
    # A diagnostic holds the login, but does not participate in PR turns.
    async with store.session_lock(account):
        async with (
            profiles[0].acquire("x", background=False),
            profiles[1].acquire("y", background=False),
        ):
            task = asyncio.create_task(provider.complete([]))
            await asyncio.sleep(0.25)
            assert not calls
        assert await asyncio.wait_for(task, 3) == '{"ok":true}'
    assert calls == [("ManagedClaude", "astra")]
    assert not provider.runtime.account_router.demand


async def test_quota_learned_at_turn_can_recover_before_other_accounts_release(store, monkeypatch):
    provider, profiles, codex, account, calls = _fast_verifier(store, monkeypatch, codex_first=True)
    async with (
        profiles[0].acquire("a", background=False),
        profiles[1].acquire("b", background=False),
    ):
        async with codex.acquire("c", background=False):
            task = asyncio.create_task(provider.complete([]))
            try:
                await _wait_for_verification_turn([*profiles, codex])
                # Another worker learns the limit after the initial probes.
                store.set_state(
                    f"quota:{account}:sol", {"until": time.time() + 0.8, "cause": "quota"}
                )
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        assert await asyncio.wait_for(task, 3) == '{"ok":true}'
    assert calls == [("ManagedCodex", "sol")]
    steps = store.runs()[0]["steps"]
    assert any(s.get("cause") == "quota" and s.get("retry_at") for s in steps)
    assert not provider.runtime.account_router.demand


@pytest.mark.parametrize("scenario", ["review", "security"])
async def test_live_batch_does_not_pin_its_wait_to_the_first_claude_login(
    store, monkeypatch, scenario
):
    from mira.ai.account_routing import assigned_review_profiles
    from mira.ai.review_turns import ReviewTurns

    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    anchor = _review_profiles(store, monkeypatch)
    primary = store.connection(anchor)["active_credential"]
    (other,) = assigned_review_profiles(store, store.connection(anchor)) - {primary}
    runtime = AIRuntime(store)
    preferred = runtime._review_turns[primary] = ReviewTurns()
    alternate = runtime._review_turns[other] = ReviewTurns()
    calls = []

    async def infer(client, prompt):
        calls.append(client.secret["auth"]["claudeAiOauth"]["accessToken"])
        return '{"ok":true}'

    monkeypatch.setattr(ManagedClaude, "_run_codex", infer)
    provider = runtime.provider(LLMConfig()).for_scenario(scenario)
    provider.shared.update(
        pr_key="acme/repo#1489",
        worker=2,
        job_id="6237",
        review_strategy="v4",
        is_historical=lambda: False,
    )
    async with preferred.acquire("a", background=False):
        async with alternate.acquire("b", background=False):
            task = asyncio.create_task(provider.complete([]))
            try:
                async with asyncio.timeout(2):
                    while not (preferred.foreground and alternate.foreground):
                        await asyncio.sleep(0.005)
                assert not preferred._verification and not alternate._verification
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        assert await asyncio.wait_for(task, 2) == '{"ok":true}'
        assert not preferred.foreground
    assert calls == ["two"]
    assert not runtime.account_router.demand
    assert store.runs()[0]["steps"][-1]["selection_detail"] == "first_available_review_turn"
