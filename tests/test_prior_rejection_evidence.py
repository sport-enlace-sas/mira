from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.core import passes, threads
from mira.core.related_review_context import RelatedContext
from mira.models import BotThreadRecord, FixVerification, PRInfo


@pytest.mark.asyncio
@pytest.mark.parametrize("grounded", [True, False])
async def test_prior_rejection_requires_reinspection_before_closing(monkeypatch, grounded):
    pr = PRInfo(
        "Review",
        "",
        "main",
        "topic",
        "https://github.com/org/repo/pull/1",
        1,
        "org",
        "repo",
        head_sha="a" * 40,
    )
    thread = BotThreadRecord("thread", "source.ts", 1, "**Missing guard**", False)
    provider = SimpleNamespace(
        get_file_content=AsyncMock(return_value="run(value)"),
        get_pr_info=AsyncMock(return_value=pr),
        resolve_threads=AsyncMock(return_value=1),
    )
    monkeypatch.setattr(threads, "_approved_exact_thread_decisions", lambda *_: {})
    monkeypatch.setattr(
        threads,
        "verify_fix_decisions",
        AsyncMock(
            return_value={
                "thread": FixVerification(
                    "thread", "rejected_false_positive", "The caller needs inspection."
                )
            }
        ),
    )
    ref = RelatedContext(
        "org/repo", pr.head_sha, "caller.ts", "8: validate(value)", "reference", "validate", 8
    )
    lookup = AsyncMock(return_value=([ref], "searched") if grounded else ([], "no_matches"))
    cite = {"repository": "org/repo", "sha": pr.head_sha, "path": "caller.ts", "line": 8}
    grade = AsyncMock(
        return_value=[
            {"disposition": "discarded", "reason": "Caller validates first.", "sources": [cite]}
        ]
    )
    monkeypatch.setattr(passes, "grade_finding_sources", grade)
    _, resolved, remaining, decisions = await threads.resolve_verified_threads(
        provider,
        None,
        pr,
        "mira",
        False,
        adaptive_audit=True,
        records=[thread],
        focused=True,
        rejection_lookup=lookup,
    )
    lookup.assert_awaited_once()
    if grounded:
        assert not remaining and resolved == 1
        assert decisions[0].status == "rejected_false_positive" and list(decisions[0].sources) == [
            cite
        ]
        grade.assert_awaited_once()
    else:
        assert resolved == 0 and remaining[0].thread_id == "thread"
        assert decisions[0].status == "unverifiable"
        assert "caller" in decisions[0].evidence.lower()
        grade.assert_not_awaited()
        provider.resolve_threads.assert_not_awaited()


@pytest.mark.asyncio
async def test_unreadable_thread_inventory_caps_score_on_completed_diff(monkeypatch, tmp_path):
    from mira.ai.api import get_store
    from mira.ai.audit import AuditWriter, ReviewTrace
    from mira.config import MiraConfig
    from mira.core import engine as module
    from mira.dashboard import api as dashboard
    from mira.dashboard.db import AppDatabase
    from mira.models import ReviewResult

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "index"))
    db = AppDatabase(str(tmp_path / "mira.db"))
    monkeypatch.setattr(dashboard, "_app_db", db)
    monkeypatch.setattr(module, "_load_review_lineage", lambda *a, **kw: ("", False))
    pr = PRInfo(
        "Review",
        "",
        "main",
        "topic",
        "https://github.com/org/repo/pull/1",
        1,
        "org",
        "repo",
        head_sha="a" * 40,
        base_sha="b" * 40,
    )
    provider = AsyncMock()
    provider.get_review_snapshot = None
    provider.get_all_bot_threads.side_effect = RuntimeError("GitHub temporarily unavailable")
    provider.get_pr_diff.return_value = (
        "diff --git a/api.py b/api.py\n--- a/api.py\n+++ b/api.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    provider.find_bot_comment.return_value = 10
    config = MiraConfig()
    config.review.full_revalidation_on_synchronize = config.review.exact_coverage = True
    config.review.overlap.enabled = False
    writer = AuditWriter(get_store(db))
    trace = ReviewTrace(writer, 3, 1, 1)
    engine = module.ReviewEngine(
        config=config,
        llm=MagicMock(),
        provider=provider,
        bot_name="mira",
        trace=trace,
        installation_id=1,
    )
    result = ReviewResult(coverage_manifest={"files": [{"status": "reviewed", "path": "api.py"}]})
    monkeypatch.setattr(engine, "_review_diff_internal", AsyncMock(return_value=result))
    try:
        await engine.review_pr(pr.url, pr_info=pr)
        m = result.coverage_manifest
        assert m["technical_verdict"]["score"] <= 3
        assert m["finding_verification"]["prior_inventory"] == "unavailable"
        assert "prior PR threads" in m["technical_verdict"]["reason"]
        assert result.verification_pending and engine._check_status_key(pr, result) == "incomplete"
    finally:
        await engine.cancel_background_tasks()
        await writer.close()
