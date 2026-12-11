"""Read bounded, numbered source from immutable commits for finding verification."""

from __future__ import annotations

import asyncio
import posixpath
import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import PurePosixPath

from mira.core.file_filter import _matches_any_pattern
from mira.core.file_types import language_from_path
from mira.core.related_review_context import RelatedContext
from mira.index.jit_context import _candidates_js, extract_import_candidates
from mira.models import PRInfo
from mira.security.secrets_scan import _SECRET_PATTERNS

CODE_EXTENSIONS = r"(?:[mc]?[jt]sx?|py|go|java|kt|rs|cs|rb|php|sql|graphql|proto)"
_CODE = re.compile(r"[\w@().\[\]/+-]{1,400}\." + CODE_EXTENSIONS + r"\Z", re.ASCII)
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_NON_CODE = re.compile(
    r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|//.*|/\*.*|\s+#.*"""
)
_IGNORED = {"node_modules", "vendor", "build", "dist", "generated", "__snapshots__", "secrets"}
_IMPORT = re.compile(
    r"""^[ \t]*(?:import|export)\s+(?:type\s+)?([\w$]+\s*,?\s*)?"""
    r"""(?:\{([^{};]{0,4000})\}|\*\s+as\s+([\w$]+))?\s*from\s*['"](\.{1,2}/[\w./@-]+)['"]""",
    re.MULTILINE,
)
_DECLARATION = re.compile(
    r"\b(?:const|let|var|class|interface|type|enum|function|def|fn|func|struct)\s+([A-Za-z_$][\w$]*)"
)
_PROPERTY = re.compile(r"(?:^|[{,;(])\s*([A-Za-z_$][\w$]*)\s*\??\s*:(?!:)")
_REPO_PART = re.compile(r"[\w.-]{1,100}\Z", re.ASCII)
_PIN = re.compile(r"[0-9a-f]{40}\Z")


def git_source_lines(text: str) -> list[str]:
    """Git numbers LF-delimited lines. Unicode separators inside literals stay on that line."""
    if not text:
        return []
    return [line.removesuffix("\r") for line in text.removesuffix("\n").split("\n")]


def valid_pin(owner: str, repo: str, sha: str) -> bool:
    return bool(_PIN.fullmatch(sha)) and all(
        _REPO_PART.fullmatch(part) and part not in (".", "..") for part in (owner, repo)
    )


class FindingEvidenceReader:
    """Share exact-commit file and tree reads within one review only."""

    def __init__(
        self,
        provider,
        exclude_patterns: Sequence[str] = (),
        ignored_path: Callable[[str], object] | None = None,
    ):
        self.provider = provider
        self.exclude_patterns = list(exclude_patterns)
        self.ignored_path = ignored_path
        self._trees: dict[tuple, set[str]] = {}
        self._sources: dict[tuple, str] = {}
        self._lock = asyncio.Lock()

    def allowed(self, path: str, *, own: bool = True) -> bool:
        parts = path.split("/")
        return bool(
            _CODE.fullmatch(path)
            and all(p and not p.startswith(".") and p.lower() not in _IGNORED for p in parts)
            and not path.endswith((".min.js", ".min.css"))
            and not _matches_any_pattern(path, self.exclude_patterns)
            and not (own and self.ignored_path and self.ignored_path(path))
        )

    async def tree(self, pr: PRInfo, sha: str) -> set[str]:
        key = (pr.platform, pr.owner, pr.repo, sha)
        async with self._lock:
            if key not in self._trees:
                paths = await self.provider.get_repo_tree(pr, sha)
                if not paths or len(paths) > 100_000:
                    raise ValueError("Repository tree unavailable")
                self._trees[key] = set(paths)
            return self._trees[key]

    async def source(self, pr: PRInfo, sha: str, path: str) -> str:
        key = (pr.platform, pr.owner, pr.repo, sha, path)
        async with self._lock:
            if key not in self._sources:
                source = await self.provider.get_file_content(pr, path, sha)
                if (
                    not source
                    or len(source) > 256_000
                    or "\0" in source
                    or _PRIVATE_KEY.search(source)
                ):
                    raise ValueError("Source unavailable within evidence limit")
                if len(self._sources) >= 48:
                    self._sources.pop(next(iter(self._sources)))
                self._sources[key] = source
            return self._sources[key]


def source_imports(path: str, source: str, tree: set[str]) -> dict[str, dict[str, str]]:
    """Resolve relative module bindings, including NodeNext .js specifiers in TS."""
    language = language_from_path(path)
    result: dict[str, dict[str, str]] = {}
    if language not in {"javascript", "typescript"}:
        candidates = extract_import_candidates(source, language, path, tree)
        return {candidate: {} for candidate in candidates if candidate in tree}
    body_names = set(re.findall(r"[\w$]+", _IMPORT.sub("", source)))
    for match in _IMPORT.finditer(source):
        default, named, namespace, specifier = match.groups()
        base = posixpath.normpath(posixpath.join(posixpath.dirname(path), specifier))
        if base.startswith("../"):
            continue
        candidates = _candidates_js(specifier, path)
        suffix = PurePosixPath(base).suffix
        if suffix in {".mjs", ".cjs", ".mts", ".cts"}:
            candidates.append(base)
        for alt in {
            ".js": (".ts", ".tsx"),
            ".jsx": (".tsx",),
            ".mjs": (".mts",),
            ".cjs": (".cts",),
        }.get(suffix, ()):
            candidates.append(str(PurePosixPath(base).with_suffix(alt)))
        matches = set(candidates) & tree
        if len(matches) != 1:
            continue
        bindings = {}
        for item in (named or "").split(","):
            parts = item.strip().removeprefix("type ").split()
            if parts:
                bindings[parts[-1]] = parts[0]
        for item in (default, namespace):
            if item:
                name = item.strip().rstrip(",").strip()
                bindings[name] = name
        if match[0].lstrip().startswith("export") or body_names.intersection(bindings):
            result.setdefault(matches.pop(), {}).update(bindings)
    return result


def declarations(lines: list[str], names: set[str]) -> dict[str, int]:
    found: dict[str, int] = {}
    in_comment = False
    for number, line in enumerate(lines, 1):
        stripped = line.lstrip()
        if in_comment or stripped.startswith("/*"):
            in_comment = "*/" not in stripped
            continue
        if len(line) > 400 or stripped.startswith(("//", "#", "--")):
            continue

        # Keep quoted property names, but never match a declaration inside a
        # string literal, comment or log message.
        def mask(match):
            if match[0][0] in "\"'" and match.string[match.end() :].lstrip().startswith(":"):
                return match[0][1:-1]
            return " "

        code = _NON_CODE.sub(mask, line)
        for name in _DECLARATION.findall(code) + _PROPERTY.findall(code):
            if name in names:
                found.setdefault(name, number)
    return found


def snippet(
    pr: PRInfo,
    sha: str,
    path: str,
    lines: list[str],
    number: int,
    name: str = "",
    *,
    before: int = 2,
    after: int = 6,
) -> RelatedContext | None:
    if not 1 <= number <= len(lines) or not lines[number - 1].strip():
        return None
    start, stop = max(1, number - before), min(len(lines), number + after)
    excerpt = {}
    remaining = 2200
    for n in sorted(range(start, stop + 1), key=lambda n: abs(n - number)):
        line = lines[n - 1]
        if len(line) > 400 or any(pattern.search(line) for pattern, _, _ in _SECRET_PATTERNS):
            if n == number:
                return None
            continue
        item = f"{n}: {line}"
        if len(item) <= remaining:
            excerpt[n] = item
            remaining -= len(item) + 1
    text = "\n".join(excerpt[n] for n in sorted(excerpt))
    return RelatedContext(f"{pr.owner}/{pr.repo}", sha, path, text, "reference", name, number)


def local_uses(pr, sha, path, lines, names):
    """Connect a discovered contract to its fixture binding and observed call."""
    refs = []
    bindings = declarations(lines, set(names))
    for name in names[:3]:
        if name in bindings:
            ref = snippet(pr, sha, path, lines, bindings[name], name, before=1, after=1)
            if ref:
                refs.append(ref)
        call = re.compile(rf"(?<![\w$]){re.escape(name)}\s*\(")
        best = None
        for index, line in enumerate(lines):
            if not call.search(_NON_CODE.sub(" ", line)):
                continue
            adjacent = "\n".join(lines[index : index + 3])
            # A denial guard can short-circuit before the result is validated.
            # Prefer a call which actually consumes or asserts the returned value.
            rank = (
                not re.search(r"\.rejects\b|\.toThrow\b", adjacent),
                bool(re.search(r"\.resolves\b|\b(?:return|assert)\b|\.toEqual\b", adjacent)),
            )
            if best is None or rank > best[0]:
                best = (rank, index + 1)
        if best:
            ref = snippet(pr, sha, path, lines, best[1], name, before=2, after=3)
            if ref:
                refs.append(ref)
    return refs


def contract_assertion(pr, sha, path, source, contract, tree, symbols, fields):
    """Select a test assertion using the observed contract and its named field."""
    imports = source_imports(path, source, tree).get(contract, {})
    bindings = {local for local, exported in imports.items() if exported in symbols}
    if not bindings:
        return None
    lines = source.splitlines()
    best = None
    for index, line in enumerate(lines):
        if not re.search(r"\b(?:expect|assert\w*)\s*\(", _NON_CODE.sub(" ", line)):
            continue
        statement = " ".join(lines[index : index + 3])
        if not bindings.intersection(re.findall(r"[\w$]+", statement)):
            continue
        setup = " ".join(lines[max(0, index - 2) : index + 1])
        matched = fields.intersection(re.findall(r"[\w$]+", setup))
        if not matched:
            continue
        # When both a normal example and a rejection exist, keep the field
        # removal and its checked outcome in the same numbered excerpt.
        rank = (
            bool(re.search(r"\b(?:false|raises|rejects|toThrow)\b", statement)),
            bool(matched.intersection(re.findall(r"[\w$]+", line))),
        )
        if best is None or rank > best[0]:
            best = (rank, index + 1)
    return snippet(pr, sha, path, lines, best[1], before=2, after=2) if best else None


def bounded_sources(refs: list[RelatedContext], budget: int = 4000) -> list[RelatedContext]:
    """Share line ranges and location overhead when evidence comes from one file."""
    grouped: dict[tuple, dict[int, str]] = {}
    originals: dict[tuple, RelatedContext] = {}
    caller_lines: dict[tuple, set[int]] = {}
    for ref in refs:
        key = (ref.repository, ref.sha, ref.path)
        existing = grouped.get(key, {})
        additions = {}
        for row in ref.excerpt.split("\n") if ref.excerpt else ():
            number = int(row.split(":", 1)[0])
            if number not in existing:
                additions[number] = row
        cost = sum(len(row) + 1 for row in additions.values())
        if key not in grouped:
            cost += len(ref.path) + len(ref.repository) + 60
        if cost <= budget:
            originals.setdefault(key, ref)
            grouped.setdefault(key, {}).update(additions)
            if ref.caller_lines:
                caller_lines.setdefault(key, set()).update(ref.caller_lines)
            budget -= cost
    return [
        replace(
            originals[key],
            excerpt="\n".join(lines[n] for n in sorted(lines)),
            caller_lines=tuple(sorted(n for n in caller_lines.get(key, ()) if n in lines)),
        )
        for key, lines in grouped.items()
    ]
