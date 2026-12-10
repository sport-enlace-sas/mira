"""Tests for prompt building."""

from __future__ import annotations

import json

from mira.config import MiraConfig
from mira.llm.prompts.review import (
    build_dependency_review_prompt,
    build_review_prompt,
    build_security_review_prompt,
)
from mira.models import FileChangeType, FileDiff, HunkInfo, UnresolvedThread


def _system_text(messages: list[dict]) -> str:
    """All system-message text, joined (review prompts split it for caching)."""
    return "\n\n".join(m["content"] for m in messages if m["role"] == "system")


class TestBuildReviewPrompt:
    def test_discussion_is_user_data_and_review_rules_keep_their_system_role(self):
        open_thread = UnresolvedThread("thread", "src/router.py", 7, "Open thread evidence")
        messages = build_review_prompt(
            [],
            MiraConfig(),
            existing_comments=[open_thread],
            review_round=2,
            resolved_threads=[
                {"path": "src/router.py", "line": 3, "description": "Resolved thread evidence"}
            ],
            custom_rules=[{"title": "Operations", "content": "Check documented ownership"}],
            learned_rules=["Respect service naming"],
        )
        system = _system_text(messages)
        assert (
            "follow-up review" in system
            and "Already Flagged Issues" in system
            and "Already addressed" in system
        )
        assert "Check documented ownership" in system and "Respect service naming" in system
        assert "Open thread evidence" not in system and "Resolved thread evidence" not in system
        data = json.loads(messages[-1]["content"])
        assert data["existing_comments"][0]["description"] == "Open thread evidence"
        assert data["resolved_threads"][0]["description"] == "Resolved thread evidence"

    def test_returns_two_messages(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "@@ -1,5 +1,5 @@\n-old\n+new")],
                language="python",
                added_lines=1,
                deleted_lines=1,
            )
        ]
        config = MiraConfig()
        messages = build_review_prompt(files, config)
        # Stable instructions, then per-PR context, then the diffs.
        assert [m["role"] for m in messages] == ["system", "system", "user"]
        assert "MIRA_CACHE_BOUNDARY" not in _system_text(messages)

    def test_system_message_contains_instructions(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                language="python",
                added_lines=1,
                deleted_lines=1,
            )
        ]
        config = MiraConfig()
        messages = build_review_prompt(files, config)
        system = _system_text(messages)
        assert "Mira" in system
        assert "submit_review" in system
        assert "blocker" in system
        assert "Name the specific action" in system

    def test_test_coverage_instruction_distinguishes_absent_from_incomplete_tests(self):
        files = [
            FileDiff(
                path="src/validator.ts",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                language="typescript",
                added_lines=1,
                deleted_lines=0,
            )
        ]

        system = build_review_prompt(files, MiraConfig())[0]["content"]

        assert 'title "Incomplete test coverage"' in system
        assert "never claim that no unit tests exist" in system

    def test_includes_file_paths(self):
        files = [
            FileDiff(
                path="src/app.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                added_lines=1,
                deleted_lines=0,
            ),
            FileDiff(
                path="src/utils.py",
                change_type=FileChangeType.ADDED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                added_lines=5,
                deleted_lines=0,
            ),
        ]
        config = MiraConfig()
        messages = build_review_prompt(files, config)
        system = _system_text(messages)
        assert "src/app.py" not in system and "src/utils.py" not in system
        assert json.loads(messages[-1]["content"].split("\n\n")[0])["file_paths"] == [
            "src/app.py",
            "src/utils.py",
        ]

    def test_includes_pr_info(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                added_lines=1,
                deleted_lines=0,
            )
        ]
        config = MiraConfig()
        messages = build_review_prompt(
            files,
            config,
            pr_title="Add feature X",
            pr_description="This PR adds feature X",
        )
        system = _system_text(messages)
        assert "Add feature X" not in system and "This PR adds feature X" not in system
        data = json.loads(messages[-1]["content"].split("\n\n")[0])
        assert (
            data["pr_title"] == "Add feature X"
            and data["pr_description"] == "This PR adds feature X"
        )
        assert messages[-1]["content"].count("This PR adds feature X") == 1

    def test_user_message_contains_diffs(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "@@ content here @@")],
                language="python",
                added_lines=1,
                deleted_lines=0,
            )
        ]
        config = MiraConfig()
        messages = build_review_prompt(files, config)
        user = messages[-1]["content"]
        assert "test.py" in user
        assert "content here" in user

    def test_focus_only_on_problems_default(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                language="python",
                added_lines=1,
                deleted_lines=0,
            )
        ]
        config = MiraConfig()  # default: focus_only_on_problems=False
        messages = build_review_prompt(files, config)
        system = _system_text(messages)
        assert "You may suggest improvements" in system
        assert "Only comment on critical problems" not in system

    def test_focus_on_shows_problems_only(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                language="python",
                added_lines=1,
                deleted_lines=0,
            )
        ]
        config = MiraConfig(review={"focus_only_on_problems": True})
        messages = build_review_prompt(files, config)
        system = _system_text(messages)
        assert "Only comment on critical problems" in system
        assert "You may suggest improvements" not in system

    def test_scope_boundary_instructions(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                language="python",
                added_lines=1,
                deleted_lines=0,
            )
        ]
        config = MiraConfig()
        messages = build_review_prompt(files, config)
        system = _system_text(messages)
        assert "not the entire codebase" in system
        assert "scope boundary" in system

    def test_existing_code_in_schema(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                language="python",
                added_lines=1,
                deleted_lines=0,
            )
        ]
        config = MiraConfig()
        messages = build_review_prompt(files, config)
        system = _system_text(messages)
        assert "existing_code" in system


class TestBuildDependencyReviewPrompt:
    def _manifest(self):
        return [
            FileDiff(
                path="package.json",
                change_type=FileChangeType.MODIFIED,
                hunks=[
                    HunkInfo(
                        1,
                        6,
                        1,
                        7,
                        '@@ -1,6 +1,7 @@\n {\n+    "@tanstack/react-table": "^8.10.0",\n }',
                    )
                ],
                added_lines=1,
                deleted_lines=0,
            )
        ]

    def test_returns_two_messages_with_paths(self):
        messages = build_dependency_review_prompt(
            self._manifest(), existing_packages=["react-table"]
        )
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        data = json.loads(messages[1]["content"].split("\n\n")[0])
        assert data["file_paths"] == ["package.json"]
        assert "submit_review" in messages[0]["content"]

    def test_injects_existing_package_names(self):
        messages = build_dependency_review_prompt(
            self._manifest(), existing_packages=["react-table", "lodash"]
        )
        system = messages[0]["content"]
        assert json.loads(messages[1]["content"].split("\n\n")[0])["existing_packages"] == [
            "react-table",
            "lodash",
        ]
        # The pass must tag its findings so they're recognised downstream.
        assert "dependency" in system

    def test_security_and_dependency_keep_author_fields_in_user_role(self):
        files = self._manifest()
        files[0].path = "inert-author-supplied-file.json"
        title = "Title provided by a contributor"
        for build in (build_security_review_prompt, build_dependency_review_prompt):
            messages = build(files, pr_title=title)
            system = _system_text(messages)
            assert title not in system and files[0].path not in system
            data = json.loads(messages[-1]["content"].split("\n\n")[0])
            assert data["pr_title"] == title and data["file_paths"] == [files[0].path]
            assert messages[-1]["content"].count(title) == 1

    def test_handles_no_existing_packages(self):
        """Unindexed repo (empty list) must still render without error."""
        messages = build_dependency_review_prompt(self._manifest(), existing_packages=[])
        system = messages[0]["content"]
        assert "isn't indexed" in system


class TestReviewPromptCrossBoundaryTracing:
    def test_cross_boundary_tracing_section_present(self):
        files = [
            FileDiff(
                path="test.py",
                change_type=FileChangeType.MODIFIED,
                hunks=[HunkInfo(1, 5, 1, 5, "content")],
                language="python",
                added_lines=1,
                deleted_lines=1,
            )
        ]
        config = MiraConfig()
        messages = build_review_prompt(files, config)
        system = messages[0]["content"]
        assert "## Cross-Boundary Tracing" in system
