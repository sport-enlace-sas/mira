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


@pytest.mark.parametrize(("version", "revision"), [("v3", "v4"), ("v4", "v4-hybrid-1")])
def test_immutable_manifest_keeps_review_version_distinct_from_implementation(version, revision):
    manifest = build_coverage_manifest(
        _pr(),
        {
            "files": [{"path": "api.py", "status": "failed"}],
            "review_version": version,
            "strategy_revision": revision,
            "audit_generation": 2,
            "inventory_complete": True,
        },
    )
    assert manifest.get("review_version") == version
    assert manifest["strategy_revision"] == revision
    assert manifest.get("audit_generation") == (2 if version == "v4" else None)
    assert not manifest["complete"] and manifest["counts"]["failed"] == 1


def test_checkpoint_namespace_recovers_the_recorded_revision_and_installation():
    from mira.core.batch_checkpoints import checkpoint_prefix

    pr = _pr()
    pair = f"example/repo:23:{pr.base_sha}:{pr.head_sha}:"
    assert checkpoint_prefix("v3", pr, 7, revision="v4") == f"v3:{pair}"
    assert checkpoint_prefix("v4", pr, 7) == f"v4:v4-hybrid-1:github:7:{pair}"
    assert checkpoint_prefix("v4", pr, 9, revision="older") == f"v4:older:github:9:{pair}"


def test_exact_queue_pins_strategy_across_redelivery_and_worker_restart(tmp_path):
    import json
    from dataclasses import asdict

    db = AppDatabase(str(tmp_path / "queue.db"))
    pr = _pr()
    request = {
        "owner": pr.owner,
        "repo": pr.repo,
        "pr_number": pr.number,
        "pr_url": pr.url,
        "pr_title": pr.title,
        "installation_id": 7,
        "is_private": True,
    }

    def enqueue(strategy):
        return db.enqueue_review_job(
            **request,
            head_sha=pr.head_sha,
            snapshot_data=json.dumps(asdict(pr)),
            version_time=time.time(),
            review_strategy=strategy,
        )

    assert enqueue("")
    old = db.claim_next_review_job()
    assert not enqueue("v4")
    assert db.get_review_job_request(old.id).review_strategy == ""
    db.finish_review_job(old.id)
    pr.head_sha = "d" * 40
    assert enqueue("v4")
    current = db.claim_next_review_job()
    assert current.review_strategy == "v4"
    assert not enqueue("v1")
    restarted = AppDatabase(str(tmp_path / "queue.db"))
    assert restarted.recover_interrupted_review_jobs() == 1
    resumed = restarted.claim_next_review_job()
    assert (resumed.id, resumed.review_strategy) == (current.id, "v4")
    assert restarted.get_review_job_request(current.id).review_strategy == "v4"
    assert restarted.list_review_jobs()[0].review_strategy == "v4"


def test_fresh_reaudits_have_distinct_generations_on_the_same_job(tmp_path):
    import json
    from dataclasses import asdict

    db = AppDatabase(str(tmp_path / "audits.db"))
    pr = _pr()
    request = {
        "owner": pr.owner,
        "repo": pr.repo,
        "pr_number": pr.number,
        "head_sha": pr.head_sha,
        "pr_url": pr.url,
        "pr_title": pr.title,
        "installation_id": 7,
        "is_private": True,
        "snapshot_data": json.dumps(asdict(pr)),
        "review_strategy": "v4",
    }
    assert db.enqueue_review_job(**request)
    initial = db.claim_next_review_job()
    assert initial.audit_generation == 0
    db.finish_review_job(initial.id)
    for generation in (1, 2):
        assert db.enqueue_review_job(**request, manual_since=time.time(), reaudit=True)
        assert not db.enqueue_review_job(**request, manual_since=time.time(), reaudit=True)
        fresh = db.claim_next_review_job()
        assert (fresh.id, fresh.audit_generation, fresh.attempts) == (initial.id, generation, 1)
        assert db.recover_interrupted_review_jobs() == 1
        resumed = db.claim_next_review_job()
        assert (resumed.id, resumed.audit_generation, resumed.attempts) == (
            initial.id,
            generation,
            2,
        )
        db.finish_review_job(resumed.id)
        assert db.enqueue_review_job(**request, manual_since=time.time(), reaudit=True, resume=True)
        assert db.claim_next_review_job().audit_generation == generation
        db.finish_review_job(initial.id)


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


def test_handoff_checkpoint_outlives_generic_cache_until_the_job_finishes(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "mira.db"))
    store = AIStore(db)
    db.enqueue_review_job(
        owner="test",
        repo="project",
        pr_number=5,
        head_sha="a" * 40,
        pr_url="https://github.com/test/project/pull/5",
        pr_title="Test",
        installation_id=1,
        is_private=True,
    )
    job = db.claim_next_review_job()
    store.save_review_checkpoint("audit:handoff", {"segment": 1}, retain_for_job=job.id)
    store.save_review_checkpoint("audit:ordinary", {"segment": 1})
    after_expiration = time.time() + 8 * 24 * 60 * 60
    monkeypatch.setattr("mira.ai.store.time.time", lambda: after_expiration)
    store.save_review_checkpoint("other:audit", {})
    assert store.load_review_checkpoints("audit:", job_id=job.id) == {
        "audit:handoff": {"segment": 1}
    }
    db.finish_review_job(job.id)
    store.save_review_checkpoint("other:cleanup", {})
    assert store.load_review_checkpoints("audit:", job_id=job.id) == {}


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
