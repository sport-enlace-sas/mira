"""Read authorized regular blobs at an exact SHA. Repository code is never executed."""

from __future__ import annotations

import io
import re
from collections.abc import Iterator

from mira.core.artifact_inventory import generated_artifact
from mira.core.file_filter import _matches_any_pattern
from mira.core.review_snapshot import ReviewSnapshot, parse_exclusions
from mira.core.symbol_consumers import pinned_git
from mira.security.secrets_scan import _SECRET_PATTERNS

_DEPENDENCY_LOCKS = {"pnpm-lock.yaml", "package-lock.json"}
_MAX_BLOB = 4 * 1024 * 1024
_BATCH_BYTES = 8 * 1024 * 1024
_IGNORED = {
    ".git",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".azure",
    ".terraform",
    ".venv",
    "node_modules",
    "vendor",
}
_SENSITIVE_NAMES = {
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    ".env",
}
_SENSITIVE_FILE = re.compile(r"(?:\.pem|\.key|\.pfx|\.p12|\.jks|\.keystore)$", re.I)
_PRIVATE_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
)


def redact_evidence(text: str) -> str:
    """Keep source line numbers stable, including across multiline key material."""
    text = _PRIVATE_BLOCK.sub(lambda m: "\n".join(["[redacted]"] * (m[0].count("\n") + 1)), text)
    for pattern, _, _ in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text


def _allowed_path(path: str, patterns) -> bool:
    parts = path.split("/")
    if (
        not path.isprintable()
        or len(path) > 1024
        or any(not p or p in (".", "..") or p.casefold() in _IGNORED for p in parts)
        or parts[-1].casefold() in _SENSITIVE_NAMES
        or parts[-1].casefold().startswith(".env.")
        or _SENSITIVE_FILE.search(parts[-1])
        or redact_evidence(path) != path
        or _matches_any_pattern(path, patterns)
    ):
        return False
    return not path.endswith((".min.js", ".min.css"))


def readable_path(path: str, patterns, policy: ReviewSnapshot) -> bool:
    return _allowed_path(path, patterns) and not policy.ignored_reason(path)


class PinnedFindingTree:
    def __init__(
        self, owner, repo, sha, token, *, exclude_patterns, exclusions, read_repository_policy
    ):
        self.git = pinned_git(owner, repo, sha, token)
        self.sha = sha
        self.repository = f"{owner}/{repo}"
        regular: dict[str, tuple[bytes, int]] = {}
        for entry in self.git("ls-tree", "-r", "-l", "-z", sha).split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            mode, kind, oid, size = metadata.split()
            if kind == b"blob" and mode in {b"100644", b"100755"}:
                regular[raw_path.decode("utf-8", errors="surrogateescape")] = (oid, int(size))

        # A related repository's own pinned coverage policy applies to its evidence.
        if read_repository_policy:
            for path in (".mira.yaml", ".mira.yml"):
                if path in regular:
                    oid, size = regular[path]
                    if size > 64_000:
                        raise ValueError("Related repository review policy exceeds its limit")
                    exclusions = parse_exclusions(self.git("cat-file", "blob", oid)) or exclusions
                    break
        policy = ReviewSnapshot("", (), tuple(exclusions), "")
        self.blobs: dict[str, tuple[bytes, int]] = {}
        self.artifacts: dict[str, tuple[bytes, int]] = {}
        # Lock metadata is for the deterministic package resolver only. Keep standard
        # source filters intact, including for explicit grep requests. Remember a
        # blocked nearer lock as a barrier to selecting the wrong workspace pin.
        self.dependency_locks: dict[str, tuple[bytes, int] | None] = {}
        lock_filters = [p for p in exclude_patterns if p not in _DEPENDENCY_LOCKS]
        for path, obj in regular.items():
            if path.rsplit("/", 1)[-1] in _DEPENDENCY_LOCKS:
                self.dependency_locks[path] = (
                    obj if readable_path(path, lock_filters, policy) else None
                )
            if not _allowed_path(path, exclude_patterns):
                continue
            reason = policy.ignored_reason(path)
            if not reason:
                self.blobs[path] = obj
            elif generated_artifact(path, reason):
                # Metadata from ls-tree only. Never add these paths to read() or grep.
                self.artifacts[path] = obj

    def read_dependency_lock(self, path: str) -> str | None:
        return self._read_blob(self.dependency_locks.get(path))

    def read(self, path: str) -> str | None:
        return self._read_blob(self.blobs.get(path))

    def _read_blob(self, obj: tuple[bytes, int] | None) -> str | None:
        if obj is None or obj[1] > _MAX_BLOB:
            return None
        return _source_text(self.git("cat-file", "blob", obj[0]))

    def matches(self, terms: list[str], explicit: set[str]) -> Iterator[tuple[str, str | None]]:
        """Search the complete allowed tree, then read matching blobs in size-limited batches."""
        paths = set(explicit).intersection(self.blobs)
        if terms:
            patterns = [arg for term in terms for arg in ("-e", term)]
            prefix = self.sha.encode() + b":"
            allowed = list(self.blobs)
            for offset in range(0, len(allowed), 256):
                group = allowed[offset : offset + 256]
                hits = self.git(
                    "grep",
                    "--no-textconv",
                    "-IlzF",
                    *patterns,
                    self.sha,
                    "--",
                    *(f":(literal){path}" for path in group),
                    missing=True,
                )
                paths.update(
                    hit[len(prefix) :].decode("utf-8", errors="surrogateescape")
                    for hit in hits.split(b"\0")
                    if hit.startswith(prefix)
                )
        # Use object IDs from ls-tree, never a path supplied by a model, as cat-file input.
        batch: list[tuple[str, bytes]] = []
        size = 0
        for path in sorted(paths):
            oid, length = self.blobs[path]
            if length > _MAX_BLOB:
                yield path, None
                continue
            if size + length > _BATCH_BYTES or len(batch) >= 256:
                yield from self._read_group(batch)
                batch, size = [], 0
            batch.append((path, oid))
            size += length
        if batch:
            yield from self._read_group(batch)

    def _read_group(self, group):
        raw = self.git("cat-file", "--batch", input_data=b"".join(oid + b"\n" for _, oid in group))
        stream = io.BytesIO(raw)
        for path, expected in group:
            oid, kind, length = stream.readline().split()
            if oid != expected or kind != b"blob":
                raise ValueError("Pinned blob unavailable")
            content = stream.read(int(length))
            if stream.read(1) != b"\n":
                raise ValueError("Incomplete pinned blob")
            yield path, _source_text(content)


def _source_text(raw: bytes) -> str | None:
    if b"\0" in raw:
        return None
    try:
        return redact_evidence(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None
