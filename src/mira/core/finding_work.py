"""Resume individual finding investigations from the immutable review queue."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import asdict
from functools import partial

from mira.config import load_config
from mira.core import review_limits
from mira.core.citation_recovery import FindingCheckpointUnavailable, FindingTurnYield
from mira.core.passes import _verdict_text
from mira.core.pinned_finding_tree import redact_evidence
from mira.exceptions import ReviewSnapshotChanged
from mira.models import PRInfo, ReviewComment, Severity

logger = logging.getLogger(__name__)

_LEASE_SECONDS = 150
_INVESTIGATION_SECONDS = 480
_WALL_SECONDS = 960
_RECOVERY_SECONDS = 120
_MAX_PROGRESSIVE_TURNS = 3
# Up to 26 pages in two-page slices, plus one bounded recovery.
_MAX_DYNAMIC_TURNS = 14
_MAX_VERIFICATION_LANES = 4
_NEW_PR_VERIFICATION_LANES = 2
_LAST_REVIEW_WORKER_ID = 4
_CAPACITY_REFRESH_SECONDS = 10
_MAX_VERIFICATION_ATTEMPTS = 3
_MAX_CITATION_ATTEMPTS = 2


def safe_finding_literal(value: object, limit: int = 4096) -> str | None:
    """Preserve an optional draft verbatim or omit it entirely."""
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return None
    if (
        any(not ch.isprintable() and ch not in "\n\t" for ch in value)
        or len(value.encode()) > limit
        or re.search(
            r"\[redacted(?:[ _:][^\]]*)?\]|</?details\b|<!--\s*mira[-:]|^[ \t]*(?:`{3,}|~{3,})suggestion\b",
            value,
            re.I | re.M,
        )
        or redact_evidence(value) != value
    ):
        return None
    return value


def queue_records(drafts: list[ReviewComment]) -> dict[str, dict]:
    records = {}
    for draft in drafts:
        record = {
            "path": draft.path,
            "line": draft.line,
            "end_line": draft.end_line,
            "severity": draft.severity.name,
            "category": _verdict_text(draft.category, 80),
            "title": _verdict_text(redact_evidence(draft.title), 240),
            "body": _verdict_text(redact_evidence(draft.body), 12_000),
            "confidence": draft.confidence,
            "source_pass": draft.source_pass,
        }
        identity = json.dumps(record, sort_keys=True, ensure_ascii=False).encode()
        key = hashlib.sha256(identity).hexdigest()
        # Delivery metadata is outside the identity used by existing queues and receipts.
        if suggestion := safe_finding_literal(draft.suggestion):
            record["suggestion"] = suggestion
            if original := safe_finding_literal(draft.existing_code):
                record["existing_code"] = original
        if prompt := safe_finding_literal(draft.agent_prompt):
            record["agent_prompt"] = prompt
        records[key] = record
    return records


def finding_from_record(record: dict) -> ReviewComment:
    severity = record["severity"]
    return ReviewComment(
        path=record["path"],
        line=record["line"],
        end_line=record.get("end_line"),
        severity=Severity[severity.upper()] if isinstance(severity, str) else Severity(severity),
        category=record["category"],
        title=record["title"],
        body=record["body"],
        confidence=record["confidence"],
        suggestion=safe_finding_literal(record.get("suggestion")),
        existing_code=safe_finding_literal(record.get("existing_code")) or "",
        agent_prompt=safe_finding_literal(record.get("agent_prompt")),
        source_pass=record.get("source_pass", "main"),
    )


def allowed_consumers(pr: PRInfo, installation_id: int, names: set[str]) -> set[str]:
    """Apply current installation, visibility and relationship constraints to pinned sources."""
    if not names:
        return set()
    from mira.dashboard.api import _app_db
    from mira.index.relationships import RelationshipStore

    root = _app_db.get_repo(pr.owner, pr.repo, platform="github")
    if not root or root.private is not True or root.installation_id != installation_id:
        return set()
    relations = RelationshipStore()
    try:
        denied = {
            (r.source_repo.casefold(), r.target_repo.casefold())
            for r in relations.list_overrides()
            if r.status == "denied"
        }
    finally:
        relations.close()
    allowed = set()
    target = f"{pr.owner}/{pr.repo}".casefold()
    for name in names:
        owner, sep, repo = name.partition("/")
        if not sep or owner.casefold() != pr.owner.casefold() or name.casefold() == target:
            continue
        if (name.casefold(), target) in denied or (target, name.casefold()) in denied:
            continue
        record = _app_db.get_repo(owner, repo, platform="github")
        if record and record.status == "ready" and record.installation_id == installation_id:
            allowed.add(name)
    return allowed


async def finding_context(
    pr, manifest, config, *, installation_id, exclusions, baseline, trial_arm, bot_name
):
    from mira.core.saved_finding_verifier import FindingVerificationUnavailable, build_finding_scope

    # The inventory already records the consulted pins. Persist their coordinates
    # first, and verify live authorization immediately before opening Git objects.
    refs = [
        *manifest.get("related_context", []),
        *((manifest.get("finding_verification") or {}).get("sources") or []),
    ]
    names = {r["repository"] for r in refs if r.get("repository")}
    try:
        scope = build_finding_scope(config, pr, manifest, exclusions, permitted_repositories=names)
    except FindingVerificationUnavailable:
        scope = build_finding_scope(config, pr, manifest, exclusions)
        scope["missing_consumer_evidence"] = True
    if any(r.get("kind") == "pending" and not r.get("sha") for r in refs):
        scope["missing_consumer_evidence"] = True
    return {
        "pr": {**asdict(pr), "description": "", "title": _verdict_text(pr.title, 300)},
        "job_id": manifest["job_id"],
        "repository": manifest["repository"],
        "pr_number": pr.number,
        "base_sha": pr.base_sha,
        "head_sha": pr.head_sha,
        "installation_id": installation_id,
        "marker_base_sha": pr.base_sha,
        "verification_policy": [
            manifest.get("policy_digest"),
            manifest.get("strategy_revision"),
            manifest.get("audit_generation", 0),
        ]
        if manifest.get("policy_digest")
        else None,
        "bot_name": bot_name,
        "trial_arm": trial_arm if trial_arm != "v4" else "",
        "review_version": manifest.get("review_version") or trial_arm,
        "scope": scope,
        "delivery_mode": "consolidated",
        "baseline": baseline,
    }


def preserve_verified_narrative(
    old: str, replacement: str, head_sha: str, base_sha: str
) -> str | None:
    from mira.core.review_reports import (
        _NARRATIVE_END,
        _NARRATIVE_START,
        audit_comment_marker,
        replace_narrative_section,
    )

    marker = audit_comment_marker(head_sha, base_sha)
    if any(body.partition("\n")[0] != marker for body in (old, replacement)):
        return None
    start, end = "\n" + _NARRATIVE_START + "\n", "\n" + _NARRATIVE_END + "\n"
    if old.count(start) != 1 or old.count(end) != 1:
        return replacement
    previous = old.partition(start)[2].partition(end)[0].splitlines()
    return (
        replace_narrative_section(replacement, head_sha, previous, base_sha=base_sha) or replacement
    )


def rebind_narrative(
    store,
    job_id: int,
    pr: PRInfo,
    comment_id: int,
    manifest_id: str,
    *,
    private_installation: int | None = None,
) -> bool:
    """Bind a saved narrative to its exact public audit and preserve its generated content."""
    with store.transaction(write=True) as cur:
        lock = "" if store.db._backend == "sqlite" else " FOR UPDATE"
        cur.execute(
            store.sql("SELECT status,data FROM ai_review_reports WHERE job_id=?" + lock), (job_id,)
        )
        row = cur.fetchone()
        if not row:
            return False
        status, raw = row
        report = json.loads(raw)
        old_pr = report["pr"]
        fields = ("owner", "repo", "number", "base_sha", "head_sha")
        if any(old_pr[k] != getattr(pr, k) for k in fields):
            return False
        if private_installation is not None and (
            report.get("installation_id") != private_installation
            or report.get("marker_base_sha") != pr.base_sha
            or status == "cancelled"
        ):
            return False
        old_comment = report.get("comment_id")
        from_private = private_installation is not None and old_comment is None
        if not from_private and old_comment != comment_id:
            return False
        if old_comment == comment_id and report.get("coverage_manifest_id") == manifest_id:
            return True
        if from_private:
            report.update(comment_id=comment_id, publication="dashboard")
            if status in {"completed", "partial", "failed"}:
                report["private_terminal_status"] = status
                report["failures"] = 0
                status = "pending"
            # A running private writer adopts this destination at its next durable write.
        elif status == "running":
            status = "pending"  # Fence a writer holding the previous public manifest.
        report["coverage_manifest_id"] = manifest_id
        cur.execute(
            store.sql(
                "UPDATE ai_review_reports SET data=?,summary_data=?,status=?,next_attempt_at=? WHERE job_id=?"
            ),
            (
                json.dumps(report),
                json.dumps(store._review_report_projection(report)),
                status,
                time.time(),
                job_id,
            ),
        )
        return True


async def _describe_confirmed(describe, verdict, renew, remaining):
    """Optional publication work must not change a verdict or extend a claim budget."""
    timeout = min(45.0, remaining) if remaining is not None else 45.0
    if timeout <= 0:
        return None, "timeout"
    task = asyncio.create_task(describe(verdict))
    try:
        await asyncio.wait((task, renew), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not task.done() or task.cancelled():
            return None, "timeout"
        brief = task.result()
        return brief, "matched" if brief else "restricted"
    except Exception as exc:
        logger.info("Optional local explanation unavailable (%s)", type(exc).__name__)
        return None, "unavailable"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def process_claim(
    store, claim, verify, *, meter=None, describe=None, heartbeat=_LEASE_SECONDS / 3
):
    """Keep the lease during inference and discard a late result if ownership changed."""
    keys = (claim["manifest_id"], claim["candidate_key"], claim["claim_token"])
    start = time.monotonic()

    budget = {
        k: claim[k]
        for k in (
            "progressive_turn",
            "progressive_since",
            "progressive_spent_ms",
            "progressive_leased_ms",
            "progressive_queue_ms",
            "turn_started_at",
        )
        if k in claim
    }
    turn = budget.get("progressive_turn", 0)
    dynamic = "progressive_since" in budget and review_limits.dynamic_scaling()
    max_turns = _MAX_DYNAMIC_TURNS if dynamic else _MAX_PROGRESSIVE_TURNS
    progress = {}
    if dynamic:
        claim["verification_progress"] = progress
    recovered = bool(claim.get("recovery_used"))
    now = time.time()
    entered = budget.get("turn_started_at", budget.get("progressive_since", now))
    # Keep the original readiness timestamp for reporting. A worker cannot
    # investigate while parked. Hung calls and live session waits still count
    # against the cumulative lease guard, including after a restart.
    held = (
        budget["progressive_leased_ms"] / 1000 + max(0, now - entered)
        if "progressive_leased_ms" in budget
        else max(0, now - budget.get("progressive_since", now))
    )
    wall_left = _WALL_SECONDS - held
    work_left = (
        _INVESTIGATION_SECONDS
        + (_RECOVERY_SECONDS if dynamic and recovered else 0)
        - budget.get("progressive_spent_ms", 0) / 1000
        - max(0, now - entered)
    )

    def session_elapsed():
        return meter.session_elapsed() if dynamic and meter else 0

    def remaining():
        if "progressive_since" not in budget:
            return None, ""
        elapsed = time.monotonic() - start
        active = work_left - elapsed + session_elapsed()
        if dynamic and wall_left - elapsed <= active:
            return wall_left - elapsed, "wall_deadline"
        return active, "deadline"

    def metrics():
        pair = claim.get("verification_batch")
        grouped = pair.receipt(claim["candidate_key"]) if pair else None
        return {
            **budget,
            **progress,
            **(
                {"session_elapsed_ms": round(session_elapsed() * 1000), "recovery_used": recovered}
                if dynamic
                else {}
            ),
            **({"grouped_verification": grouped} if grouped else {}),
            **(meter.summary() if meter else {}),
            "run_ids": list(meter.runs) if meter else [],
            **({"queue_wait_ms": claim["queue_wait_ms"]} if "queue_wait_ms" in claim else {}),
            "duration_ms": round((time.monotonic() - start) * 1000),
        }

    async def release():
        await asyncio.to_thread(store.release_superseded_finding, *keys, metrics=metrics())

    async def monitor():
        while True:
            await asyncio.sleep(heartbeat)
            if not await asyncio.to_thread(
                store.renew_finding_claim, *keys, lease_seconds=_LEASE_SECONDS
            ):
                return

    latest = review_limits.latest_only()
    if latest and not await asyncio.to_thread(store.finding_claim_is_current, *keys):
        await release()
        return

    async def stop(cause, *, reason="", evidence=None):
        receipt = metrics()
        if dynamic and (
            cause not in {"turns", "pages", "lookups", "wall_deadline", "checkpoint_unavailable"}
            and not recovered
            and turn < max_turns
            and wall_left - (time.monotonic() - start) > 30
            and work_left + _RECOVERY_SECONDS + session_elapsed() > time.monotonic() - start
            and (
                progress.get("saved_pages")
                or progress.get("repair_checkpoint")
                or claim.get("checkpoint_pages")
            )
        ):
            # Only one additional lease. Replayed pages never reset the work allowance.
            await asyncio.to_thread(
                store.retry_finding_verification,
                *keys,
                reason or "Resuming verification from a pinned evidence checkpoint.",
                delay=30,
                metrics={**receipt, "recovery_scheduled": True, "recovery_cause": cause},
            )
            return
        label = (
            {
                "deadline": "active work",
                "wall_deadline": "cumulative worker time",
                "turns": "turn",
                "pages": "page",
                "lookups": "source lookup",
            }.get(cause, cause)
            if dynamic
            else cause
        )
        await asyncio.to_thread(
            store.finish_finding_verification,
            *keys,
            {
                "basis": "missing_context",
                "sources": [],
                **(evidence or {}),
                "disposition": "inconclusive",
                "delivery_scope": "summary",
                "reason": reason
                or f"Automatic investigation stopped at its {label} limit. The claim remains unverified.",
                "question": ""
                if dynamic
                else "Which pinned source line or test resolves the outstanding claim?",
                **({"technical_block": cause} if dynamic else {}),
                "metrics": {**receipt, **({"budget_stop": cause} if not reason else {})},
            },
        )

    deadline, cause = remaining()
    if (deadline is not None and deadline <= 0) or turn > max_turns:
        await stop("turns" if turn > max_turns else cause)
        return
    task = asyncio.create_task(verify())
    renew = asyncio.create_task(monitor())
    try:
        # Recheck at the original work deadline. Session waits extend only the
        # active allowance, never the cumulative cap on time holding a lease.
        while True:
            done, _ = await asyncio.wait(
                (task, renew), timeout=deadline, return_when=asyncio.FIRST_COMPLETED
            )
            if not dynamic:
                break
            deadline, cause = remaining()
            if done or deadline <= 0:
                break
            # A claim entering a session wait with milliseconds of work left
            # must not poll at that frequency. Recheck before accepting any result.
            deadline = min(max(0.1, deadline), wall_left - (time.monotonic() - start))
        if renew in done:
            renew.result()
            if latest:
                await release()
            return
        if latest and not await asyncio.to_thread(store.finding_claim_is_current, *keys):
            await release()
            return
        if not done or (dynamic and deadline <= 0):
            task.cancel()
            await stop(cause)
            return
        try:
            from mira.core.promotion import hold_conflict

            verdict = hold_conflict(claim.get("candidate") or {}, task.result())
            if verdict.get("disposition") not in {"confirmed", "rejected", "inconclusive"}:
                raise ValueError("Unknown finding disposition")
        except FindingTurnYield:
            if turn >= max_turns:
                await stop("turns")
                return
            await asyncio.to_thread(store.yield_finding_verification, *keys, metrics=metrics())
            return
        except Exception as exc:
            if latest and isinstance(exc, ReviewSnapshotChanged):
                await release()
                return
            # Provider exception messages can contain tool input or credentials.
            from mira.core.saved_finding_verifier import (
                FindingCitationMismatch,
                FindingOperationTimeout,
                FindingVerificationUnavailable,
            )

            citation_mismatch = type(exc) is FindingCitationMismatch
            if type(exc) in {
                FindingCheckpointUnavailable,
                FindingCitationMismatch,
                FindingOperationTimeout,
                FindingVerificationUnavailable,
            }:
                reason = _verdict_text(str(exc))
            elif isinstance(exc, TimeoutError):
                reason = "The evidence check reached its time limit."
            else:
                reason = f"Verification attempt failed ({type(exc).__name__})."
            if dynamic:
                failure = "citation_mismatch" if citation_mismatch else "verification_error"
                if isinstance(exc, (TimeoutError, FindingOperationTimeout)):
                    failure = "operation_timeout"
                elif isinstance(exc, FindingCheckpointUnavailable):
                    failure = "checkpoint_unavailable"
                await stop(failure, reason=reason)
                return
            attempt = claim["attempt"] - claim.get("interruptions", 0)
            limit = _MAX_CITATION_ATTEMPTS if citation_mismatch else _MAX_VERIFICATION_ATTEMPTS
            if turn >= _MAX_PROGRESSIVE_TURNS and attempt < limit:
                await stop("turns")
                return
            if attempt >= limit:
                await asyncio.to_thread(
                    store.finish_finding_verification,
                    *keys,
                    {
                        "disposition": "inconclusive",
                        "delivery_scope": "summary",
                        "basis": "missing_context",
                        "reason": f"{reason} Automated verification stopped after {attempt} attempts.",
                        "question": "Which source line or test at the reviewed commit settles this finding?",
                        "sources": [],
                        "metrics": metrics(),
                    },
                )
            else:
                await asyncio.to_thread(
                    store.retry_finding_verification,
                    *keys,
                    reason,
                    delay=30 * 2 ** (attempt - 1),
                    metrics=metrics(),
                )
        else:
            if dynamic and verdict.get("budget_stop") and verdict["disposition"] == "inconclusive":
                await stop(verdict["budget_stop"], evidence=verdict)
                return
            if describe and verdict["disposition"] == "confirmed":
                left, _ = remaining()
                brief, outcome = await _describe_confirmed(describe, verdict, renew, left)
                if renew.done():
                    renew.result()
                    if latest:
                        await release()
                    return
                if latest and not await asyncio.to_thread(store.finding_claim_is_current, *keys):
                    await release()
                    return
                verdict = {**verdict, "public_brief_status": outcome}
                if brief:
                    verdict["public_brief"] = brief
            await asyncio.to_thread(
                store.finish_finding_verification, *keys, {**verdict, "metrics": metrics()}
            )
    finally:
        task.cancel()
        renew.cancel()
        await asyncio.gather(task, renew, return_exceptions=True)


def _finding_scenario(severity: Severity, source_pass: str) -> str:
    return (
        "fix_verification"
        if severity == Severity.BLOCKER or source_pass == "security"
        else "self_critique"
    )


async def _consume_finding(store, app_auth, claim):
    from mira.ai.runtime import FlowProvider, current
    from mira.core.report_delivery import ReportMeter
    from mira.core.saved_finding_verifier import verify_saved_finding
    from mira.dashboard.models_config import llm_config_for
    from mira.llm import create_llm
    from mira.providers.github import GitHubProvider

    runtime = current()
    meter = ReportMeter(runtime.audit_writer) if runtime else None

    local_evidence = []
    explain = None

    async def describe(verdict):
        if explain and local_evidence:
            return await explain(verdict=verdict)
        return None

    async def verify():
        nonlocal explain
        context = claim["context"]
        pr = PRInfo(**context["pr"])
        installation = context["installation_id"]
        provider = GitHubProvider(partial(app_auth.get_installation_token, installation))
        scope = dict(context["scope"])
        related = scope.get("related") or []
        allowed = await asyncio.to_thread(
            allowed_consumers, pr, installation, {r["repository"] for r in related}
        )
        if any(r["repository"] not in allowed for r in related):
            scope["missing_consumer_evidence"] = True
            scope["related"] = [r for r in related if r["repository"] in allowed]
        config = load_config()
        finding = finding_from_record(claim["candidate"])
        scenario = _finding_scenario(finding.severity, finding.source_pass)
        llm = create_llm(llm_config_for(scenario, config.llm))
        indexing = (
            llm
            if isinstance(llm, FlowProvider)
            else create_llm(llm_config_for("indexing", config.llm))
        )
        if isinstance(llm, FlowProvider):
            verifier_worker = claim.get("verifier_worker")
            current_claim = (
                partial(
                    store.finding_claim_is_current,
                    claim["manifest_id"],
                    claim["candidate_key"],
                    claim["claim_token"],
                )
                if review_limits.latest_only()
                else partial(store.finding_group_is_current, claim["manifest_id"])
            )
            llm.shared.update(
                job_id=str(claim["job_id"]),
                # Reuse the managed session reservation without sharing the
                # identity of a worker running the PR's technical review.
                finding_verification=True,
                verification_manifest_id=claim["manifest_id"],
                verification_installation_id=installation,
                verification_conflict=bool(claim["candidate"].get("conflict")),
                verification_candidate_key=claim.get("candidate_key"),
                verification_attempt=claim.get("attempt"),
                verification_progress=claim.get("verification_progress"),
                verification_head_sha=pr.head_sha,
                verification_batch=claim.get("verification_batch"),
                force_full_review=context.get("force_full_review", True),
                verification_policy=context.get("verification_policy"),
                worker=(8 if review_limits.dynamic_scaling() else _LAST_REVIEW_WORKER_ID)
                + verifier_worker
                if verifier_worker is not None
                else None,
                live_trial=context.get("trial_arm"),
                review_strategy=context.get("review_version") or context.get("trial_arm"),
                adaptive_audit=True,
                background=not claim.get("foreground"),
                is_historical=lambda: not current_claim(),
                audit_trace=meter,
                pr_key=f"{pr.owner}/{pr.repo}#{pr.number}",
            )
        if related:
            from mira.core.public_finding_brief import generate_brief

            explain = partial(generate_brief, llm, pr, finding, inspected=local_evidence)
        # One claim can span many source pages and fair inference turns. The
        # verifier bounds individual operations while process_claim renews ownership.
        result = await verify_saved_finding(
            provider,
            pr,
            finding,
            llm=llm,
            indexing_llm=indexing,
            scope=scope,
            reason=claim["candidate"].get("evidence_request", ""),
            **({"local_evidence": local_evidence} if related else {}),
            **(
                {"thread_history": history}
                if (history := claim["candidate"].get("thread_history"))
                else {}
            ),
        )
        if scope.get("missing_consumer_evidence") and result.get("basis") in {
            "caller",
            "public_contract",
        }:
            return {
                **result,
                "disposition": "inconclusive",
                "basis": "missing_context",
                "reason": "A required consumer contract could not be verified at its pinned revision.",
                "question": "Which consumer implementation or test settles this behavior for this revision?",
            }
        return result

    await process_claim(
        store,
        claim,
        verify,
        meter=meter,
        **({"describe": describe} if claim["context"]["scope"].get("related") else {}),
    )


async def _consume_turn(store, app_auth, claim):
    companion = claim.pop("companion", None)
    if companion is None:
        return await _consume_finding(store, app_auth, claim)

    from mira.core.finding_batch import FindingPair

    pair = FindingPair()

    async def consume(item):
        item.update(
            verifier_worker=claim.get("verifier_worker"),
            foreground=claim.get("foreground"),
            verification_batch=pair,
        )
        try:
            await _consume_finding(store, app_auth, item)
        finally:
            # Cached or unresolvable evidence can bypass inference entirely.
            pair.decline()

    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(consume(claim))
            tasks.create_task(consume(companion))
    finally:
        await pair.close()


async def supervise_finding_verification(store, app_auth):
    from mira.ai.runtime import current

    dynamic = review_limits.dynamic_scaling()
    max_regular = 8 if dynamic else _MAX_VERIFICATION_LANES
    capacity_gate = asyncio.Lock()
    capacity_checked = -_CAPACITY_REFRESH_SECONDS
    lane_counts = (load_config().review.codex_parallel_requests, 0)

    def capacity() -> tuple[int, int]:
        runtime = current()
        if runtime is None or not runtime.managed():
            return min(4, load_config().review.codex_parallel_requests), 0
        available = min(max_regular, runtime.finding_verification_capacity())
        if dynamic and runtime.scaling and available:
            # Prepare a bounded number of candidates independently of inference.
            # Reserve one lane for first service when possible.
            total = min(max_regular, runtime.capacity.workers)
            return total, 0
        # These lanes admit evidence work for newly arrived PRs. Managed
        # inference still uses the existing account leases and fair turns.
        return available, _NEW_PR_VERIFICATION_LANES if available and not dynamic else 0

    async def available_lanes() -> tuple[int, int]:
        nonlocal capacity_checked, lane_counts
        async with capacity_gate:
            if time.monotonic() - capacity_checked >= _CAPACITY_REFRESH_SECONDS:
                lane_counts = await asyncio.to_thread(capacity)
                capacity_checked = time.monotonic()
            return lane_counts

    async def lane(slot):
        turns = 0
        new_pr_lane = slot >= max_regular
        while True:
            try:
                if dynamic:
                    regular, _ = await available_lanes()
                    live = current()
                    if slot >= regular or (live is not None and slot >= live.capacity.workers):
                        await asyncio.sleep(3)
                        continue
                # Database session locks bound verification concurrency across replicas.
                async with store.session_lock(f"finding-verification-lane-{slot}"):
                    while True:
                        regular, new_pr = await available_lanes()
                        if dynamic:
                            live = current()
                            if slot >= regular or (
                                live is not None and slot >= live.capacity.workers
                            ):
                                # Release idle session locks when the supervisor scales down.
                                break
                        if slot >= (new_pr + max_regular if new_pr_lane else regular):
                            await asyncio.sleep(3)
                            continue
                        # Additional lanes serve the currently published versions. One
                        # lane gives history a turn and borrows idle time for its backlog.
                        claim = None
                        if dynamic and slot == regular - 1:
                            # Lend the first-service slot when no new PR is due.
                            claim = await asyncio.to_thread(
                                store.claim_finding_verification,
                                lease_seconds=_LEASE_SECONDS,
                                lane="new_current",
                            )
                            if claim:
                                claim["foreground"] = True
                        if not dynamic and slot == 0 and (turns + 1) % 5 == 0:
                            claim = await asyncio.to_thread(
                                store.claim_finding_verification,
                                lease_seconds=_LEASE_SECONDS,
                                lane="history",
                            )
                        if claim is None:
                            claim = await asyncio.to_thread(
                                store.claim_finding_verification,
                                lease_seconds=_LEASE_SECONDS,
                                lane="new_current" if new_pr_lane else "current",
                                **({"group_related": True} if review_limits.verify_fast() else {}),
                            )
                            if claim:
                                claim["foreground"] = True
                        if not dynamic and claim is None and slot == 0:
                            claim = await asyncio.to_thread(
                                store.claim_finding_verification,
                                lease_seconds=_LEASE_SECONDS,
                                lane="history",
                            )
                        if claim is None:
                            await asyncio.sleep(3)
                        else:
                            turns += 1
                            claim["verifier_worker"] = slot + 1
                            await _consume_turn(store, app_auth, claim)
            except Exception as exc:
                logger.warning("Finding verification worker will resume (%s)", type(exc).__name__)
                await asyncio.sleep(5)

    async with asyncio.TaskGroup() as workers:
        for slot in range(max_regular + (0 if dynamic else _NEW_PR_VERIFICATION_LANES)):
            workers.create_task(lane(slot))
