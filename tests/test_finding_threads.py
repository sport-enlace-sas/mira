"""Replyable GitHub conversations for individually verified candidates."""

import json

import httpx
import pytest

from mira.models import PRInfo, ReviewComment, Severity

HEAD = "a" * 40
BASE = "b" * 40
MARKER = "<!-- mira-finding-thread:" + "c" * 64 + " -->"
PR = PRInfo(
    "review",
    "",
    "main",
    "feature",
    "https://github.com/acme/jobs/pull/7",
    7,
    "acme",
    "jobs",
    HEAD,
    BASE,
)
CANDIDATE = ReviewComment(
    "src/worker.py",
    12,
    None,
    Severity.WARNING,
    "bug",
    "Missing guard",
    "The worker publishes immediately.",
    0.98,
    suggestion="unchecked_patch()",
)


async def deliver(handler, *, guard=None):
    from mira.providers.github_finding_threads import deliver_thread

    async def allowed():
        return True if guard is None else guard()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as client:
        return await deliver_thread(
            client,
            PR,
            CANDIDATE,
            MARKER,
            "Review body",
            expected_app="audit-bot",
            can_publish=allowed,
            file_anchor_line=12,
        )


def remote(sha=HEAD):
    repo = {"full_name": "acme/jobs", "id": 4, "fork": False}
    return {
        "state": "open",
        "draft": False,
        "merged": False,
        "head": {"sha": sha, "repo": repo},
        "base": {"sha": BASE, "repo": repo},
    }


def posted(body, *, author="audit-bot[bot]", sha=HEAD):
    return {
        "id": 31,
        "node_id": "COMMENT_31",
        "user": {"login": author, "type": "Bot"},
        "original_commit_id": sha,
        "path": CANDIDATE.path,
        "original_line": 12,
        "body": body,
    }


async def test_lost_inline_response_reconciles_owned_root_at_original_commit_without_duplication():
    posts, comments = [], []

    def handler(req):
        path = req.url.path
        if req.method == "POST":
            payload = json.loads(req.content)
            posts.append(payload)
            comments.append(posted(payload["body"]))
            raise httpx.ReadTimeout("ambiguous", request=req)
        if path.endswith("/issues/7/comments"):
            return httpx.Response(200, json=[])
        if path.endswith("/pulls/7/comments"):
            return httpx.Response(200, json=comments)
        return httpx.Response(200, json=remote())

    result = await deliver(handler)
    assert len(posts) == 1 and posts[0]["commit_id"] == HEAD and posts[0]["line"] == 12
    assert posts[0]["body"].splitlines()[0] == MARKER
    assert (
        result["comment_id"] == 31
        and result["surface"] == "inline"
        and result["status"] == "existing"
    )


@pytest.mark.parametrize("accept_file", [True, False])
async def test_unanchorable_line_tries_replyable_file_then_exact_revision_pr_conversation(
    accept_file,
):
    writes = []

    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json=[] if req.url.path.endswith("comments") else remote())
        payload = json.loads(req.content)
        writes.append((req.url.path, payload))
        if (
            req.url.path.endswith("/issues/7/comments")
            or payload.get("subject_type") == "file"
            and accept_file
        ):
            return httpx.Response(201, json=posted(payload["body"]))
        return httpx.Response(
            422,
            json={"message": "Validation Failed", "errors": [{"field": "line", "code": "invalid"}]},
        )

    result = await deliver(handler)
    assert [p.get("subject_type", "line") for _, p in writes[:2]] == ["line", "file"]
    assert all(p.get("commit_id") == HEAD for _, p in writes[:2])
    assert writes[1][1]["body"].splitlines()[-1] == f"<!-- mira-finding-anchor:{HEAD}:12 -->"
    if accept_file:
        assert len(writes) == 2 and result["surface"] == "file"
    else:
        assert len(writes) == 3 and writes[-1][0].endswith("/issues/7/comments")
        assert HEAD in writes[-1][1]["body"] and "Quote reply" in writes[-1][1]["body"]
        assert result["surface"] == "issue_comment"


async def test_confirmed_legacy_root_is_reused_only_for_this_author_and_commit():
    from mira.providers.github import _finding_id

    legacy = f"Legacy review\n<!-- mira-finding:{_finding_id(PR, CANDIDATE)} -->"

    def handler(req):
        assert req.method == "GET"
        if req.url.path.endswith("/pulls/7/comments"):
            return httpx.Response(
                200,
                json=[
                    {**posted(MARKER, author="other[bot]"), "id": 4},
                    {**posted(legacy, sha="d" * 40), "id": 9},
                    {**posted(legacy), "id": 13},
                ],
            )
        return httpx.Response(200, json=[] if req.url.path.endswith("comments") else remote())

    result = await deliver(handler)
    assert result["status"] == "existing" and result["comment_id"] == 13


@pytest.mark.parametrize("outdated", [True, False])
async def test_changed_head_or_lost_lease_never_posts(outdated):
    def handler(req):
        assert req.method == "GET"
        return httpx.Response(
            200,
            json=[]
            if req.url.path.endswith("comments")
            else remote("e" * 40 if outdated else HEAD),
        )

    result = await deliver(handler, guard=lambda: outdated)
    assert result["status"] == "superseded" and not result.get("comment_id")


async def test_second_reviewable_file_keeps_a_native_thread_without_misattributing_the_line():
    from mira.providers.github_finding_threads import deliver_thread

    writes = []

    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json=[] if req.url.path.endswith("comments") else remote())
        payload = json.loads(req.content)
        writes.append(payload)
        if payload.get("path") != "src/dispatch.py":
            return httpx.Response(
                422,
                json={
                    "message": "Validation Failed",
                    "errors": [{"field": "path", "code": "invalid"}],
                },
            )
        return httpx.Response(201, json=posted(payload["body"]))

    async def active():
        return True

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as client:
        row = await deliver_thread(
            client,
            PR,
            CANDIDATE,
            MARKER,
            "Review body",
            expected_app="audit-bot",
            can_publish=active,
            file_anchor_line=12,
            alternative_file="src/dispatch.py",
        )
    assert row["surface"] == "file"
    assert [w["path"] for w in writes] == [CANDIDATE.path, CANDIDATE.path, "src/dispatch.py"]
    assert "mira-finding-anchor" not in writes[-1]["body"] and HEAD in writes[-1]["body"]


async def test_review_from_previous_base_with_identical_candidate_and_head_reuses_thread():
    old_body = f"{MARKER}\n<!-- mira-thread-revision:{'f' * 40}:{HEAD} -->\n\nEarlier conversation"

    def handler(req):
        assert req.method == "GET"
        if req.url.path.endswith("/pulls/7/comments"):
            return httpx.Response(200, json=[posted(old_body)])
        return httpx.Response(200, json=[] if req.url.path.endswith("comments") else remote())

    result = await deliver(handler)
    assert result["status"] == "existing" and result["comment_id"] == 31


@pytest.mark.parametrize("mismatched_repository", [False, True])
async def test_sqlite_worker_checks_manifest_scope_and_saves_the_native_receipt(
    tmp_path, monkeypatch, mismatched_repository
):
    import time
    from dataclasses import asdict
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from mira.ai.store import AIStore
    from mira.core import finding_threads
    from mira.core.finding_work import queue_records
    from mira.dashboard.db import AppDatabase

    db = AppDatabase(str(tmp_path / "jobs.db"), admin_password="local-test-only")
    store = AIStore(db, tmp_path / "private")
    assert db.enqueue_review_job(
        owner="acme",
        repo="jobs",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        pr_url=PR.url,
        pr_title="Review",
        installation_id=12,
        is_private=True,
    )
    job = store.rows("SELECT id FROM mira_review_jobs")[0][0]
    manifest = {
        "id": "worker-review",
        "job_id": job,
        "repository": "acme/jobs",
        "pr_number": 7,
        "head_sha": HEAD,
        "base_sha": BASE,
        "created_at": time.time(),
        "files": [],
    }
    context = {"pr": asdict(PR), "job_id": job, "installation_id": 12}
    records = queue_records([CANDIDATE])
    key = next(iter(records))
    store.enqueue_finding_verifications(manifest, context, records)
    store.attach_finding_delivery(manifest["id"], comment_id=4)
    work = store.claim_finding_verification()
    assert store.finish_finding_verification(
        manifest["id"],
        key,
        work["claim_token"],
        {
            "disposition": "inconclusive",
            "reason": "Retry policy unavailable.",
            "question": "Which retry policy applies?",
            "sources": [
                {"repository": "acme/jobs", "sha": HEAD, "path": CANDIDATE.path, "line": 12}
            ],
        },
    )
    claim = store.claim_finding_thread()
    writes = []
    if mismatched_repository:
        monkeypatch.setattr(
            store, "review_coverage", lambda _: {**manifest, "repository": "acme/unrelated"}
        )

    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json=[] if req.url.path.endswith("comments") else remote())
        writes.append(json.loads(req.content))
        return httpx.Response(201, json=posted(writes[-1]["body"]))

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        finding_threads.httpx,
        "AsyncClient",
        lambda **kw: async_client(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(
        finding_threads.GitHubProvider,
        "get_thread_id_for_comment",
        AsyncMock(return_value="THREAD_31"),
    )
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="audit-bot"),
        get_installation_token=AsyncMock(return_value="local-fixture"),
    )
    try:
        await finding_threads.process_finding_thread(store, app, claim)
        receipt = store.finding_thread_deliveries(manifest["id"])[key]
        if mismatched_repository:
            assert receipt["status"] == "queued" and not writes
        else:
            assert receipt["status"] == "posted" and receipt["comment_id"] == 31
            assert receipt["thread_id"] == "THREAD_31" and len(writes) == 1
            assert "Which retry policy applies?" in writes[0]["body"]
    finally:
        db._sqlite_conn.close()


@pytest.mark.parametrize("side", ["LEFT", "FILE"])
async def test_deleted_anchor_links_base_and_never_posts_a_right_side_line(side):
    from mira.core.finding_threads import finding_thread_body
    from mira.providers.github_finding_threads import deliver_thread

    history = {
        "repository": "acme/jobs",
        "sha": BASE,
        "path": CANDIDATE.path,
        "line": 12,
        "kind": "historical",
    }
    verdict = {
        "disposition": "inconclusive",
        "reason": "The current caller is unknown.",
        "anchor_side": side,
        "historical_sources": [history],
        "sources": [history],
        "highlights": [{**history, "quote": "return old_result"}],
    }
    body = finding_thread_body(PR, CANDIDATE, verdict, external_context=False)
    assert f"/blob/{BASE}/" in body and f"/blob/{HEAD}/" not in body and "BASE" in body
    writes = []

    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json=[] if req.url.path.endswith("comments") else remote())
        writes.append(json.loads(req.content))
        return httpx.Response(201, json=posted(writes[-1]["body"]))

    async def active():
        return True

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as client:
        row = await deliver_thread(
            client,
            PR,
            CANDIDATE,
            MARKER,
            body,
            expected_app="audit-bot",
            can_publish=active,
            anchor_side=side,
        )
    assert row["surface"] == ("inline" if side == "LEFT" else "file")
    assert (
        writes[0].get("side") == ("LEFT" if side == "LEFT" else None)
        and writes[0]["commit_id"] == HEAD
    )
    assert "mira-finding-anchor:" not in writes[0]["body"]


def test_inconclusive_thread_highlights_own_safe_code_and_hides_foreign_reason_or_suggestion():
    from mira.core.finding_threads import finding_thread_body

    row = {
        "disposition": "inconclusive",
        "reason": "Secret business contract in acme/customer.",
        "question": "Does acme/customer use PrivateLedger?",
        "sources": [
            {
                "repository": "acme/customer",
                "sha": "c" * 40,
                "path": "private/consumer.py",
                "line": 1,
            }
        ],
        "highlights": [
            {
                "repository": "acme/jobs",
                "sha": HEAD,
                "path": "src/worker.py",
                "line": 12,
                "quote": "dispatch(invoice)",
            },
            {
                "repository": "acme/customer",
                "sha": "c" * 40,
                "path": "private/consumer.py",
                "line": 1,
                "quote": "use(PrivateLedger)",
            },
        ],
    }
    body = finding_thread_body(PR, CANDIDATE, row, external_context=True)
    assert "dispatch(invoice)" in body.split("<details>", 1)[0]
    assert (
        "human" in body.lower() and "?" in body and "dispatch(invoice)" in body and "#L12" in body
    )
    assert not any(
        term in body
        for term in (
            "acme/customer",
            "PrivateLedger",
            "private/consumer.py",
            "unchecked_patch",
            "suggestion",
        )
    )
