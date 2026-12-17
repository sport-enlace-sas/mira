"""Managed audits publish confirmed findings and defer questions until verification settles."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from mira.core import finding_threads
from tests import test_finding_review_coordination as coordination
from tests.test_github_finding_review import GitHub

stores = coordination.stores
version_db = coordination.version_db
version_stores = coordination.version_stores
admit = coordination.admit
verify_next = coordination.verify_next


def test_managed_review_publishes_only_confirmed_findings_while_verification_retries(
    version_stores,
):
    _, store, restarted = version_stores
    question, first, second, _ = admit(
        version_stores, "together", ["question", "first", "second", "third"], consolidated=True
    )
    verify_next(store, "inconclusive")
    assert restarted.claim_finding_review() is None
    assert restarted.claim_finding_thread() is None
    verify_next(store, "confirmed")
    verify_next(store, "confirmed")
    pending = store.claim_finding_verification()
    store.retry_finding_verification(
        "together", pending["candidate_key"], pending["claim_token"], "wait", delay=0
    )
    assert store.claim_finding_thread() is None
    early = restarted.claim_finding_review()
    assert early and [e["candidate_key"] for e in early["entries"]] == [first, second]
    assert restarted.finding_thread_deliveries("together")[question]["attempt"] == 0
    assert store.claim_finding_review() is None
    assert store.claim_finding_thread() is None
    assert restarted.finish_finding_review(
        "together",
        early["claim_token"],
        {
            first: {"status": "posted", "surface": "inline", "comment_id": 101},
            second: {"status": "posted", "surface": "inline", "comment_id": 102},
        },
    )
    assert store.claim_finding_review() is None
    retry = restarted.claim_finding_verification()
    assert restarted.finish_finding_verification(
        "together",
        retry["candidate_key"],
        retry["claim_token"],
        {"disposition": "rejected", "reason": "Counterexample."},
    )
    batch = restarted.claim_finding_review()
    assert [e["candidate_key"] for e in batch["entries"]] == [question]
    assert batch["review_marker"] != early["review_marker"]
    assert {t["url"] for t in batch["previous_threads"]} == {
        "https://github.com/acme/jobs/pull/7#discussion_r101",
        "https://github.com/acme/jobs/pull/7#discussion_r102",
    }
    assert not store.claim_finding_review()
    assert not store.claim_finding_thread()


async def test_partial_review_reconciles_an_inline_receipt_and_stops_on_push(stores, monkeypatch):
    _, store, restarted = stores
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    question, first, stale, _ = admit(
        stores,
        "live",
        ["Possible regression", "Missing guard", "Stale", "Pending"],
        consolidated=True,
    )
    remote = GitHub()
    remote.files = [{"filename": "src/main.py", "patch": "@@ -1 +1 @@\n-old()\n+new()"}]
    client = httpx.AsyncClient
    monkeypatch.setattr(
        finding_threads.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(remote), **kw),
    )
    # GitHub accepts the review, but the thread ID is not yet visible to the first worker.
    thread = SimpleNamespace(root_comment_node_id="COMMENT_1000", thread_id="T1000")
    monkeypatch.setattr(
        finding_threads.GitHubProvider, "get_all_bot_threads", AsyncMock(side_effect=[[], [thread]])
    )
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="reviewer"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    verify_next(store, "inconclusive")
    verify_next(store, "confirmed")
    early = store.claim_finding_review()
    await finding_threads.process_finding_review(store, app, early)
    ((path, payload),) = remote.posts
    assert path.endswith("/pulls/7/reviews")
    assert payload["event"] == "COMMENT" and payload["commit_id"] == remote.head
    assert "Verification in progress" in payload["body"]
    assert "1 confirmed finding" in payload["body"] and "0 possible findings" not in payload["body"]
    assert "Possible regression" not in payload["body"]
    (root,) = remote.comments
    assert (root["path"], root["line"], root["side"]) == ("src/main.py", 1, "RIGHT")
    assert "Missing guard" in root["body"]
    assert restarted.finding_thread_deliveries("live")[first]["status"] == "queued"
    now[0] += 31
    retry = restarted.claim_finding_review()
    assert retry["review_marker"] == early["review_marker"]
    await finding_threads.process_finding_review(restarted, app, retry)
    verify_next(store, "confirmed")
    remaining = store.claim_finding_review()
    remote.head = "f" * 40
    await finding_threads.process_finding_review(store, app, remaining)
    receipts = restarted.finding_thread_deliveries("live")
    assert receipts[first]["status"] == "existing" and receipts[first]["thread_id"] == "T1000"
    assert receipts[stale]["status"] == "superseded"
    assert receipts[question]["attempt"] == 0
    assert len(remote.posts) == len(remote.comments) == 1
    assert restarted.claim_finding_review() is None


def test_legacy_unfinished_group_can_still_deliver(stores):
    _, store, restarted = stores
    admit(stores, "early", ["one", "two"])
    verify_next(store, "confirmed")
    assert len(restarted.claim_finding_review()["entries"]) == 1
