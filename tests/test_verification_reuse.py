"""Resume a failed finding check without accepting unverified source citations."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.ai.runtime import FlowProvider
from mira.core.saved_finding_verifier import FindingCitationMismatch, verify_saved_finding
from mira.providers.github import GitHubProvider
from tests.test_saved_finding_verifier import ANCHOR, OWN, candidate, decision, pull, save_objects

RULE = "InvoiceSignature is required before submission."
CONTRACT = "rules/invoice.md"
LINE = "return publish(invoice)"


class Checkpoints:
    def __init__(self):
        self.records = {}

    def save_review_checkpoint(self, key, outcome, *, retain_for_job=None):
        self.records.setdefault(key, json.dumps(outcome))

    def get_review_checkpoint(self, key, *, job_id=None):
        return json.loads(self.records[key]) if key in self.records else None


def managed(store, *responses):
    llm = MagicMock(spec=FlowProvider)
    llm.scenario = "self_critique"
    llm.snapshot = {"self_critique": {"version": 2, "nodes": [{"model": "primary"}]}}
    llm.shared = {
        "job_id": "47",
        "finding_verification": True,
        "verification_policy": ["rules-v1", 1, 2],
        "verification_candidate_key": "candidate",
        "verification_manifest_id": "manifest",
    }
    llm.runtime = SimpleNamespace(store=store)
    llm.for_scenario.return_value = llm
    llm.complete_with_tools = AsyncMock(side_effect=responses)
    return llm


@pytest.fixture
def pinned(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    files = {ANCHOR: f"def dispatch_invoice(invoice):\n    {LINE}", CONTRACT: RULE}
    return pull(save_objects(tmp_path, OWN, files))


async def run(pr, model, scope=None):
    return await verify_saved_finding(
        GitHubProvider("local-fixture"),
        pr,
        candidate(),
        llm=model,
        indexing_llm=model,
        scope=scope or {},
    )


def response(path, line, quote, *, basis="public_contract"):
    answer = json.loads(decision(cites=[(OWN, path, line, quote)]))
    answer["verdicts"][0]["basis"] = basis
    return json.dumps(answer)


async def interrupted(pr):
    store = Checkpoints()
    question = decision(
        "plausible",
        "missing_context",
        f"Is InvoiceSignature required by {CONTRACT}:1?",
        cites=[(OWN, ANCHOR, 2, LINE)],
    )
    invalid = response(CONTRACT, 1, "fabricated contract")
    first = managed(store, question, invalid)
    with pytest.raises(FindingCitationMismatch):
        await run(pr, first)
    assert first.complete_with_tools.await_count == 2
    return store


async def test_repair_replays_only_the_failed_page_and_rechecks_exact_sources(pinned):
    store = await interrupted(pinned)
    saved = json.dumps(store.records)
    assert LINE not in saved and RULE not in saved and "fabricated contract" not in saved
    retry = managed(store, response(CONTRACT, 1, RULE))
    result = await run(pinned, retry)
    assert result["disposition"] == "rejected"
    assert result["sources"][0]["path"] == CONTRACT
    assert result["sources"][0]["sha"] == pinned.head_sha
    assert retry.complete_with_tools.await_count == 1
    prompt = retry.complete_with_tools.await_args.kwargs["messages"][0]["content"]
    assert "citation" in prompt and "previous" in prompt and f"1: {RULE}" in prompt
    assert "fabricated contract" not in prompt
    assert result["citation_recovery"] == {
        "reused_pages": 1,
        "repair_pages": 1,
        "relocated_lines": 0,
    }
    # A second incorrect model response still cannot produce a decision.
    with pytest.raises(FindingCitationMismatch):
        await run(pinned, managed(store, response(CONTRACT, 1, "still invented")))


@pytest.mark.parametrize(
    "changed", ["policy", "job", "candidate", "manifest", "base", "head", "model", "scope"]
)
async def test_repair_is_scoped_to_this_claim_and_policy(pinned, tmp_path, changed):
    store = await interrupted(pinned)
    assert store.records
    model = managed(store, response(ANCHOR, 2, LINE, basis="local"))
    scope = {}
    if changed == "base":
        pinned = replace(pinned, base_sha="b" * 40)
    elif changed == "head":
        files = {
            ANCHOR: f"def dispatch_invoice(invoice):\n    {LINE}",
            CONTRACT: RULE,
            "other.md": "x",
        }
        pinned = replace(pinned, head_sha=save_objects(tmp_path, OWN, files))
    elif changed == "model":
        model.snapshot["self_critique"]["nodes"][0]["model"] = "replacement"
    elif changed == "scope":
        scope["exclude_patterns"] = ["unrelated/**"]
    else:
        key = {
            "job": "job_id",
            "candidate": "verification_candidate_key",
            "manifest": "verification_manifest_id",
            "policy": "verification_policy",
        }[changed]
        model.shared[key] = "changed"
    result = await run(pinned, model, scope)
    prompt = model.complete_with_tools.await_args.kwargs["messages"][0]["content"]
    assert RULE not in prompt and "citation_recovery" not in result
    assert result["sources"][0]["sha"] == pinned.head_sha


async def test_wrong_line_on_a_unique_quote_is_repaired_without_an_extra_call(pinned):
    model = managed(Checkpoints(), response(ANCHOR, 17, LINE, basis="local"))
    result = await run(pinned, model)
    assert result["sources"] == [
        {"repository": OWN, "sha": pinned.head_sha, "path": ANCHOR, "line": 2}
    ]
    assert result["citation_recovery"]["relocated_lines"] == 1
    assert model.complete_with_tools.await_count == 1


@pytest.mark.parametrize("change", ["invented", "ambiguous", "wrong_sha", "wrong_repo", "disabled"])
async def test_never_guesses_a_quote_or_changes_its_authority(
    pinned, monkeypatch, tmp_path, change
):
    if change == "ambiguous":
        source = f"def dispatch_invoice(invoice):\n    if invoice:\n        {LINE}\n    {LINE}"
        pinned = pull(save_objects(tmp_path, OWN, {ANCHOR: source}))
    if change == "disabled":
        monkeypatch.delenv("MIRA_VERIFY_FAST")
    bad = json.loads(response(ANCHOR, 17, LINE, basis="local"))
    cite = bad["verdicts"][0]["citations"][0]
    if change == "invented":
        cite["quote"] = "invented text"
    elif change == "wrong_sha":
        cite["sha"] = "b" * 40
    elif change == "wrong_repo":
        cite["repository"] = "other/billing"
    store = Checkpoints()
    with pytest.raises(FindingCitationMismatch):
        await run(pinned, managed(store, json.dumps(bad)))
    assert bool(store.records) == (change != "disabled")


async def test_first_pass_skips_database_reads_and_retry_survives_worker_restart(
    pinned, tmp_path, monkeypatch
):
    import sqlite3

    from mira.ai.store import AIStore

    conn = sqlite3.connect(tmp_path / "claims.db")
    try:
        db = SimpleNamespace(_backend="sqlite", _sqlite_conn=conn)
        first_store = AIStore(db, tmp_path / "private")
        first_store.execute("CREATE TABLE mira_review_jobs (id BIGINT, status TEXT)")
        reads = []
        monkeypatch.setattr(first_store, "get_review_checkpoint", lambda key: reads.append(key))
        first = managed(
            first_store,
            decision(
                "plausible", "missing_context", f"Is InvoiceSignature required by {CONTRACT}:1?"
            ),
            response(CONTRACT, 1, "fabricated contract"),
        )
        first.shared["verification_attempt"] = 1
        with pytest.raises(FindingCitationMismatch):
            await run(pinned, first)
        assert not reads
        # The first verified page survives an unexpected shutdown even before
        # the separate citation repair marker can be written.
        checkpoints = dict(
            first_store.rows("SELECT checkpoint_key,data FROM ai_review_checkpoints")
        )
        assert len(checkpoints) == 2
        marker = next(key for key in checkpoints if "retry" in json.loads(checkpoints[key]))
        saved = json.loads(checkpoints[marker])
        assert len(saved["pages"]) == 1
        for page, decision_record in saved["pages"].items():
            assert json.loads(checkpoints[f"{marker}:{page}"]) == decision_record
        assert f"{marker}:{saved['retry']}" not in checkpoints
        second = managed(AIStore(db, tmp_path / "private"), response(CONTRACT, 1, RULE))
        second.shared["verification_attempt"] = 2
        result = await run(pinned, second)
        assert second.complete_with_tools.await_count == 1
        assert result["citation_recovery"]["reused_pages"] == 1
    finally:
        conn.close()


async def test_progress_receipts_survive_a_citation_failure_and_count_reuse(pinned):
    store = Checkpoints()
    question = decision(
        "plausible",
        "missing_context",
        f"Is InvoiceSignature required by {CONTRACT}:1?",
        cites=[(OWN, ANCHOR, 2, LINE)],
    )
    first = managed(store, question, response(CONTRACT, 1, "fabricated contract"))
    progress = first.shared["verification_progress"] = {}
    with pytest.raises(FindingCitationMismatch):
        await run(pinned, first)
    assert progress["saved_pages"] == 1 and progress["failed_page"]
    assert progress["repair_checkpoint"] and LINE not in json.dumps(progress)
    retry = managed(store, response(CONTRACT, 1, RULE))
    replay = retry.shared["verification_progress"] = {}
    result = await run(pinned, retry)
    assert result["disposition"] == "rejected"
    assert replay["reused_pages"] == 1 and replay["saved_pages"] == 1
    assert progress["failed_page"] == replay["page_fingerprint"]


@pytest.mark.parametrize("failure", ["checkpoint_unavailable", "operation_timeout"])
async def test_dynamic_recovery_load_and_operation_failures_are_technical(
    pinned, monkeypatch, failure
):
    from mira.core import finding_work, review_limits

    monkeypatch.setattr(review_limits, "dynamic_scaling", lambda: True, raising=False)
    store = Checkpoints()
    model = managed(store, response(ANCHOR, 2, LINE, basis="local"))
    model.shared.update(verification_attempt=2, verification_progress={})
    if failure == "checkpoint_unavailable":
        store.load_review_checkpoints = MagicMock(side_effect=RuntimeError("private error"))
    else:
        monkeypatch.setattr(
            GitHubProvider, "_resolve_token", AsyncMock(side_effect=TimeoutError("private error"))
        )
    queue = MagicMock()
    claim = {
        "manifest_id": "m",
        "candidate_key": "k",
        "claim_token": "t",
        "attempt": 2,
        "progressive_since": finding_work.time.time(),
        "progressive_turn": 2,
        "recovery_used": True,
    }
    await finding_work.process_claim(queue, claim, lambda: run(pinned, model))
    verdict = queue.finish_finding_verification.call_args.args[3]
    assert verdict["technical_block"] == failure and not verdict["question"]
    assert "private error" not in str(verdict)
    model.complete_with_tools.assert_not_called()
    queue.retry_finding_verification.assert_not_called()


@pytest.mark.parametrize("limit", ["pages", "lookups"])
@pytest.mark.parametrize("resolved", [False, True])
async def test_dynamic_limits_defer_to_one_dependency_pass(pinned, monkeypatch, limit, resolved):
    from mira.core import review_limits
    from mira.core import saved_finding_verifier as verifier

    monkeypatch.setattr(review_limits, "dynamic_scaling", lambda: True, raising=False)
    monkeypatch.setattr(
        verifier,
        "_MAX_FOLLOW_UP_PAGES" if limit == "pages" else "_MAX_LOOKUP_QUESTIONS",
        0,
        raising=False,
    )
    pending = {
        "disposition": "pending",
        "basis": "local",
        "reason": "What is the external rule?",
        "carry": [],
        "sources": [],
    }
    monkeypatch.setattr(verifier, "_grade", AsyncMock(return_value=dict(pending)))

    async def final(*args, **kwargs):
        assert not args[4].get("budget_stop")
        return {**pending, "disposition": "discarded" if resolved else "pending"}, None

    dep = AsyncMock(side_effect=final)
    monkeypatch.setattr(verifier, "recheck_pending_dependency", dep)
    model = managed(Checkpoints())
    model.shared.update(verification_attempt=1, verification_progress={})
    result = await run(pinned, model)
    dep.assert_awaited_once()
    assert result.get("budget_stop") == (None if resolved else limit)
    assert result["disposition"] == ("rejected" if resolved else "inconclusive")
