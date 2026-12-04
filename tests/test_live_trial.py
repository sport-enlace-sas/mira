import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

from mira.config import MiraConfig, ReviewConfig
from mira.core.live_trial import (
    WINDOW_SECONDS,
    LiveTrial,
    admit_pr,
    assigned_pr,
    configured_trial,
    job_arms,
    start_trial,
)
from mira.dashboard.db import AppDatabase
from mira.platforms.github import webhook


def test_balanced_new_prs_are_sticky_and_window_does_not_restart(tmp_path):
    db = AppDatabase(str(tmp_path / "app.db"))
    trial = LiveTrial("balanced", frozenset({"org/pay", "org/reg"}))
    assert start_trial(db, trial, now=1000) == start_trial(db, trial, now=2000)
    assert admit_pr(db, trial, "org/pay", 1, received_at=999) is None
    db.enqueue_review_job(
        owner="org",
        repo="pay",
        pr_number=99,
        head_sha="f" * 40,
        pr_url="url",
        pr_title="old",
        installation_id=1,
        is_private=True,
    )
    db._exec("UPDATE mira_review_jobs SET created_at=500 WHERE pr_number=99")
    assert admit_pr(db, trial, "org/pay", 99, received_at=1010) is None
    seen = []
    for i in range(1, 11):
        repo = "org/pay" if i % 3 else "org/reg"
        decision = admit_pr(db, trial, repo, i, received_at=1100 + i)
        assert decision.arm == admit_pr(db, trial, repo.upper(), i, received_at=1200).arm
        seen.append(decision.arm)
        assert abs(seen.count("v1") - seen.count("v2")) <= 1
    assert seen.count("v1") == seen.count("v2") == 5
    assert admit_pr(db, trial, "org/pay", 11, received_at=1000 + WINDOW_SECONDS) is None
    assert admit_pr(db, trial, "org/pay", 1, received_at=1001 + WINDOW_SECONDS).arm == seen[0]
    assert admit_pr(db, trial, "org/other", 12, received_at=1200) is None
    with pytest.raises(ValueError):
        start_trial(db, replace(trial, repositories=frozenset({"org/new"})), now=2000)


@pytest.mark.asyncio
async def test_webhook_assigns_one_visible_engine_per_pr_and_sha(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_LIVE_TRIAL_ID", "canary")
    monkeypatch.setenv("MIRA_LIVE_TRIAL_REPOS", "org/api")
    db = AppDatabase(str(tmp_path / "db"))
    trial = configured_trial()
    start_trial(db, trial)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    monkeypatch.setattr(
        webhook, "load_config", lambda: MiraConfig(review=ReviewConfig(exact_coverage=True))
    )
    monkeypatch.setattr(webhook, "_record_pr_contribution", lambda *_: None)
    auth = SimpleNamespace(get_bot_identity=AsyncMock(return_value="mira"))
    for number in (11, 20):
        for sha in ("a" * 40, "a" * 40, "b" * 40):
            event = {
                "action": "opened" if sha == "a" * 40 else "synchronize",
                "installation": {"id": 1},
                "repository": {"full_name": "org/api", "name": "api", "owner": {"login": "org"}},
                "pull_request": {
                    "number": number,
                    "draft": False,
                    "head": {"sha": sha},
                    "base": {"sha": "c" * 40},
                    "updated_at": "2026-12-03T22:00:00Z",
                },
            }
            assert (
                await webhook.dispatch_github_event(
                    "pull_request", event, auth, "mira", BackgroundTasks()
                )
                == "processing"
            )
    rows = db.list_review_jobs()
    assert len(rows) == 4
    arms = job_arms(db, [j.id for j in rows])
    assert set(arms.values()) == {"v1", "v2"}
    for job in rows:
        assert assigned_pr(db, trial, "org/api", job.pr_number) == arms[job.id]
        assert bool(job.base_sha) == (arms[job.id] == "v2")
    assert db._rows("SELECT COUNT(DISTINCT event_base) FROM mira_live_trial_jobs") == [(1,)]


def test_concurrent_postgres_admission_remains_even_and_idempotent():
    url = os.getenv("MIRA_ADMISSION_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("CI PostgreSQL")
    from concurrent.futures import ThreadPoolExecutor

    db = AppDatabase(url)
    trial = LiveTrial("test-" + uuid4().hex, frozenset({"trial/repository"}))
    start_trial(db, trial)
    numbers = [1, 2, 7, 11, 4, 9, 6, 3, 5, 8] * 2
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda n: admit_pr(db, trial, "trial/repository", n), numbers))
    assert db._rows(
        "SELECT arm,count(*) FROM mira_live_trial_prs WHERE trial_id=? GROUP BY arm ORDER BY arm",
        (trial.id,),
    ) == [("v1", 5), ("v2", 5)]


def test_report_keeps_cancellations_and_background_costs_separate(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mira.ai import api as ai_api
    from mira.dashboard.routers import core

    db = AppDatabase(str(tmp_path / "report.db"))
    monkeypatch.setenv("MIRA_LIVE_TRIAL_ID", "report")
    monkeypatch.setenv("MIRA_LIVE_TRIAL_REPOS", "org/pay")
    trial = configured_trial()
    start_trial(db, trial, now=100)
    monkeypatch.setattr(core._api, "_app_db", db)
    monkeypatch.setattr(core._api, "_require_admin", lambda _: None)
    store = SimpleNamespace(review_traces=lambda ids: {}, review_report_summaries=lambda ids: {})
    monkeypatch.setattr(ai_api, "get_store", lambda database: store)
    for pr in (1, 100):
        choice = admit_pr(db, trial, "org/pay", pr, received_at=110)
        assert db.enqueue_review_job(
            owner="org",
            repo="pay",
            pr_number=pr,
            head_sha="a" * 40,
            pr_url="url",
            pr_title="",
            installation_id=1,
            is_private=True,
            trial_assignment=choice,
            trial_base="c" * 40,
        )
    rows = db.list_review_jobs()
    db.cancel_review_job(rows[0].id)
    store.review_report_summaries = lambda ids: {
        rows[1].id: {
            "status": "completed",
            "duration_ms": 5,
            "history": [
                {"input_tokens": 30, "output_tokens": 4, "duration_ms": 5, "finished_at": 130}
            ],
        }
    }
    assert db.claim_next_review_job().id == rows[1].id
    db.set_review_job_execution(
        rows[1].id, provider_used="codex", fallback_used=False, input_tokens=100, output_tokens=5
    )
    db.finish_review_job(rows[1].id)
    results = core.live_review_trial(None)
    assert len(results["versions"]) == 2
    completed = next(v for v in results["versions"] if v["state"] == "completed")
    assert completed["tokens_observed"] == 139 and completed["tokens_complete"]
    assert completed["verified_check_ms"] is None
    assert completed["total_elapsed_ms"] == 20000
    cancelled = next(v for v in results["versions"] if v["state"] == "cancelled")
    assert cancelled["tokens_observed"] is None and not cancelled["tokens_complete"]
    assert sum(arm["assigned_prs"] for arm in results["arms"].values()) == 2
    trace = {
        "attempt": 1,
        "status": "completed",
        "stages": [],
        "created_at": 111,
        "updated_at": 119,
        "finished_at": 119,
        "worker": 1,
        "result": {
            "conclusion": "findings",
            "published_check_at": 118,
            "trial_verified": True,
            "reviewed_head_sha": "a" * 40,
            "reviewed_base_sha": "b" * 40,
        },
    }
    store.review_traces = lambda ids: {rows[1].id: [(trace, True)]}

    def verified_time():
        return next(
            row["verified_check_ms"]
            for row in core.live_review_trial(None)["versions"]
            if row["job"] == rows[1].id
        )

    assert verified_time() is None
    trace["result"]["reviewed_base_sha"] = "c" * 40
    assert verified_time() == 8000


@pytest.mark.asyncio
async def test_workers_apply_the_persisted_arm_to_the_engine(tmp_path, monkeypatch):
    import asyncio
    import json
    from dataclasses import asdict

    from mira import providers
    from mira.ai import runtime
    from mira.dashboard import api
    from mira.models import PRInfo
    from mira.platforms import handlers, server

    db = AppDatabase(str(tmp_path / "workers.db"))
    monkeypatch.setenv("MIRA_LIVE_TRIAL_ID", "worker-test")
    monkeypatch.setenv("MIRA_LIVE_TRIAL_REPOS", "org/api")
    trial = configured_trial()
    start_trial(db, trial)
    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setattr(runtime, "current", lambda: None)
    info_by_url = {}
    expected = {}
    for pr in (101, 107):
        arm = admit_pr(db, trial, "org/api", pr)
        url = f"https://github.com/org/api/pull/{pr}"
        info = PRInfo(
            "t", "", "main", "topic", url, pr, "org", "api", head_sha="a" * 40, base_sha="b" * 40
        )
        info_by_url[url] = info
        expected[pr] = arm.arm == "v2"
        db.enqueue_review_job(
            owner="org",
            repo="api",
            pr_number=pr,
            head_sha=info.head_sha,
            pr_url=url,
            pr_title="t",
            installation_id=1,
            is_private=True,
            trial_assignment=arm,
            trial_base=info.base_sha,
            snapshot_data=json.dumps(asdict(info)) if expected[pr] else "",
        )

    async def get_info(url):
        return info_by_url[url]

    monkeypatch.setattr(
        providers, "create_provider", lambda *_: SimpleNamespace(get_pr_info=get_info)
    )
    observed = {}
    finished = asyncio.Event()

    async def review(_provider, owner, repo, number, *args, **kwargs):
        observed[number] = kwargs["adaptive_override"]
        if len(observed) == len(expected):
            finished.set()
        return True

    monkeypatch.setattr(handlers, "run_pr_review", review)
    worker = asyncio.create_task(
        server._consume_review_jobs(
            SimpleNamespace(get_installation_token=AsyncMock()), "mira", MiraConfig(), worker=1
        )
    )
    try:
        await asyncio.wait_for(finished.wait(), timeout=3)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert observed == expected and set(observed.values()) == {True, False}
