"""One leader per PostgreSQL database, with a durable slot behind the session lock."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from mira.web_ci.github import Runners, rejected_removal
from mira.web_ci.queue import RUNNER_MINUTES, STARTUP_SECONDS, Queue, Run
from mira.web_ci.railway import Railway

log = logging.getLogger(__name__)


def _transient_get(error: httpx.HTTPStatusError | httpx.TimeoutException) -> bool:
    # A read may first need a POST to refresh a shell session or installation token.
    # Never replay that POST, or an error without a known request method.
    try:
        method = error.request.method
    except RuntimeError:
        return False
    return method == "GET" and (
        isinstance(error, httpx.TimeoutException) or error.response.status_code in (502, 503, 504)
    )


@dataclass
class Worker:
    queue: Queue
    railway: Railway
    runners: Runners
    current: Callable[[Run], Awaitable[bool]]
    conclusion: Callable[[Run, int], Awaitable[str | None]] | None = None

    async def cleanup(self, run: Run, vm: str | None, runner: int | None, state: str) -> None:
        if runner is not None and not vm:
            raise RuntimeError("Cannot release a runner without its sandbox")
        if vm is not None:
            created = await self.railway.destroy(vm)
            removed = datetime.now(UTC)
            await asyncio.to_thread(self.queue.destroyed, run, vm, created, removed)
            if runner is None:
                runner = await self.runners.lookup(run)
            if runner is not None:
                try:
                    await self.runners.remove(runner)
                except httpx.HTTPStatusError as error:
                    # GitHub may still mark an interrupted job busy after its VM is gone.
                    if (
                        not rejected_removal(error, runner)
                        or vm in await self.railway.live()
                        or await self.runners.offline_busy(run, runner) is not True
                    ):
                        raise
                    await asyncio.to_thread(self.queue.defer_runner, run, vm, runner)
                    log.warning("MIRA Web CI deferred offline runner %s for %s", runner, run.label)
        if state == "recovering":
            await asyncio.to_thread(self.queue.release_recovered, run)
        else:
            await asyncio.to_thread(self.queue.finish, run, state)
        result = None
        if runner is not None and self.conclusion:
            try:
                async with asyncio.timeout(5):
                    result = await self.conclusion(run, runner)
            except Exception as error:
                log.warning(
                    "Web job result unavailable for %s (%s)", run.label, type(error).__name__
                )
        await asyncio.to_thread(self.queue.report, run, result)

    async def retry_runner_cleanup(self) -> None:
        pending = await asyncio.to_thread(self.queue.next_runner_cleanup)
        if not pending:
            return
        run, vm, runner = pending
        if vm in await self.railway.live():
            raise RuntimeError("Deferred runner sandbox is live")
        busy = await self.runners.offline_busy(run, runner)
        if busy is True:
            return
        if busy is False:
            await self.runners.remove(runner)
        await asyncio.to_thread(self.queue.runner_removed, run, vm, runner)
        log.info("MIRA Web CI retired offline runner %s for %s", runner, run.label)

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await self.retry_runner_cleanup()
            except Exception as error:
                log.warning("MIRA Web CI runner cleanup deferred (%s)", type(error).__name__)
            await asyncio.sleep(60)

    async def recover(self) -> None:
        active = await asyncio.to_thread(self.queue.takeover)
        if not active:
            return
        run, state, vm, runner = active
        if state == "creating" and not vm:
            # Creation has no idempotency key. Never guess ownership in a shared environment.
            raise RuntimeError("Uncertain sandbox creation. Reconcile before releasing capacity")
        await self.cleanup(run, vm, runner, "recovering")

    async def valid(self, run: Run) -> bool:
        return await asyncio.to_thread(self.queue.current, run) and await self.current(run)

    async def _wait_for_capacity(self, run: Run) -> bool:
        # A previous guest can still be disappearing after the GitHub job
        # finishes. Share the existing startup deadline with registration.
        # An unfamiliar guest is never adopted or destroyed by this worker.
        for attempt in range(7):
            if not await self.valid(run):
                return False
            if await self.railway.empty():
                return True
            if attempt == 6:
                break
            if attempt == 0:
                log.info("MIRA Web CI waiting for capacity %s", run.label)
            await asyncio.sleep(10)
        log.warning("MIRA Web CI environment still occupied %s", run.label)
        return False

    async def _monitor(self, run: Run, vm: str) -> str:
        while True:
            # One retry shared by the two checks in this poll. If the runner
            # was live, retry the revision check directly, including the lease.
            running = False
            for attempt in range(2):
                try:
                    running = running or await self.railway.running(vm)
                    if not running:
                        return "done"
                    if not await self.valid(run):
                        return "failed"
                    break
                except (httpx.HTTPStatusError, httpx.TimeoutException) as error:
                    if attempt or not _transient_get(error):
                        raise
                    log.warning("MIRA Web CI retrying monitor GET for %s", run.label)
                    await asyncio.sleep(1)
            await asyncio.sleep(15)

    async def execute(self, run: Run) -> None:
        vm = None
        runner = None
        creating = False
        final = "failed"
        try:
            async with asyncio.timeout(STARTUP_SECONDS):
                if not await self._wait_for_capacity(run):
                    return
                group = await self.runners.group()
                await self.railway.verify_checkpoint()
                await asyncio.to_thread(self.queue.creating, run)
                creating = True
                vm = await self.railway.create()
                await asyncio.to_thread(self.queue.attach, run, vm, None)
                while True:
                    status = (await self.railway.live()).get(vm)
                    if status == "RUNNING":
                        break
                    if status in ("FAILED", "DESTROYED"):
                        return
                    await asyncio.sleep(2)
                if not await self.valid(run):
                    return
                await self.railway.verify_checkpoint()
                await self.railway.verify_guest(vm)
                runner, config = await self.runners.jit(run, group)
                await asyncio.to_thread(self.queue.attach, run, vm, runner)
                await self.railway.launch(vm, config)
                while await self.railway.running(vm):
                    info = await self.runners.status(runner)
                    if info and info.get("name") == run.label and info.get("status") == "online":
                        break
                    await asyncio.sleep(3)
                else:
                    raise RuntimeError("Runner startup failed")
                if not await self.valid(run) or not await asyncio.to_thread(self.queue.ready, run):
                    return
            # This worker manages capacity only. The workflow and its artifacts
            # are authoritative for the test result, including a red run.
            async with asyncio.timeout(RUNNER_MINUTES * 60):
                final = await self._monitor(run, vm)
        finally:
            if vm or not creating:
                await self.cleanup(run, vm, runner, final)

    async def supervise(self) -> None:
        import psycopg

        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    self.queue.url, autocommit=True, connect_timeout=10
                ) as db:
                    cursor = await db.execute("SELECT pg_try_advisory_lock(627012152)")
                    leader = await cursor.fetchone()
                    if leader and leader[0]:
                        await asyncio.to_thread(self.queue.setup)
                        await self.recover()
                        if not self.railway.configured:
                            log.warning("MIRA Web CI disabled after recovery: missing checkpoint")
                            return
                        async with asyncio.TaskGroup() as tasks:
                            tasks.create_task(self._cleanup_loop())
                            while True:
                                await db.execute("SELECT 1")
                                run = await asyncio.to_thread(self.queue.claim)
                                if run:
                                    log.info("MIRA Web CI starting %s", run.label)
                                    await self.execute(run)
                                    log.info("MIRA Web CI released %s", run.label)
                                else:
                                    await asyncio.sleep(5)
            except Exception as error:
                # Exception payloads from providers can contain private URLs.
                log.error("MIRA Web CI paused (%s)", type(error).__name__)
            await asyncio.sleep(15)
