"""Production queue limits apply to admission, never to diff coverage."""

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import replace

from mira.ai.store import AIStore
from tests import test_review_admission as admission
from tests.test_finding_queue import admission as finding

version_db = admission.version_db


async def test_priority_changed_during_credential_wait_releases_and_requeues(
    version_db, tmp_path, monkeypatch
):
    from mira.ai.review_turns import ReviewTurns
    from mira.ai.runtime import AIRuntime
    from mira.config import LLMConfig
    from tests.test_ai_vault_flows import FakeProvider, chain, connection

    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    store = AIStore(version_db, tmp_path / "ai")
    cid, credential = connection(store)
    chain(store, cid, models=("primary", "fallback"))
    runtime = AIRuntime(store)
    turns = runtime._review_turns[credential] = ReviewTurns()
    waiting, archived = asyncio.Event(), asyncio.Event()
    calls = []

    @asynccontextmanager
    async def broker(connection, config, credential_id):
        async def infer(messages, **kwargs):
            calls.append((messages[0]["content"], config.model))
            return '{"ok":true}'

        waiting.set()
        async with store.session_lock(credential_id):
            yield FakeProvider(infer)

    runtime.broker.provider = broker
    past = runtime.provider(LLMConfig(ai_scenario="self_critique"))
    past.shared.update(
        worker=5, job_id="11", finding_verification=True, is_historical=archived.is_set
    )
    current = runtime.provider(LLMConfig(ai_scenario="security"))
    current.shared.update(worker=1, job_id="12")
    async with asyncio.timeout(6), asyncio.TaskGroup() as tasks, store.session_lock(credential):
        tasks.create_task(past.complete([{"role": "user", "content": "old"}]))
        await waiting.wait()
        tasks.create_task(current.complete([{"role": "user", "content": "live"}]))
        while not turns.foreground:
            await asyncio.sleep(0.01)
        archived.set()

    assert calls == [("live", "primary"), ("old", "primary")]
    (old_run,) = store.runs("11")
    (step,) = old_run["steps"]
    assert step["priority"] == "background" and old_run["budget_lane"] == "history"
    assert store.rows("SELECT lane,tokens FROM mira_review_spend") == [("history", 3)]
    assert turns.owner is None and runtime.worker_connection_free(cid)

    # A force-push can make a historical claim the current SHA again.
    archived.clear()
    past.shared.update(background=True, job_id="13")
    await past.complete([{"role": "user", "content": "current again"}])
    (restored,) = store.runs("13")
    assert restored["steps"][0]["priority"] == "technical"
    assert restored.get("budget_lane") != "history"


async def test_current_first_keeps_spare_slot_for_live_work_and_wakes_all_history(monkeypatch):
    import pytest

    from mira.ai.inference_slots import AccountBusy
    from mira.ai.review_turns import ReviewTurns

    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    turns = ReviewTurns(capacity=2)
    started = asyncio.Queue()
    release = asyncio.Event()

    async def history(pr):
        async with turns.acquire(pr, background=True) as slot:
            started.put_nowait(slot)
            await release.wait()

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        async with turns.acquire("current", background=False, phase="review"):
            with pytest.raises(AccountBusy):
                async with turns.acquire("probe", background=True, wait=False):
                    pytest.fail("A history probe bypassed active current work")
            tasks.create_task(history("old-1"))
            tasks.create_task(history("old-2"))
            await asyncio.sleep(0)
            assert started.empty()
            async with turns.acquire("current", background=False, phase="security", wait=False):
                assert started.empty()
        assert {await started.get(), await started.get()} == {1, 2}
        release.set()
    assert not turns._admission and not turns._users and not turns._queued
    assert turns.owner is None and not turns.background


async def test_busy_session_does_not_hold_a_batch_archived_before_admission(
    version_db, tmp_path, monkeypatch
):
    import pytest

    from mira.ai.review_turns import ReviewTurns
    from mira.ai.runtime import AIRuntime
    from mira.config import LLMConfig
    from mira.core.batch_checkpoints import BatchCheckpoints
    from mira.exceptions import ReviewBatchHandoff
    from tests.test_ai_vault_flows import chain, connection

    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    store = AIStore(version_db, tmp_path / "ai")
    cid, credential = connection(store)
    chain(store, cid, models=("primary",))
    runtime = AIRuntime(store)
    turns = runtime._review_turns[credential] = ReviewTurns()
    archived = asyncio.Event()
    llm = runtime.provider(LLMConfig())
    llm.shared.update(job_id="11", is_historical=archived.is_set)
    cache = BatchCheckpoints(
        store,
        "old:",
        "",
        "",
        {},
        {},
        handoff_requested=archived.is_set,
        continuation=(11, 0, 1),
    )
    async with asyncio.timeout(3), turns.acquire("live", background=False):
        with pytest.raises(ReviewBatchHandoff):
            async with cache.batch():
                archived.set()
                await llm.complete([])
        assert not turns._users and not turns.background
    assert store.load_review_checkpoints("old:", job_id=11)


async def test_superseded_tickets_release_the_session_before_checkpoint_handoff(
    version_db, tmp_path, monkeypatch, sample_file_diff
):
    from mira.ai.credentials import ManagedCodex
    from mira.ai.review_turns import ReviewTurns
    from mira.ai.runtime import AIRuntime
    from mira.config import LLMConfig
    from mira.core.batch_checkpoints import BatchCheckpoints
    from mira.core.passes import _security_scan_once, dependency_review_pass
    from mira.exceptions import CoverageStage, ReviewBatchHandoff
    from tests.test_model_account_routing import connection, model_flow, ready_session

    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    db = version_db
    store = AIStore(db, tmp_path / "ai")
    db._ai_store = store
    cid = connection(store, "team")
    credential = ready_session(store, cid, "alpha")
    model_flow(store, cid)
    runtime = AIRuntime(store)
    turns = runtime._review_turns[credential] = ReviewTurns()
    calls = []

    async def infer(client, prompt):
        calls.append((client.effective_model, prompt))
        return '{"ok":true}'

    monkeypatch.setattr(ManagedCodex, "_run_codex_once", infer)
    assert admission.enqueue(db)
    old = db.claim_next_review_job()
    cache = BatchCheckpoints(
        store,
        "test:",
        "",
        "",
        {},
        {},
        handoff_requested=lambda: db.history_should_yield(old.id),
        continuation=(old.id, 0, old.attempts),
    )
    key = cache.key("review", [], continuation=True)

    async def request(job, phase, *, agentic=False):
        llm = runtime.provider(LLMConfig(ai_scenario=phase))
        llm.shared.update(
            worker=1 if job == old else 2,
            job_id=str(job.id),
            pr_key="acme/repo#5",
            is_historical=lambda: not db.review_publication_allowed(job.id),
        )
        if phase == "security" and job == old:
            return await _security_scan_once(
                llm, llm, [sample_file_diff], "PR", executor=object() if agentic else None
            )
        if phase == "dependencies":
            return await dependency_review_pass(llm, [sample_file_diff], indexing_llm=llm)
        return await llm.complete([{"role": "user", "content": job.head_sha}])

    async def pending(phase, *, agentic=False):
        async with cache.batch():
            return await request(old, phase, agentic=agentic)

    tasks = []
    try:
        async with asyncio.timeout(6):
            # A sibling has already inferred, but has not persisted its result.
            async with cache.batch():
                async with turns.acquire("busy", background=False):
                    for phase in ("review", "security", "dependencies"):
                        tasks.append(asyncio.create_task(pending(phase)))
                    tasks.append(asyncio.create_task(pending("security", agentic=True)))
                    while sum(turns._users.values()) != 3 or len(turns._queued) != 3:
                        await asyncio.sleep(0.01)
                    new = replace(admission.PR, head_sha=admission.HEAD_B)
                    assert admission.enqueue(db, new, when=101)
                    current = db.claim_next_review_job()
                    live = asyncio.create_task(request(current, "security"))
                    tasks.append(live)
                    while sum(turns._users.values()) != 4:
                        await asyncio.sleep(0.01)
                assert await live == '{"ok":true}'
                assert (
                    len(calls) == 1 and calls[0][0] == "astra" and admission.HEAD_B in calls[0][1]
                )
                assert all(not task.done() for task in tasks[:-1])
                assert runtime.available_coverage_stages() & CoverageStage.SECURITY
                assert await cache.save(key, {"comments": []})
            results = await asyncio.gather(*tasks[:-1], return_exceptions=True)
            assert all(isinstance(result, ReviewBatchHandoff) for result in results)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.audit_writer.close()

    saved = store.load_review_checkpoints("test:", job_id=old.id)
    assert saved[key] == {"comments": []}
    assert [row for key, row in saved.items() if ":handoff:" in key] == [{"segment": 1}]
    assert not turns._admission and not turns.foreground and not turns.background
    assert turns.owner is None and runtime.worker_connection_free(cid)
    assert not runtime.account_router.demand
    old_runs = store.runs(str(old.id))
    assert len(old_runs) == 4
    for run in old_runs:
        assert run["status"] == "cancelled"
        assert all("session_acquired_at" not in step and not step["usage"] for step in run["steps"])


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


async def test_only_identical_pinned_evidence_reuses_a_verified_local_grade(tmp_path, monkeypatch):
    import json

    from tests.test_saved_finding_verifier import ANCHOR, OWN, decision, pull, save_objects
    from tests.test_verification_reuse import LINE, run
    from tests.test_verified_finding_cache import FILES, SCOPE, checkpoint_store, model

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    store = checkpoint_store()
    calls = []
    answer = json.loads(
        decision("proven", "supports", "Publication lacks a guard.", [(OWN, ANCHOR, 2, LINE)])
    )
    answer["verdicts"][0]["basis"] = "local"

    async def check(char, blob, version=1, manual=False):
        files = {**FILES, "other.txt": char, ANCHOR: FILES[ANCHOR] + "\n" * 40 + blob}
        pr = pull(save_objects(tmp_path, OWN, files))
        llm = model(store, json.dumps(answer))
        llm.snapshot["self_critique"]["version"] = version
        llm.shared["force_full_review"] = manual
        result = await run(pr, llm, SCOPE)
        calls.extend([char] * llm.complete_with_tools.await_count)
        return result, pr.head_sha

    first, first_sha = await check("a", "# 123")
    second, second_sha = await check("b", "# 123")
    assert first["disposition"] == second["disposition"] == "confirmed"
    assert second["reachability"]["effect"]["sha"] == second_sha
    assert second["sources"][0]["sha"] == second_sha
    assert second["reused_from_sha"] == first_sha
    await check("c", "# 321")
    await check("d", "# 321", version=2)
    await check("e", "# 321", version=2, manual=True)
    await check("f", "# 321", version=2, manual=True)
    assert calls == list("acdef")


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


def test_capacity_sample_uses_one_read_only_transaction(version_db, tmp_path, monkeypatch):
    from unittest.mock import Mock

    from mira.ai.adaptive_capacity import _signals
    from mira.db import postgres
    from tests.test_ai_vault_flows import chain, connection

    store = AIStore(version_db, tmp_path / "private")
    cid, credential = connection(store, "codex-cli")
    chain(store, cid, models=("primary", "secondary"))
    monkeypatch.setattr("mira.ai.adaptive_capacity._resources_available", lambda: True)
    connect = Mock(wraps=postgres.connect)
    monkeypatch.setattr(postgres, "connect", connect)
    observed = []
    original = AIStore.assignments

    def check(reader):
        if version_db._backend == "postgres":
            observed.append(reader.rows("SHOW transaction_read_only")[0][0])
        return original(reader)

    monkeypatch.setattr(AIStore, "assignments", check)
    assert _signals(store) == (0, None, True)
    if version_db._backend == "postgres":
        assert observed == ["on"]
        assert connect.call_count == 1
        assert store.rows("SHOW transaction_read_only") == [("off",)]
        assert connect.call_count == 2
        store.execute("DELETE FROM ai_credential_routing WHERE credential_id=?", (credential,))
        backfill = Mock(side_effect=AssertionError("Sampling cannot trigger a vault read"))
        monkeypatch.setattr("mira.ai.store.Vault.backfill_routing", backfill)
        assert _signals(store) == (0, None, True)
        backfill.assert_not_called()
    else:
        connect.assert_not_called()
