"""Plan independent review agents around changed behavior and preserve every hunk."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import replace
from pathlib import PurePosixPath

from mira.models import FileDiff, HunkInfo, ReviewChunk

active_review_group: ContextVar[tuple[str, int] | None] = ContextVar(
    "active_review_group", default=None
)
_DOMAINS = (
    (
        "payments",
        {
            "payment",
            "payments",
            "payout",
            "payouts",
            "cashier",
            "wallet",
            "wallets",
            "deposit",
            "withdrawal",
            "ledger",
            "billing",
            "paymentproviders",
        },
    ),
    ("registration", {"register", "registration", "signup", "onboarding", "sign-up"}),
    ("identity", {"auth", "identity", "login", "oauth", "session", "sessions", "mfa", "kyc"}),
    ("sportsbook", {"sportsbook", "sports", "bets", "betting", "first-v1"}),
    ("casino", {"casino", "gameplay", "games", "games-v2", "aleaplay"}),
    ("transactional-email", {"email", "emails", "mailer", "correo"}),
    ("authorization", {"permission", "permissions", "authorization", "rbac"}),
    ("affiliates", {"affiliate", "affiliates", "afiliados", "commissions", "affiliate-network"}),
    ("reporting", {"report", "reports", "reporting", "reconciliation", "finance", "analytics"}),
    ("infrastructure", {"pulumi", "terraform", "infrastructure", ".github", "deploy", "docker"}),
)
_LAYER_NAMES = {
    "api",
    "web",
    "frontend",
    "backend",
    "frontends",
    "backends",
    "apps",
    "packages",
    "src",
    "lib",
    "libs",
    "test",
    "tests",
    "modules",
    "features",
    "components",
    "app",
    "shared",
    "common",
    "utils",
}
_RANGE_HEADER = re.compile(r"^@@ .+? @@")


def domain_for_path(path: str) -> str:
    parts = PurePosixPath(path).parts
    terms = {term.lower() for part in parts for term in re.split(r"[./_]", part) if term}
    terms.update(term for part in parts for term in part.lower().split("-") if term)
    for domain, markers in _DOMAINS:
        if terms & markers or set(parts) & markers:
            return domain
    for anchor in ("modules", "features", "packages"):
        if anchor in parts:
            position = parts.index(anchor) + 1
            if position < len(parts) - 1 and parts[position] not in _LAYER_NAMES:
                return parts[position]
    return "shared"


def _range_at(start: int, length: int) -> str:
    return f"{start},{length}"


def _split_hunk(hunk: HunkInfo, budget: int, count: Callable[[str], int]) -> list[HunkInfo]:
    if count(hunk.content) <= budget:
        return [hunk]
    lines = hunk.content.splitlines(keepends=True)
    if lines and _RANGE_HEADER.match(lines[0]):
        lines = lines[1:]

    old_start, new_start = hunk.source_start, hunk.target_start
    old_count = new_count = tokens = 0
    buffer: list[str] = []
    parts: list[HunkInfo] = []

    def emit() -> None:
        nonlocal old_start, new_start, old_count, new_count, tokens
        if not buffer:
            return
        header = f"@@ -{_range_at(old_start, old_count)} +{_range_at(new_start, new_count)} @@\n"
        parts.append(HunkInfo(old_start, old_count, new_start, new_count, header + "".join(buffer)))
        old_start += old_count
        new_start += new_count
        old_count = new_count = tokens = 0
        buffer.clear()

    for line in lines:
        cost = count(line)
        if buffer and tokens + cost > budget:
            emit()
        # A single minified or machine-generated line can exceed a window.
        # Keep that line intact as its own segment. The coverage ledger then
        # records a failure if no configured model can accept it.
        buffer.append(line)
        tokens += cost
        if line[:1] != "\\":
            old_count += int(not line.startswith("+"))
            new_count += int(not line.startswith("-"))
    emit()
    return parts or [hunk]


def plan_flow_chunks(
    files: list[FileDiff], max_context: int, count: Callable[[str], int]
) -> list[tuple[str, ReviewChunk]]:
    """Build bounded batches per domain. Files may span batches and never disappear."""
    limit = max(1, max_context - min(12_000, max_context // 3))
    domains: dict[str, list[tuple[FileDiff, int]]] = defaultdict(list)

    for file in files:
        domain = domain_for_path(file.path)
        overhead = count(file.path) + 100
        hunk_budget = max(1, limit - overhead)
        if overhead + sum(count(hunk.content) for hunk in file.hunks) <= limit:
            size = overhead + sum(count(hunk.content) for hunk in file.hunks)
            domains[domain].append((file, size))
            continue

        gathered: list[HunkInfo] = []
        size = overhead
        for hunk in file.hunks:
            for part in _split_hunk(hunk, hunk_budget, count):
                cost = count(part.content)
                if gathered and size + cost > limit:
                    domains[domain].append((replace(file, hunks=gathered), size))
                    gathered = []
                    size = overhead
                gathered.append(part)
                size += cost
        domains[domain].append((replace(file, hunks=gathered), size))

    planned: list[tuple[str, ReviewChunk]] = []
    for domain, entries in domains.items():
        batch = ReviewChunk()
        batch_paths: set[str] = set()
        for file, cost in entries:
            if batch.files and (batch.token_estimate + cost > limit or file.path in batch_paths):
                planned.append((domain, batch))
                batch = ReviewChunk()
                batch_paths = set()
            batch.files.append(file)
            batch.token_estimate += cost
            batch_paths.add(file.path)
        if batch.files:
            planned.append((domain, batch))
    return planned
