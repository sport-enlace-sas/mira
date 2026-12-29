"""Delivery and worker fencing for the durable per-finding queue."""

import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mira.ai.store import AIStore
from mira.dashboard.db import _REVIEW_OBSERVATION_SCHEMA
from tests import test_review_admission as admission_fixtures

version_db = admission_fixtures.version_db


@pytest.fixture(params=["sqlite", "postgres"])
def stores(request, tmp_path):
    def with_review_jobs(handles):
        handles[0].execute(
            "CREATE TABLE mira_review_jobs(id BIGINT PRIMARY KEY,platform TEXT,owner TEXT,repo TEXT,"
            "pr_number INTEGER,head_sha TEXT,base_sha TEXT,status TEXT,historical INTEGER,error TEXT,"
            "version_time DOUBLE PRECISION NOT NULL DEFAULT 0,installation_id BIGINT NOT NULL DEFAULT 0,"
            "snapshot_data TEXT NOT NULL DEFAULT '')"
        )
        handles[0].execute(_REVIEW_OBSERVATION_SCHEMA)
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


def admission(
    group="one", *, repo="jobs", number=15, job=18, head="e", base="b", candidates=("a", "b")
):
    manifest = {
        "id": group,
        "created_at": time.time(),
        "job_id": job,
        "repository": f"acme/{repo}",
        "pr_number": number,
        "base_sha": base * 40,
        "head_sha": head * 40,
    }
    context = {
        "job_id": job,
        "pr": {
            "owner": "acme",
            "repo": repo,
            "number": number,
            "base_sha": base * 40,
            "head_sha": head * 40,
        },
        "private_evidence": "excerpt for authorized inference",
    }
    return manifest, context, {key: {"title": key, "path": "worker.py"} for key in candidates}


def completed_job(
    store, group, *, job, head, base="b", version=0, legacy=False, candidates=("a",), number=15
):
    store.execute(
        "INSERT INTO mira_review_jobs(id,platform,owner,repo,pr_number,head_sha,base_sha,status,"
        "historical,error,version_time) VALUES(?,'github','acme','jobs',?,?,?,'completed',0,'',?)",
        (job, number, head * 40, "" if legacy else base * 40, version),
    )
    store.enqueue_finding_verifications(
        *admission(group, job=job, head=head, base=base, candidates=candidates, number=number)
    )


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


def test_concurrent_consumers_give_each_repository_pr_one_turn_before_repeating(stores):
    store = stores[0]
    for job, head in enumerate("abcde", start=1):
        store.enqueue_finding_verifications(*admission(f"backlog-{job}", job=job, head=head))
    store.enqueue_finding_verifications(*admission("neighbor", job=6, number=16))
    store.enqueue_finding_verifications(*admission("other-repo", job=7, repo="ledger"))

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = list(pool.map(lambda handle: handle.claim_finding_verification(), stores[:3]))
    assert {(c["context"]["pr"]["repo"], c["context"]["pr"]["number"]) for c in first} == {
        ("jobs", 15),
        ("jobs", 16),
        ("ledger", 15),
    }

    claims = first.copy()
    while claim := store.claim_finding_verification():
        claims.append(claim)
    assert len(claims) == len({(c["manifest_id"], c["candidate_key"]) for c in claims}) == 14


def test_observed_pair_gets_foreground_turns_and_each_historical_manifest_advances(stores):
    store = stores[0]
    # Completed jobs can all have historical=0. A retarget and force-push can make
    # the current pair older than both the latest job id and the latest manifest.
    completed_job(store, "old-base", job=51, head="e", base="a", candidates=("x", "y"))
    completed_job(store, "foreground", job=32, head="e", candidates=tuple("abcdefghijkl"))
    completed_job(store, "old-head", job=71, head="f", candidates=("x", "y"))
    store.execute(
        "INSERT INTO mira_review_pr_observations VALUES('github','acme','jobs',15,?,?,1,100)",
        ("e" * 40, "b" * 40),
    )

    # Alternate independent handles so history reservations also survive worker handoffs.
    claimed = [
        stores[i % len(stores)].claim_finding_verification()["manifest_id"] for i in range(10)
    ]
    assert claimed[:4] == ["foreground"] * 4
    assert claimed[4] == "old-base"
    assert claimed[5:9] == ["foreground"] * 4
    assert claimed[9] == "old-head"


def test_a_new_historical_manifest_cannot_jump_an_older_waiting_candidate(stores, monkeypatch):
    store = stores[0]
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    completed_job(store, "waiting", job=3, head="a", candidates=("first", "second"))
    completed_job(store, "current", job=4, head="b", candidates=tuple("abcdefghijkl"))
    store.execute(
        "INSERT INTO mira_review_pr_observations VALUES('github','acme','jobs',15,?,?,1,200)",
        ("b" * 40, "b" * 40),
    )
    for _ in range(5):
        clock[0] += 1
        before = store.claim_finding_verification()
    assert (before["manifest_id"], before["candidate_key"]) == ("waiting", "first")

    clock[0] += 1
    completed_job(store, "new-backfill", job=5, head="c")
    for _ in range(5):
        clock[0] += 1
        after = store.claim_finding_verification()
    assert (after["manifest_id"], after["candidate_key"]) == ("waiting", "second")


def test_preexisting_groups_share_turns_after_restart_with_an_ineligible_observation(stores):
    store = stores[0]
    completed_job(store, "first", job=41, head="c")
    completed_job(store, "closed", job=42, head="d", version=110)
    store.enqueue_finding_verifications(*admission("neighbor", number=16))
    store.execute(
        "INSERT INTO mira_review_pr_observations VALUES('github','acme','jobs',15,?,?,0,120)",
        ("d" * 40, "b" * 40),
    )
    # Simulate the pre-scheduler durable layout and restart against the same database.
    store.execute("DROP TABLE IF EXISTS ai_finding_pr_turns")
    restarted = AIStore(store.db, store.root)
    assert [restarted.claim_finding_verification()["manifest_id"] for _ in range(3)] == [
        "first",
        "neighbor",
        "closed",
    ]


@pytest.mark.parametrize("stale_observation", [False, True])
def test_newer_native_admission_is_prioritized_among_completed_jobs(stores, stale_observation):
    store = stores[0]
    completed_job(store, "legacy", job=85, head="a", legacy=True)
    completed_job(store, "prior-pair", job=66, head="c", version=90)
    completed_job(store, "latest-pair", job=62, head="d", version=110)
    if stale_observation:
        store.execute(
            "INSERT INTO mira_review_pr_observations VALUES('github','acme','jobs',15,?,?,1,100)",
            ("c" * 40, "b" * 40),
        )
    latest = store.claim_finding_verification()
    assert latest["manifest_id"] == "latest-pair"
    assert store.retry_finding_verification(
        "latest-pair", "a", latest["claim_token"], "provider_busy", delay=600
    )
    assert {store.claim_finding_verification()["manifest_id"] for _ in range(2)} == {
        "legacy",
        "prior-pair",
    }
    assert store.claim_finding_verification() is None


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


@pytest.mark.parametrize(
    "transition",
    [
        "attach",
        "recover",
        "comment-first",
        "different-base",
        "different-installation",
        "reuse-old-check",
        "unfinished-legacy",
    ],
)
def test_frozen_job_can_take_only_its_terminal_legacy_pairs_comment(
    version_db, tmp_path, transition
):
    db = version_db
    store = AIStore(db, tmp_path / "private")
    frozen_base = "c" if transition == "different-base" else "b"
    frozen_install = 99 if transition == "different-installation" else 42
    new_run = 18 if transition == "reuse-old-check" else 19

    def start_job(base, installation, *, frozen):
        snapshot = {
            "owner": "acme",
            "repo": "jobs",
            "number": 15,
            "head_sha": "e" * 40,
            "base_sha": base * 40,
            "base_branch": "main",
            "head_branch": "feature",
            "title": "Audit",
            "description": "",
            "url": "https://github.com/acme/jobs/pull/15",
        }
        assert db.enqueue_review_job(
            owner="acme",
            repo="jobs",
            pr_number=15,
            head_sha=snapshot["head_sha"],
            base_sha=snapshot["base_sha"],
            pr_url="https://github.com/acme/jobs/pull/15",
            pr_title="Audit",
            installation_id=installation,
            is_private=True,
            snapshot_data=json.dumps(snapshot) if frozen else "",
            authoritative=True,
            version_time=time.time(),
        )
        return db.claim_next_review_job()

    def technical(mid, job, base, installation, run):
        manifest, context, records = admission(mid, job=job.id, base=base, candidates=("guard",))
        store.enqueue_finding_verifications(
            manifest,
            {
                **context,
                "installation_id": installation,
                "initial_comment_id": 224,
                "initial_check_run_id": run,
            },
            records,
        )
        store.defer_finding_check(mid, run)

    old = start_job("b", 42, frozen=False)
    assert old.base_sha == "" and old.snapshot_data == ""
    technical("legacy", old, "b", 42, 18)
    store.attach_finding_delivery("legacy", comment_id=224, check_run_id=18)
    work = store.claim_finding_verification()
    assert store.finish_finding_verification(
        "legacy", "guard", work["claim_token"], {"status": "confirmed"}
    )
    sent = store.claim_finding_review()
    assert store.finish_finding_review(
        "legacy", sent["claim_token"], {"guard": {"status": "posted", "review_id": 30}}
    )
    if transition != "unfinished-legacy":
        db.finish_review_job(old.id)
    frozen = start_job(frozen_base, frozen_install, frozen=True)
    assert frozen.id != old.id and frozen.base_sha == frozen_base * 40
    technical("frozen", frozen, frozen_base, frozen_install, new_run)

    if transition in {
        "different-base",
        "different-installation",
        "reuse-old-check",
        "unfinished-legacy",
    }:
        with pytest.raises(ValueError, match="owns the finding publication target"):
            store.attach_finding_delivery("frozen", comment_id=224, check_run_id=new_run)
        assert not store.finding_verification_detail("legacy")["superseded_by"]
        assert not store.finding_predecessor_manifest_ids("frozen", comment_id=224)
        return
    if transition == "recover":
        db.finish_review_job(frozen.id)
        assert store.recover_finding_delivery_targets() == 1
    elif transition == "comment-first":
        store.attach_finding_delivery("frozen", comment_id=224)
        with pytest.raises(ValueError, match="owns the finding publication target"):
            store.attach_finding_delivery("frozen", check_run_id=18)
        store.attach_finding_delivery("frozen", check_run_id=19)
    else:
        store.attach_finding_delivery("frozen", comment_id=224, check_run_id=new_run)
    before, after = [store.finding_verification_detail(mid) for mid in ("legacy", "frozen")]
    assert (before["comment_id"], before["check_run_id"], before["superseded_by"]) == (
        224,
        18,
        "frozen",
    )
    assert (after["comment_id"], after["check_run_id"], after["superseded_by"]) == (224, 19, "")
    assert before["items"][0]["status"] == "confirmed" and after["items"][0]["status"] == "queued"
    assert store.finding_predecessor_manifest_ids("frozen", comment_id=224) == ["legacy"]
    assert not store.finding_predecessor_manifest_ids("frozen", comment_id=225)
    assert store.rows(
        "SELECT check_run_id,manifest_id FROM ai_finding_deferred_checks ORDER BY check_run_id"
    ) == [(18, "legacy"), (19, "frozen")]
    work = store.claim_finding_verification()
    assert store.finish_finding_verification(
        "frozen", "guard", work["claim_token"], {"status": "confirmed"}
    )
    assert store.claim_finding_review() is None
    assert store.finding_thread_deliveries("frozen")["guard"]["review_id"] == 30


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
        "INSERT INTO mira_review_jobs(id,platform,owner,repo,pr_number,head_sha,base_sha,status,"
        "historical,error) VALUES(18,'github','acme','jobs',15,?,?,'running',0,'')",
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
        "INSERT INTO mira_review_jobs(id,platform,owner,repo,pr_number,head_sha,base_sha,status,"
        "historical,error) VALUES(18,'github','acme','jobs',15,?,?,'running',0,'')",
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


def test_current_verifier_lane_prioritizes_blockers_without_claiming_old_or_detached_jobs(stores):
    store = stores[0]
    completed_job(store, "old", job=12, head="a")
    store.attach_finding_delivery("old", comment_id=91)
    completed_job(store, "detached", job=13, head="b")
    store.execute("UPDATE mira_review_jobs SET historical=1 WHERE id=12")
    details, context, candidates = admission("live", job=13, head="b")
    candidates["a"]["severity"] = "WARNING"
    candidates["b"]["severity"] = "BLOCKER"
    store.enqueue_finding_verifications(details, context, candidates)
    store.attach_finding_delivery("live", comment_id=92)
    store.execute(
        "INSERT INTO mira_review_pr_observations VALUES('github','acme','jobs',15,?,?,1,200)",
        ("b" * 40, "b" * 40),
    )
    store.execute(
        "UPDATE mira_review_jobs SET status='pending',error='coverage_retry_pending' WHERE id=13"
    )
    first = store.claim_finding_verification(lane="current")
    historical = store.claim_finding_verification(lane="history")
    assert historical["manifest_id"] in {"detached", "old"}
    second = store.claim_finding_verification(lane="current")
    assert (first["manifest_id"], first["candidate_key"]) == ("live", "b")
    assert (second["manifest_id"], second["candidate_key"]) == ("live", "a")
    assert store.claim_finding_verification(lane="current") is None
    assert store.finding_group_is_current("live")
    store.execute("UPDATE mira_review_jobs SET historical=1 WHERE id=13")
    assert not store.finding_group_is_current("live")
    assert store.claim_finding_verification() is not None


def test_new_pr_verifier_lane_admits_one_candidate_while_other_lanes_are_busy(stores):
    store = stores[0]
    completed_job(store, "busy", job=18, head="a", candidates=tuple("abcdef"))
    store.attach_finding_delivery("busy", comment_id=91)
    assert all(
        store.claim_finding_verification(lane="current")["manifest_id"] == "busy" for _ in range(4)
    )
    assert store.claim_finding_verification(lane="new_current") is None
    store.enqueue_finding_verifications(
        *admission("replacement", job=18, head="a", candidates=("new",))
    )
    store.attach_finding_delivery("replacement", comment_id=93)
    store.execute(
        "UPDATE ai_finding_groups SET superseded_by='replacement' WHERE manifest_id='busy'"
    )
    # The old verifiers still own active leases for the exact pair.
    assert store.claim_finding_verification(lane="new_current") is None

    completed_job(store, "arrived", job=19, head="c", number=16, candidates=("x", "y"))
    store.attach_finding_delivery("arrived", comment_id=92)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = list(
            pool.map(
                lambda handle: handle.claim_finding_verification(lane="new_current"), stores[:2]
            )
        )
    assert [claim["manifest_id"] for claim in first if claim] == ["arrived"]
    assert store.claim_finding_verification(lane="new_current") is None


def test_rotate_resume_without_spending_failure_attempts(stores):
    store = stores[0]
    completed_job(store, "old", job=41, number=20, head="a", candidates=("a", "b"))
    store.attach_finding_delivery("old", comment_id=50)
    first = store.claim_finding_verification(lane="current")
    assert not store.other_finding_waiting("old")
    completed_job(store, "fresh", job=42, number=21, head="b", candidates=("x", "y"))
    store.attach_finding_delivery("fresh", comment_id=51)
    assert store.other_finding_waiting("old")
    assert store.yield_finding_verification("old", "a", first["claim_token"], metrics={"pages": 2})
    assert store.claim_finding_verification(lane="new_current")["manifest_id"] == "fresh"
    assert store.claim_finding_verification(lane="new_current") is None
    resumed = store.claim_finding_verification(lane="current")
    assert (resumed["manifest_id"], resumed["candidate_key"], resumed["interruptions"]) == (
        "old",
        "a",
        1,
    )
    assert not store.yield_finding_verification("old", "a", first["claim_token"], metrics={})
    assert store.claim_finding_verification(lane="current")["manifest_id"] == "fresh"


async def test_recover_only_dead_inference_owners(stores):
    store = stores[0]
    stamp = time.time()
    store.save_runs(
        [
            {
                "id": owner,
                "owner_id": owner,
                "status": "running",
                "mode": "real",
                "job_id": 41,
                "created_at": stamp - 3600,
                "steps": [{"result": "running", "usage": {"total_tokens": 321}}],
            }
            for owner in ("active", "lost", "")
        ]
    )
    async with store.session_lock("runtime:active"):
        assert await store.recover_interrupted_runs("new") == 2
        assert await store.recover_interrupted_runs("new") == 0
    runs = {i: json.loads(data) for i, data in store.rows("SELECT id,data FROM ai_runs")}
    assert runs["active"]["status"] == "running"
    for owner in ["", "lost"]:
        assert runs[owner]["status"] == "interrupted"
        assert runs[owner]["steps"][0]["usage"]["total_tokens"] == 321


def test_cumulative_wait_excludes_previous_inference():
    from mira.ai.runtime import record_acquisition

    step = {"turn_wait_ms": 10, "credential_wait_ms": 30}
    run = {
        "created_at": 100,
        "steps": [
            {
                "result": "failed",
                "duration_ms": 6000,
                "session_wait_ms": 1000,
                "inference_ms": 5000,
            },
            {"result": "skipped", "cause": "capacity_busy", "duration_ms": 50},
            step,
        ],
    }
    record_acquisition(run, step, 112)
    assert step["session_wait_ms"] == 6000
    assert step["turn_wait_ms"] == 5970


async def test_page_receipt_survives_rotation(stores):
    from mira.core.citation_recovery import CitationRecovery

    store = stores[0]
    recovery = CitationRecovery(store, "bound", {})
    recovery.begin_page([], "original")
    recovery.remember(
        {
            "basis": "local",
            "relation": "unknown",
            "evidence": "unknown",
            "reason": "Needs more evidence.",
            "comparison": {"1": "distinct"},
            "citations": [],
        },
        [],
    )
    await recovery.checkpoint()
    resumed = await CitationRecovery.resume(store, "bound")
    replay = resumed.begin_page([], "original")[0]
    assert replay["reason"] == "Needs more evidence."
    assert replay["comparison"] == {"1": "distinct"}
    stale = await CitationRecovery.resume(store, "bound")
    assert stale.begin_page([], "changed")[0] is None


async def test_yield_requires_durable_progress_and_another_live_pr(stores):
    from mira.core.citation_recovery import CitationRecovery, FindingTurnYield

    store = stores[0]
    completed_job(store, "first", job=81, number=15, head="a")
    store.attach_finding_delivery("first", comment_id=82)
    state = CitationRecovery(store, "verified", {})
    state.manifest_id = "first"
    for i in range(2):
        state.begin_page([], str(i))
        state.remember(
            {
                "basis": "local",
                "evidence": "plausible",
                "relation": "missing_context",
                "reason": "More evidence needed.",
                "citations": [],
            },
            [],
        )
        await state.checkpoint()
    await state.rotate_if_needed()
    completed_job(store, "next", job=83, number=16, head="b")
    store.attach_finding_delivery("next", comment_id=84)
    with pytest.raises(FindingTurnYield):
        await state.rotate_if_needed()
    state.can_yield = False
    await state.rotate_if_needed()


async def test_reconcile_terminal_job_trace_retains_last_known_time(stores):
    store = stores[0]
    completed_job(store, "done", job=84, head="c")
    completed_job(store, "active", job=85, head="d")
    store.execute("UPDATE mira_review_jobs SET status='running' WHERE id=85")
    stamp = time.time() - 4000
    store.save_runs(
        [
            {
                "id": f"audit:{job}:1:test",
                "job_id": str(job),
                "attempt": 1,
                "created_at": stamp,
                "updated_at": stamp + 54,
                "status": "running",
                "stages": [
                    {
                        "status": "running",
                        "duration_ms": 54000,
                        "models": [{"active_attempts": 1, "input_tokens": 9}],
                    }
                ],
            }
            for job in (84, 85)
        ]
    )
    assert await store.recover_interrupted_runs("next") == 1
    rows = {ident: json.loads(raw) for ident, raw in store.rows("SELECT job_id,data FROM ai_runs")}
    assert rows["85"]["status"] == "running"
    done = rows["84"]
    assert done["status"] == "interrupted" and done["finished_at"] == stamp + 54
    assert done["stages"][0]["models"] == [{"active_attempts": 0, "input_tokens": 9}]


def test_second_yield_gives_an_equal_priority_sibling_a_turn(stores, monkeypatch):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    store = stores[0]
    completed_job(store, "report", job=84, number=22, head="a", candidates=("long", "short"))
    store.attach_finding_delivery("report", comment_id=85)
    for _ in range(2):
        claim = store.claim_finding_verification(lane="current")
        assert claim["candidate_key"] == "long"
        assert store.yield_finding_verification("report", "long", claim["claim_token"], metrics={})
    sibling = store.claim_finding_verification(lane="current")
    assert sibling["candidate_key"] == "short"
    resumed = store.claim_finding_verification(lane="current")
    assert resumed["candidate_key"] == "long"
    assert resumed["interruptions"] == 2


def test_evidence_resume_is_one_shot_and_pinned_to_the_candidate_and_policy():
    from mira.core.behavior_evidence import BehaviorEvidence
    from mira.core.citation_recovery import PreparedEvidence
    from mira.core.finding_source_units import SourceUnit, Span

    unit = SourceUnit(
        "org/repo", "a" * 40, "report.ts", ["return amount"], Span("function", "read", 1, 1)
    )
    behavior = BehaviorEvidence("report.ts", ["read"], False, False, {}, set(), [])
    behavior.units[unit.key] = unit
    behavior.pages = 1
    cache = PreparedEvidence(limit=1, ttl=10)
    entry = ([], False, unit, behavior)
    cache.save("sha+policy", entry, now=1)
    behavior.pages += 1
    assert cache.take("other", now=2) is None
    assert cache.take("sha+policy", now=2)[3].pages == 1
    assert cache.take("sha+policy", now=3) is None
    cache.save("sha+policy", entry, now=4)
    cache.save("other", entry, now=5)
    assert cache.take("sha+policy", now=6) is None
    assert cache.take("other", now=16) is None


def test_expired_continuation_recovers_before_unstarted_peer_then_rotates(stores, monkeypatch):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    store, restarted, *_ = stores
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    completed_job(store, "active", job=85, number=23, head="b", candidates=("long", "other"))
    store.attach_finding_delivery("active", comment_id=86)
    first = store.claim_finding_verification(lane="current")
    clock[0] += 2
    assert store.yield_finding_verification("active", "long", first["claim_token"], metrics={})
    interrupted = store.claim_finding_verification(lane="current", lease_seconds=10)
    assert interrupted["candidate_key"] == "long"
    clock[0] += 11
    claim = restarted.claim_finding_verification(lane="current")
    assert (claim["candidate_key"], claim["attempt"], claim["interruptions"]) == ("long", 3, 2)
    assert not store.finish_finding_verification(
        "active", "long", interrupted["claim_token"], {"status": "confirmed"}
    )
    assert restarted.yield_finding_verification("active", "long", claim["claim_token"], metrics={})
    assert restarted.claim_finding_verification(lane="current")["candidate_key"] == "other"


def test_progressive_clock_survives_yield_and_worker_loss(stores, monkeypatch):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    store = stores[0]
    completed_job(store, "progress", job=83, number=11, head="a", candidates=("one",))
    store.attach_finding_delivery("progress", comment_id=85)
    first = store.claim_finding_verification(lane="current")
    assert first["progressive_turn"] == 1
    metrics = {"progressive_since": first["progressive_since"]}
    assert store.yield_finding_verification(
        "progress", "one", first["claim_token"], metrics=metrics
    )
    second = store.claim_finding_verification(lane="current", lease_seconds=1)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 2)
    third = stores[1].claim_finding_verification(lane="current")
    assert first["progressive_since"] == second["progressive_since"] == third["progressive_since"]
    assert third["progressive_turn"] == 3 and third["interruptions"] == 2


def test_resumed_verification_pays_for_its_turns_and_not_another_pr(stores, monkeypatch):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = stores[0]
    completed_job(store, "work", job=97, number=31, head="a", candidates=("busy", "peer"))
    store.attach_finding_delivery("work", comment_id=98)
    for i in range(2):
        claim = store.claim_finding_verification(lane="current", lease_seconds=150)
        assert claim["candidate_key"] == "busy"
        clock[0] += 60
        assert store.yield_finding_verification(
            "work", "busy", claim["claim_token"], metrics={"progressive_since": 1000}
        )
    clock[0] += 540
    resumed = stores[1].claim_finding_verification(lane="current")
    assert resumed["candidate_key"] == "busy"
    assert resumed["progressive_turn"] == 3
    assert resumed["progressive_spent_ms"] == 120000
    assert resumed["queue_wait_ms"] == 540000
    assert resumed["progressive_since"] == 1000
    assert store.claim_finding_verification(lane="current")["candidate_key"] == "peer"


def test_dynamic_clock_charges_only_active_work_and_preserves_recovery(stores, monkeypatch):
    from mira.core import review_limits

    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setattr(review_limits, "dynamic_scaling", lambda: True, raising=False)
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = stores[0]
    completed_job(store, "work", job=97, number=31, head="a", candidates=("busy",))
    store.attach_finding_delivery("work", comment_id=98)
    claim = store.claim_finding_verification(lane="current", lease_seconds=600)
    clock[0] += 478
    assert store.yield_finding_verification(
        "work",
        "busy",
        claim["claim_token"],
        metrics={"progressive_since": 1000, "session_wait_ms": 418000, "saved_pages": 2},
    )
    clock[0] += 45
    resumed = stores[1].claim_finding_verification(lane="current")
    assert resumed["progressive_spent_ms"] == 60000
    assert resumed["progressive_since"] == 1000
    assert resumed["queue_wait_ms"] == 45000 and resumed["interruptions"] == 1
    assert resumed["checkpoint_pages"] == 2 and not resumed["recovery_used"]
    clock[0] += 30
    assert store.retry_finding_verification(
        "work",
        "busy",
        resumed["claim_token"],
        "deadline",
        delay=1,
        metrics={
            "progressive_since": 1000,
            "recovery_scheduled": True,
            "session_wait_ms": 20000,
            "session_elapsed_ms": 25000,
        },
    )
    clock[0] += 2
    retry = store.claim_finding_verification(lane="current")
    assert retry["recovery_used"] and retry["progressive_spent_ms"] == 65000
    assert retry["interruptions"] == 1 and retry["progressive_turn"] == 3


def test_summary_counts_technical_blocks_and_excludes_voluntary_yields(
    stores, monkeypatch, tmp_path
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "indexes"))
    from mira.dashboard.api import FindingVerificationSummary

    store = stores[0]
    completed_job(store, "work", job=97, number=31, head="a", candidates=("busy",))
    store.attach_finding_delivery("work", comment_id=98)
    claim = store.claim_finding_verification(lane="current")
    assert store.yield_finding_verification("work", "busy", claim["claim_token"], metrics={})
    assert store.finding_verification_summaries(["work"])["work"]["retrying"] == 0
    claim = store.claim_finding_verification(lane="current")
    assert store.finish_finding_verification(
        "work",
        "busy",
        claim["claim_token"],
        {"disposition": "inconclusive", "technical_block": "deadline", "delivery_scope": "summary"},
    )
    summary = FindingVerificationSummary(**store.finding_verification_summaries(["work"])["work"])
    assert summary.counts.inconclusive == summary.technical_blocks == 1
    assert not store.finding_thread_deliveries("work")


def test_dynamic_supersession_retains_active_work_without_failure(stores, monkeypatch):
    from mira.core import review_limits

    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setattr(review_limits, "dynamic_scaling", lambda: True, raising=False)
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = stores[0]
    completed_job(store, "work", job=97, number=31, head="a", candidates=("busy",))
    store.attach_finding_delivery("work", comment_id=98)
    claim = store.claim_finding_verification(lane="current")
    clock[0] += 90
    assert store.release_superseded_finding(
        "work",
        "busy",
        claim["claim_token"],
        metrics={"progressive_since": 1000, "session_elapsed_ms": 30000},
    )
    clock[0] += 60
    resumed = store.claim_finding_verification(lane="current")
    assert resumed["progressive_spent_ms"] == 60000
    assert resumed["progressive_since"] == 1000 and resumed["interruptions"] == 1
    assert not resumed["recovery_used"] and resumed["progressive_turn"] == 1


def test_summary_recognizes_historical_budget_stops_without_rewriting(stores):
    store = stores[0]
    completed_job(store, "work", job=97, number=31, head="a", candidates=("one", "two"))
    store.attach_finding_delivery("work", comment_id=98)
    for metrics in ({"budget_stop": "deadline"}, {}):
        claim = store.claim_finding_verification(lane="current")
        assert store.finish_finding_verification(
            "work",
            claim["candidate_key"],
            claim["claim_token"],
            {"disposition": "inconclusive", "delivery_scope": "summary", "metrics": metrics},
        )
    before = store.finding_verification_detail("work")
    summary = store.finding_verification_summaries(["work"])["work"]
    assert summary["counts"]["inconclusive"] == 2 and summary["technical_blocks"] == 1
    assert before == store.finding_verification_detail("work")
