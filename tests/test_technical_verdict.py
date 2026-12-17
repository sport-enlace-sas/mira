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
        verdict = body.split("<!-- mira-narrative:end -->", 1)[1]
        assert "Approval confidence 5/5" in _visible_comment(body)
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
    summary = body.split("<summary>🔎 Findings and evidence (5)", 1)[1].split(
        "<summary>🧾 Audit record", 1
    )[0]
    assert "**Technical approval confidence:** 2/5" in body and "blocker" in body.lower()
    assert "Approval confidence 2/5" in _visible_comment(body)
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


@pytest.mark.parametrize("source_field", ["related_context", "verification_sources"])
def test_preliminary_findings_with_foreign_context_require_local_evidence_for_public_prose(
    monkeypatch, source_field
):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example")
    foreign = {
        "repository": "acme/private-client",
        "sha": CONSUMER,
        "path": "internal/adapter.py",
        "line": 4,
        "kind": "consumer",
    }
    local = {"repository": "acme/api", "sha": HEAD, "path": "src/api.py", "line": 12}
    held = _finding("The undisclosed tier uses another account mapping", 7)
    pending = _verdict(
        "A bespoke partner adapter needs a retry",
        8,
        "pending",
        "The partner uses its internal backup.",
    )
    supported = _verdict(
        "The response might omit the retry identifier",
        12,
        "pending",
        "Check the local return path.",
        [local],
    )
    verification = {"status": "partial", "verdicts": [pending, supported]}
    payload = {"finding_verification": verification, "verification_pending": True}
    if source_field == "related_context":
        payload["related_context"] = [foreign]
    else:
        verification["sources"] = [foreign]

    body = _render(payload=payload, unverified_findings=[held])

    assert held.title not in body and pending["title"] not in body and pending["reason"] not in body
    assert (
        "**Pending evidence:** 3" in body and "https://mira.example/advisory-jobs/coverage/" in body
    )
    assert supported["title"] in body and supported["reason"] in body
    assert pending["title"] == "A bespoke partner adapter needs a retry"
    assert pending["reason"] == "The partner uses its internal backup."


def test_preliminary_findings_keep_their_titles_without_foreign_evidence():
    held = _finding("Check whether the local caller retries", 7)
    pending = _verdict(
        "The local response might be empty", 8, "pending", "Inspect the missing branch."
    )
    body = _render(
        payload={
            "related_context": [{"repository": "acme/private-client", "kind": "pending"}],
            "finding_verification": {"status": "partial", "verdicts": [pending]},
        },
        unverified_findings=[held],
    )
    assert held.title in body and pending["title"] in body and pending["reason"] in body
    assert "**Pending evidence:** 2" in body


def _visible_comment(body: str) -> str:
    """Approximate GitHub's collapsed comment, including disclosure labels."""
    visible = []
    depth = 0
    for line in body.splitlines():
        if line == "<details>":
            depth += 1
        elif line == "</details>":
            depth -= 1
            assert depth >= 0
        elif depth == 0 or (depth == 1 and line.startswith("<summary>")):
            visible.append(line)
    assert depth == 0
    return "\n".join(visible)


def test_cover_places_behavior_and_next_action_above_source_coordinates(monkeypatch):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example")
    story = "Staff can open the reported payment error directly from its notification."
    f = _finding("Include the required sample in the test response")
    ref = {"repository": "acme/api", "sha": HEAD, "path": f.path, "line": f.line}
    rejected = _verdict("Test credential", 12, "discarded", "The test owns the key.", [ref])
    rejected["category"] = "security"
    body = _render(
        payload={
            "finding_verification": {
                "verdicts": [
                    _verdict(
                        f.title,
                        f.line,
                        "accepted",
                        "Both mock responses omit a required field.",
                        [ref],
                    ),
                    rejected,
                    _verdict(
                        "Second notification", 22, "pending", "The consumer has not been verified."
                    ),
                ]
            }
        },
        new_findings=[f],
        pending_narrative_diagram=True,
        product_summary=story,
    )
    visible = _visible_comment(body)
    assert story in visible and "3/5" in visible and f.title in visible
    assert "1 candidate" in visible and "pending" in visible.lower()
    assert f"{f.title}\n\nBoth mock responses omit a required field.\n\n1 candidate" in body
    assert "/blob/" not in visible and f.path not in visible and "Test credential" not in visible
    assert "🛡️" not in visible and "codex" not in visible.lower()
    assert "Test credential" in body and "The test owns the key." in body
    assert "Second notification" in body and f"/blob/{HEAD}" in body
    assert body.startswith(f"<!-- mira-report:walkthrough:{HEAD}.{BASE} -->\n")
    assert "Open full review" in visible and "Files ignored (0)" not in body
    updated = replace_narrative_section(
        body,
        HEAD,
        narrative_status_lines(
            "Staff now land on the selected error.", None, diagram_requested=True, retrying=True
        ),
        base_sha=BASE,
    )
    assert updated and _visible_comment(updated).count("Staff now land") == 1
    assert (
        story not in updated
        and "3/5" in _visible_comment(updated)
        and "/blob/" not in _visible_comment(updated)
    )


def test_cover_displays_only_confirmed_security_and_marks_incomplete_scans():
    f = _finding("Check access before opening the report", severity=Severity.BLOCKER)
    f.category = "security"
    complete = _visible_comment(_render())
    assert "✅" in complete and "5/5" in complete and "🛡️" not in complete
    flagged = _visible_comment(_render(new_findings=[f]))
    assert "🛡️" in flagged and f.title in flagged and "2/5" in flagged
    incomplete = _visible_comment(_render(security_failed=True))
    assert "🛡️" in incomplete and "incomplete" in incomplete.lower() and "✅" not in incomplete


def test_cover_prefers_navigated_page_over_component_folder_and_ignores_test_routes():
    diff = """diff --git a/apps/admin/src/_components/notifications.ts b/apps/admin/src/_components/notifications.ts
--- a/apps/admin/src/_components/notifications.ts
+++ b/apps/admin/src/_components/notifications.ts
@@ -0,0 +1,4 @@
+const PROVIDERS_PATH = '/settings/providers';
+export function issueHref() {
+  return PROVIDERS_PATH;
+}
diff --git a/apps/admin/src/app/settings/system-config/_components/providers.tsx b/apps/admin/src/app/settings/system-config/_components/providers.tsx
--- a/apps/admin/src/app/settings/system-config/_components/providers.tsx
+++ b/apps/admin/src/app/settings/system-config/_components/providers.tsx
@@ -1 +1,2 @@
-render(old);
+render(updated);
+router.push(issueHref());
diff --git a/tests/unit/app/fake/page.tsx b/tests/unit/app/fake/page.tsx
--- a/tests/unit/app/fake/page.tsx
+++ b/tests/unit/app/fake/page.tsx
@@ -1 +1 @@
-run(old);
+run(updated);
"""
    impact = analyze_pr_impact(
        diff,
        head_sha=HEAD,
        registered_page_paths=("apps/admin/src/app/settings/providers/page.tsx",),
    )
    visible = _visible_comment(_render(impact=impact))
    assert "/settings/providers" in visible
    assert "/settings/system-config" not in visible and "/fake" not in visible
    assert impact.route_evidence["/settings/providers"] == "navigation destination in changed code"


def test_cover_keeps_machine_and_private_evidence_collapsed_on_partial_or_backend_only_review():
    from mira.core.review_reports import ImpactMagnitude, ImpactReport

    impact = ImpactReport(
        HEAD,
        ImpactMagnitude.MODERATE,
        endpoints=["POST /pay"],
        background_processes=["sync.worker.ts"],
    )
    body = _render(
        impact=impact,
        dependency_failed=True,
        narrative_flows=[{"id": "payments"}],
        pending_narrative_diagram=True,
    )
    visible = _visible_comment(body)
    assert "Payments" in visible and "5/5" not in visible and "✅" not in visible
    assert "sync.worker.ts" not in visible and "POST /pay" in body
    assert "**Narrative:** Pending" in body and "**Narrative:** Pending" not in visible


def test_confirmed_security_without_inline_anchor_still_requires_action():
    f = _finding("Enforce permissions when opening the case", severity=Severity.BLOCKER)
    row = _verdict(f.title, f.line, "accepted", "The caller can skip the permission check.")
    row.update(publication_status="unanchorable", severity="blocker", category="security")
    body = _render(payload={"finding_verification": {"verdicts": [row]}})
    visible = _visible_comment(body)
    assert "🛑" in visible and "🛡️" in visible and f.title in visible
    assert "inline" in visible and "pending verification" not in visible
    assert "**Pending evidence:** 1" in body


def test_styles_downloads_and_other_apps_do_not_become_verified_pages():
    src = "apps/admin/src/app/_components/nav.tsx"
    diff = f"""diff --git a/{src} b/{src}
--- a/{src}
+++ b/{src}
@@ -0,0 +1,8 @@
+const HEAD = <link href="/styles.css" />;
+const link = <a href="/api/export">export</a>;
+router.push('/shop');
+router.push('/settings/payments');
+router.push('/private');
+function unusedHref() {{
+    return '/unrelated';
+}}
"""
    impact = analyze_pr_impact(
        diff,
        head_sha=HEAD,
        registered_page_paths=(
            "apps/store/src/app/shop/page.tsx",
            "apps/admin/src/app/settings/payments/page.tsx",
            "apps/admin/tests/unit/app/private/page.tsx",
            "apps/admin/src/app/unrelated/page.tsx",
        ),
    )
    visible = _visible_comment(_render(impact=impact))
    assert "/settings/payments" in visible
    assert all(
        route not in visible
        for route in ("/styles.css", "/api/export", "/shop", "/private", "/unrelated")
    )


def test_cover_score_and_status_agree_after_a_proven_dismissal():
    ref = {"repository": "acme/api", "sha": HEAD, "path": "test.py", "line": 5}
    row = _verdict("Test key", 5, "discarded", "A test builds and uses this fixture.", [ref])
    visible = _visible_comment(
        _render(payload={"finding_verification": {"status": "partial", "verdicts": [row]}})
    )
    assert "✅" in visible and "5/5" in visible and "incomplete" not in visible.lower()


def test_oversized_narrative_preserves_overlap_and_link_before_diagram_payload():
    body = "\n".join(
        narrative_status_lines(
            "A verified change. " * 36,
            "graph LR\n" + 'a["diagram"]\n' * 450,
            diagram_requested=True,
            retrying=False,
            report_url="https://mira.example/report",
            flows=[
                {
                    "id": "payments",
                    "status": "reviewed",
                    "cases": [{"title": "Confirm", "diagram": "graph LR\na-->b"}],
                }
            ],
            overlaps=[{"number": 42, "reason": "Both PRs change the same payment decision."}],
        )
    )
    assert len(body.encode()) <= 5500 and "#42" in body and "https://mira.example/report" in body


def test_generated_summary_cannot_supply_clickable_actions_or_disclosure_markup():
    body = _render(
        walkthrough=WalkthroughResult(
            summary="See https://example.test/path or www.example.test and #42 @team. <details>Text</details>"
        )
    )
    visible = _visible_comment(body)
    assert "https://example.test" not in visible and "www.example.test" not in visible
    assert "#42" not in visible and "@team" not in visible
    assert "&lt;details&gt;" in visible and "Approval confidence 5/5" in visible


@pytest.mark.parametrize("deferred", [True, False])
def test_mixed_product_and_implementation_summary_keeps_actions_visible(deferred):
    first = "Staff can open a payment alert and land on the specific error."
    internal = "The payment facade adds classification entry points."
    contract = "Shared contracts add audit categories and response types."
    action = "To verify this, open an alert for a known provider."
    story = " ".join((first, internal, contract, action))
    options = (
        {"pending_narrative_diagram": False, "product_summary": story}
        if deferred
        else {"walkthrough": WalkthroughResult(summary=story)}
    )
    body = _render(**options)
    visible = _visible_comment(body)
    assert first in visible and action in visible
    assert internal not in visible and contract not in visible
    assert story in body and "Full change description" in body
    if deferred:
        updated = replace_narrative_section(
            body,
            HEAD,
            narrative_status_lines(story, None, diagram_requested=False, retrying=False),
            base_sha=BASE,
        )
        assert updated and story in updated and internal not in _visible_comment(updated)


def test_consumer_contracts_and_conditions_keep_their_meaning_on_the_cover():
    for story in (
        "The payment facade adds new entry points. Shared contracts add audit categories.",
        "Clients now receive an error before a duplicate refund is issued. The API contract requires a refund key.",
        "Members can submit requests online. The shared schema rejects requests without approval.",
        "Members can submit requests online. The adapter exposes the approval form when a request is eligible.",
        "Members can submit requests online. The schema adds an appeal option for customers.",
        "Merchants can request refunds. The shared contract defines a daily refund limit of $100.",
        "Members can apply for benefits. The schema defines which customers qualify.",
        "Merchants can request refunds. The schema adds response types for refunds above $100.",
        "The operator notes were updated. The adapter exposes a refund endpoint.",
        "Staff can approve refunds. 1. The adapter exposes entry points. 2. Clients get a receipt.",
        "Staff can approve refunds. The adapter adds support for Acme Inc. Canada.",
        "The payment facade adds token fields. To verify the client, check its request.",
        "Staff can open alerts. The mapper adds v1.2 support in payments.facade.ts, e.g. U.S. accounts.",
        "The back office opens the item's details, e.g. on mobile. Previously it opened the overview.",
    ):
        body = _render(walkthrough=WalkthroughResult(summary=story))
        assert story in _visible_comment(body) and "Full change description" not in body


@pytest.mark.parametrize("deferred", [True, False])
def test_long_mixed_story_keeps_its_final_action_and_full_evidence(deferred):
    first = "Staff can open a provider alert from the back office."
    internal = "Shared contracts add " + ", ".join(["sample response types"] * 50) + "."
    action = "To verify it, open an alert with an error and no higher-priority operation."
    story = " ".join((first, internal, action))
    assert len(story) > 700
    options = (
        {"pending_narrative_diagram": True, "product_summary": story}
        if deferred
        else {"walkthrough": WalkthroughResult(summary=story)}
    )
    report = _render(**options)
    assert action in _visible_comment(report) and internal not in _visible_comment(report)
    assert story in report


def test_optional_description_preserves_inline_diagrams_without_a_report_link():
    outcome = "Staff can open an alert directly from the notification center. "
    narrative = outcome + "Shared contracts add " + ", ".join(["sample response types"] * 20) + "."
    diagram = "graph LR\n" + "source-->target\n" * 92
    flows = [
        {"id": name, "cases": [{"title": "Open alert", "diagram": diagram}]}
        for name in ("api", "gateway", "apps")
    ]
    body = "\n".join(
        narrative_status_lines(narrative, None, diagram_requested=True, retrying=False, flows=flows)
    )
    assert body.count("```mermaid") == 3
    assert "Ready in the full report" not in body
    assert narrative in body and len(body.encode()) <= 5_500


def test_report_distinguishes_three_independent_results():
    from mira.core.ci_snapshot import CIStatus

    body = _render(
        payload={
            "files": [
                {"path": "a", "status": "reviewed"},
                {"path": "b", "status": "ignored", "reason": "generated"},
            ]
        },
        ci_status=CIStatus("failed", 4123),
    )
    cover = _visible_comment(body)
    assert "**Tests & CI** | [Failed](https://github.com/acme/api/actions/runs/4123)" in cover
    assert "**Diff coverage** | 1 of 1 eligible files reviewed · 1 ignored" in cover
    assert "**Finding verification** | No open findings" in cover
    assert "Approval confidence 5/5" in cover
    assert "CI failed" in cover and HEAD[:12] in cover
    assert "Passed" not in _visible_comment(_render())


def _check(name, conclusion="success", run=4123, pr=9, base=BASE):
    return {
        "name": name,
        "head_sha": HEAD,
        "app": {"slug": "github-actions"},
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "details_url": f"https://github.com/acme/api/actions/runs/{run}/job/33",
        "pull_requests": [{"number": pr, "head": {"sha": HEAD}, "base": {"sha": base}}],
    }


def test_ci_snapshot_only_counts_the_current_pull_revision():
    from mira.core.ci_snapshot import classify_ci

    gate = "Monorepo quality gate"
    jobs = [
        _check(gate, run=4100),
        _check("PR source policy"),
        _check(gate, run=4140, pr=7),
        _check(gate, run=4141, base=CONSUMER),
        _check(gate) | {"app": {"slug": "other"}},
        _check(gate) | {"head_sha": CONSUMER},
        _check("railway-web / MIRA / Reserve Railway", "failure"),
    ]
    result = classify_ci(PR, jobs)
    assert result.state == "failed" and result.run_id == 4123
    assert classify_ci(PR, jobs[:6]).state == "pending"
    assert classify_ci(PR, [_check(gate)]).state == "passed"


def test_ci_snapshot_never_calls_missing_or_skipped_jobs_a_pass():
    from mira.core.ci_snapshot import classify_ci

    assert classify_ci(PR, []).state == "unknown"
    assert classify_ci(PR, [_check("Quality / web")]).state == "pending"
    assert classify_ci(PR, [_check("Monorepo quality gate", "skipped")]).state == "incomplete"
    assert classify_ci(PR, [_check("Monorepo quality gate", "cancelled")]).state == "incomplete"
    assert (
        classify_ci(PR, [_check("Monorepo quality gate"), _check("Quality / web", None)]).state
        == "pending"
    )


def test_waiting_report_points_to_tests_for_this_sha():
    body = ReviewEngine._progress_markdown(PR, "<!-- marker -->", "### Audit progress\nWaiting")
    assert body.startswith(f"<!-- marker -->\n## Mira Audit · `{HEAD[:12]}`\n")
    assert f"https://github.com/acme/api/pull/9/checks?sha={HEAD}" in body
    assert "### Audit progress" in body


@pytest.mark.asyncio
async def test_ci_snapshot_paginates_a_large_pr_without_losing_the_gate(monkeypatch):
    import httpx

    from mira.core.ci_snapshot import read_ci
    from mira.providers.github import GitHubProvider

    client = httpx.AsyncClient

    def request(req):
        assert req.url.path.endswith(f"/commits/{HEAD}/check-runs")
        if req.url.params.get("page", "1") == "1":
            rows = [_check("Quality / web")] * 100
        else:
            rows = [_check("Monorepo quality gate")]
        return httpx.Response(200, json={"total_count": 101, "check_runs": rows})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(request), **kw)
    )
    result = await read_ci(GitHubProvider("test"), PR)
    assert result.state == "passed"


@pytest.mark.asyncio
async def test_ci_snapshot_has_no_authority_over_a_missing_or_stale_gate():
    from mira.core.ci_snapshot import classify_ci, read_ci

    provider = AsyncMock()
    provider.audit_ci_checks.side_effect = TimeoutError()
    assert (await read_ci(provider, PR)).state == "unknown"
    gate = _check("Monorepo quality gate")
    next_job = _check("Quality / web", None)
    next_job["details_url"] = next_job["details_url"].replace("/job/33", "/job/38")
    assert classify_ci(PR, [gate, next_job]).state == "pending"
    cancelled = next_job | {"status": "completed", "conclusion": "cancelled"}
    assert classify_ci(PR, [gate | {"conclusion": "failure"}, cancelled]).state == "incomplete"
    assert classify_ci(PR, [gate, _check("Quality / web", "cancelled")]).state == "incomplete"
