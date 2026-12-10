"""Find explicit relative navigation destinations in the changed side of a web patch."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

from mira.models import FileDiff

# Query values can identify users or individual records. Only the screen path is public.
_LITERAL = r"""['"\x60](/(?!/)[A-Za-z0-9_./~-]*)(?=['"\x60?#])"""
_CONSTANT = re.compile(r"\b(?:const|let)\s+(\w+)\s*=\s*" + _LITERAL)
_NAVIGATION = re.compile(
    r"""\b(?:href\s*[:=]\s*\{?|(?:router\.(?:push|replace)|navigate|redirect)\s*\()\s*"""
)
_HELPER = re.compile(r"\b(?:function|const)\s+(\w*(?:Href|Route|Url|Path))\b", re.I)
_CALL = re.compile(r"([a-zA-Z_$][\w$]*)\s*\(")
_TARGET = re.compile(_LITERAL + r"|([a-zA-Z_$][\w$]*)")
_APP = re.compile(r"(?:^|/)apps/(?:(?:frontends|backends)/)?([^/]+)/")
_APP_PAGE = re.compile(rb"(?:^|/)app/(?:.*/)?page\.[jt]sx?$")
_PAGES_MODULE = re.compile(rb"(?:^|/)pages/.+\.[jt]sx?$")
_NEXT_CONFIG = re.compile(rb"^((?:.*/)?)(?:next\.config\.(?:[cm]?[jt]s)|next-env\.d\.ts)$")


def registered_web_files(tree_names: bytes) -> tuple[str, ...]:
    """Keep page entry points from the reviewed head, without opening their content."""
    files = tree_names.split(b"\0")
    # A directory named pages is also common in React Router apps. Only Next's
    # own pages/ and src/pages/ roots establish file-based Pages Router routes.
    roots = {match[1] for name in files if (match := _NEXT_CONFIG.match(name))}
    page_dirs = tuple(root + folder for root in roots for folder in (b"pages/", b"src/pages/"))
    return tuple(
        name.decode("utf-8", errors="replace")
        for name in files
        if _APP_PAGE.search(name) or (name.startswith(page_dirs) and _PAGES_MODULE.search(name))
    )


def app_root_for_path(path: str) -> str:
    match = _APP.search(path)
    if match:
        return path[: match.end() - 1]
    # Repositories can also keep apps under ui/, packages/, or another directory.
    # Keep the prefix so a sibling app cannot supply evidence for this one's route.
    if path.startswith(("src/", "pages/", "app/")):
        return ""
    prefix = re.match(r"^(.*?)/(?:src|pages|app)/", path)
    return prefix[1] if prefix else ""


def navigation_helpers_by_app(files: Iterable[FileDiff]) -> dict[str, set[str]]:
    """Only a helper actually used in navigation can identify an affected screen."""
    used: dict[str, set[str]] = defaultdict(set)
    for file in files:
        if not file.path.lower().endswith((".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte")):
            continue
        for hunk in file.hunks:
            for line in hunk.content.splitlines():
                if line[:1] not in {" ", "+"}:
                    continue
                for nav in _NAVIGATION.finditer(line):
                    if call := _CALL.match(line, nav.end()):
                        used[app_root_for_path(file.path)].add(call[1])
    return used


def changed_navigation_targets(file: FileDiff, used_helpers: set[str]) -> set[str]:
    if not file.path.lower().endswith((".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte")):
        return set()
    result = set()
    for hunk in file.hunks:
        target_lines = [line for line in hunk.content.splitlines() if line[:1] in {" ", "+"}]
        targets = "\n".join(line[1:] for line in target_lines)
        constants = dict(_CONSTANT.findall(targets))
        changed_constants = {
            match[1]
            for line in target_lines
            if line.startswith("+")
            for match in _CONSTANT.finditer(line[1:])
        }
        helper = False
        for raw in target_lines:
            line = raw[1:]
            if re.search(r"\bfunction\s+\w+|\bconst\s+\w+\s*=\s*(?:async\s*)?\(", line):
                declaration = _HELPER.search(line)
                helper = bool(declaration and declaration[1] in used_helpers)
            positions = [m.end() for m in _NAVIGATION.finditer(line)]
            if helper:
                positions.extend(m.end() for m in re.finditer(r"\breturn\s+", line))
            for pos in positions:
                match = _TARGET.match(line, pos)
                if not match or (raw[0] != "+" and match[2] not in changed_constants):
                    continue
                route = match[1] or constants.get(match[2])
                if route and "//" not in route and not {"..", "."}.intersection(route.split("/")):
                    result.add(route)
    return result
