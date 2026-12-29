"""Read the immutable npm implementation behind an unresolved application call.

The checkout is never installed or executed. Only direct imports declared in the
owning workspace and resolved by its exact lock are eligible for a registry read.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import posixpath
import re
import tarfile
import time
import zlib
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import httpx
import yaml

from mira.core.pinned_finding_tree import redact_evidence
from mira.core.related_review_context import RelatedContext

_JS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_IMPORT = re.compile(
    r"""^\s*(?:import|export)\s+(?!type\b)([^;'"]{1,900}?)\s+from\s*['"]([^'"]+)['"]""", re.M
)
_PACKAGE = re.compile(
    r"(?P<name>(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*)(?:/(?P<sub>[\w./-]+))?", re.ASCII
)
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", re.ASCII)
_MAX_COMPRESSED = 5 * 1024 * 1024
_MAX_ARCHIVE = 24 * 1024 * 1024
_MAX_FILE = 256 * 1024


@dataclass
class PackageEvidence:
    record: dict = field(default_factory=dict)
    local: list[RelatedContext] = field(default_factory=list)
    package: list[RelatedContext] = field(default_factory=list)


def _download(url: str) -> bytes:
    # Neither .npmrc, GitHub credentials, proxy environment nor redirects
    # are part of this request. The lock never supplies the destination.
    deadline = time.monotonic() + 16
    with httpx.stream(
        "GET",
        url,
        trust_env=False,
        follow_redirects=False,
        headers={"Accept-Encoding": "identity"},
        timeout=8,
    ) as stream:
        stream.raise_for_status()
        body = bytearray()
        for chunk in stream.iter_raw(chunk_size=65536):
            if time.monotonic() > deadline or len(body) + len(chunk) > _MAX_COMPRESSED:
                raise ValueError("Archive too large")
            body.extend(chunk)
        return bytes(body)


def _unpack(raw: bytes, name: str, version: str) -> tuple[dict, dict[str, str]]:
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        data = gz.read(_MAX_ARCHIVE + 1)
    if len(data) > _MAX_ARCHIVE:
        raise ValueError("Archive too large")
    files: dict[str, str] = {}
    seen: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for index, item in enumerate(archive):
            if index >= 6000:
                raise ValueError("Too many files")
            if item.isdir():
                continue
            path = item.name.removeprefix("package/")
            if (
                not item.name.startswith("package/")
                or not item.isreg()
                or item.sparse is not None
                or any(p in {"", ".", "..", "node_modules"} for p in path.split("/"))
                or len(path) > 512
                or not path.isprintable()
                or "\\" in path
                or path in seen
            ):
                raise ValueError("Unsupported package member")
            seen.add(path)
            if item.size > _MAX_FILE or (path != "package.json" and not path.endswith(_JS)):
                continue
            stream = archive.extractfile(item)
            if stream is not None:
                files[path] = stream.read().decode("utf-8")
    metadata = json.loads(files.pop("package.json"))
    if metadata["name"] != name or metadata["version"] != version:
        raise ValueError("Unexpected package identity")
    return metadata, files


def _owning_file(tree, path, names):
    for directory in PurePosixPath(path).parents:
        for name in names:
            candidate = str(directory / name)
            if candidate in tree.blobs or candidate in getattr(tree, "dependency_locks", {}):
                return candidate
    return None


def _declaration(data, name):
    for kind in ("dependencies", "optionalDependencies", "devDependencies"):
        if name in data.get(kind, {}):
            return kind, data[kind][name]
    return "", None


def _pin(tree, manifest, name):
    lock = _owning_file(tree, manifest, ("pnpm-lock.yaml", "package-lock.json"))
    if not lock:
        return None
    root = PurePosixPath(lock).parent
    workspace = PurePosixPath(manifest).parent.relative_to(root)
    kind, spec = _declaration(json.loads(tree.read(manifest)), name)
    if not isinstance(spec, str) or ":" in spec:
        return None
    text = getattr(tree, "read_dependency_lock", tree.read)(lock)
    if not text:
        return None
    if lock.endswith(".yaml"):
        # Lockfile entries have no reason to expand YAML alias graphs.
        if re.search(r"(?:^|[ \t])(?:&|\*)[a-zA-Z0-9_-]+(?:\s|$)", text):
            return None
        data = yaml.safe_load(text)
        if not str(data.get("lockfileVersion", "")).startswith("9.") or data.get(
            "patchedDependencies"
        ):
            return None
        binding = data["importers"][str(workspace)][kind][name]
        if binding["specifier"] != spec:
            return None
        version = binding["version"].split("(", 1)[0]
        resolved = data["packages"][f"{name}@{version}"]["resolution"]
        if set(resolved) != {"integrity"}:
            return None
    else:
        packages = json.loads(text)["packages"]
        if packages["" if str(workspace) == "." else str(workspace)][kind][name] != spec:
            return None
        resolved = next(
            packages[str(directory / "node_modules" / name)]
            for directory in (workspace, *workspace.parents)
            if str(directory / "node_modules" / name) in packages
        )
        version = resolved["version"]
        if resolved.get("link") or resolved.get("name", name) != name:
            return None
    if (
        not _VERSION.fullmatch(version)
        or len(version) > 100
        or (_VERSION.fullmatch(spec) and spec != version)
    ):
        return None
    url = f"https://registry.npmjs.org/{name}/-/{name.split('/')[-1]}-{version}.tgz"
    if resolved.get("resolved", url) != url:
        return None
    integrity = resolved["integrity"]
    if not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", integrity):
        return None
    return lock, version, url, integrity


def _entry(metadata, sub):
    exports = metadata.get("exports")
    if exports is None:
        return sub or metadata.get("main", "index.js")
    if isinstance(exports, dict) and any(k.startswith(".") for k in exports):
        exports = exports.get("./" + sub if sub else ".")
    elif sub:
        return None
    if isinstance(exports, dict):
        targets = {
            v for k, v in exports.items() if k not in {"types", "require"} and isinstance(v, str)
        }
        if len(targets) != 1 or any(
            not isinstance(v, str) for k, v in exports.items() if k not in {"types", "require"}
        ):
            return None
        exports = exports.get("import", exports.get("default"))
    return exports if isinstance(exports, str) and exports.startswith("./") else None


def _module(path, files):
    if not path:
        return None
    path = posixpath.normpath(path)
    choices = [path, *[path + ext for ext in _JS], *[path + "/index" + ext for ext in _JS]]
    return next((p for p in choices if p in files and p.endswith(_JS)), None)


def _numbered(repo, sha, path, source, kind, number):
    lines = redact_evidence(source).splitlines()
    # Favor the actual call site in large files. Never renumber excerpts.
    start = max(1, number - 45) if len(source) > 20000 else 1
    excerpt = []
    remaining = 22000
    for n, line in enumerate(lines[start - 1 :], start):
        if len(line) > 700:
            continue
        item = f"{n}: {line}"
        if len(item) > remaining:
            break
        remaining -= len(item) + 1
        excerpt.append(item)
    return RelatedContext(repo, sha, path, "\n".join(excerpt), kind, line=number)


def _candidates(tree, finding, question, inspected):
    manifest = _owning_file(tree, finding.path, ("package.json",))
    if not manifest:
        return []
    root = PurePosixPath(manifest).parent
    declared = json.loads(tree.read(manifest))
    text = f"{question} {finding.title} {finding.body}"
    paths = {finding.path: finding.line}
    anchor = tree.read(finding.path) or ""
    for match in _IMPORT.finditer(anchor):
        spec = match[2]
        if spec.startswith("."):
            target = posixpath.join(posixpath.dirname(finding.path), spec)
        elif spec.startswith("@/") and re.search(
            r'"@/\*"\s*:\s*\[\s*"\./src/\*"', tree.read(str(root / "tsconfig.json")) or ""
        ):
            target = str(root / "src" / spec[2:])
        else:
            continue
        module = _module(target, tree.blobs)
        if module:
            paths.setdefault(module, 1)
    for ref in inspected:
        if (
            ref.repository == tree.repository
            and ref.sha == tree.sha
            and ref.path.endswith(_JS)
            and len(paths) < 24
        ):
            paths.setdefault(ref.path, ref.line)
    choices = []
    for path in paths:
        if _owning_file(tree, path, ("package.json",)) != manifest:
            continue
        src = tree.read(path) or ""
        for match in _IMPORT.finditer(src):
            valid = _PACKAGE.fullmatch(match[2])
            if not valid or len(match[2]) > 214:
                continue
            name = valid["name"]
            if not _declaration(declared, name)[0]:
                continue
            bindings = set(re.findall(r"\b[A-Za-z_$][\w$]{3,}\b", match[1]))
            score = sum(1 for sym in bindings if re.search(r"\b" + re.escape(sym) + r"\b", text))
            if re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", text, re.I):
                score += 3
            if (
                not score
                and path == finding.path
                and len(list(_IMPORT.finditer(src))) == 1
                and any(
                    symbol in text
                    for symbol in re.findall(
                        r"\bexport\s+class\s+([A-Z]\w{3,})\s+extends\s+Error\b", src
                    )
                )
            ):
                score = 1
            if score:
                choices.append(
                    (
                        score,
                        manifest,
                        path,
                        src.count("\n", 0, match.start()) + 1,
                        name,
                        valid["sub"] or "",
                    )
                )
    return sorted(choices, key=lambda c: -c[0])


def _related(tree, manifest, finding, question, paths, existing):
    # Restrict the supplemental search to reviewed and changed files in this
    # workspace. Rank by the question, then center on the relevant assertion.
    from mira.core.behavior_evidence import TEST_PATH

    words = set(
        re.findall(r"[a-zA-Z][a-zA-Z0-9]{3,}", f"{question} {finding.title} {finding.body}")
    )
    terms = {s.lower() for s in words} - {
        "from",
        "file",
        "test",
        "tests",
        "when",
        "which",
        "what",
        "does",
        "this",
        "that",
        "then",
        "before",
        "after",
        "with",
        "would",
        "return",
        "reject",
        "error",
        "implementation",
        "function",
        "code",
    }
    symbols = {s for s in words if any(c.isupper() for c in s[1:])}
    ranked = []
    for p in set(paths) - existing:
        if not p.endswith(_JS) or _owning_file(tree, p, ("package.json",)) != manifest:
            continue
        parts = set(re.findall(r"[a-z0-9]+", p.lower()))
        if weight := len(parts & terms):
            ranked.append((-weight, not bool(TEST_PATH.search(p)), p))
    for _, _, p in sorted(ranked)[:5]:
        source = tree.read(p)
        if not source or len(source) > _MAX_FILE:
            continue
        lines = source.splitlines()

        def relevance(n, lines=lines):
            line = lines[n]
            return (
                sum(3 for word in symbols if word in line)
                + len(set(re.findall("[a-z0-9]+", line.lower())) & terms)
                + int("mockResolvedValueOnce" in line or "toThrow(" in line)
            )

        best = max(range(len(lines)), key=relevance, default=0)
        yield _numbered(
            tree.repository,
            tree.sha,
            p,
            source,
            "test" if TEST_PATH.search(p) else "consumer",
            best + 1,
        )


def collect(tree, finding, question, inspected, *, changed_paths=()):
    """Resolve evidence from actual imports, never package requests invented by a model."""
    evidence = PackageEvidence()
    if not finding.path.endswith(_JS) or finding.path not in tree.blobs:
        return evidence
    try:
        choices = _candidates(tree, finding, question, inspected)
        if not choices:
            return evidence
        _, manifest, path, line, name, sub = choices[0]
        evidence.record = {"package": name, "importer": path, "status": "missing_verified_pin"}
        pin = _pin(tree, manifest, name)
        if not pin:
            return evidence
        lock, version, url, integrity = pin
        evidence.record.update(
            lockfile=lock, version=version, integrity=integrity, status="package_unavailable"
        )
        raw = _download(url)
        digest = hashlib.sha512(raw).digest()
        if "sha512-" + base64.b64encode(digest).decode() != integrity:
            evidence.record.update(status="integrity_mismatch")
            return evidence
        evidence.record.update(status="invalid_package")
        metadata, files = _unpack(raw, name, version)
        module = _module(_entry(metadata, sub), files)
        if not module:
            evidence.record.update(status="entry_unavailable")
            return evidence
        repo = f"npm:{name}@{version}"
        selected = [module]
        for match in _IMPORT.finditer(files[module]):
            if match[2].startswith("."):
                peer = _module(posixpath.join(posixpath.dirname(module), match[2]), files)
                if peer and peer not in selected and len(selected) < 4:
                    selected.append(peer)
        package = [
            _numbered(repo, digest.hex(), p, files[p], "dependency", 1)
            for p in selected
            if files[p].strip()
        ]
        if not package or package[0].path != module or not package[0].excerpt:
            evidence.record.update(status="entry_unavailable")
            return evidence
        for p, n in {path: line, finding.path: finding.line}.items():
            evidence.local.append(
                _numbered(
                    tree.repository,
                    tree.sha,
                    p,
                    tree.read(p) or "",
                    "anchor" if p == finding.path else "caller",
                    n,
                )
            )
        other = {
            ref.path
            for ref in inspected
            if ref.repository == tree.repository and ref.sha == tree.sha
        }
        other.update(changed_paths or ())
        evidence.local.extend(
            _related(tree, manifest, finding, question, other, {path, finding.path})
        )
        evidence.package = package
        evidence.record.update(status="verified", files=[r.path for r in package], sha=tree.sha)
    except (
        OSError,
        httpx.HTTPError,
        KeyError,
        TypeError,
        ValueError,
        StopIteration,
        EOFError,
        zlib.error,
        AttributeError,
        RecursionError,
        tarfile.TarError,
        yaml.YAMLError,
    ):
        evidence.record.setdefault("status", "source_unavailable")
    return evidence
