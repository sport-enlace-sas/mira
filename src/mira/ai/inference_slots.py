"""Cancellable cross-process admission for one of an account's inference slots."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager

from mira.ai.store import AIStore


class AccountBusy(Exception):
    """A peer owns every slot of this account."""


@contextmanager
def _lock_operations(
    store: AIStore, names: set[str]
) -> Iterator[tuple[Callable[[str], bool], Callable[[str], None]]]:
    # Use the same lock namespace and private directory as AIStore.session_lock.
    digests = {name: hashlib.sha256(name.encode()) for name in names}
    with ExitStack() as resources:
        if store.db._backend == "sqlite":
            store._private_dir()
            root = store.root / "locks"
            root.mkdir(mode=0o700, exist_ok=True)
            descriptors = {}
            for name, digest in digests.items():
                fd = os.open(
                    root / digest.hexdigest(), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
                )
                resources.callback(os.close, fd)
                descriptors[name] = fd

            def acquire(name):
                try:
                    fcntl.flock(descriptors[name], fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return True
                except BlockingIOError:
                    return False

            def release(name):
                fcntl.flock(descriptors[name], fcntl.LOCK_UN)
        else:
            from mira.db.postgres import connect

            conn = resources.enter_context(closing(connect(store.db._url)))
            conn.autocommit = True
            cursor = resources.enter_context(conn.cursor())
            keys = {
                name: int.from_bytes(d.digest()[:8], "big", signed=True)
                for name, d in digests.items()
            }

            def acquire(name):
                cursor.execute("SELECT pg_try_advisory_lock(%s)", (keys[name],))
                return bool(cursor.fetchone()[0])

            def release(name):
                cursor.execute("SELECT pg_advisory_unlock(%s)", (keys[name],))

        yield acquire, release


@asynccontextmanager
async def inference_slots(
    store: AIStore, choices: list[tuple[str, ...]], *, wait: bool
) -> AsyncIterator[int]:
    """A slot may have aliases. Reserve all its keys or give them all back."""
    names = {name for choice in choices for name in choice}
    with _lock_operations(store, names) as (acquire, release):
        delay = 0.1
        while True:
            for index, choice in enumerate(choices):
                acquired = []
                for name in choice:
                    if not acquire(name):
                        break
                    acquired.append(name)
                else:
                    yield index  # Closing the PostgreSQL session or FDs releases every lock.
                    return
                for name in reversed(acquired):
                    release(name)
            if not wait:
                raise AccountBusy
            # Recheck every slot on the same DB connection, including disconnect
            # recovery when an owning process dies without sending a notification.
            await asyncio.sleep(delay)
            delay = min(1.0, delay * 2)
