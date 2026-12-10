"""Exact-revision publication of the durable candidate decisions."""

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.core.coverage_report import build_coverage_manifest
from mira.core.review_reports import (
    analyze_pr_impact,
    build_compact_audit_report,
    replace_narrative_section,
)
from mira.models import PRInfo, WalkthroughResult

HEAD, BASE = "a" * 40, "b" * 40
PR = PRInfo(
    title="Handle reservations",
    description="",
    base_branch="main",
    head_branch="fix",
    url="https://github.com/acme/service/pull/14",
    number=14,
    owner="acme",
    repo="service",
    head_sha=HEAD,
    base_sha=BASE,
)


def sample(statuses, *, new_format=False):
    names = ("Missing guard", "Already protected", "External contract")
    items, drafts = [], []
    for i, status in enumerate(statuses):
        title = names[i] if i < len(names) else f"Candidate {i}"
        candidate = {
            "title": title,
            "path": "guards.py",
            "line": i + 1,
            "body": "Draft claim",
            "category": "bug",
            "severity": "warning",
            "confidence": 0.9,
        }
        row = {**candidate, "disposition": "pending", "reason": "Initial evidence missing."}
        drafts.append(row)
        items.append(
            {
                "candidate_key": str(i),
                "status": status,
                "attempt": 1,
                "candidate": candidate,
                "verdict": {
                    "reason": f"Examined {title}",
                    "sources": [
                        {
                            "repository": "acme/service",
                            "sha": HEAD,
                            "path": "guards.py",
                            "line": i + 1,
                        }
                    ],
                }
                if status not in ("running", "queued")
                else {},
            }
        )
    manifest = build_coverage_manifest(
        PR,
        {
            "files": [{"path": "guards.py", "status": "reviewed"}],
            "finding_verification": {"verdicts": drafts},
            "verification_pending": True,
        },
        job_id=17,
    )
    manifest["url"] = "https://mira.example/advisory-jobs/coverage/" + manifest["id"]
    counts = {
        k: statuses.count(k) for k in ("queued", "running", "confirmed", "rejected", "inconclusive")
    }
    detail = {
        "manifest_id": manifest["id"],
        "job_id": 17,
        "repository": "acme/service",
        "pr_number": 14,
        "head_sha": HEAD,
        "base_sha": BASE,
        "comment_id": 60,
        "check_run_id": 19,
        "generation": 8,
        "published_generation": 4,
        "items": items,
        "counts": counts,
        "context": {
            "pr": asdict(PR),
            "marker_base_sha": BASE,
            "installation_id": 14,
            "baseline": {},
        },
    }
    if new_format:
        manifest["finding_queue"] = {"counts": dict.fromkeys(counts, 0) | {"queued": len(items)}}
    markdown = build_compact_audit_report(
        head_sha=HEAD,
        marker_base_sha=BASE,
        previous_sha="",
        walkthrough=WalkthroughResult(summary="Technical review finished"),
        impact=analyze_pr_impact("", head_sha=HEAD),
        decisions=[],
        new_findings=[],
        unverifiable_threads=[],
        reviewed_files=1,
        total_comments=0,
        existing_issues=0,
        provider_used="test",
        full_pr_revalidation=True,
        bot_name="mira",
        coverage_manifest=manifest,
        pending_narrative_diagram=True,
    )
    return (
        manifest,
        detail,
        replace_narrative_section(markdown, HEAD, ["The live narrative."], base_sha=BASE),
    )


@pytest.mark.parametrize("new_format", [False, True])
def test_updates_original_cover_and_evidence_without_changing_narrative_or_coverage(new_format):
    from mira.core.finding_delivery import project_finding_verification
    from mira.core.review_reports import replace_finding_verification

    manifest, detail, body = sample(
        ["confirmed", "rejected", "inconclusive"] + ["rejected"] * 20, new_format=new_format
    )
    # The explanation from a private consumer belongs in the authenticated manifest.
    detail["items"][1]["verdict"] = {
        "reason": "private/ledger overrides the proprietary mode",
        "sources": [
            {"repository": "private/ledger", "sha": HEAD, "path": "sensitive.py", "line": 9}
        ],
    }
    projected, verdict = project_finding_verification(manifest, detail)
    updated = replace_finding_verification(body, projected, verdict, base_sha=BASE, baseline={})
    assert updated and "The live narrative." in updated
    assert (
        "1 confirmed" in updated and "21 dismissed" in updated and "1 needs human review" in updated
    )
    assert "private/ledger" not in updated and "proprietary mode" not in updated
    assert "https://github.com/acme/service/blob/" + HEAD + "/guards.py#L1" in updated
    assert "23 candidates are pending" not in updated and "23 pending" not in updated
    assert "The verifier could not finish this version" not in updated
    assert "1 new finding" in updated and "guards.py" in updated
    assert (
        replace_finding_verification(updated, projected, verdict, base_sha=BASE, baseline={})
        == updated
    )
    assert (
        replace_finding_verification(body, projected, verdict, base_sha="c" * 40, baseline={})
        is None
    )
    different_id = dict(projected, id="0" * 32)
    assert (
        replace_finding_verification(body, different_id, verdict, base_sha=BASE, baseline={})
        is None
    )
    assert (
        projected["finding_verification"]["verdicts"][1]["sources"][0]["repository"]
        == "private/ledger"
    )
    assert projected["technical_verdict"]["counts"] == {
        "new": 1,
        "prior": 0,
        "pending": 1,
        "discarded": 21,
    }
    assert manifest["finding_verification"]["verdicts"][0]["disposition"] == "pending"


def test_clean_candidate_check_requires_completed_coverage_and_no_human_work():
    from mira.core.finding_delivery import finding_check, project_finding_verification

    for status, failed, expected in (
        ("rejected", False, "success"),
        ("confirmed", False, "neutral"),
        ("inconclusive", False, "neutral"),
        ("running", False, "neutral"),
        ("rejected", True, "neutral"),
    ):
        manifest, detail, _ = sample([status])
        detail["context"]["baseline"]["security_failed"] = failed
        projected, verdict = project_finding_verification(manifest, detail)
        output = finding_check(projected, verdict, detail["context"]["baseline"])
        assert output["conclusion"] == expected
        assert HEAD in output["summary"]


@pytest.mark.asyncio
async def test_original_check_rejects_foreign_app_or_sha_and_keeps_completion_time(monkeypatch):
    import httpx

    from mira.providers.github import GitHubProvider

    patches = []
    current = {
        "id": 19,
        "name": "Inlaze Advisory Reviewer",
        "head_sha": HEAD,
        "app": {"slug": "mira"},
        "completed_at": "2026-01-01T21:00:00Z",
        "output": {},
    }

    async def request(req):
        import json

        assert req.url.path.endswith("/check-runs/19")
        if req.method == "GET":
            return httpx.Response(200, json=current)
        patches.append(json.loads(req.content))
        return httpx.Response(200, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(request), **kw)
    )
    provider = GitHubProvider("fake-token")
    output = {
        "conclusion": "neutral",
        "title": "Findings",
        "summary": "One finding",
        "details": "Evidence.",
    }
    assert not await provider.update_audit_check(PR, 19, expected_app="other", **output)
    current["head_sha"] = "d" * 40
    assert not await provider.update_audit_check(PR, 19, expected_app="mira", **output)
    current["head_sha"] = HEAD
    assert await provider.update_audit_check(PR, 19, expected_app="mira", **output)
    assert len(patches) == 1 and patches[0]["completed_at"] == current["completed_at"]


def test_dashboard_reads_the_exact_manifest_with_retry_and_human_counts(monkeypatch):
    from fastapi import Response

    from mira.ai import api
    from mira.dashboard.routers.core import review_coverage

    manifest, detail, _ = sample(["queued", "inconclusive"])
    detail["items"][0].update(
        attempt=2,
        error="ProviderTimeout",
        next_attempt_at=100,
        history=[
            {
                "attempt": 1,
                "outcome": "retry",
                "error": "ProviderTimeout",
                "started_at": 1,
                "finished_at": 3,
                "trace_id": "trace-1",
                "metrics": {"duration_ms": 2000, "input_tokens": 15, "raw_output": "PRIVATE-RAW"},
            }
        ],
    )
    detail["items"][1]["candidate"]["private_prompt"] = "DO-NOT-RETURN-RAW-INPUT"
    store = SimpleNamespace(
        review_coverage=lambda key: manifest if key == manifest["id"] else None,
        finding_verification_detail=lambda key: detail,
        finding_thread_deliveries=lambda key: {},
    )
    monkeypatch.setattr(api, "get_store", lambda db: store)
    response = Response()
    body = review_coverage(manifest["id"], response)
    assert body["finding_queue"]["counts"]["inconclusive"] == 1
    assert body["finding_queue"]["retrying"] == 1
    rows = body["finding_verification"]["verdicts"]
    assert rows[0]["attempt"] == 2 and rows[0]["error"] == "ProviderTimeout"
    assert rows[0]["history"][0]["metrics"] == {"duration_ms": 2000, "input_tokens": 15}
    assert rows[0]["history"][0]["outcome"] == "retry" and "PRIVATE-RAW" not in str(body)
    assert (
        rows[1]["queue_status"] == "inconclusive"
        and rows[1]["reason"] == "Examined Already protected"
    )
    assert "DO-NOT-RETURN-RAW-INPUT" not in str(body)
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_late_narrative_and_finding_writer_keep_each_others_sections(tmp_path, monkeypatch):
    import asyncio
    import json

    from mira.ai.store import AIStore
    from mira.core.finding_delivery import publish_finding_verification
    from mira.core.report_delivery import attempt_report_delivery
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "review.db")))
    manifest, detail, initial = sample(["rejected"], new_format=True)
    body = initial
    entered, release = asyncio.Event(), asyncio.Event()
    edits = []

    async def edit(pr, comment_id, rewrite, **options):
        nonlocal body
        assert comment_id == 60 and pr.head_sha == HEAD
        original = body
        edits.append(comment_id)
        if len(edits) == 1:
            entered.set()
            await release.wait()
        updated = rewrite(original)
        assert updated is not None
        body = updated
        return True

    provider = SimpleNamespace(
        edit_audit_comment=edit, update_audit_check=AsyncMock(return_value=True)
    )
    ack = []
    monkeypatch.setattr(store, "finding_verification_detail", lambda _: detail, raising=False)
    monkeypatch.setattr(
        store,
        "mark_finding_publication",
        lambda mid, generation, **kw: ack.append((mid, generation, kw)),
        raising=False,
    )
    monkeypatch.setattr(store, "is_finding_publication_current", lambda *a: True, raising=False)
    monkeypatch.setattr(store, "review_coverage", lambda _: manifest)
    monkeypatch.setattr(store, "review_report_delivery_allowed", lambda *_: True)
    payload = {
        **detail["context"],
        "comment_id": 60,
        "product_format": 1,
        "diagram_requested": False,
        "messages": [{"role": "user", "content": "Summarize."}],
        "technical_duration_ms": 100,
    }
    store.enqueue_review_report(17, payload)
    llm = SimpleNamespace(
        walkthrough=AsyncMock(
            return_value=json.dumps({"summary": "Late product summary.", "change_groups": []})
        )
    )
    narrative = asyncio.create_task(
        attempt_report_delivery(store, *store.claim_review_report(), provider, llm)
    )
    await asyncio.wait_for(entered.wait(), 3)
    findings = asyncio.create_task(publish_finding_verification(store, detail, provider, "mira"))
    await asyncio.sleep(0.08)
    assert edits == [60]
    release.set()
    await asyncio.gather(findings, narrative)
    assert "Late product summary" in body and "1 dismissed" in body
    assert ack == [(manifest["id"], 8, {})]
    provider.update_audit_check.assert_awaited_once()


@pytest.mark.asyncio
async def test_superseded_attempt_cannot_publish_even_with_the_same_sha_or_mark_the_replacement(
    tmp_path, monkeypatch
):
    from mira.ai.store import AIStore
    from mira.core.finding_delivery import publish_finding_verification
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "review.db")))
    manifest, detail, _ = sample(["rejected"])
    monkeypatch.setattr(store, "finding_verification_detail", lambda _: detail, raising=False)
    monkeypatch.setattr(store, "is_finding_publication_current", lambda *a: False, raising=False)
    monkeypatch.setattr(
        store, "mark_finding_publication", lambda *_args, **_kw: True, raising=False
    )
    monkeypatch.setattr(store, "review_report_delivery_allowed", lambda *_: True)
    monkeypatch.setattr(store, "review_coverage", lambda _: manifest)
    provider = SimpleNamespace(
        edit_audit_comment=AsyncMock(return_value=True),
        update_audit_check=AsyncMock(return_value=True),
    )
    await publish_finding_verification(store, detail, provider, "mira")
    provider.edit_audit_comment.assert_not_awaited()
    provider.update_audit_check.assert_not_awaited()


def test_human_question_highlight_and_commit_anchor_hide_inspected_private_context():
    from mira.core.finding_delivery import finding_check, project_finding_verification
    from mira.core.review_reports import replace_finding_verification

    manifest, detail, body = sample(["inconclusive", "inconclusive"])
    local, private = (item["verdict"] for item in detail["items"])
    local.update(
        question="Which caller catches the empty reservation?",
        highlights=[
            {
                "repository": "acme/service",
                "sha": HEAD,
                "path": "guards.py",
                "line": 1,
                "quote": "return reserve()",
            }
        ],
    )
    private.update(
        question="Does hidden_client accept no reservation?",
        inspected_sources=[
            {"repository": "acme/hidden_client", "sha": HEAD, "path": "main.py", "line": 1}
        ],
        highlights=[
            {
                "repository": "acme/service",
                "sha": HEAD,
                "path": "guards.py",
                "line": 2,
                "quote": "hidden_client()",
            }
        ],
    )
    manifest, verdict = project_finding_verification(manifest, detail)
    updated = replace_finding_verification(body, manifest, verdict, base_sha=BASE, baseline={})
    for public in (updated, finding_check(manifest, verdict, {})["details"]):
        assert "Which caller catches the empty reservation?" in public
        assert "return reserve()" in public
        assert f"github.com/acme/service/blob/{HEAD}/guards.py#L2" in public
        assert "hidden_client" not in public
        assert "conversation" in public.lower()


def test_same_anchor_and_title_keep_distinct_candidate_receipts_and_outcomes():
    from mira.core.finding_delivery import finding_check, project_finding_verification

    manifest, detail, _ = sample(["confirmed", "inconclusive"])
    first, second = detail["items"]
    second["candidate"].update(
        path=first["candidate"]["path"],
        line=first["candidate"]["line"],
        title=first["candidate"]["title"],
        body="A different path to failure.",
    )
    manifest["finding_verification"]["verdicts"][1] = dict(
        manifest["finding_verification"]["verdicts"][0]
    )
    projected, verdict = project_finding_verification(manifest, detail)
    rows = projected["finding_verification"]["verdicts"]
    assert [(row["candidate_key"], row["title"], row["queue_status"]) for row in rows] == [
        ("0", "Missing guard", "confirmed"),
        ("1", "Missing guard", "inconclusive"),
    ]
    assert projected["technical_verdict"]["counts"] == {
        "new": 1,
        "prior": 0,
        "pending": 1,
        "discarded": 0,
    }
    public = finding_check(projected, verdict, {})["details"]
    assert "**Confirmed**" in public and "**Needs human review**" in public


@pytest.mark.asyncio
async def test_original_targets_recover_after_network_failure_and_the_dashboard_projects_progress(
    tmp_path, monkeypatch
):
    import time
    from unittest.mock import Mock

    from mira.ai.api import get_store
    from mira.core.finding_delivery import publish_finding_verification
    from mira.dashboard import api
    from mira.dashboard.db import AppDatabase
    from mira.dashboard.routers.core import list_review_jobs

    db = AppDatabase(str(tmp_path / "review.db"), admin_password="test-password")
    monkeypatch.setattr(api, "_app_db", db)
    store = get_store(db)
    db.enqueue_review_job(
        owner=PR.owner,
        repo=PR.repo,
        pr_number=PR.number,
        head_sha=HEAD,
        base_sha=BASE,
        pr_url=PR.url,
        pr_title=PR.title,
        installation_id=14,
        is_private=True,
    )
    job = db.claim_next_review_job()
    manifest, detail, body = sample(["rejected"])
    manifest["job_id"] = job.id
    detail["context"]["job_id"] = job.id
    manifest_id = manifest["id"]
    store.enqueue_finding_verifications(
        manifest, detail["context"], {"0": detail["items"][0]["candidate"]}
    )
    store.attach_finding_delivery(manifest_id, comment_id=60, check_run_id=19)
    claim = store.claim_finding_verification()
    store.finish_finding_verification(
        manifest_id,
        "0",
        claim["claim_token"],
        {**detail["items"][0]["verdict"], "disposition": "rejected"},
    )
    now = time.time()
    store.save_run(
        {
            "id": f"audit:{job.id}:{now}",
            "job_id": job.id,
            "attempt": job.attempts,
            "worker": 1,
            "created_at": now,
            "updated_at": now,
            "status": "completed",
            "stages": [],
            "result": {"conclusion": "incomplete", "coverage_manifest_id": manifest_id},
        }
    )
    db.finish_review_job(job.id)
    attempts = []

    async def edit(pr, comment_id, rewrite, **options):
        nonlocal body
        assert pr.head_sha == HEAD and comment_id == 60 and options["expected_author"] == "mira"
        attempts.append(comment_id)
        body = rewrite(body)
        assert body is not None
        if len(attempts) == 1:
            raise TimeoutError
        return True

    provider = SimpleNamespace(
        edit_audit_comment=edit, update_audit_check=AsyncMock(return_value=True)
    )
    [first] = store.pending_finding_publications(limit=1)
    await publish_finding_verification(store, first, provider, "mira")
    pending = store.finding_verification_detail(manifest_id)
    assert (
        pending["published_generation"] < pending["generation"]
        and "TimeoutError" in pending["publication_error"]
    )
    snapshot = body
    # A remote edit whose acknowledgement was lost must not re-run inference or append twice.
    store.execute(
        "UPDATE ai_finding_groups SET publication_due=0 WHERE manifest_id=?", (manifest_id,)
    )
    [second] = store.pending_finding_publications(limit=1)
    await publish_finding_verification(store, second, provider, "mira")
    complete = store.finding_verification_detail(manifest_id)
    assert (
        complete["published_generation"] == second["generation"]
        and not complete["publication_error"]
    )
    assert snapshot == body and len(attempts) == 2 and len(complete["items"][0]["history"]) == 1
    fetch_summaries = Mock(wraps=store.finding_verification_summaries)
    monkeypatch.setattr(store, "finding_verification_summaries", fetch_summaries)
    [dashboard] = list_review_jobs()
    fetch_summaries.assert_called_once_with([manifest_id])
    assert (
        dashboard.finding_queue.counts.rejected == 1
        and dashboard.finding_queue.published_generation == second["generation"]
    )


def test_late_narrative_refuses_a_replacement_manifest_on_the_same_head_and_base():
    manifest, _, body = sample(["queued"], new_format=True)
    assert replace_narrative_section(
        body, HEAD, ["New story."], base_sha=BASE, manifest_id=manifest["id"]
    )
    assert (
        replace_narrative_section(body, HEAD, ["Old story."], base_sha=BASE, manifest_id="0" * 32)
        is None
    )


@pytest.mark.asyncio
async def test_crash_recovery_materializes_only_the_original_bot_placeholder_with_its_narrative(
    tmp_path, monkeypatch
):
    from mira.ai.store import AIStore
    from mira.core.finding_delivery import publish_finding_verification
    from mira.core.review_reports import audit_comment_marker
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "review.db"), admin_password="test-password"))
    manifest, detail, _ = sample(["inconclusive"])
    detail["context"].update(initial_comment_id=60, initial_check_run_id=19)
    first_line = audit_comment_marker(HEAD, BASE)
    progress = f"{first_line}\n## Mira Audit · `{HEAD[:12]}`\n\n### Audit progress\nChecking repository source."
    narrative = "<!-- mira-narrative:start -->\nAn existing narrative.\n<!-- mira-narrative:end -->"
    working = progress + "\n" + narrative + "\n"
    monkeypatch.setattr(
        store, "finding_predecessor_manifest_ids", lambda *a, **kw: [], raising=False
    )
    bodies = [
        working,
        progress.replace(BASE, "c" * 40),
        progress.replace("## Mira Audit", "## Other comment"),
        working.replace("### Audit progress", "### Coverage"),
    ]
    results = []
    monkeypatch.setattr(store, "finding_verification_detail", lambda _: detail)
    monkeypatch.setattr(store, "finding_thread_deliveries", lambda _: {})
    monkeypatch.setattr(store, "mark_finding_publication", lambda *a, **kw: True)
    monkeypatch.setattr(store, "is_finding_publication_current", lambda *_: True)
    monkeypatch.setattr(store, "review_report_delivery_allowed", lambda *_: True)
    monkeypatch.setattr(store, "review_coverage", lambda _: manifest)

    async def edit(pr, comment_id, rewrite, *, expected_author):
        assert pr.head_sha == HEAD and comment_id == 60 and expected_author == "mira"
        results.extend(rewrite(body) for body in bodies)
        return results[0] is not None

    provider = SimpleNamespace(
        edit_audit_comment=edit, update_audit_check=AsyncMock(return_value=True)
    )
    await publish_finding_verification(store, detail, provider, "mira")
    upgraded, *rejected = results
    assert upgraded and narrative in upgraded and "1 needs human review" in upgraded
    assert (
        manifest["id"] in upgraded
        and f"Base `{BASE}` · Head `{HEAD}`" in upgraded
        and "guards.py" in upgraded
    )
    assert all(body is None for body in rejected)
    detail["context"]["initial_comment_id"] = 61
    results.clear()
    await publish_finding_verification(store, detail, provider, "mira")
    assert all(body is None for body in results)


def test_coverage_links_each_candidate_to_its_own_replyable_conversation(monkeypatch):
    from fastapi import Response

    from mira.ai import api
    from mira.dashboard.routers.core import review_coverage

    manifest, detail, _ = sample(["inconclusive", "confirmed", "rejected"])
    url = PR.url + "#discussion_r123"
    receipts = {
        "0": {"status": "posted", "url": url, "surface": "file", "comment_id": 123},
        "1": {"status": "queued", "attempt": 1, "error": "Thread delivery retry scheduled"},
    }
    store = SimpleNamespace(
        review_coverage=lambda _: manifest,
        finding_verification_detail=lambda _: detail,
        finding_thread_deliveries=lambda _: receipts,
    )
    monkeypatch.setattr(api, "get_store", lambda _: store)
    projected = review_coverage(manifest["id"], Response())
    first, second, dismissed = projected["finding_verification"]["verdicts"]
    assert first["thread_delivery"]["url"] == url
    assert second["thread_delivery"]["status"] == "queued" and "thread_delivery" not in dismissed
    assert projected["finding_queue"]["threads_pending"] == 1
    receipts["0"]["url"] = "https://example.com/redirect"
    first = review_coverage(manifest["id"], Response())["finding_verification"]["verdicts"][0]
    assert first["thread_delivery"].get("url") in {None, url}


@pytest.mark.asyncio
async def test_reaudit_crash_replaces_only_a_proven_predecessor_and_keeps_its_story(
    tmp_path, monkeypatch
):
    from mira.ai.store import AIStore
    from mira.core.finding_delivery import publish_finding_verification
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "review.db"), admin_password="test-password"))
    old, _, old_body = sample(["queued"], new_format=True)
    new, detail, _ = sample(["inconclusive"])
    foreign, _, foreign_body = sample(["queued"])
    monkeypatch.setattr(store, "finding_verification_detail", lambda _: detail)
    monkeypatch.setattr(store, "review_coverage", lambda _: new)
    monkeypatch.setattr(store, "finding_thread_deliveries", lambda _: {})
    monkeypatch.setattr(store, "mark_finding_publication", lambda *a, **kw: True)
    monkeypatch.setattr(store, "is_finding_publication_current", lambda *_: True)
    monkeypatch.setattr(store, "review_report_delivery_allowed", lambda *_: True)

    def lookup(mid, *, comment_id):
        return [old["id"]] if mid == new["id"] and comment_id == 60 else []

    monkeypatch.setattr(store, "finding_predecessor_manifest_ids", lookup, raising=False)
    seen = []

    async def edit(pr, comment_id, rewrite, **opts):
        assert opts["expected_author"] == "mira"
        seen.extend(
            [rewrite(old_body), rewrite(foreign_body), rewrite(old_body.replace(BASE, "f" * 40))]
        )
        return bool(seen[0])

    await publish_finding_verification(
        store,
        detail,
        SimpleNamespace(edit_audit_comment=edit, update_audit_check=AsyncMock(return_value=True)),
        "mira",
    )
    replaced, wrong_manifest, wrong_revision = seen
    assert replaced and old["id"] not in replaced and new["id"] in replaced
    assert "The live narrative." in replaced and "1 needs human review" in replaced
    assert wrong_manifest is None and wrong_revision is None


def test_removed_anchor_links_to_the_inspected_base_and_external_draft_prose_stays_private():
    from mira.core.finding_delivery import finding_check, project_finding_verification

    manifest, detail, _ = sample(["inconclusive"])
    row = detail["items"][0]
    base_ref = {
        "repository": "acme/service",
        "sha": BASE,
        "path": "guards.py",
        "line": 1,
        "kind": "base_anchor",
    }
    row["verdict"].update(
        sources=[base_ref],
        inspected_sources=[base_ref],
        question="What replaced the removed guard?",
    )
    projected, verdict = project_finding_verification(manifest, detail)
    public = finding_check(projected, verdict, {})["details"]
    assert "Historical base" in public and f"/blob/{BASE}/guards.py#L1" in public
    assert f"/blob/{HEAD}/guards.py#L1" not in public
    manifest["related_context"] = [
        {"repository": "secret/ledger", "sha": HEAD, "path": "private.py", "kind": "consumer"}
    ]
    row["candidate"]["title"] = "Private sentinel code"
    row["verdict"]["reason"] = "Private sentinel reason"
    projected, verdict = project_finding_verification(manifest, detail)
    assert "Private sentinel" not in finding_check(projected, verdict, {})["details"]


def test_manifest_identity_requires_a_canonical_inventory_link_not_a_mentioned_uuid():
    manifest, _, body = sample(["queued"])
    fake = "e" * 32
    body = body.replace(
        "### Coverage\n",
        "### Coverage\n\nAn unrelated case: https://mira.example/advisory-jobs/coverage/"
        + fake
        + ")\n",
    )
    assert (
        replace_narrative_section(body, HEAD, ["Wrong."], base_sha=BASE, manifest_id=fake) is None
    )
    assert replace_narrative_section(
        body, HEAD, ["Correct."], base_sha=BASE, manifest_id=manifest["id"]
    )
