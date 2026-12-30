"""Feedback scheduling changes the order and cost of assessment, never its verdict."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

from mira.ai.api import get_store
from mira.analysis import thread_learning
from mira.dashboard.db import AppDatabase
from tests import test_review_cancellation as queue_fixtures

persistent_queue = queue_fixtures.persistent_queue


def enqueue(db, number, reply, body, *, installation=10, revision="a", parent=None):
    payload = {
        "repository": {"owner": {"login": "acme"}, "name": "gannar"},
        "installation": {"id": installation},
        "pull_request": {"number": number},
        "comment": {
            "id": reply,
            "in_reply_to_id": parent or 1000 + reply,
            "body": body,
            "user": {"type": "User", "login": "alice"},
            "original_commit_id": "1" * 40,
            "commit_id": revision * 40,
        },
    }
    return thread_learning.enqueue_github_thread_feedback(payload, db)


def test_evidenced_dismissals_outrank_repetition_and_collect_matching_replies(
    persistent_queue, monkeypatch
):
    db, _ = persistent_queue
    now = [1000.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    for reply in (1, 2):
        assert enqueue(db, 8, reply, "False positive.\n> See src/quoted.ts:7")
    assert enqueue(db, 8, 3, "False positive. See src/single.ts:5")
    cited = "Falso positivo. Ver src/amount.ts:23. PrivateExample"
    assert enqueue(db, 9, 4, cited)
    assert enqueue(db, 8, 5, cited, installation=11)
    assert enqueue(db, 8, 6, cited, revision="b")
    assert enqueue(db, 8, 7, cited)
    assert not enqueue(db, 8, 7, "Misleading redelivery")
    assert enqueue(db, 8, 8, "By design. See src/amount.ts#L23 for the guard.")
    assert db.claim_next_thread_feedback(collect_seconds=60) is None
    now[0] += 61
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "0")
    assert db.claim_next_thread_feedback(collect_seconds=60) is None
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "250000")
    first = db.claim_next_thread_feedback(collect_seconds=60)
    assert first.reply_comment_id == 7
    second = db.claim_next_thread_feedback(sibling=first)
    assert second.reply_comment_id == 8
    assert db.finish_thread_feedback(first)
    assert db.finish_thread_feedback(second, error="invalid_batch_reply_id", retry=True)
    assert db.claim_next_thread_feedback(sibling=first) is None
    rows = get_store(db).rows("SELECT * FROM mira_thread_feedback_jobs")
    assert len(rows) == 8 and "PrivateExample" not in repr(rows) and "amount.ts" not in repr(rows)


def test_oldest_feedback_gets_a_turn_even_across_worker_restarts(persistent_queue):
    db, url = persistent_queue
    assert enqueue(db, 3, 1, "Thanks")
    for reply in range(10, 20):
        assert enqueue(db, reply // 2, reply, "False positive, see api.py:19")
    leaders = []
    for _ in range(3):
        with closing(AppDatabase(url)) as worker:
            first = worker.claim_next_thread_feedback()
            leaders.append(first.reply_comment_id)
            sibling = worker.claim_next_thread_feedback(sibling=first)
            if sibling:
                assert worker.finish_thread_feedback(sibling)
            assert worker.finish_thread_feedback(first)
    assert leaders == [10, 12, 1]


def test_parallel_consumers_cannot_split_a_thread_or_join_a_stale_lease(persistent_queue):
    db, url = persistent_queue
    for reply in (55, 56):
        assert enqueue(db, 5, reply, "False positive, see api.py:19", parent=50)
    start = Barrier(2)

    def claim(worker):
        start.wait(timeout=5)
        return worker.claim_next_thread_feedback()

    with closing(AppDatabase(url)) as other, ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, [db, other]))
    (leader,) = [item for item in claims if item]
    assert leader.reply_comment_id == 55
    assert db.claim_next_thread_feedback(sibling=replace(leader, lease_token="stale")) is None
    sibling = db.claim_next_thread_feedback(sibling=leader)
    assert sibling.reply_comment_id == 56
    assert db.finish_thread_feedback(sibling, error="daily_learning_budget")
    assert db.finish_thread_feedback(leader)
    assert db.claim_next_thread_feedback(sibling=leader) is None
    resumed = db.claim_next_thread_feedback()
    assert (resumed.reply_comment_id, resumed.attempts) == (56, 1)


def test_distinct_revisions_and_due_retries_require_separate_budget_admission(
    persistent_queue, monkeypatch
):
    db, _ = persistent_queue
    now = [1000.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    for reply, revision in [(30, "a"), (31, "b")]:
        assert enqueue(db, 3, reply, "False positive, see api.py:19", revision=revision)
    first = db.claim_next_thread_feedback()
    assert first.reply_comment_id == 30 and db.claim_next_thread_feedback(sibling=first) is None
    assert db.finish_thread_feedback(first, error="invalid_batch_reply_id", retry=True)
    other = db.claim_next_thread_feedback()
    assert other.reply_comment_id == 31
    assert db.finish_thread_feedback(other)
    assert db.claim_next_thread_feedback() is None
    now[0] += 16
    retry = db.claim_next_thread_feedback()
    assert (retry.reply_comment_id, retry.attempts) == (30, 2)
    assert enqueue(db, 3, 32, "False positive, see api.py:19", revision="a")
    assert db.claim_next_thread_feedback(sibling=retry) is None
    assert db.finish_thread_feedback(retry)
    assert db.claim_next_thread_feedback().reply_comment_id == 32


def test_last_batch_slot_leaves_an_unrelated_duplicate_pair_together(persistent_queue):
    db, _ = persistent_queue
    for reply in range(1, 6):
        line = 4 if reply <= 3 else 20
        assert enqueue(db, 7, reply, f"False positive. See app.py:{line}.")
    leader = db.claim_next_thread_feedback()
    first = [leader] + [db.claim_next_thread_feedback(sibling=leader) for _ in range(2)]
    assert [job.reply_comment_id for job in first] == [1, 2, 3]
    assert db.claim_next_thread_feedback(sibling=leader) is None
    for job in first:
        assert db.finish_thread_feedback(job)
    next_leader = db.claim_next_thread_feedback()
    assert next_leader.reply_comment_id == 4
    assert db.claim_next_thread_feedback(sibling=next_leader).reply_comment_id == 5


def published_threads(db, surface):
    store = get_store(db)
    scope = {
        "job_id": 4,
        "repository": "acme/gannar",
        "pr_number": 8,
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
    }
    candidates = {
        str(i): {"path": "api.py", "line": i, "title": title, "body": "An explanation."}
        for i, title in [(51, "Guard the amount"), (52, "Check currency"), (53, "Guard the amount")]
    }
    store.enqueue_finding_verifications(
        {**scope, "id": "comments", "created_at": 10},
        {**scope, "installation_id": 10},
        candidates,
    )
    for _ in candidates:
        item = store.claim_finding_verification()
        assert store.finish_finding_verification(
            "comments", item["candidate_key"], item["claim_token"], {"status": "confirmed"}
        )
    store.attach_finding_delivery("comments", comment_id=500)
    references = {}
    for _ in candidates:
        thread = store.claim_finding_thread()
        key = thread["candidate_key"]
        assert store.finish_finding_thread(
            "comments",
            key,
            thread["claim_token"],
            {"status": "posted", "surface": surface, "comment_id": int(key)},
        )
        references[int(key)] = thread["marker"].split(":")[1].split()[0]
    return references


def test_legacy_groups_only_first_attempts_with_matching_native_receipts(
    persistent_queue, monkeypatch, tmp_path
):
    db, _ = persistent_queue
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setattr("mira.index.pg_store.list_learned_rules_org_wide", lambda *a, **k: [])
    published_threads(db, "inline")
    for reply, parent, installation in [
        (1, 99, 10),
        (2, 51, 11),
        (3, 51, 10),
        (4, 52, 10),
        (5, 53, 10),
    ]:
        assert db.enqueue_thread_feedback("acme", "gannar", 8, installation, parent, reply)
    thread_learning.recover_legacy_thread_feedback(db)
    thread_learning.recover_legacy_thread_feedback(db)
    first = db.claim_next_thread_feedback()
    assert first.reply_comment_id == 3
    assert db.claim_next_thread_feedback(sibling=first).reply_comment_id == 5
    assert get_store(db).rows(
        "SELECT reply_comment_id FROM mira_thread_feedback_jobs WHERE reply_group IS NOT NULL ORDER BY 1"
    ) == [(3,), (4,), (5,)]
    assert len(db.list_thread_feedback()) == 5


def test_issue_commands_group_evidence_across_references_and_exclude_negated_claims(
    persistent_queue,
):
    db, _ = persistent_queue
    references = published_threads(db, "issue_comment")
    for reply, parent, body in [
        (61, 51, "This is not a false positive. Read api.py:48"),
        (62, 52, "No es un falso positivo. Ver api.py:48"),
        (63, 51, "False positive. See api.py:52"),
        (64, 53, "By design. See api.py:52"),
    ]:
        assert thread_learning.enqueue_issue_finding_feedback(
            {
                "repository": {"owner": {"login": "acme"}, "name": "gannar"},
                "installation": {"id": 10},
                "issue": {"number": 8},
                "comment": {
                    "id": reply,
                    "body": f"@mira finding {references[parent]} {body}",
                    "user": {"type": "User"},
                },
            },
            db,
            ["mira"],
        )
    first = db.claim_next_thread_feedback()
    assert first.reply_comment_id == -63
    assert db.claim_next_thread_feedback(sibling=first).reply_comment_id == -64


def test_prioritize_cited_scope_dismissals_in_both_languages():
    from mira.analysis.feedback_scheduling import feedback_hints

    for body in ("Rechazado, fuera del alcance.", "**Rejected** — out of scope."):
        assert feedback_hints(body + " See guard.py:3", "a")["evidenced_dismissal"]
        assert not feedback_hints(body, "a")["evidenced_dismissal"]
    for body in ("Rechazado por el banco.", "Rejected requests.", "Rejected. Is this fixed?"):
        assert not feedback_hints(body + " See guard.py:3", "a")["evidenced_dismissal"]


def enable_dynamic_learning(monkeypatch):
    for name in ("MIRA_DYNAMIC_SCALING", "MIRA_LATEST_ONLY", "MIRA_VERIFY_FAST"):
        monkeypatch.setenv(name, "1")
    monkeypatch.delenv("MIRA_LEARNING_DAILY_TOKENS", raising=False)


def test_dynamic_learning_recovers_expired_leases_without_overriding_explicit_caps(
    persistent_queue, monkeypatch
):
    db, _ = persistent_queue
    enable_dynamic_learning(monkeypatch)
    now = [10000.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    assert enqueue(db, 3, 1, "Fixed.")
    stale = db.claim_next_thread_feedback()
    now[0] += 2000
    store = get_store(db)
    store.save_run(
        {
            "id": "prior-learning",
            "created_at": now[0],
            "budget_lane": "learning",
            "steps": [{"usage": {"total_tokens": 261335}}],
        }
    )
    for limit in ("0", "250000", "invalid"):
        monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", limit)
        assert not store.learning_budget_available()
        assert db.claim_next_thread_feedback() is None
    monkeypatch.delenv("MIRA_LEARNING_DAILY_TOKENS")
    monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "0")
    assert not store.learning_budget_available()
    assert db.claim_next_thread_feedback() is None
    monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "1")
    assert store.learning_budget_available()
    current = db.claim_next_thread_feedback()
    assert current.reply_comment_id == 1 and current.attempts == 2
    assert not db.finish_thread_feedback(stale)
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "0")
    assert db.finish_thread_feedback(current, error="daily_learning_budget")
    assert db.claim_next_thread_feedback() is None
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "261336")
    resumed = db.claim_next_thread_feedback()
    assert resumed.attempts == 2 and db.finish_thread_feedback(resumed)
    assert store.rows("SELECT lane,tokens FROM mira_review_spend") == [("learning", 261335)]


def test_dynamic_learning_prefers_recent_decisions_and_reserves_oldest_turn(
    persistent_queue, monkeypatch
):
    db, url = persistent_queue
    enable_dynamic_learning(monkeypatch)
    now = [10000.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    assert enqueue(db, 1, 1, "Thanks")
    for reply in (2, 3):
        assert enqueue(db, 2, reply, "False positive. See api.py:19")
    now[0] += 3600
    # Pre-migration rows retain only the cited dismissal hint.
    assert db.enqueue_thread_feedback("acme", "gannar", 12, 10, 1200, 12, evidenced_dismissal=True)
    now[0] += 60
    assert enqueue(db, 3, 4, "Corregido en src/guard.py:30")
    now[0] += 60
    assert enqueue(db, 4, 5, "Dismissed. PrivateExample")
    now[0] += 60
    for reply, text in enumerate(("Not fixed.", "Fixed?", "> Fixed.", "Thanks!"), 6):
        assert enqueue(db, reply, reply, text)
    now[0] += 61
    for reply in (5, 4, 1, 12, 2):
        with closing(AppDatabase(url)) as worker:
            job = worker.claim_next_thread_feedback(collect_seconds=60)
            assert job.reply_comment_id == reply
            if reply == 2:
                sibling = worker.claim_next_thread_feedback(sibling=job)
                assert sibling.reply_comment_id == 3 and worker.finish_thread_feedback(sibling)
            assert worker.finish_thread_feedback(job)
    assert "PrivateExample" not in repr(
        get_store(db).rows("SELECT * FROM mira_thread_feedback_jobs")
    )


def test_dynamic_quota_wait_preserves_retries_and_pauses_the_backlog(persistent_queue, monkeypatch):
    from mira.ai.runtime import FlowExhaustedError

    db, _ = persistent_queue
    enable_dynamic_learning(monkeypatch)
    now = [10000.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    for i in (1, 2):
        assert enqueue(db, i, i, "Thanks")
    job = db.claim_next_thread_feedback()
    error = thread_learning._technical_failure(
        FlowExhaustedError(
            {"id": "quota", "steps": [{"node_id": "test", "cause": "quota", "action": "wait"}]}
        ),
        "ai",
    )
    assert db.finish_thread_feedback(
        job, error=error.code, retry=error.retry, retry_at=error.retry_at
    )
    assert db.claim_next_thread_feedback() is None
    assert all(row["attempts"] == 0 for row in db.list_thread_feedback())
    now[0] += 61
    for reply in (2, 1):
        resumed = db.claim_next_thread_feedback()
        assert (resumed.reply_comment_id, resumed.attempts) == (reply, 1)
        assert db.finish_thread_feedback(resumed)


def test_dynamic_github_backoff_is_scoped_to_the_installation(persistent_queue, monkeypatch):
    db, _ = persistent_queue
    enable_dynamic_learning(monkeypatch)
    now = [10000.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    for i in (1, 2, 3):
        assert enqueue(db, i, i, "Thanks", installation=10 if i < 3 else 11)
    job = db.claim_next_thread_feedback()
    assert db.finish_thread_feedback(job, error="github_rate_limit", retry=True, retry_at=11000)
    assert db.claim_next_thread_feedback().reply_comment_id == 3
    assert db.claim_next_thread_feedback() is None
    now[0] += 1000
    assert db.claim_next_thread_feedback().reply_comment_id == 2


async def test_dynamic_spare_capacity_only_lends_one_turn_to_learning(monkeypatch):
    import asyncio

    import pytest

    from mira.ai.inference_slots import AccountBusy
    from mira.ai.review_turns import ReviewTurns

    enable_dynamic_learning(monkeypatch)
    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    turns = ReviewTurns(capacity=4)
    async with asyncio.timeout(3), turns.acquire("live", background=False, phase="review"):
        monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "0")
        with pytest.raises(AccountBusy):
            async with turns.acquire("old", background=True, phase="learning", wait=False):
                pytest.fail("A legacy grant took a live slot")
        monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "1")
        with pytest.raises(AccountBusy):
            async with turns.acquire("report", background=True, phase="summary", wait=False):
                pytest.fail("A report took a live slot")
        async with turns.acquire("first", background=True, phase="learning", wait=False) as slot:
            assert slot == 2
            with pytest.raises(AccountBusy):
                async with turns.acquire("extra", background=True, phase="learning", wait=False):
                    pytest.fail("A second learning call took a live slot")
            async with turns.acquire("next", background=False, verification=True, wait=False):
                pass
    assert turns.owner is None and not turns.background


async def test_aged_learning_yields_to_unserved_pr_before_repeated_live_work(monkeypatch):
    import asyncio

    from mira.ai.review_turns import ReviewTurns

    enable_dynamic_learning(monkeypatch)
    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    now = [0.0]
    turns = ReviewTurns(lambda: now[0], capacity=2)
    order = []

    async def run(pr, phase):
        async with turns.acquire(pr, background=phase in {"learning", "summary"}, phase=phase):
            order.append(pr)
            await asyncio.sleep(0)

    async with (
        asyncio.timeout(3),
        turns.acquire("ongoing", background=False),
        asyncio.TaskGroup() as tasks,
        turns.acquire("busy", background=False),
    ):
        tasks.create_task(run("learning", "learning"))
        tasks.create_task(run("new", "review"))
        tasks.create_task(run("ongoing", "review"))
        await asyncio.sleep(0)
        now[0] = 601
    assert order == ["new", "learning", "ongoing"]
    assert turns.owner is None and not turns.background


def test_explicit_feedback_decisions_exclude_negation_questions_and_unrelated_wording():
    from mira.analysis.feedback_scheduling import feedback_hints

    for text in (
        "I fixed this in src/guard.py:5.",
        "Ya lo corregí.",
        "Rechazado, fuera del alcance.",
        "This is a false positive.",
        "**Dismissed**. The guard already exists.",
    ):
        assert feedback_hints(text, "a")["explicit_decision"]
    for text in (
        "Please do not dismiss this.",
        "Is this a false positive? See src/guard.py:5.",
        "No es un falso positivo.",
        "Rejected requests should be retried.",
        "Resolved addresses must be validated.",
    ):
        assert not feedback_hints(text, "a")["explicit_decision"]


def test_quota_on_one_route_does_not_hide_an_invalid_assessment(monkeypatch):
    from mira.ai.runtime import FlowExhaustedError

    enable_dynamic_learning(monkeypatch)
    failure = FlowExhaustedError(
        {
            "id": "mixed",
            "steps": [
                {"node_id": "first", "cause": "quota", "action": "wait"},
                {"node_id": "second", "cause": "invalid", "action": "retry"},
            ],
        }
    )
    error = thread_learning._technical_failure(failure, "ai")
    assert error.retry and error.code == "ai_flow_temporarily_unavailable"
