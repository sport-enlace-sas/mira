"""The public review and the authenticated evidence use different projections."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.ai.audit import ReviewTrace
from mira.ai.store import AIStore
from mira.config import MiraConfig
from mira.core.engine import ReviewEngine
from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
from mira.dashboard import api as dashboard
from mira.dashboard.db import AppDatabase
from mira.models import (
    BotThreadRecord,
    KeyIssue,
    PRInfo,
    ReviewComment,
    ReviewResult,
    Severity,
    ThreadDecision,
    WalkthroughResult,
)
from mira.providers.formatting import format_comment_body, format_key_issues


@pytest.fixture
def publish(monkeypatch, tmp_path):
    from mira.core import engine as engine_mod

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "indexes"))
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example")
    db = AppDatabase(str(tmp_path / "mira.db"))
    monkeypatch.setattr(dashboard, "_app_db", db)
    monkeypatch.setattr(engine_mod, "_load_review_lineage", lambda *args, **kwargs: ("", False))
    pr = PRInfo(
        "Update contract",
        "",
        "main",
        "work",
        "https://github.com/acme/api/pull/2",
        2,
        "acme",
        "api",
        head_sha="a" * 40,
        base_sha="b" * 40,
    )
    provider = AsyncMock()
    provider.get_pr_diff.return_value = (
        "diff --git a/api.py b/api.py\n--- a/api.py\n+++ b/api.py\n"
        "@@ -1 +1 @@\n-return old\n+return new\n"
    )
    provider.get_pr_description.return_value = "Author section."
    provider.get_all_bot_threads.return_value = []
    provider.get_unresolved_bot_threads.return_value = []
    provider.find_bot_comment.return_value = 10
    provider.start_check_run.return_value = 12
    provider.post_review.return_value = [111, 112, 113]
    config = MiraConfig()
    config.review.pr_summary = "append"
    config.review.overlap.enabled = False

    async def run(result, *, deferred_notes=None, prior=None):
        trace = None
        if prior is not None:
            provider.get_all_bot_threads.return_value = [
                BotThreadRecord(prior.thread_id, prior.path, prior.line, prior.body, False)
            ]
            monkeypatch.setattr(
                engine_mod, "resolve_verified_threads", AsyncMock(return_value=(1, 0, [], [prior]))
            )
        if deferred_notes is not None:
            config.review.exact_coverage = True
            provider.get_review_snapshot.return_value = ReviewSnapshot(
                provider.get_pr_diff.return_value, (ChangedPath("api.py"),), (), "b" * 40
            )
            provider.queued_report = MagicMock()
            store = SimpleNamespace(
                review_report_summaries=lambda ids: {}, enqueue_review_report=provider.queued_report
            )
            trace = ReviewTrace(SimpleNamespace(submit=MagicMock(), store=store), 42, 1, 1)
        engine = ReviewEngine(
            config=config,
            llm=MagicMock(),
            provider=provider,
            bot_name="mira",
            trace=trace,
            installation_id=12,
        )
        if deferred_notes is not None:
            engine.trial_arm = "v3"

        async def review(*args, **kwargs):
            if deferred_notes is not None:
                engine._deferred_walkthrough = lambda: deferred_notes
            return result

        monkeypatch.setattr(engine, "_review_diff_internal", review)
        await engine.review_pr(pr.url, pr_info=pr)
        return provider, AIStore(db).review_coverage(result.coverage_manifest["id"])

    return run


def _comment(title, body, *, end=None):
    return ReviewComment("api.py", 1, end, Severity.WARNING, "bug", title, body, 0.95)


def _accepted(comment, repository, path, reason):
    return {
        "stage": "self_critique_verified",
        "disposition": "accepted",
        "title": comment.title,
        "path": comment.path,
        "line": comment.line,
        "reason": reason,
        "sources": [
            {
                "repository": repository,
                "path": path,
                "line": 9,
                "sha": ("a" if repository == "acme/api" else "c") * 40,
            }
        ],
    }


def _manifest(*verdicts):
    return {
        "files": [{"path": "api.py", "status": "reviewed"}],
        "finding_verification": {"verdicts": list(verdicts)},
    }


@pytest.mark.asyncio
async def test_same_foreign_claim_does_not_reappear_in_prior_thread_evidence(publish):
    title = "Missing guard in acme/private-client"
    comment = _comment(title, "secret/consumer.py confirms the private-only condition.")
    prior = ThreadDecision(
        "old",
        comment.path,
        comment.line,
        format_comment_body(comment),
        False,
        "still_present",
        "Private-only condition in secret/consumer.py.",
    )
    result = ReviewResult(
        comments=[comment],
        coverage_manifest=_manifest(
            _accepted(comment, "acme/private-client", "secret/consumer.py", comment.body)
        ),
    )
    provider, manifest = await publish(result, prior=prior)
    report = provider.update_comment.await_args.args[2]
    assert "acme/private-client" not in report and "secret/consumer.py" not in report
    assert "**Open prior findings:** 1" in report and "**New findings:** 0" in report
    assert manifest["finding_verification"]["prior_findings"][0]["reason"] == prior.evidence


@pytest.mark.asyncio
async def test_accepted_foreign_evidence_stays_private_in_every_published_finding_surface(publish):
    secrets = ("acme/private-client", "secret/consumer.py", "VIP-only contract", "c" * 40)
    sensitive = _comment(
        "Missing guard in acme/private-client", "secret/consumer.py uses a VIP-only contract"
    )
    sensitive.suggestion = "return VIP-only contract"
    sensitive.agent_prompt = "Patch acme/private-client at secret/consumer.py"
    second = _comment(
        "Unbounded reciprocal contract", "secret/consumer.py retains VIP-only contract"
    )
    public = _comment("Check for None", "Return before calling on a missing value.")
    public.agent_prompt = "Add the local guard."
    reason = "secret/consumer.py proves the VIP-only contract."
    result = ReviewResult(
        comments=[sensitive, second, public],
        summary=sensitive.body,
        pr_summary_block=sensitive.body,
        key_issues=[KeyIssue(sensitive.title, "api.py", 1)],
        walkthrough=WalkthroughResult(summary="Changes the contract."),
        coverage_manifest=_manifest(
            _accepted(sensitive, secrets[0], secrets[1], reason),
            _accepted(second, secrets[0], secrets[1], reason),
            _accepted(public, "acme/api", "api.py", public.body),
        ),
    )
    provider, manifest = await publish(result)

    final_audit = provider.update_comment.await_args.args[2]
    review = provider.post_review.await_args.args[1]
    published = [
        final_audit,
        provider.update_pr_description.await_args.args[1],
        review.summary,
        format_key_issues(review.key_issues),
        *(format_comment_body(c) for c in review.comments),
    ]
    for body in published:
        assert all(secret not in body for secret in secrets), body
    assert len({c.title for c in review.comments}) == 3
    assert "Add the local guard." in format_comment_body(review.comments[-1])
    assert (
        "All candidate verdicts and sources" in final_audit and "**New findings:** 3" in final_audit
    )
    assert (
        manifest["findings"][0]["title"] == sensitive.title
        and manifest["findings"][0]["body"] == sensitive.body
    )
    original = manifest["finding_verification"]["verdicts"][0]
    assert original["reason"] == reason and original["sources"][0]["repository"] == secrets[0]
    assert manifest["technical_verdict"]["counts"]["new"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("severity", "score"), [(Severity.WARNING, 3), (Severity.BLOCKER, 2)])
async def test_accepted_unanchorable_range_remains_visible_for_action(publish, severity, score):
    comment = _comment("Missing guard in final range", "The resulting operation is unsafe.", end=6)
    comment.severity = severity
    reason = "The exact local implementation lacks the guard."
    result = ReviewResult(
        comments=[comment],
        coverage_manifest=_manifest(_accepted(comment, "acme/api", "api.py", reason)),
    )
    provider, manifest = await publish(result, deferred_notes=[])
    concluded = provider.finish_check_run.await_args
    assert concluded.kwargs["title"] == "Code Review Completed with Findings"

    verdict = manifest["technical_verdict"]
    assert verdict["counts"] == {"new": 0, "pending": 1, "discarded": 0, "prior": 0}
    assert verdict["score"] == score and "anchor" in verdict["reason"].lower()
    record = manifest["finding_verification"]["verdicts"][0]
    assert record["disposition"] == "accepted" and record["reason"] == reason
    assert (
        record["publication_status"] == "unanchorable"
        and "anchor" in record["publication_reason"].lower()
    )
    report = provider.update_comment.await_args.args[2]
    assert "**Pending evidence:** 1" in report and "**New findings:** 0" in report
    assert comment.title in report and "anchor" in report.lower()
    provider.post_review.assert_not_awaited()


@pytest.mark.asyncio
async def test_v3_public_narrative_does_not_receive_foreign_specialist_notes(publish):
    comment = _comment("Consumer breaks", "Evidence from the private-only account.")
    result = ReviewResult(
        comments=[comment],
        reviewed_files=1,
        reviewed_paths=["api.py"],
        coverage_manifest=_manifest(
            _accepted(comment, "acme/private-client", "secret/consumer.py", comment.body)
        ),
    )
    unsafe_notes = [
        {"role": "user", "content": "Specialist found private-only account in acme/private-client."}
    ]
    provider, manifest = await publish(result, deferred_notes=unsafe_notes)
    queued = provider.queued_report.call_args.args[1]
    assert queued["messages"] and queued["technical_counts"]["findings"] == 1
    assert all(
        "private-only" not in message["content"] and "acme/private-client" not in message["content"]
        for message in queued["messages"]
    )
