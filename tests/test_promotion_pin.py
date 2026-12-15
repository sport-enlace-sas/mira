"""Admin release pinning must be atomic with an exact manual re-audit."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.ai.api import get_store
from mira.config import MiraConfig, ReviewConfig
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.dashboard.routers import contingency

REPORT_ID = "1" * 32
URL = f"/api/review-coverage/{REPORT_ID}/pin-release"
PAIR = {"base_sha": "a" * 40, "head_sha": "b" * 40}
ANCHOR = {"base_sha": "a" * 40, "head_sha": "c" * 40, "paths": ["old.py"]}
KEY = "promotion-pin:3:acme/shop:42"


@pytest.fixture
def release(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.delenv("MIRA_LIVE_TRIAL_ID", raising=False)
    policy = MiraConfig(review=ReviewConfig(exact_coverage=True, exact_review_strategy="v4"))
    monkeypatch.setattr(contingency, "load_config", lambda: policy)
    owner = "Acme"
    repo = {"id": 7, "name": "Shop", "owner": {"login": owner}}
    pr = {
        "state": "open",
        "head": {"sha": PAIR["head_sha"], "ref": "dev", "repo": repo},
        "base": {"sha": PAIR["base_sha"], "ref": "main", "repo": repo},
    }
    github = SimpleNamespace(
        find_repo_installation=AsyncMock(return_value=3), get_pull=AsyncMock(return_value=pr)
    )
    monkeypatch.setattr(api, "_build_app_auth", lambda: github)
    assert db.enqueue_review_job(
        owner=owner,
        repo="Shop",
        pr_number=42,
        pr_title="Release",
        installation_id=3,
        pr_url="https://github.com/Acme/Shop/pull/42",
        is_private=True,
        snapshot_data=json.dumps(PAIR),
        review_strategy="v4",
        **PAIR,
    )
    job = db.claim_next_review_job()
    db.finish_review_job(job.id)
    store = get_store(db)
    store.set_state(KEY, ANCHOR)
    report = {
        "id": REPORT_ID,
        "created_at": time.time(),
        "platform": "github",
        "repository": "Acme/Shop",
        "pr_number": 42,
        "job_id": job.id,
        "audit_generation": job.audit_generation,
        **PAIR,
        "inventory_complete": True,
        "files": [
            {"path": "new.py", "status": "reviewed"},
            {"path": "lib.bin", "status": "ignored"},
        ],
        "promotion_review": {
            "scope_changed": True,
            "installation_id": 3,
            "base_branch": "main",
            "head_branch": "dev",
            "anchor_base_sha": ANCHOR["base_sha"],
            "anchor_head_sha": ANCHOR["head_sha"],
            "current_base_sha": PAIR["base_sha"],
            "current_head_sha": PAIR["head_sha"],
        },
    }
    admin = db.create_user("publisher", "test-password", is_admin=True)
    app = FastAPI()
    api.register_dashboard(app)
    with TestClient(app, cookies={"mira_session": db.create_session(admin.id)}) as client:
        yield SimpleNamespace(
            client=client,
            report=report,
            pr=pr,
            github=github,
            store=store,
            db=db,
            admin_id=admin.id,
            job=job,
        )
    db.close()


def test_pin_queues_full_exact_audit_and_preserves_receipt(release):
    release.store.save_review_coverage(release.report)
    response = release.client.post(URL, json=PAIR)
    assert response.status_code == 202, response.text
    pin = release.store.state(KEY)
    assert (pin["base_sha"], pin["head_sha"]) == ("a" * 40, "b" * 40)
    assert sorted(pin["paths"]) == ["lib.bin", "new.py"]
    job = release.db.claim_next_review_job()
    assert job and job.id == release.job.id and job.force_full_review and job.audit_generation == 1
    assert (job.base_sha, job.head_sha) == ("a" * 40, "b" * 40)
    receipt = release.store.state("promotion-pin-event:" + REPORT_ID)
    assert (
        receipt["actor_id"] == release.admin_id
        and receipt["pinned_at"] >= release.report["created_at"]
    )
    assert receipt["previous_head_sha"] == "c" * 40 and receipt["head_sha"] == "b" * 40
    assert release.store.review_coverage(REPORT_ID) == release.report


def test_pin_rejects_non_admin(release):
    release.store.save_review_coverage(release.report)
    reader = release.db.create_user("reader", "test-password", is_admin=False)
    release.client.cookies.set("mira_session", release.db.create_session(reader.id))
    assert release.client.post(URL, json=PAIR).status_code == 403
    assert release.store.state(KEY) == ANCHOR


@pytest.mark.parametrize(
    "change", ["head", "base", "closed", "draft", "excluded", "installation", "repo", "branch"]
)
def test_pin_rejects_stale_or_ineligible_pr(release, change):
    release.store.save_review_coverage(release.report)
    if change in ("head", "base"):
        release.pr[change]["sha"] = "d" * 40
    elif change == "closed":
        release.pr["state"] = "closed"
    elif change == "draft":
        release.pr["draft"] = True
    elif change == "excluded":
        release.pr["body"] = "@miracodeai ignore"
    elif change == "installation":
        release.github.find_repo_installation.return_value = 5
    elif change == "repo":
        release.pr["base"]["repo"]["name"] = "Other"
    elif change == "branch":
        release.pr["head"]["ref"] = "other"
    assert release.client.post(URL, json=PAIR).status_code == 409
    assert release.store.state(KEY) == ANCHOR
    assert release.db.claim_next_review_job() is None


def test_pin_requires_manifest_pair(release):
    release.store.save_review_coverage(release.report)
    assert release.client.post(URL, json={**PAIR, "base_sha": "0" * 40}).status_code == 409
    assert release.client.post(URL, json={**PAIR, "head_sha": "b" * 7}).status_code == 422
    assert release.store.state(KEY) == ANCHOR
    assert release.db.claim_next_review_job() is None


@pytest.mark.parametrize(
    "case", ["ordinary", "same", "replay", "historical", "partial", "mismatch"]
)
def test_pin_rejects_ineligible_manifest(release, case):
    if case == "ordinary":
        del release.report["promotion_review"]
    elif case == "same":
        release.report["promotion_review"]["scope_changed"] = False
    elif case == "replay":
        release.report["validation"] = {"kind": "historical_replay"}
    elif case == "historical":
        release.db.archive_review_versions("Acme", "Shop", 42)
    elif case == "partial":
        release.report["inventory_complete"] = False
    elif case == "mismatch":
        release.report["promotion_review"]["current_head_sha"] = "d" * 40
    release.store.save_review_coverage(release.report)
    assert release.client.post(URL, json=PAIR).status_code == 409
    assert release.store.state(KEY) == ANCHOR
    assert release.db.claim_next_review_job() is None


def test_pin_preserves_anchor_when_job_busy(release):
    release.store.save_review_coverage(release.report)
    url = "https://github.com/Acme/Shop/pull/42"
    assert (
        release.client.post(
            "/api/review-jobs/manual", json={"url": url, "reaudit": True}
        ).status_code
        == 202
    )
    assert release.client.post(URL, json=PAIR).status_code == 409
    assert release.store.state(KEY) == ANCHOR
    assert release.store.state("promotion-pin-event:" + REPORT_ID) is None


def test_pin_rejects_manifest_superseded_by_a_new_audit_of_same_pair(release):
    release.store.save_review_coverage(release.report)
    url = "https://github.com/Acme/Shop/pull/42"
    assert (
        release.client.post(
            "/api/review-jobs/manual", json={"url": url, "reaudit": True}
        ).status_code
        == 202
    )
    job = release.db.claim_next_review_job()
    release.db.finish_review_job(job.id)
    assert release.client.post(URL, json=PAIR).status_code == 409
    assert release.db.claim_next_review_job() is None
    assert release.store.state(KEY) == ANCHOR


def test_pin_reverts_admission_after_anchor_changed(release):
    release.store.save_review_coverage(release.report)
    other = {**ANCHOR, "base_sha": "e" * 40}
    release.store.set_state(KEY, other)
    assert release.client.post(URL, json=PAIR).status_code == 409
    assert release.store.state(KEY) == other
    assert release.db.get_review_job_request(release.job.id).audit_generation == 0
    assert release.db.claim_next_review_job() is None


@pytest.mark.parametrize("status", ["unfinished", "publishing", "missing_generation"])
def test_pin_requires_current_settled_manifest(release, status):
    if status == "missing_generation":
        del release.report["audit_generation"]
    release.store.save_review_coverage(release.report)
    if status != "missing_generation":
        release.store.execute(
            "INSERT INTO ai_finding_groups(manifest_id,job_id,repository,pr_number,base_sha,head_sha,"
            "context_data,created_at,candidate_count,attached,finished_count,generation) "
            "VALUES(?,?,?,?,?,?,'{}',?,1,1,?,1)",
            (
                REPORT_ID,
                release.job.id,
                "Acme/Shop",
                42,
                PAIR["base_sha"],
                PAIR["head_sha"],
                time.time(),
                int(status == "publishing"),
            ),
        )
    assert release.client.post(URL, json=PAIR).status_code == 409
    assert release.store.state(KEY) == ANCHOR
    assert release.db.claim_next_review_job() is None


def test_return_to_previous_public_pair_after_pin_forces_new_audit(release):
    release.store.save_review_coverage(release.report)
    release.store.execute(
        "INSERT INTO mira_review_jobs(platform, owner, repo, pr_number, base_sha, head_sha, pr_title, pr_url,"
        "installation_id,is_private,created_at,updated_at,next_attempt_at,status,historical,snapshot_data) "
        "SELECT platform,owner,repo,pr_number,base_sha,?,pr_title,pr_url,installation_id,is_private,created_at,updated_at,"
        "next_attempt_at,'completed',1,snapshot_data FROM mira_review_jobs WHERE id=?",
        (ANCHOR["head_sha"], release.job.id),
    )
    assert release.client.post(URL, json=PAIR).status_code == 202
    current = release.db.claim_next_review_job()
    release.db.finish_review_job(current.id)
    assert release.db.claim_next_review_job() is None
    assert release.db.observe_review_version(
        "Acme",
        "Shop",
        42,
        head=ANCHOR["head_sha"],
        base=ANCHOR["base_sha"],
        eligible=True,
        checked_at=time.time() + 10,
    )
    restored = release.db.claim_next_review_job()
    assert restored and restored.head_sha == ANCHOR["head_sha"] and not restored.historical
    assert (
        restored.force_full_review
        and restored.audit_generation == 1
        and not restored.publish_on_return
    )
