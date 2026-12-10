"""GitHub's exact-SHA technical decision is independent of narrative delivery."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.ai.store import AIStore
from mira.config import MiraConfig
from mira.core.coverage_report import build_coverage_manifest
from mira.core.engine import ReviewEngine
from mira.core.review_reports import (
    analyze_pr_impact,
    build_compact_audit_report,
    narrative_status_lines,
    replace_narrative_section,
)
from mira.models import (
    BotThreadRecord,
    PRInfo,
    ReviewComment,
    ReviewResult,
    Severity,
    ThreadDecision,
    WalkthroughConfidenceScore,
    WalkthroughResult,
)
from mira.providers.formatting import format_comment_body

HEAD = "a" * 40
BASE = "b" * 40
CONSUMER = "c" * 40
PR = PRInfo(
    title="Change a contract",
    description="",
    base_branch="main",
    head_branch="fix",
    url="https://github.com/acme/api/pull/9",
    number=9,
    owner="acme",
    repo="api",
    head_sha=HEAD,
    base_sha=BASE,
)


def _render(*, payload=None, **options):
    manifest = build_coverage_manifest(
        PR, {"files": [{"path": "src/api.py", "status": "reviewed"}], **(payload or {})}
    )
    parameters = {
        "head_sha": HEAD,
        "marker_base_sha": BASE,
        "previous_sha": "",
        "walkthrough": WalkthroughResult(summary="Technical review finished."),
        "impact": analyze_pr_impact("", head_sha=HEAD),
        "decisions": [],
        "new_findings": [],
        "unverifiable_threads": [],
        "reviewed_files": 1,
        "total_comments": 0,
        "existing_issues": 0,
        "bot_name": "mira",
        "provider_used": "codex",
        "full_pr_revalidation": True,
        "coverage_manifest": manifest,
    }
    return build_compact_audit_report(**(parameters | options))


def _finding(title, line=4, severity=Severity.WARNING):
    return ReviewComment(
        path="src/api.py",
        line=line,
        end_line=None,
        severity=severity,
        category="bug",
        title=title,
        body="The caller receives a stale value.",
        confidence=0.94,
    )


def _verdict(title, line, disposition, reason, sources=()):
    return {
        "stage": "self_critique_verified" if disposition == "accepted" else "self_critique",
        "path": "src/api.py",
        "line": line,
        "title": title,
        "disposition": disposition,
        "reason": reason,
        "sources": list(sources),
    }


def test_clean_technical_confidence_survives_failed_deferred_narrative():
    original = _render(pending_narrative_diagram=True)
    after_failure = replace_narrative_section(
        original,
        HEAD,
        narrative_status_lines("", None, diagram_requested=True, retrying=False, failed=True),
        base_sha=BASE,
    )

    assert after_failure is not None and "**Narrative:** Failed" in after_failure
    for body in (original, after_failure):
        verdict = body.split("<!-- mira-narrative:start -->")[0]
        assert "**Technical approval confidence:** 5/5" in verdict
        assert "1 file reviewed" in verdict and "no open findings" in verdict.lower()


@pytest.mark.parametrize(
    ("payload", "options", "score", "reason"),
    [
        ({"verification_pending": True}, {}, 3, "verifier"),
        ({"inventory_complete": False}, {}, 3, "inventory"),
        (
            {"files": [{"path": "a", "status": "reviewed"}, {"path": "b", "status": "pending"}]},
            {},
            3,
            "pending",
        ),
        (
            {"related_context": [{"kind": "pending", "repository": "acme/consumer"}]},
            {},
            3,
            "consumer",
        ),
        ({}, {"security_failed": True}, 3, "security"),
        ({}, {"failed_chunks": 1, "total_chunks": 2}, 3, "1 of 2"),
        (
            {"files": [{"path": "a", "status": "failed"}]},
            {"failed_chunks": 1, "total_chunks": 1},
            1,
            "no files",
        ),
        ({"files": [{"path": "a", "status": "ignored", "reason": "generated"}]}, {}, 1, "no files"),
        (
            {},
            {"new_findings": [_finding("Unbounded write", severity=Severity.BLOCKER)]},
            2,
            "blocker",
        ),
    ],
)
def test_technical_score_explains_missing_evidence_and_blockers(payload, options, score, reason):
    body = _render(payload=payload, **options)
    score_section = body.split("### Affected surfaces")[0]
    assert f"**Technical approval confidence:** {score}/5" in score_section
    assert reason in score_section.lower()


def test_summary_distinguishes_new_open_pending_and_proven_rejections(monkeypatch):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example")
    source = {"repository": "acme/api", "sha": CONSUMER, "path": "hooks/use value.ts", "line": 19}
    prior = _finding("Cancellation still charges", 12, Severity.BLOCKER)
    prior_decision = ThreadDecision(
        "open",
        prior.path,
        prior.line,
        format_comment_body(prior),
        False,
        "still_present",
        "The cancellation path still records the charge.",
    )
    closed = ThreadDecision(
        "closed",
        "src/api.py",
        44,
        "**Retired finding**",
        False,
        "resolved_before_audit",
        "The thread was closed earlier.",
    )
    repeated_candidate = _verdict(
        "Unproven negative balance", 8, "pending", "Refund caller unavailable."
    )
    held = _finding("Unproven negative balance", 8)
    rows = [
        _verdict("Lost stale result", 4, "accepted", "The returned result is cached."),
        _verdict("Filtered before posting", 7, "accepted", "Outside the final diff."),
        repeated_candidate,
        repeated_candidate,
        _verdict(
            "Contract keeps listener",
            18,
            "discarded",
            "The caller unregisters during teardown.",
            [source],
        ),
        {
            "stage": "self_critique",
            "title": "Legacy draft without proof",
            "path": "src/api.py",
            "line": 25,
            "reason": "unsupported: no caller could be inspected",
        },
    ]
    body = _render(
        payload={"finding_verification": {"verdicts": rows}},
        decisions=[prior_decision],
        historical_resolved_threads=[closed],
        new_findings=[_finding("Lost stale result"), prior],
        unverified_findings=[held],
        total_comments=2,
        existing_issues=1,
        pending_narrative_diagram=True,
    )
    summary = body.split("<!-- mira-narrative:start -->")[0]
    assert "**Technical approval confidence:** 2/5" in summary and "blocker" in summary.lower()
    assert "**New findings:** 1" in summary and "**Open prior findings:** 1" in summary
    assert "**Pending evidence:** 2" in summary and "**Discarded with evidence:** 1" in summary
    assert "Lost stale result" in summary and "Cancellation still charges" in summary
    assert "The cancellation path still records the charge" in summary
    assert "Unproven negative balance" in summary and "Refund caller unavailable" in summary
    assert (
        "Contract keeps listener" in summary and "The caller unregisters during teardown" in summary
    )
    assert f"https://github.com/acme/api/blob/{CONSUMER}/hooks/use%20value.ts#L19" in summary
    assert (
        "Legacy draft without proof" in summary
        and "https://mira.example/advisory-jobs/coverage/" in summary
    )
    assert "Retired finding" not in summary and "Filtered before posting" not in summary


def test_full_small_candidate_list_and_budgeted_large_list(monkeypatch):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example")
    rows = [
        _verdict(
            f"Check consumer {i}", i + 1, "pending", "Awaiting integration evidence " + "ñ" * 140
        )
        for i in range(950)
    ]
    small = _render(payload={"finding_verification": {"verdicts": rows[:9]}})
    assert "Check consumer 8" in small and "**Pending evidence:** 9" in small
    large = _render(
        payload={"finding_verification": {"verdicts": rows}}, pending_narrative_diagram=True
    )
    assert "**Pending evidence:** 950" in large
    assert "https://mira.example/advisory-jobs/coverage/" in large
    assert len(large.encode()) < 60_000
    assert replace_narrative_section(large, HEAD, ["x" * 5_500], base_sha=BASE) is not None


def test_synchronous_walkthrough_keeps_its_score_and_explains_it():
    walkthrough = WalkthroughResult(
        summary="A bounded migration.",
        confidence_score=WalkthroughConfidenceScore(
            score=2,
            label="Needs migration review",
            reason="The migration crosses a retention boundary.",
        ),
    )
    body = _render(walkthrough=walkthrough, coverage_manifest=None)
    assert "Needs migration review" in body and "confidence 2/5" in body
    assert "The migration crosses a retention boundary." in body


@pytest.mark.asyncio
async def test_persisted_decision_matches_github_after_anchor_and_thread_reconciliation(
    monkeypatch, tmp_path
):
    from mira.core import engine as engine_mod
    from mira.dashboard import api as dashboard
    from mira.dashboard.db import AppDatabase

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "index"))
    db = AppDatabase(str(tmp_path / "mira.db"))
    monkeypatch.setattr(dashboard, "_app_db", db)
    monkeypatch.setattr(engine_mod, "_load_review_lineage", lambda *args, **kwargs: ("", False))
    config = MiraConfig()
    config.review.full_revalidation_on_synchronize = True
    config.review.overlap.enabled = False
    provider = AsyncMock()
    provider.get_pr_diff.return_value = (
        "diff --git a/src/api.py b/src/api.py\n--- a/src/api.py\n+++ b/src/api.py\n"
        "@@ -1 +1 @@\n-return old\n+return new\n"
    )
    provider.post_review.return_value = [11]
    provider.find_bot_comment.return_value = 10
    prior = _finding("Existing blocker", 3, Severity.BLOCKER)
    prior_body = format_comment_body(prior)
    provider.get_all_bot_threads.return_value = [
        BotThreadRecord("open", prior.path, prior.line, prior_body, False),
        BotThreadRecord("closed", prior.path, 5, "**Historical thread**", True),
    ]
    monkeypatch.setattr(
        engine_mod,
        "resolve_verified_threads",
        AsyncMock(
            return_value=(
                1,
                0,
                [],
                [
                    ThreadDecision(
                        "open",
                        prior.path,
                        prior.line,
                        prior_body,
                        False,
                        "still_present",
                        "The caller still lacks a guard.",
                    )
                ],
            )
        ),
    )
    engine = ReviewEngine(config=config, llm=MagicMock(), provider=provider, bot_name="mira")
    result = ReviewResult(
        comments=[_finding("Actually posted", 1), _finding("Outside the PR", 99)],
        coverage_manifest={"files": [{"path": "src/api.py", "status": "reviewed"}]},
    )
    monkeypatch.setattr(engine, "_review_diff_internal", AsyncMock(return_value=result))

    await engine.review_pr(PR.url, pr_info=PR)
    manifest = AIStore(db).review_coverage(result.coverage_manifest["id"])
    assert [finding["title"] for finding in manifest["findings"]] == ["Actually posted"]
    decisions = manifest["finding_verification"]["prior_findings"]
    assert {(row["title"], row["previously_resolved"]) for row in decisions} == {
        ("Existing blocker", False),
        ("Historical thread", True),
    }
    assert decisions[0]["reason"] == "The caller still lacks a guard."
    verdict = manifest["technical_verdict"]
    assert verdict["score"] == 2 and verdict["counts"] == {
        "new": 1,
        "prior": 1,
        "pending": 0,
        "discarded": 0,
    }
    final_comment = provider.update_comment.await_args.args[2]
    assert f"**Technical approval confidence:** 2/5 · {verdict['reason']}" in final_comment
    assert "**Open prior findings:** 1" in final_comment


def test_partial_older_verifier_without_immutable_outcomes_caps_confidence():
    body = _render(payload={"finding_verification": {"status": "partial", "verdicts": []}})
    assert "**Technical approval confidence:** 3/5" in body
    assert "source lookup" in body.lower()


def test_large_source_list_within_one_candidate_keeps_narrative_replaceable(monkeypatch):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example")
    sources = [
        {"repository": "acme/api", "sha": CONSUMER, "path": f"src/{i}/{'ø' * 100}", "line": 8}
        for i in range(125)
    ]
    row = _verdict("Listener cleanup", 11, "discarded", "Consumers release all listeners.", sources)
    body = _render(
        payload={"finding_verification": {"verdicts": [row]}}, pending_narrative_diagram=True
    )
    assert "**Discarded with evidence:** 1" in body and "All candidate verdicts and sources" in body
    assert len(body.encode()) < 60_000
    assert replace_narrative_section(body, HEAD, ["x" * 5500], base_sha=BASE) is not None


def test_private_consumer_evidence_counts_without_disclosing_it_on_github(monkeypatch):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example")
    source = {
        "repository": "acme/private-client",
        "sha": CONSUMER,
        "path": "secret/contract.py",
        "line": 9,
    }
    row = _verdict(
        "Missing guard in acme/private-client",
        11,
        "discarded",
        "secret/contract.py calls the guard for proprietary accounts.",
        [source],
    )
    body = _render(payload={"finding_verification": {"verdicts": [row]}})
    assert "**Discarded with evidence:** 1" in body and "**Pending evidence:** 0" in body
    assert (
        "acme/private-client" not in body
        and "secret/contract.py" not in body
        and CONSUMER not in body
    )
    assert (
        "proprietary accounts" not in body
        and "https://mira.example/advisory-jobs/coverage/" in body
    )
