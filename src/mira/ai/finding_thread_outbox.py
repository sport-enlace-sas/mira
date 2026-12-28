"""One durable GitHub thread receipt per candidate, pull request and head commit."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from uuid import uuid4

from mira.ai.finding_queue import _PARENT_SCOPE, FindingVerificationQueue, _active_group, _seconds
from mira.core import review_limits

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
CREATE TABLE IF NOT EXISTS ai_finding_review_members (
 manifest_id TEXT NOT NULL, candidate_key TEXT NOT NULL, review_marker TEXT NOT NULL,
 PRIMARY KEY(manifest_id,candidate_key),
 FOREIGN KEY(manifest_id,candidate_key) REFERENCES ai_finding_candidates(manifest_id,candidate_key)
);
"""

# Managed audits hold questions until verification settles. Older manifests
# retain their original batches so a retry can reconcile a lost response.
_BATCH_READY = (
    "(g.finished_count=g.candidate_count OR NOT EXISTS "
    "(SELECT 1 FROM ai_finding_batches batch WHERE batch.manifest_id=g.manifest_id))"
)
_THREAD_READY = (
    "c.status IN ('confirmed','inconclusive') AND "
    "((t.status='queued' AND t.available_at<=?) OR (t.status='running' AND t.lease_until<=?))"
)
_REVIEW_MEMBERS = " LEFT JOIN ai_finding_review_members b ON b.manifest_id=t.manifest_id AND b.candidate_key=t.candidate_key "


def finding_thread_reference(repo: str, number: int, head: str, key: str) -> str:
    identity = json.dumps((repo.casefold(), number, head, key), separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()


def _review_marker(repo: str, number: int, head: str, manifest: str, keys=()) -> str:
    identity = json.dumps((repo.casefold(), number, head, manifest, *keys), separators=(",", ":"))
    return f"<!-- mira-finding-review:{hashlib.sha256(identity.encode()).hexdigest()} -->"


class FindingThreadOutbox(FindingVerificationQueue):
    def _thread_scope(self):
        # Regenerating the outbox after a restart or a new target must not
        # turn an unanswered source lookup into a public GitHub thread.
        scope = (
            "json_extract(c.verdict,'$.delivery_scope')"
            if self.db._backend == "sqlite"
            else "CAST(c.verdict AS jsonb)->>'delivery_scope'"
        )
        return f" AND (c.status='confirmed' OR COALESCE({scope},'')<>'summary') "

    def _enqueue_finding_threads(self, cur: Any, manifest_id: str, key: str | None = None) -> None:
        scope = " AND c.candidate_key=?" if key is not None else ""
        if review_limits.latest_only():
            transfer = (
                "ai_finding_threads.manifest_id<>excluded.manifest_id AND EXISTS ("
                "SELECT 1 FROM ai_finding_groups g WHERE g.manifest_id=excluded.manifest_id "
                f"AND {_active_group()})"
            )
        else:
            transfer = (
                "NOT EXISTS (SELECT 1 FROM ai_finding_groups g JOIN mira_review_jobs j ON "
                + _PARENT_SCOPE
                + " WHERE g.manifest_id=excluded.manifest_id AND j.historical=1) AND "
                "(EXISTS (SELECT 1 FROM ai_finding_groups g JOIN mira_review_jobs j ON "
                + _PARENT_SCOPE
                + " WHERE g.manifest_id=ai_finding_threads.manifest_id AND j.historical=1) OR "
                "excluded.source_created_at>ai_finding_threads.source_created_at OR "
                "(excluded.source_created_at=ai_finding_threads.source_created_at AND excluded.manifest_id>ai_finding_threads.manifest_id))"
            )
        cur.execute(
            self.sql(
                "INSERT INTO ai_finding_threads(repository,pr_number,head_sha,candidate_key,manifest_id,source_created_at) "
                "SELECT LOWER(g.repository),g.pr_number,g.head_sha,c.candidate_key,g.manifest_id,g.created_at "
                "FROM ai_finding_groups g JOIN ai_finding_candidates c ON c.manifest_id=g.manifest_id "
                "WHERE g.manifest_id=? AND g.attached=1 AND c.status IN ('confirmed','inconclusive')"
                + self._thread_scope()
                + scope
                + " ON CONFLICT(repository,pr_number,head_sha,candidate_key) DO UPDATE SET "
                "manifest_id=excluded.manifest_id,source_created_at=excluded.source_created_at,status='queued',"
                "claim_token='',lease_until=0,available_at=0,finished_at=NULL,error='',delivery=NULL "
                "WHERE ai_finding_threads.status NOT IN ('posted','existing') AND " + transfer
            ),
            (manifest_id, key) if key is not None else (manifest_id,),
        )

    def _restore_current_finding_threads(self, cur, now: float) -> None:
        """A retarget can make an already verified, unsent candidate current again."""
        if review_limits.latest_only():
            # An orphan or retired manifest may have owned the same candidate
            # before the upgrade. Restore only unsent, unleased conversations.
            current = _active_group()
            changed = "owner.manifest_id<>g.manifest_id"
        else:
            current = (
                "g.attached=1 AND g.superseded_by='' AND NOT EXISTS (SELECT 1 FROM mira_review_jobs j WHERE "
                f"{_PARENT_SCOPE} AND (j.historical=1 OR j.error='cancelled_by_user'))"
            )
            changed = "owner.base_sha<>o.base_sha"
        cur.execute(
            self.sql(
                "WITH ready AS (SELECT g.manifest_id,g.created_at,t.manifest_id AS previous,"
                "t.repository,t.pr_number,t.head_sha,t.candidate_key,ROW_NUMBER() OVER (PARTITION BY "
                "t.repository,t.pr_number,t.head_sha,t.candidate_key "
                "ORDER BY g.created_at DESC,g.manifest_id DESC) AS precedence "
                "FROM mira_review_pr_observations o JOIN ai_finding_groups g ON "
                "g.repository=o.owner || '/' || o.repo AND g.pr_number=o.pr_number "
                "AND g.base_sha=o.base_sha AND g.head_sha=o.head_sha "
                "JOIN ai_finding_candidates c ON c.manifest_id=g.manifest_id "
                "JOIN ai_finding_threads t ON t.repository=LOWER(g.repository) AND t.pr_number=g.pr_number "
                "AND t.head_sha=g.head_sha AND t.candidate_key=c.candidate_key "
                "JOIN ai_finding_groups owner ON owner.manifest_id=t.manifest_id "
                f"WHERE o.platform='github' AND o.eligible=1 AND {current} "
                "AND c.status IN ('confirmed','inconclusive') "
                f"{self._thread_scope()}"
                "AND (t.status IN ('queued','superseded') OR (t.status='running' AND t.lease_until<=?)) "
                f"AND ({changed} OR (t.status='superseded' AND t.started_at<o.checked_at))) "
                "UPDATE ai_finding_threads AS t SET manifest_id=r.manifest_id,source_created_at=r.created_at,"
                "status='queued',claim_token='',lease_until=0,available_at=0,finished_at=NULL,error='',delivery=NULL "
                "FROM ready r WHERE r.precedence=1 AND t.repository=r.repository AND t.pr_number=r.pr_number "
                "AND t.head_sha=r.head_sha AND t.candidate_key=r.candidate_key AND t.manifest_id=r.previous "
                "AND (t.status IN ('queued','superseded') OR (t.status='running' AND t.lease_until<=?))"
            ),
            (now, now),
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
        return self._register_finding_thread_refs(cur, repo, number, head, [key])[key]

    def _register_finding_thread_refs(
        self, cur, repo: str, number: int, head: str, keys
    ) -> dict[str, str]:
        scope = repo.casefold(), number, head
        references = {key: finding_thread_reference(*scope, key) for key in keys}
        cur.executemany(
            self.sql(
                "INSERT INTO ai_finding_thread_refs(reference,repository,pr_number,head_sha,candidate_key) "
                "VALUES(?,?,?,?,?) ON CONFLICT(reference) DO NOTHING"
            ),
            [(ref, *scope, key) for key, ref in references.items()],
        )
        return references

    def claim_finding_thread(self, *, lease_seconds: float = 120) -> dict | None:
        duration = _seconds(lease_seconds, positive=True)
        with self.transaction(write=True) as cur:
            now = time.time()
            self._restore_current_finding_threads(cur, now)
            cur.execute(
                self.sql(
                    "SELECT g.manifest_id,g.job_id,g.repository,g.pr_number,g.base_sha,g.head_sha,g.context_data,g.comment_id,"
                    "g.check_run_id,c.candidate_key,c.candidate_data,c.status,c.verdict,t.attempt "
                    "FROM ai_finding_groups g JOIN ai_finding_threads t ON t.manifest_id=g.manifest_id "
                    "JOIN ai_finding_candidates c ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
                    f"WHERE g.attached=1 AND {_BATCH_READY} AND "
                    + _active_group()
                    + " AND NOT EXISTS (SELECT 1 FROM ai_finding_review_members b WHERE "
                    "b.manifest_id=t.manifest_id AND b.candidate_key=t.candidate_key) AND "
                    + _THREAD_READY
                    + " "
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

    def claim_finding_review(self, *, lease_seconds: float = 300) -> dict | None:
        """Lease ready conversations together; a retry resumes its original native review."""
        duration = _seconds(lease_seconds, positive=True)
        with self.transaction(write=True) as cur:
            now = time.time()
            self._restore_current_finding_threads(cur, now)
            cur.execute(
                self.sql(
                    "SELECT g.manifest_id,g.job_id,g.repository,g.pr_number,g.base_sha,g.head_sha,g.context_data,b.review_marker,t.attempt,"
                    f"{_BATCH_READY} AS batch_ready "
                    "FROM ai_finding_groups g JOIN ai_finding_threads t ON t.manifest_id=g.manifest_id "
                    "JOIN ai_finding_candidates c ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
                    + _REVIEW_MEMBERS
                    + "WHERE g.attached=1 AND g.superseded_by='' AND "
                    + f"(c.status='confirmed' OR {_BATCH_READY}) AND "
                    + _active_group()
                    + " AND "
                    + _THREAD_READY
                    + " ORDER BY g.last_thread_claimed_at,g.created_at,g.manifest_id,"
                    "CASE WHEN b.review_marker IS NULL THEN 1 ELSE 0 END,t.available_at,t.candidate_key LIMIT 1"
                    + self._finding_lock(" OF g SKIP LOCKED")
                ),
                (now, now),
            )
            group = cur.fetchone()
            if group is None:
                return None
            (
                manifest,
                job,
                repo,
                number,
                base,
                head,
                context,
                marker,
                prior_attempts,
                batch_ready,
            ) = group
            batch_scope = "b.review_marker=?"
            if marker is None:
                batch_scope = "b.review_marker IS NULL AND " + (
                    "t.attempt>0" if prior_attempts else "t.attempt=0"
                )
            if not batch_ready:
                # The group lock freezes this decision for the whole claim, including retries.
                batch_scope += " AND c.status='confirmed'"
            cur.execute(
                self.sql(
                    "SELECT t.candidate_key,c.candidate_data,c.status,c.verdict,t.attempt,t.delivery "
                    "FROM ai_finding_threads t JOIN ai_finding_candidates c "
                    "ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
                    + _REVIEW_MEMBERS
                    + "WHERE t.manifest_id=? AND "
                    + _THREAD_READY
                    + " AND "
                    + batch_scope
                    + " ORDER BY c.position"
                    + self._finding_lock(" OF t")
                ),
                (manifest, now, now) if marker is None else (manifest, now, now, marker),
            )
            rows = cur.fetchall()
            if not rows:
                return None
            keys = [row[0] for row in rows]
            if marker is None:
                marker = _review_marker(repo, number, head, manifest, keys)
                if prior_attempts:
                    # Only already attempted pre-upgrade rows can belong to the old single review.
                    legacy = _review_marker(repo, number, head, manifest)
                    cur.execute(
                        self.sql(
                            "SELECT 1 FROM ai_finding_review_members WHERE manifest_id=? AND review_marker=? LIMIT 1"
                        ),
                        (manifest, legacy),
                    )
                    if cur.fetchone() is None:
                        marker = legacy
                cur.executemany(
                    self.sql(
                        "INSERT INTO ai_finding_review_members(manifest_id,candidate_key,review_marker) VALUES(?,?,?)"
                    ),
                    [(manifest, key, marker) for key in keys],
                )
            else:
                # A replay can reopen only part of an already attempted batch. Two
                # different sets must never be submitted under one GitHub review marker.
                cur.execute(
                    self.sql(
                        "SELECT b.candidate_key,c.status IN ('queued','running','rejected') AND "
                        "(t.status='queued' OR (t.status='running' AND t.lease_until<=?)) "
                        "FROM ai_finding_review_members b JOIN ai_finding_candidates c "
                        "ON c.manifest_id=b.manifest_id AND c.candidate_key=b.candidate_key "
                        "LEFT JOIN ai_finding_threads t "
                        "ON t.manifest_id=b.manifest_id AND t.candidate_key=b.candidate_key "
                        "WHERE b.manifest_id=? AND b.review_marker=? ORDER BY c.position"
                    ),
                    (now, manifest, marker),
                )
                selected = set(keys)
                remaining = [
                    (key, movable) for key, movable in cur.fetchall() if key not in selected
                ]
                if remaining:
                    # Keep the old marker with the sender that can reconcile its
                    # draft/receipt. Never move a published or in-flight sibling.
                    move_remaining = all(movable for _, movable in remaining)
                    moving = [key for key, _ in remaining] if move_remaining else keys
                    replacement = _review_marker(repo, number, head, manifest, moving)
                    cur.executemany(
                        self.sql(
                            "UPDATE ai_finding_review_members SET review_marker=? "
                            "WHERE manifest_id=? AND candidate_key=? AND review_marker=?"
                        ),
                        [(replacement, manifest, key, marker) for key in moving],
                    )
                    if not move_remaining:
                        marker = replacement
            token = uuid4().hex
            entries = []
            references = self._register_finding_thread_refs(cur, repo, number, head, keys)
            for key, candidate, status, verdict, attempt, delivery in rows:
                entries.append(
                    {
                        "history_checked": bool(
                            delivery and json.loads(delivery).get("history_checked")
                        ),
                        "candidate_key": key,
                        "candidate": json.loads(candidate),
                        "status": status,
                        "verdict": json.loads(verdict),
                        "attempt": attempt + 1,
                        "marker": f"<!-- mira-finding-thread:{references[key]} -->",
                    }
                )
            cur.executemany(
                self.sql(
                    "UPDATE ai_finding_threads SET status='running',claim_token=?,attempt=attempt+1,"
                    "lease_until=?,started_at=?,error='' WHERE manifest_id=? AND candidate_key=?"
                ),
                [
                    (token, now + duration, now, manifest, entry["candidate_key"])
                    for entry in entries
                ],
            )
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_groups SET last_thread_claimed_at=? WHERE manifest_id=?"
                ),
                (now, manifest),
            )
            previous = self._previous_finding_threads(cur, repo, number, head)
            return {
                "manifest_id": manifest,
                "job_id": job,
                "repository": repo,
                "pr_number": number,
                "base_sha": base,
                "head_sha": head,
                "context": json.loads(context),
                "entries": entries,
                "verification_in_progress": not batch_ready,
                "claim_token": token,
                "review_marker": marker,
                "attempt": max(entry["attempt"] for entry in entries),
                "previous_threads": previous,
            }

    def previous_finding_threads(self, repository: str, number: int, head: str) -> list[dict]:
        with self.transaction() as cur:
            return self._previous_finding_threads(cur, repository, number, head)

    def _previous_finding_threads(self, cur, repository: str, number: int, head: str) -> list[dict]:
        cur.execute(
            self.sql(
                "SELECT c.status,t.delivery FROM ai_finding_threads t JOIN ai_finding_candidates c "
                "ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
                "WHERE t.repository=LOWER(?) AND t.pr_number=? AND t.head_sha=? "
                "AND t.status IN ('posted','existing') ORDER BY t.finished_at,t.candidate_key"
            ),
            (repository, number, head),
        )
        previous = {}
        root = f"https://github.com/{repository}/pull/{number}"
        for status, delivery in cur.fetchall():
            receipt = json.loads(delivery or "{}")
            surface = receipt.get("surface")
            if surface == "review_summary":
                anchor, ident = "pullrequestreview-", receipt.get("review_id")
            elif surface == "issue_comment":
                anchor, ident = "issuecomment-", receipt.get("comment_id")
            elif surface in {"inline", "file"}:
                anchor, ident = "discussion_r", receipt.get("comment_id")
            else:
                continue
            if type(ident) is int and ident > 0:
                url = f"{root}#{anchor}{ident}"
                previous[url] = {"url": url, "status": status}
        return list(previous.values())

    def is_finding_review_current(self, manifest_id: str, token: str, size: int) -> bool:
        rows = self.rows(
            "SELECT count(*) FROM ai_finding_threads t JOIN ai_finding_groups g ON g.manifest_id=t.manifest_id "
            "WHERE t.manifest_id=? AND t.claim_token=? AND t.status='running' AND t.lease_until>? "
            "AND g.attached=1 AND g.superseded_by='' AND " + _active_group(),
            (manifest_id, token, time.time()),
        )
        return size > 0 and rows[0][0] == size

    def renew_finding_review(
        self, manifest_id: str, token: str, *, lease_seconds: float = 300
    ) -> None:
        duration = _seconds(lease_seconds, positive=True)
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_threads SET lease_until=? WHERE manifest_id=? AND claim_token=? "
                    "AND status='running' AND lease_until>? AND EXISTS (SELECT 1 FROM ai_finding_groups g "
                    "WHERE g.manifest_id=ai_finding_threads.manifest_id AND g.attached=1 AND g.superseded_by='' "
                    "AND " + _active_group() + ")"
                ),
                (now + duration, manifest_id, token, now),
            )

    def finish_finding_review(
        self,
        manifest_id: str,
        token: str,
        deliveries: dict[str, dict],
        *,
        pending: tuple[str, ...] = (),
    ) -> bool:
        receipts = {key: self._finding_thread_receipt(value) for key, value in deliveries.items()}
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "SELECT t.candidate_key FROM ai_finding_threads t JOIN ai_finding_groups g ON g.manifest_id=t.manifest_id "
                    "WHERE t.manifest_id=? AND t.claim_token=? AND t.status='running' AND t.lease_until>? "
                    "AND g.attached=1 AND g.superseded_by=''" + self._finding_lock(" OF g,t")
                ),
                (manifest_id, token, now),
            )
            owned = {row[0] for row in cur.fetchall()}
            if not owned:
                return False
            if owned != receipts.keys() | set(pending) or receipts.keys() & set(pending):
                raise ValueError("Incomplete finding review receipts")
            if pending:
                # Freeze reused conversations before the first network write. Keep
                # the original marker and lease for the remaining native delivery.
                if any(r["status"] != "existing" for r in receipts.values()):
                    raise ValueError("Only verified existing threads may be split out")
                # After a lost GitHub response always reconcile these actual submissions.
                # A later edit or re-closure must never route them to an earlier thread.
                cur.executemany(
                    self.sql(
                        "UPDATE ai_finding_threads SET delivery=? WHERE manifest_id=? AND candidate_key=? AND claim_token=?"
                    ),
                    [
                        (json.dumps({"history_checked": True}), manifest_id, key, token)
                        for key in pending
                    ],
                )
                if not receipts:
                    return True
                cur.execute(
                    self.sql(
                        "SELECT repository,pr_number,head_sha FROM ai_finding_groups WHERE manifest_id=?"
                    ),
                    (manifest_id,),
                )
                repo, number, head = cur.fetchone()
                linked_marker = _review_marker(repo, number, head, manifest_id, sorted(receipts))
                cur.executemany(
                    self.sql(
                        "UPDATE ai_finding_review_members SET review_marker=? WHERE manifest_id=? AND candidate_key=?"
                    ),
                    [(linked_marker, manifest_id, key) for key in receipts],
                )
            cur.executemany(
                self.sql(
                    "UPDATE ai_finding_threads SET status=?,delivery=?,error='',claim_token='',lease_until=0,"
                    "finished_at=? WHERE manifest_id=? AND candidate_key=? AND claim_token=?"
                ),
                [
                    (value["status"], json.dumps(value), now, manifest_id, key, token)
                    for key, value in receipts.items()
                ],
            )
            if any(value["status"] in {"posted", "existing"} for value in receipts.values()):
                cur.execute(
                    self.sql(
                        "UPDATE ai_finding_groups SET generation=generation+1 WHERE manifest_id=?"
                    ),
                    (manifest_id,),
                )
            return True

    def retry_finding_review(
        self, manifest_id: str, token: str, reason: str, *, delay: float
    ) -> bool:
        delay = _seconds(delay)
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_threads SET status='queued',error=?,claim_token='',lease_until=0,available_at=? "
                    "WHERE manifest_id=? AND claim_token=? AND status='running' AND lease_until>?"
                ),
                (reason[:500], now + delay, manifest_id, token, now),
            )
            return bool(cur.rowcount)

    def finding_feedback_receipt(
        self, repository: str, pr_number: int, installation: int, reference: str
    ) -> dict | None:
        rows = self.rows(
            "SELECT t.delivery,g.context_data,g.base_sha,t.head_sha,c.candidate_data,t.manifest_id,c.verdict,b.review_marker FROM ai_finding_thread_refs r "
            "JOIN ai_finding_threads t USING(repository,pr_number,head_sha,candidate_key) "
            "JOIN ai_finding_groups g ON g.manifest_id=t.manifest_id "
            "JOIN ai_finding_candidates c ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
            + _REVIEW_MEMBERS
            + "WHERE r.reference=? AND t.repository=LOWER(?) AND t.pr_number=? AND t.status IN ('posted','existing')",
            (reference, repository, pr_number),
        )
        if not rows:
            return None
        delivery, context, base, head, candidate, manifest, verdict, batch_marker = rows[0]
        receipt = json.loads(delivery)
        if json.loads(context).get("installation_id") != installation:
            return None
        surface = receipt.get("surface")
        source = {"issue_comment": "comment_id", "review_summary": "review_id"}.get(surface)
        if not source or type(receipt.get(source)) is not int or receipt[source] <= 0:
            return None
        record = json.loads(candidate)
        proof = json.loads(verdict or "{}")
        result = {
            "surface": surface,
            source: receipt[source],
            "base_sha": base,
            "head_sha": head,
            "candidate": record,
            "anchor_path": proof.get("anchor_path") or record.get("comment", record).get("path"),
            "anchor_side": proof.get("anchor_side") or "RIGHT",
        }
        if surface == "review_summary":
            result["review_marker"] = (
                receipt.get("review_marker")
                or batch_marker
                or _review_marker(repository, pr_number, head, manifest)
            )
        return result

    def is_finding_thread_current(
        self, manifest_id: str, candidate_key: str, claim_token: str
    ) -> bool:
        return bool(
            self.rows(
                "SELECT 1 FROM ai_finding_threads t JOIN ai_finding_groups g ON g.manifest_id=t.manifest_id "
                "WHERE t.manifest_id=? AND t.candidate_key=? AND t.claim_token=? AND t.status='running' "
                "AND t.lease_until>? AND g.attached=1 AND " + _active_group(),
                (manifest_id, candidate_key, claim_token, time.time()),
            )
        )

    def finish_finding_thread(
        self, manifest_id: str, candidate_key: str, claim_token: str, delivery: dict
    ) -> bool:
        receipt = self._finding_thread_receipt(delivery)
        return self._settle_finding_thread(
            manifest_id, candidate_key, claim_token, receipt["status"], receipt
        )

    @staticmethod
    def _finding_thread_receipt(delivery: dict) -> dict:
        status = delivery.get("status")
        if status not in {"posted", "existing", "superseded"}:
            raise ValueError("Invalid finding thread delivery status")
        return {
            k: delivery[k]
            for k in (
                "status",
                "review_id",
                "review_url",
                "review_marker",
                "comment_id",
                "comment_node_id",
                "thread_id",
                "url",
                "surface",
            )
            if k in delivery
        }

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
            if not cur.rowcount:
                return False
            if status in {"posted", "existing"}:
                cur.execute(
                    self.sql(
                        "UPDATE ai_finding_groups SET generation=generation+1 WHERE manifest_id=?"
                    ),
                    (manifest_id,),
                )
            return True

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
