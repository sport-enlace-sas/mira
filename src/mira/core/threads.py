"""Resolve and verify PR review threads filed in earlier rounds."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import closing

from mira.core.related_review_context import RelatedContext
from mira.llm.prompts.verify_fixes import (
    _RESOLVABLE_STATUSES,
    build_verify_fixes_prompt,
    parse_verify_fix_results,
    parse_verify_fixes_response,
)
from mira.llm.provider import LLMProvider
from mira.models import (
    BotThreadRecord,
    FixVerification,
    PRInfo,
    ReviewComment,
    Severity,
    ThreadDecision,
    UnresolvedThread,
)
from mira.providers.base import BaseProvider

logger = logging.getLogger(__name__)

_MAX_FULL_FILE_LINES = 500
_LARGE_FILE_CONTEXT_LINES = 50  # ±50 lines = 100-line window
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)


def short_thread_description(body: str) -> str:
    """One-line description of a bot review comment for 'already addressed' context.

    Strips badge/category lines and returns the first bold title; falls back
    to the first non-empty line.
    """
    body = body or ""
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith(("⚠️", "🐛", "💡", "🔒", "⚡", "🛑", "🔵", "🟡", "🟠", "🔴")):
            continue
        if s.startswith("**") and s.endswith("**") and len(s) > 4:
            return s.strip("* ")[:160]
        return s[:160]
    return ""


def _number_lines(content: str) -> str:
    lines = content.splitlines()
    width = len(str(len(lines)))
    return "\n".join(f"{i + 1:>{width}}| {line}" for i, line in enumerate(lines))


def _extract_sections(
    lines: list[str],
    threads: list[UnresolvedThread],
    context_lines: int,
) -> str:
    """Extract and merge ±context_lines windows around each thread's line."""
    total = len(lines)
    width = len(str(total))
    ranges: list[tuple[int, int]] = []
    for t in threads:
        start = max(0, t.line - 1 - context_lines)
        end = min(total, t.line - 1 + context_lines + 1)
        ranges.append((start, end))

    if not ranges:
        return ""
    ranges.sort()
    merged: list[tuple[int, int]] = [ranges[0]]
    for start, end in ranges[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))

    parts: list[str] = []
    for start, end in merged:
        numbered = [f"{i + 1:>{width}}| {lines[i]}" for i in range(start, end)]
        parts.append("\n".join(numbered))
    return "\n...\n".join(parts)


async def verify_fixes(
    llm: LLMProvider,
    file_groups: list[tuple[str, str, list[UnresolvedThread]]],
) -> list[str]:
    """Ask the LLM which previously-filed review issues are now fixed."""
    prompt = build_verify_fixes_prompt(file_groups)
    logger.debug("Verify-fixes prompt:\n%s", prompt[1]["content"])
    from mira.ai.runtime import for_scenario

    response = await for_scenario(llm, "fix_verification").complete(
        prompt, json_mode=True, temperature=0.0
    )
    logger.debug("Verify-fixes raw response:\n%s", response)
    return parse_verify_fixes_response(response)


async def verify_fix_decisions(
    llm: LLMProvider,
    file_groups: list[tuple[str, str, list[UnresolvedThread]]],
) -> dict[str, FixVerification]:
    """Ask for structured finding states used by evolution reporting."""
    prompt = build_verify_fixes_prompt(file_groups)
    logger.debug("Verify-fixes prompt:\n%s", prompt[1]["content"])
    from mira.ai.runtime import for_scenario

    response = await for_scenario(llm, "fix_verification").complete(
        prompt, json_mode=True, temperature=0.0
    )
    logger.debug("Verify-fixes raw response:\n%s", response)
    return parse_verify_fix_results(response)


def _approved_exact_thread_decisions(
    pr_info: PRInfo,
    records: list[BotThreadRecord],
) -> dict[str, FixVerification]:
    by_node_id = {
        record.root_comment_node_id: record for record in records if record.root_comment_node_id
    }
    if (
        not by_node_id
        or pr_info.platform != "github"
        or not _COMMIT_SHA.fullmatch(pr_info.head_sha)
    ):
        return {}
    from mira.index.store import IndexStore

    try:
        with closing(IndexStore.open(pr_info.owner, pr_info.repo, "github")) as store:
            approved = store.list_learned_rules(status="approved")
    except Exception as exc:
        logger.warning("Unable to reuse approved thread evidence (%s)", type(exc).__name__)
        return {}

    decisions: dict[str, FixVerification] = {}
    seen: set[str] = set()
    for rule in approved:
        evidence = rule.evidence
        if rule.source_signal != "thread_assessment" or evidence.get("assessment_version") != 2:
            continue
        record = by_node_id.get(evidence.get("finding_node_id", ""))
        if (
            record is None
            or record.thread_id in seen
            or evidence.get("pr") != pr_info.number
            or evidence.get("path") != record.path
            or evidence.get("finding_digest") != hashlib.sha256(record.body.encode()).hexdigest()
            or not rule.decided_by
        ):
            continue
        origin = evidence.get("sha", "")
        fix_sha = evidence.get("fix_sha", "")
        if _COMMIT_SHA.fullmatch(origin) and origin == pr_info.head_sha:
            seen.add(record.thread_id)
            if evidence.get("verdict") == "incorrect" and evidence.get("lines"):
                sources = tuple(
                    {
                        "repository": f"{pr_info.owner}/{pr_info.repo}",
                        "sha": origin,
                        "path": record.path,
                        "line": n,
                    }
                    for n in evidence["lines"]
                    if type(n) is int and n > 0
                )
                if sources:
                    decisions[record.thread_id] = FixVerification(
                        record.thread_id, "rejected_false_positive", evidence["reason"], sources
                    )
            elif evidence.get("verdict") == "correct" and evidence.get("lines"):
                decisions[record.thread_id] = FixVerification(
                    record.thread_id, "still_present", evidence["reason"]
                )
        elif _COMMIT_SHA.fullmatch(origin) and fix_sha == pr_info.head_sha:
            seen.add(record.thread_id)
            fix_status = evidence.get("fix_status")
            if (
                evidence.get("verdict") == "correct"
                and evidence.get("lines")
                and evidence.get("fix_lines")
                and fix_status in {"fixed", "still_present"}
            ):
                status = "fixed_by_code" if fix_status == "fixed" else "still_present"
                decisions[record.thread_id] = FixVerification(
                    record.thread_id, status, evidence["fix_reason"]
                )
    return decisions


RejectionLookup = Callable[[ReviewComment, str], Awaitable[tuple[list[RelatedContext], str]]]


async def _verify_thread_rejections(llm, threads, verifications, lookup: RejectionLookup | None):
    """Require inspected proof before a new model rejection can close an existing thread."""
    from mira.core.passes import grade_finding_sources
    from mira.llm.prompts.verify_fixes import _extract_issue_description

    candidates = []
    refs_by_candidate = []
    reasons: list[str] = []
    ids = []
    deadline = asyncio.get_running_loop().time() + 25
    attempts = 0
    for thread in threads:
        verdict = verifications.get(thread.thread_id)
        if not verdict or verdict.status != "rejected_false_positive" or verdict.sources:
            continue
        reason = verdict.evidence
        pending = FixVerification(
            thread.thread_id,
            "unverifiable",
            f"Missing verified source for this prior finding. {reason}",
        )
        verifications[thread.thread_id] = pending
        if not lookup or attempts >= 6 or asyncio.get_running_loop().time() >= deadline:
            continue
        attempts += 1
        finding = ReviewComment(
            path=thread.path,
            line=thread.line,
            end_line=None,
            severity=Severity.WARNING,
            category="prior finding",
            title=short_thread_description(thread.body),
            body=_extract_issue_description(thread.body),
            confidence=1,
        )
        try:
            async with asyncio.timeout_at(deadline):
                sources, status = await lookup(finding, reason)
        except Exception as exc:
            logger.info("Prior finding proof unavailable (%s)", type(exc).__name__)
            continue
        if status != "searched" or not sources:
            continue
        candidates.append(finding)
        refs_by_candidate.append(sources)
        reasons.append(f"Finding {len(reasons)} was withheld because: {reason[:400]}")
        ids.append(thread.thread_id)
    if not candidates:
        return
    judgements = await grade_finding_sources(
        llm,
        candidates,
        refs_by_candidate,
        supporting_evidence="\n".join(reasons),
        supplemental=True,
    )
    for thread_id, row in zip(ids, judgements, strict=True):
        status = {"accepted": "still_present", "discarded": "rejected_false_positive"}.get(
            row["disposition"], "unverifiable"
        )
        verifications[thread_id] = FixVerification(
            thread_id, status, row["reason"], tuple(row["sources"])
        )


async def resolve_verified_threads(
    provider: BaseProvider,
    llm: LLMProvider,
    pr_info: PRInfo,
    bot_name: str | None,
    dry_run: bool,
    allow_resolution: bool = True,
    adaptive_audit: bool = False,
    records: list[BotThreadRecord] | None = None,
    focused: bool = False,
    rejection_lookup: RejectionLookup | None = None,
) -> tuple[int, int, list[UnresolvedThread], list[ThreadDecision]]:
    """Verify all historical bot threads and resolve eligible open threads.

    Returns (threads_checked, threads_resolved, remaining_unresolved, decisions).
    """
    if records is None:
        records = await provider.get_all_bot_threads(pr_info, bot_name)
    resolved_before_audit = {record.thread_id for record in records if record.is_resolved}
    threads = [
        UnresolvedThread(
            thread_id=record.thread_id,
            path=record.path,
            line=record.line,
            body=record.body,
            is_outdated=record.is_outdated,
        )
        for record in records
    ]
    # Compatibility for providers that have not implemented the all-thread
    # method yet. GitHub/GitLab/Forgejo use the richer path above.
    if not threads:
        threads = await provider.get_unresolved_bot_threads(pr_info, bot_name)
    if not threads:
        logger.debug("No bot threads found for PR %s", pr_info.url)
        return 0, 0, [], []

    logger.info(
        "Found %d bot thread(s) to verify on PR %s",
        len(threads),
        pr_info.url,
    )

    ref = pr_info.head_sha if _COMMIT_SHA.fullmatch(pr_info.head_sha) else ""
    verifications = _approved_exact_thread_decisions(pr_info, records) if adaptive_audit else {}
    if focused:
        # A closed discussion is historical evidence, not proof of a fix. Keep
        # it in the evolution report without resubmitting it on every push.
        threads = [
            t
            for t in threads
            if t.thread_id not in resolved_before_audit or t.thread_id in verifications
        ]
    file_contents: dict[str, str] = {}
    threads_by_path: dict[str, list[UnresolvedThread]] = {}
    for t in threads:
        if t.thread_id not in verifications and (ref or not adaptive_audit):
            threads_by_path.setdefault(t.path, []).append(t)
    readers = asyncio.Semaphore(4)

    async def read_path(path: str) -> None:
        if focused and all(t.is_outdated or t.line <= 0 for t in threads_by_path[path]):
            return
        try:
            async with readers:
                file_contents[path] = await provider.get_file_content(
                    pr_info, path, ref or pr_info.head_branch
                )
        except Exception:
            if not adaptive_audit:
                raise

    await asyncio.gather(*(read_path(path) for path in threads_by_path))

    file_groups: list[tuple[str, str, list[UnresolvedThread]]] = []
    for path, path_threads in threads_by_path.items():
        content = file_contents.get(path, "")
        if adaptive_audit and not content.strip():
            continue
        lines = content.splitlines()
        if focused:
            # Absent/outdated coordinates cannot establish that a fix is present.
            anchored = [t for t in path_threads if 0 < t.line <= len(lines) and not t.is_outdated]
            for i in range(0, len(anchored), 8):
                group = anchored[i : i + 8]
                snippet = _extract_sections(lines, group, 18)
                if len(snippet) <= 32_000:
                    file_groups.append((path, snippet, group))
        elif len(lines) <= _MAX_FULL_FILE_LINES:
            file_groups.append((path, _number_lines(content), path_threads))
        else:
            has_unknown_lines = any(t.line <= 0 for t in path_threads)
            if has_unknown_lines:
                file_groups.append((path, _number_lines(content), path_threads))
            else:
                snippet = _extract_sections(lines, path_threads, _LARGE_FILE_CONTEXT_LINES)
                file_groups.append((path, snippet, path_threads))

    pages: list[list[tuple[str, str, list[UnresolvedThread]]]] = []
    size = count = 0
    for item in file_groups:
        cost = len(item[1]) + len(item[2]) * 400
        if not pages or (focused and (size + cost > 40_000 or count + len(item[2]) > 16)):
            pages.append([])
            size = count = 0
        pages[-1].append(item)
        size += cost
        count += len(item[2])
    for page in pages:
        prompt_ids = {thread.thread_id for _, _, group in page for thread in group}
        try:
            fresh = await verify_fix_decisions(llm, page)
        except Exception as exc:
            if not focused:
                raise
            logger.warning("Thread verification page unavailable (%s)", type(exc).__name__)
            continue
        verifications.update({key: value for key, value in fresh.items() if key in prompt_ids})
    if focused:
        await _verify_thread_rejections(llm, threads, verifications, rejection_lookup)
    allowed_ids = {thread.thread_id for thread in threads}
    verified_ids = [
        thread_id
        for thread_id, verification in verifications.items()
        if thread_id in allowed_ids and verification.status in _RESOLVABLE_STATUSES
    ]
    verified_set = set(verified_ids)
    open_verified_ids = [
        thread_id for thread_id in verified_ids if thread_id not in resolved_before_audit
    ]

    decisions = [
        ThreadDecision(
            thread_id=t.thread_id,
            path=t.path,
            line=t.line,
            body=t.body,
            fixed=(
                verifications[t.thread_id].status == "fixed_by_code"
                if adaptive_audit and t.thread_id in verifications
                else t.thread_id in verified_set
            ),
            status=(
                verifications[t.thread_id].status
                if t.thread_id in verifications
                else "unverifiable"
            ),
            evidence=(
                verifications[t.thread_id].evidence
                if t.thread_id in verifications
                else (
                    "GitHub marked the previous location as outdated. Verify the original concern "
                    "against the current revision before resolving the thread."
                    if focused and t.is_outdated
                    else "The verifier did not return a valid decision for this finding."
                )
            ),
            sources=verifications[t.thread_id].sources if t.thread_id in verifications else (),
        )
        for t in threads
    ]

    resolved = 0
    if open_verified_ids and allow_resolution:
        if dry_run:
            resolved = len(open_verified_ids)
            logger.info("Dry run: would resolve %d thread(s): %s", resolved, open_verified_ids)
        else:
            current = await provider.get_pr_info(pr_info.url) if adaptive_audit else pr_info
            if not adaptive_audit or current.head_sha == ref:
                resolved = await provider.resolve_threads(pr_info, open_verified_ids)
            if resolved < len(open_verified_ids):
                logger.error(
                    "Failed to resolve %d/%d verified-fixed thread(s) on PR %s",
                    len(open_verified_ids) - resolved,
                    len(open_verified_ids),
                    pr_info.url,
                )

    logger.info(
        "LLM verification: checked %d thread(s), %d confirmed fixed, %d resolved",
        len(threads),
        len(verified_ids),
        resolved,
    )

    remaining = [
        thread
        for thread in threads
        if thread.thread_id not in resolved_before_audit and thread.thread_id not in verified_set
    ]
    return len(threads), resolved, remaining, decisions
