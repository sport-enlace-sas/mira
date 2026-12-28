"""Approval eligibility is independent of file coverage and narrative delivery."""

import pytest

from mira.core.coverage_report import build_coverage_manifest
from mira.core.finding_delivery import finding_check, project_finding_verification
from mira.core.review_reports import (
    analyze_pr_impact,
    assess_technical_review,
    build_compact_audit_report,
    replace_finding_verification,
)
from mira.models import PRInfo, ReviewComment, Severity, WalkthroughResult

HEAD, BASE = "a" * 40, "b" * 40
PR = PRInfo(
    title="Promote verified changes",
    description="",
    base_branch="main",
    head_branch="dev",
    url="https://github.com/acme/api/pull/90",
    number=90,
    owner="acme",
    repo="api",
    head_sha=HEAD,
    base_sha=BASE,
)


def _manifest(**fields):
    return (
        build_coverage_manifest(PR, {"files": [{"path": "api.py", "status": "reviewed"}]}, job_id=9)
        | fields
    )


def _assess(manifest, **overrides):
    return assess_technical_review(
        manifest,
        **{
            "comments": [],
            "prior": [],
            "previously_resolved": set(),
            "held": [],
            "failed_chunks": 0,
            "total_chunks": 1,
            "security_failed": False,
            "dependency_failed": False,
            "walkthrough_confidence": None,
            **overrides,
        },
    )


def _report(manifest, verdict):
    return build_compact_audit_report(
        head_sha=HEAD,
        marker_base_sha=BASE,
        previous_sha="",
        walkthrough=WalkthroughResult(summary="Staff can use the new API."),
        impact=analyze_pr_impact("", head_sha=HEAD),
        decisions=[],
        new_findings=[],
        unverifiable_threads=[],
        reviewed_files=1,
        total_comments=0,
        existing_issues=0,
        bot_name="mira",
        provider_used="codex",
        full_pr_revalidation=True,
        coverage_manifest=manifest,
        technical_verdict=verdict,
    )


def _revision(manifest, statuses):
    items = []
    for line, status in enumerate(statuses, 1):
        items.append(
            {
                "candidate_key": str(line),
                "candidate": {
                    "path": "api.py",
                    "line": line,
                    "title": f"Check request {line}",
                    "body": "A retry may be lost.",
                    "category": "bug",
                    "severity": "warning",
                },
                "attempt": 1,
                "status": status,
                "verdict": {
                    "reason": "Checked retry handling.",
                    "sources": [
                        {"repository": "acme/api", "sha": HEAD, "path": "api.py", "line": line}
                    ],
                },
            }
        )
    detail = {
        **{k: manifest[k] for k in ("job_id", "repository", "pr_number", "head_sha", "base_sha")},
        "manifest_id": manifest["id"],
        "items": items,
        "counts": {
            k: statuses.count(k)
            for k in ("queued", "running", "confirmed", "inconclusive", "rejected")
        },
        "context": {"baseline": {}},
    }
    return project_finding_verification(manifest, detail)


def test_completed_inventory_cannot_clear_confirmed_possible_or_prior_findings():
    prior = [
        {
            "thread_id": str(line),
            "path": "api.py",
            "line": line,
            "title": f"Earlier risk {line}",
            "severity": "warning",
            "status": "still_present" if line < 46 else "unverifiable",
        }
        for line in range(10, 79)
    ]
    manifest = _manifest(finding_verification={"prior_findings": prior})
    projected, verdict = _revision(manifest, ["confirmed"] + ["inconclusive"] * 6)
    record = projected["technical_verdict"]
    assert projected["complete"] and projected["counts"]["pending"] == 0
    assert record["approval_allowed"] is False
    assert {"confirmed_findings", "prior_findings", "human_review", "missing_evidence"} <= set(
        record["approval_reasons"]
    )
    assert record["counts"] == {"new": 1, "prior": 36, "pending": 39, "discarded": 0}
    visible = _report(projected, verdict).partition("<details>")[0]
    assert "MIRA approval: BLOCKED" in visible
    assert "7 of 7 checked · 0 queued · 0 in progress" in visible
    assert "1 confirmed" in visible and "36 prior" in visible
    assert "39 items" in visible and "6 review questions" in visible
    assert visible.count("**Actions before approval**") == 1
    assert "**Human review**" in visible and "✅" not in visible


def test_refresh_replaces_the_decision_and_publishes_only_one_final_action_list():
    manifest = _manifest(verification_pending=True)
    body = _report(manifest, _assess(manifest))
    for status in ["running", "inconclusive", "rejected"]:
        projected, verdict = _revision(manifest, [status])
        body = replace_finding_verification(body, projected, verdict, base_sha=BASE, baseline={})
        assert body and "Staff can use the new API." in body
        assert body.count("MIRA approval:") == 1
        assert body.count("**Actions before approval**") == int(status == "inconclusive")
        if status == "rejected":
            assert verdict.approval_allowed and verdict.record()["approval_reasons"] == []
            assert "MIRA approval: ELIGIBLE" in body
            assert "BLOCKED" not in body and "possible finding" not in body.lower()
        else:
            assert not verdict.approval_allowed and "MIRA approval: BLOCKED" in body
        assert (
            replace_finding_verification(body, projected, verdict, base_sha=BASE, baseline={})
            == body
        )


@pytest.mark.parametrize(
    ("fields", "flags", "reason"),
    [
        ({"inventory_complete": False}, {}, "inventory_incomplete"),
        ({"complete": False}, {}, "coverage_incomplete"),
        ({"related_pending": 1}, {}, "dependencies_incomplete"),
        ({"verification_pending": True}, {}, "verification_pending"),
        (
            {"finding_verification": {"prior_inventory": "unavailable"}},
            {},
            "prior_inventory_unavailable",
        ),
        ({"finding_verification": {"status": "partial"}}, {}, "lookup_incomplete"),
        ({"finding_queue": {"counts": {"queued": 1}}}, {}, "verification_running"),
        ({"finding_queue": {"counts": {"confirmed": 1}}}, {}, "confirmed_findings"),
        ({"finding_queue": {"counts": {"inconclusive": 1}}}, {}, "human_review"),
        ({"promotion_review": {"history_unavailable": True}}, {}, "history_unavailable"),
        ({}, {"failed_chunks": 1}, "chunks_failed"),
        ({}, {"security_failed": True}, "security_failed"),
        ({}, {"dependency_failed": True}, "dependencies_incomplete"),
        ({}, {"failure_notice": "Worker failed"}, "review_failed"),
    ],
)
def test_each_unfinished_pass_blocks_approval_independently(fields, flags, reason):
    manifest = _manifest(**fields)
    verdict = _assess(manifest, **flags)
    assert not verdict.approval_allowed and reason in verdict.approval_reasons
    assert verdict.score < 5
    cover = _report(manifest, verdict).partition("<details>")[0]
    assert "MIRA approval: BLOCKED" in cover and "✅" not in cover


@pytest.mark.parametrize("status", ["failed", "pending"])
def test_file_status_blocks_even_if_outdated_complete_flag_survives(status):
    manifest = _manifest()
    manifest["counts"][status] = 1
    verdict = _assess(manifest)
    assert not verdict.approval_allowed and f"files_{status}" in verdict.approval_reasons


def test_ordinary_suggestion_remains_advisory_but_security_needs_review():
    suggestion = ReviewComment("api.py", 1, None, Severity.SUGGESTION, "style", "Rename", "", 0.8)
    advisory = _assess(_manifest(), comments=[suggestion])
    assert advisory.approval_allowed
    suggestion.category = "security"
    sensitive = _assess(_manifest(), comments=[suggestion])
    assert not sensitive.approval_allowed and "confirmed_findings" in sensitive.approval_reasons


def test_changed_scope_and_conflicts_each_require_an_explicit_decision():
    promotion = {
        "anchor_base_sha": "c" * 40,
        "anchor_head_sha": "d" * 40,
        "current_base_sha": BASE,
        "current_head_sha": HEAD,
        "scope_changed": True,
        "added_paths": ["api.py", "client.py"],
        "removed_paths": ["legacy.py"],
        "sources": [{"pr_number": 72, "head_sha": "d" * 40, "mode": "related", "thread_count": 3}],
        "conflicts": [],
        "history_unavailable": False,
    }
    manifest = _manifest(promotion_review=promotion)
    clean = _assess(manifest)
    assert not clean.approval_allowed and "scope_changed" in clean.approval_reasons
    report = _report(manifest, clean)
    cover, _, details = report.partition("<details>")
    assert "Promotion scope changed" in cover and "2 added" in cover and "1 removed" in cover
    assert all(sha[:12] in cover for sha in ("c" * 40, "d" * 40, HEAD, BASE))
    assert "https://github.com/acme/api/pull/72" in details and "related" in details
    promotion["conflicts"] = [
        {
            "path": "api.py",
            "line": 8,
            "title": "Restricted title",
            "reason": "Secret",
            "pr_number": 72,
        }
    ]
    projected, verdict = _revision(manifest, ["rejected"])
    assert not verdict.approval_allowed and "promotion_conflicts" in verdict.approval_reasons
    updated = _report(projected, verdict)
    assert "MIRA approval: BLOCKED" in updated and "✅" not in updated
    assert "**Human review**" in updated and "1 conflict" in updated
    assert "Restricted title" not in updated and "Secret" not in updated
    assert updated.count("https://github.com/acme/api/pull/72") >= 1


@pytest.mark.parametrize(
    ("conflict", "conclusion", "eligibility"),
    [(True, "neutral", "BLOCKED"), (False, "success", "ELIGIBLE")],
)
def test_final_check_respects_disputed_promotion_and_preserves_clean_regular_review(
    conflict, conclusion, eligibility
):
    manifest = _manifest()
    if conflict:
        manifest["promotion_review"] = {
            "conflicts": [
                {
                    "path": "api.py",
                    "line": 1,
                    "title": "Retry",
                    "reason": "Disputed",
                    "pr_number": 72,
                }
            ]
        }
    projected, verdict = _revision(manifest, ["rejected"])
    assert projected["complete"] and not projected["verification_pending"]
    assert projected["technical_verdict"]["counts"] == {
        "new": 0,
        "prior": 0,
        "pending": 0,
        "discarded": 1,
    }
    check = finding_check(projected, verdict, {})
    assert check["conclusion"] == conclusion
    assert verdict.approval_label in check["summary"] and eligibility in check["summary"]
    assert check["details"].count("**Actions before approval**") == int(conflict)
    if conflict:
        assert "0 need human review" not in check["summary"]


def test_candidate_matching_an_open_thread_does_not_hide_unrelated_missing_evidence():
    prior = [
        {
            "thread_id": str(line),
            "path": "api.py",
            "line": line,
            "title": f"Check request {line}",
            "status": status,
        }
        for line, status in [(1, "still_present"), (2, "unverifiable")]
    ]
    manifest = _manifest(finding_verification={"prior_findings": prior})
    projected, verdict = _revision(manifest, ["inconclusive"])
    assert len(verdict.groups["prior"]) == 1 and len(verdict.groups["pending"]) == 1
    assert "missing_evidence" in verdict.approval_reasons
    cover = _report(projected, verdict).partition("<details>")[0]
    assert "1 review question" in cover and "1 item, including" not in cover


def test_missing_queue_counters_cannot_hide_a_persisted_pending_candidate():
    manifest = _manifest(
        finding_verification={
            "verdicts": [
                {
                    "path": "api.py",
                    "line": 9,
                    "title": "Retry",
                    "disposition": "pending",
                    "queue_status": "inconclusive",
                }
            ]
        }
    )
    verdict = _assess(manifest)
    assert not verdict.approval_allowed and "missing_evidence" in verdict.approval_reasons
