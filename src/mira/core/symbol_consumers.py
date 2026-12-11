"""Locate direct uses of changed exported symbols in immutable Git trees."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import os
import re
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path

from mira.core.evidence_sources import _NON_CODE
from mira.models import FileDiff

_EXPORT = re.compile(
    r"\b(?:export\s+(?:default\s+)?(?:abstract\s+|async\s+|declare\s+)?(?:class|interface|type|enum|const|function)|(?:public|abstract)\s+class)\s+([A-Za-z_]\w*)"
)
_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".go", ".java")
_IDENTIFIER = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*\Z")


def exported_symbols(files: list[FileDiff]) -> list[str]:
    names: dict[str, None] = {}
    for file in files:
        if file.path.endswith(".sql"):
            # Schema consumers often retain the database identifier as a string literal.
            for hunk in file.hunks:
                for line in hunk.content.splitlines():
                    if line.startswith(("+", "-")):
                        for name in re.findall(
                            r'\b(?:TABLE|REFERENCES)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?(?:[\w"]+\.)?"?([A-Za-z_]\w*)',
                            line,
                            re.I,
                        ):
                            names[name] = None
            continue
        if not file.path.endswith(_EXTENSIONS) or any(
            word in file.path for word in (".test.", ".spec.", "/migrations/", ".d.ts")
        ):
            continue
        stem = Path(file.path).name.rsplit(".", 1)[0]
        if stem != "index":
            parts = [
                w
                for w in re.split(r"[-_.]", stem)
                if w not in {"interface", "util", "spec", "test"}
            ]
            if parts:
                name = "".join(w[:1].upper() + w[1:] for w in parts)
                if len(name) >= 4 and _IDENTIFIER.fullmatch(name):
                    names[name] = None
                    names[name[:1].lower() + name[1:]] = None
        for hunk in file.hunks:
            for line in hunk.content.splitlines():
                if line[:1] in {"+", "-", "@", " "}:
                    for name in _EXPORT.findall(line):
                        names[name] = None
    return list(names)


def _require_pin(owner: str, repo: str, sha: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or any(
        not re.fullmatch(r"[\w.-]+", x) or x in {".", ".."} for x in (owner, repo)
    ):
        raise ValueError("Invalid consumer identity")


def pinned_git(owner: str, repo: str, sha: str, token: str):
    """Open immutable objects without a checkout, hooks, submodules or repository commands."""
    _require_pin(owner, repo, sha)
    digest = hashlib.sha256(f"{owner}/{repo}@{sha}".casefold().encode()).hexdigest()
    root = Path(os.environ.get("MIRA_INDEX_DIR", "./data/indexes")) / "_consumer_objects"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = root / digest
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }

    def git(cwd, *args, auth=False, missing=False, input_data=None):
        child_env = env
        if auth:
            credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            child_env = {
                **env,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credential}",
            }
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "http.followRedirects=false", *args],
            cwd=cwd,
            env=child_env,
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=90,
        )
        if proc.returncode and not (missing and proc.returncode == 1):
            raise RuntimeError("Consumer Git read failed")
        return proc.stdout

    if not target.is_dir():
        # Share objects across revisions. An immutable mirror supplied by the
        # replay driver takes the earlier SHA-specific path outside this branch.
        repo_key = hashlib.sha256(f"{owner}/{repo}".casefold().encode()).hexdigest()
        target = root / repo_key
        target.mkdir(mode=0o700, exist_ok=True)
        with (target / ".mira-fetch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not (target / "HEAD").exists():
                git(target, "init", "--bare", "--quiet")
            ref = "refs/mira/" + sha
            known = git(target, "for-each-ref", "--format=%(objectname)", ref).strip()
            if known != sha.encode():
                git(
                    target,
                    "fetch",
                    "--depth=1",
                    "--no-tags",
                    "--no-recurse-submodules",
                    f"https://github.com/{owner}/{repo}.git",
                    f"{sha}:{ref}",
                    auth=True,
                )
    return partial(git, target)


def consumer_uses(
    owner: str,
    repo: str,
    sha: str,
    token: str,
    package: str,
    symbols: list[str],
    *,
    exclude: tuple[str, ...] = (),
    ignored_path: Callable[[str], object] | None = None,
) -> list[dict]:
    names = [name for name in symbols if _IDENTIFIER.fullmatch(name)]
    if not names:
        _require_pin(owner, repo, sha)
        return []
    git = pinned_git(owner, repo, sha, token)
    filters = [arg for name in ([package] if package else names) for arg in ("-e", name)]
    matches = git(
        "grep",
        "-Ilz",
        "-F",
        *filters,
        sha,
        "--",
        *["*" + ext for ext in _EXTENSIONS],
        missing=True,
    )
    paths = sorted(
        item[len(sha) + 1 :].decode("utf-8", errors="surrogateescape")
        for item in matches.split(b"\x00")
        if item
    )
    ignored = set(exclude)
    pattern = re.compile(r"(?<![\w$])(" + "|".join(map(re.escape, names)) + r")(?![\w$])")
    selected: dict[tuple[str, bool], tuple[tuple[int, ...], dict]] = {}
    for path in paths:
        if path in ignored or (ignored_path is not None and ignored_path(path)):
            continue
        source = git("show", f"{sha}:{path}").decode("utf-8", errors="replace")
        if not pattern.search(source):
            continue
        is_test = bool(
            re.search(r"(?:^|/)(?:tests?|__tests__)/|\.(?:spec|test)\.|_test\.go$|/test_", path)
        )
        for symbol, rank, line, excerpt in _calls_in_file(source, path, pattern, package):
            key = (symbol, is_test)
            if key in selected and selected[key][0] >= rank:
                continue
            selected[key] = (
                rank,
                {
                    "symbol": symbol,
                    "path": path,
                    "line": line,
                    "excerpt": excerpt,
                    "kind": "test" if is_test else "consumer",
                },
            )
    return [item for _, item in selected.values()]


def _calls_in_file(source: str, path: str, symbols: re.Pattern, package: str, *, code_only=False):
    """Prefer invoked or injected calls over type annotations and wiring."""
    lines = source.splitlines()
    bindings = {}
    if package and path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
        # A direct package import connects an alias to its exported declaration.
        for match in re.finditer(
            r"""(?:import|export)\s+(?:type\s+)?\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""", source
        ):
            if match[2] != package and not match[2].startswith(package + "/"):
                continue
            for part in match[1].split(","):
                terms = part.strip().removeprefix("type ").split()
                if terms and symbols.fullmatch(terms[0]):
                    bindings[terms[-1]] = terms[0]
        if not bindings:
            return
    else:
        bindings = {name: name for name in symbols.findall(source)}
    if not package:
        declared = set(
            re.findall(r"\b(?:class|interface|enum|type|function|def)\s+([\w$]+)", source)
        )
        bindings = {key: value for key, value in bindings.items() if value not in declared}
    if not bindings:
        return
    # Preserve positions so a mention inside a string can still be shown as
    # context, without treating it as an invoked import in a pinned verdict.
    code_lines = (
        [_NON_CODE.sub(lambda m: " " * len(m[0]), line) for line in lines] if code_only else lines
    )
    word = re.compile(r"(?<![\w$])(" + "|".join(map(re.escape, bindings)) + r")(?![\w$])")
    # Resolve dependency-injected members back to their explicit type.
    alias_to_symbol = {}
    anchors = {}
    for idx, line in enumerate(code_lines):
        for m in re.finditer(r"(?:this\.)?([\w$]+)\s*[?:]+\s*([\w$]+)", line):
            if m[2] in bindings and m[1] not in {"return", "case"}:
                alias_to_symbol[m[1]] = bindings[m[2]]
                anchors[m[1]] = idx
    call_names = {**bindings, **alias_to_symbol}
    called = re.compile(
        r"(?<![\w$])("
        + "|".join(map(re.escape, call_names))
        + r")(?![\w$])(?:\?\.|\.)([\w$]+)\s*\("
    )
    site: dict[str, tuple[int, int, int]] = {}
    jsx_sites: dict[str, list[int]] = {}
    domain_path = int(bool(re.search(r"(?:usecase|/jobs/|/handlers/|/consumers/)", path, re.I)))
    importance = int(
        bool(
            re.search(r"(?:payout|payment|reconcil|settlement|withdrawal|permissions?)", path, re.I)
        )
    )
    importing = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if importing or stripped.startswith(("import ", "import{", "export {", "export type {")):
            importing = "{" in (stripped if not importing else "{") and "}" not in stripped
            continue
        if stripped.startswith(("//", "/*", "*", "#")):
            continue
        code = code_lines[idx]
        occurrences = [
            (
                bindings[m[1]],
                2
                if code[m.start() : m.end()] == m[1] and re.match(r"\s*\(", code[m.end() :])
                else 1,
                idx,
            )
            for m in word.finditer(line)
        ]
        if path.endswith((".tsx", ".jsx")) and "<" in code:
            for match in word.finditer(code):
                if (
                    match.start()
                    and code[match.start() - 1] == "<"
                    and match[1][0].isupper()
                    and (not code[match.end() :] or code[match.end()] in " />\t")
                ):
                    symbol = bindings[match[1]]
                    sites = jsx_sites.setdefault(symbol, [])
                    if len(sites) < 3:
                        sites.append(idx)
                    occurrences.append((symbol, 3, idx))
        for m in called.finditer(code):
            occurrences.append((call_names[m[1]], 4, anchors.get(m[1], idx)))
        for symbol, strength, anchor in occurrences:
            # Merely declaring a class/function in the defining file is not a consumer.
            if re.search(
                r"\b(?:class|interface|type|function|def)\s+" + re.escape(symbol) + r"\b", line
            ):
                continue
            if symbol not in site or site[symbol][0] < strength:
                site[symbol] = (strength, idx, anchor)
    for symbol, (strength, idx, anchor) in site.items():
        window = sorted(
            {
                i
                for center in (anchor, idx)
                for i in range(max(0, center - 1), min(len(lines), center + 4))
            }
        )
        if strength == 3 and symbol in jsx_sites:
            # A parent can mount the same component in several modes. Include
            # the keys and props of each opening, not just the first mode.
            window = sorted(
                {i for start in jsx_sites[symbol] for i in range(start, min(len(lines), start + 6))}
            )
        excerpt = "\n".join(f"{i + 1}: {lines[i][:400]}" for i in window)
        if strength == 3:
            excerpt = excerpt[:1800]
        yield symbol, (strength, domain_path, importance), idx + 1, excerpt
