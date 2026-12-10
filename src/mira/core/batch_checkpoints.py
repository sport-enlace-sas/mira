"""Resume successful work on an immutable diff, independently of mutable PR discussion."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import asdict
from typing import Any

from mira.llm.utils import OUTPUT_LANGUAGE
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
            OUTPUT_LANGUAGE,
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

    def transfer_key(self, key: str, messages: list[dict], merge_base: str) -> str:
        """Share only a pure review call within one PR, strategy and comparison base.

        The SHA-bound key already hashes the exact blocks, file paths, policy
        and flow revision. Include the actual serialized prompt as well: changes
        to rules, discussion, history, surrounding code or consumer inputs miss.
        """
        scope, base, head, _ = self.prefix.rsplit(":", 3)
        if not all(re.fullmatch("[0-9a-f]{40}", ref) for ref in (base, head, merge_base)):
            return ""
        digest = hashlib.sha256(
            json.dumps(
                [key.removeprefix(self.prefix), messages, self.flows.get("review")],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return f"evidence-v1:{scope}:{base}:{merge_base}:{digest}"

    async def transferred(self, key: str, head: str) -> dict | None:
        if not key:
            return None
        try:
            row = await asyncio.to_thread(self.store.get_review_checkpoint, key)
            if (
                isinstance(row, dict)
                and row.get("source_sha") != head
                and re.fullmatch("[0-9a-f]{40}", row.get("source_sha", ""))
                and row.get("input_digest") == key.rsplit(":", 1)[1]
                and isinstance(row.get("comments"), list)
                and isinstance(row.get("key_issues"), list)
                and isinstance(row.get("summary"), str)
            ):
                return row
        except Exception:
            logger.warning("Shared review checkpoint unavailable; reviewing from source")
        return None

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
