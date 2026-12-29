"""Main review orchestration engine."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from mira.llm.base import LLMProviderProtocol

from mira.ai.audit import ReviewTrace
from mira.analysis.severity import classify_severity
from mira.config import MiraConfig, RelatedReviewContract
from mira.core import promotion, review_evidence, review_limits
from mira.core.batch_checkpoints import V4_REVISION, BatchCheckpoints, checkpoint_prefix
from mira.core.chunker import chunk_files
from mira.core.ci_snapshot import checks_url, read_ci
from mira.core.context import expand_context
from mira.core.diff_parser import parse_diff
from mira.core.ensemble import merge_ensemble_runs
from mira.core.file_filter import filter_files
from mira.core.flow_orchestrator import (
    active_review_group,
    assign_flow_domains,
    domain_for_path,
    needs_deep_model,
    plan_flow_chunks,
    review_needs_deep_model,
    split_failed_batch,
)
from mira.core.noise_filter import drop_already_posted, filter_noise
from mira.core.passes import (
    PassResult,
    agentic_review_loop,
    cap_review_summary,
    dependency_review_pass,
    generate_pr_summary,
    regenerate_summary,
    security_review_pass,
    self_critique,
)
from mira.core.patch_archive import ArchivedPatch
from mira.core.priority import rank_files
from mira.core.review_reports import (
    analyze_pr_impact,
    assess_technical_review,
    audit_comment_marker,
    build_compact_audit_report,
    mark_unanchorable_verdicts,
    prior_finding_records,
)
from mira.core.review_snapshot import ReviewSnapshot
from mira.core.review_surfaces import registered_web_files
from mira.core.symbol_consumers import exported_symbols
from mira.core.threads import resolve_verified_threads, short_thread_description
from mira.exceptions import (
    MiraError,
    ResponseParseError,
    ReviewBatchHandoff,
    ReviewSnapshotChanged,
    StructuredOutputError,
)
from mira.index.context import build_code_context
from mira.index.manifests import _is_lockfile_path, is_manifest
from mira.index.store import IndexStore, ReviewEvent
from mira.llm.prompts.review import (
    build_review_prompt,
    build_walkthrough_prompt,
    public_behavior_note,
    report_context_text,
)
from mira.llm.response_parser import (
    convert_to_review_comments,
    convert_to_walkthrough_result,
    parse_llm_response,
    parse_walkthrough_response,
)
from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL
from mira.models import (
    PR_SUMMARY_END,
    PR_SUMMARY_START,
    BotThreadRecord,
    ChunkFailure,
    FileChangeType,
    FileDiff,
    KeyIssue,
    OverlapFinding,
    PRInfo,
    ReviewChunk,
    ReviewComment,
    ReviewResult,
    Severity,
    ThreadDecision,
    UnresolvedThread,
    WalkthroughResult,
    _format_stats_breakdown,
    build_review_stats,
)
from mira.providers.base import BaseProvider, CheckConclusion
from mira.security.secrets_scan import scan_secrets

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def _select_review_lineage(
    events: list[ReviewEvent],
    *,
    current_sha: str,
    fallback_sha: str = "",
) -> tuple[str, bool]:
    """Return the prior distinct SHA and whether this SHA already completed."""
    current = current_sha.strip().lower()
    current_seen = False
    for event in events:
        head = event.head_sha.strip().lower()
        previous = event.previous_head_sha.strip().lower()
        if head == current and head:
            current_seen = True
            if previous and previous != current:
                return previous, True
            continue
        if head and head != current:
            return head, current_seen
    fallback = fallback_sha.strip().lower()
    if fallback and fallback != current:
        return fallback, current_seen
    return "", current_seen


def _load_review_lineage(pr_info: PRInfo, *, exact_pair: bool = False) -> tuple[str, bool]:
    events: list[ReviewEvent] = []
    store = None
    try:
        store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
        events = store.list_review_events_for_pr(pr_info.number)
    except Exception as exc:
        logger.debug("Failed to load review-event lineage: %s", exc)
    finally:
        if store is not None:
            store.close()

    fallback_sha = ""
    try:
        from mira.dashboard.api import _app_db

        fallback_sha = _app_db.get_last_reviewed_sha(
            pr_info.owner,
            pr_info.repo,
            pr_info.number,
            platform=pr_info.platform,
        )
    except Exception as exc:
        logger.debug("Failed to load review-progress lineage: %s", exc)
    previous, current_seen = _select_review_lineage(
        events,
        current_sha=pr_info.head_sha,
        fallback_sha=fallback_sha,
    )
    if exact_pair:
        current_seen = any(
            event.head_sha == pr_info.head_sha and event.base_sha == pr_info.base_sha
            for event in events
        )
    return previous, current_seen


def _audit_drop(c: ReviewComment, stage: str, reason: str = "") -> dict:
    """Audit entry for a comment removed by a pipeline stage."""
    return {
        "stage": stage,
        "path": c.path,
        "line": c.line,
        "title": c.title,
        "severity": c.severity.name,
        "category": c.category,
        "confidence": c.confidence,
        "reason": reason,
    }


def _audit_stage(audit: list[dict], stage: str, before: list, after: list) -> None:
    """Record comments present before a stage but gone after it (identity-based)."""
    kept = {id(c) for c in after}
    audit.extend(_audit_drop(c, stage) for c in before if id(c) not in kept)


def _response_excerpt(text: object, limit: int = 300) -> str:
    """Short single-line excerpt for diagnostics; never logs full reasoning."""
    value = text if isinstance(text, str) else str(text or "")
    excerpt = " ".join(value.split())
    return excerpt[:limit] + ("…" if len(excerpt) > limit else "")


@dataclass
class _ChunkOutcome:
    comments: list[ReviewComment] = field(default_factory=list)
    key_issues: list[KeyIssue] = field(default_factory=list)
    summary: str = ""
    failure: ChunkFailure | None = None
    behavior: str = ""


def _consumer_scope(
    files: list[FileDiff], pr: PRInfo, contracts: dict[str, RelatedReviewContract]
) -> tuple[list[FileDiff], dict[str, RelatedReviewContract]]:
    """Choose business-critical changes and the declared packages actually touched."""
    repository = f"{pr.owner}/{pr.repo}".casefold()
    declarations = {}
    affected = set()
    for library, contract in contracts.items():
        if library.casefold() == repository:
            root = PurePosixPath(contract.path).parent
            paths = {
                f.path
                for f in files
                if any(PurePosixPath(p).is_relative_to(root) for p in (f.path, f.old_path) if p)
            }
        else:
            dependency_files = next(
                (
                    paths
                    for name, paths in contract.consumers.items()
                    if name.casefold() == repository
                ),
                (),
            )
            if not dependency_files:
                continue
            paths = {
                f.path
                for f in files
                if f.path in dependency_files or any(contract.package in h.content for h in f.hunks)
            }
        if paths:
            affected.update(paths)
            declarations[library] = contract
    definitions = [
        f
        for f in files
        if f.path in affected
        or f.change_type == FileChangeType.DELETED
        or any(
            domain_for_path(path) in {"payments", "authorization", "identity"}
            or bool(
                set(path.lower().split("/"))
                & {"common", "shared", "libs", "contracts", "migrations", "security"}
            )
            for path in (f.path, f.old_path)
            if path
        )
    ]
    return definitions, declarations


def _initial_behavior_summary(notes: dict[int, dict], groups: list[dict]) -> str:
    """Show at most two distinct, completely reviewed flows on the initial comment."""
    all_flows = {group["flow"] for group in groups}
    blocked = {group["flow"] for group in groups if group["status"] != "reviewed"}
    by_flow = {}
    for _, note in sorted(notes.items()):
        if note["flow"] not in blocked:
            by_flow.setdefault(note["flow"], note["change"])
    examples = list(dict.fromkeys(by_flow.values()))[:2]
    prefix = ""
    if examples and len(examples) < len(all_flows):
        prefix = "One verified change: " if len(examples) == 1 else "Two verified changes: "
    return prefix + " ".join(examples)


def _incomplete_summary(
    failures: list[ChunkFailure],
    total_chunks: int,
    original_summary: str,
    mention: str = "@miracodeai",
) -> str:
    """Prefix the review summary with an explicit incomplete notice.

    ``mention`` is how the bot is addressed on this platform; commands are
    only picked up when the comment mentions it, so a bare ``review-rest``
    would do nothing.
    """
    if failures and len(failures) >= total_chunks:
        lead = (
            f"Review incomplete: all {total_chunks} chunks failed. "
            "No findings were returned for this PR."
        )
    else:
        lead = (
            f"Review incomplete: {len(failures)} of {total_chunks} chunks failed. "
            "No findings were returned for those files."
        )
    lead += f" Comment `{mention} review-rest` to retry the failed files."
    original = (original_summary or "").strip()
    if original and "no issues found" not in original.lower():
        return f"{lead}\n\n{original}"
    return lead


def compose_pr_description(current_body: str, summary_block: str, mode: str) -> str:
    """Build the new PR/MR description body from the summary block and mode.

    append: preserve existing body; insert/replace the marked summary block
            (idempotent across re-reviews — only the block between the markers
            is swapped, author content before/after is kept).
    replace: the summary block becomes the entire body.
    """
    if mode == "replace":
        return summary_block
    # append
    # Only treat the markers as a block boundary when START exists and a
    # following END terminates it. A lone START or a lone/orphan END (e.g.
    # END authored before START) falls back to append-at-end, keeping
    # re-reviews idempotent.
    start_pos = current_body.find(PR_SUMMARY_START)
    end_pos = current_body.find(PR_SUMMARY_END, start_pos) if start_pos != -1 else -1
    if end_pos != -1:
        before = current_body[:start_pos]
        after = current_body[end_pos + len(PR_SUMMARY_END) :]
        rebuilt = before.rstrip() + "\n\n" + summary_block
        if after.strip():
            rebuilt += "\n\n" + after.strip()
        return rebuilt.strip()
    if current_body.strip():
        return current_body.rstrip() + "\n\n" + summary_block
    return summary_block


# Walkthrough submissions per review before giving up: the first call plus
# two corrective retries.
_WALKTHROUGH_ATTEMPTS = 3


def _source_ref(pr_info: PRInfo) -> str:
    """The ref to fetch PR source at: the head commit, falling back to the branch.

    The head branch of a pull request from a fork does not exist in the base
    repository, and the branch of a merged PR is often deleted, so fetching
    files or the tree by branch name 404s for both and every `read_file` and
    `grep_repo` the reviewer makes fails. The head commit is reachable in the
    base repository for any PR, open or merged.
    """
    return pr_info.head_sha or pr_info.head_branch


def _incomplete_reason(
    failed_chunks: int,
    total_chunks: int,
    security_failed: bool,
    mention: str = "@miracodeai",
) -> str:
    """Verdict reason for a review that did not finish every pass."""
    all_failed = failed_chunks > 0 and total_chunks > 0 and failed_chunks >= total_chunks
    if all_failed:
        return (
            "The review could not complete for any part of the diff, so no findings "
            f"were produced. Comment `{mention} review-rest` to retry."
        )
    if failed_chunks and security_failed:
        what = f"{failed_chunks} of {total_chunks} review chunks and the security pass failed"
    elif failed_chunks:
        what = f"{failed_chunks} of {total_chunks} review chunks failed"
    else:
        what = "The security pass did not complete"
    return (
        f"{what}, so findings may be missing. "
        f"Comment `{mention} review-rest` to retry the failed files."
    )


def _clamp_confidence_to_findings(
    walkthrough: WalkthroughResult,
    comments: list[ReviewComment],
    unverified: int = 0,
    *,
    failed_chunks: int = 0,
    total_chunks: int = 0,
    security_failed: bool = False,
    mention: str = "@miracodeai",
) -> None:
    """Tighten the walkthrough confidence score based on actual review findings.

    The LLM rates confidence before chunked review runs, so it hasn't yet seen
    blockers or warnings discovered later. It lowers the score when the
    findings contradict an optimistic initial read, and settles it when
    nothing posted (see the last rule).

    Rubric (1=major concerns, 5=safe to merge):
      - ≥1 blocker → score ≤ 2
      - a failed review chunk or security pass (and no blocker) → score ≤ 3,
        "Review incomplete": findings may be missing, so the verdict must not
        read as a clean bill of health however little was posted
      - ≥3 warnings (and no blocker) → score ≤ 3
      - no comments posted and score ≥ 3 → recomputed from what posted:
        5/5 "No issues to flag", or 4/5 "No confirmed issues" when
        ``unverified`` plausible drops are listed, with a neutral reason. The
        LLM's own label (e.g. "Safe with minor fixes") may promise fixes that
        filtering or self-critique removed, so this rule may *raise* a score.
        A score ≤ 2 is left alone: its concerns live in the reason (design or
        risk), not in line comments, and must not be rewritten away.
    """
    cs = walkthrough.confidence_score
    if cs is None:
        return

    blockers = sum(1 for c in comments if c.severity == Severity.BLOCKER)
    warnings = sum(1 for c in comments if c.severity == Severity.WARNING)
    original = cs.score

    if blockers > 0 and cs.score > 2:
        cs.score = 2
        cs.label = "Do not merge"
        cs.reason = (
            f"Found {blockers} blocker{'s' if blockers != 1 else ''} "
            "that must be fixed before merge."
        )
    elif (failed_chunks > 0 or security_failed) and cs.score > 2:
        cs.score = 3
        cs.label = "Review incomplete"
        cs.reason = _incomplete_reason(failed_chunks, total_chunks, security_failed, mention)
    elif warnings >= 3 and cs.score > 3:
        cs.score = 3
        cs.label = "Needs review"
        cs.reason = f"Found {warnings} warnings that need attention before merge."
    elif not comments and cs.score >= 3:
        if unverified:
            cs.score = 4
            cs.label = "No confirmed issues"
            cs.reason = "No confirmed issues; possible issues are listed below for a manual check."
        else:
            cs.score = 5
            cs.label = "No issues to flag"
            cs.reason = "No issues found in the reviewed changes."

    if cs.score != original:
        logger.info(
            "Clamped walkthrough confidence from %d to %d (%d blocker(s), %d warning(s))",
            original,
            cs.score,
            blockers,
            warnings,
        )


# Paths excluded from the dedicated security pass — see core/passes.py.
# Keep conservative: anything that might house auth/crypto/origin/injection logic stays in.
_SECURITY_PASS_SKIP_PATTERNS = (
    # Tests: assertions about behavior, not the behavior itself.
    "spec/",
    "/__tests__/",
    "/__fixtures__/",
    "/fixtures/",
    "CHANGELOG",
    "LICENSE",
    # Pure styles: extremely rare attack surface; XSS through CSS would
    # show up in the embedded JS or template, not the .scss.
    ".css",
    ".scss",
    ".less",
    ".sass",
    # Lockfiles: package manager output, not application code.
    ".lock",
    "package-lock.json",
    "yarn.lock",
    "Pipfile.lock",
    # Common build / vendor output, in case file_filter let it through.
    "/dist/",
    "/build/",
    "/vendor/",
    "/node_modules/",
)

_SECURITY_TEST_SUFFIXES = (
    "_test.go",
    "_test.py",
    "_spec.rb",
    "_spec.js",
    "_spec.ts",
    ".test.js",
    ".test.jsx",
    ".test.ts",
    ".test.tsx",
    ".spec.js",
    ".spec.jsx",
    ".spec.ts",
    ".spec.tsx",
)


def _agent_instruction_document(path: str) -> bool:
    """Recognize instructions consumed by runtimes among otherwise skipped text documents."""
    parts = path.split("/")
    name = parts[-1]
    if name in {"agents.md", "agents.override.md", "claude.md", "gemini.md", "skill.md"}:
        return True
    if path == ".github/copilot-instructions.md":
        return True
    if path.startswith(".github/"):
        return (
            (path.startswith(".github/prompts/") and name.endswith(".prompt.md"))
            or (path.startswith(".github/agents/") and name.endswith(".agent.md"))
            or (path.startswith(".github/instructions/") and name.endswith(".instructions.md"))
        )
    if path.startswith(
        (".claude/agents/", ".claude/commands/", ".cursor/rules/", ".windsurf/rules/")
    ):
        return name != "readme.md"
    return (
        "prompts" in parts[:-1]
        and "templates" in parts[:-1]
        and not {"docs", "examples", "tests"}.intersection(parts[:-1])
        and name != "readme.md"
    )


def _security_relevant_files(files: list) -> list:
    """Return the subset of files plausibly containing security findings.

    The dedicated security pass runs as one LLM call across the entire
    diff. When the diff is dominated by specs / lockfiles,
    those non-code files dilute attention away from the actual vulnerable
    code. This filter trims the obvious-no-finding cases so the model can
    focus.
    """
    keep = []
    for f in files:
        path = f.path
        lower = path.lower()
        if any(p in lower for p in _SECURITY_PASS_SKIP_PATTERNS):
            continue
        if any(lower.endswith(s) for s in _SECURITY_TEST_SUFFIXES):
            continue
        if any(ext in lower for ext in (".md", ".rst", ".txt")) and not _agent_instruction_document(
            lower
        ):
            continue
        keep.append(f)
    return keep


def _manifest_files(files: list) -> list:
    """Return changed dependency-manifest files for the dependency pass.

    Keeps package.json / pyproject.toml / requirements.txt / go.mod / Dockerfile
    that were added or modified. Lockfiles are excluded — they record resolved
    transitive deps that churn constantly and would only add noise; we only care
    about human-declared dependencies. Deleted manifests add nothing to check.
    """
    keep = []
    for f in files:
        if (
            f.change_type in (FileChangeType.ADDED, FileChangeType.MODIFIED)
            and is_manifest(f.path)
            and not _is_lockfile_path(f.path)
        ):
            keep.append(f)
    return keep


def _select_files_by_priority(
    files: list,
    max_total_size: int,
    max_per_file_size: int,
    only_paths: set[str] | None = None,
) -> tuple[list, list[tuple[str, str]]]:
    """Rank-and-select files for a single review pass.

    Returns ``(selected, skipped)``. ``selected`` is the list of FileDiff
    objects to actually review. ``skipped`` is a list of ``(path, reason)``
    pairs explaining what was dropped — surfaced to the user in the walkthrough.

    Selection rule:
      1. Drop files whose individual diff text exceeds ``max_per_file_size``
         (typically lockfiles, generated SDKs).
      2. If ``only_paths`` is set, drop everything not in it (used by the
         ``review-rest`` command to target previously-skipped files only).
      3. Rank remaining files by priority, then take from the top until the
         total size exceeds ``max_total_size``.
    """
    selected: list = []
    skipped: list[tuple[str, str]] = []

    candidates: list = []
    for f in files:
        if only_paths is not None and f.path not in only_paths:
            continue
        file_diff_text_len = sum(len(h.content) for h in f.hunks)
        if file_diff_text_len > max_per_file_size:
            skipped.append((f.path, f"file diff too large ({file_diff_text_len} chars)"))
            continue
        candidates.append((f, file_diff_text_len))

    ranked = rank_files([f for f, _ in candidates])
    sizes = {f.path: size for f, size in candidates}

    running_size = 0
    for f, _priority in ranked:
        size = sizes.get(f.path, 0)
        if running_size + size > max_total_size:
            skipped.append((f.path, "diff size limit reached"))
            continue
        selected.append(f)
        running_size += size

    return selected, skipped


_ORPHAN_LINE_TOLERANCE = 3


def _drop_orphan_key_issues(
    key_issues: list[KeyIssue],
    final_comments: list[ReviewComment],
) -> list[KeyIssue]:
    """Drop key_issues whose inline comment didn't survive filtering.

    The LLM emits ``key_issues`` and ``comments`` as independent arrays in
    ``submit_review``, so a key_issue can outlive the comment it points to
    after noise filtering or self-critique drops the inline. Keep only
    key_issues that point near a surviving comment so the Walkthrough's
    "Key Issues" table stays in sync with what actually got posted.

    A small ±_ORPHAN_LINE_TOLERANCE line tolerance is applied because the
    LLM sometimes picks the function/header line for a key_issue while
    filing the inline at the actual problem line a few lines below.
    """
    by_path: dict[str, list[tuple[int, int]]] = {}
    for c in final_comments:
        start = c.line - _ORPHAN_LINE_TOLERANCE
        end = (c.end_line or c.line) + _ORPHAN_LINE_TOLERANCE
        by_path.setdefault(c.path, []).append((start, end))

    def _matches(ki: KeyIssue) -> bool:
        return any(start <= ki.line <= end for start, end in by_path.get(ki.path, ()))

    return [ki for ki in key_issues if _matches(ki)]


def _anchored_source_matches(comment: ReviewComment, files: list[FileDiff]) -> bool:
    """A low-risk suggestion may skip the critic only when its cited code exists at the anchor."""
    snippet = comment.existing_code.strip()
    if not snippet or len(snippet) < 4:
        return False
    for file in files:
        if file.path != comment.path:
            continue
        for hunk in file.hunks:
            if not hunk.target_start <= comment.line < hunk.target_start + hunk.target_length:
                continue
            at = hunk.target_start
            excerpt = []
            for line in hunk.content.splitlines():
                if line[:1] not in {" ", "+"}:
                    continue
                if comment.line <= at <= (comment.end_line or comment.line):
                    excerpt.append(line[1:])
                at += 1
            if snippet in "\n".join(excerpt):
                return True
    return False


def _diff_line_map(diff_text: str) -> dict[str, set[int]]:
    """New-side line numbers covered by each file's hunks.

    These are the only lines GitHub will anchor an inline review comment to;
    anything outside gets a 422 at posting time.
    """
    lines: dict[str, set[int]] = {}
    try:
        patch = parse_diff(diff_text)
    except Exception:
        return lines
    for f in patch.files:
        covered = lines.setdefault(f.path, set())
        for h in f.hunks:
            covered.update(range(h.target_start, h.target_start + h.target_length))
    return lines


def _drop_unanchorable_comments(
    comments: list[ReviewComment],
    line_map: dict[str, set[int]],
) -> tuple[list[ReviewComment], list[ReviewComment]]:
    """Split comments into (anchorable, dropped) against the PR's base diff.

    A round-2 review of a merge commit can produce findings on mainline code
    that isn't part of the PR's own diff — GitHub rejects those inlines.
    """
    kept: list[ReviewComment] = []
    dropped: list[ReviewComment] = []
    for c in comments:
        covered = line_map.get(c.path, set())
        anchor = c.end_line if (c.end_line and c.end_line > c.line) else c.line
        if c.line in covered and anchor in covered:
            kept.append(c)
        else:
            dropped.append(c)
    return kept, dropped


_DIFF_HEADER_RE = re.compile(r"^diff --git \"?a/.*?\"? \"?b/(.*?)\"?$")


def _restrict_diff_to_paths(diff_text: str, paths: set[str]) -> str:
    """Keep only the per-file sections of a unified diff whose new path is in ``paths``.

    Used to trim a round-2 incremental (compare) diff down to the PR's own
    files: a merge commit's compare diff includes everything the base branch
    brought in, which isn't this PR's code to review.
    """
    sections = re.split(r"(?m)^(?=diff --git )", diff_text)
    kept: list[str] = []
    for section in sections:
        header = section.split("\n", 1)[0]
        m = _DIFF_HEADER_RE.match(header)
        if m is None or m.group(1) in paths:
            kept.append(section)
    return "".join(kept)


def filter_blast_radius_for_visibility(
    dependents: list[dict],
    reviewed_private: bool | None,
    dependent_private: Callable[[str], bool | None],
) -> list[dict]:
    """Keep blast-radius dependents safe to name in the reviewed repo's review.

    A public review is world-readable, so it must only name repos already
    known to be public. If the reviewed repo is *known* private, keep all
    dependents; otherwise (public or unknown) keep only dependents that are
    *known* public. ``dependent_private`` maps "owner/repo" → True/False/None,
    where None (unknown) is treated as private.
    """
    if reviewed_private is True:
        return dependents
    return [d for d in dependents if dependent_private(d["repo"]) is False]


class ReviewEngine:
    """Orchestrates the full PR review pipeline."""

    def __init__(
        self,
        config: MiraConfig,
        llm: LLMProviderProtocol,
        provider: BaseProvider | None = None,
        bot_name: str = "miracodeai",
        dry_run: bool = False,
        indexing_llm: LLMProviderProtocol | None = None,
        security_llm: LLMProviderProtocol | None = None,
        can_publish: Callable[[], bool] | None = None,
        trace: ReviewTrace | None = None,
        snapshot_guard: Callable[[], Awaitable[bool]] | None = None,
        resume_checkpoints: bool = False,
        handoff_requested: Callable[[], bool] | None = None,
        reuse_previous_heads: bool = True,
        installation_id: int | None = None,
        historical_delivery_guard: Callable[[], bool] | None = None,
        private_delivery_guard: Callable[[], bool] | None = None,
    ) -> None:
        self.config = config
        self.llm = llm
        self.indexing_llm = indexing_llm or llm
        self.security_llm = security_llm or llm
        self.provider = provider
        self.bot_name = bot_name
        self.dry_run = dry_run
        self.trace = trace
        self._snapshot_guard = snapshot_guard
        self._resume_checkpoints = resume_checkpoints
        self._handoff_requested = handoff_requested
        self._reuse_previous_heads = reuse_previous_heads
        self._installation_id = installation_id
        self._historical_delivery_allowed = historical_delivery_guard or (lambda: False)
        self._private_delivery_allowed = private_delivery_guard or (lambda: False)
        self._version_delivery_guarded = private_delivery_guard is not None
        self._defer_narrative = False
        self.trial_arm = ""
        self.restore_private_report = False
        self.resume_after_capacity = False
        self._check_run_id: int | None = None
        self.review_job_id = 0
        self.audit_generation = 0
        self._prior_threads: list[BotThreadRecord] = []
        self._promotion: promotion.Promotion | None = None
        self._deferred_walkthrough: Callable[[], list[dict[str, str]]] | None = None
        self._initial_product_summary = ""
        self._technical_check_recorded = False
        self._technical_duration_ms: int | None = None
        self._progress_comment: tuple[int, str] | None = None
        self._published_walkthrough_id: int | None = None
        self._can_publish = can_publish or (lambda: True)
        # `_jit_needed` (per-PR: index has no summaries for *this PR's* files)
        # is not the same as `_index_was_empty` (whole-repo: no data at all).
        # Only the latter drives the user-visible "your repo isn't indexed" nudge.
        self._jit_needed = False
        self._index_was_empty = False
        self._agentic_source_fetcher: object | None = None
        self._agentic_repo_tree: list[str] = []
        self._review_snapshot: ReviewSnapshot | None = None
        self._progress_estimate = ""

    async def _post_placeholder_comment(
        self,
        pr_info: PRInfo,
        marker: str,
        *,
        preserve_existing: bool = False,
    ) -> int | None:
        """Post an immediate 'Reviewing this PR...' comment and return its ID.

        Uses the exact SHA-scoped marker so only this audit can be updated.
        """
        if not self.provider or not self._can_publish():
            return None
        placeholder = (
            self._progress_markdown(pr_info, marker, self.trace.markdown())
            if self.trace
            else f"{marker}\n## Mira PR Walkthrough\n\n*🔍 Reviewing this PR…*\n"
        )
        existing_id = await self.provider.find_bot_comment(pr_info, marker)
        if preserve_existing:
            # A completed event for this SHA is authoritative.  If its comment
            # was removed manually, a retry must not replace it with a new
            # placeholder that will intentionally never be finalized.
            return existing_id
        if self._version_delivery_guarded:
            from mira.providers.github import GitHubProvider

            if isinstance(self.provider, GitHubProvider):
                return await self.provider.write_audit_placeholder(
                    pr_info, existing_id, placeholder, can_publish=self._can_publish
                )
        if not self._can_publish():
            return None
        if existing_id is not None:
            await self.provider.update_comment(pr_info, existing_id, placeholder)
            return existing_id
        await self.provider.post_comment(pr_info, placeholder)
        return await self.provider.find_bot_comment(pr_info, marker)

    @staticmethod
    def _progress_markdown(pr_info: PRInfo, marker: str, body: str) -> str:
        url = checks_url(f"{pr_info.owner}/{pr_info.repo}", pr_info.number, pr_info.head_sha)
        tests = (
            f"[🧪 Tests & CI for this commit]({url}) · Independent of the review below.\n\n"
            if url and pr_info.platform == "github"
            else ""
        )
        return f"{marker}\n## Mira Audit · `{pr_info.head_sha[:12]}`\n\n{tests}{body}"

    async def _track_stage(self, stage: str, work: Awaitable[_T]) -> _T:
        return await self.trace.track(stage, work) if self.trace else await work

    async def _finalize_historical_comment(
        self, pr_info: PRInfo, comment_id: int, marker: str, markdown: str
    ) -> bool:
        edit = getattr(self.provider, "edit_audit_comment", None)
        if not callable(edit) or not self._historical_delivery_allowed():
            return False

        def rewrite(body: str) -> str | None:
            if (
                not self._historical_delivery_allowed()
                or body.partition("\n")[0] != marker
                or "\n### Coverage\n" in body
            ):
                return None
            return markdown

        return bool(
            await edit(pr_info, comment_id, rewrite, expected_author=self.bot_name or "miracodeai")
        )

    async def _finalize_placeholder(
        self,
        pr_info: PRInfo,
        comment_id: int,
        marker: str,
        reason: str,
        *,
        cancelled: bool = False,
    ) -> None:
        """Replace the in-progress placeholder with a short final note.

        Keeps the PR from sitting on "Reviewing this PR…" when no walkthrough
        can be shown. Best effort: a failure here is only logged.
        """
        if not self.provider:
            return
        can_publish = self._can_publish()
        finalize_history = self._defer_narrative and self._historical_delivery_allowed()
        if not can_publish and not finalize_history and (self._defer_narrative or not cancelled):
            return
        if self.trace:
            if cancelled:
                self.trace.finish("cancelled")
            await self.trace.stop_progress()
            markdown = self._progress_markdown(
                pr_info, marker, f"{reason}\n\n{self.trace.markdown(final=True)}"
            )
        else:
            markdown = f"{marker}\n## Mira PR Walkthrough\n\n{reason}\n"
        try:
            if self._can_publish() or (cancelled and not self._defer_narrative):
                await self.provider.update_comment(pr_info, comment_id, markdown)
                self._published_walkthrough_id = comment_id
            elif await self._finalize_historical_comment(pr_info, comment_id, marker, markdown):
                self._published_walkthrough_id = comment_id
        except Exception as exc:
            logger.warning("Failed to finalize walkthrough placeholder: %s", exc)

    _CHECK_CONCLUSIONS: dict[str, tuple[CheckConclusion, str, str]] = {
        "historical_handoff": (
            "neutral",
            "Review Queued for History",
            "Completed batches are saved. Mira will resume this commit in the historical queue.",
        ),
        "success": (
            "success",
            "Code Review Complete",
            "Review finished successfully. Findings (if any) were posted as PR/file comments.",
        ),
        "failure": (
            "failure",
            "Code Review Failed",
            "The review stopped due to an unexpected error and did not produce findings.",
        ),
        "neutral": (
            "neutral",
            "Code Review Completed with Warnings",
            "Review finished, but the walkthrough summary could not be "
            "generated. Findings (if any) were posted as PR/file comments.",
        ),
        "review_failed": (
            "failure",
            "Code Review Failed",
            "Every code-review chunk failed. Findings from other checks may still be present. "
            "Comment `{mention} review-rest` to retry.",
        ),
        "incomplete": (
            "neutral",
            "Code Review Incomplete",
            "The audit is incomplete. Findings may be missing. "
            "Comment `{mention} review-rest` to retry the failed files.",
        ),
        "findings": (
            "neutral",
            "Code Review Completed with Findings",
            "The audit summary contains findings that warrant attention.",
        ),
        "cancelled": (
            "neutral",
            "Code Review Cancelled",
            "This review was cancelled or superseded.",
        ),
    }

    def _mention(self) -> str:
        """How a comment has to address the bot for a command to be picked up."""
        return f"@{(self.bot_name or 'miracodeai').removesuffix('[bot]')}"

    @staticmethod
    def _coverage_ready(result: ReviewResult) -> bool:
        manifest = result.coverage_manifest or {}
        return manifest.get("complete") is True and not (
            result.skipped_reason
            or result.all_chunks_failed
            or result.failed_chunks
            or result.security_failures
            or result.dependency_failures
            or manifest.get("related_pending")
        )

    def _check_status_key(self, pr_info: PRInfo, result: ReviewResult) -> str:
        """Pick the check-run conclusion from what the review actually did.

        Failed chunks outrank a missing walkthrough: a review that posted
        nothing because every chunk failed must not conclude as success,
        which is what a reader takes "Code Review Complete" to mean.
        """
        if result.all_chunks_failed:
            return "review_failed"
        if (
            result.failed_chunks
            or result.security_failures
            or result.verification_pending
            or (self.config.review.adaptive_audit and result.dependency_failures)
            or (
                result.coverage_manifest
                and (
                    not result.coverage_manifest.get("inventory_complete", False)
                    or any(
                        item.get("kind") == "pending"
                        for item in result.coverage_manifest.get("related_context", [])
                    )
                    or any(
                        item["status"] in {"pending", "failed"}
                        for item in result.coverage_manifest.get("files", [])
                    )
                )
            )
        ):
            return "incomplete"
        technical = (result.coverage_manifest or {}).get("technical_verdict") or {}
        if technical.get("approval_allowed") is False:
            return "findings"
        verification = (result.coverage_manifest or {}).get("finding_verification") or {}
        if pr_info.platform == "github" and any(
            row.get("disposition") == "accepted"
            and row.get("publication_status") == "unanchorable"
            and str(row.get("severity", "")).lower() in {"warning", "blocker"}
            for row in verification.get("verdicts", ())
        ):
            return "findings"
        # Neutral only when a walkthrough was enabled AND generation was
        # genuinely attempted but produced nothing (e.g. the LLM call failed).
        # A disabled walkthrough, or a review skipped before any generation
        # (no files, all files filtered, docs-only, no-new-commit re-reviews),
        # finishes as success.
        walkthrough_missing = (
            self.config.review.walkthrough
            and not self._defer_narrative
            and result.skipped_reason is None
            and result.walkthrough is None
        )
        if walkthrough_missing:
            return "neutral"
        if pr_info.platform == "github" and any(
            comment.severity >= Severity.WARNING for comment in result.comments
        ):
            return "findings"
        return "success"

    async def _start_check(self, pr_info: PRInfo) -> int | None:
        """Best-effort: start a check run for the head commit; never fails a review."""
        if self.dry_run or self.provider is None or not pr_info.head_sha or not self._can_publish():
            return None
        try:
            from mira.providers.github import GitHubProvider

            kwargs: dict[str, Any] = {}
            if self._version_delivery_guarded and isinstance(self.provider, GitHubProvider):
                kwargs["can_publish"] = self._can_publish
                if (
                    self.trial_arm == "v4"
                    and self.trace
                    and self.bot_name
                    and review_limits.verify_fast()
                ):
                    identity = (
                        f"{self._installation_id}:{pr_info.owner}/{pr_info.repo}:{pr_info.number}:"
                        f"{pr_info.base_sha}:{pr_info.head_sha}:{self.trace.job_id}:{self.audit_generation}"
                    )
                    kwargs["external_id"] = (
                        "mira-audit:" + hashlib.sha256(identity.encode()).hexdigest()
                    )
                    if getattr(self.trace, "interrupted_attempt", 0):
                        kwargs["recover_app"] = self.bot_name
            return await self.provider.start_check_run(
                pr_info,
                title="Code Review In Progress",
                summary="Mira is analyzing your code changes…",
                details_url=pr_info.url,
                **kwargs,
            )
        except Exception as exc:
            logger.warning("Failed to start check run for %s: %s", pr_info.url, exc)
            return None

    @staticmethod
    def _check_details(result: ReviewResult | None) -> str:
        """Expandable DETAILS text for the finished check run (review stats)."""
        if result is None:
            return ""
        parts: list[str] = []
        if result.reviewed_files:
            parts.append(
                f"{result.reviewed_files} file{'s' if result.reviewed_files != 1 else ''} reviewed"
            )
        if result.comments:
            stats = _format_stats_breakdown(build_review_stats(result.comments))
            parts.append(
                f"{len(result.comments)} comment{'s' if len(result.comments) != 1 else ''}{stats}"
            )
        if result.failed_chunks:
            parts.append(
                f"{len(result.failed_chunks)} of {result.total_chunks} "
                f"chunk{'s' if result.total_chunks != 1 else ''} failed"
            )
        if result.security_failures:
            parts.append("security pass failed")
        if result.verification_pending:
            parts.append("finding verification did not finish")
        if result.dependency_failures:
            parts.append("dependency evidence unavailable")
        if result.coverage_manifest and result.coverage_manifest.get("url"):
            parts.append(f"[Complete file inventory]({result.coverage_manifest['url']})")
        return " · ".join(parts)

    async def _finish_check(
        self, pr_info: PRInfo, run_id: int | None, status_key: str, result: ReviewResult | None
    ) -> None:
        """Publish the final check best-effort and record the audit's outcome."""
        check_finished = False
        # The queue owns the final update of its registered GitHub check. A
        # genuine coverage or audit failure must still be reported immediately.
        queue_will_finish = bool(
            status_key == "incomplete"
            and pr_info.platform == "github"
            and self.trace
            and result
            and result.verification_candidates
            and result.coverage_manifest
            and result.coverage_manifest.get("finding_queue")
            and result.coverage_manifest.get("complete")
            and not (result.failed_chunks or result.security_failures or result.dependency_failures)
        )
        if run_id is not None and queue_will_finish:
            import asyncio

            assert self.trace and result and result.coverage_manifest
            await asyncio.to_thread(
                self.trace.writer.store.defer_finding_check, result.coverage_manifest["id"], run_id
            )
        elif run_id is not None:
            conclusion, title, summary = self._CHECK_CONCLUSIONS[status_key]
            summary = summary.format(mention=self._mention())
            manifest = (result.coverage_manifest if result else None) or {}
            if (
                status_key == "incomplete"
                and result
                and result.verification_pending
                and self._coverage_ready(result)
                and manifest.get("inventory_complete")
                and all(
                    f.get("status") in {"reviewed", "ignored"} for f in manifest.get("files", [])
                )
                and not any(r.get("kind") == "pending" for r in manifest.get("related_context", []))
            ):
                prior = (manifest.get("finding_verification") or {}).get("prior_findings") or []
                title = "Finding verification incomplete"
                summary = (
                    "The eligible diff is covered. Check the outstanding evidence in the prior "
                    "review threads and the review report before approval."
                    if any(row.get("status") == "unverifiable" for row in prior)
                    else "The eligible diff is covered. Finding verification is still incomplete. "
                    "Check the review report before approval."
                )
            if pr_info.platform == "github":
                summary += f" Advisory review for `{pr_info.head_sha[:12]}`."
                gate = (
                    ((result.coverage_manifest if result else None) or {}).get("technical_verdict")
                    or {}
                ).get("approval_allowed")
                if gate is not None:
                    summary = (
                        "MIRA approval: ELIGIBLE. "
                        if gate and conclusion == "success"
                        else "MIRA approval: BLOCKED. "
                    ) + summary
            try:
                assert self.provider is not None
                await self.provider.finish_check_run(
                    pr_info,
                    run_id,
                    conclusion,
                    title=title,
                    summary=summary,
                    details=self._check_details(result),
                )
                check_finished = True
                if (
                    self.trace
                    and pr_info.platform == "github"
                    and result
                    and result.coverage_manifest
                ):
                    from mira.core.review_milestones import record_publication

                    await record_publication(
                        self.trace.writer.store,
                        result.coverage_manifest,
                        run_id,
                        conclusion,
                        checks_complete=self._coverage_ready(result)
                        and not result.verification_pending
                        and not (
                            result.failed_chunks
                            or result.security_failures
                            or result.dependency_failures
                        ),
                    )
            except Exception as exc:
                logger.warning("Failed to finish check run for %s: %s", pr_info.url, exc)

        if self.trace is None:
            return
        if self._defer_narrative and result is not None:
            self._technical_duration_ms = max(
                0, int((time.monotonic() - self.trace.started_monotonic) * 1000)
            )
        report_url = report_kind = None
        if pr_info.platform == "github":
            if self._published_walkthrough_id is not None:
                report_url = f"{pr_info.url}#issuecomment-{self._published_walkthrough_id}"
                report_kind = "walkthrough"
            elif check_finished:
                repo_url = pr_info.url.rsplit("/pull/", 1)[0]
                report_url = f"{repo_url}/runs/{run_id}"
                report_kind = "check"

        version_fields = {}
        v4 = self.trial_arm == "v4"
        shared = getattr(self.llm, "shared", None) or {}
        if v4 or (check_finished and shared.get("live_trial") in {"v1", "v2", "v3"}):
            manifest = (result.coverage_manifest or {}) if result else {}
            verified = bool(
                result and self._coverage_ready(result) and not result.verification_pending
            )
            version_fields = {
                "strategy_revision": V4_REVISION
                if v4
                else ("v6" if self.trial_arm == "v3" else "bounded"),
                "reviewed_base_sha": pr_info.base_sha,
                "reviewed_head_sha": pr_info.head_sha,
                "narrative_expected": self.config.review.walkthrough,
                "inline_narrative": bool(
                    result
                    and result.walkthrough
                    and result.walkthrough.summary
                    and self._published_walkthrough_id
                ),
                "recovered_batches": len(manifest.get("recoveries") or []),
            }
            if check_finished:
                version_fields["published_check_at"] = time.time()
            if v4:
                version_fields.update(
                    review_version="v4",
                    review_verified=verified,
                    audit_generation=self.audit_generation,
                )
            else:
                version_fields["trial_verified"] = verified

        self.trace.record_result(
            {
                "conclusion": "skipped"
                if status_key == "success" and result is not None and result.skipped_reason
                else status_key,
                "files_reviewed": result.reviewed_files if result is not None else None,
                "files_total": len(result.total_paths)
                if result is not None and result.total_paths
                else None,
                "findings_count": len(result.comments) if result is not None else None,
                **version_fields,
                "report_url": report_url,
                "report_kind": report_kind,
                **(
                    {"technical_duration_ms": self._technical_duration_ms}
                    if self._technical_duration_ms is not None
                    else {}
                ),
                **(
                    {"related_pending": result.coverage_manifest.get("related_pending", 0)}
                    if result is not None and result.coverage_manifest
                    else {}
                ),
                **(
                    {"coverage_manifest_id": result.coverage_manifest.get("id")}
                    if result is not None and result.coverage_manifest
                    else {}
                ),
            }
        )

    @staticmethod
    def _format_failure_notice(exc: BaseException) -> str:
        """Format a user-safe failure notice without model names or internal errors."""
        message = exc.safe_message if isinstance(exc, MiraError) else type(exc).__name__
        return (
            f"The code review failed to complete due to an unexpected error.\n\n"
            f"**Stage:** Code review\n"
            f"**Error type:** `{type(exc).__name__}`\n"
            f"**Message:** {message}"
        )

    def _format_chunk_failure_notice(self, failures: list[ChunkFailure]) -> str:
        """User-safe notice for a review where every chunk failed."""
        paths = sorted({path for failure in failures for path in failure.paths if path})
        shown = paths[:8]
        path_note = ", ".join(f"`{p}`" for p in shown)
        if len(paths) > len(shown):
            path_note += f" and {len(paths) - len(shown)} more"
        reasons = sorted({failure.reason for failure in failures if failure.reason})
        return (
            f"The code review could not complete for any reviewed chunk. "
            f"Other checks may still have returned findings.\n\n"
            f"**Stage:** Code review\n"
            f"**Failed chunks:** {len(failures)}\n"
            f"**Files:** {path_note or 'all selected files'}\n"
            f"**Reason:** {', '.join(reasons) or 'structured output failed'}\n\n"
            f"Comment `{self._mention()} review-rest` to retry the failed files."
        )

    async def _detect_overlaps_safe(
        self,
        pr_info: PRInfo,
        diff_text: str,
    ) -> list[OverlapFinding]:
        """Detect other open PRs stepping on this one. Best-effort; never raises.

        Also caches this PR's change fingerprint so later reviews of *other*
        PRs can compare against it without re-fetching its files. Runs in
        parallel with the main review (see review_pr).
        """
        if not self.config.review.overlap.enabled or self.dry_run:
            return []
        provider = self.provider
        if provider is None or not hasattr(provider, "list_open_prs"):
            return []
        try:
            from mira.core.overlap import compare_paths

            patch = parse_diff(diff_text)
            filtered = filter_files(patch.files, self.config.filter)
            current_paths = sorted({f.path for f in filtered})
            if not current_paths:
                return []

            return await compare_paths(
                provider, self.llm, self.config, pr_info, current_paths, self.bot_name
            )
        except Exception as exc:
            logger.warning("Overlap detection failed, continuing: %s", exc)
            return []

    async def cancel_background_tasks(self) -> None:
        import asyncio

        tasks = list(getattr(self, "_review_tasks", []))
        tasks.extend(
            task
            for task in (
                getattr(self, "_overlap_task", None),
                getattr(self, "_walkthrough_notify_task", None),
            )
            if task is not None
        )
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def save_coverage_continuation(self) -> None:
        if self._coverage_checkpoints is not None:
            await self._coverage_checkpoints.save_continuation()

    async def review_pr(self, pr_url: str, *, pr_info: PRInfo | None = None) -> ReviewResult:
        """Fetch PR metadata, publish a check run, and run the review pipeline."""
        if not self.provider:
            raise RuntimeError("A provider is required for PR review")

        if pr_info is None:
            pr_info = await self.provider.get_pr_info(pr_url)
        self._pr_info = pr_info
        if self.trial_arm == "v4" and not self.config.review.adaptive_audit:
            self.config = self.config.model_copy(
                update={"review": self.config.review.model_copy(update={"adaptive_audit": True})}
            )
        self._published_walkthrough_id = None
        self._has_public_review = False
        self._review_snapshot = None
        self._promotion = None
        self._prior_threads = []
        self._agentic_repo_tree = []
        self._agentic_source_fetcher = None
        self._progress_estimate = ""
        self._progress_comment = None
        self._deferred_walkthrough = None
        self._initial_product_summary = ""
        self._technical_check_recorded = False
        self._technical_duration_ms = None
        self._coverage_checkpoints: BatchCheckpoints | None = None
        self._defer_narrative = bool(
            # Older PRs and reviews admitted outside a live trial have no arm.
            # Delivery and evidence guarantees belong to every managed exact review.
            (self.config.review.adaptive_audit or self.config.review.exact_coverage)
            and pr_info.platform == "github"
            and pr_info.head_sha
            and self._installation_id
            and self.trace is not None
            and not self.dry_run
        )

        import asyncio

        self._check_run_id = (
            None if self.resume_after_capacity else await self._start_check(pr_info)
        )
        try:
            result = await self._review_pr(pr_info, run_id=self._check_run_id)
            if (
                self._version_delivery_guarded
                and self.config.review.exact_push_history
                and not (result.coverage_manifest or {}).get("id")
            ):
                raise RuntimeError("The exact review finished without a durable coverage manifest")
        except ReviewBatchHandoff:
            await self.cancel_background_tasks()
            if self._progress_comment:
                comment_id, marker = self._progress_comment
                await self._finalize_placeholder(
                    pr_info,
                    comment_id,
                    marker,
                    "This commit moved to the historical queue. Mira will resume from its saved batches.",
                )
            if self._check_run_id is not None:
                await self._finish_check(pr_info, self._check_run_id, "historical_handoff", None)
            raise
        except (asyncio.CancelledError, ReviewSnapshotChanged):
            if self.trace and self._progress_comment:
                # The review tracker still owns the PR while this attempt closes
                # the comment it started. Completed same-SHA reports were never bound.
                comment_id, marker = self._progress_comment
                await self._finalize_placeholder(
                    pr_info,
                    comment_id,
                    marker,
                    getattr(self.trace, "stall_reason", "")
                    or "This audit was cancelled or superseded.",
                    cancelled=True,
                )
            if not self._technical_check_recorded:
                await self._finish_check(pr_info, self._check_run_id, "cancelled", None)
            elif self.trace and self._check_run_id is not None:
                await asyncio.to_thread(
                    self.trace.writer.store.remember_finding_check_cancellation,
                    f"{pr_info.owner}/{pr_info.repo}",
                    self._check_run_id,
                )
            raise
        except Exception as exc:
            await self.cancel_background_tasks()
            if self.trace and self._progress_comment:
                comment_id, marker = self._progress_comment
                await self._finalize_placeholder(
                    pr_info, comment_id, marker, self._format_failure_notice(exc)
                )
            if not self._technical_check_recorded:
                await self._finish_check(pr_info, self._check_run_id, "failure", None)
            raise
        if not self._technical_check_recorded:
            status = self._check_status_key(pr_info, result) if self._can_publish() else "cancelled"
            await self._finish_check(pr_info, self._check_run_id, status, result)
        result.needs_publication_on_return |= bool(
            self._version_delivery_guarded
            and result.coverage_manifest
            and self._check_run_id is None
            and (
                self.resume_after_capacity
                or (self._published_walkthrough_id is None and not self._has_public_review)
            )
        )
        return result

    async def _review_pr(self, pr_info: PRInfo, *, run_id: int | None = None) -> ReviewResult:
        async with contextlib.AsyncExitStack() as delivery_locks:
            result = await self._run_pr(pr_info, run_id=run_id, delivery_locks=delivery_locks)
        return result

    async def _run_pr(
        self, pr_info: PRInfo, *, run_id: int | None, delivery_locks: contextlib.AsyncExitStack
    ) -> ReviewResult:
        """Core review pipeline: review the fetched PR and post results.

        Runs thread resolution and diff fetching in parallel to reduce latency.
        """
        import asyncio as _asyncio
        import time as _time

        _review_start = _time.monotonic()

        assert self.provider is not None

        # GitHub/GitLab providers normally supply head_sha. A unique run scope
        # is safer than falling back to the legacy cross-SHA marker if they do
        # not: it may duplicate a retry, but it can never rewrite old history.
        report_scope = pr_info.head_sha.strip().lower() or (
            f"pr-{pr_info.number}-run-{_time.time_ns()}"
        )
        marker_base_sha = pr_info.base_sha if self._defer_narrative else ""
        walkthrough_marker = audit_comment_marker(report_scope, marker_base_sha)

        if marker_base_sha:
            previous_reviewed_sha, current_sha_already_recorded = _load_review_lineage(
                pr_info, exact_pair=True
            )
        else:
            previous_reviewed_sha, current_sha_already_recorded = _load_review_lineage(pr_info)
        prior_delivery_exists = False
        prior = None
        if self._defer_narrative and self.trace is not None:
            prior_deliveries = await _asyncio.to_thread(
                self.trace.writer.store.review_report_summaries, [self.trace.job_id]
            )
            prior = prior_deliveries.get(self.trace.job_id)
            prior_delivery_exists = bool(
                prior
                and prior.get("base_sha") == pr_info.base_sha
                and prior.get("head_sha") == pr_info.head_sha
            )
            current_sha_already_recorded |= prior_delivery_exists
            self._has_public_review = bool(
                prior_delivery_exists and prior.get("publication") == "github"
            )
        if self.restore_private_report:
            # The private report is already durable. Give its exact, current pair
            # a GitHub destination while keeping its existing narrative.
            current_sha_already_recorded = False

        placeholder_id: int | None = None
        if not self.dry_run:
            try:
                placeholder_id = await self._post_placeholder_comment(
                    pr_info,
                    walkthrough_marker,
                    preserve_existing=current_sha_already_recorded,
                )
            except Exception as exc:
                logger.warning("Failed to post walkthrough placeholder: %s", exc)

        if self.trace and placeholder_id is not None and not current_sha_already_recorded:
            self._progress_comment = (placeholder_id, walkthrough_marker)

            async def publish_progress(body: str) -> None:
                if self.provider and self._can_publish():
                    await self.provider.update_comment(
                        pr_info,
                        placeholder_id,
                        self._progress_markdown(
                            pr_info, walkthrough_marker, self._progress_estimate + body
                        ),
                    )

            self.trace.bind_progress(publish_progress)

        frozen_threads: list[BotThreadRecord] | None = None

        async def _resolve_threads() -> tuple[
            int, int, list[UnresolvedThread], list[ThreadDecision]
        ]:
            nonlocal frozen_threads
            # Evolution verification is read-only and always runs when Mira can
            # publish. auto_resolve_conversations controls only the mutation.
            if not self.bot_name or not self._can_publish():
                return 0, 0, [], []
            try:
                assert self.provider is not None
                if self._defer_narrative:
                    frozen_threads = await self.provider.get_all_bot_threads(
                        pr_info,
                        self.bot_name,
                        **(
                            {"discussion": True}
                            if self._defer_narrative or self.trial_arm in {"v3", "v4"}
                            else {}
                        ),
                    )
                rejection_lookup = None
                if self._defer_narrative and self._review_snapshot is not None:
                    from mira.core.evidence_sources import FindingEvidenceReader
                    from mira.core.finding_context import missing_finding_context

                    reader = FindingEvidenceReader(
                        self.provider,
                        exclude_patterns=self.config.filter.exclude_patterns,
                        ignored_path=self._review_snapshot.ignored_reason,
                    )

                    async def lookup(finding, reason):
                        return await missing_finding_context(
                            reader, pr_info, pr_info.head_sha, finding, reason
                        )

                    rejection_lookup = lookup
                return await resolve_verified_threads(
                    self.provider,
                    self.llm,
                    pr_info,
                    self.bot_name,
                    self.dry_run,
                    allow_resolution=self.config.review.auto_resolve_conversations,
                    adaptive_audit=self.config.review.adaptive_audit or self._defer_narrative,
                    records=frozen_threads,
                    focused=self._defer_narrative,
                    rejection_lookup=rejection_lookup,
                )
            except Exception as exc:
                logger.warning("Thread resolution failed, continuing: %s", exc)
                return 0, 0, [], []

        async def _fetch_review_diff() -> str:
            fetch = getattr(self.provider, "get_review_snapshot", None)
            if (
                self.config.review.exact_coverage
                and pr_info.platform == "github"
                and callable(fetch)
            ):
                repository = f"{pr_info.owner}/{pr_info.repo}".casefold()
                defaults = self.config.review.coverage_defaults.get(repository)
                if self._handoff_requested is not None and self.trace:
                    from mira.ai.api import get_store
                    from mira.dashboard.api import _app_db

                    store = get_store(_app_db)
                    prefix = checkpoint_prefix(
                        self.trial_arm or "v1", pr_info, self._installation_id or 0
                    )
                    key = f"{prefix}defaults:{self.trace.job_id}:{self.audit_generation}"
                    saved = await _asyncio.to_thread(
                        store.get_review_checkpoint, key, job_id=self.trace.job_id
                    )
                    if saved is None:
                        await _asyncio.to_thread(
                            store.save_review_checkpoint,
                            key,
                            {"exclusions": defaults},
                            retain_for_job=self.trace.job_id,
                        )
                    else:
                        defaults = saved["exclusions"]
                kwargs = (
                    {"archive": True}
                    if self.config.review.adaptive_audit or self._defer_narrative
                    else {}
                )
                self._review_snapshot = await fetch(pr_info, fallback_exclusions=defaults, **kwargs)
                return self._review_snapshot.diff
            if self.trial_arm == "v4" or (
                self._version_delivery_guarded and self.config.review.exact_push_history
            ):
                raise RuntimeError("An immutable GitHub snapshot is required for exact coverage")
            return await self.provider.get_pr_diff(pr_info)

        diff_work = self._track_stage("ingestion", _fetch_review_diff())
        if self._snapshot_guard is not None or self._defer_narrative:
            # The GitHub pull diff endpoint follows the live branch. Check the
            # head again after fetching the diff, before any model or thread action.
            diff_text = await diff_work
            if self._snapshot_guard is not None and not await self._snapshot_guard():
                raise ReviewSnapshotChanged("The PR changed during ingestion")
            thread_result = await _resolve_threads()
        else:
            thread_result, diff_text = await _asyncio.gather(_resolve_threads(), diff_work)

        threads_checked, llm_resolved, unresolved_threads, thread_decisions = thread_result

        _lines_changed = sum(
            1
            for line in (
                diff_text.lines()
                if isinstance(diff_text, ArchivedPatch)
                else diff_text.splitlines()
            )
            if line.startswith(("+", "-"))
        )

        _walkthrough_result: list[WalkthroughResult | None] = [None]

        async def _on_walkthrough_ready(wt: WalkthroughResult | None) -> None:
            # Keep the generated walkthrough available for failure reporting,
            # but do not publish a transient full-format comment.  The same
            # placeholder is finalized once with the compact immutable report.
            if wt is not None:
                _walkthrough_result[0] = wt

        # Round 2+ raises the comment threshold so we converge instead of
        # dripping new findings on every push. review-rest is a continuation of
        # round 1 onto never-reviewed files, so it stays round 1 (full
        # thresholds, full diff) even though the first pass left threads behind.
        review_round = 1
        is_review_rest = getattr(self, "_review_only_paths", None) is not None
        resolved_thread_dicts: list[dict] = []
        all_bot_threads: list[BotThreadRecord] = []
        prior_inventory_available = False
        try:
            if self.bot_name and self.provider is not None and self._can_publish():
                all_bot_threads = (
                    frozen_threads
                    if frozen_threads is not None
                    else await self.provider.get_all_bot_threads(
                        pr_info,
                        self.bot_name,
                        **(
                            {"discussion": True}
                            if self._defer_narrative or self.trial_arm in {"v3", "v4"}
                            else {}
                        ),
                    )
                )
                prior_inventory_available = True
                self._prior_threads = all_bot_threads
                if all_bot_threads and not is_review_rest:
                    review_round = 2
                resolved_thread_dicts = [
                    {
                        "path": t.path,
                        "line": t.line,
                        "description": review_evidence.claim_title(t.body)[:180]
                        if self.trial_arm in {"v3", "v4"}
                        else short_thread_description(t.body),
                    }
                    for t in all_bot_threads
                    if t.is_resolved
                ]
        except Exception as exc:
            logger.warning("Failed to compute review round: %s", exc)

        if (
            self._defer_narrative
            and self.trace
            and self._review_snapshot
            and self.provider
            and self._can_publish()
            and promotion.is_release(pr_info)
        ):
            self._promotion = await promotion.prepare_promotion(
                self.trace.writer.store,
                self.provider,
                pr_info,
                self._review_snapshot,
                self._installation_id,
                self.bot_name or "miracodeai",
            )

        # Upstream round 2+ uses an incremental diff to avoid re-flagging
        # untouched files. Corporate assurance mode deliberately opts out: a
        # correction can induce a regression anywhere in the PR, so each SHA
        # must be revalidated against the full current PR diff. Overlap
        # detection always keeps the full diff in either mode.
        full_diff_text = diff_text
        if (
            review_round >= 2
            and pr_info.head_sha
            and not self.config.review.full_revalidation_on_synchronize
            and self._review_snapshot is None
        ):
            try:
                from mira.dashboard.api import _app_db

                last_sha = _app_db.get_last_reviewed_sha(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    platform=pr_info.platform,
                )
                if last_sha and last_sha != pr_info.head_sha:
                    incremental = await self.provider.get_compare_diff(
                        pr_info,
                        last_sha,
                        pr_info.head_sha,
                    )
                    if incremental.strip():
                        # A merge commit's compare diff includes everything the
                        # base branch brought in — not this PR's code. Review
                        # only the files the PR itself changes.
                        pr_paths = {f.path for f in parse_diff(full_diff_text).files}
                        restricted = _restrict_diff_to_paths(incremental, pr_paths)
                        if len(restricted) != len(incremental):
                            logger.info(
                                "Round %d: restricted incremental to PR files (%d -> %d chars)",
                                review_round,
                                len(incremental),
                                len(restricted),
                            )
                        incremental = restricted
                    if incremental.strip():
                        logger.info(
                            "Round %d incremental diff %s..%s on PR %s (was %d chars, now %d)",
                            review_round,
                            last_sha[:8],
                            pr_info.head_sha[:8],
                            pr_info.url,
                            len(diff_text),
                            len(incremental),
                        )
                        diff_text = incremental
                    else:
                        logger.info(
                            "Round %d: no new commits since %s on PR %s, skipping review",
                            review_round,
                            last_sha[:8],
                            pr_info.url,
                        )
                        diff_text = ""
            except Exception as exc:
                logger.warning(
                    "Incremental diff fetch failed, falling back to full diff: %s",
                    exc,
                )
        elif review_round >= 2 and self.config.review.full_revalidation_on_synchronize:
            logger.info(
                "Full PR revalidation enabled for round %d on %s; reviewing %d chars",
                review_round,
                pr_info.url,
                len(full_diff_text),
            )

        team_conventions = ""
        try:
            from mira.dashboard.api import _app_db

            repo_record = _app_db.get_repo(pr_info.owner, pr_info.repo)
            if repo_record and repo_record.conventions:
                team_conventions = repo_record.conventions
        except Exception:
            pass

        # Corporate deployments may add OpenCodeReview's deterministic file
        # plan and path-targeted rules before the LLM sees the diff.  OCR is a
        # best-effort preprocessor: a failure deliberately falls back to the
        # normal Mira path instead of dropping an advisory review.
        self._ocr_plan = None
        if self.config.review.ocr_delegation:
            try:
                from mira.ocr_delegation import OpenCodeReviewDelegation

                ocr = OpenCodeReviewDelegation(
                    self.config.review.ocr_command,
                    self.config.review.ocr_rule_path,
                    self.config.review.ocr_timeout_seconds,
                    self.config.review.ocr_max_rule_groups,
                )
                self._ocr_plan = await self._track_stage(
                    "ingestion", ocr.prepare(self.provider, pr_info)
                )
                if self._ocr_plan.status == "used":
                    selected_paths = set(self._ocr_plan.reviewed_paths)
                    if self._review_snapshot is None:
                        diff_text = _restrict_diff_to_paths(diff_text, selected_paths)
                    if self._ocr_plan.rules_context:
                        team_conventions = "\n\n".join(
                            part
                            for part in (team_conventions, self._ocr_plan.rules_context)
                            if part
                        )
                else:
                    logger.warning(
                        "OCR delegation degraded for %s: %s", pr_info.url, self._ocr_plan.error
                    )
            except Exception:
                logger.warning("OCR delegation setup failed; using native planner", exc_info=True)

        # Cross-PR overlap detection runs alongside the main review — it only
        # needs the diff + GitHub, not the review output. Skipped when the
        # review itself is skipped (empty incremental diff): findings only
        # surface in the walkthrough, which won't be posted.
        overlap_task = None
        # Managed deliveries compare PRs on the durable report queue. Never hold a
        # technical worker while a background call waits for an inference slot.
        queued_overlap = bool(
            self._defer_narrative
            and self.config.review.walkthrough
            and self.config.review.overlap.enabled
            and self._can_publish()
        )
        if diff_text and self._can_publish() and not queued_overlap:
            overlap_task = _asyncio.create_task(self._detect_overlaps_safe(pr_info, full_diff_text))
            self._overlap_task = overlap_task

        try:
            result = await self._review_diff_internal(
                diff_text,
                pr_title=pr_info.title,
                pr_description=pr_info.description,
                existing_comments=unresolved_threads or None,
                on_walkthrough_ready=_on_walkthrough_ready,
                review_round=review_round,
                resolved_threads=resolved_thread_dicts or None,
                team_conventions=team_conventions,
            )
            if self._ocr_plan is not None:
                result.audit.append(
                    {
                        "ocr_status": self._ocr_plan.status,
                        "ocr_version": self._ocr_plan.version,
                        "ocr_duration_ms": self._ocr_plan.duration_ms,
                        "ocr_error": self._ocr_plan.error,
                        "ocr_selected_paths": self._ocr_plan.reviewed_paths,
                        "ocr_excluded_paths": self._ocr_plan.excluded_paths,
                        "ocr_rule_groups": len(self._ocr_plan.rule_groups),
                    }
                )
        except BaseException as exc:
            if isinstance(exc, _asyncio.CancelledError):
                await self.cancel_background_tasks()
                raise
            if overlap_task is not None:
                overlap_task.cancel()

            # Await the in-progress walkthrough notification BEFORE updating the
            # comment. If the walkthrough LLM call resolved but the callback
            # hasn't run yet, this lets it post the in-progress content and
            # store the result so we can re-render it below. If it fails or
            # times out, we suppress and fall back to the bare failure notice.
            notify_task = getattr(self, "_walkthrough_notify_task", None)
            if notify_task is not None:
                with contextlib.suppress(Exception):
                    await notify_task
                self._walkthrough_notify_task = None

            # Update placeholder so the user knows the review failed.
            # If the walkthrough already landed, re-render it without the
            # in-progress banner and append the failure notice — preserves
            # walkthrough content while removing the stuck "in progress" state.
            if (
                self.trace is None
                and placeholder_id is not None
                and not current_sha_already_recorded
                and self._can_publish()
            ):
                try:
                    wt = _walkthrough_result[0]
                    if wt is not None:
                        failure_body = wt.to_markdown(
                            bot_name=self.bot_name or "miracodeai",
                            in_progress=False,
                            failure_notice=self._format_failure_notice(exc),
                            marker=walkthrough_marker,
                        )
                    else:
                        failure_body = (
                            f"{walkthrough_marker}\n"
                            "## Mira PR Walkthrough\n\n"
                            "---\n\n"
                            "<details>\n"
                            "<summary><b>❌ Review failed</b> — click for details</summary>\n\n"
                            f"{self._format_failure_notice(exc)}\n\n"
                            "</details>\n"
                        )
                    await self.provider.update_comment(pr_info, placeholder_id, failure_body)
                except Exception as comment_exc:
                    logger.warning(
                        "Failed to update placeholder on review failure: %s", comment_exc
                    )

            raise

        # The final walkthrough must land after the in-progress one, or it gets
        # overwritten on fast PRs and stays stuck on "in progress".
        notify_task = getattr(self, "_walkthrough_notify_task", None)
        if notify_task is not None:
            with contextlib.suppress(Exception):
                await notify_task

        # Inline comments must anchor to lines in the PR's diff vs base, or
        # GitHub 422s them at posting time and the key-issues table ends up
        # naming findings with no inline attached. Drop them here and re-sync.
        unanchorable: list[ReviewComment] = []
        if result.comments:
            kept, unanchorable = _drop_unanchorable_comments(
                result.comments, _diff_line_map(full_diff_text)
            )
            if unanchorable:
                logger.info(
                    "Dropped %d comment(s) outside the PR diff: %s",
                    len(unanchorable),
                    ", ".join(f"{c.path}:{c.line}" for c in unanchorable),
                )
                result.comments = kept
                if result.key_issues:
                    result.key_issues = _drop_orphan_key_issues(result.key_issues, kept)

        if self.trace:
            await self.trace.stop_progress()

        unverified = (
            result.unverified_findings if self.config.review.show_unverified_findings else []
        )
        failure_notice = (
            self._format_chunk_failure_notice(result.failed_chunks)
            if result.all_chunks_failed
            else ""
        )
        compact_walkthrough = result.walkthrough
        if self._deferred_walkthrough is not None:
            compact_walkthrough = WalkthroughResult(
                summary="Technical review finished. Coverage and findings are available below."
            )
        if compact_walkthrough is None and (
            result.failed_chunks or result.security_failures or result.coverage_manifest
        ):
            compact_walkthrough = WalkthroughResult(summary="Walkthrough was not generated.")
        if result.walkthrough:
            _clamp_confidence_to_findings(
                result.walkthrough,
                result.comments,
                len(unverified),
                failed_chunks=len(result.failed_chunks),
                total_chunks=result.total_chunks,
                security_failed=bool(result.security_failures),
                mention=self._mention(),
            )
        elif (
            compact_walkthrough is None
            and placeholder_id is not None
            and not current_sha_already_recorded
        ):
            await self._finalize_placeholder(
                pr_info,
                placeholder_id,
                walkthrough_marker,
                result.skipped_reason or "Walkthrough was not generated.",
            )

        previously_resolved = {thread.thread_id for thread in all_bot_threads if thread.is_resolved}
        decided_ids = {decision.thread_id for decision in thread_decisions}
        unverifiable_threads: list[ThreadDecision] = []
        historical_resolved_threads: list[ThreadDecision] = []
        for thread in all_bot_threads:
            if thread.thread_id in decided_ids:
                continue
            if thread.is_resolved:
                status = "resolved_before_audit"
                reason = "The conversation was closed before this audit. Current findings are verified separately."
                group = historical_resolved_threads
            else:
                status = "unverifiable"
                reason = "Automatic verification did not complete for this finding."
                group = unverifiable_threads
            group.append(
                ThreadDecision(
                    thread.thread_id,
                    thread.path,
                    thread.line,
                    thread.body,
                    fixed=False,
                    status=status,
                    evidence=reason,
                )
            )

        technical_verdict = None
        public_result = result
        if self.resume_after_capacity and not (
            result.failed_chunks or result.security_failures or result.dependency_failures
        ):
            # Incompatible fallback routes can pass a capacity probe. Only
            # open another GitHub check if the missing coverage actually ran.
            self._check_run_id = run_id = await self._start_check(pr_info)
        if result.coverage_manifest and not self.dry_run:
            from mira.core.coverage_report import build_coverage_manifest, save_coverage_manifest

            manifest = build_coverage_manifest(
                pr_info,
                result.coverage_manifest,
                job_id=self.trace.job_id if self.trace else self.review_job_id or None,
            )
            prior_findings = [
                *thread_decisions,
                *unverifiable_threads,
                *historical_resolved_threads,
            ]
            manifest["finding_verification"] = {
                **(manifest["finding_verification"] or {}),
                "prior_findings": prior_finding_records(prior_findings, previously_resolved),
            }
            if unanchorable:
                mark_unanchorable_verdicts(manifest["finding_verification"], unanchorable)
            if self._defer_narrative and not prior_inventory_available:
                manifest["finding_verification"]["prior_inventory"] = "unavailable"
            if self._defer_narrative and (
                not prior_inventory_available
                or any(
                    t.status == "unverifiable" and t.thread_id not in previously_resolved
                    for t in prior_findings
                )
            ):
                result.verification_pending = manifest["verification_pending"] = True
            records = {}
            if self._promotion:
                manifest["audit_generation"] = self.audit_generation
                manifest["promotion_review"] = {
                    **self._promotion.summary,
                    "history_digest": self._promotion.digest(),
                }
            if result.verification_candidates:
                from mira.core.finding_work import queue_records

                records = queue_records(result.verification_candidates)
                evidence = self._promotion or promotion.Promotion({"conflicts": []})
                promotion.relate_findings(evidence, pr_info, records, self._prior_threads)
                if evidence.summary["conflicts"]:
                    manifest["promotion_review"] = {
                        **(manifest.get("promotion_review") or {}),
                        **evidence.summary,
                    }
                manifest["finding_queue"] = {
                    "counts": {
                        "queued": len(records),
                        "running": 0,
                        "confirmed": 0,
                        "rejected": 0,
                        "inconclusive": 0,
                    }
                }
            technical_verdict = assess_technical_review(
                manifest,
                comments=result.comments,
                prior=prior_findings,
                previously_resolved=previously_resolved,
                held=result.unverified_findings,
                failed_chunks=len(result.failed_chunks),
                total_chunks=result.total_chunks,
                security_failed=bool(result.security_failures),
                dependency_failed=bool(result.dependency_failures),
                failure_notice=failure_notice,
                walkthrough_confidence=compact_walkthrough.confidence_score
                if compact_walkthrough
                else None,
            )
            manifest["technical_verdict"] = technical_verdict.record()
            manifest["findings"] = [
                {
                    "path": c.path,
                    "line": c.line,
                    "severity": c.severity.name.lower(),
                    "title": c.title,
                    "body": c.body,
                    "source_pass": c.source_pass,
                }
                for c in technical_verdict.new_findings(result.comments)
            ]
            if result.verification_candidates:
                from mira.core.finding_work import finding_context

                assert self._review_snapshot is not None and self.trace is not None
                prior_pending = not prior_inventory_available or any(
                    t.status == "unverifiable" and t.thread_id not in previously_resolved
                    for t in prior_findings
                )
                context = await finding_context(
                    pr_info,
                    manifest,
                    self.config,
                    installation_id=self._installation_id,
                    exclusions=self._review_snapshot.exclusions,
                    trial_arm=self.trial_arm,
                    bot_name=self.bot_name or "miracodeai",
                    baseline={
                        "failed_chunks": len(result.failed_chunks),
                        "total_chunks": result.total_chunks,
                        "security_failed": bool(result.security_failures),
                        "dependency_failed": bool(result.dependency_failures),
                        "prior_verification_pending": prior_pending,
                        "failure_notice": failure_notice,
                        "walkthrough_confidence": asdict(compact_walkthrough.confidence_score)
                        if compact_walkthrough and compact_walkthrough.confidence_score
                        else None,
                    },
                )
                context["force_full_review"] = not self._reuse_previous_heads
                context["initial_comment_id"] = (
                    placeholder_id if type(placeholder_id) is int else None
                )
                context["initial_check_run_id"] = run_id if type(run_id) is int else None
                result.coverage_manifest = await save_coverage_manifest(
                    manifest, trace=self.trace, candidates=records, verification_context=context
                )
                self.trace.record_result(
                    {
                        **(self.trace.result or {}),
                        "coverage_manifest_id": manifest["id"],
                        "conclusion": "incomplete",
                    }
                )
            else:
                result.coverage_manifest = await save_coverage_manifest(manifest, trace=self.trace)
            public_result = technical_verdict.public_review(result)

        if (
            self.config.review.pr_summary != "disable"
            and not self.dry_run
            and public_result.pr_summary_block
            and self._can_publish()
        ):
            try:
                block = (
                    f"{PR_SUMMARY_START}\n## Summary by Mira\n\n"
                    f"{public_result.pr_summary_block}\n{PR_SUMMARY_END}"
                )
                current_body = await self.provider.get_pr_description(pr_info)
                new_body = compose_pr_description(
                    current_body, block, self.config.review.pr_summary
                )
                await self.provider.update_pr_description(pr_info, new_body)
            except Exception as exc:
                logger.warning("Failed to update PR description summary: %s", exc)

        logger.info(
            "Thread resolution for PR %s: checked %d, resolved %d",
            pr_info.url,
            threads_checked,
            llm_resolved,
        )

        if (
            self._defer_narrative
            and self._snapshot_guard is not None
            and not await self._snapshot_guard()
        ):
            raise ReviewSnapshotChanged("The PR changed before technical publication")

        posted_comment_ids: list[int] = []
        if result.comments:
            if self.dry_run:
                logger.info(
                    "Dry run: would post %d comment(s) on PR %s",
                    len(result.comments),
                    pr_info.url,
                )
            elif self._can_publish():
                posted_comment_ids = (
                    await self.provider.post_review(pr_info, public_result, bot_name=self.bot_name)
                    or []
                )
                if any(
                    type(comment_id) is int and comment_id > 0 for comment_id in posted_comment_ids
                ):
                    self._has_public_review = True
        elif result.failed_chunks:
            logger.warning(
                "Review incomplete for PR %s: %d of %d chunk(s) failed; "
                "no code suggestions were produced",
                pr_info.url,
                len(result.failed_chunks),
                result.total_chunks,
            )
        else:
            logger.info("No code suggestions for PR %s", pr_info.url)

        result.thread_decisions = thread_decisions

        replacing_release = bool(
            self._promotion and self.audit_generation > 0 and self._can_publish()
        )
        if self._defer_narrative:
            if (result.verification_candidates or replacing_release) and self.trace:
                from mira.core.finding_delivery import audit_comment_lock

                verification_store = self.trace.writer.store
                await delivery_locks.enter_async_context(
                    verification_store.session_lock(
                        f"finding-publication:{self.trace.job_id}:{pr_info.base_sha}:{pr_info.head_sha}"
                    )
                )
                if type(placeholder_id) is int:
                    await delivery_locks.enter_async_context(
                        verification_store.session_lock(audit_comment_lock(pr_info, placeholder_id))
                    )
            status = self._check_status_key(pr_info, result)
            # A check already opened by this attempt belongs to this immutable
            # SHA, even when a synchronize event archived it during analysis.
            check_allowed = (
                not self._version_delivery_guarded
                or self._can_publish()
                or self._historical_delivery_allowed()
            )
            await self._finish_check(pr_info, run_id if check_allowed else None, status, result)
            self._technical_check_recorded = True

        overlaps: list[OverlapFinding] = []
        if overlap_task is not None:
            with contextlib.suppress(Exception):
                overlaps = await overlap_task

        narrative_flows: list[dict] = []
        narrative_url = ""
        product_summary = (
            ""
            if technical_verdict and technical_verdict.public_titles
            else self._initial_product_summary
        )
        if self._deferred_walkthrough is not None and self.trace is not None:
            from mira.core.report_delivery import narrative_report_url, plan_narrative_flows

            narrative_flows = plan_narrative_flows(
                (result.coverage_manifest or {}).get("groups", []), result.reviewed_paths
            )
            narrative_url = narrative_report_url(self.trace.job_id)

        # A successful scoped re-audit may repair a terminal, incomplete report
        # in place. Keep the old text until the replacement has been verified.
        repair_report = bool(
            self.trial_arm in {"v3", "v4"}
            and not self.restore_private_report
            and prior_delivery_exists
            and prior
            and prior.get("status") in {"partial", "failed"}
            and placeholder_id is not None
            and self._can_publish()
            and self._deferred_walkthrough
            and self.trace
            and self.trace.result
            and (
                self.trace.result.get(
                    "review_verified" if self.trial_arm == "v4" else "trial_verified"
                )
                # Candidate verification still owns approval. A complete diff
                # can already repair a failed explanation on the same comment.
                or (
                    self.trial_arm == "v4"
                    and result.verification_candidates
                    and self._coverage_ready(result)
                )
            )
        )
        recovered_coverage = bool(
            self._version_delivery_guarded
            and self.trace
            and self.trace.attempt > 1
            and result.coverage_manifest
            and result.coverage_manifest.get("complete")
            and not (result.failed_chunks or result.security_failures or result.dependency_failures)
        )
        replace_finding_report = bool(
            (result.verification_candidates or recovered_coverage or replacing_release)
            and current_sha_already_recorded
            and placeholder_id
            and (self._can_publish() or self._historical_delivery_allowed())
        )
        if repair_report:
            current_sha_already_recorded = prior_delivery_exists = False

        # Finalize one high-signal report per SHA. Inline findings stay native
        # GitHub/GitLab comments; evolution and impact are compact sections in
        # this same immutable audit comment instead of two diff-like companions.
        finalize_history = (
            self._defer_narrative
            and bool(marker_base_sha)
            and self._historical_delivery_allowed()
            and not prior_delivery_exists
        )
        if (
            not self.dry_run
            and compact_walkthrough is not None
            and (
                replace_finding_report
                or finalize_history
                or (self._can_publish() and not current_sha_already_recorded)
            )
        ):
            blast_radius_paths: list[str] = []
            impact_store = None
            try:
                changed_paths = [file.path for file in parse_diff(full_diff_text).files]
                impact_store = IndexStore.open(
                    pr_info.owner, pr_info.repo, platform=pr_info.platform
                )
                blast_radius_paths = [
                    entry.path for entry in impact_store.get_blast_radius(changed_paths)
                ]
            except Exception as exc:
                logger.debug("Static impact blast radius unavailable: %s", exc)
            finally:
                if impact_store is not None:
                    impact_store.close()
            try:
                impact = analyze_pr_impact(
                    full_diff_text,
                    head_sha=report_scope,
                    walkthrough=compact_walkthrough,
                    blast_radius_paths=blast_radius_paths,
                    web_base_urls=self.config.review.web_base_urls,
                    registered_page_paths=await self._registered_review_pages(pr_info),
                )
                provider_chains = (self.llm, self.indexing_llm, self.security_llm)
                fallback_used = any(
                    getattr(candidate, "last_provider", "primary") == "fallback"
                    for candidate in provider_chains
                )
                provider_used = (
                    self.config.llm.fallback_provider if fallback_used else self.config.llm.provider
                ) or "unknown"
                from mira.ai.runtime import FlowProvider

                if isinstance(self.llm, FlowProvider):
                    fallback_used = self.llm.fallback_attempted
                    provider_used = self.llm.shared.get("last_success_provider", "unknown")
                markdown = build_compact_audit_report(
                    ci_status=await read_ci(self.provider, pr_info)
                    if report_scope == pr_info.head_sha
                    else None,
                    head_sha=report_scope,
                    previous_sha=previous_reviewed_sha,
                    walkthrough=compact_walkthrough,
                    impact=impact,
                    product_summary=product_summary,
                    decisions=thread_decisions,
                    new_findings=result.comments,
                    unverifiable_threads=unverifiable_threads,
                    historical_resolved_threads=historical_resolved_threads,
                    reviewed_files=result.reviewed_files,
                    total_comments=len(result.comments),
                    existing_issues=len(unresolved_threads),
                    skipped_paths=result.skipped_paths or None,
                    total_paths=result.total_paths or None,
                    provider_used=provider_used,
                    fallback_used=fallback_used,
                    full_pr_revalidation=self.config.review.full_revalidation_on_synchronize,
                    index_was_empty=getattr(self, "_index_was_empty", False),
                    bot_name=self._mention()[1:],
                    overlaps=overlaps or None,
                    failed_paths=result.failed_paths,
                    failed_chunks=len(result.failed_chunks),
                    total_chunks=result.total_chunks,
                    security_failed=bool(result.security_failures),
                    dependency_failed=bool(result.dependency_failures),
                    failure_notice=failure_notice,
                    unverified_findings=unverified,
                    audit_progress=self.trace.markdown(final=True) if self.trace else "",
                    coverage_manifest=result.coverage_manifest,
                    pending_narrative_diagram=(
                        self.config.review.walkthrough_sequence_diagram
                        if self._deferred_walkthrough is not None
                        else None
                    ),
                    narrative_flows=narrative_flows,
                    narrative_url=narrative_url,
                    marker_base_sha=marker_base_sha,
                    technical_verdict=technical_verdict,
                )
                comment_id = placeholder_id
                if comment_id is None and (self._can_publish() or finalize_history):
                    comment_id = await self.provider.find_bot_comment(pr_info, walkthrough_marker)
                if replace_finding_report and isinstance(comment_id, int):
                    from mira.core.finding_work import preserve_verified_narrative, rebind_narrative

                    updated = await self.provider.edit_audit_comment(
                        pr_info,
                        comment_id,
                        lambda old: (
                            preserve_verified_narrative(
                                old, markdown, report_scope, marker_base_sha
                            )
                            if self._can_publish() or self._historical_delivery_allowed()
                            else None
                        ),
                        expected_author=self.bot_name or "miracodeai",
                    )
                    if not updated:
                        raise RuntimeError("Could not replace the original audit on this revision")
                    self._published_walkthrough_id = comment_id
                    assert self.trace and result.coverage_manifest
                    await _asyncio.to_thread(
                        rebind_narrative,
                        self.trace.writer.store,
                        self.trace.job_id,
                        pr_info,
                        comment_id,
                        result.coverage_manifest["id"],
                    )
                elif self._can_publish() and not current_sha_already_recorded:
                    if comment_id is not None:
                        await self.provider.update_comment(pr_info, comment_id, markdown)
                        self._published_walkthrough_id = comment_id
                    else:
                        posted_id = await self.provider.post_comment(pr_info, markdown)
                        if isinstance(posted_id, int):
                            self._published_walkthrough_id = posted_id
                elif isinstance(comment_id, int) and await self._finalize_historical_comment(
                    pr_info, comment_id, walkthrough_marker, markdown
                ):
                    self._published_walkthrough_id = comment_id
            except Exception as exc:
                logger.warning("Failed to publish compact audit report: %s", exc)
                if replace_finding_report:
                    raise
                if placeholder_id is not None:
                    await self._finalize_placeholder(
                        pr_info,
                        placeholder_id,
                        walkthrough_marker,
                        failure_notice
                        or "The walkthrough could not be posted. "
                        "Any findings are posted as review comments.",
                    )

        if self._defer_narrative:
            if (
                self.restore_private_report
                and prior_delivery_exists
                and prior
                and prior.get("publication") == "dashboard"
            ):
                from mira.core.finding_work import rebind_narrative

                comment_id = self._published_walkthrough_id
                if comment_id is not None:
                    # The comment was published under the live guard. A later push
                    # may archive it, but this destination still belongs to its pair.
                    assert self.trace and result.coverage_manifest
                    if not await _asyncio.to_thread(
                        rebind_narrative,
                        self.trace.writer.store,
                        self.trace.job_id,
                        pr_info,
                        comment_id,
                        result.coverage_manifest["id"],
                        private_installation=self._installation_id,
                    ):
                        raise RuntimeError(
                            "Could not bind the private narrative to its public audit"
                        )
                elif self._can_publish():
                    raise RuntimeError("The private narrative has no public audit comment")
                else:
                    result.needs_publication_on_return = True
            if result.verification_candidates and self.trace is not None:
                # Both outputs belong to this immutable pair. Register only after
                # the initial check and comment have finished writing their headers.
                assert result.coverage_manifest is not None
                comment_id = self._published_walkthrough_id
                if replace_finding_report and comment_id is None:
                    # Retry the parent before transferring ownership to a mismatched header.
                    raise RuntimeError("Re-audit report could not adopt the original comment")
                comment_id = comment_id or placeholder_id
                await _asyncio.to_thread(
                    self.trace.writer.store.attach_finding_delivery,
                    result.coverage_manifest["id"],
                    comment_id=comment_id if isinstance(comment_id, int) else None,
                    check_run_id=run_id if check_allowed else None,
                )
                await delivery_locks.aclose()
            elif (
                replacing_release
                and self.trace
                and result.coverage_manifest
                and self._can_publish()
            ):
                if replace_finding_report and self._published_walkthrough_id is None:
                    raise RuntimeError("A clean promotion could not adopt the original comment")
                if self._published_walkthrough_id is not None:
                    # A clean replacement has no queue of its own to transfer
                    # publication ownership. Keep all old receipts for audit.
                    current = result.coverage_manifest
                    await _asyncio.to_thread(
                        self.trace.writer.store.execute,
                        "UPDATE ai_finding_groups SET attached=0,superseded_by=?,publishing_generation=0,"
                        "publication_lease_until=0 WHERE job_id=? AND repository=? AND pr_number=? "
                        "AND base_sha=? AND head_sha=? AND superseded_by='' AND created_at<? "
                        "AND finished_count=candidate_count",
                        (
                            current["id"],
                            self.trace.job_id,
                            current["repository"],
                            pr_info.number,
                            pr_info.base_sha,
                            pr_info.head_sha,
                            current["created_at"],
                        ),
                    )
                await delivery_locks.aclose()
            self._progress_comment = None
            if self._published_walkthrough_id is not None and self.trace and self.trace.result:
                self.trace.record_result(
                    {
                        **self.trace.result,
                        "report_url": f"{pr_info.url}#issuecomment-{self._published_walkthrough_id}",
                        "report_kind": "walkthrough",
                    }
                )
            if (
                self._deferred_walkthrough is not None
                and not prior_delivery_exists
                and (
                    (self._can_publish() and not current_sha_already_recorded)
                    or self._private_delivery_allowed()
                )
            ):
                from mira.core.review_reports import (
                    narrative_status_lines,
                    replace_narrative_section,
                )

                archive = self._review_snapshot.diff if self._review_snapshot else None
                assert self.trace is not None
                try:
                    if (
                        self.trial_arm in {"v3", "v4"}
                        and technical_verdict
                        and technical_verdict.public_titles
                    ):
                        from mira.core.report_delivery import compact_messages

                        # The narrative worker can still read the exact PR patch.
                        # Specialist notes may paraphrase a non-public consumer.
                        messages = compact_messages(
                            pr_info.title, [], self.config.review.walkthrough_sequence_diagram
                        )
                    else:
                        messages = self._deferred_walkthrough()
                    await _asyncio.to_thread(
                        self.trace.writer.store.enqueue_review_report,
                        self.trace.job_id,
                        {
                            "pr": {
                                "title": report_context_text(pr_info.title, 300),
                                "description": "",
                                "base_branch": pr_info.base_branch,
                                "head_branch": pr_info.head_branch,
                                "url": pr_info.url,
                                "number": pr_info.number,
                                "owner": pr_info.owner,
                                "repo": pr_info.repo,
                                "head_sha": pr_info.head_sha,
                                "base_sha": pr_info.base_sha,
                            },
                            "installation_id": self._installation_id,
                            "comment_id": self._published_walkthrough_id,
                            "bot_name": self.bot_name or "miracodeai",
                            "marker_base_sha": marker_base_sha,
                            "coverage_manifest_id": (result.coverage_manifest or {}).get("id"),
                            "trial_arm": "" if self.trial_arm == "v4" else self.trial_arm,
                            **({"review_version": "v4"} if self.trial_arm == "v4" else {}),
                            **(
                                {"repair_attempt": prior["attempts"]}
                                if repair_report and prior
                                else {}
                            ),
                            "technical_counts": {
                                "files": result.reviewed_files,
                                "findings": len(result.comments),
                                "failed_batches": len(result.failed_chunks),
                            },
                            "flows": narrative_flows,
                            "product_format": 1,
                            **(
                                {"initial_product_summary": product_summary}
                                if product_summary
                                else {}
                            ),
                            **(
                                {
                                    "overlap_paths": sorted(set(result.reviewed_paths)),
                                    "overlap_config": self.config.review.overlap.model_dump(),
                                    "overlap_status": "pending",
                                }
                                if queued_overlap
                                and self._can_publish()
                                and self._published_walkthrough_id
                                and result.reviewed_paths
                                else {}
                            ),
                            "patch_archive": str(archive.path)
                            if isinstance(archive, ArchivedPatch)
                            else "",
                            "technical_duration_ms": self._technical_duration_ms,
                            "diagram_requested": self.config.review.walkthrough_sequence_diagram,
                            "compact_report": self.trial_arm in {"v3", "v4"}
                            and self._review_snapshot is not None,
                            "messages": messages,
                            "summary_status": "pending",
                            "diagram_status": "pending"
                            if self.config.review.walkthrough_sequence_diagram
                            else "disabled",
                        },
                    )
                except Exception as exc:
                    logger.warning("Unable to schedule audit report: %s", type(exc).__name__)
                    edit = getattr(self.provider, "edit_audit_comment", None)
                    if edit is not None and self._published_walkthrough_id is not None:
                        with contextlib.suppress(Exception):
                            await edit(
                                pr_info,
                                self._published_walkthrough_id,
                                lambda body: (
                                    replace_narrative_section(
                                        body,
                                        pr_info.head_sha,
                                        narrative_status_lines(
                                            "",
                                            None,
                                            diagram_requested=self.config.review.walkthrough_sequence_diagram,
                                            retrying=False,
                                            failed=True,
                                            product_summary=product_summary,
                                            flows=narrative_flows,
                                            report_url=narrative_url,
                                        ),
                                        base_sha=marker_base_sha,
                                    )
                                    if self._can_publish() or self._historical_delivery_allowed()
                                    else None
                                ),
                                expected_author=self.bot_name or "miracodeai",
                            )

        pinned_progress = (
            self._version_delivery_guarded
            and self.review_job_id
            and self.config.review.exact_push_history
        )
        if pinned_progress and self._can_publish():
            from mira.dashboard.api import _app_db
            from mira.dashboard.db import PRReviewProgress

            failed = set(result.failed_paths)
            reviewed = set(result.reviewed_paths) - failed
            skipped = (set(result.skipped_paths) | failed) - reviewed
            _app_db.save_current_review_progress(
                self.review_job_id,
                pr_info.base_sha,
                pr_info.head_sha,
                PRReviewProgress(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    result.total_paths or sorted(reviewed | skipped),
                    sorted(reviewed),
                    sorted(skipped),
                    1,
                ),
                platform=pr_info.platform,
            )
        try:
            import json as _json

            from mira.models import Severity

            store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
            blocker_count = sum(1 for c in result.comments if c.severity == Severity.BLOCKER)
            warning_count = sum(1 for c in result.comments if c.severity == Severity.WARNING)
            suggestion_count = sum(
                1 for c in result.comments if c.severity in (Severity.SUGGESTION, Severity.NITPICK)
            )
            categories = ",".join(sorted({c.category for c in result.comments if c.category}))
            duration = int((_time.monotonic() - _review_start) * 1000)
            reviewed_paths_json = _json.dumps(result.reviewed_paths or [])
            review_event = store.record_review(
                pr_number=pr_info.number,
                pr_title=pr_info.title,
                pr_url=pr_info.url,
                comments_posted=len(result.comments),
                blockers=blocker_count,
                warnings=warning_count,
                suggestions=suggestion_count,
                files_reviewed=result.reviewed_files,
                lines_changed=_lines_changed,
                tokens_used=result.token_usage.get("total_tokens", 0),
                duration_ms=duration,
                categories=categories,
                author=pr_info.author,
                author_avatar_url=pr_info.author_avatar_url,
                reviewed_paths=reviewed_paths_json,
                base_sha=pr_info.base_sha,
                head_sha=pr_info.head_sha,
                previous_head_sha=previous_reviewed_sha,
            )
            # Persist each comment Mira posted so the dashboard can show the
            # actual review conversation, not just aggregate counts.
            store.add_review_comments(
                review_event.id,
                pr_info.number,
                pr_info.url,
                [
                    {
                        "path": c.path,
                        "line": c.line,
                        "severity": c.severity.value
                        if hasattr(c.severity, "value")
                        else str(c.severity),
                        "category": c.category,
                        "title": c.title,
                        "body": c.body,
                        "github_comment_id": posted_comment_ids[i]
                        if i < len(posted_comment_ids)
                        else 0,
                    }
                    for i, c in enumerate(result.comments)
                ],
            )
            try:
                from mira.analysis.feedback import synthesize_rules

                synthesize_rules(store)
            except Exception as synth_err:
                logger.debug("Feedback synthesis failed: %s", synth_err)
            store.close()

            if pinned_progress or not self._can_publish():
                return (
                    result  # Historical findings belong to their own SHA, never the live PR cursor.
                )

            # Merge with any prior progress for this PR so @miracodeai review-rest
            # can target only the still-unreviewed paths.
            try:
                from mira.dashboard.api import _app_db
                from mira.dashboard.db import PRReviewProgress

                prior = _app_db.get_pr_review_progress(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    platform=pr_info.platform,
                )
                if self.trial_arm in {"v3", "v4"} and self._review_snapshot is not None:
                    prior = None  # Exact coverage for this SHA supersedes all PR-level progress.
                prior_reviewed = set(prior.reviewed_paths) if prior else set()
                prior_skipped = set(prior.skipped_paths) if prior else set()
                failed_paths = set(result.failed_paths)
                new_reviewed = (prior_reviewed | set(result.reviewed_paths)) - failed_paths
                # Failed paths are retryable exactly like size-skipped paths.
                new_skipped = (
                    prior_skipped | set(result.skipped_paths) | failed_paths
                ) - new_reviewed
                _app_db.upsert_pr_review_progress(
                    PRReviewProgress(
                        owner=pr_info.owner,
                        repo=pr_info.repo,
                        pr_number=pr_info.number,
                        total_paths=result.total_paths or list(new_reviewed | new_skipped),
                        reviewed_paths=sorted(new_reviewed),
                        skipped_paths=sorted(new_skipped),
                        chunk_index=(prior.chunk_index + 1) if prior else 1,
                    ),
                    platform=pr_info.platform,
                )
            except Exception as progress_err:
                logger.debug("Failed to persist review progress: %s", progress_err)
        except Exception as exc:
            logger.debug("Failed to record review event: %s", exc)

        # Anchor the SHA even on zero-finding rounds; without it round 2 has
        # nothing to compare against and falls back to a full review.
        if pr_info.head_sha and not pinned_progress and self._can_publish():
            try:
                from mira.dashboard.api import _app_db

                _app_db.set_last_reviewed_sha(
                    pr_info.owner,
                    pr_info.repo,
                    pr_info.number,
                    pr_info.head_sha,
                    platform=pr_info.platform,
                )
            except Exception as exc:
                logger.debug("Failed to record last reviewed SHA: %s", exc)

        return result

    async def review_diff(self, diff_text: str) -> ReviewResult:
        """Review a diff from stdin — no provider needed."""
        return await self._review_diff_internal(diff_text)

    async def _registered_review_pages(self, pr: PRInfo) -> tuple[str, ...]:
        snapshot = self._review_snapshot
        if snapshot is None:
            return ()
        if snapshot.route_files is not None:
            return snapshot.route_files
        # Older immutable snapshots did not persist their route registry.
        web_path = re.compile(
            r"\.(?:[jt]sx|vue|svelte)$|(?:^|/)(?:frontends?|web|app|pages)/.*\.[jt]s$",
            re.I,
        )
        if (
            not self.provider
            or not pr.head_sha
            or not any(web_path.search(p.path) for p in snapshot.paths)
        ):
            return ()
        try:
            tree = self._agentic_repo_tree or await self.provider.get_repo_tree(pr, pr.head_sha)
            return registered_web_files(b"\0".join(path.encode() for path in tree))
        except Exception as exc:
            logger.debug("Exact-head route registry unavailable (%s)", type(exc).__name__)
            return ()

    @staticmethod
    def _estimate_review_plan(chunks: list[ReviewChunk], domains: list[str]) -> dict:
        from statistics import quantiles

        total = sum(chunk.token_estimate for chunk in chunks)
        estimate: dict = {
            "batches": len(chunks),
            "flows": len(set(domains)),
            "estimated_input_tokens": total,
        }
        message = f"Review plan · {len(chunks)} batches · {len(set(domains))} flows"
        try:
            from mira.dashboard.api import _app_db

            samples = [
                job.audit_duration_ms / job.input_tokens
                for job in _app_db.list_review_jobs(limit=50)
                if job.status == "completed" and job.input_tokens > 0 and job.audit_duration_ms > 0
            ]
            if len(samples) >= 8:
                bands = quantiles(samples, n=4)
                low = max(1, round(bands[0] * total / 60_000))
                high = max(low, round(bands[2] * total / 60_000))
                estimate.update(execution_minutes_low=low, execution_minutes_high=high)
                message += f" · estimated runtime {low}–{high} min"
        except Exception:
            logger.debug("No historical review timings for estimate")
        estimate["message"] = message
        return estimate

    async def _review_diff_internal(
        self,
        diff_text: str,
        pr_title: str = "",
        pr_description: str = "",
        existing_comments: list[UnresolvedThread] | None = None,
        on_walkthrough_ready: Callable[[WalkthroughResult | None], Awaitable[None]] | None = None,
        review_round: int = 1,
        resolved_threads: list[dict] | None = None,
        team_conventions: str = "",
    ) -> ReviewResult:
        """Core review pipeline.

        Runs walkthrough and review in parallel where possible.

        If ``on_walkthrough_ready`` is provided, it is invoked as a fire-and-
        forget task the moment the walkthrough LLM call resolves — allowing
        callers to post the walkthrough to GitHub well before chunked review
        completes. Exceptions in the callback are logged and swallowed.
        """
        import asyncio as _asyncio

        patch = parse_diff(diff_text)
        snapshot = self._review_snapshot
        inventory: dict[str, dict] = {}
        groups: list[dict] = []
        recoveries: list[dict] = []
        scoped_evidence = self.trial_arm in {"v3", "v4"} and snapshot is not None
        v4 = self.trial_arm == "v4" and snapshot is not None
        estimate: dict = {}
        security_budget = None
        only_paths = getattr(self, "_review_only_paths", None)
        if snapshot is not None:
            files_by_path = {file.path: file for file in patch.files}
            selected = []
            for changed in snapshot.paths:
                path = changed.path
                reason = snapshot.exclusion(changed)
                file = files_by_path.get(path)
                if reason or (file is not None and file.is_binary):
                    status, reason = "ignored", reason or "Binary file"
                elif file is None:
                    status, reason = "failed", "Patch unavailable"
                elif only_paths is not None and path not in only_paths:
                    status, reason = "pending", "Outside the retry scope"
                else:
                    status, reason = "pending", "Awaiting review"
                    selected.append(file)
                inventory[path] = {
                    "path": path,
                    "status": status,
                    "reason": reason,
                    "flow": domain_for_path(path),
                    **({"previous_path": changed.previous_path} if changed.previous_path else {}),
                }
            filtered = selected
            skipped = []
            all_paths = list(inventory)
        else:
            if not patch.files:
                return ReviewResult(
                    summary="No files to review.", skipped_reason="No files to review"
                )
            filtered = filter_files(patch.files, self.config.filter)
            if not filtered:
                return ReviewResult(
                    summary="All files were filtered out.",
                    skipped_reason="All files matched exclusion rules",
                )
            selected, skipped = _select_files_by_priority(
                filtered,
                max_total_size=self.config.review.max_diff_size,
                max_per_file_size=self.config.review.max_file_size,
                only_paths=only_paths,
            )
            all_paths = [f.path for f in filtered]

        if not selected:
            manifest = (
                {
                    "files": list(inventory.values()),
                    "groups": [],
                    **(
                        {
                            "review_version": "v4",
                            "strategy_revision": V4_REVISION,
                            "audit_generation": self.audit_generation,
                        }
                        if v4
                        else {}
                    ),
                    "inventory_complete": True,
                    "merge_base_sha": snapshot.merge_base,
                    "policy_source": snapshot.policy_source,
                    "policy_digest": snapshot.policy_digest,
                }
                if snapshot is not None
                else None
            )
            return ReviewResult(
                summary="No files were selected for review.",
                skipped_reason="No eligible diff in this attempt",
                total_paths=all_paths,
                coverage_manifest=manifest,
            )

        cache = None
        if snapshot is not None and not self.dry_run and self.trace:
            try:
                from mira.ai.api import get_store
                from mira.dashboard.api import _app_db

                pr_info = self._pr_info
                prefix = checkpoint_prefix(
                    self.trial_arm if scoped_evidence else "v1", pr_info, self._installation_id or 0
                )
                checkpoint_store = get_store(_app_db)
                checkpoints = {}
                if self._resume_checkpoints or only_paths is not None:
                    checkpoints = await _asyncio.to_thread(
                        checkpoint_store.load_review_checkpoints,
                        prefix,
                        **(
                            {"job_id": self.trace.job_id}
                            if self._version_delivery_guarded or self._handoff_requested is not None
                            else {}
                        ),
                    )
                policy = snapshot.policy_digest
                if v4:
                    policy = f"{snapshot.policy_source}:{policy}"
                if self._promotion:
                    policy += ":promotion:" + self._promotion.digest()
                if (v4 or self._handoff_requested is not None) and not self._reuse_previous_heads:
                    # A requested fresh audit still owns its completed work after a restart.
                    policy += f":manual-job:{self.trace.job_id}:{self.audit_generation}"
                cache = BatchCheckpoints(
                    checkpoint_store,
                    prefix,
                    policy,
                    self.config.llm.model,
                    getattr(self.llm, "snapshot", {}),
                    checkpoints,
                    handoff_requested=self._handoff_requested,
                    continuation=(self.trace.job_id, self.audit_generation, self.trace.attempt)
                    if self._version_delivery_guarded or self._handoff_requested is not None
                    else None,
                )
                if v4 and review_limits.verify_fast() and self._resume_checkpoints:
                    await cache.recover_interrupted_attempt(
                        getattr(self.trace, "interrupted_attempt", 0)
                    )
                self._coverage_checkpoints = cache
            except Exception:
                logger.debug("Review checkpoints unavailable", exc_info=True)

        selected_paths = [f.path for f in selected]
        skipped_paths_only = [p for p, _reason in skipped]
        manifest_candidates = (
            _manifest_files([f for f in filtered if only_paths is None or f.path in only_paths])
            if self.config.review.dependency_overlap
            else []
        )
        filtered = selected

        if snapshot is not None:
            adaptive = self.config.review.adaptive_audit
            assignments = assign_flow_domains(filtered) if adaptive else None
            if assignments:
                for path, domain in assignments.items():
                    inventory[path]["flow"] = domain
            expanded = (
                filtered if adaptive else expand_context(filtered, self.config.review.context_lines)
            )
            model_config = getattr(self.llm, "config", self.config.llm)
            context_window = getattr(
                model_config, "max_context_tokens", self.config.llm.max_context_tokens
            )
            if not isinstance(context_window, int):
                context_window = self.config.llm.max_context_tokens
            if cache and (self._version_delivery_guarded or self._handoff_requested is not None):
                plan_key = cache.key("plan", [], continuation=True)
                saved = cache.previous.get(plan_key, {}) if cache.resuming_handoff else {}
                if type(saved.get("context_window")) is int:
                    context_window = saved["context_window"]
                security_budget = saved.get(
                    "security_budget", min(90_000, int(self.config.llm.max_context_tokens * 0.75))
                )
                if not saved:
                    await cache.save(
                        plan_key,
                        {"context_window": context_window, "security_budget": security_budget},
                    )
            plan = plan_flow_chunks(
                expanded, context_window, self.llm.count_tokens, assignments=assignments
            )
            chunks = [chunk for _, chunk in plan]
            domains = [domain for domain, _ in plan]
            estimate = self._estimate_review_plan(chunks, domains)
            self._progress_estimate = estimate["message"] + "\n\n"
            if self.trace:
                self.trace.emit()
        else:
            chunks = []
            domains = []

        async def _generate_walkthrough() -> WalkthroughResult | None:
            if not self.config.review.walkthrough:
                return None
            try:
                wt_messages = build_walkthrough_prompt(
                    files=filtered,
                    config=self.config,
                    pr_title=pr_title,
                    pr_description=pr_description,
                )
                # Models occasionally submit the tool call without the summary
                # (Sonnet 5 did so on about one call in six on real PRs), so a
                # bad submission gets corrective retries that name what was
                # wrong. The bounded excerpt is what makes a "not generated"
                # walkthrough diagnosable from the server log alone.
                attempt = 0
                while True:
                    wt_raw = await self.llm.walkthrough(wt_messages)
                    try:
                        wt_parsed = parse_walkthrough_response(wt_raw)
                        wt_parsed.summary = report_context_text(wt_parsed.summary, 700)
                        break
                    except ResponseParseError as exc:
                        attempt += 1
                        logger.warning(
                            "Invalid walkthrough response (attempt %d of %d): %s (response=%s)",
                            attempt,
                            _WALKTHROUGH_ATTEMPTS,
                            exc,
                            _response_excerpt(wt_raw),
                        )
                        if attempt >= _WALKTHROUGH_ATTEMPTS:
                            raise
                        wt_messages = [
                            *wt_messages,
                            {
                                "role": "user",
                                "content": (
                                    f"The previous walkthrough response was invalid: {exc}. "
                                    "Call `submit_walkthrough` again with every field filled: "
                                    "a non-empty `summary` (2-4 sentences), `change_groups`, "
                                    "`confidence_score` and `effort`, using the declared JSON "
                                    "schema. Do not include tool-call XML in any field."
                                ),
                            },
                        ]
                if not self.config.review.walkthrough_sequence_diagram:
                    wt_parsed.sequence_diagram = None
                return convert_to_walkthrough_result(wt_parsed)
            except Exception as exc:
                logger.warning("Walkthrough generation failed, skipping: %s", exc)
                return None

        documentation_in_rules = False
        related_contexts = []
        related_contracts = self.config.review.related_contracts
        if v4 and self._pr_info is not None:
            consumer_files, related_contracts = _consumer_scope(
                filtered, self._pr_info, related_contracts
            )
        else:
            consumer_files = filtered
        contract_symbols = (
            exported_symbols(consumer_files) if self.config.review.adaptive_audit else None
        )
        consumer_paths = {file.path for file in consumer_files}

        async def _build_context(scope: list[FileDiff], *, setup_agentic: bool = False) -> str:
            if not self.config.review.code_context:
                return ""
            try:
                pr_info = getattr(self, "_pr_info", None)
                if pr_info is not None:
                    store = IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)
                    source_fetcher = None
                    if self.provider and pr_info:
                        from mira.index.context import ProviderSourceFetcher

                        source_fetcher = ProviderSourceFetcher(
                            self.provider, pr_info, _source_ref(pr_info)
                        )
                    changed_paths = [f.path for f in scope]
                    ctx = await build_code_context(
                        changed_paths=changed_paths,
                        store=store,
                        token_budget=self.config.review.context_token_budget,
                        source_fetcher=source_fetcher,
                    )
                    doc_context = store.get_all_review_context_text()
                    if doc_context and not (scoped_evidence and documentation_in_rules):
                        ctx = ctx + "\n\n" + doc_context

                    # `_jit_needed` and `_index_was_empty` aren't the same signal —
                    # see the field comments in __init__ before changing this.
                    index_has_data_for_changed = bool(store.get_summaries(changed_paths))
                    self._jit_needed = not index_has_data_for_changed
                    self._index_was_empty = not bool(store.all_paths())

                    # Hoisted: agentic fetcher/tree setup runs whenever a source fetcher exists
                    # (indexed or not), so the reviewer tools are available on indexed repos too.
                    tree_paths: set[str] | None = None
                    if (
                        setup_agentic
                        and source_fetcher is not None
                        and (self.config.review.agentic_tools or not index_has_data_for_changed)
                    ):
                        self._agentic_source_fetcher = source_fetcher
                        if hasattr(self.provider, "get_repo_tree"):
                            try:
                                tree_paths = set(
                                    await self.provider.get_repo_tree(pr_info, _source_ref(pr_info))
                                )
                            except Exception as exc:
                                logger.debug("Repo tree fetch failed: %s", exc)
                        self._agentic_repo_tree = sorted(tree_paths) if tree_paths else []

                    if not index_has_data_for_changed and source_fetcher is not None:
                        try:
                            from mira.index.jit_context import (
                                build_jit_cross_file_context,
                            )

                            jit = await build_jit_cross_file_context(
                                changed_files=scope,
                                source_fetcher=source_fetcher,
                                repo_tree=tree_paths,
                                char_budget=(self.config.review.context_token_budget * 4),
                                enable_java_go=self.config.review.jit_java_go,
                            )
                            if jit:
                                ctx = ctx + "\n\n" + jit
                        except Exception as exc:
                            logger.debug("JIT context build failed: %s", exc)

                    try:
                        if snapshot is not None:
                            store.close()
                            return ctx
                        from mira.index.relationships import RelationshipStore

                        rs = RelationshipStore()
                        full_name = f"{pr_info.owner}/{pr_info.repo}"
                        edges = rs.resolve_edges()
                        cross_parts: list[str] = []
                        for e in edges:
                            if e.target_repo == full_name and e.refs:
                                ref_details = []
                                for r in e.refs[:5]:
                                    ref_details.append(f"`{r.file_path}` ({r.kind})")
                                cross_parts.append(
                                    f"- **{e.source_repo}** — {len(e.refs)} reference(s): "
                                    + ", ".join(ref_details)
                                )
                        if cross_parts:
                            ctx += "\n\n### Cross-Repo Impact\n"
                            ctx += "Other repositories depend on code in this repo. "
                            ctx += "Breaking changes here may affect:\n"
                            ctx += "\n".join(cross_parts)
                            ctx += "\n"
                        rs.close()
                    except Exception as exc:
                        logger.debug("Cross-repo context lookup failed: %s", exc)

                    store.close()
                    return ctx
            except Exception as exc:
                logger.warning("Code context lookup failed, continuing without: %s", exc)
            return ""

        behavior_notes: dict[int, dict] = {}
        private_note_groups: set[int] = set()
        context_sizes: dict[int, dict] = {}
        # Managed advisory jobs reserve inference for technical work first.
        walkthrough_task = None
        self._review_tasks = []
        if self._defer_narrative:
            if self.config.review.walkthrough:
                from mira.core.report_delivery import compact_messages

                self._deferred_walkthrough = lambda: (
                    compact_messages(
                        pr_title,
                        [behavior_notes[i] for i in sorted(behavior_notes)],
                        self.config.review.walkthrough_sequence_diagram,
                    )
                    if scoped_evidence
                    else build_walkthrough_prompt(
                        files=filtered,
                        config=self.config,
                        pr_title=pr_title,
                        pr_description=pr_description,
                    )
                )
        else:
            walkthrough_task = _asyncio.create_task(_generate_walkthrough())
            self._review_tasks.append(walkthrough_task)

        # `_walkthrough_notify_task` exposed on self so review_pr can await it
        # before its own final write — otherwise the in-progress update can land
        # after the final one on fast PRs (see review_pr).
        self._walkthrough_notify_task = None
        if on_walkthrough_ready is not None and walkthrough_task is not None:

            async def _notify_caller() -> None:
                try:
                    wt = await walkthrough_task
                    await on_walkthrough_ready(wt)
                except Exception as exc:
                    logger.warning("on_walkthrough_ready callback failed: %s", exc)

            self._walkthrough_notify_task = _asyncio.create_task(_notify_caller())

        async def _fetch_file_history() -> dict:
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is None or self.provider is None:
                return {}
            if not getattr(self.provider, "get_file_history", None):
                return {}
            try:
                paths = [f.path for f in filtered]
                if snapshot is not None:
                    paths = paths[:24]
                history = await self.provider.get_file_history(pr_info, paths, max_per_file=5)
                return history
            except Exception as exc:
                logger.debug("File history fetch failed: %s", exc)
                return {}

        async def _read_risk_consumers(pr) -> list:
            from mira.core.related_review_context import RelatedContext

            lookup = getattr(self.provider, "find_consumer_uses", None)
            if not self.config.review.adaptive_audit:
                return []
            definitions = (
                consumer_files
                if v4
                else [
                    f
                    for f in filtered
                    if domain_for_path(f.path) in {"payments", "authorization", "identity"}
                    or (
                        scoped_evidence
                        and (
                            domain_for_path(f.path) == "shared"
                            or set(f.path.lower().split("/"))
                            & {"common", "shared", "libs", "contracts"}
                        )
                    )
                    or "/migrations/" in ("/" + f.path)
                ]
            )
            symbols = exported_symbols(definitions)
            if not symbols:
                return []
            own = f"{pr.owner}/{pr.repo}"
            if not callable(lookup):
                return [RelatedContext(own, pr.head_sha, "", "", kind="pending")] if v4 else []
            ignored_path = snapshot.ignored_reason if v4 and snapshot.exclusions else None
            try:
                matches = await lookup(
                    pr.owner,
                    pr.repo,
                    pr.head_sha,
                    "",
                    symbols,
                    **({"ignored_path": ignored_path} if ignored_path else {}),
                )
            except Exception as exc:
                logger.warning(
                    "Could not verify affected symbols in %s (%s)", own, type(exc).__name__
                )
                return [RelatedContext(own, pr.head_sha, "", "", kind="pending")]
            return [
                RelatedContext(
                    own, pr.head_sha, m["path"], m["excerpt"], m["kind"], m["symbol"], m["line"]
                )
                for m in matches
                if not (ignored_path and ignored_path(m["path"]))
            ]

        async def _prepare_context() -> str:
            if snapshot is None:
                return await _build_context(filtered, setup_agentic=True)
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is None or self.provider is None:
                return ""
            if v4 and not contract_symbols and not related_contracts:
                return ""
            repo = None
            denied_edges = set()
            try:
                from mira.core.related_review_context import (
                    RelatedContext,
                    fetch_related_review_context,
                )
                from mira.dashboard.api import _app_db
                from mira.index.relationships import RelationshipStore

                if v4:
                    related_contexts.extend(await _read_risk_consumers(pr_info))
                repo = await _asyncio.to_thread(
                    _app_db.get_repo, pr_info.owner, pr_info.repo, platform=pr_info.platform
                )
                if not v4:
                    related_contexts.extend(await _read_risk_consumers(pr_info))
                if not repo or repo.private is not True:
                    if v4 and related_contracts:
                        # Do not expose the identity of an inaccessible dependency.
                        related_contexts.append(
                            RelatedContext(
                                f"{pr_info.owner}/{pr_info.repo}",
                                pr_info.head_sha,
                                "",
                                "",
                                kind="pending",
                            )
                        )
                    return ""

                def load_edges():
                    rs = RelationshipStore()
                    try:
                        return rs.resolve_edges(), rs.list_overrides()
                    finally:
                        rs.close()

                async with _asyncio.timeout(150 if contract_symbols else 25):
                    edges, overrides = await _asyncio.to_thread(load_edges)
                    denied_edges = {
                        (item.source_repo.casefold(), item.target_repo.casefold())
                        for item in overrides
                        if item.status == "denied"
                    }
                    related_contexts.extend(
                        await fetch_related_review_context(
                            self.provider,
                            pr_info,
                            edges,
                            contracts=related_contracts,
                            **({"ignored_local_path": snapshot.ignored_reason} if v4 else {}),
                            **(
                                {"symbols": contract_symbols}
                                if contract_symbols is not None
                                else {}
                            ),
                            denied=denied_edges,
                        )
                    )
            except Exception as exc:
                logger.debug("Review relationship context skipped: %s", type(exc).__name__)
                if v4 and related_contracts and not (repo and repo.private is True):
                    related_contexts.append(
                        RelatedContext(
                            f"{pr_info.owner}/{pr_info.repo}",
                            pr_info.head_sha,
                            "",
                            "",
                            kind="pending",
                        )
                    )
                elif contract_symbols and repo and repo.private is True:
                    for name, contract in related_contracts.items():
                        if name.casefold() == f"{pr_info.owner}/{pr_info.repo}".casefold():
                            related_contexts.extend(
                                RelatedContext(source, "", "", "", kind="pending")
                                for source in contract.consumers
                                if (source.casefold(), name.casefold()) not in denied_edges
                            )
            return ""

        async def _prepare_review_context():
            return await _asyncio.gather(
                self._track_stage("indexing", _prepare_context()),
                self._track_stage("ingestion", _fetch_file_history()),
            )

        if snapshot is None:
            # The legacy security tools may use the source and tree set up here.
            code_context_block, file_history = await _prepare_review_context()
        scoped_context: dict[str | int, _asyncio.Task[str]] = {}
        scope_by_domain: dict[str, list[FileDiff]] = {}
        if snapshot is not None:
            for file in filtered:
                scope_by_domain.setdefault(inventory[file.path]["flow"], []).append(file)

        async def context_for_group(idx: int, group: str, chunk: ReviewChunk) -> str:
            scope = chunk.files if self.config.review.adaptive_audit else scope_by_domain[group]
            key = idx if self.config.review.adaptive_audit else group
            task = scoped_context.get(key)
            if task is None:
                task = _asyncio.create_task(_build_context(scope))
                self._review_tasks.append(task)
                scoped_context[key] = task
            context = await task
            group_symbols = set(exported_symbols(scope)) if contract_symbols else set()
            references = [
                r
                for r in related_contexts
                if r.kind != "pending"
                and (
                    r.symbol in group_symbols
                    if r.symbol
                    else domain_for_path(r.path) in {"shared", group}
                    and (not v4 or any(f.path in consumer_paths for f in scope))
                )
            ]
            # Keep every inspected reference in the immutable manifest. Give scarce
            # model context to actual call sites before package-level declarations.
            if self.config.review.adaptive_audit:
                references.sort(key=lambda item: {"consumer": 0, "test": 1}.get(item.kind, 2))
            remaining = (
                max(128, self.config.review.context_token_budget // 2)
                if self.config.review.adaptive_audit
                else None
            )
            notes = []
            own_repo = f"{pr_info.owner}/{pr_info.repo}".casefold() if pr_info else ""
            for ref in references:
                # A local consumer is read anew from every head. The prompt includes
                # its exact source; the manifest retains the corresponding commit.
                local = ref.repository.casefold() == own_repo
                location = (
                    f"{ref.repository} at reviewed head"
                    if v4 and local and ref.sha == pr_info.head_sha
                    else f"{ref.repository}@{ref.sha}"
                )
                note = (
                    f"Verified {ref.kind} {location}: {ref.path}:{ref.line} {ref.symbol}\n{ref.excerpt}"
                    if ref.line
                    else f"Verified dependency {location}: {ref.path}\n{ref.excerpt}"
                )
                if remaining is not None:
                    cost = self.llm.count_tokens(note)
                    if cost > remaining:
                        continue
                    remaining -= cost
                notes.append(note)
                if not local:
                    private_note_groups.add(idx)
            if notes:
                context += "\n\nRelated consumer context (private; do not quote externally):\n"
                context += "\n\n".join(notes)
            return context

        if snapshot is None:
            expanded = expand_context(filtered, self.config.review.context_lines)
            chunks = chunk_files(
                expanded,
                max_tokens=self.config.llm.max_context_tokens,
                provider=self.llm,
            )

        active_rules = []
        learned_rules: list[str] = []
        custom_rules: list[dict[str, str]] = []
        try:
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is not None:
                _rules_store = IndexStore.open(
                    pr_info.owner, pr_info.repo, platform=pr_info.platform
                )

                if scoped_evidence:
                    active_rules = _rules_store.list_active_learned_rules()
                    learned_rules = review_evidence.rules_for_files(active_rules, filtered)
                else:
                    learned_rules = _rules_store.get_learned_rules_text()

                for ctx in _rules_store.list_review_context():
                    custom_rules.append({"title": ctx.title, "content": ctx.content})

                documentation_in_rules = bool(custom_rules)
                _rules_store.close()

                try:
                    from mira.dashboard.api import _app_db

                    if _app_db is not None:
                        for rule_text in _app_db.get_global_rules_text():
                            parts = rule_text.split(": ", 1)
                            title = parts[0] if len(parts) > 1 else "Global Rule"
                            content = parts[1] if len(parts) > 1 else rule_text
                            custom_rules.insert(0, {"title": title, "content": content})
                except Exception:
                    pass
        except Exception:
            pass

        valid_paths = {f.path for f in filtered}
        # Exact audits must not inherit the legacy instruction that closed means fixed.
        # Compare previous discussions as data, and route repeats only after verification.
        if self._defer_narrative:
            review_round, resolved_threads = 1, None
        base_existing = (
            list(existing_comments) if existing_comments and not self._defer_narrative else []
        )
        from mira.ai.runtime import batch_limit

        semaphore = _asyncio.Semaphore(
            batch_limit(self.llm, self.config.review.max_concurrent_chunks)
        )
        admission_ms: dict[int, int] = {}
        audit: list[dict] = []
        held_back: list[ReviewComment] = []

        def _chunk_failure(
            idx: int,
            chunk: ReviewChunk,
            reason: str,
            *,
            hops: int | None = None,
            excerpt: str = "",
        ) -> ChunkFailure:
            failure = ChunkFailure(
                chunk_index=idx,
                paths=[f.path for f in chunk.files],
                reason=reason,
                hops=hops,
                excerpt=_response_excerpt(excerpt),
            )
            audit.append(
                {
                    "stage": "chunk_failed",
                    "chunk": idx,
                    "paths": failure.paths,
                    "reason": failure.reason,
                    "hops": failure.hops,
                    "excerpt": failure.excerpt,
                }
            )
            return failure

        batch_keys: dict[int, str] = {}
        reused: set[int] = set()
        origins: dict[int, dict] = {}
        resumed_batches: set[int] = set()
        model_sources: dict[int, dict] = {}

        async def _review_chunk(
            idx: int,
            chunk: ReviewChunk,
        ) -> _ChunkOutcome:
            raw_response = ""
            hops: int | None = None
            admitted = time.monotonic()
            async with semaphore, cache.batch() if cache else contextlib.nullcontext():
                admission_ms[idx] = round((time.monotonic() - admitted) * 1000)
                logger.info(
                    "Reviewing chunk %d/%d (%d files)",
                    idx + 1,
                    len(chunks),
                    len(chunk.files),
                )
                try:
                    if cache:
                        key = batch_keys[idx] = cache.key("review", chunk.files)
                        resume_key = cache.key("review", chunk.files, continuation=True)
                        previous = (
                            cache.previous.get(resume_key, {}) if cache.resuming_handoff else {}
                        )
                        saved = cache.comments(resume_key) if previous else None
                        if saved is None and not v4:
                            previous = cache.previous.get(key, {})
                            saved = cache.comments(key)
                        if saved is not None:
                            try:
                                outcome = _ChunkOutcome(
                                    comments=saved,
                                    key_issues=[
                                        KeyIssue(**issue) for issue in previous["key_issues"]
                                    ],
                                    summary=previous["summary"],
                                    behavior=public_behavior_note(
                                        previous.get("public_behavior_en", "")
                                    ),
                                )
                            except (TypeError, KeyError, ValueError):
                                logger.warning("Invalid review checkpoint, reviewing again")
                            else:
                                reused.add(idx)
                                if cache.resuming_handoff and resume_key in cache.previous:
                                    batch_keys[idx] = resume_key
                                    resumed_batches.add(idx)
                                if previous.get("source_sha"):
                                    origins[idx] = previous
                                if v4 and previous.get("source_run_id"):
                                    model_sources[idx] = {
                                        field: previous[field]
                                        for field in (
                                            "source_run_id",
                                            "source_provider",
                                            "source_model",
                                            "source_node_id",
                                        )
                                    }
                                if resume_key != key and not previous.get("checkpoint_key"):
                                    await cache.save(
                                        resume_key, {**previous, "checkpoint_key": key}
                                    )
                                return outcome
                    chunk_valid_paths = {f.path for f in chunk.files}
                    chunk_history = {
                        f.path: file_history[f.path] for f in chunk.files if f.path in file_history
                    }
                    scoped = (
                        await context_for_group(idx, domains[idx], chunk)
                        if domains
                        else code_context_block
                    )
                    discussion = (
                        review_evidence.discussion(self._prior_threads, chunk_valid_paths)
                        if scoped_evidence or self._defer_narrative
                        else ""
                    )
                    if self._promotion:
                        discussion += self._promotion.discussion(chunk_valid_paths)
                    extra_policy = ""
                    if scoped_evidence:
                        extra_policy = "\n" + review_evidence.REVIEW_POLICY
                        if v4:
                            extra_policy += " Trace which branch runs for the claimed trigger on the current source. Check guards, precedence and caller invariants that can prevent the predicted failure."
                        if self._defer_narrative:
                            extra_policy += (
                                " In behavior_delta write one short, plain English sentence about the "
                                "changed behavior visible in this patch: who is affected, where, and the "
                                "observable result. For internal changes identify the API consumer or job. "
                                "Include before and after only when both are demonstrated. Leave it empty "
                                "if unproven. Do not repeat PR claims, source literals, findings, private "
                                "consumer details or credentials."
                            )
                        if any(f.change_type == FileChangeType.DELETED for f in chunk.files):
                            extra_policy += " Read every deletion. Verify replaced behavior, remaining consumers, removed guards and lost tests against the replacement. A removed test alone does not prove a coverage gap. Do not claim absence outside your evidence."
                    messages = build_review_prompt(
                        files=chunk.files,
                        config=self.config,
                        observation_flow=domains[idx]
                        if scoped_evidence and self._defer_narrative
                        else None,
                        pr_title=pr_title,
                        pr_description=pr_description,
                        existing_comments=(
                            [c for c in base_existing if c.path in chunk_valid_paths]
                            if snapshot is not None
                            else base_existing
                        )
                        or None,
                        code_context=scoped + discussion,
                        learned_rules=(
                            review_evidence.rules_for_files(active_rules, chunk.files)
                            if scoped_evidence
                            else learned_rules
                        )
                        or None,
                        custom_rules=custom_rules or None,
                        file_history=chunk_history or None,
                        review_round=(
                            1
                            if v4
                            and not discussion
                            and not any(c.path in chunk_valid_paths for c in base_existing)
                            else review_round
                        ),
                        resolved_threads=[
                            t for t in (resolved_threads or []) if t["path"] in chunk_valid_paths
                        ]
                        if scoped_evidence
                        else resolved_threads,
                        team_conventions=(
                            team_conventions
                            + (
                                "\nReview the flow identified in the user data and its contracts."
                                if scoped_evidence and self._defer_narrative
                                else f"\nReview the assigned {domains[idx]} flow and its contracts."
                            )
                            + extra_policy
                            + (
                                " For every significant finding identify the trigger, observable consequence, and evidence at the cited lines."
                                if self.config.review.adaptive_audit and not v4
                                else ""
                            )
                            if domains
                            else team_conventions
                        ),
                    )

                    if snapshot is not None:
                        count = self.llm.count_tokens
                        context_sizes[idx] = {
                            "diff_budget": chunk.token_estimate,
                            "code_context": count(scoped),
                            "discussion": count(discussion),
                            "instructions_and_rules": sum(
                                count(m["content"]) for m in messages if m["role"] == "system"
                            ),
                            "deletions": sum(
                                f.change_type == FileChangeType.DELETED for f in chunk.files
                            ),
                        }

                    def _parse(raw: str) -> tuple[list[ReviewComment], list[KeyIssue], str, str]:
                        parsed = parse_llm_response(raw)
                        return (
                            convert_to_review_comments(
                                parsed,
                                chunk_valid_paths if snapshot is not None else valid_paths,
                                diff_files=chunk.files,
                            ),
                            [
                                KeyIssue(issue=ki.issue, path=ki.path, line=ki.line)
                                for ki in parsed.key_issues
                                if snapshot is None or not ki.path or ki.path in chunk_valid_paths
                            ],
                            parsed.summary or "",
                            public_behavior_note(parsed.behavior_delta)
                            if idx not in private_note_groups
                            else "",
                        )

                    use_agentic = (
                        self.config.review.agentic_tools
                        and self._agentic_source_fetcher is not None
                    )
                    transfer = ""
                    pending_consumers = {
                        ref.repository
                        for ref in related_contexts
                        if ref.kind == "pending"
                        and (not v4 or not chunk_valid_paths.isdisjoint(consumer_paths))
                    }
                    cross_head = (
                        self._reuse_previous_heads and only_paths is None and not pending_consumers
                    )
                    if (
                        cache
                        and not use_agentic
                        and self.config.review.ensemble_runs == 1
                        and snapshot is not None
                        and self._pr_info
                        and self._defer_narrative
                        and (v4 or (self._resume_checkpoints and cross_head))
                    ):
                        parameters = None
                        if v4:
                            parameters = {
                                "temperature": self.config.llm.temperature,
                                "max_tokens": self.config.llm.max_tokens,
                                "tool": SUBMIT_REVIEW_TOOL,
                                "pending_consumers": sorted(pending_consumers),
                            }
                        transfer = cache.transfer_key(
                            batch_keys[idx], messages, snapshot.merge_base, parameters=parameters
                        )
                        shared = None
                        if v4 and transfer:
                            # Same-head retries must match the rendered input as well.
                            batch_keys[idx] = cache.prefix + "review:" + transfer.rsplit(":", 1)[1]
                            shared = cache.previous.get(batch_keys[idx])
                        if shared is None and self._resume_checkpoints and cross_head:
                            shared = await cache.transferred(transfer, self._pr_info.head_sha)
                        if v4 and shared is not None and not cache.proven_result(shared, transfer):
                            shared = None
                        if shared is not None:
                            try:
                                restored = _ChunkOutcome(
                                    comments=[
                                        ReviewComment(**{**c, "severity": Severity(c["severity"])})
                                        for c in shared["comments"]
                                    ],
                                    key_issues=[KeyIssue(**k) for k in shared["key_issues"]],
                                    summary=shared["summary"],
                                    behavior=public_behavior_note(
                                        shared.get("public_behavior_en", "")
                                    ),
                                )
                            except (KeyError, TypeError, ValueError):
                                logger.warning("Malformed prior result, reviewing again")
                            else:
                                reused.add(idx)
                                origins[idx] = shared
                                if v4:
                                    model_sources[idx] = {
                                        k: shared[k]
                                        for k in (
                                            "source_run_id",
                                            "source_provider",
                                            "source_model",
                                            "source_node_id",
                                        )
                                    }
                                await cache.save(batch_keys[idx], shared)
                                if resume_key != key:
                                    await cache.save(
                                        resume_key, {**shared, "checkpoint_key": batch_keys[idx]}
                                    )
                                return restored
                    if use_agentic:
                        from mira.llm.agentic_tools import AgenticToolExecutor

                        executor = AgenticToolExecutor(
                            source_fetcher=self._agentic_source_fetcher,  # type: ignore[arg-type]
                            repo_tree=list(self._agentic_repo_tree),
                            changed_paths=[f.path for f in filtered],
                        )
                        loop_result = await agentic_review_loop(
                            self.llm,
                            messages,
                            executor,
                            max_hops=self.config.review.agentic_max_hops,
                            second_look=self.config.review.second_look,
                        )
                        if isinstance(loop_result, str):
                            raw_response = loop_result
                        else:
                            raw_response = loop_result.raw_arguments
                            hops = loop_result.hops or None
                            audit.append(
                                {
                                    "stage": "agentic",
                                    "chunk": idx,
                                    "calls": executor.call_log,
                                    "hops": loop_result.hops,
                                    "hit_hop_cap": loop_result.hit_hop_cap,
                                    "failed": bool(loop_result.error),
                                }
                            )
                            if not raw_response and loop_result.error:
                                logger.warning(
                                    "Chunk %d/%d agentic review failed: %s",
                                    idx + 1,
                                    len(chunks),
                                    loop_result.error,
                                )
                    else:
                        raw_response = await self.llm.review(messages)

                    if not raw_response:
                        logger.warning(
                            "Chunk %d/%d produced no structured review",
                            idx + 1,
                            len(chunks),
                        )
                        return _ChunkOutcome(
                            failure=_chunk_failure(
                                idx,
                                chunk,
                                "structured output failed",
                                hops=hops,
                            )
                        )

                    try:
                        comments, key_issues, summary_text, behavior = _parse(raw_response)
                    except ResponseParseError as exc:
                        excerpt = _response_excerpt(raw_response)
                        logger.warning(
                            "Chunk %d/%d failed to parse: %s (response=%s)",
                            idx + 1,
                            len(chunks),
                            exc,
                            excerpt,
                        )
                        return _ChunkOutcome(
                            failure=_chunk_failure(
                                idx,
                                chunk,
                                "response parse error",
                                hops=hops,
                                excerpt=raw_response,
                            )
                        )

                    # Ensemble: fire the extra runs in parallel and keep
                    # majority-vote findings. The agentic loop (if any) only
                    # runs once; extras sample the plain review path.
                    n_runs = self.config.review.ensemble_runs
                    if n_runs > 1 and not getattr(self.llm, "supports_temperature", True):
                        logger.warning(
                            "Provider does not support temperature controls; "
                            "disabling ensemble runs"
                        )
                        n_runs = 1
                    if n_runs > 1:
                        extra_raws = await _asyncio.gather(
                            *[
                                self.llm.review(
                                    messages,
                                    temperature=self.config.review.ensemble_temperature,
                                )
                                for _ in range(n_runs - 1)
                            ],
                            return_exceptions=True,
                        )
                        runs = [comments]
                        for raw in extra_raws:
                            if isinstance(raw, BaseException):
                                logger.warning("Ensemble run failed: %s", raw)
                                continue
                            try:
                                extra_comments, _, _, _ = _parse(raw)
                                runs.append(extra_comments)
                            except ResponseParseError as exc:
                                logger.warning("Ensemble run failed to parse: %s", exc)
                        if len(runs) > 1:
                            before = sum(len(r) for r in runs)
                            comments = merge_ensemble_runs(runs)
                            audit.append(
                                {
                                    "stage": "ensemble_vote",
                                    "chunk": idx,
                                    "runs": len(runs),
                                    "drafted": before,
                                    "kept": len(comments),
                                }
                            )
                            logger.info(
                                "Ensemble chunk %d: %d comments across %d runs -> %d consensus",
                                idx + 1,
                                before,
                                len(runs),
                                len(comments),
                            )

                    if cache:
                        payload = {
                            "comments": [asdict(comment) for comment in comments],
                            "key_issues": [asdict(issue) for issue in key_issues],
                            "summary": summary_text,
                            "public_behavior_en": behavior,
                        }
                        transfer_payload = None
                        if transfer and self._pr_info and self.trace:
                            origin = (
                                cache.original_model(
                                    self.trace.runs,
                                    job_id=self.trace.job_id,
                                    group=domains[idx],
                                    batch=idx,
                                )
                                if v4
                                else {}
                            )
                            evidence = {
                                **payload,
                                **origin,
                                "source_sha": self._pr_info.head_sha,
                                "source_job": self.trace.job_id,
                                "input_digest": transfer.rsplit(":", 1)[1],
                            }
                            if v4 and origin:
                                model_sources[idx] = origin
                                payload = evidence
                            if cross_head and (not v4 or origin):
                                transfer_payload = evidence
                        await cache.save(batch_keys[idx], payload)
                        if resume_key != key:
                            await cache.save(
                                resume_key, {**payload, "checkpoint_key": batch_keys[idx]}
                            )
                        if transfer_payload:
                            await cache.save(transfer, transfer_payload)
                    return _ChunkOutcome(
                        comments=comments,
                        key_issues=key_issues,
                        summary=summary_text,
                        behavior=behavior,
                    )
                except ReviewBatchHandoff:
                    raise
                except StructuredOutputError as exc:
                    logger.warning(
                        "Chunk %d/%d structured-output failure: %s",
                        idx + 1,
                        len(chunks),
                        exc,
                    )
                    return _ChunkOutcome(
                        failure=_chunk_failure(
                            idx,
                            chunk,
                            "structured output failed",
                            hops=hops,
                            excerpt=str(exc),
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "Chunk %d/%d failed: %s",
                        idx + 1,
                        len(chunks),
                        exc,
                    )
                    reason = f"review failed ({type(exc).__name__})"
                    causes = {item["cause"] for item in getattr(exc, "causes", [])}
                    if scoped_evidence or (
                        snapshot is not None
                        and causes.intersection({"input_too_large", "context_incompatible"})
                    ):
                        if causes:
                            reason = "review failed (" + ", ".join(sorted(causes)) + ")"
                        if causes.intersection(
                            {
                                "input_too_large",
                                "context_incompatible",
                                "invalid",
                                "timeout",
                                "provider",
                            }
                        ) or isinstance(exc, TimeoutError):
                            reason = "retryable batch: " + reason
                    return _ChunkOutcome(
                        failure=_chunk_failure(
                            idx,
                            chunk,
                            reason,
                            hops=hops,
                            excerpt=raw_response or str(exc),
                        )
                    )

        async def review_group(idx: int, chunk: ReviewChunk) -> _ChunkOutcome:
            model_preference = review_needs_deep_model.set(needs_deep_model(chunk.files))
            try:
                return await review_with_domain(idx, chunk)
            finally:
                review_needs_deep_model.reset(model_preference)

        async def review_with_domain(idx: int, chunk: ReviewChunk) -> _ChunkOutcome:
            if not domains:
                return await _review_chunk(idx, chunk)
            context = active_review_group.set((domains[idx], idx))
            started = time.monotonic()
            try:
                outcome = await _review_chunk(idx, chunk)
                if scoped_evidence and outcome.behavior and not outcome.failure:
                    behavior_notes[idx] = {"flow": domains[idx], "change": outcome.behavior}
                groups.append(
                    {
                        "id": idx,
                        "flow": domains[idx],
                        "paths": sorted({file.path for file in chunk.files}),
                        "status": "failed" if outcome.failure else "reviewed",
                        "reason": outcome.failure.reason if outcome.failure else "",
                        "duration_ms": round((time.monotonic() - started) * 1000),
                        "estimated_input_tokens": chunk.token_estimate,
                        "context_estimates": context_sizes.get(idx, {}),
                        "admission_wait_ms": admission_ms.get(idx, 0),
                        "reused": idx in reused,
                        **({"resumed": True} if idx in resumed_batches else {}),
                        **model_sources.get(idx, {}),
                        **(
                            {
                                "reused_from_sha": origins[idx]["source_sha"],
                                "reused_from_job": origins[idx].get("source_job"),
                                "input_digest": origins[idx].get("input_digest"),
                            }
                            if idx in origins
                            else {}
                        ),
                        "batch_digest": batch_keys.get(idx, "").rsplit(":", 1)[-1],
                        "blocks": [
                            {
                                "path": f.path,
                                "ranges": [
                                    [
                                        h.source_start,
                                        h.source_length,
                                        h.target_start,
                                        h.target_length,
                                    ]
                                    for h in f.hunks
                                ],
                            }
                            for f in chunk.files
                        ],
                        "findings": len(outcome.comments),
                    }
                )
                return outcome
            finally:
                active_review_group.reset(context)

        async def run_batches() -> list[tuple[int, _ChunkOutcome]]:
            pending = list(range(len(chunks)))
            leaves: list[tuple[int, _ChunkOutcome]] = []
            # Two bounded recovery waves. Successful siblings are never re-run.
            for depth in range(3):
                # A prior attempt may have successfully reviewed children of
                # a failed large batch. Restore that partition before dispatch.
                next_wave = []
                to_review = []
                for i in pending:
                    if cache and depth < 2 and cache.previous:
                        key = cache.key(
                            "review", chunks[i].files, continuation=cache.resuming_handoff
                        )
                        saved_split = cache.previous.get(key + ":split", {})
                        if key not in cache.previous and saved_split:
                            children = split_failed_batch(chunks[i], self.llm.count_tokens)
                            if len(children) > 1 and saved_split.get("children") == [
                                cache.key(
                                    "review", child.files, continuation=cache.resuming_handoff
                                )
                                for child in children
                            ]:
                                ids = list(range(len(chunks), len(chunks) + len(children)))
                                recoveries.append(
                                    {
                                        "id": i,
                                        "flow": domains[i],
                                        "children": ids,
                                        "paths": sorted({f.path for f in chunks[i].files}),
                                        "status": "partitioned",
                                        "reused": True,
                                        "reason": "Resuming split batches",
                                    }
                                )
                                chunks.extend(children)
                                domains.extend([domains[i]] * len(ids))
                                next_wave.extend(ids)
                                continue
                    to_review.append(i)
                pending = to_review
                wave = await _asyncio.gather(*(review_group(i, chunks[i]) for i in pending))
                for i, outcome in zip(pending, wave, strict=True):
                    failure = outcome.failure
                    if (
                        not failure
                        or (
                            not scoped_evidence
                            and not (
                                snapshot is not None
                                and failure.reason.startswith("retryable batch:")
                            )
                        )
                        or depth == 2
                        or not (
                            failure.reason.startswith("retryable batch:")
                            or failure.reason
                            in {"structured output failed", "response parse error"}
                        )
                    ):
                        leaves.append((i, outcome))
                        continue
                    children = split_failed_batch(chunks[i], self.llm.count_tokens)
                    # One retry for a tiny, indivisible malformed response.
                    if (
                        not children
                        and depth == 0
                        and failure.reason in {"structured output failed", "response parse error"}
                    ):
                        children = [chunks[i]]
                    if not children:
                        leaves.append((i, outcome))
                        continue
                    ids = list(range(len(chunks), len(chunks) + len(children)))
                    parent = next(g for g in groups if g["id"] == i)
                    groups.remove(parent)
                    recoveries.append({**parent, "children": ids})
                    if cache and len(children) > 1:
                        saved_key = cache.key("review", chunks[i].files)
                        continuation_key = cache.key("review", chunks[i].files, continuation=True)
                        await cache.save(
                            saved_key + ":split",
                            {"children": [cache.key("review", child.files) for child in children]},
                        )
                        if continuation_key != saved_key:
                            await cache.save(
                                continuation_key + ":split",
                                {
                                    "children": [
                                        cache.key("review", child.files, continuation=True)
                                        for child in children
                                    ]
                                },
                            )
                    chunks.extend(children)
                    domains.extend([domains[i]] * len(ids))
                    next_wave.extend(ids)
                pending = next_wave
                if not pending:
                    break
            return leaves

        async def run_chunks() -> list[tuple[int, _ChunkOutcome]]:
            nonlocal code_context_block, file_history
            if snapshot is not None:
                # With a fixed snapshot, only code review needs this context.
                # Keep it in this task so independent scans can start immediately.
                code_context_block, file_history = await _prepare_review_context()
            outcomes = await self._track_stage("review", run_batches())
            if self.trace and any(outcome.failure for _, outcome in outcomes):
                self.trace.stage_failed("review")
            return outcomes

        review_task = _asyncio.create_task(run_chunks())
        self._review_tasks.append(review_task)
        # Per-chunk executors (fresh per call) so each chunk gets its own
        # 50KB tool-output budget; one shared executor would let an early
        # chunk exhaust the budget and wedge later chunks.
        _security_executor_factory = None
        if (
            self.config.review.security_agentic
            and self.config.review.agentic_tools
            and self._agentic_source_fetcher is not None
        ):
            from mira.llm.agentic_tools import AgenticToolExecutor

            def _security_executor_factory() -> AgenticToolExecutor:
                return AgenticToolExecutor(
                    source_fetcher=self._agentic_source_fetcher,
                    repo_tree=list(self._agentic_repo_tree),
                    changed_paths=[f.path for f in filtered],
                )

        async def run_security() -> PassResult:
            if not self.config.review.security_pass:
                return PassResult()
            outcome = await self._track_stage(
                "security",
                security_review_pass(
                    self.llm,
                    filtered,
                    _security_relevant_files(filtered),
                    pr_title,
                    security_llm=self.security_llm,
                    agentic_executor_factory=_security_executor_factory,
                    **({"checkpoints": cache} if cache else {}),
                    **({"budget": security_budget} if security_budget is not None else {}),
                    max_hops=self.config.review.agentic_max_hops,
                ),
            )
            if self.trace and getattr(outcome, "failures", None):
                self.trace.stage_failed("security")
            return outcome

        security_task = _asyncio.create_task(run_security())

        # Dependency-overlap pass: only when the PR touches a manifest file, so
        # most PRs pay nothing. When it does, fetch the repo's existing package
        # names from the index so the pass can spot a duplicate of one already
        # present (empty list on an unindexed repo — pass falls back to the diff).
        manifest_files = manifest_candidates
        existing_packages: list[str] = []
        pr_source_fetcher = None
        if manifest_files:
            pr_info = getattr(self, "_pr_info", None)
            if pr_info is not None:
                try:
                    _pkg_store = IndexStore.open(
                        pr_info.owner, pr_info.repo, platform=pr_info.platform
                    )
                    try:
                        existing_packages = sorted(
                            {p.name for p in _pkg_store.list_manifest_packages()}
                        )
                    finally:
                        _pkg_store.close()
                except Exception as exc:
                    logger.debug("Manifest package lookup failed: %s", exc)
                if self.provider is not None:
                    from mira.index.context import ProviderSourceFetcher

                    pr_source_fetcher = ProviderSourceFetcher(
                        self.provider, pr_info, _source_ref(pr_info)
                    )

        async def run_dependencies() -> PassResult:
            if not manifest_files:
                return PassResult()
            async with cache.batch() if cache else contextlib.nullcontext():
                if cache:
                    generic_key = cache.key("dependencies", manifest_files)
                    key = cache.key("dependencies", manifest_files, continuation=True)
                    saved = cache.comments(key) if cache.resuming_handoff else None
                    if saved is None:
                        saved = cache.comments(generic_key)
                else:
                    saved = None
                outcome = (
                    PassResult(saved)
                    if saved is not None
                    else await dependency_review_pass(
                        self.llm,
                        manifest_files,
                        existing_packages,
                        pr_title,
                        indexing_llm=self.indexing_llm,
                    )
                )
                if cache:
                    await cache.record_pass(
                        key,
                        outcome,
                        failed=bool(outcome.failures),
                        reused=saved is not None,
                        generic_key=generic_key,
                    )
                return outcome

        dependency_task = _asyncio.create_task(run_dependencies())

        from mira.security.pr_scan import scan_manifest_changes

        async def run_local_scan(stage, files, scan):
            if not cache or self._handoff_requested is None:
                return await scan()
            async with cache.batch():
                key = cache.key(stage, files, continuation=True)
                if cache.resuming_handoff and (saved := cache.comments(key)) is not None:
                    return saved
                comments = await scan()
                await cache.save(key, {"comments": [asdict(comment) for comment in comments]})
                return comments

        async def run_osv_scan():
            # The OSV helper can return an empty list on transport errors.
            # Drain it with the current attempt, but do not persist that as a success.
            async with cache.batch() if cache else contextlib.nullcontext():
                return await scan_manifest_changes(manifest_files, pr_source_fetcher)

        osv_task = _asyncio.create_task(
            self._track_stage("security", run_osv_scan())
            if manifest_files and self.config.review.osv_scan and pr_source_fetcher is not None
            else _asyncio.sleep(0, result=[])
        )
        secrets_task = _asyncio.create_task(
            self._track_stage(
                "security", run_local_scan("secrets", filtered, lambda: scan_secrets(filtered))
            )
            if filtered and self.config.review.secrets_scan
            else _asyncio.sleep(0, result=[])
        )
        self._review_tasks.extend([security_task, dependency_task, osv_task, secrets_task])

        (
            chunk_results,
            security_comments,
            dependency_comments,
            osv_comments,
            secrets_comments,
        ) = await _asyncio.gather(
            review_task, security_task, dependency_task, osv_task, secrets_task
        )

        if cache:
            # A push can arrive after the last batch was admitted. Check once
            # more before starting post-review work on the foreground worker.
            async with cache.batch():
                pass

        all_comments: list[ReviewComment] = []
        all_key_issues: list[KeyIssue] = []
        summaries: list[str] = []
        chunk_failures: list[ChunkFailure] = []
        for i, outcome in chunk_results:
            if outcome.failure:
                chunk_failures.append(outcome.failure)
                logger.warning(
                    "Chunk %d/%d failed (%s): %s",
                    i + 1,
                    len(chunks),
                    outcome.failure.reason,
                    ", ".join(outcome.failure.paths[:8]),
                )
            audit.append(
                {
                    "stage": "drafted",
                    "chunk": i,
                    "count": len(outcome.comments),
                    "failed": outcome.failure is not None,
                }
            )
            all_comments.extend(outcome.comments)
            all_key_issues.extend(outcome.key_issues)
            if outcome.summary:
                summaries.append(outcome.summary)

        security_failures = list(getattr(security_comments, "failures", []) or [])
        dependency_failures = list(getattr(dependency_comments, "failures", []) or [])
        for failure in security_failures:
            audit.append(
                {
                    "stage": "security_failed",
                    "chunk": failure.chunk_index,
                    "paths": failure.paths,
                    "reason": failure.reason,
                    "hops": failure.hops,
                    "excerpt": failure.excerpt,
                }
            )
        for failure in dependency_failures:
            audit.append(
                {
                    "stage": "dependency_failed",
                    "chunk": failure.chunk_index,
                    "paths": failure.paths,
                    "reason": failure.reason,
                    "hops": failure.hops,
                    "excerpt": failure.excerpt,
                }
            )

        audit.append({"stage": "drafted", "chunk": "security", "count": len(security_comments)})
        all_comments.extend(security_comments)
        audit.append({"stage": "drafted", "chunk": "dependency", "count": len(dependency_comments)})
        all_comments.extend(dependency_comments)
        audit.append({"stage": "drafted", "chunk": "osv", "count": len(osv_comments)})
        all_comments.extend(osv_comments)
        audit.append({"stage": "drafted", "chunk": "secrets", "count": len(secrets_comments)})
        all_comments.extend(secrets_comments)

        failed_paths = sorted(
            {path for failure in chunk_failures for path in failure.paths if path}
        )
        failed_path_set = set(failed_paths)
        reviewed_paths = [p for p in selected_paths if p not in failed_path_set]
        for path in reviewed_paths:
            if path in inventory:
                inventory[path].update(status="reviewed", reason="")
        for path in failed_paths:
            if path in inventory:
                inventory[path].update(status="failed", reason="A review batch failed")

        all_comments = [classify_severity(c) for c in all_comments]

        final_comments = filter_noise(
            all_comments,
            self.config.filter,
            review_round=review_round,
        )
        _audit_stage(audit, "noise_filter", all_comments, final_comments)

        # The durable verifier needs even identical titles to detect regressions
        # and distinct triggers before deciding whether to reuse a conversation.
        durable = self._defer_narrative and snapshot is not None and self._installation_id
        if (scoped_evidence or self._defer_narrative) and not durable:
            final_comments = review_evidence.drop_repeated_claims(
                final_comments, self._prior_threads, audit
            )
        if existing_comments and not (scoped_evidence or self._defer_narrative):
            before_drop = final_comments
            final_comments = drop_already_posted(final_comments, existing_comments)
            _audit_stage(audit, "already_posted", before_drop, final_comments)
            if len(before_drop) != len(final_comments):
                logger.info(
                    "Dropped %d comment(s) duplicating existing open threads",
                    len(before_drop) - len(final_comments),
                )

        # Self-critique catches confident-but-wrong claims that the noise
        # filter can't, since confidence scores are LLM-generated too. Pass
        # the team's documented preferences so the critic doesn't strip
        # findings that enforce them as "style nits".
        from mira.core.related_review_context import RelatedContext

        verification_pending = False
        verification_sources: list[RelatedContext] = []
        source_status = "not_required"
        verification_candidates = []
        if (
            final_comments
            and self._defer_narrative
            and snapshot is not None
            and self._installation_id
        ):
            from mira.core.finding_work import finding_from_record, queue_records
            from mira.core.passes import pending_finding_verdict

            for key, record in queue_records(final_comments).items():
                candidate = finding_from_record(record)
                verification_candidates.append(candidate)
                audit.append(
                    {
                        **pending_finding_verdict(
                            candidate, "Queued for verification against the pinned repository."
                        ),
                        "candidate_key": key,
                    }
                )
            held_back.extend(verification_candidates)
            final_comments = []
            verification_pending = True
            source_status = "queued"
        elif final_comments and self.config.review.self_critique:
            # A dependency finding can land on a manifest that lost the size
            # cull and so isn't in `filtered`. The critic grades on the hunk
            # covering a comment; with no hunk it reads as "unsupported" and
            # drops the finding. Add those manifests back as evidence only.
            _selected = {f.path for f in filtered}
            critique_files = filtered + [f for f in manifest_candidates if f.path not in _selected]
            strict_snapshot = (
                snapshot if self.config.review.adaptive_audit or self._defer_narrative else None
            )
            pr: PRInfo | None = getattr(self, "_pr_info", None)
            managed_pr = (
                pr
                if (scoped_evidence or self._defer_narrative) and pr and pr.platform == "github"
                else None
            )
            candidates = final_comments
            context_evidence = ""
            grounded_suggestions = []
            if strict_snapshot is not None:
                from collections import Counter

                locations = Counter((c.path, c.line) for c in candidates)
                risk_groups = {"payments", "authorization", "identity"}
                important = [
                    c
                    for c in candidates
                    if (
                        scoped_evidence
                        or self._defer_narrative
                        or c.severity >= Severity.WARNING
                        or c.source_pass != "main"
                        or locations[(c.path, c.line)] > 1
                        or domain_for_path(c.path) in risk_groups
                        or (related_contexts and c.severity >= Severity.SUGGESTION)
                    )
                ]
                for suggestion in (c for c in candidates if c not in important):
                    if _anchored_source_matches(suggestion, critique_files):
                        grounded_suggestions.append(suggestion)
                    else:
                        held_back.append(suggestion)
                        audit.append(
                            {
                                "stage": "source_verification",
                                "action": "held",
                                "path": suggestion.path,
                                "line": suggestion.line,
                                "reason": "Cited source did not match the frozen diff",
                            }
                        )
                candidates = important
                if candidates and (scoped_evidence or self._defer_narrative) and self._pr_info:
                    from mira.core.finding_context import finding_context

                    paths = list(dict.fromkeys(c.path for c in candidates))
                    try:
                        verification_sources, source_status = await finding_context(
                            self.provider,
                            self._pr_info,
                            self._pr_info.head_sha,
                            paths,
                            "\n".join(f"{c.title} {c.body[:700]}" for c in candidates),
                            known=related_contexts,
                            symbols=exported_symbols(
                                [f for f in critique_files if f.path in paths]
                            )[:16],
                        )
                    except Exception as exc:
                        logger.info("Initial finding lookup unavailable (%s)", type(exc).__name__)
                        source_status = "unavailable"
                references = list(
                    dict.fromkeys(
                        verification_sources
                        + [r for r in related_contexts if r.kind in {"consumer", "test"}]
                    )
                )
                if managed_pr is None:
                    context_evidence = (
                        "\nVerified consumer evidence (read-only source):\n"
                        + "\n".join(
                            f"{r.repository}@{r.sha} {r.path}:{r.line} {r.symbol}\n{r.excerpt}"
                            for r in references
                        )[:8000]
                    )
                if scoped_evidence or self._defer_narrative:
                    context_evidence += review_evidence.comparison(
                        critique_files,
                        candidates,
                        self._prior_threads,
                        strict_snapshot.merge_base,
                        getattr(getattr(self, "_pr_info", None), "head_sha", ""),
                    )
            try:
                if managed_pr is not None and strict_snapshot is not None:
                    from mira.core.evidence_sources import FindingEvidenceReader
                    from mira.core.finding_context import missing_finding_context
                    from mira.core.passes import verify_managed_findings

                    reader = FindingEvidenceReader(
                        self.provider,
                        exclude_patterns=self.config.filter.exclude_patterns,
                        ignored_path=strict_snapshot.ignored_reason,
                    )
                    repository, head_sha = (
                        f"{managed_pr.owner}/{managed_pr.repo}",
                        managed_pr.head_sha,
                    )

                    def permitted(ref):
                        return reader.allowed(
                            ref.path, own=ref.repository.casefold() == repository.casefold()
                        )

                    verification_sources = [r for r in verification_sources if permitted(r)]
                    references = [r for r in references if permitted(r)]
                    known = list(dict.fromkeys(related_contexts + verification_sources))

                    async def lookup(finding, reason):
                        refs, status = await missing_finding_context(
                            reader,
                            managed_pr,
                            head_sha,
                            finding,
                            reason,
                            known=known,
                        )
                        verification_sources.extend(refs)
                        return refs, status

                    verdicts = await verify_managed_findings(
                        self.llm,
                        candidates,
                        repository=repository,
                        sha=head_sha,
                        diff_files=critique_files,
                        references=references,
                        lookup=lookup,
                        learned_rules=learned_rules,
                        custom_rules=custom_rules,
                        indexing_llm=self.indexing_llm,
                        supporting_evidence=context_evidence,
                    )
                    final_comments = []
                    for candidate, verdict in zip(candidates, verdicts, strict=True):
                        audit.append(verdict)
                        if verdict["disposition"] == "accepted":
                            final_comments.append(candidate)
                        elif verdict["disposition"] == "pending":
                            verification_pending = True
                            held_back.append(candidate)
                else:
                    final_comments = await self_critique(
                        self.llm,
                        candidates,
                        learned_rules=learned_rules or None,
                        custom_rules=custom_rules or None,
                        indexing_llm=self.indexing_llm,
                        diff_files=critique_files,
                        audit=audit,
                        held_back=held_back,
                        strict=strict_snapshot is not None,
                        supporting_evidence=context_evidence,
                        audit_verdicts=scoped_evidence or self._defer_narrative,
                    )
            except Exception as exc:
                if strict_snapshot is not None:
                    verification_pending = True
                    held_back.extend(candidates)
                    final_comments = []
                    if managed_pr is not None:
                        from mira.core.passes import pending_finding_verdict

                        audit.extend(
                            pending_finding_verdict(c, "Finding verification did not finish.")
                            for c in candidates
                        )
                    audit.append({"stage": "verification_pending", "reason": type(exc).__name__})
                logger.warning("Self-critique could not finish (%s)", type(exc).__name__)
            final_comments.extend(grounded_suggestions)

        all_key_issues = _drop_orphan_key_issues(all_key_issues, final_comments)

        if self.config.review.include_summary:
            original_summary = " ".join(summaries) if summaries else ""
            if chunk_failures:
                # Never regenerate a clean "No issues found" summary when part
                # of the diff was never reviewed.
                summary = _incomplete_summary(
                    chunk_failures,
                    len(chunk_results),
                    original_summary,
                    self._mention(),
                )
            elif verification_pending:
                summary = (
                    f"{len(final_comments)} findings verified. "
                    f"Verification pending for {len(held_back)} findings."
                )
            elif self._defer_narrative:
                summary = (
                    f"{len(final_comments)} findings were produced."
                    if final_comments
                    else "No findings were produced."
                )
            else:
                # Regenerate from the FINAL filed outputs so summary prose can't
                # claim issues that were dropped by the filter/critique passes.
                try:
                    summary = await regenerate_summary(
                        self.llm,
                        final_comments,
                        all_key_issues,
                        pr_title,
                        pr_description,
                        fallback=original_summary,
                        indexing_llm=self.indexing_llm,
                    )
                except Exception as exc:
                    logger.warning("Summary regeneration failed, using original: %s", exc)
                    summary = original_summary or "No issues found."
            summary = cap_review_summary(summary)
        else:
            summary = ""

        walkthrough = await walkthrough_task if walkthrough_task is not None else None
        if self._defer_narrative:
            self._initial_product_summary = _initial_behavior_summary(behavior_notes, groups)

        pr_summary_block = ""
        # Only generate when the result can actually be posted: the dry-run
        # and stdin (no-provider) paths never write the description, so the
        # indexing-tier LLM call would be discarded.
        if (
            self.config.review.pr_summary != "disable"
            and walkthrough is not None
            and not self.dry_run
            and self.provider is not None
        ):
            try:
                pr_summary_block = await generate_pr_summary(
                    self.llm,
                    walkthrough,
                    pr_title,
                    pr_description,
                    indexing_llm=self.indexing_llm,
                )
            except Exception as exc:
                logger.warning("PR summary generation failed: %s", exc)
                pr_summary_block = ""

        return ReviewResult(
            comments=final_comments,
            key_issues=all_key_issues,
            summary=summary,
            pr_summary_block=pr_summary_block,
            reviewed_files=len(reviewed_paths),
            token_usage=self.llm.usage,
            walkthrough=walkthrough,
            reviewed_paths=reviewed_paths,
            skipped_paths=skipped_paths_only,
            total_paths=all_paths,
            coverage_manifest=(
                {
                    "files": list(inventory.values()),
                    "groups": sorted(groups, key=lambda group: group["id"]),
                    "strategy_revision": V4_REVISION
                    if v4
                    else ("v6" if scoped_evidence else "bounded"),
                    "pass_batches": sorted(
                        cache.passes, key=lambda item: (item["stage"], item["batch_digest"])
                    )
                    if cache
                    else [],
                    "recoveries": recoveries,
                    **({"review_version": self.trial_arm} if scoped_evidence else {}),
                    **({"audit_generation": self.audit_generation} if v4 else {}),
                    "estimate": estimate,
                    "inventory_complete": True,
                    "merge_base_sha": snapshot.merge_base,
                    "policy_source": snapshot.policy_source,
                    "policy_digest": snapshot.policy_digest,
                    "verification_pending": verification_pending,
                    "findings": [
                        {
                            "path": c.path,
                            "line": c.line,
                            "severity": c.severity.name.lower(),
                            "title": c.title,
                            "body": c.body,
                            "source_pass": c.source_pass,
                        }
                        for c in final_comments
                    ]
                    if self.config.review.adaptive_audit
                    else [],
                    "finding_verification": {
                        "status": source_status,
                        "sources": [
                            item.evidence() for item in dict.fromkeys(verification_sources)
                        ],
                        "verdicts": [
                            item
                            for item in audit
                            if item.get("stage") in ("self_critique", "self_critique_verified")
                        ],
                    },
                    "related_context": [
                        item.evidence()
                        for item in list(dict.fromkeys(related_contexts + verification_sources))
                    ],
                }
                if snapshot is not None
                else None
            ),
            failed_chunks=chunk_failures,
            failed_paths=failed_paths,
            total_chunks=len(chunk_results),
            security_failures=security_failures,
            dependency_failures=dependency_failures,
            verification_pending=verification_pending,
            audit=audit,
            unverified_findings=held_back,
            verification_candidates=verification_candidates,
        )
