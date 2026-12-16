"""Durable Web pilot queue. Reservations never reset on deploy, failure or month change."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from typing import Any

from mira.db.postgres import connect

CAP_CENTS = 1000
PREFLIGHT_CENTS = 700  # USD 5.50 prior trials + 1.50 checkpoint build and supervised test.
RESERVE_CENTS = 150
_LOCK = 627012151
_COLUMNS = "run_id, attempt, pr, source, base, revision"


@dataclass(frozen=True)
class Run:
    run_id: int
    attempt: int
    pr: int
    source: str
    base: str
    revision: str

    @property
    def label(self) -> str:
        return f"mira-web-{self.run_id}-{self.attempt}"

    @property
    def key(self) -> tuple[int, int]:
        return self.run_id, self.attempt


class Queue:
    def __init__(self, url: str) -> None:
        self.url = url

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        # Serialise only admission decisions, never a network call or a test.
        with connect(self.url) as db, db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
            yield db

    def setup(self) -> None:
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS mira_web_ci (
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
                CREATE UNIQUE INDEX IF NOT EXISTS mira_web_ci_singleton
                ON mira_web_ci (active) WHERE active
            """)

    def _full(self, db: Any) -> bool:
        spent = db.execute("SELECT COALESCE(sum(reserved_cents),0) FROM mira_web_ci").fetchone()[0]
        return bool(PREFLIGHT_CENTS + spent + RESERVE_CENTS > CAP_CENTS)

    def enqueue(self, run: Run) -> str:
        with self.transaction() as db:
            row = db.execute(
                f"SELECT {_COLUMNS},state,superseded FROM mira_web_ci WHERE (run_id,attempt)=(%s,%s)",
                run.key,
            ).fetchone()
            if row:
                if Run(*row[:6]) != run:
                    return "conflict"
                return "superseded" if row[7] else str(row[6])
            if self._full(db):
                return "budget_exhausted"
            if db.execute(
                "SELECT 1 FROM mira_web_ci WHERE pr=%s AND (run_id,attempt)>(%s,%s)",
                (run.pr, *run.key),
            ).fetchone():
                return "superseded"
            db.execute(
                "UPDATE mira_web_ci SET superseded=true WHERE pr=%s AND (active OR state='queued')",
                (run.pr,),
            )
            db.execute(
                f"INSERT INTO mira_web_ci ({_COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s)", astuple(run)
            )
            return "queued"

    def claim(self) -> Run | None:
        with self.transaction() as db:
            db.execute("""UPDATE mira_web_ci SET state='expired'
                        WHERE state='queued' AND enqueued_at < now()-interval '150 seconds'""")
            if self._full(db):
                db.execute("UPDATE mira_web_ci SET state='budget_exhausted' WHERE state='queued'")
                return None
            row = db.execute(
                f"""
                UPDATE mira_web_ci SET active=true, started_at=now(), state='starting',
                      reserved_cents=%s
                WHERE (run_id,attempt)=(
                    SELECT run_id,attempt FROM mira_web_ci
                    WHERE state='queued' AND NOT superseded
                    AND NOT EXISTS (SELECT FROM mira_web_ci WHERE active)
                    ORDER BY enqueued_at,run_id LIMIT 1 FOR UPDATE SKIP LOCKED
                ) RETURNING {_COLUMNS}
            """,
                (RESERVE_CENTS,),
            ).fetchone()
            return Run(*row) if row else None

    def active(self) -> tuple[Run, str, str | None, int | None] | None:
        with connect(self.url) as db:
            row = db.execute(
                f"SELECT {_COLUMNS},state,sandbox,runner FROM mira_web_ci WHERE active"
            ).fetchone()
            return (Run(*row[:6]), row[6], row[7], row[8]) if row else None

    def takeover(self) -> tuple[Run, str, str | None, int | None] | None:
        # Fence an old worker before it can pass from starting to creating.
        # Never release an ambiguous create, even across a leadership change.
        with self.transaction() as db:
            row = db.execute(f"""
                UPDATE mira_web_ci SET state=CASE WHEN state='creating' THEN state ELSE 'recovering' END
                WHERE active RETURNING {_COLUMNS},state,sandbox,runner
            """).fetchone()
            return (Run(*row[:6]), row[6], row[7], row[8]) if row else None

    def release_recovered(self, run: Run) -> None:
        self.update(run, "state='failed',active=false", "state='recovering'")

    def update(self, run: Run, statement: str, guard: str, *args: object) -> None:
        with connect(self.url) as db:
            if (
                db.execute(
                    f"UPDATE mira_web_ci SET {statement} WHERE active AND ({guard}) AND (run_id,attempt)=(%s,%s)",
                    (*args, *run.key),
                ).rowcount
                != 1
            ):
                raise RuntimeError("Web reservation is no longer active")

    def creating(self, run: Run) -> None:
        self.update(
            run, "state='creating'", "state='starting' AND sandbox IS NULL AND NOT superseded"
        )

    def attach(self, run: Run, vm: str, runner: int | None) -> None:
        if runner is None:
            self.update(
                run, "state='starting',sandbox=%s", "state='creating' AND sandbox IS NULL", vm
            )
        else:
            self.update(
                run, "runner=%s", "state='starting' AND sandbox=%s AND runner IS NULL", runner, vm
            )

    def ready(self, run: Run) -> bool:
        with connect(self.url) as db:
            return bool(
                db.execute(
                    """UPDATE mira_web_ci SET state='ready'
                   WHERE active AND state='starting' AND NOT superseded AND sandbox IS NOT NULL AND runner IS NOT NULL
                   AND (run_id,attempt)=(%s,%s) RETURNING 1""",
                    run.key,
                ).fetchone()
            )

    def current(self, run: Run) -> bool:
        with connect(self.url) as db:
            return bool(
                db.execute(
                    """SELECT 1 FROM mira_web_ci WHERE active AND state!='recovering' AND NOT superseded
                   AND started_at > now()-interval '24 minutes'
                   AND (run_id,attempt)=(%s,%s)""",
                    run.key,
                ).fetchone()
            )

    def finish(self, run: Run, state: str) -> None:
        self.update(run, "state=%s, active=false", "state IN ('starting','ready')", state)
