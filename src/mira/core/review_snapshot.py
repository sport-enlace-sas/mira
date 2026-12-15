"""GitHub PR inventory and patch fixed to Git objects before review."""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import gzip
import hashlib
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import yaml

from mira.core.patch_archive import ArchivedPatch, archive_lock
from mira.core.review_surfaces import registered_web_files
from mira.models import PRInfo

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_REPO_PART = re.compile(r"[A-Za-z0-9_.-]{1,100}")


@dataclass(frozen=True)
class ChangedPath:
    path: str
    previous_path: str | None = None


@dataclass(frozen=True)
class ReviewSnapshot:
    diff: str | ArchivedPatch
    paths: tuple[ChangedPath, ...]
    exclusions: tuple[tuple[str, str], ...]
    merge_base: str
    policy_source: str = "repository"
    route_files: tuple[str, ...] | None = None
    merge_heads: tuple[str, ...] = ()
    equal_head: str = ""
    lineage_unavailable: bool = False

    @property
    def policy_digest(self) -> str:
        return hashlib.sha256(json.dumps(self.exclusions, ensure_ascii=False).encode()).hexdigest()

    def exclusion(self, file: ChangedPath) -> str:
        if file.previous_path and not self.ignored_reason(file.previous_path):
            return ""
        return self.ignored_reason(file.path)

    def ignored_reason(self, path: str) -> str:
        # Keep the policy itself in review scope, even when a rule matches it.
        if path == ".mira.yaml" or path == ".mira.yml":
            return ""
        for pattern, reason in self.exclusions:
            # fnmatch alone matches literal '/' through '*'. Match each path
            # segment separately so package snapshots cannot escape their directory.
            path_segments, glob_segments = path.split("/"), pattern.split("/")
            if len(path_segments) == len(glob_segments) and all(
                fnmatch.fnmatchcase(segment, glob)
                for segment, glob in zip(path_segments, glob_segments, strict=True)
            ):
                return reason
        return ""


def parse_exclusions(config: bytes) -> tuple[tuple[str, str], ...]:
    if len(config) > 64_000:
        raise ValueError("Repository review configuration exceeds size limit")
    data = yaml.safe_load(config) or {}
    if not isinstance(data, dict) or "coverage" not in data:
        return ()
    coverage = data["coverage"]
    if not isinstance(coverage, dict) or set(coverage) - {"exclude"}:
        raise ValueError("Invalid coverage configuration")
    rules = coverage.get("exclude", [])
    if not isinstance(rules, list) or len(rules) > 100:
        raise ValueError("Invalid coverage exclusions")
    parsed = []
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {"pattern", "reason"}:
            raise ValueError("Invalid review exclusion")
        pattern, reason = rule["pattern"], rule["reason"]
        if (
            not isinstance(pattern, str)
            or not pattern
            or pattern == "*"
            or "**" in pattern
            or any(part in {"", ".", ".."} for part in pattern.split("/"))
            or not isinstance(reason, str)
            or not 1 <= len(reason.split()) <= 5
            or len(reason) > 75
            or any(not char.isprintable() for char in reason)
        ):
            raise ValueError("Invalid review exclusion pattern or reason")
        parsed.append((pattern, reason))
    return tuple(parsed)


def parse_name_status(data: bytes) -> tuple[ChangedPath, ...]:
    fields = iter(data.decode("utf-8", errors="backslashreplace").split("\0")[:-1])
    paths = []
    for status in fields:
        first = next(fields)
        if status.startswith(("R", "C")):
            paths.append(ChangedPath(next(fields), first))
        else:
            paths.append(ChangedPath(first))
    return tuple(paths)


async def merge_sources(git, base: str, head: str) -> tuple[tuple[str, ...], str]:
    """Only a merged branch tip is a source. Never trust the PR body or a commit title."""
    history = await git("log", "--first-parent", "--merges", "--format=%P", f"{base}..{head}")
    sources = tuple(
        dict.fromkeys(
            parent
            for row in history.decode("ascii").splitlines()
            for parent in row.split()[1:]
            if _FULL_SHA.fullmatch(parent)
        )
    )
    if not sources:
        return (), ""
    for offset in range(0, len(sources), 128):
        candidates = sources[offset : offset + 128]
        trees = (
            await git("rev-parse", head + "^{tree}", *(sha + "^{tree}" for sha in candidates))
        ).splitlines()
        if len(trees) != len(candidates) + 1:
            raise ValueError("Missing parent tree")
        for sha, tree in zip(candidates, trees[1:], strict=True):
            if tree == trees[0]:
                return sources, sha
    return sources, ""


async def release_sources(git, pr: PRInfo, base: str) -> tuple[tuple[str, ...], str, bool]:
    from mira.core.promotion import is_release

    if not is_release(pr):
        return (), "", False
    try:
        async with asyncio.timeout(20):
            heads, identical = await merge_sources(git, base, pr.head_sha)
            return heads, identical, False
    except (TimeoutError, ValueError, OSError):
        # Extra history must never interrupt coverage of the actual patch.
        return (), "", True


async def fetch_review_snapshot(
    pr: PRInfo,
    token: str | Callable[[], Awaitable[str]],
    *,
    fallback_exclusions: list[dict[str, str]] | None = None,
    archive: bool = False,
) -> ReviewSnapshot:
    if (
        not _FULL_SHA.fullmatch(pr.base_sha)
        or not _FULL_SHA.fullmatch(pr.head_sha)
        or urlsplit(pr.url).hostname != "github.com"
        or any(
            not _REPO_PART.fullmatch(part) or part in {".", ".."} for part in (pr.owner, pr.repo)
        )
    ):
        raise ValueError("GitHub review requires valid base and head commits")

    if not archive:
        return await _fetch(
            pr, await token() if callable(token) else token, fallback_exclusions, None
        )
    # The directory name is entirely server-derived; the READY metadata is published last.
    from mira.core.promotion import is_release

    identity = [
        "lineage-v1" if is_release(pr) else "patch-v1",
        pr.owner.casefold(),
        pr.repo.casefold(),
        pr.base_sha,
        pr.head_sha,
        fallback_exclusions,
    ]
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    cache = (
        Path(os.environ.get("MIRA_INDEX_DIR", "./data/indexes"))
        / "_review_snapshots"
        / key[:2]
        / key
    )
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    async with archive_lock(cache / "capture.lock"):
        manifest = cache / "inventory.json"
        if manifest.is_file() and not json.loads(manifest.read_text()).get("lineage_unavailable"):
            data = json.loads(manifest.read_text())
            return ReviewSnapshot(
                ArchivedPatch(cache / "patch.gz", data["size"]),
                tuple(ChangedPath(**path) for path in data["paths"]),
                tuple(tuple(rule) for rule in data["exclusions"]),
                data["merge_base"],
                data["policy_source"],
                tuple(data["route_files"]) if "route_files" in data else None,
                tuple(data.get("merge_heads", ())),
                data.get("equal_head", ""),
                bool(data.get("lineage_unavailable")),
            )
        return await _fetch(
            pr, await token() if callable(token) else token, fallback_exclusions, cache
        )


async def _fetch(
    pr: PRInfo, token: str, fallback_exclusions: list[dict[str, str]] | None, cache: Path | None
) -> ReviewSnapshot:
    with TemporaryDirectory(prefix="mira-review-objects-") as directory:
        root = Path(directory)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        auth = {
            **env,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credential}",
        }

        async def git(
            *args: str, authenticated: bool = False, missing_ok: bool = False, output=None
        ) -> bytes:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "http.followRedirects=false",
                "-c",
                "core.quotePath=false",
                *args,
                cwd=root,
                env=auth if authenticated else env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async with asyncio.timeout(None if output is not None else 180):
                    assert proc.stdout is not None
                    buffer = bytearray()
                    while block := await asyncio.wait_for(proc.stdout.read(64 * 1024), timeout=180):
                        if output is not None:
                            output.write(block)
                            continue
                        buffer.extend(block)
                        if len(buffer) > 160 * 1024 * 1024:
                            raise ValueError("Git review output exceeds processing budget")
                    status = await proc.wait()
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            if status:
                if missing_ok:
                    return b""
                raise ValueError(f"Git {args[0]} failed while preparing review")
            return bytes(buffer)

        await git("init", "--bare", "--quiet")
        remote = f"https://github.com/{pr.owner}/{pr.repo}.git"
        refs = (pr.base_sha, pr.head_sha)
        await git(
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--depth=256",
            remote,
            *refs,
            authenticated=True,
        )
        merge_base = await git("merge-base", *refs, missing_ok=True)
        if not merge_base:
            await git(
                "fetch",
                "--unshallow",
                "--no-tags",
                "--no-recurse-submodules",
                remote,
                *refs,
                authenticated=True,
            )
            merge_base = await git("merge-base", *refs)

        config = b""
        policy_source = "none"
        for name in (".mira.yaml", ".mira.yml"):
            # Read only blobs explicitly present at the base (not the proposed policy).
            entry = await git("ls-tree", pr.base_sha, "--", name)
            if entry.startswith(b"100644 blob ") or entry.startswith(b"100755 blob "):
                config = await git("show", f"{pr.base_sha}:{name}")
                policy_data = yaml.safe_load(config) if len(config) <= 64_000 else {}
                if isinstance(policy_data, dict) and "coverage" in policy_data:
                    policy_source = "repository"
                break
        exclusions = parse_exclusions(config)
        if policy_source == "none" and fallback_exclusions:
            exclusions = parse_exclusions(
                yaml.safe_dump({"coverage": {"exclude": fallback_exclusions}}).encode()
            )
            policy_source = "deployment"
        base = merge_base.decode("ascii").strip()
        diff_args = ("diff", "--no-ext-diff", "--no-textconv", "--find-renames", base, pr.head_sha)
        merge_heads, equal_head, missing_history = await release_sources(git, pr, base)
        inventory = parse_name_status(await git(*diff_args, "--name-status", "-z"))
        classification = ReviewSnapshot("", inventory, exclusions, base)
        route_files = ()
        if any(
            file.path.endswith((".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"))
            and not classification.exclusion(file)
            for file in inventory
        ):
            route_files = registered_web_files(
                await git("ls-tree", "-rz", "--name-only", pr.head_sha)
            )
        ignored = [
            path
            for file in inventory
            if classification.exclusion(file)
            for path in [file.path, file.previous_path]
            if path is not None
        ]
        # Removing both sides of renames could hide a meaningful change if the old
        # path was reused by another file. Keep dual-sided paths in the patch.
        referenced = {file.path for file in inventory if not classification.exclusion(file)}
        exclude_paths = [f":(exclude,literal){path}" for path in ignored if path not in referenced]
        args = (*diff_args, "--", *exclude_paths) if exclude_paths else diff_args
        if cache is not None:
            with gzip.open(cache / "patch.tmp", "wb", compresslevel=1) as stream:
                await git(*args, output=stream)
                size = stream.tell()
            (cache / "patch.tmp").replace(cache / "patch.gz")
            metadata = {
                "paths": [asdict(path) for path in inventory],
                "exclusions": exclusions,
                "merge_base": base,
                "policy_source": policy_source,
                "route_files": route_files,
                "merge_heads": merge_heads,
                "equal_head": equal_head,
                "lineage_unavailable": missing_history,
                "size": size,
            }
            temp = cache / "inventory.tmp"
            temp.write_text(json.dumps(metadata, ensure_ascii=True))
            temp.replace(cache / "inventory.json")
            return ReviewSnapshot(
                ArchivedPatch(cache / "patch.gz", size),
                inventory,
                exclusions,
                base,
                policy_source,
                route_files,
                merge_heads,
                equal_head,
                missing_history,
            )
        patch = await git(*args)
        return ReviewSnapshot(
            patch.decode("utf-8", errors="replace"),
            inventory,
            exclusions,
            base,
            policy_source,
            route_files,
            merge_heads,
            equal_head,
            missing_history,
        )
