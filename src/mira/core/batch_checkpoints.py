"""Resume successful work on an immutable diff, independently of mutable PR discussion."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import asdict
from typing import Any

from mira.models import FileDiff, ReviewComment, Severity

logger = logging.getLogger(__name__)


class BatchCheckpoints:
    def __init__(
        self, store: Any, prefix: str, policy: str, model: str, flows: dict, previous: dict
    ) -> None:
        self.store = store
        self.prefix = prefix
        self.policy = policy
        self.model = model
        self.flows = flows if isinstance(flows, dict) else {}
        self.previous = previous
        self.passes: list[dict] = []

    def key(self, stage: str, files: list[FileDiff]) -> str:
        # Prefix already includes arm, PR and both SHAs. Include exact hunk
        # content and ranges, even when two batches cover the same file.
        flow = self.flows.get(stage, {})
        parts = [
            "batch-v1",
            self.policy,
            stage,
            self.model,
            flow.get("id"),
            flow.get("version", 0),
            [{**asdict(f), "change_type": f.change_type.value} for f in files],
        ]
        return (
            self.prefix
            + stage
            + ":"
            + hashlib.sha256(
                json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
        )

    async def save(self, key: str, payload: dict) -> None:
        try:
            await asyncio.to_thread(self.store.save_review_checkpoint, key, payload)
        except Exception:
            logger.warning("Could not save a successful review checkpoint", exc_info=True)

    def comments(self, key: str) -> list[ReviewComment] | None:
        if key not in self.previous:
            return None
        try:
            return [
                ReviewComment(**{**comment, "severity": Severity(comment["severity"])})
                for comment in self.previous[key]["comments"]
            ]
        except (KeyError, TypeError, ValueError):
            logger.warning("Invalid cached batch, reviewing again")
            return None

    async def record_pass(
        self, key: str, comments: list[ReviewComment], *, failed: bool, reused: bool
    ) -> None:
        stage, digest = key.rsplit(":", 2)[1:]
        self.passes.append(
            {
                "stage": stage,
                "batch_digest": digest,
                "reused": reused,
                "status": "failed" if failed else "reviewed",
            }
        )
        if not failed and not reused:
            await self.save(key, {"comments": [asdict(c) for c in comments]})
