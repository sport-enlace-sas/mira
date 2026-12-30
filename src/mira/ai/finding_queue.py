"""Durable adjudication and publication of findings from an immutable review."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from mira.core import review_limits

FINDING_QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_finding_groups (
 manifest_id TEXT PRIMARY KEY REFERENCES ai_review_coverage(id), job_id BIGINT NOT NULL,
 repository TEXT NOT NULL, pr_number INTEGER NOT NULL, base_sha TEXT NOT NULL, head_sha TEXT NOT NULL,
 context_data TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL, last_claimed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
 last_thread_claimed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
 candidate_count INTEGER NOT NULL, finished_count INTEGER NOT NULL DEFAULT 0,
 comment_id BIGINT, check_run_id BIGINT, attached INTEGER NOT NULL DEFAULT 0,
 initial_comment_id BIGINT, initial_check_run_id BIGINT, target_recovery_error TEXT NOT NULL DEFAULT '',
 generation INTEGER NOT NULL DEFAULT 0, published_generation INTEGER NOT NULL DEFAULT 0,
 published_finished INTEGER NOT NULL DEFAULT 0, publishing_finished INTEGER NOT NULL DEFAULT 0,
 published_started INTEGER NOT NULL DEFAULT 0, publishing_started INTEGER NOT NULL DEFAULT 0,
 publishing_generation INTEGER NOT NULL DEFAULT 0, publication_lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
 publication_due DOUBLE PRECISION NOT NULL DEFAULT 0, last_published_at DOUBLE PRECISION NOT NULL DEFAULT 0,
 publication_error TEXT NOT NULL DEFAULT '', superseded_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ai_finding_batches (
 manifest_id TEXT PRIMARY KEY REFERENCES ai_finding_groups(manifest_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS ai_finding_comment_owner ON ai_finding_groups(repository,comment_id) WHERE attached=1;
CREATE UNIQUE INDEX IF NOT EXISTS ai_finding_check_owner ON ai_finding_groups(repository,check_run_id) WHERE attached=1;
CREATE INDEX IF NOT EXISTS ai_finding_group_publications ON ai_finding_groups(attached,publication_due,publication_lease_until);
CREATE TABLE IF NOT EXISTS ai_finding_deferred_checks (
 repository TEXT NOT NULL, check_run_id BIGINT NOT NULL, manifest_id TEXT NOT NULL REFERENCES ai_finding_groups(manifest_id),
 settled INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0, available_at DOUBLE PRECISION NOT NULL DEFAULT 0,
 PRIMARY KEY(repository,check_run_id)
);
CREATE INDEX IF NOT EXISTS ai_finding_deferred_checks_due ON ai_finding_deferred_checks(available_at) WHERE settled=0;
CREATE INDEX IF NOT EXISTS ai_finding_unfinished_pr ON ai_finding_groups(repository,pr_number)
 WHERE finished_count<candidate_count;
CREATE TABLE IF NOT EXISTS ai_finding_pr_turns (
 repository TEXT NOT NULL, pr_number INTEGER NOT NULL, last_turn BIGINT NOT NULL,
 turn_in_cycle INTEGER NOT NULL, PRIMARY KEY(repository,pr_number)
);
CREATE INDEX IF NOT EXISTS ai_finding_last_pr_turn ON ai_finding_pr_turns(last_turn);
CREATE TABLE IF NOT EXISTS ai_finding_current_turns (
 repository TEXT NOT NULL, pr_number INTEGER NOT NULL, last_turn BIGINT NOT NULL,
 phase INTEGER NOT NULL, PRIMARY KEY(repository,pr_number)
);
CREATE INDEX IF NOT EXISTS ai_finding_last_current_turn ON ai_finding_current_turns(last_turn);
CREATE TABLE IF NOT EXISTS ai_finding_candidates (
 manifest_id TEXT NOT NULL REFERENCES ai_finding_groups(manifest_id), candidate_key TEXT NOT NULL,
 position INTEGER NOT NULL, candidate_data TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
 attempt INTEGER NOT NULL DEFAULT 0, claim_token TEXT NOT NULL DEFAULT '',
 available_at DOUBLE PRECISION NOT NULL, lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
 started_at DOUBLE PRECISION, finished_at DOUBLE PRECISION, verdict TEXT, error TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(manifest_id,candidate_key)
);
CREATE INDEX IF NOT EXISTS ai_finding_candidates_schedule ON ai_finding_candidates(status,available_at,lease_until);
CREATE TABLE IF NOT EXISTS ai_finding_attempts (
 manifest_id TEXT NOT NULL, candidate_key TEXT NOT NULL, attempt INTEGER NOT NULL,
 started_at DOUBLE PRECISION NOT NULL, finished_at DOUBLE PRECISION, outcome TEXT NOT NULL,
 error TEXT NOT NULL DEFAULT '', trace_id TEXT NOT NULL DEFAULT '', metrics TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(manifest_id,candidate_key,attempt),
 FOREIGN KEY(manifest_id,candidate_key) REFERENCES ai_finding_candidates(manifest_id,candidate_key)
);
"""

_STATES = ("queued", "running", "confirmed", "rejected", "inconclusive")
_DISPOSITIONS = {
    "confirmed": "confirmed",
    "accepted": "confirmed",
    "rejected": "rejected",
    "discarded": "rejected",
    "inconclusive": "inconclusive",
    "pending": "inconclusive",
}
_IDENTITY_FIELDS = ("job_id", "repository", "pr_number", "base_sha", "head_sha")
_PUBLICATION_INTERVAL = 30
_PUBLICATION_LEASE = 300
_HISTORY_TURN_INTERVAL = 5
_RESUME_PRIORITY_SECONDS = 90
_FINDING_COLUMNS = (
    "c.manifest_id,g.job_id,g.context_data,c.candidate_key,c.candidate_data,"
    "c.attempt,c.status,c.available_at,c.lease_until"
)
_FINDING_DUE = (
    "((c.status='queued' AND c.available_at<=?) OR (c.status='running' AND c.lease_until<=?))"
)
_PARENT_SCOPE = (
    "j.id=g.job_id AND j.platform='github' AND j.owner || '/' || j.repo=g.repository "
    "AND j.pr_number=g.pr_number AND j.base_sha=g.base_sha AND j.head_sha=g.head_sha"
)
_CANCELLED_PARENT = f"EXISTS (SELECT 1 FROM mira_review_jobs j WHERE {_PARENT_SCOPE} AND j.error='cancelled_by_user')"
_NOT_CANCELLED = "NOT " + _CANCELLED_PARENT + " AND " + review_limits.OPEN_GROUP
# Shared by findings and narratives. A newer observation can invalidate a job
# even before the next admission, including a retarget with an unchanged head.
_CURRENT_REVIEW_JOB = (
    "{job}.status IN ('pending','running','completed','failed') AND {job}.historical=0"
    " AND {job}.error<>'cancelled_by_user'"
    " AND NOT EXISTS (SELECT 1 FROM mira_review_pr_observations o "
    "WHERE o.platform={job}.platform AND o.owner={job}.owner AND o.repo={job}.repo AND o.pr_number={job}.pr_number "
    "AND o.checked_at>={job}.version_time AND "
    "(o.eligible=0 OR o.base_sha<>{job}.base_sha OR o.head_sha<>{job}.head_sha))"
)
# Older installations can retain multiple completed rows with historical=0.
# Prefer the latest native admission until an observation catches up to it.
LATEST_REVIEW_JOB = (
    _CURRENT_REVIEW_JOB
    + " AND NOT EXISTS (SELECT 1 FROM mira_review_jobs n WHERE n.platform={job}.platform "
    "AND n.owner={job}.owner AND n.repo={job}.repo AND n.pr_number={job}.pr_number "
    "AND n.historical=0 AND n.status<>'superseded' AND n.base_sha<>'' "
    "AND (n.version_time,n.id)>({job}.version_time,{job}.id) "
    "AND NOT EXISTS (SELECT 1 FROM mira_review_pr_observations o "
    "WHERE o.platform=n.platform AND o.owner=n.owner AND o.repo=n.repo AND o.pr_number=n.pr_number "
    "AND o.checked_at>=n.version_time))"
)


def _current_group() -> str:
    job = LATEST_REVIEW_JOB if review_limits.latest_only() else _CURRENT_REVIEW_JOB
    return (
        "g.attached=1 AND g.superseded_by='' AND EXISTS (SELECT 1 FROM mira_review_jobs j WHERE "
        f"{_PARENT_SCOPE} AND {job.format(job='j')})"
    )


def _active_group() -> str:
    if review_limits.latest_only():
        return f"{_current_group()} AND {review_limits.OPEN_GROUP}"
    return _NOT_CANCELLED


def _recover_parent() -> str:
    eligible = (
        f"{LATEST_REVIEW_JOB.format(job='j')} AND {review_limits.OPEN_GROUP}"
        if review_limits.latest_only()
        else "j.historical=0 AND j.error<>'cancelled_by_user'"
    )
    return f"{_PARENT_SCOPE} AND j.status IN ('completed','failed') AND {eligible}"


def live_delivery_work(now: float) -> str:
    """Keep the current version's verification and delivery ahead of any backlog."""
    return (
        "EXISTS (SELECT 1 FROM ai_finding_groups g WHERE "
        "g.finished_count<g.candidate_count AND "
        + _current_group()
        + " AND "
        + _NOT_CANCELLED
        + " AND EXISTS (SELECT 1 FROM ai_finding_candidates cf WHERE cf.manifest_id=g.manifest_id "
        f"AND (cf.status='running' OR (cf.status='queued' AND cf.available_at<={now}))))"
        " OR EXISTS (SELECT 1 FROM ai_review_reports r JOIN mira_review_jobs "
        "ON mira_review_jobs.id=r.job_id WHERE mira_review_jobs.historical=0 "
        f"AND (r.status='running' OR (r.status='pending' AND r.next_attempt_at<={now})) "
        f"AND {review_limits.OPEN_JOB})"
    )


def _candidate_active() -> str:
    return (
        " AND EXISTS (SELECT 1 FROM ai_finding_groups g "
        f"WHERE g.manifest_id=ai_finding_candidates.manifest_id AND {_active_group()})"
    )


def _identity(manifest: dict, context: dict) -> tuple:
    identity = tuple(manifest.get(key) for key in _IDENTITY_FIELDS)
    job, repository, number, base, head = identity
    if (
        type(job) is not int
        or job < 1
        or type(number) is not int
        or number < 1
        or not isinstance(repository, str)
        or not re.fullmatch(r"[^/\s]+/[^/\s]+", repository)
        or not all(
            isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)
        )
        or not isinstance(manifest.get("id"), str)
        or not manifest["id"]
    ):
        raise ValueError("Invalid finding verification identity")
    pr = context.get("pr") or {}
    nested = {
        "repository": f"{pr['owner']}/{pr['repo']}" if "owner" in pr and "repo" in pr else None,
        "pr_number": pr.get("number"),
        "base_sha": pr.get("base_sha"),
        "head_sha": pr.get("head_sha"),
    }
    for key, expected in zip(_IDENTITY_FIELDS, identity, strict=True):
        supplied = [source[key] for source in (context, nested) if source.get(key) is not None]
        if not supplied or any(value != expected for value in supplied):
            raise ValueError("Finding verification context does not match its review")
    return identity


def _seconds(value: float, *, positive: bool = False) -> float:
    if not math.isfinite(value) or value < 0 or (positive and not value):
        raise ValueError("Invalid finding verification interval")
    return value


class FindingVerificationQueue:
    """Uses the transactional primitives of AIStore for SQLite and PostgreSQL."""

    if TYPE_CHECKING:
        db: Any
        sql: Callable[[str], str]
        execute: Callable[..., int]
        transaction: Callable[..., AbstractContextManager[Any]]
        rows: Callable[..., list]
        _enqueue_finding_threads: Callable[..., None]

    def _finding_lock(self, target: str = "") -> str:
        return "" if self.db._backend == "sqlite" else " FOR UPDATE" + target

    def enqueue_finding_verifications(
        self, manifest: dict, context: dict, candidates: dict[str, dict]
    ) -> None:
        identity = _identity(manifest, context)
        manifest_id = manifest["id"]
        initial = (context.get("initial_comment_id"), context.get("initial_check_run_id"))
        if any(value is not None and (type(value) is not int or value <= 0) for value in initial):
            raise ValueError("Invalid initial finding publication target")
        now = time.time()
        with self.transaction(write=True) as cur:
            cur.execute(
                self.sql(
                    "INSERT INTO ai_review_coverage(id,created_at,data) VALUES(?,?,?) "
                    "ON CONFLICT(id) DO NOTHING"
                ),
                (manifest_id, manifest["created_at"], json.dumps(manifest)),
            )
            if not cur.rowcount:
                cur.execute(
                    self.sql("SELECT data FROM ai_review_coverage WHERE id=?"), (manifest_id,)
                )
                previous = json.loads(cur.fetchone()[0])
                if tuple(previous.get(key) for key in _IDENTITY_FIELDS) != identity:
                    raise ValueError("A different review already owns this manifest")
            cur.execute(
                self.sql(
                    "INSERT INTO ai_finding_groups(manifest_id,job_id,repository,pr_number,base_sha,head_sha,"
                    "context_data,created_at,candidate_count,initial_comment_id,initial_check_run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(manifest_id) DO NOTHING"
                ),
                (
                    manifest_id,
                    *identity,
                    json.dumps(context),
                    manifest["created_at"],
                    len(candidates),
                    *initial,
                ),
            )
            if not cur.rowcount:
                if any(initial):
                    cur.execute(
                        self.sql(
                            "UPDATE ai_finding_groups SET initial_comment_id=COALESCE(initial_comment_id,?),"
                            "initial_check_run_id=COALESCE(initial_check_run_id,?) WHERE manifest_id=?"
                        ),
                        (*initial, manifest_id),
                    )
                return  # Keep the original inventory, evidence and completed decisions on replay.
            if context.get("delivery_mode") == "consolidated":
                cur.execute(
                    self.sql("INSERT INTO ai_finding_batches(manifest_id) VALUES(?)"),
                    (manifest_id,),
                )
            # A newly admitted PR joins the rotation behind PRs already waiting for a turn.
            cur.execute(
                self.sql(
                    "INSERT INTO ai_finding_pr_turns(repository,pr_number,last_turn,turn_in_cycle) "
                    "VALUES(?,?,(SELECT COALESCE(MAX(last_turn),0) FROM ai_finding_pr_turns),0) "
                    "ON CONFLICT(repository,pr_number) DO NOTHING"
                ),
                (manifest["repository"], manifest["pr_number"]),
            )
            cur.executemany(
                self.sql(
                    "INSERT INTO ai_finding_candidates(manifest_id,candidate_key,position,candidate_data,available_at) "
                    "VALUES(?,?,?,?,?)"
                ),
                [
                    (manifest_id, key, position, json.dumps(candidate), now)
                    for position, (key, candidate) in enumerate(candidates.items())
                ],
            )

    def attach_finding_delivery(
        self, manifest_id: str, *, comment_id: int | None = None, check_run_id: int | None = None
    ) -> None:
        self._bind_finding_delivery(manifest_id, comment_id, check_run_id, recovery=False)

    def defer_finding_check(self, manifest_id: str, run_id: int) -> None:
        """Keep responsibility for this native run until its terminal state is acknowledged."""
        with self.transaction(write=True) as cur:
            cur.execute(
                self.sql(
                    "SELECT repository FROM ai_finding_groups WHERE manifest_id=?"
                    + self._finding_lock()
                ),
                (manifest_id,),
            )
            (repository,) = cur.fetchone()
            cur.execute(
                self.sql(
                    "INSERT INTO ai_finding_deferred_checks(repository,check_run_id,manifest_id) VALUES(?,?,?) "
                    "ON CONFLICT(repository,check_run_id) DO NOTHING"
                ),
                (repository, run_id, manifest_id),
            )
            if cur.rowcount:
                # An identical re-audit reuses the evidence and owns a newly opened check.
                # Keep the old run in the outbox. A replay of an already recorded run cannot take it back.
                cur.execute(
                    self.sql(
                        "UPDATE ai_finding_groups SET initial_check_run_id=?,"
                        "check_run_id=CASE WHEN attached=1 THEN ? ELSE check_run_id END,"
                        "generation=generation+attached,publication_due=0 "
                        "WHERE manifest_id=? AND superseded_by='' AND "
                        "COALESCE(check_run_id,initial_check_run_id,0)<>?"
                    ),
                    (run_id, run_id, manifest_id, run_id),
                )

    def remember_finding_check_cancellation(self, repository: str, run_id: int) -> None:
        # The parent job may be resumed before the publication worker next polls.
        self.execute(
            "UPDATE ai_finding_deferred_checks SET cancelled=1 WHERE repository=? AND check_run_id=? AND settled=0 "
            "AND EXISTS (SELECT 1 FROM ai_finding_groups g WHERE g.manifest_id=ai_finding_deferred_checks.manifest_id "
            f"AND {_CANCELLED_PARENT})",
            (repository, run_id),
        )

    def abandoned_finding_checks(self, target: tuple[str, int] | None = None) -> list:
        """Only retire exact registered runs fenced from ordinary publication."""
        replaced = (
            "(g.superseded_by<>'' OR g.target_recovery_error<>'' OR "
            "COALESCE(g.check_run_id,g.initial_check_run_id,d.check_run_id)<>d.check_run_id)"
        )
        query = (
            f"SELECT g.manifest_id,d.check_run_id,g.context_data,CASE WHEN {replaced} THEN 'superseded' ELSE 'cancelled' END "
            "FROM ai_finding_deferred_checks d JOIN ai_finding_groups g ON g.manifest_id=d.manifest_id "
            f"WHERE d.settled=0 AND d.available_at<=? AND ({replaced} OR d.cancelled=1 OR {_CANCELLED_PARENT}) "
            "AND NOT EXISTS (SELECT 1 FROM ai_finding_groups owner WHERE owner.repository=d.repository "
            "AND owner.check_run_id=d.check_run_id AND owner.attached=1 AND owner.manifest_id<>g.manifest_id)"
        )
        if target:
            query += " AND g.manifest_id=? AND d.check_run_id=?"
        rows = self.rows(
            query + " ORDER BY d.available_at,g.created_at,d.check_run_id LIMIT 1",
            (time.time(), *(target or ())),
        )
        return [(manifest, run, json.loads(ctx), reason) for manifest, run, ctx, reason in rows]

    def settle_finding_check(
        self, manifest_id: str, run_id: int, *, retry: bool = False, cancelled: bool = False
    ) -> None:
        self.execute(
            "UPDATE ai_finding_deferred_checks SET settled=?,available_at=?,cancelled=CASE WHEN ?=1 THEN 1 ELSE cancelled END "
            "WHERE manifest_id=? AND check_run_id=? AND settled=0",
            (int(not retry), time.time() + 30 if retry else 0, int(cancelled), manifest_id, run_id),
        )

    def _legacy_comment_transfer_allowed(self, cur, old_job, job, repository, number, base, head):
        # The legacy job has no base column value. Its attached coverage group
        # supplies the original base; the new immutable job must independently match it.
        cur.execute(
            self.sql(
                "SELECT 1 FROM mira_review_jobs old JOIN mira_review_jobs frozen "
                "ON frozen.platform=old.platform AND frozen.owner=old.owner AND frozen.repo=old.repo "
                "AND frozen.pr_number=old.pr_number AND frozen.head_sha=old.head_sha "
                "AND frozen.installation_id=old.installation_id "
                "WHERE old.id=? AND frozen.id=? AND old.platform='github' "
                "AND old.owner || '/' || old.repo=? AND old.pr_number=? AND old.head_sha=? "
                "AND old.installation_id>0 AND old.base_sha='' AND old.snapshot_data='' "
                "AND old.status IN ('completed','failed') AND old.error<>'cancelled_by_user' "
                "AND frozen.base_sha=? AND frozen.snapshot_data<>'' AND frozen.historical=0 "
                "AND frozen.status IN ('running','completed','failed') AND frozen.error<>'cancelled_by_user'"
                + (" FOR SHARE OF old,frozen" if self.db._backend != "sqlite" else "")
            ),
            (old_job, job, repository, number, head, base),
        )
        return cur.fetchone() is not None

    def _bind_finding_delivery(
        self, manifest_id: str, comment_id: int | None, check_run_id: int | None, *, recovery: bool
    ) -> bool:
        for target in (comment_id, check_run_id):
            if target is not None and (type(target) is not int or target <= 0):
                raise ValueError("Invalid finding publication target")
        if comment_id is None and check_run_id is None:
            return False
        try:
            with self.transaction(write=True) as cur:
                if self.db._backend != "sqlite":
                    # Concurrent reaudits can bind the same two GitHub objects in opposite order.
                    cur.execute(
                        self.sql(
                            "SELECT pg_advisory_xact_lock(hashtextextended('finding-publication:' || repository,0)) "
                            "FROM ai_finding_groups WHERE manifest_id=?"
                        ),
                        (manifest_id,),
                    )
                cur.execute(
                    self.sql(
                        "SELECT comment_id,check_run_id,job_id,repository,pr_number,base_sha,head_sha,created_at,superseded_by "
                        "FROM ai_finding_groups WHERE manifest_id=?" + self._finding_lock()
                    ),
                    (manifest_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise ValueError("Unknown finding verification manifest")
                if row[-1]:
                    return False
                if recovery:
                    cur.execute(
                        self.sql(
                            "SELECT 1 FROM ai_finding_groups g JOIN mira_review_jobs j ON "
                            + _recover_parent()
                            + " WHERE g.manifest_id=? AND g.attached=0"
                            + (" FOR SHARE OF j" if self.db._backend != "sqlite" else "")
                        ),
                        (manifest_id,),
                    )
                    if cur.fetchone() is None:
                        return False
                existing = row[:2]
                job, repository, number, base, head, created = row[2:-1]
                for current, supplied in zip(existing, (comment_id, check_run_id), strict=True):
                    if current is not None and supplied is not None and current != supplied:
                        raise ValueError("Finding publication target is already bound")
                targets = (existing[0] or comment_id, existing[1] or check_run_id)
                if existing == targets:
                    return False
                cur.execute(
                    self.sql(
                        "SELECT manifest_id,job_id,pr_number,base_sha,head_sha,created_at,comment_id,check_run_id "
                        "FROM ai_finding_groups WHERE repository=? AND manifest_id<>? AND "
                        "((attached=1 AND ((job_id=? AND pr_number=? AND base_sha=? AND head_sha=?) "
                        "OR comment_id=? OR check_run_id=?)) OR "
                        "(superseded_by<>'' AND job_id<>? AND check_run_id=? AND EXISTS "
                        "(SELECT 1 FROM mira_review_jobs old WHERE old.id=ai_finding_groups.job_id "
                        "AND old.base_sha='' AND old.snapshot_data='')))" + self._finding_lock()
                    ),
                    (repository, manifest_id, job, number, base, head, *targets, job, targets[1]),
                )
                owners = cur.fetchall()
                for owner in owners:
                    if owner[1:5] == (job, number, base, head):
                        continue
                    if not (
                        owner[2:5] == (number, base, head)
                        and targets[0] is not None
                        and owner[6] == targets[0]
                        and (targets[1] is None or owner[7] != targets[1])
                        and self._legacy_comment_transfer_allowed(
                            cur, owner[1], job, repository, number, base, head
                        )
                    ):
                        raise ValueError("Another review owns the finding publication target")
                latest = max(
                    ((owner[5], owner[0]) for owner in owners), default=(created, manifest_id)
                )
                if latest > (created, manifest_id):
                    # A delayed older technical review can retain its targets for its private audit.
                    cur.execute(
                        self.sql(
                            "UPDATE ai_finding_groups SET comment_id=?,check_run_id=?,superseded_by=? WHERE manifest_id=?"
                        ),
                        (*targets, latest[1], manifest_id),
                    )
                    return False
                cur.executemany(
                    self.sql(
                        "UPDATE ai_finding_groups SET attached=0,superseded_by=?,publishing_generation=0,"
                        "publication_lease_until=0 WHERE manifest_id=?"
                    ),
                    [(manifest_id, owner[0]) for owner in owners],
                )
                cur.execute(
                    self.sql(
                        "UPDATE ai_finding_groups SET comment_id=?,check_run_id=?,attached=1,generation=generation+1,target_recovery_error='' "
                        "WHERE manifest_id=?"
                    ),
                    (*targets, manifest_id),
                )
                self._enqueue_finding_threads(cur, manifest_id)
                if targets[1] is not None:
                    # A replacement may adopt the very same check along with its comment.
                    cur.execute(
                        self.sql(
                            "UPDATE ai_finding_deferred_checks SET manifest_id=?,cancelled=0,available_at=0 "
                            "WHERE repository=? AND check_run_id=? AND manifest_id<>?"
                        ),
                        (manifest_id, repository, targets[1], manifest_id),
                    )
                return True
        except Exception as exc:
            if isinstance(exc, sqlite3.IntegrityError) or getattr(exc, "sqlstate", "") == "23505":
                raise ValueError("Another manifest owns the finding publication target") from exc
            raise

    def recover_finding_delivery_targets(self, limit: int = 10) -> int:
        if limit <= 0:
            return 0
        records = self.rows(
            "SELECT g.manifest_id,g.initial_comment_id,g.initial_check_run_id "
            "FROM ai_finding_groups g JOIN mira_review_jobs j ON "
            + _recover_parent()
            + " WHERE g.attached=0 AND g.superseded_by='' AND g.target_recovery_error='' "
            "AND (g.initial_comment_id IS NOT NULL OR g.initial_check_run_id IS NOT NULL) "
            "ORDER BY g.created_at DESC,g.manifest_id DESC LIMIT ?",
            (limit,),
        )
        count = 0
        for manifest_id, comment_id, check_id in records:
            try:
                count += self._bind_finding_delivery(
                    manifest_id, comment_id, check_id, recovery=True
                )
            except ValueError:
                # A target already owned by a different pair cannot hold up other recoveries.
                with self.transaction(write=True) as cur:
                    cur.execute(
                        self.sql(
                            "UPDATE ai_finding_groups SET target_recovery_error='conflicting_target' "
                            "WHERE manifest_id=? AND attached=0"
                        ),
                        (manifest_id,),
                    )
        return count

    def finding_group_is_current(self, manifest_id: str) -> bool:
        current = _active_group() if review_limits.latest_only() else _current_group()
        return bool(
            self.rows(
                "SELECT 1 FROM ai_finding_groups g WHERE g.manifest_id=? AND " + current,
                (manifest_id,),
            )
        )

    def finding_claim_is_current(
        self, manifest_id: str, candidate_key: str, claim_token: str
    ) -> bool:
        """A newer attempt can take over the same candidate while a session waits."""
        return bool(
            self.rows(
                "SELECT 1 FROM ai_finding_candidates WHERE manifest_id=? AND candidate_key=? "
                "AND claim_token=? AND status='running' AND lease_until>?" + _candidate_active(),
                (manifest_id, candidate_key, claim_token, time.time()),
            )
        )

    def _other_waiting(self, cur, manifest_id, now):
        cur.execute(
            self.sql(
                "SELECT 1 FROM ai_finding_groups g JOIN ai_finding_groups own ON own.manifest_id=? "
                "WHERE (g.repository<>own.repository OR g.pr_number<>own.pr_number) "
                "AND g.finished_count<g.candidate_count AND "
                + _NOT_CANCELLED
                + " AND "
                + _current_group()
                + " AND EXISTS (SELECT 1 FROM ai_finding_candidates c WHERE c.manifest_id=g.manifest_id AND "
                + _FINDING_DUE
                + ") LIMIT 1"
            ),
            (manifest_id, now, now),
        )
        return cur.fetchone() is not None

    def other_finding_waiting(self, manifest_id):
        with self.transaction() as cur:
            return self._other_waiting(cur, manifest_id, time.time())

    def _record_finding_turn(self, cur, repository, number, next_turn):
        cur.execute(
            self.sql(
                "INSERT INTO ai_finding_pr_turns(repository,pr_number,last_turn,turn_in_cycle) "
                "VALUES(?,?,(SELECT COALESCE(MAX(last_turn),0)+1 FROM ai_finding_pr_turns),?) "
                "ON CONFLICT(repository,pr_number) DO UPDATE SET last_turn=excluded.last_turn,"
                "turn_in_cycle=excluded.turn_in_cycle"
            ),
            (repository, number, next_turn),
        )

    def _scaled_current_turn(self, cur, now: float) -> tuple | None:
        """Reserve alternate live turns for the least recently served PR.

        Only successful regular claims advance this clock. New-PR and history
        workers cannot consume the fair turns, even across replicas or restarts.
        The outer transaction serializes selection, counters and both leases.
        """
        # Phase 0 favors severity, 1 resumes, 2 unstarted work, 3 oldest due
        # regardless of severity. Age from the first attempt, so releasing a
        # turn cannot reset priority. Never take the protected first/old slots.
        urgent = (
            "COALESCE(s.phase,0) IN (0,1) AND c.attempt>0 AND EXISTS ("
            "SELECT 1 FROM ai_finding_attempts a WHERE a.manifest_id=c.manifest_id "
            "AND a.candidate_key=c.candidate_key AND a.attempt=1 AND a.started_at<=?)"
        )
        cutoff = now - _RESUME_PRIORITY_SECONDS
        due = "CASE WHEN c.status='running' THEN c.lease_until ELSE c.available_at END"
        # Rank manifests before decoding candidate JSON. Both selections
        # share one snapshot. Only the selected candidate receives a lock.
        cur.execute(
            self.sql(
                "WITH chosen AS (SELECT g.manifest_id,clock.turn,COALESCE(s.phase,0) AS phase,"
                "COALESCE(t.turn_in_cycle,0) AS history_turn FROM ai_finding_groups g "
                "CROSS JOIN (SELECT COALESCE(MAX(last_turn),0)+1 AS turn FROM ai_finding_current_turns) clock "
                "LEFT JOIN ai_finding_pr_turns t ON t.repository=g.repository AND t.pr_number=g.pr_number "
                "LEFT JOIN ai_finding_current_turns s ON s.repository=g.repository AND s.pr_number=g.pr_number "
                f"WHERE g.finished_count<g.candidate_count AND {_NOT_CANCELLED} AND {_current_group()} "
                "AND EXISTS (SELECT 1 FROM ai_finding_candidates c WHERE c.manifest_id=g.manifest_id "
                f"AND {_FINDING_DUE}) ORDER BY CASE WHEN (clock.turn & 1)=0 THEN 0 "
                "WHEN EXISTS (SELECT 1 FROM ai_finding_candidates c WHERE c.manifest_id=g.manifest_id "
                f"AND {_FINDING_DUE} AND {urgent}) THEN 0 "
                "WHEN g.candidate_count-g.finished_count=1 THEN 1 "
                "WHEN g.candidate_count-g.finished_count=2 THEN 2 ELSE 3 END,"
                "COALESCE(t.last_turn,0),COALESCE(NULLIF(g.last_claimed_at,0),g.created_at),"
                "g.created_at,g.manifest_id LIMIT 1) "
                f"SELECT {_FINDING_COLUMNS},g.repository,g.pr_number,s.history_turn,s.phase,s.turn "
                "FROM chosen s JOIN ai_finding_groups g ON g.manifest_id=s.manifest_id "
                "JOIN ai_finding_candidates c ON c.manifest_id=s.manifest_id "
                f"WHERE {_FINDING_DUE} ORDER BY CASE WHEN s.phase=3 THEN {due} ELSE 0 END,"
                f"CASE WHEN {urgent} THEN 0 WHEN s.phase=1 AND c.attempt=0 THEN 2 "
                "WHEN s.phase=2 AND c.attempt>0 THEN 2 ELSE 1 END,"
                + self._severity_rank()
                + f"CASE WHEN c.status='running' THEN 0 ELSE 1 END,{due},c.position LIMIT 1"
                + self._finding_lock(" OF c SKIP LOCKED")
            ),
            (now, now, now, now, cutoff, now, now, cutoff),
        )
        row = cur.fetchone()
        if row is None:
            return None
        repository, number, history_turn, phase, turn = row[-5:]
        self._record_finding_turn(cur, repository, number, history_turn)
        cur.execute(
            self.sql(
                "INSERT INTO ai_finding_current_turns(repository,pr_number,last_turn,phase) "
                "VALUES(?,?,?,?) ON CONFLICT(repository,pr_number) DO UPDATE SET "
                "last_turn=excluded.last_turn,phase=excluded.phase"
            ),
            (repository, number, turn, (phase + 1) % 4),
        )
        return row[:-5]

    def _severity_rank(self) -> str:
        severity = (
            "json_extract(c.candidate_data,'$.severity')"
            if self.db._backend == "sqlite"
            else "c.candidate_data::jsonb->>'severity'"
        )
        return f"CASE {severity} WHEN 'BLOCKER' THEN 0 WHEN 'WARNING' THEN 1 ELSE 2 END,"

    def _claim_finding_turn(self, cur: Any, now: float, *, lane: str) -> tuple | None:
        if lane == "current" and review_limits.dynamic_scaling():
            return self._scaled_current_turn(cur, now)
        current = _current_group()
        scope_filter = {
            "any": "",
            "current": " AND " + current,
            "new_current": " AND g.last_claimed_at=0 AND " + current,
            "history": " AND NOT (" + current + ")",
        }[lane]
        if lane in {"any", "history"}:
            scope_filter += " AND (" + current + " OR " + review_limits.history_allowed() + ")"
        first_candidate = (
            " AND NOT EXISTS (SELECT 1 FROM ai_finding_groups active "
            "JOIN ai_finding_candidates busy ON busy.manifest_id=active.manifest_id "
            "WHERE active.repository=g.repository AND active.pr_number=g.pr_number "
            "AND active.base_sha=g.base_sha AND active.head_sha=g.head_sha "
            "AND busy.status='running' AND busy.lease_until>?)"
            if lane == "new_current"
            else ""
        )
        first_rank = "CASE WHEN g.last_claimed_at=0 THEN 0 ELSE 1 END," if lane == "current" else ""
        active_lease = (now,) if first_candidate else ()
        # A backlog of snapshots belongs to one PR. Old installations can have
        # groups without a turn row until their first claim after the upgrade.
        cur.execute(
            self.sql(
                "SELECT g.repository,g.pr_number,COALESCE(t.turn_in_cycle,0) "
                "FROM ai_finding_groups g LEFT JOIN ai_finding_pr_turns t "
                "ON t.repository=g.repository AND t.pr_number=g.pr_number "
                "WHERE g.finished_count<g.candidate_count AND "
                + _NOT_CANCELLED
                + scope_filter
                + first_candidate
                + " AND EXISTS (SELECT 1 FROM ai_finding_candidates c WHERE c.manifest_id=g.manifest_id AND "
                + _FINDING_DUE
                + ") ORDER BY "
                + first_rank
                + "COALESCE(t.last_turn,0),g.created_at,g.manifest_id LIMIT 1"
            ),
            (*active_lease, now, now),
        )
        turn = cur.fetchone()
        if turn is None:
            return None
        repository, number, turn_in_cycle = turn
        owner, repo = repository.split("/")
        scope = (owner, repo, number)
        # A force push or new base can restore an older job. Compare GitHub's
        # observation with the event time of newer native admissions.
        cur.execute(
            self.sql(
                "SELECT head_sha,base_sha,eligible FROM ("
                "SELECT head_sha,base_sha,eligible,checked_at AS version_time,1 AS observed,0 AS job_id "
                "FROM mira_review_pr_observations WHERE platform='github' AND owner=? AND repo=? AND pr_number=? "
                "UNION ALL SELECT head_sha,base_sha,CASE WHEN status IN ('pending','running','completed','failed') "
                "AND error<>'cancelled_by_user' THEN 1 ELSE 0 END,version_time,0,id "
                "FROM mira_review_jobs WHERE platform='github' AND owner=? AND repo=? AND pr_number=? "
                "AND historical=0 AND status<>'superseded') versions "
                "ORDER BY version_time DESC,observed DESC,job_id DESC LIMIT 1"
            ),
            (*scope, *scope),
        )
        version = cur.fetchone()
        head, base = version[:2] if version and version[2] else ("", "")
        next_turn = (turn_in_cycle + 1) % _HISTORY_TURN_INTERVAL if lane == "any" else turn_in_cycle
        current_rank = 1 if next_turn == 0 else -1
        priority = self._severity_rank() if lane in {"current", "new_current"} else ""
        # Give a fresh investigation one immediate continuation. After that,
        # rotate by ready time within its severity so a long investigation
        # cannot prevent its peers from ever receiving a first page.
        # The due predicate admits running candidates only after lease expiry.
        # Recover interrupted work before same-severity siblings. A voluntary
        # yield makes it queued again, so ordinary rotation resumes immediately.
        # Within a PR, do not strand paid pages behind an entire manifest.
        # Preserve rotation for recent continuations and the cross-PR turn.
        accelerated = review_limits.verify_fast() and lane == "current"
        resume = (
            "CASE WHEN c.status='running' THEN -1 WHEN c.attempt=1 OR "
            "(c.attempt>1 AND c.available_at<=?) THEN 0 ELSE 1 END,"
            if accelerated
            else "CASE WHEN c.attempt>0 THEN 0 ELSE 1 END,"
        )
        # GitHub may change the current pair between choosing a turn and a row.
        # Recheck both the revision and the active lease before assigning it.
        cur.execute(
            self.sql(
                f"SELECT {_FINDING_COLUMNS} "
                "FROM ai_finding_candidates c JOIN ai_finding_groups g ON g.manifest_id=c.manifest_id "
                "WHERE g.repository=? AND g.pr_number=? AND g.finished_count<g.candidate_count AND "
                + _FINDING_DUE
                + " AND "
                + _NOT_CANCELLED
                + scope_filter
                + first_candidate
                + " ORDER BY CASE WHEN g.head_sha=? AND (g.base_sha=? OR ?='') THEN ? ELSE 0 END,"
                "COALESCE(NULLIF(g.last_claimed_at,0),g.created_at),g.created_at,g.manifest_id,"
                + priority
                + resume
                + "c.available_at,c.position "
                "LIMIT 1" + self._finding_lock(" OF c SKIP LOCKED")
            ),
            (
                repository,
                number,
                now,
                now,
                *active_lease,
                head,
                base,
                base,
                current_rank,
                *((now - 90,) if accelerated else ()),
            ),
        )
        row = cur.fetchone()
        if row is not None:
            self._record_finding_turn(cur, repository, number, next_turn)
        return row

    def claim_finding_verification(
        self, *, lease_seconds: float = 120, lane: str = "any", group_related: bool = False
    ) -> dict | None:
        duration = _seconds(lease_seconds, positive=True)
        if lane == "history" and review_limits.latest_only():
            return None
        with self.transaction(write=True) as cur:
            if self.db._backend != "sqlite":
                # Serialize only the choice and recording of a turn across replicas.
                # SQLite already holds BEGIN IMMEDIATE. Verification runs outside this transaction.
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended('finding-verification-turn',0))"
                )
            now = time.time()
            row = self._claim_finding_turn(cur, now, lane=lane)
            if row is None:
                return None
            claim = self._lease_candidate(cur, row, now, duration)
            # Scaled regular lanes can share a first pass under load. Keep
            # the dedicated admission lane limited to one candidate per PR.
            if (
                group_related
                and review_limits.verify_fast()
                and lane in {"current", "new_current"}
                and claim["attempt"] == 1
                and (
                    lane == "current"
                    if review_limits.dynamic_scaling()
                    else not self._other_waiting(cur, claim["manifest_id"], now)
                )
            ):
                from mira.core.finding_batch import pairing_key

                group = pairing_key(claim["candidate"])
                if group:
                    # The manifest fixes the PR, revision, policy and installation.
                    # Only unstarted work can share this turn. Retry independently.
                    cur.execute(
                        self.sql(
                            "SELECT candidate_key,candidate_data,available_at FROM ai_finding_candidates "
                            "WHERE manifest_id=? AND status='queued' AND attempt=0 AND available_at<=? "
                            "ORDER BY position LIMIT 32" + self._finding_lock(" SKIP LOCKED")
                        ),
                        (claim["manifest_id"], now),
                    )
                    for key, candidate, available in cur.fetchall():
                        if pairing_key(json.loads(candidate)) == group:
                            peer = (*row[:3], key, candidate, 0, "queued", available, 0)
                            claim["companion"] = self._lease_candidate(cur, peer, now, duration)
                            break
            return claim

    def _lease_candidate(self, cur: Any, row: tuple, now: float, duration: float) -> dict:
        manifest_id, job_id, context, key, candidate, attempt, status, available, lease_until = row
        if status == "running":
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_attempts SET outcome='lease_expired',finished_at=? "
                    "WHERE manifest_id=? AND candidate_key=? AND attempt=?"
                ),
                (min(lease_until, now), manifest_id, key, attempt),
            )
        token = uuid4().hex
        attempt += 1
        interruptions = 0
        since = now
        spent = 0.0
        leased = 0.0
        dynamic = review_limits.verify_fast() and review_limits.dynamic_scaling()
        checkpoint_pages = 0
        recovery_used = False
        turn = 1
        if attempt > 1:
            cur.execute(
                self.sql(
                    "SELECT outcome,started_at,finished_at,metrics FROM ai_finding_attempts WHERE manifest_id=? AND candidate_key=? "
                ),
                (manifest_id, key),
            )
            for outcome, started, finished, raw in cur.fetchall():
                interruptions += int(outcome in ("superseded", "yielded", "lease_expired"))
                # Grandfather work from previous policies. An expired lease
                # still counts even if the worker died before recording costs.
                metrics = json.loads(raw)
                if "progressive_since" not in metrics:
                    continue
                if dynamic:
                    checkpoint_pages += metrics.get("saved_pages", 0)
                    recovery_used |= bool(metrics.get("recovery_scheduled") or outcome == "retry")
                if dynamic or outcome != "superseded":
                    elapsed = max(0, (finished or now) - started)
                    if dynamic:
                        # Actual ownership only. A release returns capacity to the pool.
                        # Count time until lease expiry on crashes, never time parked.
                        leased += elapsed
                        # A grouped run bills half the tokens to each candidate, but both
                        # experienced the entire wait. Older receipts only have billed wait.
                        wait = metrics.get("session_elapsed_ms", metrics.get("session_wait_ms", 0))
                        elapsed = max(0, elapsed - max(0, wait) / 1000)
                    spent += elapsed
                    since = min(since, started)
                    # Interrupted work consumed time but did not finish a turn.
                    turn += int(outcome != "superseded")
        budget = (
            {
                "progressive_since": since,
                "progressive_turn": turn,
                "progressive_spent_ms": round(spent * 1000),
                "turn_started_at": now,
                **(
                    {
                        "checkpoint_pages": checkpoint_pages,
                        "recovery_used": recovery_used,
                        "progressive_leased_ms": round(leased * 1000),
                        "progressive_queue_ms": round(max(0.0, now - since - leased) * 1000),
                    }
                    if dynamic
                    else {}
                ),
            }
            if review_limits.verify_fast()
            else {}
        )
        cur.execute(
            self.sql(
                "UPDATE ai_finding_candidates SET status='running',attempt=?,claim_token=?,lease_until=?,"
                "started_at=?,finished_at=NULL,error='' WHERE manifest_id=? AND candidate_key=?"
            ),
            (attempt, token, now + duration, now, manifest_id, key),
        )
        cur.execute(
            self.sql(
                "INSERT INTO ai_finding_attempts(manifest_id,candidate_key,attempt,started_at,outcome,metrics) "
                "VALUES(?,?,?,?,'running',?)"
            ),
            (manifest_id, key, attempt, now, json.dumps(budget)),
        )
        cur.execute(
            self.sql(
                "UPDATE ai_finding_groups SET last_claimed_at=?,generation=generation+1 WHERE manifest_id=?"
            ),
            (now, manifest_id),
        )
        return {
            "manifest_id": manifest_id,
            "job_id": job_id,
            "context": json.loads(context),
            "candidate_key": key,
            "candidate": json.loads(candidate),
            "attempt": attempt,
            "interruptions": interruptions,
            **budget,
            "queue_wait_ms": max(
                0, round(1000 * (now - (lease_until if status == "running" else available)))
            ),
            "claim_token": token,
        }

    def renew_finding_claim(
        self, manifest_id: str, candidate_key: str, claim_token: str, *, lease_seconds: float
    ) -> bool:
        duration = _seconds(lease_seconds, positive=True)
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_candidates SET lease_until=? WHERE manifest_id=? AND candidate_key=? "
                    "AND status='running' AND claim_token=? AND lease_until>?" + _candidate_active()
                ),
                (now + duration, manifest_id, candidate_key, claim_token, now),
            )
            return bool(cur.rowcount)

    def finish_finding_verification(
        self, manifest_id: str, candidate_key: str, claim_token: str, verdict: dict
    ) -> bool:
        status = _DISPOSITIONS.get(verdict.get("status") or verdict.get("disposition") or "")
        if not status:
            raise ValueError("A terminal finding verdict is required")
        return self._settle_finding(
            manifest_id,
            candidate_key,
            claim_token,
            status,
            verdict=verdict,
            metrics=verdict.get("metrics"),
        )

    def retry_finding_verification(
        self,
        manifest_id: str,
        candidate_key: str,
        claim_token: str,
        reason: str,
        *,
        delay: float,
        metrics: dict | None = None,
    ) -> bool:
        return self._settle_finding(
            manifest_id,
            candidate_key,
            claim_token,
            "queued",
            error=reason[:500],
            delay=_seconds(delay),
            metrics=metrics,
        )

    def yield_finding_verification(self, manifest_id, candidate_key, claim_token, *, metrics):
        return self._settle_finding(
            manifest_id, candidate_key, claim_token, "queued", metrics=metrics, yielded=True
        )

    def release_superseded_finding(
        self, manifest_id: str, candidate_key: str, claim_token: str, *, metrics: dict
    ) -> bool:
        """Keep the candidate resumable without charging a verifier failure."""
        return self._settle_finding(
            manifest_id, candidate_key, claim_token, "queued", metrics=metrics, superseded=True
        )

    def _settle_finding(
        self,
        manifest_id: str,
        key: str,
        token: str,
        status: str,
        *,
        verdict: dict | None = None,
        error: str = "",
        delay: float = 0,
        metrics: dict | None = None,
        superseded: bool = False,
        yielded: bool = False,
    ) -> bool:
        done = verdict is not None
        # Releasing ownership is safe on an archived pair. The token still
        # fences a replacement worker if a force push already restored it.
        active = "" if superseded else _candidate_active()
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_candidates SET status=?,verdict=?,error=?,available_at=?,lease_until=0,"
                    "claim_token='',finished_at=? WHERE manifest_id=? AND candidate_key=? AND claim_token=? "
                    "AND status='running' AND lease_until>?" + active
                ),
                (
                    status,
                    json.dumps(verdict) if done else None,
                    error,
                    now + delay,
                    now if done else None,
                    manifest_id,
                    key,
                    token,
                    now,
                ),
            )
            if not cur.rowcount:
                return False
            metrics = metrics or {}
            trace_id = (verdict or {}).get("trace_id") or metrics.get("trace_id") or ""
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_attempts SET outcome=?,finished_at=?,error=?,trace_id=?,metrics=? "
                    "WHERE manifest_id=? AND candidate_key=? AND outcome='running'"
                ),
                (
                    "superseded"
                    if superseded
                    else "yielded"
                    if yielded
                    else status
                    if done
                    else "retry",
                    now,
                    error,
                    trace_id,
                    json.dumps(metrics),
                    manifest_id,
                    key,
                ),
            )
            # Incrementing the group row atomically keeps parallel status changes visible.
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_groups SET finished_count=finished_count+?,generation=generation+1 "
                    "WHERE manifest_id=?"
                ),
                (int(done), manifest_id),
            )
            if status in {"confirmed", "inconclusive"}:
                self._enqueue_finding_threads(cur, manifest_id, key)
            return True

    def _finding_detail(self, cur: Any, manifest_id: str) -> dict | None:
        group_keys = (
            "job_id",
            "repository",
            "pr_number",
            "base_sha",
            "head_sha",
            "context",
            "comment_id",
            "check_run_id",
            "generation",
            "published_generation",
            "publication_error",
            "created_at",
            "superseded_by",
            "target_recovery_error",
            "check_cancelled",
        )
        cur.execute(
            self.sql(
                "SELECT job_id,repository,pr_number,base_sha,head_sha,context_data,comment_id,check_run_id,"
                "generation,published_generation,publication_error,created_at,superseded_by,target_recovery_error,"
                "EXISTS (SELECT 1 FROM ai_finding_deferred_checks d WHERE d.repository=g.repository "
                "AND d.check_run_id=g.check_run_id AND d.cancelled=1) FROM ai_finding_groups g WHERE manifest_id=?"
                + (" FOR SHARE OF g" if self.db._backend != "sqlite" else "")
            ),
            (manifest_id,),
        )
        group = cur.fetchone()
        if group is None:
            return None
        detail = dict(zip(group_keys, group, strict=True), manifest_id=manifest_id)
        detail["context"] = json.loads(detail["context"])
        cur.execute(
            self.sql(
                "SELECT candidate_key,attempt,started_at,finished_at,outcome,error,trace_id,metrics "
                "FROM ai_finding_attempts WHERE manifest_id=? ORDER BY candidate_key,attempt"
            ),
            (manifest_id,),
        )
        histories: dict[str, list] = {}
        for key, attempt, start, end, outcome, error, trace, metrics in cur.fetchall():
            histories.setdefault(key, []).append(
                {
                    "attempt": attempt,
                    "started_at": start,
                    "finished_at": end,
                    "outcome": outcome,
                    "error": error,
                    "trace_id": trace,
                    "metrics": json.loads(metrics),
                }
            )
        cur.execute(
            self.sql(
                "SELECT candidate_key,status,attempt,candidate_data,verdict,error,started_at,finished_at,available_at,lease_until "
                "FROM ai_finding_candidates WHERE manifest_id=? ORDER BY position"
            ),
            (manifest_id,),
        )
        counts = dict.fromkeys(_STATES, 0)
        items = []
        for (
            key,
            status,
            attempt,
            candidate,
            verdict,
            error,
            start,
            end,
            due,
            lease,
        ) in cur.fetchall():
            counts[status] += 1
            items.append(
                {
                    "candidate_key": key,
                    "status": status,
                    "attempt": attempt,
                    "candidate": json.loads(candidate),
                    "verdict": json.loads(verdict) if verdict is not None else None,
                    "error": error,
                    "started_at": start,
                    "finished_at": end,
                    "next_attempt_at": due if status == "queued" else None,
                    "lease_until": lease if status == "running" else None,
                    "history": histories.get(key, []),
                }
            )
        detail.update(items=items, counts=counts)
        return detail

    def finding_verification_detail(self, manifest_id: str) -> dict | None:
        with self.transaction() as cur:
            if self.db._backend == "sqlite" and not cur.connection.in_transaction:
                cur.execute(
                    "BEGIN"
                )  # Keep group, items and their attempt history in one read snapshot.
            return self._finding_detail(cur, manifest_id)

    def finding_verification_summaries(self, manifest_ids: list[str]) -> dict[str, dict]:
        if not manifest_ids:
            return {}
        placeholders = ",".join("?" for _ in manifest_ids)
        block = (
            "COALESCE(json_extract(c.verdict,'$.technical_block'),json_extract(c.verdict,'$.metrics.budget_stop'))"
            if self.db._backend == "sqlite"
            else "COALESCE(CAST(c.verdict AS jsonb)->>'technical_block',CAST(c.verdict AS jsonb)->'metrics'->>'budget_stop')"
        )
        rows = self.rows(
            "SELECT g.manifest_id,g.generation,g.published_generation,g.publication_error,c.status,COUNT(c.candidate_key),"
            "SUM(CASE WHEN c.status='queued' AND c.attempt>0 AND c.error<>'' THEN 1 ELSE 0 END),"
            f"COUNT(CASE WHEN c.status='inconclusive' THEN {block} END) "
            "FROM ai_finding_groups g LEFT JOIN ai_finding_candidates c ON c.manifest_id=g.manifest_id "
            f"WHERE g.manifest_id IN ({placeholders}) GROUP BY g.manifest_id,g.generation,g.published_generation,g.publication_error,c.status",
            tuple(manifest_ids),
        )
        result: dict[str, dict] = {}
        for manifest_id, generation, published, error, status, count, retries, blocked in rows:
            summary = result.setdefault(
                manifest_id,
                {
                    "generation": generation,
                    "published_generation": published,
                    "counts": dict.fromkeys(_STATES, 0),
                    "publication_error": "Publication retry scheduled" if error else "",
                    "retrying": 0,
                    "technical_blocks": 0,
                },
            )
            if status:
                summary["counts"][status] = count
                summary["retrying"] += retries
                summary["technical_blocks"] += blocked
        return result

    def pending_finding_publications(self, limit: int = 10) -> list[dict]:
        """Reserve a generation until publication is acknowledged or the sender restarts."""
        if limit <= 0:
            return []
        with self.transaction(write=True) as cur:
            now = time.time()
            cur.execute(
                self.sql(
                    "SELECT manifest_id,generation FROM ai_finding_groups g WHERE attached=1 AND "
                    + _active_group()
                    + " "
                    "AND published_generation<generation AND publication_due<=? AND publication_lease_until<=? "
                    "AND (published_generation=0 OR (last_claimed_at>0 AND published_started=0) "
                    "OR (finished_count>0 AND published_finished=0) OR finished_count=candidate_count OR last_published_at<=?) "
                    "ORDER BY publication_due,last_published_at,created_at,manifest_id LIMIT ?"
                    + self._finding_lock(" SKIP LOCKED")
                ),
                (now, now, now - _PUBLICATION_INTERVAL, limit),
            )
            publications = []
            for manifest_id, generation in cur.fetchall():
                cur.execute(
                    self.sql(
                        "UPDATE ai_finding_groups SET publishing_generation=?,publishing_finished=finished_count,"
                        "publishing_started=CASE WHEN last_claimed_at>0 THEN 1 ELSE 0 END,publication_lease_until=? WHERE manifest_id=?"
                    ),
                    (generation, now + _PUBLICATION_LEASE, manifest_id),
                )
                if detail := self._finding_detail(cur, manifest_id):
                    publications.append(detail)
            return publications

    def mark_finding_publication(
        self, manifest_id: str, generation: int, *, error: str = "", delay: float = 0
    ) -> bool:
        delay = _seconds(delay)
        with self.transaction(write=True) as cur:
            now = time.time()
            params: tuple
            if error:
                update = "publication_due=?,publication_error=?"
                params = (now + delay, error[:500])
            else:
                update = (
                    "published_generation=publishing_generation,last_published_at=?,publication_due=0,publication_error='',"
                    "published_finished=publishing_finished,published_started=publishing_started"
                )
                params = (now,)
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_groups SET "
                    + update
                    + ",publishing_generation=0,publication_lease_until=0 WHERE manifest_id=? "
                    "AND publishing_generation=? AND publication_lease_until>? AND published_generation<?"
                ),
                (*params, manifest_id, generation, now, generation),
            )
            return bool(cur.rowcount)

    def release_finding_publication(self, manifest_id: str, generation: int) -> bool:
        with self.transaction(write=True) as cur:
            cur.execute(
                self.sql(
                    "UPDATE ai_finding_groups SET publishing_generation=0,publication_lease_until=0 WHERE manifest_id=? "
                    "AND publishing_generation=? AND publication_lease_until>?"
                ),
                (manifest_id, generation, time.time()),
            )
            return bool(cur.rowcount)

    def is_finding_publication_current(self, manifest_id: str, generation: int) -> bool:
        return bool(
            self.rows(
                "SELECT 1 FROM ai_finding_groups g WHERE manifest_id=? AND attached=1 AND generation=? "
                "AND publishing_generation=? AND publication_lease_until>? AND " + _active_group(),
                (manifest_id, generation, generation, time.time()),
            )
        )

    def finding_predecessor_manifest_ids(self, manifest_id: str, *, comment_id: int) -> list[str]:
        # Only the binding transaction records this succession. A transferred legacy
        # comment crosses job IDs while retaining its repository, PR and pinned pair.
        rows = self.rows(
            "WITH RECURSIVE owners AS (SELECT manifest_id,repository,pr_number,base_sha,head_sha,comment_id,created_at "
            "FROM ai_finding_groups WHERE manifest_id=? AND comment_id=? AND attached=1 UNION "
            "SELECT p.manifest_id,p.repository,p.pr_number,p.base_sha,p.head_sha,p.comment_id,p.created_at "
            "FROM ai_finding_groups p JOIN owners n ON p.superseded_by=n.manifest_id "
            "AND p.repository=n.repository AND p.pr_number=n.pr_number AND p.base_sha=n.base_sha AND p.head_sha=n.head_sha "
            "AND p.comment_id=n.comment_id WHERE p.attached=0) "
            "SELECT manifest_id FROM owners WHERE manifest_id<>? ORDER BY created_at DESC,manifest_id DESC",
            (manifest_id, comment_id, manifest_id),
        )
        return [row[0] for row in rows]
