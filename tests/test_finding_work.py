import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.models import ReviewComment, Severity


@pytest.mark.asyncio
async def test_managed_verifier_admits_a_late_pr_before_busy_workers_finish(monkeypatch):
    import threading

    from mira.ai import runtime
    from mira.core import finding_work

    late_pr = threading.Event()
    claim_lock = threading.Lock()
    in_flight = asyncio.Queue()
    counts = {"current": 0, "new_current": 0}

    @asynccontextmanager
    async def session_lock(_name):
        yield

    def claim(*, lane, lease_seconds):
        with claim_lock:
            limit = 4 if lane == "current" else int(lane == "new_current" and late_pr.is_set())
            if not limit or counts[lane] >= limit:
                return None
            counts[lane] += 1
            return {"pr": "big" if lane == "current" else "arrived"}

    async def consume(_store, _auth, work):
        in_flight.put_nowait(work)
        await asyncio.Event().wait()

    monkeypatch.setattr(
        runtime,
        "current",
        lambda: SimpleNamespace(managed=lambda: True, finding_verification_capacity=lambda: 4),
    )
    monkeypatch.setattr(finding_work, "_consume_finding", consume)
    store = SimpleNamespace(session_lock=session_lock, claim_finding_verification=claim)
    worker = asyncio.create_task(finding_work.supervise_finding_verification(store, object()))
    try:
        busy = [await asyncio.wait_for(in_flight.get(), 2) for _ in range(4)]
        assert all(work["pr"] == "big" for work in busy)
        late_pr.set()
        arrived = await asyncio.wait_for(in_flight.get(), 4)
        assert arrived["pr"] == "arrived" and arrived["foreground"]
        assert arrived["verifier_worker"] > 4
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def draft(path="src/orders.py", title="Repeated reservation", line=2):
    return ReviewComment(
        path,
        line,
        None,
        Severity.WARNING,
        "bug",
        title,
        "A second delivery can reserve twice.",
        0.94,
        existing_code="raw snippet",
    )


def test_recovery_joins_all_original_drafts_or_fails_atomically():
    from mira.core.finding_recovery import restore_candidates
    from mira.core.passes import pending_finding_verdict

    a, b = draft(), draft("src/mock.py", "Generated test fixture", 7)
    decisions = [pending_finding_verdict(c, "Timeout.") for c in (a, b)]
    restored = restore_candidates(decisions, [asdict(a)], [b])
    assert [c.title for c in restored] == [a.title, b.title]
    with pytest.raises(ValueError, match="1 .*unavailable"):
        restore_candidates(decisions, [asdict(a)], [])


def test_queue_records_omit_untrusted_snippets_and_keep_distinct_claims():
    from mira.core.finding_work import queue_records

    a, b = draft(), draft(title="Incorrect expiration")
    records = queue_records([a, b])
    assert len(records) == 2
    assert records == queue_records([b, a])
    assert all(
        "existing_code" not in item and "agent_prompt" not in item for item in records.values()
    )
    assert {item["body"] for item in records.values()} == {a.body}


@pytest.mark.asyncio
async def test_worker_retries_technical_failure_and_only_commits_with_the_claim():
    from mira.core.finding_work import process_claim, queue_records

    key, candidate = next(iter(queue_records([draft()]).items()))
    store = MagicMock()
    claim = {
        "manifest_id": "abc",
        "job_id": 1,
        "candidate_key": key,
        "claim_token": "lease",
        "attempt": 1,
        "context": {},
        "candidate": candidate,
    }
    verify = AsyncMock(side_effect=TimeoutError())
    await process_claim(store, claim, verify)
    store.finish_finding_verification.assert_not_called()
    args, kwargs = store.retry_finding_verification.call_args
    assert args[:3] == ("abc", key, "lease") and kwargs["delay"] > 0
    verify.side_effect = None
    verify.return_value = {
        "disposition": "confirmed",
        "sources": [{"path": "src/orders.py", "line": 2}],
    }
    await process_claim(store, claim, verify)
    assert store.finish_finding_verification.call_args.args[:3] == ("abc", key, "lease")
    assert store.finish_finding_verification.call_args.args[3]["disposition"] == "confirmed"


@pytest.mark.asyncio
async def test_worker_sends_repeated_technical_failure_to_human_review():
    from mira.core.finding_work import process_claim

    store = MagicMock()
    claim = {"manifest_id": "abc", "candidate_key": "x", "claim_token": "lease", "attempt": 3}
    await process_claim(store, claim, AsyncMock(side_effect=TimeoutError()))

    store.retry_finding_verification.assert_not_called()
    args = store.finish_finding_verification.call_args.args
    assert args[:3] == ("abc", "x", "lease")
    verdict = args[3]
    assert verdict["disposition"] == "inconclusive"
    assert verdict["sources"] == []
    assert "time limit" in verdict["reason"] and "3 attempts" in verdict["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("attempt", "should_retry"), [(1, True), (2, False), (13, False)])
async def test_worker_retries_a_citation_mismatch_once(attempt, should_retry):
    from mira.core.finding_work import process_claim
    from mira.core.saved_finding_verifier import FindingCitationMismatch

    store = MagicMock()
    claim = {"manifest_id": "abc", "candidate_key": "x", "claim_token": "lease", "attempt": attempt}
    reason = "The verifier returned a citation that did not match pinned source."
    await process_claim(store, claim, AsyncMock(side_effect=FindingCitationMismatch(reason)))

    if should_retry:
        store.finish_finding_verification.assert_not_called()
        assert store.retry_finding_verification.call_args.args[3] == reason
        assert store.retry_finding_verification.call_args.kwargs["delay"] == 30
    else:
        store.retry_finding_verification.assert_not_called()
        args = store.finish_finding_verification.call_args.args
        assert args[:3] == ("abc", "x", "lease")
        assert args[3]["disposition"] == "inconclusive"
        assert args[3]["sources"] == []
        assert args[3]["question"]
        assert args[3]["reason"].startswith(reason)


@pytest.mark.asyncio
async def test_lost_claim_cancels_inference_without_overwriting_another_worker():
    from mira.core.finding_work import process_claim

    store = MagicMock()
    store.renew_finding_claim.return_value = False
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def verify():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    claim = {"manifest_id": "abc", "candidate_key": "x", "claim_token": "lease", "attempt": 1}
    await asyncio.wait_for(process_claim(store, claim, verify, heartbeat=0.005), timeout=1)
    assert started.is_set() and cancelled.is_set()
    store.finish_finding_verification.assert_not_called()
    store.retry_finding_verification.assert_not_called()


def test_source_scope_keeps_handwritten_code_inside_generated_and_hidden_tools():
    from mira.core.pinned_finding_tree import readable_path
    from mira.core.review_snapshot import ReviewSnapshot

    policy = ReviewSnapshot("", (), (("db/snapshots/*_snapshot.json", "Generated snapshot"),), "")
    for path in (
        "src/secrets/rotation.ts",
        ".tools/build/check.py",
        "src/generated/adapters/registry.ts",
        "docs/.vitepress/config.ts",
        ".github/workflows/review.yml",
    ):
        assert readable_path(path, [], policy), path
    for path in (
        ".env.production",
        "fixtures/.npmrc",
        "secret.p12",
        "db/snapshots/0003_snapshot.json",
        ".git/HEAD",
        ".ssh/config",
        ".aws/credentials",
        ".docker/config.json",
    ):
        assert not readable_path(path, [], policy), path


@pytest.mark.asyncio
async def test_saved_inventory_and_all_166_candidates_resume_as_one_group(tmp_path, monkeypatch):
    from mira.ai.store import AIStore
    from mira.core.coverage_report import save_coverage_manifest
    from mira.core.finding_work import queue_records
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "mira.sqlite")))
    monkeypatch.setattr("mira.ai.api.get_store", lambda _: store)
    report = {
        "id": "old",
        "job_id": 17,
        "repository": "example/shop",
        "pr_number": 4,
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "created_at": 1.0,
        "policy_digest": "policy",
        "url": "https://example.test/coverage/old",
        "finding_verification": {},
        "counts": {"reviewed": 665},
    }
    context = {
        **{k: report[k] for k in ("job_id", "repository", "pr_number", "base_sha", "head_sha")},
        "scope": {},
        "baseline": {},
    }
    records = queue_records([draft(line=n + 1) for n in range(166)])
    first = await save_coverage_manifest(
        dict(report), candidates=records, verification_context=context
    )
    again = await save_coverage_manifest(
        dict(report, id="another"), candidates=records, verification_context=context
    )
    assert first["id"] == again["id"] and first["url"].endswith(first["id"])
    detail = store.finding_verification_detail(first["id"])
    assert len(detail["items"]) == 166 and detail["counts"]["queued"] == 166
    changed = await save_coverage_manifest(
        dict(report),
        candidates=queue_records([draft(title="New claim")]),
        verification_context=context,
    )
    assert changed["id"] != first["id"]

    async def save_generation(generation, revision="v4-hybrid-1"):
        return await save_coverage_manifest(
            {
                **report,
                "review_version": "v4",
                "strategy_revision": revision,
                "audit_generation": generation,
            },
            candidates=queue_records([draft(title="New claim")]),
            verification_context=context,
        )

    one = await save_generation(1)
    two = await save_generation(2)
    assert (
        len({changed["id"], one["id"], two["id"], (await save_generation(2, "later"))["id"]}) == 4
    )
    assert (await save_generation(2))["id"] == two["id"]
    assert store.review_coverage(one["id"])["audit_generation"] == 1
    assert store.review_coverage(two["id"])["audit_generation"] == 2


def test_file_level_human_reply_keeps_verified_source_anchor_for_learning():
    from mira.analysis.thread_learning import _anchor

    sha = "a" * 40
    parent = {
        "id": 666,
        "path": "src/orders.py",
        "subject_type": "file",
        "original_line": None,
        "original_commit_id": sha,
        "body": f"Check this line.\n<!-- mira-finding-anchor:{sha}:23 -->",
    }
    reply = {"id": 333, "commit_id": sha, "body": "The unique constraint is here."}
    anchor = _anchor(parent, reply)
    assert anchor.sha == sha and anchor.line == 23
    assert _anchor({**parent, "body": parent["body"].replace(sha, "b" * 40)}, reply).line == 0


@pytest.mark.asyncio
async def test_inventory_can_be_saved_before_related_repo_access_is_rechecked(monkeypatch):
    from types import SimpleNamespace

    from mira.config import MiraConfig
    from mira.core.finding_work import finding_context
    from mira.models import PRInfo

    pr = PRInfo(
        "Review",
        "",
        "main",
        "feature",
        "https://github.com/team/library/pull/1",
        1,
        "team",
        "library",
        head_sha="a" * 40,
        base_sha="b" * 40,
    )
    config = MiraConfig()
    config.review.related_contracts = {
        "team/library": SimpleNamespace(package="lib", consumers={"team/consumer": []})
    }
    manifest = {
        "job_id": 1,
        "repository": "team/library",
        "related_context": [{"kind": "pending", "repository": "team/consumer", "sha": ""}],
    }

    def unavailable(*args):
        raise RuntimeError("Relationship index offline")

    monkeypatch.setattr("mira.core.finding_work.allowed_consumers", unavailable)
    context = await finding_context(
        pr,
        manifest,
        config,
        installation_id=2,
        exclusions=(),
        baseline={},
        trial_arm="v3",
        bot_name="mira",
    )
    assert (
        context["scope"]["related"] == [] and context["scope"]["missing_consumer_evidence"] is True
    )


def test_reaudit_transfers_narrative_only_between_authenticated_versions_of_same_pair():
    from mira.core.finding_work import preserve_verified_narrative
    from mira.core.review_reports import audit_comment_marker

    sha, base = "a" * 40, "b" * 40
    marker = audit_comment_marker(sha, base)
    section = "\n<!-- mira-narrative:start -->\n{}\n<!-- mira-narrative:end -->\n"
    old = (
        marker
        + section.format("The new checkout keeps the reservation for retries.")
        + "old record"
    )
    new = marker + section.format("Queued summary.") + "new record"
    copied = preserve_verified_narrative(old, new, sha, base)
    assert (
        "keeps the reservation" in copied and "new record" in copied and "old record" not in copied
    )
    assert preserve_verified_narrative(old, new, "e" * 40, base) is None


def test_running_narrative_is_rebound_without_losing_saved_sections(tmp_path):
    from mira.ai.store import AIStore
    from mira.core.finding_work import rebind_narrative
    from mira.dashboard.db import AppDatabase
    from mira.models import PRInfo

    store = AIStore(AppDatabase(str(tmp_path / "mira.sqlite")))
    pr = PRInfo(
        "Title",
        "",
        "main",
        "feature",
        "https://github.com/org/store/pull/4",
        4,
        "org",
        "store",
        head_sha="a" * 40,
        base_sha="b" * 40,
    )
    report = {
        "pr": asdict(pr),
        "comment_id": 9,
        "coverage_manifest_id": "old",
        "technical_duration_ms": 111,
        "flows": [],
        "summary": "Already written.",
        "summary_status": "completed",
    }
    store.enqueue_review_report(15, report)
    job, attempt, claim = store.claim_review_report()
    assert not rebind_narrative(store, 15, pr, 8123, "different")
    assert rebind_narrative(store, 15, pr, 9, "next")
    assert not store.update_review_report(job, attempt, claim, status="completed")
    _, _, resumed = store.claim_review_report()
    assert resumed["coverage_manifest_id"] == "next" and resumed["summary"] == report["summary"]


def test_recovered_candidate_keeps_its_own_missing_source_request():
    from mira.core.finding_recovery import recovery_records
    from mira.core.passes import pending_finding_verdict

    a, b = draft(), draft(title="Second problem")
    first = {
        **pending_finding_verdict(a, "Which retry guard is used by the consumer?"),
        "lookup_status": "partial",
    }
    second = pending_finding_verdict(b, "Finding verification did not finish.")
    record = recovery_records([first, second], [asdict(a), asdict(b)], [])
    by_title = {item["title"]: item for item in record.values()}
    assert "retry guard" in by_title[a.title]["evidence_request"]
    assert not by_title[b.title].get("evidence_request")


def test_recovery_uses_only_checkpoints_named_by_the_v4_manifest():
    from mira.core.finding_recovery import checkpoint_comments

    prefix = "v4:revision:github:7:owner/repo:3:base:head:"
    checkpoints = {
        prefix + "review:old": {"comments": [{"title": "Prior audit"}]},
        prefix + "review:current": {"comments": [{"title": "Current audit"}]},
        prefix + "security:sec": {"comments": [{"title": "Security finding"}]},
        prefix + "security:other": {"comments": [{"title": "Prior security pass"}]},
    }
    manifest = {
        "review_version": "v4",
        "groups": [{"batch_digest": "current"}],
        "pass_batches": [{"stage": "security", "batch_digest": "sec"}],
    }
    assert [c["title"] for c in checkpoint_comments(manifest, prefix, checkpoints)] == [
        "Current audit",
        "Security finding",
    ]
    assert checkpoint_comments({"review_version": "v4"}, prefix, checkpoints) == []


@pytest.mark.parametrize(
    ("severity", "source", "expected"),
    [
        (Severity.WARNING, "main", "self_critique"),
        (Severity.BLOCKER, "main", "fix_verification"),
        (Severity.WARNING, "security", "fix_verification"),
    ],
)
def test_finding_scenario_uses_the_stronger_flow_for_blockers_and_security(
    severity,
    source,
    expected,
):
    from mira.core.finding_work import _finding_scenario

    assert _finding_scenario(severity, source) == expected


@pytest.mark.asyncio
async def test_progressive_budget_stops_a_stalled_provider_and_repeated_yields(monkeypatch):
    import time

    from mira.core import finding_work as work

    store = MagicMock()
    claim = {
        "manifest_id": "m",
        "candidate_key": "k",
        "claim_token": "t",
        "attempt": 19,
        "interruptions": 18,
        "progressive_turn": 1,
        "progressive_since": time.time(),
    }
    cancelled = asyncio.Event()

    async def hang():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    # A deliberately short timeout applies only to the hung provider.
    with monkeypatch.context() as stalled:
        stalled.setattr(work, "_INVESTIGATION_SECONDS", 0.1)
        claim["progressive_since"] = time.time()
        await asyncio.wait_for(work.process_claim(store, claim, hang), timeout=1)
    assert cancelled.is_set()
    result = store.finish_finding_verification.call_args.args[3]
    assert (
        result["disposition"] == "inconclusive" and result["metrics"]["budget_stop"] == "deadline"
    )
    # Test the final turn with the ordinary work budget. A slow runner must
    # not turn this into a second test of the artificial 100 ms deadline.
    yield_turn = AsyncMock(side_effect=work.FindingTurnYield())
    store.finish_finding_verification.reset_mock()
    claim.update(progressive_since=time.time(), progressive_turn=3)
    await work.process_claim(store, claim, yield_turn)
    yield_turn.assert_awaited_once()
    store.finish_finding_verification.assert_called_once()
    assert store.finish_finding_verification.call_args.args[3]["metrics"]["budget_stop"] == "turns"
    store.yield_finding_verification.assert_not_called()
    store.retry_finding_verification.assert_not_called()


@pytest.mark.asyncio
async def test_resumed_deadline_counts_active_time_and_keeps_a_hard_stop():
    import time

    from mira.core.finding_work import process_claim

    store = MagicMock()
    now = time.time()
    claim = {
        "manifest_id": "m",
        "candidate_key": "k",
        "claim_token": "t",
        "attempt": 2,
        "progressive_since": now - 650,
        "progressive_turn": 2,
        "progressive_spent_ms": 90000,
        "turn_started_at": now,
    }
    verify = AsyncMock(
        return_value={"disposition": "rejected", "reason": "Pinned caller rejects this value."}
    )
    await process_claim(store, claim, verify)
    verify.assert_awaited_once()
    assert store.finish_finding_verification.call_args.args[3]["disposition"] == "rejected"
    claim["progressive_spent_ms"] = 480000
    await process_claim(store, claim, verify)
    verify.assert_awaited_once()
    assert (
        store.finish_finding_verification.call_args.args[3]["metrics"]["budget_stop"] == "deadline"
    )


def _dynamic_claim(monkeypatch):
    import time

    from mira.core import review_limits

    monkeypatch.setattr(review_limits, "dynamic_scaling", lambda: True, raising=False)
    now = time.time()
    return {
        "manifest_id": "m",
        "candidate_key": "k",
        "claim_token": "t",
        "attempt": 1,
        "progressive_turn": 1,
        "progressive_since": now,
        "turn_started_at": now,
        "progressive_spent_ms": 0,
    }


async def test_dynamic_clock_excludes_live_session_wait_but_caps_wall_time(monkeypatch):
    from mira.core import finding_work as work
    from mira.core.report_delivery import ReportMeter

    claim = _dynamic_claim(monkeypatch)
    monkeypatch.setattr(work, "_INVESTIGATION_SECONDS", 0.08)
    monkeypatch.setattr(work, "_WALL_SECONDS", 0.5, raising=False)
    meter = ReportMeter(MagicMock())
    store = MagicMock()

    async def delayed():
        run = {
            "id": "r",
            "status": "running",
            "steps": [{"result": "running", "phase": "waiting_for_session"}],
        }
        meter.observe(run)
        await asyncio.sleep(0.14)
        run["steps"][0]["phase"] = "requesting"
        meter.observe(run)
        return {"disposition": "rejected"}

    await asyncio.wait_for(work.process_claim(store, claim, delayed, meter=meter), timeout=1)
    verdict = store.finish_finding_verification.call_args.args[3]
    assert verdict["disposition"] == "rejected"
    assert verdict["metrics"]["session_elapsed_ms"] >= 100
    claim.update(progressive_since=claim["progressive_since"] - 1, checkpoint_pages=2)
    verify = AsyncMock()
    await work.process_claim(store, claim, verify)
    verify.assert_not_called()
    verdict = store.finish_finding_verification.call_args.args[3]
    assert verdict["technical_block"] == "wall_deadline"
    assert verdict["disposition"] == "inconclusive" and not verdict["question"]
    store.retry_finding_verification.assert_not_called()


async def test_dynamic_recovery_requires_progress_and_is_bounded(monkeypatch):
    from mira.core import finding_work as work

    store = MagicMock()
    claim = _dynamic_claim(monkeypatch)
    claim.update(
        progressive_spent_ms=480000,
        checkpoint_pages=2,
        attempt=3,
        interruptions=2,
        progressive_turn=3,
    )
    verify = AsyncMock(side_effect=TimeoutError)
    await work.process_claim(store, claim, verify)
    verify.assert_not_called()
    store.retry_finding_verification.assert_called_once()
    assert store.retry_finding_verification.call_args.kwargs["metrics"]["recovery_scheduled"]
    claim.update(recovery_used=True, attempt=4, progressive_turn=4)
    await work.process_claim(store, claim, verify)
    verify.assert_awaited_once()
    verdict = store.finish_finding_verification.call_args.args[3]
    assert verdict["technical_block"] and verdict["delivery_scope"] == "summary"
    claim.update(
        recovery_used=False, attempt=1, interruptions=0, progressive_turn=1, checkpoint_pages=0
    )
    await work.process_claim(store, claim, verify)
    assert store.finish_finding_verification.call_args.args[3]["technical_block"] == "deadline"
    store.retry_finding_verification.assert_called_once()


async def test_dynamic_page_stop_preserves_evidence_without_inventing_a_question(monkeypatch):
    from mira.core import finding_work as work

    store = MagicMock()
    claim = _dynamic_claim(monkeypatch)
    verdict = {
        "disposition": "inconclusive",
        "budget_stop": "pages",
        "question": "Artificial question?",
        "reason": "Which source resolves the page limit?",
        "sources": [{"path": "x"}],
    }
    await work.process_claim(store, claim, AsyncMock(return_value=verdict))
    blocked = store.finish_finding_verification.call_args.args[3]
    assert blocked["technical_block"] == "pages" and not blocked["question"]
    assert blocked["sources"] == verdict["sources"] and "?" not in blocked["reason"]
    store.retry_finding_verification.assert_not_called()


async def test_dynamic_wall_deadline_interrupts_session_wait_without_a_retry(monkeypatch):
    from mira.core import finding_work as work
    from mira.core.report_delivery import ReportMeter

    claim = _dynamic_claim(monkeypatch)
    monkeypatch.setattr(work, "_WALL_SECONDS", 0.1)
    meter = ReportMeter(MagicMock())
    store = MagicMock()
    cancelled = asyncio.Event()

    async def waiting():
        meter.observe(
            {
                "id": "r",
                "status": "running",
                "steps": [{"result": "running", "phase": "waiting_for_session"}],
            }
        )
        claim["verification_progress"]["saved_pages"] = 1
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    await asyncio.wait_for(work.process_claim(store, claim, waiting, meter=meter), timeout=1)
    verdict = store.finish_finding_verification.call_args.args[3]
    assert cancelled.is_set() and verdict["technical_block"] == "wall_deadline"
    store.retry_finding_verification.assert_not_called()
    assert verdict["metrics"]["saved_pages"] == 1


async def test_queued_time_is_not_investigation_time(monkeypatch):
    from mira.core import finding_work as work

    claim = _dynamic_claim(monkeypatch)
    claim.update(
        progressive_since=claim["progressive_since"] - 1656,
        progressive_spent_ms=276000,
        progressive_leased_ms=298000,
        progressive_queue_ms=1358000,
        progressive_turn=3,
    )
    store = MagicMock()
    verify = AsyncMock(return_value={"disposition": "rejected"})
    await work.process_claim(store, claim, verify)
    verify.assert_awaited_once()
    verdict = store.finish_finding_verification.call_args.args[3]
    assert verdict["disposition"] == "rejected"
    assert verdict["metrics"]["progressive_queue_ms"] == 1358000
    assert verdict["metrics"]["progressive_leased_ms"] == 298000


async def test_resuming_does_not_reset_the_leased_time_guard(monkeypatch):
    from mira.core import finding_work as work

    claim = _dynamic_claim(monkeypatch)
    claim.update(
        progressive_since=claim["progressive_since"] - 2500,
        progressive_spent_ms=50000,
        progressive_leased_ms=960000,
        progressive_queue_ms=1540000,
        progressive_turn=3,
    )
    store = MagicMock()
    verify = AsyncMock()
    await work.process_claim(store, claim, verify)
    verify.assert_not_called()
    verdict = store.finish_finding_verification.call_args.args[3]
    assert verdict["technical_block"] == "wall_deadline"
    assert verdict["metrics"]["progressive_leased_ms"] == 960000


async def test_optional_explanation_cannot_undo_verified_outcome_or_publish_after_lease_loss():
    from mira.core.finding_work import process_claim, queue_records

    key, candidate = next(iter(queue_records([draft()]).items()))
    store = MagicMock()
    claim = {
        "manifest_id": "abc",
        "job_id": 1,
        "candidate_key": key,
        "claim_token": "lease",
        "attempt": 1,
        "context": {},
        "candidate": candidate,
    }
    original = {"disposition": "confirmed", "sources": [{"path": draft().path, "line": 2}]}
    verify = AsyncMock(return_value=original)
    describe = AsyncMock(side_effect=TimeoutError())
    await process_claim(store, claim, verify, describe=describe)
    describe.assert_awaited_once()
    verdict = store.finish_finding_verification.call_args.args[3]
    assert verdict["disposition"] == "confirmed" and "public_brief" not in verdict
    assert verdict["public_brief_status"] == "unavailable"
    store.retry_finding_verification.assert_not_called()
    store.reset_mock()
    store.renew_finding_claim.return_value = False

    async def late(_):
        await asyncio.sleep(0.1)
        return {"title": "stale"}

    await process_claim(store, claim, verify, describe=late, heartbeat=0.01)
    store.finish_finding_verification.assert_not_called()


@pytest.mark.parametrize("related", [True, False])
async def test_claim_projects_only_the_current_explanation_for_related_reviews(
    monkeypatch, related
):
    from mira.core import finding_work
    from mira.core.related_review_context import RelatedContext
    from mira.models import PRInfo

    pr = PRInfo("Orders", "", "main", "topic", "", 12, "org", "project", "a" * 40, "b" * 40)
    store = MagicMock()
    key, candidate = next(iter(finding_work.queue_records([draft()]).items()))
    scope = {"related": [{"repository": "org/foreign"}] if related else []}
    claim = {
        "manifest_id": "abc",
        "job_id": 1,
        "candidate_key": key,
        "claim_token": "lease",
        "attempt": 1,
        "context": {"pr": asdict(pr), "installation_id": 42, "scope": scope},
        "candidate": candidate,
    }

    async def verified(provider, pr, finding, **kwargs):
        if related:
            kwargs["local_evidence"].append(
                RelatedContext(
                    "org/project", pr.head_sha, finding.path, "2: reserve()", kind="anchor", line=2
                )
            )
        return {
            "disposition": "confirmed",
            "reason": "Reserves twice",
            "sources": [
                {"repository": "org/project", "sha": pr.head_sha, "path": finding.path, "line": 2}
            ],
        }

    llm = MagicMock(
        complete=AsyncMock(
            side_effect=[
                '{"options":[{"title":"Protect reservations","reason":"Make the operation idempotent."}]}',
                '{"pick":1}',
            ]
        )
    )
    monkeypatch.setattr("mira.core.saved_finding_verifier.verify_saved_finding", verified)
    monkeypatch.setattr(finding_work, "allowed_consumers", lambda *_: {"org/foreign"})
    monkeypatch.setattr("mira.llm.create_llm", lambda _: llm)
    monkeypatch.setattr("mira.dashboard.models_config.llm_config_for", lambda purpose, base: base)
    monkeypatch.setattr("mira.ai.runtime.current", lambda: None)
    process = AsyncMock(wraps=finding_work.process_claim)
    monkeypatch.setattr(finding_work, "process_claim", process)
    await finding_work._consume_finding(store, MagicMock(), claim)
    assert ("describe" in process.await_args.kwargs) is related
    saved = store.finish_finding_verification.call_args.args[3]
    assert saved["disposition"] == "confirmed"
    assert "reserve()" not in str(saved)
    if related:
        assert saved["public_brief"]["text"]["title"] == "Protect reservations"
        assert saved["public_brief_status"] == "matched"
    else:
        llm.complete.assert_not_awaited()
        assert "public_brief" not in saved
