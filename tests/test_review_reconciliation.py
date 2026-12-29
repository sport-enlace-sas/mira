"""A missed webhook must not lose, duplicate or rewind a GitHub review."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.config import MiraConfig, ReviewConfig
from mira.platforms.github import webhook
from tests import test_review_admission as admission

version_db = admission.version_db
PR = admission.PR
B = replace(PR, head_sha=admission.HEAD_B)
C = replace(PR, head_sha=admission.HEAD_C)


def pull(info, **changes):
    repo = {"full_name": "acme/repo", "fork": False, "private": True}
    return {
        "number": info.number,
        "title": info.title,
        "body": "",
        "user": {"login": "dev"},
        "state": "open",
        "draft": False,
        "merged": False,
        "labels": [],
        "head": {"sha": info.head_sha, "ref": info.head_branch, "repo": repo},
        "base": {"sha": info.base_sha, "ref": info.base_branch, "repo": repo},
        "updated_at": datetime.now(UTC).isoformat(),
        **changes,
    }


def jobs_under_test(db):
    return [job for job in db.list_review_jobs() if job.pr_number != 900]


@pytest.fixture
def monitored(version_db, monkeypatch):
    from mira.platforms.github import reconciliation

    db = version_db
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    monkeypatch.delenv("MIRA_LIVE_TRIAL_ID", raising=False)
    monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "1")
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    config = MiraConfig(review=ReviewConfig(exact_coverage=True, exact_review_strategy="v4"))
    monkeypatch.setattr(webhook, "load_config", lambda: config)
    db.register_repo("acme", "repo", 20)
    # Seed an unrelated completed automatic review from this installation.
    assert admission.enqueue(db, replace(PR, number=900))
    db.finish_review_job(db.claim_next_review_job().id)
    assert admission.enqueue(db, PR)
    auth = SimpleNamespace(
        list_recent_pulls=AsyncMock(return_value=[pull(B)]),
        get_pull=AsyncMock(return_value=pull(B)),
        get_bot_identity=AsyncMock(return_value="review-app"),
    )
    return db, auth, config, reconciliation.ReviewReconciler(db, auth, "mira")


async def test_recovers_missing_head_and_base_once_without_resetting_progress(monitored):
    db, auth, config, scanner = monitored
    old = db.claim_next_review_job()
    db.finish_review_job(old.id)
    assert await scanner.poll() == 1
    live = db.claim_next_review_job()
    assert (live.head_sha, live.base_sha, live.review_strategy) == (B.head_sha, B.base_sha, "v4")
    assert json.loads(live.snapshot_data)["head_branch"] == B.head_branch
    assert await scanner.poll() == 0
    assert db.get_review_job_request(live.id) == live
    db.finish_review_job(live.id)
    assert await scanner.poll() == 0
    auth.get_pull.assert_awaited_once_with(20, "acme", "repo", PR.number)
    moved = pull(replace(B, base_sha=admission.BASE_B, base_branch="release"))
    auth.list_recent_pulls.return_value = [moved]
    auth.get_pull.return_value = moved
    assert await scanner.poll() == 1
    assert db.claim_next_review_job().base_sha == admission.BASE_B
    assert db.get_review_job(live.id).status == "completed"


async def test_recovers_first_missing_event_only_for_previously_monitored_installations(monitored):
    db, auth, config, scanner = monitored
    db.register_repo("acme", "untouched", 20)
    db.register_repo("acme", "gitlab", 20, platform="gitlab")
    db.register_repo("acme", "reinstalled", 200)
    assert admission.enqueue(db, replace(PR, repo="reinstalled"))
    first = pull(replace(B, number=1554))
    auth.list_recent_pulls.return_value = [first]
    auth.get_pull.return_value = first
    assert await scanner.poll() == 1
    assert await scanner.poll() == 0
    assert {call.args[:3] for call in auth.list_recent_pulls.await_args_list} == {
        (20, "acme", "repo")
    }
    auth.get_pull.assert_awaited_once_with(20, "acme", "repo", 1554)
    assert db._rows("SELECT version_time FROM mira_review_jobs WHERE pr_number=1554") == [
        (datetime.fromisoformat(first["updated_at"]).timestamp(),)
    ]


async def test_rechecks_live_head_and_rejects_a_stale_read_racing_a_webhook(monitored):
    db, auth, config, scanner = monitored

    async def delivered(*_):
        assert admission.enqueue(db, C, 200)
        return pull(B)

    auth.get_pull.side_effect = delivered
    assert await scanner.poll() == 0
    assert db.claim_next_review_job().head_sha == C.head_sha
    assert len(jobs_under_test(db)) == 2


async def test_rechecks_pause_draft_author_fork_and_age_without_touching_queue(monitored):
    db, auth, config, scanner = monitored
    stale = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    for change in (
        {"state": "closed"},
        {"draft": True},
        {"merged": True},
        {"head": {"sha": C.head_sha, "repo": {"fork": True, "full_name": "fork/repo"}}},
        {"body": "@review-app ignore"},
        {"body": "@Mira ignore"},
        {"labels": [{"name": "mira-paused"}]},
        {"labels": None},
        {"user": {"login": "mira[bot]"}},
        {"updated_at": stale},
        {"updated_at": ""},
        {"base": {}},
    ):
        auth.get_pull.return_value = pull(B, **change)
        assert await scanner.poll() == 0, change
    auth.list_recent_pulls.return_value = [pull(B, updated_at=stale)]
    auth.get_pull.reset_mock()
    assert await scanner.poll() == 0
    auth.get_pull.assert_not_awaited()
    assert db.claim_next_review_job().head_sha == PR.head_sha


async def test_cancellation_and_uninstall_during_lookup_are_authoritative(monitored):
    db, auth, config, scanner = monitored
    original = db.claim_next_review_job()

    async def cancel(*_):
        assert db.cancel_review_job(original.id)
        return pull(B)

    auth.get_pull.side_effect = cancel
    assert await scanner.poll() == 0
    db.complete_review_job_cancellation(original.id)
    auth.get_pull.side_effect = None
    assert await scanner.poll() == 0
    assert db.get_review_job(original.id).error == "cancelled_by_user"
    assert len(jobs_under_test(db)) == 1

    first = pull(replace(B, number=1554))
    auth.list_recent_pulls.return_value = [first]

    async def remove(*_):
        db.delete_repo("acme", "repo")
        return first

    auth.get_pull.side_effect = remove
    assert await scanner.poll() == 0
    assert len(jobs_under_test(db)) == 1


async def test_no_discovery_when_scaling_or_automatic_review_is_disabled(monitored, monkeypatch):
    db, auth, config, scanner = monitored
    config.review.review_on_synchronize = False
    assert await scanner.poll() == 0
    config.review.review_on_synchronize = True
    monkeypatch.setenv("MIRA_DYNAMIC_SCALING", "0")
    assert await scanner.poll() == 0
    auth.list_recent_pulls.assert_not_awaited()


async def test_bounded_poll_checks_later_candidates_even_after_repeated_misses(monitored):
    db, auth, config, scanner = monitored
    pulls = [pull(replace(B, number=number)) for number in range(10, 20)]
    auth.list_recent_pulls.return_value = pulls

    async def delayed(*args):
        return pulls[-1] if args[-1] == 19 else None

    auth.get_pull.side_effect = delayed
    assert await scanner.poll() == 0
    assert auth.get_pull.await_count == 4
    assert await scanner.poll() == 0
    assert await scanner.poll() == 1
    assert auth.get_pull.await_count <= 12
    assert {j.pr_number for j in jobs_under_test(db)} == {PR.number, 19}


async def test_rate_limits_pause_polls_and_mark_github_unhealthy(monitored, monkeypatch):
    import httpx

    from mira.platforms.github import reconciliation

    db, auth, config, scanner = monitored
    now = 12345.0
    monkeypatch.setattr(reconciliation, "_retry_at", 0.0)
    monkeypatch.setattr(reconciliation, "monotonic", lambda: now)
    request = httpx.Request("GET", "https://api.github.com/repos/acme/repo/pulls")
    response = httpx.Response(429, request=request, headers={"Retry-After": "180"})
    auth.list_recent_pulls.side_effect = httpx.HTTPStatusError(
        "Rate limited", request=request, response=response
    )
    assert await scanner.poll() == 0
    assert not reconciliation.github_healthy()
    auth.list_recent_pulls.side_effect = None
    now += 121
    assert await scanner.poll() == 0
    assert auth.list_recent_pulls.await_count == 1
    now += 60
    assert reconciliation.github_healthy()
    assert await scanner.poll() == 1


async def test_recovery_live_response_is_authoritative_and_can_skip_a_listed_head(monitored):
    db, auth, config, scanner = monitored
    auth.get_pull.return_value = pull(C)
    assert await scanner.poll() == 1
    assert db.claim_next_review_job().head_sha == C.head_sha
    assert {j.head_sha for j in jobs_under_test(db)} == {PR.head_sha, C.head_sha}


async def test_live_return_to_a_displaced_pair_resumes_original_job_only(monitored):
    db, auth, config, scanner = monitored
    original = db.claim_next_review_job()
    assert admission.enqueue(db, B, 101)
    db.complete_review_job_cancellation(original.id)
    assert db.get_review_job(original.id).status == "superseded"
    auth.list_recent_pulls.return_value = [pull(PR)]
    auth.get_pull.return_value = pull(PR)
    assert await scanner.poll() == 1
    assert await scanner.poll() == 0
    restored = db.claim_next_review_job()
    assert restored.id == original.id
    assert restored.snapshot_data == original.snapshot_data
    assert restored.audit_generation == original.audit_generation
    assert len(jobs_under_test(db)) == 2
    assert db.claim_next_review_job() is None


async def test_a_webhook_during_the_list_read_wins_over_stale_github_data(monitored):
    db, auth, config, scanner = monitored

    async def delivered(*_, **kwargs):
        assert admission.enqueue(db, C, 200)
        return [pull(B)]

    auth.list_recent_pulls.side_effect = delivered
    assert await scanner.poll() == 0
    assert db.claim_next_review_job().head_sha == C.head_sha
    assert len(jobs_under_test(db)) == 2


async def test_list_recent_pulls_never_follows_links_or_discovers_installations(monkeypatch):
    import httpx

    from mira.platforms.github import auth

    app = auth.GitHubAppAuth("1", "")
    token = AsyncMock(return_value="synthetic")
    monkeypatch.setattr(app, "get_installation_token", token)
    request = httpx.Request("GET", "https://api.github.com/repos/acme/repo/pulls")
    response = httpx.Response(
        200,
        request=request,
        json=[pull(PR)],
        headers={"Link": '<https://other.invalid>; rel="next"'},
    )
    get = AsyncMock(return_value=response)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert await app.list_recent_pulls(20, "acme", "repo", page=2) == response.json()
    token.assert_awaited_once_with(20)
    get.assert_awaited_once_with(
        f"{auth._GITHUB_API_URL}/repos/acme/repo/pulls",
        params={
            "state": "open",
            "sort": "updated",
            "direction": "desc",
            "per_page": 100,
            "page": 2,
        },
        headers={"Authorization": "Bearer synthetic"},
    )


async def test_recent_event_beyond_first_page_and_old_six_hour_window_recovers(monitored):
    db, auth, config, scanner = monitored
    yesterday = (datetime.now(UTC) - timedelta(hours=26)).isoformat()
    first = pull(replace(B, number=1554), updated_at=yesterday)
    auth.list_recent_pulls.side_effect = [
        [pull(replace(B, number=n), draft=True) for n in range(100, 200)],
        [first],
    ]
    auth.get_pull.return_value = first
    assert await scanner.poll() == 0
    assert await scanner.poll() == 1
    assert [call.kwargs["page"] for call in auth.list_recent_pulls.await_args_list] == [1, 2]
    assert db._rows("SELECT head_sha FROM mira_review_jobs WHERE pr_number=1554") == [(B.head_sha,)]


async def test_passive_base_movement_does_not_loop_but_retarget_is_recovered(monitored):
    db, auth, config, scanner = monitored
    assert await scanner.poll() == 1
    updated = (datetime.now(UTC) + timedelta(seconds=25)).isoformat()
    same = pull(replace(B, base_sha=admission.BASE_B), updated_at=updated)
    auth.list_recent_pulls.return_value = [same]
    auth.get_pull.return_value = same
    assert await scanner.poll() == 0
    assert len(jobs_under_test(db)) == 2
    same["base"]["ref"] = "release"
    assert await scanner.poll() == 1
    assert db.claim_next_review_job().base_sha == admission.BASE_B
    assert await scanner.poll() == 0


async def test_stale_github_response_cannot_replace_a_newer_durable_event(monitored):
    db, auth, config, scanner = monitored
    now = datetime.now(UTC)
    assert admission.enqueue(db, C, now.timestamp())
    delayed = pull(B, updated_at=(now - timedelta(minutes=5)).isoformat())
    auth.list_recent_pulls.return_value = [delayed]
    auth.get_pull.return_value = delayed
    assert await scanner.poll() == 0
    assert db.claim_next_review_job().head_sha == C.head_sha
    assert len(jobs_under_test(db)) == 2


async def test_sender_filters_disable_polling_even_for_allowed_pr_author(monitored):
    db, auth, config, scanner = monitored
    config.filter.allowed_authors = ["dev"]
    assert await scanner.poll() == 0
    config.filter.allowed_authors = []
    config.filter.blocked_authors = ["other"]
    assert await scanner.poll() == 0
    auth.list_recent_pulls.assert_not_awaited()


@pytest.mark.parametrize("status,error", [("completed", ""), ("failed", "github_delivery_pending")])
async def test_restore_private_delivery_keeps_progress_and_rejects_stale_followup(
    monitored, status, error
):
    db, auth, config, scanner = monitored
    original = db.claim_next_review_job()
    (created,) = db._rows("SELECT created_at FROM mira_review_jobs WHERE id=?", (original.id,))[0]
    db._exec(
        "UPDATE mira_review_jobs SET status=?,error=?,publish_on_return=1 WHERE id=?",
        (status, error, original.id),
    )
    timestamp = datetime.now(UTC).replace(microsecond=0)
    previous = timestamp - timedelta(minutes=2)
    assert admission.enqueue(db, B, previous.timestamp())
    returned = pull(PR, updated_at=timestamp.isoformat())
    auth.list_recent_pulls.return_value = [returned]
    auth.get_pull.return_value = returned
    assert await scanner.poll() == 1
    assert db._rows(
        "SELECT id, created_at, version_time, publish_on_return FROM mira_review_jobs WHERE historical=0 AND pr_number=5"
    ) == [(original.id, created, timestamp.timestamp(), 1)]
    stale = pull(B, updated_at=previous.isoformat())
    auth.list_recent_pulls.return_value = [stale]
    auth.get_pull.return_value = stale
    assert await scanner.poll() == 0
    assert auth.list_recent_pulls.await_count == 2
    claimed = db.claim_next_review_job()
    assert claimed.id == original.id and claimed.publish_on_return
    assert claimed.snapshot_data == original.snapshot_data
    assert len(jobs_under_test(db)) == 2


async def test_manual_review_rest_does_not_enable_automatic_discovery(monitored):
    db, auth, config, scanner = monitored
    db.register_repo("acme", "manual", 20)
    assert admission.enqueue(db, replace(PR, repo="manual"), manual_since=100, resume=True)
    assert admission.enqueue(
        db, replace(PR, repo="manual", number=6), 101.25, manual_since=101.25, resume=True
    )
    assert db.reviewed_github_repositories() == [("acme", "repo", 20)]


async def test_observed_return_also_fences_stale_recovery_of_displaced_job(monitored):
    db, auth, config, scanner = monitored
    previous = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
    assert admission.enqueue(db, B, previous.timestamp())
    returned = datetime.now(UTC)
    assert admission.observe(db, PR, returned.timestamp())
    stale = pull(B, updated_at=previous.isoformat())
    auth.list_recent_pulls.return_value = [stale]
    auth.get_pull.return_value = stale
    assert await scanner.poll() == 0
    auth.list_recent_pulls.assert_awaited_once()
    assert db.claim_next_review_job().head_sha == PR.head_sha


async def test_displaced_completed_job_returns_to_verification_without_reopening_review(monitored):
    db, auth, config, scanner = monitored
    original = db.claim_next_review_job()
    db.finish_review_job(original.id)
    assert admission.enqueue(db, B, 101)
    live = db.claim_next_review_job()
    db.finish_review_job(live.id)
    returned = pull(PR)
    auth.list_recent_pulls.return_value = [returned]
    auth.get_pull.return_value = returned
    assert await scanner.poll() == 1
    assert db._rows(
        "SELECT id,status,attempts FROM mira_review_jobs WHERE pr_number=5 AND historical=0"
    ) == [(original.id, "completed", 1)]
    assert not db.claim_next_review_job()
    assert await scanner.poll() == 0
