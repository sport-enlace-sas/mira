"""Platform-neutral webhook handlers — shared by the GitHub and GitLab
webhook layers. Each takes a provider/auth and operates through the engine;
none is tied to a specific platform's payload shape."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from jinja2 import Environment, FileSystemLoader

from mira.ai.audit import ReviewTrace
from mira.config import load_config
from mira.core.engine import ReviewEngine
from mira.core.review_limits import latest_only
from mira.core.review_status import tracker as review_tracker
from mira.dashboard.models_config import llm_config_for
from mira.exceptions import (
    CoverageStage,
    ReviewBatchHandoff,
    ReviewCoverageRetry,
    ReviewSnapshotChanged,
)
from mira.index.store import IndexStore
from mira.llm import create_llm
from mira.llm.prompts.review import build_conversation_prompt
from mira.llm.tool_schemas import SUBMIT_THREAD_REPLY_TOOL
from mira.llm.utils import strip_code_fences, strip_think_blocks
from mira.models import PRInfo, ReviewResult
from mira.platforms.command_policy import is_command_allowed
from mira.platforms.mentions import strip_mentions

logger = logging.getLogger(__name__)

_REVIEW_KEYWORDS = {"review", "review this", "review this pr"}

_REJECT_KEYWORDS = {"reject", "dismiss", "resolve", "ignore"}

_REVIEW_REST_KEYWORDS = {"review-rest", "review rest", "rest", "continue"}

_HELP_KEYWORDS = {"help", "?", "commands"}

_THREAD_REPLY_ENV = Environment(
    loader=FileSystemLoader(
        str(Path(__file__).resolve().parents[1] / "llm" / "prompts" / "templates")
    ),
    trim_blocks=True,
    lstrip_blocks=True,
)

_THREAD_REPLY_TEMPLATE = _THREAD_REPLY_ENV.get_template("thread_reply.jinja2")

PAUSE_LABEL = "mira-paused"

_PAUSE_KEYWORDS = {"pause"}

_RESUME_KEYWORDS = {"resume"}


def classify_command(text: str, names: list[str], *, inline: bool = False) -> str:
    """Map a comment body to the command key used by command authorization."""
    normalized = strip_mentions(text, names).lower().strip()
    first_word = normalized.split()[0] if normalized.split() else ""
    if inline:
        return "reject" if first_word in _REJECT_KEYWORDS else "ask"
    if normalized in _REVIEW_KEYWORDS:
        return "review"
    if normalized in _REVIEW_REST_KEYWORDS:
        return "review_rest"
    if normalized in _HELP_KEYWORDS:
        return "help"
    if first_word in _PAUSE_KEYWORDS:
        return "pause"
    if first_word in _RESUME_KEYWORDS:
        return "resume"
    return "ask"


def _open_store(owner: str, repo: str, platform: str = "github") -> IndexStore:
    """Open an IndexStore for the given owner/repo."""
    return IndexStore.open(owner, repo, platform=platform)


def _help_message(bot_name: str) -> str:
    """Markdown help comment listing every command Mira understands."""
    return (
        f"### Mira commands\n\n"
        f"Mention `@{bot_name}` in a PR comment followed by one of these verbs:\n\n"
        f"| Command | What it does |\n"
        f"|---|---|\n"
        f"| `@{bot_name} review` | Re-run the full review on this PR. Useful after force-pushes or when you want a fresh pass. |\n"
        f"| `@{bot_name} review-rest` | Review files that were skipped or not reviewed because a chunk failed. Aliases: `rest`, `continue`. |\n"
        f"| `@{bot_name} pause` | Pause Mira on this PR. No more reviews until you resume. Adds a `mira-paused` label. |\n"
        f"| `@{bot_name} resume` | Resume Mira on a paused PR and re-review the latest diff. |\n"
        f"| `@{bot_name} help` | Show this message. Aliases: `?`, `commands`. |\n"
        f"| `@{bot_name} <anything else>` | Ask a free-form question about the PR. Mira will reply inline using the PR diff as context. |\n\n"
        f"On an inline review comment Mira posted, reply with `@{bot_name} reject` "
        f"(aliases: `dismiss`, `resolve`, `ignore`) to mark the thread resolved and "
        f"teach Mira not to make similar suggestions in the future.\n\n"
        f"To skip a PR entirely, include `@{bot_name} ignore` in the PR body.\n\n"
        f"Full docs: https://docs.miracode.ai/commands"
    )


def _coverage_retry(result: ReviewResult, runs: dict, *, now: float) -> ReviewCoverageRetry | None:
    incomplete = {
        stage
        for stage, failures in (
            ("review", result.failed_chunks),
            ("security", result.security_failures),
            ("dependencies", result.dependency_failures),
        )
        if failures
    }
    transient = {
        "quota",
        "timeout",
        "session_timeout",
        "session_expiring",
        "capacity_busy",
        "provider",
    }
    capacity_causes = {"quota", "auth", "session_expiring", "capacity_busy", "session_timeout"}
    # An unusable fallback doesn't prevent a compatible route from recovering.
    unavailable = capacity_causes | {
        "access",
        "account_already_attempted",
        "connection_disabled",
        "context_incompatible",
        "credential_removed",
        "credential_changed",
        "input_too_large",
        "reasoning_incompatible",
        "tools_incompatible",
    }
    eligible = []
    capacity_checks = []
    blocked_stages = set()
    non_capacity_failure = False
    for run in runs.values():
        if run["scenario"] not in incomplete or run["status"] != "failed":
            continue
        causes = {step.get("cause") for step in run["steps"]}
        if causes & capacity_causes and causes <= unavailable:
            blocked_stages.add(run["scenario"])
            capacity_checks.extend(
                step.get("retry_at") or now + 120
                for step in run["steps"]
                if step.get("cause") in capacity_causes
            )
        else:
            non_capacity_failure = True
        if "policy" in causes:
            continue
        eligible.extend(
            (step.get("retry_at") or now + (120 if step["cause"] == "quota" else 30))
            for step in run["steps"]
            if step.get("cause") in transient
        )
    if blocked_stages == incomplete and capacity_checks and not non_capacity_failure:
        # Recheck at a low rate so renewal or a newly enabled account can
        # recover the same SHA ahead of the advertised quota reset.
        retry_at = max(now + 120, min(now + 300, min(capacity_checks)))
        stages = CoverageStage(0)
        for stage in blocked_stages:
            stages |= CoverageStage[stage.upper()]
        return ReviewCoverageRetry(retry_at, blocked_stages=stages)
    return ReviewCoverageRetry(max(now + 10, min(eligible))) if eligible else None


async def run_pr_review(
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    is_private: bool,
    bot_name: str,
    platform: str = "github",
    pr_title: str = "",
    publish_guard: Callable[[], bool] | None = None,
    job_id: int = 0,
    pr_info: PRInfo | None = None,
    worker: int | None = None,
    trace: ReviewTrace | None = None,
    snapshot_guard: Callable[[], Awaitable[bool]] | None = None,
    force_full_review: bool = False,
    resume_checkpoints: bool = False,
    handoff_requested: Callable[[], bool] | None = None,
    installation_id: int | None = None,
    historical_delivery_guard: Callable[[], bool] | None = None,
    private_delivery_guard: Callable[[], bool] | None = None,
    adaptive_override: bool | None = None,
    trial_arm: str = "",
    admitted_strategy: str | None = None,
    audit_generation: int = 0,
    restore_private_report: bool = False,
    resume_after_capacity: bool = False,
) -> bool | Literal["completed_privately"]:
    """Platform-neutral review core: review a PR/MR and post the result.

    Shared by the GitHub and GitLab webhook handlers — everything here goes
    through the ``provider`` abstraction and the engine, so it's the same for
    every platform.
    """
    repo_full = f"{owner}/{repo}"

    review_started_at = time.monotonic()
    config = load_config()
    strategy = trial_arm
    if adaptive_override is not None:
        config.review.adaptive_audit = adaptive_override
    elif (
        not trial_arm
        and platform == "github"
        and private_delivery_guard is not None
        and config.review.exact_coverage
        and (admitted_strategy or config.review.exact_review_strategy) == "v4"
    ):
        strategy = "v4"
        config.review.adaptive_audit = True
    if force_full_review:
        config.review.full_revalidation_on_synchronize = True
    from mira.ai.runtime import FlowProvider

    llm = create_llm(llm_config_for("review", config.llm))
    if isinstance(llm, FlowProvider):
        llm.shared["job_id"] = str(job_id or "")
        llm.shared["pr_key"] = f"{repo_full}#{number}"
        llm.shared["worker"] = worker
        llm.shared["audit_trace"] = trace
        llm.shared["adaptive_audit"] = config.review.adaptive_audit
        llm.shared["review_strategy"] = strategy
        llm.shared["fair_turns"] = bool(strategy)
        if adaptive_override is not None:
            llm.shared["live_trial"] = trial_arm or ("v2" if adaptive_override else "v1")
        if (config.review.adaptive_audit or private_delivery_guard is not None) and publish_guard:
            # A transient GitHub read failure disables publication, but does
            # not prove that the admitted snapshot has been replaced.
            owns_revision = (private_delivery_guard if latest_only() else None) or publish_guard
            llm.shared["is_historical"] = lambda: not owns_revision()
        indexing_llm = llm.for_scenario("indexing")
        security_llm = llm.for_scenario("security")
    else:
        indexing_llm = create_llm(llm_config_for("indexing", config.llm))
        security_llm = create_llm(llm_config_for("security", config.llm))
    engine = ReviewEngine(
        config=config,
        llm=llm,
        provider=provider,
        bot_name=bot_name,
        indexing_llm=indexing_llm,
        security_llm=security_llm,
        can_publish=publish_guard,
        trace=trace,
        snapshot_guard=snapshot_guard,
        resume_checkpoints=resume_checkpoints,
        handoff_requested=handoff_requested,
        reuse_previous_heads=not (force_full_review or (strategy == "v4" and audit_generation)),
        installation_id=installation_id,
        historical_delivery_guard=historical_delivery_guard,
        private_delivery_guard=private_delivery_guard,
    )
    engine.trial_arm = strategy
    engine.audit_generation = audit_generation
    engine.restore_private_report = restore_private_report
    engine.resume_after_capacity = resume_after_capacity
    engine.review_job_id = job_id if private_delivery_guard else 0

    from mira.dashboard.api import _app_db

    # Keep visibility current — the blast-radius filter relies on it to avoid
    # naming private repos in a public repo's review.
    try:
        _app_db.set_repo_visibility(owner, repo, is_private, platform=platform)
    except sqlite3.OperationalError as exc:
        logger.debug("set_repo_visibility failed (ignored): %s", exc)

    repo_record = _app_db.get_repo(owner, repo, platform=platform)
    is_indexed = bool(repo_record and repo_record.status == "ready")

    # Different immutable versions can run concurrently while Advisory Jobs keeps their individual traces.
    track_id = (
        f"{repo_full}@{pr_info.base_sha}..{pr_info.head_sha}"
        if (config.review.adaptive_audit or private_delivery_guard is not None) and pr_info
        else repo_full
    )
    if not review_tracker.try_start(track_id, number, pr_title, pr_url):
        logger.info("Review already in progress for %s, skipping", pr_url)
        return False

    logger.info("Reviewing %s (indexed=%s)", pr_url, is_indexed)
    try:
        result = await engine.review_pr(pr_url, pr_info=pr_info)
        if trace and private_delivery_guard is not None and result.coverage_manifest:
            retry = _coverage_retry(result, trace.runs, now=time.time())
            if retry is not None:
                if retry.waiting_for_capacity:
                    await engine.save_coverage_continuation()
                raise retry
        if result.all_chunks_failed:
            from mira.exceptions import NonRetriableLLMError

            raise NonRetriableLLMError("review_chunks_failed")
        review_tracker.complete(track_id, number)
    except (asyncio.CancelledError, ReviewBatchHandoff, ReviewCoverageRetry, ReviewSnapshotChanged):
        await engine.cancel_background_tasks()
        review_tracker.cancel(track_id, number)
        raise
    except Exception as exc:
        review_tracker.fail(track_id, number, str(exc))
        from mira.outbound_webhooks import REVIEW_FAILED, dispatch_event

        if publish_guard is None or publish_guard():
            await dispatch_event(
                REVIEW_FAILED,
                {
                    "repo": repo_full,
                    "pr_url": pr_url,
                    "number": number,
                    "error": type(exc).__name__,
                },
            )
        raise
    finally:
        if job_id:
            try:
                ocr_plan = getattr(engine, "_ocr_plan", None)
                ocr = {
                    "status": (ocr_plan.status if ocr_plan is not None else "disabled")[:24],
                    "version": (ocr_plan.version if ocr_plan is not None else "")[:120],
                    "duration_ms": max(0, int(ocr_plan.duration_ms)) if ocr_plan is not None else 0,
                    "error": (ocr_plan.error if ocr_plan is not None else "")[:120],
                }
                chains = (llm, indexing_llm, security_llm)
                if isinstance(llm, FlowProvider):
                    chains = (llm,)
                fallback_used = any(
                    bool(getattr(candidate, "fallback_attempted", False))
                    or getattr(candidate, "last_provider", "primary") == "fallback"
                    for candidate in chains
                )
                attempted_models: list[str] = []
                input_tokens = 0
                output_tokens = 0
                for candidate in chains:
                    for model in getattr(candidate, "attempted_models", []):
                        if model and model not in attempted_models:
                            attempted_models.append(model)
                    usage = getattr(candidate, "usage", {})
                    if isinstance(usage, dict):
                        prompt_tokens = usage.get("prompt_tokens", 0)
                        completion_tokens = usage.get("completion_tokens", 0)
                        if isinstance(prompt_tokens, int):
                            input_tokens += max(0, prompt_tokens)
                        if isinstance(completion_tokens, int):
                            output_tokens += max(0, completion_tokens)
                execution = {
                    "provider_used": (
                        llm.shared.get("last_success_provider", "unknown")
                        if isinstance(llm, FlowProvider)
                        else config.llm.fallback_provider
                        if fallback_used
                        else config.llm.provider
                    )
                    or "unknown",
                    "fallback_used": fallback_used,
                    "models_attempted": " -> ".join(attempted_models),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                }
                if trace is not None:
                    trace.record_job_metrics(
                        {
                            **execution,
                            **{f"ocr_{field}": value for field, value in ocr.items()},
                        }
                    )
                else:
                    if ocr_plan is not None:
                        _app_db.set_review_job_ocr(job_id, **ocr)
                    _app_db.set_review_job_execution(
                        job_id,
                        **execution,
                        audit_duration_ms=max(
                            0, int((time.monotonic() - review_started_at) * 1000)
                        ),
                    )
            except Exception:
                # Operational provenance must never replace the review's real
                # success or failure with a telemetry write error.
                logger.warning("Unable to persist review execution provenance", exc_info=True)

    # The walkthrough comment already carries the "more accurate after indexing"
    # nudge for unindexed repos, so we don't post a separate note here — that
    # would repeat on every push.

    logger.info("Review complete for %s", pr_url)

    from mira.models import Severity, build_review_stats
    from mira.outbound_webhooks import (
        REVIEW_COMPLETED,
        REVIEW_HIGH_SEVERITY,
        dispatch_event,
    )

    # A synchronize event may have superseded this SHA while its LLM calls
    # were running. Suppress outbound notifications for superseded jobs.
    if private_delivery_guard and result.needs_publication_on_return is True:
        return "completed_privately"
    if publish_guard is not None and not publish_guard():
        logger.info("Review became stale before publication: %s", pr_url)
        return True

    stats = build_review_stats(result.comments)
    event_data = {
        "repo": repo_full,
        "pr_url": pr_url,
        "number": number,
        "comments": len(result.comments),
        "key_issues": len(result.key_issues),
        "severities": {sev.name.lower(): n for sev, n in stats.items()},
    }
    await dispatch_event(REVIEW_COMPLETED, event_data)
    if any(sev >= Severity.WARNING for sev in stats):
        await dispatch_event(REVIEW_HIGH_SEVERITY, event_data)
    return True


async def run_pr_command(
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    question: str,
    actor: str,
    bot_name: str,
    platform: str = "github",
    pr_title: str = "",
    user_id: int | str | None = None,
) -> None:
    """Platform-neutral handler for an @-mention command on a PR/MR.

    Dispatches help / review / review-rest / free-form Q&A through the provider
    and engine. Shared by the GitHub and GitLab comment handlers.
    """
    repo_full = f"{owner}/{repo}"
    config = load_config()

    command = classify_command(question, [])
    if not await is_command_allowed(
        config,
        command,
        actor,
        provider=provider,
        owner=owner,
        repo=repo,
        user_id=user_id,
    ):
        return

    # Pause/resume/reject have dedicated handlers; never fall through to a
    # paid free-form answer if one is misrouted here.
    if command not in {"review", "review_rest", "help", "ask"}:
        logger.warning("Command %r cannot run through run_pr_command", command)
        return

    from mira.dashboard.models_config import llm_config_for

    llm = create_llm(llm_config_for("review", config.llm))
    indexing_llm = create_llm(llm_config_for("indexing", config.llm))
    security_llm = create_llm(llm_config_for("security", config.llm))

    is_review = command == "review"
    is_review_rest = command == "review_rest"
    is_help = command == "help"

    if is_help:
        pr_info_for_help = await provider.get_pr_info(pr_url)
        await provider.post_comment(pr_info_for_help, _help_message(bot_name))
        logger.info("Help requested on %s by @%s", pr_url, actor)
        return

    if is_review_rest:
        from mira.dashboard.api import _app_db

        progress = _app_db.get_pr_review_progress(owner, repo, number, platform=platform)
        if not progress or not progress.skipped_paths:
            pr_info_for_reply = await provider.get_pr_info(pr_url)
            await provider.post_comment(
                pr_info_for_reply,
                f"> @{actor}: nothing left to review — every file in this "
                "PR has already been covered. 🎉",
            )
            return
        engine = ReviewEngine(
            config=config,
            llm=llm,
            provider=provider,
            bot_name=bot_name,
            indexing_llm=indexing_llm,
            security_llm=security_llm,
        )
        engine._review_only_paths = set(progress.skipped_paths)  # type: ignore[attr-defined]
        if not review_tracker.try_start(repo_full, number, pr_title, pr_url):
            logger.info("Review already in progress for %s, skipping", pr_url)
            return
        logger.info(
            "review-rest on %s by @%s — %d file(s)", pr_url, actor, len(progress.skipped_paths)
        )
        try:
            await engine.review_pr(pr_url)
            review_tracker.complete(repo_full, number)
        except Exception as exc:
            review_tracker.fail(repo_full, number, str(exc))
            raise
    elif is_review:
        engine = ReviewEngine(
            config=config,
            llm=llm,
            provider=provider,
            bot_name=bot_name,
            indexing_llm=indexing_llm,
            security_llm=security_llm,
        )
        if not review_tracker.try_start(repo_full, number, pr_title, pr_url):
            logger.info("Review already in progress for %s, skipping", pr_url)
            return
        logger.info("Re-review triggered for %s by @%s", pr_url, actor)
        try:
            await engine.review_pr(pr_url)
            review_tracker.complete(repo_full, number)
        except Exception as exc:
            review_tracker.fail(repo_full, number, str(exc))
            raise
    else:
        pr_info = await provider.get_pr_info(pr_url)
        diff_text = await provider.get_pr_diff(pr_info)
        messages = build_conversation_prompt(
            question=question,
            diff_text=diff_text,
            pr_title=pr_info.title,
            pr_description=pr_info.description,
        )
        from mira.ai.runtime import for_scenario

        response = await for_scenario(llm, "conversation").complete(messages, json_mode=False)
        await provider.post_comment(pr_info, f"> @{actor} asked: {question}\n\n{response}")
        logger.info("Replied to comment on %s", pr_url)


async def run_thread_reply(
    provider: Any,
    pr_info: Any,
    human_reply: str,
    comment_id: int,
    *,
    original_suggestion: str = "",
    thread_id: str | None = None,
    comment_node_id: str | None = None,
    comment_path: str = "",
    comment_line: int = 0,
    actor: str = "",
    bot_name: str = "miracodeai",
    platform: str = "github",
    user_id: int | str | None = None,
) -> None:
    """Platform-neutral free-form thread reply with intent classification.

    The LLM classifies the human's message and we respond accordingly:
    ``disagreement`` → reply + resolve the thread + record a ``rejected``
    feedback signal (same learning signal as an explicit reject); ``question``
    → answer, leave open; ``agreement`` / ``other`` → acknowledge, leave open.
    """
    config = load_config()
    if not await is_command_allowed(
        config,
        "ask",
        actor,
        provider=provider,
        owner=pr_info.owner,
        repo=pr_info.repo,
        user_id=user_id,
    ):
        return
    llm = create_llm(llm_config_for("indexing", config.llm))
    from mira.ai.runtime import for_scenario

    llm = for_scenario(llm, "thread_reply")
    prompt = _THREAD_REPLY_TEMPLATE.render(
        user_reply=human_reply or "(empty)",
        original_suggestion=original_suggestion,
    )
    # Tool calling forces a schema-valid result — more reliable than parsing
    # free-form JSON. The provider's tenacity decorator retries transient fails.
    try:
        raw = await llm.complete_with_tools(
            messages=[{"role": "user", "content": prompt}],
            tools=[SUBMIT_THREAD_REPLY_TOOL],
            temperature=0.0,
        )
        data = json.loads(strip_think_blocks(strip_code_fences(raw))) if raw else {}
    except Exception as exc:
        logger.warning("Free-form thread reply LLM call failed: %s", exc)
        return

    intent = str(data.get("intent", "other")).lower()
    reply_text = str(data.get("reply", "")).strip()
    if not reply_text:
        logger.warning("Free-form thread reply: empty reply (intent=%s). Skipping.", intent)
        return

    try:
        await provider.reply_to_review_comment(pr_info, comment_id, reply_text)
    except Exception as exc:
        logger.warning("Failed to post thread reply: %s", exc)
        return

    # A free-form disagreement is an implicit ``reject``: resolving the thread
    # and recording feedback must honour the reject policy, not just ``ask``.
    if intent == "disagreement" and await is_command_allowed(
        config,
        "reject",
        actor,
        provider=provider,
        owner=pr_info.owner,
        repo=pr_info.repo,
        user_id=user_id,
    ):
        try:
            tid = thread_id
            if tid is None and comment_node_id:
                tid = await provider.get_thread_id_for_comment(comment_node_id, pr_info)
            if tid:
                await provider.resolve_threads(pr_info, [tid])
        except Exception as exc:
            logger.warning("Failed to resolve disagreement thread: %s", exc)
        try:
            store = _open_store(pr_info.owner, pr_info.repo, platform)
            try:
                store.record_feedback(
                    pr_number=pr_info.number,
                    pr_url=pr_info.url,
                    comment_path=comment_path,
                    comment_line=comment_line,
                    comment_category="",
                    comment_severity="",
                    comment_title="",
                    signal="rejected",
                    actor=actor,
                )
            finally:
                store.close()
        except Exception as fb_err:
            logger.debug("Failed to record disagreement feedback: %s", fb_err)

    logger.info("Thread reply (%s) on %s: %s", intent, pr_info.url, reply_text[:80])


async def run_pr_merged_learning(
    provider: Any,
    pr_info: Any,
    bot_name: str,
    merged_by: str,
    platform: str = "github",
) -> None:
    """Platform-neutral merge-time learning: record accept/reject + human-review
    signals and synthesize rules. Shared by GitHub and GitLab."""
    from mira.providers.formatting import parse_bot_comment_metadata

    owner, repo, number, pr_url = pr_info.owner, pr_info.repo, pr_info.number, pr_info.url
    store = _open_store(owner, repo, platform)
    accepted = 0
    human_recorded = 0
    deterministic_rules = 0
    llm_rules = 0
    try:
        existing = store.list_feedback(limit=2000)
        if any(
            e.signal in ("accepted", "human_review") and e.pr_number == number for e in existing
        ):
            logger.info("PR %s already processed for merge-time learning", pr_url)
            return
        rejected_locations = {
            (e.comment_path, e.comment_line)
            for e in existing
            if e.signal == "rejected" and e.pr_number == number
        }

        try:
            bot_threads = await provider.get_all_bot_threads(pr_info)
        except Exception as exc:
            logger.warning("Failed to fetch bot threads for %s: %s", pr_url, exc)
            bot_threads = []

        bot_events: list[dict] = []
        for thread in bot_threads:
            if (thread.path, thread.line) in rejected_locations:
                continue
            meta = parse_bot_comment_metadata(thread.body)
            if not meta["category"]:
                continue
            bot_events.append(
                {
                    "pr_number": number,
                    "pr_url": pr_url,
                    "comment_path": thread.path,
                    "comment_line": thread.line,
                    "comment_category": meta["category"],
                    "comment_severity": meta["severity"],
                    "comment_title": meta["title"],
                    "signal": "accepted",
                    "actor": merged_by,
                    "pr_author": pr_info.author,
                }
            )

        try:
            human_comments = await provider.get_human_review_comments(pr_info, bot_name)
        except Exception as exc:
            logger.warning("Failed to fetch human review comments for %s: %s", pr_url, exc)
            human_comments = []

        human_events: list[dict] = []
        for hc in human_comments:
            body = (hc.body or "").strip()
            if not body:
                continue
            human_events.append(
                {
                    "pr_number": number,
                    "pr_url": pr_url,
                    "comment_path": hc.path,
                    "comment_line": hc.line,
                    "comment_category": "human_review",
                    "comment_severity": "",
                    "comment_title": body[:2000],
                    "signal": "human_review",
                    "actor": hc.author,
                    "pr_author": pr_info.author,
                }
            )

        if bot_events:
            store.record_bulk_feedback(bot_events)
            accepted = len(bot_events)
        if human_events:
            store.record_bulk_feedback(human_events)
            human_recorded = len(human_events)

        from mira.analysis.feedback import synthesize_from_human_reviews, synthesize_rules

        deterministic_rules = synthesize_rules(store)

        if human_recorded > 0:
            try:
                config = load_config()
                from mira.dashboard.models_config import llm_config_for

                indexing_llm = create_llm(llm_config_for("indexing", config.llm))
                llm_rules = await synthesize_from_human_reviews(store, indexing_llm)
            except Exception as exc:
                logger.warning("LLM rule synthesis failed for %s: %s", pr_url, exc)
    finally:
        store.close()

    logger.info(
        "PR merged %s: recorded %d accepted + %d human review events; "
        "upserted %d deterministic + %d LLM rules",
        pr_url,
        accepted,
        human_recorded,
        deterministic_rules,
        llm_rules,
    )
