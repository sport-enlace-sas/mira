"""One credential, PR round robin and an elapsed-time budget for deferred work."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import NamedTuple

from mira.ai.inference_slots import AccountBusy
from mira.config import CODEX_CAPACITIES
from mira.core.review_limits import current_first, dynamic_scaling

# 15 seconds for background per 85 foreground seconds under contention.
# Calls are non-preemptible. Charge the full duration before granting again.
_BACKGROUND_RATIO = 15 / 85
_MIN_CREDIT = 15
_MAX_WAIT = 600


class _Grant(NamedTuple):
    slot: int
    started: float
    background: bool
    pr: str
    verification: bool


class ReviewTurns:
    def __init__(self, clock: Callable[[], float] = time.monotonic, *, capacity: int = 1) -> None:
        if capacity not in CODEX_CAPACITIES:
            raise ValueError(f"Expected inference capacity in {CODEX_CAPACITIES}")
        self.capacity = capacity
        self.foreground: OrderedDict[str, deque[asyncio.Future]] = OrderedDict()
        self._verification: OrderedDict[str, deque[asyncio.Future]] = OrderedDict()
        self.background: OrderedDict[str, deque[asyncio.Future]] = OrderedDict()
        self._active: dict[asyncio.Future, _Grant] = {}
        self.turn = 0
        self._last_pr: dict[tuple[bool, bool], str] = {}
        self._last_verification = False
        self._verified_prs: OrderedDict[str, None] = OrderedDict()
        self._clock = clock
        self._queued: dict[asyncio.Future, float] = {}
        self._ranks: dict[asyncio.Future, int] = {}
        self._learning: set[asyncio.Future] = set()
        # Admit a bounded number of requests for each PR and phase. Other chunks
        # wait here, outside the broker, so another PR can take its next turn.
        self._admission: dict[tuple[str, bool, str, int], asyncio.Semaphore] = {}
        self._users: dict[tuple[str, bool, str, int], int] = {}
        self._credit = 0.0
        self._last_background = False

    def resize(self, capacity: int) -> None:
        if capacity not in CODEX_CAPACITIES:
            raise ValueError("Unsupported inference capacity")
        self.capacity = capacity
        self._grant()

    @property
    def owner(self) -> asyncio.Future | None:
        return next(iter(self._active), None)

    def owned_only_by(self, pr: str) -> bool:
        return bool(self._active) and all(entry.pr == pr for entry in self._active.values())

    def _verification_due(self) -> bool:
        """Split competing live work without leaving an idle slot reserved."""
        if not self._verification:
            return False
        if not self.foreground:
            return True
        # Balance all occupied live slots. Alternate when the lanes are tied.
        live = [entry for entry in self._active.values() if not entry.background]
        verifying = sum(entry.verification for entry in live)
        reviewing = len(live) - verifying
        if reviewing != verifying:
            return reviewing > verifying
        return not self._last_verification

    def _learning_turn(self, now: float) -> str | None:
        """Lend one parallel slot without delaying a PR's first live turn."""
        if (
            not self._learning
            or not self._active
            or any(entry.background for entry in self._active.values())
            or not dynamic_scaling()
        ):
            return None
        served = {(entry.pr, entry.verification) for entry in self._active.values()}
        if any((pr, False) not in served for pr in self.foreground) or any(
            (pr, True) not in served for pr in self._verification
        ):
            return None
        # An idle slot is available immediately. Under contention, wait for
        # both age and earned credit before displacing another parallel batch.
        oldest = min(
            (pr for pr, queue in self.background.items() if queue[0] in self._learning),
            key=lambda pr: self._queued[self.background[pr][0]],
            default=None,
        )
        if oldest is not None and (self.foreground or self._verification):
            age = now - self._queued[self.background[oldest][0]]
            if self._last_background or self._credit < _MIN_CREDIT or age < _MAX_WAIT:
                return None
        return oldest

    def _grant(self) -> None:
        prioritize_live = current_first()
        while len(self._active) < self.capacity and (
            self.foreground or self._verification or self.background
        ):
            live = bool(self.foreground or self._verification)
            now = self._clock()
            learning = self._learning_turn(now) if prioritize_live else None
            # A foreground batch may own a slot or be waking at its phase gate
            # without a ready ticket. Leave spare capacity for the live PR.
            if (
                not live
                and learning is None
                and prioritize_live
                and (
                    any(not entry.background for entry in self._active.values())
                    or any(not key[1] for key in self._users)
                )
            ):
                return
            # Age is a guard for the next available turn, never a promise to
            # interrupt a running CLI. Keep alternating when both lanes are old.
            oldest = min((self._queued[q[0]] for q in self.background.values()), default=now)
            background = bool(
                self.background
                and (
                    learning is not None
                    or not live
                    or (
                        not prioritize_live
                        and (not self._verification or self._last_verification)
                        and not self._last_background
                        and not any(entry.background for entry in self._active.values())
                        and (self._credit >= _MIN_CREDIT or now - oldest >= _MAX_WAIT)
                    )
                )
            )
            verification = not background and self._verification_due()
            lane = self._lane(background, verification)
            if len(lane) > 1 and next(iter(lane)) == self._last_pr.get((background, verification)):
                lane.move_to_end(next(iter(lane)))
            if learning is not None:
                pr = learning
            elif background:
                # Round robin breaks ties. Age overrides the class of work.
                ranks = self._queued if now - oldest >= _MAX_WAIT else self._ranks
                pr = min(lane, key=lambda key: ranks[lane[key][0]])
            elif verification:
                # A PR running its technical review still needs its first
                # verification. Once admitted, rotate by PR, aging old tickets.
                oldest_pr = min(lane, key=lambda key: self._queued[lane[key][0]])
                live_verifiers = {entry.pr for entry in self._active.values() if entry.verification}
                pr = next(
                    (key for key in lane if key not in self._verified_prs),
                    next((key for key in lane if key not in live_verifiers), next(iter(lane))),
                )
                if now - self._queued[lane[oldest_pr][0]] >= _MAX_WAIT:
                    pr = oldest_pr
            else:
                active_prs = {entry.pr for entry in self._active.values()}
                pr = next((key for key in lane if key not in active_prs), next(iter(lane)))
            waiting = lane.pop(pr)
            ticket = waiting.popleft()
            if waiting:
                lane[pr] = waiting
            self._queued.pop(ticket, None)
            self._ranks.pop(ticket, None)
            if ticket.cancelled():
                continue
            if verification:
                self._verified_prs[pr] = None
                self._verified_prs.move_to_end(pr)
                if len(self._verified_prs) > 512:
                    self._verified_prs.popitem(last=False)
            occupied = {entry.slot for entry in self._active.values()}
            slot = next(i for i in range(1, self.capacity + 1) if i not in occupied)
            self._active[ticket] = _Grant(slot, now, background, pr, verification)
            self._last_background = background
            if not background:
                self._last_verification = verification
            self._last_pr[background, verification] = pr
            self.turn += 1
            ticket.set_result(slot)
        # An idle session carries no credit or debt into the next busy period.
        if not self._active:
            self._credit = 0.0
            self._last_verification = False

    def _lane(
        self, background: bool, verification: bool
    ) -> OrderedDict[str, deque[asyncio.Future]]:
        if background:
            return self.background
        return self._verification if verification else self.foreground

    @asynccontextmanager
    async def acquire(
        self,
        pr: str,
        *,
        background: bool,
        rank: int = 0,
        phase: str = "",
        verification: bool = False,
        parallel_batches: bool = False,
        wait: bool = True,
    ) -> AsyncIterator[int]:
        if phase not in {"security", "review"}:
            async with self._ticket(
                pr, background, verification, rank, wait, learning=phase == "learning"
            ) as slot:
                yield slot
            return
        limit = self.capacity if parallel_batches and not background else 1
        key = (pr, background, phase, limit)
        gate = self._admission.setdefault(key, asyncio.Semaphore(limit))
        self._users[key] = self._users.get(key, 0) + 1
        try:
            if not wait and gate.locked():
                raise AccountBusy
            async with gate, self._ticket(pr, background, verification, rank, wait) as slot:
                yield slot
        finally:
            self._users[key] -= 1
            if not self._users[key]:
                del self._users[key], self._admission[key]
            if self.background:
                # The last live gate may have released or been cancelled.
                self._grant()

    @asynccontextmanager
    async def _ticket(
        self,
        pr: str,
        background: bool,
        verification: bool,
        rank: int,
        wait: bool,
        *,
        learning: bool = False,
    ) -> AsyncIterator[int]:
        lane = self._lane(background, verification)
        ticket = asyncio.get_running_loop().create_future()
        self._queued[ticket] = self._clock()
        self._ranks[ticket] = rank
        if background and learning:
            self._learning.add(ticket)
        lane.setdefault(pr, deque()).append(ticket)
        self._grant()
        try:
            if not wait and not ticket.done():
                raise AccountBusy
            slot = await ticket
            yield slot
        finally:
            active = self._active.pop(ticket, None)
            if active is not None:
                elapsed = max(0.0, self._clock() - active.started)
                # A long background call consumes future credit. A long
                # foreground call cannot bank an unlimited burst of reports.
                delta = -elapsed if background else elapsed * _BACKGROUND_RATIO
                self._credit = min(60.0, self._credit + delta)
            elif ticket in lane.get(pr, ()):
                lane[pr].remove(ticket)
                if not lane[pr]:
                    del lane[pr]
            self._queued.pop(ticket, None)
            self._ranks.pop(ticket, None)
            self._learning.discard(ticket)
            self._grant()
