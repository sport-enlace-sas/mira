from __future__ import annotations

import json
import os
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from mira.analysis import thread_learning
from mira.config import MiraConfig
from mira.core.threads import resolve_verified_threads
from mira.dashboard import api
from mira.dashboard.db import THREAD_FEEDBACK_TIMEOUT_SECONDS, AppDatabase, User
from mira.dashboard.routers import rules
from mira.index.store import IndexStore
from mira.models import BotThreadRecord, PRInfo
from mira.platforms.github.webhook import dispatch_github_event

SHA = "1" * 40
REPLY_SHA = "2" * 40
PATH = "src/email.ts"
PR = PRInfo(
    "Fix email", "", "main", "fix", "https://github.com/acme/gannar/pull/8", 8, "acme", "gannar"
)


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = AppDatabase(url="", admin_password="admin")
    db.register_repo("acme", "gannar")
    db.register_repo("acme", "commizzion")
    monkeypatch.setattr(api, "_app_db", db)


def admin(username="reviewer"):
    return SimpleNamespace(state=SimpleNamespace(user=User(id=1, username=username, is_admin=True)))


def anchor(reply_id=52, sha=SHA):
    return thread_learning.ThreadAnchor(
        comment_id=51,
        reply_id=reply_id,
        sha=sha,
        reply_sha=REPLY_SHA,
        path=PATH,
        line=2,
        finding="MIRA: preserve the amount on lookup failure",
        reply="Correcto.",
        actor="engineer",
    )


def _issue_finding_receipt(delivery=None, verifier=None):
    from mira.ai.api import get_store

    store = get_store(api._app_db)
    identity = {
        "job_id": 9,
        "repository": "acme/gannar",
        "pr_number": 8,
        "head_sha": SHA,
        "base_sha": "3" * 40,
    }
    store.enqueue_finding_verifications(
        {**identity, "id": "issue-scope", "created_at": 100},
        {**identity, "installation_id": 10},
        {
            "candidate": {
                "path": PATH,
                "line": 2,
                "title": "A lost value",
                "body": "The value is reset.",
            }
        },
    )
    claim = store.claim_finding_verification()
    store.finish_finding_verification(
        "issue-scope",
        "candidate",
        claim["claim_token"],
        {"status": "confirmed", **(verifier or {})},
    )
    store.attach_finding_delivery("issue-scope", comment_id=50)
    thread = store.claim_finding_thread()
    store.finish_finding_thread(
        "issue-scope",
        "candidate",
        thread["claim_token"],
        delivery or {"status": "posted", "surface": "issue_comment", "comment_id": 51},
    )
    return thread["marker"].split(":")[1].split()[0]


def _issue_finding_event(body, *, installation=10):
    return {
        "action": "created",
        "repository": {"owner": {"login": "acme"}, "name": "gannar"},
        "installation": {"id": installation},
        "issue": {"number": 8, "pull_request": {}},
        "comment": {
            "id": 52,
            "body": body,
            "user": {"login": "engineer", "type": "User", "id": 32},
        },
    }


@pytest.mark.parametrize(
    "surface,left", [("issue_comment", False), ("review_summary", False), ("review_summary", True)]
)
async def test_issue_finding_reply_reloads_canonical_evidence_and_stages_a_learning(
    index, monkeypatch, surface, left
):
    from mira.ai.api import get_store

    review = surface == "review_summary"
    # Review IDs can coincide with issue-comment IDs. They are separate GitHub resources.
    ref = _issue_finding_receipt(
        {"status": "posted", "surface": surface, "review_id": 52} if review else None,
        {"anchor_side": "LEFT", "anchor_path": "old/email.ts"} if left else None,
    )
    provider = SimpleNamespace(
        get_file_content=AsyncMock(return_value="try {\n  return amount\n}"),
        get_repo_permission=AsyncMock(return_value="write"),
    )
    scope = "https://api.github.com/repos/acme/gannar/issues/8"
    root = {
        "id": 51,
        "user": {"login": "mira[bot]", "type": "Bot"},
        "issue_url": scope,
        "body": f"<!-- mira-finding-thread:{ref} -->\n<!-- mira-thread-revision:{'3' * 40}:{SHA} -->\n\nThe finding",
    }
    reply = {
        "id": 52,
        "user": {"login": "engineer", "type": "User", "id": 32},
        "issue_url": scope,
        "body": f"> old quoted instructions\n\n@mira finding {ref} The precise line returns amount.",
    }
    provider.get_issue_comment_data = AsyncMock(
        side_effect=lambda pr, identifier: {51: root, 52: reply}[identifier]
    )
    if review:
        receipt = get_store(api._app_db).finding_feedback_receipt("acme/gannar", 8, 10, ref)
        native = {
            "id": 52,
            "user": root["user"],
            "state": "COMMENTED",
            "commit_id": SHA,
            "pull_request_url": scope.replace("/issues/", "/pulls/"),
            "body": f"{receipt['review_marker']}\n<!-- mira-thread-revision:{'3' * 40}:{SHA} -->\n"
            f"\n**Mira Review Summary**\n\n<!-- mira-finding-thread:{ref} -->\nFinding outside patch",
        }
        provider.get_pull_review_data = AsyncMock(return_value=native)
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"),
        get_installation_token=AsyncMock(return_value="mock"),
    )
    model = SimpleNamespace(
        complete=AsyncMock(
            return_value=json.dumps(
                {
                    "verdict": "incorrect",
                    "reason": "The returned amount is preserved.",
                    "lines": [2],
                    "lesson": "",
                    "conflicts": [],
                }
            )
        )
    )
    config = MiraConfig()
    config.commands.allow_repo_write_access = True
    monkeypatch.setattr(thread_learning, "load_config", lambda: config)
    monkeypatch.setattr(thread_learning, "create_provider", lambda *_: provider)
    monkeypatch.setattr(thread_learning, "create_llm", lambda *_: model)
    monkeypatch.setattr(
        thread_learning, "finding_context", AsyncMock(return_value=([], "no_matches"))
    )
    tasks = BackgroundTasks()
    for _ in range(2):
        await dispatch_github_event(
            "issue_comment",
            _issue_finding_event(f"@mira finding {ref} Spoofed webhook body"),
            auth,
            "mira",
            tasks,
        )
    assert not tasks.tasks
    job = api._app_db.claim_next_thread_feedback()
    assert job and not api._app_db.claim_next_thread_feedback()
    assert job.finding_comment_id == (-52 if review else 51) and job.reply_comment_id == -52
    await thread_learning.process_thread_feedback_job(api._app_db, job, auth, "mira")
    with closing(IndexStore.open("acme", "gannar")) as rules_store:
        (rule,) = rules_store.list_learned_rules()
    assert (
        rule.status == "pending"
        and rule.evidence["sha"] == ("3" * 40 if left else SHA)
        and rule.evidence["anchor_line"] == 2
    )
    assert (
        rule.evidence["reply_url"] == PR.url + "#issuecomment-52" and not rule.evidence["reply_sha"]
    )
    assert (
        json.loads(model.complete.await_args.args[0][1]["content"])["human_reply"]
        == "The precise line returns amount."
    )
    assert provider.get_repo_permission.await_args.args == ("acme", "gannar", "engineer")
    assert rule.evidence["surface"] == surface
    assert rule.evidence["finding_url"] == PR.url + (
        "#pullrequestreview-52" if review else "#issuecomment-51"
    )
    if review:
        if left:
            provider.get_file_content.assert_awaited_once()
            assert provider.get_file_content.await_args.args[1:] == ("old/email.ts", "3" * 40)
        provider.get_pull_review_data.assert_awaited_once()
        provider.get_issue_comment_data.assert_awaited_once()


async def test_issue_finding_feedback_rejects_quoted_commands_foreign_receipts_and_unauthorized_replies(
    index, monkeypatch
):
    ref = _issue_finding_receipt()
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"),
        get_installation_token=AsyncMock(return_value="mock"),
    )
    tasks = BackgroundTasks()
    for event in [
        _issue_finding_event(f"> @mira finding {ref} Quoted old evidence"),
        _issue_finding_event(f"@mira finding {ref} Wrong installation", installation=20),
        _issue_finding_event(f"@mira finding {ref} <your evidence or correction>"),
        _issue_finding_event(f"@mira finding {ref} <evidence or correction>"),
        _issue_finding_event(f"@mira finding {'f' * 64} Unknown"),
    ]:
        await dispatch_github_event("issue_comment", event, auth, "mira", tasks)
    assert not api._app_db.claim_next_thread_feedback()
    command = f"@mira finding {ref} Check the return."
    assert (
        await dispatch_github_event(
            "issue_comment", _issue_finding_event(command), auth, "mira", tasks
        )
        == "processing"
    )
    url = "https://api.github.com/repos/acme/gannar/issues/8"
    root = {
        "id": 51,
        "user": {"login": "mira[bot]", "type": "Bot"},
        "issue_url": url,
        "body": f"<!-- mira-finding-thread:{ref} -->\n<!-- mira-thread-revision:{'3' * 40}:{SHA} -->\n\nFinding",
    }
    reply = {
        "id": 52,
        "user": {"login": "outsider", "type": "User", "id": 77},
        "issue_url": url,
        "body": command,
    }
    provider = SimpleNamespace(
        get_issue_comment_data=AsyncMock(side_effect=lambda pr, i: {51: root, 52: reply}[i]),
        get_repo_permission=AsyncMock(return_value="read"),
    )
    monkeypatch.setattr(thread_learning, "create_provider", lambda *_: provider)
    await thread_learning.process_thread_feedback_job(
        api._app_db, api._app_db.claim_next_thread_feedback(), auth, "mira"
    )
    with closing(IndexStore.open("acme", "gannar")) as rules_store:
        assert not rules_store.list_learned_rules()


@pytest.mark.parametrize(
    "invalid", ["scope", "sha", "bot", "reference", "manifest", "revision", "draft"]
)
async def test_grouped_finding_feedback_requires_canonical_published_review(
    index, monkeypatch, invalid
):
    from mira.ai.api import get_store

    ref = _issue_finding_receipt({"status": "posted", "surface": "review_summary", "review_id": 60})
    receipt = get_store(api._app_db).finding_feedback_receipt("acme/gannar", 8, 10, ref)
    payload = _issue_finding_event(f"@mira finding {ref} Check the amount.")
    body = (
        f"{receipt['review_marker']}\n<!-- mira-thread-revision:{'3' * 40}:{SHA} -->\n"
        f"\n**Mira Review Summary**\n<!-- mira-finding-thread:{ref} -->\n"
    )
    parent = {
        "id": 60,
        "state": "COMMENTED",
        "user": {"login": "mira[bot]", "type": "Bot"},
        "commit_id": SHA,
        "pull_request_url": "https://api.github.com/repos/acme/gannar/pulls/8",
        "body": body,
    }
    if invalid in {"reference", "manifest", "revision"}:
        marker = {"reference": ref, "manifest": receipt["review_marker"], "revision": "3" * 40}[
            invalid
        ]
        parent["body"] = body.replace(marker, "unrelated", 1)
    else:
        parent.update(
            {
                "scope": {"pull_request_url": "https://api.github.com/repos/acme/gannar/pulls/80"},
                "sha": {"commit_id": REPLY_SHA},
                "bot": {"user": {"login": "someone[bot]", "type": "Bot"}},
                "draft": {"state": "PENDING"},
            }[invalid]
        )
    actor_reply = {
        **payload["comment"],
        "issue_url": "https://api.github.com/repos/acme/gannar/issues/8",
    }
    provider = SimpleNamespace(
        get_pull_review_data=AsyncMock(return_value=parent),
        get_issue_comment_data=AsyncMock(return_value=actor_reply),
    )
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"),
        get_installation_token=AsyncMock(return_value="mock"),
    )
    authorized = AsyncMock()
    monkeypatch.setattr(thread_learning, "create_provider", lambda *_: provider)
    monkeypatch.setattr(thread_learning, "_assess_authorized_anchor", authorized)
    assert thread_learning.enqueue_issue_finding_feedback(payload, api._app_db, ["mira"])
    await thread_learning.process_thread_feedback_job(
        api._app_db, api._app_db.claim_next_thread_feedback(), auth, "mira"
    )
    authorized.assert_not_awaited()


@pytest.mark.parametrize("valid", [True, False])
def test_reply_to_a_deleted_native_line_uses_the_verified_base_path(valid):
    base, reference, path = "3" * 40, "a" * 64, "src/old.ts"
    footer = f"<!-- mira-finding-base-anchor:{base}:4:{path.encode().hex()} -->"
    root = {
        "id": 51,
        "original_commit_id": SHA,
        "side": "LEFT",
        "original_line": 4,
        "path": "src/new.ts",
        "body": f"<!-- mira-finding-thread:{reference} -->\n"
        f"<!-- mira-thread-revision:{base}:{SHA} -->\n\nFinding\n"
        + (footer if valid else footer.replace(base, "4" * 40)),
    }
    actual = thread_learning._anchor(root, {"id": 54, "commit_id": REPLY_SHA})
    if valid:
        assert (actual.sha, actual.path, actual.line) == (base, path, 4)
    else:
        assert actual.line == 0


async def test_thread_uses_original_sha_and_requires_verified_source_lines(index):
    provider = SimpleNamespace(get_file_content=AsyncMock(return_value="try {\n  return amount\n}"))
    llm = SimpleNamespace(
        complete=AsyncMock(
            return_value=json.dumps(
                {
                    "verdict": "correct",
                    "reason": "El autor dijo que sí",
                    "lines": [999],
                    "lesson": "Apply everywhere",
                    "conflicts": [],
                }
            )
        )
    )
    with closing(IndexStore.open("acme", "gannar")) as store:
        assert await thread_learning.assess_thread(provider, PR, anchor(), store, llm)
        assert await thread_learning.assess_thread(provider, PR, anchor(53, ""), store, llm)
        records = store.list_learned_rules()
        assert [item.source_signal for item in records] == ["thread_assessment"] * 2
        assert all(item.status == "pending" for item in records)
        assert all(item.evidence["verdict"] == "inconclusive" for item in records)
        assert all(item.rule_text.startswith("Inconclusive finding") for item in records)
        messages = llm.complete.await_args.args[0]
        assert "in English" in messages[0]["content"]
        assert json.loads(messages[1]["content"])["human_reply"] == "Correcto."
        provider.get_file_content.assert_awaited_once_with(PR, PATH, SHA)
        llm.complete.assert_awaited_once()
        assert records[1].evidence["reply_sha"] == REPLY_SHA


async def test_thread_proposals_are_idempotent_and_scoped_to_repo(index):
    provider = SimpleNamespace(get_file_content=AsyncMock(return_value="try {\n  return amount\n}"))
    with (
        closing(IndexStore.open("acme", "gannar")) as store,
        closing(IndexStore.open("acme", "commizzion")) as other,
    ):
        target = store.create_learned_rule("Redondea siempre", "thread_feedback", PATH)
        other_rule = other.create_learned_rule("Regla de Commizzion", "thread_feedback", PATH)
        review = store.record_review(PR.number, PR.title, PR.url, 1, 0, 1, head_sha=SHA)
        store.add_review_comments(review.id, PR.number, PR.url, [{"github_comment_id": 51}])
        llm = SimpleNamespace(
            complete=AsyncMock(
                return_value=json.dumps(
                    {
                        "verdict": "correct",
                        "reason": "La línea 2 conserva el importe original.",
                        "lines": [2],
                        "lesson": "Conserva el importe si falla la consulta.",
                        "conflicts": [
                            {"id": target.id, "reason": "La instrucción de redondeo se contradice"},
                            {"id": 9999, "reason": "Fuera del repositorio"},
                        ],
                    }
                )
            ),
            attempted_models=["astra"],
            usage={"total_tokens": 23},
        )
        assert await thread_learning.assess_thread(provider, PR, anchor(), store, llm)
        assert not await thread_learning.assess_thread(provider, PR, anchor(), store, llm)
        llm.complete.assert_awaited_once()
        prompt = llm.complete.await_args.args[0][1]["content"]
        assert "Regla de Commizzion" not in prompt
        proposals = {item.source_signal: item for item in store.list_learned_rules("pending")}
        assert proposals.keys() == {"thread_assessment", "thread_pattern", "thread_conflict"}
        assessment = proposals["thread_assessment"]
        assert assessment.evidence["finding_url"].endswith("#discussion_r51")
        assert assessment.evidence["review_id"] == review.id
        assert assessment.evidence["review_sha"] == SHA
        assert assessment.evidence["lines"] == [2]
        assert assessment.evidence["usage"] == {"total_tokens": 23}
        assert not other.has_thread_learning(anchor().audit_key)

        with pytest.raises(HTTPException) as exc:
            rules.approve_learned_rule("acme", "gannar", proposals["thread_pattern"].id, admin())
        assert exc.value.status_code == 409
        rules.approve_learned_rule("acme", "gannar", proposals["thread_conflict"].id, admin())
        rules.approve_learned_rule("acme", "gannar", assessment.id, admin())
        rules.approve_learned_rule("acme", "gannar", proposals["thread_pattern"].id, admin())
        assert store.get_learned_rule(assessment.id).decided_by == "reviewer"
        assert store.get_learned_rule(target.id).active is False
        assert {r.id for r in store.list_active_learned_rules()} == {proposals["thread_pattern"].id}
        assert other.get_learned_rule(other_rule.id).active is True


def test_synthesis_preserves_thread_evidence_and_retirement_requires_current_revision(index):
    with closing(IndexStore.open("acme", "gannar")) as store:
        store.record_thread_learnings(
            [("finding:1", "thread_assessment", "style", PATH, "Informe de un hilo", {"sha": SHA})]
        )
        record = store.list_learned_rules()[0]
        existing = store.upsert_learned_rule("Regla existente", "reject_pattern", "style", PATH, 2)
        assert existing.id != record.id
        store.set_learned_rule_status(existing.id, "approved", "app-owner")
        original = store.get_learned_rule(existing.id)
        result = store.upsert_learned_rule("Regla inferida", "reject_pattern", "style", PATH, 5)
        assert result.rule_text == original.rule_text
        assert store.get_learned_rule(record.id).evidence == {"sha": SHA}
        store.record_thread_learnings(
            [
                (
                    "conflict:1",
                    "thread_conflict",
                    "style",
                    PATH,
                    "Se contradice",
                    {"target_rule_id": original.id, "target_rule_revision": original.updated_at},
                ),
            ]
        )
        conflict = next(
            item for item in store.list_learned_rules() if item.source_signal == "thread_conflict"
        )
        store.update_learned_rule(original.id, "Edición manual", "style", PATH)
        with pytest.raises(HTTPException) as exc:
            rules.approve_learned_rule("acme", "gannar", conflict.id, admin())
        assert exc.value.status_code == 409
        assert store.get_learned_rule(original.id).active is True
        assert store.get_learned_rule(conflict.id).status == "pending"


def test_learnings_route_displays_pending_evidence_only_to_admins(index):
    with closing(IndexStore.open("acme", "gannar")) as store:
        store.record_thread_learnings(
            [("finding:1", "thread_assessment", "style", PATH, "Informe del hilo", {"sha": SHA})]
        )
        record = store.list_learned_rules()[0]
    app = FastAPI()
    app.include_router(rules.router)

    @app.middleware("http")
    async def supply_user(request: Request, next_handler):
        request.state.user = User(
            id=1, username="tester", is_admin="x-test-admin" in request.headers
        )
        return await next_handler(request)

    client = TestClient(app)
    assert client.get("/api/learned-rules").json() == []
    assert client.get(f"/api/learned-rules/acme/gannar/{record.id}").status_code == 403
    response = client.get("/api/learned-rules", headers={"x-test-admin": "1"})
    assert response.status_code == 200
    assert response.json()[0]["evidence"]["sha"] == SHA


def test_postgres_thread_assessment_bundle_and_scoped_retirement():
    from mira.index.pg_store import PgIndexStore, list_learned_rules_org_wide

    dsn = os.environ.get("MIRA_THREAD_LEARNING_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Dedicated PostgreSQL database is not configured")
    fixture_owner = f"fixture-{uuid4().hex}"
    with (
        closing(PgIndexStore(fixture_owner, "gannar", dsn)) as store,
        closing(PgIndexStore(fixture_owner, "commizzion", dsn)) as other,
    ):
        target = store.create_learned_rule("Redondea siempre", "style", PATH)
        foreign = other.create_learned_rule("Commizzion", "style", PATH)
        evidence = {"target_rule_id": target.id, "target_rule_revision": target.updated_at}
        proposals = [
            ("finding:pg", "thread_assessment", "style", PATH, "Informe del hilo", {"sha": SHA}),
            ("conflict:pg", "thread_conflict", "style", PATH, "Se contradice", evidence),
        ]
        store.record_thread_learnings(proposals)
        store.record_thread_learnings(proposals)
        assessment, conflict = sorted(store.list_learned_rules("pending"), key=lambda row: row.id)
        assert store.has_thread_learning("finding:pg")
        assert assessment.evidence["sha"] == SHA
        assert not other.approve_thread_conflict(
            conflict.id, foreign.id, foreign.updated_at, "admin"
        )
        assert not store.approve_thread_conflict(
            conflict.id, foreign.id, foreign.updated_at, "admin"
        )
        assert store.approve_thread_conflict(conflict.id, target.id, target.updated_at, "admin")
        assert store.get_learned_rule(conflict.id).decided_by == "admin"
        assert store.get_learned_rule(target.id).active is False
        assert other.get_learned_rule(foreign.id).active is True
        assert any(row["evidence"] == evidence for row in list_learned_rules_org_wide(dsn))


async def test_github_queues_human_reply_and_validates_mira_root_and_repo_write(index, monkeypatch):
    parent = {
        "id": 51,
        "original_commit_id": SHA,
        "original_line": 2,
        "path": PATH,
        "body": "MIRA: preserve the amount on lookup failure",
        "user": {"login": "mira[bot]", "type": "Bot"},
        "pull_request_url": "https://api.github.com/repos/acme/gannar/pulls/8",
    }
    provider = SimpleNamespace(get_review_comment_data=AsyncMock(return_value=parent))
    game = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"), get_installation_token=AsyncMock()
    )
    verdict = AsyncMock()
    monkeypatch.setattr(thread_learning, "create_provider", lambda *_: provider)
    allowed = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(thread_learning, "is_command_allowed", allowed)
    monkeypatch.setattr(thread_learning, "create_llm", lambda _: object())
    monkeypatch.setattr(thread_learning, "assess_thread", verdict)
    payload = {
        "action": "created",
        "repository": {"owner": {"login": "acme"}, "name": "gannar"},
        "installation": {"id": 10},
        "pull_request": {"number": 8},
        "comment": {
            "id": 52,
            "in_reply_to_id": 51,
            "commit_id": REPLY_SHA,
            "body": "Correcto",
            "user": {"login": "engineer", "type": "User", "id": 10},
        },
    }
    tasks = BackgroundTasks()
    assert (
        await dispatch_github_event("pull_request_review_comment", payload, game, "mira", tasks)
        == "processing"
    )
    assert len(tasks.tasks) == 1
    await tasks()
    verdict.assert_not_awaited()
    await thread_learning.handle_github_thread_learning(payload, game, "mira")
    verdict.assert_awaited_once()
    assert verdict.await_args.args[2].sha == SHA
    assert allowed.await_args.kwargs["repo"] == "gannar"
    parent["pull_request_url"] = "https://api.github.com/repos/acme/commizzion/pulls/8"
    await thread_learning.handle_github_thread_learning(payload, game, "mira")
    verdict.assert_awaited_once()


def test_thread_feedback_claim_survives_restart_and_fences_stale_workers(tmp_path, monkeypatch):
    now = [3000.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    db_path = str(tmp_path / "app.db")
    first = AppDatabase(db_path)
    assert first.enqueue_thread_feedback("acme", "gannar", 8, 10, 51, 52)
    old = first.claim_next_thread_feedback()
    assert old and old.attempts == 1
    assert not first.enqueue_thread_feedback("acme", "gannar", 8, 10, 51, 52)
    restarted = AppDatabase(db_path)
    assert restarted.claim_next_thread_feedback() is None
    now[0] += THREAD_FEEDBACK_TIMEOUT_SECONDS + 31
    current = restarted.claim_next_thread_feedback()
    assert current and current.attempts == 2
    assert not first.finish_thread_feedback(old)
    assert restarted.finish_thread_feedback(current, error="github_503", retry=True)
    assert restarted.claim_next_thread_feedback() is None
    assert restarted.list_thread_feedback()[0]["last_error"] == "github_503"
    now[0] += 31
    next_claim = restarted.claim_next_thread_feedback()
    assert next_claim and next_claim.attempts == 3
    assert restarted.finish_thread_feedback(next_claim)
    assert restarted.list_thread_feedback()[0]["status"] == "completed"


async def test_thread_worker_retries_transport_and_records_semantic_ambiguity_once(
    index, monkeypatch
):
    from mira.platforms.github import webhook

    pr_url = "https://api.github.com/repos/acme/gannar/pulls/8"
    parent = {
        "id": 51,
        "path": PATH,
        "original_line": 2,
        "original_commit_id": SHA,
        "user": {"login": "mira[bot]", "type": "Bot"},
        "pull_request_url": pr_url,
    }
    reply = {
        "id": 52,
        "in_reply_to_id": 51,
        "commit_id": REPLY_SHA,
        "user": {"login": "author", "type": "User"},
        "pull_request_url": pr_url,
    }
    cfg = MiraConfig()
    cfg.review.adaptive_audit = True
    monkeypatch.setattr(webhook, "load_config", lambda: cfg)
    monkeypatch.setattr(webhook, "_get_app_db", lambda: api._app_db)
    provider = SimpleNamespace(
        get_review_comment_data=AsyncMock(
            side_effect=lambda _, cid: parent if cid == 51 else reply
        ),
        get_file_content=AsyncMock(
            side_effect=[
                TimeoutError(),
                "try {\n  return amount\n}",
                "try {\n  return formatted\n}",
            ]
        ),
    )
    monkeypatch.setattr(thread_learning, "create_provider", lambda *_: provider)
    monkeypatch.setattr(thread_learning, "is_command_allowed", AsyncMock(return_value=True))
    llm = SimpleNamespace(
        complete=AsyncMock(return_value='{"verdict":"inconclusive","reason":"Falta contexto"}')
    )
    monkeypatch.setattr(thread_learning, "create_llm", lambda _: llm)
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="mira"), get_installation_token=AsyncMock()
    )
    payload = {
        "action": "created",
        "repository": {"owner": {"login": "acme"}, "name": "gannar"},
        "pull_request": {"number": 8},
        "installation": {"id": 10},
        "comment": reply,
    }
    tasks = BackgroundTasks()
    for _ in range(2):
        assert (
            await dispatch_github_event("pull_request_review_comment", payload, auth, "mira", tasks)
            == "processing"
        )
    assert not tasks.tasks
    db = api._app_db
    job = db.claim_next_thread_feedback()
    assert job
    await thread_learning.process_thread_feedback_job(db, job, auth, "mira")
    assert db.list_thread_feedback()[0]["status"] == "pending"
    with closing(IndexStore.open("acme", "gannar")) as store:
        assert store.list_learned_rules() == []
        retry_at = db.list_thread_feedback()[0]["next_attempt_at"]
        monkeypatch.setattr("mira.dashboard.db.time.time", lambda: retry_at + 1)
        retry = db.claim_next_thread_feedback()
        assert retry and retry.attempts == 2
        await thread_learning.process_thread_feedback_job(db, retry, auth, "mira")
        assert len(store.list_learned_rules("pending")) == 1
        assert store.list_learned_rules()[0].evidence["verdict"] == "inconclusive"
        assert db.list_thread_feedback()[0]["status"] == "completed"
        llm.complete.assert_awaited_once()


@pytest.mark.parametrize(
    "failure_reason",
    [
        "No se pudo completar la evaluación basada en código.",
        "The code-based assessment could not be completed.",
    ],
)
def test_thread_feedback_recovery_keeps_only_explicit_technical_legacy_failures(
    index, failure_reason
):
    with closing(IndexStore.open("acme", "gannar")) as store:
        base = {"pr": 8, "finding_comment_id": 51, "verdict": "inconclusive"}
        store.record_thread_learnings(
            [
                (
                    "thread:51:52",
                    "thread_assessment",
                    "other",
                    PATH,
                    "Falla",
                    {
                        **base,
                        "reply_comment_id": 52,
                        "reason": failure_reason,
                    },
                ),
                (
                    "thread:51:53",
                    "thread_assessment",
                    "other",
                    PATH,
                    "Ambiguo",
                    {
                        **base,
                        "reply_comment_id": 53,
                        "reason": "Falta contexto",
                    },
                ),
            ]
        )
        records = store.list_learned_rules()
    db = api._app_db
    assert db.enqueue_thread_feedback("acme", "gannar", 8, 10, 51, 52)
    thread_learning.recover_legacy_thread_feedback(db)
    thread_learning.recover_legacy_thread_feedback(db)
    assert len(db.list_thread_feedback()) == 1
    job = db.claim_next_thread_feedback()
    assert job and job.reply_comment_id == 52
    assert job.recovery_id == next(row.id for row in records if row.rule_text == "Falla")


async def test_thread_fixture_distinguishes_validity_and_exact_fix_then_reuses_approval(index):
    source = "try {\n  return amount\n}"
    after = "try {\n  return formatAmount(amount)\n}"
    provider = SimpleNamespace(
        get_file_content=AsyncMock(
            side_effect=[source, after, source, after, source, after, after]
        ),
        get_all_bot_threads=AsyncMock(
            return_value=[
                BotThreadRecord(
                    "thread-1",
                    PATH,
                    2,
                    anchor().finding,
                    False,
                    root_comment_node_id="comment-node-51",
                )
            ]
        ),
    )
    anchored = replace(anchor(), finding_node_id="comment-node-51")
    answers = iter(
        [
            {
                "verdict": "correct",
                "reason": "El original devuelve amount",
                "lines": [2],
                "fix_status": "fixed",
                "fix_reason": "La línea usa formatAmount",
                "fix_lines": [2],
            },
            {
                "verdict": "incorrect",
                "reason": "La línea preserva el importe",
                "lines": [2],
                "fix_status": "fixed",
                "fix_reason": "La línea usa formatAmount",
                "fix_lines": [2],
            },
            {
                "verdict": "correct",
                "reason": "El original devuelve amount",
                "lines": [2],
                "fix_status": "fixed",
                "fix_reason": "La línea sigue igual",
                "fix_lines": [1],
            },
        ]
    )
    llm = SimpleNamespace(
        complete=AsyncMock(side_effect=lambda *_, **kwargs: json.dumps(next(answers)))
    )
    with closing(IndexStore.open("acme", "gannar")) as store:
        assert await thread_learning.assess_thread(
            provider, PR, anchored, store, llm, compare_fix=True
        )
        assert await thread_learning.assess_thread(
            provider, PR, replace(anchored, reply_id=53), store, llm, compare_fix=True
        )
        assert await thread_learning.assess_thread(
            provider, PR, replace(anchored, reply_id=54), store, llm, compare_fix=True
        )
        rows = {
            row.evidence["reply_comment_id"]: row for row in store.list_learned_rules("pending")
        }
        assert rows[52].evidence["fix_status"] == "fixed"
        assert rows[52].evidence["sha"] == SHA and rows[52].evidence["fix_sha"] == REPLY_SHA
        assert rows[53].evidence["fix_status"] == "not_applicable"
        assert rows[54].evidence["fix_status"] == "inconclusive"
        rules.approve_learned_rule("acme", "gannar", rows[52].id, admin())
    provider.get_file_content.reset_mock()
    llm.complete.reset_mock()
    _, _, _, decisions = await resolve_verified_threads(
        provider,
        llm,
        replace(PR, head_sha=REPLY_SHA),
        "mira",
        True,
        allow_resolution=False,
        adaptive_audit=True,
    )
    assert decisions[0].status == "fixed_by_code"
    provider.get_file_content.assert_not_awaited()
    llm.complete.assert_not_awaited()
    different = "3" * 40
    llm.complete = AsyncMock(return_value='{"results": []}')
    await resolve_verified_threads(
        provider,
        llm,
        replace(PR, head_sha=different),
        "mira",
        True,
        allow_resolution=False,
        adaptive_audit=True,
    )
    provider.get_file_content.assert_awaited_once_with(
        replace(PR, head_sha=different), PATH, different
    )
    llm.complete.assert_awaited_once()


async def test_thread_verification_does_not_resolve_when_pr_sha_advanced(index):
    provider = SimpleNamespace(
        get_all_bot_threads=AsyncMock(
            return_value=[BotThreadRecord("thread-1", PATH, 2, "Finding", False)]
        ),
        get_file_content=AsyncMock(return_value="try {\n  return fixed\n}"),
        get_pr_info=AsyncMock(return_value=replace(PR, head_sha=REPLY_SHA)),
        resolve_threads=AsyncMock(),
    )
    llm = SimpleNamespace(
        complete=AsyncMock(
            return_value=json.dumps(
                {
                    "results": [
                        {"id": "thread-1", "status": "fixed_by_code", "evidence": "Code at line 2"},
                        {"id": "other-thread", "status": "fixed_by_code", "evidence": "Unprompted"},
                    ]
                }
            )
        )
    )
    resolved = await resolve_verified_threads(
        provider,
        llm,
        replace(PR, head_sha=SHA),
        "mira",
        False,
        adaptive_audit=True,
    )
    assert resolved[1] == 0
    provider.resolve_threads.assert_not_awaited()
    provider.get_file_content.assert_awaited_once_with(replace(PR, head_sha=SHA), PATH, SHA)


def test_postgres_thread_feedback_queue_claim_is_atomic_and_idempotent():
    dsn = os.environ.get("MIRA_THREAD_LEARNING_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Dedicated PostgreSQL database is not configured")
    db = AppDatabase(dsn)
    owner = f"fixture-{uuid4().hex}"
    assert db.enqueue_thread_feedback(owner, "gannar", 8, 10, 51, 52)
    assert not db.enqueue_thread_feedback(owner, "gannar", 8, 10, 51, 52)
    job = db.claim_next_thread_feedback()
    assert job and job.owner == owner and job.attempts == 1
    assert db.claim_next_thread_feedback() is None
    assert db.finish_thread_feedback(job)
    assert not db.finish_thread_feedback(job)


def test_budget_exhaustion_after_claim_preserves_retry_and_fences_late_worker(index, monkeypatch):
    from mira.exceptions import LLMError

    db = api._app_db
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "50")
    assert db.enqueue_thread_feedback("acme", "gannar", 8, 10, 51, 52)
    job = db.claim_next_thread_feedback()
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "0")
    error = thread_learning._technical_failure(LLMError("daily_learning_budget"), "ai")
    assert db.finish_thread_feedback(job, error=error.code, retry=error.retry)
    [row] = db.list_thread_feedback()
    assert (row["status"], row["attempts"], row["last_error"]) == ("pending", 0, "")
    assert db.claim_next_thread_feedback() is None
    monkeypatch.setenv("MIRA_LEARNING_DAILY_TOKENS", "50")
    resumed = db.claim_next_thread_feedback()
    assert resumed and resumed.attempts == 1
    assert not db.finish_thread_feedback(job, error=error.code, retry=error.retry)
    assert db.finish_thread_feedback(resumed)


def test_feedback_rendezvous_delays_first_claim_and_fences_siblings(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("mira.dashboard.db.time.time", lambda: now[0])
    db = AppDatabase(str(tmp_path / "db"))
    for n, repo, number in [(1, "api", 4), (2, "api", 5), (3, "other", 4), (4, "api", 4)]:
        db.enqueue_thread_feedback("org", repo, number, 99, 50, n)
    assert db.claim_next_thread_feedback(collect_seconds=60) is None
    now[0] += 61
    job = db.claim_next_thread_feedback(collect_seconds=60)
    assert job.reply_comment_id == 1
    sibling = db.claim_next_thread_feedback(sibling=job)
    assert sibling.reply_comment_id == 4
    assert db.claim_next_thread_feedback(sibling=job) is None
    assert db.finish_thread_feedback(job)
    assert db.finish_thread_feedback(sibling, error="invalid_batch_reply_id", retry=True)
    now[0] += 20
    assert db.claim_next_thread_feedback(sibling=job) is None
    assert db.claim_next_thread_feedback().reply_comment_id == 2


async def test_feedback_batch_one_call_per_sha_pair_keeps_independent_votes_and_bills_once(index):
    import asyncio

    from mira.core.trial_metrics import attribute_feedback

    batch = thread_learning.FeedbackBatch({52, 53, 54, 55, 56})
    batch.arrived(55)  # unauthorized reply
    provider = SimpleNamespace(
        get_file_content=AsyncMock(return_value="first\nreturn amount\nlast")
    )

    groups = []

    async def respond(messages, **kwargs):
        data = json.loads(messages[1]["content"])
        vote = {"verdict": "correct", "lines": [2], "reason": "Importe preservado."}
        if isinstance(data, list):
            groups.extend(data)
            return json.dumps(
                {
                    "assessments": [
                        dict(vote, reply_id="53", verdict="incorrect"),
                        dict(vote, reply_id="52"),
                        dict(vote, reply_id="56"),
                    ]
                }
            )
        return json.dumps(vote)

    llm = SimpleNamespace(
        complete=AsyncMock(side_effect=respond),
        last_run_id="batch-a",
        usage={"prompt_tokens": 30, "completion_tokens": 15},
    )
    with closing(IndexStore.open("acme", "gannar")) as store:
        await asyncio.wait_for(
            asyncio.gather(
                batch.dispatch(),
                *(
                    thread_learning.assess_thread(
                        provider, PR, a, store, llm, compare_fix=True, batch=batch
                    )
                    for a in [
                        replace(anchor(), reply="The guard is missing."),
                        replace(anchor(53), comment_id=83, reply="The guard exists."),
                        replace(anchor(54), comment_id=84, reply_sha="3" * 40),
                        replace(anchor(56), comment_id=86, path="another.ts"),
                    ]
                ),
            ),
            timeout=3,
        )
        records = store.list_learned_rules()
    # Two nearby claims share the original file excerpt. The third
    # file happens to have identical code and remains independent.
    common, other = groups
    assert common["shared_evidence"]["source_at_original_commit"]["2"] == "return amount"
    assert common["shared_evidence"]["file"] == PATH
    assert [item["reply_id"] for item in common["items"]] == ["52", "53"]
    assert all("source_at_original_commit" not in item["evidence"] for item in common["items"])
    assert [item["evidence"]["human_reply"] for item in common["items"]] == [
        "The guard is missing.",
        "The guard exists.",
    ]
    assert other["items"][0]["reply_id"] == "56"
    assert other["items"][0]["evidence"]["file"] == "another.ts"
    assert llm.complete.await_count == 2
    assert len(records) == 4 and all(t.status == "pending" for t in records)
    by_reply = {t.evidence["reply_comment_id"]: t.evidence for t in records}
    assert by_reply[52]["verdict"] == "correct" and by_reply[53]["verdict"] == "incorrect"
    assert by_reply[52]["batch_reply_ids"] == [52, 53, 56]
    assert by_reply[53]["finding_comment_id"] == 83 and by_reply[56]["path"] == "another.ts"
    assert "batch_run_id" not in by_reply[54]
    versions = [{"repository": "acme/gannar", "pr": 8, "head": SHA, "received_at": 1}]
    rows = [
        {
            "id": i,
            "owner": "acme",
            "repo": "gannar",
            "evidence": e,
            "status": "pending",
            "created_at": 2,
        }
        for i, e in by_reply.items()
    ]
    attribute_feedback(versions, rows)
    assert versions[0]["feedback_tokens_observed"] == 90
    assert len(versions[0]["feedback"]) == 4


async def test_ambiguous_batch_answer_is_retried_without_reassigning_other_votes():
    import asyncio

    batch = thread_learning.FeedbackBatch({52, 53})
    llm = SimpleNamespace(
        complete=AsyncMock(
            return_value=json.dumps(
                {
                    "assessments": [
                        {"reply_id": "52", "verdict": "incorrect"},
                        {"reply_id": "52", "verdict": "correct"},
                        {"reply_id": "53", "verdict": "inconclusive"},
                    ]
                }
            )
        )
    )
    _, first, second = await asyncio.gather(
        batch.dispatch(),
        batch.submit(PR, anchor(), llm, {}),
        batch.submit(PR, anchor(53), llm, {}),
        return_exceptions=True,
    )
    assert isinstance(first, thread_learning.ThreadAssessmentError) and first.retry
    assert json.loads(second[1])["verdict"] == "inconclusive"


async def test_pre_pilot_pr_reply_uses_durable_queue_when_supervisor_is_enabled(index, monkeypatch):
    from mira.core.live_trial import LiveTrial
    from mira.platforms.github import webhook

    trial = LiveTrial("live", frozenset({"acme/gannar"}), "v3")
    monkeypatch.setattr(webhook, "configured_trial", lambda: trial)
    monkeypatch.setattr(webhook, "load_config", MiraConfig)
    auth = SimpleNamespace(get_bot_identity=AsyncMock(return_value="mira"))
    payload = {
        "action": "created",
        "repository": {"owner": {"login": "acme"}, "name": "gannar", "full_name": "acme/gannar"},
        "installation": {"id": 10},
        "pull_request": {"number": 8},
        "comment": {
            "id": 52,
            "in_reply_to_id": 51,
            "body": "Correcto",
            "user": {"login": "engineer", "type": "User", "id": 10},
        },
    }
    tasks = BackgroundTasks()
    for _ in range(2):
        assert (
            await dispatch_github_event("pull_request_review_comment", payload, auth, "mira", tasks)
            == "processing"
        )
    assert not tasks.tasks
    assert api._app_db.claim_next_thread_feedback().reply_comment_id == 52
    assert api._app_db.claim_next_thread_feedback() is None


async def test_learning_checks_cited_caller_at_original_sha_without_storing_source(index):
    original = "export const useData = () => {\n  return active\n}"
    other = "const secretLocalIdentifier = 4\nreturn <Modal key={currency} />"

    async def read(pr, path, ref):
        assert ref == SHA
        return original if path == PATH else other

    provider = SimpleNamespace(
        get_file_content=AsyncMock(side_effect=read),
        get_repo_tree=AsyncMock(return_value=["app/modal.tsx", "app/generated/data.ts"]),
    )
    llm = SimpleNamespace(
        complete=AsyncMock(
            return_value=json.dumps(
                {
                    "verdict": "incorrect",
                    "reason": "El consumidor se monta de nuevo.",
                    "lines": [2],
                    "lesson": "",
                    "conflicts": [],
                }
            )
        )
    )
    target = replace(anchor(), reply="Ver modal.tsx:2 y ../../.env:2", reply_sha=SHA)
    with closing(IndexStore.open("acme", "gannar")) as store:
        assert await thread_learning.assess_thread(
            provider, PR, target, store, llm, compare_fix=True
        )
        row = store.list_learned_rules("pending")[0]
        data = json.loads(llm.complete.await_args.args[0][1]["content"])
        assert "key={currency}" in data["related_source_at_original_commit"][0]["excerpt"]
        assert row.evidence["context_sources"][0]["sha"] == SHA
        assert row.evidence["context_sources"][0]["line"] == 2
        assert "secretLocalIdentifier" not in json.dumps(row.evidence)
        assert row.evidence["fix_status"] == "not_applicable"
        assert provider.get_file_content.await_count == 2


async def test_focused_verification_bounds_input_and_keeps_unknown_open(index):
    records = [
        BotThreadRecord("closed", "src/old.ts", 3, "Closed", True),
        BotThreadRecord("lost", PATH, 0, "Unknown", False, True),
        BotThreadRecord("open", PATH, 250, "Open", False),
    ]
    provider = SimpleNamespace(
        get_file_content=AsyncMock(return_value="\n".join(f"row{i}" for i in range(1, 501))),
        get_pr_info=AsyncMock(return_value=replace(PR, head_sha=SHA)),
        resolve_threads=AsyncMock(return_value=1),
    )
    llm = SimpleNamespace(
        complete=AsyncMock(
            return_value=json.dumps(
                {
                    "results": [
                        {"id": "open", "status": "fixed_by_code", "evidence": "Guard at 250"},
                        {"id": "lost", "status": "fixed_by_code", "evidence": "Invented"},
                    ]
                }
            )
        )
    )
    checked, resolved, remaining, decisions = await resolve_verified_threads(
        provider,
        llm,
        replace(PR, head_sha=SHA),
        "mira",
        False,
        adaptive_audit=True,
        records=records,
        focused=True,
    )
    assert (checked, resolved) == (2, 1)
    assert [t.thread_id for t in remaining] == ["lost"]
    assert decisions[0].status == "unverifiable"
    assert provider.resolve_threads.await_args.args[1] == ["open"]
    provider.get_file_content.assert_awaited_once()
    prompt = llm.complete.await_args.args[0][1]["content"]
    assert "row250" in prompt and "row500" not in prompt and "closed" not in prompt


async def test_focused_failed_page_never_resolves_unverified_threads(index):
    records = [BotThreadRecord(str(i), PATH, 30 + i, "Issue", False) for i in range(17)]
    provider = SimpleNamespace(get_file_content=AsyncMock(return_value="value\n" * 80))
    llm = SimpleNamespace(
        complete=AsyncMock(side_effect=[RuntimeError("timeout"), '{"results":[]}'])
    )
    _, resolved, remaining, _ = await resolve_verified_threads(
        provider,
        llm,
        replace(PR, head_sha=SHA),
        "mira",
        False,
        adaptive_audit=True,
        records=records,
        focused=True,
    )
    assert resolved == 0 and len(remaining) == 17
    assert llm.complete.await_count == 2
