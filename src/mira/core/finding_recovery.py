"""Recover pending decisions from the original immutable review without rerunning its batches."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from functools import partial

from mira.core.batch_checkpoints import V4_REVISION, checkpoint_prefix
from mira.core.finding_work import finding_context, finding_from_record, queue_records
from mira.core.passes import pending_finding_verdict
from mira.core.review_reports import audit_comment_marker
from mira.models import PRInfo, ReviewComment


def restore_candidates(
    rows: list[dict], checkpoint_comments: list[dict], machine_findings: list[ReviewComment]
):
    """Match the recorded claim, not just a file or line. Abort on missing/ambiguous evidence."""
    originals = [finding_from_record(row) for row in checkpoint_comments]
    matches: dict[tuple, dict[str, ReviewComment]] = defaultdict(dict)

    def anchor(row):
        return row["path"], row["line"], row["title"], row["category"]

    for item in [*originals, *machine_findings]:
        row = pending_finding_verdict(item, "")
        key = next(iter(queue_records([item])))
        matches[anchor(row)][key] = item
    restored = []
    for row in rows:
        candidates = matches[anchor(row)]
        if len(candidates) == 1:
            restored.append(next(iter(candidates.values())))
    missing = len(rows) - len(restored)
    if missing:
        raise ValueError(f"{missing} original finding(s) unavailable or ambiguous")
    return restored


def recovery_records(rows, checkpoint_comments, machine_findings):
    from mira.core.passes import _verdict_text
    from mira.core.pinned_finding_tree import redact_evidence

    records = {}
    drafts = restore_candidates(rows, checkpoint_comments, machine_findings)
    for decision, draft in zip(rows, drafts, strict=True):
        key, record = next(iter(queue_records([draft]).items()))
        if decision.get("lookup_status") not in {
            None,
            "not_attempted",
            "not_required",
        } and decision.get("reason"):
            record["evidence_request"] = _verdict_text(redact_evidence(decision["reason"]), 1200)
        records[key] = record
    return records


def checkpoint_comments(manifest: dict, prefix: str, checkpoints: dict) -> list[dict]:
    batches = checkpoints.values()
    if manifest.get("review_version") == "v4":
        # Fresh audits of the same pair share a prefix. The immutable manifest
        # names the precise review and security batches that backed its claims.
        recorded = [("review", row) for row in manifest.get("groups", [])]
        recorded.extend((row.get("stage"), row) for row in manifest.get("pass_batches", []))
        keys = [
            f"{prefix}{stage}:{row['batch_digest']}"
            for stage, row in recorded
            if stage and row.get("batch_digest")
        ]
        batches = [checkpoints[key] for key in dict.fromkeys(keys) if key in checkpoints]
    return [comment for batch in batches for comment in batch.get("comments", [])]


async def recover_pending(
    store, app_auth, config, manifest_id: str, *, check_run_id: int, apply: bool
):
    import httpx

    from mira.core.diff_parser import parse_diff
    from mira.providers.github import _GITHUB_API_URL, _GITHUB_CHECK_RUN_NAME, GitHubProvider
    from mira.security.secrets_scan import scan_secrets

    manifest = await asyncio.to_thread(store.review_coverage, manifest_id)
    if not manifest or manifest.get("platform") != "github":
        raise ValueError("GitHub review manifest unavailable")
    review = await asyncio.to_thread(
        store.rows, "SELECT data FROM ai_review_reports WHERE job_id=?", (manifest["job_id"],)
    )
    if not review:
        raise ValueError("Original delivery unavailable")
    report = json.loads(review[0][0])
    pr = PRInfo(**report["pr"])
    repo = f"{pr.owner}/{pr.repo}"
    if (repo, pr.number, pr.base_sha, pr.head_sha) != tuple(
        manifest[k] for k in ("repository", "pr_number", "base_sha", "head_sha")
    ) or report.get("marker_base_sha") != pr.base_sha:
        raise ValueError("Original delivery and immutable review do not match")
    installation = report["installation_id"]
    provider = GitHubProvider(partial(app_auth.get_installation_token, installation))
    marker = audit_comment_marker(pr.head_sha, pr.base_sha)
    comment_id = await provider.find_bot_comment(pr, marker)
    if not comment_id or comment_id != report.get("comment_id"):
        raise ValueError("Original bot comment could not be verified")
    # Historical backfills require the specific original check, never a new or latest check.
    token = await app_auth.get_installation_token(installation)
    async with httpx.AsyncClient(timeout=12) as client:
        response = await client.get(
            f"{_GITHUB_API_URL}/repos/{repo}/check-runs/{check_run_id}",
            headers=provider._check_run_headers(token),
        )
        response.raise_for_status()
        check = response.json()
    if (
        check.get("id"),
        check.get("head_sha"),
        check.get("name"),
        (check.get("app") or {}).get("slug"),
    ) != (
        check_run_id,
        pr.head_sha,
        _GITHUB_CHECK_RUN_NAME,
        report["bot_name"].removesuffix("[bot]"),
    ):
        raise ValueError("Original check does not belong to this application and revision")
    if existing := await asyncio.to_thread(store.finding_verification_detail, manifest_id):
        if apply:
            await asyncio.to_thread(
                store.attach_finding_delivery,
                manifest_id,
                comment_id=comment_id,
                check_run_id=check_run_id,
            )
        return {
            "manifest": manifest_id,
            "sha": pr.head_sha,
            "existing": True,
            "counts": existing["counts"],
        }
    audit = manifest.get("finding_verification") or {}
    rows = [row for row in audit.get("verdicts", []) if row.get("disposition") == "pending"]
    if not rows:
        raise ValueError("Review has no pending finding candidates")
    defaults = config.review.coverage_defaults.get(repo)
    snapshot = await provider.get_review_snapshot(pr, fallback_exclusions=defaults, archive=True)
    if (
        snapshot.merge_base != manifest["merge_base_sha"]
        or snapshot.policy_digest != manifest["policy_digest"]
    ):
        raise ValueError("Original policy or merge base could not be verified")
    arm = manifest.get("review_version") or (
        "v3" if manifest.get("strategy_revision") not in ("bounded", None) else "v1"
    )
    prefix = checkpoint_prefix(
        arm, pr, installation, revision=manifest.get("strategy_revision") or V4_REVISION
    )
    checkpoints = await asyncio.to_thread(store.load_review_checkpoints, prefix)
    comments = checkpoint_comments(manifest, prefix, checkpoints)
    machine = await scan_secrets((await asyncio.to_thread(parse_diff, snapshot.diff)).files)
    records = recovery_records(rows, comments, machine)
    if len(records) != len(rows):
        raise ValueError(
            "Original verification inventory contains duplicate or incomplete identities"
        )
    batches = manifest.get("pass_batches") or []

    def failed(kind):
        return any(
            row.get("stage", row.get("pass")) == kind and row.get("status") == "failed"
            for row in batches
        )

    context = await finding_context(
        pr,
        manifest,
        config,
        installation_id=installation,
        exclusions=snapshot.exclusions,
        bot_name=report["bot_name"],
        trial_arm=report.get("trial_arm"),
        baseline={
            "failed_chunks": report["technical_counts"]["failed_batches"],
            "total_chunks": len(manifest.get("groups", [])),
            "security_failed": failed("security"),
            "dependency_failed": failed("dependency"),
            "prior_verification_pending": audit.get("prior_inventory") == "unavailable"
            or any(t.get("status") == "unverifiable" for t in audit.get("prior_findings", [])),
        },
    )
    if apply:
        await asyncio.to_thread(store.enqueue_finding_verifications, manifest, context, records)
        await asyncio.to_thread(
            store.attach_finding_delivery,
            manifest_id,
            comment_id=comment_id,
            check_run_id=check_run_id,
        )
    return {
        "manifest": manifest_id,
        "sha": pr.head_sha,
        "recovered": len(records),
        "enqueued": apply,
    }


def main():
    from mira.ai.api import get_store
    from mira.config import load_config, set_global_defaults
    from mira.dashboard.api import _app_db
    from mira.platforms.github.auth import GitHubAppAuth

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest")
    parser.add_argument("--check-run", required=True, type=int)
    parser.add_argument(
        "--apply", action="store_true", help="Enqueue the verified original inventory."
    )
    args = parser.parse_args()
    config = (
        set_global_defaults(os.environ["MIRA_CONFIG"])
        if os.getenv("MIRA_CONFIG")
        else load_config()
    )
    auth = GitHubAppAuth(
        app_id=os.environ["MIRA_GITHUB_APP_ID"], private_key=os.environ["MIRA_GITHUB_PRIVATE_KEY"]
    )
    sys.stdout.write(
        json.dumps(
            asyncio.run(
                recover_pending(
                    get_store(_app_db),
                    auth,
                    config,
                    args.manifest,
                    check_run_id=args.check_run,
                    apply=args.apply,
                )
            )
        )
    )


if __name__ == "__main__":
    main()
