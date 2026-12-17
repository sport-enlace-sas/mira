"""Exercise Web CI admission and cost reporting against a disposable PostgreSQL schema."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest


@pytest.fixture
def db_url():
    url = os.environ.get("MIRA_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set MIRA_TEST_POSTGRES_URL to a disposable PostgreSQL database")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    schema = "web_" + uuid4().hex
    name = sql.Identifier(schema)
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            yield make_conninfo(url, options=f"-c search_path={schema}")
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


def request(n, *, pr=1, attempt=1):
    from mira.web_ci.queue import Run

    return Run(n, attempt, pr, "a" * 40, "b" * 40, f"{n:040x}")


def test_duplicate_delivery_claims_one_slot(db_url):
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    first = request(10)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(q.enqueue, [first, first])) == ["queued", "queued"]
        q.enqueue(request(11, pr=2))
        claimed = list(pool.map(lambda _: Queue(db_url).claim(), range(2)))
    assert claimed.count(first) == 1
    assert claimed.count(None) == 1
    assert q.enqueue(first) == "starting"
    assert Queue(db_url).claim() is None


def test_queue_is_singleton_across_restarts_without_a_spending_limit(db_url):
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    for attempt in range(1, 10):
        run = request(1, attempt=attempt)
        assert q.enqueue(run) == "queued"
        assert q.claim() == run
        q.finish(run, "failed" if attempt == 1 else "done")

    q = Queue(db_url)
    q.setup()
    assert q.enqueue(request(1)) == "failed"
    assert q.enqueue(run) == "done"
    assert (q.budget().done, q.budget().failed) == (8, 1)
    assert q.budget().reserved_cents == q.budget().held_cents == 0

    first, second = request(2, pr=2), request(3, pr=3)
    assert q.enqueue(first) == q.enqueue(second) == "queued"
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda _: Queue(db_url).claim(), range(2)))
    assert claims.count(first) == claims.count(None) == 1
    q.finish(first, "done")
    assert q.claim() == second
    assert q.claim() is None


def test_superseded_revision_cannot_publish_success(db_url):
    from dataclasses import replace

    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    old = request(10)
    new = request(11)
    q.enqueue(old)
    assert q.claim() == old
    q.creating(old)
    q.attach(old, "vm-1", None)
    q.attach(old, "vm-1", 987)
    assert q.enqueue(new) == "queued"
    assert q.enqueue(old) == "superseded"
    assert q.enqueue(replace(old, revision="c" * 40)) == "conflict"
    assert not q.ready(old)
    assert q.claim() is None
    q.finish(old, "done")
    assert q.enqueue(old) == "superseded"
    assert q.claim() == new


def test_lost_lease_never_reallocates_an_unknown_machine(db_url):
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    q.enqueue(request(1))
    run = q.claim()
    q.creating(run)
    restarted = Queue(db_url)
    assert restarted.active() == (run, "creating", None, None)
    restarted.enqueue(request(2, pr=2))
    assert restarted.claim() is None
    restarted.attach(run, "vm-id", None)
    assert restarted.active() == (run, "starting", "vm-id", None)


def test_lease_covers_setup_runner_and_shutdown_without_reassigning_the_vm(db_url):
    from mira.db.postgres import connect
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    run = request(31)
    q.enqueue(run)
    assert q.claim() == run
    q.creating(run)
    q.attach(run, "vm-long-job", None)
    q.attach(run, "vm-long-job", 77)
    assert q.ready(run)
    with connect(db_url) as db:
        # Even after full startup and the outer command timeout, cleanup has time.
        db.execute("UPDATE mira_web_ci SET started_at=now()-interval '116 minutes 25 seconds'")
        assert q.current(run)
        db.execute("UPDATE mira_web_ci SET started_at=now()-interval '118 minutes'")
        assert not q.current(run)
    assert q.enqueue(request(32, pr=2)) == "queued"
    assert q.claim() is None
    assert q.active() == (run, "ready", "vm-long-job", 77)


def test_recovery_fences_the_previous_worker_before_vm_creation(db_url):
    from mira.web_ci.queue import Queue

    old = Queue(db_url)
    old.setup()
    old.enqueue(request(21))
    run = old.claim()
    new = Queue(db_url)
    assert new.takeover() == (run, "recovering", None, None)
    with pytest.raises(RuntimeError):
        old.creating(run)
    with pytest.raises(RuntimeError):
        old.finish(run, "failed")
    new.release_recovered(run)
    new.enqueue(request(22))
    run = new.claim()
    new.creating(run)
    assert old.takeover() == (run, "creating", None, None)
    with pytest.raises(RuntimeError):
        old.release_recovered(run)
    assert new.claim() is None


def test_deferred_jit_survives_restart_without_holding_or_reusing_capacity(db_url):
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    run = request(71)
    q.enqueue(run)
    assert q.claim() == run
    q.creating(run)
    q.attach(run, "vm", None)
    q.attach(run, "vm", 301)
    assert q.ready(run)
    with pytest.raises(RuntimeError):
        q.defer_runner(run, "vm", 301)
    q.destroyed(run, "vm", None, datetime.now(UTC))
    with pytest.raises(RuntimeError):
        q.defer_runner(run, "other", 301)
    with pytest.raises(RuntimeError):
        q.defer_runner(run, "vm", 999)
    q.defer_runner(run, "vm", 301)
    assert q.next_runner_cleanup() is None
    q.finish(run, "failed")
    restarted = Queue(db_url)
    restarted.setup()
    assert restarted.next_runner_cleanup() is None
    next_run = request(72)
    assert restarted.enqueue(next_run) == "queued"
    assert restarted.claim() == next_run

    def make_due():
        with restarted.transaction() as db:
            db.execute(
                "UPDATE mira_web_ci SET runner_cleanup_at=now() WHERE runner_cleanup_at IS NOT NULL"
            )

    make_due()
    assert restarted.next_runner_cleanup() == (run, "vm", 301)
    assert restarted.next_runner_cleanup() is None
    restarted.runner_removed(run, "vm", 999)
    make_due()
    assert restarted.next_runner_cleanup() == (run, "vm", 301)
    restarted.runner_removed(run, "vm", 301)
    make_due()
    assert restarted.next_runner_cleanup() is None
    assert restarted.current(next_run)


def test_upgrade_keeps_legacy_unknown_costs_and_only_settles_verified_attempt(db_url):
    from mira.db.postgres import connect
    from mira.web_ci.queue import Queue
    from mira.web_ci.reconcile import Receipt, reconcile

    # Snapshot of the original schema and seven consumed pilot reservations.
    with connect(db_url) as db:
        db.execute("""
            CREATE TABLE mira_web_ci (
                run_id bigint NOT NULL, attempt integer NOT NULL,
                pr integer NOT NULL, source text NOT NULL, base text NOT NULL,
                revision text NOT NULL, state text NOT NULL DEFAULT 'queued',
                enqueued_at timestamptz NOT NULL DEFAULT now(),
                started_at timestamptz, active boolean NOT NULL DEFAULT false,
                superseded boolean NOT NULL DEFAULT false,
                reserved_cents integer NOT NULL DEFAULT 0,
                sandbox text, runner bigint, PRIMARY KEY (run_id, attempt)
            )
        """)
        db.execute("""
            INSERT INTO mira_web_ci (run_id,attempt,pr,source,base,revision,state,reserved_cents,sandbox)
            SELECT n,1,n,'s','b','r',CASE WHEN n=1 THEN 'failed' ELSE 'done' END,150,'vm-'||n
            FROM generate_series(1,7) AS n
        """)
    q = Queue(db_url)
    q.setup()
    retry = request(7, pr=7, attempt=2)
    # The seven old reservations exhausted the original pilot. Both decisions
    # must allow this new attempt before any historical cost is reconciled.
    assert q.enqueue(retry) == "queued"
    assert q.claim() == retry
    before = q.budget()
    assert (before.reserved_cents, before.held_cents, before.actual_cents) == (1050, 1050, None)
    assert (before.done, before.failed) == (6, 1)

    receipt = Receipt(1, 1, "vm-1", Decimal("0.9941"), "invoice-32-line-5", "operator")
    assert reconcile(q, receipt) == before  # Dry run by default.
    assert q.budget() == before
    assert reconcile(q, receipt, apply=True).actual_cents == 100
    q = Queue(db_url)
    q.setup()
    after = q.budget()
    assert (after.reserved_cents, after.held_cents, after.actual_cents) == (1050, 900, 100)
    assert q.enqueue(retry) == "starting"
    next_pr = request(8, pr=8)
    assert q.enqueue(next_pr) == "queued"
    assert q.claim() is None
    q.finish(retry, "done")
    assert q.claim() == next_pr
    with connect(db_url) as db:
        assert db.execute("""
            SELECT run_id,attempt,sandbox,actual_usd,evidence,operator,recorded_at IS NOT NULL
            FROM mira_web_ci_costs
        """).fetchall() == [
            (1, 1, "vm-1", Decimal("0.9941"), "invoice-32-line-5", "operator", True)
        ]


def test_verified_cost_above_the_former_limit_does_not_block_a_retry(db_url):
    from dataclasses import replace

    from mira.web_ci.queue import Queue
    from mira.web_ci.reconcile import Receipt, reconcile

    q = Queue(db_url)
    q.setup()
    run = request(12)
    assert q.enqueue(run) == "queued"
    assert q.claim() == run
    q.creating(run)
    q.attach(run, "vm", None)
    receipt = Receipt(12, 1, "vm", Decimal("21.501"), "invoice-32-line-6", "operator")
    with pytest.raises(ValueError):
        reconcile(q, receipt, apply=True)
    q.finish(run, "failed")
    for changes in (
        {"sandbox": "other"},
        {"attempt": 2},
        {"operator": " "},
        {"evidence": ""},
        {"actual_usd": Decimal("0")},
        {"actual_usd": Decimal("-1")},
        {"actual_usd": Decimal("NaN")},
        {"actual_usd": Decimal("Infinity")},
    ):
        with pytest.raises(ValueError):
            reconcile(q, replace(receipt, **changes), apply=True)
    assert q.budget().held_cents == 0
    assert reconcile(q, receipt, apply=True).actual_cents == 2151
    retry = request(12, attempt=2)
    assert q.enqueue(retry) == "queued"
    assert q.claim() == retry


def test_concurrent_receipts_cannot_double_credit_one_vm(db_url):
    from mira.web_ci.queue import Queue
    from mira.web_ci.reconcile import Receipt, reconcile

    q = Queue(db_url)
    q.setup()
    for n in (1, 2):
        run = request(n)
        q.enqueue(run)
        assert q.claim() == run
        q.creating(run)
        q.attach(run, f"vm-{n}", None)
        q.finish(run, "done")

    def apply(n):
        try:
            receipt = Receipt(n, 1, f"vm-{n}", Decimal("0.11"), "invoice-32-line-7", "operator")
            reconcile(q, receipt, apply=True)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(apply, [1, 1, 2])) == [False, False, True]
    assert (q.budget().actual_cents, q.budget().held_cents) == (11, 0)


def test_sandbox_timing_and_estimate_report_manual_monitoring(db_url, caplog):
    from mira.db.postgres import connect
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    run = request(123)
    q.enqueue(run)
    q.claim()
    q.creating(run)
    q.attach(run, "vm", None)
    start = datetime(2026, 12, 17, tzinfo=UTC)
    end = start + timedelta(seconds=60, milliseconds=1)
    q.destroyed(run, "vm", start, end)
    q.finish(run, "done")
    with caplog.at_level("INFO"):
        q.report(run, "failure")
    with connect(db_url) as db:
        assert db.execute("""
            SELECT sandbox_created_at, sandbox_removed_at, estimated_cents, web_conclusion
            FROM mira_web_ci
        """).fetchone() == (start, end, 12, "failure")
    assert "sandbox_seconds=61" in caplog.text
    assert "web_conclusion=failure" in caplog.text
    assert "estimated_cents=12" in caplog.text
    assert "cost_control=manual" in caplog.text
    assert "remaining_cents" not in caplog.text
    assert q.budget().held_cents == 0
    assert q.budget().actual_cents is None


def test_missing_duration_remains_unknown_on_recovery(db_url):
    from mira.db.postgres import connect
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    run = request(77)
    q.enqueue(run)
    q.claim()
    q.creating(run)
    q.attach(run, "vm", None)
    q.takeover()
    q.destroyed(run, "vm", None, datetime.now(UTC))
    q.release_recovered(run)
    q.report(run, None)
    with connect(db_url) as db:
        assert db.execute("""
            SELECT sandbox_created_at, sandbox_removed_at IS NOT NULL, estimated_cents, web_conclusion
            FROM mira_web_ci
        """).fetchone() == (None, True, None, None)
    assert q.budget().held_cents == 0


async def test_manual_reconciliation_checks_retired_guest_and_defaults_to_preview(
    db_url, monkeypatch, capsys
):
    import json

    import httpx

    from mira.web_ci.queue import Queue
    from mira.web_ci.reconcile import main

    q = Queue(db_url)
    q.setup()
    run = request(33)
    q.enqueue(run)
    q.claim()
    q.creating(run)
    q.attach(run, "vm", None)
    q.finish(run, "done")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("MIRA_WEB_RAILWAY_TOKEN", "secret")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "review")
    guest = {"id": "vm", "environmentId": "review", "status": "DESTROYED"}

    async def handle(_transport, request):
        assert request.headers["Project-Access-Token"] == "secret"
        data = json.loads(request.content)
        assert data["variables"] == {"id": "vm", "env": "review"}
        assert "sandbox(" in data["query"] and "mutation" not in data["query"]
        return httpx.Response(200, json={"data": {"sandbox": guest}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    args = [
        "--run-id",
        "33",
        "--attempt",
        "1",
        "--sandbox",
        "vm",
        "--gross-usd",
        "0.007",
        "--evidence",
        "invoice-39-line-1",
        "--operator",
        "ops",
    ]
    await main(args)
    preview = json.loads(capsys.readouterr().out)
    assert preview["applied"] is False
    assert preview["cap_cents"] is preview["remaining_cents"] is None
    assert preview["reserved_cents"] == 0
    assert preview["receipt_cents"] == 1
    assert q.budget().actual_cents is None
    for change in ({"id": "other"}, {"status": "RUNNING"}, {"environmentId": "elsewhere"}):
        with monkeypatch.context() as patch:
            for key, value in change.items():
                patch.setitem(guest, key, value)
            with pytest.raises(ValueError):
                await main([*args, "--apply"])
        assert q.budget().held_cents == 0
    await main([*args, "--apply"])
    result = json.loads(capsys.readouterr().out)
    assert result["applied"] is True and result["remaining_cents"] is None
    assert result["actual_cents"] == 1
    assert q.budget().actual_cents == 1


async def test_recovered_sandbox_estimate_is_recorded_without_blocking_the_queue(db_url):
    from unittest.mock import AsyncMock

    from mira.web_ci.queue import Queue
    from mira.web_ci.worker import Worker

    q = Queue(db_url)
    q.setup()
    run = request(76)
    q.enqueue(run)
    q.claim()
    q.creating(run)
    q.attach(run, "vm", None)
    q.attach(run, "vm", 11)
    start = datetime.now(UTC) - timedelta(minutes=59, seconds=30)
    worker = Worker(q, AsyncMock(), AsyncMock(), AsyncMock())
    worker.railway.destroy.side_effect = [start, None]
    worker.runners.remove.side_effect = [TimeoutError(), None]
    with pytest.raises(TimeoutError):
        await worker.cleanup(run, "vm", 11, "done")
    assert q.active()
    await worker.recover()
    with q.transaction() as db:
        assert db.execute("SELECT estimated_cents FROM mira_web_ci").fetchone() == (206,)
    assert q.budget().held_cents == 0
    assert q.budget().actual_cents is None
    assert q.enqueue(request(81)) == "queued"
    assert q.claim() == request(81)


def test_verified_orphan_runner_can_be_deferred_during_recovery(db_url):
    from mira.web_ci.queue import Queue

    q = Queue(db_url)
    q.setup()
    run = request(83)
    q.enqueue(run)
    assert q.claim() == run
    q.creating(run)
    q.attach(run, "vm", None)
    assert q.takeover() == (run, "recovering", "vm", None)
    q.destroyed(run, "vm", None, datetime.now(UTC))
    q.defer_runner(run, "vm", 301)
    assert q.active() == (run, "recovering", "vm", 301)
    with pytest.raises(RuntimeError):
        q.defer_runner(run, "vm", 302)
    q.release_recovered(run)
