"""Independent limits for evidence preparation and real Codex calls.

Only the queue supervisor can raise limits. A new process starts at the
baseline and takes no capacity assumptions from a previous deployment.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from mira.ai.inference_slots import AccountBusy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Pressure:
    pending: int
    busy: float
    ready: int
    p90: float
    quota: float | None
    healthy: bool = True


class Capacity:
    def __init__(self, max_workers: int, max_slots: int):
        self.worker_limit = max_workers
        self.slot_limit = max_slots
        self.workers = min(4, max_workers)
        self.slots = min(4, max_slots)
        self.frozen_until = 0.0
        self._previous = ""
        self._admitted = 0
        self._changed = asyncio.Event()
        self._active: dict[object, float] = {}
        self._waiting: dict[str, float] = {}
        self._intervals: deque[tuple[float, float, bool]] = deque()
        self._waits: deque[tuple[float, float]] = deque()
        self._checked = time.monotonic()

    def _resize(self, count: int) -> None:
        self.slots = min(self.slot_limit, max(4, count))
        self._changed.set()

    def limit(self, now: float) -> None:
        # The router enforces the actual per-account Retry-After. This extra
        # hold only suppresses probes of higher concurrency after a reset.
        self.frozen_until = now + 900
        self.missing_sample()

    def missing_sample(self) -> None:
        # Fail closed on missing telemetry. Discard the prior observation so
        # growth needs two new healthy samples. Preserve any actual cooldown.
        self._resize(4)
        self.workers = min(self.worker_limit, 4)
        self._previous = ""

    @asynccontextmanager
    async def admit(self, *, wait: bool) -> AsyncIterator[None]:
        # Final aggregate guard across credential aliases and scenarios.
        # Hold through native auth retries but never across model fallback.
        while self._admitted >= self.slots:
            if not wait:
                raise AccountBusy
            self._changed.clear()
            await self._changed.wait()
        self._admitted += 1
        try:
            yield
        finally:
            self._admitted -= 1
            self._changed.set()

    def observe(self, run: dict, now: float) -> None:
        # Follow the logical invocation across account races, not each ticket.
        step = run["steps"][-1] if run.get("steps") else {}
        if (
            run.get("status") == "running"
            and not run.get("finished_at")
            and "codex-cli" in (step.get("waiting_providers") or [step.get("provider")])
            and step.get("result") == "running"
            and step.get("phase") == "waiting_for_session"
            and step.get("priority") != "background"
            and run.get("scenario") in {"review", "security", "self_critique", "fix_verification"}
        ):
            self._waiting.setdefault(run["id"], now - step.get("waiting_elapsed_ms", 0) / 1000)
        else:
            self._waiting.pop(run["id"], None)

    def delays(self, now: float) -> list[float]:
        return [now - started for started in self._waiting.values()]

    def start(self, now: float, wait_ms: int) -> object:
        token = object()
        self._active[token] = now
        self._waits.append((now, wait_ms / 1000))
        return token

    def finish(self, token: object, now: float, failed: bool) -> None:
        self._intervals.append((self._active.pop(token), now, failed))

    def sample(
        self, now: float, waiting: list[float], pending: int, quota: float | None, healthy: bool
    ) -> Pressure:
        since = max(self._checked, now - 60)
        elapsed = max(0.001, now - since)
        self._checked = now
        while self._intervals and self._intervals[0][1] <= now - 900:
            self._intervals.popleft()
        while self._waits and self._waits[0][0] < since:
            self._waits.popleft()
        seconds = sum(max(0, end - max(start, since)) for start, end, _ in self._intervals)
        seconds += sum(now - max(start, since) for start in self._active.values())
        ordered = sorted([*waiting, *(v for _, v in self._waits)])
        p90 = ordered[math.ceil(0.9 * len(ordered)) - 1] if ordered else 0.0
        recent = list(self._intervals)[-10:]
        errors = sum(failed for _, _, failed in recent)
        return Pressure(
            pending,
            min(1.0, seconds / (elapsed * self.slots)),
            len(waiting),
            p90,
            quota,
            healthy and errors < 3,
        )

    def update(self, pressure: Pressure, now: float) -> str:
        if not pressure.healthy or (pressure.quota is not None and pressure.quota <= 5):
            self.limit(now)
            return "guard"
        if now < self.frozen_until:
            return "cooldown"
        # Backlogged verifiers may all be in inference, with no additional
        # tickets visible until preparation gets a turn. Grow one pool per
        # decision, waiting for the next samples before filling the other.
        backlog = pressure.pending >= self.workers
        if pressure.quota is None:
            action = "unobserved"
        elif pressure.busy > 0.85 and pressure.ready and pressure.p90 > (15 if backlog else 30):
            action = "inference"
        elif (
            pressure.pending
            and not pressure.ready
            and (pressure.busy < 0.85 or (backlog and self.workers <= self.slots))
        ):
            action = "prepare"
        elif not pressure.pending and not pressure.ready and pressure.busy < 0.55:
            action = "idle"
        else:
            action = "hold"
        if self._previous != action:
            self._previous = action
            return "observe_" + action
        self._previous = ""
        if action == "inference":
            self._resize(self.slots + 2)
        elif action == "prepare":
            self.workers = min(self.worker_limit, self.workers + 2)
        elif action in {"idle", "unobserved"}:
            self.workers = min(self.worker_limit, max(4, self.workers - 2))
            self._resize(self.slots - 2)
        return action


def _resources_available(root: Path = Path("/sys/fs/cgroup")) -> bool:
    try:
        maximum = (root / "memory.max").read_text().strip()
        if maximum != "max" and int((root / "memory.current").read_text()) >= int(maximum) * 0.85:
            return False
        for line in (root / "cpu.pressure").read_text().splitlines():
            if line.startswith("some ") and any(
                float(item[6:]) > 25 for item in line.split() if item.startswith("avg60=")
            ):
                return False
    except (OSError, ValueError):
        return False
    return True


def _signals(store) -> tuple[int, float | None, bool]:
    started = time.monotonic()
    if store.db._backend == "postgres":
        from mira.ai.store import AIStore

        class Snapshot(AIStore):
            """Query the existing routing projections without initializing a second store."""

            def __init__(self, db, cursor):
                self.db = db
                self.cursor = cursor
                self.missing_route = False

            def rows(self, statement, args=()):
                self.cursor.execute(self.sql(statement), args)
                return self.cursor.fetchall()

            def _routing_info(self, credential_id):
                # Only the router can backfill a legacy projection. The
                # capacity sampler must never read the secret or assume quota.
                self.missing_route = True
                raise ValueError("Missing account projection")

        with store.transaction() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '2s'")
            reader = Snapshot(store.db, cur)
            pending, quota, healthy = _read_signals(reader)
            if reader.missing_route and quota is not None and quota > 5:
                quota = None
    else:
        pending, quota, healthy = _read_signals(store)

    # A stale sample must stop growth. Genuine host, database or quota
    # pressure still takes precedence and keeps the longer protection.
    if time.monotonic() - started >= 2 and healthy and (quota is None or quota > 5):
        raise TimeoutError("Stale capacity observations")
    return pending, quota, healthy


def _read_signals(store) -> tuple[int, float | None, bool]:
    from mira.ai.finding_queue import _active_group
    from mira.core.review_limits import job_scope

    now = time.time()
    review = store.rows(
        "SELECT COUNT(*) FROM mira_review_jobs WHERE status='pending' AND next_attempt_at<=? AND blocked_coverage_stages=0 "
        + job_scope(True),
        (now,),
    )[0][0]
    waiting = store.rows(
        "SELECT COUNT(*) FROM ai_finding_candidates c JOIN ai_finding_groups g ON g.manifest_id=c.manifest_id WHERE c.status='queued' AND c.available_at<=? AND "
        + _active_group(),
        (now,),
    )[0][0]
    healthy = True
    if store.db._backend == "postgres":
        healthy = (
            store.rows(
                "SELECT count(*)*1.0/current_setting('max_connections')::int FROM pg_stat_activity"
            )[0][0]
            < 0.8
        )
    # Only availability failures belong in the capacity circuit breaker.
    # Exhausting a search budget, a queue timer or citation checks must not
    # decrease throughput. Those outcomes remain visible and block approval.
    availability_failures = {"checkpoint_unavailable", "operation_timeout"}
    outcomes = store.rows(
        "SELECT c.finished_at,c.verdict FROM ai_finding_candidates c JOIN ai_finding_groups g ON g.manifest_id=c.manifest_id WHERE c.finished_at>=? AND "
        + _active_group(),
        (now - 1800,),
    )
    recent = [
        json.loads(data or "{}").get("technical_block") in availability_failures
        for end, data in outcomes
        if end >= now - 900
    ]
    previous = [
        json.loads(data or "{}").get("technical_block") in availability_failures
        for end, data in outcomes
        if end < now - 900
    ]
    if len(recent) >= 5 and sum(recent) / len(recent) > max(
        0.25, sum(previous) / max(len(previous), 1)
    ):
        healthy = False
    # Query the same fresh native account observations as routing. A missing
    # snapshot must not be interpreted as unlimited quota.
    ids = [c["id"] for c in store.connections() if c["provider"] == "codex-cli" and c["enabled"]]
    accounts = {
        c["account_key"]
        for group in store.routing_credentials_for(ids).values()
        for c in group
        if not c.get("paused") and c["status"] == "ready" and c["auth_mode"] == "session"
    }
    from mira.ai.session_usage import ROUTING_RESERVE_PERCENT

    review_flow = store.assignments().get("review")
    models = (
        {n["model"] for n in store.flow(review_flow)["nodes"] if n["connection_id"] in ids}
        if review_flow
        else set()
    )
    readings = []
    for model in sorted(models):
        for report in store.account_capacities(
            accounts, model, now=now, reserve_percent=ROUTING_RESERVE_PERCENT
        ).values():
            readings.append(0 if report.get("blocked_until") else report["remaining_percent"])
    quota = min(readings) if readings and None not in readings else None
    return (
        review + waiting,
        quota,
        healthy and _resources_available(),
    )


def _persist(store, snapshot: dict) -> None:
    with store.transaction(write=True) as cur:
        if store.db._backend == "postgres":
            cur.execute("SET LOCAL statement_timeout = '3s'")
        cur.execute(
            store.sql(
                "INSERT INTO ai_state(id,data) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data"
            ),
            ("review-capacity", json.dumps(snapshot)),
        )


async def supervise_capacity() -> None:
    from mira.ai.runtime import current
    from mira.platforms.github.reconciliation import github_healthy

    while True:
        await asyncio.sleep(60)
        runtime = current()
        if runtime is None or not runtime.scaling:
            continue
        controller = runtime.capacity
        stage = "read"
        started = time.monotonic()
        try:
            pending, quota, healthy = await asyncio.wait_for(
                asyncio.to_thread(_signals, runtime.store), 10
            )
            stage = "decision"
            now = time.monotonic()
            delays = controller.delays(now)
            pressure = controller.sample(now, delays, pending, quota, healthy and github_healthy())
            action = controller.update(pressure, now)
            runtime.apply_capacity()
            snapshot = dict(
                asdict(pressure),
                action=action,
                sample_ms=round(1000 * (now - started)),
                workers=controller.workers,
                slots=controller.slots,
                ts=time.time(),
            )
            logger.info("Adaptive review capacity %s", snapshot)
            stage = "publish"
            await asyncio.wait_for(asyncio.to_thread(_persist, runtime.store, snapshot), 5)
        except Exception as error:
            if stage in {"read", "publish"} and isinstance(error, TimeoutError):
                controller.missing_sample()
            else:
                controller.limit(time.monotonic())
            runtime.apply_capacity()
            logger.warning(
                "Capacity %s failed, using baseline (%s), remaining cooldown %.0fs",
                stage,
                type(error).__name__,
                max(0.0, controller.frozen_until - time.monotonic()),
            )
