"""Regression coverage for the in-process durable PR review queue."""

from __future__ import annotations

import sqlite3

from mira.dashboard import db as dashboard_db
from mira.dashboard.db import AppDatabase
from mira.exceptions import CoverageStage


def test_new_sha_supersedes_pending_review_and_duplicate_is_idempotent(tmp_path) -> None:
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    args = {
        "owner": "sport-enlace-sas",
        "repo": "gannar-monorepo",
        "pr_number": 599,
        "pr_url": "https://github.com/sport-enlace-sas/gannar-monorepo/pull/599",
        "pr_title": "Review queue fixture",
        "installation_id": 42,
        "is_private": True,
    }

    assert db.enqueue_review_job(head_sha="a" * 40, **args)
    assert not db.enqueue_review_job(head_sha="a" * 40, **args)
    assert db.enqueue_review_job(head_sha="b" * 40, **args)
    assert not db.enqueue_review_job(head_sha="a" * 40, **args)

    job = db.claim_next_review_job()
    assert job is not None
    assert job.head_sha == "b" * 40
    assert job.attempts == 1
    assert db.is_review_job_current(job.id)
    db.finish_review_job(job.id)
    assert not db.is_review_job_current(job.id)


def test_transient_failure_returns_job_to_queue_after_backoff(tmp_path, monkeypatch) -> None:
    now = 1_700_000_000.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: now)
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=1,
        head_sha="c" * 40,
        pr_url="https://github.com/o/r/pull/1",
        pr_title="t",
        installation_id=1,
        is_private=True,
    )
    first = db.claim_next_review_job()
    assert first is not None
    db.finish_review_job(first.id, error="provider timeout", retry=True)
    # First retry is intentionally delayed by 10 seconds rather than looping
    # while a provider is unavailable.
    assert db.claim_next_review_job() is None
    now += 10
    second = db.claim_next_review_job()
    assert second is not None
    assert second.id == first.id
    assert second.attempts == 2
    assert second.interrupted_attempt == 0


def test_startup_recovers_interrupted_job(tmp_path) -> None:
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=1,
        head_sha="d" * 40,
        pr_url="https://github.com/o/r/pull/1",
        pr_title="t",
        installation_id=1,
        is_private=True,
    )
    first = db.claim_next_review_job()
    assert first and first.interrupted_attempt == 0
    assert db.recover_interrupted_review_jobs() == 1
    second = db.claim_next_review_job()
    assert second and second.id == first.id and second.attempts == 2
    assert second.interrupted_attempt == first.attempts
    assert db.recover_interrupted_review_jobs() == 1
    third = db.claim_next_review_job()
    assert third and third.interrupted_attempt == second.attempts


def test_capacity_deferrals_preserve_audit_attempts_and_failure_budget(tmp_path, monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: now)
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=1,
        head_sha="c" * 40,
        pr_url="https://github.com/o/r/pull/1",
        pr_title="Capacity deferral",
        installation_id=1,
        is_private=True,
    )
    for attempt in range(1, 5):
        job = db.claim_next_review_job()
        assert job.attempts == attempt
        assert job.chargeable_attempts == 1
        db.finish_review_job(
            job.id,
            error="coverage_waiting_capacity",
            retry=True,
            retry_at=now + 120,
            blocked_stages=CoverageStage.SECURITY,
        )
        assert db.claim_next_review_job() is None
        now += 120
        assert db.has_claimable_review_jobs(waiting_for_capacity=True)
        assert db.claim_next_review_job(available_stages=CoverageStage.REVIEW) is None

    job = db.claim_next_review_job(available_stages=CoverageStage.SECURITY)
    assert job.attempts == 5 and job.chargeable_attempts == 1
    assert job.head_sha == "c" * 40 and job.audit_generation == 0
    db.finish_review_job(job.id, error="provider timeout", retry=True)
    now += 10
    assert db.claim_next_review_job().chargeable_attempts == 2


def test_manual_retry_reschedules_failed_job_but_not_superseded_sha(tmp_path) -> None:
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    args = {
        "owner": "o",
        "repo": "r",
        "pr_number": 1,
        "pr_url": "https://github.com/o/r/pull/1",
        "pr_title": "t",
        "installation_id": 1,
        "is_private": True,
    }
    assert db.enqueue_review_job(head_sha="f" * 40, **args)
    failed = db.claim_next_review_job()
    assert failed is not None
    db.finish_review_job(failed.id, error="provider unavailable")
    assert db.retry_review_job(failed.id)
    assert db.claim_next_review_job() is not None

    # A newer SHA must supersede even a failed job, and a manual retry must
    # never revive that stale SHA.
    db.finish_review_job(failed.id, error="provider unavailable")
    assert db.enqueue_review_job(head_sha="g" * 40, **args)
    assert not db.retry_review_job(failed.id)


def test_manual_retry_starts_a_fresh_attempt_budget_and_clears_provider(
    tmp_path, monkeypatch
) -> None:
    now = 1_700_000_000.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: now)
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=10,
        head_sha="a" * 40,
        pr_url="https://github.com/o/r/pull/10",
        pr_title="retry",
        installation_id=1,
        is_private=True,
    )
    for expected_attempt in range(1, 4):
        job = db.claim_next_review_job()
        assert job is not None
        assert job.attempts == expected_attempt
        db.set_review_job_execution(
            job.id,
            provider_used="codex-cli",
            fallback_used=True,
            models_attempted="claude-fable-5-1 -> gpt-5.6-sol",
            input_tokens=10,
        )
        db.finish_review_job(job.id, error="both_models_failed", retry=expected_attempt < 3)
        now += 300

    assert db.retry_review_job(job.id)
    [pending] = db.list_review_jobs()
    assert pending.attempts == 0
    assert pending.provider_used == ""
    assert pending.fallback_used is False
    assert pending.models_attempted == ""
    assert pending.input_tokens == 30
    retried = db.claim_next_review_job()
    assert retried is not None
    assert retried.attempts == 1


def test_automatic_retry_clears_previous_provider_when_claimed(tmp_path, monkeypatch) -> None:
    now = 1_700_000_000.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: now)
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=11,
        head_sha="b" * 40,
        pr_url="https://github.com/o/r/pull/11",
        pr_title="retry",
        installation_id=1,
        is_private=True,
    )
    first = db.claim_next_review_job()
    assert first is not None
    db.set_review_job_execution(
        first.id,
        provider_used="codex-cli",
        fallback_used=True,
        models_attempted="claude-fable-5-1 -> gpt-5.6-sol",
    )
    db.finish_review_job(first.id, error="provider timeout", retry=True)
    now += 10

    second = db.claim_next_review_job()
    assert second is not None
    assert second.attempts == 2
    [running] = db.list_review_jobs()
    assert running.error == ""
    assert running.provider_used == ""
    assert running.fallback_used is False
    assert running.models_attempted == ""


def test_dashboard_job_list_includes_provider_provenance(tmp_path) -> None:
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=2,
        head_sha="e" * 40,
        pr_url="https://github.com/o/r/pull/2",
        pr_title="provider fixture",
        installation_id=1,
        is_private=True,
    )
    job = db.claim_next_review_job()
    assert job is not None
    db.set_review_job_execution(
        job.id,
        provider_used="codex-cli",
        fallback_used=True,
        models_attempted="claude-fable-5-1 -> gpt-5.6-sol",
        audit_duration_ms=12_345,
        input_tokens=8_765,
        output_tokens=432,
    )
    db.finish_review_job(job.id)

    [listed] = db.list_review_jobs()
    assert listed.status == "completed"
    assert listed.provider_used == "codex-cli"
    assert listed.fallback_used is True
    assert listed.models_attempted == "claude-fable-5-1 -> gpt-5.6-sol"
    assert listed.audit_duration_ms == 12_345
    assert listed.input_tokens == 8_765
    assert listed.output_tokens == 432


def test_dashboard_job_metrics_accumulate_across_retries(tmp_path, monkeypatch) -> None:
    now = 1_700_000_000.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: now)
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=4,
        head_sha="i" * 40,
        pr_url="https://github.com/o/r/pull/4",
        pr_title="metrics fixture",
        installation_id=1,
        is_private=True,
    )

    first = db.claim_next_review_job()
    assert first is not None
    db.set_review_job_execution(
        first.id,
        provider_used="claude-cli",
        fallback_used=False,
        audit_duration_ms=1_500,
        input_tokens=100,
        output_tokens=20,
    )
    db.finish_review_job(first.id, error="provider timeout", retry=True)

    now += 10
    second = db.claim_next_review_job()
    assert second is not None
    db.set_review_job_execution(
        second.id,
        provider_used="codex-cli",
        fallback_used=True,
        audit_duration_ms=2_500,
        input_tokens=200,
        output_tokens=40,
    )
    db.finish_review_job(second.id)

    [listed] = db.list_review_jobs()
    assert listed.audit_duration_ms == 4_000
    assert listed.input_tokens == 300
    assert listed.output_tokens == 60


def test_existing_review_job_table_adds_execution_metric_columns(tmp_path) -> None:
    db_path = tmp_path / "app.db"
    db = AppDatabase(str(db_path), admin_password="test-password")
    db.close()

    with sqlite3.connect(db_path) as connection:
        connection.execute("ALTER TABLE mira_review_jobs DROP COLUMN audit_duration_ms")
        connection.execute("ALTER TABLE mira_review_jobs DROP COLUMN input_tokens")
        connection.execute("ALTER TABLE mira_review_jobs DROP COLUMN output_tokens")

    migrated = AppDatabase(str(db_path), admin_password="test-password")
    assert migrated._sqlite_conn is not None
    columns = {
        row[1]
        for row in migrated._sqlite_conn.execute("PRAGMA table_info(mira_review_jobs)").fetchall()
    }
    assert {"audit_duration_ms", "input_tokens", "output_tokens"} <= columns


def test_dashboard_job_list_includes_ocr_provenance(tmp_path) -> None:
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=3,
        head_sha="h" * 40,
        pr_url="https://github.com/o/r/pull/3",
        pr_title="OCR fixture",
        installation_id=1,
        is_private=True,
    )
    job = db.claim_next_review_job()
    assert job is not None
    db.set_review_job_ocr(
        job.id,
        status="degraded",
        version="open-code-review dev linux/amd64",
        duration_ms=91,
        error="invalid_preview",
    )
    db.finish_review_job(job.id)

    [listed] = db.list_review_jobs()
    assert listed.ocr_status == "degraded"
    assert listed.ocr_version == "open-code-review dev linux/amd64"
    assert listed.ocr_duration_ms == 91
    assert listed.ocr_error == "invalid_preview"


def test_dashboard_job_list_batches_latest_trace_summaries(tmp_path, monkeypatch) -> None:
    from unittest.mock import Mock

    from mira.ai.api import get_store
    from mira.dashboard import api
    from mira.dashboard.routers.core import list_review_jobs

    now = 1_700_000_000.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: now)
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    monkeypatch.setattr(api, "_app_db", db)
    store = get_store(db)

    def claim(number):
        assert db.enqueue_review_job(
            owner="o",
            repo="r",
            pr_number=number,
            head_sha="a" * 40,
            pr_url=f"https://github.com/o/r/pull/{number}",
            pr_title="review",
            installation_id=1,
            is_private=True,
        )
        job = db.claim_next_review_job()
        assert job is not None
        return job

    def trace(job, worker, status, stages):
        return {
            "id": f"audit:{job.id}:{now}",
            "job_id": job.id,
            "created_at": now,
            "updated_at": now,
            "attempt": job.attempts,
            "worker": worker,
            "status": status,
            "stages": stages,
        }

    historical = claim(1)
    store.save_run(trace(historical, 1, "failed", []))
    db.finish_review_job(historical.id, error="provider outage")
    now += 10
    assert db.retry_review_job(historical.id)
    retry = db.claim_next_review_job()
    assert retry is not None and retry.attempts == historical.attempts

    active = claim(2)
    model = {
        "provider": "codex-cli",
        "model": "example",
        "active_attempts": 1,
        "calls": 2,
        "calls_with_usage": 1,
        "usage_reported": True,
        "input_tokens": 7,
        "output_tokens": 2,
    }
    stages = [
        {"id": "review", "status": "running", "phases": ["waiting_for_session"], "models": [model]},
        {"id": "security", "status": "running", "phases": ["requesting"], "models": [model]},
    ]
    store.save_run(trace(active, 2, "running", stages))
    legacy = claim(3)
    store.save_run(trace(legacy, 1, "completed", [{"status": "failed", "models": []}]))
    db.finish_review_job(legacy.id)
    rows = Mock(wraps=store.rows)
    monkeypatch.setattr(store, "rows", rows)

    jobs = {job.id: job for job in list_review_jobs()}
    rows.assert_called_once()
    assert jobs[historical.id].audit_summary is None
    summary = jobs[active.id].audit_summary
    assert summary is not None and summary.worker == 2
    assert [stage.id for stage in summary.active_stages] == ["review", "security"]
    assert summary.models[0].active_attempts == 2
    assert len(summary.models) == 1
    totals = jobs[active.id].audit_totals
    assert totals is not None
    assert (totals.input_tokens, totals.output_tokens, totals.tokens_partial) == (14, 4, True)
    historical_summary = jobs[legacy.id].audit_summary
    assert historical_summary is not None and historical_summary.has_stage_failures
    assert historical_summary.result is None
    assert list_review_jobs(limit=1)[0].id == legacy.id
    assert list_review_jobs(limit=1, prioritize_active=True)[0].id == active.id

    now += 20
    store.save_run(
        {
            **trace(active, 2, "completed", []),
            "result": {"conclusion": "findings", "files_reviewed": 3, "files_total": 5},
        }
    )
    db.finish_review_job(active.id)
    summary = next(job.audit_summary for job in list_review_jobs() if job.id == active.id)
    assert summary is not None and summary.result is not None
    assert summary.active_stages == []
    assert summary.result.conclusion == "findings"
    assert summary.result.files_total == 5


def test_dashboard_recovers_totals_for_failed_preflight_attempts(tmp_path, monkeypatch) -> None:
    from mira.ai.api import get_store
    from mira.dashboard import api
    from mira.dashboard.routers.core import list_review_jobs

    now = 1_700_000_000.0
    monkeypatch.setattr(dashboard_db.time, "time", lambda: now)
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    monkeypatch.setattr(api, "_app_db", db)
    store = get_store(db)
    assert db.enqueue_review_job(
        owner="o",
        repo="r",
        pr_number=5,
        head_sha="a" * 40,
        pr_url="https://github.com/o/r/pull/5",
        pr_title="duplicate PR attempt",
        installation_id=1,
        is_private=True,
    )
    for attempt in range(1, 4):
        job = db.claim_next_review_job()
        assert job is not None and job.attempts == attempt
        trace = {
            "id": f"audit:{job.id}:{attempt}",
            "job_id": job.id,
            "created_at": now,
            "updated_at": now + 1.5,
            "finished_at": now + 1.5,
            "attempt": attempt,
            "status": "failed",
            "stages": [{"id": "ingestion", "started_at": now, "status": "completed", "models": []}],
        }
        store.save_run(trace)
        if attempt == 3:
            store.save_run(
                {
                    **trace,
                    "id": "metrics:" + trace["id"],
                    "job_metrics": {
                        "audit_duration_ms": 1500,
                        "input_tokens": 0,
                        "output_tokens": 0,
                    },
                }
            )
        db.finish_review_job(job.id, error="review already running", retry=attempt < 3)
        now += 60

    [listed] = list_review_jobs()
    assert listed.status == "failed"
    assert listed.audit_duration_ms == 1_500
    totals = listed.audit_totals
    assert totals is not None and totals.duration_ms == 4_500
    assert (totals.input_tokens, totals.output_tokens, totals.tokens_partial) == (0, 0, False)
