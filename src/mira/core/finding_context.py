"""Resolve likely callers and cited source at the finding's exact commit."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import replace
from pathlib import PurePosixPath

from mira.core.evidence_sources import (
    CODE_EXTENSIONS,
    FindingEvidenceReader,
    bounded_sources,
    contract_assertion,
    declarations,
    local_uses,
    snippet,
    source_imports,
    valid_pin,
)
from mira.core.related_review_context import RelatedContext
from mira.core.symbol_consumers import exported_symbols
from mira.models import FileChangeType, FileDiff, PRInfo, ReviewComment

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


_IDENT = r"[A-Za-z_$][A-Za-z0-9_$]{1,63}"
_QUOTED_NAME = re.compile(rf"""[`'"]({_IDENT})[`'"]""")
_FIELD_NAME = re.compile(
    rf"\b({_IDENT})\s+(?:field|property|column)\b|\b(?:field|property|column|campo)\s+({_IDENT})\b",
    re.I,
)
_MEMBER_CALL = re.compile(rf"\.\s*({_IDENT})\s*\(")
_ARGUMENT = re.compile(rf"[(:,<]\s*({_IDENT})\s*[,.)>\]]")
_URL = re.compile(r"\S*://\S+")
_TEST_REQUEST = re.compile(r"\b(?:tests?|specs?|pruebas?)\b", re.I)
_SOURCE_LINE = re.compile(
    rf"(?<![\w./-])([\w@\[\].-]+(?:/[\w@\[\].-]+)*\.{CODE_EXTENSIONS})(?::|#L)([1-9]\d{{0,5}})\b"
)


def _requested_names(text: str) -> list[str]:
    quoted = _QUOTED_NAME.findall(text)
    fields = [left or right for left, right in _FIELD_NAME.findall(text)]
    names = quoted + fields or [
        s for s in re.findall(rf"\b{_IDENT}\b", text) if re.search(r"[a-z][A-Z]|\w_\w", s)
    ]
    generic = {
        "a",
        "an",
        "the",
        "in",
        "of",
        "is",
        "was",
        "this",
        "required",
        "missing",
        "null",
        "true",
        "false",
    }
    return [n for n in dict.fromkeys(names) if n.lower() not in generic][:12]


async def missing_finding_context(
    provider,
    pr: PRInfo,
    sha: str,
    finding: ReviewComment,
    reason: str,
    *,
    known: list[RelatedContext] | None = None,
) -> tuple[list[RelatedContext], str]:
    """Inspect a single verifier's evidence gap at the reviewed commit."""
    if not pr or not provider or sha != pr.head_sha or not valid_pin(pr.owner, pr.repo, sha):
        return [], "unavailable"
    reader = (
        provider if isinstance(provider, FindingEvidenceReader) else FindingEvidenceReader(provider)
    )
    if not reader.allowed(finding.path):
        return [], "unavailable"
    reason = _URL.sub(" ", reason[:2000])
    claim = _URL.sub(" ", f"{finding.title[:300]}\n{finding.body[:1200]}")
    claim_names = _requested_names(claim)
    claimed_fields = {left or right for left, right in _FIELD_NAME.findall(claim.replace("`", ""))}
    fields = [name for name in claim_names if name in claimed_fields]
    names = list(dict.fromkeys(fields + _requested_names(reason) + claim_names))[:12]
    cites = list(dict.fromkeys(_SOURCE_LINE.findall(reason + "\n" + claim)))[:8]
    if not names and not cites:
        return [], "no_matches"
    try:
        async with asyncio.timeout(15):
            return await _inspect_missing(
                reader,
                pr,
                sha,
                finding,
                names,
                cites,
                known or [],
                fields,
                bool(_TEST_REQUEST.search(reason)),
            )
    except Exception as exc:
        logger.info("Targeted finding evidence unavailable (%s)", type(exc).__name__)
        return [], "unavailable"


async def _inspect_missing(reader, pr, sha, finding, names, cites, known, fields, need_test):
    tree = await reader.tree(pr, sha)
    if finding.path not in tree:
        return [], "unavailable"
    anchor = await reader.source(pr, sha, finding.path)
    lines = anchor.splitlines()
    anchor_ref = snippet(pr, sha, finding.path, lines, finding.line, before=16, after=3)
    if not anchor_ref:
        return [], "unavailable"

    refs = []
    read_paths = {(pr.owner, pr.repo, sha, finding.path)}
    incomplete = False

    async def read(repo, pin, path):
        nonlocal incomplete
        key = (repo.owner, repo.repo, pin, path)
        if key not in read_paths and len(read_paths) >= 9:
            incomplete = True
            return ""
        read_paths.add(key)
        try:
            return await reader.source(repo, pin, path)
        except Exception:
            incomplete = True
            return ""

    # A file mentioned by the verifier must resolve unambiguously in this tree.
    # Repositories/refs are never taken from model text.
    for path, raw_line in cites:
        if not reader.allowed(path):
            continue
        if path not in tree and "/" not in path:
            matches = [p for p in tree if p.endswith("/" + path) and reader.allowed(p)]
            if len(matches) == 1:
                path = matches[0]
        number = int(raw_line)
        if path in tree and (path != finding.path or abs(number - finding.line) > 6):
            source = await read(pr, sha, path)
            ref = snippet(pr, sha, path, source.splitlines(), number)
            if ref:
                refs.append(ref)

    # Only pre-authorized related sources may cross the repository boundary.
    # Re-read their pinned source instead of relabeling an old excerpt.
    for previous in known[:128]:
        owner, _, repo = previous.repository.partition("/")
        own = (owner.casefold(), repo.casefold()) == (pr.owner.casefold(), pr.repo.casefold())
        if (
            previous.symbol not in names
            or previous.line < 1
            or previous.kind == "pending"
            or owner.casefold() != pr.owner.casefold()
            or not valid_pin(owner, repo, previous.sha)
            or (own and previous.sha != sha)
            or not reader.allowed(previous.path, own=own)
            or (own and previous.path == finding.path and abs(previous.line - finding.line) <= 6)
        ):
            continue
        target = pr if own else replace(pr, owner=owner, repo=repo)
        source = await read(target, previous.sha, previous.path)
        ref = snippet(
            target, previous.sha, previous.path, source.splitlines(), previous.line, previous.symbol
        )
        if ref and re.search(rf"\b{re.escape(previous.symbol)}\b", ref.excerpt):
            refs.append(ref)

    wanted = set(names)
    anchor_calls = list(dict.fromkeys(_MEMBER_CALL.findall(anchor)))[:64]
    direct = source_imports(finding.path, anchor, tree)
    imports = sorted(
        (p for p in direct if reader.allowed(p)),
        key=lambda p: (
            not wanted.intersection(direct[p]),
            PurePosixPath(p).parent != PurePosixPath(finding.path).parent,
        ),
    )
    # First visit actual imports of the finding. A second hop requires a
    # binding used by a matching declaration or call site in the first file.
    queue = [(p, list(direct[p].values()), [], 1) for p in imports[:4]]
    visited = {finding.path}
    found = {r.symbol for r in refs}
    while queue and not (wanted and wanted <= found):
        path, linked, trail, depth = queue.pop(0)
        if path in visited:
            continue
        visited.add(path)
        source = await read(pr, sha, path)
        if not source:
            continue
        lines = source.splitlines()
        priorities = list(dict.fromkeys(names + (anchor_calls if depth == 1 else []) + linked))
        sites = declarations(lines, set(priorities))
        local = []
        for name in priorities:
            if name in sites:
                ref = snippet(pr, sha, path, lines, sites[name], name, before=0, after=6)
                if ref:
                    local.append(ref)
            if len(local) == 6:
                break
        requested = [r for r in local if r.symbol in wanted]
        if requested:
            found.update(r.symbol for r in requested)
            refs.extend(requested + trail)
        # An invoked method in a large module is already linked by its own
        # declaration. The module's initializer can cover unrelated routes.
        is_caller = depth == 1 and any(r.symbol in anchor_calls for r in requested)
        if requested and not is_caller:
            dependencies = [r for r in local if r.symbol in linked]
            dependencies.sort(key=lambda r: not wanted.intersection(_ARGUMENT.findall(r.excerpt)))
            refs.extend(dependencies)
            # Resolve types nested inside a contract, e.g. array(itemView).
            args = set(_ARGUMENT.findall("\n".join(r.excerpt for r in local)))
            nested = declarations(lines, args - set(sites))
            for name, number in list(nested.items())[:3]:
                ref = snippet(pr, sha, path, lines, number, name)
                if ref:
                    refs.append(ref)
        if depth == 1 and local:
            hops = []
            for imported, bindings in source_imports(path, source, tree).items():
                if not reader.allowed(imported):
                    continue
                dependency = {}
                for ref in local:
                    for name in re.findall(_IDENT, ref.excerpt):
                        if name in bindings:
                            dependency.setdefault(bindings[name], ref)
                if dependency:
                    hops.append(
                        (imported, list(dependency), list(dict.fromkeys(dependency.values())), 2)
                    )
            hops.sort(key=lambda hop: min(local.index(ref) for ref in hop[2]))
            queue[:0] = hops[:3]

    # Definitions elsewhere in the same file can answer a concrete request.
    # The original fixture/hunk alone is never counted as a successful lookup.
    anchor_lines = anchor.splitlines()
    for name, number in declarations(anchor_lines, wanted).items():
        captured_caller = name in anchor_calls and any(r.symbol == name for r in refs)
        if abs(number - finding.line) > 6 and not captured_caller:
            ref = snippet(pr, sha, finding.path, anchor_lines, number, name)
            if ref:
                refs.append(ref)
    if not refs:
        return [], "partial" if incomplete else "no_matches"
    # Check only same-directory tests of an actual, linked declaration. A
    # matching filename alone never establishes that this test uses the source.
    focused = [ref for ref in refs if ref.symbol in fields and ref.path != finding.path]
    tests = []
    if need_test:
        contracts = dict.fromkeys(
            ref.path
            for ref in (focused or refs)
            if ref.sha == sha
            and ref.repository == f"{pr.owner}/{pr.repo}"
            and ref.path != finding.path
        )
        for contract in list(contracts)[:2]:
            file = PurePosixPath(contract)
            symbols = {r.symbol for r in refs if r.path == contract}
            for tag in ("spec", "test"):
                path = str(file.with_name(f"{file.stem}.{tag}{file.suffix}"))
                if path == finding.path or path not in tree or not reader.allowed(path):
                    continue
                source = await read(pr, sha, path)
                ref = contract_assertion(
                    pr, sha, path, source, contract, tree, symbols, set(fields) or wanted
                )
                if ref:
                    tests.append(ref)
                    break
            if tests:
                break
    methods = list(dict.fromkeys(r.symbol for r in refs if r.symbol in anchor_calls))
    uses = local_uses(pr, sha, finding.path, anchor_lines, methods)
    selected = bounded_sources([*(focused[:1] or refs[:1]), *tests, anchor_ref, *uses, *refs])
    return selected, "partial" if incomplete else "searched"
