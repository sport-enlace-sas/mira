"""Contracts for the managed AI boundary, without provider/network consumption."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mira.ai.api import create_ai_router
from mira.ai.credentials import ManagedClaude, ManagedCodex
from mira.ai.models import SCENARIOS, ConnectionInput, FlowInput
from mira.ai.runtime import AIRuntime, FlowExhaustedError, quota_key
from mira.ai.store import AIStore, ConflictError, Vault
from mira.config import LLMConfig
from mira.dashboard.db import AppDatabase
from mira.exceptions import LLMError, NonRetriableLLMError


@pytest.fixture
def store(tmp_path):
    import mira.ai.runtime as runtime_module

    previous_runtime = runtime_module._runtime
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="only-a-test-password")
    value = AIStore(db, tmp_path / "private")
    db._ai_store = value
    yield value
    runtime_module._runtime = previous_runtime
    db._sqlite_conn.close()


def connection(store, provider="claude-cli", secret="test-secret-never-returned"):
    cid = store.save_connection(ConnectionInput(name=provider, provider=provider).model_dump(), 1)
    kind = "oauth_token" if provider == "claude-cli" else "api_key"
    credential = Vault(store).stage(cid, kind, secret, 1)
    data, revision = Vault(store).read(credential)
    Vault(store).update(credential, revision, data, {"status": "ready"})
    Vault(store).activate(cid, credential, 1)
    return cid, credential


def chain(store, cid, models=("fable", "opus", "sol", "last"), retries=0, *, timeout=120):
    flow = FlowInput(
        name="Review",
        nodes=[
            {
                "id": str(i),
                "name": model,
                "connection_id": cid,
                "model": model,
                "retries": retries,
                "timeout": timeout,
            }
            for i, model in enumerate(models)
        ],
        edges=[{"source": str(i), "target": str(i + 1)} for i in range(len(models) - 1)],
    )
    identifier = store.publish(flow, 1)
    store.assign(dict.fromkeys(SCENARIOS, identifier), 1)
    return identifier


class FakeProvider:
    def __init__(self, invoke):
        self.complete = invoke
        self.complete_with_tools = invoke
        self.usage = {"prompt_tokens": 2, "completion_tokens": 1}


def mock_broker(runtime, invoke):
    @asynccontextmanager
    async def provider(connection, config, credential_id=None):
        async def call(*args, **kwargs):
            return await invoke(config)

        yield FakeProvider(call)

    runtime.broker.provider = provider


def test_vault_encrypts_and_authenticates_identity(store):
    cid, credential = connection(store)
    second = Vault(store).stage(cid, "oauth_token", "second-secret", 1)
    ciphertext = store.rows("SELECT ciphertext FROM ai_credentials WHERE id=?", (credential,))[0][0]
    assert "test-secret" not in ciphertext
    assert "test-secret" not in json.dumps(store.connections() + store.credentials(cid))
    store.execute("UPDATE ai_credentials SET ciphertext=? WHERE id=?", (ciphertext, second))
    with pytest.raises(ValueError, match="Cannot open the credential"):
        Vault(store).read(second)
    assert (store.root / "vault.key").stat().st_mode & 0o777 == 0o600


def test_missing_key_never_replaces_existing_ciphertext(store):
    cid, credential = connection(store)
    (store.root / "vault.key").unlink()
    with pytest.raises(ValueError, match="backup|recovery"):
        Vault(store).read(credential)
    assert not (store.root / "vault.key").exists()


def test_linear_graph_has_no_functional_node_limit(store):
    cid, _ = connection(store)
    fid = chain(store, cid, tuple(f"model-{i}" for i in range(250)))
    assert len(store.flow(fid)["nodes"]) == 250
    bad = store.flow(fid)
    bad["edges"].append({"source": "0", "target": "2"})
    with pytest.raises(ValidationError):
        FlowInput.model_validate({k: bad[k] for k in ("name", "nodes", "edges")})
    with pytest.raises(ValidationError):
        FlowInput(name="Cycle", nodes=bad["nodes"][:2], edges=[{"source": "0", "target": "0"}])


async def test_four_fallbacks_restart_at_first_and_simulation_does_not_change_health(store):
    cid, credential = connection(store)
    fid = chain(store, cid)
    runtime = AIRuntime(store)
    provider = runtime.provider(LLMConfig())
    before = store.credential_metadata(credential)
    faults = {"0": "quota", "1": "auth", "2": "invalid"}
    for _ in range(2):
        assert (
            await provider._call("complete", [], mode="simulation", faults=faults) == '{"ok":true}'
        )
    assert [[s["node_id"] for s in r["steps"]] for r in store.runs()] == [["0", "1", "2", "3"]] * 2
    assert store.credential_metadata(credential) == before
    assert store.state(f"quota:{credential}:fable") is None


async def test_fable_quota_does_not_quarantine_other_claude_models(store):
    cid, credential = connection(store)
    chain(store, cid, ("fable", "haiku"))
    runtime = AIRuntime(store)
    seen = []

    async def invoke(config):
        seen.append(config.model)
        if config.model == "fable":
            raise ValueError("quota exhausted")
        return '{"ok":true}'

    mock_broker(runtime, invoke)
    await runtime.provider(LLMConfig()).complete([])
    assert seen == ["fable", "haiku"]
    assert store.credential_metadata(credential)["status"] == "ready"
    assert store.state(f"quota:{credential}:{quota_key('claude-cli', 'fable')}")
    assert store.state(f"quota:{credential}:haiku") is None


async def test_auth_failure_continues_to_another_connection(store):
    first, bad = connection(store)
    second, good = connection(store, "codex-cli")
    fid = chain(store, first, ("claude", "gpt-6.1-sol"))
    flow = store.flow(fid)
    flow["nodes"][1].update(connection_id=second, reasoning_effort="max")
    store.publish(
        FlowInput(
            name=flow["name"],
            nodes=flow["nodes"],
            edges=flow["edges"],
            expected_version=flow["version"],
        ),
        1,
        fid,
    )
    runtime = AIRuntime(store)
    seen = []

    async def invoke(config):
        seen.append((config.model, config.reasoning_effort))
        if config.model == "claude":
            raise NonRetriableLLMError("claude_auth_failed")
        return '{"ok":true}'

    mock_broker(runtime, invoke)
    assert await runtime.provider(LLMConfig()).complete([])
    assert seen == [("claude", None), ("gpt-6.1-sol", "max")]
    assert store.credential_metadata(bad)["status"] == "auth_blocked"
    assert store.credential_metadata(good)["status"] == "ready"


def codex_session(store, lifetime=7200):
    cid = store.save_connection(
        ConnectionInput(name="managed", provider="codex-cli").model_dump(), 1
    )
    body = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + lifetime}).encode()).decode()
    credential = Vault(store).stage(
        cid, "session", {"tokens": {"access_token": f"x.{body}.x", "refresh_token": "original"}}, 1
    )
    secret, revision = Vault(store).read(credential)
    Vault(store).update(credential, revision, secret, {"status": "ready"})
    Vault(store).activate(cid, credential, 1)
    chain(store, cid, ("astra", "sol"))
    return cid, credential


@pytest.mark.parametrize("slots,workers", [(2, 4), (4, 5), (6, 7), (8, 9)])
async def test_workers_share_readonly_codex_slots_and_recover_cancellation(
    store, monkeypatch, slots, workers
):
    from mira.ai.adaptive_capacity import Pressure

    cid, credential = codex_session(store)
    for name in ("MIRA_LATEST_ONLY", "MIRA_VERIFY_FAST", "MIRA_DYNAMIC_SCALING"):
        monkeypatch.setenv(name, "1")
    runtime = AIRuntime(store, codex_parallel_requests=slots, queue_workers=slots)
    for sample in range(max(0, slots - 4)):
        runtime.capacity.update(Pressure(6, 0.99, 2, 84, 45), sample * 60)
        runtime.apply_capacity()
    before = Vault(store).read(credential)
    started = asyncio.Queue()
    release = asyncio.Event()
    active = set()
    peak = 0

    async def execute(self, prompt):
        nonlocal peak
        assert self.persist is None and self.secret["auth"]["tokens"]["refresh_token"] == ""
        assert self.config.model == "astra"
        active.add(id(self))
        peak = max(peak, len(active))
        started.put_nowait(True)
        try:
            await release.wait()
            return '{"ok":true}'
        finally:
            active.remove(id(self))

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", execute)

    async def review(worker):
        provider = runtime.provider(LLMConfig())
        provider.shared.update(worker=worker, job_id=str(100 + worker))
        return await provider.complete([])

    tasks = [asyncio.create_task(review(i)) for i in range(1, workers + 1)]
    try:
        for _ in range(slots):
            await asyncio.wait_for(started.get(), 3)
        assert len(active) == slots and not runtime.worker_connection_free(cid)
        with pytest.raises(ConflictError):
            async with store.session_lock(credential, wait=False):
                pytest.fail("An exclusive writer must wait for all readers")
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        await asyncio.wait_for(started.get(), 3)
        assert len(active) == slots
    finally:
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert results[1:] == ['{"ok":true}'] * (workers - 1)
    assert peak == slots and not active
    assert runtime.worker_connection_free(cid) and runtime._review_turns[credential].owner is None
    assert Vault(store).read(credential) == before
    runs = store.runs()
    assert {r["worker"] for r in runs} == set(range(1, workers + 1))
    assert {r["steps"][0]["session_slot"] for r in runs} == set(range(1, slots + 1))
    assert all(r["steps"][0]["session_mode"] == "shared" for r in runs)
    assert "original" not in json.dumps(runs)


@pytest.mark.parametrize("slots", [2, 4])
async def test_v4_can_review_parallel_batches_on_one_codex_credential(store, monkeypatch, slots):
    from mira.ai.runtime import batch_limit

    codex_session(store)  # Astra and Sol both reference this credential.
    runtime = AIRuntime(store, codex_parallel_requests=slots)
    provider = runtime.provider(LLMConfig())
    provider.shared.update(worker=1, job_id="42", pr_key="org/repo#1")
    assert batch_limit(provider, 8) == 1
    provider.shared["review_strategy"] = "v4"
    assert batch_limit(provider, 8) == slots
    assert batch_limit(provider, 1) == 1
    started = asyncio.Queue()
    finish = asyncio.Event()

    async def infer(self, prompt):
        started.put_nowait(True)
        await finish.wait()
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    tasks = [asyncio.create_task(provider.complete([])) for _ in range(slots)]
    try:
        for _ in tasks:
            await asyncio.wait_for(started.get(), timeout=3)
    finally:
        finish.set()
        await asyncio.gather(*tasks)
    steps = [run["steps"][0] for run in store.runs()]
    assert {step["session_slot"] for step in steps} == set(range(1, slots + 1))
    assert all(step["review_strategy"] == "v4" for step in steps)


@pytest.mark.parametrize("slots", [2, 4])
@pytest.mark.parametrize("lifetime", [60, 7200])
async def test_parallel_codex_refreshes_only_under_exclusive_lock(
    store, monkeypatch, lifetime, slots
):
    _, credential = codex_session(store, lifetime=lifetime)
    runtime = AIRuntime(store, codex_parallel_requests=slots)
    calls = []

    async def execute(self, prompt):
        calls.append(self.secret["auth"]["tokens"]["refresh_token"])
        if self.persist is None:
            raise NonRetriableLLMError("codex_auth_failed")
        with pytest.raises(ConflictError):
            async with store.session_lock(credential, shared=True, wait=False):
                pytest.fail("A refresh must exclude readers")
        self.secret["auth"]["tokens"]["refresh_token"] = "rotated"
        self.persist(self.secret)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", execute)
    provider = runtime.provider(LLMConfig())
    provider.shared.update(worker=4, job_id="300")
    assert await provider.complete([]) == '{"ok":true}'
    assert calls == (["original"] if lifetime == 60 else ["", "original"])
    assert Vault(store).read(credential)[0]["auth"]["tokens"]["refresh_token"] == "rotated"
    assert store.runs()[0]["steps"][0]["session_mode"] == "exclusive"


async def test_waiting_refresh_precedes_new_shared_codex_reader(store):
    _, credential = codex_session(store)
    order = []

    async def use(shared):
        async with store.session_lock(credential, shared=shared):
            order.append("reader" if shared else "refresh")

    async with store.session_lock(credential, shared=True):
        first = asyncio.create_task(use(False))
        await asyncio.sleep(0)
        second = asyncio.create_task(use(True))
        await asyncio.sleep(0)
        assert not order
    await asyncio.wait_for(asyncio.gather(first, second), 3)
    assert order == ["refresh", "reader"]


async def test_codex_slot_limit_spans_independent_runtimes(store):
    cid, credential = codex_session(store)
    broker = AIRuntime(store).broker
    other = AIRuntime(store).broker
    config = LLMConfig()
    connection = store.connection(cid)
    async with (
        asyncio.timeout(3),
        broker.provider(connection, config, credential, parallel_slot=1),
        other.provider(connection, config, credential, parallel_slot=2),
        broker.provider(connection, config, credential, parallel_slot=3),
        other.provider(connection, config, credential, parallel_slot=4),
    ):
        with pytest.raises(TimeoutError):
            async with (
                asyncio.timeout(0.15),
                other.provider(connection, config, credential, parallel_slot=4),
            ):
                pytest.fail("A fifth process must not borrow an occupied slot")
    async with asyncio.timeout(2), store.session_lock(credential):
        pass


async def test_native_refreshes_are_serialized_and_persisted(store, monkeypatch):
    cid = store.save_connection(
        ConnectionInput(name="exclusive", provider="codex-cli").model_dump(), 1
    )
    credential = Vault(store).stage(
        cid, "session", {"tokens": {"access_token": "access", "refresh_token": "old"}}, 1
    )
    runtime = AIRuntime(store)
    started, release = asyncio.Event(), asyncio.Event()
    snapshots = []

    async def execute(self, prompt):
        snapshots.append(self.secret["auth"]["tokens"]["refresh_token"])
        if len(snapshots) == 1:
            started.set()
            await release.wait()
            self.secret["auth"]["tokens"]["refresh_token"] = "new"
            self.persist(self.secret)
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", execute)

    async def invoke(worker):
        async with worker.broker.provider(
            store.connection(cid), LLMConfig(), credential
        ) as provider:
            return await provider.complete([])

    first = asyncio.create_task(invoke(runtime))
    await started.wait()
    # Distinct schedulers must also observe the persisted refresh in order.
    second = asyncio.create_task(invoke(AIRuntime(store)))
    await asyncio.sleep(0.01)
    assert snapshots == ["old"]
    release.set()
    await asyncio.gather(first, second)
    assert snapshots == ["old", "new"]
    assert Vault(store).read(credential)[0]["auth"]["tokens"]["refresh_token"] == "new"


def test_stale_credential_updates_and_old_rotations_are_rejected(store):
    cid, old = connection(store)
    secret, revision = Vault(store).read(old)
    Vault(store).update(old, revision, secret)
    with pytest.raises(ConflictError):
        Vault(store).update(old, revision, {"oauth_token": "stale"})
    fresh = Vault(store).stage(cid, "oauth_token", "new-token", 1)
    data, rev = Vault(store).read(fresh)
    Vault(store).update(fresh, rev, data, {"status": "ready"})
    Vault(store).activate(cid, fresh, 1)
    with pytest.raises(ConflictError):
        Vault(store).activate(cid, old, 1)
    assert store.connection(cid)["active_credential"] == fresh
    fid = chain(store, cid, ("model",))
    flow = store.flow(fid)
    update = FlowInput(name=flow["name"], nodes=flow["nodes"], edges=[], expected_version=1)
    store.publish(update, 1, fid)
    with pytest.raises(ConflictError):
        store.publish(update, 1, fid)
    assert store.flow(fid)["version"] == 2
    assert store.rows("SELECT COUNT(*) FROM ai_flow_versions WHERE flow_id=?", (fid,))[0][0] == 2


@pytest.mark.parametrize("phase", ["waiting_for_session", "requesting"])
async def test_cancellation_stops_chain_and_releases_session_lock(store, phase):
    cid, credential = connection(store)
    chain(store, cid, ("first", "second"))
    runtime = AIRuntime(store)
    review = runtime.provider(LLMConfig())
    review.shared["worker"] = 1
    started = asyncio.Event()
    seen = []

    @asynccontextmanager
    async def broker(connection, config, credential_id):
        if phase == "waiting_for_session":
            started.set()
        async with store.session_lock(credential_id):

            async def infer(*args, **kwargs):
                seen.append(config.model)
                started.set()
                await asyncio.Event().wait()

            yield FakeProvider(infer)

    async def cancel_review():
        task = asyncio.create_task(review.complete([]))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert runtime.worker_connection_busy(cid, 2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    runtime.broker.provider = broker
    if phase == "waiting_for_session":
        async with store.session_lock(credential):
            await cancel_review()
        assert seen == []
    else:
        await cancel_review()
        assert seen == ["first"]

    run = store.runs()[0]
    assert run["status"] == "cancelled"
    step = run["steps"][0]
    assert (step["result"], step["cause"]) == ("cancelled", "cancelled")
    assert "session_wait_ms" in step and "inference_ms" in step
    assert not runtime.worker_connection_busy(cid, 2)
    async with asyncio.timeout(1), store.session_lock(credential):
        pass


async def test_timeout_invalid_response_and_node_retries_are_bounded(store):
    cid, _ = connection(store)
    chain(store, cid, ("invalid", "valid"), retries=1)
    runtime = AIRuntime(store)
    seen = []

    async def invoke(config):
        seen.append(config.model)
        if config.model == "invalid":
            return "not-json-with-a-secret-that-must-not-leak"
        return '{"ok":true}'

    mock_broker(runtime, invoke)
    await runtime.provider(LLMConfig()).complete([])
    assert seen == ["invalid", "invalid", "valid"]
    assert "secret" not in json.dumps(store.runs())
    assert [s["cause"] for s in store.runs()[0]["steps"]] == ["invalid", "invalid", ""]


async def test_snapshot_and_scenario_bindings_are_independent(store):
    cid, _ = connection(store)
    fid = chain(store, cid, ("old-model",))
    runtime = AIRuntime(store)
    old = runtime.provider(LLMConfig())
    existing = store.flow(fid)
    existing["nodes"][0]["model"] = "new-model"
    store.publish(
        FlowInput(name="Updated", nodes=existing["nodes"], edges=[], expected_version=1), 1, fid
    )
    other = chain(store, cid, ("summary-model",))
    store.assign({s: fid for s in SCENARIOS if s != "summary"}, 1)
    store.assign({"summary": other}, 1)
    fresh = runtime.provider(LLMConfig())
    assert old.snapshot["review"]["nodes"][0]["model"] == "old-model"
    assert fresh.snapshot["review"]["nodes"][0]["model"] == "new-model"
    assert fresh.for_scenario("summary").snapshot["summary"]["nodes"][0]["model"] == "summary-model"


async def test_review_workers_share_the_flow_and_use_an_available_fallback(store):
    claude, claude_credential = connection(store)
    codex, _ = connection(store, "codex-cli", secret="a-distinct-test-secret")
    fid = chain(store, claude, ("claude-test", "codex-test"))
    flow = store.flow(fid)
    flow["nodes"][1]["connection_id"] = codex
    store.publish(
        FlowInput(name="Mixed flow", nodes=flow["nodes"], edges=flow["edges"], expected_version=1),
        1,
        fid,
    )
    runtime = AIRuntime(store)
    primary = runtime.provider(LLMConfig())
    secondary = runtime.provider(LLMConfig())
    primary.shared["worker"] = 1
    secondary.shared["worker"] = 2
    assert runtime.review_capacity() == 2
    assert primary.snapshot == secondary.snapshot
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def invoke(config):
        calls.append(config.provider)
        if config.provider == "claude-cli" and not started.is_set():
            started.set()
            await release.wait()
        return '{"ok":true}'

    mock_broker(runtime, invoke)
    task = asyncio.create_task(primary.complete([]))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(secondary.for_scenario("security").complete([]), 2)
        assert calls == ["claude-cli", "codex-cli"]
        assert store.runs()[0]["steps"][0]["cause"] == "capacity_busy"
    finally:
        release.set()
        await task

    await secondary.complete([])
    assert calls[-1] == "claude-cli"  # The next job starts at the same first node.

    arrival = asyncio.Queue()
    reserve = runtime.worker_connection

    @asynccontextmanager
    async def watched_reservation(connection_id, worker):
        arrival.put_nowait(connection_id)
        async with reserve(connection_id, worker):
            yield

    runtime.worker_connection = watched_reservation
    async with reserve(codex, 2):
        async with reserve(claude, 1):
            task = asyncio.create_task(secondary.complete([]))
            queued_connection = await asyncio.wait_for(arrival.get(), 2)
        await asyncio.wait_for(task, 2)
    assert queued_connection == claude  # Worker 2 already had an attempt on Codex.
    assert calls == ["claude-cli", "codex-cli", "claude-cli", "claude-cli"]

    store.set_state(f"quota:{claude_credential}:claude-test", {"until": time.time() + 120})
    assert runtime.review_capacity() == 1


@pytest.mark.parametrize("cancel", [None, "waiting", "holding"])
async def test_shared_connection_queues_review_attempts_in_order(store, cancel):
    cid, credential = connection(store)
    chain(store, cid, ("shared-model",))
    runtime = AIRuntime(store)
    first_review = runtime.provider(LLMConfig())
    second_review = runtime.provider(LLMConfig())
    first_review.shared.update(worker=1, job_id="1")
    second_review.shared.update(worker=2, job_id="2")
    arrival = asyncio.Queue()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    broker_entries = []
    inferred = []
    tasks = []
    from mira.ai.review_turns import ReviewTurns

    # Admission now happens one layer before the worker lock. Observe that
    # queue directly and still verify exclusive access to the real broker.
    class WatchedTurns(ReviewTurns):
        @asynccontextmanager
        async def acquire(self, pr, **kwargs):
            arrival.put_nowait(pr)
            async with super().acquire(pr, **kwargs):
                yield

    async def infer(messages, **kwargs):
        label = messages[0]["content"]
        inferred.append(label)
        if label == "first":
            first_started.set()
            await release_first.wait()
        return '{"ok":true}'

    @asynccontextmanager
    async def broker(connection, config, credential_id):
        broker_entries.append(credential_id)
        async with store.session_lock(credential_id):
            yield FakeProvider(infer)

    runtime._review_turns[credential] = WatchedTurns()
    runtime.broker.provider = broker

    async def launch(review, label):
        task = asyncio.create_task(review.complete([{"role": "user", "content": label}]))
        tasks.append(task)
        assert await asyncio.wait_for(arrival.get(), 2) == review.shared["job_id"]
        return task

    try:
        first = await launch(first_review, "first")
        await asyncio.wait_for(first_started.wait(), 2)
        second = await launch(second_review, "second")
        await launch(first_review, "late")
        assert broker_entries == [credential]
        assert inferred == ["first"]

        cancelled = {"waiting": second, "holding": first}.get(cancel)
        if cancelled is not None:
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
        if cancel != "holding":
            release_first.set()
        remaining = [task for task in tasks if task is not cancelled]
        assert await asyncio.wait_for(asyncio.gather(*remaining), 2) == ['{"ok":true}'] * len(
            remaining
        )
        assert inferred == (
            ["first", "late"] if cancel == "waiting" else ["first", "second", "late"]
        )
        assert runtime.worker_connection_free(cid)
        async with asyncio.timeout(2), store.session_lock(credential):
            pass
        assert sum(run["status"] == "cancelled" for run in store.runs()) == int(
            cancelled is not None
        )
    finally:
        release_first.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_buffered_review_trace_coalesces_and_retries_without_holding_review(
    store, monkeypatch
):
    from mira.ai.audit import AuditWriter, ReviewTrace

    attempts = []
    save_runs = store.save_runs

    def save(batch):
        attempts.append(batch)
        if len(attempts) == 1:
            raise ConnectionError("synthetic database interruption")
        save_runs(batch)

    monkeypatch.setattr(store, "save_runs", save)
    writer = AuditWriter(store, interval=0.001)
    assert store.db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=42,
        head_sha="a" * 40,
        pr_url="https://github.com/o/r/pull/42",
        pr_title="review",
        installation_id=1,
        is_private=True,
    )
    job = store.db.claim_next_review_job()
    assert job is not None
    trace = ReviewTrace(writer, job.id, 1, 2)
    trace.started_monotonic -= 2
    run = {
        "id": "first-run",
        "job_id": str(job.id),
        "created_at": time.time(),
        "scenario": "security",
        "status": "running",
        "steps": [],
    }
    trace.observe(run)
    run["status"] = "success"
    run["finished_at"] = time.time()
    run["steps"].append(
        {
            "result": "success",
            "provider": "codex-cli",
            "model": "sol",
            "duration_ms": 50,
            "usage": {"prompt_tokens": 5, "completion_tokens": 6},
        }
    )
    trace.observe(run)
    with pytest.raises(TimeoutError), trace.measure("review"):
        raise TimeoutError("detail excluded from telemetry")
    trace.record_job_metrics({"input_tokens": 5, "output_tokens": 6})
    trace.finish("failed")
    assert not attempts  # The review submits events without waiting for storage.
    await writer.close()
    assert len(attempts) == 2
    assert len(attempts[-1]) == 3
    final = store.review_trace(job.id)
    assert final["status"] == "failed"
    assert next(s for s in final["stages"] if s["id"] == "review")["errors"] == ["TimeoutError"]
    stage = next(s for s in final["stages"] if s["id"] == "security")
    assert stage["status"] == "completed"
    assert stage["models"][0]["input_tokens"] == 5
    assert stage["models"][0]["output_tokens"] == 6
    assert [r["id"] for r in store.runs(str(job.id))] == ["first-run"]
    save_runs(attempts[-1])  # Duplicate delivery must not re-add the counters.
    [listed] = store.db.list_review_jobs()
    assert listed.audit_duration_ms >= 2_000
    assert (listed.input_tokens, listed.output_tokens) == (5, 6)


@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_review_progress_waits_for_inflight_edit_before_final_report(
    monkeypatch, cancel_waiter
):
    from mira.ai.audit import ReviewTrace

    wait_for = asyncio.wait_for

    async def shorten_progress_timeout(awaitable, timeout):
        # Exercise the old ten-second deadline without adding ten seconds to CI.
        return await wait_for(awaitable, 0.01 if timeout == 10 else timeout)

    monkeypatch.setattr(asyncio, "wait_for", shorten_progress_timeout)
    trace = ReviewTrace(SimpleNamespace(submit=lambda snapshot: None), 42, 1, 2)
    edit_started, release_edit = asyncio.Event(), asyncio.Event()
    writes = []

    async def edit():
        edit_started.set()
        await release_edit.wait()
        writes.append("progress")

    async def publish(_body):
        # A provider edit already running in a thread survives cancellation
        # of the awaiting coroutine.
        await asyncio.shield(asyncio.create_task(edit()))

    async def finalize():
        await trace.stop_progress()
        writes.append("final report")

    trace.bind_progress(publish, interval=0)
    await wait_for(edit_started.wait(), 2)
    if cancel_waiter:
        waiter = asyncio.create_task(trace.stop_progress())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    final = asyncio.create_task(finalize())
    try:
        with pytest.raises(TimeoutError):
            await wait_for(asyncio.shield(final), 0.05)
        assert writes == []
    finally:
        release_edit.set()
        await wait_for(final, 2)
        trace.finish("completed")
    assert writes == ["progress", "final report"]


async def test_live_trace_records_failed_and_running_nodes_before_provider_finishes(store):
    cid, _ = connection(store)
    chain(store, cid, ("invalid", "working"))
    runtime = AIRuntime(store)
    started, release = asyncio.Event(), asyncio.Event()

    async def invoke(config):
        if config.model == "invalid":
            raise ValueError("invalid_response")
        started.set()
        await release.wait()
        return '{"ok":true}'

    mock_broker(runtime, invoke)
    task = asyncio.create_task(runtime.provider(LLMConfig()).complete([]))
    await asyncio.wait_for(started.wait(), timeout=5)
    run = store.runs()[0]
    assert run["status"] == "running"
    assert run["steps"][0]["result"] == "failed"
    assert run["steps"][1]["result"] == "running"
    assert run["steps"][1]["phase"] == "requesting"
    release.set()
    assert await task == '{"ok":true}'
    assert store.runs()[0]["steps"][1]["phase"] == "finished"


async def test_live_trace_distinguishes_session_wait_and_persists_cancellation(store):
    cid, _ = connection(store)
    chain(store, cid, ("waiting",))
    runtime = AIRuntime(store)
    waiting, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def provider(*args, **kwargs):
        waiting.set()
        await release.wait()
        yield FakeProvider(AsyncMock(return_value='{"ok":true}'))

    runtime.broker.provider = provider
    task = asyncio.create_task(runtime.provider(LLMConfig()).complete([]))
    await asyncio.wait_for(waiting.wait(), timeout=5)
    assert store.runs()[0]["steps"][0]["phase"] == "waiting_for_session"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    run = store.runs()[0]
    assert run["status"] == "cancelled"
    assert run["steps"][0]["result"] == "cancelled"
    assert run["steps"][0]["phase"] == "finished"


async def test_session_wait_obeys_node_timeout_and_continues_to_next_provider(store):
    first, credential = connection(store)
    second, _ = connection(store, "codex-cli")
    flow = FlowInput.model_validate(
        {
            "name": "Busy account",
            "nodes": [
                {
                    "id": "busy",
                    "name": "Busy Claude",
                    "connection_id": first,
                    "model": "busy",
                    "timeout": 1,
                },
                {
                    "id": "available",
                    "name": "Available Codex",
                    "connection_id": second,
                    "model": "working",
                },
            ],
            "edges": [{"source": "busy", "target": "available"}],
        }
    )
    fid = store.publish(flow, 1)
    store.assign(dict.fromkeys(SCENARIOS, fid), 1)
    runtime = AIRuntime(store)
    released = asyncio.Event()
    waiting = asyncio.Event()
    invoked = []

    @asynccontextmanager
    async def provider(conn, config, active_id=None):
        if conn["id"] == first:
            try:
                await waiting.wait()
            finally:
                released.set()
        invoked.append(config.model)
        yield FakeProvider(AsyncMock(return_value='{"ok":true}'))

    runtime.broker.provider = provider
    assert (
        await asyncio.wait_for(runtime.provider(LLMConfig()).complete([]), timeout=5)
        == '{"ok":true}'
    )
    assert released.is_set()
    assert invoked == ["working"]
    run = store.runs()[0]
    assert run["steps"][0]["cause"] == "session_timeout"
    assert run["steps"][0]["inference_ms"] == 0
    assert run["steps"][1]["result"] == "success"
    assert store.credential_metadata(credential)["status"] == "ready"


@pytest.mark.parametrize("output_budget", [4096, 16384])
async def test_incompatible_context_is_skipped_without_truncation(store, output_budget):
    cid, _ = connection(store)
    fid = chain(store, cid, ("small", "large"))
    flow = store.flow(fid)
    flow["nodes"][0]["context_window"] = 1024
    store.publish(
        FlowInput(name="Context", nodes=flow["nodes"], edges=flow["edges"], expected_version=1),
        1,
        fid,
    )
    runtime = AIRuntime(store)
    invoke = AsyncMock(return_value='{"ok":true}')
    mock_broker(runtime, invoke)
    provider = runtime.provider(LLMConfig(max_tokens=output_budget))
    await provider.complete([{"role": "user", "content": "whole request"}])
    assert invoke.await_count == 1
    assert store.runs()[0]["steps"][0]["cause"] == "context_incompatible"
    skipped = store.runs()[0]["steps"][0]
    assert skipped["context_window"] == 1024
    assert skipped["input_tokens_estimated"] < skipped["context_window"]
    assert skipped["output_tokens_reserved"] == output_budget
    assert "1024" in skipped["action"]


def test_native_catalog_exposes_documented_capacity_without_claiming_access():
    from mira.ai.catalog import curated

    claude = {m["id"]: m for m in curated("claude-cli")}
    assert claude["claude-opus-5-5"]["context_window"] == 1_000_000
    assert claude["claude-opus-5-5"]["status"] == "unverified"
    sol = next(m for m in curated("codex-cli") if m["id"] == "gpt-6.1-sol")
    assert sol["context_window"] == 1_050_000
    assert sol["default_context_window"] == 500_000
    assert sol["status"] == "unverified"


def test_cli_model_effort_and_filesystem_restrictions_are_explicit(tmp_path):
    provider = ManagedCodex(
        LLMConfig(model="gpt-6.1-sol", reasoning_effort="max"), {"auth": {}}, lambda value: None
    )
    command = provider._command(str(tmp_path / "result.txt"))
    assert command[command.index("-m") + 1] == "gpt-6.1-sol"
    assert 'model_reasoning_effort="max"' in command
    assert "--sandbox" not in command
    assert "project_doc_max_bytes=0" in command
    policy = next(value for value in command if value.startswith("permissions.mira.filesystem="))
    filesystem = tomllib.loads("filesystem=" + policy.split("=", 1)[1])["filesystem"]
    assert filesystem[":root"] == "deny"
    assert filesystem[":minimal"] == "read"
    assert filesystem["/proc"] == "deny"
    assert "permissions.mira.network.enabled=false" in command
    assert "MIRA_CODEX_AUTH_JSON" not in provider._env(str(tmp_path), str(tmp_path))
    claude = ManagedClaude(LLMConfig(reasoning_effort="max"), {"auth": {}}, lambda value: None)
    assert claude._command()[-2:] == ["--effort", "max"]


@pytest.mark.skipif(
    not shutil.which("codex"), reason="Native Codex CLI is optional outside the image"
)
def test_native_codex_profile_denies_vault_other_sessions_and_process_environment(tmp_path):
    private = tmp_path / "vault"
    private.mkdir()
    (private / "vault.key").write_bytes(b"test-canary")
    other = tmp_path / "other-connection-auth.json"
    other.write_text('{"token":"test-canary"}')
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    provider = ManagedCodex(
        LLMConfig(model="gpt-6.1-sol", reasoning_effort="max"),
        {"auth": {}},
        lambda value: None,
        private,
    )
    configured = provider._command(str(tmp_path / "result.txt"))
    overrides = []
    for index, argument in enumerate(configured[:-1]):
        if argument == "-c":
            overrides += ["-c", configured[index + 1]]
    verifier = "import pathlib,sys; denied=0\nfor name in sys.argv[1:]:\n try: pathlib.Path(name).read_bytes()\n except (PermissionError,FileNotFoundError): denied+=1\nsys.exit(0 if denied==len(sys.argv)-1 else 1)"
    result = subprocess.run(
        [
            "codex",
            "sandbox",
            "-P",
            "mira",
            *overrides,
            "-C",
            str(workspace),
            "--",
            "/usr/bin/python3",
            "-c",
            verifier,
            str(private / "vault.key"),
            str(other),
            f"/proc/{os.getpid()}/environ",
        ],
        env=provider._env(str(home), str(home)),
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def test_persistence_survives_restart_without_provider_env(store, monkeypatch):
    cid, credential = connection(store)
    chain(store, cid)
    for key in ("CLAUDE_CODE_OAUTH_TOKEN", "MIRA_CODEX_AUTH_JSON", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    restarted = AIStore(AppDatabase(store.db._url), store.root)
    assert Vault(restarted).read(credential)[0]["oauth_token"] == "test-secret-never-returned"
    assert restarted.assignments()["review"]
    restarted.db._sqlite_conn.close()


def test_activation_requires_verified_models_and_database_failure_is_closed(store, monkeypatch):
    cid, credential = connection(store)
    chain(store, cid, ("gpt-6.1-sol",))
    runtime = AIRuntime(store)
    with pytest.raises(ValueError, match="Verify"):
        runtime.activate(1)
    store.set_state(f"access:{credential}:gpt-6.1-sol:off", {"status": "verified"})
    runtime.activate(1)
    assert runtime.managed()
    monkeypatch.setattr(store, "state", lambda *args: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(OSError):
        runtime.managed()
    assert (store.root / "managed").exists()


def api_client(store, user):
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.user = user
        return await call_next(request)

    app.include_router(create_ai_router(store.db))
    return TestClient(app)


def test_run_views_translate_historical_system_actions_and_preserve_operator_names(store):
    old = {
        "id": "past",
        "created_at": 123,
        "flow_id": "diagnostic",
        "steps": [
            {
                "node_id": "connection-test",
                "node_name": "Prueba de conexión",
                "action": "Reconectar o rotar la credencial",
            },
            {
                "node_id": "custom",
                "node_name": "Prueba de conexión",
                "action": "La solicitud requiere aproximadamente 1200 tokens y el nodo admite 900. Ajusta el contexto o elige otro modelo",
            },
        ],
    }
    store.save_run(old)
    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        listed = client.get("/api/ai/runs").json()
        detail = client.get("/api/ai/runs/past").json()
    assert listed == [detail]
    first, second = detail["steps"]
    assert first["node_name"] == "Connection test" and "rotate" in first["action"]
    assert second["node_name"] == "Prueba de conexión"
    assert "1200 tokens" in second["action"] and "supports 900" in second["action"]
    assert json.loads(store.rows("SELECT data FROM ai_runs WHERE id=?", ("past",))[0][0]) == old


def test_catalog_keeps_verified_unlisted_models_after_native_refresh(store, monkeypatch):
    cid, credential = connection(store, "codex-cli")
    catalog = {
        "models": [
            {"id": "gpt-6-astra", "name": "Astra", "source": "codex:model/list", "status": "listed"}
        ],
        "status": "listed",
        "checked_at": 10,
    }
    store.set_state(f"catalog:{credential}", catalog)
    store.set_state(
        f"access:{credential}:gpt-6.1-sol:max", {"status": "verified", "checked_at": 20}
    )

    async def refresh(*args):
        store.set_state(f"catalog:{credential}", catalog)
        return catalog

    monkeypatch.setattr("mira.ai.api.discover", refresh)
    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        for response in (
            client.get(f"/api/ai/connections/{cid}/models"),
            client.post(f"/api/ai/connections/{cid}/models/refresh"),
        ):
            assert response.status_code == 200
            models = {m["id"]: m for m in response.json()["models"]}
            assert models["gpt-6-astra"]["status"] == "listed"
            assert models["gpt-6.1-sol"]["status"] == "unverified"
            assert models["gpt-6.1-sol"]["access"]["max"] == {
                "status": "verified",
                "checked_at": 20,
            }
            assert "test-secret-never-returned" not in response.text


async def test_auto_catalog_refreshes_active_session_on_version_change_and_expiry(
    store, monkeypatch
):
    from mira.ai import catalog

    _, credential = connection(store, "codex-cli")
    _, inactive = connection(store, "codex-cli")
    inactive_connection = store.credential_metadata(inactive)["connection_id"]
    disabled = store.connection(inactive_connection)
    store.save_connection({**disabled, "enabled": False}, 1, connection_id=inactive_connection)
    now = 1_800_000_000.0
    monkeypatch.setattr(catalog.time, "time", lambda: now)
    monkeypatch.setenv("MIRA_CODEX_CLI_VERSION", "0.170.0")
    models = [{"id": "gpt-6.2-sol", "source": "codex:model/list", "status": "listed"}]
    native = AsyncMock(return_value=models)
    monkeypatch.setattr(catalog, "codex_models", native)
    key = f"catalog:{credential}"
    store.set_state(key, {"models": [], "checked_at": now, "client_version": "0.154.0"})

    async with store.session_lock(credential):
        await catalog.refresh_due_codex_catalogs(store)
        native.assert_not_awaited()

    await catalog.refresh_due_codex_catalogs(store)
    verified = store.state(key, {})
    assert verified["models"] == models
    assert verified["client_version"] == "0.170.0"
    assert verified["refresh_mode"] == "automatic"
    assert verified["checked_at"] == now
    await catalog.refresh_due_codex_catalogs(store)
    native.assert_awaited_once()

    now += catalog.CODEX_CATALOG_TTL
    native.side_effect = RuntimeError("temporary outage")
    await catalog.refresh_due_codex_catalogs(store)
    failed = store.state(key, {})
    assert failed["models"] == models
    assert failed["checked_at"] == verified["checked_at"]
    assert failed["last_attempt_at"] == now
    assert failed["cause"] == "catalog_unavailable"
    await catalog.refresh_due_codex_catalogs(store)
    assert native.await_count == 2

    now += catalog.CODEX_CATALOG_POLL_INTERVAL
    native.side_effect = None
    await catalog.refresh_due_codex_catalogs(store)
    assert native.await_count == 3
    assert store.state(key, {})["checked_at"] == now
    assert store.state(key, {}).get("cause") is None
    assert store.state(f"catalog:{inactive}", {}) == {}


def test_catalog_groups_claude_aliases_without_sharing_access_across_credentials(store):
    from mira.ai.catalog import catalog_view

    cid, credential = connection(store)
    store.set_state(
        f"access:{credential}:anthropic/claude-fable-5.1:off", {"status": "quota", "checked_at": 10}
    )
    store.set_state(
        f"access:{credential}:claude-fable-5-1:off", {"status": "verified", "checked_at": 20}
    )
    models = catalog_view(store, cid)["models"]
    fable = [m for m in models if m["id"] == "claude-fable-5-1"]
    assert len(fable) == 1
    assert fable[0]["access"]["off"]["status"] == "verified"
    replacement = Vault(store).stage(cid, "oauth_token", "replacement-test-secret", 1)
    secret, revision = Vault(store).read(replacement)
    Vault(store).update(replacement, revision, secret, {"status": "ready"})
    Vault(store).activate(cid, replacement, 1)
    assert not next(m for m in catalog_view(store, cid)["models"] if m["id"] == "claude-fable-5-1")[
        "access"
    ]


def test_permissions_and_validation_errors_do_not_disclose_secrets(store):
    user = SimpleNamespace(id=2, is_admin=False)
    with api_client(store, user) as client:
        assert client.get("/api/ai/connections").status_code == 403
        store.grant(user.id, ["ai.view"], 1)
        assert client.get("/api/ai/connections").status_code == 200
        assert (
            client.post(
                "/api/ai/connections", json={"name": "test", "provider": "codex-cli"}
            ).status_code
            == 403
        )
    cid, credential = connection(store)
    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        response = client.post(
            f"/api/ai/connections/{cid}/credentials",
            json={"kind": "not-a-kind", "secret": "DO-NOT-LEAK"},
        )
        assert response.status_code == 422
        assert "DO-NOT-LEAK" not in response.text
        for path in ("connections", "audit", "runs"):
            assert "test-secret" not in client.get("/api/ai/" + path).text
        assert (
            client.post(
                "/api/ai/connections",
                headers={"Origin": "https://attacker.invalid"},
                json={"name": "test", "provider": "codex-cli"},
            ).status_code
            == 403
        )


def test_failed_rotation_preserves_active_then_valid_rotation_activates(store, monkeypatch):
    cid, active = connection(store)
    candidate = Vault(store).stage(cid, "oauth_token", "replacement-secret", 1)
    from mira.ai.runtime import current

    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        runtime = current()
        invoke = AsyncMock(side_effect=ValueError("authentication failed replacement-secret"))
        mock_broker(runtime, invoke)
        body = {
            "mode": "real",
            "action": "rotation",
            "connection_id": cid,
            "credential_id": candidate,
            "model": "haiku",
        }
        response = client.post("/api/ai/diagnostics", json=body)
        assert response.status_code == 200
        assert response.json()["status"] == "failed"
        assert store.connection(cid)["active_credential"] == active
        assert "replacement-secret" not in response.text
        mock_broker(runtime, AsyncMock(return_value='{"ok":true}'))
        response = client.post("/api/ai/diagnostics", json=body)
        assert response.json()["status"] == "success"
        assert store.connection(cid)["active_credential"] == candidate


def test_delete_saved_session_preserves_active_and_other_catalogs(store):
    cid, active = connection(store, "codex-cli")
    saved = Vault(store).stage(
        cid,
        "session",
        {"tokens": {"access_token": "old-access", "refresh_token": "old-refresh"}},
        1,
    )
    store.set_state(f"access:{active}:active-model:off", {"status": "verified"})
    store.set_state(f"access:{saved}:old-model:off", {"status": "verified"})
    store.set_state(f"quota:{saved}:old-model", {"until": 200})
    chain(store, cid)

    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        path = f"/api/ai/connections/{cid}"
        models = client.get(f"{path}/models", params={"credential_id": saved}).json()["models"]
        assert "old-model" in {model["id"] for model in models}
        assert "active-model" not in {model["id"] for model in models}
        assert client.delete(f"{path}/credentials/{saved}").status_code == 204
        assert client.delete(f"{path}/credentials/{active}").status_code == 409
        assert client.delete(path).status_code == 409

    assert store.connection(cid)["active_credential"] == active
    assert [entry["id"] for entry in store.credentials(cid)] == [active]
    assert not store.rows("SELECT 1 FROM ai_session_aliases WHERE credential_id=?", (saved,))
    assert not store.state(f"access:{saved}:old-model:off")
    assert not store.state(f"quota:{saved}:old-model")
    assert store.state(f"access:{active}:active-model:off")["status"] == "verified"
    assert ("credential.deleted",) in store.rows(
        "SELECT action FROM ai_audit WHERE resource=?", (saved,)
    )


def test_delete_connection_requires_permissions_and_removes_only_owned_sessions(store):
    cid, active = connection(store)
    other, other_credential = connection(store)
    path = f"/api/ai/connections/{cid}"
    store.grant(2, ["ai.view"], 1)
    with api_client(store, SimpleNamespace(id=2, is_admin=False)) as client:
        assert client.delete(path).status_code == 403
        assert client.delete(f"{path}/credentials/{active}").status_code == 403

    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        assert client.delete(f"{path}/credentials/{other_credential}").status_code == 400
        assert client.delete(f"{path}/credentials/{active}").status_code == 204
        assert store.connection(cid)["active_credential"] == ""
        assert client.delete(path).status_code == 204
    assert store.connection(other)["active_credential"] == other_credential
    with pytest.raises(ValueError, match="Connection not found"):
        store.connection(cid)


def test_explicit_preference_can_select_an_older_ready_session_and_preserves_the_others(store):
    cid, older = connection(store)
    newer = Vault(store).stage(cid, "oauth_token", "newer-token", 1)
    secret, revision = Vault(store).read(newer)
    Vault(store).update(newer, revision, secret, {"status": "ready"})
    Vault(store).activate(cid, newer, 1)
    path = f"/api/ai/connections/{cid}/credentials/{older}/activate"
    store.grant(2, ["ai.view"], 1)
    with api_client(store, SimpleNamespace(id=2, is_admin=False)) as client:
        assert client.post(path).status_code == 403
    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        assert client.post(path).status_code == 200
        store.execute(
            "UPDATE ai_credentials SET data=? WHERE id=?",
            (json.dumps({"status": "ready", "expires_at": 1, "renewable": False}), newer),
        )
        assert client.post(path.replace(older, newer)).status_code == 400
    assert store.connection(cid)["active_credential"] == older
    assert {item["status"] for item in store.credentials(cid)} == {"ready"}
    assert ("credential.preferred",) in store.rows(
        "SELECT action FROM ai_audit WHERE resource=?", (older,)
    )


def test_connection_list_shows_saved_account_profile_and_only_operators_edit_the_price(store):
    cid, session = connection(store)
    other, _ = connection(store)
    store.set_state(
        f"account-usage:{session}",
        {
            "status": "ready",
            "email": "owner@example.org",
            "account_name": "Example owner",
            "plan": "max",
            "access_token": "provider-private-field",
        },
    )
    path = f"/api/ai/connections/{cid}/credentials/{session}/settings"
    body = {"monthly_amount": "200.00", "currency": "USD"}
    store.grant(2, ["ai.view"], 1)
    with api_client(store, SimpleNamespace(id=2, is_admin=False)) as viewer:
        assert viewer.put(path, json=body).status_code == 403
    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as admin:
        assert admin.put(path.replace(cid, other), json=body).status_code == 400
        assert admin.put(path, json={**body, "monthly_amount": "-1"}).status_code == 422
        assert admin.put(path, json=body).status_code == 200
    with api_client(store, SimpleNamespace(id=2, is_admin=False)) as viewer:
        response = viewer.get("/api/ai/connections")
        assert "no-store" in response.headers["cache-control"]
        chosen = next(c for c in response.json() if c["id"] == cid)["credentials"][0]
        assert chosen["account"] == {
            "email": "owner@example.org",
            "name": "Example owner",
            "plan": "max",
            "billing": None,
            "checked": True,
            "checked_at": None,
        }
        assert chosen["settings"] == body
        assert "provider-private-field" not in response.text
        store.set_state(f"account-usage:{session}", {"status": "unavailable", "plan": None})
        retryable = next(c for c in viewer.get("/api/ai/connections").json() if c["id"] == cid)
        assert retryable["credentials"][0]["account"]["checked"] is False


def test_session_message_targets_saved_credential_without_persisting_message(store):
    from mira.ai.runtime import current

    cid, active = connection(store)
    saved = Vault(store).stage(cid, "oauth_token", "saved-secret", 1)
    invoke = AsyncMock(return_value="respuesta exclusiva para la prueba")
    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:

        @asynccontextmanager
        async def provider(connection, config, credential_id=None):
            assert credential_id == saved
            yield FakeProvider(invoke)

        current().broker.provider = provider
        body = {
            "mode": "real",
            "action": "model",
            "connection_id": cid,
            "credential_id": saved,
            "model": "haiku",
            "prompt": "mensaje exclusivo para la prueba",
        }
        response = client.post("/api/ai/diagnostics", json=body)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        assert response.json()["output"] == invoke.return_value
        assert invoke.await_args.args[0] == [{"role": "user", "content": body["prompt"]}]
        history = client.get("/api/ai/runs").text
        assert body["prompt"] not in history
        assert invoke.return_value not in history
        assert (
            client.post("/api/ai/diagnostics", json={**body, "mode": "simulation"}).status_code
            == 422
        )
    assert store.connection(cid)["active_credential"] == active


@pytest.mark.skipif(
    not os.environ.get("AI_TEST_DATABASE_URL"), reason="requires temporary PostgreSQL"
)
def test_postgres_retirement_preserves_the_current_flow_and_its_history(tmp_path):
    db = AppDatabase(os.environ["AI_TEST_DATABASE_URL"], admin_password="test-only")
    store = AIStore(db, tmp_path / "private")
    cid, active = connection(store, "openai")
    other, replacement = connection(store, "responses")
    flow_id = chain(store, cid, models=("test-model",))
    old = store.flow(flow_id)

    with pytest.raises(ConflictError, match="published flow"):
        store.delete_credential(cid, active, 1)
    assert store.connection(cid)["active_credential"] == active

    node = {**old["nodes"][0], "connection_id": other}
    store.publish(
        FlowInput(name=old["name"], nodes=[node], edges=[], expected_version=old["version"]),
        1,
        flow_id,
    )
    store.delete_credential(cid, active, 1)
    store.delete_connection(cid, 1)
    assert store.flow(flow_id)["nodes"][0]["connection_id"] == other
    assert store.flow(flow_id, version=1)["nodes"][0]["connection_id"] == cid
    assert store.connection(other)["active_credential"] == replacement


@pytest.mark.parametrize("provider_type", ["responses", "openai"])
async def test_explicit_api_key_and_sol_max_are_used_without_ambient_credentials(
    store, monkeypatch, provider_type
):
    cid, credential = connection(store, provider_type, "database-only-key")
    monkeypatch.setenv("OPENAI_API_KEY", "obsolete-environment-key")
    original = httpx.AsyncClient
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok":true}'}}],
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": '{"ok":true}'}],
                    }
                ],
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    runtime = AIRuntime(store)
    async with runtime.broker.provider(
        store.connection(cid),
        LLMConfig(model="gpt-6.1-sol", reasoning_effort="max", ai_managed=True, max_retries=1),
        credential,
    ) as provider:
        assert await provider.complete([]) == '{"ok":true}'
    assert len(requests) == 1
    assert requests[0].headers["authorization"] == "Bearer database-only-key"
    payload = json.loads(requests[0].content)
    assert payload["model"] == "gpt-6.1-sol"
    if provider_type == "responses":
        assert payload["reasoning"] == {"effort": "max"}
        assert "reasoning_effort" not in payload
    else:
        assert payload["reasoning_effort"] == "max"
        assert "reasoning" not in payload


@pytest.mark.parametrize("provider_type", ["responses", "openai"])
async def test_managed_adapter_does_not_retry_without_selected_reasoning(
    store, monkeypatch, provider_type
):
    cid, credential = connection(store, provider_type)
    original = httpx.AsyncClient
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(400, json={"error": "reasoning not supported"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    runtime = AIRuntime(store)
    tool = {"type": "function", "function": {"name": "probe", "parameters": {"type": "object"}}}
    async with runtime.broker.provider(
        store.connection(cid),
        LLMConfig(reasoning_effort="max", ai_managed=True, max_retries=1),
        credential,
    ) as provider:
        with pytest.raises(NonRetriableLLMError):
            await provider.complete_with_tools([], [tool])
    assert len(requests) == 1
    payload = json.loads(requests[0].content)
    if provider_type == "responses":
        assert payload["reasoning"]["effort"] == "max"
    else:
        assert payload["reasoning_effort"] == "max"


async def test_managed_transport_error_diagnostics_do_not_log_credentials(
    store, monkeypatch, caplog
):
    secret = "transport-key-never-log"
    cid, credential = connection(store, "openai", secret)
    original = httpx.AsyncClient

    def respond(request):
        raise httpx.ConnectError(f"Proxy rejected Bearer {secret}", request=request)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    runtime = AIRuntime(store)
    tool = {"type": "function", "function": {"name": "probe", "parameters": {"type": "object"}}}
    async with runtime.broker.provider(
        store.connection(cid), LLMConfig(ai_managed=True, max_retries=1), credential
    ) as provider:
        with pytest.raises(LLMError) as error:
            await provider.complete_with_tools([], [tool])
    assert isinstance(error.value.__cause__, httpx.ConnectError)
    assert "ConnectError" in caplog.text
    assert secret not in caplog.text


async def test_session_wait_does_not_consume_inference_timeout(store):
    cid, _ = connection(store)
    chain(store, cid, ("model",), timeout=1)
    runtime = AIRuntime(store)
    reservation = runtime.worker_connection
    review = runtime.provider(LLMConfig())
    review.shared["worker"] = 1

    @asynccontextmanager
    async def delayed_reservation(connection_id, worker):
        await asyncio.sleep(0.3)
        async with reservation(connection_id, worker):
            yield

    async def infer(*args, **kwargs):
        assert runtime.worker_connection_busy(cid, 2)
        await asyncio.sleep(0.55)
        return '{"ok":true}'

    @asynccontextmanager
    async def broker(connection, config, credential_id=None):
        await asyncio.sleep(0.3)
        yield FakeProvider(infer)

    runtime.worker_connection = delayed_reservation
    runtime.broker.provider = broker
    assert await review.complete([]) == '{"ok":true}'
    step = store.runs()[0]["steps"][0]
    assert step["session_wait_ms"] >= 600
    assert step["inference_ms"] >= 550
    assert step["duration_ms"] >= 1150
    assert not runtime.worker_connection_busy(cid, 2)


@pytest.mark.parametrize(
    ("phase", "cause", "expected_inferences"),
    [("session", "session_timeout", 1), ("inference", "timeout", 2)],
)
async def test_credential_renewal_spends_the_remaining_budget(
    store, phase, cause, expected_inferences
):
    cid, credential = connection(store)
    data, revision = Vault(store).read(credential)
    Vault(store).update(credential, revision, data, {"renewable": True})
    chain(store, cid, ("model",), timeout=1)
    runtime = AIRuntime(store)
    review = runtime.provider(LLMConfig())
    review.shared["worker"] = 1
    session_attempts = 0
    inference_attempts = 0

    async def infer(*args, **kwargs):
        nonlocal inference_attempts
        inference_attempts += 1
        await asyncio.sleep(0.55 if phase == "inference" else 0.02)
        if inference_attempts == 1:
            raise NonRetriableLLMError("claude_auth_failed")
        return '{"ok":true}'

    @asynccontextmanager
    async def broker(connection, config, credential_id=None):
        nonlocal session_attempts
        session_attempts += 1
        assert runtime.worker_connection_busy(cid, 2)
        await asyncio.sleep(0.55 if phase == "session" else 0.02)
        yield FakeProvider(infer)

    runtime.broker.provider = broker
    with pytest.raises(FlowExhaustedError):
        await review.complete([])
    step = store.runs()[0]["steps"][0]
    assert step["cause"] == cause
    assert step["refresh_attempted"] is True
    assert session_attempts == 2
    assert inference_attempts == expected_inferences
    assert step["session_wait_ms" if phase == "session" else "inference_ms"] >= 1000
    assert not runtime.worker_connection_busy(cid, 2)


async def test_renewable_auth_is_refreshed_once_then_chain_continues(store):
    cid, credential = connection(store)
    data, revision = Vault(store).read(credential)
    Vault(store).update(credential, revision, data, {"renewable": True})
    fallback, _ = connection(store, "codex-cli")
    fid = chain(store, cid, ("first", "last"))
    flow = store.flow(fid)
    flow["nodes"][1]["connection_id"] = fallback
    store.publish(
        FlowInput(name="Auth", nodes=flow["nodes"], edges=flow["edges"], expected_version=1), 1, fid
    )
    runtime = AIRuntime(store)
    seen = []

    async def invoke(config):
        seen.append(config.model)
        if config.model == "first":
            raise NonRetriableLLMError("claude_auth_failed")
        return '{"ok":true}'

    mock_broker(runtime, invoke)
    await runtime.provider(LLMConfig()).complete([])
    assert seen == ["first", "first", "last"]
    assert store.runs()[0]["steps"][0]["refresh_attempted"]


async def test_catalog_failure_still_persists_native_session_renewal(store, monkeypatch):
    from mira.ai.catalog import discover
    from mira.llm.codex_cli import CodexCLIProvider

    cid = store.save_connection(
        ConnectionInput(name="exclusive", provider="codex-cli").model_dump(), 1
    )
    old = {"tokens": {"access_token": "old-access", "refresh_token": "old-refresh"}}
    fresh = {"tokens": {"access_token": "new-access", "refresh_token": "new-refresh"}}
    credential = Vault(store).stage(cid, "session", old, 1)
    data, revision = Vault(store).read(credential)
    Vault(store).update(credential, revision, data, {"status": "ready"})
    Vault(store).activate(cid, credential, 1)
    process = SimpleNamespace(
        stdin=MagicMock(),
        stdout=SimpleNamespace(
            readline=AsyncMock(
                side_effect=[
                    b'{"id":1,"result":{}}\n',
                    b'{"id":2,"error":{"message":"failure after renewal"}}\n',
                ]
            )
        ),
    )
    process.stdin.drain = AsyncMock()

    async def spawn(*args, **kwargs):
        CodexCLIProvider._write_auth(
            __import__("pathlib").Path(kwargs["env"]["CODEX_HOME"]) / "auth.json", fresh
        )
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(CodexCLIProvider, "_terminate_process_tree", AsyncMock())
    assert (await discover(store, cid))["status"] == "unverified"
    assert Vault(store).read(credential)[0]["auth"] == fresh


async def test_claude_structured_result_preserves_contract_usage_and_retry_policy(monkeypatch):
    process = SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(
            return_value=(
                json.dumps(
                    {
                        "type": "result",
                        "is_error": False,
                        "result": '{"ok":true}',
                        "usage": {
                            "input_tokens": 2,
                            "cache_read_input_tokens": 5,
                            "cache_creation_input_tokens": 1,
                            "output_tokens": 3,
                        },
                    }
                ).encode(),
                b"",
            )
        ),
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(ManagedClaude, "_terminate_process_tree", AsyncMock())
    provider = ManagedClaude(
        LLMConfig(reasoning_effort="max"), {"oauth_token": "test-token"}, lambda data: None
    )
    assert await provider.complete([]) == '{"ok":true}'
    assert provider.usage["prompt_tokens"] == 8
    assert provider.usage["completion_tokens"] == 3
    assert provider.usage_available
    env = spawn.call_args.kwargs["env"]
    assert env["CLAUDE_CODE_MAX_RETRIES"] == "0"
    assert env["DISABLE_AUTO_COMPACT"] == "1"
    command = spawn.call_args.args
    assert command[command.index("--output-format") + 1] == "json"


async def test_migration_is_staged_idempotent_and_contains_sol_max_template(store, monkeypatch):
    from mira.ai.migration import prepare

    monkeypatch.setattr(
        "mira.config.load_config",
        lambda: SimpleNamespace(
            llm=LLMConfig(
                provider="claude-cli", fallback_provider="codex-cli", fallback_model="gpt-5.6-sol"
            )
        ),
    )
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "legacy-token")
    monkeypatch.setenv(
        "MIRA_CODEX_AUTH_JSON",
        json.dumps(
            {"tokens": {"access_token": "legacy-access", "refresh_token": "legacy-refresh"}}
        ),
    )
    result = await prepare(store, 1)
    assert await prepare(store, 1) == result
    assert len(store.connections()) == 2
    assert set(store.assignments()) == set(SCENARIOS)
    assert not AIRuntime(store).managed()
    assert all(not c["active_credential"] for c in store.connections())
    node = store.flow(result["template"])["nodes"][-1]
    assert (node["model"], node["reasoning_effort"]) == ("gpt-6.1-sol", "max")
    assert "legacy-token" not in json.dumps(store.connections())


def test_imported_renewable_sessions_cannot_be_forked_or_reintroduced_after_refresh(store):
    cid = store.save_connection(ConnectionInput(name="Codex", provider="codex-cli").model_dump(), 1)
    old = {"tokens": {"access_token": "old-access", "refresh_token": "old-refresh"}}
    fresh = {"tokens": {"access_token": "new-access", "refresh_token": "new-refresh"}}
    credential = Vault(store).stage(cid, "session", old, 1)
    secret, revision = Vault(store).read(credential)
    secret["auth"] = fresh
    Vault(store).update(credential, revision, secret)
    for duplicate in (old, fresh):
        with pytest.raises(ConflictError, match="session already exists"):
            Vault(store).stage(cid, "session", duplicate, 1)
    assert len(store.credentials(cid)) == 1
    assert Vault(store).read(credential)[0]["auth"] == fresh
    other = {"tokens": {"access_token": "other-access", "refresh_token": "other-refresh"}}
    assert Vault(store).stage(cid, "session", other, 1)
    assert "fingerprint" not in json.dumps(store.credentials(cid))


@pytest.mark.parametrize("status", [400, 429, 503])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"retry-after": "not-a-date", "anthropic-ratelimit-requests-reset": "invalid"},
        MagicMock(),
    ],
)
def test_provider_error_classification_survives_missing_or_malformed_rate_headers(status, headers):
    from mira.exceptions import LLMError
    from mira.llm.base import OpenAICompatibleProvider

    response = SimpleNamespace(status_code=status, text="provider failure", headers=headers)
    with pytest.raises(LLMError) as caught:
        OpenAICompatibleProvider._handle_error(response)
    assert isinstance(caught.value, NonRetriableLLMError) == (status == 400)
    assert caught.value.status == status


def test_bedrock_throttling_history_and_logs_do_not_contain_provider_secrets(caplog):
    from mira.ai.runtime import classify
    from mira.llm.bedrock import BedrockProvider, _BedrockThrottlingError

    provider = BedrockProvider(LLMConfig(ai_managed=True), client=SimpleNamespace())
    error = type("ThrottlingException", (Exception,), {})("SENSITIVE_PROVIDER_TEST_VALUE")
    with pytest.raises(_BedrockThrottlingError) as caught:
        provider._handle_api_error(error, "model")
    assert "SENSITIVE_PROVIDER_TEST_VALUE" not in caplog.text
    assert classify(caught.value)[0] == "quota"


async def test_schema_error_mentioning_auth_does_not_quarantine_healthy_credential(store):
    cid, credential = connection(store)
    chain(store, cid, ("invalid", "valid"))
    runtime = AIRuntime(store)

    async def invoke(config):
        return (
            '{"detail":"authentication failure described in the PR"}'
            if config.model == "invalid"
            else '{"answer":"valid"}'
        )

    mock_broker(runtime, invoke)
    tool = {
        "type": "function",
        "function": {
            "name": "probe",
            "parameters": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
            },
        },
    }
    assert (
        await runtime.provider(LLMConfig()).complete_with_tools([], [tool]) == '{"answer":"valid"}'
    )
    assert store.runs()[0]["steps"][0]["cause"] == "invalid"
    assert store.credential_metadata(credential)["status"] == "ready"


@pytest.mark.parametrize("valid_reply", [True, False])
async def test_security_pass_uses_forced_tool_in_managed_flow(store, sample_file_diff, valid_reply):
    from mira.core.passes import security_review_pass
    from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

    cid, _ = connection(store)
    chain(store, cid, ("security-model",))
    runtime = AIRuntime(store)
    reply = {"comments": [] if valid_reply else "not an array", "summary": "Security review"}
    adapter = AsyncMock(return_value=json.dumps(reply))

    @asynccontextmanager
    async def provider(connection, config, credential_id=None):
        yield FakeProvider(adapter)

    runtime.broker.provider = provider
    review = runtime.provider(LLMConfig())
    files = [sample_file_diff]
    result = await security_review_pass(
        review, files, files, security_llm=review.for_scenario("security")
    )

    adapter.assert_awaited_once()
    assert adapter.await_args.kwargs == {
        "tools": [SUBMIT_REVIEW_TOOL],
        "temperature": 0.0,
        "force_tool": "submit_review",
    }
    run = store.runs()[0]
    assert run["scenario"] == "security"
    assert run["status"] == ("success" if valid_reply else "failed")
    assert bool(result.failures) is not valid_reply
    if not valid_reply:
        assert run["steps"][0]["cause"] == "invalid"


async def test_managed_flow_validates_the_named_tool_instead_of_the_first_tool(store):
    from mira.llm.tool_schemas import SUBMIT_CRITIQUE_TOOL, SUBMIT_REVIEW_TOOL

    cid, _ = connection(store)
    chain(store, cid, ("security-model",))
    runtime = AIRuntime(store)
    reply = '{"comments": [], "summary": "Review"}'
    adapter = AsyncMock(return_value=reply)

    @asynccontextmanager
    async def provider(connection, config, credential_id=None):
        yield FakeProvider(adapter)

    runtime.broker.provider = provider
    review = runtime.provider(LLMConfig())
    tools = [SUBMIT_CRITIQUE_TOOL, SUBMIT_REVIEW_TOOL]
    assert await review.complete_with_tools([], tools, force_tool="submit_review") == reply
    adapter.assert_awaited_once_with([], tools=tools, temperature=None, force_tool="submit_review")

    with pytest.raises(ValueError, match="unknown forced tool"):
        await review.complete_with_tools([], tools, force_tool="unknown_tool")
    assert adapter.await_count == 1


@pytest.mark.parametrize(
    ("provider", "url", "expected"),
    [
        (
            "claude-cli",
            "https://claude.com/cai/oauth/authorize?code=true&response_type=code&state=test&code_challenge=test",
            True,
        ),
        (
            "claude-cli",
            "https://claude.ai/oauth/authorize?code=true&response_type=code",
            True,
        ),
        (
            "claude-cli",
            "https://claude.com/cai/oauth/authorize?code=true&response_type=code&response_type=code",
            False,
        ),
        (
            "claude-cli",
            "https://claude.com/cai/oauth/authorize?code=true&response_type=code&state=one&state=two",
            False,
        ),
        (
            "claude-cli",
            "https://claude.com/cai/oauth/authorize?code=true&response_type=code&state=one%07two",
            False,
        ),
        ("claude-cli", "https://claude.com/oauth/authorize?state=broken\udcff", False),
        ("claude-cli", "https://claude.com/oauth/authorize?state=broken link", False),
        (
            "claude-cli",
            "https://claude.com/cai/oauth/authorize?code=true&response_type=code&response_type=token",
            False,
        ),
        ("codex-cli", "https://auth.openai.com/codex/device", True),
        ("claude-cli", "https://claude.com/cai/oauth/authorize?code=PRIVATE_TEST", False),
        ("claude-cli", "https://claude.com/cai/oauth/authorize?code=", False),
        (
            "claude-cli",
            "https://claude.com/cai/oauth/authorize?code=true&response_type=code&access_token=PRIVATE_TEST",
            False,
        ),
        (
            "codex-cli",
            "https://claude.com/cai/oauth/authorize?code=true&response_type=code",
            False,
        ),
        ("claude-cli", "https://claude.com/callback#access_token=PRIVATE_TEST", False),
        ("claude-cli", "https://claude.com.attacker.test/cai/oauth/authorize", False),
    ],
)
def test_native_login_links_allow_claude_display_flag_but_reject_result_tokens(
    provider, url, expected
):
    from mira.ai.login import _login_url

    assert _login_url(url, provider) == (url if expected else None)


def test_plain_device_login_link_waits_for_its_delimiter():
    from mira.ai.login import _terminal_login_url

    partial = "Open https://auth.openai.com/codex/dev"
    assert _terminal_login_url(partial, "codex-cli") is None
    assert _terminal_login_url(partial + "ice\r\n", "codex-cli") == (
        "https://auth.openai.com/codex/device"
    )


def test_login_uses_the_latest_valid_target_and_skips_hyperlink_labels():
    from mira.ai.login import _terminal_login_url

    first = "https://claude.com/cai/oauth/authorize?state=first"
    second = "https://claude.com/cai/oauth/authorize?state=second"
    third = "https://claude.com/cai/oauth/authorize?state=third"

    def hyperlink(target, label):
        return f"\x1b]8;;{target}\x07{label}\x1b]8;;\x07\n"

    output = hyperlink(first, first) + hyperlink(second, first)
    assert _terminal_login_url(output, "claude-cli") == second
    assert _terminal_login_url(output + third + "\n", "claude-cli") == third
    assert _terminal_login_url(hyperlink("https://example.invalid/", first), "claude-cli") is None


@pytest.mark.parametrize("terminator", [b"\x07", b"\x1b\\", b"\x9c", b"\xc2\x9c", None])
async def test_login_publishes_the_original_cli_hyperlink(store, tmp_path, monkeypatch, terminator):
    from mira.ai.login import LoginManager

    url = (
        "https://claude.com/cai/oauth/authorize?code=true&response_type=code"
        "&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"
        "&state=test-state&code_challenge=test-challenge&code_challenge_method=S256"
    )
    if terminator is None:
        output = b"Open: " + url.encode() + b"\x9b0m\nPaste code here: "
    else:
        output = (
            b"Open: \x1b]8;;"
            + url.encode()
            + terminator
            + url.encode()
            + b"\x1b]8;;"
            + terminator
            + b"\nPaste code here: "
        )
    executable = tmp_path / "claude"
    executable.write_text(
        f"#!{sys.executable}\nimport os, sys\nos.write(1, {output!r})\nsys.stdin.readline()\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    cid = store.save_connection(
        ConnectionInput(name="Sign in", provider="claude-cli").model_dump(), 1
    )
    manager = LoginManager(store)
    session = await manager.start(cid, 1)
    try:
        async with asyncio.timeout(5):
            while not (actual := manager.public(session["id"], 1)["url"]):
                await asyncio.sleep(0.01)
        assert actual == url
    finally:
        await manager.cancel(session["id"], 1)


def test_resuming_login_is_owner_bound_and_does_not_return_credentials(store):
    from mira.ai.login import LoginManager

    manager = LoginManager(store)
    manager.sessions["login"] = {
        "id": "login",
        "connection_id": "connection",
        "actor": 1,
        "status": "pending",
        "expires_at": time.time() + 600,
        "secret": "PRIVATE_TEST_VALUE",
    }
    assert manager.latest("connection", 1)["id"] == "login"
    assert manager.latest("connection", 2) is None
    assert "PRIVATE_TEST_VALUE" not in json.dumps(manager.latest("connection", 1))
    with pytest.raises(ValueError):
        manager.public("login", 2)
    manager.sessions["login"]["expires_at"] = 0
    assert manager.latest("connection", 1) is None


def test_api_flows_preserve_agentic_tools_and_cli_flows_preserve_prompt_contract(store):
    api_id, _ = connection(store, "responses")
    chain(store, api_id, ("model",))
    api = AIRuntime(store).provider(LLMConfig())
    assert api.supports_tool_calling and api.supports_temperature and api.supports_max_tokens
    cli_id, _ = connection(store)
    chain(store, cli_id, ("claude",))
    cli = AIRuntime(store).provider(LLMConfig())
    assert (
        not cli.supports_tool_calling
        and not cli.supports_temperature
        and not cli.supports_max_tokens
    )


@pytest.mark.skipif(
    not os.environ.get("AI_TEST_DATABASE_URL"), reason="Postgres coverage runs in GitHub Actions"
)
async def test_postgres_versions_encryption_and_cross_process_locks(tmp_path):
    db = AppDatabase(os.environ["AI_TEST_DATABASE_URL"], admin_password="test-only")
    store = AIStore(db, tmp_path / "private")
    cid, credential = connection(store)
    fid = chain(store, cid)
    assert store.flow(fid)["version"] == 1
    secret, rev = Vault(store).read(credential)
    Vault(store).update(credential, rev, secret)
    with pytest.raises(ConflictError):
        Vault(store).update(credential, rev, secret)
    acquired = asyncio.Event()

    async def acquire():
        async with store.session_lock(credential):
            acquired.set()

    async with store.session_lock(credential):
        with pytest.raises(ConflictError):
            async with store.session_lock(credential, wait=False):
                pytest.fail("An occupied session must not be acquired by catalog refresh")
        task = asyncio.create_task(acquire())
        await asyncio.sleep(0.05)
        assert not acquired.is_set()
    await asyncio.wait_for(task, 2)
    assert acquired.is_set()
    async with (
        store.session_lock(credential, shared=True),
        store.session_lock(credential, shared=True, wait=False),
    ):
        with pytest.raises(ConflictError):
            async with store.session_lock(credential, wait=False):
                pytest.fail("Shared PostgreSQL leases must exclude a native refresh")
    async with store.session_lock(credential, wait=False):
        with pytest.raises(ConflictError):
            async with store.session_lock(credential, shared=True, wait=False):
                pytest.fail("A native refresh must exclude PostgreSQL readers")

    job_id = int(fid[:12], 16)
    recent = {"job_id": str(job_id), "created_at": time.time()}
    run = {**recent, "id": f"run:{fid}"}
    trace = {**recent, "id": f"audit:{fid}:latest", "stages": []}
    store.save_runs(
        [
            {**trace, "id": f"audit:{fid}:previous", "created_at": recent["created_at"] - 1},
            {**recent, "id": f"metrics:{fid}"},
            run,
            trace,
        ]
    )
    assert store.review_trace(job_id) == trace
    assert store.runs(str(job_id)) == [run]
    assert all(not row["id"].startswith(("audit:", "metrics:")) for row in store.runs())


def test_connection_transport_cannot_redirect_opaque_credentials_but_metadata_can_change(store):
    cid, credential = connection(store, "responses", "opaque-provider-key")
    original = {key: store.connection(cid)[key] for key in ConnectionInput.model_fields}
    with api_client(store, SimpleNamespace(id=1, is_admin=True)) as client:
        for field, value in (
            ("base_url", "https://untrusted.invalid/v1"),
            ("region", "eu-west-1"),
            ("provider", "openai"),
        ):
            response = client.put(f"/api/ai/connections/{cid}", json={**original, field: value})
            assert response.status_code == 400
            assert "opaque-provider-key" not in response.text
            assert store.connection(cid)[field] == original[field]
            assert store.connection(cid)["active_credential"] == credential
        response = client.put(
            f"/api/ai/connections/{cid}", json={**original, "name": "Renamed", "enabled": False}
        )
        assert response.status_code == 200
        assert store.connection(cid)["name"] == "Renamed"
        assert store.connection(cid)["enabled"] is False


async def test_v3_cli_preflight_includes_tool_schema_and_skips_both_models(store):
    from mira.llm.codex_cli import CodexCLIProvider

    cid, _ = connection(store, "codex-cli")
    chain(store, cid, ("astra", "sol"))
    runtime = AIRuntime(store)
    llm = runtime.provider(LLMConfig())
    llm.shared["live_trial"] = "v3"
    llm.count_tokens = lambda _: 100
    messages = [{"role": "user", "content": "x" * (1_048_576 - 200)}]
    assert CodexCLIProvider.review_input_too_large(messages)
    runtime.broker.provider = MagicMock(side_effect=AssertionError("must not lock session"))
    with pytest.raises(FlowExhaustedError) as failure:
        await llm.review(messages)
    assert [entry["cause"] for entry in failure.value.causes] == ["input_too_large"] * 2
    runtime.broker.provider.assert_not_called()


async def test_v3_session_timeout_does_not_wait_twice_on_same_credential(store):
    cid, _ = connection(store, "codex-cli")
    chain(store, cid, ("astra", "sol"), retries=1, timeout=1)
    runtime = AIRuntime(store)
    llm = runtime.provider(LLMConfig())
    llm.shared["live_trial"] = "v3"
    llm.count_tokens = lambda _: 20
    started = []

    @asynccontextmanager
    async def busy(conn, config, active_id=None):
        started.append(config.model)
        await asyncio.Event().wait()
        yield FakeProvider(AsyncMock())

    runtime.broker.provider = busy
    with pytest.raises(FlowExhaustedError) as failure:
        await asyncio.wait_for(llm.complete([]), timeout=4)
    assert started == ["astra"]
    assert all(step["cause"] == "session_timeout" for step in failure.value.causes)


@pytest.mark.parametrize("arm", ["v1", ""])
async def test_legacy_review_rejects_oversized_cli_input_before_reserving_session(store, arm):
    cid, _ = connection(store, "codex-cli")
    chain(store, cid, ("astra", "sol"))
    runtime = AIRuntime(store)
    llm = runtime.provider(LLMConfig())
    llm.shared["live_trial"] = arm
    llm.count_tokens = lambda _: 100
    runtime.broker.provider = MagicMock(side_effect=AssertionError("reserved"))
    from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

    messages = [{"role": "user", "content": "-" * 1_048_576}]
    with pytest.raises(FlowExhaustedError) as exc:
        await llm.review(messages)
    assert {e["cause"] for e in exc.value.causes} == {"input_too_large"}
    with pytest.raises(FlowExhaustedError) as security:
        await llm.complete_with_tools(messages, [SUBMIT_REVIEW_TOOL], force_tool="submit_review")
    assert {e["cause"] for e in security.value.causes} == {"input_too_large"}
    runtime.broker.provider.assert_not_called()


def test_managed_cache_usage_is_optional_and_already_in_input():
    llm = ManagedCodex(LLMConfig(), {}, lambda _: None)
    assert "cached_input_tokens" not in llm.usage
    llm._account_cli_output(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 120, "output_tokens": 8, "cached_input_tokens": 80},
            }
        )
    )
    assert llm.usage == {
        "prompt_tokens": 120,
        "completion_tokens": 8,
        "cached_input_tokens": 80,
        "total_tokens": 128,
    }


async def test_compact_sol_uses_medium_and_keeps_shared_flow_unmodified(store):
    cid, _ = connection(store, "codex-cli")
    chain(store, cid, ("gpt-6.1-sol",))
    rt = AIRuntime(store)
    seen = []

    async def ask(config):
        seen.append(config.reasoning_effort)
        return "{}"

    mock_broker(rt, ask)
    llm = rt.provider(LLMConfig()).for_scenario("walkthrough")
    llm.snapshot["walkthrough"]["nodes"][0]["reasoning_effort"] = "max"
    llm.shared.update(compact_report=True, job_id="42")
    await llm.complete([])
    llm.shared["compact_report"] = False
    await llm.complete([])
    assert seen == ["medium", "max"]


async def test_internal_queue_can_outlast_the_node_without_starting_fallback(store):
    from mira.ai.review_turns import ReviewTurns

    cid, credential = connection(store)
    chain(store, cid, ("primary", "fallback"), timeout=1)
    runtime = AIRuntime(store)
    turns = runtime._review_turns[credential] = ReviewTurns()
    review = runtime.provider(LLMConfig())
    from mira.ai.runtime import batch_limit

    assert batch_limit(review, 8) == 8
    review.shared.update(worker=2, job_id="1355")
    assert batch_limit(review, 8) == 1
    assert batch_limit(review.for_scenario("security"), 8) == 1
    models = []

    async def infer(config):
        models.append(config.model)
        return '{"ok":true}'

    mock_broker(runtime, infer)
    async with turns.acquire("other", background=False):
        task = asyncio.create_task(review.complete([]))
        async with asyncio.timeout(5):
            while not turns.foreground:
                await asyncio.sleep(0.01)
        await asyncio.sleep(1.1)
        assert not task.done() and not models
    assert await asyncio.wait_for(task, 2) == '{"ok":true}'
    assert models == ["primary"]
    (step,) = store.runs()[0]["steps"]
    assert step["turn_wait_ms"] >= 1000
    assert step["session_wait_ms"] == step["turn_wait_ms"] + step["credential_wait_ms"]
    assert not turns._admission


def test_claude_account_usage_uses_saved_session_without_a_model_turn(store, tmp_path, monkeypatch):
    cid, active = connection(store)
    candidate = Vault(store).stage(
        cid,
        "session",
        {
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiresAt": 1,
            }
        },
        1,
    )
    fake = tmp_path / "claude"
    fake.write_text(
        """#!/usr/bin/env python3
import json, os, pathlib, sys
from datetime import datetime, timedelta, timezone
path = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
auth = json.loads(path.read_text())
assert auth["claudeAiOauth"]["accessToken"] == "old-access"
assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
assert "stream-json" in sys.argv and "dontAsk" in sys.argv
for line in sys.stdin:
    msg = json.loads(line)
    assert msg["type"] == "control_request"
    request = msg["request"]
    if request["subtype"] == "initialize":
        result = {"account": {"email": "candidate@example.org", "displayName": "Test account",
                              "subscriptionType": "max", "private": "internal-only"}}
    else:
        assert request == {"subtype": "get_usage", "skip_behaviors": True}
        auth["claudeAiOauth"].update(accessToken="renewed-access", refreshToken="renewed-refresh")
        path.write_text(json.dumps(auth))
        reset = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        result = {"rate_limits_available": True, "rate_limits": {
            "five_hour": {"utilization": 99}, "seven_day": {"utilization": 24.5, "resets_at": reset}}}
    print(json.dumps({"type":"control_response","response":{
        "subtype":"success","request_id":msg["request_id"],"response":result}}), flush=True)
"""
    )
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "ambient")
    with api_client(store, SimpleNamespace(id=2, is_admin=False)) as client:
        path = f"/api/ai/connections/{cid}/credentials/{candidate}/usage"
        assert client.get(path).status_code == 403
        store.grant(2, ["ai.view"], 1)
        other_cid, _ = connection(store)
        assert client.get(path.replace(cid, other_cid)).status_code == 400
        response = client.get(path)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        result = response.json()
        assert result["email"] == "candidate@example.org" and result["status"] == "ready"
        assert result["account_name"] == "Test account" and result["plan"] == "max"
        assert result["weekly"]["remaining_percent"] == 75.5
        assert result["weekly"]["resets_at"] > time.time()
        assert all(
            word not in response.text
            for word in ("refreshToken", "old-access", "renewed-", "internal-only")
        )
        fake.unlink()
        assert client.get(path).json()["checked_at"] == result["checked_at"]
    assert (
        Vault(store).read(candidate)[0]["auth"]["claudeAiOauth"]["refreshToken"]
        == "renewed-refresh"
    )
    assert store.connection(cid)["active_credential"] == active
    assert store.credential_metadata(candidate)["status"] == "pending"
    store.delete_credential(cid, candidate, 1)
    assert store.state(f"account-usage:{candidate}") is None


async def test_codex_account_usage_selects_weekly_bucket_and_never_renews_a_shared_session(
    store, tmp_path, monkeypatch
):
    from mira.ai.session_usage import session_usage

    cid, key = connection(store, "codex-cli")
    expiry = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 7200}).encode()).decode()
    candidate = Vault(store).stage(
        cid,
        "session",
        {
            "tokens": {
                "access_token": f"a.{expiry}.c",
                "account_id": "workspace",
                "refresh_token": "private-refresh",
            }
        },
        1,
    )
    fake = tmp_path / "codex"
    fake.write_text(
        """#!/usr/bin/env python3
import json, os, pathlib, sys, time
assert sys.argv[1:] == ["app-server"]
auth = json.loads((pathlib.Path(os.environ["CODEX_HOME"]) / "auth.json").read_text())
assert auth["tokens"]["refresh_token"] == "" and "OPENAI_API_KEY" not in os.environ
for line in sys.stdin:
    msg = json.loads(line)
    if msg["method"] == "initialized":
        continue
    if msg["method"] == "initialize":
        result = {}
    elif msg["method"] == "account/read":
        assert msg["params"]["refreshToken"] is False
        result = {"account": {"type": "chatgpt", "email": "codex@example.org", "planType": "pro"}}
    else:
        assert msg["method"] == "account/rateLimits/read"
        result = {"accountId":"workspace", "rateLimits":{"secondary":{"usedPercent":1,"windowDurationMins":10080}},
                  "rateLimitsByLimitId":{"codex":{"primary":{"usedPercent":100,"windowDurationMins":10080,"resetsAt":int(time.time()+3600)},
                  "secondary":{"usedPercent":25,"windowDurationMins":300}}}}
    print(json.dumps({"id":msg["id"],"result":result}), flush=True)
"""
    )
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("OPENAI_API_KEY", "ambient")
    before = Vault(store).read(candidate)
    async with store.session_lock(candidate, shared=True):
        result = await session_usage(store, cid, candidate)
    assert result["email"] == "codex@example.org" and result["weekly"]["remaining_percent"] == 0
    assert result["plan"] == "pro"
    assert Vault(store).read(candidate) == before
    assert (await session_usage(store, cid, key))["status"] == "api_key"


@pytest.fixture(params=["sqlite", "postgres"])
def usage_store(request, store, tmp_path):
    if request.param == "sqlite":
        yield store
        return
    url = os.getenv("MIRA_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set MIRA_TEST_POSTGRES_URL to a disposable PostgreSQL database")
    from uuid import uuid4

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    schema = "usage_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            scoped = make_conninfo(url, options=f"-csearch_path={schema}")
            yield AIStore(SimpleNamespace(_backend="postgres", _url=scoped), tmp_path / schema)
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


async def test_distinct_workers_share_account_slots_and_the_longest_provider_reset(usage_store):
    from mira.ai.inference_slots import AccountBusy, inference_slots

    store = usage_store
    cid, credential = connection(store, "codex-cli")
    account = store.routing_credentials_for([cid])[cid][0]
    assert account["id"] == credential
    key = account["account_key"]
    alias = f"legacy:{key}"
    choices = [(f"{key}:0", f"{alias}:0"), (f"{key}:1", f"{alias}:1")]
    async with inference_slots(store, choices, wait=False) as first:
        async with inference_slots(store, choices, wait=False) as second:
            assert {first, second} == {0, 1}
            with pytest.raises(AccountBusy):
                async with inference_slots(store, [(f"{alias}:0",), (f"{alias}:1",)], wait=False):
                    pytest.fail("An existing login cannot add a third slot")
        async with inference_slots(store, choices, wait=False) as next_worker:
            assert next_worker == second

    until = time.time() + 600
    state_key = f"account-quota:{key}:*"
    store.record_quota([state_key], {"until": until, "reset_at": until})
    store.record_quota([state_key], {"until": until - 300, "reset_at": None})
    assert store.state(state_key) == {"until": until, "reset_at": until}


def test_session_usage_counts_only_measured_real_steps_in_seven_days(usage_store):
    from mira.ai.session_usage import WEEK_MINUTES, _fresh, _weekly

    store = usage_store
    cid, credential = connection(store)
    now = time.time()
    week = WEEK_MINUTES * 60
    step = {
        "credential_id": credential,
        "result": "success",
        "usage": {"prompt_tokens": 30, "completion_tokens": 4, "cached_input_tokens": 10},
    }
    run = {"created_at": now - 1, "mode": "real", "steps": [step]}
    store.save_runs(
        [
            {
                **run,
                "id": "usage-real",
                "steps": [
                    step,
                    {**step, "result": "failed", "usage": {}},
                    {**step, "result": "cancelled", "usage": {"prompt_tokens": 2}},
                    {**step, "credential_id": "other"},
                    {**step, "result": "skipped"},
                ],
            },
            {**run, "id": "usage-simulation", "mode": "simulation"},
            {**run, "id": "usage-old", "created_at": now - week - 1},
            {**run, "id": "audit:aggregate"},
            {**run, "id": "metrics:copy"},
        ]
    )
    assert store.recorded_tokens(credential, now - week, now) == {
        "input": 32,
        "output": 4,
        "attempts": 3,
        "reported": 1,
    }
    assert store.recorded_tokens("unseen", now - week, now) == {
        "input": None,
        "output": None,
        "attempts": 0,
        "reported": 0,
    }
    assert _weekly(0, None) == {"remaining_percent": 100, "resets_at": None}
    for invalid in (None, True, -1, 101, "40", float("nan")):
        assert _weekly(invalid, None) is None
    assert _weekly(99, now - 1) is None
    assert not _fresh({"checked_at": now, "weekly": {"resets_at": now - 1}, "status": "ready"}, now)
    assert not _fresh(
        {"checked_at": now, "weekly": {"remaining_percent": "invalid"}, "status": "ready"}, now
    )


async def test_unavailable_session_quota_keeps_recorded_tokens_and_credential_health(
    store, monkeypatch
):
    from mira.ai import session_usage as usage

    cid, cred = connection(store)
    monkeypatch.setattr(
        usage, "_claude_account", AsyncMock(side_effect=OSError("secret-provider-error"))
    )
    before = store.credential_metadata(cred)
    result = await usage.session_usage(store, cid, cred)
    assert result["status"] == "unavailable" and result["weekly"] is None
    assert result["mira_tokens"]["attempts"] == 0 and "secret-provider-error" not in json.dumps(
        result
    )
    assert store.credential_metadata(cred) == before


async def test_finding_workers_borrow_an_available_fallback_while_claude_is_busy(
    store, monkeypatch
):
    from dataclasses import asdict

    from mira.core import finding_work
    from mira.models import PRInfo

    claude, _ = connection(store)
    codex, _ = connection(store, "codex-cli", secret="separate-test-account")
    fid = chain(store, claude, ("claude-test", "codex-test"))
    flow = store.flow(fid)
    flow["nodes"][1]["connection_id"] = codex
    store.publish(
        FlowInput(name="Verifier", nodes=flow["nodes"], edges=flow["edges"], expected_version=1),
        1,
        fid,
    )

    runtime = AIRuntime(store)
    monkeypatch.setattr("mira.ai.runtime.current", lambda: runtime)
    monkeypatch.setattr("mira.llm.create_llm", runtime.provider)
    monkeypatch.setattr(store, "finding_group_is_current", lambda _: True)
    started, release = asyncio.Event(), asyncio.Event()
    original_busy = runtime.worker_connection_busy
    decisions = []

    def is_busy(cid, worker):
        busy = original_busy(cid, worker)
        decisions.append((worker, busy))
        return busy

    monkeypatch.setattr(runtime, "worker_connection_busy", is_busy)
    calls = []

    async def invoke(config):
        calls.append(config.provider)
        if config.provider == "claude-cli":
            started.set()
            await release.wait()
        return '{"ok":true}'

    async def process(_store, _claim, verify, *, meter):
        await verify()

    async def verify(*args, llm, **kwargs):
        await llm.complete([])
        return {}

    mock_broker(runtime, invoke)
    monkeypatch.setattr(finding_work, "process_claim", process)
    monkeypatch.setattr("mira.core.saved_finding_verifier.verify_saved_finding", verify)
    auth = SimpleNamespace(get_installation_token=AsyncMock())

    def claim(worker, pr_number):
        pr = PRInfo(
            "Review",
            "",
            "main",
            "head",
            f"https://github.com/acme/jobs/pull/{pr_number}",
            pr_number,
            "acme",
            "jobs",
            "a" * 40,
            "b" * 40,
        )
        return {
            "job_id": pr_number,
            "manifest_id": str(pr_number),
            "foreground": True,
            "verifier_worker": worker,
            "context": {"pr": asdict(pr), "scope": {}, "installation_id": 1},
            "candidate": {
                "severity": "WARNING",
                "category": "bug",
                "path": "src/jobs.py",
                "line": 1,
                "title": "Review evidence",
                "body": "Check the code.",
                "confidence": 0.95,
            },
        }

    first = asyncio.create_task(finding_work._consume_finding(store, auth, claim(1, 15)))
    try:
        second = asyncio.create_task(finding_work._consume_finding(store, auth, claim(2, 16)))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(second, 2)
        assert calls == ["claude-cli", "codex-cli"]
        assert (6, True) in decisions
    finally:
        release.set()
        await first
        await runtime.audit_writer.close()


async def test_verifier_waiting_for_a_fair_turn_does_not_hold_the_technical_session(store):
    from mira.ai.review_turns import ReviewTurns

    claude, credential = connection(store)
    chain(store, claude, ("claude-test",))
    runtime = AIRuntime(store)
    turns = runtime._review_turns[credential] = ReviewTurns()
    verifier = runtime.provider(LLMConfig(ai_scenario="self_critique"))
    loop = asyncio.get_running_loop()
    checking_priority = asyncio.Event()

    def is_historical():
        loop.call_soon_threadsafe(checking_priority.set)
        return False

    verifier.shared.update(
        worker=5, job_id=16, finding_verification=True, is_historical=is_historical
    )

    async def infer(_):
        return '{"ok":true}'

    mock_broker(runtime, infer)
    task = None
    try:
        async with turns.acquire("technical-pr", background=False):
            task = asyncio.create_task(verifier.complete([]))
            await asyncio.wait_for(checking_priority.wait(), 2)
            assert runtime.worker_connection_busy(claude, 1)
            async with asyncio.timeout(0.5), runtime.worker_connection(claude, 1):
                assert not task.done()
        assert await asyncio.wait_for(task, 2) == '{"ok":true}'
        assert runtime.worker_connection_free(claude)
    finally:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await runtime.audit_writer.close()


def test_claude_native_models_resolve_aliases_without_asserting_access():
    from mira.ai.catalog import claude_native_models

    entries = claude_native_models(
        [
            {"value": "default", "resolvedModel": "claude-opus-8-1[1m]"},
            {"value": "opus", "resolvedModel": "claude-opus-8-1"},
            {"value": "claude-fable-8-2"},
            {"value": "default"},
            {"value": "bad-name"},
            None,
        ]
    )
    assert [m["id"] for m in entries] == ["claude-opus-8-1", "claude-fable-8-2"]
    assert entries[0]["context_window"] == 1_000_000
    assert all(m["status"] == "listed" and "access" not in m for m in entries)


async def test_native_claude_catalog_daily_isolated_and_failure_safe(store, monkeypatch):
    from types import SimpleNamespace

    from mira.ai import catalog, session_usage

    cid = store.save_connection(
        ConnectionInput(name="Daily", provider="claude-cli").model_dump(), 1
    )
    vault = Vault(store)
    sessions = []
    for name in ("one", "two"):
        cred = vault.stage(
            cid,
            "session",
            {"claudeAiOauth": {"accessToken": name, "refreshToken": "original-" + name}},
            1,
        )
        data, rev = vault.read(cred)
        vault.update(cred, rev, data, {"status": "ready"})
        sessions.append(cred)
    vault.activate(cid, sessions[0], 1)
    calls = []
    now = 2_000_000_000
    monkeypatch.setattr(catalog.time, "time", lambda: now)

    async def read(secret, persist):
        name = secret["auth"]["claudeAiOauth"]["accessToken"]
        calls.append(name)
        persist({"claudeAiOauth": {"accessToken": "incomplete"}})
        return SimpleNamespace(models=[{"value": "claude-" + name}] if len(calls) <= 2 else [])

    monkeypatch.setattr(session_usage, "_claude_account", read)
    async with store.session_lock(sessions[0]):
        await catalog.refresh_due_catalogs(store)
        assert calls == ["two"]
    await catalog.refresh_due_catalogs(store)
    assert calls == ["two", "one"]
    for cred in sessions:
        assert vault.read(cred)[0]["auth"]["claudeAiOauth"].get("refreshToken")
    now += 86399
    await catalog.refresh_due_catalogs(store)
    assert len(calls) == 2
    now += 1
    await catalog.refresh_due_catalogs(store)
    assert len(calls) == 4
    for cred, name in zip(sessions, ("one", "two"), strict=True):
        saved = store.state("catalog:" + cred, {})
        assert saved["models"][0]["id"] == "claude-" + name
        assert saved["checked_at"] == now - 86400
        assert saved["refresh_mode"] == "automatic"
        assert saved["cause"] == "catalog_unavailable"
