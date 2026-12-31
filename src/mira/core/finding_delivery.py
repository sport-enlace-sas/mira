"""Project durable finding decisions onto the registered audit for their exact revision."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import Counter
from contextlib import AsyncExitStack
from functools import partial

from mira.core.ci_snapshot import read_ci
from mira.core.review_reports import (
    TechnicalVerdict,
    assess_technical_review,
    finding_check_lines,
    finding_counts_text,
    finding_progress_text,
    recover_finding_audit,
    replace_finding_verification,
)
from mira.core.thread_history import verified_discussion_revision
from mira.models import PRInfo, ReviewComment, Severity, ThreadDecision, WalkthroughConfidenceScore
from mira.providers.formatting import format_comment_body
from mira.providers.github import GitHubProvider

logger = logging.getLogger(__name__)
_PUBLICATION_BATCH_SIZE = 2


def _comment(data: dict) -> ReviewComment:
    severity = data.get("severity", "suggestion")
    return ReviewComment(
        path=data["path"],
        line=data.get("line") or 0,
        end_line=data.get("end_line"),
        severity=Severity(severity) if isinstance(severity, int) else Severity.from_str(severity),
        category=data.get("category") or "bug",
        title=data["title"],
        body=data.get("body") or "",
        confidence=data.get("confidence") or 0,
        source_pass=data.get("source_pass") or "main",
    )


def _identity(row: dict) -> tuple:
    return row.get("path"), row.get("line"), " ".join((row.get("title") or "").casefold().split())


def _same_manifest(manifest: dict, detail: dict) -> bool:
    return manifest.get("id") == detail["manifest_id"] and all(
        manifest.get(key) == detail[key]
        for key in ("job_id", "repository", "pr_number", "head_sha", "base_sha")
    )


def project_finding_verification(
    manifest: dict, detail: dict, *, threads: dict | None = None
) -> tuple[dict, TechnicalVerdict]:
    """Overlay an immutable inventory, exposing decisions and selected evidence from each attempt."""
    if not _same_manifest(manifest, detail):
        raise ValueError("Finding verification manifest does not match its registered revision")
    baseline = detail["context"].get("baseline", {})
    original = manifest.get("finding_verification") or {}
    original_rows = original.get("verdicts") or []
    by_anchor = {
        _identity(row): row
        for row in original_rows
        if isinstance(row, dict) and not row.get("candidate_key")
    }
    by_key = {
        row["candidate_key"]: row
        for row in original_rows
        if isinstance(row, dict) and row.get("candidate_key")
    }
    candidate_keys = {item["candidate_key"] for item in detail["items"]}
    threads = threads or {}
    threads_pending = 0
    previous_paths = {f["path"]: f.get("previous_path") for f in manifest.get("files", ())}
    items = detail["items"]
    anchors = Counter(_identity(item["candidate"]) for item in items)
    rows = []
    comments = [
        _comment(row) for row in manifest.get("findings", []) if _identity(row) not in anchors
    ]
    for item in items:
        candidate = item["candidate"]
        anchor = _identity(candidate)
        status = item["status"]
        decision = item.get("verdict") or {}
        row = {
            **by_key.get(item["candidate_key"], by_anchor.get(anchor, {})),
            **{k: candidate.get(k) for k in ("path", "line", "title", "category")},
        }
        # A projection can be refreshed after a recheck. Only the current
        # decision owns the technical outcome and its summary-only routing.
        for field in ("public_brief", "public_brief_status"):
            row.pop(field, None)
            if status == "confirmed" and decision.get(field):
                row[field] = decision[field]
        row.pop("verification_cache", None)
        row.pop("reused_from_sha", None)
        if row.pop("technical_block", None):
            row.pop("delivery_scope", None)
        row.update(
            severity=_comment(candidate).severity.name.lower(),
            stage="durable_verification",
            disposition={"confirmed": "accepted", "rejected": "discarded"}.get(status, "pending"),
            queue_status=status,
            observation=candidate.get("body") or "",
            candidate_key=item["candidate_key"],
            attempt=item["attempt"],
            reason=decision.get("reason") or row.get("reason") or "Waiting for verification.",
            sources=decision.get("sources") or [],
        )
        for key in (
            "thread_history",
            "code_verdict",
            "verification_cache",
            "reused_from_sha",
            "lookup_status",
            "evidence_policy",
            "basis",
            "evidence",
            "inspected_sources",
            "dependency_evidence",
            "reachability",
            "historical_sources",
            "delivery_scope",
            "question",
            "highlights",
        ):
            if key in decision:
                row[key] = decision[key]
        if isinstance(context := decision.get("behavior_context"), dict):
            row["behavior_context"] = {
                k: context[k]
                for k in ("policy", "units", "pages", "test_units", "present_paths", "complete")
                if k in context
            }
        if "artifact_evidence" in decision:
            metadata = ("path", "sha", "size", "oid")
            row["artifact_evidence"] = [
                {k: ref[k] for k in metadata}
                for ref in decision["artifact_evidence"] or []
                if isinstance(ref, dict)
                and ref.get("sha") == manifest["head_sha"]
                and ref.get("repository", manifest["repository"]) == manifest["repository"]
                and all(k in ref for k in metadata)
            ]
        # A removed/renamed line may exist only in the base tree. Prefer the
        # inspected head anchor when it exists; a historical source stays labelled.
        anchors_read = [
            ref
            for ref in (decision.get("inspected_sources") or [])
            if isinstance(ref, dict)
            and str(ref.get("repository") or "").casefold() == manifest["repository"].casefold()
            and ref.get("sha") in {manifest["head_sha"], manifest["base_sha"]}
            and ref.get("path") in {candidate["path"], previous_paths.get(candidate["path"])}
            and ref.get("path")
            and isinstance(ref.get("line"), int)
            and ref["line"] > 0
        ]
        primary = next(
            (
                ref
                for ref in anchors_read
                if ref["sha"] == manifest["head_sha"] and ref.get("kind") == "anchor"
            ),
            None,
        )
        historical = next((ref for ref in anchors_read if ref["sha"] == manifest["base_sha"]), None)
        if location := primary or historical:
            row["anchor"] = {key: location[key] for key in ("repository", "sha", "path", "line")}
        # Before explicit block codes, the worker recorded limits only in the receipt.
        block = decision.get("technical_block") or (decision.get("metrics") or {}).get(
            "budget_stop"
        )
        if status == "inconclusive" and block:
            row.pop("thread_delivery", None)
            row.update(technical_block=block, question="", delivery_scope="summary")
        elif status == "inconclusive" and not row.get("question"):
            row["question"] = (
                f"Which source, test or example verifies the behavior at {candidate['path']}:{candidate['line']}?"
            )
        for key in ("started_at", "finished_at", "next_attempt_at", "error"):
            row.pop(key, None)
            if item.get(key):
                row[key] = item[key]
        if history := item.get("history"):
            metric_fields = (
                "duration_ms",
                "queue_wait_ms",
                "session_wait_ms",
                "session_elapsed_ms",
                "inference_ms",
                "progressive_turn",
                "progressive_spent_ms",
                "progressive_since",
                "saved_pages",
                "reused_pages",
                "page_fingerprint",
                "failed_page",
                "recovery_used",
                "recovery_scheduled",
                "recovery_cause",
                "budget_stop",
                "input_tokens",
                "output_tokens",
                "tokens_partial",
                "models",
                "run_ids",
            )
            row["history"] = [
                {
                    **{
                        k: attempt[k]
                        for k in (
                            "attempt",
                            "started_at",
                            "finished_at",
                            "outcome",
                            "error",
                            "trace_id",
                        )
                        if attempt.get(k) is not None
                    },
                    "metrics": {
                        k: attempt["metrics"][k]
                        for k in metric_fields
                        if (attempt.get("metrics") or {}).get(k) is not None
                    },
                }
                for attempt in history
            ]
        if status == "confirmed" or (
            status == "inconclusive" and not block and decision.get("delivery_scope") != "summary"
        ):
            receipt = threads.get(item["candidate_key"]) or {"status": "queued"}
            thread = {
                k: receipt[k]
                for k in ("status", "surface", "attempt", "next_attempt_at", "error")
                if k in receipt
            }
            surface = receipt.get("surface")
            ident = receipt.get("review_id" if surface == "review_summary" else "comment_id")
            if receipt.get("status") in {"posted", "existing"} and type(ident) is int and ident > 0:
                anchor_type = {
                    "review_summary": "pullrequestreview-",
                    "issue_comment": "issuecomment-",
                }.get(surface, "discussion_r")
                thread["url"] = (
                    f"https://github.com/{manifest['repository']}/pull/{manifest['pr_number']}#{anchor_type}{ident}"
                )
            match = decision.get("thread_history") or {}
            if (
                match.get("reuse")
                and receipt.get("status") in {"existing", "posted"}
                and match.get("pr_number") == manifest["pr_number"]
                and verified_discussion_revision(
                    match, manifest["repository"], manifest["base_sha"], manifest["head_sha"]
                )
                and ("verified_head" not in match or receipt.get("status") == "existing")
                and receipt.get("thread_id") == match.get("thread_id")
                and receipt.get("comment_id") == match.get("comment_id")
                and thread.get("url")
            ):
                thread["linked"] = True
            if thread["status"] in {"queued", "running"}:
                threads_pending += 1
            row["thread_delivery"] = thread
        # Two drafts may share a location and title but describe different claims.
        # Retain the original title in the receipt and disambiguate the public list.
        if anchors[anchor] > 1:
            reference = hashlib.sha256(item["candidate_key"].encode()).hexdigest()[:8]
            row["candidate_label"] = f"{row['title']} ({reference})"
        rows.append(row)
        if status == "confirmed":
            comments.append(
                _comment({**candidate, "title": row.get("candidate_label", row["title"])})
            )

    other_rows = [
        row
        for row in original_rows
        if (
            row["candidate_key"] not in candidate_keys
            if row.get("candidate_key")
            else _identity(row) not in anchors
        )
    ]
    previous = original.get("prior_findings") or []
    prior = []
    for row in previous:
        prior.append(
            ThreadDecision(
                thread_id=row["thread_id"],
                path=row["path"],
                line=row["line"],
                body=format_comment_body(_comment(row)),
                fixed=row["status"] == "fixed_by_code",
                status=row["status"],
                evidence=row.get("reason") or "",
                sources=tuple(row.get("sources") or ()),
            )
        )
    counts = detail["counts"]
    prior_pending = any(
        row.get("status") == "unverifiable" and not row.get("previously_resolved")
        for row in previous
    )
    verification_pending = bool(
        counts["queued"]
        or counts["running"]
        or counts["inconclusive"]
        or prior_pending
        or baseline.get("prior_verification_pending")
        or original.get("prior_inventory") == "unavailable"
        or any(row.get("disposition") == "pending" for row in other_rows)
    )
    projected = {
        **manifest,
        "finding_verification": {**original, "verdicts": [*other_rows, *rows]},
        "verification_pending": verification_pending,
        "finding_queue": {
            k: detail[k]
            for k in ("counts", "generation", "published_generation", "publication_error")
            if k in detail
        },
    }
    promotion = manifest.get("promotion_review") or {}
    if promotion.get("conflicts"):
        cleared = {item["candidate_key"] for item in items if item["status"] == "rejected"}
        projected["promotion_review"] = {
            **promotion,
            "conflicts": [
                c for c in promotion["conflicts"] if c.get("candidate_key") not in cleared
            ],
        }
    projected["finding_queue"]["technical_blocks"] = sum(
        bool(row.get("technical_block")) for row in rows
    )
    projected["finding_queue"]["threads_pending"] = threads_pending
    projected["finding_queue"]["retrying"] = sum(
        item["status"] == "queued" and item["attempt"] > 0 and bool(item.get("error"))
        for item in detail["items"]
    )
    projected["finding_queue"]["has_github_target"] = not detail.get("superseded_by") and bool(
        detail.get("comment_id") or detail.get("check_run_id")
    )
    verdict = assess_technical_review(
        {
            **projected,
            "finding_verification": {
                **projected["finding_verification"],
                "verdicts": [
                    *other_rows,
                    *({**row, "title": row.get("candidate_label", row["title"])} for row in rows),
                ],
            },
        },
        comments=comments,
        prior=prior,
        held=[],
        previously_resolved={
            row["thread_id"] for row in previous if row.get("previously_resolved")
        },
        failed_chunks=baseline.get("failed_chunks", 0),
        total_chunks=baseline.get("total_chunks", 0),
        security_failed=bool(baseline.get("security_failed")),
        dependency_failed=bool(baseline.get("dependency_failed")),
        failure_notice=baseline.get("failure_notice") or "",
        walkthrough_confidence=WalkthroughConfidenceScore(**baseline["walkthrough_confidence"])
        if baseline.get("walkthrough_confidence")
        else None,
    )
    projected["technical_verdict"] = verdict.record()
    projected["findings"] = [
        {
            "path": c.path,
            "line": c.line,
            "title": c.title,
            "body": c.body,
            "category": c.category,
            "source_pass": c.source_pass,
            "severity": c.severity.name.lower(),
        }
        for c in verdict.new_findings(comments)
    ]
    return projected, verdict


def finding_check(manifest: dict, verdict: TechnicalVerdict, baseline: dict) -> dict:
    counts = manifest["finding_queue"]["counts"]
    blocked = manifest["finding_queue"].get("technical_blocks", 0)
    if (
        baseline.get("total_chunks")
        and baseline.get("failed_chunks", 0) >= baseline["total_chunks"]
    ):
        conclusion, title = "failure", "Code Review Failed"
    elif (
        not manifest["complete"]
        or baseline.get("failed_chunks")
        or baseline.get("security_failed")
        or baseline.get("dependency_failed")
        or baseline.get("failure_notice")
        or not manifest["counts"].get("reviewed")
    ):
        conclusion, title = "neutral", "Code Review Incomplete"
    elif counts.get("queued") or counts.get("running"):
        conclusion, title = None, "Verifying findings"
    elif blocked:
        conclusion, title = "neutral", "Verification blocked"
    elif counts.get("inconclusive"):
        conclusion, title = "neutral", "Questions for review"
    elif manifest["verification_pending"]:
        conclusion, title = "neutral", "Code Review Incomplete"
    elif any(verdict.groups[key] for key in ("new", "prior", "pending")):
        conclusion, title = "neutral", "Code Review Completed with Findings"
    elif not verdict.approval_allowed:
        conclusion, title = "neutral", "Human review required"
    else:
        conclusion, title = "success", "Code Review Complete"
    return {
        "conclusion": conclusion,
        "title": title,
        "summary": f"{verdict.approval_label}. Advisory review for `{manifest['head_sha']}`. {finding_progress_text(counts, blocked)} · {finding_counts_text(counts, blocked)}.",
        "details": "\n".join(finding_check_lines(manifest, verdict, byte_budget=40000)),
    }


def audit_comment_lock(pr: PRInfo, comment_id: int) -> str:
    """Serialize independent read/modify/write operations on this GitHub comment."""
    return (
        f"github-audit-comment:{pr.owner.casefold()}/{pr.repo.casefold()}:{pr.number}:{comment_id}"
    )


async def publish_finding_verification(
    store, detail: dict, provider: GitHubProvider, expected_app: str
) -> None:
    manifest_id = detail["manifest_id"]
    generation = detail["generation"]
    try:
        ctx = detail["context"]
        pr = PRInfo(**ctx["pr"])
        if (
            pr.platform != "github"
            or f"{pr.owner}/{pr.repo}" != detail["repository"]
            or (pr.number, pr.base_sha, pr.head_sha)
            != (detail["pr_number"], detail["base_sha"], detail["head_sha"])
        ):
            raise ValueError("finding_revision_mismatch")
        comment_id = detail.get("comment_id")
        # A retry or another worker may have finished a newer projection before this lock.
        version_lock = f"finding-publication:{detail['job_id']}:{pr.base_sha}:{pr.head_sha}"
        async with store.session_lock(version_lock), AsyncExitStack() as held:
            if comment_id:
                await held.enter_async_context(
                    store.session_lock(audit_comment_lock(pr, comment_id))
                )
            current = await asyncio.to_thread(store.finding_verification_detail, manifest_id)
            if not current or current["published_generation"] >= generation:
                return
            if current["generation"] != generation:
                await asyncio.to_thread(store.release_finding_publication, manifest_id, generation)
                return
            if (current.get("comment_id"), current.get("check_run_id")) != (
                comment_id,
                detail.get("check_run_id"),
            ):
                return

            def allowed():
                return store.is_finding_publication_current(
                    manifest_id, generation
                ) and store.review_report_delivery_allowed(current["job_id"], ctx)

            if not await asyncio.to_thread(
                store.is_finding_publication_current, manifest_id, generation
            ):
                await asyncio.to_thread(store.release_finding_publication, manifest_id, generation)
                return
            if not await asyncio.to_thread(
                store.review_report_delivery_allowed, current["job_id"], ctx
            ):
                await asyncio.to_thread(
                    store.mark_finding_publication,
                    manifest_id,
                    generation,
                    error="audit_cancelled_or_replaced",
                    delay=3600,
                )
                return
            raw = await asyncio.to_thread(store.review_coverage, manifest_id)
            threads = await asyncio.to_thread(store.finding_thread_deliveries, manifest_id)
            projected, verdict = project_finding_verification(raw, current, threads=threads)
            baseline = ctx.get("baseline", {})
            if not expected_app and (comment_id or current.get("check_run_id")):
                raise ValueError("audit_app_identity_unavailable")
            errors = []
            exact_check = False
            if comment_id:
                projected = {**projected, "_ci_status": await read_ci(provider, pr)}

                def rewrite(body):
                    if not allowed():
                        return None
                    marker_base = ctx.get("marker_base_sha", "")
                    updated = replace_finding_verification(
                        body, projected, verdict, base_sha=marker_base, baseline=baseline
                    )
                    if updated is not None:
                        return updated
                    predecessors = store.finding_predecessor_manifest_ids(
                        manifest_id, comment_id=comment_id
                    )
                    return recover_finding_audit(
                        body,
                        projected,
                        verdict,
                        base_sha=marker_base,
                        baseline=baseline,
                        bot_name=expected_app,
                        original_placeholder=comment_id == ctx.get("initial_comment_id"),
                        predecessor_ids=tuple(predecessors),
                    )

                try:
                    edited = await provider.edit_audit_comment(
                        pr, comment_id, rewrite, expected_author=expected_app, can_publish=allowed
                    )
                    if edited is False:
                        errors.append("audit_comment_mismatch")
                    elif edited:
                        from mira.core.finding_work import rebind_narrative

                        await asyncio.to_thread(
                            rebind_narrative, store, current["job_id"], pr, comment_id, manifest_id
                        )
                except Exception as exc:
                    errors.append(type(exc).__name__)
            if current.get("check_run_id") and not current.get("check_cancelled"):
                if not await asyncio.to_thread(allowed):
                    raise ValueError("audit_cancelled_or_replaced")
                output = finding_check(projected, verdict, baseline)
                check_outcome = await provider.update_audit_check(
                    pr,
                    current["check_run_id"],
                    expected_app=expected_app,
                    can_publish=allowed,
                    finding_progress=True,
                    **output,
                )
                if not check_outcome:
                    errors.append("audit_check_mismatch")
                elif output["conclusion"] is not None:
                    exact_check = check_outcome is True
                    await asyncio.to_thread(
                        store.settle_finding_check, manifest_id, current["check_run_id"]
                    )
            if not await asyncio.to_thread(
                store.is_finding_publication_current, manifest_id, generation
            ):
                await asyncio.to_thread(store.release_finding_publication, manifest_id, generation)
                return
            if errors:
                await asyncio.to_thread(
                    store.mark_finding_publication,
                    manifest_id,
                    generation,
                    error=",".join(errors),
                    delay=30,
                )
                return
            delivered = await asyncio.to_thread(
                store.mark_finding_publication, manifest_id, generation
            )
            if (
                delivered
                and current.get("check_run_id")
                and not current.get("check_cancelled")
                and exact_check
            ):
                from mira.core.review_milestones import record_publication

                await record_publication(
                    store,
                    projected,
                    current["check_run_id"],
                    output["conclusion"],
                    checks_complete=not any(
                        baseline.get(k)
                        for k in (
                            "failed_chunks",
                            "security_failed",
                            "dependency_failed",
                            "failure_notice",
                        )
                    ),
                )
    except Exception as exc:
        reason = (
            str(exc)
            if isinstance(exc, ValueError) and str(exc).startswith("audit_")
            else type(exc).__name__
        )
        logger.warning(
            "Could not publish finding decisions for manifest %s (%s)", manifest_id, reason
        )
        await asyncio.to_thread(
            store.mark_finding_publication, manifest_id, generation, error=reason, delay=30
        )


async def _close_abandoned_finding_check(store, app_auth, check):
    manifest, run, ctx, reason = check
    pr = PRInfo(**ctx["pr"])
    lock = f"finding-publication:{ctx['job_id']}:{pr.base_sha}:{pr.head_sha}"
    async with store.session_lock(lock):

        def abandoned():
            return bool(store.abandoned_finding_checks((manifest, run)))

        if not await asyncio.to_thread(abandoned):
            return
        try:
            provider = GitHubProvider(
                partial(app_auth.get_installation_token, ctx["installation_id"])
            )
            updated = await provider.update_audit_check(
                pr,
                run,
                expected_app=await app_auth.get_bot_identity()
                or await app_auth.get_app_slug()
                or "",
                conclusion="neutral",
                title=f"Code Review {reason.capitalize()}",
                summary="The original audit was cancelled."
                if reason == "cancelled"
                else "A newer audit now reports the findings for this revision.",
                details="",
                can_publish=abandoned,
                only_if_open=True,
            )
        except Exception as exc:
            logger.warning("Could not close finding check %s (%s)", run, type(exc).__name__)
            updated = False
        await asyncio.to_thread(
            store.settle_finding_check,
            manifest,
            run,
            retry=not updated,
            cancelled=reason == "cancelled",
        )


async def supervise_finding_publication(store, app_auth) -> None:
    async def deliver(detail: dict, expected_app: str) -> None:
        provider = GitHubProvider(
            partial(app_auth.get_installation_token, detail["context"]["installation_id"])
        )
        await publish_finding_verification(store, detail, provider, expected_app)

    expected_app = ""
    while True:
        try:
            await asyncio.to_thread(store.recover_finding_delivery_targets, limit=10)
            for check in await asyncio.to_thread(store.abandoned_finding_checks):
                await _close_abandoned_finding_check(store, app_auth, check)
            if not expected_app:
                expected_app = (
                    await app_auth.get_bot_identity() or await app_auth.get_app_slug() or ""
                )
                if not expected_app:
                    await asyncio.sleep(10)
                    continue
            pending = await asyncio.to_thread(
                store.pending_finding_publications, limit=_PUBLICATION_BATCH_SIZE
            )
            results = await asyncio.gather(
                *(deliver(detail, expected_app) for detail in pending), return_exceptions=True
            )
            for detail, result in zip(pending, results, strict=True):
                if isinstance(result, Exception):
                    logger.warning(
                        "Finding publication will retry for manifest %s (%s)",
                        detail["manifest_id"],
                        type(result).__name__,
                    )
        except Exception as exc:
            logger.warning("Finding publication temporarily unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(2)
