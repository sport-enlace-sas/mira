"""Optional MIRA Web pilot. Keep review work independent of the CI queue."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import FastAPI

from mira.web_ci.admission import REPO, matches, mount
from mira.web_ci.github import Runners
from mira.web_ci.queue import Queue, Run
from mira.web_ci.railway import Railway
from mira.web_ci.worker import Worker

if TYPE_CHECKING:
    from mira.dashboard.db import AppDatabase
    from mira.platforms.github.auth import GitHubAppAuth

log = logging.getLogger(__name__)
_WEB_JOBS = {
    "MIRA / Web tests",
    "railway-web / MIRA / Web tests",
    "railway-shadow / MIRA / Web tests",
    "railway-web / MIRA / Quality tests",
    "railway-shadow / MIRA / Quality tests",
}
_RESERVATIONS = {
    "MIRA / Reserve Railway",
    "railway-shadow / MIRA / Reserve Railway",
    "railway-web / MIRA / Reserve Railway",
}


def _same_attempt(run: Run, job: dict[str, Any]) -> bool:
    return (
        job.get("run_id") == run.run_id
        and job.get("run_attempt") == run.attempt
        and job.get("head_sha") == run.source
    )


def _state_for_log(value: object) -> str:
    # Only emit known GitHub states. Never echo the response or request headers.
    if isinstance(value, str) and value in {
        "completed",
        "pending",
        "queued",
        "in_progress",
        "waiting",
        "requested",
        "success",
        "failure",
        "skipped",
        "timed_out",
        "cancelled",
        "stale",
    }:
        return value
    return "unknown"


def _job_rejection(run: Run, jobs: list[dict[str, Any]]) -> str | None:
    # https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt
    for name, reason in (("PR source policy", "policy"), ("Select quality suites", "plan")):
        checks = [job for job in jobs if job.get("name") == name]
        if (
            len(checks) != 1
            or not _same_attempt(run, checks[0])
            or checks[0].get("status") != "completed"
            or checks[0].get("conclusion") != "success"
        ):
            return reason

    reservations = [job for job in jobs if job.get("name") in _RESERVATIONS]
    if len(reservations) != 1 or not _same_attempt(run, reservations[0]):
        return "reservation_identity"
    # Hosted recovery can skip the JIT job even after a successful reservation.
    if any(
        job.get("name") in _WEB_JOBS
        and _same_attempt(run, job)
        and job.get("status") == "completed"
        and job.get("conclusion") in {"skipped", "cancelled"}
        for job in jobs
    ):
        return "tests_skipped_or_cancelled"
    reservation = reservations[0]
    status, conclusion = reservation.get("status"), reservation.get("conclusion")
    if status in ("pending", "queued") and conclusion is None:
        return "reservation_pending"
    if (status, conclusion) not in (("in_progress", None), ("completed", "success")):
        return f"reservation_status conclusion={_state_for_log(conclusion)} status={_state_for_log(status)}"
    return None


@dataclass
class Current:
    client: httpx.AsyncClient
    db: AppDatabase
    auth: GitHubAppAuth

    async def installation_token(self) -> str:
        repo = await asyncio.to_thread(self.db.get_repo, "sport-enlace-sas", "gannar-monorepo")
        if not repo or not repo.installation_id:
            raise RuntimeError("Missing GitHub App installation for the Web repository")
        return await self.auth.get_installation_token(repo.installation_id)

    async def jobs(self, run: Run, headers: dict[str, str]) -> list[dict[str, Any]]:
        response = await self.client.get(
            f"https://api.github.com/repos/{REPO}/actions/runs/{run.run_id}"
            f"/attempts/{run.attempt}/jobs?per_page=100",
            headers=headers,
        )
        return response.raise_for_status().json()["jobs"]

    async def conclusion(self, run: Run, runner: int) -> str | None:
        token = await self.installation_token()
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
        matches = [
            job
            for job in await self.jobs(run, headers)
            if job.get("name") in _WEB_JOBS
            and _same_attempt(run, job)
            and job.get("status") == "completed"
            and job.get("runner_id") == runner
            and run.label in (job.get("labels") or [])
        ]
        if len(matches) != 1:
            return None
        job = matches[0]
        if job.get("conclusion") == "success" and any(
            step.get("name") == "Transfer Web tests to GitHub"
            and step.get("conclusion") == "success"
            for step in job.get("steps") or []
        ):
            return "fallback"
        return job.get("conclusion")

    async def __call__(self, run: Run) -> bool:
        return await self.admission(run) is True

    async def admission(self, run: Run) -> bool | None:
        token = await self.installation_token()
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
        reason = await self._rejection(run, headers)
        if reason == "reservation_pending":
            # The job may already be requesting a runner while GitHub still lists
            # it as pending. Recheck the entire attempt once, never admit on that state.
            await asyncio.sleep(1)
            reason = await self._rejection(run, headers)
        if reason:
            log.warning("MIRA Web CI %s pr=%s rejected reason=%s", run.label, run.pr, reason)
            return None if reason == "reservation_pending" else False
        return True

    async def _rejection(self, run: Run, headers: dict[str, str]) -> str | None:
        url = f"https://api.github.com/repos/{REPO}"
        response = await self.client.get(f"{url}/actions/runs/{run.run_id}", headers=headers)
        workflow = response.raise_for_status().json()
        # Workflow concurrency can leave the global run pending as a job starts.
        # https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency
        # https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run
        if workflow.get("id") != run.run_id or workflow.get("run_attempt") != run.attempt:
            return "workflow_attempt"
        if workflow.get("conclusion") is not None:
            return f"workflow_concluded conclusion={_state_for_log(workflow['conclusion'])}"
        if workflow.get("status") not in ("in_progress", "queued", "pending"):
            return f"workflow_status status={_state_for_log(workflow.get('status'))}"
        if (
            workflow.get("head_sha") != run.source
            or workflow.get("event") != "pull_request"
            or workflow.get("path") != ".github/workflows/pr-quality-gate.yml"
        ):
            return "workflow_revision_or_source"
        reason = _job_rejection(run, await self.jobs(run, headers))
        if reason:
            return reason
        response = await self.client.get(f"{url}/pulls/{run.pr}", headers=headers)
        return None if matches(run, response.raise_for_status().json()) else "pull_request"


@dataclass
class Pilot:
    worker: Worker
    client: httpx.AsyncClient

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        async with self.client:
            task = asyncio.create_task(self.worker.supervise(), name="mira-web-ci")
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def configure(app: FastAPI, auth: GitHubAppAuth | None, db: AppDatabase) -> Pilot | None:
    url = os.getenv("DATABASE_URL")
    project = os.getenv("MIRA_WEB_RAILWAY_TOKEN")
    registrar = os.getenv("MIRA_WEB_RUNNER_TOKEN")
    use_app = os.getenv("MIRA_WEB_RUNNER_APP") == "1"
    if not (url and project and auth and os.getenv("RAILWAY_ENVIRONMENT_ID")):
        return None
    if bool(registrar) == use_app:
        return None

    client = httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False)
    queue = Queue(url)
    current = Current(client, db, auth)
    railway = Railway(client, project)
    # Without a checkpoint we still need to reconcile a guest from the previous deploy.
    if railway.configured:
        mount(app, queue, current.admission)
    runners = Runners(client, registrar or current.installation_token)
    return Pilot(Worker(queue, railway, runners, current, current.conclusion), client)
