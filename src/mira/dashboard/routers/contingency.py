"""Explicit review and test requests from the dashboard."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from mira.config import load_config
from mira.core.live_trial import admit_pr, configured_trial
from mira.dashboard import api as dashboard
from mira.dashboard.api import router
from mira.models import PRInfo
from mira.platforms.github.pr_target import (
    PullRequestUnavailable,
    PullTarget,
    parse_pull_link,
    resolve_pull,
)
from mira.platforms.handlers import PAUSE_LABEL
from mira.platforms.mentions import author_is_filtered, mention_names
from mira.test_runner import TestRunner, TestRunnerError


class ReviewRequest(BaseModel):
    url: str = Field(max_length=1000)
    reaudit: bool = False


class ReleaseConfirmation(BaseModel, extra="forbid"):
    base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class TestRequest(BaseModel):
    url: str = Field(max_length=1000)
    request_id: UUID
    suite: str = Field(default="", pattern=r"^(?:[a-z0-9-]{1,80})?$")


async def _resolve(link: str) -> PullTarget:
    try:
        owner, repo, number = parse_pull_link(link)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        return await asyncio.wait_for(
            resolve_pull(dashboard._build_app_auth(), owner, repo, number), timeout=20
        )
    except PullRequestUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "GitHub could not return the PR. Try again.") from exc


@router.post("/api/review-jobs/manual", status_code=202)
async def queue_manual_review(body: ReviewRequest, request: Request) -> dict:
    dashboard._require_admin(request)
    received_at = time.time()
    target = await _resolve(body.url)
    result = enqueue_resolved_review(target, received_at, reaudit=body.reaudit)
    dashboard.logger.info(
        "Manual review requested by dashboard user %s for %s at %s",
        request.state.user.id,
        target.url,
        target.head,
    )
    return result


@router.post("/api/review-coverage/{report_id}/pin-release", status_code=202)
async def pin_release(report_id: str, body: ReleaseConfirmation, request: Request) -> dict:
    """Replace a promotion anchor only with the exact, still-live reviewed pair."""
    from mira.ai.api import get_store

    dashboard._require_admin(request)
    received_at = time.time()
    store = get_store(dashboard._app_db)
    report = store.review_coverage(report_id)
    if not report:
        raise HTTPException(404, "Review coverage not found")
    promotion = report.get("promotion_review") or {}
    pair = body.base_sha, body.head_sha
    anchor = promotion.get("anchor_base_sha"), promotion.get("anchor_head_sha")
    if (
        report.get("id") != report_id
        or report.get("platform") != "github"
        or report.get("validation")
        or not report.get("job_id")
        or not report.get("inventory_complete")
        or promotion.get("scope_changed") is not True
        or promotion.get("anchor_unverified")
        or type(report.get("audit_generation")) is not int
        or not all(anchor)
        or pair != (report.get("base_sha"), report.get("head_sha"))
        or pair != (promotion.get("current_base_sha"), promotion.get("current_head_sha"))
        or pair == anchor
    ):
        raise HTTPException(
            409, "Open the latest complete release inventory to confirm this change."
        )
    repo, number = report["repository"], report["pr_number"]
    target = await _resolve(f"https://github.com/{repo}/pull/{number}")
    job = dashboard._app_db.get_review_job_request(report["job_id"])
    if (
        not job
        or job.historical
        or job.platform != "github"
        or (job.owner, job.repo, job.pr_number) != (target.owner, target.repo, target.number)
        or repo.lower() != f"{target.owner}/{target.repo}".lower()
        or number != target.number
        or not target.installation
        or job.installation_id != target.installation
        or promotion.get("installation_id") != target.installation
        or (job.base_sha, job.head_sha) != pair
        or (target.base, target.head) != pair
        or target.draft
        or target.closed
        or target.head_ref != promotion.get("head_branch")
        or target.base_ref != promotion.get("base_branch")
    ):
        raise HTTPException(409, "This release is no longer current. Check the latest review.")

    key = f"promotion-pin:{target.installation}:{repo.lower()}:{number}"

    def persist_pin(cur: Any) -> None:
        # A conflicting pin rolls back admission, including the new audit generation.
        # Manual admission advances the generation exactly once. An older manifest
        # for the same pair cannot replace the result of an intervening audit.
        cur.execute(
            store.sql(
                "SELECT data FROM ai_state WHERE id=? AND EXISTS ("
                "SELECT 1 FROM mira_review_jobs WHERE id=? AND audit_generation=?)"
            ),
            (key, job.id, report["audit_generation"] + 1),
        )
        row = cur.fetchone()
        prior = json.loads(row[0]) if row else {}
        if not row or (prior.get("base_sha"), prior.get("head_sha")) != anchor:
            raise HTTPException(409, "The pinned release changed. Open the latest review.")
        cur.execute(
            store.sql(
                "SELECT 1 FROM ai_finding_groups g WHERE g.job_id=? AND g.repository=? AND g.pr_number=? "
                "AND g.base_sha=? AND g.head_sha=? AND g.superseded_by='' AND (g.finished_count<g.candidate_count "
                "OR g.publishing_generation>0 OR g.published_generation<g.generation OR g.attached=0 "
                "OR EXISTS(SELECT 1 FROM ai_finding_threads t WHERE t.manifest_id=g.manifest_id AND t.status IN ('queued','running')) "
                "OR EXISTS(SELECT 1 FROM ai_finding_deferred_checks d WHERE d.manifest_id=g.manifest_id AND d.settled=0)) LIMIT 1"
            ),
            (job.id, repo, number, *pair),
        )
        if cur.fetchone():
            raise HTTPException(
                409, "Wait for verification and publication to finish before pinning."
            )
        # A previously public pair can return after a revert. A new pin invalidates
        # its earlier approval. Do not run it again until GitHub observes that pair.
        cur.execute(
            store.sql(
                "UPDATE mira_review_jobs SET deferred_full_reaudit=1,publish_on_return=1 "
                "WHERE platform='github' AND owner=? AND repo=? AND pr_number=? AND installation_id=? "
                "AND historical=1 AND snapshot_data<>'' AND status='completed' AND id<>?"
            ),
            (job.owner, job.repo, number, job.installation_id, job.id),
        )
        event = {
            "actor_id": request.state.user.id,
            "pinned_at": time.time(),
            "report_id": report_id,
            "pin_key": key,
            "previous_base_sha": anchor[0],
            "previous_head_sha": anchor[1],
            "base_sha": target.base,
            "head_sha": target.head,
        }
        pin = {**event, "paths": sorted(entry["path"] for entry in report["files"])}
        cur.execute(
            store.sql("UPDATE ai_state SET data=? WHERE id=? AND data=?"),
            (json.dumps(pin), key, row[0]),
        )
        if not cur.rowcount:
            raise HTTPException(409, "The pinned release changed. Open the latest review.")
        cur.execute(
            store.sql("INSERT INTO ai_state(id,data) VALUES(?,?) ON CONFLICT(id) DO NOTHING"),
            (f"promotion-pin-event:{report_id}", json.dumps(event)),
        )
        if not cur.rowcount:
            raise HTTPException(409, "This release was already pinned from this review.")

    return enqueue_resolved_review(target, received_at, reaudit=True, on_admitted=persist_pin)


def enqueue_resolved_review(
    target: PullTarget,
    received_at: float,
    *,
    reaudit: bool,
    resume: bool = False,
    allow_paused: bool = False,
    on_admitted: Callable[[Any], None] | None = None,
) -> dict:
    config = load_config()
    freeze = config.review.retains_review_versions()
    if target.closed or (target.draft and (config.review.skip_draft_prs or freeze)):
        raise HTTPException(409, "The PR must be open and ready for review")
    names = mention_names(dashboard._app_db.get_setting("bot_name") or "miracodeai", None)
    if (
        (not allow_paused and PAUSE_LABEL in target.labels)
        or author_is_filtered(
            target.author, config.filter.allowed_authors, config.filter.blocked_authors
        )
        or any(
            re.search(rf"@{re.escape(name)}[ \t]+ignore\b", target.description, re.I)
            for name in names
        )
    ):
        raise HTTPException(409, "The review policy excludes this PR")
    snapshot = {}
    trial = configured_trial()
    if trial and not target.draft:
        assignment = admit_pr(
            dashboard._app_db,
            trial,
            f"{target.owner}/{target.repo}",
            target.number,
            received_at=received_at,
        )
        if assignment:
            freeze = config.review.retains_review_versions(assignment.arm)
            snapshot.update(trial_assignment=assignment, trial_base=target.base)
    if on_admitted is not None and not freeze:
        raise HTTPException(409, "Release pinning requires exact review snapshots.")
    if freeze:
        info = PRInfo(
            target.title,
            target.description,
            target.base_ref,
            target.head_ref or target.head,
            target.url,
            number=target.number,
            owner=target.owner,
            repo=target.repo,
            head_sha=target.head,
            base_sha=target.base,
            author=target.author,
        )
        snapshot.update(
            snapshot_data=json.dumps(asdict(info)),
            version_time=received_at,
            base_sha=target.base,
            review_strategy=config.review.exact_review_strategy,
        )
    queued = dashboard._app_db.enqueue_review_job(
        owner=target.owner,
        repo=target.repo,
        pr_number=target.number,
        head_sha=target.head,
        pr_url=target.url,
        pr_title=target.title,
        installation_id=target.installation,
        is_private=target.private,
        authoritative=True,
        manual_since=received_at,
        reaudit=reaudit,
        **({"on_admitted": on_admitted} if on_admitted else {}),
        **({"resume": True} if resume else {}),
        **snapshot,
    )
    if freeze:
        dashboard._app_db.observe_review_version(
            target.owner,
            target.repo,
            target.number,
            head=target.head,
            base=target.base,
            eligible=True,
            checked_at=received_at,
        )
    if not queued:
        raise HTTPException(
            409,
            "A review already exists for this SHA or the PR changed. Refresh the list or choose Re-audit.",
        )
    return {"url": target.url, "head_sha": target.head}


@router.get("/api/test-runs")
def list_test_runs(request: Request) -> dict:
    dashboard._require_admin(request)
    try:
        runner = TestRunner.configured()
        if runner is None:
            return {"enabled": False, "runs": []}
        return {"enabled": True, "runs": runner.recent()}
    except TestRunnerError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/test-runs", status_code=202)
async def start_test_run(body: TestRequest, request: Request) -> dict:
    dashboard._require_admin(request)
    try:
        runner = TestRunner.configured()
    except TestRunnerError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    if runner is None:
        raise HTTPException(503, "The test runner has not been configured")
    target = await _resolve(body.url)
    try:
        token = await dashboard._build_app_auth().get_installation_token(target.installation)
    except Exception as exc:
        raise HTTPException(
            502, "MIRA could not read the PR source using its GitHub connection"
        ) from exc
    try:
        return await asyncio.to_thread(
            runner.start,
            target,
            str(body.request_id),
            body.suite,
            f"mira:{request.state.user.id}",
            token,
        )
    except TestRunnerError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
