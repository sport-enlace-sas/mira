"""Delivery and worker fencing for the durable per-finding queue."""

import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mira.ai.store import AIStore


@pytest.fixture(params=["sqlite", "postgres"])
def stores(request, tmp_path):
    def with_review_jobs(handles):
        handles[0].execute(
            "CREATE TABLE mira_review_jobs(id BIGINT PRIMARY KEY,platform TEXT,owner TEXT,repo TEXT,"
            "pr_number INTEGER,head_sha TEXT,base_sha TEXT,status TEXT,historical INTEGER,error TEXT)"
        )
        return handles

    if request.param == "sqlite":
        conns = [sqlite3.connect(tmp_path / "mira.db") for _ in range(4)]
        try:
            yield with_review_jobs(
                [
                    AIStore(
                        SimpleNamespace(_backend="sqlite", _sqlite_conn=c), tmp_path / "private"
                    )
                    for c in conns
                ]
            )
        finally:
            for conn in conns:
                conn.close()
        return
    url = os.getenv("MIRA_TEST_POSTGRES_URL") or os.getenv("MIRA_ADMISSION_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("A disposable PostgreSQL database is required")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    schema = "finding_queue_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            scoped = make_conninfo(url, options=f"-csearch_path={schema}")
            db = SimpleNamespace(_backend="postgres", _url=scoped)
            yield with_review_jobs([AIStore(db, tmp_path / "private") for _ in range(4)])
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def admission(group="one", *, base="b", candidates=("a", "b")):
    manifest = {
        "id": group,
        "created_at": time.time(),
        "job_id": 18,
        "repository": "acme/jobs",
        "pr_number": 15,
        "base_sha": base * 40,
        "head_sha": "e" * 40,
    }
    context = {
        "job_id": 18,
        "pr": {
            "owner": "acme",
            "repo": "jobs",
            "number": 15,
            "base_sha": base * 40,
            "head_sha": "e" * 40,
        },
        "private_evidence": "excerpt for authorized inference",
    }
    return manifest, context, {key: {"title": key, "path": "worker.py"} for key in candidates}


def test_admission_is_atomic_idempotent_and_locks_the_review_pair(stores):
    store, other, *_ = stores
    manifest, context, candidates = admission()
    with pytest.raises(ValueError):
        store.enqueue_finding_verifications(manifest, {**context, "head_sha": "f" * 40}, candidates)
    assert other.review_coverage("one") is None
    with pytest.raises(TypeError):
        store.enqueue_finding_verifications(manifest, context, {**candidates, "bad": {1, 2}})
    assert other.review_coverage("one") is None
    store.enqueue_finding_verifications(manifest, context, candidates)
    other.enqueue_finding_verifications(manifest, context, candidates)
    assert other.review_coverage("one") == manifest
    assert [r["candidate_key"] for r in other.finding_verification_detail("one")["items"]] == [
        "a",
        "b",
    ]
    changed, other_context, _ = admission(base="c")
    with pytest.raises(ValueError):
        other.enqueue_finding_verifications(changed, other_context, candidates)
    assert other.finding_verification_detail("one")["base_sha"] == "b" * 40


def test_backfill_preserves_a_preexisting_coverage_manifest(stores):
    store, other, *_ = stores
    manifest, context, candidates = admission()
    original = {**manifest, "files": [{"path": "original.py", "status": "reviewed"}]}
    store.save_review_coverage(original)
    other.enqueue_finding_verifications(manifest, context, candidates)
    assert store.review_coverage("one") == original
    assert other.finding_verification_detail("one")["counts"]["queued"] == 2


def test_parallel_consumers_share_work_and_rotate_between_manifests(stores):
    store = stores[0]
    store.enqueue_finding_verifications(*admission(candidates=("a", "b", "c", "d")))
    store.enqueue_finding_verifications(*admission("two", base="f", candidates=("x",)))
    first = store.claim_finding_verification()
    second = store.claim_finding_verification()
    assert (first["manifest_id"], second["manifest_id"]) == ("one", "two")
    with ThreadPoolExecutor(max_workers=4) as pool:
        claimed = list(pool.map(lambda handle: handle.claim_finding_verification(), stores))
    claimed = [c for c in claimed if c]
    assert sorted(c["candidate_key"] for c in claimed) == ["b", "c", "d"]
    assert len({c["claim_token"] for c in [first, second, *claimed]}) == 5
    assert not store.claim_finding_verification()


def test_expired_claim_recovers_one_item_and_fences_late_results(stores, monkeypatch):
    store, restarted, *_ = stores
    now = [1_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store.enqueue_finding_verifications(*admission(candidates=("a",)))
    old = store.claim_finding_verification(lease_seconds=10)
    assert old["context"]["pr"]["head_sha"] == "e" * 40
    assert store.renew_finding_claim("one", "a", old["claim_token"], lease_seconds=30)
    now[0] += 12
    assert restarted.claim_finding_verification() is None
    now[0] += 20
    new = restarted.claim_finding_verification(lease_seconds=10)
    assert new["candidate_key"] == "a" and new["attempt"] == 2
    assert not store.finish_finding_verification(
        "one", "a", old["claim_token"], {"status": "confirmed"}
    )
    assert not store.renew_finding_claim("one", "a", old["claim_token"], lease_seconds=15)
    assert restarted.retry_finding_verification(
        "one",
        "a",
        new["claim_token"],
        "source_timeout",
        delay=5,
        metrics={"trace_id": "trace-2", "input_tokens": 98},
    )
    assert restarted.claim_finding_verification() is None
    now[0] += 5
    final = store.claim_finding_verification()
    verdict = {"disposition": "pending", "reason": "Source unavailable", "trace_id": "trace-3"}
    assert store.finish_finding_verification("one", "a", final["claim_token"], verdict)
    assert restarted.claim_finding_verification() is None
    item = restarted.finding_verification_detail("one")["items"][0]
    assert item["status"] == "inconclusive" and item["verdict"] == verdict
    assert [(a["attempt"], a["outcome"]) for a in item["history"]] == [
        (1, "lease_expired"),
        (2, "retry"),
        (3, "inconclusive"),
    ]
    assert item["history"][-1]["trace_id"] == "trace-3"
    assert item["history"][1]["metrics"] == {"trace_id": "trace-2", "input_tokens": 98}
    assert all(a["started_at"] <= a["finished_at"] for a in item["history"])


def test_generation_delivery_preserves_destinations_and_never_acknowledges_newer_results(
    stores, monkeypatch
):
    store, other, *_ = stores
    now = [2_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store.enqueue_finding_verifications(*admission(candidates=("a", "b", "c")))
    assert store.pending_finding_publications() == []
    store.attach_finding_delivery("one", comment_id=17, check_run_id=None)
    other.attach_finding_delivery("one", comment_id=None, check_run_id=19)
    with pytest.raises(ValueError):
        other.attach_finding_delivery("one", comment_id=99, check_run_id=None)
    store.enqueue_finding_verifications(*admission("two", base="c"))
    with pytest.raises(ValueError):
        other.attach_finding_delivery("two", comment_id=17, check_run_id=None)
    (initial,) = store.pending_finding_publications()
    assert (initial["comment_id"], initial["check_run_id"]) == (17, 19)
    assert not other.pending_finding_publications()
    for key, status in [("a", "confirmed"), ("b", "rejected"), ("c", "inconclusive")]:
        claim = store.claim_finding_verification()
        while claim["manifest_id"] == "two":
            assert store.finish_finding_verification(
                "two", claim["candidate_key"], claim["claim_token"], {"status": "rejected"}
            )
            claim = store.claim_finding_verification()
        assert claim["candidate_key"] == key
        assert store.finish_finding_verification(
            "one", key, claim["claim_token"], {"status": status}
        )
    assert store.mark_finding_publication("one", initial["generation"])
    (final,) = other.pending_finding_publications()
    assert final["generation"] > initial["generation"]
    assert final["counts"] == {
        "queued": 0,
        "running": 0,
        "confirmed": 1,
        "rejected": 1,
        "inconclusive": 1,
    }
    assert not store.mark_finding_publication("one", initial["generation"])
    assert store.mark_finding_publication("one", final["generation"], error="network", delay=12)
    assert not other.pending_finding_publications()
    now[0] += 12
    (retry,) = other.pending_finding_publications()
    assert retry["generation"] == final["generation"]
    assert other.mark_finding_publication("one", retry["generation"])
    assert not store.pending_finding_publications()
    public = store.finding_verification_summaries(["one", "missing"])
    assert set(public) == {"one"} and public["one"]["counts"] == final["counts"]
    assert "private_evidence" not in str(public) and "worker.py" not in str(public)


def test_newer_run_takes_same_pair_delivery_and_old_sender_is_fenced(stores, monkeypatch):
    store, newer, *_ = stores
    now = [2_500.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store.enqueue_finding_verifications(*admission("old"))
    store.attach_finding_delivery("old", comment_id=224, check_run_id=182)
    (old,) = store.pending_finding_publications()
    assert store.is_finding_publication_current("old", old["generation"])
    now[0] += 1
    newer.enqueue_finding_verifications(*admission("next"))
    newer.attach_finding_delivery("next", comment_id=224, check_run_id=182)
    assert not store.is_finding_publication_current("old", old["generation"])
    assert not store.mark_finding_publication("old", old["generation"])
    store.attach_finding_delivery("old", comment_id=224, check_run_id=182)
    (current,) = store.pending_finding_publications()
    assert current["manifest_id"] == "next"
    assert newer.is_finding_publication_current("next", current["generation"])
    assert newer.mark_finding_publication("next", current["generation"])
    private = store.finding_verification_detail("old")
    assert private["superseded_by"] == "next" and private["comment_id"] == 224
    assert store.finding_predecessor_manifest_ids("next", comment_id=224) == ["old"]
    assert not store.finding_predecessor_manifest_ids("next", comment_id=500)
    assert len(private["items"]) == 2
    assert not store.pending_finding_publications()


def test_partial_publications_throttle_updates_and_final_verdict_bypasses_throttle(
    stores, monkeypatch
):
    store = stores[0]
    now = [3_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store.enqueue_finding_verifications(*admission(candidates=("a", "b", "c", "d")))
    store.attach_finding_delivery("one", comment_id=17)
    (initial,) = store.pending_finding_publications()
    assert store.mark_finding_publication("one", initial["generation"])
    for key in ("a", "b", "c", "d"):
        claimed = store.claim_finding_verification()
        assert store.finish_finding_verification(
            "one", key, claimed["claim_token"], {"status": "confirmed"}
        )
        pending = store.pending_finding_publications()
        if key in {"a", "d"}:
            (publication,) = pending
            assert store.mark_finding_publication("one", publication["generation"])
        else:
            assert not pending


def test_thread_outbox_recovers_a_lost_receipt_and_deduplicates_reaudits(stores, monkeypatch):
    store, restarted, *_ = stores
    now = [4_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store.enqueue_finding_verifications(
        *admission("first", candidates=("accepted", "discarded", "pending"))
    )
    for key, status in [
        ("accepted", "confirmed"),
        ("discarded", "rejected"),
        ("pending", "inconclusive"),
    ]:
        finding = store.claim_finding_verification()
        assert store.finish_finding_verification(
            "first", key, finding["claim_token"], {"status": status}
        )
    assert restarted.claim_finding_thread() is None
    store.attach_finding_delivery("first", comment_id=17)
    old = store.claim_finding_thread(lease_seconds=10)
    assert old["candidate_key"] == "accepted" and old["status"] == "confirmed"
    assert old["marker"].startswith("<!--") and "worker.py" not in old["marker"]
    other = restarted.claim_finding_thread()
    assert other["candidate_key"] == "pending" and other["status"] == "inconclusive"
    assert restarted.retry_finding_thread(
        "first", "pending", other["claim_token"], "api_unavailable", delay=200
    )
    assert not store.claim_finding_thread()
    now[0] += 11
    recovered = restarted.claim_finding_thread()
    assert recovered["marker"] == old["marker"] and recovered["attempt"] == 2
    assert not store.is_finding_thread_current("first", "accepted", old["claim_token"])
    receipt = {"status": "existing", "comment_id": 112, "surface": "inline"}
    assert restarted.finish_finding_thread("first", "accepted", recovered["claim_token"], receipt)
    assert not store.finish_finding_thread("first", "accepted", old["claim_token"], receipt)
    assert set(store.finding_thread_deliveries("first")) == {"accepted", "pending"}
    now[0] += 1
    store.enqueue_finding_verifications(*admission("again", candidates=("accepted",)))
    again = store.claim_finding_verification()
    assert store.finish_finding_verification(
        "again", "accepted", again["claim_token"], {"status": "confirmed"}
    )
    store.attach_finding_delivery("again", comment_id=17)
    assert not restarted.claim_finding_thread()
    assert restarted.finding_thread_deliveries("again")["accepted"]["comment_id"] == 112


def test_thread_backoff_does_not_block_another_pr_or_deliver_to_another_sha(stores, monkeypatch):
    store, other, *_ = stores
    now = [5_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    for group, number, head in [("a", 15, "e"), ("b", 20, "f")]:
        manifest, context, candidates = admission(group, candidates=("same-key",))
        manifest.update(pr_number=number, head_sha=head * 40, job_id=number)
        context["pr"].update(number=number, head_sha=head * 40)
        context["job_id"] = number
        store.enqueue_finding_verifications(manifest, context, candidates)
        verified = store.claim_finding_verification()
        assert store.finish_finding_verification(
            group, "same-key", verified["claim_token"], {"status": "confirmed"}
        )
        store.attach_finding_delivery(group, comment_id=number)
        now[0] += 1
    first = store.claim_finding_thread()
    assert first["head_sha"] == "e" * 40 and first["pr_number"] == 15
    assert store.retry_finding_thread("a", "same-key", first["claim_token"], "network", delay=30)
    next_pr = other.claim_finding_thread()
    assert next_pr["head_sha"] == "f" * 40 and next_pr["pr_number"] == 20
    assert next_pr["marker"] != first["marker"]
    assert not store.is_finding_thread_current("a", "same-key", next_pr["claim_token"])
    assert other.finish_finding_thread(
        "b", "same-key", next_pr["claim_token"], {"status": "superseded"}
    )
    assert not other.claim_finding_thread()
    now[0] += 30
    assert other.claim_finding_thread()["manifest_id"] == "a"


def test_stale_publication_releases_without_recording_an_external_success(stores, monkeypatch):
    store = stores[0]
    now = [6_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store.enqueue_finding_verifications(*admission())
    store.attach_finding_delivery("one", comment_id=17)
    (queued,) = store.pending_finding_publications()
    claim = store.claim_finding_verification()
    assert not store.is_finding_publication_current("one", queued["generation"])
    assert store.release_finding_publication("one", queued["generation"])
    assert store.finding_verification_detail("one")["published_generation"] == 0
    (running,) = store.pending_finding_publications()
    assert running["counts"]["running"] == 1
    assert store.mark_finding_publication("one", running["generation"])
    assert store.retry_finding_verification(
        "one", "a", claim["claim_token"], "provider_busy", delay=60
    )
    now[0] += 30
    (retry,) = store.pending_finding_publications()
    assert retry["items"][0]["status"] == "queued" and retry["items"][0]["attempt"] == 1


def test_initial_destinations_recover_only_after_the_matching_parent_finishes(stores):
    store = stores[0]
    store.execute(
        "INSERT INTO mira_review_jobs VALUES(18,'github','acme','jobs',15,?,?,'running',0,'')",
        ("e" * 40, "b" * 40),
    )
    for manifest_id, base in [("right", "b"), ("wrong-base", "c")]:
        manifest, context, candidates = admission(manifest_id, base=base)
        context.update(initial_comment_id=91, initial_check_run_id=92)
        store.enqueue_finding_verifications(manifest, context, candidates)
    assert store.recover_finding_delivery_targets() == 0
    store.execute("UPDATE mira_review_jobs SET status='completed',historical=1")
    assert store.recover_finding_delivery_targets() == 0
    store.execute("UPDATE mira_review_jobs SET historical=0")
    assert store.recover_finding_delivery_targets() == 1
    assert store.recover_finding_delivery_targets() == 0
    (recovered,) = store.pending_finding_publications()
    assert (recovered["manifest_id"], recovered["comment_id"], recovered["check_run_id"]) == (
        "right",
        91,
        92,
    )
    assert store.finding_verification_detail("wrong-base")["comment_id"] is None


def test_manual_cancellation_fences_the_exact_pair_but_history_remains_claimable(stores):
    store = stores[0]
    store.enqueue_finding_verifications(*admission())
    store.execute(
        "INSERT INTO mira_review_jobs VALUES(18,'github','acme','jobs',15,?,?,'running',0,'')",
        ("e" * 40, "b" * 40),
    )
    claim = store.claim_finding_verification()
    store.execute("UPDATE mira_review_jobs SET status='cancelling',error='cancelled_by_user'")
    assert not store.renew_finding_claim("one", "a", claim["claim_token"], lease_seconds=60)
    assert not store.finish_finding_verification(
        "one", "a", claim["claim_token"], {"status": "confirmed"}
    )
    assert not store.claim_finding_verification()
    store.enqueue_finding_verifications(
        *admission("different-base", base="c", candidates=("historical",))
    )
    assert store.claim_finding_verification()["manifest_id"] == "different-base"
    store.execute("UPDATE mira_review_jobs SET status='superseded',historical=1,error='new_head'")
    assert store.claim_finding_verification()["manifest_id"] == "one"
