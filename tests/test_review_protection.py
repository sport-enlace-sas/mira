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

    async def check(char, blob, version=1):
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
            reuse=(store, tree, {"pr": "acme/repo#5", "flow": version}),
        )

    first = await check("a", b"123")
    second = await check("b", b"123")
    assert first["disposition"] == second["disposition"] == "accepted"
    assert second["sources"][0]["sha"] == "b" * 40
    assert second["reused_from_sha"] == "a" * 40
    await check("c", b"321")
    await check("d", b"321", version=2)
    assert calls == ["a" * 40, "c" * 40, "d" * 40]
