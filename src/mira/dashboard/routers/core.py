"""Dashboard core routes"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from statistics import median
from types import SimpleNamespace

from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from mira.core.live_trial import configured_trial, job_arms
from mira.core.trial_metrics import assessment_rows, attribute_feedback, quality
from mira.dashboard import api as _api
from mira.dashboard.api import (
    ActivityEventModel,
    ActivityResponse,
    CostEstimate,
    IndexStatusModel,
    OrgStatsModel,
    ReviewAuditActiveStage,
    ReviewAuditModelSummary,
    ReviewAuditSummary,
    ReviewAuditTotals,
    ReviewJobModel,
    ReviewStatsModel,
    TimeSeriesPoint,
    _open_relationships,
    _period_to_since,
    logger,
    router,
)
from mira.dashboard.db import ReviewJobStatus
from mira.index.store import IndexStore


@router.get("/api/version")
def get_version() -> dict[str, str]:
    """Return the running Mira version and the bot's @mention handle. The
    dashboard renders the version next to the logo, and uses bot_name so help
    text shows the real handle instead of a hardcoded placeholder. bot_name is
    persisted by `mira serve` (env override, else the App's auto-detected slug);
    falls back to "miracodeai" before the server has recorded it."""
    from mira import __version__

    return {
        "version": __version__,
        "bot_name": _api._app_db.get_setting("bot_name") or "miracodeai",
    }


@router.get("/api/indexing/status", response_model=list[IndexStatusModel])
def get_indexing_status() -> list[IndexStatusModel]:
    """Get current indexing status for all repos."""
    from mira.index.status import tracker

    return [
        IndexStatusModel(
            repo=j.repo,
            status=j.status,
            files_total=j.files_total,
            files_done=j.files_done,
            started_at=j.started_at,
            finished_at=j.finished_at,
            error=j.error,
        )
        for j in tracker.get_all()
    ]


@router.get("/api/indexing/estimate", response_model=CostEstimate)
def estimate_cost() -> CostEstimate:
    """Estimate the cost of indexing all pending repos with the current model."""
    from mira.config import load_config
    from mira.dashboard.models_config import (
        estimate_indexing_cost,
        get_indexing_model,
    )

    config = load_config()
    model = get_indexing_model(config.llm, _api._app_db.get_setting("indexing_model"))

    # Sum file counts across all pending repos
    total_files = sum(
        r.file_count_estimate for r in _api._app_db.list_repos() if r.status == "pending"
    )

    est = estimate_indexing_cost(total_files, model)
    return CostEstimate(
        estimated_usd=est["estimated_usd"],
        input_tokens=est["input_tokens"],
        output_tokens=est["output_tokens"],
        model=model,
        file_count=total_files,
    )


@router.get("/api/events")
async def events_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream for real-time dashboard updates."""
    from mira.dashboard.events import bus, format_sse

    async def generate():
        q = await bus.subscribe()
        try:
            # Send a heartbeat immediately
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield format_sse(event)
                except TimeoutError:
                    # Heartbeat to keep connection alive
                    yield ": heartbeat\n\n"
        finally:
            await bus.unsubscribe(q)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/activity", response_model=ActivityResponse)
def list_activity(limit: int = 200, repo: str = "", q: str = "") -> ActivityResponse:
    """Org-wide feed of review events across all repos.

    Flattens per-repo review_events into a single list sorted by created_at
    (newest first), attaching owner/repo to each. Supports an optional repo
    filter ("owner/repo") and a case-insensitive search `q` matched across the
    PR title, PR number, repo slug, and categories (multi-word queries AND).
    Search scans history until 500 matches per repo; an empty search keeps
    the recent-500 feed. Matching timestamp ties use ascending event IDs.
    """
    terms = [t for t in q.lower().split() if t]

    repos = _api._app_db.list_repos()
    repo_slugs = sorted(f"{r.owner}/{r.repo}" for r in repos)

    events: list[ActivityEventModel] = []
    for repo_record in repos:
        slug = f"{repo_record.owner}/{repo_record.repo}"
        if repo and slug != repo:
            continue
        try:
            store = IndexStore.open(
                repo_record.owner, repo_record.repo, platform=repo_record.platform
            )
            try:
                source = (
                    store.iter_review_events()
                    if terms
                    else nullcontext(store.list_review_events(limit=500))
                )
                with source as review_events:
                    matched = 0
                    for e in review_events:
                        if terms:
                            haystack = f"{e.pr_title} #{e.pr_number} {slug} {e.categories}".lower()
                            if not all(t in haystack for t in terms):
                                continue
                        events.append(
                            ActivityEventModel(
                                id=e.id,
                                pr_number=e.pr_number,
                                pr_title=e.pr_title,
                                pr_url=e.pr_url,
                                comments_posted=e.comments_posted,
                                blockers=e.blockers,
                                warnings=e.warnings,
                                suggestions=e.suggestions,
                                files_reviewed=e.files_reviewed,
                                lines_changed=e.lines_changed,
                                tokens_used=e.tokens_used,
                                duration_ms=e.duration_ms,
                                categories=e.categories,
                                created_at=e.created_at,
                                base_sha=e.base_sha,
                                head_sha=e.head_sha,
                                previous_head_sha=e.previous_head_sha,
                                owner=repo_record.owner,
                                repo=repo_record.repo,
                                author_username=e.author,
                                author_avatar_url=e.author_avatar_url,
                            )
                        )
                        matched += 1
                        if terms and matched >= 500:
                            break
            finally:
                store.close()
        except Exception:
            logger.warning("Failed to read activity for %s", slug, exc_info=True)

    events.sort(key=lambda ev: ev.created_at, reverse=True)
    return ActivityResponse(events=events[:limit], repos=repo_slugs)


@router.get("/api/review-trial")
def live_review_trial(
    request: Request, trial_id: str | None = None, summary_only: bool = False
) -> dict:
    """Read the entire live cohort, including unstarted, cancelled and failed versions."""
    from mira.ai.api import get_store

    _api._require_admin(request)
    db = _api._app_db
    if not trial_id:
        current = configured_trial()
        trial_id = current.id if current else None
    windows = db._rows(
        "SELECT starts_at,ends_at,repositories,candidate FROM mira_live_trials WHERE id=?",
        (trial_id,),
    )
    if not windows:
        return {"trial": None, "arms": {}, "versions": []}
    start, end, repositories, candidate = windows[0]
    assigned = dict(
        db._rows(
            "SELECT arm,count(*) FROM mira_live_trial_prs WHERE trial_id=? GROUP BY arm",
            (trial_id,),
        )
    )
    rows = db._rows(
        "SELECT t.job_id,t.arm,t.event_base,t.event_head,t.received_at,t.app_revision,t.deployment_id,"
        "j.owner,j.repo,j.pr_number,j.status,j.attempts,j.error,j.audit_duration_ms,j.input_tokens,j.output_tokens,j.historical "
        "FROM mira_live_trial_jobs t JOIN mira_review_jobs j ON j.id=t.job_id WHERE t.trial_id=? "
        "AND t.received_at>=? AND t.received_at<? ORDER BY t.received_at,j.id",
        (trial_id, start, end),
    )
    store = get_store(db)
    versions = []
    for offset in range(0, len(rows), 200):
        batch = rows[offset : offset + 200]
        ids = [row[0] for row in batch]
        traces = store.review_traces(ids)
        reports = store.review_report_summaries(ids)
        for (
            job_id,
            arm,
            base,
            head,
            received,
            revision,
            deployment,
            owner,
            repo,
            pr,
            status,
            attempts,
            error,
            duration,
            inputs,
            outputs,
            historical,
        ) in batch:
            job = SimpleNamespace(
                status=status,
                attempts=attempts,
                error=error,
                audit_duration_ms=duration,
                input_tokens=inputs,
                output_tokens=outputs,
            )
            audit = traces.get(job_id, [])
            latest = audit[0][0] if audit else None
            report = reports.get(job_id)
            totals = _audit_totals(job, audit, _audit_summary(job, latest), report)
            checks = [
                t["result"]["published_check_at"]
                for t, _ in audit
                if (t.get("result") or {}).get("trial_verified")
                and t["result"].get("reviewed_base_sha") == base
                and t["result"].get("reviewed_head_sha") == head
                and t["result"].get("published_check_at")
            ]
            terminal = status in {"completed", "failed", "cancelled", "superseded"}
            report_status = report["status"] if report else None
            finished = terminal and (
                not report or report_status in {"completed", "partial", "failed", "cancelled"}
            )
            tokens = (
                (totals.input_tokens or 0) + (totals.output_tokens or 0)
                if totals.input_tokens is not None or totals.output_tokens is not None
                else None
            )
            first_started = min((t["created_at"] for t, _ in audit), default=None)
            finished_at = max(
                (t["finished_at"] for t, _ in audit if t.get("finished_at")), default=None
            )
            for attempt in (report or {}).get("history", []):
                if attempt.get("finished_at"):
                    finished_at = max(finished_at or 0, attempt["finished_at"])
            result = (latest or {}).get("result") or {}
            delivered = (
                report_status == "completed" and report.get("publication") == "github"
                if report
                else (result.get("inline_narrative") or result.get("narrative_expected") is False)
            )
            versions.append(
                {
                    "job": job_id,
                    "repository": f"{owner}/{repo}",
                    "pr": pr,
                    "base": base,
                    "head": head,
                    "arm": arm,
                    "app_revision": revision,
                    "strategy_revision": result.get("strategy_revision")
                    or (arm if result else "unverified"),
                    "deployment_id": deployment,
                    "received_at": received,
                    "state": status,
                    "historical": bool(historical),
                    "attempts": attempts,
                    "workers": sorted(
                        {t["worker"] for t, _ in audit if t.get("worker") is not None}
                    ),
                    "queue_ms": round(1000 * (first_started - received)) if first_started else None,
                    "waiting_age_ms": round(1000 * (time.time() - received))
                    if not first_started and not terminal
                    else None,
                    "verified_check_ms": round(1000 * (min(checks) - received)) if checks else None,
                    "total_elapsed_ms": round(1000 * (finished_at - received))
                    if finished and finished_at
                    else None,
                    "tokens_observed": tokens,
                    "tokens_complete": finished
                    and tokens is not None
                    and not totals.tokens_partial,
                    "report_state": report_status
                    or ("inline" if result.get("inline_narrative") else None),
                    "report_complete": bool(checks and finished and delivered),
                    "recovered_batches": result.get("recovered_batches", 0),
                    "report_attempts": len((report or {}).get("history", [])),
                    "outcome": (latest or {}).get("result") or None,
                    "error": error or None,
                }
            )
    ambiguous = attribute_feedback(versions, assessment_rows(db, start) if versions else [])
    arms = {}
    for arm in ("v1", candidate):
        sample = [v for v in versions if v["arm"] == arm]
        revisions = {}
        for strategy in sorted({row["strategy_revision"] for row in sample}):
            segment = [row for row in sample if row["strategy_revision"] == strategy]
            revisions[strategy] = {
                "versions": len(segment),
                "technical_ms": _percentiles(
                    [
                        row["verified_check_ms"]
                        for row in segment
                        if row["verified_check_ms"] is not None
                    ]
                ),
                "tokens": _percentiles(
                    [
                        row["tokens_observed"] + row["feedback_tokens_observed"]
                        for row in segment
                        if row["verified_check_ms"] is not None
                        and row["tokens_complete"]
                        and not row["feedback_missing_usage"]
                    ]
                ),
                "quality": quality(segment),
            }
        arms[arm] = {
            "strategy_metrics": revisions,
            "assigned_prs": assigned.get(arm, 0),
            "versions": len(sample),
            "states": dict(Counter(v["state"] for v in sample)),
            "quality": quality(sample),
            "outcomes": dict(
                Counter((v["outcome"] or {}).get("conclusion", "unknown") for v in sample)
            ),
            "reports": dict(Counter(v["report_state"] or "unrecorded" for v in sample)),
            "recovered_batches": sum(v["recovered_batches"] for v in sample),
            "tokens_observed": sum(
                (v["tokens_observed"] or 0) + v["feedback_tokens_observed"] for v in sample
            ),
            "tokens_partial": sum(
                not v["tokens_complete"] or bool(v["feedback_missing_usage"]) for v in sample
            ),
            "time_to_report_ms": _percentiles(
                [
                    v["total_elapsed_ms"]
                    for v in sample
                    if v["report_complete"] and v["total_elapsed_ms"] is not None
                ]
            ),
            "verified_tokens_per_version": _percentiles(
                [
                    v["tokens_observed"] + v["feedback_tokens_observed"]
                    for v in sample
                    if v["verified_check_ms"] is not None
                    and v["tokens_complete"]
                    and not v["feedback_missing_usage"]
                ]
            ),
            "time_to_verified_check_ms": _percentiles(
                [v["verified_check_ms"] for v in sample if v["verified_check_ms"] is not None]
            ),
            "total_tokens_per_version": _percentiles(
                [v["tokens_observed"] for v in sample if v["tokens_complete"]]
            ),
            "oldest_pending_historical_ms": max(
                (
                    v["waiting_age_ms"]
                    for v in sample
                    if v["historical"] and v["waiting_age_ms"] is not None
                ),
                default=None,
            ),
        }
    return {
        "trial": trial_id,
        "starts_at": start,
        "ends_at": end,
        "enrollment_open": start <= time.time() < end,
        "repositories": json.loads(repositories),
        "assignment_unit": "pull_request",
        "ambiguous_feedback_threads": ambiguous,
        "arms": arms,
        **({} if summary_only else {"versions": versions}),
    }


def _percentiles(values: list[int]) -> dict:
    ordered = sorted(values)
    return {
        "measured": len(ordered),
        "median": median(ordered) if ordered else None,
        "p90": ordered[math.ceil(0.9 * len(ordered)) - 1] if ordered else None,
    }


@router.get("/api/review-jobs", response_model=list[ReviewJobModel])
def list_review_jobs(limit: int = 200, prioritize_active: bool = False) -> list[ReviewJobModel]:
    """Durable advisory queue, including SHA state and provider provenance."""
    from mira.ai.api import get_store

    jobs = _api._app_db.list_review_jobs(limit, prioritize_active=prioritize_active)
    store = get_store(_api._app_db)
    job_ids = [job.id for job in jobs]
    trial_arms = job_arms(_api._app_db, job_ids)
    traces = store.review_traces(job_ids)
    deliveries = store.review_report_summaries([job.id for job in jobs if job.base_sha])
    summaries = {
        job.id: _audit_summary(job, entries[0][0] if (entries := traces.get(job.id)) else None)
        for job in jobs
    }
    manifest_ids = [
        summary.result.coverage_manifest_id
        for summary in summaries.values()
        if summary and summary.result and summary.result.coverage_manifest_id
    ]
    queues = store.finding_verification_summaries(manifest_ids) if manifest_ids else {}
    result = []
    for job in jobs:
        attempts = traces.get(job.id, [])
        summary = summaries[job.id]
        result.append(
            ReviewJobModel(
                **job.__dict__,
                trial_arm=trial_arms.get(job.id),
                audit_summary=summary,
                audit_totals=_audit_totals(job, attempts, summary, deliveries.get(job.id)),
                report_delivery=deliveries.get(job.id),
                finding_queue=queues.get(summary.result.coverage_manifest_id)
                if summary and summary.result
                else None,
            )
        )
    return result


def _audit_totals(
    job: ReviewJobStatus,
    traces: list[tuple[dict, bool]],
    summary: ReviewAuditSummary | None,
    report_delivery: dict | None = None,
) -> ReviewAuditTotals:
    duration_ms = job.audit_duration_ms or None
    input_tokens, output_tokens = job.input_tokens, job.output_tokens
    has_usage = bool(input_tokens or output_tokens)
    tokens_partial = False
    for trace, metered in traces:
        finished = trace.get("finished_at")
        # A running snapshot can carry the same attempt number as a manual retry.
        current = (
            summary is not None
            and trace is traces[0][0]
            and job.status in {"running", "cancelling"}
        )
        if finished is None and not current:
            tokens_partial = True
            continue
        if finished is not None and not metered:
            duration_ms = (duration_ms or 0) + max(0, int((finished - trace["created_at"]) * 1000))
        for stage in trace["stages"]:
            for model in stage["models"]:
                reported = model.get("usage_reported", False)
                tokens_partial |= model.get("calls_with_usage", 0) < model.get("calls", 0)
                has_usage |= reported
                if reported and not metered:
                    input_tokens += model["input_tokens"]
                    output_tokens += model["output_tokens"]

    # Preflight duplicate attempts never issue a model request. Older jobs
    # without a complete trace must still show missing usage rather than zero.
    duplicate_before_review = (
        job.error == "review already running"
        and len(traces) >= job.attempts > 0
        and all(
            trace.get("finished_at") is not None
            and all(
                not stage["models"]
                and (stage.get("started_at") is None or stage.get("id") == "ingestion")
                for stage in trace["stages"]
            )
            for trace, _ in traces
        )
    )
    has_usage |= duplicate_before_review
    if report_delivery is not None:
        report_duration = report_delivery["duration_ms"]
        if report_duration is not None:
            duration_ms = (duration_ms or 0) + report_duration
        for attempt in report_delivery["history"]:
            has_usage |= attempt.get("input_tokens") is not None
            tokens_partial |= attempt.get("tokens_partial", False)
            input_tokens += attempt.get("input_tokens") or 0
            output_tokens += attempt.get("output_tokens") or 0
    return ReviewAuditTotals(
        duration_ms=duration_ms,
        input_tokens=input_tokens if has_usage else None,
        output_tokens=output_tokens if has_usage else None,
        tokens_partial=tokens_partial,
    )


def _audit_summary(job: ReviewJobStatus, trace: dict | None) -> ReviewAuditSummary | None:
    if trace is None or trace["attempt"] != job.attempts:
        return None
    if job.status == "running" and (
        trace["status"] != "running" or trace["updated_at"] < job.updated_at
    ):
        # Manual retries reset the attempt counter. Until the new trace is
        # flushed, the previous execution can carry the same attempt number.
        return None
    active = job.status in {"running", "cancelling"}
    active_stages = []
    models: dict[tuple[str, str], int] = {}
    for stage in trace["stages"]:
        if active and stage["status"] == "running":
            active_stages.append(ReviewAuditActiveStage(id=stage["id"], phases=stage["phases"]))
        for model in stage["models"]:
            key = model["provider"], model["model"]
            models[key] = models.get(key, 0) + (model.get("active_attempts", 0) if active else 0)
    return ReviewAuditSummary(
        attempt=trace["attempt"],
        worker=trace.get("worker"),
        status=trace["status"],
        created_at=trace["created_at"],
        updated_at=trace["updated_at"],
        active_stages=active_stages,
        models=[
            ReviewAuditModelSummary(provider=provider, model=model, active_attempts=active)
            for (provider, model), active in models.items()
        ],
        has_stage_failures=any(stage["status"] == "failed" for stage in trace["stages"]),
        result=trace.get("result"),
    )


@router.get("/api/review-jobs/{job_id}/trace")
def review_job_trace(job_id: int) -> dict | None:
    from mira.ai.api import get_store

    return get_store(_api._app_db).review_trace(job_id)


@router.get("/api/review-jobs/{job_id}/report")
def review_job_report(job_id: int, response: Response) -> dict:
    from mira.ai.api import get_store

    report = get_store(_api._app_db).review_report_detail(job_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Narrative report not found")
    response.headers["Cache-Control"] = "private, no-store"
    return report


@router.get("/api/review-coverage/{report_id}")
def review_coverage(report_id: str, response: Response) -> dict:
    from mira.ai.api import get_store
    from mira.core.finding_delivery import project_finding_verification

    store = get_store(_api._app_db)
    report = store.review_coverage(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Review coverage not found")
    if queue := store.finding_verification_detail(report_id):
        report, _ = project_finding_verification(
            report, queue, threads=store.finding_thread_deliveries(report_id)
        )
    if (report.get("metrics") or {}).get("ready_at"):
        import time

        from mira.core.review_milestones import service_window

        report["service_window"] = service_window(
            report["metrics"], store.state("review-delivery:" + report_id), now=time.time()
        )
    response.headers["Cache-Control"] = "private, no-store"
    return report


@router.post("/api/review-jobs/{job_id}/retry", response_model=ReviewJobModel)
def retry_review_job(job_id: int, request: Request) -> ReviewJobModel:
    """Let an admin promptly retry a current job after a transient outage."""
    _api._require_admin(request)
    if not _api._app_db.retry_review_job(job_id):
        raise HTTPException(status_code=409, detail="Job is not eligible for retry")
    job = _api._app_db.get_review_job(job_id)
    if job is None:  # Defensive: a concurrent cleanup should not become a 500.
        raise HTTPException(status_code=404, detail="Review job not found")
    return ReviewJobModel(**job.__dict__)


@router.post("/api/review-jobs/{job_id}/cancel", response_model=ReviewJobModel)
def cancel_review_job(job_id: int, request: Request) -> ReviewJobModel:
    _api._require_admin(request)
    job = _api._app_db.get_review_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Review job not found")
    if not _api._app_db.cancel_review_job(job_id):
        raise HTTPException(
            status_code=409, detail="This review has finished or is being cancelled"
        )
    return ReviewJobModel(**_api._app_db.get_review_job(job_id).__dict__)


@router.post("/api/review-jobs/{job_id}/resume", response_model=ReviewJobModel)
async def resume_review_job(job_id: int, request: Request) -> ReviewJobModel:
    _api._require_admin(request)
    job = _api._app_db.get_review_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Review job not found")
    if job.status != "cancelled":
        raise HTTPException(status_code=409, detail="Wait for cancellation to finish")
    review_request = _api._app_db.get_review_job_request(job_id)
    auth = _api._build_app_auth()
    if job.platform != "github" or auth is None or review_request is None:
        raise HTTPException(status_code=503, detail="Unable to check the PR status")
    from mira.providers import create_provider

    provider = create_provider(
        "github", partial(auth.get_installation_token, review_request.installation_id)
    )
    try:
        info = await asyncio.wait_for(provider.get_pr_info(job.pr_url), timeout=10)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="GitHub could not be reached. Try again"
        ) from exc
    if info.merged or info.state != "open":
        raise HTTPException(
            status_code=409, detail="The PR is merged or closed and cannot be resumed"
        )
    if info.head_sha != job.head_sha:
        raise HTTPException(
            status_code=409, detail="The PR has a newer commit. Open the latest review"
        )
    if not _api._app_db.resume_review_job(job_id):
        raise HTTPException(status_code=409, detail="The review status changed. Refresh the list")
    return ReviewJobModel(**_api._app_db.get_review_job(job_id).__dict__)


@router.get("/api/stats", response_model=OrgStatsModel)
def get_org_stats(period: str = "") -> OrgStatsModel:
    """Aggregate stats across all repos, optionally filtered by period."""
    since = _period_to_since(period) if period else None

    repos = _api._app_db.list_repos()
    total_repos = len(repos)
    total_files = 0
    agg_stats: dict = {
        "total_reviews": 0,
        "total_comments": 0,
        "total_blockers": 0,
        "total_warnings": 0,
        "total_suggestions": 0,
        "total_files_reviewed": 0,
        "total_lines_changed": 0,
        "total_tokens": 0,
        "avg_duration_ms": 0,
        "categories": {},
        "avg_comments_per_pr": 0.0,
    }
    duration_sum = 0
    review_count = 0

    for repo_record in repos:
        try:
            store = IndexStore.open(
                repo_record.owner, repo_record.repo, platform=repo_record.platform
            )
            total_files += len(store.all_paths())
            stats = store.get_review_stats(since=since)
            agg_stats["total_reviews"] += stats["total_reviews"]
            agg_stats["total_comments"] += stats["total_comments"]
            agg_stats["total_blockers"] += stats["total_blockers"]
            agg_stats["total_warnings"] += stats["total_warnings"]
            agg_stats["total_suggestions"] += stats["total_suggestions"]
            agg_stats["total_files_reviewed"] += stats["total_files_reviewed"]
            agg_stats["total_lines_changed"] += stats["total_lines_changed"]
            agg_stats["total_tokens"] += stats["total_tokens"]
            for cat, cnt in stats.get("categories", {}).items():
                agg_stats["categories"][cat] = agg_stats["categories"].get(cat, 0) + cnt
            if stats["total_reviews"] > 0:
                duration_sum += stats["avg_duration_ms"] * stats["total_reviews"]
                review_count += stats["total_reviews"]
            store.close()
        except Exception:
            logger.warning(
                "Failed to read stats for %s/%s", repo_record.owner, repo_record.repo, exc_info=True
            )

    agg_stats["avg_duration_ms"] = int(duration_sum / review_count) if review_count > 0 else 0
    agg_stats["avg_comments_per_pr"] = (
        round(agg_stats["total_comments"] / review_count, 1) if review_count > 0 else 0.0
    )

    # Get relationship counts
    total_edges = 0
    total_groups = 0
    try:
        with _open_relationships() as rs:
            edges = rs.resolve_edges()
            total_edges = len(edges)
            total_groups = len(rs.group_repos(rs.repos, edges=edges))
    except Exception:
        pass

    return OrgStatsModel(
        total_repos=total_repos,
        total_files=total_files,
        total_edges=total_edges,
        total_groups=total_groups,
        review_stats=ReviewStatsModel(**agg_stats),
    )


@router.get("/api/stats/timeseries", response_model=list[TimeSeriesPoint])
def get_timeseries(period: str = "day") -> list[TimeSeriesPoint]:
    """Aggregate review metrics over time. Period: day, week, month."""
    from collections import defaultdict
    from contextlib import closing

    def iter_events():
        for repo_record in _api._app_db.list_repos():
            try:
                store = IndexStore.open(
                    repo_record.owner, repo_record.repo, platform=repo_record.platform
                )
                try:
                    with store.iter_review_events() as events:
                        yield from events
                finally:
                    store.close()
            except Exception:
                pass

    buckets: dict[str, dict] = defaultdict(
        lambda: {
            "reviews": 0,
            "comments": 0,
            "blockers": 0,
            "warnings": 0,
            "suggestions": 0,
            "lines_changed": 0,
            "tokens_used": 0,
            "categories": {},
        }
    )

    with closing(iter_events()) as events:
        for ev in events:
            dt = datetime.fromtimestamp(ev.created_at, tz=UTC)
            if period == "month":
                key = dt.strftime("%Y-%m")
            elif period == "week":
                iso_year, iso_week, _ = dt.isocalendar()
                key = f"{iso_year}-W{iso_week:02d}"
            else:
                key = dt.strftime("%Y-%m-%d")

            b = buckets[key]
            b["reviews"] += 1
            b["comments"] += ev.comments_posted
            b["blockers"] += ev.blockers
            b["warnings"] += ev.warnings
            b["suggestions"] += ev.suggestions
            b["lines_changed"] += ev.lines_changed
            b["tokens_used"] += ev.tokens_used
            for c in (ev.categories or "").split(","):
                c = c.strip()
                if c:
                    b["categories"][c] = b["categories"].get(c, 0) + 1

    return [TimeSeriesPoint(date=k, **v) for k, v in sorted(buckets.items())]
