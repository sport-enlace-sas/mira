"""Publish a single replyable, authenticated finding against its original GitHub revision."""

from __future__ import annotations

import hashlib
import re
from urllib.parse import quote

import httpx

from mira.core.evidence_sources import valid_pin
from mira.core.pinned_finding_tree import redact_evidence
from mira.models import PRInfo, ReviewComment
from mira.providers.github import _finding_id, finding_pull_is_current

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
        return finding_pull_is_current(pr, response.json()) and await can_publish()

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


_REVIEW_MARKER = re.compile(r"<!-- mira-finding-review:[0-9a-f]{64} -->")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ANCHOR_ERROR = re.compile(
    r"diff hunk|(?:line|position|path|anchor) (?:could not be resolved|is invalid|must be part of)|"
    r"not part of (?:the )?diff|outside the diff",
    re.I,
)
_COMMENT_FIELD = re.compile(r"comments(?:\[(\d+)\]|\.(\d+))[.\]]")
_ADD_THREAD = """
mutation($input: AddPullRequestReviewThreadInput!) {
  addPullRequestReviewThread(input: $input) { thread { id } }
}
"""
# GitHub limits comment bodies to 65,536 characters. Budget UTF-8 bytes conservatively.
_REVIEW_BODY_LIMIT = 65_536


def _clip_text(text, budget):
    data = text.encode("utf-8")
    return (
        text if len(data) <= budget else data[: max(0, budget - 3)].decode("utf-8", "ignore") + "…"
    )


async def _review_pages(client, endpoint, *, max_pages=None):
    # GitHub REST returns at most 100 per page. The PR files endpoint exposes 3,000 files.
    page = 1
    while max_pages is None or page <= max_pages:
        response = await client.get(endpoint, params={"per_page": 100, "page": page})
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Invalid GitHub collection")
        for row in rows:
            yield row
        if len(rows) < 100:
            break
        page += 1


def _app_authored(row, app):
    author = row.get("user") or {}
    return (
        author.get("type") == "Bot"
        and str(author.get("login", "")).removesuffix("[bot]").casefold() == app
    )


def _patch_spans(patch):
    """Use only covered rows of a single visible hunk, even when GitHub truncates a patch."""
    spans = []
    right = {}
    missing_newline = set()
    last_right = None
    start = None
    counts = [0, 0]
    for text in (patch or "").split("\n"):
        header = _HUNK.match(text)
        if header:
            start = (int(header[1]), int(header[3]))
            counts = [0, 0]
            spans.append((start, counts))
            last_right = None
        elif start and text:
            if text.startswith("\\ No newline at end of file"):
                if last_right is not None:
                    missing_newline.add(last_right)
                continue
            last_right = None
            if text[0] in ("-", " "):
                counts[0] += 1
            if text[0] in ("+", " "):
                last_right = start[1] + counts[1]
                right[last_right] = text[1:]
                counts[1] += 1
    return spans, right, missing_newline


def _review_inline(entry, files, revision, base_sha):
    finding = entry["candidate"]
    side = entry.get("anchor_side") or "RIGHT"
    path = entry.get("anchor_path") or finding.path
    if side == "FILE" or path not in files or type(finding.line) is not int or finding.line < 1:
        return None
    name, previous_name, (spans, right, missing_newline) = files[path]
    start = finding.line
    end = finding.end_line if type(finding.end_line) is int and finding.end_line > start else start
    index = 0 if side == "LEFT" else 1
    if not any(
        begin[index] <= start <= end < begin[index] + count[index] for begin, count in spans
    ):
        return None
    body = entry["body"]
    if (
        side == "RIGHT"
        and name == path == finding.path
        and not entry.get("external_context")
        and entry.get("inline_body")
        and finding.existing_code
    ):
        source = "\n".join(right[n] for n in range(start, end + 1))
        if finding.existing_code == source or (
            end not in missing_newline and finding.existing_code == source + "\n"
        ):
            body = entry["inline_body"]
    body = f"{entry['marker']}\n{revision}\n\n{body}"
    if side == "LEFT":
        body += (
            f"\n\n<!-- mira-finding-base-anchor:{base_sha}:{end}:{previous_name.encode().hex()} -->"
        )
    if len(body.encode()) > _REVIEW_BODY_LIMIT:
        return None
    comment = {"body": body, "path": name, "line": end, "side": side}
    if end > start:
        comment.update(start_line=start, start_side=side)
    return comment


_OUTSIDE = "### Findings outside the available diff"
_PAGE = re.compile(r"<!-- mira-finding-pages:([0-9a-f]{64}):(\d+):(\d+):(\d+) -->")


def _part_marker(marker, ordinal):
    digest = hashlib.sha256(f"{marker}:{ordinal}".encode()).hexdigest()
    return f"<!-- mira-finding-review:{digest} -->"


def _link_reused_discussions(summary, receipts, same_series):
    """Keep authenticated pre-existing discussions reachable from the new review."""
    seen = set(re.findall(r"https://github\.com/[^\s<>()]+", summary))
    links = []
    for receipt in receipts.values():
        url = receipt["url"]
        if url in seen or receipt.get("review_marker") in same_series:
            continue
        seen.add(url)
        label = "Review" if receipt["surface"] == "review_summary" else "Discussion"
        links.append(f"- [{label} {receipt.get('comment_id') or receipt.get('review_id')}]({url})")
    if not links:
        return summary
    heading = "### Previously Published Discussions"
    block = heading + "\n\n" + "\n".join(links)
    if heading in summary.splitlines():
        return summary.replace(heading, block, 1)
    # Place the links near the overview so a long optional issue table can be truncated.
    overview = summary.split("\n\n", 2)
    return "\n\n".join([*overview[:2], block, *overview[2:]])


def _summary_label(pr, entry, app):
    finding = entry["candidate"]
    path = entry.get("anchor_path") or finding.path
    sha = pr.base_sha if entry.get("anchor_side") == "LEFT" else pr.head_sha
    url = f"https://github.com/{pr.owner}/{pr.repo}/commit/{sha}"
    line = finding.line
    if entry.get("external_context"):
        # Raw candidate paths can identify a restricted dependency. Only an independently
        # pinned reference from this repository may name a file in the public review.
        own = f"{pr.owner}/{pr.repo}".casefold()
        verdict = entry.get("verdict") or {}
        anchors = [*(verdict.get("sources") or []), *(verdict.get("highlights") or [])]
        local = next(
            (
                r
                for r in anchors
                if isinstance(r, dict)
                and str(r.get("repository", "")).casefold() == own
                and r.get("sha") == sha
                and isinstance(r.get("path"), str)
                and _usable_path(r["path"])
                and type(r.get("line")) is int
                and r["line"] > 0
            ),
            {},
        )
        path, line = local.get("path", ""), local.get("line", 0)
    if _usable_path(path) and type(line) is int and line > 0:
        url = f"https://github.com/{pr.owner}/{pr.repo}/blob/{sha}/{quote(path)}#L{line}"
    digest = _MARKER.fullmatch(entry["marker"])[1]
    return f"[Pinned source]({url}) · Reply with `@{app} finding {digest} <your evidence or correction>`."


def _summary_prose(body, app):
    for noun in ("suggestion", "question"):
        footer = f"> Not useful? Reply `@{app} reject` to dismiss this {noun}."
        body = body.rstrip().removesuffix(footer)
    return body.rstrip()


def _compact_finding(body):
    """Preserve the public title and an answerable question before clipping supporting prose."""
    visible = body.split("\n---", 1)[0].split("<details>", 1)[0]
    lines = [
        line.strip()
        for line in visible.splitlines()
        if line.strip() and not line.lstrip().startswith(("![", "<", "```", "~~~"))
    ]
    if not lines:
        return "Which source or test settles this finding?"
    titles = [line for line in lines[:4] if line.startswith("**") and line.endswith("**")]
    first = titles[-1] if titles else lines[0].split("?", 1)[0] + ("?" if "?" in lines[0] else "")
    for line in lines[1:]:
        if "?" in line and line != first:
            return _clip_text(first, 180) + "\n\n" + _clip_text(line.split("?", 1)[0] + "?", 460)
    if titles:
        reason = next(
            (
                line
                for line in lines[lines.index(first) + 1 :]
                if not line.startswith(("**", "[", "#"))
            ),
            "",
        )
        if reason:
            return _clip_text(first, 180) + "\n\n" + _clip_text(reason, 380)
    return _clip_text(first, 480)


def _review_parts(pr, entries, comments, app, marker, revision, summary, inline_limit=0):
    # Reserve a readable public question, its source and its complete reply identity.
    # The overhead includes the series identity and visible page number when splitting.
    base = len(marker) + len(revision) + len(_OUTSIDE) + 220 + min(256, len(summary.encode()))
    groups = []
    group = []
    size = base
    inlines = 0
    for key, entry in entries.items():
        inline = key in comments
        cost = (
            0
            if inline
            else len(entry["marker"])
            + len(_summary_label(pr, entry, app).encode())
            + len(_compact_finding(_summary_prose(entry["body"], app)).encode())
            + 10
        )
        if group and (
            size + cost > _REVIEW_BODY_LIMIT
            or (inline and inline_limit and inlines >= inline_limit)
        ):
            groups.append(group)
            group = []
            size = base
            inlines = 0
        group.append(entry)
        size += cost
        inlines += int(inline)
    if group:
        groups.append(group)
    return groups


def _review_body(pr, entries, fallback, summary, app, marker, revision, page):
    # Only the leading ledger is protocol metadata. User prose cannot impersonate a receipt.
    header = "\n".join([marker, revision, *(entries[key]["marker"] for key in fallback)])
    if page:
        parent, ordinal, total, limit = page
        header += f"\n\n<!-- mira-finding-pages:{parent}:{ordinal}:{total}:{limit} -->\n**Review {ordinal} of {total}**"
    if not fallback:
        return header + "\n\n" + _clip_text(summary, _REVIEW_BODY_LIMIT - len(header.encode()) - 2)
    labels = [_summary_label(pr, entries[k], app) for k in fallback]
    safe_text = [_summary_prose(entries[k]["body"], app) for k in fallback]
    compact = [_compact_finding(text) for text in safe_text]
    pieces = [f"{text}\n\n{label}" for text, label in zip(compact, labels, strict=True)]
    reserved = "\n\n".join([header, "", _OUTSIDE, *pieces])
    available = _REVIEW_BODY_LIMIT - len(reserved.encode())
    if available < 0:
        raise ValueError("GitHub review page cannot hold all finding references.")
    intro = _clip_text(summary, min(available, max(256, available // 4))) if available >= 3 else ""
    free = available - len(intro.encode())
    for i, text in enumerate(safe_text):
        extra = len(text.encode()) - len(compact[i].encode())
        if extra <= free // (len(fallback) - i):
            pieces[i] = f"{text}\n\n{labels[i]}"
            free -= extra
    return "\n\n".join([header, intro, _OUTSIDE, *pieces])


def _remote_limit(response, count):
    if response.status_code == 413 and count > 1:
        return (count + 1) // 2
    if response.status_code == 422:
        for error in response.json().get("errors") or []:
            if isinstance(error, dict) and error.get("field") == "comments":
                message = str(error.get("message", ""))
                match = re.search(
                    r"(?:at most|maximum(?: is| of)?|limit(?: of)?)\s+(\d+)", message, re.I
                )
                if match and 0 < int(match[1]) < count:
                    return int(match[1])
    return 0


def _anchor_errors(response, count):
    if response.status_code != 422:
        return None
    error = response.json()
    errors = error.get("errors") or []
    fields = [str(e.get("field", "")) for e in errors if isinstance(e, dict)]
    if not any(
        f in {"line", "start_line", "side", "position", "path"} or _COMMENT_FIELD.search(f)
        for f in fields
    ) and not _ANCHOR_ERROR.search(str(errors) + " " + str(error.get("message", ""))):
        return None
    positions = {int(a or b) for f in fields for a, b in _COMMENT_FIELD.findall(f)}
    return {n for n in positions if n < count}


async def deliver_finding_review(
    client, pr, entries, *, expected_app, can_publish, review_marker, summary
):
    """Deliver ordered findings at the pinned revision, sharing native reviews up to GitHub limits."""
    return await _deliver_review_page(
        client, pr, entries, expected_app, can_publish, review_marker, summary
    )


async def _deliver_review_page(
    client,
    pr,
    entries,
    expected_app,
    can_publish,
    review_marker,
    summary,
    *,
    page=None,
    files=None,
    rejected=frozenset(),
):
    """All mutating requests reconcile a potentially committed result before a retry."""
    app = expected_app.removesuffix("[bot]").casefold()
    if (
        not _APP.fullmatch(app)
        or not _REVIEW_MARKER.fullmatch(review_marker)
        or pr.platform != "github"
        or not valid_pin(pr.owner, pr.repo, pr.head_sha)
        or not valid_pin(pr.owner, pr.repo, pr.base_sha)
    ):
        raise ValueError("Invalid GitHub finding review identity.")
    by_key = {e["key"]: e for e in entries}
    by_marker = {e["marker"]: e["key"] for e in entries}
    legacy = {}
    for entry in entries:
        if entry.get("status") == "confirmed":
            candidate = entry["candidate"]
            anchor = (f"<!-- mira-finding:{_finding_id(pr, candidate)} -->", candidate.path)
            # The old marker did not include the manifest's candidate key.
            legacy[anchor] = None if anchor in legacy else entry["key"]
    if (
        len(by_key) != len(entries)
        or len(by_marker) != len(entries)
        or any(not _MARKER.fullmatch(m) for m in by_marker)
        or any(e.get("anchor_side", "RIGHT") not in {"LEFT", "RIGHT", "FILE"} for e in entries)
    ):
        raise ValueError("Invalid or repeated GitHub finding identity.")
    pull = f"repos/{pr.owner}/{pr.repo}/pulls/{pr.number}"
    reviews = pull + "/reviews"
    revision = f"<!-- mira-thread-revision:{pr.base_sha}:{pr.head_sha} -->"
    superseded = {k: {"status": "superseded"} for k in by_key}
    same_head = re.compile(rf"<!-- mira-thread-revision:[a-f0-9]{{40}}:{pr.head_sha} -->")

    async def active():
        response = await client.get(pull)
        response.raise_for_status()
        return finding_pull_is_current(pr, response.json()) and await can_publish()

    previous = {}
    known_reviews = {}
    reported_limit = page[3] if page else 0
    last_page = (0, 0)
    same_series = {review_marker}
    parent_identity = page[0] if page else review_marker.split(":")[1][:64]

    def authenticated_marker(row, *, any_base=False):
        lines = (row.get("body") or "").splitlines()
        if (
            _app_authored(row, app)
            and row.get("commit_id") == pr.head_sha
            and len(lines) >= 2
            and (same_head.fullmatch(lines[1]) if any_base else lines[1] == revision)
            and _REVIEW_MARKER.fullmatch(lines[0])
            and type(row.get("id")) is int
            and row["id"] > 0
        ):
            return lines[0]
        return None

    def review_location(row, marker):
        rid = row["id"]
        return {
            "review_id": rid,
            "review_marker": marker,
            "review_url": f"https://github.com/{pr.owner}/{pr.repo}/pull/{pr.number}#pullrequestreview-{rid}",
        }

    def summary_receipts(row, marker, status):
        location = review_location(row, marker)
        receipts = {}
        for line in (row.get("body") or "").splitlines()[2:]:
            if not _MARKER.fullmatch(line):
                break
            if line in by_marker:
                receipts[by_marker[line]] = {
                    "status": status,
                    "surface": "review_summary",
                    "url": location["review_url"],
                    **location,
                }
        return receipts

    async def find_review():
        nonlocal reported_limit, last_page
        async for row in _review_pages(client, reviews):
            marker = authenticated_marker(row)
            if not marker and row.get("state") == "COMMENTED":
                # A retarget can transfer an unacknowledged delivery to another manifest.
                # Recover submitted receipts by their head-scoped candidate identities.
                if previous_marker := authenticated_marker(row, any_base=True):
                    known_reviews[row["id"]] = review_location(row, previous_marker)
                    previous.update(summary_receipts(row, previous_marker, "existing"))
                continue
            if marker and row.get("state") == "COMMENTED":
                known_reviews[row["id"]] = review_location(row, marker)
                for line in (row.get("body") or "").splitlines()[2:]:
                    if not line or _MARKER.fullmatch(line):
                        continue
                    series = _PAGE.fullmatch(line)
                    if series and series[1] == parent_identity:
                        same_series.add(marker)
                    if series and _part_marker(review_marker, int(series[2])) == marker:
                        reported_limit = max(reported_limit, int(series[4]))
                        last_page = max(last_page, (int(series[2]), int(series[3])))
                    break
            if marker == review_marker:
                return row
            if marker and row.get("state") == "COMMENTED":
                previous.update(summary_receipts(row, marker, "existing"))
        return None

    async def roots(endpoint, *, issue=False, review=None, status="existing"):
        found = {}
        async for row in _review_pages(client, endpoint):
            if not _app_authored(row, app) or row.get("in_reply_to_id"):
                continue
            content = (row.get("body") or "").splitlines()
            key = by_marker.get(content[0]) if content else None
            if key is None or len(content) < 2 or not same_head.fullmatch(content[1]):
                key = (
                    legacy.get((content[-1], row.get("path")))
                    if content and not issue and not review
                    else None
                )
                if key is None:
                    continue
            if not issue and (row.get("original_commit_id") or row.get("commit_id")) != pr.head_sha:
                continue
            if review and row.get("pull_request_review_id", review["id"]) != review["id"]:
                continue
            surface = (
                "issue_comment"
                if issue
                else "file"
                if row.get("subject_type") == "file"
                else "inline"
            )
            receipt = _delivery(row, pr, surface, status)
            rid = row.get("pull_request_review_id")
            if review:
                receipt.update(review_location(review, review_marker))
            elif rid in known_reviews:
                receipt.update(known_reviews[rid])
            elif type(rid) is int and rid > 0:
                receipt.update(
                    review_id=rid,
                    review_url=f"https://github.com/{pr.owner}/{pr.repo}/pull/{pr.number}#pullrequestreview-{rid}",
                )
            found[key] = receipt
        return found

    async def finish(review, status):
        if authenticated_marker(review) != review_marker or review.get("state") != "COMMENTED":
            raise ValueError("GitHub has not confirmed the submitted finding review.")
        rid = review["id"]
        receipts = {**previous, **summary_receipts(review, review_marker, status)}
        if set(by_key) - receipts.keys():
            receipts.update(await roots(f"{reviews}/{rid}/comments", review=review, status=status))
        if set(by_key) - receipts.keys():
            # A preceding rollout may already have delivered a root. Never post another review
            # while this manifest's submitted review is visible, even under eventual consistency.
            receipts.update(await roots(pull + "/comments"))
            receipts.update(
                await roots(f"repos/{pr.owner}/{pr.repo}/issues/{pr.number}/comments", issue=True)
            )
        if set(by_key) - receipts.keys():
            raise ValueError("GitHub has not exposed every finding receipt.")
        return {k: receipts[k] for k in by_key}

    draft = await find_review()
    if draft and draft.get("state") == "COMMENTED":
        return await finish(draft, "existing")
    if draft and draft.get("state") != "PENDING":
        return superseded

    async def withdraw():
        if draft:
            response = await client.delete(f"{reviews}/{draft['id']}")
            if response.status_code != 404:
                response.raise_for_status()
        return superseded

    if not await active():
        return await withdraw()
    previous.update(await roots(pull + "/comments"))
    previous.update(
        await roots(f"repos/{pr.owner}/{pr.repo}/issues/{pr.number}/comments", issue=True)
    )
    # When resuming a draft its roots belong to this review, not to a previous delivery.
    if draft:
        for key in await roots(f"{reviews}/{draft['id']}/comments", review=draft):
            previous.pop(key, None)
    pending = [k for k in by_key if k not in previous]
    if by_key and not pending and not draft:
        return previous
    summary = _link_reused_discussions(summary, previous, same_series)
    if not draft and last_page[0]:
        # Prior pages have irrevocably assigned receipts. Resume their numbered series
        # with only the unpublished candidates, even if GitHub rejected a whole hunk
        # that the files endpoint still presents as commentable.
        ordinal = last_page[0] + 1
        parent = review_marker.split(":")[1][:64]
        remaining = await _deliver_review_page(
            client,
            pr,
            [by_key[k] for k in pending],
            app,
            can_publish,
            _part_marker(review_marker, ordinal),
            summary,
            page=(parent, ordinal, max(ordinal, last_page[1]), reported_limit),
            files=files,
            rejected=rejected,
        )
        return {**previous, **remaining}
    if files is None:
        paths = {entry.get("anchor_path") or entry["candidate"].path for entry in by_key.values()}
        files = {}
        if paths:
            async for file in _review_pages(client, pull + "/files", max_pages=30):
                name = file.get("filename")
                matching = paths.intersection((name, file.get("previous_filename")))
                if matching and _usable_path(name):
                    spans = _patch_spans(file.get("patch"))
                    for path in matching:
                        previous_name = file.get("previous_filename") or name
                        files[path] = (
                            name,
                            previous_name if _usable_path(previous_name) else name,
                            spans,
                        )
                if paths.issubset(files):
                    break
    available = {
        k: c
        for k, entry in by_key.items()
        if k not in rejected and (c := _review_inline(entry, files, revision, pr.base_sha))
    }
    comments = {k: available[k] for k in pending if k in available}
    fallback = [k for k in pending if k not in comments]

    async def split_pages(limit, *, retire_draft=False):
        groups = _review_parts(pr, by_key, available, app, review_marker, revision, summary, limit)
        if len(groups) < 2:
            return None
        if retire_draft:
            # The exclusive pending review may already hold valid draft threads. They
            # are recreated in the submitted pages. A submitted review is never deleted.
            if (
                not draft
                or authenticated_marker(draft) != review_marker
                or draft.get("state") != "PENDING"
            ):
                raise ValueError("GitHub did not identify the owned draft to replace.")
            await withdraw()
        receipts = {}
        parent = page[0] if page else review_marker.split(":")[1][:64]
        parent_marker = f"<!-- mira-finding-review:{parent} -->"
        first = page[1] if page else 1
        total = max(page[2] if page else 0, first + len(groups) - 1)
        for ordinal, group in enumerate(groups, first):
            part = await _deliver_review_page(
                client,
                pr,
                group,
                app,
                can_publish,
                _part_marker(parent_marker, ordinal),
                summary,
                page=(parent, ordinal, total, limit),
                files=files,
                rejected={e["key"] for e in group if e["key"] not in available},
            )
            receipts.update(part)
        return receipts

    if not draft and (parts := await split_pages(reported_limit)) is not None:
        return parts

    async def recover_or_raise(exc):
        row = await find_review()
        if row and row.get("state") == "COMMENTED":
            return await finish(row, "existing")
        raise exc

    while draft is None:
        body = _review_body(pr, by_key, fallback, summary, app, review_marker, revision, page)
        if not await active():
            return superseded
        try:
            response = await client.post(
                reviews,
                json={
                    "event": "COMMENT",
                    "commit_id": pr.head_sha,
                    "body": body,
                    "comments": list(comments.values()),
                },
            )
            if (limit := _remote_limit(response, len(comments))) and (
                parts := await split_pages(limit)
            ):
                return parts
            invalid = _anchor_errors(response, len(comments))
            if invalid is None or not comments:
                response.raise_for_status()
                return await finish(response.json(), "posted")
        except (httpx.HTTPError, ValueError) as exc:
            return await recover_or_raise(exc)
        if existing := await find_review():
            if existing.get("state") == "COMMENTED":
                return await finish(existing, "existing")
            if existing.get("state") != "PENDING":
                return superseded
            draft = existing
            break
        # A confirmed anchor validation rejection created no review. Downgrade only
        # identified comments, or validate them individually in one unpublished draft.
        if not invalid and len(comments) == 1:
            invalid = {0}
        if invalid:
            for key in [k for i, k in enumerate(comments) if i in invalid]:
                fallback.append(key)
                del comments[key]
                del available[key]
            if parts := await split_pages(reported_limit):
                return parts
            continue
        if not await active():
            return superseded
        try:
            response = await client.post(
                reviews, json={"commit_id": pr.head_sha, "body": review_marker + "\n" + revision}
            )
            response.raise_for_status()
            draft = response.json()
        except (httpx.HTTPError, ValueError):
            draft = await find_review()
            if not draft:
                raise
    if draft.get("state") == "COMMENTED":
        return await finish(draft, "existing")
    if (
        authenticated_marker(draft) != review_marker
        or draft.get("state") != "PENDING"
        or not draft.get("node_id")
    ):
        raise ValueError("GitHub did not identify the pending finding review.")
    draft_comments = f"{reviews}/{draft['id']}/comments"
    visible = await roots(draft_comments, review=draft)
    for key, comment in comments.items():
        if key in visible:
            continue
        if not await active():
            return await withdraw()
        arg = {**comment, "pullRequestReviewId": draft["node_id"]}
        if "start_line" in arg:
            arg["startLine"], arg["startSide"] = arg.pop("start_line"), arg.pop("start_side")
        try:
            response = await client.post(
                "graphql", json={"query": _ADD_THREAD, "variables": {"input": arg}}
            )
            response.raise_for_status()
            outcome = response.json()
            errors = outcome.get("errors")
            if errors and all(_ANCHOR_ERROR.search(str(e.get("message", ""))) for e in errors):
                fallback.append(key)
                del available[key]
                continue
            if errors or not (
                (outcome.get("data") or {}).get("addPullRequestReviewThread") or {}
            ).get("thread"):
                raise ValueError("GitHub did not confirm the draft review thread.")
        except (httpx.HTTPError, ValueError):
            if key not in await roots(draft_comments, review=draft):
                raise
    if parts := await split_pages(reported_limit, retire_draft=True):
        return parts
    body = _review_body(pr, by_key, fallback, summary, app, review_marker, revision, page)
    if not await active():
        return await withdraw()
    try:
        response = await client.post(
            f"{reviews}/{draft['id']}/events", json={"event": "COMMENT", "body": body}
        )
        response.raise_for_status()
        return await finish(response.json(), "posted")
    except (httpx.HTTPError, ValueError) as exc:
        return await recover_or_raise(exc)
