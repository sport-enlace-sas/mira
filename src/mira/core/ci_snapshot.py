"""Read-only CI context for a PR. Never promote a test job to a review verdict."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from mira.models import PRInfo


@dataclass(frozen=True)
class CIStatus:
    state: str = "unknown"
    run_id: int | None = None
    observed: str = ""

    def markdown(self, manifest: dict) -> str:
        repository = manifest.get("repository", "")
        url = checks_url(repository, manifest.get("pr_number"), manifest.get("head_sha"))
        if not url or manifest.get("platform", "github") != "github":
            return "Check the project pipeline"
        labels = {
            "failed": "Failed",
            "pending": "In progress",
            "passed": "Quality gate passed",
            "incomplete": "Incomplete",
        }
        if self.state not in labels or type(self.run_id) is not int:
            return f"[View GitHub checks]({url}) · Result unavailable to MIRA"
        url = f"https://github.com/{repository}/actions/runs/{self.run_id}"
        when = f" · as of {self.observed}" if self.observed else ""
        return f"[{labels[self.state]}]({url}){when}"


def checks_url(repository: str, number: int | None, head: str | None) -> str:
    if (
        not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository)
        or repository.split("/")[1] in {".", ".."}
        or type(number) is not int
        or number <= 0
        or not re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", head or "")
    ):
        return ""
    return f"https://github.com/{repository}/pull/{number}/checks?sha={head}"


_GATE = "Monorepo quality gate"


def classify_ci(pr: PRInfo, rows: list[dict]) -> CIStatus:
    """Scope to the newest matching quality workflow. A rerun can still show its old gate."""
    prefix = re.escape(f"https://github.com/{pr.owner}/{pr.repo}/actions/runs/")
    selected = []
    for row in rows:
        name = row.get("name") or ""
        if (
            row.get("head_sha") != pr.head_sha
            or (row.get("app") or {}).get("slug") != "github-actions"
            or not (
                name in {_GATE, "PR source policy"}
                or name.startswith(("Quality / ", "railway-web / "))
            )
            or not any(
                ref.get("number") == pr.number
                and (ref.get("base") or {}).get("sha") == pr.base_sha
                and (ref.get("head") or {}).get("sha") == pr.head_sha
                for ref in row.get("pull_requests") or []
            )
        ):
            continue
        match = re.fullmatch(prefix + r"([0-9]+)/job/([0-9]+)", row.get("details_url") or "")
        if match:
            selected.append(
                (
                    int(match[1]),
                    int(match[2]),
                    name,
                    row.get("conclusion") if row.get("status") == "completed" else None,
                )
            )
    if not selected:
        return CIStatus()
    latest = max(selected, key=lambda r: (r[1], r[0]))[0]
    jobs = [r for r in selected if r[0] == latest]
    gate = next((r for r in jobs if r[2] == _GATE and r[1] == max(j[1] for j in jobs)), None)
    if any(
        r[2] != _GATE and r[3] in {"failure", "timed_out", "action_required", "startup_failure"}
        for r in jobs
    ):
        state = "failed"
    elif any(r[3] is None for r in jobs):
        state = "pending"
    elif any(
        r[3] == "cancelled" or (r[2].startswith("Quality / ") and r[3] == "skipped") for r in jobs
    ):
        state = "incomplete"
    elif not gate:
        state = "pending"
    elif gate[3] == "success":
        state = "passed"
    elif gate[3] in {"failure", "timed_out", "action_required", "startup_failure"}:
        state = "failed"
    else:
        state = "incomplete"
    return CIStatus(state, latest, datetime.now(UTC).strftime("%H:%M UTC"))


async def read_ci(provider, pr: PRInfo) -> CIStatus:
    """A missing checks permission or transient outage must never hold up findings."""
    if pr.platform != "github" or not checks_url(f"{pr.owner}/{pr.repo}", pr.number, pr.head_sha):
        return CIStatus()
    try:
        async with asyncio.timeout(4):
            rows = await provider.audit_ci_checks(pr)
            if isinstance(rows, list):
                return classify_ci(pr, rows)
    except Exception:
        return CIStatus()
    return CIStatus()
