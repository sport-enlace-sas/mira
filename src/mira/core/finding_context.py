"""Resolve likely callers and cited source at the finding's exact commit."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import PurePosixPath

from mira.core.related_review_context import RelatedContext
from mira.core.symbol_consumers import exported_symbols
from mira.models import FileChangeType, FileDiff, PRInfo

logger = logging.getLogger(__name__)
_SHA = re.compile("[0-9a-f]{40}")
# Only code references with an explicit line. Never dereference URLs, branches,
# arbitrary paths, or paths from a different repository named in a reply.
_LOCATION = re.compile(
    r"(?<![\w./-])([\w@\[\].-]+(?:/[\w@\[\].-]+)*\.(?:tsx?|jsx?|py|go|java|kt|rs))"
    r"(?::|#L)([1-9]\d{0,5})\b"
)
_CALL_HINT = re.compile(r"\b(?:use[A-Z][A-Za-z0-9_]{2,64}|[A-Za-z][A-Za-z0-9_]{4,70}(?=\s*\())\b")
_ENTRY_POINTS = {"page", "route", "layout", "index", "main", "get", "post", "patch", "delete"}


def symbol_hints(paths: list[str], text: str) -> list[str]:
    names = []
    for path in paths:
        names.extend(exported_symbols([FileDiff(path, FileChangeType.MODIFIED)]))
    # Property names, enum values and framework options occur across unrelated
    # applications. Only search for callable hints alongside exported symbols.
    for name in _CALL_HINT.findall(text[:12000]):
        if re.search("[a-z][A-Z]|[A-Z]_[A-Z]", name):
            names.append(name)
    return [n for n in dict.fromkeys(names) if n.lower() not in _ENTRY_POINTS][:24]


async def _cited_sources(provider, pr: PRInfo, sha: str, text: str) -> list[RelatedContext]:
    cites = list(dict.fromkeys(_LOCATION.findall(text[:6000])))[:4]
    if not cites or not callable(getattr(provider, "get_repo_tree", None)):
        return []
    tree = await provider.get_repo_tree(pr, sha)
    result = []
    for name, raw in cites:
        matches = [
            p
            for p in tree
            if (p == name or p.endswith("/" + name))
            and not p.startswith("/")
            and not any(part.startswith(".") for part in p.split("/"))
            and not re.search(r"(?:^|/)(?:node_modules|vendor|dist|__snapshots__|generated)/", p)
        ]
        if len(matches) != 1:
            continue
        path = matches[0]
        source = await provider.get_file_content(pr, path, sha)
        lines = source.splitlines()
        line = int(raw)
        if not 1 <= line <= len(lines):
            continue
        excerpt = "\n".join(
            f"{i + 1}: {lines[i][:240]}" for i in range(max(0, line - 3), min(len(lines), line + 5))
        )
        result.append(
            RelatedContext(f"{pr.owner}/{pr.repo}", sha, path, excerpt, "reference", "", line)
        )
    return result


async def finding_context(
    provider,
    pr: PRInfo,
    sha: str,
    paths: list[str],
    text: str,
    *,
    known: list[RelatedContext] | None = None,
    symbols: list[str] | None = None,
    reply: str = "",
    budget: int = 6400,
) -> tuple[list[RelatedContext], str]:
    """One bounded search per group of findings, with one additional caller hop.

    Source strings stay in memory. Only immutable location metadata belongs in
    a coverage manifest or a pending learning.
    """
    if not provider or not pr or not _SHA.fullmatch(sha):
        return [], "unavailable"
    own = f"{pr.owner}/{pr.repo}"
    names = dict.fromkeys((symbols or []) + symbol_hints(paths, text))
    hints = [n for n in names if n.lower() not in _ENTRY_POINTS][:36]
    known = known or []
    evidence: list[RelatedContext] = []
    status = "searched"
    lookup = getattr(provider, "find_consumer_uses", None)

    async def read(names: list[str]) -> list[RelatedContext]:
        if not names or not callable(lookup):
            return []
        rows = await lookup(pr.owner, pr.repo, sha, "", names)
        return [
            RelatedContext(own, sha, r["path"], r["excerpt"], r["kind"], r["symbol"], r["line"])
            for r in rows
            if r["symbol"] in names and r["kind"] in ("consumer", "test")
        ]

    try:
        async with asyncio.timeout(20):
            if reply:
                evidence.extend(await _cited_sources(provider, pr, sha, reply))
            direct = [
                r
                for r in known
                if r.symbol in hints
                and r.kind in ("consumer", "test")
                and (r.repository != own or r.sha == sha)
            ]
            seen = {r.symbol for r in direct if r.repository == own}
            extra = await read([name for name in hints if name not in seen])
            # Git traversal order is alphabetical. A match in a different app
            # must not displace the caller of the changed export.
            ordered = sorted(direct + extra, key=lambda r: hints.index(r.symbol))
            evidence.extend(ordered)
            # For hooks and wrappers the observable behavior often lives in
            # the parent component. Derive its name only from a real call site.
            wrappers = [
                r.path
                for r in ordered
                if r.repository == own
                and r.kind == "consumer"
                and (
                    PurePosixPath(r.path).suffix in (".tsx", ".jsx")
                    or (
                        r.symbol.startswith("use")
                        and PurePosixPath(r.path).suffix in (".ts", ".js")
                    )
                )
            ]
            parents = [
                name
                for name in symbol_hints(list(dict.fromkeys(wrappers))[:5], "")
                if name not in hints
            ]
            evidence.extend(await read(parents[:8]))
    except Exception as exc:
        logger.info("Supplementary finding evidence unavailable (%s)", type(exc).__name__)
        status = "partial"

    # Make space for call sites before spending the budget on test fixtures.
    selected = []
    locations = set()
    for ref in sorted(evidence, key=lambda r: r.kind == "test"):
        location = (ref.repository, ref.sha, ref.path, ref.line)
        if location in locations or not ref.excerpt or budget <= 0:
            continue
        cost = len(ref.excerpt) + len(ref.path) + 120
        if cost > budget:
            continue
        selected.append(ref)
        locations.add(location)
        budget -= cost
    return selected, status if selected or status == "partial" else "no_matches"
