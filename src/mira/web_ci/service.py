"""Optional MIRA Web pilot. Keep review work independent of the CI queue."""

from __future__ import annotations

import asyncio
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

_WEB_JOBS = {
    "MIRA / Web tests",
    "railway-web / MIRA / Web tests",
    "railway-shadow / MIRA / Web tests",
}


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
            and job.get("run_id") == run.run_id
            and job.get("run_attempt") == run.attempt
            and job.get("head_sha") == run.source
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
        token = await self.installation_token()
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
        url = f"https://api.github.com/repos/{REPO}"
        response = await self.client.get(f"{url}/actions/runs/{run.run_id}", headers=headers)
        workflow = response.raise_for_status().json()
        # The run can return to queued while other matrix jobs are scheduled.
        # The reservation itself must still be active or successful below.
        # https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run
        if (
            workflow.get("run_attempt") != run.attempt
            or workflow.get("status") not in ("in_progress", "queued")
            or workflow.get("conclusion") is not None
            or workflow.get("head_sha") != run.source
            or workflow.get("event") != "pull_request"
            or workflow.get("path") != ".github/workflows/pr-quality-gate.yml"
        ):
            return False
        jobs = await self.jobs(run, headers)
        for name in ("PR source policy", "Select quality suites"):
            if [job.get("conclusion") for job in jobs if job["name"] == name] != ["success"]:
                return False
        # A timed-out reservation cannot schedule the JIT job. Other suites
        # may still be running. Check the reusable job in the same attempt.
        # https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt
        reservations = [
            (job.get("status"), job.get("conclusion"))
            for job in jobs
            if job["name"]
            in {
                "MIRA / Reserve Railway",
                "railway-shadow / MIRA / Reserve Railway",
                "railway-web / MIRA / Reserve Railway",
            }
        ]
        if reservations not in ([("in_progress", None)], [("completed", "success")]):
            return False
        # The reserve response can be lost after admission. Hosted recovery
        # skips the JIT job even when the reservation step succeeded.
        if any(
            job.get("name") in _WEB_JOBS
            and job.get("run_id") == run.run_id
            and job.get("run_attempt") == run.attempt
            and job.get("head_sha") == run.source
            and job.get("status") == "completed"
            and job.get("conclusion") in {"skipped", "cancelled"}
            for job in jobs
        ):
            return False
        response = await self.client.get(f"{url}/pulls/{run.pr}", headers=headers)
        return matches(run, response.raise_for_status().json())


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
        mount(app, queue, current)
    runners = Runners(client, registrar or current.installation_token)
    return Pilot(Worker(queue, railway, runners, current, current.conclusion), client)
