import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest

from mira.web_ci.queue import Run

RUN = Run(123, 1, 12, "a" * 40, "b" * 40, "c" * 40)


def worker():
    from mira.web_ci.worker import Worker

    queue = Mock()
    queue.current.return_value = True
    queue.ready.return_value = True
    railway = AsyncMock()
    railway.empty.return_value = True
    railway.create.return_value = "vm-1"
    railway.live.return_value = {"vm-1": "RUNNING"}
    railway.running.side_effect = [True, False]
    runners = AsyncMock()
    runners.group.return_value = 10
    runners.jit.return_value = (77, "single-job")
    runners.status.return_value = {"status": "online", "name": RUN.label}
    return Worker(queue, railway, runners, AsyncMock(return_value=True))


async def test_ready_only_after_registration_and_cleanup_before_release():
    w = worker()
    await w.execute(RUN)
    w.queue.creating.assert_called_once_with(RUN)
    assert w.queue.attach.call_args_list == [call(RUN, "vm-1", None), call(RUN, "vm-1", 77)]
    w.railway.launch.assert_awaited_once_with("vm-1", "single-job")
    w.queue.ready.assert_called_once_with(RUN)
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.runners.remove.assert_awaited_once_with(77)
    w.queue.finish.assert_called_once_with(RUN, "done")


async def test_execution_has_113_minutes_and_keeps_supervision_every_15_seconds(monkeypatch):
    w = worker()
    w.railway.running.side_effect = [True, True, False]
    timeout = Mock(wraps=asyncio.timeout)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "timeout", timeout)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    await w.execute(RUN)
    assert timeout.call_args_list == [call(145), call(113 * 60)]
    sleep.assert_awaited_once_with(15)
    w.queue.finish.assert_called_once_with(RUN, "done")


def _monitor_error(status, method="GET"):
    request = httpx.Request(method, "https://example.org/runner?redacted=test-secret")
    if status == "timeout":
        return httpx.ReadTimeout("test-secret", request=request)
    return httpx.HTTPStatusError(
        "test-secret", request=request, response=httpx.Response(status, request=request)
    )


@pytest.mark.parametrize("status", [502, 503, 504, "timeout"])
async def test_runner_monitor_recovers_one_transient_get_during_execution(
    monkeypatch, caplog, status
):
    w = worker()
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    w.railway.running.side_effect = [True, _monitor_error(status), True, False]
    await w.execute(RUN)
    assert sleep.await_args_list == [call(1), call(15)]
    assert w.current.await_count == 4
    w.railway.create.assert_awaited_once()
    w.railway.launch.assert_awaited_once()
    w.runners.jit.assert_awaited_once()
    w.queue.finish.assert_called_once_with(RUN, "done")
    assert "test-secret" not in caplog.text


async def test_retry_rechecks_stale_sha_and_aborts_without_replaying_registration(monkeypatch):
    w = worker()
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    w.railway.running.side_effect = [True, True]
    w.current.side_effect = [True, True, True, _monitor_error(503), False]
    await w.execute(RUN)
    sleep.assert_awaited_once_with(1)
    assert w.current.await_count == w.queue.current.call_count == 5
    w.runners.jit.assert_awaited_once()
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.queue.finish.assert_called_once_with(RUN, "failed")


@pytest.mark.parametrize(
    "method,status", [("GET", 401), ("GET", 403), ("GET", 404), ("POST", 502), ("POST", "timeout")]
)
async def test_monitor_never_replays_denials_or_mutations(monkeypatch, method, status):
    w = worker()
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    error = _monitor_error(status, method)
    w.railway.running.side_effect = [True, error]
    with pytest.raises(type(error)):
        await w.execute(RUN)
    sleep.assert_not_awaited()
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_single_retry_budget_per_monitor_cycle_and_none_during_startup(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    w = worker()
    w.railway.running.side_effect = [True, _monitor_error(504), True]
    w.current.side_effect = [True, True, True, _monitor_error("timeout")]
    with pytest.raises(httpx.ReadTimeout):
        await w.execute(RUN)
    sleep.assert_awaited_once_with(1)
    w.queue.finish.assert_called_once_with(RUN, "failed")
    w = worker()
    w.railway.running.side_effect = [_monitor_error(502)]
    with pytest.raises(httpx.HTTPStatusError):
        await w.execute(RUN)
    sleep.assert_awaited_once_with(1)
    w.queue.ready.assert_not_called()
    w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_test_conclusion_lookup_cannot_block_capacity_release():
    w = worker()
    start = datetime(2026, 12, 17, tzinfo=UTC)
    w.railway.destroy.return_value = start

    async def failed_lookup(run, runner):
        w.queue.finish.assert_called_once_with(RUN, "done")
        assert (run, runner) == (RUN, 77)
        raise TimeoutError("GitHub unavailable")

    w.conclusion = failed_lookup
    await w.execute(RUN)
    run, vm, created, removed = w.queue.destroyed.call_args.args
    assert (run, vm, created) == (RUN, "vm-1", start)
    assert removed.tzinfo == UTC
    w.queue.report.assert_called_once_with(RUN, None)


async def test_cancel_destroys_runner_and_vm():
    w = worker()
    w.railway.launch.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await w.execute(RUN)
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.runners.remove.assert_awaited_once_with(77)
    w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_lost_reservation_destroys_running_vm_even_if_other_suites_continue():
    w = worker()
    w.current.side_effect = [True, True, True, False]
    w.railway.running.side_effect = [True, True]
    await w.execute(RUN)
    w.queue.ready.assert_called_once_with(RUN)
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.runners.remove.assert_awaited_once_with(77)
    w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_unknown_mutation_or_failed_cleanup_never_unlocks_capacity():
    w = worker()
    w.railway.create.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await w.execute(RUN)
    w.queue.finish.assert_not_called()
    w.railway.create.assert_awaited_once()
    w = worker()
    w.railway.destroy.side_effect = RuntimeError("still alive")
    with pytest.raises(RuntimeError):
        await w.execute(RUN)
    w.queue.finish.assert_not_called()


async def test_recovery_does_not_destroy_unrelated_sandboxes():
    w = worker()
    w.queue.takeover.return_value = (RUN, "creating", None, None)
    with pytest.raises(RuntimeError):
        await w.recover()
    w.railway.destroy.assert_not_awaited()
    w.queue.finish.assert_not_called()
    w.queue.takeover.return_value = (RUN, "recovering", "vm-1", 77)
    await w.recover()
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.runners.remove.assert_awaited_once_with(77)
    w.queue.release_recovered.assert_called_once_with(RUN)


def _offline_jit():
    return {
        "id": 301,
        "name": RUN.label,
        "labels": [{"name": "self-hosted"}, {"name": RUN.label}],
        "status": "offline",
        "busy": True,
    }


async def test_422_defers_only_the_offline_jit_after_the_vm_disappears():
    from mira.web_ci.github import Runners

    w = worker()
    w.queue.takeover.return_value = (RUN, "recovering", "vm", 301)
    w.railway.destroy.return_value = None
    w.railway.live.return_value = {}
    events = []
    info = _offline_jit()

    def respond(request):
        assert request.url.path == "/orgs/sport-enlace-sas/actions/runners/301"
        w.railway.destroy.assert_awaited_once_with("vm")
        events.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=info)
        assert request.method == "DELETE"
        return httpx.Response(422 if info["busy"] else 204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        w.runners = Runners(client, "org")
        await w.recover()
        assert events == ["DELETE", "GET"]
        w.railway.live.assert_awaited_once()
        w.queue.defer_runner.assert_called_once_with(RUN, "vm", 301)
        w.queue.release_recovered.assert_called_once_with(RUN)
        w.queue.next_runner_cleanup.return_value = (RUN, "vm", 301)
        await w.retry_runner_cleanup()
        assert events == ["DELETE", "GET", "GET"]
        w.queue.runner_removed.assert_not_called()
        info["busy"] = False
        await w.retry_runner_cleanup()
        assert events == ["DELETE", "GET", "GET", "GET", "DELETE"]
        w.queue.runner_removed.assert_called_once_with(RUN, "vm", 301)
        w.railway.destroy.assert_awaited_once_with("vm")


@pytest.mark.parametrize(
    "change",
    [
        {"status": "online"},
        {"busy": False},
        {"busy": "true"},
        {"id": 302},
        {"name": "other"},
        {"labels": [{"name": "mira-web-123-2"}]},
    ],
)
async def test_422_rejects_mismatched_or_unconfirmed_jit(change):
    from mira.web_ci.github import Runners

    w = worker()
    w.railway.live.return_value = {}

    def respond(request):
        if request.method == "DELETE":
            return httpx.Response(422)
        return httpx.Response(200, json=_offline_jit() | change)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        w.runners = Runners(client, "org")
        with pytest.raises((httpx.HTTPStatusError, RuntimeError)):
            await w.cleanup(RUN, "vm", 301, "failed")
        w.queue.defer_runner.assert_not_called()
        w.queue.finish.assert_not_called()


@pytest.mark.parametrize(
    "vm,method,status",
    [(None, "DELETE", 422), ("vm", "POST", 422), ("vm", "DELETE", 503), ("vm", "DELETE", 422)],
)
async def test_deferred_cleanup_never_unlocks_an_unknown_or_live_vm(vm, method, status):
    from mira.web_ci.github import API

    w = worker()
    w.railway.live.return_value = {"vm": "RUNNING"} if method == "DELETE" and status == 422 else {}
    req = httpx.Request(method, f"{API}/runners/301")
    w.runners.remove.side_effect = httpx.HTTPStatusError(
        "rejected", request=req, response=httpx.Response(status, request=req)
    )
    w.runners.offline_busy.return_value = True
    with pytest.raises((httpx.HTTPStatusError, RuntimeError)):
        await w.cleanup(RUN, vm, 301, "failed")
    w.queue.finish.assert_not_called()
    w.queue.defer_runner.assert_not_called()


@pytest.mark.parametrize(
    "change", [None, {"id": 302}, {"status": "online"}, {"name": "different"}, {"labels": []}]
)
async def test_deferred_cleanup_rechecks_ownership_and_treats_404_as_removed(change):
    from mira.web_ci.github import Runners

    w = worker()
    w.queue.next_runner_cleanup.return_value = (RUN, "vm", 301)
    w.railway.live.return_value = {"new-vm": "RUNNING"}

    def respond(request):
        assert request.method == "GET"
        if change is None:
            return httpx.Response(404)
        return httpx.Response(200, json=_offline_jit() | {"busy": False} | change)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        w.runners = Runners(client, "org")
        if change is None:
            await w.retry_runner_cleanup()
            w.queue.runner_removed.assert_called_once_with(RUN, "vm", 301)
        else:
            with pytest.raises(RuntimeError):
                await w.retry_runner_cleanup()
            w.queue.runner_removed.assert_not_called()
        w.railway.destroy.assert_not_awaited()


async def test_cleanup_loop_throttles_errors_and_does_not_block_the_next_claim(monkeypatch, caplog):
    import psycopg

    w = worker()
    w.railway.configured = True
    w.queue.takeover.return_value = None
    w.queue.claim.return_value = RUN
    db = AsyncMock()
    db.__aenter__.return_value = db
    db.execute.return_value.fetchone.return_value = (True,)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", AsyncMock(return_value=db))
    w.retry_runner_cleanup = AsyncMock(side_effect=TimeoutError("test-secret"))
    delayed = asyncio.Event()
    stopped = asyncio.Event()

    async def wait_for_retry(seconds):
        assert seconds == 60
        delayed.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    async def start_next(run):
        assert run == RUN
        await delayed.wait()
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", wait_for_retry)
    w.execute = AsyncMock(side_effect=start_next)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(w.supervise(), timeout=2)
    w.execute.assert_awaited_once_with(RUN)
    w.retry_runner_cleanup.assert_awaited_once()
    assert stopped.is_set()
    assert "test-secret" not in caplog.text


async def test_briefly_occupied_environment_waits_for_vacancy_before_creation(monkeypatch):
    w = worker()
    w.railway.empty.side_effect = [False, False, True]
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    await w.execute(RUN)
    assert sleep.await_args_list == [call(10), call(10)]
    assert w.railway.empty.await_count == 3
    w.railway.create.assert_awaited_once()
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.queue.finish.assert_called_once_with(RUN, "done")


async def test_superseded_during_capacity_wait_never_takes_a_vacant_slot(monkeypatch):
    w = worker()
    w.current.side_effect = [True, False]
    w.railway.empty.side_effect = [False, True]
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    await w.execute(RUN)
    sleep.assert_awaited_once_with(10)
    w.railway.create.assert_not_awaited()
    w.railway.destroy.assert_not_awaited()
    w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_superseded_or_busy_never_starts(monkeypatch):
    for current, empty in [(False, True), (True, False)]:
        w = worker()
        sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", sleep)
        w.current.return_value = current
        w.railway.empty.return_value = empty
        await w.execute(RUN)
        assert sleep.await_count == (6 if current else 0)
        w.railway.create.assert_not_awaited()
        w.railway.destroy.assert_not_awaited()
        w.queue.ready.assert_not_called()
        w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_jit_registration_timeout_reconciles_by_exact_label():
    w = worker()
    w.runners.jit.side_effect = TimeoutError()
    w.runners.lookup.return_value = 88
    with pytest.raises(TimeoutError):
        await w.execute(RUN)
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.runners.lookup.assert_awaited_once_with(RUN)
    w.runners.remove.assert_awaited_once_with(88)
    w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_missing_checkpoint_never_enters_ambiguous_creation():
    w = worker()
    w.railway.verify_checkpoint.side_effect = RuntimeError("missing image")
    with pytest.raises(RuntimeError, match="missing image"):
        await w.execute(RUN)
    w.queue.creating.assert_not_called()
    w.railway.create.assert_not_awaited()
    w.runners.jit.assert_not_awaited()
    w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_stale_image_cannot_register_a_runner():
    for replaced in (True, False):
        w = worker()
        w.runners.lookup.return_value = None
        if replaced:
            w.railway.verify_checkpoint.side_effect = [None, RuntimeError("replaced image")]
        else:
            w.railway.verify_guest.side_effect = RuntimeError("dirty image")
        with pytest.raises(RuntimeError, match="image"):
            await w.execute(RUN)
        w.railway.create.assert_awaited_once()
        w.runners.jit.assert_not_awaited()
        w.railway.launch.assert_not_awaited()
        w.railway.destroy.assert_awaited_once_with("vm-1")
        w.queue.finish.assert_called_once_with(RUN, "failed")


async def test_unconfigured_leader_recovers_without_spending_a_slot(monkeypatch):
    import psycopg

    w = worker()
    w.railway.configured = False
    w.queue.takeover.return_value = (RUN, "ready", "vm-1", 77)
    w.queue.claim.side_effect = asyncio.CancelledError()
    db = AsyncMock()
    db.__aenter__.return_value = db
    db.execute.return_value.fetchone.return_value = (True,)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", AsyncMock(return_value=db))
    await asyncio.wait_for(w.supervise(), timeout=2)
    w.railway.destroy.assert_awaited_once_with("vm-1")
    w.runners.remove.assert_awaited_once_with(77)
    w.queue.release_recovered.assert_called_once_with(RUN)
    w.queue.claim.assert_not_called()
