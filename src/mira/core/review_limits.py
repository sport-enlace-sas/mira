"""Queue admission limits shared by the SQLite and PostgreSQL stores.

A merged PR is terminal, but its snapshots, completed decisions and remaining
work stay durable. Daily limits stop new background admissions, never truncate
an active diff or interrupt the final inference of a claim.
"""

import os
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS mira_merged_review_pauses (
 repository TEXT NOT NULL, pr_number INTEGER NOT NULL, observed_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(repository,pr_number)
);
CREATE TABLE IF NOT EXISTS mira_review_spend (
 run_id TEXT PRIMARY KEY, lane TEXT NOT NULL, utc_day INTEGER NOT NULL, tokens BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS mira_review_spend_day ON mira_review_spend(lane,utc_day);
"""

OPEN_JOB = (
    "NOT EXISTS (SELECT 1 FROM mira_merged_review_pauses p WHERE "
    "mira_review_jobs.platform='github' AND p.repository=mira_review_jobs.owner || '/' || mira_review_jobs.repo "
    "AND p.pr_number=mira_review_jobs.pr_number)"
)
OPEN_GROUP = (
    "NOT EXISTS (SELECT 1 FROM mira_merged_review_pauses p WHERE "
    "p.repository=g.repository AND p.pr_number=g.pr_number)"
)
_DEFAULTS = {"history": 1_000_000, "learning": 250_000}


def within_budget(lane: str) -> str:
    """Only trusted lane names and bounded integers enter the admission SQL."""
    default = _DEFAULTS[lane]
    configured = os.getenv(f"MIRA_{lane.upper()}_DAILY_TOKENS")
    if lane == "learning" and configured is None and dynamic_scaling():
        # The live scheduler and provider quotas still govern inference.
        # Keep recording spend so an explicit limit takes effect immediately.
        return "(1=1)"
    try:
        cap = max(0, min(10**12, int(configured or default)))
    except ValueError:
        cap = default
    day = int(time.time() // 86400)
    return (
        f"(SELECT COALESCE(SUM(tokens),0) FROM mira_review_spend WHERE lane='{lane}' "
        f"AND utc_day={day})<{cap}"
    )


def current_first() -> bool:
    return os.getenv("MIRA_CURRENT_FIRST") == "1"


def verify_fast() -> bool:
    """Enable priority turns, grouped verification and evidence reuse together."""
    return os.getenv("MIRA_VERIFY_FAST") == "1"


def latest_only() -> bool:
    """Keep immutable evidence, but retire work for displaced GitHub revisions."""
    return os.getenv("MIRA_LATEST_ONLY") == "1"


def live_work(*, with_ai: bool) -> str:
    """Do not let a paused merge or a future retry hold the historical queue."""
    now = int(time.time() * 1000) / 1000
    technical = (
        "EXISTS (SELECT 1 FROM mira_review_jobs WHERE historical=0 AND "
        f"(status='running' OR (status='pending' AND next_attempt_at<={now})) AND {OPEN_JOB})"
    )

    if not with_ai:
        return technical
    from mira.ai.finding_queue import live_delivery_work

    return f"({technical} OR {live_delivery_work(now)})"


def history_allowed(*, with_ai: bool = True) -> str:
    if latest_only():
        return "(1=0)"
    budget = within_budget("history")
    if current_first():
        return f"({budget} AND NOT {live_work(with_ai=with_ai)})"
    return budget


def job_scope(current_only: bool, *, with_ai: bool = False) -> str:
    if latest_only():
        # A previous revision may still be unwinding its inference. Other
        # PRs can continue using the pool while its worker releases the claim.
        return (
            f"AND {OPEN_JOB} AND historical=0 AND NOT EXISTS (SELECT 1 FROM mira_review_jobs busy "
            "WHERE busy.platform=mira_review_jobs.platform AND busy.owner=mira_review_jobs.owner "
            "AND busy.repo=mira_review_jobs.repo AND busy.pr_number=mira_review_jobs.pr_number "
            "AND busy.status IN ('running','cancelling')) "
        )
    lane = (
        "historical=0" if current_only else f"(historical=0 OR {history_allowed(with_ai=with_ai)})"
    )
    return f"AND {OPEN_JOB} AND {lane} "


def spend_row(run: dict) -> tuple | None:
    lane = run.get("budget_lane")
    if lane not in _DEFAULTS:
        return None
    total = 0
    for step in run.get("steps") or []:
        usage = step.get("usage") or {}
        tokens = usage.get("total_tokens") or (
            usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        )
        total += max(0, tokens)
    return (run["id"], lane, int(run["created_at"] // 86400), total) if total else None


def dynamic_scaling() -> bool:
    """Only the current-version scheduler may open the additional lanes."""
    return latest_only() and verify_fast() and os.getenv("MIRA_DYNAMIC_SCALING") == "1"
