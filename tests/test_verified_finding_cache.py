"""A new commit requires newly collected evidence even on a verification cache hit."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mira.config import LLMConfig
from mira.core.saved_finding_verifier import FindingCitationMismatch
from tests.test_saved_finding_verifier import (
    ANCHOR,
    CALLER,
    OWN,
    TEST,
    decision,
    pull,
    save_objects,
)
from tests.test_verification_reuse import LINE, Checkpoints, managed, run

GUARD = "if validate(invoice):"
FILES = {
    ANCHOR: f"def dispatch_invoice(invoice):\n    {LINE}\n",
    CALLER: f"from src.ledger import dispatch_invoice\n{GUARD}\n    dispatch_invoice(invoice)\n",
    TEST: "def test_invoice():\n    assert dispatch_invoice(validated_invoice)\n",
}
SCOPE = {"changed_paths": {ANCHOR: None}, "evidence_policy": "current"}
ANSWER = decision(cites=[(OWN, CALLER, 2, GUARD)])


def model(store, *answers, **shared):
    llm = managed(store, *answers)
    llm.config = LLMConfig()
    llm.snapshot["self_critique"]["nodes"][0].update(
        connection_id="primary", reasoning_effort="high"
    )
    success = {
        "connection_id": "primary",
        "configured_connection_id": "primary",
        "model": "primary",
        "credential_id": "id",
        "result": "success",
        "configured_effort": "high",
        "reasoning_effort": "high",
    }
    shared.setdefault("audit_trace", SimpleNamespace(runs={"r": {"steps": [success]}}))
    llm.shared.update(
        force_full_review=False,
        verification_installation_id=7,
        review_strategy="v4",
        verification_attempt=1,
        verification_conflict=False,
        **shared,
    )
    return llm


def checkpoint_store():
    store = Checkpoints()
    store.connections = MagicMock(
        return_value=[
            {"id": "primary", "active_credential": "id", "provider": "codex-cli", "enabled": True}
        ]
    )
    store.routing_credentials_for = MagicMock(
        return_value={"primary": [{"id": "id", "account_key": "a", "auth_mode": "session"}]}
    )
    return store


@pytest.fixture
def verify_pair(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    store = checkpoint_store()
    first = pull(save_objects(tmp_path, OWN, FILES))
    second = pull(save_objects(tmp_path, OWN, {**FILES, "unrelated.txt": "unrelated"}))
    return store, first, second


async def test_rechecks_consumer_and_test_before_rebinding_a_verified_grade(verify_pair):
    store, first, second = verify_pair
    before = await run(first, model(store, ANSWER), SCOPE)
    assert before["disposition"] == "rejected"
    assert before["verification_cache"] == "miss"
    assert GUARD not in json.dumps(store.records)
    retry = model(store, job_id="new", verification_manifest_id="new")
    after = await run(second, retry, SCOPE)
    retry.complete_with_tools.assert_not_called()
    assert after["reused_from_sha"] == first.head_sha
    assert after["verification_cache"] == "hit"
    assert after["disposition"] == "rejected"
    assert {
        ref["sha"] for ref in after["sources"] + after["inspected_sources"] + after["highlights"]
    } == {second.head_sha}
    assert {ref["path"] for ref in after["inspected_sources"]} >= set(FILES)


@pytest.mark.parametrize(
    "change",
    [
        "consumer",
        "test",
        "new_test",
        "model",
        "config",
        "policy",
        "account",
        "install",
        "manual",
        "conflict",
        "missing",
        "changed_scope",
        "base",
        "corrupt",
        "unavailable",
        "missing_flow",
        "pool",
        "prompt",
        "missing_install",
        "missing_policy",
    ],
)
async def test_rechecks_any_changed_or_unavailable_verification_input(
    verify_pair, tmp_path, change, monkeypatch
):
    store, first, second = verify_pair
    await run(first, model(store, ANSWER), SCOPE)
    retry = model(store, ANSWER, job_id="new", verification_manifest_id="new")
    scope = dict(SCOPE)
    if change in {"consumer", "test", "new_test"}:
        path = {"consumer": CALLER, "test": TEST, "new_test": "tests/test_other.py"}[change]
        # An edit outside the excerpt must invalidate the entire object.
        second = pull(
            save_objects(
                tmp_path,
                OWN,
                {**FILES, path: FILES.get(path, FILES[TEST]) + "\n" * 40 + "# changed\n"},
            )
        )
    elif change == "model":
        retry.snapshot["self_critique"]["nodes"][0]["model"] = "different"
    elif change == "config":
        retry.config.reasoning_effort = "high"
    elif change == "policy":
        retry.shared["verification_policy"] = ["v2", 1, 2]
    elif change == "account":
        store.connections.return_value[0]["active_credential"] = "new"
    elif change == "install":
        retry.shared["verification_installation_id"] = 8
    elif change == "pool":
        store.routing_credentials_for.return_value["primary"][0]["account_key"] = "different"
    elif change == "prompt":
        monkeypatch.setattr("mira.core.passes.GUIDANCE", "A revised proof policy.")
    elif change == "missing_install":
        retry.shared.pop("verification_installation_id")
    elif change == "missing_policy":
        retry.shared.pop("verification_policy")
    elif change == "manual":
        retry.shared["force_full_review"] = True
    elif change == "conflict":
        retry.shared["verification_conflict"] = True
    elif change == "missing":
        scope["missing_consumer_evidence"] = True
    elif change == "changed_scope":
        scope["exclude_patterns"] = ["new/**"]
    elif change == "base":
        second = replace(second, base_sha="b" * 40)
    elif change == "corrupt":
        key = next(k for k in store.records if k.startswith("verified-finding-"))
        store.records[key] = '{"grade": {"reason": "invented"}}'
    elif change == "unavailable":
        store.get_review_checkpoint = MagicMock(side_effect=RuntimeError("private error"))
    elif change == "missing_flow":
        retry.snapshot.clear()
    result = await run(second, retry, scope)
    retry.complete_with_tools.assert_awaited_once()
    assert "reused_from_sha" not in result
    assert result["disposition"] == "rejected"
    assert result["sources"][0]["sha"] == second.head_sha


@pytest.mark.parametrize("kind", ["bad_quote", "inconclusive", "fallback", "sha_in_prose"])
async def test_no_cross_sha_entry_for_nonreusable_result(verify_pair, kind):
    store, first, second = verify_pair
    if kind == "bad_quote":
        with pytest.raises(FindingCitationMismatch):
            await run(first, model(store, decision(cites=[(OWN, CALLER, 2, "invented")])), SCOPE)
    elif kind == "inconclusive":
        pending = decision("plausible", "missing_context", "What is the external rule?")
        result = await run(first, model(store, *([pending] * 8)), SCOPE)
        assert result["disposition"] == "inconclusive"
    elif kind == "fallback":
        await run(first, model(store, ANSWER, fallback=True), SCOPE)
    else:
        await run(
            first,
            model(
                store,
                decision(
                    reason=f"Guard in {first.head_sha[:7].upper()}", cites=[(OWN, CALLER, 2, GUARD)]
                ),
            ),
            SCOPE,
        )
    assert not any(k.startswith("verified-finding-") for k in store.records)
    retry = model(store, ANSWER)
    await run(second, retry, SCOPE)
    retry.complete_with_tools.assert_awaited_once()


async def test_pair_declines_reused_work_and_never_stores_a_joint_prompt(verify_pair):
    from unittest.mock import AsyncMock

    from mira.core.finding_batch import FindingPair

    store, first, second = verify_pair
    pair = MagicMock(spec=FindingPair)
    pair.grade = AsyncMock(return_value={0: json.loads(ANSWER)["verdicts"][0]})
    pair.receipt.return_value = {"peer": "other"}
    await run(first, model(store, verification_batch=pair), SCOPE)
    pair.grade.assert_awaited_once()
    assert not any(k.startswith("verified-finding-") for k in store.records)
    await run(second, model(store, ANSWER), SCOPE)
    pair.reset_mock()
    hit = await run(first, model(store, verification_batch=pair), SCOPE)
    assert hit["reused_from_sha"] == second.head_sha
    pair.grade.assert_not_called()
    pair.decline.assert_called_once()


async def test_a_discussion_always_gets_a_fresh_decision(verify_pair):
    from mira.core.saved_finding_verifier import verify_saved_finding
    from mira.providers.github import GitHubProvider
    from tests.test_saved_finding_verifier import candidate

    store, first, second = verify_pair
    await run(first, model(store, ANSWER), SCOPE)
    llm = model(store, ANSWER)
    thread = {
        "pr_number": 1,
        "same_revision": False,
        "closure": "resolved",
        "outdated": True,
        "claim": "Guard missing",
        "impact": "Publication",
        "reply": "Use validator",
        "thread_id": "t",
        "comment_id": 2,
        "original_head": first.head_sha,
        "digest": "h",
    }
    result = await verify_saved_finding(
        GitHubProvider("local-fixture"),
        second,
        candidate(),
        llm=llm,
        indexing_llm=llm,
        scope=SCOPE,
        thread_history=[thread],
    )
    assert "reused_from_sha" not in result
    llm.complete_with_tools.assert_awaited_once()


@pytest.mark.parametrize("changed", ["effort", "model", "account"])
async def test_adaptive_effort_change_cannot_seed_cache(verify_pair, changed):
    store, first, second = verify_pair
    model_step = {
        "connection_id": "primary",
        "configured_connection_id": "primary",
        "model": "primary",
        "credential_id": "id",
        "result": "success",
        "configured_effort": "high",
        "reasoning_effort": "high",
    }
    model_step[
        {"effort": "reasoning_effort", "model": "model", "account": "credential_id"}[changed]
    ] = "unexpected"
    trace = SimpleNamespace(runs={"r": {"steps": [model_step]}})
    await run(first, model(store, ANSWER, audit_trace=trace), SCOPE)
    assert not any(k.startswith("verified-finding-") for k in store.records)


def test_projected_cache_provenance_is_cleared_during_a_recheck():
    from mira.core.finding_delivery import project_finding_verification
    from tests.test_finding_delivery import sample

    manifest, detail, _ = sample(["rejected"])
    verdict = detail["items"][0]["verdict"]
    verdict.update(verification_cache="hit", reused_from_sha="1" * 40)
    projected, _ = project_finding_verification(manifest, detail)
    row = projected["finding_verification"]["verdicts"][0]
    assert row["verification_cache"] == "hit" and row["reused_from_sha"] == "1" * 40
    verdict.pop("verification_cache")
    verdict.pop("reused_from_sha")
    refreshed, _ = project_finding_verification(projected, detail)
    row = refreshed["finding_verification"]["verdicts"][0]
    assert "verification_cache" not in row and "reused_from_sha" not in row


async def test_postcheck_can_overrule_a_grounded_coverage_grade(verify_pair):
    from mira.core.saved_finding_verifier import verify_saved_finding
    from mira.providers.github import GitHubProvider
    from tests.test_saved_finding_verifier import candidate

    store, first, _ = verify_pair
    answer = json.loads(
        decision("proven", "supports", "No assertion covers dispatch.", [(OWN, ANCHOR, 2, LINE)])
    )
    answer["verdicts"][0]["basis"] = "local"
    llm = model(store, json.dumps(answer))
    result = await verify_saved_finding(
        GitHubProvider("local-fixture"),
        first,
        replace(candidate(), title="Coverage gap"),
        llm=llm,
        indexing_llm=llm,
        scope=SCOPE,
    )
    assert result["disposition"] == "inconclusive"
    assert not any(k.startswith("verified-finding-") for k in store.records)
