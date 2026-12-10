"""Deliver a verified finding or an explicit human question as its own PR conversation."""

from __future__ import annotations

import asyncio
import logging
import re
from functools import partial

import httpx

from mira.core.finding_work import finding_from_record
from mira.core.pinned_finding_tree import redact_evidence
from mira.core.review_reports import _github_source, _public_prose
from mira.models import PRInfo, ReviewComment
from mira.providers.github import _GITHUB_API_URL, GitHubProvider
from mira.providers.github_finding_threads import deliver_thread

logger = logging.getLogger(__name__)


def _local_source(pr: PRInfo, ref: dict) -> str:
    own = f"{pr.owner}/{pr.repo}"
    line = ref.get("line")
    sha = pr.base_sha if ref.get("kind") == "historical" else pr.head_sha
    if (
        str(ref.get("repository", "")).casefold() != own.casefold()
        or ref.get("sha") != sha
        or not isinstance(ref.get("path"), str)
        or not ref["path"].isprintable()
        or redact_evidence(ref["path"]) != ref["path"]
        or type(line) is not int
    ):
        return ""
    link = _github_source(own, sha, ref["path"], line)
    return f"Historical BASE · {link}" if link and ref.get("kind") == "historical" else link


def finding_thread_body(
    pr: PRInfo, candidate: ReviewComment, verdict: dict, *, external_context: bool
) -> str:
    status = verdict["disposition"]
    if status not in {"confirmed", "inconclusive"}:
        raise ValueError("Only confirmed findings or human questions have conversations.")
    confirmed = status == "confirmed"
    own = f"{pr.owner}/{pr.repo}"
    private = external_context or any(
        isinstance(ref, dict)
        and ref.get("repository")
        and str(ref["repository"]).casefold() != own.casefold()
        for ref in [*(verdict.get("sources") or []), *(verdict.get("inspected_sources") or [])]
    )

    def prose(value, limit):
        return _public_prose(redact_evidence(str(value or "")), limit)

    title = "Cross-repository finding" if private else prose(candidate.title, 240)
    lines = [
        f"**{title}**",
        "",
        "**Confirmed finding**" if confirmed else "**Human verification needed**",
    ]
    if private:
        lines.extend(
            [
                "",
                "The assessment uses restricted evidence. A maintainer can inspect the details in the authenticated review.",
            ]
        )
        question = "Which local guard, test or allowed input verifies the behavior at the highlighted location?"
    else:
        lines.extend(["", prose(verdict.get("reason") or candidate.body, 1000)])
        question = prose(
            verdict.get("question")
            or f"Which source or test settles {candidate.title} at {candidate.path}:{candidate.line}?",
            800,
        )
    if not confirmed:
        lines.extend(["", question])
    anchors = []
    if verdict.get("anchor_side", "RIGHT") == "RIGHT":
        anchors.append(
            {
                "repository": own,
                "sha": pr.head_sha,
                "path": verdict.get("anchor_path") or candidate.path,
                "line": candidate.line,
            }
        )
    links = [
        _local_source(pr, row)
        for row in [
            *anchors,
            *(verdict.get("sources") or []),
            *(verdict.get("historical_sources") or []),
        ]
        if isinstance(row, dict)
    ]
    seen = set()
    for row in verdict.get("highlights") or []:
        if not isinstance(row, dict) or not (link := _local_source(pr, row)):
            continue
        quote = row.get("quote")
        if (
            not isinstance(quote, str)
            or not quote.strip()
            or len(quote) > 240
            or not quote.isprintable()
            or "[redacted]" in quote
            or redact_evidence(quote) != quote
            or link in seen
        ):
            continue
        fence = chr(96) * max([3] + [len(run) + 1 for run in re.findall(chr(96) + "+", quote)])
        lines.extend(["", link, "", fence, quote, fence])
        seen.add(link)
        if len(seen) == 3:
            break
    for link in dict.fromkeys(links):
        if link and link not in seen:
            lines.extend(["", link])
    lines.extend(["", "Reply here with the relevant evidence or correction."])
    return "\n".join(lines)


async def process_finding_thread(store, app_auth, claim):
    keys = claim["manifest_id"], claim["candidate_key"], claim["claim_token"]
    ctx = claim["context"]
    try:
        pr = PRInfo(**ctx["pr"])
        if (f"{pr.owner}/{pr.repo}", pr.number, pr.base_sha, pr.head_sha) != tuple(
            claim[key] for key in ("repository", "pr_number", "base_sha", "head_sha")
        ):
            raise ValueError("Invalid finding thread revision.")
        verdict = claim["verdict"]
        if verdict.get("disposition") != claim["status"]:
            raise ValueError("Inconsistent finding status.")

        def allowed():
            return store.is_finding_thread_current(*keys) and store.review_report_delivery_allowed(
                claim["job_id"], ctx
            )

        async def current():
            return await asyncio.to_thread(allowed)

        async with store.session_lock("finding-thread:" + claim["marker"]):
            if not await current():
                await asyncio.to_thread(
                    store.finish_finding_thread, *keys, {"status": "superseded"}
                )
                return
            manifest = await asyncio.to_thread(store.review_coverage, keys[0])
            if (
                not manifest
                or manifest.get("id") != claim["manifest_id"]
                or any(
                    manifest.get(key) != claim[key]
                    for key in ("job_id", "repository", "pr_number", "base_sha", "head_sha")
                )
            ):
                raise ValueError("Original review evidence unavailable.")
            related = [
                *(manifest.get("related_context") or []),
                *((manifest.get("finding_verification") or {}).get("sources") or []),
            ]
            external = any(
                isinstance(ref, dict)
                and ref.get("path")
                and ref.get("kind") != "pending"
                and str(ref.get("repository") or "").casefold() != claim["repository"].casefold()
                for ref in related
            )
            record = claim["candidate"].get("comment", claim["candidate"])
            candidate = finding_from_record(record)
            anchor_path = verdict.get("anchor_path") or candidate.path
            body = finding_thread_body(pr, candidate, verdict, external_context=external)
            author = await app_auth.get_bot_identity() or await app_auth.get_app_slug() or ""
            provider = GitHubProvider(
                partial(app_auth.get_installation_token, ctx["installation_id"])
            )
            headers = provider._check_run_headers(await provider._resolve_token())
            same_file = [
                r["line"]
                for r in [*(verdict.get("sources") or []), *(verdict.get("highlights") or [])]
                if isinstance(r, dict)
                and r.get("sha") == pr.head_sha
                and r.get("path") == anchor_path
                and _local_source(pr, r)
            ]
            changed = [
                row["path"]
                for row in manifest.get("files") or []
                if isinstance(row, dict)
                and row.get("status") == "reviewed"
                and row.get("path")
                and row["path"] != anchor_path
            ]
            connected = [
                r["path"]
                for r in verdict.get("sources") or []
                if isinstance(r, dict)
                and r.get("sha") == pr.head_sha
                and r.get("path") in changed
                and _local_source(pr, r)
            ]
            alternative = next(iter(connected), "")
            async with httpx.AsyncClient(
                base_url=_GITHUB_API_URL.rstrip("/") + "/", headers=headers, timeout=20
            ) as client:
                receipt = await deliver_thread(
                    client,
                    pr,
                    candidate,
                    claim["marker"],
                    body,
                    expected_app=author,
                    can_publish=current,
                    reuse_confirmed=claim["status"] == "confirmed",
                    file_anchor_line=next(iter(same_file), None),
                    alternative_file=alternative,
                    anchor_side=verdict.get("anchor_side", "RIGHT"),
                    anchor_path=anchor_path,
                )
            if receipt.get("surface") in {"inline", "file"} and receipt.get("comment_node_id"):
                thread_id = await provider.get_thread_id_for_comment(receipt["comment_node_id"], pr)
                if thread_id:
                    receipt["thread_id"] = thread_id
            await asyncio.to_thread(store.finish_finding_thread, *keys, receipt)
    except Exception as exc:
        # Do not persist a remote response, original candidate or token in operational errors.
        await asyncio.to_thread(
            store.retry_finding_thread,
            *keys,
            f"Thread delivery failed ({type(exc).__name__}).",
            delay=min(3600, 30 * 2 ** min(7, max(0, claim["attempt"] - 1))),
        )


async def supervise_finding_threads(store, app_auth):
    while True:
        try:
            claim = await asyncio.to_thread(store.claim_finding_thread, lease_seconds=300)
            if claim is not None:
                await process_finding_thread(store, app_auth, claim)
                continue
        except Exception as exc:
            logger.warning("Finding conversation delivery will resume (%s)", type(exc).__name__)
        await asyncio.sleep(3)
