from __future__ import annotations

import json
import os
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from mira.analysis import thread_learning
from mira.dashboard import api
from mira.dashboard.db import AppDatabase, User
from mira.dashboard.routers import rules
from mira.index.store import IndexStore
from mira.models import PRInfo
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
