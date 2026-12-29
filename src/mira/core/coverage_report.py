"""Immutable inventories accompanying exact-SHA reviews."""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4

if TYPE_CHECKING:
    from mira.ai.audit import ReviewTrace
    from mira.models import PRInfo


COVERAGE_STATES = ("reviewed", "ignored", "pending", "failed")


def _dashboard_origin() -> str:
    configured = os.environ.get("MIRA_PUBLIC_ORIGIN", "").strip()
    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
    origin = configured or (f"https://{railway_domain}" if railway_domain else "")
    try:
        url = urlsplit(origin)
        if (
            url.scheme in {"http", "https"}
            and url.hostname
            and not url.username
            and not url.password
            and url.path in {"", "/"}
            and not url.query
            and not url.fragment
        ):
            return f"{url.scheme}://{url.netloc}"
    except ValueError:
        pass
    return ""


def build_coverage_manifest(pr: PRInfo, payload: dict, *, job_id: int | None = None) -> dict:
    files: list[dict] = []
    counts = dict.fromkeys(COVERAGE_STATES, 0)
    paths: set[str] = set()
    inventory_complete = bool(payload.get("inventory_complete", True))
    for entry in payload.get("files", []):
        path = entry["path"]
        if path in paths:
            # Duplicates invalidate coverage. Keep a single inventory row for its path.
            inventory_complete = False
            continue
        paths.add(path)
        status = entry["status"] if entry["status"] in counts else "pending"
        reason = " ".join(str(entry.get("reason") or "").split()[:5])
        if status == "ignored" and not reason:
            status = "pending"
            reason = "Exclusion reason pending"
        files.append(
            {
                "path": path,
                "status": status,
                "reason": reason,
                "flow": entry.get("flow"),
                "previous_path": entry.get("previous_path"),
            }
        )
        counts[status] += 1
    related_context = []
    for item in payload.get("related_context", []):
        if not item.get("repository"):
            continue
        if item.get("kind") == "pending":
            related_context.append(
                {
                    "repository": item["repository"],
                    "sha": item.get("sha", ""),
                    "path": "",
                    "kind": "pending",
                }
            )
        elif item.get("sha") and item.get("path"):
            reference = {key: item[key] for key in ("repository", "sha", "path")}
            if item.get("kind") in {"consumer", "test"}:
                reference["kind"] = item["kind"]
            if isinstance(item.get("symbol"), str) and item["symbol"]:
                reference["symbol"] = item["symbol"]
            if type(item.get("line")) is int and item["line"] > 0:
                reference["line"] = item["line"]
            related_context.append(reference)
    related_pending = sum(item.get("kind") == "pending" for item in related_context)
    report_id = uuid4().hex
    origin = _dashboard_origin()
    return {
        "id": report_id,
        "created_at": time.time(),
        "platform": pr.platform,
        "repository": f"{pr.owner}/{pr.repo}",
        "pr_number": pr.number,
        "job_id": job_id,
        "base_sha": pr.base_sha,
        "head_sha": pr.head_sha,
        "merge_base_sha": payload.get("merge_base_sha") or payload.get("merge_base"),
        "policy_digest": payload.get("policy_digest"),
        "policy_source": payload.get("policy_source"),
        "inventory_complete": inventory_complete,
        "complete": inventory_complete
        and not (counts["pending"] or counts["failed"] or related_pending),
        "counts": counts,
        "files": sorted(files, key=lambda row: row["path"]),
        "groups": payload.get("groups") or [],
        "pass_batches": payload.get("pass_batches") or [],
        **(
            {
                "review_version": payload["review_version"],
                "recoveries": payload.get("recoveries") or [],
            }
            if payload.get("review_version") in {"v3", "v4"}
            else ({"recoveries": payload["recoveries"]} if payload.get("recoveries") else {})
        ),
        "strategy_revision": payload.get("strategy_revision"),
        **(
            {"audit_generation": payload.get("audit_generation", 0)}
            if payload.get("review_version") == "v4"
            else {}
        ),
        "estimate": payload.get("estimate"),
        "metrics": payload.get("metrics"),
        "related_context": related_context,
        "related_pending": related_pending,
        "verification_pending": bool(payload.get("verification_pending")),
        "finding_verification": payload.get("finding_verification"),
        "findings": payload.get("findings", []),
        "url": f"{origin}/advisory-jobs/coverage/{report_id}" if origin else "",
    }


def _measurement(steps: list[dict]) -> dict:
    attempts = [step for step in steps if step.get("result") != "skipped"]
    usage = [step["usage"] for step in attempts if step.get("usage")]
    return {
        "models": sorted(
            {
                f"{step['provider']} / {step['model']}"
                for step in attempts
                if step.get("provider") and step.get("model")
            }
        ),
        "calls": len(attempts),
        "cache_measured_calls": sum("cached_input_tokens" in item for item in usage),
        "cached_input_tokens": sum(item.get("cached_input_tokens", 0) for item in usage)
        if any("cached_input_tokens" in item for item in usage)
        else None,
        "estimated_request_tokens": sum(step.get("input_tokens_estimated", 0) for step in attempts),
        "turn_wait_ms": sum(step.get("turn_wait_ms", 0) for step in attempts),
        "calls_with_usage": len(usage),
        "input_tokens": sum(item.get("prompt_tokens", 0) for item in usage) if usage else None,
        "output_tokens": sum(item.get("completion_tokens", 0) for item in usage) if usage else None,
        **{
            key: sum(step[key] for step in attempts if step.get(key) is not None)
            if any(step.get(key) is not None for step in attempts)
            else None
            for key in ("session_wait_ms", "inference_ms")
        },
    }


def _attach_trace(report: dict, trace: ReviewTrace) -> None:
    steps_by_batch: dict[int, list[dict]] = {}
    steps = []
    for run in trace.runs.values():
        run_steps = run["steps"]
        steps.extend(run_steps)
        if "review_batch" in run:
            steps_by_batch.setdefault(run["review_batch"], []).extend(run_steps)
    for field in ("groups", "recoveries"):
        if field in report:
            report[field] = [
                {**group, **_measurement(steps_by_batch.get(group.get("id"), []))}
                for group in report[field]
            ]
    report["metrics"] = {
        **(report["metrics"] or {}),
        **_measurement(steps),
        "attempt_id": trace.id,
        "attempt": trace.attempt,
        "worker": trace.worker,
        "analysis_duration_ms": max(0, round((time.monotonic() - trace.started_monotonic) * 1000)),
    }


async def persist_coverage_manifest(
    pr: PRInfo, payload: dict, *, job_id: int | None = None, trace: ReviewTrace | None = None
) -> dict:
    return await save_coverage_manifest(
        build_coverage_manifest(pr, payload, job_id=job_id), trace=trace
    )


async def save_coverage_manifest(
    report: dict,
    *,
    trace: ReviewTrace | None = None,
    candidates: dict | None = None,
    verification_context: dict | None = None,
) -> dict:
    """Save the immutable inventory with the technical assessment of that same inventory."""
    from mira.ai.api import get_store
    from mira.dashboard.api import _app_db

    store = get_store(_app_db)
    if trace is not None:
        _attach_trace(report, trace)
        queue = await asyncio.to_thread(
            store.rows,
            "SELECT next_attempt_at,created_at,version_time FROM mira_review_jobs WHERE id=?",
            (trace.job_id,),
        )
        if queue and len(queue[0]) == 3:
            _, enqueued, version = queue[0]
            counts = report["counts"]
            report["metrics"].update(
                ready_at=min(version or enqueued, enqueued),
                enqueued_at=enqueued,
                eligible_files=sum(counts[k] for k in ("reviewed", "pending", "failed")),
                ready_source="github_updated_at" if version and version <= enqueued else "queue",
            )
        if queue and 0 < float(queue[0][0]) <= trace.started_at:
            report["metrics"]["observed_queue_ms"] = round(
                (trace.started_at - float(queue[0][0])) * 1000
            )
    if candidates is not None and verification_context is not None:
        import hashlib
        import json

        # Retries of the same work must converge, even across a process restart.
        # A fresh set of claims, evidence policy or independent technical outcome
        # needs its own audit record even if a manual re-audit reused the job ID.
        identity = [
            report["job_id"],
            report["repository"],
            report["pr_number"],
            report["base_sha"],
            report["head_sha"],
            report["policy_digest"],
            verification_context["scope"],
            verification_context["baseline"],
            sorted(candidates),
            report["finding_verification"].get("prior_findings", []),
            report["counts"],
        ]
        if verification_context.get("delivery_mode") == "consolidated":
            context_digest = hashlib.sha256(
                json.dumps(
                    {
                        key: [row.get("evidence_request"), row.get("thread_history")]
                        for key, row in candidates.items()
                        if row.get("evidence_request") or row.get("thread_history")
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            identity.extend(["consolidated", report.get("promotion_review"), context_digest])
        if report.get("review_version") == "v4":
            identity.extend(["v4", report["strategy_revision"], report["audit_generation"]])
        report_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:32]
        report["id"] = report_id
        if report["url"]:
            report["url"] = report["url"].rsplit("/", 1)[0] + "/" + report_id
        report["finding_queue"] = {
            "counts": {
                "queued": len(candidates),
                "running": 0,
                "confirmed": 0,
                "rejected": 0,
                "inconclusive": 0,
            }
        }
        await asyncio.to_thread(
            store.enqueue_finding_verifications, report, verification_context, candidates
        )
    else:
        await asyncio.to_thread(store.save_review_coverage, report)
    return report
