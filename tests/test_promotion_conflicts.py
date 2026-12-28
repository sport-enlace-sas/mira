from dataclasses import replace

import pytest

from mira.core.finding_threads import finding_thread_body
from mira.core.finding_work import queue_records
from mira.models import BotThreadRecord, ReviewComment, Severity
from tests.test_promotion_history import PR


def comment(title):
    return ReviewComment(
        "email.ts",
        18,
        None,
        Severity.WARNING,
        "bug",
        title,
        "A mail client may ignore styles.",
        0.95,
    )


def prior(title, **kwargs):
    return BotThreadRecord(
        "prev", "email.ts", 18, title, True, reply="Fixed in the previous revision", **kwargs
    )


def test_conflicting_change_requires_a_person_without_suppressing_verification():
    from mira.core.promotion import Promotion, hold_conflict, relate_findings

    previous = prior("Allow inline display styles in email")
    item = comment("Reject inline display styles in email")
    records = queue_records([replace(item, suggestion="change();", existing_code="keep();")])
    info = Promotion({"conflicts": []}, [(1326, previous)])
    relate_findings(info, PR, records, [])
    record = next(iter(records.values()))
    assert len(records) == 1 and "conflict" in record
    assert info.summary["conflicts"][0]["pr_number"] == 1326
    assert "Allow inline" in record["evidence_request"]
    verdict = hold_conflict(
        record,
        {
            "disposition": "confirmed",
            "reason": "Current implementation allows this form.",
            "sources": [],
            "thread_history": {"reuse": True, "comparison": "repeat"},
        },
    )
    assert verdict["disposition"] == "inconclusive"
    assert verdict["code_verdict"] == "confirmed"
    assert not verdict["thread_history"]["reuse"]
    text = finding_thread_body(PR, item, verdict, external_context=False)
    assert "human" in text.lower() and "1326" in text
    assert "suggestion\n" not in text
    rejected = {"disposition": "rejected", "reason": "Not present."}
    assert hold_conflict(record, rejected) == rejected


def test_opposite_suggestions_in_current_batch_and_existing_pr_are_held():
    from mira.core.promotion import Promotion, relate_findings

    positive = comment("Require visible action links")
    negative = comment("Do not require visible action links")
    from mira.config import FilterConfig
    from mira.core.noise_filter import filter_noise

    drafts = filter_noise([positive, negative], FilterConfig())
    assert len(drafts) == 2
    records = queue_records(drafts)
    result = Promotion({"conflicts": []})
    relate_findings(result, PR, records, [])
    assert len(result.summary["conflicts"]) == 2
    assert all("conflict" in row for row in records.values())
    records = queue_records([negative])
    relate_findings(result, PR, records, [prior(positive.title)])
    assert next(iter(records.values()))["conflict"]["pr_number"] == PR.number


def test_matching_prior_is_evidence_only_and_other_paths_are_isolated():
    from mira.core.promotion import Promotion, relate_findings

    same = comment("Require visible action links")
    other = replace(comment("Omit visible action links"), path="tests.ts")
    records = queue_records([same, other])
    info = Promotion({"conflicts": []}, [(7, prior(same.title))])
    relate_findings(info, PR, records, [])
    assert len(records) == 2 and not info.summary["conflicts"]
    r, s = records.values()
    assert "Previous revision".lower() in r["evidence_request"].lower()
    assert "evidence_request" not in s


def test_real_display_variation_and_ordinary_style_changes_are_distinct():
    from mira.core.promotion import Promotion, relate_findings

    previous = prior("Honor explicit block display on inline elements")
    issue = comment("An inline display style can create a false boundary in the link check")
    issue.body = "Do not honor display:block on inline elements when joining text."
    unrelated = comment("Reject untrusted recipients")
    records = queue_records([issue, unrelated])
    info = Promotion({"conflicts": []}, [(1468, previous)])
    relate_findings(info, PR, records, [])
    assert len(info.summary["conflicts"]) == 1
    assert "conflict" not in list(records.values())[1]


@pytest.mark.parametrize("reason", ["scope_changed", "unresolved_source"])
def test_changed_candidate_or_unresolved_identical_source_never_approves(reason):
    from mira.core.review_reports import assess_technical_review

    review = {
        "scope_changed": reason == "scope_changed",
        "unresolved_source": int(reason == "unresolved_source"),
    }
    manifest = {
        "repository": "acme/jobs",
        "head_sha": PR.head_sha,
        "base_sha": PR.base_sha,
        "complete": True,
        "inventory_complete": True,
        "files": [{"path": "email.ts", "status": "reviewed"}],
        "counts": {"reviewed": 1, "pending": 0, "failed": 0, "ignored": 0},
        "promotion_review": review,
    }
    result = assess_technical_review(
        manifest,
        comments=[],
        prior=[],
        held=[],
        previously_resolved=set(),
        failed_chunks=0,
        total_chunks=1,
        security_failed=False,
        dependency_failed=False,
        walkthrough_confidence=None,
    )
    assert not result.approval_allowed and reason in result.approval_reasons


def test_both_patches_held_when_only_a_body_reverses_the_other_title():
    from mira.core.promotion import Promotion, relate_findings

    a = comment("Honor explicit block display on inline elements")
    b = comment("An inline display style can create a false boundary in the link check")
    b.body = "Do not honor display:block on inline elements when joining text."
    records = queue_records(
        [replace(i, suggestion="change()", existing_code="keep()") for i in (a, b)]
    )
    info = Promotion({"conflicts": []})
    relate_findings(info, PR, records, [])
    assert len(info.summary["conflicts"]) == 2
    assert all("suggestion" not in i and "conflict" in i for i in records.values())


def test_inconclusive_conflict_exposes_the_code_decision():
    from mira.core.finding_delivery import project_finding_verification
    from tests.test_finding_delivery import sample

    report, detail, _ = sample(["inconclusive"])
    detail["items"][0]["verdict"]["code_verdict"] = "confirmed"
    projected, _ = project_finding_verification(report, detail)
    assert projected["finding_verification"]["verdicts"][0]["code_verdict"] == "confirmed"
