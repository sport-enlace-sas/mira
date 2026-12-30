import asyncio
from contextlib import AsyncExitStack
from unittest.mock import Mock

import pytest

from mira.ai.adaptive_capacity import Capacity, Pressure
from mira.ai.review_turns import ReviewTurns
from mira.ai.runtime import AIRuntime
from mira.core.review_limits import dynamic_scaling


@pytest.fixture
def enabled(monkeypatch):
    for name in ("MIRA_LATEST_ONLY", "MIRA_VERIFY_FAST", "MIRA_DYNAMIC_SCALING"):
        monkeypatch.setenv(name, "1")


def test_scaling_requires_latest_fast_policy(enabled, monkeypatch):
    assert dynamic_scaling()
    monkeypatch.setenv("MIRA_LATEST_ONLY", "0")
    assert not dynamic_scaling()


def test_workers_and_account_scale_independently_and_reduce_on_limits():
    c = Capacity(8, 8)
    cold = Pressure(pending=9, busy=0.42, ready=0, p90=5, quota=58)
    hot = Pressure(pending=9, busy=0.97, ready=3, p90=66, quota=58)
    assert (c.workers, c.slots) == (4, 4)
    for i in range(4):
        c.update(cold, 60 * i)
    assert (c.workers, c.slots) == (8, 4)
    c.update(hot, 240)
    assert c.slots == 4
    c.update(hot, 300)
    assert c.slots == 6
    c.update(hot, 360)
    c.update(hot, 420)
    assert c.slots == 8
    c.limit(430)
    assert c.slots == 4
    for i in range(2):
        c.update(hot, 480 + 60 * i)
    assert c.slots == 4


def test_no_expansion_without_quota_or_with_degraded_results():
    c = Capacity(8, 8)
    for i in range(4):
        c.update(Pressure(13, 0.99, 3, 78, None), 60 * i)
    assert (c.workers, c.slots) == (4, 4)
    for i in range(2):
        c.update(Pressure(13, 0.99, 3, 78, 43), 240 + 60 * i)
    assert c.slots == 6
    c.update(Pressure(13, 0.99, 3, 78, 43, healthy=False), 360)
    assert c.slots == 4


async def test_draining_keeps_active_tickets_and_wakes_waiters_on_growth():
    turns = ReviewTurns(capacity=8)
    async with AsyncExitStack() as leases:
        entered = [
            turns.acquire(str(i), background=False, verification=bool(i % 2)) for i in range(8)
        ]
        for i, ctx in enumerate(entered):
            assert await ctx.__aenter__() == i + 1
        turns.resize(4)
        next_turn = asyncio.create_task(
            leases.enter_async_context(turns.acquire("other", background=False))
        )
        await asyncio.sleep(0)
        for ctx in entered[:4]:
            await ctx.__aexit__(None, None, None)
        await asyncio.sleep(0)
        assert not next_turn.done()
        turns.resize(6)
        assert await asyncio.wait_for(next_turn, 1) == 1
        for ctx in entered[4:]:
            await ctx.__aexit__(None, None, None)
    assert turns.owner is None


def test_runtime_resizes_codex_only_and_preserves_leases(enabled):
    runtime = AIRuntime(Mock(), codex_parallel_requests=8, queue_workers=8)
    assert runtime.inference_capacity({"provider": "codex-cli"}) == 4
    turns = runtime._review_turns["id"] = ReviewTurns(capacity=4)
    runtime._review_turns["claude"] = ReviewTurns(capacity=1)
    for i in range(2):
        runtime.capacity.update(Pressure(4, 0.96, 2, 90, 35), 60 * i)
    runtime.apply_capacity()
    assert turns is runtime._review_turns["id"]
    assert (
        turns.capacity == runtime.account_router.codex_slots == runtime.codex_parallel_requests == 6
    )
    assert runtime._review_turns["claude"].capacity == 1
    assert runtime.inference_capacity({"provider": "claude-cli"}) == 1


async def test_one_limit_for_all_scenarios_when_shrinking():
    from mira.ai.inference_slots import AccountBusy

    c = Capacity(8, 8)
    for i in range(4):
        c.update(Pressure(1, 0.9, 2, 71, 33), 60 * i)
    async with AsyncExitStack() as stack:
        for _ in range(8):
            await stack.enter_async_context(c.admit(wait=True))
        c.limit(250)
        with pytest.raises(AccountBusy):
            await stack.enter_async_context(c.admit(wait=False))
    async with c.admit(wait=False):
        assert c.slots == 4


def test_occupancy_accounts_for_inflight_and_waiting_not_internal_turns():
    c = Capacity(8, 8)
    now = c._checked
    active = [c.start(now, 1000) for _ in range(4)]
    c.finish(active[0], now + 30, False)
    sample = c.sample(now + 60, [72], 14, 68, True)
    assert sample.busy == pytest.approx(0.875)
    assert sample.p90 == 72
    assert c.sample(now + 120, [], 0, 68, True).busy == 0.75


def test_pressure_uses_only_ready_work_and_real_quota(tmp_path, monkeypatch, enabled):
    from mira.ai.adaptive_capacity import _signals
    from mira.ai.store import AIStore
    from mira.dashboard.db import AppDatabase

    db = AppDatabase(str(tmp_path / "app.db"), admin_password="sample-password")
    store = AIStore(db, tmp_path / "private")
    monkeypatch.setattr("mira.ai.adaptive_capacity._resources_available", lambda: True)
    try:
        assert _signals(store) == (0, None, True)
    finally:
        db._sqlite_conn.close()


def test_pressure_ignores_narrative_and_deduplicates_waiting_accounts():
    controller = Capacity(8, 8)
    step = {"result": "running", "phase": "waiting_for_session", "provider": "codex-cli"}
    run = {"id": "one", "status": "running", "steps": [step], "scenario": "review"}
    controller.observe(run, 1.0)
    controller.observe(run, 17.0)
    controller.observe(dict(run, id="report", scenario="walkthrough"), 18.0)
    assert controller.delays(120.0) == [119.0]
    controller.observe(dict(run, status="cancelled"), 122.0)
    assert not controller.delays(123.0)


def test_current_worker_without_a_number_can_restore_a_frozen_version(monkeypatch):
    from mira.config import ReviewConfig
    from mira.platforms.server import _current_only

    monkeypatch.delenv("MIRA_LATEST_ONLY", raising=False)
    assert not _current_only(ReviewConfig(queue_workers=8), None)


def test_waiting_route_set_counted_once_even_when_codex_is_second():
    c = Capacity(8, 8)
    step = {
        "provider": "claude-cli",
        "waiting_providers": ["claude-cli", "codex-cli"],
        "waiting_elapsed_ms": 65000,
        "result": "running",
        "phase": "waiting_for_session",
    }
    run = {"scenario": "review", "id": "live", "status": "running", "steps": [step]}
    c.observe(run, 70)
    assert c.delays(75) == [70]
    step["waiting_providers"] = ["claude-cli"]
    c.observe(run, 80)
    assert not c.delays(90)


@pytest.mark.parametrize(
    "cause,healthy",
    [
        ("pages", True),
        ("lookups", True),
        ("wall_deadline", True),
        ("deadline", True),
        ("citation_mismatch", True),
        ("checkpoint_unavailable", False),
        ("operation_timeout", False),
    ],
)
def test_policy_stops_are_not_infrastructure_failures(monkeypatch, enabled, cause, healthy):
    import json
    import time

    from mira.ai.adaptive_capacity import _signals

    store = Mock()
    store.db._backend = "sqlite"
    store.connections.return_value = []
    store.assignments.return_value = {}
    store.routing_credentials_for.return_value = {}
    now = time.time()

    def rows(query, *args):
        if "c.finished_at,c.verdict" in query:
            return [(now - 10, json.dumps({"technical_block": cause}))] * 6 + [(now - 15, "{}")] * 2
        return [(25,)]

    store.rows.side_effect = rows
    monkeypatch.setattr("mira.ai.adaptive_capacity._resources_available", lambda: True)
    assert _signals(store) == (50, None, healthy)


def test_backlog_fills_preparation_and_inference_without_one_starving_the_other():
    c = Capacity(8, 8)
    # No calls queued when all four preparation lanes are in inference.
    ready = Pressure(160, 0.94, 0, 3, 84)
    for i in range(2):
        c.update(ready, i * 60)
    assert (c.workers, c.slots) == (6, 4)
    for i in range(2):
        c.update(Pressure(160, 0.95, 2, 21, 84), 120 + i * 60)
    assert (c.workers, c.slots) == (6, 6)
    # Provider health and quota still override a deep backlog.
    c.update(Pressure(160, 0.96, 2, 21, 5), 240)
    assert (c.workers, c.slots) == (4, 4)
    assert c.update(ready, 300) == "cooldown"


def test_sustained_shorter_wait_releases_additional_slots_without_a_backlog():
    c = Capacity(8, 8)
    for i in range(4):
        c.update(Pressure(0, 0.95, 3, 36, 62), 60 * i)
    assert c.slots == 8
    for i in range(2):
        c.update(Pressure(0, 0.1, 0, 0, 62), 240 + 60 * i)
    assert c.slots == 6


@pytest.mark.parametrize("failure", ["read", "publish"])
async def test_telemetry_timeout_needs_two_clean_samples_without_extending_guard(
    monkeypatch, failure
):
    from mira.ai import adaptive_capacity as adaptive
    from mira.ai import runtime as runtime_module

    c = Capacity(8, 8)
    healthy = Pressure(222, 0.61, 0, 3, 83)
    for i in range(3):
        c.update(healthy, i * 60)
    assert c.workers == 6
    runtime = Mock(capacity=c, scaling=True)
    monkeypatch.setattr(runtime_module, "current", lambda: runtime)
    monkeypatch.setattr("mira.platforms.github.reconciliation.github_healthy", lambda: True)
    state = []

    async def tick(_):
        state.append((c.workers, c.slots))
        if len(state) == 4:
            raise asyncio.CancelledError

    async def process(func, *args):
        first = len(state) == 1
        if func is adaptive._signals:
            if first and failure == "read":
                raise TimeoutError
            return 222, 83, True
        assert func is adaptive._persist
        if first and failure == "publish":
            raise TimeoutError
        return None

    monkeypatch.setattr(adaptive, "asyncio", Mock(wraps=asyncio, sleep=tick, to_thread=process))
    with pytest.raises(asyncio.CancelledError):
        await adaptive.supervise_capacity()
    # Immediately fall back to baseline. A fresh pair of samples must agree.
    assert state == [(6, 4), (4, 4), (4, 4), (6, 4)]


def test_unavailable_telemetry_never_clears_real_cooldown():
    c = Capacity(8, 8)
    c.limit(100)
    good = Pressure(222, 0.6, 0, 4, 82)
    for t in (120, 180, 240):
        c.missing_sample()
        assert c.update(good, t) == "cooldown"
    assert c.frozen_until == 1000
    assert c.update(good, 1001) == "observe_prepare"
    c.missing_sample()
    assert c.update(good, 1061) == "observe_prepare"
    assert c.update(good, 1121) == "prepare"
    assert (c.workers, c.slots) == (6, 4)


@pytest.mark.parametrize("resources", [True, False])
def test_stale_measurements_do_not_manufacture_a_capacity_incident(monkeypatch, resources):
    from mira.ai import adaptive_capacity as adaptive

    store = Mock()
    store.db._backend = "sqlite"
    store.connections.return_value = []
    store.assignments.return_value = {}
    store.routing_credentials_for.return_value = {}
    store.rows.side_effect = [[(0,)], [(240,)], []]
    monkeypatch.setattr(adaptive, "_resources_available", lambda: resources)
    monkeypatch.setattr(
        adaptive, "time", Mock(time=lambda: 5000, monotonic=Mock(side_effect=[0, 3]))
    )
    if resources:
        with pytest.raises(TimeoutError):
            adaptive._signals(store)
    else:
        assert adaptive._signals(store) == (240, None, False)
