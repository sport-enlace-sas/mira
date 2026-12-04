"""Per-session round robin for PRs, with one background admission every five turns."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class ReviewTurns:
    def __init__(self) -> None:
        self.foreground: OrderedDict[str, deque[asyncio.Future]] = OrderedDict()
        self.background: OrderedDict[str, deque[asyncio.Future]] = OrderedDict()
        self.owner: asyncio.Future | None = None
        self.turn = 0
        self.last: dict[bool, str] = {}

    def _grant(self) -> None:
        if self.owner is not None:
            return
        while self.foreground or self.background:
            background = bool(self.background and (not self.foreground or (self.turn + 1) % 5 == 0))
            lane = self.background if background else self.foreground
            if len(lane) > 1 and next(iter(lane)) == self.last.get(background):
                lane.move_to_end(next(iter(lane)))
            pr, waiting = lane.popitem(last=False)
            ticket = waiting.popleft()
            if waiting:
                lane[pr] = waiting
            if ticket.cancelled():
                continue
            self.owner = ticket
            self.last[background] = pr
            self.turn += 1
            ticket.set_result(None)
            return

    @asynccontextmanager
    async def acquire(self, pr: str, *, background: bool) -> AsyncIterator[None]:
        lane = self.background if background else self.foreground
        ticket = asyncio.get_running_loop().create_future()
        lane.setdefault(pr, deque()).append(ticket)
        self._grant()
        try:
            await ticket
            yield
        finally:
            if self.owner is ticket:
                self.owner = None
            elif ticket in lane.get(pr, ()):
                lane[pr].remove(ticket)
                if not lane[pr]:
                    del lane[pr]
            self._grant()
