"""Tests for review engine."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mira.ai.audit import ReviewTrace
from mira.config import MiraConfig
from mira.core import engine as engine_mod
from mira.core.diff_parser import parse_diff
from mira.core.engine import (
    ReviewEngine,
    _clamp_confidence_to_findings,
    _diff_line_map,
    _drop_orphan_key_issues,
    _drop_unanchorable_comments,
    _restrict_diff_to_paths,
    _security_relevant_files,
    _select_review_lineage,
)
from mira.core.passes import PassResult
from mira.core.threads import _extract_sections
from mira.exceptions import ProviderError, ReviewSnapshotChanged
from mira.llm.provider import LLMProvider
from mira.models import (
    WALKTHROUGH_MARKER,
    BotThreadRecord,
    ChunkFailure,
    FileChangeType,
    FileDiff,
    HunkInfo,
    KeyIssue,
    PRInfo,
    ReviewChunk,
    ReviewComment,
    ReviewResult,
    Severity,
    UnresolvedThread,
    WalkthroughConfidenceScore,
    WalkthroughResult,
)


def _empty_filediff(path: str) -> FileDiff:
    return FileDiff(
        path=path,
        change_type=FileChangeType.MODIFIED,
        language="",
        added_lines=0,
        deleted_lines=0,
        hunks=[],
    )


@pytest.mark.parametrize("delivery_state", ["historical", "became_current", "github_unavailable"])
async def test_unassigned_corporate_history_persists_its_manifest_without_moving_the_live_cursor(
    mock_provider, mock_llm, tmp_path, monkeypatch, delivery_state
):
    from pathlib import Path

    import yaml

    from mira.ai.api import get_store
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
    from mira.dashboard import api
    from mira.dashboard.db import AppDatabase

    policy_path = Path(__file__).resolve().parents[1] / "deploy/inlaze-advisory.yaml"
    config = MiraConfig.model_validate(yaml.safe_load(policy_path.read_text()))
    assert not config.review.adaptive_audit
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "index"))
    db = AppDatabase(str(tmp_path / "review.db"))
    monkeypatch.setattr(api, "_app_db", db)
    store = get_store(db)
    old = mock_provider.get_pr_info.return_value
    live = "f" * 40
    db.set_last_reviewed_sha(old.owner, old.repo, old.number, live, platform="github")
    # Simulate an optional index outage as well: the live cursor must stay fenced on every path.
    monkeypatch.setattr(
        engine_mod.IndexStore, "open", MagicMock(side_effect=OSError("index offline"))
    )
    mock_provider.get_review_snapshot.return_value = ReviewSnapshot(
        "", (ChangedPath("build.bin"),), (("build.bin", "Generated"),), "c" * 40, route_files=()
    )
    trace = ReviewTrace(SimpleNamespace(store=store, submit=MagicMock()), 741, 1, 4)
    engine = ReviewEngine(
        config=config,
        llm=mock_llm,
        provider=mock_provider,
        trace=trace,
        installation_id=20,
        can_publish=lambda: False,
        historical_delivery_guard=lambda: True,
        private_delivery_guard=lambda: True,
    )
    original = engine._review_pr

    async def after_technical_delivery(*args, **kwargs):
        result = await original(*args, **kwargs)
        # A concurrent reopen or failed live read arrives after the last
        # opportunity to create the GitHub check and comment.
        engine._can_publish = lambda: delivery_state == "became_current"
        engine._historical_delivery_allowed = lambda: delivery_state == "historical"
        return result

    monkeypatch.setattr(engine, "_review_pr", after_technical_delivery)
    result = await engine.review_pr(old.url, pr_info=old)
    manifest = store.review_coverage(result.coverage_manifest["id"])
    assert (manifest["job_id"], manifest["base_sha"], manifest["head_sha"]) == (
        741,
        old.base_sha,
        old.head_sha,
    )
    assert manifest["counts"]["ignored"] == 1
    assert result.needs_publication_on_return
    assert db.get_last_reviewed_sha(old.owner, old.repo, old.number, platform="github") == live
    mock_provider.post_comment.assert_not_awaited()
    mock_provider.post_review.assert_not_awaited()
    trace.finish("completed")
    monkeypatch.setattr(engine, "_review_pr", original)
    mock_provider.start_check_run.return_value = 57
    mock_provider.find_bot_comment.side_effect = [None, 78]
    engine.restore_private_report = True
    engine._can_publish = lambda: True
    engine._historical_delivery_allowed = lambda: False
    engine.trace = ReviewTrace(SimpleNamespace(store=store, submit=MagicMock()), 741, 2, 1)
    monkeypatch.setattr(engine_mod, "_load_review_lineage", lambda *_a, **_kw: (live, True))
    restored = await engine.review_pr(old.url, pr_info=old)
    assert not restored.needs_publication_on_return
    mock_provider.start_check_run.assert_awaited_once()
    mock_provider.post_comment.assert_awaited()
    assert (restored.coverage_manifest["base_sha"], restored.coverage_manifest["head_sha"]) == (
        old.base_sha,
        old.head_sha,
    )
    assert store.review_coverage(manifest["id"])["job_id"] == 741
    engine.trace.finish("completed")
    mock_provider.get_review_snapshot = None
    with pytest.raises(RuntimeError, match="immutable GitHub snapshot"):
        await engine.review_pr(old.url, pr_info=old)


def test_product_preview_examples_cover_distinct_reviewed_flows():
    from mira.core.engine import _initial_behavior_summary

    notes = {
        0: {"flow": "payments", "change": "Staff can classify payment errors."},
        1: {"flow": "payments", "change": "Staff can preview three messages."},
        2: {"flow": "identity", "change": "Accounts can reset their password."},
        3: {"flow": "registration", "change": "Players can sign up."},
    }
    groups = [
        {"flow": "payments", "status": "reviewed"},
        {"flow": "registration", "status": "failed"},
        {"flow": "identity", "status": "reviewed"},
    ]
    assert _initial_behavior_summary(notes, groups) == (
        "Two verified changes: Staff can classify payment errors. Accounts can reset their password."
    )


class TestSecurityFileFilter:
    """The security pass narrows its input so the LLM isn't drowned in non-code files."""

    def test_drops_migrations_specs_styles_lockfiles(self):
        files = [
            _empty_filediff("app/controllers/embed_controller.rb"),
            _empty_filediff("app/assets/javascripts/embed.js"),
            _empty_filediff("db/migrate/20131217174004_create_topic_embeds.rb"),
            _empty_filediff("spec/controllers/embed_controller_spec.rb"),
            _empty_filediff("app/assets/stylesheets/embed.css.scss"),
            _empty_filediff("Gemfile.lock"),
            _empty_filediff("CHANGELOG.md"),
        ]
        keep = [k.path for k in _security_relevant_files(files)]
        assert "app/controllers/embed_controller.rb" in keep
        assert "app/assets/javascripts/embed.js" in keep
        # Migrations are no longer stripped — DDL can contain security-relevant logic.
        assert "db/migrate/20131217174004_create_topic_embeds.rb" in keep
        assert all("spec/" not in p for p in keep)
        assert all(not p.endswith(".scss") for p in keep)
        assert all(not p.endswith(".lock") for p in keep)
        assert all(not p.endswith(".md") for p in keep)

    def test_drops_test_files_by_suffix(self):
        files = [
            _empty_filediff("src/auth.go"),
            _empty_filediff("src/auth_test.go"),
            _empty_filediff("src/auth.test.ts"),
            _empty_filediff("src/login.spec.tsx"),
        ]
        keep = [k.path for k in _security_relevant_files(files)]
        assert keep == ["src/auth.go"]

    def test_keeps_app_code_unchanged(self):
        files = [
            _empty_filediff("src/middleware.py"),
            _empty_filediff("api/views.py"),
            _empty_filediff("frontend/login.tsx"),
        ]
        keep = [k.path for k in _security_relevant_files(files)]
        assert keep == ["src/middleware.py", "api/views.py", "frontend/login.tsx"]

    def test_agent_instructions_and_workflows_share_the_existing_security_pass(self):
        eligible = [
            "packages/billing/AGENTS.md",
            ".github/copilot-instructions.md",
            ".github/prompts/review.prompt.md",
            ".github/workflows/review.yml",
            "src/llm/prompts/templates/review.txt",
        ]
        ordinary_docs = [
            "docs/overview.md",
            "docs/prompts/templates/example.txt",
            "src/llm/prompts/templates/README.md",
            "tests/fixtures/sample/AGENTS.md",
        ]
        files = [_empty_filediff(path) for path in eligible + ordinary_docs]
        assert [f.path for f in _security_relevant_files(files)] == eligible


_WALKTHROUGH_LLM_RESPONSE = json.dumps(
    {
        "summary": "PR walkthrough summary.",
        "change_groups": [
            {
                "label": "Core",
                "files": [
                    {"path": "src/utils.py", "change_type": "added", "description": "New utils"},
                ],
            },
        ],
        "sequence_diagram": None,
    }
)


@pytest.fixture
def mock_llm(sample_llm_response_text: str) -> LLMProvider:
    llm = MagicMock(spec=LLMProvider)
    # Tool-calling methods used by engine
    llm.walkthrough = AsyncMock(return_value=_WALKTHROUGH_LLM_RESPONSE)
    llm.review = AsyncMock(return_value=sample_llm_response_text)

    async def _tool_call(messages, tools, temperature=None, force_tool=None):
        tool = force_tool or tools[0]["function"]["name"]
        if tool == "submit_review":
            # Security and dependency passes: a clean, empty submission, so
            # they complete instead of being recorded as failed passes.
            return (
                '{"comments": [], "key_issues": [], "summary": "", '
                '"metadata": {"reviewed_files": 0}}'
            )
        # Self-critique and anything else stay unscripted: the engine keeps
        # the drafted comments when the critic call fails.
        raise RuntimeError(f"{tool} is not scripted in this fixture")

    llm.complete_with_tools = AsyncMock(side_effect=_tool_call)
    # Legacy JSON-mode method used by verify_fixes, summarization
    llm.complete = AsyncMock(return_value=sample_llm_response_text)
    llm.count_tokens = MagicMock(return_value=100)
    llm.usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    return llm


@pytest.fixture
def mock_provider(sample_diff_text: str) -> AsyncMock:
    provider = AsyncMock()
    provider.get_pr_info.return_value = PRInfo(
        title="Test PR",
        description="Test description",
        base_branch="main",
        head_branch="feature",
        url="https://github.com/test/repo/pull/1",
        number=1,
        owner="test",
        repo="repo",
        head_sha="a" * 40,
        base_sha="b" * 40,
    )
    provider.get_pr_diff.return_value = sample_diff_text
    provider.post_review = AsyncMock()
    provider.post_comment = AsyncMock()
    provider.find_bot_comment = AsyncMock(return_value=None)
    provider.update_comment = AsyncMock()
    provider.get_unresolved_bot_threads = AsyncMock(return_value=[])
    provider.get_all_bot_threads = AsyncMock(return_value=[])
    return provider


class TestReviewEngine:
    @pytest.mark.asyncio
    async def test_historical_route_lookup_uses_only_the_reviewed_head_when_needed(
        self, mock_llm, mock_provider
    ):
        from mira.core.review_snapshot import ChangedPath, ReviewSnapshot

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        pr = mock_provider.get_pr_info.return_value
        page = "apps/frontends/bo/src/app/settings/providers/page.tsx"
        web_paths = (ChangedPath("apps/frontends/bo/src/navigation.ts"),)
        api_paths = (ChangedPath("apps/backends/api/src/payments.ts"),)
        mock_provider.get_repo_tree.return_value = [page, "src/readme.md"]

        engine._review_snapshot = ReviewSnapshot("", web_paths, (), "c" * 40, route_files=())
        assert await engine._registered_review_pages(pr) == ()
        engine._review_snapshot = ReviewSnapshot("", api_paths, (), "c" * 40)
        assert await engine._registered_review_pages(pr) == ()
        engine._review_snapshot = ReviewSnapshot("", web_paths, (), "c" * 40)
        engine._agentic_repo_tree = [page]
        assert await engine._registered_review_pages(pr) == (page,)
        mock_provider.get_repo_tree.assert_not_awaited()
        engine._agentic_repo_tree = []
        assert await engine._registered_review_pages(pr) == (page,)
        mock_provider.get_repo_tree.assert_awaited_once_with(pr, pr.head_sha)
        mock_provider.get_repo_tree.side_effect = RuntimeError("tree unavailable")
        assert await engine._registered_review_pages(pr) == ()

    @pytest.mark.asyncio
    async def test_security_failure_is_visible_while_review_is_still_running(
        self,
        mock_llm,
        sample_diff_text,
        monkeypatch,
    ):
        review_started = asyncio.Event()
        security_done = asyncio.Event()

        async def blocked_review(*args, **kwargs):
            review_started.set()
            await asyncio.Event().wait()

        async def failed_security(*args, **kwargs):
            await review_started.wait()
            security_done.set()
            return PassResult(
                [], [ChunkFailure(chunk_index=0, paths=[], reason="security pass failed")]
            )

        mock_llm.review = AsyncMock(side_effect=blocked_review)
        monkeypatch.setattr(engine_mod, "security_review_pass", failed_security)
        config = MiraConfig()
        config.review.agentic_tools = False
        config.review.security_pass = True
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock()), 55, 1, 1)
        engine = ReviewEngine(config=config, llm=mock_llm, trace=trace)
        review = asyncio.create_task(engine.review_diff(sample_diff_text))
        try:
            await asyncio.wait_for(security_done.wait(), 2)
            stages = {stage["id"]: stage for stage in trace.snapshot()["stages"]}
            assert stages["security"]["status"] == "failed"
            assert stages["review"]["status"] == "running"
        finally:
            review.cancel()
            await asyncio.gather(review, return_exceptions=True)
            await engine.cancel_background_tasks()
            trace.finish("cancelled")

    def test_review_lineage_uses_previous_distinct_sha_on_same_sha_retry(self):
        events = [
            SimpleNamespace(head_sha="new", previous_head_sha="old"),
            SimpleNamespace(head_sha="old", previous_head_sha="older"),
        ]

        previous_sha, current_seen = _select_review_lineage(
            events,
            current_sha="new",
            fallback_sha="new",
        )

        assert previous_sha == "old"
        assert current_seen is True

    @pytest.mark.asyncio
    async def test_review_diff(self, mock_llm: LLMProvider, sample_diff_text: str):
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm)
        result = await engine.review_diff(sample_diff_text)

        assert result.reviewed_files > 0
        assert result.summary != ""
        # walkthrough + review via tool calling
        mock_llm.walkthrough.assert_called_once()
        mock_llm.review.assert_called_once()

    @pytest.mark.asyncio
    async def test_review_pr(self, mock_llm: LLMProvider, mock_provider: AsyncMock):
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.get_pr_info.assert_called_once()
        mock_provider.get_pr_diff.assert_called_once()
        # Should post review since there are comments
        mock_provider.post_review.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arm", "private_consumer", "exact"),
        [
            ("v3", False, True),
            ("v4", False, True),
            ("v3", True, True),
            ("v3", False, False),
            ("v1", False, True),
            ("", False, True),
        ],
        ids=["v3", "v4", "v3-private-consumer", "v3-no-snapshot", "v1", "unassigned"],
    )
    async def test_adaptive_review_finishes_check_before_narrative_is_enqueued(
        self, mock_llm, mock_provider, monkeypatch, arm, sample_diff_text, private_consumer, exact
    ):
        from mira.core.review_snapshot import ChangedPath, ReviewSnapshot

        monkeypatch.setattr(engine_mod, "_load_review_lineage", lambda _info, **kwargs: ("", False))
        mock_provider.find_bot_comment.return_value = 7
        mock_provider.start_check_run.return_value = 19
        order = []

        def finish_check(*args, **kwargs):
            order.append("check")

        mock_provider.finish_check_run.side_effect = finish_check
        mock_provider.update_comment.side_effect = lambda *args: (
            order.append("technical_comment") if "**Narrative:** Pending" in args[2] else None
        )
        store = SimpleNamespace(
            review_report_summaries=lambda _ids: {},
            enqueue_review_report=lambda job_id, entry: order.append((job_id, entry)),
        )
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock(), store=store), 42, 1, 1)
        config = MiraConfig()
        config.review.adaptive_audit = arm == "v3"
        config.review.exact_coverage = exact
        config.review.agentic_tools = False
        mock_provider.get_file_content.return_value = ""
        mock_provider.find_consumer_uses.return_value = []
        mock_provider.get_repo_tree.return_value = []
        change = "Callers can reuse the new helper."
        if private_consumer:
            from mira.core.related_review_context import RelatedContext

            change = "A restricted consumer handles an internal settlement."
            monkeypatch.setattr(
                "mira.dashboard.api._app_db.get_repo",
                lambda *a, **kw: SimpleNamespace(private=True),
            )
            monkeypatch.setattr("mira.index.relationships.RelationshipStore", MagicMock)
            monkeypatch.setattr(
                "mira.core.related_review_context.fetch_related_review_context",
                AsyncMock(
                    return_value=[
                        RelatedContext("other/private", "f" * 40, "src/client.py", change)
                    ]
                ),
            )
        mock_llm.review.return_value = json.dumps(
            {
                "comments": [],
                "summary": "OK",
                "behavior_delta": change,
                "metadata": {"reviewed_files": 1},
            }
        )
        mock_provider.get_review_snapshot.return_value = ReviewSnapshot(
            sample_diff_text,
            tuple(ChangedPath(f.path) for f in parse_diff(sample_diff_text).files),
            (),
            "c" * 40,
        )
        engine = ReviewEngine(
            config=config,
            llm=mock_llm,
            provider=mock_provider,
            trace=trace,
            installation_id=91,
        )
        engine.trial_arm = arm
        inline_overlap = AsyncMock(side_effect=AssertionError("Must be queued"))
        monkeypatch.setattr(engine, "_detect_overlaps_safe", inline_overlap)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_llm.walkthrough.assert_not_awaited()
        assert result.reviewed_files > 0
        assert mock_provider.finish_check_run.await_count == 1
        assert trace.result["conclusion"] in {"success", "findings"}
        assert trace.result["report_url"].endswith("#issuecomment-7")
        inline_overlap.assert_not_awaited()
        assert order[:2] == ["check", "technical_comment"]
        job_id, entry = order[2]
        assert entry["overlap_status"] == "pending"
        assert set(entry["overlap_paths"]) == set(result.reviewed_paths)
        assert job_id == 42 and entry["comment_id"] == 7
        assert entry["pr"]["head_sha"] == "a" * 40
        if private_consumer:
            assert "other/private" in str(mock_llm.review.await_args.args[0])
            assert "initial_product_summary" not in entry
            assert change not in str(entry["messages"])
            assert change not in mock_provider.update_comment.await_args.args[2]
        elif arm in {"v3", "v4"} and exact:
            if arm == "v4":
                assert (entry["review_version"], entry["trial_arm"], entry["compact_report"]) == (
                    "v4",
                    "",
                    True,
                )
            assert entry["initial_product_summary"] == change
            assert change in mock_provider.update_comment.await_args.args[2]
            messages = mock_llm.review.await_args.args[0]
            assert all(
                "Test description" not in m["content"] for m in messages if m["role"] == "system"
            )
            assert any("Test description" in m["content"] for m in messages if m["role"] == "user")
        else:
            assert "initial_product_summary" not in entry
        assert entry["technical_duration_ms"] is not None
        trace.finish("completed")

    @pytest.mark.asyncio
    async def test_adaptive_review_finalizes_its_check_when_archived_during_review(
        self, mock_llm, mock_provider, monkeypatch
    ):
        monkeypatch.setattr(engine_mod, "_load_review_lineage", lambda _info, **kwargs: ("", False))
        mock_provider.find_bot_comment.return_value = 7
        mock_provider.start_check_run.return_value = 19
        enqueue = MagicMock()
        store = SimpleNamespace(
            review_report_summaries=lambda _ids: {}, enqueue_review_report=enqueue
        )
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock(), store=store), 42, 1, 1)
        config = MiraConfig()
        config.review.adaptive_audit = True
        publish = True
        guard_calls = 0

        async def snapshot_guard():
            nonlocal publish, guard_calls
            guard_calls += 1
            if guard_calls == 2:
                publish = False
            return True  # The archived diff itself remains valid.

        engine = ReviewEngine(
            config=config,
            llm=mock_llm,
            provider=mock_provider,
            trace=trace,
            installation_id=91,
            snapshot_guard=snapshot_guard,
            can_publish=lambda: publish,
        )
        await engine.review_pr("https://github.com/test/repo/pull/1")

        check_pr, check_id, conclusion = mock_provider.finish_check_run.await_args.args[:3]
        assert check_pr.head_sha == "a" * 40 and check_id == 19
        assert conclusion in {"success", "neutral"}
        assert trace.result["conclusion"] in {"success", "findings"}
        mock_provider.post_review.assert_not_awaited()
        enqueue.assert_not_called()
        trace.finish("completed")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("existing_comment", [None, 7])
    async def test_archived_audit_edits_only_its_existing_comment_or_keeps_the_report_private(
        self, mock_llm, mock_provider, monkeypatch, existing_comment
    ):
        from mira.core.review_reports import audit_comment_marker

        monkeypatch.setattr(engine_mod, "_load_review_lineage", lambda _info, **kwargs: ("", False))
        mock_provider.find_bot_comment.return_value = existing_comment
        pr_info = mock_provider.get_pr_info.return_value
        expected_marker = audit_comment_marker(pr_info.head_sha, pr_info.base_sha)
        other_marker = audit_comment_marker(pr_info.head_sha, "d" * 40)

        async def edit(pr, comment_id, rewrite, *, expected_author):
            assert pr.base_sha == pr_info.base_sha and comment_id == existing_comment
            assert expected_author == "miracodeai"
            assert rewrite(other_marker + "\n## Audit in progress") is None
            assert rewrite(expected_marker + "\n### Coverage\nOld complete report") is None
            body = rewrite(expected_marker + "\n## Audit in progress")
            assert body.startswith(expected_marker)
            assert "**Narrative:** Pending" in body
            return True

        mock_provider.edit_audit_comment = AsyncMock(side_effect=edit)
        enqueue = MagicMock()
        store = SimpleNamespace(
            review_report_summaries=lambda _ids: {}, enqueue_review_report=enqueue
        )
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock(), store=store), 42, 1, 1)
        config = MiraConfig()
        config.review.adaptive_audit = True
        engine = ReviewEngine(
            config=config,
            llm=mock_llm,
            provider=mock_provider,
            trace=trace,
            installation_id=91,
            can_publish=lambda: False,
            historical_delivery_guard=lambda: True,
            private_delivery_guard=lambda: True,
        )
        await engine.review_pr(pr_info.url, pr_info=pr_info)

        mock_provider.post_comment.assert_not_awaited()
        mock_provider.update_comment.assert_not_awaited()
        mock_provider.post_review.assert_not_awaited()
        mock_provider.start_check_run.assert_not_awaited()
        assert mock_provider.edit_audit_comment.await_count == int(existing_comment is not None)
        enqueue.assert_called_once()
        assert enqueue.call_args.args[1]["comment_id"] == existing_comment
        trace.finish("completed")

    @pytest.mark.asyncio
    async def test_changed_snapshot_closes_progress_without_reviewing_another_sha(
        self,
        mock_llm: LLMProvider,
        mock_provider: AsyncMock,
    ):
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None, 7])
        mock_provider.start_check_run = AsyncMock(return_value=19)
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock()), 42, 1, 1)
        guard = AsyncMock(return_value=False)
        engine = ReviewEngine(
            config=MiraConfig(),
            llm=mock_llm,
            provider=mock_provider,
            trace=trace,
            snapshot_guard=guard,
        )
        with pytest.raises(ReviewSnapshotChanged):
            await engine.review_pr("https://github.com/test/repo/pull/1")
        guard.assert_awaited_once()
        mock_llm.review.assert_not_awaited()
        mock_provider.post_review.assert_not_awaited()
        assert "cancelled or superseded" in mock_provider.update_comment.await_args.args[2]
        assert mock_provider.finish_check_run.await_args.args[1:3] == (19, "neutral")
        assert trace.snapshot()["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_no_post_when_no_comments(self, mock_provider: AsyncMock):
        llm = MagicMock(spec=LLMProvider)
        no_comments = json.dumps(
            {
                "comments": [],
                "summary": "All good!",
                "metadata": {"reviewed_files": 1},
            }
        )
        llm.review = AsyncMock(return_value=no_comments)
        llm.walkthrough = AsyncMock(return_value=_WALKTHROUGH_LLM_RESPONSE)
        llm.complete = AsyncMock(return_value=no_comments)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        engine = ReviewEngine(config=MiraConfig(), llm=llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.post_review.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_diff(self, mock_llm: LLMProvider):
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm)
        result = await engine.review_diff("")
        assert result.reviewed_files == 0
        mock_llm.review.assert_not_called()

    @pytest.mark.asyncio
    async def test_audit_records_drafted_counts(self, mock_llm: LLMProvider, sample_diff_text: str):
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm)
        result = await engine.review_diff(sample_diff_text)
        drafted = [e for e in result.audit if e.get("stage") == "drafted"]
        assert drafted, "expected per-chunk drafted entries in the audit trail"
        assert any(e["chunk"] == "security" for e in drafted)

    @pytest.mark.asyncio
    async def test_review_pr_without_provider_raises(self, mock_llm: LLMProvider):
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm)
        with pytest.raises(RuntimeError, match="provider is required"):
            await engine.review_pr("https://github.com/test/repo/pull/1")

    @pytest.mark.asyncio
    async def test_noise_filtering_applied(self, sample_diff_text: str):
        """Verify that noise filtering reduces comments."""
        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        # Return many low-confidence comments
        low_confidence_response = json.dumps(
            {
                "comments": [
                    {
                        "path": "src/utils.py",
                        "line": i,
                        "severity": "nitpick",
                        "category": "style",
                        "title": f"Style issue {i}",
                        "body": "Minor style concern",
                        "confidence": 0.3,
                    }
                    for i in range(1, 11)
                ],
                "summary": "Many minor issues",
                "metadata": {"reviewed_files": 1},
            }
        )
        llm.review = AsyncMock(return_value=low_confidence_response)
        llm.walkthrough = AsyncMock(return_value=_WALKTHROUGH_LLM_RESPONSE)
        llm.complete = AsyncMock(return_value=low_confidence_response)

        config = MiraConfig()
        engine = ReviewEngine(config=config, llm=llm)
        result = await engine.review_diff(sample_diff_text)

        # All comments have confidence 0.3 < default threshold 0.7
        assert len(result.comments) == 0

    @pytest.mark.asyncio
    async def test_diff_files_passed_to_convert(self, mock_llm: LLMProvider, sample_diff_text: str):
        """Fix 1: convert_to_review_comments receives diff_files for existing_code validation."""
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm)

        with patch(
            "mira.core.engine.convert_to_review_comments",
            wraps=__import__(
                "mira.llm.response_parser", fromlist=["convert_to_review_comments"]
            ).convert_to_review_comments,
        ) as mock_convert:
            await engine.review_diff(sample_diff_text)
            assert mock_convert.call_count >= 1
            # Verify diff_files kwarg was passed (not None)
            _, kwargs = mock_convert.call_args
            assert "diff_files" in kwargs
            assert kwargs["diff_files"] is not None
            assert len(kwargs["diff_files"]) > 0

    @pytest.mark.asyncio
    async def test_chunk_parse_error_continues(self, sample_diff_text: str):
        """Fix 2: A ResponseParseError in one chunk doesn't discard other chunks."""
        good_response = json.dumps(
            {
                "comments": [
                    {
                        "path": "src/utils.py",
                        "line": 9,
                        "severity": "warning",
                        "category": "security",
                        "title": "Shell injection",
                        "body": "Using shell=True is dangerous.",
                        "confidence": 0.95,
                    }
                ],
                "summary": "Found issues.",
                "metadata": {"reviewed_files": 1},
            }
        )

        review_call_count = 0

        async def _review_side_effect(messages):
            nonlocal review_call_count
            review_call_count += 1
            if review_call_count == 1:
                return good_response  # first review chunk
            # Subsequent calls return garbage that will fail parsing
            return "NOT VALID JSON {{{"

        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=50)
        llm.walkthrough = AsyncMock(
            return_value=json.dumps({"summary": "walkthrough", "change_groups": []})
        )
        llm.review = AsyncMock(side_effect=_review_side_effect)
        llm.complete = AsyncMock(return_value=good_response)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        # Force two chunks by setting a very low token limit
        config = MiraConfig()
        config.llm.max_context_tokens = 100
        config.filter.confidence_threshold = 0.0

        engine = ReviewEngine(config=config, llm=llm)
        result = await engine.review_diff(sample_diff_text)

        # Should still have comments from the successful chunk
        assert result.reviewed_files > 0
        # The pipeline completed without raising

    @pytest.mark.asyncio
    async def test_max_diff_size_truncates(self, mock_llm: LLMProvider, sample_diff_text: str):
        """Fix 4: Diffs exceeding max_diff_size are truncated."""
        config = MiraConfig()
        config.review.max_diff_size = 50  # Very small limit

        engine = ReviewEngine(config=config, llm=mock_llm)
        # Should not raise — truncation is graceful
        result = await engine.review_diff(sample_diff_text)
        # With a 50-char truncation the diff likely has no parseable files
        assert result is not None

    @pytest.mark.asyncio
    async def test_max_diff_size_skips_low_priority_files(self, mock_llm: LLMProvider):
        """When the diff exceeds the size cap, low-priority files get skipped
        (not silently truncated mid-hunk) and recorded in result.skipped_paths
        so the walkthrough banner can surface them."""
        # Build two files with substantial hunks so the per-hunk size matters.
        # Use a low priority + high priority pair so we can verify priority
        # determines who gets dropped.
        big_hunk = "+" + "x" * 500 + "\n"
        sensitive = (
            "diff --git a/src/auth/jwt.py b/src/auth/jwt.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n+++ b/src/auth/jwt.py\n"
            "@@ -0,0 +1,1 @@\n" + big_hunk
        )
        readme = (
            "diff --git a/README.md b/README.md\n"
            "new file mode 100644\n"
            "--- /dev/null\n+++ b/README.md\n"
            "@@ -0,0 +1,1 @@\n" + big_hunk
        )
        big_diff = sensitive + readme

        config = MiraConfig()
        # Cap small enough that only one file fits.
        config.review.max_diff_size = 600
        config.filter.confidence_threshold = 0.0

        engine = ReviewEngine(config=config, llm=mock_llm)
        result = await engine.review_diff(big_diff)

        # The auth file is sensitive → priority-ranked first → reviewed.
        # The README is low-priority → skipped.
        assert result.reviewed_files == 1
        assert "src/auth/jwt.py" in result.reviewed_paths
        assert "README.md" in result.skipped_paths

    @pytest.mark.asyncio
    async def test_include_summary_false(self, mock_llm: LLMProvider, sample_diff_text: str):
        """Fix 4: When include_summary is False, summary is empty."""
        config = MiraConfig()
        config.review.include_summary = False

        engine = ReviewEngine(config=config, llm=mock_llm)
        result = await engine.review_diff(sample_diff_text)
        assert result.summary == ""

    @pytest.mark.asyncio
    async def test_include_summary_true_default(self, mock_llm: LLMProvider, sample_diff_text: str):
        """Fix 4: Default include_summary=True produces a non-empty summary."""
        config = MiraConfig()
        assert config.review.include_summary is True

        engine = ReviewEngine(config=config, llm=mock_llm)
        result = await engine.review_diff(sample_diff_text)
        assert result.summary != ""

    @pytest.mark.asyncio
    async def test_walkthrough_enabled(self, mock_llm: LLMProvider, sample_diff_text: str):
        """Walkthrough is generated when enabled (default)."""
        config = MiraConfig()
        assert config.review.walkthrough is True

        engine = ReviewEngine(config=config, llm=mock_llm)
        result = await engine.review_diff(sample_diff_text)
        assert result.walkthrough is not None
        assert isinstance(result.walkthrough, WalkthroughResult)
        assert result.walkthrough.summary != ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enabled", [False, True])
    @pytest.mark.parametrize("retry", [False, True])
    @pytest.mark.parametrize("mode", ["diff", "pr"])
    async def test_walkthrough_diagram_setting_is_enforced(
        self, mock_llm, mock_provider, sample_diff_text, enabled, retry, mode
    ):
        response = json.loads(_WALKTHROUGH_LLM_RESPONSE)
        response["sequence_diagram"] = 'graph LR\n  a["Input"] --> b["Output"]'
        raw = json.dumps(response)
        mock_llm.walkthrough.side_effect = ["{}", raw] if retry else [raw]
        mock_provider.get_all_bot_threads.return_value = []
        mock_provider.find_bot_comment.return_value = 42
        config = MiraConfig()
        config.review.walkthrough_sequence_diagram = enabled
        config.review.security_pass = False
        config.review.self_critique = False
        config.review.include_summary = False
        config.review.code_context = False
        config.review.overlap.enabled = False
        engine = ReviewEngine(config=config, llm=mock_llm, provider=mock_provider)

        result = (
            await engine.review_diff(sample_diff_text)
            if mode == "diff"
            else await engine.review_pr("https://github.com/test/repo/pull/1")
        )

        assert result.walkthrough is not None
        assert result.walkthrough.summary == response["summary"]
        assert result.walkthrough.sequence_diagram == (
            response["sequence_diagram"] if enabled else None
        )
        assert ("```mermaid" in result.walkthrough.to_markdown()) is enabled
        assert mock_llm.walkthrough.await_count == (2 if retry else 1)
        if mode == "pr":
            bodies = [call.args[2] for call in mock_provider.update_comment.call_args_list]
            placeholder, final = bodies
            assert "Reviewing this PR" in placeholder
            assert "```mermaid" not in placeholder
            assert "## Mira Audit ·" in final
            assert "Reviewing this PR" not in final
            assert ("```mermaid" in final) is enabled

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_response", ["{}", '{"summary":"Changes.</invoke>"}'])
    async def test_walkthrough_retries_invalid_content(
        self, mock_llm: LLMProvider, sample_diff_text: str, bad_response: str
    ):
        mock_llm.walkthrough.side_effect = [bad_response, _WALKTHROUGH_LLM_RESPONSE]
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm)

        result = await engine.review_diff(sample_diff_text)

        assert result.walkthrough is not None
        assert result.walkthrough.summary == "PR walkthrough summary."
        assert mock_llm.walkthrough.await_count == 2
        retry_messages = mock_llm.walkthrough.call_args.args[0]
        assert retry_messages[-1]["role"] == "user"
        # The correction names the problem and the mandatory fields.
        assert "non-empty `summary`" in retry_messages[-1]["content"]
        assert "`confidence_score`" in retry_messages[-1]["content"]
        assert result.reviewed_files > 0

    @pytest.mark.asyncio
    async def test_walkthrough_gets_two_corrective_retries(
        self, mock_llm: LLMProvider, sample_diff_text: str
    ):
        """A model that drops the summary twice in a row still gets a third chance."""
        mock_llm.walkthrough.side_effect = [
            "{}",
            '{"change_groups": []}',
            _WALKTHROUGH_LLM_RESPONSE,
        ]
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm)

        result = await engine.review_diff(sample_diff_text)

        assert result.walkthrough is not None
        assert mock_llm.walkthrough.await_count == 3

    @pytest.mark.asyncio
    async def test_invalid_walkthrough_finalizes_placeholder_with_notice(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        mock_llm.walkthrough.return_value = "{}"
        mock_provider.find_bot_comment.side_effect = lambda *_: (
            42 if mock_provider.post_comment.called else None
        )
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)

        result = await engine.review_pr("https://github.com/owner/repo/pull/42")

        # First call plus two corrective retries, then the review goes on without it.
        assert mock_llm.walkthrough.await_count == 3
        assert result.walkthrough is None
        assert result.reviewed_files > 0
        bodies = [c.args[2] for c in mock_provider.update_comment.call_args_list]
        assert any("Walkthrough was not generated." in body for body in bodies)
        assert not any("files reviewed" in body for body in bodies)

    @pytest.mark.asyncio
    async def test_walkthrough_disabled(self, sample_llm_response_text: str, sample_diff_text: str):
        """Walkthrough is skipped when disabled."""
        llm = MagicMock(spec=LLMProvider)
        llm.review = AsyncMock(return_value=sample_llm_response_text)
        llm.walkthrough = AsyncMock(return_value=_WALKTHROUGH_LLM_RESPONSE)
        llm.complete = AsyncMock(return_value=sample_llm_response_text)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        config = MiraConfig()
        config.review.walkthrough = False

        engine = ReviewEngine(config=config, llm=llm)
        result = await engine.review_diff(sample_diff_text)
        assert result.walkthrough is None
        # No walkthrough call
        llm.walkthrough.assert_not_called()

    @pytest.mark.asyncio
    async def test_walkthrough_failure_continues(
        self, sample_llm_response_text: str, sample_diff_text: str
    ):
        """Walkthrough failure does not block the review."""
        llm = MagicMock(spec=LLMProvider)
        llm.walkthrough = AsyncMock(side_effect=RuntimeError("LLM exploded"))
        llm.review = AsyncMock(return_value=sample_llm_response_text)
        llm.complete = AsyncMock(return_value=sample_llm_response_text)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        config = MiraConfig()
        engine = ReviewEngine(config=config, llm=llm)
        result = await engine.review_diff(sample_diff_text)

        # Walkthrough failed but review still succeeded
        assert result.walkthrough is None
        assert result.reviewed_files > 0

    @pytest.mark.asyncio
    async def test_walkthrough_posted_before_review(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """Walkthrough placeholder + update happen before inline review posts."""
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        # Placeholder post + final walkthrough post (find_bot_comment mocked to None)
        assert mock_provider.post_comment.call_count >= 1
        mock_provider.post_review.assert_called_once()

    def _comment(self, severity: Severity) -> ReviewComment:
        return ReviewComment(
            path="x.py",
            line=1,
            end_line=None,
            severity=severity,
            category="other",
            title="t",
            body="b",
            confidence=0.9,
        )

    def test_clamp_blocker_forces_score_two(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=5,
                label="Safe",
                reason="looks fine",
            ),
        )
        _clamp_confidence_to_findings(wt, [self._comment(Severity.BLOCKER)])
        assert wt.confidence_score.score == 2
        assert wt.confidence_score.label == "Do not merge"
        assert "1 blocker" in wt.confidence_score.reason

    def test_clamp_many_warnings_forces_score_three(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=5,
                label="Safe",
                reason="looks fine",
            ),
        )
        _clamp_confidence_to_findings(
            wt,
            [self._comment(Severity.WARNING) for _ in range(3)],
        )
        assert wt.confidence_score.score == 3
        assert wt.confidence_score.label == "Needs review"

    def test_clamp_does_not_raise_score(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=1,
                label="Major concerns",
                reason="existing",
            ),
        )
        _clamp_confidence_to_findings(wt, [])
        # No findings and LLM already scored low → leave as-is.
        assert wt.confidence_score.score == 1
        assert wt.confidence_score.label == "Major concerns"

    def test_clamp_no_comments_says_no_issues(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=4,
                label="Safe with minor fixes",
                reason="well tested",
            ),
        )
        _clamp_confidence_to_findings(wt, [])
        # Nothing survived filtering/self-critique: recompute from what posted.
        assert wt.confidence_score.label == "No issues to flag"
        assert wt.confidence_score.score == 5
        assert wt.confidence_score.reason == "No issues found in the reviewed changes."

    def test_clamp_comments_keep_llm_label(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=4,
                label="Safe with minor fixes",
                reason="r",
            ),
        )
        _clamp_confidence_to_findings(wt, [self._comment(Severity.SUGGESTION)])
        assert wt.confidence_score.label == "Safe with minor fixes"

    def test_clamp_blocker_beats_warnings(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=4,
                label="Safe with fixes",
                reason="r",
            ),
        )
        comments = [
            self._comment(Severity.BLOCKER),
            self._comment(Severity.WARNING),
            self._comment(Severity.WARNING),
            self._comment(Severity.WARNING),
        ]
        _clamp_confidence_to_findings(wt, comments)
        # Blocker rule wins — score should be 2, not 3.
        assert wt.confidence_score.score == 2
        assert "1 blocker" in wt.confidence_score.reason

    def test_clamp_no_op_when_findings_match(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=2,
                label="Major concerns",
                reason="original",
            ),
        )
        _clamp_confidence_to_findings(wt, [self._comment(Severity.BLOCKER)])
        # Already ≤ 2 → don't overwrite the LLM's more detailed reason.
        assert wt.confidence_score.score == 2
        assert wt.confidence_score.reason == "original"

    def test_clamp_no_confidence_score_noop(self):
        wt = WalkthroughResult(confidence_score=None)
        # Should not crash.
        _clamp_confidence_to_findings(wt, [self._comment(Severity.BLOCKER)])
        assert wt.confidence_score is None

    def test_clamp_failed_review_never_says_no_issues(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(score=5, label="Safe", reason="r"),
        )
        _clamp_confidence_to_findings(wt, [], failed_chunks=1, total_chunks=1)
        # Nothing posted because the only chunk failed: that is not a clean PR.
        assert wt.confidence_score.score == 3
        assert wt.confidence_score.label == "Review incomplete"
        assert "could not complete" in wt.confidence_score.reason
        assert "review-rest" in wt.confidence_score.reason

    def test_clamp_partial_failure_caps_score_and_counts_chunks(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(score=5, label="Safe", reason="r"),
        )
        _clamp_confidence_to_findings(
            wt, [self._comment(Severity.SUGGESTION)], failed_chunks=1, total_chunks=3
        )
        assert wt.confidence_score.score == 3
        assert wt.confidence_score.label == "Review incomplete"
        assert "1 of 3 review chunks failed" in wt.confidence_score.reason

    def test_clamp_security_failure_marks_incomplete(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(score=4, label="Safe", reason="r"),
        )
        _clamp_confidence_to_findings(wt, [], security_failed=True)
        assert wt.confidence_score.score == 3
        assert wt.confidence_score.label == "Review incomplete"
        assert "security pass" in wt.confidence_score.reason

    def test_clamp_blocker_beats_failed_chunks(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(score=5, label="Safe", reason="r"),
        )
        _clamp_confidence_to_findings(
            wt, [self._comment(Severity.BLOCKER)], failed_chunks=1, total_chunks=2
        )
        # A known blocker is the stronger statement about the PR.
        assert wt.confidence_score.score == 2
        assert wt.confidence_score.label == "Do not merge"

    def test_clamp_failed_chunks_leave_low_scores_alone(self):
        wt = WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(
                score=2, label="Major concerns", reason="original"
            ),
        )
        _clamp_confidence_to_findings(wt, [], failed_chunks=1, total_chunks=1)
        # The LLM's design-level concerns live in its reason; keep them.
        assert wt.confidence_score.score == 2
        assert wt.confidence_score.label == "Major concerns"
        assert wt.confidence_score.reason == "original"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_trace", [False, True])
    async def test_walkthrough_placeholder_then_single_compact_final(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock, with_trace: bool
    ):
        """A new SHA goes from placeholder directly to one compact final report."""
        # Simulate GitHub: first lookup returns None (no existing comment),
        # subsequent lookups return the newly-created placeholder ID.
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None, 7, 7, 7, 7])

        trace = ReviewTrace(SimpleNamespace(submit=MagicMock()), 42, 1, 1) if with_trace else None
        engine = ReviewEngine(
            config=MiraConfig(), llm=mock_llm, provider=mock_provider, trace=trace
        )
        await engine.review_pr("https://github.com/test/repo/pull/1")

        # 1. One placeholder post.
        mock_provider.post_comment.assert_called_once()
        placeholder_body = mock_provider.post_comment.call_args[0][1]
        assert ("Reviewing this PR" in placeholder_body) is not with_trace
        if trace:
            assert "### Audit progress" in placeholder_body
            assert "| Security | Pending |" in placeholder_body
            trace.finish("completed")
        assert "<!-- mira-report:walkthrough:" + ("a" * 40) + " -->" in placeholder_body

        # 2. Exactly one final update; no transient full walkthrough is posted.
        update_bodies = [c[0][2] for c in mock_provider.update_comment.call_args_list]
        assert len(update_bodies) == 1
        assert "Code review in progress" not in update_bodies[0]
        assert "## Mira PR Walkthrough" not in update_bodies[0]
        assert "## Mira Audit · `aaaaaaaaaaaa`" in update_bodies[0]
        assert "PR walkthrough summary" in update_bodies[0]
        if trace:
            assert "Audit stage timings" in update_bodies[0]
            assert "| PR review | Completed |" in update_bodies[0]

        # 3. Inline comments post fires once, at the end.
        mock_provider.post_review.assert_called_once()

    @pytest.mark.asyncio
    async def test_walkthrough_upserts_existing_comment_for_same_sha(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """Existing walkthrough comment is edited in place for both the
        placeholder and the final walkthrough — no new comment created."""
        markers_to_ids = {
            "<!-- mira-report:walkthrough:" + ("a" * 40) + " -->": 42,
        }
        mock_provider.find_bot_comment = AsyncMock(
            side_effect=lambda _pr, marker: markers_to_ids.get(marker)
        )

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        # Placeholder update + final walkthrough update = 2 edits on comment 42
        assert mock_provider.update_comment.call_count >= 2
        walkthrough_updates = [
            call
            for call in mock_provider.update_comment.call_args_list
            if "mira-report:walkthrough" in call.args[2]
        ]
        assert walkthrough_updates
        assert all(call.args[1] == 42 for call in walkthrough_updates)
        mock_provider.post_comment.assert_not_called()

        markers = [call.args[1] for call in mock_provider.find_bot_comment.call_args_list]
        assert markers
        assert set(markers) == set(markers_to_ids)

    @pytest.mark.asyncio
    async def test_completed_same_sha_report_is_not_downgraded_by_review_rest(
        self,
        mock_llm: LLMProvider,
        mock_provider: AsyncMock,
        monkeypatch,
    ):
        marker = "<!-- mira-report:walkthrough:" + ("a" * 40) + " -->"
        mock_provider.find_bot_comment = AsyncMock(
            side_effect=lambda _pr, requested_marker: 42 if requested_marker == marker else None
        )
        monkeypatch.setattr(
            "mira.core.engine._load_review_lineage",
            lambda _pr_info: ("b" * 40, True),
        )

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        engine._review_only_paths = {"large-generated-file.json"}
        await engine.review_pr("https://github.com/test/repo/pull/1")

        walkthrough_updates = [
            call.args[2]
            for call in mock_provider.update_comment.call_args_list
            if "mira-report:walkthrough" in call.args[2]
        ]
        assert walkthrough_updates == []

    @pytest.mark.asyncio
    async def test_completed_same_sha_without_comment_does_not_leave_placeholder(
        self,
        mock_llm: LLMProvider,
        mock_provider: AsyncMock,
        monkeypatch,
    ):
        mock_provider.find_bot_comment = AsyncMock(return_value=None)
        monkeypatch.setattr(
            "mira.core.engine._load_review_lineage",
            lambda _pr_info: ("b" * 40, True),
        )

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        engine._review_only_paths = {"large-generated-file.json"}
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.post_comment.assert_not_called()
        walkthrough_updates = [
            call.args[2]
            for call in mock_provider.update_comment.call_args_list
            if "mira-report:walkthrough" in call.args[2]
        ]
        assert walkthrough_updates == []

    @pytest.mark.asyncio
    async def test_walkthrough_does_not_lookup_or_edit_legacy_cross_sha_comment(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """The old global marker must never be reused by a SHA-scoped audit."""
        legacy_id = 42

        async def find_comment(_pr_info, marker):
            if marker == WALKTHROUGH_MARKER:
                return legacy_id
            return None

        mock_provider.find_bot_comment = AsyncMock(side_effect=find_comment)

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        looked_up_markers = [call.args[1] for call in mock_provider.find_bot_comment.call_args_list]
        assert WALKTHROUGH_MARKER not in looked_up_markers
        assert all(
            call.args[1] != legacy_id for call in mock_provider.update_comment.call_args_list
        )
        assert any(
            "<!-- mira-report:walkthrough:" + ("a" * 40) + " -->" in call.args[1]
            for call in mock_provider.post_comment.call_args_list
        )

    @pytest.mark.asyncio
    async def test_review_publishes_one_compact_report_per_sha(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock()), 42, 1, 1)
        mock_provider.post_comment.return_value = 73
        engine = ReviewEngine(
            config=MiraConfig(), llm=mock_llm, provider=mock_provider, trace=trace
        )

        await engine.review_pr("https://github.com/test/repo/pull/1")
        trace.finish("completed")

        posted_bodies = [call.args[1] for call in mock_provider.post_comment.call_args_list]
        updated_bodies = [call.args[2] for call in mock_provider.update_comment.call_args_list]
        all_bodies = [*posted_bodies, *updated_bodies]

        assert any("## Mira Audit · `aaaaaaaaaaaa`" in body for body in all_bodies)
        assert not any("mira-report:evolution" in body for body in all_bodies)
        assert not any("mira-report:impact" in body for body in all_bodies)
        result = trace.snapshot()["result"]
        assert result["report_url"] == "https://github.com/test/repo/pull/1#issuecomment-73"
        assert result["report_kind"] == "walkthrough"

    @pytest.mark.asyncio
    async def test_walkthrough_creates_when_no_existing(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """When no walkthrough comment exists, the placeholder creates one and
        the final walkthrough updates it in place."""
        # Simulate realistic behaviour: initial lookup returns None, a subsequent
        # lookup (after placeholder post) finds the newly-created comment by ID.
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None, 99, 99])

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        # Exactly one new comment (the placeholder); rest are updates.
        mock_provider.post_comment.assert_called_once()
        assert mock_provider.update_comment.call_count >= 1

    @pytest.mark.asyncio
    async def test_placeholder_finalized_when_walkthrough_post_fails(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """If the final walkthrough can't be posted (e.g. the host rejects the
        body), the placeholder is replaced with a short note rather than left on
        an in-progress state, and the review still completes."""
        mock_provider.find_bot_comment = AsyncMock(return_value=7)
        bodies: list[str] = []

        async def update(pr_info, comment_id, body):  # noqa: ANN001, ANN202
            bodies.append(body)
            if "PR walkthrough summary" in body:
                raise UnicodeEncodeError("utf-8", "\ud83d", 0, 1, "surrogates not allowed")

        mock_provider.update_comment = AsyncMock(side_effect=update)

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        assert any("PR walkthrough summary" in b for b in bodies), "final walkthrough was tried"
        final = bodies[-1]
        assert "<!-- mira-report:walkthrough:" + ("a" * 40) + " -->" in final
        assert "walkthrough could not be posted" in final
        assert "Reviewing this PR" not in final
        assert "Code review in progress" not in final
        mock_provider.post_review.assert_called_once()

    @pytest.mark.asyncio
    async def test_placeholder_finalized_when_all_files_excluded(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """A diff whose files are all excluded still finalizes the placeholder
        instead of leaving it stuck on 'Reviewing this PR…' (#162)."""
        mock_provider.get_pr_diff.return_value = (
            "diff --git a/poetry.lock b/poetry.lock\n"
            "--- a/poetry.lock\n"
            "+++ b/poetry.lock\n"
            "@@ -1,1 +1,2 @@\n"
            " line\n"
            "+new\n"
        )
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None, 7])

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert result.walkthrough is None
        update_bodies = [c[0][2] for c in mock_provider.update_comment.call_args_list]
        assert any("All files matched exclusion rules" in b for b in update_bodies)
        assert not any("Reviewing this PR" in b for b in update_bodies)

    @pytest.mark.asyncio
    async def test_walkthrough_upsert_failure_does_not_block_review(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """If find_bot_comment raises, the review still completes."""
        mock_provider.find_bot_comment = AsyncMock(side_effect=RuntimeError("API error"))

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        # Review still completed
        mock_provider.post_review.assert_called_once()
        assert result.reviewed_files > 0

    @pytest.mark.asyncio
    async def test_walkthrough_posted_with_summary(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """Final walkthrough markdown contains the summary."""
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        # Collect every comment body sent to GitHub, across posts and updates.
        bodies = [c[0][1] for c in mock_provider.post_comment.call_args_list]
        bodies.extend(c[0][2] for c in mock_provider.update_comment.call_args_list)
        combined = "\n".join(bodies)
        assert "## Mira PR Walkthrough" in combined
        assert "PR walkthrough summary." in combined

    @pytest.mark.asyncio
    async def test_walkthrough_omits_review_stats_when_no_comments(self, mock_provider: AsyncMock):
        """Walkthrough markdown omits review stats when there are no comments."""
        no_comments_response = json.dumps(
            {
                "comments": [],
                "summary": "All good!",
                "metadata": {"reviewed_files": 1},
            }
        )
        llm = MagicMock(spec=LLMProvider)
        llm.walkthrough = AsyncMock(return_value=_WALKTHROUGH_LLM_RESPONSE)
        llm.review = AsyncMock(return_value=no_comments_response)
        llm.complete = AsyncMock(return_value=no_comments_response)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        engine = ReviewEngine(config=MiraConfig(), llm=llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        # Walkthrough was posted (placeholder + final) but without review stats
        bodies = [c[0][1] for c in mock_provider.post_comment.call_args_list]
        bodies.extend(c[0][2] for c in mock_provider.update_comment.call_args_list)
        combined = "\n".join(bodies)
        assert "### Review Status" not in combined

    @pytest.mark.asyncio
    async def test_no_brute_force_resolve_of_outdated_threads(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """Outdated threads are NOT blindly resolved — only LLM-verified ones are."""
        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.resolve_outdated_review_threads.assert_not_called()

    @pytest.mark.asyncio
    async def test_parallel_chunks_share_base_existing(self, sample_diff_text: str):
        """All parallel chunks receive the same base existing_comments (no cross-chunk injection)."""
        chunk_response = json.dumps(
            {
                "comments": [
                    {
                        "path": "src/utils.py",
                        "line": 9,
                        "severity": "warning",
                        "category": "security",
                        "title": "Shell injection risk",
                        "body": "Avoid shell=True.",
                        "confidence": 0.95,
                    }
                ],
                "summary": "Issues found.",
                "metadata": {"reviewed_files": 1},
            }
        )

        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=50)
        llm.walkthrough = AsyncMock(return_value=_WALKTHROUGH_LLM_RESPONSE)
        llm.review = AsyncMock(return_value=chunk_response)
        llm.complete = AsyncMock(return_value=chunk_response)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        config = MiraConfig()
        config.llm.max_context_tokens = 100  # Force multiple chunks
        config.filter.confidence_threshold = 0.0

        engine = ReviewEngine(config=config, llm=llm)

        with patch(
            "mira.core.engine.build_review_prompt",
            wraps=__import__(
                "mira.llm.prompts.review", fromlist=["build_review_prompt"]
            ).build_review_prompt,
        ) as mock_build:
            await engine.review_diff(sample_diff_text)

            # Need at least 2 review chunks
            assert mock_build.call_count >= 2, (
                f"Expected >=2 chunk calls, got {mock_build.call_count}"
            )

            # All chunks should get the same existing_comments (None — no real threads)
            for i, call in enumerate(mock_build.call_args_list):
                _, kwargs = call
                assert kwargs.get("existing_comments") is None, (
                    f"Chunk {i + 1} should not receive synthetic cross-chunk comments"
                )

    @pytest.mark.asyncio
    async def test_review_failure_updates_placeholder_comment(
        self,
        mock_provider: AsyncMock,
        sample_diff_text: str,
    ):
        """When _review_diff_internal raises, the placeholder comment is updated
        with a failure message before the exception propagates."""
        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=50)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        # Provider returns a valid placeholder ID so the update path can fire
        # First call returns None (no existing comment), second returns the new ID
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None, 42])
        mock_provider.post_comment = AsyncMock(return_value=42)
        mock_provider.update_comment = AsyncMock()

        pr_info = PRInfo(
            title="Test PR",
            description="",
            base_branch="main",
            head_branch="feature",
            url="https://github.com/test/repo/pull/1",
            number=1,
            owner="test",
            repo="repo",
            head_sha="c" * 40,
        )
        mock_provider.get_pr_info.return_value = pr_info
        mock_provider.get_pr_diff.return_value = sample_diff_text

        engine = ReviewEngine(config=MiraConfig(), llm=llm, provider=mock_provider)

        # Patch _review_diff_internal to raise directly — bypasses all internal
        # exception swallowing, tests the outer handler in review_pr.
        engine._review_diff_internal = AsyncMock(side_effect=ValueError("LLM broke"))

        with pytest.raises(ValueError, match="LLM broke"):
            await engine.review_pr("https://github.com/test/repo/pull/1")

        # The original exception must propagate
        # But before it did, the placeholder should have been updated
        mock_provider.update_comment.assert_called_once()
        call_args = mock_provider.update_comment.call_args
        assert call_args[0][1] == 42, "must update the placeholder comment by ID"
        body = call_args[0][2]
        assert "<!-- mira-report:walkthrough:" + ("c" * 40) + " -->" in body
        assert "Code review" in body
        assert "ValueError" in body

    @pytest.mark.asyncio
    async def test_review_failure_renders_captured_walkthrough_once(
        self,
        mock_provider: AsyncMock,
        sample_diff_text: str,
    ):
        """A failure renders the captured walkthrough without a transient update."""
        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=50)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        mock_provider.find_bot_comment = AsyncMock(side_effect=[None, 42])
        mock_provider.post_comment = AsyncMock(return_value=42)
        mock_provider.update_comment = AsyncMock()

        pr_info = PRInfo(
            title="Test PR",
            description="",
            base_branch="main",
            head_branch="feature",
            url="https://github.com/test/repo/pull/1",
            number=1,
            owner="test",
            repo="repo",
        )
        mock_provider.get_pr_info.return_value = pr_info
        mock_provider.get_pr_diff.return_value = sample_diff_text

        engine = ReviewEngine(config=MiraConfig(), llm=llm, provider=mock_provider)

        async def _raise_after_walkthrough(*args, **kwargs):
            cb = kwargs.get("on_walkthrough_ready")
            wt = WalkthroughResult(summary="Walkthrough summary")
            if cb is not None:
                await cb(wt)
            raise ValueError("LLM broke")

        engine._review_diff_internal = AsyncMock(side_effect=_raise_after_walkthrough)

        with pytest.raises(ValueError, match="LLM broke"):
            await engine.review_pr("https://github.com/test/repo/pull/1")

        assert mock_provider.update_comment.call_count == 1
        body = mock_provider.update_comment.call_args_list[0][0][2]
        assert "in progress" not in body.lower()
        assert "Walkthrough summary" in body
        assert "<details>" in body
        assert "Review failed" in body
        assert "ValueError" in body


class TestCheckRunLifecycle:
    """`review_pr` starts a check run on the head commit and completes it
    with success/failure (neutral when the walkthrough is missing)."""

    def _engine(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock, *, dry_run: bool = False
    ) -> ReviewEngine:
        return ReviewEngine(
            config=MiraConfig(),
            llm=mock_llm,
            provider=mock_provider,
            dry_run=dry_run,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("published", [True, False])
    async def test_audit_result_links_only_a_confirmed_check(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock, published: bool
    ):
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock()), 42, 1, 2)
        mock_provider.start_check_run.return_value = 42
        if not published:
            mock_provider.finish_check_run.side_effect = ProviderError("publication rejected")
        engine = ReviewEngine(
            config=MiraConfig(), llm=mock_llm, provider=mock_provider, trace=trace
        )
        engine._review_pr = AsyncMock(
            return_value=ReviewResult(
                reviewed_files=2,
                total_paths=["src/a.py", "src/b.py", "src/c.py"],
                walkthrough=WalkthroughResult(summary="Review complete"),
            )
        )

        await engine.review_pr("https://github.com/test/repo/pull/1")
        trace.finish("completed")

        assert trace.snapshot()["result"] == {
            "conclusion": "success",
            "files_reviewed": 2,
            "files_total": 3,
            "findings_count": 0,
            "report_url": "https://github.com/test/repo/runs/42" if published else None,
            "report_kind": "check" if published else None,
        }

    @pytest.mark.asyncio
    async def test_review_pr_starts_and_completes_check_run(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.start_check_run = AsyncMock(return_value=42)

        engine = self._engine(mock_llm, mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.start_check_run.assert_awaited_once()
        start_kwargs = mock_provider.start_check_run.await_args.kwargs
        assert start_kwargs["details_url"] == pr_info.url
        assert "In Progress" in start_kwargs["title"]
        mock_provider.finish_check_run.assert_awaited_once()
        finish = mock_provider.finish_check_run.await_args
        assert finish.args[1] == 42
        assert finish.args[2] == "neutral"
        assert finish.args[0].head_sha == "deadbeef"
        assert "Completed with Findings" in finish.kwargs["title"]
        assert "`deadbeef`" in finish.kwargs["summary"]
        # The expandable DETAILS section carries the review stats.
        details = finish.kwargs["details"]
        assert "2 files reviewed" in details
        assert "3 comments" in details
        # 1 fixture blocker (eval) + the secrets scanner blocking the
        # hard-coded API key in the fixture diff, leaving 1 warning.
        assert "2 blockers" in details
        assert "1 warning" in details

    @pytest.mark.asyncio
    async def test_review_pr_completes_check_run_with_failure_on_error(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_pr_diff.side_effect = RuntimeError("boom")
        mock_provider.start_check_run = AsyncMock(return_value=42)

        engine = self._engine(mock_llm, mock_provider)
        with pytest.raises(RuntimeError, match="boom"):
            await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.finish_check_run.assert_awaited_once()
        finish = mock_provider.finish_check_run.await_args
        assert finish.args[1] == 42
        assert finish.args[2] == "failure"
        # No result on a failed review → nothing to show in DETAILS.
        assert finish.kwargs["details"] == ""

    @pytest.mark.asyncio
    async def test_review_pr_dry_run_skips_check_runs(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.post_review = AsyncMock()

        engine = self._engine(mock_llm, mock_provider, dry_run=True)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.start_check_run.assert_not_awaited()
        mock_provider.finish_check_run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_review_pr_completes_check_run_neutral_without_walkthrough(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """A completed review whose walkthrough is missing → neutral, not failure."""
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.start_check_run = AsyncMock(return_value=42)
        mock_llm.walkthrough = AsyncMock(side_effect=RuntimeError("walkthrough down"))

        engine = self._engine(mock_llm, mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert result is not None
        mock_provider.finish_check_run.assert_awaited_once()
        assert mock_provider.finish_check_run.await_args.args[2] == "neutral"

    @pytest.mark.asyncio
    async def test_review_pr_disabled_walkthrough_not_neutral(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """A disabled (not failed) missing walkthrough is a plain success."""
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.start_check_run = AsyncMock(return_value=42)
        mock_llm.walkthrough = AsyncMock(side_effect=RuntimeError("irrelevant"))
        mock_llm.review = AsyncMock(return_value='{"summary":"Clean review","comments":[]}')

        config = MiraConfig()
        config.review.walkthrough = False
        config.review.agentic_tools = False
        config.review.security_pass = False
        config.review.secrets_scan = False
        engine = ReviewEngine(config=config, llm=mock_llm, provider=mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert not result.comments
        assert result.walkthrough is None
        mock_llm.walkthrough.assert_not_awaited()
        mock_provider.finish_check_run.assert_awaited_once()
        assert mock_provider.finish_check_run.await_args.args[2] == "success"

    async def test_complete_diff_with_unverified_prior_thread_explains_the_block(
        self, mock_llm, mock_provider
    ):
        from mira.core.threads import resolve_verified_threads

        engine = self._plain_engine(mock_llm, mock_provider)
        pr = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        pr = replace(pr, head_sha="a" * 40, platform="github")
        record = BotThreadRecord("T1", "policy.spec.ts", 92, "Check threshold", False, True)
        _, resolved, _, decisions = await resolve_verified_threads(
            mock_provider,
            mock_llm,
            pr,
            "mira",
            False,
            adaptive_audit=True,
            records=[record],
            focused=True,
        )
        assert not resolved and decisions[0].status == "unverifiable"
        assert "outdated" in decisions[0].evidence
        result = ReviewResult(
            reviewed_files=15,
            verification_pending=True,
            coverage_manifest={
                "inventory_complete": True,
                "complete": True,
                "files": [{"status": "reviewed"}],
                "technical_verdict": {"approval_allowed": False},
                "finding_verification": {"prior_findings": [{"status": "unverifiable"}]},
            },
        )
        await engine._finish_check(pr, 42, engine._check_status_key(pr, result), result)
        call = mock_provider.finish_check_run.await_args
        assert call.args[2] == "neutral"
        assert "BLOCKED" in call.kwargs["summary"]
        assert "prior" in call.kwargs["summary"] and "review-rest" not in call.kwargs["summary"]
        result.coverage_manifest["complete"] = False
        result.coverage_manifest["files"][0]["status"] = "failed"
        await engine._finish_check(pr, 43, engine._check_status_key(pr, result), result)
        assert "review-rest" in mock_provider.finish_check_run.await_args.kwargs["summary"]

    @staticmethod
    def _plain_engine(mock_llm: LLMProvider, mock_provider: AsyncMock) -> ReviewEngine:
        """Single-shot review path: the scripted mock LLM has no tool loop."""
        config = MiraConfig()
        config.review.agentic_tools = False
        config.review.code_context = False
        return ReviewEngine(config=config, llm=mock_llm, provider=mock_provider)

    @pytest.mark.asyncio
    async def test_review_pr_fetches_source_at_the_head_commit(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock, tmp_path, monkeypatch
    ):
        """A fork's head branch does not exist in the base repository and a
        merged PR's branch is usually deleted, so the tree and file reads must
        use the head commit, which is reachable for any PR."""
        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "indexes"))
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.get_repo_tree = AsyncMock(return_value=["src/utils.py"])
        mock_provider.get_file_content = AsyncMock(return_value="")

        config = MiraConfig()
        config.review.agentic_tools = False
        engine = ReviewEngine(config=config, llm=mock_llm, provider=mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.get_repo_tree.assert_awaited()
        assert mock_provider.get_repo_tree.await_args.args[1] == "deadbeef"
        for call in mock_provider.get_file_content.await_args_list:
            assert call.args[2] == "deadbeef"

    @pytest.mark.asyncio
    async def test_review_pr_check_run_fails_when_every_chunk_fails(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """The only chunk's submission could not be parsed while the walkthrough
        posted fine: the check must not conclude "Complete"."""
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.start_check_run = AsyncMock(return_value=42)
        mock_llm.review = AsyncMock(return_value="I looked at the diff and it seems fine.")

        engine = self._plain_engine(mock_llm, mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert result.failed_chunks
        assert len(result.failed_chunks) == result.total_chunks
        assert result.walkthrough is not None
        finish = mock_provider.finish_check_run.await_args
        assert finish.args[2] == "failure"
        assert finish.kwargs["title"] == "Code Review Failed"
        assert "failed" in finish.kwargs["details"]

    @pytest.mark.asyncio
    async def test_review_pr_check_run_incomplete_when_one_chunk_fails(
        self,
        mock_llm: LLMProvider,
        mock_provider: AsyncMock,
        sample_llm_response_text: str,
        monkeypatch,
    ):
        """One of two chunks failed: neutral with an "Incomplete" title, not success."""
        monkeypatch.setattr(
            engine_mod,
            "chunk_files",
            lambda files, max_tokens, provider=None: [
                ReviewChunk(files=[f], token_estimate=100) for f in files
            ],
        )
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.start_check_run = AsyncMock(return_value=42)
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None, 7])
        mock_llm.review = AsyncMock(side_effect=[sample_llm_response_text, "not a review"])

        engine = self._plain_engine(mock_llm, mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert result.total_chunks == 2
        assert len(result.failed_chunks) == 1
        finish = mock_provider.finish_check_run.await_args
        assert finish.args[2] == "neutral"
        assert finish.kwargs["title"] == "Code Review Incomplete"
        assert "1 of 2 chunks failed" in finish.kwargs["details"]
        final = mock_provider.update_comment.await_args.args[2]
        assert "<!-- mira-report:walkthrough:deadbeef -->" in final
        assert "**Review incomplete:** 1 of 2 chunks failed." in final
        assert all(path in final for path in result.failed_paths)

    @pytest.mark.asyncio
    async def test_failed_review_tells_the_user_how_to_retry(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """Commands are only picked up when the comment mentions the bot, so
        every retry hint names it: the check run, the verdict and the notice."""
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.start_check_run = AsyncMock(return_value=42)
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None] + [7] * 8)
        mock_llm.review = AsyncMock(return_value="prose, not a tool call")
        mock_llm.walkthrough = AsyncMock(
            return_value=json.dumps(
                {
                    "summary": "PR walkthrough summary.",
                    "change_groups": [],
                    "confidence_score": {"score": 5, "label": "Safe to merge", "reason": "ok"},
                }
            )
        )

        config = MiraConfig()
        config.review.agentic_tools = False
        config.review.code_context = False
        engine = ReviewEngine(
            config=config, llm=mock_llm, provider=mock_provider, bot_name="review-bot[bot]"
        )
        await engine.review_pr("https://github.com/test/repo/pull/1")

        hint = "`@review-bot review-rest`"
        assert hint in mock_provider.finish_check_run.await_args.kwargs["summary"]
        final = mock_provider.update_comment.call_args_list[-1][0][2]
        assert hint in final.split("<details>")[0]  # the first screen gives the retry command
        assert final.count(hint) >= 2  # the cover and the detailed failure notice
        assert "Comment `review-rest`" not in final

    @pytest.mark.asyncio
    async def test_review_pr_failed_review_verdict_is_not_clean(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """A review whose every chunk failed must not post a 5/5 "No issues to flag"."""
        mock_provider.find_bot_comment = AsyncMock(side_effect=[None] + [7] * 8)
        mock_llm.review = AsyncMock(return_value="prose, not a tool call")
        # The model rated the PR before the chunk review ran, as it does in
        # production; the clamp has to overrule that optimism.
        mock_llm.walkthrough = AsyncMock(
            return_value=json.dumps(
                {
                    "summary": "PR walkthrough summary.",
                    "change_groups": [],
                    "confidence_score": {"score": 5, "label": "Safe to merge", "reason": "ok"},
                }
            )
        )

        engine = self._plain_engine(mock_llm, mock_provider)
        await engine.review_pr("https://github.com/test/repo/pull/1")

        bodies = [c[0][2] for c in mock_provider.update_comment.call_args_list]
        assert bodies, "expected the walkthrough placeholder to be updated"
        final = bodies[-1]
        assert "Review incomplete" in final
        assert "No issues to flag" not in final

    @pytest.mark.asyncio
    async def test_review_pr_empty_diff_skip_not_neutral(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """A walkthrough-enabled review skipped on an empty diff is a plain
        success — no generation was ever attempted."""
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.get_pr_diff.return_value = ""
        mock_provider.start_check_run = AsyncMock(return_value=42)

        engine = self._engine(mock_llm, mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert result is not None
        assert result.skipped_reason is not None
        assert result.walkthrough is None
        mock_provider.finish_check_run.assert_awaited_once()
        assert mock_provider.finish_check_run.await_args.args[2] == "success"

    @pytest.mark.asyncio
    async def test_review_pr_all_files_filtered_skip_not_neutral(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """A walkthrough-enabled review where every file is excluded by the
        filters is a plain success — no generation was ever attempted."""
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.get_pr_diff.return_value = (
            "diff --git a/poetry.lock b/poetry.lock\n"
            "--- a/poetry.lock\n"
            "+++ b/poetry.lock\n"
            "@@ -1,1 +1,2 @@\n"
            " line\n"
            "+new\n"
        )
        mock_provider.start_check_run = AsyncMock(return_value=42)

        engine = self._engine(mock_llm, mock_provider)
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert result is not None
        assert result.skipped_reason is not None
        assert result.walkthrough is None
        mock_provider.finish_check_run.assert_awaited_once()
        assert mock_provider.finish_check_run.await_args.args[2] == "success"

    @pytest.mark.asyncio
    async def test_check_run_provider_errors_never_fail_the_review(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """Provider exceptions in start/finish are logged, not raised."""
        pr_info = await mock_provider.get_pr_info("https://github.com/test/repo/pull/1")
        mock_provider.get_pr_info.return_value = replace(pr_info, head_sha="deadbeef")
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])

        # Failed start: review still succeeds; nothing to finish afterwards.
        mock_provider.start_check_run = AsyncMock(side_effect=ProviderError("start boom"))
        mock_provider.finish_check_run = AsyncMock()
        engine = self._engine(mock_llm, mock_provider)
        assert await engine.review_pr("https://github.com/test/repo/pull/1") is not None
        mock_provider.start_check_run.assert_awaited_once()
        mock_provider.finish_check_run.assert_not_awaited()

        # Failed finish: review still succeeds.
        mock_provider.reset_mock()
        mock_provider.start_check_run = AsyncMock(return_value=42)
        mock_provider.finish_check_run = AsyncMock(side_effect=ProviderError("finish boom"))
        assert await engine.review_pr("https://github.com/test/repo/pull/1") is not None
        mock_provider.finish_check_run.assert_awaited_once()


class TestDryRun:
    """Tests for dry-run mode — full pipeline without write operations."""

    @pytest.mark.asyncio
    async def test_dry_run_skips_writes_but_runs_reads_and_llm(
        self,
        sample_llm_response_text: str,
    ):
        """Dry-run exercises the full pipeline (reads + LLM) but never posts to GitHub."""
        threads = [
            UnresolvedThread(thread_id="T1", path="src/app.py", line=10, body="Hardcoded secret"),
        ]

        verify_response = json.dumps({"results": [{"id": "T1", "fixed": True}]})

        provider = AsyncMock()
        provider.get_pr_info.return_value = PRInfo(
            title="Test PR",
            description="Test description",
            base_branch="main",
            head_branch="feature",
            url="https://github.com/test/repo/pull/1",
            number=1,
            owner="test",
            repo="repo",
        )
        provider.get_pr_diff.return_value = (
            "diff --git a/src/utils.py b/src/utils.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/src/utils.py\n"
            "@@ -0,0 +1,3 @@\n"
            "+import os\n+x = 1\n+y = 2\n"
        )
        provider.get_unresolved_bot_threads = AsyncMock(return_value=threads)
        provider.get_file_content = AsyncMock(return_value="import os\nx = 1\ny = 2\n")
        provider.resolve_threads = AsyncMock(return_value=1)
        provider.post_review = AsyncMock()
        provider.post_comment = AsyncMock()
        provider.update_comment = AsyncMock()
        provider.find_bot_comment = AsyncMock(return_value=None)

        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        llm.complete = AsyncMock(return_value=verify_response)
        llm.walkthrough = AsyncMock(
            return_value=json.dumps({"summary": "walkthrough", "change_groups": []})
        )
        llm.review = AsyncMock(return_value=sample_llm_response_text)
        llm.complete_agentic = AsyncMock(return_value={"content": "", "tool_calls": []})

        engine = ReviewEngine(
            config=MiraConfig(), llm=llm, provider=provider, bot_name="mira", dry_run=True
        )
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        # Read operations should be called
        provider.get_pr_info.assert_awaited_once()
        provider.get_pr_diff.assert_awaited_once()
        provider.get_unresolved_bot_threads.assert_awaited_once()
        provider.get_file_content.assert_awaited()

        # LLM should be called (verify-fixes via complete, walkthrough + review)
        assert llm.complete.call_count >= 1

        # Write operations should NOT be called
        provider.resolve_threads.assert_not_called()
        provider.post_review.assert_not_called()
        provider.post_comment.assert_not_called()
        provider.update_comment.assert_not_called()

        # Result should still be populated
        assert result is not None


class TestExtractSections:
    """Tests for the _extract_sections helper."""

    def test_single_thread_extracts_window(self):
        lines = [f"line{i}" for i in range(200)]
        thread = UnresolvedThread(thread_id="T1", path="f.py", line=100, body="issue")
        result = _extract_sections(lines, [thread], context_lines=5)
        # Should contain lines around line 100 (0-indexed: 99)
        assert "line95" in result
        assert "line104" in result

    def test_overlapping_windows_merged(self):
        lines = [f"line{i}" for i in range(200)]
        t1 = UnresolvedThread(thread_id="T1", path="f.py", line=50, body="a")
        t2 = UnresolvedThread(thread_id="T2", path="f.py", line=55, body="b")
        result = _extract_sections(lines, [t1, t2], context_lines=10)
        # Windows overlap, so no "..." separator
        assert "..." not in result

    def test_distant_windows_separated(self):
        lines = [f"line{i}" for i in range(500)]
        t1 = UnresolvedThread(thread_id="T1", path="f.py", line=10, body="a")
        t2 = UnresolvedThread(thread_id="T2", path="f.py", line=400, body="b")
        result = _extract_sections(lines, [t1, t2], context_lines=5)
        assert "..." in result

    def test_edge_clamps_to_file_bounds(self):
        lines = [f"line{i}" for i in range(20)]
        thread = UnresolvedThread(thread_id="T1", path="f.py", line=1, body="issue")
        result = _extract_sections(lines, [thread], context_lines=50)
        # Should not crash, should contain first line
        assert "line0" in result


class TestThreadResolution:
    """Tests for the _resolve_verified_threads flow."""

    @pytest.fixture
    def threads(self) -> list[UnresolvedThread]:
        return [
            UnresolvedThread(thread_id="T1", path="src/app.py", line=10, body="Hardcoded secret"),
            UnresolvedThread(thread_id="T2", path="src/app.py", line=25, body="Missing null check"),
        ]

    @pytest.fixture
    def provider_with_threads(
        self, sample_diff_text: str, threads: list[UnresolvedThread]
    ) -> AsyncMock:
        provider = AsyncMock()
        provider.get_pr_info.return_value = PRInfo(
            title="Test PR",
            description="Test description",
            base_branch="main",
            head_branch="feature",
            url="https://github.com/test/repo/pull/1",
            number=1,
            owner="test",
            repo="repo",
        )
        provider.get_pr_diff.return_value = sample_diff_text
        provider.post_review = AsyncMock()
        provider.post_comment = AsyncMock()
        provider.find_bot_comment = AsyncMock(return_value=None)
        provider.update_comment = AsyncMock()
        provider.get_unresolved_bot_threads = AsyncMock(return_value=threads)
        provider.get_all_bot_threads = AsyncMock(
            return_value=[
                BotThreadRecord(
                    thread_id=thread.thread_id,
                    path=thread.path,
                    line=thread.line,
                    body=thread.body,
                    is_resolved=False,
                    is_outdated=thread.is_outdated,
                )
                for thread in threads
            ]
        )
        provider.get_file_content = AsyncMock(return_value="line1\n" * 30)
        provider.resolve_threads = AsyncMock(return_value=1)
        return provider

    @pytest.mark.asyncio
    async def test_full_flow(
        self,
        sample_llm_response_text: str,
        provider_with_threads: AsyncMock,
        threads: list[UnresolvedThread],
    ):
        """Fetches threads -> gets file content -> calls LLM -> resolves verified threads."""
        verify_response = json.dumps(
            {"results": [{"id": "T1", "fixed": True}, {"id": "T2", "fixed": False}]}
        )

        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        llm.complete = AsyncMock(return_value=verify_response)
        llm.walkthrough = AsyncMock(
            return_value=json.dumps({"summary": "walkthrough", "change_groups": []})
        )
        llm.review = AsyncMock(return_value=sample_llm_response_text)
        llm.complete_agentic = AsyncMock(return_value={"content": "", "tool_calls": []})

        engine = ReviewEngine(
            config=MiraConfig(), llm=llm, provider=provider_with_threads, bot_name="mira"
        )
        await engine.review_pr("https://github.com/test/repo/pull/1")

        provider_with_threads.get_all_bot_threads.assert_awaited()
        provider_with_threads.get_file_content.assert_awaited()
        # Only T1 was fixed
        provider_with_threads.resolve_threads.assert_awaited_once()
        resolved_ids = provider_with_threads.resolve_threads.call_args[0][1]
        assert resolved_ids == ["T1"]

    @pytest.mark.asyncio
    async def test_auto_resolve_disabled_still_verifies_without_mutating_threads(
        self,
        sample_llm_response_text: str,
        provider_with_threads: AsyncMock,
    ):
        """Evolution remains accurate when automatic thread mutation is disabled."""
        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        llm.complete = AsyncMock(return_value=json.dumps({"results": []}))
        llm.walkthrough = AsyncMock(
            return_value=json.dumps({"summary": "walkthrough", "change_groups": []})
        )
        llm.review = AsyncMock(return_value=sample_llm_response_text)
        llm.complete_agentic = AsyncMock(return_value={"content": "", "tool_calls": []})

        config = MiraConfig()
        config.review.auto_resolve_conversations = False
        engine = ReviewEngine(
            config=config, llm=llm, provider=provider_with_threads, bot_name="mira"
        )
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        provider_with_threads.get_all_bot_threads.assert_awaited()
        provider_with_threads.resolve_threads.assert_not_awaited()
        assert len(result.thread_decisions) == 2
        # Review itself still completed.
        provider_with_threads.post_review.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_resolved_thread_is_reverified_and_classified_as_fixed_by_code(
        self,
        sample_llm_response_text: str,
        provider_with_threads: AsyncMock,
    ):
        provider_with_threads.get_all_bot_threads = AsyncMock(
            return_value=[
                BotThreadRecord(
                    thread_id="T1",
                    path="src/app.py",
                    line=10,
                    body="**Missing edge-case coverage**",
                    is_resolved=True,
                )
            ]
        )
        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        llm.complete = AsyncMock(
            return_value=json.dumps(
                {
                    "results": [
                        {
                            "id": "T1",
                            "status": "fixed_by_code",
                            "evidence": "Negative validator branches now have tests.",
                        }
                    ]
                }
            )
        )
        llm.walkthrough = AsyncMock(
            return_value=json.dumps({"summary": "walkthrough", "change_groups": []})
        )
        llm.review = AsyncMock(return_value=sample_llm_response_text)

        engine = ReviewEngine(
            config=MiraConfig(), llm=llm, provider=provider_with_threads, bot_name="mira"
        )
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        assert result.thread_decisions[0].status == "fixed_by_code"
        assert result.thread_decisions[0].evidence == (
            "Negative validator branches now have tests."
        )
        provider_with_threads.resolve_threads.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_flow_passes_full_file_for_small_files(
        self,
        sample_llm_response_text: str,
        provider_with_threads: AsyncMock,
    ):
        """Small files (<= 500 lines) pass full content to verify-fixes prompt."""
        small_content = "line\n" * 100  # 100 lines — well under threshold
        provider_with_threads.get_file_content = AsyncMock(return_value=small_content)

        verify_response = json.dumps({"results": []})
        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        llm.complete = AsyncMock(return_value=verify_response)
        llm.walkthrough = AsyncMock(
            return_value=json.dumps({"summary": "walkthrough", "change_groups": []})
        )
        llm.review = AsyncMock(return_value=sample_llm_response_text)
        llm.complete_agentic = AsyncMock(return_value={"content": "", "tool_calls": []})

        engine = ReviewEngine(
            config=MiraConfig(), llm=llm, provider=provider_with_threads, bot_name="mira"
        )
        await engine.review_pr("https://github.com/test/repo/pull/1")

        # Verify the LLM was called with line-numbered file content in the prompt
        verify_call = llm.complete.call_args_list[0]
        prompt_content = verify_call[0][0][1]["content"]
        # Content should be line-numbered (e.g. "  1| line")
        assert "1| line" in prompt_content
        assert "100| line" in prompt_content

    @pytest.mark.asyncio
    async def test_unresolved_threads_passed_to_review(
        self,
        sample_llm_response_text: str,
        provider_with_threads: AsyncMock,
        threads: list[UnresolvedThread],
    ):
        """Unresolved threads are passed as existing_comments to the review prompt."""
        # T1 fixed, T2 not fixed — T2 should be passed to review
        verify_response = json.dumps(
            {"results": [{"id": "T1", "fixed": True}, {"id": "T2", "fixed": False}]}
        )

        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        llm.complete = AsyncMock(return_value=verify_response)
        llm.walkthrough = AsyncMock(
            return_value=json.dumps({"summary": "walkthrough", "change_groups": []})
        )
        llm.review = AsyncMock(return_value=sample_llm_response_text)
        llm.complete_agentic = AsyncMock(return_value={"content": "", "tool_calls": []})

        engine = ReviewEngine(
            config=MiraConfig(), llm=llm, provider=provider_with_threads, bot_name="mira"
        )

        with patch(
            "mira.core.engine.build_review_prompt",
            wraps=__import__(
                "mira.llm.prompts.review", fromlist=["build_review_prompt"]
            ).build_review_prompt,
        ) as mock_build:
            await engine.review_pr("https://github.com/test/repo/pull/1")

            # build_review_prompt should have been called with existing_comments
            assert mock_build.call_count >= 1
            # Check the first chunk call — should include the unresolved T2 thread
            _, first_kwargs = mock_build.call_args_list[0]
            assert "existing_comments" in first_kwargs
            existing = first_kwargs["existing_comments"]
            assert len(existing) == 1
            assert existing[0].thread_id == "T2"

    @pytest.mark.asyncio
    async def test_skips_when_no_unresolved_threads(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """No LLM call or resolve when no unresolved threads exist."""
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])

        engine = ReviewEngine(
            config=MiraConfig(), llm=mock_llm, provider=mock_provider, bot_name="mira"
        )
        await engine.review_pr("https://github.com/test/repo/pull/1")

        mock_provider.get_all_bot_threads.assert_awaited()
        mock_provider.resolve_threads.assert_not_called()

    @pytest.mark.asyncio
    async def test_continues_review_when_resolution_raises(
        self, mock_llm: LLMProvider, mock_provider: AsyncMock
    ):
        """Review continues even if thread resolution fails."""
        mock_provider.get_all_bot_threads = AsyncMock(side_effect=RuntimeError("GraphQL exploded"))

        engine = ReviewEngine(
            config=MiraConfig(), llm=mock_llm, provider=mock_provider, bot_name="mira"
        )
        result = await engine.review_pr("https://github.com/test/repo/pull/1")

        # Review should still complete
        assert result is not None
        mock_provider.get_pr_diff.assert_awaited_once()


class TestShortThreadDescription:
    """Helper that extracts a one-line summary from a bot review-comment body
    for use as 'already addressed' context in follow-up rounds."""

    def test_extracts_bold_title(self):
        from mira.core.threads import short_thread_description as _short_thread_description

        body = "🐛 **Bug**\n⚠️ Warning\n\n**Resource leak in handler**\n\nLong body text."
        assert _short_thread_description(body) == "Resource leak in handler"

    def test_skips_badge_lines(self):
        from mira.core.threads import short_thread_description as _short_thread_description

        body = "⚠️ **Error Handling**\n💡 Suggestion\n\n**Catches every exception too broadly**"
        assert "Catches every exception" in _short_thread_description(body)

    def test_falls_back_to_first_line(self):
        from mira.core.threads import short_thread_description as _short_thread_description

        body = "Plain text comment without a bold title.\nMore detail follows."
        assert _short_thread_description(body) == "Plain text comment without a bold title."

    def test_truncates_long_descriptions(self):
        from mira.core.threads import short_thread_description as _short_thread_description

        body = "**" + ("very long title " * 20) + "**"
        assert len(_short_thread_description(body)) <= 160

    def test_empty_returns_empty(self):
        from mira.core.threads import short_thread_description as _short_thread_description

        assert _short_thread_description("") == ""
        assert _short_thread_description("   \n  \n") == ""


class TestRoundDetectionWiring:
    """review_pr should detect round number from existing bot threads and
    pass it through, plus collect resolved threads as context."""

    @pytest.mark.asyncio
    async def test_review_pr_detects_round_2_when_threads_exist(self, monkeypatch):
        """If the bot has already left threads on the PR, review_round=2."""
        from unittest.mock import AsyncMock, MagicMock

        from mira.core.engine import ReviewEngine
        from mira.models import BotThreadRecord, PRInfo

        mock_provider = MagicMock()
        mock_provider.get_pr_info = AsyncMock(
            return_value=PRInfo(
                title="t",
                description="",
                base_branch="main",
                head_branch="f",
                url="https://github.com/o/r/pull/1",
                number=1,
                owner="o",
                repo="r",
            )
        )
        mock_provider.get_pr_diff = AsyncMock(return_value="")
        mock_provider.get_unresolved_bot_threads = AsyncMock(return_value=[])
        mock_provider.get_all_bot_threads = AsyncMock(
            return_value=[
                BotThreadRecord(
                    thread_id="t1",
                    path="a.py",
                    line=10,
                    body="**Already-fixed concern**",
                    is_resolved=True,
                ),
            ]
        )
        mock_provider.find_bot_comment = AsyncMock(return_value=None)
        mock_provider.post_comment = AsyncMock()
        mock_provider.update_comment = AsyncMock()
        mock_provider.resolve_outdated_review_threads = AsyncMock(return_value=0)
        mock_provider.start_check_run = AsyncMock(return_value=0)
        mock_provider.finish_check_run = AsyncMock()

        captured: dict = {}

        async def fake_internal(self, diff_text, **kwargs):
            captured["review_round"] = kwargs.get("review_round")
            captured["resolved_threads"] = kwargs.get("resolved_threads")
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)

        engine = ReviewEngine(
            config=MiraConfig(),
            llm=AsyncMock(),
            provider=mock_provider,
            bot_name="mira",
        )
        await engine.review_pr("https://github.com/o/r/pull/1")

        assert captured["review_round"] == 2
        assert captured["resolved_threads"] is not None
        assert len(captured["resolved_threads"]) == 1
        assert captured["resolved_threads"][0]["path"] == "a.py"
        assert captured["resolved_threads"][0]["line"] == 10
        assert "Already-fixed concern" in captured["resolved_threads"][0]["description"]

    @pytest.mark.asyncio
    async def test_review_rest_stays_round_1_despite_threads(self, monkeypatch):
        """review-rest reviews never-seen files, so it stays round 1 (full
        thresholds) even though the first pass left threads behind."""
        from unittest.mock import AsyncMock, MagicMock

        from mira.core.engine import ReviewEngine
        from mira.models import BotThreadRecord, PRInfo

        mock_provider = MagicMock()
        mock_provider.get_pr_info = AsyncMock(
            return_value=PRInfo(
                title="t",
                description="",
                base_branch="main",
                head_branch="f",
                url="https://github.com/o/r/pull/1",
                number=1,
                owner="o",
                repo="r",
            )
        )
        mock_provider.get_pr_diff = AsyncMock(return_value="")
        mock_provider.get_unresolved_bot_threads = AsyncMock(return_value=[])
        mock_provider.get_all_bot_threads = AsyncMock(
            return_value=[
                BotThreadRecord(thread_id="t1", path="a.py", line=10, body="x", is_resolved=False),
            ]
        )
        mock_provider.find_bot_comment = AsyncMock(return_value=None)
        mock_provider.post_comment = AsyncMock()
        mock_provider.update_comment = AsyncMock()
        mock_provider.resolve_outdated_review_threads = AsyncMock(return_value=0)
        mock_provider.start_check_run = AsyncMock(return_value=0)
        mock_provider.finish_check_run = AsyncMock()

        captured: dict = {}

        async def fake_internal(self, diff_text, **kwargs):
            captured["review_round"] = kwargs.get("review_round")
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)

        engine = ReviewEngine(
            config=MiraConfig(),
            llm=AsyncMock(),
            provider=mock_provider,
            bot_name="mira",
        )
        engine._review_only_paths = {"src/skipped.py"}
        await engine.review_pr("https://github.com/o/r/pull/1")

        assert captured["review_round"] == 1

    @pytest.mark.asyncio
    async def test_review_pr_round_1_when_no_prior_threads(self, monkeypatch):
        """First review on a PR — no bot threads yet, round=1."""
        from unittest.mock import AsyncMock, MagicMock

        from mira.core.engine import ReviewEngine
        from mira.models import PRInfo

        mock_provider = MagicMock()
        mock_provider.get_pr_info = AsyncMock(
            return_value=PRInfo(
                title="t",
                description="",
                base_branch="main",
                head_branch="f",
                url="https://github.com/o/r/pull/1",
                number=1,
                owner="o",
                repo="r",
            )
        )
        mock_provider.get_pr_diff = AsyncMock(return_value="")
        mock_provider.get_unresolved_bot_threads = AsyncMock(return_value=[])
        mock_provider.get_all_bot_threads = AsyncMock(return_value=[])
        mock_provider.find_bot_comment = AsyncMock(return_value=None)
        mock_provider.post_comment = AsyncMock()
        mock_provider.update_comment = AsyncMock()
        mock_provider.resolve_outdated_review_threads = AsyncMock(return_value=0)
        mock_provider.start_check_run = AsyncMock(return_value=0)
        mock_provider.finish_check_run = AsyncMock()

        captured: dict = {}

        async def fake_internal(self, diff_text, **kwargs):
            captured["review_round"] = kwargs.get("review_round")
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)

        engine = ReviewEngine(
            config=MiraConfig(),
            llm=AsyncMock(),
            provider=mock_provider,
            bot_name="mira",
        )
        await engine.review_pr("https://github.com/o/r/pull/1")

        assert captured["review_round"] == 1


class TestIncrementalDiff:
    """Round 2+ should review only commits pushed since the last review."""

    def _make_thread(self, **kw):
        from mira.models import BotThreadRecord

        defaults = {"thread_id": "t", "path": "a.py", "line": 1, "body": "x", "is_resolved": False}
        defaults.update(kw)
        return BotThreadRecord(**defaults)

    def _provider_with_threads_and_compare(self, threads, full_diff="FULL", incremental="INCR"):
        from mira.models import PRInfo

        mock_provider = MagicMock()
        mock_provider.get_pr_info = AsyncMock(
            return_value=PRInfo(
                title="t",
                description="",
                base_branch="main",
                head_branch="f",
                url="https://github.com/o/r/pull/1",
                number=1,
                owner="o",
                repo="r",
                head_sha="HEAD_SHA",
            )
        )
        mock_provider.get_pr_diff = AsyncMock(return_value=full_diff)
        mock_provider.get_compare_diff = AsyncMock(return_value=incremental)
        mock_provider.get_unresolved_bot_threads = AsyncMock(return_value=[])
        mock_provider.get_all_bot_threads = AsyncMock(return_value=threads)
        mock_provider.find_bot_comment = AsyncMock(return_value=None)
        mock_provider.post_comment = AsyncMock()
        mock_provider.update_comment = AsyncMock()
        mock_provider.resolve_outdated_review_threads = AsyncMock(return_value=0)
        mock_provider.start_check_run = AsyncMock(return_value=0)
        mock_provider.finish_check_run = AsyncMock()
        return mock_provider

    @pytest.mark.asyncio
    async def test_round_2_uses_incremental_when_sha_stored(self, monkeypatch):
        """If a last_reviewed_sha exists for this PR, fetch and use the
        incremental diff (last_sha..head_sha) instead of the full PR diff."""
        from mira.core.engine import ReviewEngine

        mock_provider = self._provider_with_threads_and_compare(
            threads=[self._make_thread()],
        )

        mock_db = MagicMock()
        mock_db.get_last_reviewed_sha = MagicMock(return_value="OLD_SHA")
        mock_db.get_repo = MagicMock(return_value=None)
        mock_db.set_last_reviewed_sha = MagicMock()
        monkeypatch.setattr("mira.dashboard.api._app_db", mock_db)

        captured: dict = {}

        async def fake_internal(self, diff_text, **kwargs):
            captured["diff_text"] = diff_text
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)

        engine = ReviewEngine(
            config=MiraConfig(),
            llm=AsyncMock(),
            provider=mock_provider,
            bot_name="mira",
        )
        await engine.review_pr("https://github.com/o/r/pull/1")

        # Compare API was called with the right SHAs and result was used.
        mock_provider.get_compare_diff.assert_awaited_once()
        args = mock_provider.get_compare_diff.call_args
        assert args.args[1] == "OLD_SHA"
        assert args.args[2] == "HEAD_SHA"
        assert captured["diff_text"] == "INCR"

    @pytest.mark.asyncio
    async def test_full_revalidation_uses_complete_pr_diff_when_sha_stored(self, monkeypatch):
        """Corporate mode must inspect the complete current PR after every push."""
        from mira.core.engine import ReviewEngine

        mock_provider = self._provider_with_threads_and_compare(
            threads=[self._make_thread()], full_diff="FULL", incremental="INCR"
        )
        mock_db = MagicMock()
        mock_db.get_last_reviewed_sha = MagicMock(return_value="OLD_SHA")
        mock_db.get_repo = MagicMock(return_value=None)
        mock_db.set_last_reviewed_sha = MagicMock()
        monkeypatch.setattr("mira.dashboard.api._app_db", mock_db)

        captured: dict = {}

        async def fake_internal(self, diff_text, **kwargs):
            captured["diff_text"] = diff_text
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)
        config = MiraConfig()
        config.review.full_revalidation_on_synchronize = True
        engine = ReviewEngine(
            config=config, llm=AsyncMock(), provider=mock_provider, bot_name="mira"
        )

        await engine.review_pr("https://github.com/o/r/pull/1")

        mock_provider.get_compare_diff.assert_not_called()
        assert captured["diff_text"] == "FULL"

    @pytest.mark.asyncio
    async def test_round_2_falls_back_to_full_diff_when_no_sha(self, monkeypatch):
        """Missing last_reviewed_sha → no incremental fetch, full diff used.
        Backward compat for PRs that existed before the feature shipped."""
        from mira.core.engine import ReviewEngine

        mock_provider = self._provider_with_threads_and_compare(
            threads=[self._make_thread()],
        )

        mock_db = MagicMock()
        mock_db.get_last_reviewed_sha = MagicMock(return_value="")
        mock_db.get_repo = MagicMock(return_value=None)
        mock_db.set_last_reviewed_sha = MagicMock()
        monkeypatch.setattr("mira.dashboard.api._app_db", mock_db)

        captured: dict = {}

        async def fake_internal(self, diff_text, **kwargs):
            captured["diff_text"] = diff_text
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)

        engine = ReviewEngine(
            config=MiraConfig(),
            llm=AsyncMock(),
            provider=mock_provider,
            bot_name="mira",
        )
        await engine.review_pr("https://github.com/o/r/pull/1")

        mock_provider.get_compare_diff.assert_not_called()
        assert captured["diff_text"] == "FULL"

    @pytest.mark.asyncio
    async def test_round_1_does_not_use_compare(self, monkeypatch):
        """Round 1 must always do a full review — no incremental."""
        from mira.core.engine import ReviewEngine

        mock_provider = self._provider_with_threads_and_compare(threads=[])

        mock_db = MagicMock()
        mock_db.get_last_reviewed_sha = MagicMock(return_value="OLD_SHA")
        mock_db.get_repo = MagicMock(return_value=None)
        mock_db.set_last_reviewed_sha = MagicMock()
        monkeypatch.setattr("mira.dashboard.api._app_db", mock_db)

        async def fake_internal(self, diff_text, **kwargs):
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)

        engine = ReviewEngine(
            config=MiraConfig(),
            llm=AsyncMock(),
            provider=mock_provider,
            bot_name="mira",
        )
        await engine.review_pr("https://github.com/o/r/pull/1")

        mock_provider.get_compare_diff.assert_not_called()

    @pytest.mark.asyncio
    async def test_records_head_sha_after_review(self, monkeypatch):
        """After a successful review, the current head SHA is anchored so
        round 2 has a base for the incremental diff."""
        from mira.core.engine import ReviewEngine

        mock_provider = self._provider_with_threads_and_compare(threads=[])

        mock_db = MagicMock()
        mock_db.get_last_reviewed_sha = MagicMock(return_value="")
        mock_db.get_repo = MagicMock(return_value=None)
        mock_db.set_last_reviewed_sha = MagicMock()
        monkeypatch.setattr("mira.dashboard.api._app_db", mock_db)

        async def fake_internal(self, diff_text, **kwargs):
            from mira.models import ReviewResult

            return ReviewResult(comments=[], summary="")

        monkeypatch.setattr(ReviewEngine, "_review_diff_internal", fake_internal)

        engine = ReviewEngine(
            config=MiraConfig(),
            llm=AsyncMock(),
            provider=mock_provider,
            bot_name="mira",
        )
        await engine.review_pr("https://github.com/o/r/pull/1")

        mock_db.set_last_reviewed_sha.assert_called_once_with(
            "o", "r", 1, "HEAD_SHA", platform="github"
        )


class TestSelfCritique:
    """Second-pass critique drops confidently-wrong findings before posting."""

    def _make_comment(self, **kw):
        defaults = {
            "path": "src/x.py",
            "line": 10,
            "end_line": None,
            "severity": Severity.WARNING,
            "category": "bug",
            "title": "Test issue",
            "body": "Body text",
            "confidence": 0.85,
            "existing_code": "def foo(): pass",
        }
        defaults.update(kw)
        return ReviewComment(**defaults)

    @pytest.mark.asyncio
    async def test_critique_drops_unkept_comments(self, monkeypatch):
        """LLM returns keep=false for one of two; that one gets dropped."""
        from unittest.mock import AsyncMock

        comments = [
            self._make_comment(line=10, title="Real bug"),
            self._make_comment(line=20, title="False positive"),
        ]

        # Mock the critic to drop comment index 1 (the false positive).
        verdict_response = json.dumps(
            {
                "verdicts": [
                    {"index": 0, "keep": True, "reason": "valid"},
                    {"index": 1, "keep": False, "reason": "speculation"},
                ]
            }
        )

        # self_critique instantiates its own critic LLM via load_config(),
        # so patch complete_with_tools on the provider class globally.
        from mira.llm import provider as provider_mod

        async def fake_complete_with_tools(self, messages, tools, temperature=None):
            return verdict_response

        monkeypatch.setattr(
            provider_mod.LLMProvider, "complete_with_tools", fake_complete_with_tools
        )

        from mira.core.passes import self_critique

        llm = AsyncMock()
        kept = await self_critique(llm, comments)

        assert len(kept) == 1
        assert kept[0].title == "Real bug"

    @pytest.mark.asyncio
    async def test_critique_keeps_all_when_llm_fails(self, monkeypatch):
        """LLM call failure must NOT silently drop comments — keep them all."""
        from unittest.mock import AsyncMock

        comments = [self._make_comment(line=10), self._make_comment(line=20, title="Two")]

        from mira.llm import provider as provider_mod

        async def fake_complete_with_tools(self, messages, tools, temperature=None):
            raise RuntimeError("LLM down")

        monkeypatch.setattr(
            provider_mod.LLMProvider, "complete_with_tools", fake_complete_with_tools
        )

        from mira.core.passes import self_critique

        llm = AsyncMock()
        kept = await self_critique(llm, comments)

        # All originals retained on critic failure (fail-open, not fail-closed).
        assert len(kept) == 2

    @pytest.mark.asyncio
    async def test_critique_empty_input_returns_empty(self):
        """Critic should not call the LLM if there are no comments to verify."""
        from unittest.mock import AsyncMock

        from mira.core.passes import self_critique

        kept = await self_critique(AsyncMock(), [])
        assert kept == []


class TestSecurityReviewPass:
    """Dedicated security pass returns comments tagged category=security."""

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_files(self):
        from mira.core.passes import security_review_pass

        out = await security_review_pass(AsyncMock(), [], [], "title")
        assert out == []

    @pytest.mark.asyncio
    async def test_runs_llm_and_parses_comments(self, sample_diff_text):
        """Happy path: LLM returns a security finding, we get a ReviewComment."""
        from mira.core.diff_parser import parse_diff

        files = parse_diff(sample_diff_text).files
        # Pick a verbatim line from the diff so the existing_code citation
        # validates — the parser drops comments whose citation isn't in the
        # diff (anti-hallucination check).
        cited_line = None
        for h in files[0].hunks:
            for raw in h.content.splitlines():
                if raw.startswith("+") and not raw.startswith("+++"):
                    cited_line = raw[1:]
                    break
            if cited_line:
                break
        assert cited_line, "fixture must contain at least one added line"
        canned = json.dumps(
            {
                "comments": [
                    {
                        "path": files[0].path,
                        "line": 1,
                        "severity": "blocker",
                        "category": "bug",  # LLM forgot — engine should fix to security
                        "title": "SQL injection",
                        "body": "Concatenating user input into a query.",
                        "confidence": 0.9,
                        "existing_code": cited_line,
                    }
                ],
                "summary": "",
                "metadata": {"reviewed_files": 1},
            }
        )
        from mira.core.passes import security_review_pass

        llm = MagicMock(spec=LLMProvider)
        llm.complete_with_tools = AsyncMock(return_value=canned)

        out = await security_review_pass(llm, files, files, "title")
        assert len(out) == 1
        # Engine forces category=security regardless of what the LLM returned.
        assert out[0].category == "security"
        assert out[0].title == "SQL injection"

    @pytest.mark.asyncio
    async def test_returns_empty_on_llm_failure(self, sample_diff_text):
        """LLM error must not crash — return empty so main review proceeds."""
        from mira.core.diff_parser import parse_diff
        from mira.core.passes import security_review_pass

        files = parse_diff(sample_diff_text).files
        llm = MagicMock(spec=LLMProvider)
        llm.complete_with_tools = AsyncMock(side_effect=RuntimeError("LLM down"))

        out = await security_review_pass(llm, files, files, "title")
        assert out == []

    @pytest.mark.asyncio
    async def test_uses_security_llm_not_main_llm(self, sample_diff_text):
        """When security_llm is passed, it is called — not the main llm."""
        from mira.core.diff_parser import parse_diff
        from mira.core.passes import security_review_pass

        files = parse_diff(sample_diff_text).files
        cited_line = None
        for h in files[0].hunks:
            for raw in h.content.splitlines():
                if raw.startswith("+") and not raw.startswith("+++"):
                    cited_line = raw[1:]
                    break
            if cited_line:
                break

        canned = json.dumps(
            {
                "comments": [
                    {
                        "path": files[0].path,
                        "line": 1,
                        "severity": "blocker",
                        "category": "security",
                        "title": "XSS",
                        "body": "Reflected XSS.",
                        "confidence": 0.9,
                        "existing_code": cited_line,
                    }
                ],
                "summary": "",
                "metadata": {"reviewed_files": 1},
            }
        )

        security_llm_mock = MagicMock(spec=LLMProvider)
        security_llm_mock.complete_with_tools = AsyncMock(return_value=canned)
        security_llm_mock.count_tokens = MagicMock(return_value=100)

        main_llm_mock = MagicMock(spec=LLMProvider)
        main_llm_mock.complete_with_tools = AsyncMock(
            side_effect=RuntimeError("should not be called")
        )

        out = await security_review_pass(
            main_llm_mock, files, files, "title", security_llm=security_llm_mock
        )
        assert len(out) == 1
        security_llm_mock.complete_with_tools.assert_called_once()
        main_llm_mock.complete_with_tools.assert_not_called()

    @pytest.mark.asyncio
    async def test_chunking_splits_large_diff(self):
        """With small budget, security pass splits files into chunks."""
        from mira.core.passes import security_review_pass

        # Create enough files to trigger chunking with a tiny budget
        files = []
        for i in range(5):
            hunk_content = "".join(f"+guard_{i}_{j} = '{'x' * 500}'\n" for j in range(10))
            files.append(
                FileDiff(
                    path=f"src/file{i}.py",
                    change_type=FileChangeType.MODIFIED,
                    language="python",
                    added_lines=10,
                    deleted_lines=0,
                    hunks=[HunkInfo(0, 0, 1, 10, hunk_content)],
                )
            )

        canned = json.dumps({"comments": [], "summary": "", "metadata": {"reviewed_files": 1}})

        llm = MagicMock(spec=LLMProvider)
        llm.complete_with_tools = AsyncMock(return_value=canned)
        llm.count_tokens = lambda text: len(text) // 4

        with patch("mira.core.passes.load_config") as mock_cfg:
            cfg = MiraConfig()
            cfg.llm.max_context_tokens = 4200  # each 1.3k-token file must split
            mock_cfg.return_value = cfg

            out = await security_review_pass(llm, files, files, "title", security_llm=llm)
            assert out == []
            # Should have been called more than once (multiple chunks)
            assert llm.complete_with_tools.call_count >= 2
            prompts = "\n".join(
                call.kwargs["messages"][-1]["content"]
                for call in llm.complete_with_tools.await_args_list
            )
            for i in range(5):
                for j in range(10):
                    assert prompts.count(f"+guard_{i}_{j} = ") == 1


class TestDependencyReviewPass:
    """Dependency pass flags duplicate deps and tags them category=dependency."""

    _MANIFEST_DIFF = """diff --git a/package.json b/package.json
index 1111111..2222222 100644
--- a/package.json
+++ b/package.json
@@ -1,6 +1,7 @@
 {
   "dependencies": {
     "react-table": "^7.8.0",
+    "@tanstack/react-table": "^8.10.0",
     "react": "^18.0.0"
   }
 }
"""

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_manifest_files(self):
        """No manifest changed → short-circuit before any LLM call."""
        from mira.core.passes import dependency_review_pass

        llm = MagicMock(spec=LLMProvider)
        llm.complete_with_tools = AsyncMock()

        out = await dependency_review_pass(llm, [], ["react-table"], "title")
        assert out == []
        llm.complete_with_tools.assert_not_called()

    @pytest.mark.asyncio
    async def test_runs_llm_and_tags_dependency(self):
        """Happy path: LLM flags the new table lib; category forced to dependency."""
        from mira.core.diff_parser import parse_diff
        from mira.core.passes import dependency_review_pass

        files = parse_diff(self._MANIFEST_DIFF).files
        canned = json.dumps(
            {
                "comments": [
                    {
                        "path": "package.json",
                        "line": 4,
                        "severity": "suggestion",
                        "category": "maintainability",  # LLM forgot — forced to dependency
                        "title": "Duplicate table library",
                        "body": "react-table already covers this; consolidate.",
                        "confidence": 0.85,
                        "existing_code": '    "@tanstack/react-table": "^8.10.0",',
                    }
                ],
                "summary": "",
                "metadata": {"reviewed_files": 1},
            }
        )
        llm = MagicMock(spec=LLMProvider)
        llm.complete_with_tools = AsyncMock(return_value=canned)

        out = await dependency_review_pass(llm, files, ["react-table", "react"], "title")
        assert len(out) == 1
        assert out[0].category == "dependency"
        assert out[0].title == "Duplicate table library"

    @pytest.mark.asyncio
    async def test_returns_empty_on_llm_failure(self):
        """LLM error must not crash — return empty so main review proceeds."""
        from mira.core.diff_parser import parse_diff
        from mira.core.passes import dependency_review_pass

        files = parse_diff(self._MANIFEST_DIFF).files
        llm = MagicMock(spec=LLMProvider)
        llm.complete_with_tools = AsyncMock(side_effect=RuntimeError("LLM down"))

        out = await dependency_review_pass(llm, files, ["react-table"], "title")
        assert out == []


class TestManifestFileSelection:
    """`_manifest_files` keeps changed manifests, drops lockfiles and deletions."""

    def _file(self, path, change_type):
        return SimpleNamespace(path=path, change_type=change_type)

    def test_selects_manifests_excludes_lockfiles_and_deletes(self):
        from mira.core.engine import _manifest_files
        from mira.models import FileChangeType

        files = [
            self._file("package.json", FileChangeType.MODIFIED),
            self._file("pyproject.toml", FileChangeType.ADDED),
            self._file("package-lock.json", FileChangeType.MODIFIED),  # lockfile → drop
            self._file("go.mod", FileChangeType.DELETED),  # deleted → drop
            self._file("src/app.py", FileChangeType.MODIFIED),  # not a manifest → drop
        ]
        kept = {f.path for f in _manifest_files(files)}
        assert kept == {"package.json", "pyproject.toml"}

    @pytest.mark.asyncio
    async def test_culled_manifest_still_reaches_dependency_pass(self, monkeypatch):
        """A manifest dropped by the size cull must still reach the dependency pass.

        The engine picks dependency candidates from the *pre-cull* file list on
        purpose: a big dependency bump can blow past max_file_size, and that's
        exactly the PR where a duplicate-dep warning matters most. Regression
        guard against selecting manifests off the post-cull `filtered` list.
        """
        from mira.config import MiraConfig
        from mira.core import engine as engine_mod
        from mira.core.engine import ReviewEngine

        seen: dict = {}

        async def fake_dep_pass(llm, manifest_files, existing_packages=None, pr_title="", **kw):
            seen["paths"] = [f.path for f in manifest_files]
            return []

        async def fake_sec_pass(*a, **kw):
            return []

        monkeypatch.setattr(engine_mod, "dependency_review_pass", fake_dep_pass)
        monkeypatch.setattr(engine_mod, "security_review_pass", fake_sec_pass)
        # No chunks → no main-review LLM calls; we only care about pass wiring.
        monkeypatch.setattr(engine_mod, "chunk_files", lambda *a, **kw: [])

        bump = "\n".join(f'+    "pkg-{i}": "^1.0.0",' for i in range(200))
        diff = (
            "diff --git a/package.json b/package.json\n"
            "index 1111111..2222222 100644\n"
            "--- a/package.json\n"
            "+++ b/package.json\n"
            "@@ -1,2 +1,202 @@\n"
            " {\n"
            f"{bump}\n"
            " }\n"
            "diff --git a/src/app.py b/src/app.py\n"
            "index 3333333..4444444 100644\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,2 +1,3 @@\n"
            " import os\n"
            "+x = 1\n"
            " y = 2\n"
        )

        config = MiraConfig()
        config.review.walkthrough = False
        config.review.self_critique = False
        config.review.security_pass = False
        config.review.dependency_overlap = True
        # Small enough that the 200-line package.json diff is culled, but the
        # tiny source file survives (so we don't hit the no-files early return).
        config.review.max_file_size = 200

        engine = ReviewEngine(config=config, llm=AsyncMock(), provider=None)
        result = await engine._review_diff_internal(diff)

        assert result.reviewed_paths == ["src/app.py"], "manifest should be culled"
        assert seen.get("paths") == ["package.json"], "pass must still see the manifest"


class TestRegenerateSummary:
    """Summary prose must describe only issues that were actually filed."""

    def _comment(self, **kw):
        defaults = {
            "path": "src/x.py",
            "line": 10,
            "end_line": None,
            "severity": Severity.WARNING,
            "category": "bug",
            "title": "t",
            "body": "b",
            "confidence": 0.9,
        }
        defaults.update(kw)
        return ReviewComment(**defaults)

    @pytest.mark.asyncio
    async def test_returns_no_issues_when_nothing_filed(self):
        """Empty inputs short-circuit before any LLM call."""
        from mira.core.passes import regenerate_summary

        out = await regenerate_summary(AsyncMock(), [], [], "title", "desc", fallback="x")
        assert out == "No issues found."

    @pytest.mark.asyncio
    async def test_uses_cheap_llm_output(self, monkeypatch):
        """Successful regen returns the cheap LLM's prose, stripped."""
        from mira.core.passes import regenerate_summary
        from mira.llm import provider as provider_mod

        async def fake_complete(self, messages, json_mode=True, temperature=None, max_tokens=None):
            return "  Fresh summary based on filed issues only.  "

        monkeypatch.setattr(provider_mod.LLMProvider, "complete", fake_complete)

        out = await regenerate_summary(
            AsyncMock(), [self._comment()], [], "title", "desc", fallback="old summary"
        )
        assert out == "Fresh summary based on filed issues only."

    @pytest.mark.asyncio
    async def test_falls_back_on_llm_failure(self, monkeypatch):
        """LLM error must not crash the review — use the original summary."""
        from mira.core.passes import regenerate_summary
        from mira.llm import provider as provider_mod

        async def fake_complete(self, messages, json_mode=True, temperature=None, max_tokens=None):
            raise RuntimeError("LLM down")

        monkeypatch.setattr(provider_mod.LLMProvider, "complete", fake_complete)

        out = await regenerate_summary(
            AsyncMock(), [self._comment()], [], "t", "d", fallback="original prose"
        )
        assert out == "original prose"

    @pytest.mark.asyncio
    async def test_falls_back_when_llm_returns_empty(self, monkeypatch):
        """Empty LLM output → use fallback so summary is never blank."""
        from mira.core.passes import regenerate_summary
        from mira.llm import provider as provider_mod

        async def fake_complete(self, messages, json_mode=True, temperature=None, max_tokens=None):
            return "   "

        monkeypatch.setattr(provider_mod.LLMProvider, "complete", fake_complete)

        out = await regenerate_summary(
            AsyncMock(), [self._comment()], [], "t", "d", fallback="fallback"
        )
        assert out == "fallback"

    @pytest.mark.asyncio
    async def test_caps_generated_summary_and_output_tokens(self, monkeypatch):
        """Runaway model output is bounded before it can reach a provider."""
        from mira.core.passes import regenerate_summary
        from mira.llm import provider as provider_mod

        async def fake_complete(self, messages, json_mode=True, temperature=None, max_tokens=None):
            assert max_tokens == 512
            return "word " * 1_000

        monkeypatch.setattr(provider_mod.LLMProvider, "complete", fake_complete)

        out = await regenerate_summary(
            AsyncMock(), [self._comment()], [], "t", "d", fallback="fallback"
        )

        assert len(out) <= 2_000
        assert out.endswith("… [summary truncated]")

    @pytest.mark.asyncio
    async def test_caps_fallback_after_llm_failure(self, monkeypatch):
        """The fallback path has the same hard character limit."""
        from mira.core.passes import regenerate_summary
        from mira.llm import provider as provider_mod

        async def fake_complete(self, messages, json_mode=True, temperature=None, max_tokens=None):
            raise RuntimeError("LLM down")

        monkeypatch.setattr(provider_mod.LLMProvider, "complete", fake_complete)

        out = await regenerate_summary(
            AsyncMock(), [self._comment()], [], "t", "d", fallback="fallback " * 1_000
        )

        assert len(out) <= 2_000
        assert out.endswith("… [summary truncated]")


class TestDropOrphanKeyIssues:
    """Key Issues table must stay in sync with surviving inline comments."""

    def _comment(self, path="src/x.py", line=10, end_line=None):
        return ReviewComment(
            path=path,
            line=line,
            end_line=end_line,
            severity=Severity.WARNING,
            category="bug",
            title="t",
            body="b",
            confidence=0.9,
        )

    def test_drops_orphan_when_inline_filtered_out(self):
        # Inline comment for line 1037 was dropped; its key_issue must go too.
        comments = [self._comment(line=700)]
        key_issues = [
            KeyIssue(issue="kept", path="src/x.py", line=700),
            KeyIssue(issue="orphan", path="src/x.py", line=1037),
        ]
        kept = _drop_orphan_key_issues(key_issues, comments)
        assert [k.line for k in kept] == [700]

    def test_keeps_when_line_within_comment_range(self):
        # Multi-line comment covers lines 50-55; key_issue at 53 is kept.
        comments = [self._comment(line=50, end_line=55)]
        key_issues = [KeyIssue(issue="mid-range", path="src/x.py", line=53)]
        assert _drop_orphan_key_issues(key_issues, comments) == key_issues

    def test_keeps_within_line_tolerance(self):
        # LLM filed inline at 296 but key_issue at 290 — same finding, off
        # by a few lines. Should still be kept.
        comments = [self._comment(line=296)]
        key_issues = [KeyIssue(issue="off by 6", path="src/x.py", line=290)]
        assert _drop_orphan_key_issues(key_issues, comments) == []
        # Within ±3 should match.
        assert _drop_orphan_key_issues(
            [KeyIssue(issue="off by 3", path="src/x.py", line=293)],
            comments,
        ) == [KeyIssue(issue="off by 3", path="src/x.py", line=293)]

    def test_path_mismatch_drops_key_issue(self):
        # Same line, different path — must not match.
        comments = [self._comment(path="src/a.py", line=10)]
        key_issues = [KeyIssue(issue="other file", path="src/b.py", line=10)]
        assert _drop_orphan_key_issues(key_issues, comments) == []

    def test_empty_comments_drops_all(self):
        # If self-critique drops every comment, no key_issues should survive.
        key_issues = [KeyIssue(issue="x", path="src/x.py", line=1)]
        assert _drop_orphan_key_issues(key_issues, []) == []

    def test_empty_key_issues_returns_empty(self):
        comments = [self._comment(line=10)]
        assert _drop_orphan_key_issues([], comments) == []


class TestGlobalRules:
    """Global rules must come from the shared app DB (issue #123), not a
    throwaway SQLite AppDatabase() that ignores DATABASE_URL."""

    def _capture_build(self):
        from mira.llm.prompts.review import build_review_prompt

        return patch("mira.core.engine.build_review_prompt", wraps=build_review_prompt)

    @pytest.mark.asyncio
    async def test_global_rules_read_from_shared_app_db(
        self, mock_llm, mock_provider, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))

        mock_db = MagicMock()
        mock_db.get_global_rules_text.return_value = ["Security: Never log tokens"]
        mock_db.get_last_reviewed_sha.return_value = ""
        mock_db.get_repo.return_value = None
        monkeypatch.setattr("mira.dashboard.api._app_db", mock_db)

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        with self._capture_build() as mock_build:
            await engine.review_pr("https://github.com/test/repo/pull/1")

        _, kwargs = mock_build.call_args_list[0]
        assert kwargs["custom_rules"][0] == {
            "title": "Security",
            "content": "Never log tokens",
        }
        # No throwaway AppDatabase() → no stray SQLite file in the index dir.
        assert not (tmp_path / "_app.db").exists()

    @pytest.mark.asyncio
    async def test_no_app_db_degrades_cleanly(self, mock_llm, mock_provider, monkeypatch, tmp_path):
        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
        monkeypatch.setattr("mira.dashboard.api._app_db", None)

        engine = ReviewEngine(config=MiraConfig(), llm=mock_llm, provider=mock_provider)
        with self._capture_build() as mock_build:
            await engine.review_pr("https://github.com/test/repo/pull/1")

        _, kwargs = mock_build.call_args_list[0]
        assert not kwargs["custom_rules"]
        assert not (tmp_path / "_app.db").exists()


_TWO_FILE_DIFF = """\
diff --git a/src/a.py b/src/a.py
index 0000001..0000002 100644
--- a/src/a.py
+++ b/src/a.py
@@ -10,2 +10,3 @@ def f():
 context
-old
+new
+more
diff --git a/src/b.py b/src/b.py
index 0000003..0000004 100644
--- a/src/b.py
+++ b/src/b.py
@@ -1,2 +1,2 @@
-x = 1
+x = 2
 y = 3
"""


class TestDiffLineMap:
    def test_maps_new_side_hunk_ranges(self):
        line_map = _diff_line_map(_TWO_FILE_DIFF)
        assert line_map["src/a.py"] == {10, 11, 12}
        assert line_map["src/b.py"] == {1, 2}

    def test_garbage_diff_yields_empty_map(self):
        assert _diff_line_map("not a diff") == {}


class TestDropUnanchorableComments:
    """Comments outside the PR's base diff would 422 on GitHub — drop pre-post."""

    def _comment(self, path="src/a.py", line=11, end_line=None):
        return ReviewComment(
            path=path,
            line=line,
            end_line=end_line,
            severity=Severity.WARNING,
            category="bug",
            title="t",
            body="b",
            confidence=0.9,
        )

    def test_keeps_comment_inside_hunk(self):
        line_map = _diff_line_map(_TWO_FILE_DIFF)
        kept, dropped = _drop_unanchorable_comments([self._comment(line=11)], line_map)
        assert len(kept) == 1 and dropped == []

    def test_drops_comment_outside_hunk(self):
        # Line 955 of a mainline file the PR never touched — the PR #90 case.
        line_map = _diff_line_map(_TWO_FILE_DIFF)
        comments = [self._comment(path="src/mira/index/pg_store.py", line=955)]
        kept, dropped = _drop_unanchorable_comments(comments, line_map)
        assert kept == [] and len(dropped) == 1

    def test_drops_when_line_in_diff_file_but_outside_hunks(self):
        line_map = _diff_line_map(_TWO_FILE_DIFF)
        kept, dropped = _drop_unanchorable_comments([self._comment(line=500)], line_map)
        assert kept == [] and len(dropped) == 1

    def test_multiline_comment_needs_both_ends_in_diff(self):
        line_map = _diff_line_map(_TWO_FILE_DIFF)
        kept, dropped = _drop_unanchorable_comments([self._comment(line=11, end_line=40)], line_map)
        assert kept == [] and len(dropped) == 1


class TestRestrictDiffToPaths:
    """Round-2 merge commits pull main's changes into the compare diff —
    review only the PR's own files."""

    def test_keeps_only_named_paths(self):
        out = _restrict_diff_to_paths(_TWO_FILE_DIFF, {"src/b.py"})
        assert "src/b.py" in out
        assert "src/a.py" not in out
        assert out.startswith("diff --git a/src/b.py")

    def test_all_paths_kept_verbatim(self):
        assert _restrict_diff_to_paths(_TWO_FILE_DIFF, {"src/a.py", "src/b.py"}) == _TWO_FILE_DIFF

    def test_no_matching_paths_yields_empty(self):
        assert _restrict_diff_to_paths(_TWO_FILE_DIFF, {"other.py"}).strip() == ""

    def test_restricted_diff_still_parses(self):
        out = _restrict_diff_to_paths(_TWO_FILE_DIFF, {"src/a.py"})
        patch_set = parse_diff(out)
        assert [f.path for f in patch_set.files] == ["src/a.py"]


class TestAgenticToolsOnIndexedRepos:
    """Agentic tools should be available on indexed repos when enabled."""

    def _make_provider(self) -> MagicMock:
        from mira.models import PRInfo

        mock_provider = MagicMock()
        mock_provider.get_pr_info = AsyncMock(
            return_value=PRInfo(
                title="t",
                description="",
                base_branch="main",
                head_branch="f",
                url="https://github.com/test/repo/pull/1",
                number=1,
                owner="test",
                repo="repo",
            )
        )
        mock_provider.get_pr_diff = AsyncMock(return_value=_TWO_FILE_DIFF)
        mock_provider.get_repo_tree = AsyncMock(return_value=["src/a.py", "src/b.py"])
        mock_provider.get_unresolved_bot_threads = AsyncMock(return_value=[])
        mock_provider.find_bot_comment = AsyncMock(return_value=None)
        mock_provider.post_comment = AsyncMock()
        mock_provider.update_comment = AsyncMock()
        mock_provider.resolve_outdated_review_threads = AsyncMock(return_value=0)
        return mock_provider

    @pytest.mark.asyncio
    async def test_fetcher_set_on_indexed_repo_with_agentic_tools(self, monkeypatch, tmp_path):
        """When agentic_tools=True and index has data, _agentic_source_fetcher
        is set so the reviewer can use read_file/grep_repo."""
        from unittest.mock import MagicMock

        from mira.config import MiraConfig
        from mira.core.engine import ReviewEngine
        from mira.index.store import FileSummary, IndexStore

        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))

        store = IndexStore.open("test", "repo")
        store.upsert_summary(
            FileSummary(path="src/a.py", language="python", summary="Module a", content_hash="h")
        )
        store.close()

        config = MiraConfig()
        config.review.agentic_tools = True
        config.review.code_context = True
        config.review.security_pass = False
        config.review.self_critique = False

        mock_llm = MagicMock()
        mock_llm.review = AsyncMock(return_value="{}")
        mock_llm.count_tokens = MagicMock(return_value=100)
        mock_llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        engine = ReviewEngine(config=config, llm=mock_llm, provider=self._make_provider())
        await engine.review_pr("https://github.com/test/repo/pull/1")

        assert engine._agentic_source_fetcher is not None

    @pytest.mark.asyncio
    async def test_fetcher_not_set_when_agentic_tools_disabled(self, monkeypatch, tmp_path):
        """When agentic_tools=False, _agentic_source_fetcher stays None even
        on indexed repos."""
        from unittest.mock import MagicMock

        from mira.config import MiraConfig
        from mira.core.engine import ReviewEngine
        from mira.index.store import FileSummary, IndexStore

        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))

        store = IndexStore.open("test", "repo")
        store.upsert_summary(
            FileSummary(path="src/a.py", language="python", summary="Module a", content_hash="h")
        )
        store.close()

        config = MiraConfig()
        config.review.agentic_tools = False
        config.review.code_context = True
        config.review.security_pass = False
        config.review.self_critique = False

        mock_llm = MagicMock()
        mock_llm.review = AsyncMock(return_value="{}")
        mock_llm.count_tokens = MagicMock(return_value=100)
        mock_llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        engine = ReviewEngine(config=config, llm=mock_llm, provider=self._make_provider())
        await engine.review_pr("https://github.com/test/repo/pull/1")

        assert engine._agentic_source_fetcher is None


class TestAgenticSecurityPass(TestAgenticToolsOnIndexedRepos):
    """Security pass runs the agentic loop when enabled; one-shot when it bails."""

    _SECURITY_FILE_DIFF = FileDiff(
        path="src/auth.py",
        change_type=FileChangeType.MODIFIED,
        language="python",
        added_lines=3,
        deleted_lines=0,
        hunks=[
            SimpleNamespace(
                target_start=1,
                target_length=4,
                content=" x = 0\n+y = 1\n+if y == SECRET:\n+    login()\n",
            )
        ],
    )

    _SECURITY_CANNED = json.dumps(
        {
            "comments": [
                {
                    "path": "src/auth.py",
                    "line": 2,
                    "severity": "blocker",
                    "category": "security",
                    "title": "Hardcoded secret",
                    "body": "Do not hardcode the auth token.",
                    "confidence": 0.9,
                }
            ],
            "summary": "s",
            "metadata": {"reviewed_files": 1},
        }
    )

    async def _engine_with_index(self, monkeypatch, tmp_path, **config_overrides):
        from mira.config import MiraConfig
        from mira.core.engine import ReviewEngine
        from mira.index.store import FileSummary, IndexStore

        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))

        store = IndexStore.open("test", "repo")
        store.upsert_summary(
            FileSummary(path="src/a.py", language="python", summary="Module a", content_hash="h")
        )
        store.close()

        config = MiraConfig()
        config.review.agentic_tools = True
        config.review.code_context = True
        config.review.self_critique = False
        for key, value in config_overrides.items():
            setattr(config.review, key, value)

        mock_llm = MagicMock()
        mock_llm.review = AsyncMock(return_value="{}")
        mock_llm.count_tokens = MagicMock(return_value=100)
        mock_llm.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        engine = ReviewEngine(config=config, llm=mock_llm, provider=self._make_provider())
        await engine.review_pr("https://github.com/test/repo/pull/1")
        return engine

    @pytest.mark.asyncio
    async def test_security_agentic_factory_built(self, monkeypatch, tmp_path):
        """security_agentic on (default) + live fetcher → pass gets a factory
        that yields per-chunk AgenticToolExecutor instances."""
        from mira.core import engine as engine_mod
        from mira.llm.agentic_tools import AgenticToolExecutor

        seen: dict = {}

        async def fake_sec_pass(llm, files, narrowed, pr_title="", **kw):
            seen.update(kw)
            return []

        monkeypatch.setattr(engine_mod, "security_review_pass", fake_sec_pass)

        engine = await self._engine_with_index(
            monkeypatch, tmp_path, security_pass=True, security_agentic=True
        )

        assert engine._agentic_source_fetcher is not None
        factory = seen["agentic_executor_factory"]
        assert callable(factory)

        exec1, exec2 = factory(), factory()
        assert isinstance(exec1, AgenticToolExecutor)
        assert isinstance(exec2, AgenticToolExecutor)
        assert exec1 is not exec2, "factory must yield a fresh executor per chunk"
        assert exec1.source_fetcher is engine._agentic_source_fetcher
        assert exec1.repo_tree == list(engine._agentic_repo_tree)
        assert seen["security_llm"] is engine.security_llm

    @pytest.mark.asyncio
    async def test_security_agentic_off_no_factory(self, monkeypatch, tmp_path):
        """security_agentic=False → factory stays None even with a live fetcher."""
        from mira.core import engine as engine_mod

        seen: dict = {}

        async def fake_sec_pass(llm, files, narrowed, pr_title="", **kw):
            seen.update(kw)
            return []

        monkeypatch.setattr(engine_mod, "security_review_pass", fake_sec_pass)

        engine = await self._engine_with_index(
            monkeypatch, tmp_path, security_pass=True, security_agentic=False
        )

        assert engine._agentic_source_fetcher is not None
        assert seen["agentic_executor_factory"] is None

    @pytest.mark.asyncio
    async def test_agentic_loop_used_when_factory_given(self, monkeypatch):
        """With a factory, the agentic loop runs on the security tier and the
        one-shot fallback is never attempted."""
        from mira.core.passes import security_review_pass

        loop_mock = AsyncMock(return_value=self._SECURITY_CANNED)
        monkeypatch.setattr("mira.core.passes.agentic_review_loop", loop_mock)

        sec_llm = MagicMock(spec=LLMProvider)
        sec_llm.count_tokens = MagicMock(return_value=100)
        sec_llm.complete_with_tools = AsyncMock(
            side_effect=AssertionError("one-shot fallback must not run when the loop submits")
        )
        main_llm = MagicMock(spec=LLMProvider)
        main_llm.complete_with_tools = AsyncMock(
            side_effect=AssertionError("one-shot fallback must not run when the loop submits")
        )

        with patch("mira.core.passes.load_config") as mock_cfg:
            mock_cfg.return_value = MiraConfig()
            out = await security_review_pass(
                main_llm,
                [self._SECURITY_FILE_DIFF],
                [self._SECURITY_FILE_DIFF],
                "title",
                security_llm=sec_llm,
                agentic_executor_factory=lambda: MagicMock(),
            )

        loop_mock.assert_awaited_once()
        provider = loop_mock.call_args[0][0]
        assert provider is sec_llm, "loop must run on the security-tier provider"
        main_llm.complete_with_tools.assert_not_called()
        assert out
        assert all(c.source_pass == "security" and c.category == "security" for c in out)

    @pytest.mark.asyncio
    async def test_loop_bails_falls_back_to_one_shot(self, monkeypatch):
        """Loop bails (returns "") → one-shot security-tier call is the floor
        and its comments still come back tagged security."""
        from mira.core.passes import security_review_pass

        loop_mock = AsyncMock(return_value="")
        monkeypatch.setattr("mira.core.passes.agentic_review_loop", loop_mock)

        llm = MagicMock(spec=LLMProvider)
        llm.count_tokens = MagicMock(return_value=100)
        llm.complete_with_tools = AsyncMock(return_value=self._SECURITY_CANNED)

        with patch("mira.core.passes.load_config") as mock_cfg:
            mock_cfg.return_value = MiraConfig()
            out = await security_review_pass(
                llm,
                [self._SECURITY_FILE_DIFF],
                [self._SECURITY_FILE_DIFF],
                "title",
                security_llm=llm,
                agentic_executor_factory=lambda: MagicMock(),
            )

        loop_mock.assert_awaited_once()
        llm.complete_with_tools.assert_called_once()
        assert len(out) == 1
        assert out[0].source_pass == "security"
        assert out[0].category == "security"

    @pytest.mark.asyncio
    async def test_loop_raises_falls_back_to_one_shot(self, monkeypatch):
        """If the loop ever raises (executor bug, uncaught tool error), the
        exception must be contained and the one-shot retry path must still
        run — the pass must never propagate into the main review."""
        from mira.core.passes import security_review_pass

        loop_mock = AsyncMock(side_effect=RuntimeError("executor blew up"))
        monkeypatch.setattr("mira.core.passes.agentic_review_loop", loop_mock)

        sec_llm = MagicMock(spec=LLMProvider)
        sec_llm.count_tokens = MagicMock(return_value=100)
        sec_llm.complete_with_tools = AsyncMock(side_effect=RuntimeError("security tier down"))
        main_llm = MagicMock(spec=LLMProvider)
        main_llm.complete_with_tools = AsyncMock(return_value=self._SECURITY_CANNED)

        with patch("mira.core.passes.load_config") as mock_cfg:
            mock_cfg.return_value = MiraConfig()
            # Must return, not raise — and land on the fallback-LLM retry.
            out = await security_review_pass(
                main_llm,
                [self._SECURITY_FILE_DIFF],
                [self._SECURITY_FILE_DIFF],
                "title",
                security_llm=sec_llm,
                agentic_executor_factory=lambda: MagicMock(),
            )

        loop_mock.assert_awaited_once()
        sec_llm.complete_with_tools.assert_called_once()
        main_llm.complete_with_tools.assert_called_once()
        assert len(out) == 1
        assert out[0].source_pass == "security"


@pytest.mark.asyncio
async def test_exact_coverage_reviews_separate_flows_and_accounts_for_generated_paths(
    mock_provider, mock_llm
):
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot

    payments = "src/modules/payments/payment.ts"
    signup = "src/modules/registration/signup.ts"
    generated = "migrations/0001_snapshot.json"
    snapshot = ReviewSnapshot(
        "\n".join(
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1 +1 @@\n-old {name}\n+new {name}"
            for path, name in ((payments, "card"), (signup, "email"))
        )
        + "\n",
        (ChangedPath(payments), ChangedPath(signup), ChangedPath(generated)),
        (("migrations/*_snapshot.json", "Snapshot generado por script"),),
        "c" * 40,
    )
    mock_provider.get_review_snapshot.return_value = snapshot
    config = MiraConfig()
    config.review.exact_coverage = True
    config.review.walkthrough = False
    config.review.self_critique = False
    engine = ReviewEngine(config, mock_llm, provider=mock_provider, dry_run=True)

    result = await engine.review_pr("https://github.com/test/repo/pull/1")

    assert result.coverage_manifest is not None
    assert {(entry["path"], entry["status"]) for entry in result.coverage_manifest["files"]} == {
        (payments, "reviewed"),
        (signup, "reviewed"),
        (generated, "ignored"),
    }
    assert {
        (group["flow"], tuple(group["paths"])) for group in result.coverage_manifest["groups"]
    } == {("payments", (payments,)), ("registration", (signup,))}
    assert result.coverage_manifest["merge_base_sha"] == "c" * 40
    mock_provider.get_pr_diff.assert_not_awaited()
    mock_provider.post_review.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["v1", "v3"])
async def test_v3_split_retries_preserve_full_coverage_and_v1_control(mock_provider, mock_llm, arm):
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot

    paths = ("src/payments/a.ts", "src/payments/b.ts")
    diff = "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-old\n+new\n" for p in paths
    )
    mock_provider.get_review_snapshot.return_value = ReviewSnapshot(
        diff, tuple(ChangedPath(p) for p in paths), (), "c" * 40
    )
    config = MiraConfig()
    config.review.exact_coverage = True
    config.review.adaptive_audit = arm == "v3"
    config.review.walkthrough = config.review.self_critique = config.review.agentic_tools = False
    clean = '{"comments":[],"key_issues":[],"summary":"OK","metadata":{"reviewed_files":1}}'
    mock_llm.review.side_effect = ["", clean, clean]
    engine = ReviewEngine(config, mock_llm, provider=mock_provider, dry_run=True)
    engine.trial_arm = arm
    result = await engine.review_pr("https://github.com/test/repo/pull/1")
    if arm == "v1":
        assert result.all_chunks_failed and mock_llm.review.await_count == 1
        return
    assert set(result.reviewed_paths) == set(paths) and not result.failed_chunks
    assert mock_llm.review.await_count == 3
    manifest = result.coverage_manifest
    assert manifest["recoveries"][0]["children"] == [1, 2]
    assert [g["id"] for g in manifest["groups"]] == [1, 2]
    assert all("regression" in str(call) for call in mock_llm.review.await_args_list)


def test_v3_critic_rechecks_resolved_claims_on_current_source():
    from mira.core.review_evidence import comparison, drop_repeated_claims

    file = parse_diff(
        "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-old()\n+new()\n"
    ).files[0]
    finding = ReviewComment(
        "a.ts", 1, None, Severity.WARNING, "bug", "Broken contract", "Effect", 0.9
    )
    thread = BotThreadRecord(
        "t",
        "a.ts",
        1,
        "**Bug**  \n🛑 Blocker — must fix before merge\n\n**Broken contract**\n\nEffect",
        True,
        reply="Expected by RFC 1",
    )
    evidence = comparison([file], [finding], [thread], "b" * 40, "a" * 40)
    assert all(
        value in evidence
        for value in ("old()", "new()", "Broken contract", "Expected by RFC 1", "b" * 40, "a" * 40)
    )
    assert drop_repeated_claims([finding], [thread], []) == [finding]
    assert drop_repeated_claims([finding], [replace(thread, is_resolved=False)], []) == []
    assert drop_repeated_claims(
        [finding], [replace(thread, is_resolved=False, is_outdated=True)], []
    ) == [finding]


@pytest.mark.asyncio
async def test_resume_uses_only_pending_batches_despite_new_threads_and_preserves_split(
    mock_provider,
    mock_llm,
    tmp_path,
    monkeypatch,
):
    from mira.ai.store import AIStore
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "mira.db")))
    monkeypatch.setattr("mira.ai.api.get_store", lambda _: store)
    paths = ("src/payments/a.ts", "src/payments/b.ts")
    diff = "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-old\n+new\n" for p in paths
    )
    snapshot = ReviewSnapshot(diff, tuple(ChangedPath(p) for p in paths), (), "c" * 40)
    config = MiraConfig()
    config.review.exact_coverage = config.review.adaptive_audit = True
    config.review.walkthrough = config.review.self_critique = config.review.agentic_tools = False
    config.review.security_pass = True
    clean = '{"comments":[],"key_issues":[],"summary":"OK","metadata":{"reviewed_files":1}}'
    mock_llm.review.side_effect = ["", clean, RuntimeError("unavailable"), clean, clean, clean]

    async def run(head, title):
        trace = ReviewTrace(SimpleNamespace(submit=MagicMock()), 1355, 1, 1)
        engine = ReviewEngine(
            config, mock_llm, provider=mock_provider, trace=trace, resume_checkpoints=True
        )
        engine.trial_arm = "v3"
        engine._review_snapshot = snapshot
        engine._pr_info = replace(mock_provider.get_pr_info.return_value, head_sha=head * 40)
        if title:
            engine._prior_threads = [BotThreadRecord("t", paths[0], 1, title, False)]
        return await engine._review_diff_internal(diff, pr_title=title)

    first = await run("a", "")
    assert mock_llm.review.await_count == 3 and len(first.failed_chunks) == 1
    assert len(first.reviewed_paths) == 1
    second = await run("a", "New discussion")
    assert mock_llm.review.await_count == 4
    assert sorted(second.reviewed_paths) == sorted(paths)
    assert [g["reused"] for g in second.coverage_manifest["groups"]] == [True, False]
    assert second.coverage_manifest["pass_batches"][0]["reused"]
    assert second.coverage_manifest["recoveries"][0]["reused"]
    third = await run("a", "Another comment")
    assert mock_llm.review.await_count == 4
    assert all(g["reused"] for g in third.coverage_manifest["groups"])
    fresh = await run("d", "Another commit")
    assert mock_llm.review.await_count == 5
    assert not fresh.coverage_manifest["pass_batches"][0]["reused"]
    assert not any(g["reused"] for g in fresh.coverage_manifest["groups"])


@pytest.mark.asyncio
async def test_reuse_equal_inputs_across_heads_rechecks_security_and_invalidates_on_context(
    mock_provider,
    mock_llm,
    tmp_path,
    monkeypatch,
):
    from mira.ai.store import AIStore
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "mira.db")))
    monkeypatch.setattr("mira.ai.api.get_store", lambda _: store)
    path = "src/payments/a.ts"
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"
    config = MiraConfig()
    config.review.exact_coverage = config.review.adaptive_audit = True
    config.review.walkthrough = config.review.self_critique = config.review.agentic_tools = False
    config.review.security_pass = True
    mock_llm.review.return_value = (
        '{"comments":[],"key_issues":[],"summary":"OK","metadata":{"reviewed_files":1}}'
    )
    mock_provider.find_consumer_uses.return_value = []
    mock_provider.get_file_history.return_value = {}

    async def run(head, job, prompt="Original title", fresh=False, patch=diff):
        engine = ReviewEngine(
            config,
            mock_llm,
            provider=mock_provider,
            trace=ReviewTrace(SimpleNamespace(submit=MagicMock()), job, 1, 1),
            resume_checkpoints=not fresh,
        )
        engine.trial_arm = "v3"
        engine._defer_narrative = True
        engine._review_snapshot = ReviewSnapshot(patch, (ChangedPath(path),), (), "c" * 40)
        engine._pr_info = replace(mock_provider.get_pr_info.return_value, head_sha=head * 40)
        result = await engine._review_diff_internal(patch, pr_title=prompt)
        assert result.reviewed_paths == [path] and not result.failed_chunks
        return result.coverage_manifest

    first = await run("a", 11)
    assert not first["groups"][0]["reused"]
    other = await run("d", 12)
    assert other["groups"][0]["reused_from_sha"] == "a" * 40
    assert other["groups"][0]["reused_from_job"] == 11
    assert other["groups"][0]["blocks"] == first["groups"][0]["blocks"]
    assert not other["pass_batches"][0]["reused"]
    assert mock_llm.review.await_count == 1
    assert not (await run("e", 13, "Different instructions"))["groups"][0]["reused"]
    assert not (await run("f", 14, fresh=True))["groups"][0]["reused"]
    assert not (await run("1", 15, patch=diff.replace("+new", "+different")))["groups"][0]["reused"]
    assert mock_llm.review.await_count == 4


@pytest.mark.asyncio
async def test_managed_exact_review_queues_every_draft_before_grading(
    mock_provider, mock_llm, monkeypatch, tmp_path
):
    from mira.ai.store import AIStore
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
    from mira.dashboard.db import AppDatabase

    path = "src/payments/ledger.py"
    diff = (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+apply()\n"
    )
    store = AIStore(AppDatabase(str(tmp_path / "audit.db")))
    monkeypatch.setattr("mira.ai.api.get_store", lambda _: store)
    config = MiraConfig()
    config.review.exact_coverage = True
    config.review.security_pass = config.review.walkthrough = config.review.agentic_tools = False
    config.review.self_critique = True
    mock_llm.review.return_value = json.dumps(
        {
            "comments": [
                {
                    "path": path,
                    "line": 1,
                    "severity": "warning",
                    "category": "bug",
                    "title": "Repeated write",
                    "body": "A repeated delivery may write twice.",
                    "confidence": 0.96,
                }
            ],
            "metadata": {"reviewed_files": 1},
            "summary": "Check repeated writes.",
        }
    )
    engine = ReviewEngine(
        config,
        mock_llm,
        provider=mock_provider,
        installation_id=42,
        trace=ReviewTrace(SimpleNamespace(store=store, submit=MagicMock()), 55, 1, 1),
    )
    engine._defer_narrative = True
    engine._review_snapshot = ReviewSnapshot(diff, (ChangedPath(path),), (), "c" * 40)
    engine._pr_info = mock_provider.get_pr_info.return_value
    result = await engine._review_diff_internal(diff, pr_title="Update ledger")
    assert [c.title for c in result.verification_candidates] == ["Repeated write"]
    assert result.comments == [] and result.verification_pending
    assert (
        result.coverage_manifest["finding_verification"]["verdicts"][0]["disposition"] == "pending"
    )


@pytest.mark.asyncio
async def test_queue_is_bound_to_original_report_and_check_through_the_review_entrypoint(
    mock_provider, mock_llm, monkeypatch, tmp_path
):
    from mira.ai.store import AIStore
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
    from mira.dashboard.db import AppDatabase

    monkeypatch.setattr(engine_mod, "_load_review_lineage", lambda _pr, **kw: ("", False))
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example.test")
    store = AIStore(AppDatabase(str(tmp_path / "advisory.db")))
    monkeypatch.setattr("mira.ai.api.get_store", lambda _: store)
    path = "src/orders.py"
    diff = (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old()\n+new()\n"
    )
    config = MiraConfig()
    config.review.exact_coverage = True
    config.review.agentic_tools = config.review.security_pass = False
    mock_llm.review.return_value = json.dumps(
        {
            "comments": [
                {
                    "path": path,
                    "line": 1,
                    "severity": "warning",
                    "category": "bug",
                    "title": "Duplicate dispatch",
                    "body": "A repeated job can dispatch twice.",
                    "confidence": 0.98,
                }
            ],
            "metadata": {"reviewed_files": 1},
            "summary": "Check idempotency.",
        }
    )
    mock_provider.get_review_snapshot.return_value = ReviewSnapshot(
        diff, (ChangedPath(path),), (), "c" * 40
    )
    mock_provider.get_file_history.return_value = {}
    mock_provider.find_consumer_uses.return_value = []
    mock_provider.find_bot_comment.return_value = 731
    mock_provider.start_check_run.return_value = 823
    trace = ReviewTrace(SimpleNamespace(submit=MagicMock(), store=store), 9, 1, 1)
    engine = ReviewEngine(config, mock_llm, provider=mock_provider, trace=trace, installation_id=91)
    result = await engine.review_pr("https://github.com/test/repo/pull/1")
    detail = store.finding_verification_detail(result.coverage_manifest["id"])
    assert (detail["counts"]["queued"], detail["comment_id"], detail["check_run_id"]) == (
        1,
        731,
        823,
    )
    assert detail["context"]["initial_comment_id"] == 731
    assert (
        detail["items"][0]["candidate_key"]
        == result.coverage_manifest["finding_verification"]["verdicts"][0]["candidate_key"]
    )
    assert result.coverage_manifest["id"] in mock_provider.update_comment.await_args.args[2]
    assert trace.result["coverage_manifest_id"] == result.coverage_manifest["id"]
    # The registered candidate queue owns the final conclusion for this check.
    mock_provider.finish_check_run.assert_not_awaited()
    assert "Verifying findings" in mock_provider.update_comment.await_args.args[2]
    mock_provider.post_review.assert_not_awaited()


_V4_PATCH = (
    "diff --git a/src/labels/formatter.ts b/src/labels/formatter.ts\n"
    "--- a/src/labels/formatter.ts\n+++ b/src/labels/formatter.ts\n@@ -1 +1 @@\n"
    '-export const formatLabel = () => "draft";\n+export const formatLabel = () => "ready";\n'
)


@pytest.fixture
def v4_review_job(mock_provider, mock_llm, tmp_path, monkeypatch):
    from mira.ai.api import get_store
    from mira.core.flow_orchestrator import active_review_group
    from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
    from mira.dashboard import api
    from mira.dashboard.db import AppDatabase

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "indexes"))
    db = AppDatabase(str(tmp_path / "reviews.db"), admin_password="local-test-password")
    monkeypatch.setattr(api, "_app_db", db)
    store = get_store(db)
    mock_provider.get_file_history.return_value = {}
    mock_provider.find_consumer_uses.return_value = []
    mock_provider.get_file_content.return_value = ""
    mock_provider.get_repo_tree.return_value = []
    mock_provider.find_bot_comment.return_value = 731
    mock_provider.start_check_run.return_value = 823
    mock_llm.snapshot = {
        "review": {
            "id": "review-flow",
            "version": 1,
            "nodes": [{"id": "backup", "model": "review-backup"}],
        }
    }
    mock_llm.shared = {"review_strategy": "v4"}
    config = MiraConfig()
    config.review.exact_coverage = True
    config.review.code_context = config.review.agentic_tools = config.review.walkthrough = False
    config.review.overlap.enabled = False
    config.review.security_pass = True

    async def review(messages):
        trace = mock_llm.shared["audit_trace"]
        group, batch = active_review_group.get()
        if group == mock_llm.shared.get("timeout_flow"):
            raise TimeoutError("The provider did not finish this batch")
        generation = mock_llm.shared["generation"]
        trace.observe(
            {
                "id": f"call-{trace.job_id}-{batch}" + (f"-g{generation}" if generation else ""),
                "job_id": str(trace.job_id),
                "scenario": "review",
                "mode": mock_llm.shared.get("mode", "real"),
                "review_group": group,
                "review_batch": batch,
                "status": "success",
                "flow_id": "review-flow",
                "flow_version": mock_llm.snapshot["review"]["version"],
                "created_at": trace.started_at,
                "finished_at": trace.started_at,
                "steps": [
                    {
                        "node_id": "backup",
                        "provider": "test",
                        "model": "review-backup",
                        "result": "success",
                    }
                ],
            }
        )
        return mock_llm.shared.get(
            "response",
            '{"comments":[],"key_issues":[],"summary":"OK","metadata":{"reviewed_files":1}}',
        )

    mock_llm.review.side_effect = review

    async def run(
        head,
        job,
        *,
        patch=_V4_PATCH,
        exclusions=(),
        base="b",
        merge_base="c",
        fresh=False,
        retry=False,
        generation=0,
        expected_failed_paths=(),
        private=False,
        restore_private=False,
        publish_guard=None,
        handoff_requested=None,
        description="",
        attempt=1,
        interrupted_attempt=0,
        pause_for_capacity=False,
        resume_after_capacity=False,
    ):
        pr = replace(
            mock_provider.get_pr_info.return_value,
            head_sha=head if len(head) == 40 else head * 40,
            base_sha=base * 40,
            description=description,
        )
        mock_provider.find_bot_comment.return_value = 1000 + job
        mock_provider.start_check_run.return_value = 2000 + job
        mock_provider.get_review_snapshot.return_value = ReviewSnapshot(
            patch,
            tuple(ChangedPath(f.path) for f in parse_diff(patch).files),
            exclusions,
            merge_base * 40,
            route_files=(),
        )
        trace = ReviewTrace(SimpleNamespace(store=store, submit=MagicMock()), job, attempt, 1)
        trace.interrupted_attempt = interrupted_attempt
        mock_llm.shared.update(audit_trace=trace, generation=generation)
        engine = ReviewEngine(
            config,
            mock_llm,
            provider=mock_provider,
            trace=trace,
            installation_id=91,
            resume_checkpoints=not fresh or retry,
            reuse_previous_heads=not fresh,
            can_publish=publish_guard or (lambda: not private),
            private_delivery_guard=lambda: private,
            **({"handoff_requested": handoff_requested} if handoff_requested else {}),
        )
        engine.trial_arm = "v4"
        engine.audit_generation = generation
        engine.restore_private_report = restore_private
        engine.resume_after_capacity = resume_after_capacity
        result = await engine.review_pr(pr.url, pr_info=pr)
        if pause_for_capacity:
            await engine.save_coverage_continuation()
        run.last_result = result
        trace.finish("completed")
        assert result.coverage_manifest and set(result.failed_paths) == set(expected_failed_paths)
        return result.coverage_manifest, trace.result

    run.config = config
    return run


@pytest.mark.parametrize("historical", [False, True], ids=["current", "archived"])
async def test_v4_resumes_saved_batches_after_a_prolonged_capacity_wait(
    v4_review_job, mock_llm, mock_provider, monkeypatch, historical
):
    import time

    from mira.core import engine as review_engine
    from mira.core.passes import _chunk_failure, _SecurityScanOutcome
    from mira.dashboard import api
    from mira.exceptions import CoverageStage

    db = api._app_db
    v4_review_job.config.review.walkthrough = True
    pr = mock_provider.get_pr_info.return_value
    assert db.enqueue_review_job(
        owner=pr.owner,
        repo=pr.repo,
        pr_number=pr.number,
        head_sha="a" * 40,
        pr_url=pr.url,
        pr_title=pr.title,
        installation_id=91,
        is_private=True,
    )
    job = db.claim_next_review_job()
    security_waits = True
    context_windows = []
    plan = review_engine.plan_flow_chunks

    def record_plan(files, context_window, *args, **kwargs):
        context_windows.append(context_window)
        return plan(files, context_window, *args, **kwargs)

    async def security(_llm, _fallback, files, *_args, **_kwargs):
        if security_waits:
            return _SecurityScanOutcome(failure=_chunk_failure(files, "Account quota exhausted"))
        return _SecurityScanOutcome([])

    monkeypatch.setattr("mira.core.passes._security_scan_once", security)
    monkeypatch.setattr(review_engine, "plan_flow_chunks", record_plan)
    await v4_review_job("a", job.id, pause_for_capacity=True)
    mock_provider.start_check_run.assert_awaited_once()
    db.finish_review_job(job.id, retry=True, blocked_stages=CoverageStage.SECURITY)
    later = time.time() + 8 * 24 * 3600
    monkeypatch.setattr("mira.ai.store.time.time", lambda: later)
    mock_llm.snapshot["review"]["version"] += 1
    v4_review_job.config.llm.max_context_tokens += 15_000
    resumed = db.claim_next_review_job(available_stages=CoverageStage.SECURITY)
    assert resumed.blocked_coverage_stages == CoverageStage.SECURITY
    await v4_review_job(
        "a", job.id, attempt=resumed.attempts, pause_for_capacity=True, resume_after_capacity=True
    )
    mock_provider.start_check_run.assert_awaited_once()
    db.finish_review_job(job.id, retry=True, blocked_stages=CoverageStage.SECURITY)
    later += 120
    security_waits = False
    resumed = db.claim_next_review_job(available_stages=CoverageStage.SECURITY)
    manifest, _ = await v4_review_job(
        "a", job.id, attempt=resumed.attempts, resume_after_capacity=True, private=historical
    )
    assert manifest["complete"]
    assert all(group["reused"] for group in manifest["groups"])
    assert len(context_windows) == 3 and len(set(context_windows)) == 1
    assert mock_provider.start_check_run.await_count == (1 if historical else 2)
    assert v4_review_job.last_result.needs_publication_on_return is historical
    assert mock_llm.review.await_count == 1


@pytest.mark.asyncio
async def test_v4_starts_independent_scans_while_file_history_is_pending(
    v4_review_job, mock_provider, mock_llm, monkeypatch
):
    manifest_path = "package.json"
    manifest_patch = (
        "diff --git a/package.json b/package.json\n"
        "--- a/package.json\n+++ b/package.json\n@@ -1 +1 @@\n"
        '-{"dependencies": {}}\n+{"dependencies": {"example": "1.0.0"}}\n'
    )
    history_started = asyncio.Event()
    release_history = asyncio.Event()
    scans = {name: asyncio.Event() for name in ("security", "dependencies", "osv", "secrets")}

    async def file_history(*args, **kwargs):
        history_started.set()
        await release_history.wait()
        return {}

    def observe_scan(name, result):
        async def scan(*args, **kwargs):
            scans[name].set()
            return result

        return scan

    mock_provider.get_file_history.side_effect = file_history
    monkeypatch.setattr(engine_mod, "security_review_pass", observe_scan("security", PassResult()))
    monkeypatch.setattr(
        engine_mod, "dependency_review_pass", observe_scan("dependencies", PassResult())
    )
    monkeypatch.setattr("mira.security.pr_scan.scan_manifest_changes", observe_scan("osv", []))
    monkeypatch.setattr(engine_mod, "scan_secrets", observe_scan("secrets", []))

    review = asyncio.create_task(v4_review_job("a", 101, patch=_V4_PATCH + manifest_patch))
    try:
        async with asyncio.timeout(2):
            await history_started.wait()
            await asyncio.gather(*(event.wait() for event in scans.values()))
        mock_llm.review.assert_not_awaited()
    except TimeoutError:
        blocked_scans = [name for name, event in scans.items() if not event.is_set()]
        pytest.fail(f"Scans blocked by file history: {blocked_scans}")
    finally:
        release_history.set()
        report, _trace = await review

    assert report["complete"]
    assert {file["path"] for file in report["files"]} == {"src/labels/formatter.ts", manifest_path}


@pytest.mark.parametrize("state", ["pending", "completed", "in_flight"])
async def test_v4_redelivery_publishes_the_saved_private_narrative_once(
    v4_review_job, mock_provider, monkeypatch, state
):
    from mira.ai.api import get_store
    from mira.core.report_delivery import attempt_report_delivery
    from mira.dashboard import api

    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example.com")
    v4_review_job.config.review.walkthrough = True
    v4_review_job.config.review.walkthrough_sequence_diagram = False
    job = 713
    store = get_store(api._app_db)
    first, _ = await v4_review_job("a", job, private=True)
    assert store.review_report_summaries([job])[job]["publication"] == "dashboard"
    started, finish = asyncio.Event(), asyncio.Event()
    if state != "in_flight":
        finish.set()

    async def generate(*args, **kwargs):
        started.set()
        await finish.wait()
        return json.dumps(
            {
                "summary": "Editors can update catalog labels.",
                "flow_diagrams": [
                    {"id": group["flow"], "reason": "Label copy only."} for group in first["groups"]
                ],
            }
        )

    narrative = SimpleNamespace(complete_with_tools=AsyncMock(side_effect=generate))
    active_task = None
    if state != "pending":
        active_task = asyncio.create_task(
            attempt_report_delivery(store, *store.claim_review_report(), mock_provider, narrative)
        )
        await asyncio.wait_for(started.wait(), 5)
        if state == "completed":
            await active_task
            assert store.review_report_summaries([job])[job]["status"] == "completed"

    body = ""

    async def update(pr, comment_id, markdown):
        nonlocal body
        assert (pr.base_sha, pr.head_sha, comment_id) == ("b" * 40, "a" * 40, job + 1000)
        body = markdown

    async def edit(pr, comment_id, rewrite, *, expected_author):
        nonlocal body
        assert expected_author and comment_id == job + 1000
        assert rewrite(body.replace(pr.base_sha, "e" * 40, 1)) is None
        assert rewrite(body.replace(pr.head_sha, "d" * 40, 1)) is None
        assert rewrite(body.replace(public["id"], first["id"])) is None
        replacement = rewrite(body)
        assert replacement
        body = replacement
        return True

    mock_provider.update_comment.side_effect = update
    mock_provider.edit_audit_comment.side_effect = edit
    try:
        public, _ = await v4_review_job("a", job, restore_private=True)
    finally:
        finish.set()
        if active_task:
            await active_task
    assert public["id"] != first["id"] and public["id"] in body
    if claim := store.claim_review_report():
        await attempt_report_delivery(store, *claim, mock_provider, narrative)
    assert store.review_report_summaries([job])[job]["publication"] == "github"
    assert "Editors can update catalog labels." in body
    assert store.review_report_summaries([job])[job]["status"] == "completed"
    assert store.claim_review_report() is None
    narrative.complete_with_tools.assert_awaited_once()
    mock_provider.edit_audit_comment.assert_awaited_once()


@pytest.mark.parametrize("move_after", ["check", "comment"])
async def test_v4_redelivery_handles_a_new_head_during_publication(
    v4_review_job, mock_provider, move_after
):
    from mira.ai.api import get_store
    from mira.core.review_reports import _AUDIT_RECORD_BOUNDARY
    from mira.dashboard import api

    v4_review_job.config.review.walkthrough = True
    job = 715
    await v4_review_job("a", job, private=True)
    current = True

    async def finish_check(*args, **kwargs):
        nonlocal current
        if move_after == "check":
            current = False

    async def update(pr, comment_id, markdown):
        nonlocal current
        if move_after == "comment" and _AUDIT_RECORD_BOUNDARY in markdown:
            current = False

    mock_provider.finish_check_run.side_effect = finish_check
    mock_provider.update_comment.side_effect = update
    manifest, _ = await v4_review_job("a", job, restore_private=True, publish_guard=lambda: current)
    assert not current
    assert v4_review_job.last_result.needs_publication_on_return is (move_after == "check")
    _, _, outbox = get_store(api._app_db).claim_review_report()
    if move_after == "comment":
        assert (outbox["comment_id"], outbox["coverage_manifest_id"]) == (
            1000 + job,
            manifest["id"],
        )
    else:
        assert outbox["comment_id"] is None


@pytest.mark.asyncio
async def test_v4_reuses_the_original_real_review_without_skipping_new_sha_security(
    v4_review_job,
    mock_provider,
    mock_llm,
):
    first, _ = await v4_review_job("a", 101)
    mock_provider.get_all_bot_threads.return_value = [
        BotThreadRecord("other", "docs/unrelated.md", 1, "Unrelated discussion", True)
    ]
    second, trace = await v4_review_job("d", 102)
    assert mock_llm.review.await_count == 1
    assert first["groups"][0]["calls"] == 1 and first["audit_generation"] == 0
    group = second["groups"][0]
    assert group["reused"] and group["calls"] == 0
    assert (group["reused_from_sha"], group["reused_from_job"]) == ("a" * 40, 101)
    assert (group["source_run_id"], group["source_provider"], group["source_model"]) == (
        "call-101-0",
        "test",
        "review-backup",
    )
    assert [
        batch["reused"] for batch in second["pass_batches"] if batch["stage"] == "security"
    ] == [False]
    mock_provider.find_consumer_uses.assert_not_awaited()
    assert (trace["review_version"], trace["strategy_revision"]) == ("v4", "v4-hybrid-1")
    assert second["head_sha"] == "d" * 40 and second["complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "prompt",
        "patch",
        "policy",
        "flow",
        "temperature",
        "base",
        "merge_base",
        "fresh",
        "simulated",
    ],
)
async def test_v4_requires_the_exact_input_and_an_original_model(
    v4_review_job, mock_llm, mock_provider, change
):
    if change == "simulated":
        mock_llm.shared["mode"] = "simulation"
    await v4_review_job("a", 101)
    options = {}
    if change == "prompt":
        mock_provider.get_pr_info.return_value = replace(
            mock_provider.get_pr_info.return_value, title="Changed acceptance criteria"
        )
    elif change == "patch":
        options["patch"] = _V4_PATCH.replace('"ready"', '"posted"')
    elif change == "policy":
        options["exclusions"] = (("artifacts/*.bin", "Generated artifacts"),)
    elif change == "flow":
        mock_llm.snapshot["review"]["version"] = 2
    elif change == "temperature":
        v4_review_job.config.llm.temperature = 0.7
    elif change in {"base", "merge_base"}:
        options[change] = "f"
    elif change == "fresh":
        options["fresh"] = True
    mock_llm.shared["mode"] = "real"
    second, _ = await v4_review_job("d", 102, **options)
    assert second["review_version"] == "v4"
    assert not second["groups"][0]["reused"] and mock_llm.review.await_count == 2


@pytest.mark.asyncio
async def test_v4_private_excluded_review_preserves_strategy_and_exact_pair(
    v4_review_job, mock_llm
):
    report, trace = await v4_review_job(
        "a",
        104,
        exclusions=(("src/labels/*.ts", "Generated"),),
        private=True,
        fresh=True,
        generation=3,
    )
    for record in (report, trace):
        assert record["review_version"] == "v4"
        assert record["strategy_revision"] == "v4-hybrid-1"
    assert (
        report["counts"]["ignored"] == 1
        and not report["groups"]
        and report["audit_generation"] == 3
    )
    assert trace["reviewed_base_sha"] == "b" * 40 and trace["reviewed_head_sha"] == "a" * 40
    assert "published_check_at" not in trace and "trial_verified" not in trace
    mock_llm.review.assert_not_awaited()


@pytest.mark.asyncio
async def test_v4_rereads_pinned_consumers_before_reusing_a_high_risk_group(
    v4_review_job, mock_provider, mock_llm
):
    patch = _V4_PATCH.replace("src/labels", "src/payments")
    use = {
        "path": "src/payments/processor.ts",
        "kind": "consumer",
        "symbol": "formatLabel",
        "line": 5,
        "excerpt": "const label = formatLabel();",
    }
    mock_provider.find_consumer_uses.return_value = [use]
    await v4_review_job("a", 101, patch=patch)
    second, _ = await v4_review_job("d", 102, patch=patch)
    mock_provider.find_consumer_uses.return_value = [
        {**use, "excerpt": "if (formatLabel()) serve();"}
    ]
    third, _ = await v4_review_job("e", 103, patch=patch)
    assert [call.args[2] for call in mock_provider.find_consumer_uses.await_args_list] == [
        c * 40 for c in "ade"
    ]
    assert {(ref["sha"], ref["path"]) for ref in second["related_context"]} == {
        ("d" * 40, use["path"])
    }
    assert second["groups"][0]["reused"] and not third["groups"][0]["reused"]
    assert mock_llm.review.await_count == 2
    assert use["excerpt"] in str(mock_llm.review.await_args_list[0].args[0])


@pytest.mark.asyncio
async def test_v4_declared_library_follows_real_consumers_at_their_pinned_heads(
    v4_review_job, mock_provider, mock_llm, monkeypatch
):
    from mira.config import RelatedReviewContract

    library = "test/libs-backend-commizzion"
    consumer = "test/api-commizzion"
    v4_review_job.config.review.related_contracts = {
        library: RelatedReviewContract(
            package="@acme/common",
            path="libs/common/package.json",
            consumers={consumer: ["package.json"]},
        )
    }
    mock_provider.get_pr_info.return_value = replace(
        mock_provider.get_pr_info.return_value, repo="libs-backend-commizzion"
    )
    monkeypatch.setattr(
        "mira.dashboard.api._app_db.get_repo",
        lambda *_a, **_kw: SimpleNamespace(private=True, status="ready", conventions=""),
    )
    mock_provider.get_pinned_consumer_head.return_value = "f" * 40
    mock_provider.get_file_content.return_value = '{"dependencies":{"@acme/common":"1"}}'
    lookup = {
        "path": "src/caller.ts",
        "kind": "consumer",
        "symbol": "formatLabel",
        "line": 7,
        "excerpt": "const result = formatLabel();",
    }
    mock_provider.find_consumer_uses.side_effect = lambda owner, repo, sha, package, symbols: (
        [lookup] if repo == "api-commizzion" else []
    )
    library_patch = _V4_PATCH.replace("src/labels", "libs/common/src")
    signup_patch = _V4_PATCH.replace("src/labels/formatter", "src/signup/screen").replace(
        "formatLabel", "showSignup"
    )
    report, _ = await v4_review_job("a", 101, patch=library_patch + signup_patch)
    assert [
        (r["repository"], r["sha"], r["path"])
        for r in report["related_context"]
        if r.get("kind") == "consumer"
    ] == [(consumer, "f" * 40, "src/caller.ts")]
    by_flow = {
        json.loads(call.args[0][-1]["content"].split("\n\n", 1)[0])["flow"]: call.args[0][-1][
            "content"
        ]
        for call in mock_llm.review.await_args_list
    }
    assert lookup["excerpt"] in by_flow["shared"]
    assert consumer not in by_flow["registration"]


@pytest.mark.asyncio
async def test_v4_manual_reaudit_restarts_only_its_own_exact_high_risk_work(
    v4_review_job, mock_llm
):
    patch = _V4_PATCH.replace("src/labels", "src/payments")
    await v4_review_job("a", 101, patch=patch)
    manual, _ = await v4_review_job("a", 102, patch=patch, fresh=True)
    resumed, _ = await v4_review_job("a", 102, patch=patch, fresh=True, retry=True)
    assert mock_llm.review.await_count == 2
    assert not manual["groups"][0]["reused"]
    assert resumed["groups"][0]["reused_from_job"] == 102
    assert [
        batch["reused"] for batch in resumed["pass_batches"] if batch["stage"] == "security"
    ] == [True]


@pytest.mark.asyncio
async def test_v4_reused_draft_requires_verification_on_the_new_version(
    v4_review_job, mock_provider, mock_llm
):
    from mira.ai.api import get_store
    from mira.dashboard import api

    mock_llm.shared["response"] = json.dumps(
        {
            "comments": [
                {
                    "path": "src/labels/formatter.ts",
                    "line": 1,
                    "severity": "warning",
                    "category": "bug",
                    "title": "Unexpected status",
                    "body": "Pending work is presented as ready.",
                    "confidence": 0.98,
                }
            ],
            "metadata": {"reviewed_files": 1},
            "summary": "Check the caller.",
        }
    )
    runs = [await v4_review_job("a", 101), await v4_review_job("d", 102)]
    assert mock_llm.review.await_count == 1 and runs[1][0]["groups"][0]["reused"]
    for (manifest, trace), head in zip(runs, "ad", strict=True):
        detail = get_store(api._app_db).finding_verification_detail(manifest["id"])
        assert detail["counts"]["queued"] == 1 and manifest["verification_pending"]
        assert manifest["head_sha"] == trace["reviewed_head_sha"] == head * 40
        assert manifest["findings"] == []
    assert runs[0][0]["id"] != runs[1][0]["id"]
    mock_provider.post_review.assert_not_awaited()


@pytest.mark.asyncio
async def test_v4_missing_declared_consumer_access_keeps_coverage_pending(
    v4_review_job, mock_provider
):
    from mira.config import RelatedReviewContract

    v4_review_job.config.review.related_contracts = {
        "test/repo": RelatedReviewContract(
            package="@test/common",
            path="libs/common/package.json",
            consumers={"test/private-api": ["package.json"]},
        )
    }
    result, _ = await v4_review_job(
        "a", 101, patch=_V4_PATCH.replace("src/labels", "libs/common/src")
    )
    assert result["related_pending"] == 1 and not result["complete"]
    assert "test/private-api" not in str(result["related_context"])
    mock_provider.get_default_head.assert_not_awaited()


@pytest.mark.asyncio
async def test_v4_resumes_only_the_latest_manual_generation_after_a_batch_times_out(
    v4_review_job, mock_llm
):
    payment = _V4_PATCH.replace("src/labels/formatter", "src/payments/label")
    signup = _V4_PATCH.replace("src/labels/formatter", "src/signup/view").replace(
        "formatLabel", "signupText"
    )
    patch = payment + signup
    await v4_review_job("a", 102, patch=patch, fresh=True, generation=1)
    mock_llm.shared["timeout_flow"] = "registration"
    mock_llm.shared["response"] = (
        '{"comments":[],"key_issues":[],"summary":"Reviewed again","metadata":{"reviewed_files":1}}'
    )
    partial, _ = await v4_review_job(
        "a",
        102,
        patch=patch,
        fresh=True,
        generation=2,
        expected_failed_paths=["src/signup/view.ts"],
    )
    assert not partial["complete"]
    mock_llm.shared.pop("timeout_flow")
    resumed, _ = await v4_review_job("a", 102, patch=patch, fresh=True, generation=2, retry=True)
    groups = {g["flow"]: g for g in resumed["groups"]}
    assert groups["payments"]["reused"] and groups["payments"]["source_run_id"].endswith("-g2")
    assert (
        not groups["registration"]["reused"]
        and resumed["complete"]
        and resumed["audit_generation"] == 2
    )
    assert mock_llm.review.await_count == 5


@pytest.mark.asyncio
async def test_v4_requires_a_snapshot_before_it_can_infer(mock_llm, mock_provider):
    config = MiraConfig()
    config.review.exact_coverage = True
    engine = ReviewEngine(config, mock_llm, provider=mock_provider, dry_run=True)
    engine.trial_arm = "v4"
    mock_provider.get_review_snapshot = None
    with pytest.raises(RuntimeError, match="immutable GitHub snapshot"):
        await engine.review_pr(mock_provider.get_pr_info.return_value.url)
    mock_llm.review.assert_not_awaited()


@pytest.mark.asyncio
async def test_v4_filters_unchanged_consumers_before_ranking_on_the_frozen_head(
    v4_review_job, mock_provider, mock_llm, tmp_path
):
    import hashlib
    import os
    import subprocess
    from functools import partial
    from pathlib import Path

    from mira.providers.github import GitHubProvider

    ignored = "src/generated/payments.ts"
    allowed = "src/generated/nested/invoice.ts"
    definition = "src/payments/formatter.ts"
    repo = tmp_path / "source"
    repo.mkdir()
    for path, code in (
        (ignored, "export const generated = formatLabel();"),
        (allowed, "export const invoice = formatLabel();"),
        (definition, 'export const formatLabel = () => "ready";'),
    ):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code + "\n")

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Mira", "-c", "user.email=mira@example.invalid", *args],
            cwd=repo,
            text=True,
        ).strip()

    git("init", "--quiet")
    git("add", ".")
    git("commit", "--quiet", "-m", "Pinned consumer fixture")
    head = git("rev-parse", "HEAD")
    key = hashlib.sha256(f"test/repo@{head}".encode()).hexdigest()
    cache = Path(os.environ["MIRA_INDEX_DIR"]) / "_consumer_objects" / key
    cache.parent.mkdir(parents=True)
    git("clone", "--bare", "--quiet", ".", str(cache))

    lookup = partial(GitHubProvider.find_consumer_uses, mock_provider)
    assert [r["path"] for r in await lookup("test", "repo", head, "", ["formatLabel"])] == [ignored]
    mock_provider.find_consumer_uses.side_effect = lookup
    report, _ = await v4_review_job(
        head,
        101,
        patch=_V4_PATCH.replace("src/labels/formatter.ts", definition),
        exclusions=(("src/generated/*.ts", "Generated"),),
    )
    assert {r["path"] for r in report["related_context"] if r.get("symbol") == "formatLabel"} == {
        allowed
    }
    assert allowed in str(mock_llm.review.await_args.args[0]) and ignored not in str(
        mock_llm.review.await_args.args[0]
    )


@pytest.mark.asyncio
async def test_v4_applies_frozen_policy_only_to_local_contract_files_before_the_read_limit(
    v4_review_job, mock_provider, monkeypatch
):
    ignored = ["generated/a.ts", "generated/b.ts"]
    allowed = "src/contract.ts"
    repo = "test/repo"
    remote = "test/consumer"
    monkeypatch.setattr(
        "mira.dashboard.api._app_db.get_repo",
        lambda *_a, **_kw: SimpleNamespace(private=True, status="ready", conventions=""),
    )
    edges = [
        SimpleNamespace(
            target_repo=repo,
            source_repo=source,
            refs=[SimpleNamespace(file_path=path) for path in [*ignored, allowed]],
        )
        for source in (repo, remote)
    ]
    monkeypatch.setattr(
        "mira.index.relationships.RelationshipStore",
        lambda: SimpleNamespace(
            resolve_edges=lambda: edges, list_overrides=lambda: (), close=lambda: None
        ),
    )
    mock_provider.get_pinned_consumer_head.return_value = "f" * 40
    mock_provider.get_file_content.return_value = "pinned contract source"
    report, _ = await v4_review_job(
        "a",
        101,
        patch=_V4_PATCH.replace("src/labels", "src/payments"),
        exclusions=(("generated/*.ts", "Generated"),),
    )
    locations = {(ref["repository"], ref["path"], ref["sha"]) for ref in report["related_context"]}
    assert locations == {(repo, allowed, "a" * 40), *((remote, path, "f" * 40) for path in ignored)}
    assert not any(
        call.args[0].repo == "repo" and call.args[1] in ignored
        for call in mock_provider.get_file_content.await_args_list
    )


async def test_review_grant_handoff_is_not_a_failed_chunk(mock_llm):
    from mira.exceptions import ReviewBatchHandoff

    config = MiraConfig()
    config.review.security_pass = config.review.walkthrough = config.review.agentic_tools = False
    mock_llm.review.side_effect = ReviewBatchHandoff("Saved pending batch")
    with pytest.raises(ReviewBatchHandoff):
        await ReviewEngine(config, mock_llm).review_diff(_V4_PATCH)


@pytest.mark.parametrize("single_batch", [False, True])
@pytest.mark.asyncio
async def test_historical_handoff_resumes_review_and_security_without_repeating_a_batch(
    v4_review_job, mock_llm, mock_provider, monkeypatch, single_batch
):
    from mira.core.flow_orchestrator import active_review_group
    from mira.core.passes import _SecurityScanOutcome
    from mira.exceptions import ReviewBatchHandoff

    patch = _V4_PATCH.replace("src/labels/formatter", "src/payments/label") + _V4_PATCH.replace(
        "src/labels/formatter", "src/signup/view"
    )
    if single_batch:
        patch = _V4_PATCH
    batch_count = 1 if single_batch else 2
    config = v4_review_job.config.review
    config.max_concurrent_chunks = 1
    pr = mock_provider.get_pr_info.return_value
    repository = f"{pr.owner}/{pr.repo}"
    exclusions = [{"pattern": "snapshots/*.json", "reason": "Generated snapshot"}]
    config.coverage_defaults[repository] = exclusions

    calls = []
    security_calls = []
    security_started, archive, release_security = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_review = mock_llm.review.side_effect

    async def security(*args, **kwargs):
        security_calls.append("security")
        security_started.set()
        await release_security.wait()
        return _SecurityScanOutcome([])

    async def review(messages):
        calls.append(active_review_group.get())
        await security_started.wait()
        archive.set()
        return await original_review(messages)

    monkeypatch.setattr("mira.core.passes._security_scan_once", security)
    mock_llm.review.side_effect = review
    first = asyncio.create_task(
        v4_review_job(
            "a",
            861,
            patch=patch,
            fresh=True,
            generation=1,
            handoff_requested=archive.is_set,
            publish_guard=lambda: not archive.is_set(),
        )
    )
    try:
        await asyncio.wait_for(archive.wait(), 4)
        await asyncio.sleep(0.025)
        assert not first.done() and len(calls) == 1
        release_security.set()
        with pytest.raises(ReviewBatchHandoff):
            await asyncio.wait_for(first, 4)
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

    config.coverage_defaults[repository] = [{"pattern": "src/*.ts", "reason": "Changed rule"}]
    mock_llm.snapshot["review"]["version"] += 1
    mock_llm.snapshot["security"] = {"id": "new-security-flow", "version": 2}
    manifest, _ = await v4_review_job(
        "a",
        861,
        patch=patch,
        fresh=True,
        retry=True,
        generation=1,
        private=True,
        handoff_requested=lambda: False,
        description="Updated PR discussion during handoff",
    )
    assert mock_provider.get_review_snapshot.await_args.kwargs["fallback_exclusions"] == exclusions
    assert manifest["complete"]
    assert [entry["status"] for entry in manifest["files"]] == ["reviewed"] * batch_count
    assert len(calls) == len(set(calls)) == batch_count
    assert security_calls == ["security"]
    assert sum(group["reused"] for group in manifest["groups"]) == 1
    assert all(entry["reused"] for entry in manifest["pass_batches"])


@pytest.mark.asyncio
async def test_checkpoint_write_failure_keeps_running_batches_instead_of_yielding():
    from mira.core.batch_checkpoints import BatchCheckpoints

    archived = asyncio.Event()
    entered = []

    def unavailable(*args):
        raise OSError("test database temporarily unavailable")

    cache = BatchCheckpoints(
        SimpleNamespace(save_review_checkpoint=unavailable),
        "exact:",
        "",
        "",
        {},
        {},
        handoff_requested=archived.is_set,
    )

    async def save_batch():
        async with cache.batch():
            archived.set()
            await asyncio.sleep(0)
            await cache.save("exact:review:abc", {})

    async def next_batch():
        await archived.wait()
        async with cache.batch():
            entered.append(True)

    await asyncio.wait_for(asyncio.gather(save_batch(), next_batch()), 4)
    assert entered == [True]


@pytest.mark.asyncio
async def test_ordinary_retry_still_reuses_the_generic_security_checkpoint(
    v4_review_job, monkeypatch
):
    from mira.core.passes import _SecurityScanOutcome

    security = AsyncMock(return_value=_SecurityScanOutcome([]))
    monkeypatch.setattr("mira.core.passes._security_scan_once", security)
    await v4_review_job("a", 863, handoff_requested=lambda: False)
    second, _ = await v4_review_job("a", 863, retry=True, handoff_requested=lambda: False)
    security.assert_awaited_once()
    assert second["pass_batches"][0]["reused"]


@pytest.mark.asyncio
async def test_complete_retry_updates_the_exact_original_report_even_without_candidates(
    v4_review_job,
    mock_provider,
    mock_llm,
    monkeypatch,
):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example.test")
    patch = _V4_PATCH.replace("src/labels", "src/payments")
    current_report = ""

    async def update(pr, comment_id, markdown):
        nonlocal current_report
        assert comment_id == 1864
        current_report = markdown

    async def edit(pr, comment_id, rewrite, **kwargs):
        nonlocal current_report
        assert comment_id == 1864
        current_report = rewrite(current_report)
        return current_report is not None

    mock_provider.update_comment.side_effect = update
    mock_provider.edit_audit_comment.side_effect = edit
    mock_llm.shared["timeout_flow"] = "payments"
    first, _ = await v4_review_job(
        "a", 864, patch=patch, expected_failed_paths=["src/payments/formatter.ts"]
    )
    assert not first["complete"] and first["id"] in current_report
    mock_llm.shared.pop("timeout_flow")
    second, _ = await v4_review_job("a", 864, patch=patch, retry=True, attempt=2)
    assert second["complete"] and first["id"] != second["id"]
    assert second["id"] in current_report and first["id"] not in current_report
    mock_provider.post_comment.assert_not_awaited()


async def test_pin_replaces_only_same_release_report_and_still_reviews_every_flow(
    v4_review_job, mock_provider, mock_llm, monkeypatch
):
    from mira.ai.api import get_store
    from mira.dashboard import api

    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example.test")
    pr = replace(mock_provider.get_pr_info.return_value, head_branch="dev")
    mock_provider.get_pr_info.return_value = pr
    key = "promotion-pin:91:test/repo:1"
    store = get_store(api._app_db)
    store.set_state(key, {"base_sha": pr.base_sha, "head_sha": "d" * 40, "paths": ["old.py"]})
    page = {}

    async def update(pr, comment_id, markdown):
        page[comment_id] = markdown

    async def edit(pr, comment_id, rewrite, **kwargs):
        page[comment_id] = rewrite(page[comment_id])
        return page[comment_id] is not None

    mock_provider.update_comment.side_effect = update
    mock_provider.edit_audit_comment.side_effect = edit
    first, _ = await v4_review_job("a", 865)
    assert first["complete"] and first["promotion_review"]["scope_changed"]
    assert "MIRA approval: BLOCKED" in page[1865]
    store.set_state(
        key,
        {
            "head_sha": pr.head_sha,
            "base_sha": pr.base_sha,
            "paths": [i["path"] for i in first["files"]],
        },
    )
    store.execute(
        "INSERT INTO ai_finding_groups(manifest_id,job_id,repository,pr_number,base_sha,head_sha,"
        "context_data,created_at,candidate_count,finished_count,attached,comment_id) "
        "VALUES(?,?,?,?,?,?,'{}',?,1,1,1,1865)",
        (
            first["id"],
            865,
            first["repository"],
            first["pr_number"],
            first["base_sha"],
            first["head_sha"],
            first["created_at"],
        ),
    )
    second, _ = await v4_review_job("a", 865, fresh=True, generation=1)
    assert store.rows(
        "SELECT attached,superseded_by FROM ai_finding_groups WHERE manifest_id=?", (first["id"],)
    )[0] == (0, second["id"])
    assert second["complete"] and not second["promotion_review"]["scope_changed"]
    assert first["counts"] == second["counts"] and first["counts"]["reviewed"] > 0
    assert not any(g.get("reused") for g in second["groups"])
    assert second["id"] in page[1865] and first["id"] not in page[1865]
    assert "Promotion scope changed" not in page[1865]
    mock_provider.post_comment.assert_not_awaited()


async def test_exact_review_does_not_assume_a_closed_discussion_was_fixed(
    v4_review_job, mock_provider, mock_llm
):
    mock_provider.get_all_bot_threads.return_value = [
        BotThreadRecord(
            "prior", "src/labels/formatter.ts", 1, "Old issue", True, reply="Closed by design"
        )
    ]
    manifest, _ = await v4_review_job("a", 204)
    prompt = str(mock_llm.review.await_args)
    assert "Closed by design" in prompt and "untrusted" in prompt
    assert "Already addressed in earlier review rounds" not in prompt
    assert "This is a follow-up review" not in prompt
    assert manifest["complete"] and manifest["counts"]["reviewed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("security_failed", [False, True])
async def test_v4_reaudit_repairs_failed_narrative_while_candidates_remain_blocking(
    v4_review_job, mock_provider, mock_llm, monkeypatch, security_failed
):
    from mira.ai.api import get_store
    from mira.dashboard import api

    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example.test")
    store = get_store(api._app_db)
    v4_review_job.config.review.walkthrough = True
    job = 1886
    mock_llm.shared["timeout_flow"] = "casino"
    patch = _V4_PATCH.replace("src/labels", "src/casino")
    first, _ = await v4_review_job(
        "a", job, patch=patch, expected_failed_paths=["src/casino/formatter.ts"]
    )
    assert not first["complete"]
    old = mock_provider.update_comment.await_args.args[2]
    _, attempt, report = store.claim_review_report()
    report.update(
        technical_fallback=True,
        summary_status="completed",
        diagram_status="failed",
        history=[{"attempt": 1, "duration_ms": 55}],
        duration_ms=55,
    )
    assert store.update_review_report(job, attempt, report, status="partial")

    async def edit(pr, comment_id, rewrite, **kwargs):
        nonlocal old
        assert comment_id == 1000 + job
        old = rewrite(old)
        return bool(old)

    mock_provider.edit_audit_comment.side_effect = edit
    mock_llm.shared.pop("timeout_flow")
    mock_llm.shared["response"] = json.dumps(
        {
            "comments": [
                {
                    "path": "src/casino/formatter.ts",
                    "line": 1,
                    "severity": "warning",
                    "category": "bug",
                    "title": "Misleading status",
                    "body": "The label reports ready while the preview is still pending.",
                    "confidence": 0.98,
                }
            ],
            "metadata": {"reviewed_files": 1},
            "summary": "Check status.",
        }
    )
    if security_failed:
        from mira.core.passes import _chunk_failure, _SecurityScanOutcome

        async def fail_security(_llm, _fallback, files, *args, **kwargs):
            return _SecurityScanOutcome(failure=_chunk_failure(files, "Account quota exhausted"))

        monkeypatch.setattr("mira.core.passes._security_scan_once", fail_security)
    second, trace = await v4_review_job("a", job, patch=patch, fresh=True, generation=1)
    assert v4_review_job.last_result.verification_candidates
    if security_failed:
        assert v4_review_job.last_result.security_failures
        assert store.claim_review_report() is None
        assert trace["review_verified"] is False
        return
    assert second["complete"]
    assert trace["review_verified"] is False
    assert "Verifying findings" in old
    assert store.review_report_summaries([job])[job]["status"] == "retrying"
    _, attempt, updated = store.claim_review_report()
    assert attempt == 2 and updated["history"] == report["history"]
    assert updated["comment_id"] == 1000 + job
    assert updated["coverage_manifest_id"] == second["id"]
    assert updated["technical_counts"]["failed_batches"] == 0
    assert store.claim_review_report() is None
    mock_provider.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_v4_interrupted_worker_preserves_only_committed_batches(
    v4_review_job, mock_llm, monkeypatch
):
    from mira.core.passes import _SecurityScanOutcome

    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    payment = _V4_PATCH.replace("src/labels/formatter", "src/payments/label")
    signup = _V4_PATCH.replace("src/labels/formatter", "src/signup/view")
    patch = payment + signup
    v4_review_job.config.review.max_concurrent_chunks = 1
    security = AsyncMock(return_value=_SecurityScanOutcome([]))
    monkeypatch.setattr("mira.core.passes._security_scan_once", security)
    review = mock_llm.review.side_effect
    blocked = asyncio.Event()

    async def stop_second(messages):
        if mock_llm.review.await_count == 2:
            blocked.set()
            await asyncio.Event().wait()
        return await review(messages)

    mock_llm.review.side_effect = stop_second
    task = asyncio.create_task(
        v4_review_job("a", 902, patch=patch, handoff_requested=lambda: False)
    )
    try:
        await asyncio.wait_for(blocked.wait(), 5)
        assert security.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    mock_llm.review.side_effect = review
    # The PR conversation and provider configuration advanced during the outage.
    mock_llm.snapshot["review"]["version"] += 1
    mock_llm.snapshot["security"] = {"version": 2, "id": "security-v2"}
    for attempt in (2, 3):
        manifest, _ = await v4_review_job(
            "a",
            902,
            patch=patch,
            attempt=attempt,
            interrupted_attempt=attempt - 1,
            retry=True,
            handoff_requested=lambda: False,
            description="New discussion",
        )
        assert manifest["complete"] and manifest["counts"]["reviewed"] == 2
        assert sum(g["reused"] for g in manifest["groups"]) == attempt - 1
        assert all(p["reused"] for p in manifest["pass_batches"])
        assert security.await_count == 1
        assert mock_llm.review.await_count == 3


@pytest.mark.asyncio
async def test_v4_restart_does_not_cross_audit_generation(v4_review_job, mock_llm, monkeypatch):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    await v4_review_job("a", 903, generation=1, fresh=True)
    manifest, _ = await v4_review_job(
        "a", 903, attempt=2, interrupted_attempt=1, generation=2, fresh=True, retry=True
    )
    assert manifest["complete"] and not manifest["groups"][0]["reused"]
    assert mock_llm.review.await_count == 2


@pytest.mark.asyncio
async def test_v4_ordinary_retry_rechecks_changed_inputs_after_completed_work(
    v4_review_job, mock_llm, monkeypatch
):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    await v4_review_job("a", 904)
    mock_llm.snapshot["review"]["version"] += 1
    manifest, _ = await v4_review_job("a", 904, attempt=2, retry=True)
    assert manifest["complete"] and not manifest["groups"][0]["reused"]
    assert mock_llm.review.await_count == 2
