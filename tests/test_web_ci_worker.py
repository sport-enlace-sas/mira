import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, call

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


async def test_superseded_or_busy_never_starts():
    for current, empty in [(False, True), (True, False)]:
        w = worker()
        w.current.return_value = current
        w.railway.empty.return_value = empty
        await w.execute(RUN)
        w.railway.create.assert_not_awaited()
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
