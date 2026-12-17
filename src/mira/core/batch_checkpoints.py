"""Resume successful work on an immutable diff, independently of mutable PR discussion."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict
from typing import Any

from mira.exceptions import ReviewBatchHandoff
from mira.llm.utils import OUTPUT_LANGUAGE
from mira.models import FileDiff, PRInfo, ReviewComment, Severity

logger = logging.getLogger(__name__)

V4_REVISION = "v4-hybrid-1"

# Only the owning task may withdraw its batch from the drain barrier. An
# ensemble child inherits the context, but has no independent batch to yield.
_waiting: ContextVar[tuple[BatchCheckpoints, asyncio.Task | None] | None] = ContextVar(
    "waiting_review_batch", default=None
)


def waiting_batch() -> BatchCheckpoints | None:
    entry = _waiting.get()
    return entry[0] if entry and entry[1] is asyncio.current_task() else None


def mark_inference_started() -> None:
    # A started batch (including an agentic transcript) must finish and save.
    if _waiting.get() is not None:
        _waiting.set(None)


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
        continuation: tuple[int, int, int] | None = None,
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
        self._handoff_task: asyncio.Task[bool] | None = None
        self._handoff_key = ""
        self._segment = 0
        self.resuming_handoff = False
        if continuation is not None:
            job, generation, attempt = continuation
            digest = self._digest([self.policy, job, generation])
            self._handoff_key = f"{self.prefix}handoff:{digest}"
            saved_segment = previous.get(self._handoff_key, {}).get("segment")
            self.resuming_handoff = type(saved_segment) is int and saved_segment > 0
            self._segment = saved_segment if self.resuming_handoff else attempt
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._save_failed = False
        self._job_receipts = {self._handoff_key} if continuation is not None else set()

    @asynccontextmanager
    async def batch(self):
        await self._drain_if_requested()
        self._enter()
        token = _waiting.set((self, asyncio.current_task()))
        try:
            yield
        finally:
            _waiting.reset(token)
            self._leave()

    def _enter(self) -> None:
        self._active += 1
        self._idle.clear()

    def _leave(self) -> None:
        self._active -= 1
        if not self._active:
            self._idle.set()

    async def yield_turn(self) -> None:
        """Drain siblings after releasing the session, without waiting on ourselves."""
        self._leave()
        try:
            await self._drain_if_requested()
        finally:
            # Balance batch() even if cancelled. If saving failed, keep running.
            self._enter()

    async def _drain_if_requested(self) -> None:
        if self._handoff_task is not None or self._should_yield():
            await self._idle.wait()
            if self._handoff_task is None and self._should_yield():
                # Latch the decision while saving it. A PR may return to this
                # pair before the queue dispatches its next claim.
                self._handoff_task = asyncio.create_task(self.save_continuation())
            if self._handoff_task is not None and await self._handoff_task:
                raise ReviewBatchHandoff("Historical review drained its active batches")

    def _should_yield(self) -> bool:
        return bool(not self._save_failed and self._handoff_requested and self._handoff_requested())

    def turn_should_yield(self) -> bool:
        return bool(self._handoff_key and self._should_yield())

    async def recover_interrupted_attempt(self, attempt: int) -> None:
        """Recover only the plan of the worker requeued by startup recovery."""
        if (
            self.resuming_handoff
            or not self._continuation
            or type(attempt) is not int
            or attempt <= 0
        ):
            return
        if attempt != self._continuation[2] - 1:
            return
        # The plan is persisted before dispatch. Its key includes the PR, both
        # SHAs, policy, job, generation and interrupted segment. Stage keys
        # additionally include the exact batch hunk contents and ranges.
        self._segment = attempt
        plan = self.key("plan", [], continuation=True)
        if plan not in self.previous:
            self._segment = self._continuation[2]
            return
        self.resuming_handoff = True
        # A second restart must keep the same lineage, including newly saved work.
        await self.save_continuation()

    async def save_continuation(self) -> bool:
        return bool(
            self._handoff_key and await self.save(self._handoff_key, {"segment": self._segment})
        )

    @staticmethod
    def _digest(parts: list) -> str:
        return hashlib.sha256(
            json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def key(self, stage: str, files: list[FileDiff], *, continuation: bool = False) -> str:
        # Prefix already includes strategy, PR and both SHAs. Include exact
        # hunk content and ranges, even for batches that cover the same file.
        diff = [{**asdict(f), "change_type": f.change_type.value} for f in files]
        if continuation and self._continuation is not None:
            job, generation, _ = self._continuation
            parts = ["handoff-v1", self.policy, job, generation, self._segment, stage, diff]
        else:
            flow = self.flows.get(stage, {})
            parts = [
                "batch-v1",
                OUTPUT_LANGUAGE,
                self.policy,
                stage,
                self.model,
                flow.get("id"),
                flow.get("version", 0),
                diff,
            ]
        key = f"{self.prefix}{stage}:{self._digest(parts)}"
        if continuation and self._continuation is not None:
            self._job_receipts.add(key)
        return key

    async def save(self, key: str, payload: dict) -> bool:
        try:
            options = (
                {"retain_for_job": self._continuation[0]}
                if self._continuation is not None
                and key.removesuffix(":split") in self._job_receipts
                else {}
            )
            await asyncio.to_thread(self.store.save_review_checkpoint, key, payload, **options)
        except Exception:
            self._save_failed = True
            logger.warning("Could not save a successful review checkpoint", exc_info=True)
            return False
        return True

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
        self,
        key: str,
        comments: list[ReviewComment],
        *,
        failed: bool,
        reused: bool,
        generic_key: str | None = None,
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
        if not failed:
            payload = {"comments": [asdict(c) for c in comments]}
            if not reused or key not in self.previous:
                await self.save(key, payload)
            if generic_key and generic_key != key and not reused:
                await self.save(generic_key, payload)
