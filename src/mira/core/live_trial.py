"""Time-boxed deployment control and durable assignment of live PR reviews."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mira.dashboard.db import AppDatabase

WINDOW_SECONDS = 48 * 60 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS mira_live_trials (
    id TEXT PRIMARY KEY, starts_at DOUBLE PRECISION NOT NULL, ends_at DOUBLE PRECISION NOT NULL,
    repositories TEXT NOT NULL, candidate TEXT NOT NULL DEFAULT 'v2'
);
CREATE TABLE IF NOT EXISTS mira_live_trial_prs (
    trial_id TEXT NOT NULL, repository TEXT NOT NULL, pr_number BIGINT NOT NULL,
    arm TEXT NOT NULL CHECK (arm IN ('v1','v2','v3')), assigned_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (trial_id, repository, pr_number)
);
CREATE TABLE IF NOT EXISTS mira_live_trial_jobs (
    job_id BIGINT PRIMARY KEY, trial_id TEXT NOT NULL, arm TEXT NOT NULL CHECK (arm IN ('v1','v2','v3')),
    event_base TEXT NOT NULL, event_head TEXT NOT NULL, received_at DOUBLE PRECISION NOT NULL,
    app_revision TEXT NOT NULL, deployment_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mira_live_trial_jobs_window ON mira_live_trial_jobs(trial_id, received_at);
"""


@dataclass(frozen=True)
class LiveTrial:
    id: str
    repositories: frozenset[str]
    candidate: str = "v2"

    def __post_init__(self) -> None:
        if self.candidate not in {"v2", "v3"}:
            raise ValueError("Invalid MIRA live trial candidate")


@dataclass(frozen=True)
class Assignment:
    trial_id: str
    arm: str
    received_at: float


def configured_trial() -> LiveTrial | None:
    identifier = os.getenv("MIRA_LIVE_TRIAL_ID", "").strip()
    if not identifier:
        return None
    repos = frozenset(
        value.strip().casefold()
        for value in os.getenv("MIRA_LIVE_TRIAL_REPOS", "").split(",")
        if value.strip()
    )
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", identifier)
        or not repos
        or any(not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", repo) for repo in repos)
    ):
        raise ValueError("The live trial requires an ID and explicit owner/repo names")
    return LiveTrial(identifier, repos, os.getenv("MIRA_LIVE_TRIAL_CANDIDATE", "v2").strip())


def start_trial(
    db: AppDatabase, trial: LiveTrial, *, now: float | None = None
) -> tuple[float, float]:
    """A restart with the same settings keeps the original 48-hour window."""
    now = time.time() if now is None else now
    repos = json.dumps(sorted(trial.repositories))
    with db._review_job_transaction(("live-trial", trial.id)) as cur:

        def execute(query, args):
            return cur.execute(query if db._backend == "sqlite" else query.replace("?", "%s"), args)

        execute(
            "INSERT INTO mira_live_trials(id,starts_at,ends_at,repositories,candidate) VALUES(?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
            (trial.id, now, now + WINDOW_SECONDS, repos, trial.candidate),
        )
        execute(
            "SELECT starts_at, ends_at, repositories, candidate FROM mira_live_trials WHERE id=?",
            (trial.id,),
        )
        start, end, saved_repos, candidate = cur.fetchone()
        if trial.candidate != candidate:
            raise ValueError("A live trial ID cannot change its candidate")
        if repos != saved_repos:
            raise ValueError("A live trial ID cannot change its repository list")
        return start, end


def assigned_pr(db: AppDatabase, trial: LiveTrial, repository: str, number: int) -> str:
    rows = db._rows(
        "SELECT arm FROM mira_live_trial_prs WHERE trial_id=? AND repository=? AND pr_number=?",
        (trial.id, repository.casefold(), number),
    )
    return rows[0][0] if rows else ""


def admit_pr(
    db: AppDatabase,
    trial: LiveTrial,
    repository: str,
    number: int,
    *,
    received_at: float | None = None,
) -> Assignment | None:
    repository = repository.casefold()
    if repository not in trial.repositories or number < 1:
        return None
    received_at = time.time() if received_at is None else received_at
    with db._review_job_transaction(("live-trial", trial.id)) as cur:

        def execute(query, args):
            return cur.execute(query if db._backend == "sqlite" else query.replace("?", "%s"), args)

        execute(
            "SELECT starts_at, ends_at, candidate FROM mira_live_trials WHERE id=?", (trial.id,)
        )
        window = cur.fetchone()
        if window and window[2] != trial.candidate:
            raise ValueError("Live trial candidate mismatch")
        if not window:
            raise RuntimeError("The live trial has not started")
        execute(
            "SELECT arm FROM mira_live_trial_prs WHERE trial_id=? AND repository=? AND pr_number=?",
            (trial.id, repository, number),
        )
        existing = cur.fetchone()
        if existing:
            # Keep all pushes and retries of an enrolled PR on its original arm.
            return Assignment(trial.id, existing[0], received_at)
        if not window[0] <= received_at < window[1]:
            return None
        owner, name = repository.split("/", 1)
        execute(
            "SELECT 1 FROM mira_review_jobs WHERE platform='github' AND lower(owner)=? AND lower(repo)=? AND pr_number=? AND created_at<? LIMIT 1",
            (owner, name, number, window[0]),
        )
        if cur.fetchone():
            return None  # Existing production PRs keep their established review.
        execute(
            "SELECT arm, count(*), sum(CASE WHEN repository=? THEN 1 ELSE 0 END) FROM mira_live_trial_prs WHERE trial_id=? GROUP BY arm",
            (repository, trial.id),
        )
        counts = {arm: (total, local) for arm, total, local in cur.fetchall()}
        v1, challenger = counts.get("v1", (0, 0)), counts.get(trial.candidate, (0, 0))
        if v1 == challenger:
            seed = hashlib.sha256(f"{trial.id}/{repository}#{number}".encode()).digest()
            arm = ("v1", trial.candidate)[seed[0] & 1]
        else:
            # Global totals differ by at most one; break global ties by repository.
            arm = "v1" if v1 < challenger else trial.candidate
        execute(
            "INSERT INTO mira_live_trial_prs (trial_id,repository,pr_number,arm,assigned_at) VALUES(?,?,?,?,?)",
            (trial.id, repository, number, arm, received_at),
        )
        return Assignment(trial.id, arm, received_at)


def assigned_job(db: AppDatabase, job_id: int) -> Assignment | None:
    rows = db._rows("SELECT trial_id, arm FROM mira_live_trial_jobs WHERE job_id=?", (job_id,))
    return Assignment(*rows[0], time.time()) if rows else None


def job_arms(db: AppDatabase, job_ids: list[int]) -> dict[int, str]:
    if not job_ids:
        return {}
    placeholders = ",".join("?" for _ in job_ids)
    return dict(
        db._rows(
            f"SELECT job_id,arm FROM mira_live_trial_jobs WHERE job_id IN ({placeholders})",
            tuple(job_ids),
        )
    )
