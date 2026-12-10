"""One durable GitHub thread receipt per candidate, pull request and head commit."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from uuid import uuid4

from mira.ai.finding_queue import _NOT_CANCELLED, FindingVerificationQueue, _seconds

FINDING_THREAD_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_finding_threads (
 repository TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL, candidate_key TEXT NOT NULL,
 manifest_id TEXT NOT NULL, source_created_at DOUBLE PRECISION NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
 attempt INTEGER NOT NULL DEFAULT 0, claim_token TEXT NOT NULL DEFAULT '', lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
 available_at DOUBLE PRECISION NOT NULL DEFAULT 0, started_at DOUBLE PRECISION, finished_at DOUBLE PRECISION,
 error TEXT NOT NULL DEFAULT '', delivery TEXT,
 PRIMARY KEY(repository,pr_number,head_sha,candidate_key),
 FOREIGN KEY(manifest_id,candidate_key) REFERENCES ai_finding_candidates(manifest_id,candidate_key)
);
CREATE INDEX IF NOT EXISTS ai_finding_threads_schedule ON ai_finding_threads(status,available_at,lease_until);
CREATE INDEX IF NOT EXISTS ai_finding_threads_owner ON ai_finding_threads(manifest_id,candidate_key);
CREATE TABLE IF NOT EXISTS ai_finding_thread_refs (
 reference TEXT PRIMARY KEY, repository TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL,
 candidate_key TEXT NOT NULL, FOREIGN KEY(repository,pr_number,head_sha,candidate_key)
 REFERENCES ai_finding_threads(repository,pr_number,head_sha,candidate_key)
);
"""


class FindingThreadOutbox(FindingVerificationQueue):
    def _enqueue_finding_threads(self, cur: Any, manifest_id: str, key: str | None = None) -> None:
        scope = " AND c.candidate_key=?" if key is not None else ""
        cur.execute(
            self.sql(
                "INSERT INTO ai_finding_threads(repository,pr_number,head_sha,candidate_key,manifest_id,source_created_at) "
                "SELECT LOWER(g.repository),g.pr_number,g.head_sha,c.candidate_key,g.manifest_id,g.created_at "
                "FROM ai_finding_groups g JOIN ai_finding_candidates c ON c.manifest_id=g.manifest_id "
                "WHERE g.manifest_id=? AND g.attached=1 AND c.status IN ('confirmed','inconclusive')"
                + scope
                + " ON CONFLICT(repository,pr_number,head_sha,candidate_key) DO UPDATE SET "
                "manifest_id=excluded.manifest_id,source_created_at=excluded.source_created_at,status='queued',"
                "claim_token='',lease_until=0,available_at=0,finished_at=NULL,error='',delivery=NULL "
                "WHERE ai_finding_threads.status NOT IN ('posted','existing') AND "
                "(excluded.source_created_at>ai_finding_threads.source_created_at OR "
                "(excluded.source_created_at=ai_finding_threads.source_created_at AND excluded.manifest_id>ai_finding_threads.manifest_id))"
            ),
            (manifest_id, key) if key is not None else (manifest_id,),
        )

    def _seed_finding_threads(self, cur: Any) -> None:
        """Upgrade preexisting terminal candidates once, without replaying their inference."""
        cur.execute(
            "INSERT INTO ai_state(id,data) VALUES('finding-thread-outbox-v1','true') ON CONFLICT(id) DO NOTHING"
        )
        if cur.rowcount:
            cur.execute(
                "SELECT manifest_id FROM ai_finding_groups WHERE attached=1 ORDER BY created_at,manifest_id"
            )
            for (manifest_id,) in cur.fetchall():
                self._enqueue_finding_threads(cur, manifest_id)
        cur.execute(
            "INSERT INTO ai_state(id,data) VALUES('finding-thread-refs-v1','true') ON CONFLICT(id) DO NOTHING"
        )
        if cur.rowcount:
            cur.execute(
                "SELECT repository,pr_number,head_sha,candidate_key FROM ai_finding_threads "
                "WHERE status IN ('posted','existing')"
            )
            for identity in cur.fetchall():
                self._register_finding_thread_ref(cur, *identity)

    def _register_finding_thread_ref(self, cur, repo: str, number: int, head: str, key: str) -> str:
        parts = (repo.casefold(), number, head, key)
        reference = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()
        cur.execute(
            self.sql(
                "INSERT INTO ai_finding_thread_refs(reference,repository,pr_number,head_sha,candidate_key) "
                "VALUES(?,?,?,?,?) ON CONFLICT(reference) DO NOTHING"
            ),
            (reference, *parts),
        )
        return reference

    def claim_finding_thread(self, *, lease_seconds: float = 120) -> dict | None:
        duration = _seconds(lease_seconds, positive=True)
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "SELECT g.manifest_id,g.job_id,g.repository,g.pr_number,g.base_sha,g.head_sha,g.context_data,g.comment_id,"
                    "g.check_run_id,c.candidate_key,c.candidate_data,c.status,c.verdict,t.attempt "
                    "FROM ai_finding_groups g JOIN ai_finding_threads t ON t.manifest_id=g.manifest_id "
                    "JOIN ai_finding_candidates c ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
                    "WHERE g.attached=1 AND "
                    + _NOT_CANCELLED
                    + " AND ((t.status='queued' AND t.available_at<=?) OR (t.status='running' AND t.lease_until<=?)) "
                    "ORDER BY g.last_thread_claimed_at,g.created_at,g.manifest_id,t.available_at,c.position LIMIT 1"
                    + self._finding_lock(" OF g,t SKIP LOCKED")
                ),
                (now, now),
            )
            row = cur.fetchone()
            if row is None:
                return None
            (
                manifest_id,
                job,
                repo,
                number,
                base,
                head,
                context,
                comment_id,
                check_id,
                key,
                candidate,
                status,
                verdict,
                attempt,
            ) = row
            token = uuid4().hex
            reference = self._register_finding_thread_ref(cur, repo, number, head, key)
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_threads SET status='running',attempt=attempt+1,claim_token=?,lease_until=?,"
                    "started_at=?,error='' WHERE manifest_id=? AND candidate_key=?"
                ),
                (token, now + duration, now, manifest_id, key),
            )
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_groups SET last_thread_claimed_at=? WHERE manifest_id=?"
                ),
                (now, manifest_id),
            )
            # GitHub can accept a POST whose response is lost. The sender reconciles this marker before another POST.
            marker = f"<!-- mira-finding-thread:{reference} -->"
            return {
                "manifest_id": manifest_id,
                "job_id": job,
                "repository": repo,
                "pr_number": number,
                "base_sha": base,
                "head_sha": head,
                "context": json.loads(context),
                "candidate_key": key,
                "candidate": json.loads(candidate),
                "status": status,
                "verdict": json.loads(verdict),
                "attempt": attempt + 1,
                "claim_token": token,
                "marker": marker,
                "comment_id": comment_id,
                "check_run_id": check_id,
            }

    def finding_feedback_receipt(
        self, repository: str, pr_number: int, installation: int, reference: str
    ) -> dict | None:
        rows = self.rows(
            "SELECT t.delivery,g.context_data,g.base_sha,t.head_sha,c.candidate_data FROM ai_finding_thread_refs r "
            "JOIN ai_finding_threads t USING(repository,pr_number,head_sha,candidate_key) "
            "JOIN ai_finding_groups g ON g.manifest_id=t.manifest_id "
            "JOIN ai_finding_candidates c ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
            "WHERE r.reference=? AND t.repository=LOWER(?) AND t.pr_number=? AND t.status IN ('posted','existing')",
            (reference, repository, pr_number),
        )
        if not rows:
            return None
        delivery, context, base, head, candidate = rows[0]
        receipt = json.loads(delivery)
        if (
            receipt.get("surface") != "issue_comment"
            or json.loads(context).get("installation_id") != installation
        ):
            return None
        return {
            "comment_id": receipt["comment_id"],
            "base_sha": base,
            "head_sha": head,
            "candidate": json.loads(candidate),
        }

    def is_finding_thread_current(
        self, manifest_id: str, candidate_key: str, claim_token: str
    ) -> bool:
        return bool(
            self.rows(
                "SELECT 1 FROM ai_finding_threads t JOIN ai_finding_groups g ON g.manifest_id=t.manifest_id "
                "WHERE t.manifest_id=? AND t.candidate_key=? AND t.claim_token=? AND t.status='running' "
                "AND t.lease_until>? AND g.attached=1 AND " + _NOT_CANCELLED,
                (manifest_id, candidate_key, claim_token, time.time()),
            )
        )

    def finish_finding_thread(
        self, manifest_id: str, candidate_key: str, claim_token: str, delivery: dict
    ) -> bool:
        status = delivery.get("status")
        if status not in {"posted", "existing", "superseded"}:
            raise ValueError("Invalid finding thread delivery status")
        receipt = {
            k: delivery[k]
            for k in ("status", "comment_id", "thread_id", "url", "surface")
            if k in delivery
        }
        return self._settle_finding_thread(manifest_id, candidate_key, claim_token, status, receipt)

    def retry_finding_thread(
        self, manifest_id: str, candidate_key: str, claim_token: str, reason: str, *, delay: float
    ) -> bool:
        return self._settle_finding_thread(
            manifest_id,
            candidate_key,
            claim_token,
            "queued",
            None,
            delay=_seconds(delay),
            error=reason[:500],
        )

    def _settle_finding_thread(
        self,
        manifest_id: str,
        key: str,
        token: str,
        status: str,
        receipt: dict | None,
        *,
        delay: float = 0,
        error: str = "",
    ) -> bool:
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_threads SET status=?,delivery=?,error=?,claim_token='',lease_until=0,available_at=?,"
                    "finished_at=? WHERE manifest_id=? AND candidate_key=? AND claim_token=? AND lease_until>? AND status='running' "
                    "AND EXISTS (SELECT 1 FROM ai_finding_groups g WHERE g.manifest_id=ai_finding_threads.manifest_id AND g.attached=1)"
                ),
                (
                    status,
                    json.dumps(receipt) if receipt else None,
                    error,
                    now + delay,
                    now if receipt else None,
                    manifest_id,
                    key,
                    token,
                    now,
                ),
            )
            return bool(cur.rowcount)

    def finding_thread_deliveries(self, manifest_id: str) -> dict[str, dict]:
        rows = self.rows(
            "SELECT c.candidate_key,t.status,t.attempt,t.available_at,t.finished_at,t.error,t.delivery "
            "FROM ai_finding_groups g JOIN ai_finding_candidates c ON c.manifest_id=g.manifest_id "
            "JOIN ai_finding_threads t ON t.repository=LOWER(g.repository) AND t.pr_number=g.pr_number "
            "AND t.head_sha=g.head_sha AND t.candidate_key=c.candidate_key "
            "WHERE g.manifest_id=? AND c.status IN ('confirmed','inconclusive')",
            (manifest_id,),
        )
        return {
            key: {
                **(json.loads(receipt) if receipt else {}),
                "status": status,
                "attempt": attempt,
                "next_attempt_at": due if status == "queued" else None,
                "finished_at": finished,
                "error": "Thread delivery retry scheduled" if error else "",
            }
            for key, status, attempt, due, finished, error, receipt in rows
        }
