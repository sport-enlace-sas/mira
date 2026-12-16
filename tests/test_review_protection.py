"""Production queue limits apply to admission, never to diff coverage."""

import time
from dataclasses import replace

from mira.ai.store import AIStore
from tests import test_review_admission as admission
from tests.test_finding_queue import admission as finding

version_db = admission.version_db


def test_merging_freezes_pending_running_and_detached_evidence(version_db, tmp_path):
    db = version_db
    store = AIStore(db, tmp_path / "ai")
    pr = admission.PR
    assert admission.enqueue(db)
    old = db.claim_next_review_job()
    newer = replace(pr, head_sha=admission.HEAD_B)
    assert admission.enqueue(db, newer, when=101)
    manifest, context, candidates = finding(
        repo=pr.repo, number=pr.number, job=old.id, head="a", base="1"
    )
    store.enqueue_finding_verifications(manifest, context, candidates)
    assert db.observe_review_version(
        pr.owner,
        pr.repo,
        pr.number,
        head=newer.head_sha,
        base=pr.base_sha,
        eligible=False,
        checked_at=time.time() + 1,
        legacy_cancel_reason="pr_merged",
    )
    assert not db.is_review_job_current(old.id)
    assert not db.has_claimable_review_jobs()
    assert db.claim_next_review_job(prefer_history=True) is None
    assert store.claim_finding_verification(lane="history") is None
    assert store.claim_finding_verification() is None
    assert len(db.list_review_jobs()) == 2
    assert db.get_review_job_request(old.id).snapshot_data == old.snapshot_data
    assert store.review_coverage("one") == manifest
    assert store.finding_verification_detail("one")["counts"]["queued"] == 2


def test_daily_budgets_keep_foreground_and_learning_independent(version_db, tmp_path, monkeypatch):
    db = version_db
    store = AIStore(db, tmp_path / "ai")
    monkeypatch.setenv("MIRA_HISTORY_DAILY_TOKENS", "100")
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "50")
    assert admission.enqueue(db)
    assert admission.enqueue(db, replace(admission.PR, head_sha=admission.HEAD_B), when=101)
    store.enqueue_finding_verifications(*finding())
    now = time.time()

    def record(key, lane, tokens):
        store.save_run(
            {
                "id": key,
                "created_at": now,
                "budget_lane": lane,
                "steps": [{"usage": {"total_tokens": tokens}}],
            }
        )

    record("job-a", "history", 60)
    record("job-a", "history", 60)
    assert store.claim_finding_verification(lane="history")
    record("job-b", "history", 40)
    assert store.claim_finding_verification(lane="history") is None
    assert db.claim_next_review_job(prefer_history=True).head_sha == admission.HEAD_B
    assert not db.has_claimable_review_jobs()
    assert db.enqueue_thread_feedback("acme", "repo", 5, 1, 100, 101)
    assert db.claim_next_thread_feedback()
    record("learn", "learning", 50)
    assert db.enqueue_thread_feedback("acme", "repo", 5, 1, 100, 102)
    assert db.claim_next_thread_feedback() is None
    monkeypatch.setattr(time, "time", lambda: now + 86401)
    assert db.claim_next_review_job().head_sha == admission.HEAD_A
    assert store.claim_finding_verification(lane="history")
    assert db.claim_next_thread_feedback()


async def test_only_identical_pinned_evidence_reuses_a_verified_local_grade(
    version_db, tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from mira.core import saved_finding_verifier as verifier
    from mira.core.related_review_context import RelatedContext
    from mira.models import ReviewComment, Severity

    store = AIStore(version_db, tmp_path / "ai")
    finding = ReviewComment(
        "test.py",
        1,
        None,
        Severity.WARNING,
        "correctness",
        "Wrong sign",
        "The function returns a negative count.",
        0.95,
    )
    calls = []

    async def grade(*args, **kwargs):
        ref = kwargs["sources_by_finding"][0][0]
        calls.append(ref.sha)
        return {
            0: {
                "basis": "local",
                "reason": "Returns a negative count.",
                "relation": "supports",
                "evidence": "proven",
                "citations": [
                    {
                        "repository": ref.repository,
                        "path": ref.path,
                        "line": 1,
                        "quote": "return -1",
                        "sha": ref.sha,
                    }
                ],
            }
        }

    monkeypatch.setattr(verifier, "_critique_verdicts", grade)

    async def check(char, blob, version=1, manual=False):
        sha = char * 40
        source = RelatedContext("acme/repo", sha, "test.py", "1: return -1", "anchor")
        tree = SimpleNamespace(repository="acme/repo", sha=sha, blobs={"test.py": (blob, 75)})
        return await verifier._grade(
            None,
            None,
            finding,
            [source],
            "",
            [],
            reuse=(
                store,
                tree,
                {"pr": "acme/repo#5", "flow": version, "force_full_review": manual},
            ),
        )

    first = await check("a", b"123")
    second = await check("b", b"123")
    assert first["disposition"] == second["disposition"] == "accepted"
    assert second["sources"][0]["sha"] == "b" * 40
    assert second["reused_from_sha"] == "a" * 40
    await check("c", b"321")
    await check("d", b"321", version=2)
    await check("e", b"321", version=2, manual=True)
    await check("f", b"321", version=2, manual=True)
    assert calls == [x * 40 for x in "acdef"]


def test_historical_reports_wait_out_budget_and_stay_paused_on_merge(
    version_db, tmp_path, monkeypatch
):
    from dataclasses import asdict

    db = version_db
    store = AIStore(db, tmp_path / "ai")
    pr = admission.PR
    assert admission.enqueue(db)
    old = db.claim_next_review_job()
    assert admission.enqueue(db, replace(pr, head_sha=admission.HEAD_B), when=101)
    store.enqueue_review_report(
        old.id, {"pr": asdict(pr), "technical_duration_ms": 200, "installation_id": 20}
    )
    monkeypatch.setenv("MIRA_HISTORY_DAILY_TOKENS", "0")
    assert store.claim_review_report() is None
    monkeypatch.setenv("MIRA_HISTORY_DAILY_TOKENS", "5000")
    assert store.claim_review_report()[0] == old.id
    assert store.review_report_is_historical(old.id)
    store.recover_review_reports()
    assert db.observe_review_version(
        pr.owner,
        pr.repo,
        pr.number,
        head=admission.HEAD_B,
        base=pr.base_sha,
        eligible=False,
        checked_at=time.time() + 1,
        legacy_cancel_reason="pr_merged",
    )
    assert store.claim_review_report() is None


async def test_nonqueued_learning_stops_before_inference_at_daily_limit(
    version_db, tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    import pytest

    from mira.ai.runtime import AIRuntime, FlowProvider
    from mira.config import LLMConfig
    from mira.exceptions import LLMError
    from tests.test_ai_vault_flows import chain, connection, mock_broker

    store = AIStore(version_db, tmp_path / "ai")
    cid, _ = connection(store)
    chain(store, cid, models=("fable",))
    runtime = AIRuntime(store)
    invoke = AsyncMock(return_value="hello")
    mock_broker(runtime, invoke)
    llm = FlowProvider(runtime, LLMConfig(), "learning", runtime.snapshot())
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "0")
    with pytest.raises(LLMError, match="learning budget"):
        await llm.complete([{"role": "user", "content": "Learn"}])
    invoke.assert_not_awaited()


async def test_merged_webhook_pauses_even_during_github_outage(version_db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from mira.platforms.github import webhook

    db = version_db
    assert admission.enqueue(db)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    await webhook._observe_review_version(
        SimpleNamespace(get_pull=AsyncMock(side_effect=OSError("unavailable"))),
        {
            "action": "closed",
            "installation": {"id": 20},
            "pull_request": {
                "merged": True,
                "number": 5,
                "head": {"sha": admission.HEAD_A},
                "base": {"sha": admission.BASE_A},
            },
        },
        "acme",
        "repo",
        5,
    )
    assert db.claim_next_review_job() is None
    assert db.list_review_jobs()[0].error == "pr_merged_paused"


def test_live_pr_preempts_history_without_erasing_evidence(version_db, tmp_path, monkeypatch):
    from dataclasses import asdict

    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    db = version_db
    store = AIStore(db, tmp_path / "ai")
    assert admission.enqueue(db)
    old = db.list_review_jobs()[0]
    assert admission.enqueue(db, replace(admission.PR, head_sha=admission.HEAD_B), when=101)
    store.enqueue_review_report(
        old.id, {"pr": asdict(admission.PR), "technical_duration_ms": 200, "installation_id": 20}
    )
    store.enqueue_finding_verifications(*finding())
    current = db.claim_next_review_job(prefer_history=True)
    assert current.head_sha == admission.HEAD_B
    assert not db.history_should_yield(current.id)
    assert db.claim_next_review_job() is None
    assert not db.has_claimable_review_jobs()
    assert store.claim_review_report() is None
    assert store.claim_finding_verification(lane="history") is None
    db.finish_review_job(current.id)
    assert store.claim_review_report()[0] == old.id
    assert store.claim_finding_verification(lane="history")
    assert db.claim_next_review_job().head_sha == admission.HEAD_A


def test_current_verification_and_report_keep_priority_after_diff(
    version_db, tmp_path, monkeypatch
):
    from dataclasses import asdict

    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    db = version_db
    store = AIStore(db, tmp_path / "ai")
    db._ai_store = store
    assert admission.enqueue(db)
    old = db.list_review_jobs()[0]
    pr = replace(admission.PR, head_sha=admission.HEAD_B)
    assert admission.enqueue(db, pr, when=101)
    current = db.claim_next_review_job()
    db.finish_review_job(current.id)
    store.enqueue_finding_verifications(
        *finding("past", repo=pr.repo, number=pr.number, job=old.id, head="a", base="1")
    )
    store.enqueue_finding_verifications(
        *finding("head", repo=pr.repo, number=pr.number, job=current.id, head="b", base="1")
    )
    store.attach_finding_delivery("head", comment_id=11, check_run_id=12)
    for job in [old, current]:
        store.enqueue_review_report(
            job.id, {"pr": asdict(pr), "technical_duration_ms": 123, "installation_id": 12}
        )
    assert store.claim_review_report()[0] == current.id
    assert store.claim_review_report() is None
    assert store.claim_finding_verification(lane="history") is None
    assert db.claim_next_review_job(prefer_history=True) is None
    assert store.claim_finding_verification(lane="current")["manifest_id"] == "head"
