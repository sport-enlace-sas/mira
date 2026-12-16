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
    monkeypatch.setattr("mira.web_ci.queue.PREFLIGHT_CENTS", 700)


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

    # Includes image preparation and the supervised restore benchmark.
    assert PREFLIGHT_CENTS == 850
    assert RESERVE_CENTS == 150
    assert PREFLIGHT_CENTS + RESERVE_CENTS == CAP_CENTS == 1000
    q = Queue(db_url)
    q.setup()
    run = request(1)
    assert q.enqueue(run) == "queued"
    assert q.enqueue(request(2, pr=2)) == "queued"
    assert q.claim() == run
    q.finish(run, "failed")
    q = Queue(db_url)
    q.setup()
    assert q.enqueue(request(3)) == "budget_exhausted"
    assert q.enqueue(request(1)) == "failed"
    assert q.claim() is None
    assert q.enqueue(request(2, pr=2)) == "budget_exhausted"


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
