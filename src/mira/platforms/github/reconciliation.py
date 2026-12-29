"""Recover missed GitHub admissions under the review supervisor's existing lease."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from time import monotonic

import httpx

from mira.core import review_limits
from mira.core.live_trial import configured_trial
from mira.dashboard.db import AppDatabase
from mira.platforms.github import webhook
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.handlers import PAUSE_LABEL
from mira.platforms.mentions import mention_names

logger = logging.getLogger(__name__)

_POLL_SECONDS = 15
_MAX_CHECKS = 4
_RECENT_SECONDS = 48 * 3600
_retry_at = 0.0


def github_healthy() -> bool:
    """Share the reconciliation rate-limit signal with the capacity guard."""
    return monotonic() >= _retry_at


def _throttled(exc: httpx.HTTPStatusError) -> bool:
    global _retry_at
    response = exc.response
    headers = response.headers
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    if response.status_code != 429 and not (
        response.status_code == 403
        and (exhausted or "retry-after" in headers or "rate limit" in response.text.lower())
    ):
        return False
    delay = 120.0
    retry = headers.get("retry-after", "")
    reset = headers.get("x-ratelimit-reset", "")
    if retry.isdecimal():
        delay = max(delay, float(retry))
    if exhausted and reset.isdecimal():
        delay = max(delay, float(reset) - time.time())
    _retry_at = monotonic() + delay
    logger.warning("GitHub throttled review reconciliation. Retrying in %.0f seconds", delay)
    return True


def _recent(pr: dict) -> float:
    try:
        updated = datetime.fromisoformat(pr["updated_at"]).timestamp()
    except (KeyError, ValueError, TypeError, OverflowError):
        return 0
    return updated if -60 <= time.time() - updated <= _RECENT_SECONDS else 0


def _candidate(pr: dict, names: list[str]) -> tuple[int, str, str, str, float] | None:
    """Incomplete responses are never permission to start a review."""
    number = pr.get("number")
    head, base = (pr.get("head") or {}).get("sha"), (pr.get("base") or {}).get("sha")
    author = (pr.get("user") or {}).get("login")
    labels = pr.get("labels")
    updated = _recent(pr)
    branch = (pr.get("base") or {}).get("ref")
    if (
        not isinstance(number, int)
        or number < 1
        or not updated
        or not branch
        or pr.get("state") != "open"
        or pr.get("merged")
        or pr.get("merged_at")
        or pr.get("draft") is not False
        or not author
        or author in {f"{name}[bot]" for name in names}
        or not all(
            isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha) for sha in (head, base)
        )
        or not isinstance(labels, list)
        or any(label.get("name") == PAUSE_LABEL for label in labels)
        or "body" not in pr
        or any(
            re.search(rf"@{re.escape(name)}[ \t]+ignore\b", pr["body"] or "", re.I)
            for name in names
        )
    ):
        return None
    return number, str(head), str(base), branch, updated


class ReviewReconciler:
    def __init__(self, db: AppDatabase, auth: GitHubAppAuth, bot_name: str):
        self.db, self.auth, self.bot_name = db, auth, bot_name
        self.next_repo = 0
        self.pages: dict[tuple[str, str, int], tuple[int, int]] = {}

    async def poll(self) -> int:
        """One repository page and a bounded number of live confirmations per turn."""
        if not review_limits.dynamic_scaling() or not github_healthy():
            return 0
        try:
            return await self._poll_repository()
        except httpx.HTTPStatusError as exc:
            if _throttled(exc):
                return 0
            raise

    async def _poll_repository(self) -> int:
        config = await asyncio.to_thread(webhook.load_config)
        # Pull metadata identifies the PR author, not the event sender.
        if config.filter.allowed_authors or config.filter.blocked_authors:
            return 0
        if not config.review.review_on_synchronize or not config.review.retains_review_versions():
            return 0
        repos = await asyncio.to_thread(self.db.reviewed_github_repositories)
        if not repos:
            return 0
        key = repos[self.next_repo % len(repos)]
        self.next_repo += 1
        owner, repo, installation = key
        trial = configured_trial()
        if trial and f"{owner}/{repo}".casefold() in trial.repositories:
            # Never assign a trial arm from a poll or bypass trial enrollment.
            return 0
        page, offset = self.pages.pop(key, (1, 0))
        # A newer webhook must win even if it arrives while listing the page.
        checked_at = time.time()
        pulls = await self.auth.list_recent_pulls(installation, owner, repo, page=page)
        if not pulls:
            return 0
        names = mention_names(self.bot_name, await self.auth.get_bot_identity())
        pairs = [pair for pr in pulls if (pair := _candidate(pr, names))]
        missing = await asyncio.to_thread(
            self.db.recoverable_review_numbers, owner, repo, installation, pairs
        )
        # Continue past repeatedly unavailable or ineligible PRs, even when
        # the page contains more missing pairs than the per-turn API budget.
        numbers = [pair[0] for pair in pairs if pair[0] in missing]
        if offset >= len(numbers):
            offset = 0
        if len(numbers) > offset + _MAX_CHECKS:
            self.pages[key] = (page, offset + _MAX_CHECKS)
        elif len(pulls) == 100 and _recent(pulls[-1]):
            self.pages[key] = (page + 1, 0)
        recovered = 0
        for number in numbers[offset : offset + _MAX_CHECKS]:
            live = await self.auth.get_pull(installation, owner, repo, number)
            current = _candidate(live, names) if live else None
            if not live or not current or current[0] != number:
                continue
            # PostgreSQL admission may wait for an advisory lock. Keep it off
            # the webhook loop. SQLite shares a single connection with workers.
            if self.db._backend == "sqlite":
                accepted = self._admit(key, live, checked_at)
            else:
                accepted = await asyncio.to_thread(self._admit, key, live, checked_at)
            if accepted:
                recovered += 1
                logger.info(
                    "Recovered missed review %s/%s#%s head=%s base=%s ready_source=github_updated_at",
                    owner,
                    repo,
                    number,
                    current[1],
                    current[2],
                )
        return recovered

    def _admit(self, key: tuple[str, str, int], live: dict, checked_at: float) -> bool:
        # Apply the webhook's author, repository, fork and review policy to
        # the live response, never the potentially stale list row.
        owner, repo, installation = key
        filters = webhook.load_config().filter
        if filters.allowed_authors or filters.blocked_authors:
            return False
        number = live["number"]
        successor = webhook._observed_successor(
            {"installation": {"id": installation}}, live, owner, repo, number, self.bot_name
        )
        updated = _recent(live)
        if not successor or not updated:
            return False
        return self.db.observe_review_version(
            owner,
            repo,
            number,
            head=live["head"]["sha"],
            base=live["base"]["sha"],
            eligible=True,
            checked_at=checked_at,
            successor=successor,
            recovery_time=updated,
        )

    async def run(self) -> None:
        while True:
            try:
                async with asyncio.timeout(30):
                    await self.poll()
            except Exception as exc:
                # Keep an unavailable API or installation isolated from the queue.
                logger.warning("Review reconciliation deferred (%s)", type(exc).__name__)
            await asyncio.sleep(_POLL_SECONDS)
