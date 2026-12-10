"""Coverage evidence survives an audit retry without merging distinct revisions."""

import time
from types import SimpleNamespace

import pytest

from mira.ai.store import AIStore
from mira.core.coverage_report import build_coverage_manifest
from mira.core.review_reports import analyze_pr_impact, build_compact_audit_report
from mira.dashboard.db import AppDatabase
from mira.models import PRInfo, WalkthroughResult


def _pr() -> PRInfo:
    return PRInfo(
        title="Coverage fixture",
        description="",
        base_branch="main",
        head_branch="work",
        url="https://github.com/example/repo/pull/23",
        number=23,
        owner="example",
        repo="repo",
        head_sha="c" * 40,
        base_sha="b" * 40,
    )


def _render(manifest: dict) -> str:
    return build_compact_audit_report(
        head_sha=manifest["head_sha"],
        previous_sha="",
        walkthrough=WalkthroughResult(summary="Coverage fixture"),
        impact=analyze_pr_impact("", head_sha=manifest["head_sha"]),
        decisions=[],
        new_findings=[],
        unverifiable_threads=[],
        reviewed_files=0,
        total_comments=0,
        existing_issues=0,
        provider_used="codex-cli",
        full_pr_revalidation=True,
        bot_name="mira",
        coverage_manifest=manifest,
    )


def test_manifest_preserves_every_file_and_distinguishes_failing_lots(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://mira.example.com/")
    pr = _pr()
    reviewed = [f"src/area/{i:03d}.py" for i in range(111)]
    report = build_coverage_manifest(
        pr,
        {
            "files": [
                *({"path": path, "status": "reviewed"} for path in reviewed),
                {
                    "path": "db/0001_snapshot.json",
                    "status": "ignored",
                    "reason": "Snapshot generado por script",
                },
                {"path": "src/retry.py", "status": "failed", "reason": "Request timeout"},
            ],
            "groups": [{"id": "area", "input_tokens": 123, "duration_ms": 4430}],
        },
        job_id=3,
    )
    assert report["base_sha"] == pr.base_sha and report["head_sha"] == pr.head_sha
    assert report["counts"] == {"reviewed": 111, "ignored": 1, "pending": 0, "failed": 1}
    assert not report["complete"]
    database = tmp_path / "mira.db"
    AIStore(AppDatabase(str(database))).save_review_coverage(report)
    store = AIStore(AppDatabase(str(database)))
    second_attempt = build_coverage_manifest(pr, {"files": []}, job_id=3)
    store.save_review_coverage(second_attempt)
    assert second_attempt["id"] != report["id"]
    assert store.review_coverage(report["id"]) == report
    assert store.review_coverage(second_attempt["id"]) == second_attempt
    markdown = _render(report)
    assert all(path in markdown for path in reviewed)
    assert "db/0001_snapshot.json ` — Snapshot generado por script" in markdown
    assert "Files pending or failed (1)" in markdown and "src/retry.py" in markdown
    assert "Coverage incomplete" in markdown
    assert "…and" not in markdown


def test_overflow_uses_the_immutable_manifest_url(monkeypatch):
    monkeypatch.delenv("MIRA_PUBLIC_ORIGIN", raising=False)
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "mira.example.com")
    items = [{"path": f"src/{i:04d}/{'ø' * 100}.py", "status": "reviewed"} for i in range(1_100)]
    manifest = build_coverage_manifest(_pr(), {"files": items})
    markdown = _render(manifest)
    assert "1100 reviewed" in markdown
    assert len(markdown.encode("utf-8")) < 60_000
    assert f"https://mira.example.com/advisory-jobs/coverage/{manifest['id']}" in markdown
    assert "…and" not in markdown and len(manifest["files"]) == len(items)


def test_invalid_inventory_cannot_claim_complete_coverage():
    malformed = build_coverage_manifest(
        _pr(),
        {
            "files": [
                {"path": "src/a.py", "status": "reviewed"},
                {"path": "src/a.py", "status": "reviewed"},
                {"path": "src/generated.json", "status": "ignored", "reason": ""},
            ],
        },
    )
    assert not malformed["inventory_complete"]
    assert not malformed["complete"]
    assert malformed["counts"] == {"reviewed": 1, "ignored": 0, "pending": 1, "failed": 0}


def test_checkpoint_prefix_is_literal_and_duplicate_keeps_first_success(tmp_path, monkeypatch):
    store = AIStore(AppDatabase(str(tmp_path / "mira.db")))
    key = "repo_%!:source:01"
    store.save_review_checkpoint(key, {"version": "first"})
    store.save_review_checkpoint(key, {"version": "duplicate"})
    store.save_review_checkpoint("repo_a!:source:01", {"version": "wrong revision"})
    assert store.load_review_checkpoints("repo_%!:source:") == {key: {"version": "first"}}
    assert store.load_review_checkpoints("") == {}
    after_expiration = time.time() + 8 * 24 * 60 * 60
    monkeypatch.setattr("mira.ai.store.time.time", lambda: after_expiration)
    assert not store.load_review_checkpoints("repo_%!:source:")


@pytest.mark.asyncio
async def test_report_projects_measured_batch_usage_and_private_context_metadata(
    monkeypatch, tmp_path
):
    from mira.core.coverage_report import persist_coverage_manifest
    from mira.dashboard import api as dashboard

    trace = SimpleNamespace(
        id="audit:3:1:example",
        attempt=1,
        worker=2,
        job_id=3,
        started_at=time.time(),
        started_monotonic=time.monotonic(),
        runs={
            "one": {
                "review_batch": 0,
                "steps": [
                    {
                        "result": "success",
                        "provider": "codex-cli",
                        "model": "astra",
                        "usage": {"prompt_tokens": 11, "completion_tokens": 3},
                        "inference_ms": 65,
                    },
                    {"result": "failed", "provider": "codex-cli", "model": "astra"},
                    {"result": "skipped", "provider": "codex-cli", "model": "sol"},
                ],
            },
            "two": {
                "steps": [
                    {
                        "result": "success",
                        "provider": "codex-cli",
                        "model": "sol",
                        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                    }
                ],
            },
        },
    )
    monkeypatch.setattr(dashboard, "_app_db", AppDatabase(str(tmp_path / "mira.db")))
    result = await persist_coverage_manifest(
        _pr(),
        {
            "groups": [{"id": 0}, {"id": 1}],
            "related_context": [
                {
                    "repository": "org/private",
                    "sha": "a" * 40,
                    "path": "api.ts",
                    "excerpt": "private",
                    "kind": "consumer",
                    "symbol": "consume_api",
                    "line": 24,
                }
            ],
            "files": [
                {"path": "new.py", "previous_path": "old.py", "status": "reviewed"},
            ],
        },
        job_id=3,
        trace=trace,
    )
    assert result["metrics"]["input_tokens"] == 16
    assert result["metrics"]["output_tokens"] == 5
    assert result["metrics"]["calls_with_usage"] == 2
    assert result["metrics"]["calls"] == 3
    assert result["groups"][0]["models"] == ["codex-cli / astra"]
    assert result["groups"][0]["inference_ms"] == 65
    assert result["groups"][1]["input_tokens"] is None
    assert result["related_context"] == [
        {
            "repository": "org/private",
            "sha": "a" * 40,
            "path": "api.ts",
            "kind": "consumer",
            "symbol": "consume_api",
            "line": 24,
        }
    ]
    assert result["files"][0]["previous_path"] == "old.py"


def test_consumer_pending_remains_auditable_without_disclosing_its_name_in_the_pr():
    repository = "example/private-consumer"
    manifest = build_coverage_manifest(
        _pr(),
        {
            "files": [{"path": "src/app.py", "status": "reviewed"}],
            "related_context": [
                {
                    "repository": repository,
                    "sha": "",
                    "path": "",
                    "kind": "pending",
                    "excerpt": "Internal source example",
                }
            ],
        },
    )
    assert manifest["related_context"] == [
        {"repository": repository, "sha": "", "path": "", "kind": "pending"}
    ]
    assert manifest["related_pending"] == 1 and not manifest["complete"]
    markdown = _render(manifest)
    assert "Dependent coverage pending" in markdown
    assert repository not in markdown


def test_batch_identity_includes_policy_phase_flow_and_exact_ranges(tmp_path, monkeypatch):
    from dataclasses import replace

    from mira.core.batch_checkpoints import BatchCheckpoints
    from mira.models import FileChangeType, FileDiff, HunkInfo

    store = AIStore(AppDatabase(str(tmp_path / "mira.db")))
    batch = FileDiff("src/code.py", FileChangeType.MODIFIED, [HunkInfo(1, 1, 1, 1, "-a\\n+b")])
    cache = BatchCheckpoints(
        store,
        "v3:org/repo:1355:base:head:",
        "policy1",
        "model",
        {"review": {"id": "a", "version": 1}},
        {},
    )
    key = cache.key("review", [batch])
    assert key == cache.key("review", [batch])
    with monkeypatch.context() as previous_release:
        previous_release.setattr("mira.core.batch_checkpoints.OUTPUT_LANGUAGE", "", raising=False)
        assert key != cache.key("review", [batch])
    assert key != cache.key("security", [batch])
    assert key != cache.key(
        "review", [replace(batch, hunks=[replace(batch.hunks[0], target_start=3)])]
    )
    assert key != cache.key(
        "review", [replace(batch, hunks=[replace(batch.hunks[0], content="other")])]
    )
    cache.flows["review"]["id"] = "b"
    assert key != cache.key("review", [batch])
    cache.flows["review"]["id"] = "a"
    cache.policy = "policy2"
    assert key != cache.key("review", [batch])


@pytest.mark.asyncio
async def test_security_resume_only_retries_failed_batches(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from mira.core import passes
    from mira.core.batch_checkpoints import BatchCheckpoints
    from mira.models import FileChangeType, FileDiff, ReviewChunk

    store = AIStore(AppDatabase(str(tmp_path / "mira.db")))
    files = [FileDiff("a.py", FileChangeType.ADDED), FileDiff("b.py", FileChangeType.MODIFIED)]
    chunks = [ReviewChunk(files=[f], token_estimate=10) for f in files]
    monkeypatch.setattr("mira.core.chunker.chunk_files", lambda *a, **k: chunks)
    scan = AsyncMock(
        side_effect=[
            passes._SecurityScanOutcome(),
            passes._SecurityScanOutcome(failure=passes._chunk_failure(files[1:], "timeout")),
            passes._SecurityScanOutcome(),
        ]
    )
    monkeypatch.setattr(passes, "_security_scan_once", scan)
    prefix = "v3:org/repo:1355:base:head:"
    for pending in (1, 0, 0):
        cache = BatchCheckpoints(
            store, prefix, "policy", "model", {}, store.load_review_checkpoints(prefix)
        )
        result = await passes.security_review_pass(
            object(),
            files,
            files,
            security_llm=object(),
            checkpoints=cache,
        )
        assert len(result.failures) == pending
    assert [call.args[2][0].path for call in scan.await_args_list] == ["a.py", "b.py", "b.py"]
    assert all(item["reused"] for item in cache.passes)
