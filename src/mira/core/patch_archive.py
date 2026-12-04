"""Private, immutable patch data consumed in Git file sections."""

from __future__ import annotations

import asyncio
import fcntl
import gzip
import hashlib
import os
import re
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ArchivedPatch:
    path: Path
    size: int

    def __len__(self) -> int:
        return self.size

    def lines(self) -> Iterator[str]:
        with gzip.open(self.path, "rt", encoding="utf-8", errors="replace", newline="") as stream:
            yield from stream

    def sections(self) -> Iterator[str]:
        chunk: list[str] = []
        for line in self.lines():
            if line.startswith("diff --git ") and chunk:
                yield "".join(chunk)
                chunk.clear()
            chunk.append(line)
        if chunk:
            yield "".join(chunk)


@asynccontextmanager
async def archive_lock(path: Path):
    with path.open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.1)
        yield


async def pin_consumer_head(pr, owner: str, repo: str, resolve) -> str:
    key = hashlib.sha256(
        f"{pr.owner}/{pr.repo}:{pr.base_sha}:{pr.head_sha}:{owner}/{repo}".casefold().encode()
    ).hexdigest()
    root = (
        Path(os.environ.get("MIRA_INDEX_DIR", "./data/indexes"))
        / "_review_snapshots"
        / "consumers"
        / key[:2]
    )
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    record = root / key
    async with archive_lock(root / (key + ".lock")):
        if record.exists():
            sha = record.read_text(encoding="ascii")
        else:
            sha = await resolve(owner, repo)
            if isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha):
                temp = root / (key + ".tmp")
                temp.write_text(sha, encoding="ascii")
                temp.replace(record)
        if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("Invalid pinned consumer revision")
        return sha
