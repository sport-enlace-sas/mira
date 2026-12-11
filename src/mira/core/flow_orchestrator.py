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
review_needs_deep_model: ContextVar[bool] = ContextVar("review_needs_deep_model", default=False)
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


def needs_deep_model(files: list[FileDiff]) -> bool:
    return any(
        domain_for_path(file.path)
        in {"authorization", "database", "identity", "infrastructure", "payments"}
        or {"migration", "migrations"}.intersection(PurePosixPath(file.path.casefold()).parts)
        for file in files
    )


# Behavioral boundaries take precedence over technical directories (a test, a
# database migration and its consumer often describe a single change).
_BEHAVIORS = {name for name, _ in _DOMAINS} - {"infrastructure", "authorization"}
_SUPPORT = {"shared", "database", "contracts", "trpc", "audit", "infrastructure", "authorization"}
_SYMBOL = re.compile(r"\b[A-Z][a-zA-Z0-9]{4,}\b")
_COMMON_SYMBOLS = {
    "String",
    "Promise",
    "Record",
    "Array",
    "Object",
    "Error",
    "Module",
    "Injectable",
    "Controller",
    "Service",
    "Request",
    "Response",
    "Date",
    "Logger",
    "Buffer",
    "Boolean",
}


def changed_symbols(file: FileDiff) -> set[str]:
    symbols = set()
    for hunk in file.hunks:
        for line in hunk.content.splitlines():
            if line.startswith(("+", "-", "@@")):
                symbols.update(_SYMBOL.findall(line))
    return symbols - _COMMON_SYMBOLS


def assign_flow_domains(files: list[FileDiff]) -> dict[str, str]:
    initial = {file.path: domain_for_path(file.path) for file in files}
    primary: dict[str, set[str]] = {}
    for file in files:
        domain = initial[file.path]
        if domain in _BEHAVIORS:
            primary.setdefault(domain, set()).update(changed_symbols(file))
    for file in files:
        domain = initial[file.path]
        if domain not in _SUPPORT:
            continue
        symbols = changed_symbols(file)
        ranked = sorted(
            ((len(symbols & related), name) for name, related in primary.items()), reverse=True
        )
        if ranked and ranked[0][0] and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
            initial[file.path] = ranked[0][1]
        elif len(primary) == 1 and domain in {"contracts", "database", "trpc", "audit"}:
            initial[file.path] = next(iter(primary))
        else:
            initial[file.path] = "shared"
    return initial


def _range_at(start: int, length: int) -> str:
    return f"{start},{length}"


def _split_hunk(
    hunk: HunkInfo, budget: int, count: Callable[[str], int], *, split_lines: bool = False
) -> list[HunkInfo]:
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

    # Reserve the synthetic range header inside the budget of every partial hunk.
    if split_lines:
        budget = max(
            1,
            budget
            - count(
                f"@@ -{old_start + hunk.source_length},1 +{new_start + hunk.target_length},1 @@\n"
            )
            - 8,
        )
    for line in lines:
        cost = count(line)
        if split_lines and cost > budget and line[:1] in {" ", "+", "-"}:
            emit()
            prefix = line[0]
            source_len, target_len = int(prefix != "+"), int(prefix != "-")
            header = f"@@ -{old_start},{source_len} +{new_start},{target_len} @@\n"
            value = line[1:].removesuffix("\n")
            start = 0
            while start < len(value):
                # A substring is cut on a Unicode boundary. All fragments point at the
                # original line; no Git line is invented by a long single-line edit.
                end = min(len(value), start + max(1, budget))
                while end > start + 1 and count(prefix + value[start:end] + "\n") > budget:
                    end = start + max(1, (end - start) // 2)
                parts.append(
                    HunkInfo(
                        old_start,
                        source_len,
                        new_start,
                        target_len,
                        header + prefix + value[start:end] + "\n",
                    )
                )
                start = end
            old_start += source_len
            new_start += target_len
            continue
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


# Safety floor for every exact audit, including pre-pilot PRs.
BATCH_BUDGET = 48_000


def _behavior_name(path: str) -> str:
    name = PurePosixPath(path).stem.lower()
    return re.sub(r"(?:[._-](?:spec|test|e2e|unit|integration))+$", "", name)


def _pack_behavior(entries: list[tuple[FileDiff, int]], limit: int) -> list[ReviewChunk]:
    """Keep an implementation and its tests together if the unit fits.
    Pack largest families first, filling gaps without crossing flow boundaries.
    """
    families: dict[str, list[tuple[FileDiff, int]]] = defaultdict(list)
    for file, cost in entries:
        families[_behavior_name(file.path)].append((file, cost))
    units = []
    for family in families.values():
        if len({f.path for f, _ in family}) < len(family) or sum(n for _, n in family) > limit:
            units.extend([[entry] for entry in family])
        else:
            units.append(family)
    batches: list[ReviewChunk] = []
    seen: list[set[str]] = []
    for unit in sorted(units, key=lambda u: -sum(n for _, n in u)):
        cost = sum(n for _, n in unit)
        paths = {f.path for f, _ in unit}
        slot = next(
            (
                i
                for i, batch in enumerate(batches)
                if batch.token_estimate + cost <= limit and not seen[i].intersection(paths)
            ),
            None,
        )
        if slot is None:
            slot = len(batches)
            batches.append(ReviewChunk())
            seen.append(set())
        batches[slot].files.extend(f for f, _ in unit)
        batches[slot].token_estimate += cost
        seen[slot].update(paths)
    return batches


def plan_flow_chunks(
    files: list[FileDiff],
    max_context: int,
    count: Callable[[str], int],
    *,
    assignments: dict[str, str] | None = None,
) -> list[tuple[str, ReviewChunk]]:
    """Build bounded batches per domain. Files may span batches and never disappear."""
    limit = max(1, max_context - min(12_000, max_context // 3))
    limit = min(limit, BATCH_BUDGET)
    if assignments is not None:
        limit = min(limit, max(1, max_context // 2))
    domains: dict[str, list[tuple[FileDiff, int]]] = defaultdict(list)

    for file in files:
        domain = assignments[file.path] if assignments is not None else domain_for_path(file.path)
        overhead = count(file.path) + 100
        hunk_budget = max(1, limit - overhead)
        if overhead + sum(count(hunk.content) for hunk in file.hunks) <= limit:
            size = overhead + sum(count(hunk.content) for hunk in file.hunks)
            domains[domain].append((file, size))
            continue

        gathered: list[HunkInfo] = []
        size = overhead
        for hunk in file.hunks:
            for part in _split_hunk(hunk, hunk_budget, count, split_lines=True):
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
        if (
            assignments is not None
            and sum(n for _, n in entries) > limit
            and len({f.path for f, _ in entries}) == len(entries)
        ):
            planned.extend((domain, chunk) for chunk in _pack_behavior(entries, limit))
            continue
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


def split_failed_batch(chunk: ReviewChunk, count: Callable[[str], int]) -> list[ReviewChunk]:
    """Bisect one failed batch. Never discard a sibling, range or long line."""
    files = chunk.files
    if not files:
        return []
    if len(files) > 1:
        mid = len(files) // 2
        halves = [files[:mid], files[mid:]]
    else:
        file = files[0]
        hunks = file.hunks
        if not hunks:
            return []
        if len(hunks) == 1:
            cost = count(hunks[0].content)
            if cost < 256:
                return []
            hunks = _split_hunk(hunks[0], cost // 2, count, split_lines=True)
            if len(hunks) < 2:
                return []
        mid = len(hunks) // 2
        halves = [[replace(file, hunks=hunks[:mid])], [replace(file, hunks=hunks[mid:])]]
    return [
        ReviewChunk(
            files=part,
            token_estimate=sum(
                count(f.path) + 100 + sum(count(h.content) for h in f.hunks) for f in part
            ),
        )
        for part in halves
    ]
