"""Native GitHub review delivery against an in-memory REST/GraphQL transport."""

import hashlib
import json

import httpx
import pytest

from mira.models import PRInfo, ReviewComment, Severity

HEAD = "a" * 40
BASE = "b" * 40
PR = PRInfo("Changes", "", "main", "feature", "", 7, "acme", "library", HEAD, BASE)
BOT = {"login": "reviewer[bot]", "type": "Bot"}
MARKER = "<!-- mira-finding-review:" + "d" * 64 + " -->"
REVISION = f"<!-- mira-thread-revision:{BASE}:{HEAD} -->"
PATCH = "@@ -10,3 +10,4 @@\n keep\n-before\n+first\n+second\n last"
FILE = {"filename": "src/item.py", "patch": PATCH}
SUMMARY = "## Review findings\n\nStatic contract checks."


def entry(key, line=11, *, end=None, side="RIGHT", path="src/item.py"):
    digest = hashlib.sha256(key.encode()).hexdigest()
    candidate = ReviewComment(
        path, line, end, Severity.WARNING, "bug", "PRIVATE TITLE", "PRIVATE CONTENT", 0.9
    )
    return {
        "key": key,
        "marker": f"<!-- mira-finding-thread:{digest} -->",
        "candidate": candidate,
        "body": f"Public finding {key}. Which local rule handles this case?",
        "inline_body": f"Public finding {key}.\n\n```suggestion\nuse_guard()\n```",
        "anchor_path": path,
        "anchor_side": side,
        "file_anchor_line": 10,
        "alternative_file": "src/unrelated.py",
    }


class GitHub:
    def __init__(self):
        self.reviews, self.comments, self.posts = [], [], []
        self.files = [FILE]
        self.issues = []
        self.head, self.base, self.open = HEAD, BASE, True
        self.on_post = None

    def create(self, payload):
        rid = 90 + len(self.reviews)
        row = {
            "id": rid,
            "node_id": f"REVIEW_{rid}",
            "user": BOT,
            "body": payload["body"],
            "commit_id": HEAD,
            "state": "COMMENTED" if payload.get("event") else "PENDING",
        }
        self.reviews.append(row)
        for child in payload.get("comments", []):
            self.comment(rid, child)
        return row

    def comment(self, rid, child):
        cid = 1000 + len(self.comments)
        self.comments.append(
            {
                **child,
                "id": cid,
                "node_id": f"COMMENT_{cid}",
                "user": BOT,
                "pull_request_review_id": rid,
                "original_commit_id": HEAD,
            }
        )

    def __call__(self, request):
        path = request.url.path
        if request.method == "GET":
            if path.endswith("/files"):
                values = self.files
            elif path.endswith("/reviews"):
                values = self.reviews
            elif path.endswith("/comments"):
                if "/reviews/" in path:
                    rid = int(path.split("/")[-2])
                    values = [x for x in self.comments if x.get("pull_request_review_id") == rid]
                else:
                    values = self.issues if "/issues/" in path else self.comments
            else:
                assert path.endswith("/pulls/7")
                repo = {"full_name": "/".join(path.split("/")[2:4]), "id": 4, "fork": False}
                return httpx.Response(
                    200,
                    json={
                        "node_id": "PR_7",
                        "state": "open" if self.open else "closed",
                        "draft": False,
                        "merged": False,
                        "base": {"sha": self.base, "repo": repo},
                        "head": {"sha": self.head, "repo": repo},
                    },
                )
            page = int(request.url.params.get("page", "1"))
            return httpx.Response(200, json=values[(page - 1) * 100 : page * 100])
        body = json.loads(request.content) if request.content else {}
        self.posts.append((path, body))
        if self.on_post and (response := self.on_post(path, body, request)) is not None:
            return response
        if path.endswith("/reviews"):
            return httpx.Response(200, json=self.create(body))
        if path.endswith("/events"):
            rid = int(path.split("/")[-2])
            row = next(x for x in self.reviews if x["id"] == rid)
            row.update(state="COMMENTED", body=body["body"])
            return httpx.Response(200, json=row)
        raise AssertionError((path, body))


async def deliver(remote, entries, *, guard=True, summary=SUMMARY):
    from mira.providers.github_finding_threads import deliver_finding_review

    async def allowed():
        return guard

    async with httpx.AsyncClient(
        base_url="https://api.github.com/", transport=httpx.MockTransport(remote)
    ) as client:
        return await deliver_finding_review(
            client,
            PR,
            entries,
            expected_app="reviewer",
            can_publish=allowed,
            review_marker=MARKER,
            summary=summary,
        )


async def test_one_review_groups_original_ranges_and_explains_unanchorable_findings():
    remote = GitHub()
    rows = [
        entry("right", end=12),
        entry("left", side="LEFT"),
        entry("unchanged", line=80),
        entry("file", side="FILE"),
    ]
    rows[0]["candidate"].existing_code = "first\nsecond"
    result = await deliver(remote, rows)
    assert len(remote.posts) == 1
    path, payload = remote.posts[0]
    assert (
        path.endswith("/pulls/7/reviews")
        and payload["event"] == "COMMENT"
        and payload["commit_id"] == HEAD
    )
    right, left = payload["comments"]
    assert (right["line"], right["start_line"], right["side"], right["start_side"]) == (
        12,
        11,
        "RIGHT",
        "RIGHT",
    )
    assert left["line"] == 11 and left["side"] == "LEFT" and "start_line" not in left
    assert "```suggestion" in right["body"] and "```suggestion" not in left["body"]
    assert payload["body"].splitlines()[:2] == [MARKER, REVISION]
    for row in rows[2:]:
        assert row["marker"] in payload["body"].splitlines()
        assert (
            row["body"] in payload["body"]
            and f"@reviewer finding {row['marker'].split(':')[1][:64]}" in payload["body"]
        )
        assert result[row["key"]]["surface"] == "review_summary"
        assert result[row["key"]]["url"].endswith("#pullrequestreview-90")
    assert HEAD + "/src/item.py#L80" in payload["body"]
    assert "PRIVATE" not in str(remote.posts) and "suggestion" not in payload["body"]
    assert (
        result["right"]["comment_id"] == 1000
        and result["left"]["comment_node_id"] == "COMMENT_1001"
    )
    assert {r["review_id"] for r in result.values()} == {90}


async def test_lost_response_and_human_marker_reconcile_one_authenticated_native_review():
    remote = GitHub()
    human = {
        "id": 1,
        "state": "COMMENTED",
        "user": {"login": "reviewer", "type": "User"},
        "body": f"{MARKER}\n{REVISION}",
        "commit_id": HEAD,
    }
    remote.reviews = [human] * 100

    def lost(path, payload, request):
        remote.create(payload)
        raise httpx.ReadTimeout("unknown outcome", request=request)

    remote.on_post = lost
    rows = [entry("inline"), entry("summary", line=90)]
    first = await deliver(remote, rows)
    again = await deliver(remote, rows)
    assert len(remote.posts) == 1
    assert first["inline"]["comment_id"] == again["inline"]["comment_id"] == 1000
    assert first["summary"]["review_id"] == again["summary"]["review_id"] == 190
    assert all(r["status"] == "existing" for r in again.values())


@pytest.mark.parametrize("change", ["head", "base", "closed", "withdrawn"])
async def test_superseded_native_review_has_no_post(change):
    remote = GitHub()
    if change in {"head", "base"}:
        setattr(remote, change, "e" * 40)
    if change == "closed":
        remote.open = False
    result = await deliver(remote, [entry("one")], guard=change != "withdrawn")
    assert result["one"]["status"] == "superseded" and not remote.posts


async def test_an_indexed_anchor_rejection_keeps_other_threads_in_one_review():
    remote = GitHub()

    def reject(path, payload, request):
        if len(remote.posts) == 1:
            return httpx.Response(
                422,
                json={
                    "message": "Validation Failed",
                    "errors": [
                        {"field": "comments[1].line", "message": "Line could not be resolved"}
                    ],
                },
            )
        return None

    remote.on_post = reject
    rows = [entry("valid"), entry("rejected", line=12)]
    result = await deliver(remote, rows)
    assert len(remote.reviews) == 1 and len(remote.posts) == 2
    assert len(remote.comments) == 1 and result["valid"]["surface"] == "inline"
    assert (
        rows[1]["marker"] in remote.reviews[0]["body"]
        and result["rejected"]["surface"] == "review_summary"
    )
    assert "suggestion" not in remote.reviews[0]["body"]


async def test_summary_only_retry_keeps_reference_markers_inside_github_body_limit():
    remote = GitHub()
    rows = [entry(f"f{i}", line=400 + i) for i in range(24)]
    for row in rows:
        row["body"] += " å" * 1800
    first = await deliver(remote, rows, summary="Summary.\n" + "界" * 30000)
    second = await deliver(remote, rows)
    body = remote.reviews[0]["body"]
    assert len(remote.posts) == 1 and len(body.encode()) <= 65536
    assert all(row["marker"] in body.splitlines() for row in rows)
    assert {r["review_id"] for r in first.values()} == {90} and {
        r["status"] for r in second.values()
    } == {"existing"}


async def test_spam_rejection_and_unobservable_write_are_retryable_without_a_second_post():
    for code in (422, 503):
        remote = GitHub()
        remote.on_post = lambda *_, status=code: httpx.Response(
            status, json={"message": "temporary or throttled"}
        )
        with pytest.raises(httpx.HTTPStatusError):
            await deliver(remote, [entry("one")])
        assert len(remote.posts) == 1


async def test_unindexed_anchor_rejection_resumes_the_same_draft_and_submits_all_valid_threads():
    remote = GitHub()
    rows = [entry("one"), entry("two", line=12), entry("three", line=13)]

    def reject(path, payload, request):
        if path.endswith("/reviews") and payload.get("event") and not remote.reviews:
            return httpx.Response(
                422,
                json={"message": "Validation Failed", "errors": ["Line must be part of the diff"]},
            )
        if path == "/graphql":
            arg = payload["variables"]["input"]
            if arg["line"] == 12:
                return httpx.Response(
                    200,
                    json={
                        "errors": [
                            {"type": "UNPROCESSABLE", "message": "Line could not be resolved"}
                        ]
                    },
                )
            remote.comment(90, arg)
            if arg["line"] == 11 and len(remote.comments) == 1:
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(
                200, json={"data": {"addPullRequestReviewThread": {"thread": {"id": "THREAD"}}}}
            )
        return None

    remote.on_post = reject
    result = await deliver(remote, rows)
    assert len(remote.reviews) == 1 and remote.reviews[0]["state"] == "COMMENTED"
    assert [c["line"] for c in remote.comments] == [11, 13]
    assert sum(path.endswith("/events") for path, _ in remote.posts) == 1
    assert (
        result["two"]["surface"] == "review_summary"
        and rows[1]["marker"] in remote.reviews[0]["body"].splitlines()
    )
    assert all(r["review_id"] == 90 for r in result.values())


async def test_authenticated_previous_review_summary_keeps_its_original_receipt_and_reply_identity():
    remote = GitHub()
    older = "<!-- mira-finding-review:" + "e" * 64 + " -->"
    known, new = entry("known", line=80), entry("new")
    old = remote.create(
        {"event": "COMMENT", "body": f"{older}\n{REVISION}\n{known['marker']}\n\nEarlier question."}
    )
    remote.reviews.insert(
        0,
        {
            **old,
            "id": 27,
            "user": {"login": "other[bot]", "type": "Bot"},
            "body": f"{older}\n{REVISION}\n{new['marker']}",
        },
    )
    receipts = await deliver(remote, [known, new])
    assert len(remote.posts) == 1 and len(remote.comments) == 1
    assert receipts["known"]["review_marker"] == older and receipts["known"]["status"] == "existing"
    assert receipts["known"]["review_id"] == 90 and receipts["known"]["url"].endswith(
        "#pullrequestreview-90"
    )
    assert receipts["new"]["review_id"] != 90 and receipts["new"]["review_marker"] == MARKER
    assert (
        new["marker"] in remote.comments[0]["body"]
        and known["marker"] not in remote.posts[0][1]["body"]
    )


async def test_redirected_range_and_renamed_left_side_keep_suggestions_private():
    remote = GitHub()
    remote.files = [{**FILE, "previous_filename": "src/old.py"}]
    moved = entry("moved", path="src/original.py")
    moved["anchor_path"] = "src/item.py"
    renamed = entry("historical", path="src/old.py", side="LEFT")
    await deliver(remote, [moved, renamed])
    assert [c["path"] for c in remote.comments] == ["src/item.py", "src/item.py"]
    assert all("suggestion" not in c["body"] for c in remote.comments)
    assert remote.comments[1]["body"].endswith(
        f"<!-- mira-finding-base-anchor:{BASE}:11:{b'src/old.py'.hex()} -->"
    )


async def test_large_unanchorable_manifest_reuses_numbered_reviews_and_preserves_every_question():
    remote = GitHub()
    rows = [
        entry(f"record-{i:03}", path=f"src/{'component/' * 22}record-{i}.py", line=380 + i)
        for i in range(174)
    ]
    for row in rows:
        row["body"] = f"**Finding {row['key']}**\n\nWhich local test verifies {row['key']}?"
    interrupted = False

    def temporary(path, payload, request):
        nonlocal interrupted
        if len(remote.reviews) == 1 and not interrupted:
            interrupted = True
            return httpx.Response(503, json={"message": "try again"})
        return None

    remote.on_post = temporary
    with pytest.raises(httpx.HTTPStatusError):
        await deliver(remote, rows)
    result = await deliver(remote, rows)
    total = len(remote.reviews)
    assert total >= 2 and len(remote.posts) == total + 1
    again = await deliver(remote, rows)
    assert len(remote.posts) == total + 1 and set(result) == set(again) == {r["key"] for r in rows}
    bodies = [r["body"] for r in remote.reviews]
    assert all(len(body.encode()) <= 65536 for body in bodies)
    assert all(f"{i} of {total}" in body for i, body in enumerate(bodies, 1))
    assert len({body.splitlines()[0] for body in bodies}) == total
    for row in rows:
        receipt = again[row["key"]]
        body = next(r["body"] for r in remote.reviews if r["id"] == receipt["review_id"])
        assert sum(row["marker"] in page.splitlines() for page in bodies) == 1
        assert f"Which local test verifies {row['key']}?" in body
        assert receipt["review_marker"] == body.splitlines()[0] and receipt["status"] == "existing"


async def test_explicit_github_limit_splits_only_as_many_native_reviews_as_needed():
    remote = GitHub()

    def limit(path, payload, request):
        if len(payload.get("comments", [])) > 2:
            return httpx.Response(
                422,
                json={
                    "message": "Validation Failed",
                    "errors": [
                        {"field": "comments", "message": "A review may have at most 2 comments"}
                    ],
                },
            )
        return None

    remote.on_post = limit
    rows = [entry(str(n)) for n in range(5)]
    result = await deliver(remote, rows)
    assert len(remote.reviews) == 3 and [
        len([c for c in remote.comments if c["pull_request_review_id"] == r["id"]])
        for r in remote.reviews
    ] == [2, 2, 1]
    replay = await deliver(remote, rows)
    assert len(remote.posts) == 4 and {key: r["review_id"] for key, r in replay.items()} == {
        key: r["review_id"] for key, r in result.items()
    }


async def test_all_previous_authentic_receipts_skip_an_empty_followup_review():
    remote = GitHub()
    old = entry("old", line=200)
    marker = "<!-- mira-finding-review:" + "0" * 64 + " -->"
    remote.create(
        {"event": "COMMENT", "body": f"{marker}\n{REVISION}\n{old['marker']}\n\nPrior review."}
    )
    result = await deliver(remote, [old])
    assert not remote.posts and result["old"]["review_marker"] == marker


@pytest.mark.parametrize(
    ("original", "apply"),
    [
        ("  first\n  second\n  third", True),
        ("  first\n  different\n  third", False),
        ("first\n  second\n  third", False),
        ("  first\r\n  second\r\n  third", False),
    ],
)
async def test_suggestion_requires_the_complete_matching_right_preimage(original, apply):
    remote = GitHub()
    remote.files = [
        {
            "filename": "src/item.py",
            "patch": "@@ -10,2 +10,4 @@\n keep\n-before\n+  first\n+  second\n+  third",
        }
    ]
    item = entry("proof", end=13)
    item["candidate"].existing_code = original
    await deliver(remote, [item])
    assert ("```suggestion" in remote.comments[0]["body"]) is apply


@pytest.mark.parametrize("footer", ["question", "suggestion"])
async def test_restricted_summary_exposes_only_authorized_local_source_and_reply_command(footer):
    remote = GitHub()
    restricted = entry("external", path="restricted/contract.py", line=8)
    restricted.update(
        external_context=True,
        verdict={
            "sources": [
                {
                    "repository": "acme/private",
                    "sha": HEAD,
                    "path": "restricted/contract.py",
                    "line": 8,
                }
            ]
        },
    )
    restricted["body"] = (
        f"Public question?\n\n> Not useful? Reply `@reviewer reject` to dismiss this {footer}."
    )
    await deliver(remote, [restricted])
    body = remote.reviews[0]["body"]
    assert (
        "restricted/contract.py" not in body
        and "acme/private" not in body
        and "PRIVATE" not in body
    )
    assert (
        f"/commit/{HEAD}" in body
        and "@reviewer reject" not in body
        and "@reviewer finding" in body
        and "<your evidence or correction>" in body
    )


async def test_preexisting_confirmed_legacy_thread_is_reused_only_at_its_original_bot_path_and_head():
    from mira.providers.github import _finding_id

    remote = GitHub()
    row = entry("legacy")
    row["status"] = "confirmed"
    identity = f"<!-- mira-finding:{_finding_id(PR, row['candidate'])} -->"
    original = {
        "id": 65,
        "user": BOT,
        "original_commit_id": HEAD,
        "path": row["candidate"].path,
        "body": "Confirmed issue\n" + identity,
    }
    remote.comments = [
        {**original, "id": 5, "user": {**BOT, "type": "User"}},
        {**original, "id": 6, "path": "elsewhere.py"},
        {**original, "id": 7, "original_commit_id": "e" * 40},
        original,
    ]
    receipt = (await deliver(remote, [row]))["legacy"]
    assert not remote.posts and receipt["comment_id"] == 65 and receipt["status"] == "existing"


@pytest.mark.parametrize(
    "legacy_match", ["confirmed", "already_linked", "inconclusive", "ambiguous"]
)
async def test_legacy_migration_groups_only_new_findings_and_rejects_ambiguous_identities(
    legacy_match,
):
    from mira.providers.github import _finding_id

    remote = GitHub()
    old, new = entry("old"), entry("new", line=12)
    old["status"] = "inconclusive" if legacy_match == "inconclusive" else "confirmed"
    new["status"] = "confirmed"
    rows = [old, new]
    if legacy_match == "ambiguous":
        duplicate = entry("different key with same legacy identity")
        duplicate["status"] = "confirmed"
        rows.append(duplicate)
    identity = f"<!-- mira-finding:{_finding_id(PR, old['candidate'])} -->"
    remote.comments = [
        {
            "id": 65,
            "user": BOT,
            "original_commit_id": HEAD,
            "path": old["candidate"].path,
            "pull_request_review_id": 40,
            "body": "Old confirmed issue\n" + identity,
        }
    ]
    url = "https://github.com/acme/library/pull/7#discussion_r65"
    summary = SUMMARY
    if legacy_match == "already_linked":
        summary += f"\n\n### Previously Published Discussions\n\n- [Existing discussion]({url})"
    result = await deliver(remote, rows, summary=summary)
    assert len(remote.posts) == 1 and result["new"]["surface"] == "inline"
    if legacy_match in {"confirmed", "already_linked"}:
        assert remote.reviews[0]["body"].count(url) == 1
        assert result["new"]["url"] not in remote.reviews[0]["body"]
        assert len(remote.posts[0][1]["comments"]) == 1 and result["old"]["comment_id"] == 65
        assert result["old"]["review_id"] == 40 and result["new"]["review_id"] != 40
    else:
        assert len(remote.posts[0][1]["comments"]) == len(rows)
        assert all(result[e["key"]]["comment_id"] != 65 for e in rows)


@pytest.mark.parametrize("rejection", ["indexed", "draft"])
async def test_server_rejected_anchors_repartition_oversized_review_and_resume_only_missing_parts(
    rejection,
):
    remote = GitHub()
    path = f"src/{'component/' * 22}module.py"
    remote.files = [{**FILE, "filename": path}]
    rows = [entry(f"record-{i:03}", path=path, line=11 if i == 0 else 12) for i in range(174)]
    unrelated = {
        "id": 80,
        "node_id": "OTHER",
        "user": {"login": "other[bot]", "type": "Bot"},
        "state": "PENDING",
        "body": "A different pending review.",
        "commit_id": HEAD,
    }
    remote.reviews.append(unrelated)
    deleted = []
    delayed = False

    def scripted(url, payload, request):
        nonlocal delayed
        if request.method == "DELETE":
            rid = int(url.split("/")[-1])
            row = next(r for r in remote.reviews if r["id"] == rid)
            assert (
                row["state"] == "PENDING"
                and row["user"] == BOT
                and row["body"].splitlines()[0] == MARKER
            )
            deleted.append(rid)
            remote.reviews.remove(row)
            remote.comments[:] = [c for c in remote.comments if c["pull_request_review_id"] != rid]
            return httpx.Response(200, json={})
        if url == "/graphql":
            arg = payload["variables"]["input"]
            if arg["line"] == 12:
                return httpx.Response(
                    200, json={"errors": [{"message": "Line could not be resolved"}]}
                )
            rid = int(arg["pullRequestReviewId"].split("_")[1])
            remote.comment(rid, arg)
            return httpx.Response(
                200, json={"data": {"addPullRequestReviewThread": {"thread": {"id": "THREAD"}}}}
            )
        if url.endswith("/reviews") and payload.get("event"):
            comments = payload.get("comments", [])
            bad = [i for i, comment in enumerate(comments) if comment["line"] == 12]
            if bad:
                errors = [
                    {"field": f"comments[{i}].line", "message": "Line could not be resolved"}
                    for i in bad
                ]
                return httpx.Response(
                    422,
                    json={
                        "message": "Validation Failed",
                        "errors": errors
                        if rejection == "indexed"
                        else ["Line must be part of the diff"],
                    },
                )
            if any(r["state"] == "COMMENTED" for r in remote.reviews) and not delayed:
                delayed = True
                return httpx.Response(503, json={"message": "retry"})
        return None

    remote.on_post = scripted
    with pytest.raises(httpx.HTTPStatusError):
        await deliver(remote, rows)
    result = await deliver(remote, rows)
    again = await deliver(remote, rows)
    published = [r for r in remote.reviews if r["state"] == "COMMENTED"]
    assert unrelated in remote.reviews and len(published) == 2
    assert bool(deleted) == (rejection == "draft")
    assert all(f"Review {i} of 2" in r["body"] for i, r in enumerate(published, 1))
    assert all(len(r["body"].encode()) <= 65536 for r in published)
    assert len(remote.comments) == 1 and result[rows[0]["key"]]["surface"] == "inline"
    for row in rows[1:]:
        actual = next(r for r in published if row["marker"] in r["body"].splitlines())
        assert sum(row["marker"] in r["body"].splitlines() for r in published) == 1
        assert (
            result[row["key"]]["review_marker"]
            == again[row["key"]]["review_marker"]
            == actual["body"].splitlines()[0]
        )
