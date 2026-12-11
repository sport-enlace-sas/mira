"""Portable SQL store. Secret reads are restricted to the credential broker.

Postgres operations use independent transactions; SQLite uses the application's
connection (including in-memory test databases). No provider call holds a DB
write transaction. Immutable versions use compare-and-swap publication.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import hmac
import json
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mira.ai.finding_queue import FINDING_QUEUE_SCHEMA
from mira.ai.finding_thread_outbox import FINDING_THREAD_SCHEMA, FindingThreadOutbox
from mira.ai.models import PERMISSIONS, FlowInput

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_connections (
 id TEXT PRIMARY KEY, data TEXT NOT NULL, active_credential TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ai_credentials (
 id TEXT PRIMARY KEY, connection_id TEXT NOT NULL REFERENCES ai_connections(id),
 revision INTEGER NOT NULL, ciphertext TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ai_credentials_connection ON ai_credentials(connection_id);
CREATE TABLE IF NOT EXISTS ai_session_aliases (
 fingerprint TEXT PRIMARY KEY, credential_id TEXT NOT NULL REFERENCES ai_credentials(id)
);
CREATE TABLE IF NOT EXISTS ai_flows (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ai_flow_versions (
 flow_id TEXT NOT NULL REFERENCES ai_flows(id), version INTEGER NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY (flow_id, version)
);
CREATE TABLE IF NOT EXISTS ai_assignments (scenario TEXT PRIMARY KEY, flow_id TEXT NOT NULL REFERENCES ai_flows(id));
CREATE TABLE IF NOT EXISTS ai_runs (
 id TEXT PRIMARY KEY, created_at DOUBLE PRECISION NOT NULL, job_id TEXT NOT NULL,
 data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ai_runs_job ON ai_runs(job_id, created_at);
CREATE INDEX IF NOT EXISTS ai_runs_created_at ON ai_runs(created_at);
CREATE TABLE IF NOT EXISTS ai_review_coverage (
 id TEXT PRIMARY KEY, created_at DOUBLE PRECISION NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_review_reports (
 job_id BIGINT PRIMARY KEY, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt_at DOUBLE PRECISION NOT NULL, data TEXT NOT NULL, summary_data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ai_review_reports_schedule ON ai_review_reports(status,next_attempt_at);
CREATE TABLE IF NOT EXISTS ai_review_checkpoints (
 checkpoint_key TEXT PRIMARY KEY, created_at DOUBLE PRECISION NOT NULL, data TEXT NOT NULL,
 retained_job BIGINT
);
CREATE INDEX IF NOT EXISTS ai_review_checkpoints_age ON ai_review_checkpoints(created_at);
CREATE TABLE IF NOT EXISTS ai_audit (
 id TEXT PRIMARY KEY, created_at DOUBLE PRECISION NOT NULL, actor INTEGER NOT NULL,
 action TEXT NOT NULL, resource TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_permissions (user_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ai_state (id TEXT PRIMARY KEY, data TEXT NOT NULL);
"""


class ConflictError(ValueError):
    """A concurrent update superseded the version supplied by the caller."""


_CHECKPOINT_TTL_SECONDS = 7 * 24 * 60 * 60


def new_id() -> str:
    return uuid.uuid4().hex


def reported_expiry(secret: dict) -> float | None:
    """Informational expiry only; a real request proves credential validity."""
    auth = secret.get("auth", {})
    expires = auth.get("claudeAiOauth", {}).get("expiresAt")
    if isinstance(expires, (int, float)) and expires > 0:
        return float(expires) / 1000
    token = auth.get("tokens", {}).get("access_token", "")
    try:
        payload = token.split(".")[1]
        expires = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get(
            "exp"
        )
        return float(expires) if expires else None
    except (ValueError, IndexError, TypeError, AttributeError):
        return None


class AIStore(FindingThreadOutbox):
    def __init__(self, db: Any, root: Path | None = None) -> None:
        self.db = db
        self._mutex = threading.RLock()
        self._sqlite_path = (
            db._sqlite_conn.execute("PRAGMA database_list").fetchone()[2]
            if db._backend == "sqlite"
            else ""
        )
        if root is None:
            # Only a location is inferred; no encryption key comes from env.
            if db._backend == "sqlite":
                filename = db._sqlite_conn.execute("PRAGMA database_list").fetchone()[2]
                root = Path(filename).parent / "ai-private" if filename else Path("data/ai-private")
            else:
                root = Path("/data/mira/ai-private")
        self.root = root.resolve()
        with self.transaction() as cur:
            for statement in (SCHEMA + FINDING_QUEUE_SCHEMA + FINDING_THREAD_SCHEMA).split(";"):
                if statement.strip():
                    cur.execute(statement)
            if self.db._backend == "sqlite":
                columns = cur.execute("PRAGMA table_info(ai_review_checkpoints)").fetchall()
                if not any(column[1] == "retained_job" for column in columns):
                    cur.execute("ALTER TABLE ai_review_checkpoints ADD COLUMN retained_job BIGINT")
            else:
                cur.execute(
                    "ALTER TABLE ai_review_checkpoints ADD COLUMN IF NOT EXISTS retained_job BIGINT"
                )
            self._seed_finding_threads(cur)

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[Any]:
        if self.db._backend == "sqlite":
            with self._mutex:
                # File databases need their own transaction: unrelated dashboard
                # operations must never commit a half-published flow/version.
                conn = (
                    sqlite3.connect(self._sqlite_path)
                    if self._sqlite_path
                    else self.db._sqlite_conn
                )
                conn.execute("PRAGMA foreign_keys=ON")
                cursor = conn.cursor()
                try:
                    if write:
                        cursor.execute("BEGIN IMMEDIATE")
                    yield cursor
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    cursor.close()
                    if self._sqlite_path:
                        conn.close()
        else:
            from mira.db.postgres import connect

            conn = connect(self.db._url)
            try:
                with conn.transaction(), conn.cursor() as cursor:
                    yield cursor
            finally:
                conn.close()

    def sql(self, statement: str) -> str:
        return statement.replace("?", "%s") if self.db._backend != "sqlite" else statement

    def rows(self, statement: str, args: tuple = ()) -> list:
        with self.transaction() as cur:
            cur.execute(self.sql(statement), args)
            return cur.fetchall()

    def execute(self, statement: str, args: tuple = ()) -> int:
        with self.transaction() as cur:
            cur.execute(self.sql(statement), args)
            return cur.rowcount

    def state(self, key: str, default: Any = None) -> Any:
        rows = self.rows("SELECT data FROM ai_state WHERE id=?", (key,))
        return json.loads(rows[0][0]) if rows else default

    def set_state(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO ai_state(id,data) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (key, json.dumps(value)),
        )

    def permissions(self, user: Any) -> list[str]:
        if user.is_admin:
            return list(PERMISSIONS)
        rows = self.rows("SELECT data FROM ai_permissions WHERE user_id=?", (user.id,))
        return json.loads(rows[0][0]) if rows else []

    def grant(self, user_id: int, permissions: list[str], actor: int) -> None:
        if not set(permissions) <= set(PERMISSIONS):
            raise ValueError("Unknown permission")
        self.execute(
            "INSERT INTO ai_permissions(user_id,data) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
            (user_id, json.dumps(sorted(set(permissions)))),
        )
        self.audit(actor, "permissions.updated", str(user_id))

    def audit(self, actor: int, action: str, resource: str) -> None:
        # Never accept arbitrary diagnostic/error/credential dictionaries here.
        self.execute(
            "INSERT INTO ai_audit VALUES(?,?,?,?,?)",
            (new_id(), time.time(), actor, action, resource),
        )

    def connections(self) -> list[dict]:
        return [
            {**json.loads(r[1]), "id": r[0], "active_credential": r[2]}
            for r in self.rows("SELECT id,data,active_credential FROM ai_connections ORDER BY id")
        ]

    def connection(self, connection_id: str) -> dict:
        rows = self.rows(
            "SELECT data,active_credential FROM ai_connections WHERE id=?", (connection_id,)
        )
        if not rows:
            raise ValueError("Connection not found")
        return {**json.loads(rows[0][0]), "id": connection_id, "active_credential": rows[0][1]}

    def save_connection(self, data: dict, actor: int, connection_id: str | None = None) -> str:
        if connection_id is None:
            connection_id = new_id()
            self.execute(
                "INSERT INTO ai_connections(id,data) VALUES(?,?)",
                (connection_id, json.dumps(data)),
            )
            action = "connection.created"
        else:
            with self.transaction(write=True) as cur:
                previous, _ = self._lock_connection(cur, connection_id)
                action = "connection.updated"
                if previous["enabled"] != data["enabled"]:
                    action = "connection.enabled" if data["enabled"] else "connection.disabled"
                if previous["provider"] != data["provider"]:
                    raise ValueError("You cannot change the provider of an existing connection")
                if any(previous[field] != data[field] for field in ("base_url", "region")):
                    raise ValueError("Create a new connection to use a different endpoint")
                cur.execute(
                    self.sql("UPDATE ai_connections SET data=? WHERE id=?"),
                    (json.dumps(data), connection_id),
                )
        self.audit(actor, action, connection_id)
        return connection_id

    def _lock_connection(self, cur: Any, connection_id: str) -> tuple[dict, str]:
        query = "SELECT data,active_credential FROM ai_connections WHERE id=?"
        if self.db._backend != "sqlite":
            query += " FOR UPDATE"
        cur.execute(self.sql(query), (connection_id,))
        row = cur.fetchone()
        if row is None:
            raise ValueError("Connection not found")
        return json.loads(row[0]), row[1]

    def _require_unused_connection(self, cur: Any, connection_id: str) -> None:
        # Keep published versions usable. Older versions remain in history.
        cur.execute(
            "SELECT v.data FROM ai_flows f JOIN ai_flow_versions v "
            "ON f.id=v.flow_id AND f.version=v.version"
        )
        if any(
            node["connection_id"] == connection_id
            for (data,) in cur.fetchall()
            for node in json.loads(data)["nodes"]
        ):
            raise ConflictError(
                "This connection belongs to a published flow. Change the flow connection "
                "or activate another session before deleting the active session."
            )

    def delete_credential(self, connection_id: str, credential_id: str, actor: int) -> None:
        with self.transaction(write=True) as cur:
            _, active = self._lock_connection(cur, connection_id)
            cur.execute(
                self.sql("SELECT id FROM ai_credentials WHERE id=? AND connection_id=?"),
                (credential_id, connection_id),
            )
            if cur.fetchone() is None:
                raise ValueError("This session does not belong to this connection")
            if active == credential_id:
                self._require_unused_connection(cur, connection_id)
                cur.execute(
                    self.sql("UPDATE ai_connections SET active_credential='' WHERE id=?"),
                    (connection_id,),
                )
            cur.execute(
                self.sql("DELETE FROM ai_session_aliases WHERE credential_id=?"), (credential_id,)
            )
            cur.execute(
                self.sql("DELETE FROM ai_state WHERE id IN (?,?) OR id LIKE ? OR id LIKE ?"),
                (
                    f"catalog:{credential_id}",
                    f"account-usage:{credential_id}",
                    f"access:{credential_id}:%",
                    f"quota:{credential_id}:%",
                ),
            )
            cur.execute(self.sql("DELETE FROM ai_credentials WHERE id=?"), (credential_id,))
            cur.execute(
                self.sql("INSERT INTO ai_audit VALUES(?,?,?,?,?)"),
                (new_id(), time.time(), actor, "credential.deleted", credential_id),
            )

    def delete_connection(self, connection_id: str, actor: int) -> None:
        with self.transaction(write=True) as cur:
            self._lock_connection(cur, connection_id)
            cur.execute(
                self.sql("SELECT 1 FROM ai_credentials WHERE connection_id=? LIMIT 1"),
                (connection_id,),
            )
            if cur.fetchone():
                raise ConflictError(
                    "Delete this connection's sessions before deleting the connection"
                )
            self._require_unused_connection(cur, connection_id)
            cur.execute(self.sql("DELETE FROM ai_connections WHERE id=?"), (connection_id,))
            cur.execute(
                self.sql("INSERT INTO ai_audit VALUES(?,?,?,?,?)"),
                (new_id(), time.time(), actor, "connection.deleted", connection_id),
            )

    def credentials(self, connection_id: str) -> list[dict]:
        # Explicit projection excludes ciphertext.
        return [
            {"id": r[0], "revision": r[1], **json.loads(r[2])}
            for r in self.rows(
                "SELECT id,revision,data FROM ai_credentials WHERE connection_id=? ORDER BY id",
                (connection_id,),
            )
        ]

    def credential_metadata(self, credential_id: str) -> dict:
        rows = self.rows(
            "SELECT connection_id,revision,data FROM ai_credentials WHERE id=?", (credential_id,)
        )
        if not rows:
            raise ValueError("Credential not found")
        return {
            "id": credential_id,
            "connection_id": rows[0][0],
            "revision": rows[0][1],
            **json.loads(rows[0][2]),
        }

    def flows(self) -> list[dict]:
        return [
            {"id": r[0], "name": r[1], "version": r[2]}
            for r in self.rows("SELECT id,name,version FROM ai_flows ORDER BY name")
        ]

    def flow(self, flow_id: str, version: int | None = None) -> dict:
        if version is None:
            rows = self.rows("SELECT version FROM ai_flows WHERE id=?", (flow_id,))
            if not rows:
                raise ValueError("Flow not found")
            version = rows[0][0]
        rows = self.rows(
            "SELECT data FROM ai_flow_versions WHERE flow_id=? AND version=?", (flow_id, version)
        )
        if not rows:
            raise ValueError("Flow version not found")
        return {**json.loads(rows[0][0]), "id": flow_id, "version": version}

    def publish(self, flow: FlowInput, actor: int, flow_id: str | None = None) -> str:
        flow_id = flow_id or new_id()
        with self.transaction(write=True) as cur:
            for connection_id in sorted({node.connection_id for node in flow.nodes}):
                self._lock_connection(cur, connection_id)
            if flow.expected_version == 0:
                cur.execute(
                    self.sql("INSERT INTO ai_flows VALUES(?,?,0) ON CONFLICT(id) DO NOTHING"),
                    (flow_id, flow.name),
                )
            cur.execute(
                self.sql("UPDATE ai_flows SET version=version+1,name=? WHERE id=? AND version=?"),
                (flow.name, flow_id, flow.expected_version),
            )
            if cur.rowcount != 1:
                raise ConflictError("The flow has changed. Reload before publishing")
            cur.execute(
                self.sql("INSERT INTO ai_flow_versions VALUES(?,?,?)"),
                (
                    flow_id,
                    flow.expected_version + 1,
                    flow.model_dump_json(exclude={"expected_version"}),
                ),
            )
        self.audit(actor, "flow.published", flow_id)
        return flow_id

    def assignments(self) -> dict[str, str]:
        return dict(self.rows("SELECT scenario,flow_id FROM ai_assignments"))

    def assign(self, assignments: dict[str, str], actor: int) -> None:
        from mira.ai.models import SCENARIOS

        if not set(assignments) <= set(SCENARIOS):
            raise ValueError("Unknown scenario")
        with self.transaction() as cur:
            for scenario, flow_id in assignments.items():
                cur.execute(
                    self.sql(
                        "INSERT INTO ai_assignments VALUES(?,?) ON CONFLICT(scenario) DO UPDATE SET flow_id=excluded.flow_id"
                    ),
                    (scenario, flow_id),
                )
        self.audit(actor, "assignments.updated", "scenarios")

    def save_run(self, run: dict) -> None:
        self.save_runs([run])

    def save_runs(self, runs: list[dict]) -> None:
        query = self.sql(
            "INSERT INTO ai_runs VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
        )
        with self.transaction() as cur:
            cur.executemany(
                query,
                [
                    (run["id"], run["created_at"], str(run.get("job_id", "")), json.dumps(run))
                    for run in runs
                    if "job_metrics" not in run
                ],
            )
            for run in runs:
                if "job_metrics" not in run:
                    continue
                # Queue delivery is at-least-once. Record each attempt's
                # contribution before adding its counters to the parent job.
                cur.execute(
                    self.sql("INSERT INTO ai_runs VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING"),
                    (run["id"], run["created_at"], str(run["job_id"]), "{}"),
                )
                if not cur.rowcount:
                    continue
                metrics = run["job_metrics"]
                cur.execute(
                    self.sql(
                        "UPDATE mira_review_jobs SET audit_duration_ms=audit_duration_ms+?, "
                        "input_tokens=input_tokens+?, output_tokens=output_tokens+? WHERE id=?"
                    ),
                    (
                        metrics["audit_duration_ms"],
                        metrics["input_tokens"],
                        metrics["output_tokens"],
                        run["job_id"],
                    ),
                )
                if "provider_used" not in metrics:
                    continue
                # A late flush cannot override the provider of a newer attempt.
                cur.execute(
                    self.sql(
                        "UPDATE mira_review_jobs SET provider_used=?,fallback_used=?,models_attempted=?, "
                        "ocr_status=?,ocr_version=?,ocr_duration_ms=?,ocr_error=? WHERE id=? AND attempts=?"
                    ),
                    (
                        metrics["provider_used"][:80],
                        metrics["fallback_used"],
                        metrics["models_attempted"][:500],
                        metrics["ocr_status"],
                        metrics["ocr_version"],
                        metrics["ocr_duration_ms"],
                        metrics["ocr_error"],
                        run["job_id"],
                        run["attempt"],
                    ),
                )

    def review_trace(self, job_id: int) -> dict | None:
        rows = self.rows(
            "SELECT data FROM ai_runs WHERE job_id=? AND id LIKE ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (str(job_id), "audit:%"),
        )
        return json.loads(rows[0][0]) if rows else None

    def save_review_coverage(self, report: dict) -> None:
        self.execute(
            "INSERT INTO ai_review_coverage(id,created_at,data) VALUES(?,?,?)",
            (report["id"], report["created_at"], json.dumps(report)),
        )

    def review_coverage(self, report_id: str) -> dict | None:
        rows = self.rows("SELECT data FROM ai_review_coverage WHERE id=?", (report_id,))
        return json.loads(rows[0][0]) if rows else None

    def enqueue_review_report(self, job_id: int, report: dict) -> None:
        if "repair_attempt" in report and (
            report.get("trial_arm") == "v3" or report.get("review_version") == "v4"
        ):
            prior = self.review_report_summaries([job_id]).get(job_id)
            if (
                not prior
                or prior["status"] not in {"partial", "failed"}
                or any(prior[k] != report["pr"][k] for k in ("head_sha", "base_sha"))
            ):
                return
            report = {**report, "history": prior["history"], "duration_ms": prior["duration_ms"]}
            self.execute(
                "UPDATE ai_review_reports SET status='pending',next_attempt_at=?,data=?,summary_data=? "
                "WHERE job_id=? AND attempts=? AND status IN ('partial','failed')",
                (
                    time.time(),
                    json.dumps(report),
                    json.dumps(self._review_report_projection(report)),
                    job_id,
                    report["repair_attempt"],
                ),
            )
            return
        self.execute(
            "INSERT INTO ai_review_reports(job_id,status,next_attempt_at,data,summary_data) "
            "VALUES(?,'pending',?,?,?) ON CONFLICT(job_id) DO NOTHING",
            (
                job_id,
                time.time(),
                json.dumps(report),
                json.dumps(self._review_report_projection(report)),
            ),
        )

    def review_report_delivery_allowed(self, job_id: int, report: dict) -> bool:
        """Keep delivery tied to the admitted job and pair, including historical jobs."""
        pr = report["pr"]
        rows = self.rows(
            "SELECT 1 FROM mira_review_jobs WHERE id=? AND platform='github' "
            "AND owner=? AND repo=? AND pr_number=? AND installation_id=? AND head_sha=? "
            "AND (base_sha=? OR (base_sha='' AND snapshot_data='')) "
            "AND status IN ('pending','running','completed','failed') AND error<>'cancelled_by_user'",
            (
                job_id,
                pr["owner"],
                pr["repo"],
                pr["number"],
                report["installation_id"],
                pr["head_sha"],
                pr["base_sha"],
            ),
        )
        return bool(rows)

    def recover_review_reports(self) -> None:
        self.execute(
            "UPDATE ai_review_reports SET status='pending' WHERE status='running'",
        )

    def claim_review_report(self) -> tuple[int, int, dict] | None:
        # The supervisor lease makes claim and interruption recovery exclusive
        # across replicas. Row status prevents a duplicate claim as well.
        with self.transaction() as cur:
            cur.execute(
                self.sql(
                    "SELECT job_id,attempts,data FROM ai_review_reports WHERE status='pending' "
                    "AND next_attempt_at<=? ORDER BY next_attempt_at,job_id LIMIT 1"
                ),
                (time.time(),),
            )
            row = cur.fetchone()
            if row is None:
                return None
            job_id, attempts, data = row
            cur.execute(
                self.sql(
                    "UPDATE ai_review_reports SET status='running', attempts=attempts+1 "
                    "WHERE job_id=? AND status='pending' AND attempts=?"
                ),
                (job_id, attempts),
            )
            return (job_id, attempts + 1, json.loads(data)) if cur.rowcount else None

    def update_review_report(
        self, job_id: int, attempt: int, report: dict, *, status: str, delay: int = 0
    ) -> bool:
        with self.transaction(write=True) as cur:
            if report.get("comment_id") is None:
                lock = "" if self.db._backend == "sqlite" else " FOR UPDATE"
                cur.execute(
                    self.sql(
                        "SELECT data FROM ai_review_reports WHERE job_id=? AND status='running' AND attempts=?"
                        + lock
                    ),
                    (job_id, attempt),
                )
                row = cur.fetchone()
                if not row:
                    return False
                bound = json.loads(row[0])
                if bound.get("comment_id") is not None:
                    # A private audit became public during inference or its final write.
                    # Keep that inference and deliver it to the registered comment.
                    report.update(
                        comment_id=bound["comment_id"],
                        coverage_manifest_id=bound["coverage_manifest_id"],
                    )
                    if status in {"completed", "partial", "failed"}:
                        report["private_terminal_status"] = status
                        report["failures"] = 0
                        status, delay = "pending", 0
            cur.execute(
                self.sql(
                    "UPDATE ai_review_reports SET status=?,next_attempt_at=?,data=?,summary_data=? "
                    "WHERE job_id=? AND status='running' AND attempts=?"
                ),
                (
                    status,
                    time.time() + delay,
                    json.dumps(report),
                    json.dumps(self._review_report_projection(report)),
                    job_id,
                    attempt,
                ),
            )
            return bool(cur.rowcount)

    @staticmethod
    def _review_report_projection(info: dict) -> dict:
        pr = info["pr"]
        return {
            "head_sha": pr["head_sha"],
            "base_sha": pr["base_sha"],
            "technical_duration_ms": info["technical_duration_ms"],
            "duration_ms": info.get("duration_ms"),
            "summary_status": info.get("summary_status"),
            "diagram_status": info.get("diagram_status"),
            **({"overlap_status": info["overlap_status"]} if "overlap_status" in info else {}),
            "publication": info.get("publication")
            or ("github" if info.get("comment_id") else "dashboard"),
            "history": info.get("history", []),
            "flows": [
                {"id": flow["id"], "status": flow.get("status", "pending")}
                for flow in info.get("flows", [])
            ],
        }

    def review_report_detail(self, job_id: int) -> dict | None:
        rows = self.rows(
            "SELECT status,attempts,data FROM ai_review_reports WHERE job_id=?", (job_id,)
        )
        if not rows:
            return None
        status, attempts, data = rows[0]
        info = json.loads(data)
        return {
            **self._review_report_projection(info),
            "status": "retrying" if status == "pending" and attempts else status,
            "repository": f"{info['pr']['owner']}/{info['pr']['repo']}",
            "pr_number": info["pr"]["number"],
            "summary": info.get("summary"),
            "technical_diagram": info.get("diagram"),
            "flows": [
                {
                    "id": flow["id"],
                    "status": flow.get("status", "pending"),
                    "reason": flow.get("reason"),
                    "cases": flow.get("cases") or [],
                }
                for flow in info.get("flows", [])
            ],
        }

    def review_report_summaries(self, job_ids: list[int]) -> dict[int, dict]:
        if not job_ids:
            return {}
        placeholders = ",".join("?" for _ in job_ids)
        rows = self.rows(
            "SELECT job_id,status,attempts,next_attempt_at,summary_data FROM ai_review_reports "
            f"WHERE job_id IN ({placeholders})",
            tuple(job_ids),
        )
        result = {}
        for job_id, status, attempts, available, data in rows:
            result[job_id] = {
                **json.loads(data),
                "status": "retrying" if status == "pending" and attempts else status,
                "attempts": attempts,
                "next_attempt_at": available if status == "pending" else None,
            }
        return result

    def save_review_checkpoint(
        self, key: str, outcome: dict, *, retain_for_job: int | None = None
    ) -> None:
        now = time.time()
        with self.transaction() as cur:
            cur.execute(
                self.sql(
                    "DELETE FROM ai_review_checkpoints WHERE created_at<? AND NOT EXISTS ("
                    "SELECT 1 FROM mira_review_jobs WHERE id=ai_review_checkpoints.retained_job "
                    "AND status IN ('pending','running','cancelling'))"
                ),
                (now - _CHECKPOINT_TTL_SECONDS,),
            )
            cur.execute(
                self.sql(
                    "INSERT INTO ai_review_checkpoints(checkpoint_key,created_at,data,retained_job) "
                    "VALUES(?,?,?,?) ON CONFLICT(checkpoint_key) DO NOTHING"
                ),
                (key, now, json.dumps(outcome), retain_for_job),
            )

    def get_review_checkpoint(self, key: str, *, job_id: int | None = None) -> dict | None:
        rows = self.rows(
            "SELECT data FROM ai_review_checkpoints WHERE checkpoint_key=? "
            "AND (created_at>=? OR retained_job=?)",
            (key, time.time() - _CHECKPOINT_TTL_SECONDS, job_id),
        )
        return json.loads(rows[0][0]) if rows else None

    def load_review_checkpoints(self, prefix: str, *, job_id: int | None = None) -> dict[str, dict]:
        if not prefix:
            return {}
        escaped = prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        rows = self.rows(
            "SELECT checkpoint_key,data FROM ai_review_checkpoints WHERE checkpoint_key LIKE ? ESCAPE '!' "
            "AND (created_at>=? OR (retained_job=? AND EXISTS (SELECT 1 FROM mira_review_jobs "
            "WHERE id=ai_review_checkpoints.retained_job AND status IN ('pending','running','cancelling'))))",
            (escaped + "%", time.time() - _CHECKPOINT_TTL_SECONDS, job_id),
        )
        return {key: json.loads(data) for key, data in rows if key.startswith(prefix)}

    def review_traces(self, job_ids: list[int]) -> dict[int, list[tuple[dict, bool]]]:
        """Read audit attempts newest first, with their metric delivery state."""
        if not job_ids:
            return {}
        placeholders = ",".join("?" for _ in job_ids)
        rows = self.rows(
            "SELECT audit.job_id, audit.data, metric.id IS NOT NULL "
            "FROM ai_runs AS audit LEFT JOIN ai_runs AS metric ON metric.id='metrics:' || audit.id "
            f"WHERE audit.id LIKE ? AND audit.job_id IN ({placeholders}) "
            "ORDER BY audit.created_at DESC, audit.id DESC",
            ("audit:%", *map(str, job_ids)),
        )
        traces: dict[int, list[tuple[dict, bool]]] = {}
        for job_id, data, metered in rows:
            traces.setdefault(int(job_id), []).append((json.loads(data), bool(metered)))
        return traces

    def recorded_tokens(self, credential_id: str, start: float, end: float) -> dict:
        """Aggregate original metered steps. Audit and metrics rows summarize the same runs."""
        if self.db._backend == "sqlite":
            data, steps = "r.data", "json_each(r.data, '$.steps') AS step"
        else:
            data = "CAST(r.data AS jsonb)"
            steps = f"jsonb_array_elements({data}->'steps') AS step(value)"
        row = self.rows(
            f"""
            WITH attempts AS (
                SELECT step.value->'usage'->>'prompt_tokens' AS input_tokens,
                       step.value->'usage'->>'completion_tokens' AS output_tokens
                FROM ai_runs r CROSS JOIN {steps}
                WHERE r.created_at BETWEEN ? AND ? AND r.id NOT LIKE ? AND r.id NOT LIKE ?
                  AND {data}->>'mode' = 'real' AND step.value->>'credential_id' = ?
                  AND step.value->>'result' IN ('success','failed','cancelled')
            )
            SELECT SUM(CAST(input_tokens AS BIGINT)), SUM(CAST(output_tokens AS BIGINT)),
                   COUNT(*), COUNT(CASE WHEN input_tokens IS NOT NULL AND output_tokens IS NOT NULL THEN 1 END)
            FROM attempts
            """,
            (start, end, "audit:%", "metrics:%", credential_id),
        )[0]
        return {
            "input": int(row[0]) if row[0] is not None else None,
            "output": int(row[1]) if row[1] is not None else None,
            "attempts": row[2],
            "reported": row[3],
        }

    def runs(self, job_id: str | None = None, limit: int = 100) -> list[dict]:
        query = "SELECT data FROM ai_runs WHERE id NOT LIKE ? AND id NOT LIKE ?"
        args: tuple = ("audit:%", "metrics:%")
        if job_id is not None:
            query += " AND job_id=?"
            args += (job_id,)
        return [
            json.loads(r[0])
            for r in self.rows(
                query + " ORDER BY created_at DESC LIMIT ?", (*args, min(limit, 200))
            )
        ]

    def _private_dir(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink():
            raise ValueError("The private vault cannot be a symbolic link")
        self.root.chmod(0o700)

    @asynccontextmanager
    async def session_lock(
        self, session: str, *, wait: bool = True, shared: bool = False
    ) -> AsyncIterator[None]:
        """A read-only inference can share the lock. Writers always take it exclusively."""
        # Once a writer is waiting for existing readers to drain, a fresh reader
        # cannot slip ahead of it on every handoff. Release admission before I/O.
        async with AsyncExitStack() as held:
            async with self._session_lease(f"admit:{session}", wait=wait, shared=False):
                await held.enter_async_context(
                    self._session_lease(session, wait=wait, shared=shared)
                )
            yield

    @asynccontextmanager
    async def _session_lease(
        self, session: str, *, wait: bool, shared: bool
    ) -> AsyncIterator[None]:
        if self.db._backend != "sqlite":
            from mira.db.postgres import connect

            conn = connect(self.db._url)
            conn.autocommit = True
            key = int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], "big", signed=True)
            try:
                with conn.cursor() as cur:
                    while True:
                        sql = (
                            "SELECT pg_try_advisory_lock_shared(%s)"
                            if shared
                            else "SELECT pg_try_advisory_lock(%s)"
                        )
                        cur.execute(sql, (key,))
                        if cur.fetchone()[0]:
                            break
                        if not wait:
                            raise ConflictError("The session is in use")
                        await asyncio.sleep(0.1)
                yield
            finally:
                conn.close()  # Session-scoped advisory lock released on disconnect.
        else:
            self._private_dir()
            lock_dir = self.root / "locks"
            lock_dir.mkdir(mode=0o700, exist_ok=True)
            path = lock_dir / hashlib.sha256(session.encode()).hexdigest()
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                while True:
                    try:
                        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                        fcntl.flock(fd, mode | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if not wait:
                            raise ConflictError("The session is in use") from None
                        await asyncio.sleep(0.05)
                yield
            finally:
                os.close(fd)


class Vault:
    def __init__(self, store: AIStore) -> None:
        self.store = store

    def _key(self) -> bytes:
        self.store._private_dir()
        fd = os.open(self.store.root / "key.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return self._read_or_create_key()
        finally:
            os.close(fd)

    def _read_or_create_key(self) -> bytes:
        path = self.store.root / "vault.key"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if self.store.rows("SELECT id FROM ai_credentials LIMIT 1"):
                raise ValueError("The vault key is missing. Restore it from backup") from None
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                return self._read_or_create_key()
            with os.fdopen(fd, "wb") as handle:
                handle.write(os.urandom(32))
                handle.flush()
                os.fsync(handle.fileno())
            return self._read_or_create_key()
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("The vault key requires a private file with mode 0600")
            key = handle.read(33)
        if len(key) != 32:
            raise ValueError("Invalid vault key. Restore it from backup")
        return key

    def seal(self, credential_id: str, secret: dict) -> str:
        nonce = os.urandom(12)
        encrypted = AESGCM(self._key()).encrypt(
            nonce, json.dumps(secret).encode(), credential_id.encode()
        )
        return base64.b64encode(nonce + encrypted).decode()

    def _session_alias(self, secret: dict) -> str | None:
        auth = secret.get("auth", {})
        token = auth.get("tokens", {}).get("refresh_token")
        provider = "codex"
        if not token:
            token = auth.get("claudeAiOauth", {}).get("refreshToken")
            provider = "claude"
        if not isinstance(token, str) or not token:
            return None
        return hmac.new(self._key(), (provider + ":" + token).encode(), hashlib.sha256).hexdigest()

    def _register_session(self, cursor: Any, alias: str | None, credential_id: str) -> None:
        if alias is None:
            return
        cursor.execute(
            self.store.sql(
                "INSERT INTO ai_session_aliases VALUES(?,?) ON CONFLICT(fingerprint) DO NOTHING"
            ),
            (alias, credential_id),
        )
        if cursor.rowcount == 0:
            cursor.execute(
                self.store.sql("SELECT credential_id FROM ai_session_aliases WHERE fingerprint=?"),
                (alias,),
            )
            if cursor.fetchone()[0] != credential_id:
                raise ConflictError(
                    "This session already exists in MIRA. Reuse its connection or sign in again"
                )

    def read(self, credential_id: str) -> tuple[dict, int]:
        rows = self.store.rows(
            "SELECT ciphertext,revision FROM ai_credentials WHERE id=?", (credential_id,)
        )
        if not rows:
            raise ValueError("Credential not found")
        blob = base64.b64decode(rows[0][0])
        try:
            secret = json.loads(
                AESGCM(self._key()).decrypt(blob[:12], blob[12:], credential_id.encode())
            )
        except Exception:
            raise ValueError("Cannot open the credential. Check the vault recovery key") from None
        return secret, rows[0][1]

    def stage(self, connection_id: str, kind: str, secret: dict | str, actor: int) -> str:
        from mira.ai.credentials import normalize_secret

        data = normalize_secret(self.store.connection(connection_id)["provider"], kind, secret)
        credential_id = new_id()
        ciphertext = self.seal(credential_id, data)
        metadata = {
            "kind": kind,
            "status": "pending",
            "created_at": time.time(),
            "created_by": actor,
            "renewable": bool(data.get("renewable")),
            "checked_at": None,
            "expires_at": reported_expiry(data),
        }
        alias = self._session_alias(data)
        with self.store.transaction(write=True) as cur:
            self.store._lock_connection(cur, connection_id)
            cur.execute(
                self.store.sql("INSERT INTO ai_credentials VALUES(?,?,1,?,?)"),
                (credential_id, connection_id, ciphertext, json.dumps(metadata)),
            )
            self._register_session(cur, alias, credential_id)
        self.store.audit(actor, "credential.staged", credential_id)
        return credential_id

    def update(
        self, credential_id: str, revision: int, secret: dict, metadata: dict | None = None
    ) -> None:
        current = self.store.credential_metadata(credential_id)
        data = {k: v for k, v in current.items() if k not in {"id", "revision", "connection_id"}}
        data.update(metadata or {})
        data["expires_at"] = reported_expiry(secret)
        ciphertext, alias = self.seal(credential_id, secret), self._session_alias(secret)
        with self.store.transaction() as cur:
            cur.execute(
                self.store.sql(
                    "UPDATE ai_credentials SET ciphertext=?,data=?,revision=revision+1 WHERE id=? AND revision=?"
                ),
                (ciphertext, json.dumps(data), credential_id, revision),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    "Another operation refreshed the credential. The stale update was discarded"
                )
            self._register_session(cur, alias, credential_id)

    def activate(
        self, connection_id: str, credential_id: str, actor: int, expected_active: str | None = None
    ) -> None:
        metadata = self.store.credential_metadata(credential_id)
        if metadata["connection_id"] != connection_id or metadata["status"] != "ready":
            raise ValueError("Verify the credential before activating it")
        current = self.store.connection(connection_id)["active_credential"]
        if current and current != credential_id:
            previous = self.store.credential_metadata(current)
            if metadata["created_at"] < previous["created_at"]:
                raise ConflictError("A newer credential is already active")
        expected = current if expected_active is None else expected_active
        if (
            self.store.execute(
                "UPDATE ai_connections SET active_credential=? WHERE id=? AND active_credential=?",
                (credential_id, connection_id, expected),
            )
            != 1
        ):
            raise ConflictError(
                "The connection changed during the test. The active credential was retained"
            )
        self.store.audit(actor, "credential.activated", credential_id)
