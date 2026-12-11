"""Resume successful work on an immutable diff, independently of mutable PR discussion."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any

from mira.exceptions import ReviewBatchHandoff
from mira.llm.utils import OUTPUT_LANGUAGE
from mira.models import FileDiff, PRInfo, ReviewComment, Severity

logger = logging.getLogger(__name__)

V4_REVISION = "v4-hybrid-1"


def checkpoint_prefix(
    strategy: str, pr: PRInfo, installation_id: int, *, revision: str = V4_REVISION
) -> str:
    namespace = f"v4:{revision}:{pr.platform}:{installation_id}" if strategy == "v4" else strategy
    return f"{namespace}:{pr.owner}/{pr.repo}:{pr.number}:{pr.base_sha}:{pr.head_sha}:"


class BatchCheckpoints:
    def __init__(
        self,
        store: Any,
        prefix: str,
        policy: str,
        model: str,
        flows: dict,
        previous: dict,
        *,
        handoff_requested: Callable[[], bool] | None = None,
        continuation: tuple[int, int] | None = None,
    ) -> None:
        self.store = store
        self.prefix = prefix
        self.policy = policy
        self.model = model
        self.flows = flows if isinstance(flows, dict) else {}
        self.previous = previous
        self.passes: list[dict] = []
        self._handoff_requested = handoff_requested
        self._continuation = continuation
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._save_failed = False

    @asynccontextmanager
    async def batch(self):
        if self._should_yield():
            await self._idle.wait()
            # An active batch may have failed to persist its receipt. In that
            # case finish on this worker so its in-memory result is retained.
            if self._should_yield():
                raise ReviewBatchHandoff("Historical review drained its active batches")
        self._active += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    def _should_yield(self) -> bool:
        return bool(not self._save_failed and self._handoff_requested and self._handoff_requested())

    def continuation_key(self, key: str, *, context: list | None = None) -> str:
        """A receipt for the same audit only, independent of live PR discussion."""
        if self._continuation is None:
            return key
        digest = hashlib.sha256(
            json.dumps([key, self._continuation, context], sort_keys=True).encode()
        ).hexdigest()
        stage = key.rsplit(":", 2)[1]
        return f"{self.prefix}{stage}:{digest}"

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
            self._save_failed = True
            logger.warning("Could not save a successful review checkpoint", exc_info=True)

    def transfer_key(
        self, key: str, messages: list[dict], merge_base: str, *, parameters: dict | None = None
    ) -> str:
        """Share only a pure review call within one PR, strategy and comparison base.

        The SHA-bound key already hashes the exact blocks, file paths, policy
        and flow revision. Include the actual serialized prompt as well: changes
        to rules, discussion, history, surrounding code or consumer inputs miss.
        """
        scope, base, head, _ = self.prefix.rsplit(":", 3)
        if not all(re.fullmatch("[0-9a-f]{40}", ref) for ref in (base, head, merge_base)):
            return ""
        inputs = [key.removeprefix(self.prefix), messages, self.flows.get("review")]
        if parameters is not None:
            inputs.append(parameters)
        digest = hashlib.sha256(
            json.dumps(
                inputs,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return f"evidence-v1:{scope}:{base}:{merge_base}:{digest}"

    def original_model(self, runs: dict, *, job_id: int, group: str, batch: int) -> dict:
        """Read attribution from this batch's actual successful call, including fallbacks."""
        flow = self.flows.get("review") or {}
        for run in reversed(runs.values()):
            if not (
                run.get("mode") == "real"
                and run.get("scenario") == "review"
                and run.get("status") == "success"
                and str(run.get("job_id")) == str(job_id)
                and run.get("review_group") == group
                and run.get("review_batch") == batch
                and run.get("flow_id") == flow.get("id")
                and run.get("flow_version") == flow.get("version")
            ):
                continue
            for step in run["steps"]:
                if step.get("result") == "success":
                    origin = {
                        "source_run_id": run["id"],
                        "source_provider": step.get("provider"),
                        "source_model": step.get("model"),
                        "source_node_id": step.get("node_id"),
                    }
                    if self.has_original_model(origin):
                        return origin
        return {}

    def has_original_model(self, row: dict) -> bool:
        flow = self.flows.get("review") or {}
        return bool(
            flow.get("id")
            and flow.get("version")
            and all(
                isinstance(row.get(key), str) and row[key]
                for key in ("source_run_id", "source_provider", "source_model", "source_node_id")
            )
            and any(
                node.get("id") == row["source_node_id"] and node.get("model") == row["source_model"]
                for node in flow.get("nodes", ())
            )
        )

    def proven_result(self, row: dict, key: str) -> bool:
        return bool(
            isinstance(row, dict)
            and key
            and row.get("input_digest") == key.rsplit(":", 1)[-1]
            and isinstance(row.get("source_sha"), str)
            and re.fullmatch("[0-9a-f]{40}", row["source_sha"])
            and type(row.get("source_job")) is int
            and row["source_job"] > 0
            and self.has_original_model(row)
        )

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
