"""Exercise the pilot reservation cap against a disposable PostgreSQL schema."""

import os
from concurrent.futures import ThreadPoolExecutor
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


@pytest.fixture
def two_slots(monkeypatch):
    # Exercise fencing with a second attempt, independent of the live pilot balance.
    from mira.web_ci import queue

    monkeypatch.setattr(queue, "CAP_CENTS", queue.PREFLIGHT_CENTS + 2 * queue.RESERVE_CENTS)


def test_duplicate_delivery_claims_one_slot(db_url, two_slots):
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


def test_cap_persists_across_restart_and_failed_attempts(db_url):
    from mira.web_ci.queue import CAP_CENTS, PREFLIGHT_CENTS, RESERVE_CENTS, Queue

    assert PREFLIGHT_CENTS == 850
    assert RESERVE_CENTS == 150
    assert CAP_CENTS == 2000
    assert divmod(CAP_CENTS - PREFLIGHT_CENTS, RESERVE_CENTS) == (7, 100)

    q = Queue(db_url)
    q.setup()
    # Charge a failed run before restart. Neither redelivery nor restart refunds it.
    run = request(1)
    assert q.enqueue(run) == "queued"
    assert q.claim() == run
    q.finish(run, "failed")
    q = Queue(db_url)
    q.setup()
    assert q.enqueue(run) == "failed"
    for n in range(2, 7):
        retry = request(1, attempt=n)
        assert q.enqueue(retry) == "queued"
        assert q.claim() == retry
        q.finish(retry, "done")

    # Two PRs arrive before the last slot is claimed. Only one can start.
    last = request(2, pr=2)
    extra = request(3, pr=3)
    assert q.enqueue(last) == q.enqueue(extra) == "queued"
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda _: Queue(db_url).claim(), range(2)))
    assert claims.count(last) == claims.count(None) == 1
    q.finish(last, "done")
    assert q.claim() is None
    assert q.enqueue(extra) == "budget_exhausted"
    assert Queue(db_url).enqueue(request(4, pr=4)) == "budget_exhausted"
    assert q.enqueue(run) == "failed"


def test_superseded_revision_cannot_publish_success(db_url, two_slots):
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


def test_lost_lease_never_reallocates_an_unknown_machine(db_url, two_slots):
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


def test_recovery_fences_the_previous_worker_before_vm_creation(db_url, two_slots):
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
