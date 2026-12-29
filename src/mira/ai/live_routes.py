"""Let live PR work take the first eligible turn without racing model calls."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, aclosing
from typing import TYPE_CHECKING

from mira.ai.account_routing import AccountRoute
from mira.ai.models import FlowNode
from mira.ai.review_turns import ReviewTurns

if TYPE_CHECKING:
    from mira.ai.runtime import AIRuntime

Choice = tuple[int, int, FlowNode, AccountRoute]


async def _claim(
    runtime: AIRuntime,
    lease: AsyncExitStack,
    candidate: AccountRoute,
    pr: str,
    after: float,
    phase: str,
    parallel: bool,
) -> int:
    if after > time.monotonic():
        await asyncio.sleep(after - time.monotonic())
    turns = runtime._review_turns.setdefault(
        candidate.credential_id,
        ReviewTurns(capacity=runtime.inference_capacity(candidate.connection)),
    )
    return await lease.enter_async_context(
        turns.acquire(
            pr, background=False, verification=not phase, phase=phase, parallel_batches=parallel
        )
    )


async def live_routes(
    probes: AsyncGenerator[Choice, None],
    runtime: AIRuntime,
    pr: str,
    run: dict,
    publish: Callable[[dict], None],
    *,
    phase: str,
    parallel: bool,
) -> AsyncGenerator[Choice, None]:
    """Preserve model and account order for immediate probes, then wait across accounts.

    The router has already excluded denied logins, disabled flows and unassigned
    profiles. Register only scheduling tickets, never credential leases or inference
    requests. A quota reset can add a ticket while a longer Claude call is running.
    """
    waiting: list[Choice] = []
    cooling: list[Choice] = []
    lane = "review" if phase else "verification"

    def remember_quota(choice: Choice) -> None:
        # A worker can learn a limit between our probe and the actual lease.
        # Only revisit a pre-inference quota skip. Never replay model errors.
        last = run["steps"][-1]
        route = choice[3]
        if (
            route.account_key
            and last["result"] == "skipped"
            and last["cause"] == "quota"
            and not last.get("session_acquired_at")
        ):
            if last.get("retry_at"):
                route.signal = {**route.signal, "until": last["retry_at"]}
            cooling.append(choice)

    async with aclosing(probes):
        async for choice in probes:
            route = choice[3]
            if route.wait_for_slot:
                waiting.append(choice)
                continue
            yield choice
            remember_quota(choice)

    blocked_until: dict[str, float] = {}
    # Preserve the visible queue clock across lost physical leases and
    # account backoff. A real model attempt ends this waiting interval.
    since = time.time()

    def publish_wait() -> None:
        # The last probe may be a disabled fallback. The queue belongs to
        # eligible routes only. Publish one temporary step per logical call
        # without rewriting any probe in the durable attempt history.
        _, _, node, route = waiting[0]
        providers = sorted({choice[3].connection["provider"] for choice in waiting})
        wait_step = {
            "scenario": run["scenario"],
            "provider": route.connection["provider"],
            "connection_id": route.connection["id"],
            "connection_name": route.connection["name"],
            "credential_id": route.credential_id,
            "credential_revision": route.credential.get("revision", 0),
            "node_id": node.id,
            "node_name": node.name,
            "model": node.model,
            "reasoning_effort": route.selected_effort or node.reasoning_effort,
            "attempt": 1,
            "duration_ms": 0,
            "refresh_attempted": False,
            "usage": {},
            "phase": "waiting_for_session",
            "result": "running",
            "cause": "",
            "priority": "technical",
            "action": f"Waiting for the first available {lane} turn",
            "waiting_providers": providers,
            "waiting_elapsed_ms": max(0, int(1000 * (time.time() - since))),
        }
        run[f"{lane}_wait"] = {
            "since": since,
            "accounts": len({x[3].capacity_key for x in waiting}),
        }
        publish({**run, "steps": [*run["steps"], wait_step]})

    while waiting:
        started = time.monotonic()
        publish_wait()
        async with AsyncExitStack() as scope:
            tickets: dict[str, tuple[asyncio.Task[int], AsyncExitStack, Choice]] = {}

            def register(item: Choice, entries=tickets) -> None:
                candidate = item[3]
                key = candidate.capacity_key
                if key in entries:
                    # The preferred model may have reset on a queued account.
                    task, lease, previous = entries[key]
                    if (
                        item[0] < previous[0]
                        and candidate.credential_id == previous[3].credential_id
                    ):
                        entries[key] = (task, lease, item)
                    return
                lease = AsyncExitStack()
                scope.push_async_callback(lease.aclose)
                grant = _claim(
                    runtime, lease, candidate, pr, blocked_until.get(key, 0), phase, parallel
                )
                entries[key] = (asyncio.create_task(grant), lease, item)

            try:
                for item in waiting:
                    register(item)
                while True:
                    timeout = None
                    if cooling:
                        earliest = min(c[3].signal.get("until") or 0 for c in cooling)
                        timeout = max(0.1, min(60.0, earliest - time.time()))
                    done, _ = await asyncio.wait(
                        [v[0] for v in tickets.values()],
                        return_when=asyncio.FIRST_COMPLETED,
                        timeout=timeout,
                    )
                    if done:
                        break
                    for item in cooling.copy():
                        route = item[3]
                        route.signal = await asyncio.to_thread(
                            runtime.account_router.cooldown, route, item[2].model
                        )
                        if (route.signal.get("until") or 0) <= time.time():
                            cooling.remove(item)
                            route.wait_for_slot = True
                            waiting.append(item)
                            publish_wait()
                            register(item)
            finally:
                run.pop(f"{lane}_wait", None)
                for task, _, _ in tickets.values():
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*(v[0] for v in tickets.values()), return_exceptions=True)

            winner, _, selected = next(v for v in tickets.values() if v[0] in done)
            for task, lease, _ in tickets.values():
                if task is not winner:
                    await lease.aclose()
            waiting.remove(selected)
            route = selected[3]
            # A local turn is not a provider lease. Another replica or interactive
            # test may hold the physical credential. Probe without pinning this PR.
            route.wait_for_slot = False
            route.busy = False
            route.reserved_slot = winner.result()
            route.reserved_ms = int((time.monotonic() - started) * 1000)
            route.detail = f"first_available_{lane}_turn"
            yield selected
            if route.busy and not run["steps"][-1].get("session_acquired_at"):
                # Release this turn before backoff. Other accounts remain eligible.
                blocked_until[route.capacity_key] = time.monotonic() + 5.0
                waiting.append(selected)
            else:
                if run["steps"][-1].get("session_acquired_at"):
                    since = time.time()
                remember_quota(selected)
