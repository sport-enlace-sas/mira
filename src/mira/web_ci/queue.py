"""Durable Web CI queue. Costs are tracked for manual monitoring only."""

import logging
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from datetime import datetime, timedelta
from typing import Any

from mira.db.postgres import connect

log = logging.getLogger(__name__)
# The lease starts at claim, before registration. Keep the shell watchdog and
# the supervisor ahead of Railway's outer command timeout, with room for cleanup.
STARTUP_SECONDS = 145
GITHUB_JOB_MINUTES = 110
RUNNER_MINUTES = GITHUB_JOB_MINUTES + 3
COMMAND_SECONDS = (RUNNER_MINUTES + 1) * 60
_LEASE = timedelta(seconds=STARTUP_SECONDS + COMMAND_SECONDS, minutes=1)

PREFLIGHT_CENTS = 850  # USD 7 prior allocation + 1.50 preinstalled image and replay.
_LOCK = 627012151
_COLUMNS = "run_id, attempt, pr, source, base, revision"


@dataclass(frozen=True)
class Budget:
    reserved_cents: int
    held_cents: int
    actual_cents: int | None
    done: int
    failed: int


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
            db.execute("""
                ALTER TABLE mira_web_ci
                    ADD COLUMN IF NOT EXISTS sandbox_created_at timestamptz,
                    ADD COLUMN IF NOT EXISTS sandbox_removed_at timestamptz,
                    ADD COLUMN IF NOT EXISTS runner_cleanup_at timestamptz,
                    ADD COLUMN IF NOT EXISTS estimated_cents integer,
                    ADD COLUMN IF NOT EXISTS web_conclusion text
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS mira_web_ci_costs (
                    run_id bigint NOT NULL, attempt integer NOT NULL,
                    sandbox text NOT NULL UNIQUE,
                    actual_usd numeric NOT NULL CHECK (actual_usd > 0 AND actual_usd < 'Infinity'::numeric),
                    evidence text NOT NULL UNIQUE, operator text NOT NULL,
                    recorded_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (run_id, attempt),
                    FOREIGN KEY (run_id, attempt) REFERENCES mira_web_ci (run_id, attempt)
                )
            """)
            log.info("MIRA Web CI cost_control=manual %s", self._budget(db))

    def _budget(self, db: Any) -> Budget:
        # Round each verified gross amount up separately, including overruns.
        # Only historical reservations contribute to holds. New estimates are informational.
        row = db.execute("""
            SELECT COALESCE(sum(q.reserved_cents),0),
                   COALESCE(sum(GREATEST(q.reserved_cents,q.estimated_cents))
                            FILTER (WHERE q.reserved_cents > 0 AND c.actual_usd IS NULL),0),
                   sum(ceil(c.actual_usd * 100))::bigint,
                   count(*) FILTER (WHERE q.state='done'),
                   count(*) FILTER (WHERE q.state='failed')
            FROM mira_web_ci q LEFT JOIN mira_web_ci_costs c
              ON (q.run_id,q.attempt,q.sandbox)=(c.run_id,c.attempt,c.sandbox)
             AND NOT q.active AND q.state IN ('done','failed')
        """).fetchone()
        return Budget(*row)

    def budget(self) -> Budget:
        with connect(self.url) as db:
            return self._budget(db)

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
            row = db.execute(
                f"""
                UPDATE mira_web_ci SET active=true, started_at=now(), state='starting'
                WHERE (run_id,attempt)=(
                    SELECT run_id,attempt FROM mira_web_ci
                    WHERE state='queued' AND NOT superseded
                    AND NOT EXISTS (SELECT FROM mira_web_ci WHERE active)
                    ORDER BY enqueued_at,run_id LIMIT 1 FOR UPDATE SKIP LOCKED
                ) RETURNING {_COLUMNS}
            """,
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
                   AND started_at > now() - %s
                   AND (run_id,attempt)=(%s,%s)""",
                    (_LEASE, *run.key),
                ).fetchone()
            )

    def finish(self, run: Run, state: str) -> None:
        self.update(run, "state=%s, active=false", "state IN ('starting','ready')", state)

    def destroyed(self, run: Run, vm: str, created: datetime | None, removed: datetime) -> None:
        # https://docs.railway.com/sandboxes#pricing
        # Full-size 24 vCPU / 24 GB at 926 / 463 micro-USD per minute, plus
        # 1 GB egress. This is a monitoring estimate, separate from verified costs.
        estimate = None
        if created and created < removed:
            minutes = math.ceil((removed - created).total_seconds() / 60)
            estimate = math.ceil(minutes * 24 * (926 + 463) / 10_000) + 5
        self.update(
            run,
            """sandbox_created_at=COALESCE(sandbox_created_at,%s),
               sandbox_removed_at=COALESCE(sandbox_removed_at,%s),
               estimated_cents=COALESCE(estimated_cents,%s)""",
            "sandbox=%s",
            created,
            removed,
            estimate,
            vm,
        )

    def defer_runner(self, run: Run, vm: str, runner: int) -> None:
        # Persist before freeing the slot. A crash here leaves normal recovery in charge.
        self.update(
            run,
            # Recovery can discover the exact offline JIT before attach
            # persisted its ID. Never overwrite a different registration.
            "runner=%s, runner_cleanup_at=now()+interval '1 minute'",
            "sandbox=%s AND (runner=%s OR runner IS NULL) AND sandbox_removed_at IS NOT NULL",
            runner,
            vm,
            runner,
        )

    def next_runner_cleanup(self) -> tuple[Run, str, int] | None:
        # Schedule the next check before network I/O so a failed request, crash
        # or leadership change cannot hot-loop on one offline registration.
        with connect(self.url) as db:
            row = db.execute(f"""
                UPDATE mira_web_ci SET runner_cleanup_at=now()+interval '1 minute'
                WHERE (run_id,attempt)=(
                    SELECT run_id,attempt FROM mira_web_ci
                    WHERE NOT active AND state IN ('failed','done') AND runner_cleanup_at <= now()
                    AND sandbox IS NOT NULL AND runner IS NOT NULL AND sandbox_removed_at IS NOT NULL
                    ORDER BY runner_cleanup_at LIMIT 1 FOR UPDATE SKIP LOCKED
                ) RETURNING {_COLUMNS},sandbox,runner
            """).fetchone()
            return (Run(*row[:6]), row[6], row[7]) if row else None

    def runner_removed(self, run: Run, vm: str, runner: int) -> None:
        with connect(self.url) as db:
            db.execute(
                """UPDATE mira_web_ci SET runner_cleanup_at=NULL
                   WHERE NOT active AND (run_id,attempt,sandbox,runner)=(%s,%s,%s,%s)""",
                (*run.key, vm, runner),
            )

    def report(self, run: Run, conclusion: str | None) -> None:
        # Runner shutdown and the test result are independent, including
        # when the GitHub jobs API is temporarily unavailable.
        with connect(self.url) as db:
            row = db.execute(
                """
                UPDATE mira_web_ci SET web_conclusion=COALESCE(web_conclusion,%s)
                WHERE (run_id,attempt)=(%s,%s) AND NOT active
                RETURNING state, web_conclusion,
                    CASE WHEN sandbox_removed_at > sandbox_created_at THEN
                        ceil(extract(epoch FROM sandbox_removed_at-sandbox_created_at)) END,
                    estimated_cents, reserved_cents
            """,
                (conclusion, *run.key),
            ).fetchone()
            if row:
                log.info(
                    "MIRA Web CI %s runner=%s web_conclusion=%s sandbox_seconds=%s "
                    "estimated_cents=%s reserved_cents=%s cost_control=manual %s",
                    run.label,
                    *row,
                    self._budget(db),
                )
