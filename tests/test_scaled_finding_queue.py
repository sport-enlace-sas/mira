"""Bound waiting for live reviews and their siblings under sustained load."""

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import pytest

from mira.core.finding_batch import FindingPair
from tests import test_finding_batch as batch
from tests import test_finding_queue as queue

stores = queue.stores


@pytest.fixture(autouse=True)
def scaled(monkeypatch):
    monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "1")
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")


def review(store, number, count, *, name=None):
    name = name or str(number)
    queue.completed_job(
        store,
        name,
        job=number,
        head="e",
        number=number,
        candidates=tuple(str(i) for i in range(count)),
    )
    store.attach_finding_delivery(name, comment_id=100 + number)


def test_short_and_finishing_reviews_share_turns_with_large_prs(stores):
    store, restarted, *_ = stores
    review(store, 1, 12)
    review(store, 2, 1)
    assert store.claim_finding_verification(lane="current")["job_id"] == 2
    review(store, 3, 1)
    # An intervening admission must not consume the oldest PR's turn.
    assert store.claim_finding_verification(lane="new_current")["job_id"] == 1
    review(store, 4, 1)
    assert restarted.claim_finding_verification(lane="current")["job_id"] == 3
    review(store, 5, 12)
    review(store, 6, 12)
    # Simulate a nearly completed review restored after a restart.
    store.execute(
        "UPDATE ai_finding_candidates SET status='confirmed' WHERE manifest_id='6' AND position<11"
    )
    store.execute(
        "UPDATE ai_finding_groups SET finished_count=11, last_claimed_at=1 WHERE manifest_id='6'"
    )
    assert restarted.claim_finding_verification(lane="current")["job_id"] == 4
    assert store.claim_finding_verification(lane="current")["job_id"] == 1
    assert store.claim_finding_verification(lane="current")["job_id"] == 6


def test_first_attempt_and_oldest_turn_survive_repeated_aged_resumes(stores, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store = stores[0]
    review(store, 1, 4)
    store.execute(
        "UPDATE ai_finding_candidates SET candidate_data=? WHERE position IN (1,2)",
        (json.dumps({"severity": "BLOCKER"}),),
    )
    order = []
    for handle in stores:
        claim = handle.claim_finding_verification(lane="current")
        order.append(claim["candidate_key"])
        now[0] += 1
        assert handle.yield_finding_verification(
            "1", claim["candidate_key"], claim["claim_token"], metrics={}
        )
        now[0] += 600
    assert order == ["1", "1", "2", "0"]


def test_scaled_pair_can_share_one_turn_while_another_pr_waits(stores):
    store = stores[0]
    batch.add_findings(store)
    review(store, 30, 8)
    first = store.claim_finding_verification(lane="current", group_related=True)
    peer = first["companion"]
    assert (first["candidate_key"], peer["candidate_key"]) == ("first", "peer")
    assert first["claim_token"] != peer["claim_token"]
    assert store.finish_finding_verification(
        "audit", "first", first["claim_token"], {"status": "confirmed"}
    )
    assert store.retry_finding_verification(
        "audit", "peer", peer["claim_token"], "missing evidence", delay=0
    )
    assert store.claim_finding_verification(lane="current")["job_id"] == 30
    retry = store.claim_finding_verification(lane="current", group_related=True)
    assert retry["candidate_key"] == "peer" and "companion" not in retry


def test_new_current_releases_only_one_lease_even_with_pairing_enabled(stores):
    batch.add_findings(stores[0])
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(
            pool.map(
                lambda s: s.claim_finding_verification(lane="new_current", group_related=True),
                stores,
            )
        )
    assert len([c for c in claims if c]) == 1
    assert all("companion" not in c for c in claims if c)
    assert stores[0].finding_verification_detail("audit")["counts"]["running"] == 1


async def test_scaled_pair_allows_cold_preparation_but_falls_back_at_deadline(monkeypatch):
    pair = FindingPair()
    observed = []
    timeout = asyncio.timeout

    def expire(seconds):
        observed.append(seconds)
        return timeout(0)

    monkeypatch.setattr(asyncio, "timeout", expire)
    call = AsyncMock(return_value={0: {"index": 0}})
    for path in (batch.CAROUSEL, batch.SIDEBAR):
        assert await batch.grade(batch.mock_model(pair, path), path, fn=call) == {0: {"index": 0}}
    assert observed == [12]
    assert [len(c.args[1]) for c in call.await_args_list] == [1, 1]


def test_resume_nearing_deadline_overtakes_short_work_but_retains_fairness(stores, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store = stores[0]
    review(store, 1, 8)
    first = store.claim_finding_verification(lane="new_current")
    now[0] += 1
    assert store.yield_finding_verification("1", "0", first["claim_token"], metrics={})
    now[0] += 480
    review(store, 2, 1)
    resumed = store.claim_finding_verification(lane="current")
    assert resumed["job_id"] == 1 and resumed["attempt"] == 2
    assert store.claim_finding_verification(lane="current")["job_id"] == 2


def test_concurrent_scaled_claims_skip_stale_and_paused_groups_and_fence_expiry(
    stores, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    store = stores[0]
    for number in (1, 2, 3, 4):
        review(store, number, 1)
    store.execute("UPDATE mira_review_jobs SET historical=1 WHERE id=1")
    store.execute("INSERT INTO mira_merged_review_pauses VALUES('acme/jobs',2,1000)")
    store.execute("UPDATE ai_finding_groups SET superseded_by='new' WHERE job_id=3")
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(
            pool.map(
                lambda s: s.claim_finding_verification(lane="current", lease_seconds=5), stores
            )
        )
    [claim] = [c for c in claims if c]
    assert claim["job_id"] == 4
    now[0] += 6
    replacement = store.claim_finding_verification(lane="current")
    assert replacement["job_id"] == 4 and replacement["attempt"] == 2
    assert not store.finish_finding_verification(
        "4", "0", claim["claim_token"], {"status": "confirmed"}
    )
    assert store.claim_finding_verification(lane="current") is None


def test_resume_before_fresh_blocker_after_short_wait(stores, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store, restarted, *_ = stores
    review(store, 1, 4)
    claim = store.claim_finding_verification(lane="current", lease_seconds=300)
    assert claim["candidate_key"] == "0"
    clock[0] += 30
    assert store.yield_finding_verification(
        "1", "0", claim["claim_token"], metrics={"progressive_since": 1000, "saved_pages": 2}
    )
    store.execute(
        "UPDATE ai_finding_candidates SET candidate_data=? WHERE position=1",
        (json.dumps({"severity": "BLOCKER"}),),
    )
    clock[0] += 100
    store.execute("UPDATE ai_finding_current_turns SET phase=0 WHERE pr_number=1")
    resumed = restarted.claim_finding_verification(lane="current")
    assert resumed["candidate_key"] == "0"
    # A fresh, high-severity candidate still gets its protected turn.
    assert store.claim_finding_verification(lane="current")["candidate_key"] == "1"


def test_parked_investigation_keeps_its_active_allowance(stores, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store, restarted, *_ = stores
    review(store, 1, 1)
    first = store.claim_finding_verification(lane="current", lease_seconds=600)
    clock[0] += 298
    assert store.yield_finding_verification(
        "1",
        "0",
        first["claim_token"],
        metrics={"progressive_since": 1000, "session_elapsed_ms": 22000, "saved_pages": 2},
    )
    # Real 1546 timeline: 1,358 seconds between turns, 298 on a worker.
    clock[0] += 1358
    next_claim = restarted.claim_finding_verification(lane="current")
    assert next_claim["progressive_spent_ms"] == 276000
    assert next_claim["progressive_leased_ms"] == 298000
    assert next_claim["progressive_queue_ms"] == 1358000
    assert next_claim["progressive_since"] == 1000
