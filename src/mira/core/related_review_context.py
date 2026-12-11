"""Bounded cross-repository context for an installation-scoped GitHub review."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace

from mira.config import RelatedReviewContract
from mira.models import PRInfo

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RelatedContext:
    repository: str
    sha: str
    path: str
    excerpt: str
    kind: str = "contract"
    symbol: str = ""
    line: int = 0
    # Matched call sites can share a file with references and definitions.
    caller_lines: tuple[int, ...] = ()

    def evidence(self) -> dict:
        result = {"repository": self.repository, "sha": self.sha, "path": self.path}
        if self.kind != "contract":
            result.update(kind=self.kind, symbol=self.symbol, line=self.line)
        return result


def _contract_excerpt(text: str, package: str) -> str:
    if package not in text:
        return ""
    lines = text.splitlines()
    matches = {index for index, line in enumerate(lines) if package in line}
    context = {
        neighbor
        for index in matches
        for neighbor in range(max(0, index - 4), min(len(lines), index + 3))
    }
    return "\n".join(lines[index] for index in sorted(context))[:1800]


async def fetch_related_review_context(
    provider,
    pr: PRInfo,
    edges: list,
    *,
    contracts: dict[str, RelatedReviewContract],
    denied: set[tuple[str, str]],
    symbols: list[str] | None = None,
    ignored_local_path: Callable[[str], object] | None = None,
) -> list[RelatedContext]:
    from mira.dashboard.api import _app_db

    get_head = getattr(provider, "get_default_head", None)
    if pr.platform != "github" or not callable(get_head):
        return []
    target = f"{pr.owner}/{pr.repo}".casefold()
    candidates: dict[str, tuple[list[str], str]] = {}
    for library, contract in contracts.items():
        if target == library.casefold():
            for source, paths in contract.consumers.items():
                if (source.casefold(), target) not in denied:
                    candidates[source] = (paths, contract.package)
        else:
            for source in contract.consumers:
                if target == source.casefold() and (target, library.casefold()) not in denied:
                    candidates[library] = ([contract.path], contract.package)
    for edge in edges:
        source = edge.source_repo
        if (
            edge.target_repo.casefold() == target
            and edge.refs
            and source not in candidates
            and (source.casefold(), target) not in denied
        ):
            paths = sorted({ref.file_path for ref in edge.refs if ref.file_path})
            candidates[source] = (paths, "")

    async def read_source(source: str, paths: list[str], package: str) -> list[RelatedContext]:
        owner, separator, repo = source.partition("/")
        if not separator or owner.casefold() != pr.owner.casefold():
            return []
        required = bool(
            symbols and package and target in {library.casefold() for library in contracts}
        )

        def pending(sha=""):
            return [RelatedContext(source, sha, "", "", kind="pending")] if required else []

        record = await asyncio.to_thread(_app_db.get_repo, owner, repo, platform="github")
        if record is None or record.status != "ready":
            return pending()
        other_pr = replace(pr, owner=owner, repo=repo)
        local_policy = ignored_local_path if source.casefold() == target else None
        try:
            pin = getattr(provider, "get_pinned_consumer_head", None)
            if local_policy is not None:
                sha = pr.head_sha
                paths = [path for path in paths if not local_policy(path)]
            else:
                sha = (
                    await pin(pr, owner, repo)
                    if symbols and callable(pin)
                    else await get_head(owner, repo)
                )
        except Exception as exc:
            logger.debug("Related repository head unavailable: %s", type(exc).__name__)
            return pending()

        async def read_path(path: str) -> RelatedContext | None:
            try:
                file = await provider.get_file_content(other_pr, path, sha)
            except Exception:
                return None
            excerpt = _contract_excerpt(file, package) if package else file[:1800]
            return RelatedContext(source, sha, path, excerpt) if excerpt else None

        results = await asyncio.gather(*(read_path(path) for path in paths[:2]))
        contexts = [context for context in results if context is not None]
        if required:
            try:
                uses = await provider.find_consumer_uses(
                    owner,
                    repo,
                    sha,
                    package,
                    symbols,
                    **({"ignored_path": local_policy} if local_policy else {}),
                )
                if local_policy:
                    uses = [use for use in uses if not local_policy(use["path"])]
            except Exception as exc:
                logger.warning(
                    "Consumer evidence unavailable for %s (%s)", source, type(exc).__name__
                )
                return contexts + pending(sha)
            if not any(use["kind"] == "consumer" for use in uses):
                contexts += pending(sha)
            for use in uses:
                contexts.append(
                    RelatedContext(
                        source,
                        sha,
                        use["path"],
                        use["excerpt"],
                        use["kind"],
                        use["symbol"],
                        use["line"],
                    )
                )
        return contexts

    pairs = await asyncio.gather(
        *(
            read_source(source, paths, package)
            for source, (paths, package) in (
                candidates.items() if symbols else list(candidates.items())[:3]
            )
        )
    )
    return [context for contexts in pairs for context in contexts]
