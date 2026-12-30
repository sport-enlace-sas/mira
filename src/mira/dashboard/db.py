"""Application database for auth (users, sessions).

Supports PostgreSQL via DATABASE_URL or SQLite for local development.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC
from typing import Any

from mira.core import review_limits
from mira.core.live_trial import SCHEMA as LIVE_TRIAL_SCHEMA
from mira.core.live_trial import Assignment

logger = logging.getLogger(__name__)

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    theme TEXT NOT NULL DEFAULT 'dark',
    created_at REAL NOT NULL DEFAULT 0,
    last_login_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS repos (
    -- Code-hosting platform ('github' / 'gitlab'). Part of the key so the same
    -- owner/repo can exist on more than one platform.
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    index_mode TEXT NOT NULL DEFAULT 'full',
    files_indexed INTEGER NOT NULL DEFAULT 0,
    file_count_estimate INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    installation_id INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    -- Distinct from updated_at: only set when a real indexing run finishes.
    -- Container restarts and reconciliation passes touch updated_at without
    -- last_indexed_at, so the dashboard's "Indexed N ago" reflects actual
    -- indexing, not housekeeping.
    last_indexed_at REAL NOT NULL DEFAULT 0,
    -- Team coding conventions extracted from CONTRIBUTING.md / AGENTS.md /
    -- etc. at indexing time; injected into review prompts so Mira flags
    -- team-specific violations (not just generic best-practices).
    conventions TEXT NOT NULL DEFAULT '',
    -- Repo visibility; keeps private repo names out of the blast-radius
    -- section of a public repo's review. NULL = not yet known (treated as
    -- private until a sync/PR/install event records the real value).
    private INTEGER,
    PRIMARY KEY (platform, owner, repo)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pending_uninstalls (
    installation_id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    created_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS global_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pr_review_progress (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    total_paths TEXT NOT NULL DEFAULT '[]',     -- JSON array of all paths in PR
    reviewed_paths TEXT NOT NULL DEFAULT '[]',  -- JSON array of paths reviewed so far
    skipped_paths TEXT NOT NULL DEFAULT '[]',   -- JSON array of paths intentionally skipped (low priority)
    chunk_index INTEGER NOT NULL DEFAULT 0,
    -- Head SHA of the most recent review on this PR. Round 2+ uses this
    -- as the base for an incremental diff so unchanged files aren't
    -- re-flagged after a new push.
    last_reviewed_sha TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, owner, repo, pr_number)
);

-- Durable native review queue. A newer SHA supersedes any pending/running
-- review for the same PR, so webhook retries and fast pushes cannot publish a
-- stale review after a container restart.
CREATE TABLE IF NOT EXISTS mira_review_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    pr_url TEXT NOT NULL,
    pr_title TEXT NOT NULL DEFAULT '',
    installation_id INTEGER NOT NULL DEFAULT 0,
    is_private INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    provider_used TEXT NOT NULL DEFAULT '',
    fallback_used INTEGER NOT NULL DEFAULT 0,
    models_attempted TEXT NOT NULL DEFAULT '',
    audit_duration_ms INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    ocr_status TEXT NOT NULL DEFAULT 'disabled',
    ocr_version TEXT NOT NULL DEFAULT '',
    ocr_duration_ms INTEGER NOT NULL DEFAULT 0,
    ocr_error TEXT NOT NULL DEFAULT '',
    -- A transient error is deliberately not re-claimed immediately. This
    -- keeps an unavailable provider from turning one webhook into a hot loop.
    next_attempt_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    UNIQUE (platform, owner, repo, pr_number, head_sha)
);
-- The claim index is created by the migration after adding newer queue
-- columns.  Keeping it out of this initial schema keeps upgrades from an
-- older table valid on PostgreSQL.

-- ── Contributor analytics ──
-- People who contribute to indexed repos, keyed provider-agnostically so a
-- future non-GitHub provider slots in without a schema change.
CREATE TABLE IF NOT EXISTS contributors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL DEFAULT 'github',
    external_login TEXT NOT NULL,
    -- Stable numeric id from the provider (GitHub user id). Survives a login
    -- rename, so a later migration can merge two logins that share an id.
    external_id INTEGER NOT NULL DEFAULT 0,
    display_name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    is_bot INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    UNIQUE (provider, external_login)
);

-- One row per atomic contribution event (PR opened/merged, commit, review).
-- The UNIQUE key makes both backfill and live webhooks idempotent: a re-run
-- or an overlapping webhook updates the row instead of double-counting.
CREATE TABLE IF NOT EXISTS contributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,            -- 'pr_opened' | 'pr_merged' | 'commit' | 'review'
    external_key TEXT NOT NULL,    -- 'pr:123' | 'prm:123' | 'commit:<sha>' | 'review:<id>'
    pr_number INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    additions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    changed_files INTEGER NOT NULL DEFAULT 0,
    merged INTEGER NOT NULL DEFAULT 0,
    -- Epoch of when the event actually happened (authored/merged/committed),
    -- NOT ingest time — the heatmap buckets on this.
    event_at REAL NOT NULL DEFAULT 0,
    event_day TEXT NOT NULL DEFAULT '',  -- 'YYYY-MM-DD' UTC, denormalized from event_at
    created_at REAL NOT NULL DEFAULT 0,
    UNIQUE (owner, repo, kind, external_key)
);
CREATE INDEX IF NOT EXISTS idx_contrib_contributor ON contributions(contributor_id, event_at);
CREATE INDEX IF NOT EXISTS idx_contrib_repo ON contributions(owner, repo, event_at);

-- Pre-aggregated per-contributor/day rollup so the 365-day heatmap is one
-- indexed range scan rather than a GROUP BY over every commit row. Maintained
-- incrementally — only bumped when a contributions row is genuinely inserted.
CREATE TABLE IF NOT EXISTS contribution_days (
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    day TEXT NOT NULL,            -- 'YYYY-MM-DD' UTC
    commits INTEGER NOT NULL DEFAULT 0,
    prs_opened INTEGER NOT NULL DEFAULT 0,
    prs_merged INTEGER NOT NULL DEFAULT 0,
    reviews INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (contributor_id, day)
);

-- ── Review insights ──
-- One row per PR, tracking its review lifecycle for stale/throughput insights.
CREATE TABLE IF NOT EXISTS pull_requests (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',   -- open | closed | merged
    draft INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,   -- last activity; drives "stale"
    first_review_at REAL NOT NULL DEFAULT 0,  -- 0 = not yet reviewed
    merged_at REAL NOT NULL DEFAULT 0,
    closed_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, number)
);
CREATE INDEX IF NOT EXISTS idx_pr_state ON pull_requests(state);

-- One row per (PR, reviewer): when they were asked, when they first responded,
-- and their latest review state. Powers reviewer responsiveness + waiting-on.
CREATE TABLE IF NOT EXISTS pr_reviewers (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    requested_at REAL NOT NULL DEFAULT 0,   -- 0 = not formally requested
    responded_at REAL NOT NULL DEFAULT 0,   -- 0 = hasn't reviewed yet
    state TEXT NOT NULL DEFAULT '',          -- approved | changes_requested | commented
    -- 1 = "rubber-stamp": an approval with no substantive body or inline comments
    bare_approval INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, pr_number, reviewer)
);
"""

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin BOOLEAN NOT NULL DEFAULT FALSE,
    theme TEXT NOT NULL DEFAULT 'dark',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    last_login_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS repos (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    index_mode TEXT NOT NULL DEFAULT 'full',
    files_indexed INTEGER NOT NULL DEFAULT 0,
    file_count_estimate INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    installation_id INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    -- Distinct from updated_at: only set when a real indexing run finishes.
    last_indexed_at TIMESTAMPTZ,
    -- Team coding conventions extracted at indexing time.
    conventions TEXT NOT NULL DEFAULT '',
    -- Repo visibility; keeps private repo names out of a public review.
    -- NULL = not yet known (treated as private until a sync records it).
    private BOOLEAN,
    PRIMARY KEY (platform, owner, repo)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pending_uninstalls (
    installation_id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS global_rules (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pr_review_progress (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    total_paths TEXT NOT NULL DEFAULT '[]',
    reviewed_paths TEXT NOT NULL DEFAULT '[]',
    skipped_paths TEXT NOT NULL DEFAULT '[]',
    chunk_index INTEGER NOT NULL DEFAULT 0,
    last_reviewed_sha TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (platform, owner, repo, pr_number)
);

CREATE TABLE IF NOT EXISTS mira_review_jobs (
    id BIGSERIAL PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    pr_url TEXT NOT NULL,
    pr_title TEXT NOT NULL DEFAULT '',
    installation_id INTEGER NOT NULL DEFAULT 0,
    is_private BOOLEAN NOT NULL DEFAULT TRUE,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    provider_used TEXT NOT NULL DEFAULT '',
    fallback_used BOOLEAN NOT NULL DEFAULT FALSE,
    models_attempted TEXT NOT NULL DEFAULT '',
    audit_duration_ms BIGINT NOT NULL DEFAULT 0,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    ocr_status TEXT NOT NULL DEFAULT 'disabled',
    ocr_version TEXT NOT NULL DEFAULT '',
    ocr_duration_ms INTEGER NOT NULL DEFAULT 0,
    ocr_error TEXT NOT NULL DEFAULT '',
    next_attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    UNIQUE (platform, owner, repo, pr_number, head_sha)
);
-- Created after additive queue-column migrations; see _init_postgres.

-- ── Contributor analytics ── (see SQLite schema above for column rationale)
CREATE TABLE IF NOT EXISTS contributors (
    id SERIAL PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'github',
    external_login TEXT NOT NULL,
    external_id BIGINT NOT NULL DEFAULT 0,
    display_name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    is_bot BOOLEAN NOT NULL DEFAULT FALSE,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    UNIQUE (provider, external_login)
);

CREATE TABLE IF NOT EXISTS contributions (
    id SERIAL PRIMARY KEY,
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,
    external_key TEXT NOT NULL,
    pr_number INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    additions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    changed_files INTEGER NOT NULL DEFAULT 0,
    merged BOOLEAN NOT NULL DEFAULT FALSE,
    event_at REAL NOT NULL DEFAULT 0,
    event_day TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    UNIQUE (owner, repo, kind, external_key)
);
CREATE INDEX IF NOT EXISTS idx_contrib_contributor ON contributions(contributor_id, event_at);
CREATE INDEX IF NOT EXISTS idx_contrib_repo ON contributions(owner, repo, event_at);

CREATE TABLE IF NOT EXISTS contribution_days (
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    commits INTEGER NOT NULL DEFAULT 0,
    prs_opened INTEGER NOT NULL DEFAULT 0,
    prs_merged INTEGER NOT NULL DEFAULT 0,
    reviews INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (contributor_id, day)
);

-- ── Review insights ── (see SQLite schema above for column rationale)
CREATE TABLE IF NOT EXISTS pull_requests (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    draft INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    first_review_at REAL NOT NULL DEFAULT 0,
    merged_at REAL NOT NULL DEFAULT 0,
    closed_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, number)
);
CREATE INDEX IF NOT EXISTS idx_pr_state ON pull_requests(state);

CREATE TABLE IF NOT EXISTS pr_reviewers (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    requested_at REAL NOT NULL DEFAULT 0,
    responded_at REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (owner, repo, pr_number, reviewer)
);
"""

SESSION_DURATION = 86400 * 7  # 7 days


@dataclass
class User:
    id: int
    username: str
    is_admin: bool = False
    theme: str = "dark"
    created_at: float = 0.0
    last_login_at: float = 0.0


@dataclass
class GlobalRule:
    """A global custom rule that applies to all repos in the org."""

    id: int
    title: str
    content: str
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class PRReviewProgress:
    """Tracks which files in a large PR have been reviewed across one or more
    review passes. Powers `@miracodeai review-rest` and (eventually) the
    auto-advance progressive flow."""

    owner: str
    repo: str
    pr_number: int
    total_paths: list[str]  # all paths in PR diff at last review
    reviewed_paths: list[str]  # paths reviewed so far
    skipped_paths: list[str]  # paths intentionally not reviewed (low priority)
    chunk_index: int = 0  # how many review passes have run for this PR
    updated_at: float = 0.0

    @property
    def is_complete(self) -> bool:
        return set(self.total_paths) == set(self.reviewed_paths) | set(self.skipped_paths)

    @property
    def remaining_paths(self) -> list[str]:
        done = set(self.reviewed_paths) | set(self.skipped_paths)
        return [p for p in self.total_paths if p not in done]


@dataclass
class RepoRecord:
    owner: str
    repo: str
    platform: str = "github"
    status: str = "pending"  # pending, indexing, ready, failed
    index_mode: str = "full"  # full, light, none
    files_indexed: int = 0
    file_count_estimate: int = 0
    error: str = ""
    installation_id: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    last_indexed_at: float = 0.0  # 0.0 means never
    conventions: str = ""
    private: bool | None = None  # None = visibility not yet known


@dataclass
class Contributor:
    """A person who contributes to indexed repos, keyed by (provider, login)."""

    id: int
    provider: str
    external_login: str
    external_id: int = 0
    display_name: str = ""
    avatar_url: str = ""
    is_bot: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class ContributionDay:
    """One day's contribution counts for a contributor (heatmap cell)."""

    day: str  # 'YYYY-MM-DD' UTC
    commits: int = 0
    prs_opened: int = 0
    prs_merged: int = 0
    reviews: int = 0
    total: int = 0


@dataclass
class ReviewJob:
    id: int
    platform: str
    owner: str
    repo: str
    pr_number: int
    head_sha: str
    pr_url: str
    pr_title: str
    installation_id: int
    is_private: bool
    attempts: int
    force_full_review: bool = False
    snapshot_data: str = ""
    historical: bool = False
    base_sha: str = ""
    publish_on_return: bool = False
    review_strategy: str = ""
    audit_generation: int = 0
    capacity_deferrals: int = 0
    blocked_coverage_stages: int = 0
    interrupted_attempt: int = 0

    @property
    def chargeable_attempts(self) -> int:
        """Attempts that count toward the review's technical retry budget."""
        return self.attempts - self.capacity_deferrals


@dataclass
class ReviewJobStatus:
    """Durable queue record exposed to the authenticated dashboard."""

    id: int
    platform: str
    owner: str
    repo: str
    pr_number: int
    head_sha: str
    pr_url: str
    pr_title: str
    status: str
    attempts: int
    error: str
    provider_used: str
    fallback_used: bool
    models_attempted: str
    audit_duration_ms: int
    input_tokens: int
    output_tokens: int
    ocr_status: str
    ocr_version: str
    ocr_duration_ms: int
    ocr_error: str
    next_attempt_at: float
    created_at: float
    updated_at: float
    base_sha: str = ""
    historical: bool = False
    review_strategy: str = ""


_REVIEW_OBSERVATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS mira_review_pr_observations (
    platform TEXT NOT NULL,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    eligible INTEGER NOT NULL,
    checked_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (platform, owner, repo, pr_number)
);
"""
_SQLITE_SCHEMA += review_limits.SCHEMA
_PG_SCHEMA += review_limits.SCHEMA
_SQLITE_SCHEMA += LIVE_TRIAL_SCHEMA
_PG_SCHEMA += LIVE_TRIAL_SCHEMA
_SQLITE_SCHEMA += _REVIEW_OBSERVATION_SCHEMA
_PG_SCHEMA += _REVIEW_OBSERVATION_SCHEMA
_REVIEW_VERSION_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_mira_review_version "
    "ON mira_review_jobs(platform, owner, repo, pr_number, head_sha, base_sha)"
)


_THREAD_FEEDBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS mira_thread_feedback_jobs (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number BIGINT NOT NULL,
    installation_id BIGINT NOT NULL,
    finding_comment_id BIGINT NOT NULL,
    reply_comment_id BIGINT NOT NULL,
    recovery_id BIGINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    next_attempt_at DOUBLE PRECISION NOT NULL,
    lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
    lease_token TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (owner, repo, reply_comment_id)
);
CREATE INDEX IF NOT EXISTS mira_thread_feedback_ready
    ON mira_thread_feedback_jobs (status, next_attempt_at, lease_until);
CREATE INDEX IF NOT EXISTS mira_thread_feedback_pr
    ON mira_thread_feedback_jobs (owner, repo, pr_number, installation_id, status);
CREATE TABLE IF NOT EXISTS mira_thread_feedback_turn (
    id INTEGER PRIMARY KEY, turn INTEGER NOT NULL
);
INSERT INTO mira_thread_feedback_turn (id, turn) VALUES (1, 0) ON CONFLICT (id) DO NOTHING;
"""
_SQLITE_SCHEMA += _THREAD_FEEDBACK_SCHEMA
_PG_SCHEMA += _THREAD_FEEDBACK_SCHEMA
_FEEDBACK_HINTS = (
    ("reply_group", "TEXT"),
    ("revision_group", "TEXT NOT NULL DEFAULT ''"),
    ("evidenced_dismissal", "INTEGER NOT NULL DEFAULT 0"),
    ("explicit_decision", "INTEGER"),
)

THREAD_FEEDBACK_MAX_ATTEMPTS = 4
# Managed Codex can wait up to 900s for the credential and then spend up
# to 900s generating. A lease must cover both, including GitHub setup.
THREAD_FEEDBACK_TIMEOUT_SECONDS = 1900


@dataclass(frozen=True)
class ThreadFeedbackJob:
    owner: str
    repo: str
    pr_number: int
    installation_id: int
    finding_comment_id: int
    reply_comment_id: int
    recovery_id: int
    attempts: int
    lease_token: str
    reply_group: str = ""


# Valid contribution kinds and the contribution_days column each one rolls up.
_CONTRIB_KIND_COLUMNS = {
    "commit": "commits",
    "pr_opened": "prs_opened",
    "pr_merged": "prs_merged",
    "review": "reviews",
}


def _epoch_to_day(event_at: float) -> str:
    """UTC 'YYYY-MM-DD' for an epoch timestamp — the heatmap bucket key."""
    from datetime import datetime

    return datetime.fromtimestamp(event_at, tz=UTC).strftime("%Y-%m-%d")


_PBKDF2_ITERATIONS = 600_000


def _hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256 with a per-user random salt: 'pbkdf2$iterations$salt$hash'."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _PBKDF2_ITERATIONS)
    return f"pbkdf2${_PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    if stored.startswith("pbkdf2$"):
        _, iterations, salt, expected = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
        return hmac.compare_digest(dk.hex(), expected)
    # Legacy static-salt SHA-256 (pre-0.7.1); upgraded on next successful login.
    legacy = hashlib.sha256(f"mira_salt_v1:{password}".encode()).hexdigest()
    return hmac.compare_digest(legacy, stored)


class AppDatabase:
    """Application database for users and sessions."""

    def __init__(self, url: str = "", admin_password: str = "") -> None:
        self._url = url
        self._admin_password = admin_password
        self._pg_conn = None
        self._pg_lock = threading.Lock()
        self._sqlite_conn: sqlite3.Connection | None = None
        self._review_version_keys_ready = False

        if url.startswith("postgresql://") or url.startswith("postgres://"):
            self._init_postgres(url)
        else:
            self._init_sqlite(url)

        self._ensure_default_admin()

    def _init_sqlite(self, url: str) -> None:
        self._backend = "sqlite"
        if url.startswith("sqlite:///"):
            db_path = url[len("sqlite:///") :]
        elif url:
            db_path = url
        else:
            index_dir = os.environ.get("MIRA_INDEX_DIR", "./data/indexes")
            db_path = os.path.join(index_dir, "_app.db")
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._sqlite_conn = sqlite3.connect(db_path, check_same_thread=False)
        self._sqlite_conn.execute("PRAGMA journal_mode=WAL")
        self._sqlite_conn.execute("PRAGMA foreign_keys=ON")
        self._sqlite_conn.executescript(_SQLITE_SCHEMA)
        self._migrate_trial_sqlite()
        with self._sqlite_conn:
            self._sqlite_conn.execute("BEGIN IMMEDIATE")
            hints = {
                r[1]
                for r in self._sqlite_conn.execute("PRAGMA table_info(mira_thread_feedback_jobs)")
            }
            for column, definition in _FEEDBACK_HINTS:
                if column not in hints:
                    self._sqlite_conn.execute(
                        f"ALTER TABLE mira_thread_feedback_jobs ADD COLUMN {column} {definition}"
                    )
        # Lightweight migrations for columns added after the original schema.
        # SQLite has no "IF NOT EXISTS" on ALTER, so we probe pragma_table_info.
        user_cols = {r[1] for r in self._sqlite_conn.execute("PRAGMA table_info(users)").fetchall()}
        if "last_login_at" not in user_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE users ADD COLUMN last_login_at REAL NOT NULL DEFAULT 0"
            )
        cols = {r[1] for r in self._sqlite_conn.execute("PRAGMA table_info(repos)").fetchall()}
        if "last_indexed_at" not in cols:
            self._sqlite_conn.execute(
                "ALTER TABLE repos ADD COLUMN last_indexed_at REAL NOT NULL DEFAULT 0"
            )
        if "conventions" not in cols:
            self._sqlite_conn.execute(
                "ALTER TABLE repos ADD COLUMN conventions TEXT NOT NULL DEFAULT ''"
            )
        if "private" not in cols:
            # Nullable, no default — existing rows become NULL ("unknown"),
            # which the blast-radius filter treats as private until a sync
            # records the real visibility.
            self._sqlite_conn.execute("ALTER TABLE repos ADD COLUMN private INTEGER")
        progress_cols = {
            r[1]
            for r in self._sqlite_conn.execute("PRAGMA table_info(pr_review_progress)").fetchall()
        }
        if "last_reviewed_sha" not in progress_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE pr_review_progress ADD COLUMN last_reviewed_sha TEXT NOT NULL DEFAULT ''"
            )
        # bare_approval (rubber-stamp flag) added to pr_reviewers post-launch.
        reviewer_cols = {
            r[1] for r in self._sqlite_conn.execute("PRAGMA table_info(pr_reviewers)").fetchall()
        }
        if reviewer_cols and "bare_approval" not in reviewer_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE pr_reviewers ADD COLUMN bare_approval INTEGER NOT NULL DEFAULT 0"
            )
        review_job_cols = {
            r[1]
            for r in self._sqlite_conn.execute("PRAGMA table_info(mira_review_jobs)").fetchall()
        }
        if "force_full_review" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN force_full_review INTEGER NOT NULL DEFAULT 0"
            )
        if "provider_used" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN provider_used TEXT NOT NULL DEFAULT ''"
            )
        if "fallback_used" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN fallback_used INTEGER NOT NULL DEFAULT 0"
            )
        if "models_attempted" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN models_attempted TEXT NOT NULL DEFAULT ''"
            )
        for name, definition in (
            ("base_sha", "TEXT NOT NULL DEFAULT ''"),
            ("snapshot_data", "TEXT NOT NULL DEFAULT ''"),
            ("review_strategy", "TEXT NOT NULL DEFAULT ''"),
            ("audit_generation", "INTEGER NOT NULL DEFAULT 0"),
            ("historical", "INTEGER NOT NULL DEFAULT 0"),
            ("publish_on_return", "INTEGER NOT NULL DEFAULT 0"),
            ("deferred_full_reaudit", "INTEGER NOT NULL DEFAULT 0"),
            ("capacity_deferrals", "INTEGER NOT NULL DEFAULT 0"),
            ("blocked_coverage_stages", "INTEGER NOT NULL DEFAULT 0"),
            ("version_time", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
        ):
            if name not in review_job_cols:
                self._sqlite_conn.execute(
                    f"ALTER TABLE mira_review_jobs ADD COLUMN {name} {definition}"
                )
        if "audit_duration_ms" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN audit_duration_ms INTEGER NOT NULL DEFAULT 0"
            )
        if "input_tokens" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0"
            )
        if "output_tokens" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0"
            )
        if "next_attempt_at" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN next_attempt_at REAL NOT NULL DEFAULT 0"
            )
        if "ocr_status" not in review_job_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN ocr_status TEXT NOT NULL DEFAULT 'disabled'"
            )
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN ocr_version TEXT NOT NULL DEFAULT ''"
            )
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN ocr_duration_ms INTEGER NOT NULL DEFAULT 0"
            )
            self._sqlite_conn.execute(
                "ALTER TABLE mira_review_jobs ADD COLUMN ocr_error TEXT NOT NULL DEFAULT ''"
            )
        # The original claim index did not include the retry due time. Rebuild
        # it even on existing databases so delayed jobs stay out of the hot
        # pending scan.
        self._sqlite_conn.execute("DROP INDEX IF EXISTS idx_mira_review_jobs_claim")
        self._sqlite_conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mira_review_jobs_claim "
            "ON mira_review_jobs(status, next_attempt_at, created_at)"
        )
        self._sqlite_conn.execute(_REVIEW_VERSION_INDEX_SQL)
        # Adding `platform` to the primary key requires a table rebuild (SQLite
        # can't alter a PK in place). Rename the old table, recreate it from the
        # current schema, and copy rows in as 'github'.
        repos_needs_platform = "platform" not in cols
        progress_needs_platform = "platform" not in progress_cols
        if repos_needs_platform:
            self._sqlite_conn.execute("ALTER TABLE repos RENAME TO repos_old")
        if progress_needs_platform:
            self._sqlite_conn.execute(
                "ALTER TABLE pr_review_progress RENAME TO pr_review_progress_old"
            )
        if repos_needs_platform or progress_needs_platform:
            self._sqlite_conn.executescript(_SQLITE_SCHEMA)  # recreates the renamed tables
        if repos_needs_platform:
            self._sqlite_conn.execute(
                "INSERT INTO repos (platform, owner, repo, status, index_mode, files_indexed, "
                "file_count_estimate, error, installation_id, created_at, updated_at, "
                "last_indexed_at, conventions, private) "
                "SELECT 'github', owner, repo, status, index_mode, files_indexed, "
                "file_count_estimate, error, installation_id, created_at, updated_at, "
                "last_indexed_at, conventions, private FROM repos_old"
            )
            self._sqlite_conn.execute("DROP TABLE repos_old")
        if progress_needs_platform:
            self._sqlite_conn.execute(
                "INSERT INTO pr_review_progress (platform, owner, repo, pr_number, total_paths, "
                "reviewed_paths, skipped_paths, chunk_index, last_reviewed_sha, updated_at) "
                "SELECT 'github', owner, repo, pr_number, total_paths, reviewed_paths, "
                "skipped_paths, chunk_index, last_reviewed_sha, updated_at FROM pr_review_progress_old"
            )
            self._sqlite_conn.execute("DROP TABLE pr_review_progress_old")
        self._sqlite_conn.commit()
        logger.info("App database: SQLite at %s", db_path)

    def _migrate_trial_sqlite(self) -> None:
        conn = self._sqlite_conn
        assert conn is not None
        # SQLite cannot widen a CHECK in place. Rebuild only the two assignment
        # tables atomically, preserving job identities and the original window.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if "candidate" not in {
                r[1] for r in conn.execute("PRAGMA table_info(mira_live_trials)")
            }:
                conn.execute(
                    "ALTER TABLE mira_live_trials ADD COLUMN candidate TEXT NOT NULL DEFAULT 'v2'"
                )
            for table in ("mira_live_trial_prs", "mira_live_trial_jobs"):
                ddl = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name=?", (table,)
                ).fetchone()[0]
                if "'v3'" in ddl:
                    continue
                conn.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
                definition = next(
                    sql for sql in LIVE_TRIAL_SCHEMA.split(";") if f"EXISTS {table} (" in sql
                )
                conn.execute(definition)
                conn.execute(f"INSERT INTO {table} SELECT * FROM {table}_legacy")
                conn.execute(f"DROP TABLE {table}_legacy")
            conn.execute(next(sql for sql in LIVE_TRIAL_SCHEMA.split(";") if "CREATE INDEX" in sql))

    def _init_postgres(self, url: str) -> None:
        self._backend = "postgres"
        try:
            from mira.db.postgres import connect

            conn = connect(url)
            self._pg_conn = conn
            with conn.cursor() as cur:
                cur.execute(_PG_SCHEMA)
                for column, definition in _FEEDBACK_HINTS:
                    cur.execute(
                        f"ALTER TABLE mira_thread_feedback_jobs ADD COLUMN IF NOT EXISTS {column} {definition}"
                    )
                cur.execute(
                    "ALTER TABLE mira_live_trials ADD COLUMN IF NOT EXISTS candidate TEXT NOT NULL DEFAULT 'v2'"
                )
                for table in ("mira_live_trial_prs", "mira_live_trial_jobs"):
                    check = table + "_arm_check"
                    cur.execute(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=%s::regclass AND conname=%s",
                        (table, check),
                    )
                    row = cur.fetchone()
                    if row and "'v3'" not in row[0]:
                        cur.execute(
                            f"ALTER TABLE {table} DROP CONSTRAINT {check}, ADD CONSTRAINT {check} CHECK (arm IN ('v1','v2','v3'))"
                        )
                # Lightweight migration for columns added after launch.
                cur.execute(
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                    "last_login_at DOUBLE PRECISION NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE repos ADD COLUMN IF NOT EXISTS last_indexed_at TIMESTAMPTZ"
                )
                cur.execute(
                    "ALTER TABLE repos ADD COLUMN IF NOT EXISTS conventions TEXT NOT NULL DEFAULT ''"
                )
                cur.execute("ALTER TABLE repos ADD COLUMN IF NOT EXISTS private BOOLEAN")
                cur.execute(
                    "ALTER TABLE pr_review_progress ADD COLUMN IF NOT EXISTS "
                    "last_reviewed_sha TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE pr_reviewers ADD COLUMN IF NOT EXISTS "
                    "bare_approval INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "force_full_review BOOLEAN NOT NULL DEFAULT FALSE"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "provider_used TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "fallback_used BOOLEAN NOT NULL DEFAULT FALSE"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "models_attempted TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS snapshot_data TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS review_strategy TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS audit_generation INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS base_sha TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS historical INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS publish_on_return INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS deferred_full_reaudit INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS capacity_deferrals INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS blocked_coverage_stages INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS version_time DOUBLE PRECISION NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "audit_duration_ms BIGINT NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "input_tokens BIGINT NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "output_tokens BIGINT NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS "
                    "next_attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS ocr_status TEXT NOT NULL DEFAULT 'disabled'"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS ocr_version TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS ocr_duration_ms INTEGER NOT NULL DEFAULT 0"
                )
                cur.execute(
                    "ALTER TABLE mira_review_jobs ADD COLUMN IF NOT EXISTS ocr_error TEXT NOT NULL DEFAULT ''"
                )
                cur.execute("DROP INDEX IF EXISTS idx_mira_review_jobs_claim")
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_mira_review_jobs_claim "
                    "ON mira_review_jobs(status, next_attempt_at, created_at)"
                )
                cur.execute(_REVIEW_VERSION_INDEX_SQL)
                # Add `platform` to the key on existing DBs. Postgres can swap
                # the PK in place; guard so it only rebuilds when needed.
                cur.execute(
                    "ALTER TABLE repos ADD COLUMN IF NOT EXISTS "
                    "platform TEXT NOT NULL DEFAULT 'github'"
                )
                cur.execute(
                    "ALTER TABLE pr_review_progress ADD COLUMN IF NOT EXISTS "
                    "platform TEXT NOT NULL DEFAULT 'github'"
                )
                cur.execute(
                    "DO $$ BEGIN "
                    "IF NOT EXISTS (SELECT 1 FROM information_schema.key_column_usage "
                    "WHERE table_name='repos' AND column_name='platform' "
                    "AND constraint_name='repos_pkey') THEN "
                    "ALTER TABLE repos DROP CONSTRAINT IF EXISTS repos_pkey; "
                    "ALTER TABLE repos ADD CONSTRAINT repos_pkey PRIMARY KEY (platform, owner, repo); "
                    "END IF; END $$;"
                )
                cur.execute(
                    "DO $$ BEGIN "
                    "IF NOT EXISTS (SELECT 1 FROM information_schema.key_column_usage "
                    "WHERE table_name='pr_review_progress' AND column_name='platform' "
                    "AND constraint_name='pr_review_progress_pkey') THEN "
                    "ALTER TABLE pr_review_progress DROP CONSTRAINT IF EXISTS pr_review_progress_pkey; "
                    "ALTER TABLE pr_review_progress ADD CONSTRAINT pr_review_progress_pkey "
                    "PRIMARY KEY (platform, owner, repo, pr_number); END IF; END $$;"
                )
            logger.info("App database: PostgreSQL")
        except Exception:
            if self._pg_conn is not None:
                with suppress(Exception):
                    self._pg_conn.close()
                self._pg_conn = None
            raise

    @contextmanager
    def _pg_cursor(self, *, retry_queries: bool = True) -> Iterator[Any]:
        """Open a usable cursor and, where allowed, retry a stale query once."""
        from psycopg import OperationalError

        from mira.db.postgres import ReconnectingCursor, connect, reconnect

        def refresh() -> Any:
            self._pg_conn = reconnect(self._url, self._pg_conn)
            return self._pg_conn

        # A request cannot close the shared socket while another one is using
        # it for an execute/fetch pair. No liveness query is needed here.
        with self._pg_lock:
            if self._pg_conn is None:
                self._pg_conn = connect(self._url)
            try:
                raw = self._pg_conn.cursor()
            except OperationalError:
                raw = refresh().cursor()
            if retry_queries:
                with ReconnectingCursor(raw, on_reconnect=refresh) as cur:
                    yield cur
            else:
                with raw as cur:
                    yield cur

    def _pg_commit(self) -> None:
        with self._pg_lock:
            if self._pg_conn is not None:
                self._pg_conn.commit()

    def _ensure_default_admin(self) -> None:
        """Create the initial admin user if none exists. Never uses a fixed default
        password: takes the configured one, or generates a random one and writes it
        to a 0600 file (never to logs, which may be shipped to long-lived stores)."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_admin = 1"
            ).fetchone()
            has_admin = row[0] > 0
        else:
            with self._pg_cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM users WHERE is_admin = TRUE")
                row = cur.fetchone()
                has_admin = bool(row and row[0])
        if has_admin:
            self._warn_if_default_password()
            return
        if self._admin_password:
            self.create_user("admin", self._admin_password, is_admin=True)
            logger.info("Created admin user (password from ADMIN_PASSWORD)")
        else:
            password = secrets.token_urlsafe(16)
            # Written before create_user: if the write fails, startup fails and
            # no admin exists, so the next start retries cleanly.
            secrets_dir = os.environ.get("MIRA_INDEX_DIR", "./data/indexes")
            os.makedirs(secrets_dir, exist_ok=True)
            path = os.path.join(secrets_dir, "initial_admin_password")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(password + "\n")
            self.create_user("admin", password, is_admin=True)
            logger.warning(
                "No ADMIN_PASSWORD set — created admin user with a generated password, "
                "written to %s (log in, change it, then delete the file)",
                path,
            )

    def _warn_if_default_password(self) -> None:
        """Flag deployments still carrying admin/admin (or the old .env.example value)."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT password_hash FROM users WHERE username = 'admin'"
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute("SELECT password_hash FROM users WHERE username = 'admin'")
                row = cur.fetchone()
        if row and any(_verify_password(p, row[0]) for p in ("admin", "changeme")):
            logger.warning(
                "The 'admin' user has a well-known default password — change it immediately"
            )

    def create_user(self, username: str, password: str, is_admin: bool = False) -> User:
        pw_hash = _hash_password(password)
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?, ?, ?, ?)",
                (username, pw_hash, int(is_admin), now),
            )
            self._sqlite_conn.commit()
            row_id = self._sqlite_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            return User(id=row_id, username=username, is_admin=is_admin, created_at=now)
        with self._pg_cursor() as cur:
            cur.execute(
                "INSERT INTO users (username, password_hash, is_admin) VALUES (%s, %s, %s) RETURNING id",
                (username, pw_hash, is_admin),
            )
            row = cur.fetchone()
            return User(id=row[0], username=username, is_admin=is_admin, created_at=now)

    def authenticate(self, username: str, password: str) -> User | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT id, username, is_admin, theme, created_at, password_hash "
                "FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            if not row or not _verify_password(password, row[5]):
                return None
            user = User(
                id=row[0],
                username=row[1],
                is_admin=bool(row[2]),
                theme=row[3],
                created_at=row[4],
            )
            stored = row[5]
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT id, username, is_admin, theme, password_hash "
                    "FROM users WHERE username = %s",
                    (username,),
                )
                row = cur.fetchone()
            if not row or not _verify_password(password, row[4]):
                return None
            user = User(id=row[0], username=row[1], is_admin=bool(row[2]), theme=row[3])
            stored = row[4]
        if not stored.startswith("pbkdf2$"):
            # Transparent upgrade of legacy SHA-256 hashes.
            self.update_password(user.id, password)
        return user

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        expires = now + SESSION_DURATION
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now, expires),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO sessions (token, user_id, expires_at) VALUES (%s, %s, to_timestamp(%s))",
                    (token, user_id, expires),
                )
        return token

    def validate_session(self, token: str) -> User | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT u.id, u.username, u.is_admin, u.theme, u.created_at FROM sessions s "
                "JOIN users u ON s.user_id = u.id "
                "WHERE s.token = ? AND s.expires_at > ?",
                (token, time.time()),
            ).fetchone()
            if row:
                return User(
                    id=row[0],
                    username=row[1],
                    is_admin=bool(row[2]),
                    theme=row[3],
                    created_at=row[4],
                )
            return None
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT u.id, u.username, u.is_admin, u.theme FROM sessions s "
                "JOIN users u ON s.user_id = u.id "
                "WHERE s.token = %s AND s.expires_at > NOW()",
                (token,),
            )
            row = cur.fetchone()
            if row:
                return User(id=row[0], username=row[1], is_admin=bool(row[2]), theme=row[3])
            return None

    def set_user_theme(self, user_id: int, theme: str) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute("UPDATE users SET theme = ? WHERE id = ?", (theme, user_id))
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("UPDATE users SET theme = %s WHERE id = %s", (theme, user_id))

    def update_password(self, user_id: int, new_password: str) -> None:
        """Set a user's password to a new value (already-verified by caller)."""
        pw_hash = _hash_password(new_password)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id)
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (pw_hash, user_id))
            # autocommit today, but this keeps the write safe if that changes.
            self._pg_commit()

    def record_login(self, user_id: int) -> None:
        """Stamp a user's last-login time (called on each successful login)."""
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?", (now, user_id)
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("UPDATE users SET last_login_at = %s WHERE id = %s", (now, user_id))
            # autocommit today, but this keeps the write safe if that changes.
            self._pg_commit()

    def list_users(self) -> list[User]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT id, username, is_admin, created_at, last_login_at FROM users ORDER BY id"
            ).fetchall()
            return [
                User(
                    id=r[0],
                    username=r[1],
                    is_admin=bool(r[2]),
                    created_at=r[3],
                    last_login_at=r[4],
                )
                for r in rows
            ]
        with self._pg_cursor() as cur:
            cur.execute("SELECT id, username, is_admin, last_login_at FROM users ORDER BY id")
            return [
                User(id=r[0], username=r[1], is_admin=bool(r[2]), last_login_at=r[3])
                for r in cur.fetchall()
            ]

    def delete_user(self, user_id: int) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s", (user_id,))

    def delete_session(self, token: str) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE token = %s", (token,))

    # ── Repos ──

    def register_repo(
        self, owner: str, repo: str, installation_id: int = 0, platform: str = "github"
    ) -> RepoRecord:
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO repos (platform, owner, repo, installation_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(platform, owner, repo) DO UPDATE SET "
                "installation_id=excluded.installation_id, updated_at=excluded.updated_at",
                (platform, owner, repo, installation_id, now, now),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO repos (platform, owner, repo, installation_id) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT(platform, owner, repo) DO UPDATE SET "
                    "installation_id=EXCLUDED.installation_id, updated_at=NOW()",
                    (platform, owner, repo, installation_id),
                )
        return RepoRecord(
            owner=owner,
            repo=repo,
            platform=platform,
            installation_id=installation_id,
            created_at=now,
            updated_at=now,
        )

    def set_repo_status(
        self,
        owner: str,
        repo: str,
        status: str,
        files_indexed: int = 0,
        error: str = "",
        bump_last_indexed: bool = False,
        platform: str = "github",
    ) -> None:
        """Update a repo's status row.

        ``bump_last_indexed=True`` is reserved for callers that just
        completed a real indexing run — it sets ``last_indexed_at=NOW()``,
        which the dashboard surfaces as "Indexed N ago". Status-only
        updates (reconciliation, in-progress flips, error states) leave
        that timestamp untouched so the UI doesn't lie.
        """
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            if bump_last_indexed:
                self._sqlite_conn.execute(
                    "UPDATE repos SET status=?, files_indexed=?, error=?, "
                    "updated_at=?, last_indexed_at=? WHERE platform=? AND owner=? AND repo=?",
                    (status, files_indexed, error, now, now, platform, owner, repo),
                )
            else:
                self._sqlite_conn.execute(
                    "UPDATE repos SET status=?, files_indexed=?, error=?, "
                    "updated_at=? WHERE platform=? AND owner=? AND repo=?",
                    (status, files_indexed, error, now, platform, owner, repo),
                )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                if bump_last_indexed:
                    cur.execute(
                        "UPDATE repos SET status=%s, files_indexed=%s, error=%s, "
                        "updated_at=NOW(), last_indexed_at=NOW() "
                        "WHERE platform=%s AND owner=%s AND repo=%s",
                        (status, files_indexed, error, platform, owner, repo),
                    )
                else:
                    cur.execute(
                        "UPDATE repos SET status=%s, files_indexed=%s, error=%s, "
                        "updated_at=NOW() WHERE platform=%s AND owner=%s AND repo=%s",
                        (status, files_indexed, error, platform, owner, repo),
                    )

    # ── Pending uninstalls ──

    def add_pending_uninstall(self, installation_id: int, owner: str) -> None:
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO pending_uninstalls (installation_id, owner, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(installation_id) DO NOTHING",
                (installation_id, owner, now),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO pending_uninstalls (installation_id, owner) VALUES (%s, %s) "
                    "ON CONFLICT(installation_id) DO NOTHING",
                    (installation_id, owner),
                )

    def list_pending_uninstalls(self) -> list[tuple[int, str]]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT installation_id, owner FROM pending_uninstalls"
            ).fetchall()
            return [(r[0], r[1]) for r in rows]
        with self._pg_cursor() as cur:
            cur.execute("SELECT installation_id, owner FROM pending_uninstalls")
            return [(r[0], r[1]) for r in cur.fetchall()]

    def remove_pending_uninstall(self, installation_id: int) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "DELETE FROM pending_uninstalls WHERE installation_id=?",
                (installation_id,),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "DELETE FROM pending_uninstalls WHERE installation_id=%s",
                    (installation_id,),
                )

    def delete_repos_by_installation(self, installation_id: int) -> int:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            cur = self._sqlite_conn.execute(
                "DELETE FROM repos WHERE installation_id=?",
                (installation_id,),
            )
            self._sqlite_conn.commit()
            return cur.rowcount
        with self._pg_cursor() as cur:
            cur.execute(
                "DELETE FROM repos WHERE installation_id=%s",
                (installation_id,),
            )
            return cur.rowcount

    def delete_repo(self, owner: str, repo: str, platform: str = "github") -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "DELETE FROM repos WHERE platform=? AND owner=? AND repo=?",
                (platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "DELETE FROM repos WHERE platform=%s AND owner=%s AND repo=%s",
                    (platform, owner, repo),
                )

    def set_repo_file_count(
        self, owner: str, repo: str, count: int, platform: str = "github"
    ) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET file_count_estimate=? WHERE platform=? AND owner=? AND repo=?",
                (count, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET file_count_estimate=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (count, platform, owner, repo),
                )

    def set_repo_index_mode(
        self, owner: str, repo: str, mode: str, platform: str = "github"
    ) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET index_mode=? WHERE platform=? AND owner=? AND repo=?",
                (mode, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET index_mode=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (mode, platform, owner, repo),
                )

    @staticmethod
    def _sqlite_row_to_repo(row) -> RepoRecord:
        """Map a SELECT row (sqlite backend) to a RepoRecord."""
        return RepoRecord(
            owner=row[0],
            repo=row[1],
            status=row[2],
            index_mode=row[3],
            files_indexed=row[4],
            file_count_estimate=row[5],
            error=row[6],
            installation_id=row[7],
            created_at=row[8],
            updated_at=row[9],
            last_indexed_at=row[10] or 0.0,
            conventions=row[11] or "",
            private=(None if row[12] is None else bool(row[12])),
            platform=row[13],
        )

    @staticmethod
    def _pg_row_to_repo(row) -> RepoRecord:
        """Map a SELECT row (postgres backend) to a RepoRecord.

        Postgres returns timestamptz as datetime; downstream code
        expects epoch float. Coerce here.
        """
        return RepoRecord(
            owner=row[0],
            repo=row[1],
            status=row[2],
            index_mode=row[3],
            files_indexed=row[4],
            file_count_estimate=row[5],
            error=row[6],
            installation_id=row[7],
            created_at=row[8].timestamp() if row[8] else 0.0,
            updated_at=row[9].timestamp() if row[9] else 0.0,
            last_indexed_at=row[10].timestamp() if row[10] else 0.0,
            conventions=row[11] or "",
            private=(None if row[12] is None else bool(row[12])),
            platform=row[13],
        )

    def list_repos(self) -> list[RepoRecord]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos ORDER BY owner, repo"
            ).fetchall()
            return [self._sqlite_row_to_repo(r) for r in rows]
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos ORDER BY owner, repo"
            )
            return [self._pg_row_to_repo(r) for r in cur.fetchall()]

    def get_repo(self, owner: str, repo: str, platform: str = "github") -> RepoRecord | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE platform=? AND owner=? AND repo=?",
                (platform, owner, repo),
            ).fetchone()
            if row:
                return self._sqlite_row_to_repo(row)
            return None
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE platform=%s AND owner=%s AND repo=%s",
                (platform, owner, repo),
            )
            row = cur.fetchone()
            if row:
                return self._pg_row_to_repo(row)
            return None

    def get_repo_any_platform(self, owner: str, repo: str) -> list[RepoRecord]:
        """Look up every repo matching (owner, repo) across all platforms.

        Returns one ``RepoRecord`` per platform that hosts the given
        owner/repo (typically 0 or 1 entries; at most one per platform).
        When more than one is returned the caller decides how to
        disambiguate — see ``_platform_pref`` callers in the dashboard
        routers, which prefer github → gitlab → forgejo.

        Single query replacing the former triple ``get_repo`` fallback
        (github → gitlab → forgejo). That pattern made 3 sequential SQLite
        calls on a threadpool worker, and the widened window collided with
        event-loop-thread access — producing ``InterfaceError`` on Forgejo
        repos (which always miss the github lookup and hit all three).
        """
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE owner=? AND repo=?",
                (owner, repo),
            ).fetchall()
            return [self._sqlite_row_to_repo(r) for r in rows]
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE owner=%s AND repo=%s",
                (owner, repo),
            )
            return [self._pg_row_to_repo(r) for r in cur.fetchall()]

    def set_repo_conventions(
        self, owner: str, repo: str, conventions: str, platform: str = "github"
    ) -> None:
        """Store the team-conventions string for a repo. Called by the
        indexer after extracting from CONTRIBUTING.md / AGENTS.md / etc."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET conventions=? WHERE platform=? AND owner=? AND repo=?",
                (conventions, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET conventions=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (conventions, platform, owner, repo),
                )

    def set_repo_visibility(
        self, owner: str, repo: str, private: bool, platform: str = "github"
    ) -> None:
        """Record a repo's visibility. Updates the existing row only;
        no-op if the repo isn't registered yet (it'll be set on next sync)."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET private=? WHERE platform=? AND owner=? AND repo=?",
                (1 if private else 0, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET private=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (private, platform, owner, repo),
                )
            # Explicit commit mirrors set_last_reviewed_sha — the connection is
            # autocommit today, but this keeps the write safe if that changes.
            self._pg_commit()

    # ── Durable PR review queue ──

    def _enable_review_version_keys(self) -> None:
        """Keep the original unique key until a frozen review is first admitted."""
        if self._review_version_keys_ready:
            return
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_conn:
                self._sqlite_conn.execute("BEGIN IMMEDIATE")
                schema = self._sqlite_conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='mira_review_jobs'"
                ).fetchone()[0]
                migrated, count = re.subn(
                    r",\s*UNIQUE\s*\(\s*platform\s*,\s*owner\s*,\s*repo\s*,\s*pr_number\s*,\s*head_sha\s*\)",
                    "",
                    schema,
                    count=1,
                    flags=re.IGNORECASE,
                )
                if count:
                    self._sqlite_conn.execute(
                        "UPDATE mira_review_jobs SET base_sha=COALESCE(json_extract(snapshot_data,'$.base_sha'),'') "
                        "WHERE base_sha='' AND json_valid(snapshot_data)"
                    )
                    self._sqlite_conn.execute(
                        "ALTER TABLE mira_review_jobs RENAME TO mira_review_jobs_previous"
                    )
                    self._sqlite_conn.execute(migrated)
                    columns = ",".join(
                        '"' + row[1].replace('"', '""') + '"'
                        for row in self._sqlite_conn.execute("PRAGMA table_info(mira_review_jobs)")
                    )
                    self._sqlite_conn.execute(
                        f"INSERT INTO mira_review_jobs ({columns}) SELECT {columns} FROM mira_review_jobs_previous"
                    )
                    self._sqlite_conn.execute("DROP TABLE mira_review_jobs_previous")
                    self._sqlite_conn.execute(_REVIEW_VERSION_INDEX_SQL)
                    self._sqlite_conn.execute(
                        "CREATE INDEX idx_mira_review_jobs_claim "
                        "ON mira_review_jobs(status, next_attempt_at, created_at)"
                    )
        else:
            from psycopg import sql

            from mira.db.postgres import connect

            with connect(self._url) as conn, conn.transaction(), conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('mira-review-version-keys'))")
                cur.execute(
                    "SELECT conname FROM pg_constraint WHERE conrelid='mira_review_jobs'::regclass "
                    "AND contype='u' AND pg_get_constraintdef(oid)='UNIQUE (platform, owner, repo, pr_number, head_sha)'"
                )
                if previous := cur.fetchone():
                    cur.execute(
                        "UPDATE mira_review_jobs SET base_sha=COALESCE("
                        "substring(snapshot_data from '\"base_sha\"[[:space:]]*:[[:space:]]*\"([0-9a-f]{40})\"'),'') "
                        "WHERE base_sha='' AND snapshot_data<>''"
                    )
                    cur.execute(
                        sql.SQL("ALTER TABLE mira_review_jobs DROP CONSTRAINT {}").format(
                            sql.Identifier(previous[0])
                        )
                    )
        self._review_version_keys_ready = True

    @contextmanager
    def _review_job_transaction(self, key: tuple) -> Iterator[Any]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_conn:
                self._sqlite_conn.execute("BEGIN IMMEDIATE")
                yield self._sqlite_conn.cursor()
            return
        from mira.db.postgres import connect

        # Serialize writes for this PR without joining the shared autocommit connection.
        with connect(self._url) as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("mira-review-job:" + ":".join(map(str, key)),),
            )
            yield cur

    def _retire_replaced_reviews(self, cur: Any, key: tuple) -> None:
        """Fence displaced work inside the same per-PR transaction as admission.

        A running claim owns its job ID until its worker unwinds. If a fast
        force-push restores that pair, reuse the reopen path after cleanup.
        """
        if key[0] != "github" or not review_limits.latest_only():
            return
        query = (
            "UPDATE mira_review_jobs SET status=CASE WHEN status='pending' THEN 'superseded' "
            "ELSE 'cancelling' END, error='revision_replaced', updated_at=? "
            "WHERE platform=? AND owner=? AND repo=? AND pr_number=? AND historical=1 "
            "AND snapshot_data<>'' AND (status IN ('pending','running') "
            "OR (status='cancelling' AND error='pr_reopen_requested'))"
        )
        cur.execute(
            query if self._backend == "sqlite" else query.replace("?", "%s"), (time.time(), *key)
        )

    def enqueue_review_job(
        self,
        *,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        pr_url: str,
        pr_title: str,
        installation_id: int,
        is_private: bool,
        platform: str = "github",
        defer_seconds: int = 0,
        allow_reopen: bool = False,
        authoritative: bool = False,
        manual_since: float | None = None,
        reaudit: bool = False,
        resume: bool = False,
        snapshot_data: str = "",
        version_time: float = 0.0,
        previous_sha: str = "",
        base_sha: str = "",
        trial_assignment: Assignment | None = None,
        trial_base: str = "",
        review_strategy: str = "",
        on_admitted: Callable[[Any], None] | None = None,
        _observation_cursor: Any = None,
    ) -> bool:
        """Queue each immutable pair once. Legacy jobs keep their head-only identity."""
        if trial_assignment and not re.fullmatch(r"[0-9a-f]{40}", trial_base):
            raise ValueError("A live trial job requires the base SHA from its event")
        if snapshot_data:
            payload = json.loads(snapshot_data)
            base_sha = base_sha or payload.get("base_sha", "")
            if not re.fullmatch(r"[a-f0-9]{40}", base_sha) or (
                payload.get("head_sha"),
                payload.get("base_sha"),
            ) != (head_sha, base_sha):
                raise ValueError("Invalid immutable review queue snapshot")
            self._enable_review_version_keys()
        else:
            base_sha = ""
        now = time.time()
        key = (platform, owner, repo, pr_number)
        sqlite = self._backend == "sqlite"

        def persist(cur: Any) -> bool:
            def execute(sql: str, args: tuple) -> None:
                cur.execute(sql if sqlite else sql.replace("?", "%s"), args)

            if manual_since is not None:
                # A webhook may record a new head while the dashboard is fetching metadata.
                execute(
                    "SELECT 1 FROM mira_review_jobs WHERE platform=? AND owner=? AND repo=? "
                    "AND pr_number=? AND historical=0 AND (head_sha<>? OR (snapshot_data<>'' AND base_sha<>?)) "
                    "AND created_at>=? LIMIT 1",
                    (*key, head_sha, base_sha, manual_since),
                )
                if cur.fetchone() is not None:
                    return False

            historical = 0
            if snapshot_data:
                execute(
                    "SELECT head_sha,base_sha,eligible,checked_at FROM mira_review_pr_observations "
                    "WHERE platform=? AND owner=? AND repo=? AND pr_number=?",
                    key,
                )
                observed = cur.fetchone()
                if (
                    manual_since is not None
                    and observed
                    and observed[3] > manual_since
                    and (observed[:2] != (head_sha, base_sha) or not observed[2])
                ):
                    return False
                execute(
                    "SELECT head_sha,base_sha,version_time FROM mira_review_jobs WHERE platform=? "
                    "AND owner=? AND repo=? AND pr_number=? AND snapshot_data<>'' AND historical=0 "
                    "ORDER BY version_time DESC, id DESC LIMIT 1",
                    key,
                )
                previous = cur.fetchone()
                if manual_since is None:
                    if observed and observed[3] >= version_time:
                        historical = int(not observed[2] or observed[:2] != (head_sha, base_sha))
                    elif previous and previous[:2] != (head_sha, base_sha):
                        historical = int(
                            version_time <= previous[2]
                            and not (
                                not version_time and not previous[2] and previous_sha == previous[0]
                            )
                        )
            legacy_manual = False
            if snapshot_data and not historical:
                # A rolling deployment may still have an active head-only explicit audit.
                execute(
                    "SELECT 1 FROM mira_review_jobs WHERE platform=? AND owner=? AND repo=? "
                    "AND pr_number=? AND head_sha=? AND snapshot_data='' AND force_full_review "
                    "AND status IN ('pending','running')",
                    (*key, head_sha),
                )
                legacy_manual = cur.fetchone() is not None
                if legacy_manual:
                    # Transfer the accepted request before fencing its head-only worker.
                    # A running exact worker already holds its original claim.
                    execute(
                        "UPDATE mira_review_jobs SET deferred_full_reaudit=1 WHERE platform=? "
                        "AND owner=? AND repo=? AND pr_number=? AND head_sha=? AND base_sha=? "
                        "AND snapshot_data<>'' AND historical=0 AND status='running'",
                        (*key, head_sha, base_sha),
                    )
            fresh_audit = legacy_manual or (manual_since is not None and not resume)
            execute(
                "INSERT INTO mira_review_jobs (platform, owner, repo, pr_number, head_sha,base_sha, pr_url, "
                "pr_title, installation_id, is_private, force_full_review, status, "
                "next_attempt_at, created_at, updated_at,snapshot_data,version_time,historical,review_strategy,audit_generation) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?) "
                "ON CONFLICT(platform, owner, repo, pr_number, head_sha,base_sha) DO UPDATE SET "
                "status=CASE WHEN mira_review_jobs.status='cancelling' THEN 'cancelling' ELSE 'pending' END, "
                "attempts=CASE WHEN mira_review_jobs.status='cancelling' THEN mira_review_jobs.attempts ELSE 0 END, "
                "capacity_deferrals=CASE WHEN mira_review_jobs.status='cancelling' "
                "THEN mira_review_jobs.capacity_deferrals ELSE 0 END, "
                "blocked_coverage_stages=0, "
                "error=CASE WHEN mira_review_jobs.status='cancelling' THEN 'pr_reopen_requested' ELSE '' END, "
                "next_attempt_at=excluded.next_attempt_at, "
                "force_full_review=excluded.force_full_review, "
                "audit_generation=mira_review_jobs.audit_generation+excluded.audit_generation, "
                "historical=excluded.historical, "
                "version_time=CASE WHEN excluded.version_time>mira_review_jobs.version_time "
                "THEN excluded.version_time ELSE mira_review_jobs.version_time END, "
                "updated_at=excluded.updated_at WHERE "
                "(? AND mira_review_jobs.status IN ('cancelled','cancelling') "
                "AND mira_review_jobs.error IN ('pr_draft','pr_closed') AND excluded.historical=0) "
                "OR (mira_review_jobs.deferred_full_reaudit=1 AND mira_review_jobs.publish_on_return=1 "
                "AND mira_review_jobs.historical=1 AND mira_review_jobs.status='completed' AND excluded.historical=0) "
                "OR (? AND mira_review_jobs.status='superseded' AND excluded.historical=0) "
                "OR (? AND mira_review_jobs.status IN ('completed','failed','cancelled')) "
                "OR (? AND (mira_review_jobs.status IN ('completed','failed') OR "
                "(mira_review_jobs.status='pending' AND NOT mira_review_jobs.force_full_review)))",
                (
                    *key,
                    head_sha,
                    base_sha,
                    pr_url,
                    pr_title,
                    installation_id,
                    int(is_private) if sqlite else is_private,
                    fresh_audit,
                    now + defer_seconds,
                    now,
                    now,
                    snapshot_data,
                    version_time,
                    historical,
                    review_strategy if snapshot_data and not trial_assignment else "",
                    int(fresh_audit),
                    allow_reopen,
                    authoritative,
                    reaudit and manual_since is not None,
                    legacy_manual,
                ),
            )
            admitted = bool(cur.rowcount)
            if snapshot_data and not historical:
                # Fence an old worker on the same head, including a duplicate admission.
                # A delayed redelivery of a displaced pair must not touch the current job.
                execute(
                    "UPDATE mira_review_jobs SET status='superseded',updated_at=? WHERE "
                    "platform=? AND owner=? AND repo=? AND pr_number=? AND head_sha=? "
                    "AND snapshot_data='' AND status IN ('pending','running','failed') "
                    "AND EXISTS(SELECT 1 FROM mira_review_jobs frozen WHERE frozen.platform=? "
                    "AND frozen.owner=? AND frozen.repo=? AND frozen.pr_number=? "
                    "AND frozen.head_sha=? AND frozen.base_sha=? AND frozen.historical=0)",
                    (now, *key, head_sha, *key, head_sha, base_sha),
                )
            if not admitted:
                return False
            if trial_assignment:
                execute(
                    "INSERT INTO mira_live_trial_jobs(job_id,trial_id,arm,event_base,event_head,received_at,app_revision,deployment_id) "
                    "SELECT id,?,?,?,?,?,?,? FROM mira_review_jobs WHERE platform=? AND owner=? AND repo=? "
                    "AND pr_number=? AND head_sha=? AND base_sha=? ON CONFLICT(job_id) DO NOTHING",
                    (
                        trial_assignment.trial_id,
                        trial_assignment.arm,
                        trial_base,
                        head_sha,
                        trial_assignment.received_at,
                        os.getenv("RAILWAY_GIT_COMMIT_SHA", ""),
                        os.getenv("RAILWAY_DEPLOYMENT_ID", ""),
                        *key,
                        head_sha,
                        base_sha,
                    ),
                )
            if snapshot_data and not historical:
                execute(
                    "UPDATE mira_review_jobs SET historical=1 WHERE platform=? AND owner=? AND repo=? "
                    "AND pr_number=? AND (head_sha<>? OR base_sha<>?) AND snapshot_data<>'' AND historical=0",
                    (*key, head_sha, base_sha),
                )
            if not historical:
                execute(
                    "UPDATE mira_review_jobs SET status='superseded', updated_at=? "
                    "WHERE platform=? AND owner=? AND repo=? AND pr_number=? AND head_sha<>? "
                    "AND snapshot_data='' AND (status IN ('pending','running','failed') "
                    "OR (status='cancelled' AND (?=0 OR error<>'cancelled_by_user')) "
                    "OR (status='cancelling' AND error='pr_reopen_requested'))",
                    (now, *key, head_sha, int(bool(snapshot_data))),
                )
            return True

        transaction = (
            self._review_job_transaction(key)
            if _observation_cursor is None
            else nullcontext(_observation_cursor)
        )
        with transaction as cur:
            admitted = persist(cur)
            if snapshot_data:
                self._retire_replaced_reviews(cur, key)
            if admitted and on_admitted is not None:
                # Commit coupled state before a worker can claim this exact generation.
                on_admitted(cur)
            return admitted

    def is_review_head_superseded(
        self, owner: str, repo: str, pr_number: int, head_sha: str, platform: str = "github"
    ) -> bool:
        query = (
            "SELECT 1 FROM mira_review_jobs WHERE platform=? AND owner=? AND repo=? "
            "AND pr_number=? AND head_sha=? AND snapshot_data='' AND status='superseded'"
        )
        args = (platform, owner, repo, pr_number, head_sha)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            return self._sqlite_conn.execute(query, args).fetchone() is not None
        with self._pg_cursor() as cur:
            cur.execute(query.replace("?", "%s"), args)
            return cur.fetchone() is not None

    def supersede_review_job(self, job_id: int) -> None:
        self._update_review_jobs(
            "UPDATE mira_review_jobs SET status='superseded', updated_at=? "
            "WHERE id=? AND status='running'",
            (time.time(), job_id),
        )

    def claim_next_review_job(
        self,
        *,
        prefer_history: bool = False,
        current_only: bool = False,
        available_stages: int | None = None,
    ) -> ReviewJob | None:
        """Claim eligible work, preferring the foreground or the reserved history turn."""
        now = time.time()
        priority = "historical DESC" if prefer_history else "historical ASC"
        scope = review_limits.job_scope(current_only, with_ai=hasattr(self, "_ai_store"))
        capacity = ()
        if available_stages is not None:
            scope += (
                "AND (blocked_coverage_stages=0 OR deferred_full_reaudit=1 "
                "OR (blocked_coverage_stages & ?)<>0) "
            )
            capacity = (int(available_stages),)
        # Capture the old attempt in the same claim that clears its restart reason.
        # A deferred manual audit always begins a new generation.
        candidate = (
            "SELECT id, CASE WHEN error='worker restarted' AND deferred_full_reaudit=0 "
            "THEN attempts ELSE 0 END AS interrupted_attempt FROM mira_review_jobs "
        )
        claim = (
            "status='running', attempts=CASE WHEN deferred_full_reaudit=1 THEN 1 ELSE attempts+1 END, "
            "capacity_deferrals=CASE WHEN deferred_full_reaudit=1 THEN 0 ELSE capacity_deferrals END, "
            "blocked_coverage_stages=CASE WHEN deferred_full_reaudit=1 THEN 0 ELSE blocked_coverage_stages END, "
            "force_full_review=CASE WHEN deferred_full_reaudit=1 THEN TRUE ELSE force_full_review END, "
            "audit_generation=audit_generation+deferred_full_reaudit, "
            "publish_on_return=CASE WHEN deferred_full_reaudit=1 THEN 0 ELSE publish_on_return END, "
            "deferred_full_reaudit=0, error='', provider_used='', fallback_used=FALSE, models_attempted=''"
        )
        fields = (
            "platform,owner,repo,pr_number,head_sha,pr_url,pr_title,installation_id,is_private,"
            "attempts,force_full_review,snapshot_data,historical,base_sha,publish_on_return,review_strategy,"
            "audit_generation,capacity_deferrals,blocked_coverage_stages"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                f"WITH next_job AS MATERIALIZED ({candidate}"
                "WHERE status='pending' AND next_attempt_at<=? "
                f"{scope}ORDER BY {priority}, next_attempt_at, created_at,id LIMIT 1) "
                f"UPDATE mira_review_jobs SET {claim}, updated_at=? "
                "WHERE id=(SELECT id FROM next_job) "
                f"RETURNING id,{fields},(SELECT interrupted_attempt FROM next_job)",
                (now, *capacity, now),
            ).fetchone()
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    f"WITH next_job AS ({candidate}"
                    "WHERE status='pending' AND next_attempt_at<=%s "
                    f"{scope.replace('?', '%s')}ORDER BY {priority}, next_attempt_at, created_at,id FOR UPDATE SKIP LOCKED LIMIT 1) "
                    f"UPDATE mira_review_jobs j SET {claim}, updated_at=%s "
                    f"FROM next_job WHERE j.id=next_job.id RETURNING j.id,{fields},next_job.interrupted_attempt",
                    (now, *capacity, now),
                )
                row = cur.fetchone()
            self._pg_commit()
        if row is None:
            return None
        return ReviewJob(
            *row[:11], bool(row[11]), row[12], bool(row[13]), row[14], bool(row[15]), *row[16:]
        )

    def has_claimable_review_jobs(
        self, *, current_only: bool = False, waiting_for_capacity: bool = False
    ) -> bool:
        scope = review_limits.job_scope(current_only, with_ai=hasattr(self, "_ai_store"))
        if waiting_for_capacity:
            scope += "AND blocked_coverage_stages<>0 "
        sql = f"SELECT 1 FROM mira_review_jobs WHERE status='pending' AND next_attempt_at<=? {scope}LIMIT 1"
        now = (time.time(),)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            return self._sqlite_conn.execute(sql, now).fetchone() is not None
        with self._pg_cursor() as cur:
            cur.execute(sql.replace("?", "%s"), now)
            return cur.fetchone() is not None

    def review_publication_allowed(self, job_id: int) -> bool:
        query = "SELECT 1 FROM mira_review_jobs WHERE id=? AND status='running' AND historical=0"
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            return self._sqlite_conn.execute(query, (job_id,)).fetchone() is not None
        with self._pg_cursor() as cur:
            cur.execute(query.replace("?", "%s"), (job_id,))
            return cur.fetchone() is not None

    def history_should_yield(self, job_id: int) -> bool:
        if not review_limits.current_first() or not self.review_historical_delivery_allowed(job_id):
            return False
        query = f"SELECT 1 WHERE {review_limits.live_work(with_ai=hasattr(self, '_ai_store'))}"
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            return self._sqlite_conn.execute(query).fetchone() is not None
        with self._pg_cursor() as cur:
            cur.execute(query)
            return cur.fetchone() is not None

    def review_historical_delivery_allowed(self, job_id: int) -> bool:
        """An admitted historical snapshot may finish while its job remains owned."""
        if review_limits.latest_only():
            return False
        query = (
            "SELECT 1 FROM mira_review_jobs WHERE id=? AND platform='github' "
            "AND snapshot_data<>'' AND historical=1 AND status='running'"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            return self._sqlite_conn.execute(query, (job_id,)).fetchone() is not None
        with self._pg_cursor() as cur:
            cur.execute(query.replace("?", "%s"), (job_id,))
            return cur.fetchone() is not None

    def archive_review_versions(
        self, owner: str, repo: str, number: int, *, head: str = "", base: str = ""
    ) -> None:
        """Preserve admitted snapshots while marking them ineligible for publication."""
        key = ("github", owner, repo, number)
        query = (
            "UPDATE mira_review_jobs SET historical=1 WHERE platform=? AND owner=? "
            "AND repo=? AND pr_number=? AND (head_sha<>? OR base_sha<>?) AND snapshot_data<>'' AND historical=0"
        )
        with self._review_job_transaction(key) as cur:
            cur.execute(
                query if self._backend == "sqlite" else query.replace("?", "%s"), (*key, head, base)
            )
            self._retire_replaced_reviews(cur, key)

    # The installation inventory may include repositories that have never
    # received automatic reviews. Never enable reviews just because the app
    # has access, or carry authorization across an uninstall/reinstall.
    # Historical jobs have no origin flag. Require two distinct PRs with
    # second-precision GitHub event times. Manual review-rest can also have
    # force_full_review=false, but uses the local fractional receipt time.
    _REVIEWED_REPO = (
        "r.platform='github' AND r.installation_id>0 "
        "AND NOT EXISTS (SELECT 1 FROM pending_uninstalls u WHERE u.installation_id=r.installation_id) "
        "AND EXISTS (SELECT 1 FROM mira_review_jobs j WHERE j.platform=r.platform "
        "AND j.owner=r.owner AND j.repo=r.repo AND j.installation_id=r.installation_id "
        "AND j.snapshot_data<>'' AND NOT j.force_full_review AND j.audit_generation=0 "
        "AND j.version_time>0 AND j.version_time=CAST(j.version_time AS BIGINT) "
        "GROUP BY j.pr_number LIMIT 1 OFFSET 1)"
    )

    def reviewed_github_repositories(self) -> list[tuple[str, str, int]]:
        return self._rows(
            "SELECT r.owner,r.repo,r.installation_id FROM repos r WHERE "
            + self._REVIEWED_REPO
            + " ORDER BY r.owner,r.repo"
        )

    def recoverable_review_numbers(
        self,
        owner: str,
        repo: str,
        installation: int,
        pairs: list[tuple[int, str, str, str, float]],
        *,
        cursor: Any = None,
    ) -> set[int]:
        """Filter a page in one read. Repeat under the PR lock before admission."""
        if not pairs:
            return set()
        values = ",".join("(?,?,?,?,?)" for _ in pairs)
        sql = (
            f"WITH candidates(number,head,base,branch,updated) AS (VALUES {values}) "
            "SELECT c.number,c.branch,prior.snapshot_data FROM candidates c CROSS JOIN repos r "
            "LEFT JOIN mira_review_jobs prior ON prior.platform=r.platform "
            "AND prior.owner=r.owner AND prior.repo=r.repo AND prior.pr_number=c.number "
            "AND prior.historical=0 AND prior.head_sha=c.head "
            "WHERE "
            f"{self._REVIEWED_REPO} AND r.owner=? AND r.repo=? AND r.installation_id=? "
            "AND NOT EXISTS (SELECT 1 FROM mira_merged_review_pauses p WHERE "
            "p.repository=r.owner || '/' || r.repo AND p.pr_number=c.number) "
            "AND NOT EXISTS (SELECT 1 FROM mira_review_jobs j WHERE j.platform=r.platform "
            "AND j.owner=r.owner AND j.repo=r.repo AND j.pr_number=c.number AND ("
            # GitHub timestamps have second precision, local observations
            # have subsecond precision. Reject stale reads of an older event.
            "(j.historical=0 AND (j.error='cancelled_by_user' OR j.version_time>=c.updated+1)) OR "
            "(j.head_sha=c.head AND (j.base_sha=c.base OR j.base_sha='') AND NOT ("
            "j.historical=1 AND j.installation_id=r.installation_id AND ("
            "(j.error='revision_replaced' AND j.status IN ('superseded','cancelling')) OR "
            # A completed technical job may still have a delegated check.
            # Reattach its exact SHA without restarting a completed audit.
            "j.status='completed' OR (j.publish_on_return=1 AND ("
            "(j.status='failed' AND j.error='github_delivery_pending'))))))))"
        )
        params = (*[value for pair in pairs for value in pair], owner, repo, installation)
        if cursor is None:
            rows = self._rows(sql, params)
        else:
            cursor.execute(sql if self._backend == "sqlite" else sql.replace("?", "%s"), params)
            rows = cursor.fetchall()
        # A comment also advances updated_at. For an unchanged head only
        # an actual branch retarget warrants another automatic review.
        return {
            number
            for number, branch, prior in rows
            if not prior or (branch and json.loads(prior).get("base_branch") != branch)
        }

    def observe_review_version(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        head: str,
        base: str,
        eligible: bool,
        checked_at: float,
        legacy_cancel_reason: str = "",
        successor: dict[str, Any] | None = None,
        allow_restore: bool = True,
        recovery_time: float | None = None,
    ) -> bool:
        """Apply the live pair without mutating any immutable snapshot or manual cancellation."""
        key = ("github", owner, repo, number)
        if successor and eligible and review_limits.latest_only():
            self._enable_review_version_keys()
        sqlite = self._backend == "sqlite"
        with self._review_job_transaction(key) as cur:

            def execute(query: str, args: tuple) -> None:
                cur.execute(query if sqlite else query.replace("?", "%s"), args)

            if recovery_time is not None and not (
                eligible
                and successor
                and review_limits.latest_only()
                and self.recoverable_review_numbers(
                    owner,
                    repo,
                    successor["installation_id"],
                    [
                        (
                            number,
                            head,
                            base,
                            json.loads(successor["snapshot_data"])["base_branch"],
                            recovery_time,
                        )
                    ],
                    cursor=cur,
                )
            ):
                return False

            if eligible and not allow_restore:
                # Opt-outs prevent automatic reactivation, but an already
                # admitted manual review or review-rest at this pair is valid.
                execute(
                    "SELECT 1 FROM mira_review_jobs WHERE platform=? AND owner=? AND repo=? "
                    "AND pr_number=? AND head_sha=? AND base_sha=? AND historical=0 "
                    "AND snapshot_data<>'' AND status IN ('pending','running','completed','failed')",
                    (*key, head, base),
                )
                eligible = cur.fetchone() is not None

            execute(
                "SELECT 1 FROM mira_review_jobs WHERE platform=? AND owner=? AND repo=? AND pr_number=? "
                "AND snapshot_data<>'' AND historical=0 AND created_at>? "
                "AND (head_sha<>? OR base_sha<>? OR ?=0) LIMIT 1",
                (*key, checked_at, head, base, int(eligible)),
            )
            if cur.fetchone() is not None:
                return False  # A different ready admission arrived while GitHub was being read.
            execute(
                "INSERT INTO mira_review_pr_observations (platform,owner,repo,pr_number,head_sha,base_sha,eligible,checked_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(platform,owner,repo,pr_number) DO UPDATE SET "
                "head_sha=excluded.head_sha,base_sha=excluded.base_sha,eligible=excluded.eligible,checked_at=excluded.checked_at "
                "WHERE excluded.checked_at>mira_review_pr_observations.checked_at",
                (*key, head, base, int(eligible), checked_at),
            )
            if not cur.rowcount:
                return False
            if eligible:
                # A webhook or worker may discover a newer pair before the
                # synchronize delivery. Admit it under the same lock as retirement.
                if successor and review_limits.latest_only():
                    execute(
                        "SELECT 1 WHERE (?=1 OR EXISTS (SELECT 1 FROM mira_review_jobs WHERE "
                        "platform=? AND owner=? AND repo=? AND pr_number=? "
                        "AND installation_id=? AND snapshot_data<>'' AND error<>'cancelled_by_user')) "
                        "AND NOT EXISTS (SELECT 1 FROM mira_review_jobs WHERE platform=? AND owner=? AND repo=? "
                        "AND pr_number=? AND head_sha=? AND base_sha=?)",
                        (
                            int(recovery_time is not None),
                            *key,
                            successor["installation_id"],
                            *key,
                            head,
                            base,
                        ),
                    )
                    if cur.fetchone():
                        self.enqueue_review_job(
                            owner=owner,
                            repo=repo,
                            pr_number=number,
                            head_sha=head,
                            base_sha=base,
                            version_time=checked_at if recovery_time is None else recovery_time,
                            _observation_cursor=cur,
                            **successor,
                        )
                # Only a live observation may revive a displaced exact pair.
                # Never touch an operator cancellation or redo a completed audit.
                execute(
                    "UPDATE mira_review_jobs SET "
                    "status=CASE WHEN status='cancelling' THEN 'cancelling' ELSE 'pending' END, "
                    "error=CASE WHEN status='cancelling' THEN 'pr_reopen_requested' ELSE '' END, "
                    "next_attempt_at=?,updated_at=? WHERE platform=? AND owner=? AND repo=? AND pr_number=? "
                    "AND head_sha=? AND base_sha=? AND snapshot_data<>'' AND historical=1 "
                    "AND status IN ('superseded','cancelling') AND error='revision_replaced'",
                    (time.time(), time.time(), *key, head, base),
                )
                execute(
                    "UPDATE mira_review_jobs SET status='pending',next_attempt_at=?,updated_at=? "
                    "WHERE platform=? AND owner=? AND repo=? AND pr_number=? AND head_sha=? AND base_sha=? "
                    "AND snapshot_data<>'' AND historical=1 AND publish_on_return=1 "
                    "AND (status='completed' OR (status='failed' AND error='github_delivery_pending'))",
                    (time.time(), time.time(), *key, head, base),
                )
            # On A -> B -> A keep the original job and its progress. Only the
            # historical -> current transition advances its event high-water
            # mark, fencing delayed reads of B without changing created_at.
            restored_at = (recovery_time or checked_at) if review_limits.dynamic_scaling() else 0.0
            execute(
                "UPDATE mira_review_jobs SET "
                "version_time=CASE WHEN historical=1 AND version_time<? THEN ? ELSE version_time END, "
                "historical=CASE WHEN ?=1 AND head_sha=? AND base_sha=? THEN 0 ELSE 1 END "
                "WHERE platform=? AND owner=? AND repo=? AND pr_number=? AND snapshot_data<>'' "
                "AND historical<>CASE WHEN ?=1 AND head_sha=? AND base_sha=? THEN 0 ELSE 1 END",
                (
                    restored_at,
                    restored_at,
                    int(eligible),
                    head,
                    base,
                    *key,
                    int(eligible),
                    head,
                    base,
                ),
            )
            self._retire_replaced_reviews(cur, key)
            if not eligible and legacy_cancel_reason == "pr_merged":
                execute(
                    "INSERT INTO mira_merged_review_pauses(repository,pr_number,observed_at) "
                    "VALUES(?,?,?) ON CONFLICT(repository,pr_number) DO NOTHING",
                    (f"{owner}/{repo}", number, checked_at),
                )
                # The normal lifecycle monitor releases in-flight workers. Leave
                # their checkpoints resumable, without spending a retry.
                execute(
                    "UPDATE mira_review_jobs SET status='pending', error='pr_merged_paused', "
                    "updated_at=? WHERE platform=? AND owner=? AND repo=? AND pr_number=? "
                    "AND snapshot_data<>'' AND status IN ('pending','running')",
                    (time.time(), *key),
                )
            if not eligible and legacy_cancel_reason:
                execute(
                    "UPDATE mira_review_jobs SET status=CASE WHEN status IN ('running','cancelling') "
                    "THEN 'cancelling' ELSE 'cancelled' END, error=?, updated_at=? "
                    "WHERE platform=? AND owner=? AND repo=? AND pr_number=? "
                    "AND snapshot_data='' AND (status IN ('pending','running') "
                    "OR (status='cancelling' AND error='pr_reopen_requested'))",
                    (legacy_cancel_reason, time.time(), *key),
                )
            return True

    def is_review_job_current(self, job_id: int) -> bool:
        """Return whether a claimed job has not been superseded by a new SHA."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT status FROM mira_review_jobs WHERE id=?", (job_id,)
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute("SELECT status FROM mira_review_jobs WHERE id=%s", (job_id,))
                row = cur.fetchone()
        return bool(row and row[0] == "running")

    def recover_interrupted_review_jobs(self) -> int:
        """Requeue work left running by a service restart or deploy."""
        now = time.time()
        self._complete_review_cancellations()
        if review_limits.latest_only():
            # Migration under the queue supervisor lease. Preserve snapshots,
            # receipts, usage and history, including partially completed jobs.
            self._update_review_jobs(
                "UPDATE mira_review_jobs SET status='superseded', error='revision_replaced', updated_at=? "
                "WHERE platform='github' AND snapshot_data<>'' AND historical=1 "
                "AND status IN ('pending','running')",
                (now,),
            )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            cur = self._sqlite_conn.execute(
                "UPDATE mira_review_jobs SET status='pending', error='worker restarted', "
                "next_attempt_at=?, updated_at=? "
                "WHERE status='running'",
                (now, now),
            )
            self._sqlite_conn.commit()
            return cur.rowcount
        with self._pg_cursor() as cur:
            cur.execute(
                "UPDATE mira_review_jobs SET status='pending', error='worker restarted', "
                "next_attempt_at=%s, updated_at=%s "
                "WHERE status='running' RETURNING id",
                (now, now),
            )
            count = len(cur.fetchall())
        self._pg_commit()
        return count

    def defer_busy_review_job(
        self, job_id: int, *, to_history: bool = False, preserve_attempt: bool = False
    ) -> None:
        """Return work to the queue. Only a claim that ran batches keeps its attempt."""
        now = time.time()
        self._exec(
            "UPDATE mira_review_jobs SET status='pending', error=?, "
            "attempts=CASE WHEN ? OR attempts=0 THEN attempts ELSE attempts-1 END, "
            "next_attempt_at=?, updated_at=? WHERE id=? AND status='running'",
            (
                "history_handoff" if to_history else "review already running",
                preserve_attempt,
                now if to_history else now + 15,
                now,
                job_id,
            ),
        )

    def finish_private_review_job(self, job_id: int) -> None:
        """Archive private work or retry its current GitHub delivery with bounded backoff."""
        now = time.time()
        self._update_review_jobs(
            "UPDATE mira_review_jobs SET status=CASE WHEN deferred_full_reaudit=1 THEN 'pending' "
            "WHEN historical=1 THEN 'completed' "
            "WHEN attempts-capacity_deferrals<3 THEN 'pending' ELSE 'failed' END, publish_on_return=1, "
            "blocked_coverage_stages=0, "
            "error=CASE WHEN deferred_full_reaudit=1 OR historical=1 THEN '' ELSE 'github_delivery_pending' END, "
            "next_attempt_at=? + CASE WHEN deferred_full_reaudit=1 OR historical=1 THEN 0 "
            "WHEN attempts-capacity_deferrals=1 THEN 10 WHEN attempts-capacity_deferrals=2 THEN 20 "
            "ELSE 0 END,updated_at=? WHERE id=? "
            "AND snapshot_data<>'' AND status='running'",
            (now, now, job_id),
        )

    def finish_review_job(
        self,
        job_id: int,
        *,
        error: str = "",
        retry: bool = False,
        retry_at: float = 0,
        blocked_stages: int = 0,
    ) -> None:
        """Complete a job, or schedule a bounded exponential retry.

        The worker can poll cheaply while idle, but a provider outage must not
        consume the subscription quota in a tight loop.  Retries therefore run
        after 10, 20, 40, 80, 160, then at most 300 seconds.
        """
        now = time.time()
        status = "pending" if retry else ("failed" if error else "completed")
        safe_error = error[:1000]
        finish = (
            "UPDATE mira_review_jobs SET status=CASE WHEN deferred_full_reaudit=1 THEN 'pending' ELSE ? END, "
            "error=CASE WHEN deferred_full_reaudit=1 THEN '' ELSE ? END, "
            "capacity_deferrals=capacity_deferrals+?, "
            "blocked_coverage_stages=CASE WHEN deferred_full_reaudit=1 THEN 0 ELSE ? END, "
            "next_attempt_at=CASE WHEN deferred_full_reaudit=1 THEN ? ELSE ? END, updated_at=?, "
            "publish_on_return=CASE WHEN ?='completed' THEN 0 ELSE publish_on_return END "
            "WHERE id=? AND status='running'"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT attempts-capacity_deferrals FROM mira_review_jobs WHERE id=? AND status='running'",
                (job_id,),
            ).fetchone()
            if row is None:
                return
            delay = min(300, 10 * (2 ** max(0, int(row[0]) - 1))) if retry else 0
            self._sqlite_conn.execute(
                finish,
                (
                    status,
                    safe_error,
                    int(bool(blocked_stages)),
                    int(blocked_stages),
                    now,
                    max(now + delay, retry_at if retry else 0),
                    now,
                    status,
                    job_id,
                ),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT attempts-capacity_deferrals FROM mira_review_jobs "
                    "WHERE id=%s AND status='running' FOR UPDATE",
                    (job_id,),
                )
                row = cur.fetchone()
                if row is None:
                    return
                delay = min(300, 10 * (2 ** max(0, int(row[0]) - 1))) if retry else 0
                cur.execute(
                    finish.replace("?", "%s"),
                    (
                        status,
                        safe_error,
                        int(bool(blocked_stages)),
                        int(blocked_stages),
                        now,
                        max(now + delay, retry_at if retry else 0),
                        now,
                        status,
                        job_id,
                    ),
                )
            self._pg_commit()

    def retry_review_job(self, job_id: int) -> bool:
        """Restart a failed/current pending review with a fresh retry budget.

        Superseded SHA jobs are intentionally excluded: a manual action must
        never resurrect an older commit and publish a stale advisory review.
        """
        now = time.time()
        scope = " AND historical=0" if review_limits.latest_only() else ""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            cur = self._sqlite_conn.execute(
                "UPDATE mira_review_jobs SET status='pending', attempts=0, capacity_deferrals=0, "
                "blocked_coverage_stages=0, error='', "
                "provider_used='', fallback_used=0, models_attempted='', next_attempt_at=?, updated_at=? "
                f"WHERE id=? AND status IN ('failed','pending'){scope}",
                (now, now, job_id),
            )
            self._sqlite_conn.commit()
            return cur.rowcount > 0
        with self._pg_cursor() as cur:
            cur.execute(
                "UPDATE mira_review_jobs SET status='pending', attempts=0, capacity_deferrals=0, "
                "blocked_coverage_stages=0, error='', "
                "provider_used='', fallback_used=FALSE, models_attempted='', "
                "next_attempt_at=%s, updated_at=%s "
                f"WHERE id=%s AND status IN ('failed','pending'){scope} RETURNING id",
                (now, now, job_id),
            )
            retried = cur.fetchone() is not None
        self._pg_commit()
        return retried

    def _update_review_jobs(self, sql: str, args: tuple) -> int:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            count = self._sqlite_conn.execute(sql, args).rowcount
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql.replace("?", "%s"), args)
                count = cur.rowcount
            self._pg_commit()
        return count

    def enqueue_thread_feedback(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: int,
        finding_comment_id: int,
        reply_comment_id: int,
        *,
        recovery_id: int = 0,
        reply_group: str | None = None,
        revision_group: str = "",
        evidenced_dismissal: bool = False,
        explicit_decision: bool | None = None,
    ) -> bool:
        now = time.time()
        return bool(
            self._update_review_jobs(
                "INSERT INTO mira_thread_feedback_jobs "
                "(owner,repo,pr_number,installation_id,finding_comment_id,reply_comment_id,"
                "recovery_id,reply_group,revision_group,evidenced_dismissal,explicit_decision,"
                "next_attempt_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT (owner,repo,reply_comment_id) DO UPDATE SET recovery_id=excluded.recovery_id "
                "WHERE excluded.recovery_id>0 AND mira_thread_feedback_jobs.recovery_id=0 "
                "AND mira_thread_feedback_jobs.status='pending'",
                (
                    owner,
                    repo,
                    pr_number,
                    installation_id,
                    finding_comment_id,
                    reply_comment_id,
                    recovery_id,
                    reply_group,
                    revision_group,
                    int(evidenced_dismissal),
                    int(explicit_decision) if explicit_decision is not None else None,
                    now,
                    now,
                    now,
                ),
            )
        )

    @contextmanager
    def _feedback_claim_transaction(self) -> Iterator[Any]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_conn:
                self._sqlite_conn.execute("BEGIN IMMEDIATE")
                yield self._sqlite_conn.cursor()
        else:
            # Keep the polling connection, but never replay part of a reservation.
            with self._pg_cursor(retry_queries=False) as cur, cur.connection.transaction():
                yield cur

    def claim_next_thread_feedback(
        self, *, sibling: ThreadFeedbackJob | None = None, collect_seconds: int = 0
    ) -> ThreadFeedbackJob | None:
        # Serialize only the reservation and turn counter. No GitHub or model
        # work runs under this lock. A live lease reserves the PR for its batch.
        with self._feedback_claim_transaction() as cur:
            now = time.time()
            postgres = self._backend == "postgres"

            def execute(sql: str, params: tuple = ()) -> None:
                cur.execute(sql.replace("?", "%s") if postgres else sql, params)

            same_pr = (
                "p.owner=j.owner AND p.repo=j.repo AND p.pr_number=j.pr_number "
                "AND p.installation_id=j.installation_id"
            )
            # The sign distinguishes native replies, issue replies and review summaries.
            # The batcher still checks both canonical SHAs after authorization.
            compatible = (
                f"{same_pr} AND ((p.reply_comment_id>0)=(j.reply_comment_id>0)) "
                "AND ((p.finding_comment_id>0)=(j.finding_comment_id>0)) "
                "AND p.revision_group=j.revision_group"
            )
            repeated = (
                f"EXISTS (SELECT 1 FROM mira_thread_feedback_jobs p WHERE {compatible} "
                "AND p.status='pending' AND p.attempts=0 AND p.recovery_id=0 AND p.next_attempt_at<=? "
                "AND p.evidenced_dismissal=j.evidenced_dismissal AND p.reply_comment_id<>j.reply_comment_id "
                "AND ((j.reply_group<>'' AND p.reply_group=j.reply_group) OR "
                "(j.finding_comment_id>0 AND p.finding_comment_id=j.finding_comment_id)))"
            )
            extra: tuple
            order = ""
            dynamic = review_limits.dynamic_scaling()
            # Legacy rows can carry a cited dismissal but no explicit decision flag.
            recent = (
                "CASE WHEN COALESCE(j.explicit_decision,j.evidenced_dismissal)=1 "
                "THEN j.created_at ELSE 0 END DESC, "
                if dynamic
                else ""
            )
            if sibling is None:
                turn_lock = " FOR UPDATE" if postgres else ""
                execute("SELECT turn FROM mira_thread_feedback_turn WHERE id=1" + turn_lock)
                turn = cur.fetchone()[0]
                execute(
                    "UPDATE mira_thread_feedback_jobs SET status='failed', last_error='lease_expired', "
                    "updated_at=? WHERE status='running' AND lease_until<=? AND attempts>=?",
                    (now, now, THREAD_FEEDBACK_MAX_ATTEMPTS),
                )
                where = (
                    "AND (j.attempts>0 OR j.recovery_id>0 OR j.created_at<=?) "
                    f"AND NOT EXISTS (SELECT 1 FROM mira_thread_feedback_jobs p WHERE {same_pr} "
                    "AND p.status='running' AND p.lease_until>?) "
                )
                extra = (now - collect_seconds, now)
                # Every third batch goes to the oldest due row, including
                # retries, recoveries and legacy work without a grouping hint.
                if turn != 2:
                    order = (
                        f"{recent}j.evidenced_dismissal DESC, "
                        f"(j.attempts=0 AND j.recovery_id=0 AND {repeated}) DESC, "
                    )
                    extra += (now,)
            else:
                # Do not fill the last slot by splitting a different group.
                rank = (
                    "CASE WHEN j.reply_group<>'' AND j.reply_group=? THEN 0 "
                    "WHEN j.finding_comment_id>0 AND j.finding_comment_id=? THEN 1 ELSE 2 END"
                )
                where = (
                    "AND j.owner=? AND j.repo=? AND j.pr_number=? AND j.installation_id=? "
                    "AND j.attempts=0 AND j.recovery_id=0 "
                    f"AND EXISTS (SELECT 1 FROM mira_thread_feedback_jobs p WHERE {compatible} "
                    "AND p.status='running' AND p.lease_token=? AND p.reply_comment_id=? "
                    "AND p.attempts=1 AND p.recovery_id=0 AND p.lease_until>?) "
                    f"AND ({rank}<2 OR NOT {repeated}) "
                )
                order = f"{rank}, {recent}j.evidenced_dismissal DESC, "
                group = (sibling.reply_group, sibling.finding_comment_id)
                extra = (
                    sibling.owner,
                    sibling.repo,
                    sibling.pr_number,
                    sibling.installation_id,
                    sibling.lease_token,
                    sibling.reply_comment_id,
                    now,
                    *group,
                    now,
                    *group,
                )
            if dynamic:
                # A rate limit on one reply also applies to its backlog. The
                # AI flow is shared, GitHub limits belong to the installation.
                where = (
                    "AND NOT EXISTS (SELECT 1 FROM mira_thread_feedback_jobs w "
                    "WHERE w.status='pending' AND w.next_attempt_at>? AND "
                    "(w.last_error='ai_quota' OR (w.last_error='github_rate_limit' "
                    "AND w.installation_id=j.installation_id))) "
                ) + where
                extra = (now, *extra)
            lock = " FOR UPDATE SKIP LOCKED" if postgres else ""
            execute(
                "WITH next_job AS (SELECT owner,repo,reply_comment_id FROM mira_thread_feedback_jobs j "
                "WHERE attempts<? AND ((status='pending' AND next_attempt_at<=?) "
                "OR (status='running' AND lease_until<=?)) "
                f"AND {review_limits.within_budget('learning')} {where}"
                f"ORDER BY {order}next_attempt_at,created_at,reply_comment_id LIMIT 1{lock}) "
                "UPDATE mira_thread_feedback_jobs SET status='running', attempts=attempts+1, "
                "last_error=CASE WHEN status='running' THEN 'lease_expired' ELSE last_error END, "
                "lease_until=?, lease_token=?, updated_at=? "
                "WHERE (owner,repo,reply_comment_id) IN (SELECT owner,repo,reply_comment_id FROM next_job) "
                "RETURNING owner,repo,pr_number,installation_id,finding_comment_id,reply_comment_id,"
                "recovery_id,attempts,lease_token,COALESCE(reply_group,'')",
                (
                    THREAD_FEEDBACK_MAX_ATTEMPTS,
                    now,
                    now,
                    *extra,
                    now + THREAD_FEEDBACK_TIMEOUT_SECONDS + 30,
                    secrets.token_hex(16),
                    now,
                ),
            )
            row = cur.fetchone()
            if row and sibling is None:
                execute("UPDATE mira_thread_feedback_turn SET turn=? WHERE id=1", ((turn + 1) % 3,))
        return ThreadFeedbackJob(*row) if row else None

    def finish_thread_feedback(
        self,
        job: ThreadFeedbackJob,
        *,
        error: str = "",
        retry: bool = False,
        skipped: bool = False,
        retry_at: float = 0,
    ) -> bool:
        now = time.time()
        throttled = (
            retry and error in {"ai_quota", "github_rate_limit"} and review_limits.dynamic_scaling()
        )
        if error == "daily_learning_budget" or throttled:
            # Quota and budget waits never consume the technical retry budget.
            # Only the current lease holder may establish a new cooldown.
            return bool(
                self._update_review_jobs(
                    "UPDATE mira_thread_feedback_jobs SET status='pending', attempts=attempts-1, "
                    "next_attempt_at=COALESCE(?,next_attempt_at), last_error=COALESCE(?,last_error), "
                    "lease_until=0, lease_token='', updated_at=? "
                    "WHERE owner=? AND repo=? AND reply_comment_id=? AND status='running' AND lease_token=?",
                    (
                        max(now + 60, retry_at) if throttled else None,
                        error if throttled else None,
                        now,
                        job.owner,
                        job.repo,
                        job.reply_comment_id,
                        job.lease_token,
                    ),
                )
            )
        if error and retry and job.attempts < THREAD_FEEDBACK_MAX_ATTEMPTS:
            status, next_attempt_at = "pending", max(now + 15 * 2 ** (job.attempts - 1), retry_at)
        else:
            status, next_attempt_at = (
                ("skipped" if skipped else "failed" if error else "completed"),
                now,
            )
        return bool(
            self._update_review_jobs(
                "UPDATE mira_thread_feedback_jobs SET status=?, last_error=COALESCE(NULLIF(?,''),last_error), next_attempt_at=?, "
                "lease_until=0, lease_token='', updated_at=? "
                "WHERE owner=? AND repo=? AND reply_comment_id=? AND status='running' AND lease_token=?",
                (
                    status,
                    error,
                    next_attempt_at,
                    now,
                    job.owner,
                    job.repo,
                    job.reply_comment_id,
                    job.lease_token,
                ),
            )
        )

    def list_thread_feedback(self, limit: int = 25) -> list[dict]:
        fields = (
            "owner",
            "repo",
            "pr_number",
            "finding_comment_id",
            "reply_comment_id",
            "status",
            "attempts",
            "last_error",
            "next_attempt_at",
            "updated_at",
        )
        sql = (
            f"SELECT {','.join(fields)} FROM mira_thread_feedback_jobs "
            "WHERE status<>'skipped' ORDER BY "
            "CASE status WHEN 'failed' THEN 0 WHEN 'running' THEN 1 WHEN 'pending' THEN 2 ELSE 3 END, "
            "updated_at DESC LIMIT ?"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(sql, (limit,)).fetchall()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql.replace("?", "%s"), (limit,))
                rows = cur.fetchall()
        jobs = [dict(zip(fields, row, strict=True)) for row in rows]
        for job in jobs:
            if job["reply_comment_id"] < 0:
                job["surface"] = "issue_comment"
                job["reply_comment_id"] = -job["reply_comment_id"]
        return jobs

    def cancel_review_job(self, job_id: int, *, reason: str = "cancelled_by_user") -> bool:
        return bool(
            self._update_review_jobs(
                "UPDATE mira_review_jobs SET status=CASE WHEN status='running' "
                "THEN 'cancelling' ELSE 'cancelled' END, deferred_full_reaudit=0, error=?, updated_at=? "
                "WHERE id=? AND status IN ('pending','running')",
                (reason, time.time(), job_id),
            )
        )

    def cancel_pr_review_jobs(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        reason: str,
        platform: str = "github",
    ) -> int:
        return self._update_review_jobs(
            "UPDATE mira_review_jobs SET status=CASE WHEN status IN ('running','cancelling') "
            "THEN 'cancelling' ELSE 'cancelled' END, error=?, updated_at=? "
            "WHERE platform=? AND owner=? AND repo=? AND pr_number=? "
            "AND snapshot_data='' AND (status IN ('pending','running') "
            "OR (status='cancelling' AND error='pr_reopen_requested'))",
            (reason, time.time(), platform, owner, repo, pr_number),
        )

    def complete_review_job_cancellation(self, job_id: int) -> None:
        self._complete_review_cancellations(job_id)

    def _complete_review_cancellations(self, job_id: int | None = None) -> None:
        # A ready/reopen webhook can arrive while the old inference is still
        # releasing its session. The queue only becomes claimable after cleanup.
        condition = " AND id=?" if job_id is not None else ""
        args = (time.time(), job_id) if job_id is not None else (time.time(),)
        self._update_review_jobs(
            "UPDATE mira_review_jobs SET "
            "status=CASE WHEN error='pr_reopen_requested' THEN 'pending' "
            "WHEN error='revision_replaced' THEN 'superseded' ELSE 'cancelled' END, "
            "attempts=CASE WHEN error='pr_reopen_requested' THEN 0 ELSE attempts END, "
            "capacity_deferrals=CASE WHEN error='pr_reopen_requested' THEN 0 ELSE capacity_deferrals END, "
            "blocked_coverage_stages=0, "
            "error=CASE WHEN error='pr_reopen_requested' THEN '' ELSE error END, "
            "updated_at=? WHERE status='cancelling'" + condition,
            args,
        )

    def resume_review_job(self, job_id: int) -> bool:
        now = time.time()
        scope = " AND historical=0" if review_limits.latest_only() else ""
        return bool(
            self._update_review_jobs(
                "UPDATE mira_review_jobs SET status='pending', attempts=0, capacity_deferrals=0, "
                "blocked_coverage_stages=0, error='', "
                "provider_used='', fallback_used=FALSE, models_attempted='', "
                f"next_attempt_at=?, updated_at=? WHERE id=? AND status='cancelled'{scope} "
                "AND (snapshot_data<>'' OR NOT EXISTS (SELECT 1 FROM mira_review_jobs newer "
                "WHERE newer.platform=mira_review_jobs.platform AND newer.owner=mira_review_jobs.owner "
                "AND newer.repo=mira_review_jobs.repo AND newer.pr_number=mira_review_jobs.pr_number "
                "AND newer.id>mira_review_jobs.id))",
                (now, now, job_id),
            )
        )

    def get_review_job_request(self, job_id: int) -> ReviewJob | None:
        sql = (
            "SELECT id,platform,owner,repo,pr_number,head_sha,pr_url,pr_title,"
            "installation_id,is_private,attempts,force_full_review,snapshot_data,historical,base_sha,publish_on_return,review_strategy,audit_generation "
            "FROM mira_review_jobs WHERE id=?"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(sql, (job_id,)).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql.replace("?", "%s"), (job_id,))
                row = cur.fetchone()
        return ReviewJob(*row) if row else None

    def get_review_job(self, job_id: int) -> ReviewJobStatus | None:
        """Return one queue item for an authenticated operational action."""
        for job in self.list_review_jobs(limit=500, prioritize_active=True):
            if job.id == job_id:
                return job
        return None

    def set_review_job_execution(
        self,
        job_id: int,
        *,
        provider_used: str,
        fallback_used: bool,
        models_attempted: str = "",
        audit_duration_ms: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        """Persist provider provenance and cumulative execution metrics."""
        # Provider names are a small allow-listed operational label (for
        # example ``claude-cli`` or ``codex-cli``), never a token or command.
        safe_provider = provider_used[:80]
        safe_models = models_attempted[:500]
        safe_duration = max(0, int(audit_duration_ms))
        safe_input_tokens = max(0, int(input_tokens))
        safe_output_tokens = max(0, int(output_tokens))
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE mira_review_jobs SET provider_used=?, fallback_used=?, "
                "models_attempted=?, audit_duration_ms=audit_duration_ms+?, "
                "input_tokens=input_tokens+?, output_tokens=output_tokens+?, updated_at=? "
                "WHERE id=? AND status='running'",
                (
                    safe_provider,
                    int(fallback_used),
                    safe_models,
                    safe_duration,
                    safe_input_tokens,
                    safe_output_tokens,
                    time.time(),
                    job_id,
                ),
            )
            self._sqlite_conn.commit()
            return
        with self._pg_cursor() as cur:
            cur.execute(
                "UPDATE mira_review_jobs SET provider_used=%s, fallback_used=%s, "
                "models_attempted=%s, audit_duration_ms=audit_duration_ms+%s, "
                "input_tokens=input_tokens+%s, output_tokens=output_tokens+%s, updated_at=%s "
                "WHERE id=%s AND status='running'",
                (
                    safe_provider,
                    fallback_used,
                    safe_models,
                    safe_duration,
                    safe_input_tokens,
                    safe_output_tokens,
                    time.time(),
                    job_id,
                ),
            )
        self._pg_commit()

    def set_review_job_ocr(
        self, job_id: int, *, status: str, version: str, duration_ms: int, error: str
    ) -> None:
        """Persist safe OCR provenance; prompts, paths and subprocess output stay out of the DB."""
        values = (
            status[:24],
            version[:120],
            max(0, int(duration_ms)),
            error[:120],
            time.time(),
            job_id,
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE mira_review_jobs SET ocr_status=?,ocr_version=?,ocr_duration_ms=?,ocr_error=?,updated_at=? WHERE id=? AND status='running'",
                values,
            )
            self._sqlite_conn.commit()
            return
        with self._pg_cursor() as cur:
            cur.execute(
                "UPDATE mira_review_jobs SET ocr_status=%s,ocr_version=%s,ocr_duration_ms=%s,ocr_error=%s,updated_at=%s WHERE id=%s AND status='running'",
                values,
            )
        self._pg_commit()

    def list_review_jobs(
        self, limit: int = 200, *, prioritize_active: bool = False
    ) -> list[ReviewJobStatus]:
        """Newest durable jobs for the authenticated operations dashboard."""
        bounded_limit = max(1, min(limit, 500))
        columns = (
            "id,platform,owner,repo,pr_number,head_sha,pr_url,pr_title,status,attempts,error,"
            "provider_used,fallback_used,models_attempted,audit_duration_ms,input_tokens,output_tokens,"
            "ocr_status,ocr_version,ocr_duration_ms,ocr_error,next_attempt_at,created_at,updated_at,base_sha,historical,review_strategy"
        )
        order = "created_at DESC, id DESC"
        if prioritize_active:
            order = (
                "CASE WHEN status IN ('running','cancelling') THEN 0 "
                "WHEN status='pending' THEN 1 ELSE 2 END, updated_at DESC, id DESC"
            )
            if review_limits.latest_only():
                order = (
                    "CASE WHEN historical=0 AND status IN ('running','cancelling') THEN 0 "
                    "WHEN historical=0 AND status='pending' THEN 1 ELSE 2 END, "
                    "MAX(updated_at) OVER (PARTITION BY platform,owner,repo,pr_number) DESC, "
                    "historical, updated_at DESC, id DESC"
                )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                f"SELECT {columns} FROM mira_review_jobs ORDER BY {order} LIMIT ?",
                (bounded_limit,),
            ).fetchall()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    f"SELECT {columns} FROM mira_review_jobs ORDER BY {order} LIMIT %s",
                    (bounded_limit,),
                )
                rows = cur.fetchall()
        return [
            ReviewJobStatus(
                id=int(row[0]),
                platform=row[1],
                owner=row[2],
                repo=row[3],
                pr_number=int(row[4]),
                head_sha=row[5],
                pr_url=row[6],
                pr_title=row[7],
                status=row[8],
                attempts=int(row[9]),
                error=row[10],
                provider_used=row[11],
                fallback_used=bool(row[12]),
                models_attempted=row[13],
                audit_duration_ms=int(row[14]),
                input_tokens=int(row[15]),
                output_tokens=int(row[16]),
                ocr_status=row[17],
                ocr_version=row[18],
                ocr_duration_ms=int(row[19]),
                ocr_error=row[20],
                next_attempt_at=float(row[21]),
                created_at=float(row[22]),
                updated_at=float(row[23]),
                base_sha=row[24],
                historical=bool(row[25]),
                review_strategy=row[26],
            )
            for row in rows
        ]

    # ── Settings ──

    def get_setting(self, key: str) -> str | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
            return row[0] if row else None
        with self._pg_cursor() as cur:
            cur.execute("SELECT value FROM settings WHERE key=%s", (key,))
            row = cur.fetchone()
            return row[0] if row else None

    def set_setting(self, key: str, value: str) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                    (key, value),
                )

    @property
    def setup_complete(self) -> bool:
        return self.get_setting("setup_complete") == "true"

    # JSON-blobbed under one settings row — schema doesn't churn when
    # ReviewConfig / FilterConfig grow new fields.
    _GLOBAL_OVERRIDES_KEY = "global_review_overrides"

    def get_global_review_overrides(self) -> dict[str, Any]:
        """Return the admin-set runtime overrides, or {} if none."""
        raw = self.get_setting(self._GLOBAL_OVERRIDES_KEY)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def set_global_review_overrides(self, overrides: dict[str, Any]) -> None:
        """Replace the admin-set runtime overrides. Pass `{}` to clear."""
        self.set_setting(self._GLOBAL_OVERRIDES_KEY, json.dumps(overrides))

    # Outbound webhooks live in their own settings row (not in the review
    # overrides blob) so their secret URLs never leak into the effective-config
    # dump returned by GET /api/admin/settings.
    _WEBHOOKS_KEY = "webhooks"

    def get_webhooks(self) -> list[dict[str, Any]]:
        """Return the configured outbound webhooks, or [] if none."""
        raw = self.get_setting(self._WEBHOOKS_KEY)
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    def set_webhooks(self, webhooks: list[dict[str, Any]]) -> None:
        """Replace the configured outbound webhooks. Pass `[]` to clear."""
        self.set_setting(self._WEBHOOKS_KEY, json.dumps(webhooks))

    def mark_setup_complete(self) -> None:
        self.set_setting("setup_complete", "true")

    # ── Global rules ──

    def list_global_rules(self) -> list[GlobalRule]:
        """List all global rules."""
        if self._backend == "sqlite":
            rows = self._sqlite_conn.execute(
                "SELECT id, title, content, enabled, created_at, updated_at "
                "FROM global_rules ORDER BY updated_at DESC"
            ).fetchall()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT id, title, content, enabled, created_at, updated_at "
                    "FROM global_rules ORDER BY updated_at DESC"
                )
                rows = cur.fetchall()
        return [
            GlobalRule(
                id=r[0],
                title=r[1],
                content=r[2],
                enabled=bool(r[3]),
                created_at=r[4] if isinstance(r[4], float) else r[4].timestamp() if r[4] else 0.0,
                updated_at=r[5] if isinstance(r[5], float) else r[5].timestamp() if r[5] else 0.0,
            )
            for r in rows
        ]

    def get_global_rule(self, rule_id: int) -> GlobalRule | None:
        if self._backend == "sqlite":
            row = self._sqlite_conn.execute(
                "SELECT id, title, content, enabled, created_at, updated_at "
                "FROM global_rules WHERE id = ?",
                (rule_id,),
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT id, title, content, enabled, created_at, updated_at "
                    "FROM global_rules WHERE id = %s",
                    (rule_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return GlobalRule(
            id=row[0],
            title=row[1],
            content=row[2],
            enabled=bool(row[3]),
            created_at=row[4]
            if isinstance(row[4], float)
            else row[4].timestamp()
            if row[4]
            else 0.0,
            updated_at=row[5]
            if isinstance(row[5], float)
            else row[5].timestamp()
            if row[5]
            else 0.0,
        )

    def upsert_global_rule(
        self,
        title: str,
        content: str,
        rule_id: int | None = None,
    ) -> GlobalRule:
        import time

        now = time.time()
        if self._backend == "sqlite":
            if rule_id:
                self._sqlite_conn.execute(
                    "UPDATE global_rules SET title=?, content=?, updated_at=? WHERE id=?",
                    (title, content, now, rule_id),
                )
                self._sqlite_conn.commit()
            else:
                cur = self._sqlite_conn.execute(
                    "INSERT INTO global_rules (title, content, enabled, created_at, updated_at) "
                    "VALUES (?, ?, 1, ?, ?)",
                    (title, content, now, now),
                )
                self._sqlite_conn.commit()
                rule_id = cur.lastrowid
        else:
            if rule_id:
                with self._pg_cursor() as cur:
                    cur.execute(
                        "UPDATE global_rules SET title=%s, content=%s, updated_at=NOW() WHERE id=%s",
                        (title, content, rule_id),
                    )
            else:
                with self._pg_cursor() as cur:
                    cur.execute(
                        "INSERT INTO global_rules (title, content, enabled) "
                        "VALUES (%s, %s, TRUE) RETURNING id",
                        (title, content),
                    )
                    rule_id = cur.fetchone()[0]
        return self.get_global_rule(rule_id)  # type: ignore[return-value]

    def delete_global_rule(self, rule_id: int) -> None:
        if self._backend == "sqlite":
            self._sqlite_conn.execute("DELETE FROM global_rules WHERE id=?", (rule_id,))
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("DELETE FROM global_rules WHERE id=%s", (rule_id,))

    def toggle_global_rule(self, rule_id: int) -> GlobalRule | None:
        if self._backend == "sqlite":
            self._sqlite_conn.execute(
                "UPDATE global_rules SET enabled = NOT enabled, updated_at = ? WHERE id = ?",
                ((__import__("time")).time(), rule_id),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE global_rules SET enabled = NOT enabled, updated_at = NOW() WHERE id = %s",
                    (rule_id,),
                )
        return self.get_global_rule(rule_id)

    def get_global_rules_text(self) -> list[str]:
        """Get enabled global rules as a list of formatted strings for prompt injection."""
        rules = self.list_global_rules()
        return [f"{r.title}: {r.content}" for r in rules if r.enabled][:20]

    # ── PR review progress ──

    def save_current_review_progress(
        self,
        job_id: int,
        base: str,
        head: str,
        progress: PRReviewProgress,
        platform: str = "github",
    ) -> bool:
        """Write paths and cursor together while the immutable job still owns the live pair."""
        key = (platform, progress.owner, progress.repo, progress.pr_number)
        sqlite = self._backend == "sqlite"
        with self._review_job_transaction(key) as cur:
            scope = (
                "SELECT 1 FROM mira_review_jobs WHERE id=? AND platform=? AND owner=? AND repo=? "
                "AND pr_number=? AND head_sha=? AND base_sha=? AND snapshot_data<>'' "
                "AND status='running' AND historical=0"
            )
            cur.execute(
                scope if sqlite else scope.replace("?", "%s") + " FOR UPDATE",
                (job_id, *key, head, base),
            )
            if not cur.fetchone():
                return False
            stamp = "?" if sqlite else "NOW()"
            query = (
                "INSERT INTO pr_review_progress(platform,owner,repo,pr_number,total_paths,reviewed_paths,"
                f"skipped_paths,chunk_index,last_reviewed_sha,updated_at) VALUES(?,?,?,?,?,?,?,?,?,{stamp}) "
                "ON CONFLICT(platform,owner,repo,pr_number) DO UPDATE SET "
                "total_paths=excluded.total_paths,reviewed_paths=excluded.reviewed_paths,"
                "skipped_paths=excluded.skipped_paths,chunk_index=excluded.chunk_index,"
                "last_reviewed_sha=excluded.last_reviewed_sha,updated_at=excluded.updated_at"
            )
            args = (
                *key,
                json.dumps(progress.total_paths),
                json.dumps(progress.reviewed_paths),
                json.dumps(progress.skipped_paths),
                progress.chunk_index,
                head,
            )
            cur.execute(
                query if sqlite else query.replace("?", "%s"),
                (*args, time.time()) if sqlite else args,
            )
            return True

    def upsert_pr_review_progress(
        self, progress: PRReviewProgress, platform: str = "github"
    ) -> None:
        """Insert or update progress for a single PR. Idempotent."""
        now = time.time()
        total = json.dumps(progress.total_paths)
        reviewed = json.dumps(progress.reviewed_paths)
        skipped = json.dumps(progress.skipped_paths)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO pr_review_progress "
                "(platform, owner, repo, pr_number, total_paths, reviewed_paths, "
                "skipped_paths, chunk_index, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(platform, owner, repo, pr_number) DO UPDATE SET "
                "total_paths=excluded.total_paths, "
                "reviewed_paths=excluded.reviewed_paths, "
                "skipped_paths=excluded.skipped_paths, "
                "chunk_index=excluded.chunk_index, "
                "updated_at=excluded.updated_at",
                (
                    platform,
                    progress.owner,
                    progress.repo,
                    progress.pr_number,
                    total,
                    reviewed,
                    skipped,
                    progress.chunk_index,
                    now,
                ),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO pr_review_progress "
                    "(platform, owner, repo, pr_number, total_paths, reviewed_paths, "
                    "skipped_paths, chunk_index, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
                    "ON CONFLICT (platform, owner, repo, pr_number) DO UPDATE SET "
                    "total_paths=EXCLUDED.total_paths, "
                    "reviewed_paths=EXCLUDED.reviewed_paths, "
                    "skipped_paths=EXCLUDED.skipped_paths, "
                    "chunk_index=EXCLUDED.chunk_index, "
                    "updated_at=NOW()",
                    (
                        platform,
                        progress.owner,
                        progress.repo,
                        progress.pr_number,
                        total,
                        reviewed,
                        skipped,
                        progress.chunk_index,
                    ),
                )

    def get_pr_review_progress(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        platform: str = "github",
    ) -> PRReviewProgress | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT total_paths, reviewed_paths, skipped_paths, chunk_index, updated_at "
                "FROM pr_review_progress WHERE platform=? AND owner=? AND repo=? AND pr_number=?",
                (platform, owner, repo, pr_number),
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT total_paths, reviewed_paths, skipped_paths, chunk_index, "
                    "EXTRACT(EPOCH FROM updated_at) "
                    "FROM pr_review_progress WHERE platform=%s AND owner=%s AND repo=%s AND pr_number=%s",
                    (platform, owner, repo, pr_number),
                )
                row = cur.fetchone()
        if not row:
            return None
        return PRReviewProgress(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            total_paths=json.loads(row[0]),
            reviewed_paths=json.loads(row[1]),
            skipped_paths=json.loads(row[2]),
            chunk_index=int(row[3]),
            updated_at=float(row[4] or 0),
        )

    def get_last_reviewed_sha(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        platform: str = "github",
    ) -> str:
        """Return the head SHA at the time of the last review on this PR.

        Empty string if there is no prior review (first round, or progress
        row never written) — callers should treat empty as "no previous SHA,
        do a full review."
        """
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT last_reviewed_sha FROM pr_review_progress "
                "WHERE platform=? AND owner=? AND repo=? AND pr_number=?",
                (platform, owner, repo, pr_number),
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT last_reviewed_sha FROM pr_review_progress "
                    "WHERE platform=%s AND owner=%s AND repo=%s AND pr_number=%s",
                    (platform, owner, repo, pr_number),
                )
                row = cur.fetchone()
        return str(row[0]) if row and row[0] else ""

    def set_last_reviewed_sha(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        sha: str,
        platform: str = "github",
    ) -> None:
        """Record the head SHA we just reviewed against. Round 2+ uses this
        as the base for the incremental diff.
        """
        if not sha:
            return
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO pr_review_progress "
                "(platform, owner, repo, pr_number, last_reviewed_sha, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(platform, owner, repo, pr_number) DO UPDATE SET "
                "last_reviewed_sha=excluded.last_reviewed_sha, "
                "updated_at=excluded.updated_at",
                (platform, owner, repo, pr_number, sha, now),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO pr_review_progress "
                    "(platform, owner, repo, pr_number, last_reviewed_sha, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, NOW()) "
                    "ON CONFLICT (platform, owner, repo, pr_number) DO UPDATE SET "
                    "last_reviewed_sha=EXCLUDED.last_reviewed_sha, "
                    "updated_at=NOW()",
                    (platform, owner, repo, pr_number, sha),
                )
            self._pg_commit()

    def delete_pr_review_progress(
        self, owner: str, repo: str, pr_number: int, platform: str = "github"
    ) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "DELETE FROM pr_review_progress WHERE platform=? AND owner=? AND repo=? AND pr_number=?",
                (platform, owner, repo, pr_number),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "DELETE FROM pr_review_progress WHERE platform=%s AND owner=%s AND repo=%s AND pr_number=%s",
                    (platform, owner, repo, pr_number),
                )

    # ── Contributors ──

    @property
    def _false_sql(self) -> str:
        """Boolean false literal for the active backend (SQLite stores 0/1)."""
        return "0" if self._backend == "sqlite" else "FALSE"

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        """Run a read-only SELECT written with ``?`` placeholders against
        either backend (``?`` → ``%s`` for Postgres). Read path only."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            return self._sqlite_conn.execute(sql, params).fetchall()
        with self._pg_cursor() as cur:
            cur.execute(sql.replace("?", "%s"), params)
            return cur.fetchall()

    def _exec(self, sql: str, params: tuple = ()) -> None:
        """Run a write written with ``?`` placeholders + lowercase ``excluded``
        (both work on either backend) against the active backend."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(sql, params)
            self._sqlite_conn.commit()
            return
        # An arbitrary write might have committed before a transport failure.
        # Refresh before sending it, but do not replay a statement on error.
        with self._pg_cursor(retry_queries=False) as cur:
            cur.execute(sql.replace("?", "%s"), params)
        self._pg_commit()

    def upsert_contributor(
        self,
        provider: str,
        external_login: str,
        *,
        external_id: int = 0,
        display_name: str = "",
        avatar_url: str = "",
        is_bot: bool = False,
    ) -> Contributor:
        """Insert or update a contributor keyed by (provider, login).

        Non-empty metadata wins on conflict so a sparse webhook update (no
        avatar/display name) never clobbers a richer backfilled row.
        """
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO contributors "
                "(provider, external_login, external_id, display_name, avatar_url, is_bot, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, external_login) DO UPDATE SET "
                "external_id=CASE WHEN excluded.external_id>0 THEN excluded.external_id ELSE contributors.external_id END, "
                "display_name=CASE WHEN excluded.display_name!='' THEN excluded.display_name ELSE contributors.display_name END, "
                "avatar_url=CASE WHEN excluded.avatar_url!='' THEN excluded.avatar_url ELSE contributors.avatar_url END, "
                "is_bot=excluded.is_bot, updated_at=excluded.updated_at",
                (
                    provider,
                    external_login,
                    external_id,
                    display_name,
                    avatar_url,
                    int(is_bot),
                    now,
                    now,
                ),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor(retry_queries=False) as cur:
                cur.execute(
                    "INSERT INTO contributors "
                    "(provider, external_login, external_id, display_name, avatar_url, is_bot, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT(provider, external_login) DO UPDATE SET "
                    "external_id=CASE WHEN EXCLUDED.external_id>0 THEN EXCLUDED.external_id ELSE contributors.external_id END, "
                    "display_name=CASE WHEN EXCLUDED.display_name!='' THEN EXCLUDED.display_name ELSE contributors.display_name END, "
                    "avatar_url=CASE WHEN EXCLUDED.avatar_url!='' THEN EXCLUDED.avatar_url ELSE contributors.avatar_url END, "
                    "is_bot=EXCLUDED.is_bot, updated_at=EXCLUDED.updated_at",
                    (
                        provider,
                        external_login,
                        external_id,
                        display_name,
                        avatar_url,
                        is_bot,
                        now,
                        now,
                    ),
                )
        contributor = self.get_contributor_by_login(provider, external_login)
        assert contributor is not None  # just upserted
        return contributor

    def get_contributor_by_login(self, provider: str, external_login: str) -> Contributor | None:
        rows = self._rows(
            "SELECT id, provider, external_login, external_id, display_name, avatar_url, "
            "is_bot, created_at, updated_at FROM contributors WHERE provider=? AND external_login=?",
            (provider, external_login),
        )
        if not rows:
            return None
        r = rows[0]
        return Contributor(
            id=r[0],
            provider=r[1],
            external_login=r[2],
            external_id=r[3] or 0,
            display_name=r[4] or "",
            avatar_url=r[5] or "",
            is_bot=bool(r[6]),
            created_at=r[7] or 0.0,
            updated_at=r[8] or 0.0,
        )

    def record_contribution(
        self,
        contributor_id: int,
        owner: str,
        repo: str,
        kind: str,
        external_key: str,
        *,
        event_at: float,
        pr_number: int = 0,
        title: str = "",
        additions: int = 0,
        deletions: int = 0,
        changed_files: int = 0,
        merged: bool = False,
    ) -> bool:
        """Record one contribution event idempotently.

        Returns True only when a new row was inserted (the daily rollup is
        bumped exactly once per unique event, so backfill re-runs and
        overlapping webhooks never inflate the heatmap). On a duplicate the
        mutable metadata (title/additions/...) is refreshed in place — this is
        how a PR ``synchronize`` that grows the diff updates without
        double-counting.
        """
        if kind not in _CONTRIB_KIND_COLUMNS:
            raise ValueError(f"unknown contribution kind: {kind!r}")
        col = _CONTRIB_KIND_COLUMNS[kind]
        day = _epoch_to_day(event_at)
        now = time.time()
        insert_sql = (
            "INSERT INTO contributions "
            "(contributor_id, owner, repo, kind, external_key, pr_number, title, "
            "additions, deletions, changed_files, merged, event_at, event_day, created_at) "
            "VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}) "
            "ON CONFLICT(owner, repo, kind, external_key) DO NOTHING"
        )
        update_sql = (
            "UPDATE contributions SET title={p}, additions={p}, deletions={p}, "
            "changed_files={p}, merged={p} "
            "WHERE owner={p} AND repo={p} AND kind={p} AND external_key={p}"
        )
        rollup_sql = (
            f"INSERT INTO contribution_days (contributor_id, day, {col}, total) "
            "VALUES ({p}, {p}, 1, 1) "
            f"ON CONFLICT(contributor_id, day) DO UPDATE SET {col}=contribution_days.{col}+1, "
            "total=contribution_days.total+1"
        )
        insert_params = (
            contributor_id,
            owner,
            repo,
            kind,
            external_key,
            pr_number,
            title,
            additions,
            deletions,
            changed_files,
            merged,
            event_at,
            day,
            now,
        )
        update_params = (
            title,
            additions,
            deletions,
            changed_files,
            merged,
            owner,
            repo,
            kind,
            external_key,
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            # SQLite stores booleans as 0/1.
            ins = (*insert_params[:10], int(merged), *insert_params[11:])
            upd = (
                title,
                additions,
                deletions,
                changed_files,
                int(merged),
                owner,
                repo,
                kind,
                external_key,
            )
            cur = self._sqlite_conn.execute(insert_sql.format(p="?"), ins)
            inserted = cur.rowcount == 1
            if inserted:
                self._sqlite_conn.execute(rollup_sql.format(p="?"), (contributor_id, day))
            else:
                self._sqlite_conn.execute(update_sql.format(p="?"), upd)
            self._sqlite_conn.commit()
            return inserted
        with self._pg_cursor(retry_queries=False) as cur:
            cur.execute(insert_sql.format(p="%s"), insert_params)
            inserted = cur.rowcount == 1
            if inserted:
                cur.execute(rollup_sql.format(p="%s"), (contributor_id, day))
            else:
                cur.execute(update_sql.format(p="%s"), update_params)
        self._pg_commit()
        return inserted

    def record_contribution_for_login(
        self,
        provider: str,
        login: str,
        owner: str,
        repo: str,
        kind: str,
        external_key: str,
        *,
        event_at: float,
        external_id: int = 0,
        display_name: str = "",
        avatar_url: str = "",
        is_bot: bool = False,
        pr_number: int = 0,
        title: str = "",
        additions: int = 0,
        deletions: int = 0,
        changed_files: int = 0,
        merged: bool = False,
    ) -> bool:
        """Upsert the contributor then record the event. Single call site shared
        by the webhook handlers and the backfill, which is what keeps the two
        paths idempotent against each other."""
        contributor = self.upsert_contributor(
            provider,
            login,
            external_id=external_id,
            display_name=display_name,
            avatar_url=avatar_url,
            is_bot=is_bot,
        )
        return self.record_contribution(
            contributor.id,
            owner,
            repo,
            kind,
            external_key,
            event_at=event_at,
            pr_number=pr_number,
            title=title,
            additions=additions,
            deletions=deletions,
            changed_files=changed_files,
            merged=merged,
        )

    # Whitelisted sort -> aggregate ORDER BY expression. Full expressions
    # (not output aliases) so it works on both SQLite and Postgres.
    _CONTRIB_SORTS = {
        "commits": "SUM(CASE WHEN co.kind='commit' THEN 1 ELSE 0 END) DESC",
        "prs": "(SUM(CASE WHEN co.kind='pr_opened' THEN 1 ELSE 0 END) "
        "+ SUM(CASE WHEN co.kind='pr_merged' THEN 1 ELSE 0 END)) DESC",
        "reviews": "SUM(CASE WHEN co.kind='review' THEN 1 ELSE 0 END) DESC",
        "recent": "MAX(co.event_at) DESC",
        "additions": "SUM(co.additions) DESC",
    }

    def list_contributors(
        self,
        sort: str = "commits",
        since: float | None = None,
        include_bots: bool = False,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Cross-repo leaderboard: one aggregated row per contributor."""
        order = self._CONTRIB_SORTS.get(sort, self._CONTRIB_SORTS["commits"])
        params: list[Any] = []
        join_cond = "co.contributor_id = c.id"
        if since is not None:
            join_cond += " AND co.event_at >= ?"
            params.append(since)
        where = "" if include_bots else f"WHERE c.is_bot = {self._false_sql}"
        having = "HAVING COUNT(co.id) > 0" if since is not None else ""
        params.append(limit)
        sql = (
            "SELECT c.id, c.provider, c.external_login, c.display_name, c.avatar_url, c.is_bot, "
            "SUM(CASE WHEN co.kind='pr_opened' THEN 1 ELSE 0 END) AS prs_opened, "
            "SUM(CASE WHEN co.kind='pr_merged' THEN 1 ELSE 0 END) AS prs_merged, "
            "SUM(CASE WHEN co.kind='commit' THEN 1 ELSE 0 END) AS commits, "
            "SUM(CASE WHEN co.kind='review' THEN 1 ELSE 0 END) AS reviews, "
            "COALESCE(SUM(co.additions), 0) AS additions, "
            "COALESCE(SUM(co.deletions), 0) AS deletions, "
            "MAX(co.event_at) AS last_active, "
            "COUNT(DISTINCT co.owner || '/' || co.repo) AS repos_touched "
            f"FROM contributors c LEFT JOIN contributions co ON {join_cond} "
            f"{where} "
            "GROUP BY c.id, c.provider, c.external_login, c.display_name, c.avatar_url, c.is_bot "
            f"{having} ORDER BY {order} LIMIT ?"
        )
        rows = self._rows(sql, tuple(params))
        return [
            {
                "id": r[0],
                "provider": r[1],
                "login": r[2],
                "display_name": r[3] or "",
                "avatar_url": r[4] or "",
                "is_bot": bool(r[5]),
                "prs_opened": int(r[6] or 0),
                "prs_merged": int(r[7] or 0),
                "commits": int(r[8] or 0),
                "reviews": int(r[9] or 0),
                "additions": int(r[10] or 0),
                "deletions": int(r[11] or 0),
                "last_active": (float(r[12]) if r[12] else None),
                "repos_touched": int(r[13] or 0),
            }
            for r in rows
        ]

    def aggregate_contributions(
        self, start: float, end: float, include_bots: bool = False
    ) -> dict[str, Any]:
        """Org-wide contribution counts in the half-open window [start, end).

        Powers period-over-period trend widgets (this week vs last week)."""
        where = "WHERE co.event_at >= ? AND co.event_at < ?"
        if not include_bots:
            where += f" AND c.is_bot = {self._false_sql}"
        rows = self._rows(
            "SELECT "
            "SUM(CASE WHEN co.kind='commit' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN co.kind='pr_opened' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN co.kind='pr_merged' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN co.kind='review' THEN 1 ELSE 0 END), "
            "COALESCE(SUM(co.additions), 0), "
            "COUNT(DISTINCT co.contributor_id) "
            "FROM contributions co JOIN contributors c ON c.id = co.contributor_id "
            f"{where}",
            (start, end),
        )
        r = rows[0] if rows else (0, 0, 0, 0, 0, 0)
        return {
            "commits": int(r[0] or 0),
            "prs_opened": int(r[1] or 0),
            "prs_merged": int(r[2] or 0),
            "reviews": int(r[3] or 0),
            "additions": int(r[4] or 0),
            "contributors": int(r[5] or 0),
        }

    def get_contributor_days(
        self, contributor_id: int, start_day: str, end_day: str
    ) -> list[ContributionDay]:
        """Daily rollup rows in [start_day, end_day] (inclusive) — the heatmap."""
        rows = self._rows(
            "SELECT day, commits, prs_opened, prs_merged, reviews, total "
            "FROM contribution_days WHERE contributor_id=? AND day>=? AND day<=? ORDER BY day",
            (contributor_id, start_day, end_day),
        )
        return [
            ContributionDay(
                day=r[0],
                commits=int(r[1] or 0),
                prs_opened=int(r[2] or 0),
                prs_merged=int(r[3] or 0),
                reviews=int(r[4] or 0),
                total=int(r[5] or 0),
            )
            for r in rows
        ]

    def get_contributor_repo_breakdown(
        self, contributor_id: int, since: float | None = None
    ) -> list[dict[str, Any]]:
        """Per-repo activity counts for one contributor (where they contribute)."""
        params: list[Any] = [contributor_id]
        since_clause = ""
        if since is not None:
            since_clause = " AND event_at >= ?"
            params.append(since)
        rows = self._rows(
            "SELECT owner, repo, "
            "SUM(CASE WHEN kind='commit' THEN 1 ELSE 0 END) AS commits, "
            "SUM(CASE WHEN kind='pr_opened' THEN 1 ELSE 0 END) AS prs_opened, "
            "SUM(CASE WHEN kind='pr_merged' THEN 1 ELSE 0 END) AS prs_merged, "
            "SUM(CASE WHEN kind='review' THEN 1 ELSE 0 END) AS reviews "
            f"FROM contributions WHERE contributor_id=?{since_clause} "
            "GROUP BY owner, repo ORDER BY commits DESC, prs_merged DESC",
            tuple(params),
        )
        return [
            {
                "owner": r[0],
                "repo": r[1],
                "commits": int(r[2] or 0),
                "prs_opened": int(r[3] or 0),
                "prs_merged": int(r[4] or 0),
                "reviews": int(r[5] or 0),
            }
            for r in rows
        ]

    def get_contributor_totals(
        self, contributor_id: int, since: float | None = None
    ) -> dict[str, Any]:
        """Aggregate totals for one contributor across all repos."""
        params: list[Any] = [contributor_id]
        since_clause = ""
        if since is not None:
            since_clause = " AND event_at >= ?"
            params.append(since)
        rows = self._rows(
            "SELECT "
            "SUM(CASE WHEN kind='pr_opened' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='pr_merged' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='commit' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='review' THEN 1 ELSE 0 END), "
            "COALESCE(SUM(additions), 0), COALESCE(SUM(deletions), 0), "
            "MAX(event_at), COUNT(DISTINCT owner || '/' || repo) "
            f"FROM contributions WHERE contributor_id=?{since_clause}",
            tuple(params),
        )
        r = rows[0] if rows else (0, 0, 0, 0, 0, 0, None, 0)
        return {
            "prs_opened": int(r[0] or 0),
            "prs_merged": int(r[1] or 0),
            "commits": int(r[2] or 0),
            "reviews": int(r[3] or 0),
            "additions": int(r[4] or 0),
            "deletions": int(r[5] or 0),
            "last_active": (float(r[6]) if r[6] else None),
            "repos_touched": int(r[7] or 0),
        }

    # ── Review insights (pull_requests + pr_reviewers) ──

    def upsert_pull_request(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        author: str = "",
        title: str = "",
        url: str = "",
        state: str = "open",
        draft: bool = False,
        created_at: float = 0.0,
        updated_at: float = 0.0,
        merged_at: float = 0.0,
        closed_at: float = 0.0,
    ) -> None:
        """Insert/update a PR's lifecycle row. Never clears first_review_at
        (set separately) or an earlier created_at."""
        self._exec(
            "INSERT INTO pull_requests "
            "(owner, repo, number, author, title, url, state, draft, "
            "created_at, updated_at, merged_at, closed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner, repo, number) DO UPDATE SET "
            "author=CASE WHEN excluded.author!='' THEN excluded.author ELSE pull_requests.author END, "
            "title=CASE WHEN excluded.title!='' THEN excluded.title ELSE pull_requests.title END, "
            "url=CASE WHEN excluded.url!='' THEN excluded.url ELSE pull_requests.url END, "
            "state=excluded.state, draft=excluded.draft, updated_at=excluded.updated_at, "
            "created_at=CASE WHEN pull_requests.created_at=0 THEN excluded.created_at ELSE pull_requests.created_at END, "
            "merged_at=CASE WHEN excluded.merged_at>0 THEN excluded.merged_at ELSE pull_requests.merged_at END, "
            "closed_at=CASE WHEN excluded.closed_at>0 THEN excluded.closed_at ELSE pull_requests.closed_at END",
            (
                owner,
                repo,
                number,
                author,
                title,
                url,
                state,
                int(draft),
                created_at,
                updated_at,
                merged_at,
                closed_at,
            ),
        )

    def set_pr_first_review(self, owner: str, repo: str, number: int, ts: float) -> None:
        """Record the earliest review time on a PR (no-op if an earlier one exists)."""
        if ts <= 0:
            return
        self._exec(
            "UPDATE pull_requests SET first_review_at=? "
            "WHERE owner=? AND repo=? AND number=? AND (first_review_at=0 OR ?<first_review_at)",
            (ts, owner, repo, number, ts),
        )

    def upsert_pr_reviewer(
        self,
        owner: str,
        repo: str,
        number: int,
        reviewer: str,
        *,
        requested_at: float = 0.0,
        responded_at: float = 0.0,
        state: str = "",
        bare_approval: int = 0,
    ) -> None:
        """Merge a review request and/or a review into the (PR, reviewer) row:
        keeps the earliest request + earliest response, and the latest state.

        ``bare_approval`` (rubber-stamp flag) is only updated on a review-
        recording call (``responded_at>0``), so a later bare review-*request*
        upsert never clobbers a recorded classification."""
        self._exec(
            "INSERT INTO pr_reviewers "
            "(owner, repo, pr_number, reviewer, requested_at, responded_at, state, bare_approval) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner, repo, pr_number, reviewer) DO UPDATE SET "
            "requested_at=CASE "
            "  WHEN pr_reviewers.requested_at=0 THEN excluded.requested_at "
            "  WHEN excluded.requested_at>0 AND excluded.requested_at<pr_reviewers.requested_at THEN excluded.requested_at "
            "  ELSE pr_reviewers.requested_at END, "
            "responded_at=CASE "
            "  WHEN excluded.responded_at=0 THEN pr_reviewers.responded_at "
            "  WHEN pr_reviewers.responded_at=0 OR excluded.responded_at<pr_reviewers.responded_at THEN excluded.responded_at "
            "  ELSE pr_reviewers.responded_at END, "
            "state=CASE WHEN excluded.state!='' THEN excluded.state ELSE pr_reviewers.state END, "
            "bare_approval=CASE WHEN excluded.responded_at>0 THEN excluded.bare_approval ELSE pr_reviewers.bare_approval END",
            (owner, repo, number, reviewer, requested_at, responded_at, state, bare_approval),
        )

    def remove_pr_reviewer(self, owner: str, repo: str, number: int, reviewer: str) -> None:
        """Drop a review request (review_request_removed) only if unanswered."""
        self._exec(
            "DELETE FROM pr_reviewers WHERE owner=? AND repo=? AND pr_number=? "
            "AND reviewer=? AND responded_at=0",
            (owner, repo, number, reviewer),
        )

    def get_open_pull_requests(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT owner, repo, number, author, title, url, draft, "
            "created_at, updated_at, first_review_at "
            "FROM pull_requests WHERE state='open' ORDER BY created_at ASC"
        )
        return [
            {
                "owner": r[0],
                "repo": r[1],
                "number": r[2],
                "author": r[3],
                "title": r[4],
                "url": r[5],
                "draft": bool(r[6]),
                "created_at": r[7] or 0.0,
                "updated_at": r[8] or 0.0,
                "first_review_at": r[9] or 0.0,
            }
            for r in rows
        ]

    def get_open_pr_reviewers(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT r.owner, r.repo, r.pr_number, r.reviewer, r.requested_at, r.responded_at, r.state "
            "FROM pr_reviewers r JOIN pull_requests p "
            "ON p.owner=r.owner AND p.repo=r.repo AND p.number=r.pr_number "
            "WHERE p.state='open'"
        )
        return [
            {
                "owner": r[0],
                "repo": r[1],
                "number": r[2],
                "reviewer": r[3],
                "requested_at": r[4] or 0.0,
                "responded_at": r[5] or 0.0,
                "state": r[6] or "",
            }
            for r in rows
        ]

    def get_reviewer_activity_rows(self) -> list[dict[str, Any]]:
        """All (reviewer, request/response times, PR state) rows — for the
        responsiveness/bottleneck stats, aggregated in Python."""
        rows = self._rows(
            "SELECT r.reviewer, r.requested_at, r.responded_at, p.state, r.state, r.bare_approval "
            "FROM pr_reviewers r JOIN pull_requests p "
            "ON p.owner=r.owner AND p.repo=r.repo AND p.number=r.pr_number"
        )
        return [
            {
                "reviewer": r[0],
                "requested_at": r[1] or 0.0,
                "responded_at": r[2] or 0.0,
                "pr_state": r[3],
                "review_state": r[4] or "",
                "bare_approval": int(r[5] or 0),
            }
            for r in rows
        ]

    def get_throughput_rows(self) -> list[dict[str, Any]]:
        """(created_at, first_review_at, merged_at) for every PR — medians
        computed in Python so it works the same on SQLite and Postgres."""
        rows = self._rows("SELECT created_at, first_review_at, merged_at FROM pull_requests")
        return [
            {"created_at": r[0] or 0.0, "first_review_at": r[1] or 0.0, "merged_at": r[2] or 0.0}
            for r in rows
        ]

    def get_merged_pr_quality(self, start: float, end: float) -> list[dict[str, Any]]:
        """For PRs merged in [start, end): whether they were reviewed and whether
        a human approved — for the 'humans approve + merge' health signal."""
        rows = self._rows(
            "SELECT p.created_at, p.merged_at, p.first_review_at, "
            "CASE WHEN EXISTS (SELECT 1 FROM pr_reviewers r "
            "  WHERE r.owner=p.owner AND r.repo=p.repo AND r.pr_number=p.number "
            "  AND r.state='approved') THEN 1 ELSE 0 END "
            "FROM pull_requests p WHERE p.merged_at >= ? AND p.merged_at < ?",
            (start, end),
        )
        return [
            {
                "created_at": r[0] or 0.0,
                "merged_at": r[1] or 0.0,
                "first_review_at": r[2] or 0.0,
                "approved": bool(r[3]),
            }
            for r in rows
        ]

    def close(self) -> None:
        if self._sqlite_conn:
            self._sqlite_conn.close()
        if self._pg_conn:
            self._pg_conn.close()
