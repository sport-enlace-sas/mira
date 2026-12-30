"""Adaptive investigations still require pinned, newly visible evidence."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.core import saved_finding_verifier as verifier
from mira.core.behavior_evidence import BehaviorEvidence
from mira.core.finding_source_units import SourceUnit, Span
from tests.test_saved_finding_verifier import ANCHOR, OWN, candidate, decision, pull, save_objects
from tests.test_verification_reuse import LINE, Checkpoints, managed, response, run


class ReplayStore(Checkpoints):
    def load_review_checkpoints(self, prefix):
        return {k: self.get_review_checkpoint(k) for k in self.records if k.startswith(prefix)}


@pytest.fixture
def dynamic(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "1")
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("count", [9, 24, 25])
async def test_direct_evidence_extends_only_to_the_hard_stop(dynamic, monkeypatch, count):
    behavior = BehaviorEvidence(ANCHOR, ["dispatch_invoice"], False, False, {}, set(), [])
    for i in range(count):
        unit = SourceUnit(
            OWN, "b" * 40, f"caller{i:02d}.py", ["x" * 30000], Span("function", "submit", 1, 1)
        )
        behavior.units[unit.key] = unit

    # An enclosing function can overlap a nested one. Even at the limit, the
    # same lines must not demand a second page or invalidate a complete read.
    if count == 24:
        overlap = SourceUnit(OWN, unit.sha, unit.path, unit.lines, Span("function", "outer", 1, 1))
        behavior.units[overlap.key] = overlap

    def accepted(*args, **kwargs):
        return {"disposition": "accepted", "reason": "supported", "carry": [], "sources": []}

    grade = AsyncMock(side_effect=accepted)
    monkeypatch.setattr(verifier, "_grade", grade)
    result, receipts, limited = await verifier._follow_up(
        None,
        None,
        [(None, SimpleNamespace(repository=OWN), None)],
        candidate(),
        accepted(),
        "",
        [],
        [],
        None,
        recovery=SimpleNamespace(),
        behavior=behavior,
    )
    assert grade.await_count == min(24, count)
    assert sum(r["complete"] for r in receipts) == grade.await_count + int(count == 24)
    assert behavior.summary(OWN, receipts)["complete"] == (count <= 24)
    assert limited == (count > 24)
    if limited:
        assert result["disposition"] == "pending" and result["budget_stop"] == "pages"
    else:
        assert result["disposition"] == "accepted"


@pytest.mark.parametrize("count", [7, 13])
async def test_pinned_lookups_extend_with_progress_and_replay_the_same_bound(dynamic, count):
    files = {ANCHOR: f"def dispatch_invoice(invoice):\n    {LINE}"}
    replies = []
    previous = (OWN, ANCHOR, 2, LINE)
    for i in range(count):
        path = f"rules/section{i}.md"
        files[path] = f"PolicySection{i} is required before invoice approval."
        replies.append(
            decision(
                "plausible",
                "missing_context",
                f"Is PolicySection{i} required by {path}:1?",
                cites=[previous],
            )
        )
        previous = (OWN, path, 1, files[path])
    replies.append(response(*previous[1:]))
    pr = pull(save_objects(dynamic, OWN, files))
    store = ReplayStore()
    first = managed(store, *replies)
    first.shared["verification_attempt"] = 1
    progress = first.shared["verification_progress"] = {}
    result = await run(pr, first)
    assert first.complete_with_tools.await_count == 1 + min(count, 12)
    assert progress["followup_pages"] == progress["source_lookups"] == min(count, 12)
    assert progress["page_limit"] >= progress["followup_pages"]
    assert progress["lookup_limit"] == min(12, count + 1)
    if count <= 12:
        assert result["disposition"] == "rejected"
        assert result["sources"] == [
            {"repository": OWN, "sha": pr.head_sha, "path": path, "line": 1}
        ]
    else:
        assert result["disposition"] == "inconclusive" and result["budget_stop"] == "lookups"
    replay = managed(store)
    replay.shared["verification_attempt"] = 2
    again = await run(pr, replay)
    replay.complete_with_tools.assert_not_called()
    assert again["citation_recovery"]["reused_pages"] == first.complete_with_tools.await_count
    assert again.get("budget_stop") == result.get("budget_stop")
    assert again["disposition"] == result["disposition"]


async def test_unique_literal_fragment_repairs_only_the_line(dynamic):
    pr = pull(save_objects(dynamic, OWN, {ANCHOR: f"def dispatch_invoice(invoice):\n    {LINE}"}))
    model = managed(Checkpoints(), response(ANCHOR, 91, "publish(invoice)", basis="local"))
    result = await run(pr, model)
    assert model.complete_with_tools.await_count == 1
    assert result["sources"] == [{"repository": OWN, "sha": pr.head_sha, "path": ANCHOR, "line": 2}]
    assert result["citation_recovery"]["relocated_lines"] == 1


async def test_literal_matching_both_a_full_and_partial_line_is_ambiguous(dynamic):
    source = (
        f"def dispatch_invoice(invoice):\n    if invoice:\n        {LINE}\n    {LINE} or retry()"
    )
    pr = pull(save_objects(dynamic, OWN, {ANCHOR: source}))
    model = managed(Checkpoints(), response(ANCHOR, 91, LINE, basis="local"))
    with pytest.raises(verifier.FindingCitationMismatch):
        await run(pr, model)


async def test_never_relocate_a_fragment_inside_a_different_identifier(dynamic):
    source = "def dispatch_invoice(invoice):\n    return unpublish(invoice)"
    pr = pull(save_objects(dynamic, OWN, {ANCHOR: source}))
    model = managed(Checkpoints(), response(ANCHOR, 91, "publish(invoice)", basis="local"))
    with pytest.raises(verifier.FindingCitationMismatch):
        await run(pr, model)


@pytest.mark.parametrize("present", [False, True])
async def test_empty_or_repeated_search_never_opens_another_window(dynamic, present):
    path = "rules/entry.md"
    files = {ANCHOR: f"def dispatch_invoice(invoice):\n    {LINE}"}
    if present:
        files[path] = "The customer selects the invoice currency."
    question = decision(
        "plausible",
        "missing_context",
        f"Is approval required by {path}:1?",
        cites=[(OWN, ANCHOR, 2, LINE)],
    )
    pr = pull(save_objects(dynamic, OWN, files))
    model = managed(ReplayStore(), question, question)
    progress = model.shared["verification_progress"] = {}
    result = await run(pr, model)
    assert result["disposition"] == "inconclusive" and "budget_stop" not in result
    assert model.complete_with_tools.await_count == 1 + int(present)
    assert progress["source_lookups"] == 1
    assert progress["followup_pages"] == int(present)
    assert (progress["page_limit"], progress["lookup_limit"]) == (5, 4)
