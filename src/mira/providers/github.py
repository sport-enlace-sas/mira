"""GitHub provider using PyGithub."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote
from weakref import WeakValueDictionary

import httpx
from github import Github, GithubException
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from mira.exceptions import ProviderError
from mira.models import (
    BotThreadRecord,
    FileHistoryEntry,
    HumanReviewComment,
    OpenPRRef,
    PRInfo,
    ReviewComment,
    ReviewResult,
    UnresolvedThread,
)
from mira.providers.base import BaseProvider, CheckConclusion

# Shared comment-formatting helpers (re-exported for back-compat — callers and
# tests import these names from this module).
from mira.providers.formatting import (  # noqa: F401
    _CATEGORY_DISPLAY,
    parse_bot_comment_metadata,
)
from mira.providers.formatting import (
    format_comment_body as _format_comment_body,
)
from mira.providers.formatting import (
    format_key_issues as _format_key_issues,
)

# Transient errors worth retrying — network issues and GitHub server errors.
_RETRYABLE = (ConnectionError, TimeoutError, httpx.TransportError, GithubException)

logger = logging.getLogger(__name__)

_retry_transient = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    retry=retry_if_exception_type(_RETRYABLE),
    reraise=True,
)

# GitHub Enterprise: set MIRA_GITHUB_API_URL (and MIRA_GITHUB_GRAPHQL_URL if non-default).
_GITHUB_CHECK_RUN_NAME = "Inlaze Advisory Reviewer"
_GITHUB_API_URL = os.environ.get(
    "MIRA_GITHUB_API_URL",
    "https://api.github.com",
).rstrip("/")
_GRAPHQL_URL = os.environ.get(
    "MIRA_GITHUB_GRAPHQL_URL",
    f"{_GITHUB_API_URL}/graphql",
)


def _normalize_login(login: str) -> str:
    """Normalize a GitHub login for comparison.

    GitHub Apps have a quirk: ``viewer.login`` returns ``app[bot]`` while
    review-comment authors are stored as just ``app``.  Strip the ``[bot]``
    suffix and lower-case so both forms match reliably.
    """
    return login.removesuffix("[bot]").lower()


async def audit_write_is_current(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    pr: PRInfo,
    can_publish: Callable[[], bool],
) -> bool:
    """Confirm GitHub's ready base/head and the local queue lease just before writing."""
    response = await client.get(url, headers=headers)
    response.raise_for_status()
    return finding_pull_is_current(pr, response.json()) and await asyncio.to_thread(can_publish)


_AUDIT_MARKER = re.compile(r"<!-- mira-report:walkthrough:[a-z0-9._-]+ -->")
_AUDIT_COMMENTS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      comments(first: 100, after: $cursor) {
        nodes { body viewerDidAuthor fullDatabaseId }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def _discussion_reply(node: dict, root: str, bot: str) -> str:
    """Keep the resolver's explanation even if someone else spoke last."""
    replies = []
    resolver = _normalize_login((node.get("resolvedBy") or {}).get("login") or "")
    for item in (node.get("replies") or {}).get("nodes") or []:
        login = (item.get("author") or {}).get("login") or ""
        body = str(item.get("body") or "").strip()
        if (
            item.get("id") == root
            or not login
            or not body
            or login.casefold().endswith("[bot]")
            or _normalize_login(login) == _normalize_login(bot)
        ):
            continue
        replies.append((_normalize_login(login), body))
    if not replies:
        return ""
    last = replies[-1][1]
    earlier = next(
        (text for who, text in reversed(replies) if who == resolver and len(text) > 12),
        replies[0][1],
    )
    if earlier == last:
        return last[:640]
    return earlier[:440] + "\nLater reply: " + last[:190]


def _discussion_digest(node: dict, root: dict) -> str:
    """Bind an unambiguous human response to the full GitHub discussion, before clipping."""
    replies = node.get("replies") or {}
    comments = replies.get("nodes") or []
    resolver = (node.get("resolvedBy") or {}).get("login")
    if (
        node.get("isResolved") is not True
        or node.get("isOutdated") is not False
        or not resolver
        or (replies.get("pageInfo") or {}).get("hasPreviousPage") is not False
        or len(comments) != 2
        or comments[0].get("id") != root.get("id")
    ):
        return ""
    # More than one reply may include an objection. Keep it as context only.
    reply = comments[1]
    author = reply.get("author") or {}
    if (
        not reply.get("id")
        or reply["id"] == root.get("id")
        or author.get("__typename") != "User"
        or not author.get("login")
        or (
            author["login"].casefold() != resolver.casefold()
            and reply.get("authorAssociation") not in {"OWNER", "MEMBER", "COLLABORATOR"}
        )
    ):
        return ""
    return hashlib.sha256(json.dumps(node, sort_keys=True).encode()).hexdigest()


_REVIEW_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  viewer { login }
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          comments(first: 1) {
            nodes {
              author { login }
              id
              body
              path
              line
              originalLine
            }
          }
        }
      }
    }
  }
}
"""

_RESOLVE_THREAD_MUTATION = """
mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""

_COMMENT_THREAD_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 50, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          comments(first: 100) {
            nodes { id }
          }
        }
      }
    }
  }
}
"""

# Matches: https://github.com/owner/repo/pull/123 or owner/repo#123
_PR_URL_PATTERN = re.compile(
    r"(?:https?://github\.com/)?(?P<owner>[^/\s]+)/(?P<repo>[^/\s#]+)(?:/pull/|#)(?P<number>\d+)"
)


def parse_pr_url(pr_url: str) -> tuple[str, str, int]:
    """Parse a PR URL or shorthand into (owner, repo, number)."""
    match = _PR_URL_PATTERN.match(pr_url.strip())
    if not match:
        raise ProviderError(
            f"Cannot parse PR URL: {pr_url}. "
            "Expected format: https://github.com/owner/repo/pull/123 or owner/repo#123"
        )
    return match.group("owner"), match.group("repo"), int(match.group("number"))


def _file_to_diff(f: dict[str, Any]) -> str:
    """Rebuild a unified-diff file section from a GitHub files-API entry.

    The API returns each file's ``patch`` without the ``diff --git`` /
    ``---`` / ``+++`` headers unidiff needs, so reconstruct them from the
    entry's ``filename``/``status``/``previous_filename``.
    """
    path = f["filename"]
    status = f.get("status", "modified")
    patch = f["patch"]
    if status == "renamed":
        prev = f.get("previous_filename") or path
        header = [
            f"diff --git a/{prev} b/{path}",
            f"rename from {prev}",
            f"rename to {path}",
            f"--- a/{prev}",
            f"+++ b/{path}",
        ]
    elif status == "added":
        header = [
            f"diff --git a/{path} b/{path}",
            "new file mode 100644",
            "--- /dev/null",
            f"+++ b/{path}",
        ]
    elif status == "removed":
        header = [
            f"diff --git a/{path} b/{path}",
            "deleted file mode 100644",
            f"--- a/{path}",
            "+++ /dev/null",
        ]
    else:
        header = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}"]
    return "\n".join(header) + "\n" + patch


def _async_constant(value: str) -> Callable[[], Awaitable[str]]:
    async def _const() -> str:
        return value

    return _const


_WRITE_PERMISSIONS = frozenset({"admin", "maintain", "push", "write"})
_READ_PERMISSIONS = frozenset({"pull", "read", "triage"})


def _normalize_permission(permission: str | None) -> str | None:
    value = (permission or "").lower()
    if value in _WRITE_PERMISSIONS:
        return "write"
    if value in _READ_PERMISSIONS:
        return "read"
    if value == "none":
        return "none"
    return None


# Two workers can share a process. Serialize only the final read/submit window,
# and let GitHub be the durable record after a restart.
_publication_locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()
_FINDING_MARKER = re.compile(r"<!-- mira-finding:([a-f0-9]{64}) -->\s*$")


def _normalized_title(title: str) -> str:
    return " ".join(title.casefold().split())


def finding_pull_is_current(pr: PRInfo, data: dict) -> bool:
    """Require an open, ready PR whose two pinned branches still belong to this repository."""
    if (
        data.get("state") != "open"
        or data.get("draft") is not False
        or data.get("merged") is not False
    ):
        return False
    repository = f"{pr.owner}/{pr.repo}".casefold()
    for field, sha in (("head", pr.head_sha), ("base", pr.base_sha)):
        branch = data.get(field) or {}
        origin = branch.get("repo") or {}
        if (
            branch.get("sha") != sha
            or (origin.get("full_name") or "").casefold() != repository
            or origin.get("fork") is not False
        ):
            return False
    return True


def _finding_id(pr: PRInfo, comment: ReviewComment) -> str:
    identity = [
        pr.owner,
        pr.repo,
        pr.number,
        pr.head_sha,
        comment.path,
        comment.line,
        comment.end_line or comment.line,
        _normalized_title(comment.title) or _normalized_title(comment.body),
    ]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()


class GitHubProvider(BaseProvider):
    """GitHub code hosting provider."""

    def __init__(self, token: str | Callable[[], Awaitable[str]]) -> None:
        if not token:
            raise ProviderError("GitHub token is required")
        self._token_supplier = _async_constant(token) if isinstance(token, str) else token

    async def _resolve_token(self) -> str:
        return await self._token_supplier()

    def _make_client(self, token: str):
        return Github(token, base_url=_GITHUB_API_URL)

    async def get_pr_info(self, pr_url: str) -> PRInfo:
        owner, repo, number = parse_pr_url(pr_url)
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> PRInfo:
            gh_repo = gh.get_repo(f"{owner}/{repo}")
            pr = gh_repo.get_pull(number)
            user = pr.user
            head_repository = getattr(getattr(pr.head, "repo", None), "full_name", None)
            return PRInfo(
                title=pr.title or "",
                description=pr.body or "",
                base_branch=pr.base.ref,
                head_branch=pr.head.ref,
                url=pr.html_url,
                number=pr.number,
                owner=owner,
                repo=repo,
                head_sha=pr.head.sha or "",
                base_sha=pr.base.sha or "",
                author=(user.login or "") if user else "",
                author_avatar_url=(user.avatar_url or "") if user else "",
                state=pr.state,
                merged=bool(pr.merged),
                draft=bool(pr.draft),
                from_fork=isinstance(head_repository, str)
                and head_repository.casefold() != f"{owner}/{repo}".casefold(),
                labels=tuple(label.name for label in (getattr(pr, "labels", None) or ())),
            )

        try:
            return await asyncio.to_thread(_fetch)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR info: {e}") from e

    async def get_repo_permission(
        self,
        owner: str,
        repo: str,
        username: str,
        *,
        user_id: int | str | None = None,
    ) -> str | None:
        """Fetch a user's collaborator permission, normalized for authz."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        def _fetch() -> str:
            return gh.get_repo(f"{owner}/{repo}").get_collaborator_permission(username)

        try:
            permission = await asyncio.to_thread(_fetch)
        except GithubException as exc:
            if getattr(exc, "status", None) == 404:
                return "none"
            raise ProviderError(f"Failed to fetch repo permission for {username}: {exc}") from exc
        except Exception as exc:
            raise ProviderError(f"Failed to fetch repo permission for {username}: {exc}") from exc
        return _normalize_permission(permission)

    async def get_default_head(self, owner: str, repo: str) -> str:
        token = await self._resolve_token()

        def fetch() -> str:
            repository = self._make_client(token).get_repo(f"{owner}/{repo}")
            return repository.get_branch(repository.default_branch).commit.sha

        return await asyncio.to_thread(fetch)

    async def get_pinned_consumer_head(self, pr_info, owner: str, repo: str) -> str:
        from mira.core.patch_archive import pin_consumer_head

        return await pin_consumer_head(pr_info, owner, repo, self.get_default_head)

    async def find_consumer_uses(
        self, owner, repo, sha, package, symbols, *, exclude=(), ignored_path=None
    ):
        from mira.core.symbol_consumers import consumer_uses

        return await asyncio.to_thread(
            consumer_uses,
            owner,
            repo,
            sha,
            await self._resolve_token(),
            package,
            symbols,
            exclude=exclude,
            ignored_path=ignored_path,
        )

    async def get_review_snapshot(
        self,
        pr_info: PRInfo,
        *,
        fallback_exclusions: list[dict[str, str]] | None = None,
        archive: bool = False,
    ):
        from mira.core.review_snapshot import fetch_review_snapshot

        return await fetch_review_snapshot(
            pr_info,
            self._resolve_token,
            fallback_exclusions=fallback_exclusions,
            **({"archive": True} if archive else {}),
        )

    async def get_pr_diff(self, pr_info: PRInfo) -> str:
        diff_url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/pulls/{pr_info.number}"
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3.diff",
        }

        @_retry_transient
        async def _fetch_diff() -> str:
            async with httpx.AsyncClient() as client:
                resp = await client.get(diff_url, headers=headers, follow_redirects=True)
                if resp.status_code == 406:
                    # GitHub 406s once a PR diff exceeds its ~20,000-line cap.
                    # Fall back to per-file patches from the files API.
                    logger.info(
                        "PR diff too large for single fetch (406); falling back to per-file patches"
                    )
                    return await self._fetch_files_diff(
                        client,
                        f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/pulls/{pr_info.number}/files",
                        pr_info,
                    )
                resp.raise_for_status()
                return resp.text

        try:
            return await _fetch_diff()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR diff: {e}") from e

    async def _fetch_files_diff(
        self, client: httpx.AsyncClient, files_url: str, pr_info: PRInfo
    ) -> str:
        """Synthesize a unified diff from per-file patches (files API).

        Fallback for when the .diff media type 406s (diff over GitHub's
        ~20,000-line cap). Paginates up to GitHub's 3000-file ceiling; files
        too large for an individual patch arrive without one and are skipped
        with a warning.
        """
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = await client.get(
                files_url,
                headers=headers,
                params={"per_page": 100, "page": page},
                follow_redirects=True,
            )
            resp.raise_for_status()
            batch = resp.json()
            files.extend(batch)
            if len(batch) < 100 or len(files) >= 3000:
                break
            page += 1

        parts: list[str] = []
        skipped: list[str] = []
        for f in files:
            if f.get("patch"):
                parts.append(_file_to_diff(f))
            else:
                skipped.append(f.get("filename", "?"))
        if skipped:
            logger.warning(
                "Per-file diff fallback: %d file(s) too large for individual patches, skipped in %s: %s",
                len(skipped),
                pr_info.url,
                ", ".join(skipped[:10]) + ("…" if len(skipped) > 10 else ""),
            )
        return "\n\n".join(parts)

    async def get_compare_diff(
        self,
        pr_info: PRInfo,
        base_sha: str,
        head_sha: str,
    ) -> str:
        """Fetch a unified diff between two commits via GitHub's compare API.

        Used by round 2+ reviews so we only review what's been pushed since
        the last review (``last_reviewed_sha``..``current_head_sha``) rather
        than re-flagging every file in the PR.

        Returns an empty string if the two SHAs are identical (nothing new
        to review).
        """
        if base_sha == head_sha or not base_sha or not head_sha:
            return ""
        url = (
            f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}"
            f"/compare/{base_sha}...{head_sha}"
        )
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3.diff",
        }

        @_retry_transient
        async def _fetch() -> str:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers, follow_redirects=True)
                resp.raise_for_status()
                return resp.text

        try:
            return await _fetch()
        except Exception as e:
            raise ProviderError(f"Failed to fetch compare diff: {e}") from e

    async def list_open_prs(
        self,
        owner: str,
        repo: str,
        limit: int = 20,
    ) -> list[OpenPRRef]:
        """List the most recently updated open PRs in a repo.

        Returns lightweight refs (no diff fetched) used by cross-PR overlap
        detection to decide which PRs are worth comparing in depth. Capped at
        ``limit`` to bound the work on busy repos.
        """

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[OpenPRRef]:
            gh_repo = gh.get_repo(f"{owner}/{repo}")
            pulls = gh_repo.get_pulls(state="open", sort="updated", direction="desc")
            out: list[OpenPRRef] = []
            for pr in itertools.islice(pulls, limit):
                out.append(
                    OpenPRRef(
                        number=pr.number,
                        title=pr.title or "",
                        body=pr.body or "",
                        head_sha=pr.head.sha or "",
                        author=(pr.user.login if pr.user else ""),
                        draft=bool(pr.draft),
                        base_ref=pr.base.ref if pr.base else "",
                        head_ref=pr.head.ref if pr.head else "",
                        url=pr.html_url,
                    )
                )
            return out

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as e:
            raise ProviderError(f"Failed to list open PRs: {e}") from e

    async def get_pr_files(
        self,
        owner: str,
        repo: str,
        number: int,
        limit: int = 300,
    ) -> list[str]:
        """Return the file paths changed by a PR (filenames only).

        Far cheaper than fetching the full diff — used as the fallback when a
        candidate PR has no cached fingerprint (or it's stale). Returns an empty
        list if the PR has vanished (closed/merged mid-review).
        """

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[str]:
            gh_repo = gh.get_repo(f"{owner}/{repo}")
            pr = gh_repo.get_pull(number)
            return [f.filename for f in itertools.islice(pr.get_files(), limit)]

        try:
            return await asyncio.to_thread(_fetch)
        except GithubException as e:
            if getattr(e, "status", None) == 404:
                return []
            raise ProviderError(f"Failed to fetch PR files: {e}") from e
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR files: {e}") from e

    async def post_review(
        self,
        pr_info: PRInfo,
        result: ReviewResult,
        bot_name: str = "miracodeai",
    ) -> list[int]:
        if not result.comments:
            return []

        # The line GitHub anchors a comment to (the end line for multi-line).
        def _anchor(c: ReviewComment) -> int:
            return c.end_line if (c.end_line and c.end_line > c.line) else c.line

        review_comments: list[dict[str, str | int]] = []
        markers: list[str] = []
        for comment in result.comments:
            marker = _finding_id(pr_info, comment)
            markers.append(marker)
            body = _format_comment_body(comment, bot_name=bot_name)
            rc: dict[str, str | int] = {
                "path": comment.path,
                "body": f"{body}\n\n<!-- mira-finding:{marker} -->",
                "line": _anchor(comment),
            }
            if _anchor(comment) > comment.line:
                rc["start_line"] = comment.line
            review_comments.append(rc)

        review_body = ""
        if result.summary:
            review_body = f"**Mira Review Summary**\n\n{result.summary}"
        if result.key_issues:
            review_body += _format_key_issues(result.key_issues)

        token = await self._resolve_token()
        # PyGithub's normal retry policy can replay a POST after GitHub already
        # committed it. Retry reads only, including the read after an ambiguous write.
        gh = Github(token, base_url=_GITHUB_API_URL, retry=0, timeout=90)

        @_retry_transient
        def _target():
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            if pr_info.head_sha:
                if pr.head.sha != pr_info.head_sha or (
                    pr_info.base_sha and pr.base.sha != pr_info.base_sha
                ):
                    raise ProviderError("PR revision changed before publishing findings")
                return pr, gh_repo.get_commit(pr_info.head_sha)
            commits = list(pr.get_commits())
            if not commits:
                raise ProviderError("PR has no commits")
            return pr, commits[-1]

        def _post() -> list[int]:
            pr, latest_commit = _target()
            known: dict[str, int] = {}
            unique = {marker: i for i, marker in reversed(list(enumerate(markers)))}

            def _ids() -> list[int]:
                return [known.get(marker, 0) for marker in markers]

            def _observe(comments, *, own_review: bool = False) -> None:
                for posted in comments:
                    if not own_review and (
                        getattr(posted, "in_reply_to_id", None)
                        or not posted.user
                        or _normalize_login(posted.user.login) != _normalize_login(bot_name)
                    ):
                        continue
                    body = posted.body or ""
                    match = _FINDING_MARKER.search(body)
                    if match and match[1] in unique:
                        known[match[1]] = posted.id
                        continue
                    # Support pre-marker reviews and unchanged anchors after
                    # another push. Never match a stale line from another SHA.
                    line = posted.line
                    if not line and (own_review or posted.original_commit_id == pr_info.head_sha):
                        line = posted.original_line
                    title = _normalized_title(parse_bot_comment_metadata(body).get("title", ""))
                    for marker, i in unique.items():
                        c = result.comments[i]
                        if (
                            c.path == posted.path
                            and _anchor(c) == line
                            and (own_review or (title and _normalized_title(c.title) == title))
                        ):
                            known.setdefault(marker, posted.id)
                            break

            @_retry_transient
            def _reconcile() -> None:
                _observe(pr.get_review_comments())

            _reconcile()
            pending = [i for key, i in unique.items() if key not in known]
            if not pending:
                return _ids()
            try:
                review = pr.create_review(
                    commit=latest_commit,
                    body=review_body,
                    event="COMMENT",
                    comments=[review_comments[i] for i in pending],
                )
            except Exception as exc:
                _reconcile()
                if all(key in known for key in unique):
                    return _ids()
                if not isinstance(exc, GithubException) or exc.status != 422:
                    # No second blind POST, even if the read is eventually consistent.
                    raise
                logger.warning("Batch review rejected (422), posting only missing findings")
            else:
                try:
                    _observe(review.get_comments(), own_review=True)
                except Exception:
                    logger.debug("Could not map review comment IDs", exc_info=True)
                return _ids()

            # GitHub accepted no batch or a partial batch. Avoid resubmitting
            # already-visible inlines when falling back to individual requests.
            for i in pending:
                marker = markers[i]
                if marker in known:
                    continue
                rc = review_comments[i]
                try:
                    created = pr.create_review_comment(commit=latest_commit, **rc)
                    known[marker] = getattr(created, "id", 0) or 0
                except Exception as exc:
                    if isinstance(exc, GithubException) and exc.status == 422:
                        logger.warning("Invalid inline anchor %s:%s", rc["path"], rc["line"])
                        continue
                    _reconcile()
                    if marker not in known:
                        raise
            if not known and review_body:
                try:
                    pr.create_review(
                        commit=latest_commit, body=review_body, event="COMMENT", comments=[]
                    )
                except GithubException as exc:
                    logger.warning("Summary fallback rejected (%s)", exc.status)
            return _ids()

        lock_key = (asyncio.get_running_loop(), pr_info.owner, pr_info.repo, pr_info.number)
        lock = _publication_locks.setdefault(lock_key, asyncio.Lock())
        try:
            async with lock:
                return await asyncio.to_thread(_post)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to post review: {e}") from e

    async def post_comment(self, pr_info: PRInfo, body: str) -> int:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _post_comment() -> int:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            return issue.create_comment(body).id

        try:
            return await asyncio.to_thread(_post_comment)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to post comment: {e}") from e

    def _check_run_headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }

    async def audit_ci_checks(self, pr: PRInfo) -> list[dict]:
        """Get current check runs for the exact commit without exposing logs in review text."""
        headers = self._check_run_headers(await self._resolve_token())
        url = f"{_GITHUB_API_URL}/repos/{pr.owner}/{pr.repo}/commits/{pr.head_sha}/check-runs"
        async with httpx.AsyncClient(timeout=3) as client:
            rows = []
            for number in range(1, 4):
                response = await client.get(
                    url,
                    headers=headers,
                    params={"per_page": 100, "filter": "latest", "page": number},
                )
                response.raise_for_status()
                page = response.json()
                rows.extend(page["check_runs"])
                if page["total_count"] == len(rows):
                    return rows
            # An incomplete snapshot cannot establish a passing quality gate.
            return []

    async def write_audit_placeholder(
        self,
        pr_info: PRInfo,
        comment_id: int | None,
        body: str,
        *,
        can_publish: Callable[[], bool],
    ) -> int | None:
        """Write the placeholder identified by the bot's exact revision marker."""
        headers = self._check_run_headers(await self._resolve_token())
        repo_url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}"
        async with httpx.AsyncClient(timeout=10) as client:
            if not await audit_write_is_current(
                client, f"{repo_url}/pulls/{pr_info.number}", headers, pr_info, can_publish
            ):
                return None
            if comment_id is None:
                response = await client.post(
                    f"{repo_url}/issues/{pr_info.number}/comments",
                    headers=headers,
                    json={"body": body},
                )
            else:
                response = await client.patch(
                    f"{repo_url}/issues/comments/{comment_id}", headers=headers, json={"body": body}
                )
            response.raise_for_status()
            return int(response.json()["id"])

    async def start_check_run(
        self,
        pr_info: PRInfo,
        *,
        title: str = "",
        summary: str = "",
        details_url: str = "",
        can_publish: Callable[[], bool] | None = None,
        external_id: str = "",
        recover_app: str = "",
    ) -> int | None:
        """Create an in-progress check run for the PR head commit.

        Uses the Checks API: the run shows the bot avatar, a title/summary,
        and a details link (clickable from the PR checks section). No retry on
        transient errors — a missing ``checks: write`` permission surfaces as
        a single 403 instead of a retry storm.
        """
        if not pr_info.head_sha:
            return None
        token = await self._resolve_token()
        repo_url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}"
        url = f"{repo_url}/check-runs"
        headers = self._check_run_headers(token)
        payload: dict[str, Any] = {
            "name": _GITHUB_CHECK_RUN_NAME,
            "head_sha": pr_info.head_sha,
            "status": "in_progress",
            "started_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "output": {
                "title": title or _GITHUB_CHECK_RUN_NAME,
                "summary": summary,
                "text": "",
            },
        }
        if details_url:
            payload["details_url"] = details_url
        if external_id:
            payload["external_id"] = external_id
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resumed_id = None
                if recover_app and external_id:
                    response = await client.get(
                        f"{repo_url}/commits/{pr_info.head_sha}/check-runs",
                        params={
                            "check_name": _GITHUB_CHECK_RUN_NAME,
                            "filter": "all",
                            "per_page": 100,
                        },
                        headers=headers,
                    )
                    response.raise_for_status()
                    for row in response.json().get("check_runs", []):
                        if (
                            row.get("external_id") == external_id
                            and row.get("name") == _GITHUB_CHECK_RUN_NAME
                            and row.get("head_sha") == pr_info.head_sha
                            and (row.get("app") or {}).get("slug", "").casefold()
                            == recover_app.casefold().removesuffix("[bot]")
                            and row.get("status") == "in_progress"
                            and not row.get("conclusion")
                            and type(row.get("id")) is int
                            and row["id"] > 0
                        ):
                            resumed_id = int(row["id"])
                            break
                if can_publish is not None and not await audit_write_is_current(
                    client, f"{repo_url}/pulls/{pr_info.number}", headers, pr_info, can_publish
                ):
                    return None
                if resumed_id is not None:
                    return resumed_id
                resp = await client.post(
                    url,
                    json=payload,
                    headers=headers,
                )
        except (ConnectionError, TimeoutError, httpx.TransportError) as e:
            raise ProviderError(f"GitHub POST {url} failed: {e}") from e
        if resp.status_code == 403:
            # Check-run write is App-only (`checks: write` is granted to
            # GitHub App installations, not to personal tokens). Skip the
            # check run; the engine logs no status was published.
            logger.warning(
                "GitHub check-run create forbidden (needs a GitHub App "
                "installation with checks:write granted): %s",
                resp.text[:300],
            )
            return None
        if resp.status_code != 201:
            raise ProviderError(f"GitHub POST {url} → {resp.status_code}: {resp.text[:300]}")
        return int(resp.json()["id"])

    async def finish_check_run(
        self,
        pr_info: PRInfo,
        run_id: int | None,
        conclusion: CheckConclusion,
        *,
        title: str = "",
        summary: str = "",
        details: str = "",
    ) -> None:
        """Complete an in-progress check run with a conclusion.

        ``details`` goes into the check run's expandable DETAILS section
        (``output.text``); an empty string leaves the box blank.
        """
        if run_id is None:
            return
        token = await self._resolve_token()
        url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/check-runs/{run_id}"
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload: dict[str, Any] = {
            "status": "completed",
            "conclusion": conclusion,
            "completed_at": now,
            "output": {
                "title": title or _GITHUB_CHECK_RUN_NAME,
                "summary": summary,
                "text": details,
            },
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.patch(
                    url,
                    json=payload,
                    headers=self._check_run_headers(token),
                )
        except (ConnectionError, TimeoutError, httpx.TransportError) as e:
            raise ProviderError(f"GitHub PATCH {url} failed: {e}") from e
        if resp.status_code != 200:
            raise ProviderError(f"GitHub PATCH {url} → {resp.status_code}: {resp.text[:300]}")

    async def update_audit_check(
        self,
        pr_info: PRInfo,
        run_id: int,
        *,
        expected_app: str,
        conclusion: CheckConclusion | None,
        title: str,
        summary: str,
        details: str,
        can_publish: Callable[[], bool] | None = None,
        only_if_open: bool = False,
        finding_progress: bool = False,
    ) -> bool | Literal["historical"]:
        """Patch an existing check only after proving its head and owning GitHub App."""
        historical = False
        url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/check-runs/{run_id}"
        headers = self._check_run_headers(await self._resolve_token())
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(url, headers=headers)
            if response.status_code == 404:
                return False
            response.raise_for_status()
            check = response.json()
            if not expected_app or (
                check.get("id") != run_id
                or check.get("head_sha") != pr_info.head_sha
                or check.get("name") != _GITHUB_CHECK_RUN_NAME
                or (check.get("app") or {}).get("slug", "").casefold()
                != expected_app.casefold().removesuffix("[bot]")
            ):
                return False
            if only_if_open and (check.get("status") == "completed" or check.get("conclusion")):
                return True
            if finding_progress:
                pull_url = (
                    f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/pulls/{pr_info.number}"
                )
                response = await client.get(pull_url, headers=headers)
                response.raise_for_status()
                if not finding_pull_is_current(pr_info, response.json()):
                    historical = True
                    if check.get("status") == "completed" or check.get("conclusion"):
                        return "historical"
                    conclusion = "neutral"
                    title = "Historical code review"
                    summary = f"The audit of `{pr_info.head_sha}` is available in MIRA."
                    details = ""
            output = {"title": title, "summary": summary, "text": details}
            if (conclusion is None or check.get("conclusion") == conclusion) and all(
                (check.get("output") or {}).get(k) == value for k, value in output.items()
            ):
                return "historical" if historical else True
            patch: dict[str, Any] = {"output": output}
            if conclusion is not None:
                patch.update(status="completed", conclusion=conclusion)
                if check.get("completed_at"):
                    patch["completed_at"] = check["completed_at"]
            if can_publish is not None and not await asyncio.to_thread(can_publish):
                return False
            response = await client.patch(url, json=patch, headers=headers)
            response.raise_for_status()
        return "historical" if historical else True

    async def _find_audit_comment(self, pr_info: PRInfo, marker: str) -> int | None:
        """Look up only audit records written by this installation or CLI identity."""
        cursor = None
        while True:
            data = await self._graphql_request(
                _AUDIT_COMMENTS_QUERY,
                {
                    "owner": pr_info.owner,
                    "repo": pr_info.repo,
                    "number": pr_info.number,
                    "cursor": cursor,
                },
            )
            page = data["repository"]["pullRequest"]["comments"]
            for comment in page["nodes"]:
                if (
                    comment
                    and comment["viewerDidAuthor"]
                    and comment["body"].partition("\n")[0] == marker
                    and comment["fullDatabaseId"] is not None
                ):
                    return int(comment["fullDatabaseId"])
            info = page["pageInfo"]
            if not info["hasNextPage"]:
                return None
            if not info["endCursor"] or info["endCursor"] == cursor:
                raise ProviderError("GitHub audit comment pagination did not advance")
            cursor = info["endCursor"]

    async def find_bot_comment(self, pr_info: PRInfo, marker: str) -> int | None:
        @_retry_transient
        def _find(gh: Github) -> int | None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            for comment in issue.get_comments():
                if marker in comment.body:
                    return comment.id
            return None

        try:
            if _AUDIT_MARKER.fullmatch(marker):
                return await self._find_audit_comment(pr_info, marker)
            gh = self._make_client(await self._resolve_token())
            return await asyncio.to_thread(_find, gh)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to find bot comment: {e}") from e

    async def update_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _update() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            comment = issue.get_comment(comment_id)
            comment.edit(body)

        try:
            await asyncio.to_thread(_update)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to update comment: {e}") from e

    async def edit_audit_comment(
        self,
        pr_info: PRInfo,
        comment_id: int,
        rewrite: Callable[[str], str | None],
        *,
        expected_author: str = "",
        can_publish: Callable[[], bool] | None = None,
    ) -> bool | None:
        """Replace a section in an exact issue comment, when its marker matches."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def edit() -> bool | None:
            repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = repo.get_issue(pr_info.number)
            comment = issue.get_comment(comment_id)
            if (
                issue.number != pr_info.number
                or comment.id != comment_id
                or comment.issue_url != issue.url
            ):
                return False
            if expected_author:
                author = comment.user
                if (
                    author is None
                    or author.type != "Bot"
                    or author.login.casefold().removesuffix("[bot]")
                    != expected_author.casefold().removesuffix("[bot]")
                ):
                    return False
            body = comment.body or ""
            updated = rewrite(body)
            if updated is None:
                return False
            if updated != body:
                if can_publish is not None:
                    if not finding_pull_is_current(pr_info, repo.get_pull(pr_info.number).raw_data):
                        return None
                    if not can_publish():
                        return False
                comment.edit(updated)
            return True

        return await asyncio.to_thread(edit)

    async def reply_to_review_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        """Post a reply to an existing review (line) comment, threading it.

        Issue (PR-level) comments use ``post_comment``. Review comments are
        line-anchored and threaded; replying needs the PR-comments-replies
        REST endpoint, not ``create_comment``.
        """

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _reply() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            pr.create_review_comment_reply(comment_id, body)

        try:
            await asyncio.to_thread(_reply)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to reply to review comment: {e}") from e

    async def get_comment_body(self, pr_info: PRInfo, comment_id: int) -> str:
        """Fetch a review (line) comment's body by id. Best-effort."""

        token = await self._resolve_token()
        gh = self._make_client(token)

        def _fetch() -> str:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            return (pr.get_review_comment(comment_id).body or "")[:1500]

        try:
            return await asyncio.to_thread(_fetch)
        except Exception:
            return ""

    async def get_review_comment_data(self, pr_info: PRInfo, comment_id: int) -> dict:
        """Get the original comment and its immutable source anchor."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        def fetch() -> dict:
            repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = repo.get_pull(pr_info.number)
            return pr.get_review_comment(comment_id).raw_data

        return await asyncio.to_thread(fetch)

    async def get_pull_review_data(self, pr_info: PRInfo, review_id: int) -> dict:
        """Reload a native review from the original PR using the installation identity."""
        gh = self._make_client(await self._resolve_token())

        def fetch() -> dict:
            repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            return repo.get_pull(pr_info.number).get_review(review_id).raw_data

        return await asyncio.to_thread(fetch)

    async def get_issue_comment_data(self, pr_info: PRInfo, comment_id: int) -> dict:
        """Reload a general PR comment; its issue_url identifies the owning PR."""
        gh = self._make_client(await self._resolve_token())

        def fetch() -> dict:
            repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            return repo.get_issue_comment(comment_id).raw_data

        return await asyncio.to_thread(fetch)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type((httpx.TransportError, ConnectionError, TimeoutError)),
        reraise=True,
    )
    async def _graphql_request(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Execute a GraphQL request against the GitHub API."""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                _GRAPHQL_URL,
                json={"query": query, "variables": variables},
                headers={
                    "Authorization": f"bearer {await self._resolve_token()}",
                    "Content-Type": "application/json",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if "errors" in data:
                raise ProviderError(f"GraphQL errors: {data['errors']}")
            result: dict[str, Any] = data["data"]
            return result

    async def resolve_outdated_review_threads(self, pr_info: PRInfo) -> int:
        @_retry_transient
        async def _resolve() -> int:
            bot_login: str | None = None
            thread_ids: list[str] = []
            total_unresolved = 0
            cursor: str | None = None

            while True:
                variables: dict[str, Any] = {
                    "owner": pr_info.owner,
                    "repo": pr_info.repo,
                    "number": pr_info.number,
                    "cursor": cursor,
                }
                data = await self._graphql_request(_REVIEW_THREADS_QUERY, variables)

                if bot_login is None:
                    bot_login = data["viewer"]["login"]

                threads = data["repository"]["pullRequest"]["reviewThreads"]
                for node in threads["nodes"]:
                    if node["isResolved"]:
                        continue
                    comments = node["comments"]["nodes"]
                    if not comments:
                        continue
                    author = comments[0].get("author")
                    if author is None:
                        continue
                    if _normalize_login(author["login"]) == _normalize_login(bot_login):
                        total_unresolved += 1
                        if node["isOutdated"]:
                            thread_ids.append(node["id"])

                page_info = threads["pageInfo"]
                if not page_info["hasNextPage"]:
                    break
                cursor = page_info["endCursor"]

            logger.debug(
                "Brute-force resolver (viewer=%s): %d unresolved bot thread(s), "
                "%d outdated to resolve",
                bot_login,
                total_unresolved,
                len(thread_ids),
            )

            for thread_id in thread_ids:
                await self._graphql_request(_RESOLVE_THREAD_MUTATION, {"threadId": thread_id})

            return len(thread_ids)

        try:
            return await _resolve()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to resolve outdated review threads: {e}") from e

    async def get_unresolved_bot_threads(
        self, pr_info: PRInfo, bot_login: str | None = None
    ) -> list[UnresolvedThread]:
        """Fetch all unresolved review threads authored by the bot.

        If *bot_login* is ``None`` the authenticated user (viewer) is used,
        which is the reliable way to match the GitHub App's own comments.
        """
        threads: list[UnresolvedThread] = []
        viewer_login: str | None = None
        cursor: str | None = None

        while True:
            variables: dict[str, Any] = {
                "owner": pr_info.owner,
                "repo": pr_info.repo,
                "number": pr_info.number,
                "cursor": cursor,
            }
            try:
                data = await self._graphql_request(_REVIEW_THREADS_QUERY, variables)
            except ProviderError:
                raise
            except Exception as e:
                raise ProviderError(f"Failed to fetch review threads: {e}") from e

            if viewer_login is None:
                viewer_login = data["viewer"]["login"]

            effective_login = bot_login or viewer_login

            rt = data["repository"]["pullRequest"]["reviewThreads"]
            total_nodes = len(rt["nodes"])
            skipped_resolved = 0
            skipped_no_comments = 0
            skipped_author = 0

            for node in rt["nodes"]:
                if node["isResolved"]:
                    skipped_resolved += 1
                    continue
                comments = node["comments"]["nodes"]
                if not comments:
                    skipped_no_comments += 1
                    continue
                first = comments[0]
                author = (first.get("author") or {}).get("login", "")
                if _normalize_login(author) != _normalize_login(effective_login):
                    skipped_author += 1
                    logger.info(
                        "Skipping thread %s: author %r != %r",
                        node["id"],
                        author,
                        effective_login,
                    )
                    continue
                threads.append(
                    UnresolvedThread(
                        thread_id=node["id"],
                        path=first.get("path", ""),
                        line=first.get("line") or first.get("originalLine") or 0,
                        body=first.get("body", ""),
                        is_outdated=bool(node["isOutdated"]),
                    )
                )

            logger.info(
                "Page: %d nodes, %d resolved, %d no comments, %d wrong author, %d matched",
                total_nodes,
                skipped_resolved,
                skipped_no_comments,
                skipped_author,
                total_nodes - skipped_resolved - skipped_no_comments - skipped_author,
            )

            if rt["pageInfo"]["hasNextPage"]:
                cursor = rt["pageInfo"]["endCursor"]
            else:
                break

        logger.info(
            "get_unresolved_bot_threads (viewer=%s, match=%s): "
            "found %d thread(s) for PR %s (%d outdated)",
            viewer_login,
            effective_login,
            len(threads),
            pr_info.url,
            sum(1 for t in threads if t.is_outdated),
        )
        return threads

    async def get_pr_description(self, pr_info: PRInfo) -> str:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> str:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            return gh_repo.get_pull(pr_info.number).body or ""

        try:
            return await asyncio.to_thread(_fetch)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR description: {e}") from e

    async def update_pr_description(self, pr_info: PRInfo, body: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _edit() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            gh_repo.get_pull(pr_info.number).edit(body=body)

        try:
            await asyncio.to_thread(_edit)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to update PR description: {e}") from e

    async def add_label(self, pr_info: PRInfo, label: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _add() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            issue.add_to_labels(label)

        try:
            await asyncio.to_thread(_add)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to add label: {e}") from e

    async def remove_label(self, pr_info: PRInfo, label: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _remove() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            try:
                issue.remove_from_labels(label)
            except GithubException as exc:
                if exc.status == 404:
                    return
                raise

        try:
            await asyncio.to_thread(_remove)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to remove label: {e}") from e

    async def get_repo_tree(self, pr_info: PRInfo, ref: str) -> list[str]:
        """List every blob (file) path in the repo at a given ref.

        Used by JIT cross-file context: we fetch the tree once, then
        check which import-resolution candidates actually exist before
        spending API calls fetching their contents. One API call → up to
        thousands of paths in response.
        """
        url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/git/trees/{ref}?recursive=1"
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }

        @_retry_transient
        async def _fetch() -> list[str]:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers, follow_redirects=True)
                resp.raise_for_status()
                data = resp.json()
            return [item["path"] for item in data.get("tree", []) if item.get("type") == "blob"]

        try:
            return await _fetch()
        except Exception as exc:
            logger.debug("Failed to fetch repo tree: %s", exc)
            return []

    async def get_file_content(self, pr_info: PRInfo, path: str, ref: str) -> str:
        """Fetch file content at a specific ref via the REST API."""
        encoded_path = quote(path, safe="/")
        url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/contents/{encoded_path}"
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }

        @_retry_transient
        async def _fetch() -> str:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    url, headers=headers, params={"ref": ref}, follow_redirects=True
                )
                resp.raise_for_status()
                data = resp.json()
                content = data.get("content", "")
                return base64.b64decode(content).decode("utf-8")

        try:
            return await _fetch()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch file content: {e}") from e

    async def resolve_threads(self, pr_info: PRInfo, thread_ids: list[str]) -> int:
        """Resolve review threads by ID. Returns count of successfully resolved."""
        resolved = 0
        for tid in thread_ids:
            try:
                await self._graphql_request(_RESOLVE_THREAD_MUTATION, {"threadId": tid})
                resolved += 1
            except Exception as exc:
                logger.warning(
                    "Failed to resolve thread %s on PR %s: %s",
                    tid,
                    pr_info.url,
                    exc,
                )
        if resolved < len(thread_ids):
            logger.warning(
                "Resolved %d/%d threads on PR %s (%d failed)",
                resolved,
                len(thread_ids),
                pr_info.url,
                len(thread_ids) - resolved,
            )
        return resolved

    async def get_thread_id_for_comment(
        self,
        comment_node_id: str,
        pr_info: PRInfo,
    ) -> str | None:
        """Look up the review thread containing ``comment_node_id``.

        GitHub's GraphQL schema doesn't expose ``pullRequestReviewThread``
        directly on a ``PullRequestReviewComment``, so we paginate the PR's
        ``reviewThreads`` connection and match by comment node ID. Returns
        the thread's GraphQL ID (suitable for ``resolveReviewThread``), or
        ``None`` if no matching thread is found or it's already resolved.
        """
        cursor: str | None = None
        while True:
            try:
                data = await self._graphql_request(
                    _COMMENT_THREAD_QUERY,
                    {
                        "owner": pr_info.owner,
                        "repo": pr_info.repo,
                        "number": pr_info.number,
                        "cursor": cursor,
                    },
                )
            except Exception as exc:
                logger.warning(
                    "Failed to look up thread for comment %s: %s",
                    comment_node_id,
                    exc,
                )
                return None

            pr_data = (data.get("repository") or {}).get("pullRequest") or {}
            connection = pr_data.get("reviewThreads") or {
                "nodes": [],
                "pageInfo": {"hasNextPage": False},
            }
            for thread in connection.get("nodes") or []:
                comment_ids = {c["id"] for c in thread.get("comments", {}).get("nodes", [])}
                if comment_node_id in comment_ids:
                    if thread.get("isResolved"):
                        return None
                    thread_id: str = thread["id"]
                    return thread_id

            page = connection.get("pageInfo", {})
            if not page.get("hasNextPage"):
                return None
            cursor = page.get("endCursor")
            if cursor is None:
                logger.warning(
                    "hasNextPage=True but endCursor is None for comment %s; stopping pagination",
                    comment_node_id,
                )
                return None

    async def get_all_bot_threads(
        self, pr_info: PRInfo, bot_login: str | None = None, *, discussion: bool = False
    ) -> list[BotThreadRecord]:
        """Fetch all bot-authored review threads on a PR (resolved and unresolved)."""
        threads: list[BotThreadRecord] = []
        viewer_login: str | None = None
        cursor: str | None = None

        query = _REVIEW_THREADS_QUERY
        if discussion:
            query = (
                query.replace(
                    "comments(first: 1)",
                    "resolvedBy { login } replies: comments(last: 12) { pageInfo { hasPreviousPage } "
                    "nodes { id author { login } authorAssociation body } } comments(first: 1)",
                )
                .replace("author { login }", "author { login __typename }")
                .replace("reviewThreads(first:", "baseRefOid headRefOid reviewThreads(first:")
                .replace("originalLine", "originalLine fullDatabaseId originalCommit { oid }")
            )
        while True:
            variables: dict[str, Any] = {
                "owner": pr_info.owner,
                "repo": pr_info.repo,
                "number": pr_info.number,
                "cursor": cursor,
            }
            try:
                data = await self._graphql_request(query, variables)
            except ProviderError:
                raise
            except Exception as e:
                raise ProviderError(f"Failed to fetch review threads: {e}") from e

            if viewer_login is None:
                viewer_login = data["viewer"]["login"]

            effective_login = bot_login or viewer_login
            pull = data["repository"]["pullRequest"]
            rt = pull["reviewThreads"]
            current = (
                pull.get("headRefOid") == pr_info.head_sha
                and pull.get("baseRefOid") == pr_info.base_sha
            )

            for node in rt["nodes"]:
                comments = node["comments"]["nodes"]
                if not comments:
                    continue
                first = comments[0]
                author = (first.get("author") or {}).get("login", "")
                if (
                    not author
                    or _normalize_login(author) != _normalize_login(effective_login)
                    or (discussion and first["author"].get("__typename") != "Bot")
                ):
                    continue
                threads.append(
                    BotThreadRecord(
                        thread_id=node["id"],
                        path=first.get("path", ""),
                        line=first.get("line") or first.get("originalLine") or 0,
                        body=first.get("body", ""),
                        is_resolved=bool(node["isResolved"]),
                        is_outdated=bool(node["isOutdated"]),
                        root_comment_node_id=first.get("id") or "",
                        reply=_discussion_reply(node, first.get("id"), effective_login),
                        root_comment_id=int(first["fullDatabaseId"])
                        if re.fullmatch(r"[0-9]{1,20}", str(first.get("fullDatabaseId")))
                        else 0,
                        original_head=(first.get("originalCommit") or {}).get("oid") or "",
                        discussion_digest=_discussion_digest(node, first)
                        if discussion and bot_login and current
                        else "",
                    )
                )

            if rt["pageInfo"]["hasNextPage"]:
                cursor = rt["pageInfo"]["endCursor"]
            else:
                break

        logger.info(
            "get_all_bot_threads: %d thread(s) on PR %s (%d resolved)",
            len(threads),
            pr_info.url,
            sum(1 for t in threads if t.is_resolved),
        )
        return threads

    async def get_file_history(
        self,
        pr_info: PRInfo,
        paths: list[str],
        max_per_file: int = 5,
    ) -> dict[str, list[FileHistoryEntry]]:
        """Fetch recent commit history per file.

        Returns ``{path: [FileHistoryEntry, ...]}`` ordered most-recent first,
        capped at ``max_per_file`` per path. Used to give the review LLM
        context for "why does this code exist?" before it suggests deletion.

        Concurrency-bounded so a PR touching 50 files doesn't blow the rate
        limit; uses a small semaphore.
        """
        if not paths:
            return {}

        sem = asyncio.Semaphore(8)
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }
        base = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/commits"

        async def _fetch_one(
            client: httpx.AsyncClient, path: str
        ) -> tuple[str, list[FileHistoryEntry]]:
            async with sem:
                try:
                    resp = await client.get(
                        base,
                        headers=headers,
                        params={
                            "path": path,
                            "per_page": max_per_file,
                            **({"sha": pr_info.head_sha} if pr_info.head_sha else {}),
                        },
                    )
                    if resp.status_code != 200:
                        return path, []
                    data = resp.json()
                except Exception as exc:
                    logger.debug("File history fetch failed for %s: %s", path, exc)
                    return path, []

            entries: list[FileHistoryEntry] = []
            for item in data[:max_per_file]:
                commit = item.get("commit") or {}
                author = commit.get("author") or {}
                message = (commit.get("message") or "").strip()
                short_message = message.split("\n\n", 1)[0][:300]
                entries.append(
                    FileHistoryEntry(
                        sha=str(item.get("sha", ""))[:8],
                        message=short_message,
                        author=str(author.get("name", "")),
                        date=str(author.get("date", "")),
                    )
                )
            return path, entries

        async with httpx.AsyncClient(timeout=30) as client:
            results = await asyncio.gather(
                *[_fetch_one(client, p) for p in paths],
                return_exceptions=False,
            )

        return {path: hist for path, hist in results if hist}

    async def get_human_review_comments(
        self, pr_info: PRInfo, bot_login: str
    ) -> list[HumanReviewComment]:
        """Fetch all non-bot review comments (line-level) on a PR."""
        bot_norm = _normalize_login(bot_login)

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[HumanReviewComment]:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            results: list[HumanReviewComment] = []
            for c in pr.get_review_comments():
                author = c.user.login if c.user else ""
                if _normalize_login(author) == bot_norm:
                    continue
                results.append(
                    HumanReviewComment(
                        path=c.path or "",
                        line=(c.line or c.original_line or 0),
                        body=c.body or "",
                        author=author,
                    )
                )
            return results

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as e:
            raise ProviderError(f"Failed to fetch human review comments: {e}") from e

    async def get_review_inline_comments(self, pr_info: PRInfo, review_id: int) -> list[str]:
        """Return the bodies of the inline comments that belong to one review
        (matched via ``pull_request_review_id``). Used to classify whether an
        approval was a substantive review or a rubber-stamp."""

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[str]:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            return [
                c.body or ""
                for c in pr.get_review_comments()
                if getattr(c, "pull_request_review_id", None) == review_id
            ]

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as e:
            raise ProviderError(f"Failed to fetch review inline comments: {e}") from e
