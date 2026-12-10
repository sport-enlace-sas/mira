"""Native reviews are delivered once, after verification of their own immutable manifest."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from mira.ai.store import AIStore
from mira.core.finding_work import queue_records
from mira.dashboard.db import AppDatabase
from mira.models import PRInfo, ReviewComment, Severity
from tests import test_finding_queue as queue_fixtures

# The queue fixture creates and drops one schema on the disposable CI PostgreSQL service.
postgres_outboxes = queue_fixtures.stores


@pytest.fixture
def stores(tmp_path):
    db = AppDatabase(str(tmp_path / "jobs.db"), admin_password="local-test-only")
    try:
        yield db, AIStore(db, tmp_path / "private"), AIStore(db, tmp_path / "private")
    finally:
        db._sqlite_conn.close()


def admit(stores, manifest, titles, *, number=7):
    db, store, _ = stores
    pr = PRInfo("Review", "", "main", "feature", "", number, "acme", "jobs", "a" * 40, "b" * 40)
    db.enqueue_review_job(
        owner=pr.owner,
        repo=pr.repo,
        pr_number=number,
        head_sha=pr.head_sha,
        base_sha=pr.base_sha,
        pr_url="",
        pr_title="Review",
        installation_id=42,
        is_private=True,
    )
    job = store.rows("SELECT id FROM mira_review_jobs WHERE pr_number=?", (number,))[0][0]
    original = {
        "id": manifest,
        "created_at": time.time(),
        "job_id": job,
        "repository": "acme/jobs",
        "pr_number": number,
        "base_sha": pr.base_sha,
        "head_sha": pr.head_sha,
        "files": [{"path": "src/main.py", "status": "reviewed"}],
    }
    records = queue_records(
        [
            ReviewComment("src/main.py", 1, None, Severity.WARNING, "bug", title, title, 0.95)
            for title in titles
        ]
    )
    store.enqueue_finding_verifications(
        original, {"pr": asdict(pr), "job_id": job, "installation_id": 42}, records
    )
    store.attach_finding_delivery(manifest, comment_id=number)
    return list(records)


def verify_next(store, disposition, **details):
    work = store.claim_finding_verification()
    assert store.finish_finding_verification(
        work["manifest_id"],
        work["candidate_key"],
        work["claim_token"],
        {
            "disposition": disposition,
            "reason": "The saved source is pinned.",
            "question": "Who owns the retry?",
            **details,
        },
    )


def test_closed_manifest_claims_all_public_candidates_and_skips_an_unfinished_pr(stores):
    _, store, restarted = stores
    keys = admit(stores, "first", ["one", "two", "three"])
    verify_next(store, "confirmed")
    assert store.claim_finding_review() is None
    verify_next(store, "rejected")
    verify_next(store, "inconclusive")
    admit(stores, "unrelated", ["waiting"], number=8)
    with ThreadPoolExecutor(2) as workers:
        claims = list(workers.map(lambda s: s.claim_finding_review(), [store, restarted]))
    (claim,) = [item for item in claims if item]
    assert claim["manifest_id"] == "first"
    assert [item["candidate_key"] for item in claim["entries"]] == [keys[0], keys[2]]
    assert [item["status"] for item in claim["entries"]] == ["confirmed", "inconclusive"]
    assert claim["review_marker"].startswith("<!-- mira-finding-review:")
    assert restarted.claim_finding_review() is None


def test_reclaimed_review_fences_old_worker_and_preserves_native_receipts_on_reaudit(
    stores, monkeypatch
):
    _, store, restarted = stores
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    first, second = admit(stores, "initial", ["one", "two"])
    verify_next(store, "confirmed")
    verify_next(store, "inconclusive", anchor_path="src/before_rename.py", anchor_side="LEFT")
    old = store.claim_finding_review(lease_seconds=5)
    now[0] += 6
    recovered = restarted.claim_finding_review()
    assert recovered["review_marker"] == old["review_marker"]
    assert recovered["claim_token"] != old["claim_token"]
    review = {
        "review_id": 100,
        "review_url": "https://github.com/acme/jobs/pull/7#pullrequestreview-100",
    }
    receipts = {
        first: {
            **review,
            "status": "posted",
            "surface": "inline",
            "comment_id": 32,
            "thread_id": "thread-32",
        },
        second: {**review, "status": "posted", "surface": "review_summary"},
    }
    assert not store.finish_finding_review("initial", old["claim_token"], receipts)
    with pytest.raises(ValueError):
        restarted.finish_finding_review(
            "initial", recovered["claim_token"], {first: receipts[first]}
        )
    assert restarted.finish_finding_review("initial", recovered["claim_token"], receipts)
    row = restarted.finding_thread_deliveries("initial")[first]
    assert (row["review_id"], row["review_url"], row["thread_id"]) == (
        100,
        review["review_url"],
        "thread-32",
    )
    ref = recovered["entries"][1]["marker"].split(":")[1].split()[0]
    feedback = store.finding_feedback_receipt("acme/jobs", 7, 42, ref)
    assert feedback["review_id"] == 100 and feedback["surface"] == "review_summary"
    assert feedback["review_marker"] == recovered["review_marker"]
    assert (feedback["anchor_path"], feedback["anchor_side"]) == ("src/before_rename.py", "LEFT")
    assert "comment_id" not in feedback
    assert store.finding_feedback_receipt("acme/jobs", 7, 52, ref) is None
    now[0] += 1
    keys = admit(stores, "reaudit", ["one", "two", "new"])
    for disposition in ("confirmed", "inconclusive", "confirmed"):
        verify_next(store, disposition)
    claim = restarted.claim_finding_review()
    assert [item["candidate_key"] for item in claim["entries"]] == [keys[2]]
    assert {row["url"] for row in claim["previous_threads"]} == {
        "https://github.com/acme/jobs/pull/7#discussion_r32",
        review["review_url"],
    }
    assert restarted.finding_thread_deliveries("reaudit")[first]["comment_id"] == 32


def test_new_manifest_fences_whole_review_in_flight_and_backoff_stays_together(stores, monkeypatch):
    _, store, restarted = stores
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    keys = admit(stores, "older", ["one", "two"])
    for _ in keys:
        verify_next(store, "confirmed")
    first = store.claim_finding_review()
    now[0] += 1
    admit(stores, "newer", ["one", "two"])
    assert not store.is_finding_review_current("older", first["claim_token"], len(keys))
    assert not restarted.claim_finding_review()
    for _ in keys:
        verify_next(store, "confirmed")
    current = restarted.claim_finding_review()
    assert current["manifest_id"] == "newer"
    assert store.retry_finding_review("newer", current["claim_token"], "network", delay=15)
    assert not restarted.claim_finding_review()
    now[0] += 15
    assert [e["candidate_key"] for e in restarted.claim_finding_review()["entries"]] == keys


async def test_supervisor_uses_one_native_delivery_and_persists_each_receipt(stores, monkeypatch):
    from mira.core import finding_threads
    from mira.providers import github_finding_threads

    _, store, _ = stores
    good, question = admit(stores, "worker", ["guard", "policy"])
    verify_next(store, "confirmed")
    verify_next(store, "inconclusive")
    groups = []
    summary_inputs = []
    render_summary = finding_threads.finding_review_summary

    def capture_summary(*args, **kwargs):
        summary_inputs.append(kwargs)
        return render_summary(*args, **kwargs)

    monkeypatch.setattr(finding_threads, "finding_review_summary", capture_summary)

    async def deliver(client, pr, entries, *, expected_app, can_publish, review_marker, summary):
        assert await can_publish()
        assert expected_app == "audit-bot" and review_marker and summary
        groups.append([entry["key"] for entry in entries])
        assert entries[0]["anchor_path"] == "src/main.py"
        assert "Who owns the retry?" in entries[1]["body"]
        return {
            k: {"status": "posted", "review_id": 12, "surface": "review_summary"}
            for k in (good, question)
        }

    monkeypatch.setattr(github_finding_threads, "deliver_finding_review", deliver, raising=False)
    http_client = httpx.AsyncClient

    def forbid_legacy_request(_):
        raise AssertionError("Expected one grouped GitHub delivery")

    monkeypatch.setattr(
        finding_threads.httpx,
        "AsyncClient",
        lambda **kw: http_client(transport=httpx.MockTransport(forbid_legacy_request), **kw),
    )

    async def stop(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(finding_threads.asyncio, "sleep", stop)
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="audit-bot"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    with pytest.raises(asyncio.CancelledError):
        await finding_threads.supervise_finding_threads(store, app)
    assert groups == [[good, question]]
    assert (summary_inputs[0]["manifest_id"], summary_inputs[0]["manifest_url"]) == ("worker", None)
    assert [row["review_id"] for row in store.finding_thread_deliveries("worker").values()] == [
        12,
        12,
    ]


async def test_reaudit_waits_for_previous_native_review_in_flight_on_the_same_head(
    stores, monkeypatch
):
    from mira.core import finding_threads
    from mira.providers import github_finding_threads

    _, store, restarted = stores
    entered, release, requested = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = store.session_lock
    names = []

    @asynccontextmanager
    async def lock(name):
        names.append(name)
        if len(names) == 2:
            requested.set()
        async with original(name):
            yield

    async def publish(client, pr, entries, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return {
            entry["key"]: {"status": "posted", "surface": "review_summary", "review_id": 7}
            for entry in entries
        }

    monkeypatch.setattr(store, "session_lock", lock)
    monkeypatch.setattr(restarted, "session_lock", lock)
    monkeypatch.setattr(
        finding_threads, "finding_thread_body", lambda *args, **kw: "Owned finding."
    )
    monkeypatch.setattr(
        finding_threads, "finding_review_summary", lambda *args, **kw: "Summary", raising=False
    )
    monkeypatch.setattr(github_finding_threads, "deliver_finding_review", publish, raising=False)
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="audit-bot"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    admit(stores, "first", ["finding"])
    verify_next(store, "confirmed")
    first = asyncio.create_task(
        finding_threads.process_finding_review(store, app, store.claim_finding_review())
    )
    await asyncio.wait_for(entered.wait(), 3)
    try:
        admit(stores, "replacement", ["finding"])
        verify_next(restarted, "confirmed")
        newer = asyncio.create_task(
            finding_threads.process_finding_review(restarted, app, restarted.claim_finding_review())
        )
        await asyncio.wait_for(requested.wait(), 3)
        assert names[0] == names[1]
    finally:
        release.set()
        await asyncio.gather(first, newer)


@pytest.mark.parametrize("postgres_outboxes", ["postgres"], indirect=True)
def test_postgres_review_claim_fences_expired_worker_and_settles_once(
    postgres_outboxes, monkeypatch
):
    from threading import Barrier

    store, replica, restarted, _ = postgres_outboxes
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    manifest, context, drafts = queue_fixtures.admission("review-pg", candidates=("first", "human"))
    store.enqueue_finding_verifications(manifest, context, drafts)
    store.attach_finding_delivery("review-pg", comment_id=17)
    verify_next(store, "confirmed")
    assert replica.claim_finding_review() is None
    verify_next(replica, "inconclusive")
    start = Barrier(2)

    def claim(handle):
        start.wait(timeout=10)
        return handle.claim_finding_review(lease_seconds=5)

    with ThreadPoolExecutor(2) as workers:
        attempts = list(workers.map(claim, (store, replica)))
    (first,) = [attempt for attempt in attempts if attempt]
    assert [entry["candidate_key"] for entry in first["entries"]] == ["first", "human"]
    now[0] += 6
    retry = restarted.claim_finding_review()
    assert retry["claim_token"] != first["claim_token"]
    assert retry["review_marker"] == first["review_marker"]
    receipts = {
        key: {"status": "posted", "surface": "review_summary", "review_id": 21} for key in drafts
    }
    assert not store.finish_finding_review("review-pg", first["claim_token"], receipts)
    assert restarted.finish_finding_review("review-pg", retry["claim_token"], receipts)
    assert replica.claim_finding_review() is None
    assert {row["review_id"] for row in store.finding_thread_deliveries("review-pg").values()} == {
        21
    }
