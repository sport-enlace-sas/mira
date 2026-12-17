"""One leader per PostgreSQL database, with a durable slot behind the session lock."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from mira.web_ci.github import Runners
from mira.web_ci.queue import Queue, Run
from mira.web_ci.railway import Railway

log = logging.getLogger(__name__)


@dataclass
class Worker:
    queue: Queue
    railway: Railway
    runners: Runners
    current: Callable[[Run], Awaitable[bool]]
    conclusion: Callable[[Run, int], Awaitable[str | None]] | None = None

    async def cleanup(self, run: Run, vm: str | None, runner: int | None, state: str) -> None:
        # Keep the slot occupied if either provider cannot confirm removal.
        if vm is not None:
            created = await self.railway.destroy(vm)
            removed = datetime.now(UTC)
        try:
            if vm is not None and runner is None:
                runner = await self.runners.lookup(run)
            if runner is not None:
                await self.runners.remove(runner)
        finally:
            # A runner removal can time out after confirmed VM destruction.
            # A later recovery can no longer recover the original duration.
            if vm is not None:
                await asyncio.to_thread(self.queue.destroyed, run, vm, created, removed)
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

    async def execute(self, run: Run) -> None:
        vm = None
        runner = None
        creating = False
        final = "failed"
        try:
            async with asyncio.timeout(145):
                if not await self.valid(run) or not await self.railway.empty():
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
            async with asyncio.timeout(22 * 60):
                while await self.railway.running(vm):
                    if not await self.valid(run):
                        return
                    await asyncio.sleep(15)
            final = "done"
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
