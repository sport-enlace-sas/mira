"""Publish a single replyable, authenticated finding against its original GitHub revision."""

from __future__ import annotations

import re

import httpx

from mira.core.evidence_sources import valid_pin
from mira.core.pinned_finding_tree import redact_evidence
from mira.models import PRInfo, ReviewComment
from mira.providers.github import _finding_id

_MARKER = re.compile(r"<!-- mira-finding-thread:([0-9a-f]{64}) -->")
_APP = re.compile(r"[a-zA-Z0-9-]{1,100}")


def _anchor_rejected(response: httpx.Response) -> bool:
    if response.status_code != 422:
        return False
    error = response.json()
    errors = error.get("errors") or []
    return any(
        isinstance(item, dict)
        and item.get("field") in {"path", "position", "line", "start_line", "subject_type"}
        for item in errors
    ) or bool(
        re.search(
            r"diff hunk|could not be resolved|not part of (?:the )?diff|outside the diff",
            str(errors) + str(error.get("message", "")),
            re.I,
        )
    )


def _delivery(row, pr, surface, status):
    comment_id = row.get("id")
    if type(comment_id) is not int or comment_id <= 0:
        raise ValueError("GitHub did not identify the finding comment.")
    anchor = "issuecomment-" if surface == "issue_comment" else "discussion_r"
    return {
        "status": status,
        "surface": surface,
        "comment_id": comment_id,
        "comment_node_id": row.get("node_id") or "",
        "url": f"https://github.com/{pr.owner}/{pr.repo}/pull/{pr.number}#{anchor}{comment_id}",
    }


def _usable_path(path: str) -> bool:
    return bool(
        path
        and path.isprintable()
        and len(path) <= 1024
        and not set(path.split("/")).intersection({"", ".", ".."})
        and redact_evidence(path) == path
    )


async def deliver_thread(
    client,
    pr: PRInfo,
    finding: ReviewComment,
    marker: str,
    body: str,
    *,
    expected_app: str,
    can_publish,
    reuse_confirmed: bool = True,
    file_anchor_line: int | None = None,
    alternative_file: str = "",
    anchor_side: str = "RIGHT",
    anchor_path: str = "",
) -> dict:
    """Reconcile ambiguity by reading GitHub. Every POST is guarded and issued once."""
    app = expected_app.removesuffix("[bot]").lower()
    marker_match = _MARKER.fullmatch(marker)
    if (
        not _APP.fullmatch(app)
        or not marker_match
        or pr.platform != "github"
        or not valid_pin(pr.owner, pr.repo, pr.head_sha)
        or not valid_pin(pr.owner, pr.repo, pr.base_sha)
    ):
        raise ValueError("Invalid finding thread identity")
    path = anchor_path or finding.path
    if anchor_side not in {"LEFT", "RIGHT", "FILE"}:
        raise ValueError("Invalid finding thread anchor side")
    location = f"repos/{pr.owner}/{pr.repo}"
    pull = f"{location}/pulls/{pr.number}"
    inline = pull + "/comments"
    issues = f"{location}/issues/{pr.number}/comments"
    revision = f"<!-- mira-thread-revision:{pr.base_sha}:{pr.head_sha} -->"
    same_head = re.compile(r"<!-- mira-thread-revision:[0-9a-f]{40}:" + pr.head_sha + r" -->")
    legacy = f"<!-- mira-finding:{_finding_id(pr, finding)} -->" if reuse_confirmed else None
    anchored_body = f"{marker}\n{revision}\n\n{body}"
    fallback_body = (
        f"{anchored_body}\n\nFinding reference: {marker_match[1]}\n\n"
        f"Use **Quote reply** on this comment, or respond in the PR with\n"
        f"`@{app} finding {marker_match[1]} <your evidence or correction>`."
    )

    async def find_existing():
        for endpoint in (inline, issues):
            page = 1
            while True:
                response = await client.get(endpoint, params={"per_page": 100, "page": page})
                response.raise_for_status()
                comments = response.json()
                if not isinstance(comments, list):
                    raise ValueError("Invalid GitHub comments response")
                for item in comments:
                    user = item.get("user") or {}
                    if (
                        user.get("type") != "Bot"
                        or user.get("login", "").removesuffix("[bot]").lower() != app
                        or item.get("in_reply_to_id")
                    ):
                        continue
                    content = (item.get("body") or "").splitlines()
                    exact_marker = (
                        len(content) >= 2
                        and content[0] == marker
                        and same_head.fullmatch(content[1])
                    )
                    if endpoint == issues:
                        if exact_marker:
                            return _delivery(item, pr, "issue_comment", "existing")
                        continue
                    if (item.get("original_commit_id") or item.get("commit_id")) != pr.head_sha:
                        continue
                    old = bool(
                        legacy and content and content[-1] == legacy and item.get("path") == path
                    )
                    if exact_marker or old:
                        surface = "file" if item.get("subject_type") == "file" else "inline"
                        return _delivery(item, pr, surface, "existing")
                if len(comments) < 100:
                    break
                page += 1
        return None

    async def active():
        response = await client.get(pull)
        response.raise_for_status()
        target = response.json()
        return (
            target.get("state") == "open"
            and (target.get("head") or {}).get("sha") == pr.head_sha
            and (target.get("base") or {}).get("sha") == pr.base_sha
            and await can_publish()
        )

    if existing := await find_existing():
        return existing
    writes = []
    if _usable_path(path):
        common = {"body": anchored_body, "commit_id": pr.head_sha, "path": path}
        if anchor_side != "FILE" and type(finding.line) is int and finding.line > 0:
            end = (
                finding.end_line
                if type(finding.end_line) is int and finding.end_line > finding.line
                else finding.line
            )
            if anchor_side == "LEFT":
                end = finding.line
            line = {**common, "line": end, "side": anchor_side}
            if end > finding.line:
                line.update(start_line=finding.line, start_side=anchor_side)
            writes.append((inline, line, "inline"))
        file_body = anchored_body
        if anchor_side == "RIGHT" and type(file_anchor_line) is int and file_anchor_line > 0:
            file_body += f"\n\n<!-- mira-finding-anchor:{pr.head_sha}:{file_anchor_line} -->"
        writes.append((inline, {**common, "subject_type": "file", "body": file_body}, "file"))
    if alternative_file != path and _usable_path(alternative_file):
        writes.append(
            (
                inline,
                {
                    "commit_id": pr.head_sha,
                    "path": alternative_file,
                    "subject_type": "file",
                    "body": anchored_body + "\n\n"
                    "GitHub placed this conversation on another changed file. "
                    "The original finding location is linked above.",
                },
                "file",
            )
        )
    writes.append((issues, {"body": fallback_body}, "issue_comment"))
    for endpoint, payload, surface in writes:
        if not await active():
            return {"status": "superseded"}
        try:
            response = await client.post(endpoint, json=payload)
            if surface != "issue_comment" and _anchor_rejected(response):
                continue
            response.raise_for_status()
            return _delivery(response.json(), pr, surface, "posted")
        except (httpx.HTTPError, ValueError):
            if existing := await find_existing():
                return existing
            raise
    raise ValueError("GitHub could not anchor the finding.")
