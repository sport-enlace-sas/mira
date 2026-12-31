"""Exact-revision publication of the durable candidate decisions."""

from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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


@pytest.mark.parametrize("write_fails", [False, True], ids=["bounded", "isolated"])
async def test_finding_publication_overlaps_independent_checks_with_a_bounded_batch(
    tmp_path, monkeypatch, write_fails
):
    import asyncio

    from mira.ai.store import AIStore
    from mira.core import finding_delivery
    from mira.dashboard.db import AppDatabase

    store = AIStore(AppDatabase(str(tmp_path / "audit.db"), admin_password="test-password"))
    numbers = (14, 15, 16)
    manifests = {}
    started = {number: asyncio.Event() for number in numbers}
    release = {number: asyncio.Event() for number in numbers}
    first_failed = asyncio.Event()
    second_published = asyncio.Event()
    loop = asyncio.get_running_loop()
    _, detail, _ = sample(["queued"])
    for number in numbers:
        pr = replace(PR, number=number, url=f"https://github.com/acme/service/pull/{number}")
        assert store.db.enqueue_review_job(
            owner=pr.owner,
            repo=pr.repo,
            pr_number=pr.number,
            pr_url=pr.url,
            pr_title=pr.title,
            head_sha=HEAD,
            base_sha=BASE,
            installation_id=14,
            is_private=True,
        )
        job = store.db.claim_next_review_job()
        manifest = build_coverage_manifest(pr, {"files": []}, job_id=job.id)
        context = dict(detail["context"], pr=asdict(pr), job_id=job.id)
        store.enqueue_finding_verifications(
            manifest, context, {"0": detail["items"][0]["candidate"]}
        )
        store.attach_finding_delivery(manifest["id"], check_run_id=number + 100)
        manifests[number] = manifest["id"]

    async def update(pr, run_id, **options):
        assert run_id == pr.number + 100 and options["can_publish"]()
        started[pr.number].set()
        await release[pr.number].wait()
        return True

    settle = store.mark_finding_publication

    def mark(manifest_id, generation, **changes):
        if write_fails and manifest_id == manifests[14]:
            if changes.get("error"):
                loop.call_soon_threadsafe(first_failed.set)
            raise TimeoutError
        completed = settle(manifest_id, generation, **changes)
        if manifest_id == manifests[15] and completed:
            loop.call_soon_threadsafe(second_published.set)
        return completed

    monkeypatch.setattr(store, "mark_finding_publication", mark)
    monkeypatch.setattr(finding_delivery.GitHubProvider, "update_audit_check", staticmethod(update))
    auth = SimpleNamespace(
        get_installation_token=AsyncMock(return_value="test-token"),
        get_bot_identity=AsyncMock(return_value="mira"),
    )
    worker = asyncio.create_task(finding_delivery.supervise_finding_publication(store, auth))
    try:
        await asyncio.wait_for(started[14].wait(), 2)
        await asyncio.wait_for(started[15].wait(), 2)
        assert not started[16].is_set()
        release[14].set()
        if write_fails:
            await asyncio.wait_for(first_failed.wait(), 2)
        release[15].set()
        await asyncio.wait_for(second_published.wait(), 2)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_publication_waits_for_bot_identity_without_claiming_a_destination(monkeypatch):
    import asyncio

    from mira.core import finding_delivery

    async def stop(_delay):
        raise asyncio.CancelledError

    store = Mock()
    store.abandoned_finding_checks.return_value = []
    store.pending_finding_publications.return_value = []
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value=None), get_app_slug=AsyncMock(return_value=None)
    )
    monkeypatch.setattr(finding_delivery.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await finding_delivery.supervise_finding_publication(store, auth)
    store.pending_finding_publications.assert_not_called()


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


@pytest.mark.parametrize("budget", [10500, 950], ids=["all-anchors-fit", "platform-limit"])
def test_large_candidate_list_reserves_space_for_each_code_anchor(budget):
    import re

    from mira.core.finding_delivery import project_finding_verification
    from mira.core.review_reports import finding_check_lines

    manifest, detail, _ = sample(["queued"] * 38, new_format=True)
    for entry in detail["items"]:
        entry["candidate"]["body"] = "The purchase changes the user's balance. " * 12
    projected, verdict = project_finding_verification(manifest, detail)
    body = "\n".join(finding_check_lines(projected, verdict, byte_budget=budget))
    anchors = re.findall(rf"/blob/{HEAD}/guards\.py#L(\d+)\)", body)
    assert len(body.encode()) <= budget
    assert len(anchors) == len(set(anchors))
    if budget == 10500:
        assert set(anchors) == {str(i + 1) for i in range(38)}
        assert "**Reported risk**" in body
        assert "additional decisions" not in body
    else:
        assert 0 < len(anchors) < 38
        assert f"{38 - len(anchors)} additional decisions" in body
        assert projected["url"] in body


def test_compact_candidate_keeps_base_anchor_and_protects_private_evidence():
    from mira.core.finding_delivery import project_finding_verification
    from mira.core.review_reports import finding_check_lines

    manifest, detail, _ = sample(["inconclusive"] * 12, new_format=True)
    last = detail["items"][-1]
    detail["items"][0]["verdict"]["question"] = (
        "Given that the unconfirmed issue exists, what broke?"
    )
    last["candidate"]["body"] = "Internal ledger detail"
    last["verdict"].update(
        reason="The private ledger requires settlement.",
        inspected_sources=[
            {"repository": "acme/private-ledger", "sha": HEAD, "path": "ledger.py", "line": 1},
            {"repository": "acme/service", "sha": BASE, "path": "guards.py", "line": 12},
        ],
    )
    projected, verdict = project_finding_verification(manifest, detail)
    body = "\n".join(finding_check_lines(projected, verdict, byte_budget=3100))
    assert f"[View base code](https://github.com/acme/service/blob/{BASE}/guards.py#L12)" in body
    assert "additional decisions" not in body
    assert "unconfirmed issue" not in body
    assert "private ledger" not in body.lower() and "acme/private-ledger" not in body


def test_short_risks_and_legacy_evidence_fit_before_extended_details():
    from mira.core.finding_delivery import project_finding_verification
    from mira.core.review_reports import finding_check_lines

    manifest, detail, _ = sample(["queued"] * 38, new_format=True)
    for entry in detail["items"]:
        entry["candidate"]["body"] = "Check the balance before settlement."
    projected, verdict = project_finding_verification(manifest, detail)
    entry = verdict.groups["pending"][0]
    source = f"[Prior evidence](https://github.com/acme/service/blob/{BASE}/evidence.py#L3)"
    verdict.groups["discarded"].append(
        replace(
            entry,
            title="Prior guard",
            reason="The evidence clears this risk. " * 8,
            sources=(source,),
        )
    )
    body = "\n".join(finding_check_lines(projected, verdict, byte_budget=10700))
    assert body.count("**Reported risk** · Check the balance before settlement.") == 38
    assert source in body
    assert len(body.encode()) <= 10700


def test_clean_candidate_check_requires_completed_coverage_and_no_human_work():
    from mira.core.finding_delivery import finding_check, project_finding_verification

    for status, failed, expected in (
        ("rejected", False, "success"),
        ("confirmed", False, "neutral"),
        ("inconclusive", False, "neutral"),
        ("running", False, None),
        ("rejected", True, "neutral"),
    ):
        manifest, detail, _ = sample([status])
        detail["context"]["baseline"]["security_failed"] = failed
        projected, verdict = project_finding_verification(manifest, detail)
        output = finding_check(projected, verdict, detail["context"]["baseline"])
        assert output["conclusion"] == expected
        assert HEAD in output["summary"]


@pytest.mark.parametrize(
    ("statuses", "checked", "heading", "conclusion"),
    [
        (["queued", "running", "inconclusive", "rejected"], "2 of 4", "Verifying findings", None),
        (["inconclusive", "rejected"], "2 of 2", "Questions for review", "neutral"),
    ],
)
def test_candidate_progress_distinguishes_automatic_work_from_human_questions(
    statuses, checked, heading, conclusion
):
    from mira.core.finding_delivery import finding_check, project_finding_verification
    from mira.core.review_reports import replace_finding_verification

    manifest, detail, body = sample(statuses, new_format=True)
    projected, verdict = project_finding_verification(manifest, detail)
    updated = replace_finding_verification(body, projected, verdict, base_sha=BASE, baseline={})
    assert updated
    cover = updated.partition("<summary>🔎 Findings and evidence</summary>")[0]
    check = finding_check(projected, verdict, {})
    assert heading in cover and checked in cover
    assert heading in check["title"] and checked in check["summary"]
    assert check["conclusion"] == conclusion
    assert "1 needs human review" in cover and "3 candidates need evidence" not in updated
    assert verdict.score == 3


def test_first_verification_turn_already_shows_a_candidate_risk_and_code():
    from mira.core.finding_delivery import project_finding_verification
    from mira.core.review_reports import replace_finding_verification

    manifest, detail, body = sample(["queued", "running"], new_format=True)
    detail["items"][1]["candidate"].update(
        severity="blocker", body="A receipt may be lost after the retry."
    )
    projected, verdict = project_finding_verification(manifest, detail)
    updated = replace_finding_verification(body, projected, verdict, base_sha=BASE, baseline={})
    cover = updated.partition("<summary>🔎 Findings and evidence</summary>")[0]
    assert "**Under verification**" in cover
    assert "A receipt may be lost after the retry." in cover
    assert f"[View code](https://github.com/acme/service/blob/{HEAD}/guards.py#L2)" in cover
    assert "0 of 2 checked" in cover and "**Confirmed finding**" not in cover


def test_possible_finding_shows_observation_and_pinned_code_before_all_candidates_finish():
    from mira.core.finding_delivery import finding_check, project_finding_verification
    from mira.core.review_reports import replace_finding_verification

    manifest, detail, body = sample(["queued", "inconclusive", "inconclusive"], new_format=True)
    public, private = detail["items"][1:]
    public["candidate"]["body"] = "A retry may charge the reservation twice."
    public["verdict"]["question"] = "How does the retry guard work?"
    private["candidate"]["body"] = "Private merchant integration details."
    private["verdict"]["inspected_sources"] = [
        {"repository": "private/merchant", "sha": HEAD, "path": "handler.py", "line": 1}
    ]
    projected, verdict = project_finding_verification(manifest, detail)
    updated = replace_finding_verification(body, projected, verdict, base_sha=BASE, baseline={})
    cover = updated.partition("<summary>🔎 Findings and evidence</summary>")[0]
    assert "**Review question**" in cover and public["verdict"]["question"] in cover
    assert public["candidate"]["body"] not in updated
    assert f"[View code](https://github.com/acme/service/blob/{HEAD}/guards.py#L2)" in cover
    assert public["candidate"]["body"] not in finding_check(projected, verdict, {})["details"]
    assert private["candidate"]["body"] not in updated
    assert "0 new findings · 2 review questions" in updated
    assert (
        replace_finding_verification(updated, projected, verdict, base_sha=BASE, baseline={})
        == updated
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("previously_completed", [False, True])
async def test_live_check_progress_preserves_the_lifecycle_of_the_registered_run(
    monkeypatch, previously_completed
):
    import json

    import httpx

    from mira.providers.github import GitHubProvider

    patches = []
    check = {
        "id": 19,
        "name": "Inlaze Advisory Reviewer",
        "head_sha": HEAD,
        "app": {"slug": "mira"},
        "status": "completed" if previously_completed else "in_progress",
        "conclusion": "neutral" if previously_completed else None,
    }

    def respond(req):
        if req.method == "GET":
            return httpx.Response(200, json=check)
        patches.append(json.loads(req.content))
        return httpx.Response(200, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    provider = GitHubProvider("fake-token")
    assert await provider.update_audit_check(
        PR,
        19,
        expected_app="mira",
        conclusion=None,
        title="Verifying findings",
        summary="2 of 4 checked",
        details="2 queued",
    )
    assert len(patches) == 1 and patches[0]["output"]["summary"] == "2 of 4 checked"
    assert "conclusion" not in patches[0] and "completed_at" not in patches[0]
    assert patches[0].get("status", check["status"]) == check["status"]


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
    assert "**Confirmed**" in public and "**Review question**" in public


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

    async def edit(pr, comment_id, rewrite, *, expected_author, can_publish):
        assert pr.head_sha == HEAD and comment_id == 60 and expected_author == "mira"
        assert can_publish()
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


def test_review_summary_links_to_the_registered_review_on_its_own_pull_request():
    from mira.core.finding_delivery import finding_check, project_finding_verification

    manifest, detail, _ = sample(["inconclusive"])
    receipt = {
        "status": "existing",
        "surface": "review_summary",
        "review_id": 714,
        "url": "https://example.org/untrusted",
        "comment_id": 98,
    }
    projected, verdict = project_finding_verification(manifest, detail, threads={"0": receipt})
    link = projected["finding_verification"]["verdicts"][0]["thread_delivery"]["url"]
    assert link == PR.url + "#pullrequestreview-714"
    assert link in finding_check(projected, verdict, {})["details"]


@pytest.mark.parametrize("grouped", [True, False], ids=["grouped", "single"])
def test_late_thread_receipt_republishes_the_audit_after_the_last_verdict(tmp_path, grouped):
    from mira.ai.store import AIStore
    from mira.dashboard.db import AppDatabase

    db = AppDatabase(str(tmp_path / "review.db"), admin_password="test-password")
    store = AIStore(db)
    manifest, detail, _ = sample(["confirmed"])
    manifest_id = manifest["id"]
    store.enqueue_finding_verifications(
        manifest,
        dict(detail["context"], job_id=manifest["job_id"]),
        {"0": detail["items"][0]["candidate"]},
    )
    store.attach_finding_delivery(manifest_id, check_run_id=19)
    claim = store.claim_finding_verification()
    assert store.finish_finding_verification(
        manifest_id, "0", claim["claim_token"], {"status": "confirmed"}
    )
    [first] = store.pending_finding_publications()
    assert store.mark_finding_publication(manifest_id, first["generation"])
    receipt = {"status": "posted", "surface": "inline", "comment_id": 451}
    if grouped:
        delivery = store.claim_finding_review()
        assert store.finish_finding_review(manifest_id, delivery["claim_token"], {"0": receipt})
    else:
        delivery = store.claim_finding_thread()
        assert store.finish_finding_thread(manifest_id, "0", delivery["claim_token"], receipt)
    [with_link] = store.pending_finding_publications()
    assert with_link["generation"] > first["generation"]
    assert store.mark_finding_publication(manifest_id, with_link["generation"])
    assert store.pending_finding_publications() == []
    db.close()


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "expect_cancelled"),
    [
        ("cancel_before_attach", True),
        ("cancel_after_attach", True),
        ("cancel_then_resume", True),
        ("cancel_lost_response", True),
        ("replacement", True),
        ("identical_reaudit", True),
        ("adopted", False),
        ("already_completed", False),
    ],
)
async def test_abandoned_check_closes_after_restart_without_touching_adopted_or_completed_runs(
    event, expect_cancelled, tmp_path, monkeypatch
):
    import asyncio
    import json
    import time
    from unittest.mock import Mock

    import httpx

    from mira.ai.audit import ReviewTrace
    from mira.ai.store import AIStore
    from mira.config import MiraConfig
    from mira.core.engine import ReviewEngine
    from mira.core.finding_delivery import supervise_finding_publication
    from mira.core.finding_work import finding_from_record
    from mira.dashboard.db import AppDatabase
    from mira.models import ReviewResult
    from mira.providers.github import GitHubProvider

    database = str(tmp_path / "audit.db")
    db = AppDatabase(database, admin_password="test-password")
    store = AIStore(db)
    db.enqueue_review_job(
        owner=PR.owner,
        repo=PR.repo,
        pr_number=PR.number,
        pr_url=PR.url,
        pr_title=PR.title,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=14,
        is_private=True,
        snapshot_data=json.dumps({"head_sha": HEAD, "base_sha": BASE}),
    )
    job = db.claim_next_review_job()
    provider = GitHubProvider("test-token")
    engine = ReviewEngine(
        MiraConfig(),
        SimpleNamespace(),
        provider=provider,
        trace=ReviewTrace(SimpleNamespace(store=store, submit=Mock()), job.id, 1, 1),
    )

    async def open_check(manifest, run):
        _, detail, _ = sample(["queued"])
        manifest["job_id"] = job.id
        candidate = detail["items"][0]["candidate"]
        ctx = dict(detail["context"], job_id=job.id, initial_check_run_id=run)
        store.enqueue_finding_verifications(manifest, ctx, {"0": candidate})
        result = ReviewResult(
            coverage_manifest=manifest, verification_candidates=[finding_from_record(candidate)]
        )
        await engine._finish_check(PR, run, "incomplete", result)

    original, _, _ = sample(["queued"], new_format=True)
    await open_check(original, 19)
    if event != "cancel_before_attach":
        store.attach_finding_delivery(original["id"], check_run_id=19)
    if event == "cancel_then_resume":

        async def cancel_after_recording(pr_info, *, run_id):
            engine._technical_check_recorded = True
            assert db.cancel_review_job(job.id)
            raise asyncio.CancelledError()

        monkeypatch.setattr(engine, "_start_check", AsyncMock(return_value=19))
        monkeypatch.setattr(engine, "_review_pr", cancel_after_recording)
        with pytest.raises(asyncio.CancelledError):
            await engine.review_pr(PR.url, pr_info=PR)
        db.complete_review_job_cancellation(job.id)
        assert db.resume_review_job(job.id)
    elif event.startswith("cancel") or event == "already_completed":
        assert db.cancel_review_job(job.id)
    else:
        second = (
            original if event == "identical_reaudit" else sample(["queued"], new_format=True)[0]
        )
        run = 19 if event == "adopted" else 20
        await open_check(second, run)
        store.attach_finding_delivery(second["id"], check_run_id=run)
        # The active destination was already updated. Only abandoned checks should need any I/O.
        for active in store.pending_finding_publications():
            assert store.mark_finding_publication(active["manifest_id"], active["generation"])
    db.close()
    db = AppDatabase(database, admin_password="test-password")
    store = AIStore(db)
    state = {
        "id": 19,
        "name": "Inlaze Advisory Reviewer",
        "head_sha": HEAD,
        "app": {"slug": "mira"},
        "status": "completed" if event == "already_completed" else "in_progress",
        "conclusion": "success" if event == "already_completed" else None,
    }
    calls = []

    def github(request):
        assert request.url.path == "/repos/acme/service/check-runs/19"
        calls.append(request.method)
        if request.method == "PATCH":
            state.update(json.loads(request.content))
            if event == "cancel_lost_response":
                raise httpx.ReadTimeout("Response lost after GitHub updated the check")
        return httpx.Response(200, json=state)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(github), **kw)
    )
    auth = SimpleNamespace(
        get_installation_token=AsyncMock(return_value="test-token"),
        get_bot_identity=AsyncMock(return_value="mira"),
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError()))
    now = time.time()
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await supervise_finding_publication(store, auth)
        monkeypatch.setattr(time, "time", lambda: now + 31)
    if expect_cancelled:
        assert (state["status"], state["conclusion"]) == ("completed", "neutral")
        assert calls == (
            ["GET", "PATCH", "GET"] if event == "cancel_lost_response" else ["GET", "PATCH"]
        )
    elif event == "adopted":
        assert state["status"] == "in_progress" and calls == []
    else:
        assert state["conclusion"] == "success" and calls == ["GET"]
    db.close()


@pytest.mark.parametrize("mode", ["individual", "grouped"])
@pytest.mark.parametrize("transition", ["draft", "merged", "fork"])
async def test_native_finding_delivery_rechecks_pull_before_every_write(mode, transition):
    import httpx

    from tests import test_finding_threads as individual
    from tests import test_github_finding_review as grouped

    remote = grouped.GitHub()
    pr = grouped.PR if mode == "grouped" else individual.PR
    moved = False
    writes_after_transition = []

    def github(request):
        nonlocal moved
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7"):
            repo = {"full_name": f"{pr.owner}/{pr.repo}", "id": 4, "fork": False}
            source = (
                {"full_name": "contributor/fork", "id": 6, "fork": True}
                if moved and transition == "fork"
                else repo
            )
            return httpx.Response(
                200,
                json={
                    "state": "open",
                    "draft": moved and transition == "draft",
                    "merged": moved and transition == "merged",
                    "head": {"sha": HEAD, "repo": source},
                    "base": {"sha": BASE, "repo": repo},
                },
            )
        if request.method == "GET":
            # The grouped sender already checked the PR. It changes while fetching diff anchors.
            if path.endswith("/files"):
                moved = True
            return remote(request)
        if mode == "individual" and not moved:
            # GitHub rejected the first anchor. The PR changes before the file-level fallback.
            moved = True
            return httpx.Response(422, json={"errors": [{"field": "line"}]})
        writes_after_transition.append(path)
        return remote(request) if mode == "grouped" else httpx.Response(201, json={"id": 98})

    if mode == "individual":
        receipt = await individual.deliver(github)
    else:
        receipt = (await grouped.deliver(github, [grouped.entry("guard")]))["guard"]

    assert moved
    assert writes_after_transition == []
    assert receipt["status"] == "superseded"


async def test_retarget_reconciles_lost_native_receipts_on_the_same_head():
    from dataclasses import replace

    import httpx

    from mira.providers.github_finding_threads import deliver_finding_review
    from tests import test_github_finding_review as grouped

    remote = grouped.GitHub()
    entries = [grouped.entry("inline"), grouped.entry("summary", line=100)]
    before = await grouped.deliver(remote, entries)
    # The response was lost before the receipts were saved. The same candidate keys
    # are subsequently confirmed by the new base, which now owns the delivery.
    remote.base = "c" * 40
    pr = replace(grouped.PR, base_sha=remote.base)
    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(remote)
    ) as client:
        after = await deliver_finding_review(
            client,
            pr,
            entries,
            expected_app="reviewer",
            can_publish=AsyncMock(return_value=True),
            review_marker="<!-- mira-finding-review:" + "e" * 64 + " -->",
            summary="New base",
        )
    assert len(remote.posts) == 1
    assert after["inline"]["comment_id"] == before["inline"]["comment_id"]
    assert after["summary"]["review_id"] == before["summary"]["review_id"]
    assert all(receipt["status"] == "existing" for receipt in after.values())


@pytest.mark.parametrize("transition", ["ready", "draft", "merged", "fork", "retarget"])
@pytest.mark.parametrize("completed", [False, True], ids=["open-check", "settled-check"])
async def test_finding_progress_and_owned_check_follow_the_live_pull(
    tmp_path, monkeypatch, transition, completed
):
    import json
    from unittest.mock import Mock

    import httpx

    from mira.ai.store import AIStore
    from mira.core.finding_delivery import publish_finding_verification
    from mira.dashboard.db import AppDatabase
    from mira.providers.github import GitHubProvider

    manifest, detail, body = sample(["running"], new_format=True)
    db = AppDatabase(str(tmp_path / "review.db"), admin_password="test-password")
    store = AIStore(db)
    monkeypatch.setattr(store, "finding_verification_detail", lambda _: detail)
    monkeypatch.setattr(store, "review_coverage", lambda _: manifest)
    monkeypatch.setattr(store, "is_finding_publication_current", lambda *_: True)
    monkeypatch.setattr(store, "review_report_delivery_allowed", lambda *_: True)
    comments, patches = [], []
    comment = SimpleNamespace(
        id=60,
        issue_url=PR.url,
        user=SimpleNamespace(type="Bot", login="mira[bot]"),
        body=body,
        edit=comments.append,
    )
    moved = False

    def read_comment(comment_id):
        nonlocal moved
        assert comment_id == 60
        moved = True
        return comment

    def pull():
        repo = {"full_name": "acme/service", "fork": False, "id": 4}
        source = (
            {"full_name": "contributor/fork", "fork": True, "id": 6}
            if moved and transition == "fork"
            else repo
        )
        return {
            "state": "open",
            "draft": moved and transition == "draft",
            "merged": moved and transition == "merged",
            "head": {"sha": HEAD, "repo": source},
            "base": {"sha": "c" * 40 if moved and transition == "retarget" else BASE, "repo": repo},
        }

    check = {
        "id": 19,
        "name": "Inlaze Advisory Reviewer",
        "head_sha": HEAD,
        "app": {"slug": "mira"},
        "status": "completed" if completed else "in_progress",
        "conclusion": "success" if completed else None,
    }

    def github(request):
        if request.url.path.endswith("/pulls/14"):
            return httpx.Response(200, json=pull())
        assert request.url.path == "/repos/acme/service/check-runs/19"
        if request.method == "PATCH":
            patches.append(json.loads(request.content))
            check.update(patches[-1])
        return httpx.Response(200, json=check)

    provider = GitHubProvider("fixture")
    issue = SimpleNamespace(number=14, url=PR.url, get_comment=read_comment)
    repo_api = SimpleNamespace(
        get_issue=lambda _: issue, get_pull=lambda _: SimpleNamespace(raw_data=pull())
    )
    monkeypatch.setattr(
        provider, "_make_client", Mock(return_value=SimpleNamespace(get_repo=lambda _: repo_api))
    )
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(github), **kw)
    )
    try:
        await publish_finding_verification(store, detail, provider, "mira")
        assert moved
        if transition == "ready":
            assert len(comments) == 1 and comments[0] != body
            assert len(patches) == 1 and check["output"]["title"] == "Verifying findings"
            assert check["conclusion"] == ("success" if completed else None)
        elif completed:
            assert comments == []
            assert patches == [] and check["conclusion"] == "success"
        else:
            assert comments == []
            assert len(patches) == 1 and (check["status"], check["conclusion"]) == (
                "completed",
                "neutral",
            )
            assert "historical" in check["output"]["title"].lower()
            assert not check["output"]["text"]
    finally:
        db.close()


def test_summary_question_does_not_wait_for_a_thread():
    from mira.core.finding_delivery import project_finding_verification

    manifest, detail, _ = sample(["inconclusive"])
    detail["items"][0]["verdict"].update(delivery_scope="summary")
    projected, verdict = project_finding_verification(manifest, detail)
    row = projected["finding_verification"]["verdicts"][0]
    assert "thread_delivery" not in row
    assert row["delivery_scope"] == "summary"
    assert row["queue_status"] == "inconclusive"
    assert verdict.score < 5


@pytest.mark.parametrize("mixed", [False, True])
def test_technical_blocks_are_visible_and_never_counted_as_questions(mixed):
    from mira.core.finding_delivery import finding_check, project_finding_verification
    from mira.core.review_reports import replace_finding_verification

    manifest, detail, body = sample(["inconclusive"] * (2 if mixed else 1), new_format=True)
    detail["items"][0]["verdict"].update(
        technical_block="deadline",
        delivery_scope="summary",
        question="",
        reason="Automatic verification reached its work limit.",
    )
    projected, verdict = project_finding_verification(manifest, detail)
    check = finding_check(projected, verdict, {})
    assert not verdict.approval_allowed and "verification_blocked" in verdict.approval_reasons
    assert ("human_review" in verdict.approval_reasons) is mixed
    assert projected["finding_queue"]["technical_blocks"] == 1
    assert not projected["finding_verification"]["verdicts"][0]["question"]
    assert check["conclusion"] == "neutral" and "Verification blocked" in check["title"]
    updated = replace_finding_verification(body, projected, verdict, base_sha=BASE, baseline={})
    assert (
        updated
        and replace_finding_verification(updated, projected, verdict, base_sha=BASE, baseline={})
        == updated
    )
    for text in (updated, check["details"]):
        assert "**Technical block**" in text
        assert ("**Review question**" in text) is mixed
        assert ("**Human review**" in text) is mixed
        assert "2 review questions" not in text
    for text in (updated, check["summary"]):
        assert "1 technically blocked" in text
        assert ("1 needs human review" in text) is mixed


def test_voluntary_yields_are_not_reported_as_technical_errors():
    from mira.core.finding_delivery import project_finding_verification

    manifest, detail, _ = sample(["queued"], new_format=True)
    detail["items"][0].update(
        attempt=1, error="", next_attempt_at=1, history=[{"outcome": "yielded"}]
    )
    projected, _ = project_finding_verification(manifest, detail)
    assert projected["finding_queue"]["retrying"] == 0


def test_technical_marker_does_not_survive_a_completed_recheck():
    from mira.core.finding_delivery import finding_check, project_finding_verification

    manifest, detail, _ = sample(["inconclusive"], new_format=True)
    detail["items"][0]["verdict"].update(technical_block="deadline", delivery_scope="summary")
    previous, _ = project_finding_verification(manifest, detail)
    detail["items"][0].update(
        status="rejected", verdict={"reason": "Verified at the pinned source."}
    )
    detail["counts"].update(inconclusive=0, rejected=1)
    current, verdict = project_finding_verification(previous, detail)
    assert current["finding_queue"]["technical_blocks"] == 0
    assert "technical_block" not in current["finding_verification"]["verdicts"][0]
    assert "Verification blocked" not in finding_check(current, verdict, {})["title"]


def test_historical_attempt_limits_do_not_become_review_questions():
    from mira.core.finding_delivery import finding_check, project_finding_verification

    manifest, detail, _ = sample(["inconclusive"] * 12, new_format=True)
    for item, cause in zip(detail["items"][:8], ["deadline"] * 6 + ["turns"] * 2, strict=True):
        item["verdict"].update(
            metrics={"budget_stop": cause}, question="Which line?", delivery_scope="summary"
        )
    manifest["finding_verification"]["verdicts"][0].update(error="Old error", next_attempt_at=1)
    projected, verdict = project_finding_verification(manifest, detail)
    rows = projected["finding_verification"]["verdicts"]
    assert projected["finding_queue"]["technical_blocks"] == 8
    assert [r.get("technical_block") for r in rows] == ["deadline"] * 6 + ["turns"] * 2 + [None] * 4
    assert "error" not in rows[0] and "next_attempt_at" not in rows[0]
    assert all(not r["question"] and "thread_delivery" not in r for r in rows[:8])
    check = finding_check(projected, verdict, {})
    assert "4 need human review" in check["summary"] and "8 technically blocked" in check["summary"]
    assert check["conclusion"] == "neutral"


async def test_mixed_context_delivers_only_independently_matched_local_explanation():
    from mira.core.finding_delivery import project_finding_verification
    from mira.core.finding_threads import finding_review_summary, finding_thread_body
    from mira.core.finding_work import finding_from_record
    from mira.core.public_finding_brief import generate_brief
    from mira.core.related_review_context import RelatedContext
    from mira.core.review_reports import finding_check_lines

    manifest, detail, _ = sample(["confirmed"])
    item = detail["items"][0]
    candidate = item["candidate"]
    candidate.update(
        title="Private ledger contract", agent_prompt="Private prompt", suggestion="Private patch"
    )
    manifest["finding_verification"]["verdicts"][0]["title"] = candidate["title"]
    draft = finding_from_record(candidate)
    decision = item["verdict"]
    local = decision["sources"][0]
    foreign = {**local, "repository": "acme/private"}
    decision.update(
        disposition="confirmed", reason="Private rationale", inspected_sources=[local, foreign]
    )
    decision["sources"] = [{**local, "path": "main.py", "line": 3}, local]
    refs = [
        RelatedContext("acme/private", HEAD, draft.path, "1: privateReader()"),
        RelatedContext("acme/service", BASE, draft.path, "1: oldReader()"),
        RelatedContext("acme/service", HEAD, "main.py", "3: check()"),
        RelatedContext(
            "acme/service",
            HEAD,
            draft.path,
            "1: value.strip()\n2: return value",
            kind="anchor",
            line=1,
        ),
    ]
    llm = Mock(
        complete=AsyncMock(
            side_effect=[
                '{"options":[{"title":"Handle missing input","reason":"Guard missing input before calling strip to avoid a crash."}]}',
                '{"pick":1}',
            ]
        )
    )
    decision["public_brief"] = await generate_brief(llm, PR, draft, decision, refs)
    request = str(llm.complete.await_args_list[0])
    assert "value.strip()" in request and "check()" in request
    assert not any(x in request for x in ("Private", "acme/private", "privateReader", "oldReader"))
    assert "Private rationale" in str(llm.complete.await_args_list[1])
    entry = {
        "candidate": draft,
        "verdict": decision,
        "status": "confirmed",
        "external_context": True,
    }
    thread = finding_thread_body(PR, draft, decision, external_context=True, allow_suggestion=True)
    summary = finding_review_summary(PR, [entry])
    assert "guards.py:1" in summary
    projected, verdict = project_finding_verification(manifest, detail)
    report = "\n".join(finding_check_lines(projected, verdict, byte_budget=6000))
    for surface in (thread, summary, report):
        assert "Handle missing input" in surface
        assert not any(
            x in surface
            for x in (
                "Private",
                "acme/private",
                "privateReader",
                "restricted finding",
                "suggestion\n",
            )
        )
    assert "Guard missing input" in report and "Guard missing input" in thread
    assert projected["finding_verification"]["verdicts"][0]["reason"] == "Private rationale"
    decision.pop("public_brief")
    refreshed, verdict = project_finding_verification(projected, detail)
    assert "public_brief" not in refreshed["finding_verification"]["verdicts"][0]
    assert "Handle missing input" not in str(verdict.public_titles)
