"""Ready-to-GitHub timings are separate from approval and narrative delivery."""

from __future__ import annotations

import asyncio
import json
import logging
import time

from mira.core.review_limits import dynamic_scaling

logger = logging.getLogger(__name__)


def target_seconds(files: int) -> int | None:
    for upper, minutes in ((10, 10), (50, 30), (150, 60)):
        if 0 < files <= upper:
            return minutes * 60
    return None


def service_window(metrics: dict, receipt: dict | None, *, now: float) -> dict:
    start = metrics["ready_at"]
    target = target_seconds(metrics["eligible_files"])
    end = receipt["at"] if receipt else now
    elapsed = max(0, round((end - start) * 1000))
    if receipt and not receipt["complete"]:
        state = "blocked"
    elif target is None:
        state = "tracking"
    elif elapsed > target * 1000:
        state = "late" if receipt else "overdue"
    else:
        state = "on_time" if receipt else "pending"
    return {"state": state, "target_seconds": target, "elapsed_ms": elapsed, "publication": receipt}


async def record_publication(
    store, manifest: dict, check_id: int, conclusion: str, *, checks_complete: bool = True
) -> None:
    if not dynamic_scaling() or not manifest.get("id"):
        return
    queue = manifest.get("finding_queue") or {}
    if queue.get("threads_pending"):
        # The thread outbox increments generation and republishes on settlement.
        return
    counts = manifest["counts"]
    complete = bool(
        checks_complete
        and conclusion in {"success", "neutral"}
        and manifest.get("complete")
        and counts.get("reviewed")
        and not counts.get("pending")
        and not counts.get("failed")
        and not manifest.get("verification_pending")
        and not manifest.get("related_pending")
        and not queue.get("technical_blocks")
    )
    receipt = {
        "at": time.time(),
        "check_id": check_id,
        "conclusion": conclusion,
        "complete": complete,
        "head": manifest["head_sha"],
        "base": manifest["base_sha"],
    }
    try:
        # Refreshing a narrative or redelivering the same result cannot rewrite the clock.
        await asyncio.wait_for(
            asyncio.to_thread(
                store.execute,
                "INSERT INTO ai_state(id,data) VALUES(?,?) ON CONFLICT(id) DO NOTHING",
                ("review-delivery:" + manifest["id"], json.dumps(receipt)),
            ),
            3,
        )
    except Exception as exc:
        logger.warning(
            "Delivery measurement unavailable for %s (%s)", manifest["id"], type(exc).__name__
        )
