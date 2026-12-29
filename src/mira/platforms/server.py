"""FastAPI webhook server — serves GitHub, GitLab, Forgejo and/or Bitbucket
plus the dashboard UI.

Each platform's events are verified and dispatched by its own module
(``platforms.github.webhook`` / ``platforms.gitlab.webhook``); this file is just
the thin wiring: two symmetric routes (verify → dispatch → response), the
background lifespan, and the dashboard + SPA mount.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from mira.ai.audit import ReviewTrace
from mira.config import MiraConfig, ReviewConfig, load_config
from mira.core.live_trial import Assignment, assigned_job, configured_trial, start_trial
from mira.core.review_limits import dynamic_scaling, latest_only
from mira.exceptions import ReviewBatchHandoff, ReviewCoverageRetry, ReviewSnapshotChanged
from mira.models import PRInfo
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.github.webhook import (
    _verify_signature,
    backfill_missing_indexes,
    dispatch_github_event,
)

logger = logging.getLogger(__name__)

_SAFE_BOT_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")
_REVIEW_CANCEL_POLL_SECONDS = 1.0
_REVIEW_PR_POLL_SECONDS = 30.0
_REVIEW_WORKER_RESTART_SECONDS = 5.0
_REVIEW_WORKER_FAILURE_LIMIT = 60.0


def _watch_review_loop(pulse: threading.Event, stopping: threading.Event) -> None:
    while not stopping.is_set():
        alive = pulse.wait(_REVIEW_WORKER_FAILURE_LIMIT)
        if stopping.is_set():
            return
        if not alive:
            logger.critical("Review event loop is unresponsive; restarting the service")
            os._exit(1)
        pulse.clear()


@asynccontextmanager
async def _review_loop_watchdog() -> AsyncIterator[None]:
    pulse, stopping = threading.Event(), threading.Event()

    async def heartbeat() -> None:
        while True:
            pulse.set()
            await asyncio.sleep(_REVIEW_WORKER_RESTART_SECONDS)

    task = asyncio.create_task(heartbeat())
    threading.Thread(
        target=_watch_review_loop, args=(pulse, stopping), name="mira-review-watchdog", daemon=True
    ).start()
    try:
        yield
    finally:
        stopping.set()
        pulse.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _supervise_review_worker(
    app_auth: GitHubAppAuth, bot_name: str, unavailable: asyncio.Event
) -> None:
    failed_since = None
    while True:
        first_poll = None

        def queue_polled() -> None:
            nonlocal first_poll
            if first_poll is None:
                first_poll = time.monotonic()
            unavailable.clear()

        try:
            await _run_review_worker(app_auth, bot_name, queue_polled)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            logger.warning("Review worker was cancelled unexpectedly; recovering queue")
        except Exception as exc:
            logger.warning("Review worker stopped (%s); recovering queue", type(exc).__name__)
        now = time.monotonic()
        ran_healthy = first_poll is not None and now - first_poll >= _REVIEW_WORKER_RESTART_SECONDS
        unavailable.set()
        if failed_since is None or ran_healthy:
            failed_since = now
        if now - failed_since >= _REVIEW_WORKER_FAILURE_LIMIT:
            # Railway health checks only run during deployment. Exit with an
            # error to let the platform replace this permanently degraded process.
            logger.critical("Review queue recovery timed out; restarting the service")
            os._exit(1)
        await asyncio.sleep(_REVIEW_WORKER_RESTART_SECONDS)


def _review_job_can_continue(
    db: Any, job: Any, info: Any, policy: ReviewConfig, trial_assignment: Assignment | None = None
) -> bool:
    if not db.is_review_job_current(job.id):
        return False
    if info.merged or info.state != "open" or (policy.skip_draft_prs and info.draft):
        reason = "pr_merged" if info.merged else "pr_closed" if info.state != "open" else "pr_draft"
        db.cancel_pr_review_jobs(
            job.owner,
            job.repo,
            job.pr_number,
            reason=reason,
            platform=job.platform,
        )
        return False
    if not info.head_sha:
        raise RuntimeError("GitHub did not return the PR head SHA")
    if info.head_sha != job.head_sha:
        if policy.review_on_synchronize:
            db.enqueue_review_job(
                owner=job.owner,
                repo=job.repo,
                pr_number=job.pr_number,
                head_sha=info.head_sha,
                pr_url=job.pr_url,
                pr_title=info.title,
                installation_id=job.installation_id,
                is_private=bool(job.is_private),
                platform=job.platform,
                defer_seconds=policy.synchronize_debounce_seconds,
                authoritative=True,
                **(
                    {"trial_assignment": trial_assignment, "trial_base": info.base_sha}
                    if trial_assignment
                    else {}
                ),
            )
        db.supersede_review_job(job.id)
        return False
    return True


def _current_only(policy: ReviewConfig, worker: int | None) -> bool:
    return latest_only() or (policy.queue_workers >= 4 and worker in (1, 2, 3))


def _recover_manual_branch(captured: PRInfo, live: PRInfo) -> PRInfo:
    """Legacy manual admissions stored the head commit in the branch field."""
    if (
        captured.platform == live.platform == "github"
        and not captured.from_fork
        and not live.from_fork
        and captured.head_sha
        and captured.head_branch == captured.head_sha
        and (
            captured.owner,
            captured.repo,
            captured.number,
            captured.base_branch,
            captured.base_sha,
            captured.head_sha,
        )
        == (live.owner, live.repo, live.number, live.base_branch, live.base_sha, live.head_sha)
    ):
        return replace(captured, head_branch=live.head_branch)
    return captured


async def _run_cancellable_review(
    db: Any,
    job: Any,
    provider: Any,
    bot_name: str,
    *,
    policy: ReviewConfig | None = None,
    worker: int | None = None,
    trace: ReviewTrace | None = None,
    trial_assignment: Assignment | None = None,
    bot_identity: str | None = None,
) -> bool | Literal["completed_privately", "history_handoff"]:
    from mira.platforms.handlers import PAUSE_LABEL, run_pr_review

    policy = policy or ReviewConfig()
    frozen = getattr(job, "snapshot_data", "")
    if not isinstance(frozen, str):
        frozen = ""
    captured = PRInfo(**json.loads(frozen)) if frozen else None
    if captured and (
        captured.head_sha,
        captured.base_sha,
        captured.owner,
        captured.repo,
        captured.number,
    ) != (job.head_sha, job.base_sha, job.owner, job.repo, job.pr_number):
        raise ValueError("Queue snapshot identity mismatch")

    publication_verified = False
    live_read_verified = False

    def reconcile_version(current: PRInfo, checked_at: float) -> bool:
        nonlocal publication_verified, live_read_verified
        live_read_verified = True
        pair = current.head_sha, current.base_sha
        eligible = (
            current.state == "open"
            and not current.merged
            and not current.draft
            and not current.from_fork
        )
        if eligible and not all(re.fullmatch(r"[a-f0-9]{40}", sha) for sha in pair):
            raise RuntimeError("GitHub did not return the complete review revision")
        same_legacy_head = captured is None and current.head_sha == job.head_sha
        automatic = PAUSE_LABEL not in current.labels and not any(
            re.search(rf"@{re.escape(name)}[ \t]+ignore\b", current.description, re.I)
            for name in (bot_name, bot_identity)
            if name
        )
        successor = None
        if (
            eligible
            and policy.retains_review_versions()
            and (policy.review_on_synchronize or same_legacy_head)
            and (not captured or pair != (captured.head_sha, captured.base_sha))
            and (automatic or (same_legacy_head and job.force_full_review))
        ):
            successor = dict(
                pr_url=job.pr_url,
                pr_title=current.title,
                installation_id=job.installation_id,
                is_private=bool(job.is_private),
                platform=job.platform,
                snapshot_data=json.dumps(asdict(current)),
                review_strategy=policy.exact_review_strategy,
                **(
                    {"trial_assignment": trial_assignment, "trial_base": current.base_sha}
                    if trial_assignment
                    else {}
                ),
            )
        atomic = latest_only() and captured is not None
        accepted = db.observe_review_version(
            job.owner,
            job.repo,
            job.pr_number,
            head=current.head_sha,
            base=current.base_sha,
            eligible=eligible,
            checked_at=checked_at,
            **({"successor": successor} if atomic and successor else {}),
            **({"allow_restore": False} if atomic and not automatic else {}),
            legacy_cancel_reason=(
                "pr_merged"
                if current.merged
                else "pr_closed"
                if current.state != "open"
                else "pr_draft"
                if current.draft
                else ""
            ),
        )
        publication_verified = bool(
            accepted and eligible and captured and pair == (captured.head_sha, captured.base_sha)
        )
        if not atomic and successor and accepted and db.is_review_job_current(job.id):
            db.enqueue_review_job(
                owner=job.owner,
                repo=job.repo,
                pr_number=job.pr_number,
                head_sha=current.head_sha,
                base_sha=current.base_sha,
                version_time=checked_at,
                **successor,
            )
        return accepted

    async def read_live() -> PRInfo | None:
        nonlocal publication_verified, live_read_verified
        try:
            # Keep the poll in the monitor task. On Python 3.11 wait_for
            # may return a just-completed child and lose concurrent shutdown.
            async with asyncio.timeout(10):
                return await provider.get_pr_info(job.pr_url)
        except Exception as exc:
            if captured is None:
                raise
            publication_verified = live_read_verified = False
            logger.warning(
                "Live PR unavailable for frozen review %s (%s); continuing privately",
                job.id,
                type(exc).__name__,
            )
            return None

    checked_at = time.time()
    probe = read_live()
    info = await trace.track("ingestion", probe) if trace else await probe
    if captured:
        if info is not None:
            reconcile_version(info, checked_at)
            if (latest_only() or info.merged) and not db.is_review_job_current(job.id):
                db.complete_review_job_cancellation(job.id)
                return True
            if publication_verified and job.installation_id:
                captured = _recover_manual_branch(captured, info)
        elif job.publish_on_return:
            # The manifest is already durable. Wait for live GitHub before
            # attempting its publication or repeating any inference.
            return "completed_privately"
        # A push, draft or base move can change lanes during the GitHub read.
        # Yield before paying for a batch. Never interrupt an in-flight inference.
        if (
            _current_only(policy, worker) and db.review_historical_delivery_allowed(job.id)
        ) or db.history_should_yield(job.id):
            return False
        info = captured
    elif policy.retains_review_versions() and info is not None:
        # A legacy row has no trustworthy event base. Transfer only the pair
        # GitHub actually returned to the immutable queue before retiring it.
        if not reconcile_version(info, checked_at):
            return False
        db.complete_review_job_cancellation(job.id)
        db.supersede_review_job(job.id)
        return True
    elif info is None or not _review_job_can_continue(db, job, info, policy, trial_assignment):
        db.complete_review_job_cancellation(job.id)
        return True

    snapshot_reconciled = False

    def matches_snapshot(current: Any, checked_at: float) -> bool:
        if captured:
            reconcile_version(current, checked_at)
            return db.is_review_job_current(job.id)
        if not _review_job_can_continue(db, job, current, policy, trial_assignment):
            return False
        if policy.exact_coverage and info.base_sha != current.base_sha:
            db.finish_review_job(
                job.id, error="PR base changed during review", retry=job.chargeable_attempts < 3
            )
            return False
        return True

    async def snapshot_guard() -> bool:
        nonlocal snapshot_reconciled
        checked_at = time.time()
        current = await read_live()
        snapshot_reconciled = (
            not matches_snapshot(current, checked_at)
            if current is not None
            else not db.is_review_job_current(job.id)
        )
        return not snapshot_reconciled

    async def watch() -> None:
        next_pr_check = asyncio.get_running_loop().time() + _REVIEW_PR_POLL_SECONDS
        while db.is_review_job_current(job.id):
            await asyncio.sleep(_REVIEW_CANCEL_POLL_SECONDS)
            if not db.is_review_job_current(job.id):
                return
            if asyncio.get_running_loop().time() >= next_pr_check:
                try:
                    checked_at = time.time()
                    current = await read_live()
                except Exception as exc:
                    logger.warning(
                        "Unable to check PR lifecycle for job %s: %s", job.id, type(exc).__name__
                    )
                else:
                    if current is not None and not matches_snapshot(current, checked_at):
                        return
                if dynamic_scaling() and trace and trace.stalled(time.monotonic()):
                    logger.warning(
                        "Review stalled job=%s worker=%s reason=%s",
                        job.id,
                        worker,
                        trace.stall_reason,
                    )
                    raise ReviewStalled(trace.stall_reason)
                next_pr_check = asyncio.get_running_loop().time() + _REVIEW_PR_POLL_SECONDS

    review = asyncio.create_task(
        run_pr_review(
            provider,
            job.owner,
            job.repo,
            job.pr_number,
            job.pr_url,
            bool(job.is_private),
            bot_name,
            platform=job.platform,
            pr_title=job.pr_title,
            publish_guard=lambda: (
                publication_verified and db.review_publication_allowed(job.id)
                if frozen
                else db.is_review_job_current(job.id)
            ),
            job_id=job.id,
            restore_private_report=bool(getattr(job, "publish_on_return", False)),
            pr_info=info,
            worker=worker,
            trace=trace,
            snapshot_guard=snapshot_guard,
            force_full_review=getattr(job, "force_full_review", False),
            **(
                {"resume_after_capacity": True}
                if getattr(job, "blocked_coverage_stages", 0)
                else {}
            ),
            # The queue resets attempts to zero on review-rest for both arms.
            # Only an explicit fresh audit bypasses an immutable batch result.
            resume_checkpoints=getattr(job, "attempts", 1) > 1
            or not getattr(job, "force_full_review", False),
            handoff_requested=(
                lambda: (
                    (
                        _current_only(policy, worker)
                        and db.review_historical_delivery_allowed(job.id)
                    )
                    or db.history_should_yield(job.id)
                )
            )
            if captured and policy.queue_workers >= 4
            else None,
            installation_id=job.installation_id,
            admitted_strategy=(getattr(job, "review_strategy", "") or "v1") if captured else None,
            audit_generation=getattr(job, "audit_generation", 0),
            **(
                {
                    "adaptive_override": trial_assignment.arm in {"v2", "v3"},
                    "trial_arm": trial_assignment.arm,
                }
                if trial_assignment
                else {}
            ),
            historical_delivery_guard=(
                lambda: live_read_verified and db.review_historical_delivery_allowed(job.id)
            )
            if captured
            else None,
            private_delivery_guard=(lambda: db.is_review_job_current(job.id)) if captured else None,
        )
    )
    monitor = asyncio.create_task(watch())
    try:
        done, _ = await asyncio.wait((review, monitor), return_when=asyncio.FIRST_COMPLETED)
        if monitor in done:
            await monitor
            if not snapshot_reconciled:
                return True
        return await review
    except ReviewBatchHandoff:
        return "history_handoff"
    except ReviewSnapshotChanged:
        return True  # The live-state guard has already reconciled the queue.
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        raise RuntimeError("Review task was cancelled unexpectedly") from None
    finally:
        for task in (review, monitor):
            if not task.done():
                task.cancel()
        await asyncio.gather(review, monitor, return_exceptions=True)
        db.complete_review_job_cancellation(job.id)


class ReviewStalled(RuntimeError):
    """No progress since the last successful operation on the active version."""


async def _run_review_worker(
    app_auth: GitHubAppAuth, bot_name: str, on_poll: Callable[[], None]
) -> None:
    """Own queue recovery once and then run its consumers under the same lease."""
    from mira.ai.api import get_store
    from mira.dashboard.api import _app_db

    async with get_store(_app_db).session_lock("github-review-queue-supervisor"):
        config = load_config()
        if config.review.retains_review_versions():
            _app_db._enable_review_version_keys()
        recovered = _app_db.recover_interrupted_review_jobs()
        if recovered:
            logger.info("Requeued %s interrupted review job(s)", recovered)
        if latest_only():
            logger.info("Latest-only reviews enabled. Displaced revisions retain evidence only.")
        logger.info(
            "Review queue started with %s worker slots and up to %s requests per Codex session",
            config.review.queue_workers,
            config.review.codex_parallel_requests,
        )
        async with asyncio.TaskGroup() as tasks:
            if dynamic_scaling():
                from mira.ai.adaptive_capacity import supervise_capacity
                from mira.platforms.github.reconciliation import ReviewReconciler

                if max(config.review.queue_workers, config.review.codex_parallel_requests) > 4:
                    tasks.create_task(supervise_capacity())
                tasks.create_task(ReviewReconciler(_app_db, app_auth, bot_name).run())
            for worker in range(1, config.review.queue_workers + 1):
                tasks.create_task(
                    _consume_review_jobs(app_auth, bot_name, config, worker=worker, on_poll=on_poll)
                )


async def _consume_review_jobs(
    app_auth: GitHubAppAuth,
    bot_name: str,
    config: MiraConfig,
    *,
    worker: int,
    on_poll: Callable[[], None] | None = None,
) -> None:
    from mira.ai.runtime import current
    from mira.dashboard.api import _app_db
    from mira.exceptions import LLMError, NonRetriableLLMError
    from mira.providers import create_provider

    waiting_for_capacity = False
    claimed = 0
    trial = configured_trial()
    current_only = _current_only(config.review, worker)
    while True:
        if worker > 4:
            active = current()
            if active is None or not active.scaling or worker > active.capacity.workers:
                await asyncio.sleep(3)
                continue
        if worker > 1 and not _app_db.has_claimable_review_jobs(current_only=current_only):
            await asyncio.sleep(1)
            continue
        capacity_waits = _app_db.has_claimable_review_jobs(
            current_only=current_only, waiting_for_capacity=True
        )
        available_stages = 0
        runtime = current()
        if worker > 1 or capacity_waits:
            available = False
            try:
                if runtime is not None and runtime.managed():
                    if capacity_waits:
                        available_stages = await asyncio.to_thread(
                            runtime.available_coverage_stages
                        )
                    if worker > 1:
                        available = bool(available_stages) or (
                            await asyncio.to_thread(runtime.review_capacity) > 0
                        )
            except ValueError:
                # Configuration can change between the assignment and credential reads.
                available_stages = 0
            if worker > 1 and not available:
                if not waiting_for_capacity:
                    logger.info(
                        "Review worker %s waiting for an available managed AI connection", worker
                    )
                    waiting_for_capacity = True
                await asyncio.sleep(_REVIEW_WORKER_RESTART_SECONDS)
                continue
            waiting_for_capacity = False
        # Independent fifth-turn counters can send every consumer to history.
        # In the four-worker pool only the last consumer may borrow either lane.
        prefer_history = (
            worker == 4
            if config.review.queue_workers >= 4
            else bool(
                config.review.retains_review_versions() or config.review.adaptive_audit or trial
            )
            and (claimed + 1) % 5 == 0
        )
        if worker > 4 and (runtime is None or worker > runtime.capacity.workers):
            continue
        job = _app_db.claim_next_review_job(
            prefer_history=prefer_history,
            current_only=current_only,
            available_stages=available_stages,
        )
        if on_poll is not None:
            on_poll()
        if job is None:
            await asyncio.sleep(1)
            continue
        claimed += 1
        if not _app_db.is_review_job_current(job.id):
            # A synchronize event superseded it after it was claimed.
            if latest_only():
                _app_db.complete_review_job_cancellation(job.id)
            continue
        trace = ReviewTrace(runtime.audit_writer, job.id, job.attempts, worker) if runtime else None
        if trace is not None:
            trace.interrupted_attempt = getattr(job, "interrupted_attempt", 0)
        outcome = "failed"
        try:
            provider = create_provider(
                "github", partial(app_auth.get_installation_token, job.installation_id)
            )
            logger.info("Review worker %s claimed job %s", worker, job.id)
            frozen = getattr(job, "snapshot_data", "")
            lookup = (
                trial
                or config.review.adaptive_audit
                or config.review.exact_push_history
                or (isinstance(frozen, str) and frozen)
            )
            assignment = assigned_job(_app_db, job.id) if lookup else None
            policy = config.review
            trial_args = {}
            if assignment:
                policy = policy.model_copy(
                    update={"adaptive_audit": assignment.arm in {"v2", "v3"}}
                )
                trial_args["trial_assignment"] = assignment
            if policy.retains_review_versions() and callable(
                getattr(app_auth, "get_bot_identity", None)
            ):
                trial_args["bot_identity"] = await app_auth.get_bot_identity()
            reviewed = await _run_cancellable_review(
                _app_db,
                job,
                provider,
                bot_name,
                policy=policy,
                worker=worker,
                trace=trace,
                **trial_args,
            )
            if reviewed == "history_handoff":
                outcome = "history_handoff"
                _app_db.defer_busy_review_job(job.id, to_history=True, preserve_attempt=True)
                logger.info(
                    "Review worker %s handed historical job %s back to the queue", worker, job.id
                )
                continue
            if not reviewed:
                # Another SHA may still be completing. Return this job to the
                # queue so the latest revision is not silently dropped.
                outcome = "deferred"
                _app_db.defer_busy_review_job(
                    job.id,
                    to_history=current_only and _app_db.review_historical_delivery_allowed(job.id),
                )
                continue
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except ReviewStalled as exc:
            retry = job.chargeable_attempts < 2
            outcome = "retrying_coverage" if retry else "failed"
            _app_db.finish_review_job(job.id, error=str(exc), retry=retry)
        except ReviewCoverageRetry as exc:
            retry = exc.waiting_for_capacity or job.chargeable_attempts < 3
            if exc.waiting_for_capacity:
                outcome = error = "coverage_waiting_capacity"
            else:
                outcome = "retrying_coverage" if retry else "failed"
                error = "coverage_retry_pending" if retry else "coverage_incomplete"
            _app_db.finish_review_job(
                job.id,
                error=error,
                retry=retry,
                retry_at=exc.retry_at,
                blocked_stages=exc.blocked_stages,
            )
        except NonRetriableLLMError as exc:
            _app_db.finish_review_job(job.id, error=f"{exc.code}: {exc.safe_message}")
            logger.warning("Review job %s failed without retry: %s", job.id, exc.safe_message)
        except LLMError as exc:
            _app_db.finish_review_job(
                job.id,
                error=f"{exc.code}: {exc.safe_message}",
                retry=job.chargeable_attempts < 3,
            )
            logger.warning(
                "Review job %s failed (attempt %s): %s",
                job.id,
                job.attempts,
                exc.code,
            )
        except Exception as exc:  # transient host/provider failure; bounded retry
            _app_db.finish_review_job(
                job.id, error=type(exc).__name__, retry=job.chargeable_attempts < 3
            )
            logger.warning(
                "Review job %s failed (attempt %s): %s", job.id, job.attempts, type(exc).__name__
            )
        else:
            outcome = "completed" if _app_db.is_review_job_current(job.id) else "cancelled"
            if reviewed == "completed_privately":
                _app_db.finish_private_review_job(job.id)
            else:
                _app_db.finish_review_job(job.id)
        finally:
            if latest_only():
                _app_db.complete_review_job_cancellation(job.id)
            if trace is not None:
                trace.finish(outcome)
                await trace.stop_progress()


def _json_status(status: str) -> Response:
    return Response(
        content=f'{{"status": "{status}"}}', status_code=200, media_type="application/json"
    )


def create_app(
    app_auth: GitHubAppAuth | None = None,
    webhook_secret: str | None = None,
    bot_name: str = "miracodeai",
    *,
    gitlab_auth: Any = None,
    gitlab_webhook_secret: str | None = None,
    forgejo_auth: Any = None,
    forgejo_webhook_secret: str | None = None,
    bitbucket_auth: Any = None,
    bitbucket_webhook_secret: str | None = None,
) -> FastAPI:
    """Create the FastAPI app. GitHub (``app_auth`` + ``webhook_secret``) and
    GitLab (``gitlab_auth`` + ``gitlab_webhook_secret``) routes each activate
    only when their creds are supplied, so a deployment can serve one or both.
    """
    if not _SAFE_BOT_NAME.match(bot_name):
        raise ValueError(f"Invalid bot_name {bot_name!r}: must match [a-zA-Z0-9_-]+")

    review_worker_unavailable = asyncio.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        from mira.ai.api import get_store
        from mira.ai.capacity_refresh import maintain_session_limits
        from mira.ai.catalog import maintain_catalogs
        from mira.analysis.thread_learning import supervise_thread_feedback
        from mira.core.finding_delivery import supervise_finding_publication
        from mira.core.finding_threads import supervise_finding_threads
        from mira.core.finding_work import supervise_finding_verification
        from mira.core.report_delivery import supervise_report_delivery
        from mira.dashboard.api import _app_db

        trial = configured_trial() if app_auth is not None else None
        if trial:
            start, end = start_trial(_app_db, trial)
            logger.info(
                "Live review trial %s enrollment timestamps %.0f to %.0f UTC", trial.id, start, end
            )
        policy = load_config().review
        deliver_adaptive = app_auth is not None and policy.uses_feedback_queue(
            trial_active=trial is not None
        )

        # Backfill is a GitHub-installation concept; skip it on GitLab-only.
        backfill_task = (
            asyncio.create_task(backfill_missing_indexes(app_auth))
            if app_auth is not None
            else None
        )
        if backfill_task is not None:
            backfill_task.add_done_callback(
                lambda t: (
                    logger.warning("Backfill failed: %s", t.exception()) if t.exception() else None
                )
            )

        review_worker_task = (
            asyncio.create_task(
                _supervise_review_worker(app_auth, bot_name, review_worker_unavailable)
            )
            if app_auth is not None
            else None
        )
        thread_feedback_task = (
            asyncio.create_task(supervise_thread_feedback(_app_db, app_auth, bot_name))
            if deliver_adaptive
            else None
        )

        report_delivery_task = (
            asyncio.create_task(supervise_report_delivery(get_store(_app_db), app_auth))
            if deliver_adaptive
            else None
        )

        finding_tasks = (
            [
                asyncio.create_task(supervise(get_store(_app_db), app_auth))
                for supervise in (
                    supervise_finding_verification,
                    supervise_finding_publication,
                    supervise_finding_threads,
                )
            ]
            if app_auth is not None
            else []
        )

        # GitLab's equivalent: discover the projects the token can access and
        # register them so they're in the dashboard ready to index up front.
        if gitlab_auth is not None:
            from mira.platforms.gitlab.webhook import backfill_gitlab_projects

            gl_task = asyncio.create_task(backfill_gitlab_projects(gitlab_auth))
            gl_task.add_done_callback(
                lambda t: (
                    logger.warning("GitLab discovery failed: %s", t.exception())
                    if t.exception()
                    else None
                )
            )

        # Forgejo's equivalent: discover repos the token can access and
        # register them so they're in the dashboard ready to index up front.
        if forgejo_auth is not None:
            from mira.platforms.forgejo.webhook import backfill_forgejo_repos

            fj_task = asyncio.create_task(backfill_forgejo_repos(forgejo_auth))
            fj_task.add_done_callback(
                lambda t: (
                    logger.warning("Forgejo discovery failed: %s", t.exception())
                    if t.exception()
                    else None
                )
            )

        # Bitbucket's equivalent: discover the repos the credential can access.
        bb_task = None
        if bitbucket_auth is not None:
            from mira.platforms.bitbucket.webhook import backfill_bitbucket_repos

            bb_task = asyncio.create_task(backfill_bitbucket_repos(bitbucket_auth))
            bb_task.add_done_callback(
                lambda t: (
                    logger.warning("Bitbucket discovery failed: %s", t.exception())
                    if not t.cancelled() and t.exception()
                    else None
                )
            )

        from mira.security.poller import run_forever as run_vuln_poller

        vuln_task = asyncio.create_task(run_vuln_poller())
        vuln_task.add_done_callback(
            lambda t: (
                logger.warning("Vuln poller crashed: %s", t.exception())
                if t.exception() and not t.cancelled()
                else None
            )
        )

        catalog_task = asyncio.create_task(maintain_catalogs(get_store(_app_db)))
        limits_task = asyncio.create_task(maintain_session_limits(get_store(_app_db)))
        try:
            yield
        finally:
            catalog_task.cancel()
            limits_task.cancel()
            for task in finding_tasks:
                task.cancel()
            await asyncio.gather(*finding_tasks, return_exceptions=True)
            if report_delivery_task is not None:
                report_delivery_task.cancel()
                await asyncio.gather(report_delivery_task, return_exceptions=True)
            await asyncio.gather(catalog_task, limits_task, return_exceptions=True)
            if thread_feedback_task is not None:
                thread_feedback_task.cancel()
                await asyncio.gather(thread_feedback_task, return_exceptions=True)
        if backfill_task is not None and not backfill_task.done():
            backfill_task.cancel()
        if review_worker_task is not None and not review_worker_task.done():
            review_worker_task.cancel()
            await asyncio.gather(review_worker_task, return_exceptions=True)
            from mira.ai.runtime import current

            runtime = current()
            if runtime is not None:
                await runtime.audit_writer.close()
        if forgejo_auth is not None and not fj_task.done():
            fj_task.cancel()
        if bb_task is not None and not bb_task.done():
            bb_task.cancel()
        if not vuln_task.done():
            vuln_task.cancel()

    async def reconcile_runs(runtime):
        # Check again after the old container has drained on a rolling deploy.
        delay = 60
        while True:
            try:
                count = await runtime.store.recover_interrupted_runs(runtime.owner_id)
                if count:
                    logger.info("Reconciled %d interrupted inference and audit records", count)
            except Exception:
                logger.warning("Inference reconciliation failed. Will retry.")
            await asyncio.sleep(delay)
            delay = 1800

    @asynccontextmanager
    async def watched_lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if app_auth is not None:
                await stack.enter_async_context(_review_loop_watchdog())
                from mira.ai.runtime import current

                runtime = current()
                if runtime is not None:
                    await stack.enter_async_context(
                        runtime.store.session_lock("runtime:" + runtime.owner_id)
                    )
                    task = asyncio.create_task(reconcile_runs(runtime))

                    async def stop_reconciliation():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

                    stack.push_async_callback(stop_reconciliation)
            await stack.enter_async_context(lifespan(app))
            yield

    app = FastAPI(title="Mira", lifespan=watched_lifespan)
    app.state.review_worker_unavailable = review_worker_unavailable

    @app.get("/health")
    async def health() -> dict[str, str]:
        from mira.dashboard.api import _app_db

        if review_worker_unavailable.is_set():
            raise HTTPException(status_code=503, detail="review queue unavailable")
        try:
            await asyncio.to_thread(_app_db.has_claimable_review_jobs)
        except Exception:
            logger.exception("Health check: database unavailable")
            raise HTTPException(status_code=503, detail="database unavailable") from None
        return {"status": "ok"}

    # `/webhook` is a deprecated alias from before the `/github/webhook` rename.
    @app.post("/github/webhook")
    @app.post("/webhook")
    async def github_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
        if app_auth is None or webhook_secret is None:
            raise HTTPException(status_code=404)
        payload_bytes = await request.body()
        signature = request.headers.get("X-Hub-Signature-256", "")
        if not _verify_signature(payload_bytes, signature, webhook_secret):
            return Response(
                content='{"error": "invalid signature"}',
                status_code=401,
                media_type="application/json",
            )
        event = request.headers.get("X-GitHub-Event", "")
        payload: dict[str, Any] = await request.json()
        status = await dispatch_github_event(event, payload, app_auth, bot_name, background_tasks)
        return _json_status(status)

    if gitlab_auth is not None and gitlab_webhook_secret is not None:
        from mira.platforms.gitlab.webhook import dispatch_gitlab_event, verify_gitlab_token

        @app.post("/gitlab/webhook")
        async def gitlab_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
            token = request.headers.get("X-Gitlab-Token", "")
            if not verify_gitlab_token(token, gitlab_webhook_secret):
                return Response(
                    content='{"error": "invalid token"}',
                    status_code=401,
                    media_type="application/json",
                )
            event = request.headers.get("X-Gitlab-Event", "")
            payload = await request.json()
            status = await dispatch_gitlab_event(
                event, payload, gitlab_auth, bot_name, background_tasks
            )
            return _json_status(status)

    if forgejo_auth is not None and forgejo_webhook_secret is not None:
        from mira.platforms.forgejo.webhook import (
            dispatch_forgejo_event,
            verify_forgejo_signature,
        )

        @app.post("/forgejo/webhook")
        async def forgejo_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
            body = await request.body()
            signature = request.headers.get("X-Forgejo-Signature", "")
            if not verify_forgejo_signature(signature, body, forgejo_webhook_secret):
                return Response(
                    content='{"error": "invalid signature"}',
                    status_code=401,
                    media_type="application/json",
                )
            event = request.headers.get("X-Forgejo-Event", "")
            payload = await request.json()
            status = await dispatch_forgejo_event(
                event, payload, forgejo_auth, bot_name, background_tasks
            )
            return _json_status(status)

    if bitbucket_auth is not None and bitbucket_webhook_secret is not None:
        from mira.platforms.bitbucket.webhook import (
            dispatch_bitbucket_event,
            verify_bitbucket_signature,
        )

        @app.post("/bitbucket/webhook")
        async def bitbucket_webhook(
            request: Request, background_tasks: BackgroundTasks
        ) -> Response:
            body = await request.body()
            signature = request.headers.get("X-Hub-Signature", "")
            if not verify_bitbucket_signature(signature, body, bitbucket_webhook_secret):
                return Response(
                    content='{"error": "invalid signature"}',
                    status_code=401,
                    media_type="application/json",
                )
            event = request.headers.get("X-Event-Key", "")
            payload = await request.json()
            status = await dispatch_bitbucket_event(
                event, payload, bitbucket_auth, bot_name, background_tasks
            )
            return _json_status(status)

    from mira.dashboard.api import register_dashboard

    register_dashboard(app)

    # UI dist resolution order: env override → Docker image path → repo-local.
    ui_dist_env = os.environ.get("MIRA_UI_DIST")
    candidates: list[Path] = []
    if ui_dist_env:
        candidates.append(Path(ui_dist_env))
    candidates.extend(
        [
            Path("/app/ui_dist"),
            Path(__file__).resolve().parents[3] / "ui" / "mira" / "dist",
        ]
    )
    ui_dist = next((p for p in candidates if p.is_dir()), None)

    if ui_dist is not None:
        assets_dir = ui_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        index_html = ui_dist / "index.html"

        ui_root = ui_dist.resolve()

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str) -> Response:
            # Don't let the SPA shell swallow misspelled API/webhook paths.
            if full_path.startswith("api/") or full_path in {"webhook", "health"}:
                raise HTTPException(status_code=404)
            file_path = (ui_dist / full_path).resolve()
            # Keep `..` traversal from escaping the dist dir into arbitrary files.
            if file_path.is_relative_to(ui_root) and file_path.is_file():
                return FileResponse(file_path)
            return FileResponse(index_html)

    return app
