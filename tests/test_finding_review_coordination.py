"""Native reviews deliver each verified conversation once at its immutable revision."""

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
from tests import test_review_admission as admission_fixtures

# The queue fixture creates and drops one schema on the disposable CI PostgreSQL service.
postgres_outboxes = queue_fixtures.stores
version_db = admission_fixtures.version_db


@pytest.fixture
def version_stores(version_db, tmp_path):
    return (
        version_db,
        AIStore(version_db, tmp_path / "private"),
        AIStore(version_db, tmp_path / "private"),
    )


@pytest.fixture
def stores(tmp_path):
    db = AppDatabase(str(tmp_path / "jobs.db"), admin_password="local-test-only")
    try:
        yield db, AIStore(db, tmp_path / "private"), AIStore(db, tmp_path / "private")
    finally:
        db._sqlite_conn.close()


def admit(stores, manifest, titles, *, number=7, consolidated=False):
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
    context = {"pr": asdict(pr), "job_id": job, "installation_id": 42}
    if consolidated:
        context["delivery_mode"] = "consolidated"
    store.enqueue_finding_verifications(original, context, records)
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


@pytest.mark.parametrize("submitted", [True, False], ids=["posted", "retargeted-before-post"])
@pytest.mark.parametrize("observation_lag", [False, True], ids=["observed-base", "admitted-base"])
def test_late_historical_verdict_preserves_the_current_pair_finding(
    version_stores, submitted, observation_lag
):
    import json
    from dataclasses import replace

    db, store, restarted = version_stores
    first = PRInfo("Review", "", "main", "feature", "", 7, "acme", "jobs", "a" * 40, "b" * 40)
    second = replace(first, base_sha="c" * 40)

    def ready(pr):
        assert db.observe_review_version(
            pr.owner,
            pr.repo,
            pr.number,
            head=pr.head_sha,
            base=pr.base_sha,
            eligible=True,
            checked_at=time.time(),
        )

    for pr in (first, second):
        assert db.enqueue_review_job(
            owner=pr.owner,
            repo=pr.repo,
            pr_number=pr.number,
            pr_url=pr.url,
            pr_title=pr.title,
            head_sha=pr.head_sha,
            base_sha=pr.base_sha,
            installation_id=42,
            is_private=True,
            snapshot_data=json.dumps(asdict(pr)),
            authoritative=True,
            version_time=time.time(),
        )
        if pr == first or not observation_lag:
            ready(pr)
    records = queue_records(
        [
            ReviewComment(
                "src/main.py",
                1,
                None,
                Severity.WARNING,
                "bug",
                "missing guard",
                "missing guard",
                0.95,
            )
        ]
    )
    (key,) = records

    # The newer base's technical review completes first. Both snapshots verified the same claim.
    for index, (pr, mid) in enumerate([(second, "current"), (first, "earlier")]):
        job = store.rows("SELECT id FROM mira_review_jobs WHERE base_sha=?", (pr.base_sha,))[0][0]
        manifest = {
            "id": mid,
            "created_at": 100 + index,
            "job_id": job,
            "repository": "acme/jobs",
            "pr_number": 7,
            "base_sha": pr.base_sha,
            "head_sha": pr.head_sha,
        }
        store.enqueue_finding_verifications(
            manifest, {"pr": asdict(pr), "job_id": job, "installation_id": 42}, records
        )
        store.attach_finding_delivery(mid, comment_id=40 + index)
        verify_next(store, "confirmed")

    claim = restarted.claim_finding_review()
    assert claim["manifest_id"] == "current"
    if submitted:
        assert restarted.finish_finding_review(
            "current", claim["claim_token"], {key: {"status": "posted", "review_id": 81}}
        )
    ready(first)
    if not submitted:
        assert restarted.finish_finding_review(
            "current", claim["claim_token"], {key: {"status": "superseded"}}
        )
        returned = restarted.claim_finding_review()
        assert returned["manifest_id"] == "earlier"
        assert restarted.finish_finding_review(
            "earlier", returned["claim_token"], {key: {"status": "posted", "review_id": 82}}
        )
    ready(second)
    assert restarted.claim_finding_review() is None
    assert restarted.finding_thread_deliveries("current")[key]["review_id"] == (
        81 if submitted else 82
    )


def test_ready_observation_during_a_superseded_send_releases_the_same_pair_once(
    version_stores, monkeypatch
):
    db, store, _ = version_stores
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    (key,) = admit(version_stores, "ready-again", ["guard"])
    verify_next(store, "confirmed")
    sending = store.claim_finding_review()
    for eligible in [False, True]:
        now[0] += 1
        assert db.observe_review_version(
            "acme",
            "jobs",
            7,
            head=sending["head_sha"],
            base=sending["base_sha"],
            eligible=eligible,
            checked_at=now[0],
        )
    now[0] += 1
    assert store.finish_finding_review(
        "ready-again", sending["claim_token"], {key: {"status": "superseded"}}
    )
    resumed = store.claim_finding_review()
    assert resumed and resumed["review_marker"] == sending["review_marker"]
    assert store.finish_finding_review(
        "ready-again", resumed["claim_token"], {key: {"status": "superseded"}}
    )
    assert store.claim_finding_review() is None


def test_ready_findings_publish_in_batches_while_siblings_are_still_verifying(stores):
    _, store, restarted = stores
    keys = admit(stores, "first", ["one", "discarded", "three", "four", "still checking"])
    verify_next(store, "confirmed")
    early = store.claim_finding_review()
    assert early and [e["candidate_key"] for e in early["entries"]] == [keys[0]]
    assert store.finish_finding_review(
        "first",
        early["claim_token"],
        {keys[0]: {"status": "posted", "surface": "inline", "comment_id": 123}},
    )
    verify_next(store, "rejected")
    assert restarted.claim_finding_review() is None
    verify_next(store, "inconclusive")
    verify_next(store, "confirmed")
    admit(stores, "unrelated", ["waiting"], number=8)
    with ThreadPoolExecutor(2) as workers:
        claims = list(workers.map(lambda s: s.claim_finding_review(), [store, restarted]))
    (claim,) = [item for item in claims if item]
    assert claim["manifest_id"] == "first"
    assert [item["candidate_key"] for item in claim["entries"]] == keys[2:4]
    assert [item["status"] for item in claim["entries"]] == ["inconclusive", "confirmed"]
    assert claim["review_marker"].startswith("<!-- mira-finding-review:")
    assert claim["review_marker"] != early["review_marker"]
    assert claim["previous_threads"] == [
        {"url": "https://github.com/acme/jobs/pull/7#discussion_r123", "status": "confirmed"}
    ]
    assert restarted.claim_finding_review() is None
    assert restarted.finish_finding_review(
        "first",
        claim["claim_token"],
        {
            key: {"status": "posted", "surface": "review_summary", "review_id": 52}
            for key in keys[2:4]
        },
    )
    reference = claim["entries"][0]["marker"].split(":")[1].split()[0]
    feedback = store.finding_feedback_receipt("acme/jobs", 7, 42, reference)
    assert feedback["review_id"] == 52 and feedback["review_marker"] == claim["review_marker"]


@pytest.mark.parametrize("reopened_status", ["queued", "rejected"])
@pytest.mark.parametrize("claim_method", ["claim_finding_review", "claim_finding_thread"])
def test_reopened_or_rejected_candidate_does_not_block_another_ready_pr(
    stores, reopened_status, claim_method
):
    _, store, restarted = stores
    (stale,) = admit(stores, "older", ["check again"])
    verify_next(store, "confirmed")
    admit(stores, "ready", ["publish"], number=8)
    verify_next(store, "confirmed")
    # A replay can reopen an old verdict while its original thread is still queued for GitHub.
    store.execute(
        "UPDATE ai_finding_candidates SET status='queued',verdict=NULL WHERE manifest_id=? AND candidate_key=?",
        ("older", stale),
    )
    store.execute("UPDATE ai_finding_groups SET finished_count=0 WHERE manifest_id=?", ("older",))
    if reopened_status == "rejected":
        verify_next(store, "rejected")
    claim = getattr(restarted, claim_method)()
    assert claim and claim["manifest_id"] == "ready" and claim["pr_number"] == 8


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


@pytest.mark.parametrize("old_status", ["posted", "queued"])
def test_fresh_findings_preserve_the_identity_of_a_preupgrade_native_review(
    stores, monkeypatch, old_status
):
    _, store, restarted = stores
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    first, later = admit(stores, "legacy", ["old review", "newly verified"])
    verify_next(store, "confirmed")
    # Simulate a pre-upgrade thread row without a persisted native batch membership.
    old = store.claim_finding_thread()
    legacy = "<!-- mira-finding-review:d818cb817456df98971d11324f8bbdcf799dc177e761b1401f91becf4927417f -->"
    if old_status == "posted":
        assert store.finish_finding_thread(
            "legacy",
            first,
            old["claim_token"],
            {
                "status": "posted",
                "surface": "review_summary",
                "review_id": 12,
                "review_marker": legacy,
            },
        )
    else:
        assert store.retry_finding_thread(
            "legacy", first, old["claim_token"], "reply lost", delay=30
        )
    verify_next(store, "inconclusive")
    fresh = restarted.claim_finding_review()
    assert [entry["candidate_key"] for entry in fresh["entries"]] == [later]
    assert fresh["review_marker"] != legacy
    if old_status == "queued":
        now[0] += 31
        retry = store.claim_finding_review()
        assert [entry["candidate_key"] for entry in retry["entries"]] == [first]
        assert retry["review_marker"] == legacy


async def test_lost_native_response_preserves_its_batch_while_later_findings_publish(
    stores, monkeypatch
):
    from mira.core import finding_threads
    from tests.test_github_finding_review import GitHub

    _, store, restarted = stores
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    first, question, stale = admit(
        stores, "incremental", ["missing guard", "Rollback may leave partial writes", "stale"]
    )
    remote = GitHub()
    remote.files = [{"filename": "src/main.py", "patch": "@@ -1 +1 @@\n-rollback(tx)\n+abort(tx)"}]
    lose_read = False

    def lose_write_response(path, payload, request):
        nonlocal lose_read
        remote.on_post = None
        remote.create(payload)
        lose_read = True
        raise httpx.ReadTimeout("reply lost", request=request)

    def transport(request):
        nonlocal lose_read
        if lose_read and request.method == "GET" and request.url.path.endswith("/reviews"):
            lose_read = False
            return httpx.Response(503)
        return remote(request)

    remote.on_post = lose_write_response
    http_client = httpx.AsyncClient
    monkeypatch.setattr(
        finding_threads.httpx,
        "AsyncClient",
        lambda **kw: http_client(transport=httpx.MockTransport(transport), **kw),
    )

    async def threads(_provider, _pr, _app):
        return [
            SimpleNamespace(root_comment_node_id=c["node_id"], thread_id=f"thread-{c['id']}")
            for c in remote.comments
        ]

    monkeypatch.setattr(finding_threads.GitHubProvider, "get_all_bot_threads", threads)
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="reviewer"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    verify_next(store, "confirmed")
    early = store.claim_finding_review()
    assert early is not None
    await finding_threads.process_finding_review(store, app, early)
    assert len(remote.reviews) == 1 and len(remote.comments) == 1
    assert store.finding_thread_deliveries("incremental")[first]["status"] == "queued"
    old_line = {
        "repository": "acme/jobs",
        "sha": remote.base,
        "path": "src/main.py",
        "line": 1,
        "kind": "historical",
    }
    verify_next(
        store,
        "inconclusive",
        anchor_side="LEFT",
        historical_sources=[old_line],
        highlights=[{**old_line, "quote": "rollback(tx)"}],
    )
    later = restarted.claim_finding_review()
    assert later and [e["candidate_key"] for e in later["entries"]] == [question]
    assert later["review_marker"] != early["review_marker"]
    await finding_threads.process_finding_review(restarted, app, later)
    root = remote.comments[1]
    assert (root["path"], root["line"], root["side"]) == ("src/main.py", 1, "LEFT")
    assert (
        "Review question" in root["body"]
        and "Rollback may leave partial writes" not in root["body"]
    )
    assert "rollback(tx)" in root["body"] and f"/blob/{remote.base}/src/main.py#L1" in root["body"]
    assert "Who owns the retry?" in root["body"]
    assert all(r["commit_id"] == remote.head for r in remote.reviews)
    verify_next(store, "confirmed")
    now[0] += 31
    retry = restarted.claim_finding_review()
    assert retry and [e["candidate_key"] for e in retry["entries"]] == [first]
    assert retry["review_marker"] == early["review_marker"]
    await finding_threads.process_finding_review(restarted, app, retry)
    receipts = store.finding_thread_deliveries("incremental")
    assert [receipts[k]["thread_id"] for k in (first, question)] == ["thread-1000", "thread-1001"]
    assert receipts[first]["status"] == "existing" and receipts[first]["review_id"] == 90
    assert receipts[question]["status"] == "posted" and receipts[question]["review_id"] == 91
    remote.head = "f" * 40
    remaining = store.claim_finding_review()
    assert remaining and [e["candidate_key"] for e in remaining["entries"]] == [stale]
    await finding_threads.process_finding_review(store, app, remaining)
    assert store.finding_thread_deliveries("incremental")[stale]["status"] == "superseded"
    assert len(remote.posts) == len(remote.reviews) == len(remote.comments) == 2
    assert restarted.claim_finding_review() is None


async def test_every_receipt_reusing_a_reply_thread_keeps_its_thread_id(stores, monkeypatch):
    from mira.core import finding_threads
    from mira.providers import github_finding_threads

    _, store, _ = stores
    keys = admit(stores, "shared", ["one", "two"])
    for _ in keys:
        verify_next(store, "confirmed")

    async def reused(_client, _pr, entries, **kw):
        return {
            entry["key"]: {
                "status": "existing",
                "surface": "inline",
                "comment_id": 17,
                "comment_node_id": "COMMENT_17",
            }
            for entry in entries
        }

    monkeypatch.setattr(github_finding_threads, "deliver_finding_review", reused)
    monkeypatch.setattr(
        finding_threads.GitHubProvider,
        "get_all_bot_threads",
        AsyncMock(
            return_value=[SimpleNamespace(root_comment_node_id="COMMENT_17", thread_id="T17")]
        ),
    )
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="reviewer"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    await finding_threads.process_finding_review(store, app, store.claim_finding_review())
    receipts = store.finding_thread_deliveries("shared")
    assert [(receipts[k]["comment_id"], receipts[k].get("thread_id")) for k in keys] == [
        (17, "T17"),
        (17, "T17"),
    ]


async def wait_for_posted_reviews(store, manifest):
    async with asyncio.timeout(3):
        while True:
            receipts = await asyncio.to_thread(store.finding_thread_deliveries, manifest)
            if receipts and all(item["status"] == "posted" for item in receipts.values()):
                return receipts
            await asyncio.sleep(0.01)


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

    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="audit-bot"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    worker = asyncio.create_task(finding_threads.supervise_finding_threads(store, app))
    try:
        receipts = await wait_for_posted_reviews(store, "worker")
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    assert groups == [[good, question]]
    assert (summary_inputs[0]["manifest_id"], summary_inputs[0]["manifest_url"]) == ("worker", None)
    assert [row["review_id"] for row in receipts.values()] == [12, 12]


async def test_supervisor_delivers_another_pr_while_a_native_review_is_pending(stores, monkeypatch):
    from mira.core import finding_threads
    from mira.providers import github_finding_threads

    _, store, _ = stores
    first, second = "slow-pr", "ready-pr"
    (slow_key,) = admit(stores, first, ["guard"])
    verify_next(store, "confirmed")
    ready_keys = admit(stores, second, ["permission", "policy"], number=8)
    verify_next(store, "confirmed")
    verify_next(store, "confirmed")
    slow_started, release_slow = asyncio.Event(), asyncio.Event()

    async def publish(client, pr, entries, **kwargs):
        assert await kwargs["can_publish"]()
        if pr.number == 7:
            slow_started.set()
            await release_slow.wait()
        else:
            await slow_started.wait()
        return {
            entry["key"]: {"status": "posted", "surface": "review_summary", "review_id": pr.number}
            for entry in entries
        }

    monkeypatch.setattr(github_finding_threads, "deliver_finding_review", publish)
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="audit-bot"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    worker = asyncio.create_task(finding_threads.supervise_finding_threads(store, app))
    try:
        await asyncio.wait_for(slow_started.wait(), 3)
        receipts = await wait_for_posted_reviews(store, second)
        assert {key: item["review_id"] for key, item in receipts.items()} == dict.fromkeys(
            ready_keys, 8
        )
        assert store.finding_thread_deliveries(first)[slow_key]["status"] == "running"
        release_slow.set()
        assert (await wait_for_posted_reviews(store, first))[slow_key]["review_id"] == 7
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker


@pytest.mark.parametrize("reaudit", [False, True], ids=["same-manifest", "reaudit"])
async def test_overlapping_deliveries_wait_for_previous_native_review_on_the_same_head(
    stores, monkeypatch, reaudit
):
    from mira.core import finding_threads
    from mira.providers import github_finding_threads

    _, store, restarted = stores
    entered, release, requested = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = store.session_lock
    names, summaries = [], []

    @asynccontextmanager
    async def lock(name):
        names.append(name)
        if len(names) == 2:
            requested.set()
        async with original(name):
            yield

    async def publish(client, pr, entries, **kwargs):
        summaries.append(kwargs["summary"])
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
    monkeypatch.setattr(github_finding_threads, "deliver_finding_review", publish, raising=False)
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="audit-bot"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    admit(stores, "first", ["finding"] if reaudit else ["finding", "later"])
    verify_next(store, "confirmed")
    initial = store.claim_finding_review()
    assert initial is not None
    first = asyncio.create_task(finding_threads.process_finding_review(store, app, initial))
    await asyncio.wait_for(entered.wait(), 3)
    try:
        if reaudit:
            admit(stores, "replacement", ["finding"])
        verify_next(restarted, "confirmed")
        following = restarted.claim_finding_review()
        assert following and following["review_marker"] != initial["review_marker"]
        newer = asyncio.create_task(
            finding_threads.process_finding_review(restarted, app, following)
        )
        await asyncio.wait_for(requested.wait(), 3)
        assert names[0] == names[1]
    finally:
        release.set()
        await first
    await newer
    if not reaudit:
        assert "https://github.com/acme/jobs/pull/7#pullrequestreview-7" in summaries[1]


@pytest.mark.parametrize("postgres_outboxes", ["postgres"], indirect=True)
def test_postgres_review_claim_fences_expired_worker_and_settles_once(
    postgres_outboxes, monkeypatch
):
    from threading import Barrier

    store, replica, restarted, _ = postgres_outboxes
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    manifest, context, drafts = queue_fixtures.admission(
        "review-pg", candidates=("first", "human", "still checking")
    )
    store.enqueue_finding_verifications(manifest, context, drafts)
    store.attach_finding_delivery("review-pg", comment_id=17)
    verify_next(store, "confirmed")
    verify_next(replica, "inconclusive")
    start = Barrier(2)

    def claim(handle):
        start.wait(timeout=10)
        return handle.claim_finding_review(lease_seconds=5)

    with ThreadPoolExecutor(2) as workers:
        attempts = list(workers.map(claim, (store, replica)))
    claimed = [attempt for attempt in attempts if attempt]
    assert len(claimed) == 1
    first = claimed[0]
    assert [entry["candidate_key"] for entry in first["entries"]] == ["first", "human"]
    now[0] += 6
    retry = restarted.claim_finding_review()
    assert retry["claim_token"] != first["claim_token"]
    assert retry["review_marker"] == first["review_marker"]
    receipts = {
        key: {"status": "posted", "surface": "review_summary", "review_id": 21}
        for key in ("first", "human")
    }
    assert not store.finish_finding_review("review-pg", first["claim_token"], receipts)
    assert restarted.finish_finding_review("review-pg", retry["claim_token"], receipts)
    assert replica.claim_finding_review() is None
    assert {row["review_id"] for row in store.finding_thread_deliveries("review-pg").values()} == {
        21
    }


@pytest.mark.parametrize(
    "acknowledgement", ["before-post", "whole-batch-lost", "subset-lost", "legacy-subset-posted"]
)
async def test_reopened_member_of_retried_native_review_is_delivered_once(
    stores, monkeypatch, acknowledgement
):
    from mira.core import finding_threads
    from tests.test_github_finding_review import GitHub

    _, store, restarted = stores
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    first, second = admit(stores, "reopened-batch", ["old guard", "second guard"])
    for _ in range(2):
        verify_next(store, "confirmed")
    original = store.claim_finding_review()
    remote = GitHub()
    remote.files = []  # Both findings must be reconciled from authenticated native summary receipts.
    client = httpx.AsyncClient
    monkeypatch.setattr(
        finding_threads.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(remote), **kw),
    )
    app = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="reviewer"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )

    async def lose_receipt(claim):
        with monkeypatch.context() as patch:

            def disconnected(*args):
                raise ConnectionError("local receipt unavailable after GitHub submitted the review")

            patch.setattr(store, "finish_finding_review", disconnected)
            await finding_threads.process_finding_review(store, app, claim)

    if acknowledgement == "whole-batch-lost":
        await lose_receipt(original)
    else:
        store.retry_finding_review("reopened-batch", original["claim_token"], "retry", delay=30)
    now[0] += 90
    store.execute(
        "UPDATE ai_finding_candidates SET status='queued',verdict=NULL WHERE manifest_id=? AND candidate_key=?",
        ("reopened-batch", second),
    )
    store.execute(
        "UPDATE ai_finding_groups SET finished_count=1 WHERE manifest_id=?", ("reopened-batch",)
    )
    partial = restarted.claim_finding_review()
    assert [e["candidate_key"] for e in partial["entries"]] == [first]
    if acknowledgement == "subset-lost":
        await lose_receipt(partial)
    else:
        await finding_threads.process_finding_review(restarted, app, partial)

    if acknowledgement == "legacy-subset-posted":
        # An older sender persisted the receipt for A under a group marker still assigned to B.
        store.execute(
            "UPDATE ai_finding_review_members SET review_marker=? WHERE manifest_id=? AND candidate_key=?",
            (partial["review_marker"], "reopened-batch", second),
        )
    verify_next(store, "inconclusive")
    later = restarted.claim_finding_review()
    assert [e["candidate_key"] for e in later["entries"]] == [second]
    await finding_threads.process_finding_review(restarted, app, later)
    if acknowledgement == "subset-lost":
        now[0] += 180
        retry = store.claim_finding_review()
        assert [e["candidate_key"] for e in retry["entries"]] == [first]
        await finding_threads.process_finding_review(store, app, retry)
    receipts = restarted.finding_thread_deliveries("reopened-batch")
    assert all(receipts[key]["status"] in {"posted", "existing"} for key in (first, second))
    for entry in original["entries"]:
        assert sum(entry["marker"] in r["body"].splitlines() for r in remote.reviews) == 1
    assert len(remote.reviews) == (1 if acknowledgement == "whole-batch-lost" else 2)


def test_source_questions_stay_pending_in_the_summary_without_inline_delivery(stores):
    _, store, restarted = stores
    manifest = "review-questions"
    source, external, confirmed = admit(stores, manifest, ["Technical", "Business", "Risk"])
    verify_next(store, "inconclusive", delivery_scope="summary")
    verify_next(store, "inconclusive", question="What business rule applies?")
    verify_next(store, "confirmed")
    store.attach_finding_delivery(manifest, comment_id=7)
    assert set(restarted.finding_thread_deliveries(manifest)) == {external, confirmed}
    assert store.rows(
        "SELECT status FROM ai_finding_candidates WHERE candidate_key=?", (source,)
    ) == [("inconclusive",)]
