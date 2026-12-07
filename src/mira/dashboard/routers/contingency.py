"""Explicit review and test requests from the dashboard."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import asdict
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
        raise HTTPException(502, "GitHub no pudo entregar el PR. Vuelve a intentarlo.") from exc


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


def enqueue_resolved_review(
    target: PullTarget, received_at: float, *, reaudit: bool, resume: bool = False
) -> dict:
    config = load_config()
    freeze = config.review.adaptive_audit and config.review.exact_coverage
    if target.closed or (target.draft and (config.review.skip_draft_prs or freeze)):
        raise HTTPException(409, "La revisión requiere un PR abierto y listo para revisión")
    names = mention_names(dashboard._app_db.get_setting("bot_name") or "miracodeai", None)
    if (
        PAUSE_LABEL in target.labels
        or author_is_filtered(
            target.author, config.filter.allowed_authors, config.filter.blocked_authors
        )
        or any(
            re.search(rf"@{re.escape(name)}[ \t]+ignore\b", target.description, re.I)
            for name in names
        )
    ):
        raise HTTPException(409, "La política de revisión excluye este PR")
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
            freeze = assignment.arm in {"v2", "v3"} and config.review.exact_coverage
            snapshot.update(trial_assignment=assignment, trial_base=target.base)
    if freeze:
        info = PRInfo(
            target.title,
            target.description,
            target.base_ref,
            target.head,
            target.url,
            number=target.number,
            owner=target.owner,
            repo=target.repo,
            head_sha=target.head,
            base_sha=target.base,
            author=target.author,
        )
        snapshot.update(
            snapshot_data=json.dumps(asdict(info)), version_time=received_at, base_sha=target.base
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
            "Ya existe una revisión de este SHA o cambió el PR. Actualiza la lista o elige Reauditar.",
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
        raise HTTPException(503, "El ejecutor de tests está sin configurar")
    target = await _resolve(body.url)
    try:
        token = await dashboard._build_app_auth().get_installation_token(target.installation)
    except Exception as exc:
        raise HTTPException(
            502, "No se pudo leer el código del PR con la conexión de MIRA"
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
