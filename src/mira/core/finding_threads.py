"""Deliver a verified finding or an explicit human question as its own PR conversation."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from collections import defaultdict
from dataclasses import replace
from functools import partial
from urllib.parse import quote

import httpx

from mira.core.coverage_report import _dashboard_origin
from mira.core.finding_work import finding_from_record, safe_finding_literal
from mira.core.pinned_finding_tree import redact_evidence
from mira.core.public_finding_brief import read_brief
from mira.core.review_reports import _github_source, _public_prose
from mira.models import KeyIssue, PRInfo, ReviewComment
from mira.providers.formatting import format_comment_body, format_key_issues
from mira.providers.github import _GITHUB_API_URL, GitHubProvider
from mira.providers.github_finding_threads import deliver_thread

logger = logging.getLogger(__name__)
_FINDING_REVIEW_WORKERS = 2


def _local_source(pr: PRInfo, ref: dict) -> str:
    own = f"{pr.owner}/{pr.repo}"
    line = ref.get("line")
    sha = pr.base_sha if ref.get("kind") == "historical" else pr.head_sha
    if (
        str(ref.get("repository", "")).casefold() != own.casefold()
        or ref.get("sha") != sha
        or not isinstance(ref.get("path"), str)
        or not ref["path"].isprintable()
        or not safe_finding_literal(ref["path"], 1024)
        or type(line) is not int
    ):
        return ""
    link = _github_source(own, sha, ref["path"], line)
    return f"Historical BASE · {link}" if link and ref.get("kind") == "historical" else link


def _refs(verdict, *fields):
    return (ref for field in fields for ref in verdict.get(field) or () if isinstance(ref, dict))


def _restricted(pr, verdict, external_context):
    own = f"{pr.owner}/{pr.repo}".casefold()
    return external_context or any(
        str(ref.get("repository") or "").casefold() != own
        for ref in _refs(
            verdict, "sources", "historical_sources", "inspected_sources", "highlights"
        )
    )


def _prose(value, limit):
    text = _public_prose(redact_evidence(str(value or "")), limit)
    # Restore simple inline code spans without enabling links or raw Markdown.
    return re.sub(r"\\`([^\\`\n|]{1,140})\\`", r"`\1`", text)


_RESTRICTED_REASON = "This review included a related repository. A local explanation could not be verified. Open the authenticated audit for the full evidence."
_LOCAL_QUESTION = "Which local guard, test or allowed input verifies the behavior at this location?"


def _question_text(verdict, restricted):
    if restricted:
        return _LOCAL_QUESTION
    raw = verdict.get("question") or verdict.get("reason") or ""
    sentences = re.split(r"(?<=[.!?])\s+", " ".join(str(raw).split()))
    question = next((part for part in reversed(sentences) if part.endswith("?")), "")
    # Pre-upgrade verifiers embedded the unverified claim as a premise.
    if not question or question.casefold().startswith("given that "):
        return _LOCAL_QUESTION
    return _prose(question, 1200)


def _brief(pr, candidate, verdict):
    return read_brief(f"{pr.owner}/{pr.repo}", pr.head_sha, candidate.path, candidate.line, verdict)


def _finding_title(candidate, verdict, restricted, brief):
    if restricted:
        return _prose(brief["title"], 120) if brief else "Review the restricted finding"
    title = candidate.title.strip()
    if not title or title.casefold() in {"bug", "issue", "finding", "incomplete test coverage"}:
        detail = verdict.get("reason")
        title = (
            re.split(r"(?<=[.!?])\s+", str(detail or "").strip())[0] or "Inspect the cited behavior"
        )
    return _prose(title, 240)


def _anchor(pr, candidate, verdict):
    return {
        "repository": f"{pr.owner}/{pr.repo}",
        "sha": pr.head_sha,
        "path": verdict.get("anchor_path") or candidate.path,
        "line": candidate.line,
    }


def _audit_evidence(pr, candidate, verdict, restricted):
    evidence = []
    seen = set()
    primary = ""
    for ref in _refs(verdict, "highlights"):
        link = _local_source(pr, ref)
        snippet = safe_finding_literal(ref.get("quote"), 960)
        if (
            not link
            or link in seen
            or not snippet
            or not snippet.isprintable()
            or len(snippet) > 240
        ):
            continue
        fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", snippet)), default=0))
        passage = f"{link}\n\n{fence}\n{snippet}\n{fence}"
        if not primary and ref["sha"] == pr.head_sha and ref["path"] == candidate.path:
            primary = f"**Code inspected**\n\n{passage}"
        else:
            evidence.append(passage)
        seen.add(link)
        if len(seen) == 3:
            break
    refs = list(_refs(verdict, "sources", "historical_sources"))
    if not restricted and verdict.get("anchor_side", "RIGHT") == "RIGHT":
        refs.insert(0, _anchor(pr, candidate, verdict))
    for ref in refs:
        link = _local_source(pr, ref)
        if link and link not in seen:
            evidence.append(link)
            seen.add(link)
        if len(evidence) == 8:
            break
    if not restricted and verdict.get("thread_history"):
        from mira.core.thread_history import prior_evidence

        evidence.extend(prior_evidence(pr, verdict))
    if primary and not evidence:
        return primary
    contents = "\n\n".join(evidence) or "The verifier recorded no shareable source location."
    details = f"<details>\n<summary>Audit evidence</summary>\n\n{contents}\n\n</details>"
    return f"{primary}\n\n{details}" if primary else details


def _verified_suggestion(pr, candidate, verdict):
    """The transport additionally matches every original byte against the current RIGHT hunk."""
    original = safe_finding_literal(candidate.existing_code)
    change = safe_finding_literal(candidate.suggestion)
    start = candidate.line
    end = candidate.end_line if candidate.end_line is not None else start
    if (
        not original
        or not change
        or original == change
        or not safe_finding_literal(verdict.get("reason"), 12000)
        or (candidate.body and not safe_finding_literal(candidate.body, 48000))
        or verdict.get("anchor_side", "RIGHT") != "RIGHT"
        or (verdict.get("anchor_path") or candidate.path) != candidate.path
        or type(start) is not int
        or type(end) is not int
        or not 0 < start <= end
        or re.search(r"^[ \t]*(?:`{3,}|~{3,})", change, re.M)
    ):
        return None
    lines = original.split("\n")
    if len(lines) != end - start + 1:
        return None
    cited = False
    for ref in _refs(verdict, "highlights"):
        if (
            ref.get("sha") != pr.head_sha
            or ref.get("path") != candidate.path
            or not _local_source(pr, ref)
            or not start <= ref["line"] <= end
        ):
            continue
        if lines[ref["line"] - start].strip() != ref.get("quote"):
            return None
        cited = True
    # The shared formatter unescapes exactly once. Preserve literal entities in source code.
    return html.escape(change, quote=False) if cited else None


def _manifest_link(manifest_id, manifest_url):
    origin = _dashboard_origin()
    if (
        origin
        and re.fullmatch(r"https?://[A-Za-z0-9.\[\]:-]+", origin)
        and isinstance(manifest_id, str)
        and re.fullmatch(r"[0-9a-f]{32}", manifest_id)
        and manifest_url == f"{origin}/advisory-jobs/coverage/{manifest_id}"
    ):
        return f"[Full review manifest]({manifest_url})"
    return ""


def finding_thread_body(
    pr: PRInfo,
    candidate: ReviewComment,
    verdict: dict,
    *,
    external_context: bool,
    bot_name: str = "miracodeai",
    allow_suggestion: bool = False,
    manifest_id: str = "",
    manifest_url: str | None = None,
) -> str:
    """Render the verifier decision; a draft correction is eligible only on its reviewed range."""
    status = verdict["disposition"]
    if status not in {"confirmed", "inconclusive"}:
        raise ValueError("Only confirmed findings or human questions have conversations.")
    bot = bot_name.removeprefix("@").removesuffix("[bot]")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,99}", bot):
        raise ValueError("Invalid finding feedback command identity.")
    restricted = _restricted(pr, verdict, external_context)
    confirmed = status == "confirmed"
    patch = None
    brief = _brief(pr, candidate, verdict) if restricted and confirmed else None
    if confirmed:
        title = _finding_title(candidate, verdict, restricted, brief)
        reason = _RESTRICTED_REASON if restricted else _prose(verdict.get("reason"), 1600)
        if brief:
            reason = _prose(brief["reason"], 480)
        body = reason or "The verifier confirmed the behavior at the cited location."
        prompt = "Inspect the restricted evidence in the authenticated review."
        if brief:
            prompt = f"Verify and address the local behavior at the cited line. {brief['reason']}"
        elif not restricted:
            anchor = _anchor(pr, candidate, verdict)
            where = f" at {anchor['path']}:{anchor['line']}" if _local_source(pr, anchor) else ""
            prompt = safe_finding_literal(candidate.agent_prompt) or (
                f"Review the confirmed behavior{where}.\n\n{body}"
            )
            if allow_suggestion:
                patch = _verified_suggestion(pr, candidate, verdict)
        first, *rest = re.split(r"(?<=[.!?])\s+", body, maxsplit=1)
        if first.rstrip(".!?").casefold() == title.rstrip(".!?").casefold():
            body = " ".join(rest)
        body = f"**Confirmed finding** — {body}" if body else "**Confirmed finding**"
    else:
        title = f"Review question · {_question_text(verdict, restricted)}"
        body = _RESTRICTED_REASON if restricted else ""
        prompt = "Inspect the cited code and reply with the source, test or contract a human reviewer can use to answer this question."
    if restricted and not brief and (link := _manifest_link(manifest_id, manifest_url)):
        body += f" {link}"
    body = "\n\n".join(filter(None, (body, _audit_evidence(pr, candidate, verdict, restricted))))
    comment = replace(
        candidate,
        title=title,
        body=body,
        category="other" if restricted else candidate.category,
        suggestion=patch,
        agent_prompt=prompt,
    )
    rendered = format_comment_body(comment, bot_name=bot)
    if not confirmed:
        # A question has no verified category, severity, impact or correction.
        rendered = rendered.partition("\n\n")[2]
        rendered = rendered.removesuffix("dismiss this suggestion.") + "dismiss this question."
    return rendered


def _summary_location(pr, candidate, verdict, restricted):
    anchor = _anchor(pr, candidate, verdict)
    if (
        not restricted
        and verdict.get("anchor_side", "RIGHT") == "RIGHT"
        and _local_source(pr, anchor)
    ):
        return anchor["path"], anchor["line"]
    for ref in _refs(verdict, "sources", "historical_sources", "highlights"):
        if _local_source(pr, ref):
            return ref["path"], ref["line"]
    return None


def _previous_thread_links(pr, threads):
    prefix = f"https://github.com/{pr.owner}/{pr.repo}/pull/{pr.number}#"
    own = re.compile(
        re.escape(prefix) + r"(?:discussion_r|issuecomment-|pullrequestreview-)[1-9][0-9]{0,19}",
        re.I,
    )
    seen = set()
    links = []
    for thread in threads:
        url = thread.get("url")
        if not isinstance(url, str) or not own.fullmatch(url) or url.casefold() in seen:
            continue
        seen.add(url.casefold())
        if "#pullrequestreview-" in url.casefold():
            label = "Review summary"
        else:
            label = {"confirmed": "Confirmed finding", "inconclusive": "Review question"}.get(
                thread.get("status"), "Discussion"
            )
        links.append(f"- [{label}]({url})")
    return links


def _bounded_rows(rows, budget):
    """Keep complete Markdown rows and reserve space for every other review section."""
    keep = []
    for row in rows:
        cost = len(row.encode()) + 1
        if cost > budget:
            break
        keep.append(row)
        budget -= cost
    if len(keep) < len(rows):
        keep.extend(["", f"{len(rows) - len(keep)} additional entries are recorded in the review."])
    return "\n".join(keep)


def finding_review_summary(
    pr: PRInfo,
    entries,
    *,
    bot_name: str = "miracodeai",
    previous_threads=(),
    manifest_id: str = "",
    manifest_url: str | None = None,
    verification_in_progress: bool = False,
) -> str:
    """Summarize the decisions accompanying this review; only confirmed issues enter its table."""
    issues = []
    unlocated = []
    questions = []
    for entry in entries:
        candidate, verdict = entry["candidate"], entry["verdict"]
        restricted = _restricted(pr, verdict, entry.get("external_context", True))
        brief = _brief(pr, candidate, verdict) if restricted else None
        location = _summary_location(pr, candidate, verdict, restricted and not brief)
        if location:
            # The shared table uses single-backtick cells. Encode delimiters in unusual file names.
            path, line = location
            path = quote(path, safe="/._- ")
        if entry["status"] == "confirmed":
            title = _finding_title(candidate, verdict, restricted, brief).replace("|", "&#124;")
            issue = f"{candidate.severity.name.title()} · {title}"
            if location:
                issues.append(KeyIssue(issue, path, line))
            else:
                unlocated.append(f"- {issue}")
        elif entry["status"] == "inconclusive":
            where = f"`{path}:{line}` · " if location else ""
            questions.append(f"- {where}{_question_text(verdict, restricted)}")
    confirmed, unresolved = len(issues) + len(unlocated), len(questions)
    confirmed_text = f"{confirmed} confirmed finding{'s' if confirmed != 1 else ''}"
    if verification_in_progress:
        overview = (
            f"**Verification in progress** · {confirmed_text} in this batch. "
            "See the audit report for the final result."
        )
    else:
        overview = (
            f"This batch contains {confirmed_text} and "
            f"{unresolved} review question{'s' if unresolved != 1 else ''}."
        )
    parts = ["**Mira Review Summary**", overview]
    if link := _manifest_link(manifest_id, manifest_url):
        parts.append(link)
    if issues:
        parts.append(_bounded_rows(format_key_issues(issues).strip().splitlines(), 24000))
    if unlocated:
        if not issues:
            parts.append("### Key Issues")
        parts.append(_bounded_rows(unlocated, 2000))
    if questions:
        parts += ["### Review questions", _bounded_rows(questions, 24000)]
    previous = _previous_thread_links(pr, previous_threads)
    if previous:
        parts += ["### Previously Published Discussions", _bounded_rows(previous, 8000)]
    return "\n\n".join(parts)


async def process_finding_thread(store, app_auth, claim):
    """Compatibility entry point for an individually leased pre-upgrade conversation."""
    await _process_finding_delivery(store, app_auth, claim, grouped=False)


async def process_finding_review(store, app_auth, claim):
    await _process_finding_delivery(store, app_auth, claim, grouped=True)


def _review_entry(pr, changed, entry, external, bot_name, manifest_id="", manifest_url=None):
    from mira.ai.finding_queue import _DISPOSITIONS

    verdict = entry["verdict"]
    status = entry["status"]
    if _DISPOSITIONS.get(verdict.get("status") or verdict.get("disposition")) != status:
        raise ValueError("Inconsistent finding status.")
    verdict = {**verdict, "disposition": status}
    record = entry["candidate"].get("comment", entry["candidate"])
    candidate = finding_from_record(record)
    anchor_path = verdict.get("anchor_path") or candidate.path
    sources = [
        ref
        for ref in verdict.get("sources") or []
        if isinstance(ref, dict) and ref.get("sha") == pr.head_sha and _local_source(pr, ref)
    ]
    same_file = next(
        (
            ref["line"]
            for ref in [*sources, *(verdict.get("highlights") or [])]
            if isinstance(ref, dict)
            and ref.get("sha") == pr.head_sha
            and ref.get("path") == anchor_path
            and _local_source(pr, ref)
        ),
        None,
    )
    external = _restricted(pr, verdict, external)
    render = partial(
        finding_thread_body,
        pr,
        candidate,
        verdict,
        external_context=external,
        bot_name=bot_name,
        manifest_id=manifest_id,
        manifest_url=manifest_url,
    )
    body = render()
    return {
        "key": entry["candidate_key"],
        "status": status,
        "marker": entry["marker"],
        "candidate": candidate,
        "verdict": verdict,
        "external_context": external,
        "body": body,
        "inline_body": render(allow_suggestion=True)
        if candidate.suggestion and status == "confirmed" and not external
        else body,
        "anchor_path": anchor_path,
        "anchor_side": verdict.get("anchor_side", "RIGHT"),
        "file_anchor_line": same_file,
        "alternative_file": next(
            (r["path"] for r in sources if r["path"] != anchor_path and r["path"] in changed), ""
        ),
    }


async def _keep_review_lease(store, manifest, token, stop):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except TimeoutError:
            await asyncio.to_thread(store.renew_finding_review, manifest, token)


async def _process_finding_delivery(store, app_auth, claim, *, grouped):
    manifest_id, token = claim["manifest_id"], claim["claim_token"]
    rows = claim["entries"] if grouped else [claim]
    if grouped:
        finish = partial(store.finish_finding_review, manifest_id, token)
        retry = partial(store.retry_finding_review, manifest_id, token)
        owned = partial(store.is_finding_review_current, manifest_id, token, len(rows))
    else:
        keys = manifest_id, claim["candidate_key"], token
        finish = partial(store.finish_finding_thread, *keys)
        retry = partial(store.retry_finding_thread, *keys)
        owned = partial(store.is_finding_thread_current, *keys)
    # An older send may already be in flight when a reaudit takes over these candidates.
    lock = (
        f"finding-review:{claim['repository'].casefold()}:{claim['pr_number']}:{claim['head_sha']}"
    )
    stop = asyncio.Event()
    heartbeat = None
    try:
        ctx = claim["context"]
        pr = PRInfo(**ctx["pr"])
        if (f"{pr.owner}/{pr.repo}", pr.number, pr.base_sha, pr.head_sha) != tuple(
            claim[key] for key in ("repository", "pr_number", "base_sha", "head_sha")
        ):
            raise ValueError("Invalid finding review revision.")

        def allowed():
            return owned() and store.review_report_delivery_allowed(claim["job_id"], ctx)

        async def current():
            return await asyncio.to_thread(allowed)

        if grouped:
            heartbeat = asyncio.create_task(_keep_review_lease(store, manifest_id, token, stop))
        async with store.session_lock(lock):
            if not await current():
                superseded = {"status": "superseded"}
                await asyncio.to_thread(
                    finish,
                    {r["candidate_key"]: superseded for r in rows} if grouped else superseded,
                )
                return
            manifest = await asyncio.to_thread(store.review_coverage, manifest_id)
            if (
                not manifest
                or manifest.get("id") != manifest_id
                or any(
                    manifest.get(k) != claim[k]
                    for k in ("job_id", "repository", "pr_number", "base_sha", "head_sha")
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
            author = await app_auth.get_bot_identity() or await app_auth.get_app_slug() or ""
            changed = {
                row["path"]
                for row in manifest.get("files") or []
                if isinstance(row, dict) and row.get("status") == "reviewed" and row.get("path")
            }
            entries = [
                _review_entry(pr, changed, row, external, author, manifest_id, manifest.get("url"))
                for row in rows
            ]
            provider = GitHubProvider(
                partial(app_auth.get_installation_token, ctx["installation_id"])
            )
            headers = provider._check_run_headers(await provider._resolve_token())
            async with httpx.AsyncClient(
                base_url=_GITHUB_API_URL.rstrip("/") + "/", headers=headers, timeout=20
            ) as client:
                if grouped:
                    from mira.core.thread_history import reuse_receipts
                    from mira.providers.github_finding_threads import deliver_finding_review

                    # A closed or still-open conversation is not permission to drop a claim.
                    # Recheck live ownership, revision, discussion and resolution under the lock.
                    unchecked = {
                        row["candidate_key"]
                        for row in rows
                        if not row.get("history_checked")
                        and (row["verdict"].get("thread_history") or {}).get("reuse")
                    }
                    if unchecked:
                        live = await provider.get_all_bot_threads(pr, author, discussion=True)
                        linked = reuse_receipts(
                            pr, [e for e in entries if e["key"] in unchecked], live
                        )
                        entries = [e for e in entries if e["key"] not in linked]
                        pending = tuple(e["key"] for e in entries)
                        if (
                            not await asyncio.to_thread(finish, linked, pending=pending)
                            or not pending
                        ):
                            return
                        owned = partial(
                            store.is_finding_review_current, manifest_id, token, len(entries)
                        )
                    # A preceding batch may have posted while this sender waited for the PR lock.
                    previous = await asyncio.to_thread(
                        store.previous_finding_threads, claim["repository"], pr.number, pr.head_sha
                    )
                    receipts = await deliver_finding_review(
                        client,
                        pr,
                        entries,
                        expected_app=author,
                        can_publish=current,
                        review_marker=claim["review_marker"],
                        summary=finding_review_summary(
                            pr,
                            entries,
                            bot_name=author,
                            previous_threads=previous,
                            manifest_id=manifest["id"],
                            manifest_url=manifest.get("url"),
                            verification_in_progress=claim.get("verification_in_progress", False),
                        ),
                    )
                else:
                    entry = entries[0]
                    receipt = await deliver_thread(
                        client,
                        pr,
                        entry["candidate"],
                        entry["marker"],
                        entry["body"],
                        expected_app=author,
                        can_publish=current,
                        reuse_confirmed=entry["status"] == "confirmed",
                        file_anchor_line=entry["file_anchor_line"],
                        alternative_file=entry["alternative_file"],
                        anchor_side=entry["anchor_side"],
                        anchor_path=entry["anchor_path"],
                    )
                    if receipt.get("surface") in {"inline", "file"} and receipt.get(
                        "comment_node_id"
                    ):
                        thread = await provider.get_thread_id_for_comment(
                            receipt["comment_node_id"], pr
                        )
                        if thread:
                            receipt["thread_id"] = thread
                    await asyncio.to_thread(finish, receipt)
                    return
            need_thread = defaultdict(list)
            for receipt in receipts.values():
                if (
                    receipt.get("surface") in {"inline", "file"}
                    and receipt.get("comment_node_id")
                    and not receipt.get("thread_id")
                ):
                    need_thread[receipt["comment_node_id"]].append(receipt)
            if need_thread:
                for thread in await provider.get_all_bot_threads(pr, author):
                    for receipt in need_thread.pop(thread.root_comment_node_id, ()):
                        receipt["thread_id"] = thread.thread_id
                if need_thread:
                    raise ValueError("GitHub review threads are not visible yet.")
            for receipt in receipts.values():
                review_id = receipt.get("review_id")
                if type(review_id) is int and review_id > 0:
                    receipt.setdefault(
                        "review_url",
                        f"https://github.com/{pr.owner}/{pr.repo}/pull/{pr.number}#pullrequestreview-{review_id}",
                    )
                    if receipt.get("surface") == "review_summary":
                        receipt.setdefault("review_marker", claim["review_marker"])
            await asyncio.to_thread(finish, receipts)
    except Exception as exc:
        # Persist the exception class only; remote responses may contain private source or credentials.
        await asyncio.to_thread(
            retry,
            f"Finding delivery failed ({type(exc).__name__}).",
            delay=min(3600, 30 * 2 ** min(7, max(0, claim["attempt"] - 1))),
        )
    finally:
        stop.set()
        if heartbeat is not None:
            await heartbeat


async def supervise_finding_threads(store, app_auth):
    async def consume():
        while True:
            try:
                claim = await asyncio.to_thread(store.claim_finding_review, lease_seconds=300)
                if claim is not None:
                    await process_finding_review(store, app_auth, claim)
                    continue
            except Exception as exc:
                logger.warning("Finding review delivery will resume (%s)", type(exc).__name__)
            await asyncio.sleep(3)

    async with asyncio.TaskGroup() as workers:
        for _ in range(_FINDING_REVIEW_WORKERS):
            workers.create_task(consume())
