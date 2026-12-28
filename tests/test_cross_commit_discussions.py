"""Verify each revision independently, even when it shares an earlier discussion."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from mira.core.finding_delivery import project_finding_verification
from mira.core.thread_history import assess_history, reuse_receipts, shortlist
from mira.providers.github import GitHubProvider
from tests import test_finding_review_coordination as coord
from tests.test_finding_delivery import sample
from tests.test_thread_history import DRAFT, PR, compare, prior

PREVIOUS = "d" * 40
stores = coord.stores


def test_projection_preserves_only_current_inventory_metadata_and_asks_for_local_evidence():
    manifest, detail, _ = sample(["inconclusive"], new_format=True)
    evidence = {
        "path": "meta/0206_snapshot.json",
        "sha": detail["head_sha"],
        "size": 7,
        "oid": "e" * 40,
    }
    context = {
        "policy": "behavior-v1",
        "units": 2,
        "pages": 1,
        "test_units": 1,
        "complete": True,
        "present_paths": ["tests/order.py"],
    }
    detail["items"][0]["verdict"].update(
        behavior_context={**context, "raw_prompt": "private input"},
        artifact_evidence=[{**evidence, "body": "private content"}, {**evidence, "sha": PREVIOUS}],
    )
    projected, review = project_finding_verification(manifest, detail)
    row = projected["finding_verification"]["verdicts"][0]
    assert row["behavior_context"] == context and row["artifact_evidence"] == [evidence]
    assert "guards.py:1" in row["question"] and row["title"] not in row["question"]
    assert not review.approval_allowed


async def discussion(monkeypatch, *, pr=PR, reply=None, later=(), remote=None, **changes):
    root = {
        "id": "root",
        "fullDatabaseId": "91",
        "author": {"login": "mira[bot]", "__typename": "Bot"},
        "body": prior().body,
        "path": DRAFT.path,
        "line": DRAFT.line,
        "originalCommit": {"oid": PREVIOUS},
        **changes,
    }
    response = {
        "id": "human",
        "author": {"login": "reviewer", "__typename": "User"},
        "authorAssociation": "MEMBER",
        "body": "**Repetido; falso positivo.** The public directory is tracked.",
        **(reply or {}),
    }
    node = {
        "id": "thread",
        "isResolved": True,
        "isOutdated": False,
        "resolvedBy": {"login": "maintainer"},
        "comments": {"nodes": [root]},
        "replies": {"nodes": [root, response, *later], "pageInfo": {"hasPreviousPage": False}},
    }
    connection = {"nodes": [node], "pageInfo": {"hasNextPage": False}}
    pull = {
        "reviewThreads": connection,
        "headRefOid": pr.head_sha,
        "baseRefOid": pr.base_sha,
        **(remote or {}),
    }
    provider = GitHubProvider("fixture")
    monkeypatch.setattr(
        provider,
        "_graphql_request",
        AsyncMock(
            return_value={
                "viewer": {"login": "mira"},
                "repository": {"pullRequest": pull},
            }
        ),
    )
    return await provider.get_all_bot_threads(pr, "mira", discussion=True)


@pytest.mark.parametrize("status", ["confirmed", "inconclusive"])
async def test_repeated_dismissal_links_the_latest_matching_pr_thread_and_keeps_current_verdict(
    monkeypatch, status
):
    (thread,) = await discussion(monkeypatch)
    older = replace(thread, thread_id="other", original_head="e" * 40, root_comment_id=81)
    history = shortlist(
        PR,
        vars(DRAFT),
        [(PR.number, older), (PR.number, thread)],
    )
    assert history[0].get("dismissal_candidate")
    result = assess_history(
        history,
        {"disposition": status, "comparison": {"1": "repeat", "2": "repeat"}},
        unchanged_heads={PREVIOUS, older.original_head},
    )
    assert result["disposition"] == status
    match = result["thread_history"]
    assert match["reuse"] and match["original_head"] == PREVIOUS
    assert match["verified_head"] == PR.head_sha and match["closure"] == "false_positive"
    assert "tracked" not in str(match) and "reviewer" not in str(match)
    entry = {"candidate": DRAFT, "key": "current", "verdict": result}
    receipt = reuse_receipts(PR, [entry], [older, thread])["current"]
    assert receipt["status"] == "existing" and receipt["url"] == PR.url + "#discussion_r91"
    assert not reuse_receipts(replace(PR, head_sha="a" * 40), [entry], [thread])
    assert not reuse_receipts(replace(PR, number=1), [entry], [thread])
    assert not reuse_receipts(replace(PR, repo="other"), [entry], [thread])
    assert not reuse_receipts(replace(PR, base_sha="a" * 40), [entry], [thread])
    for change in (
        {"is_resolved": False},
        {"is_outdated": True},
        {"root_comment_node_id": "other"},
        {"reply": "Falso positivo. Instead, read a different explanation."},
        {"original_head": PR.head_sha},
        {"discussion_digest": "b" * 64},
    ):
        assert not reuse_receipts(PR, [entry], [replace(thread, **change)])


async def test_live_discussion_cannot_link_a_different_pull_revision_or_edited_reply(monkeypatch):
    explanation = "False positive. " + "Verified the assets. " * 40
    (thread,) = await discussion(monkeypatch, reply={"body": explanation})
    result = assess_history(
        compare(thread)["thread_history"],
        {"disposition": "inconclusive", "comparison": {"1": "repeat"}},
        unchanged_heads={PREVIOUS},
    )
    entry = {"key": "current", "candidate": DRAFT, "verdict": result}
    assert "current" in reuse_receipts(PR, [entry], [thread])
    for changes in (
        {"remote": {"baseRefOid": "0" * 40}},
        {"remote": {"headRefOid": "1" * 40}},
        {"reply": {"body": explanation + "I disagree."}},
        {"reply": {"author": {"login": "another", "__typename": "User"}}},
    ):
        reply = {"body": explanation, **changes.pop("reply", {})}
        live = await discussion(monkeypatch, reply=reply, **changes)
        assert live[0].reply == thread.reply
        assert not reuse_receipts(PR, [entry], live)


def test_exact_question_finds_its_prior_marker_without_disclosing_the_draft(stores):
    from mira.core.finding_threads import finding_thread_body
    from mira.core.finding_work import queue_records
    from mira.core.promotion import Promotion, relate_findings

    _, store, _ = stores
    coord.admit(stores, "earlier", [DRAFT.title])
    coord.verify_next(store, "inconclusive")
    previous = store.claim_finding_review()
    marker = previous["entries"][0]["marker"]
    pr = replace(PR, number=previous["pr_number"])
    draft = replace(DRAFT, path="src/main.py", line=1, body=DRAFT.title, confidence=0.95)
    body = finding_thread_body(
        replace(pr, head_sha=previous["head_sha"]),
        draft,
        {"disposition": "inconclusive", "question": "Which inputs are valid?"},
        external_context=False,
    )
    assert draft.title not in body
    thread = prior(
        path=draft.path,
        line=1,
        body=f"{marker}\n\n{body}",
        original_head=previous["head_sha"],
        discussion_digest="f" * 64,
    )
    other = replace(draft, body="A different impact")
    records = queue_records([draft, other])
    relate_findings(Promotion({"conflicts": []}), pr, records, [thread])
    repeated, distinct = records.values()
    assert repeated.get("thread_history") and "thread_history" not in distinct
    assert repeated["thread_history"][0]["dismissal_candidate"]


async def test_changed_ambiguous_and_new_evidence_cannot_fall_back_to_an_older_dismissal(
    monkeypatch,
):
    (thread,) = await discussion(monkeypatch)
    older = replace(thread, thread_id="other", original_head="e" * 40, root_comment_id=81)
    history = shortlist(PR, vars(DRAFT), [(PR.number, older), (PR.number, thread)])
    assert history[0].get("dismissal_candidate")
    for comparisons, unchanged in (
        ({"1": "repeat", "2": "repeat"}, {older.original_head}),
        ({"1": "repeat", "2": "repeat"}, set()),
        ({"1": "repeat", "2": "new_evidence"}, {PREVIOUS}),
        ({"1": "uncertain", "2": "repeat"}, {older.original_head}),
        ({"1": "repeat"}, {PREVIOUS}),
        ({"1": "regression", "2": "repeat"}, {older.original_head}),
    ):
        result = assess_history(
            history,
            {"disposition": "confirmed", "comparison": comparisons},
            unchanged_heads=unchanged,
        )
        assert not result["thread_history"]["reuse"]
    settled = assess_history(
        history,
        {"disposition": "rejected", "comparison": {"1": "repeat", "2": "repeat"}},
        unchanged_heads={PREVIOUS},
    )
    assert not settled["thread_history"]["reuse"]


async def test_cross_commit_routing_requires_a_bot_and_a_clear_human_dismissal(monkeypatch):
    for author in (
        {"login": "mira", "__typename": "User"},
        {"login": "other[bot]", "__typename": "Bot"},
        {"login": "mira"},
    ):
        assert not await discussion(monkeypatch, author=author)

    objection = {
        "id": "later",
        "author": {"login": "dev", "__typename": "User"},
        "body": "Still broken",
    }
    for kwargs in (
        {"reply": {"authorAssociation": "NONE"}},
        {"reply": {"author": {"login": "task", "__typename": "Bot"}}},
        {"later": [objection]},
        {"reply": {"body": "Not a false positive. This is a regression."}},
        {"reply": {"body": "False positive? We need another look."}},
        {"reply": {"body": "False positive in the old code, but it regressed."}},
        {"reply": {"body": "Descartado, pero volvió a fallar."}},
        {"reply": {"body": "Fixed by changing the directory."}},
        {"reply": {"body": "The public directory already exists."}},
        {"reply": {"body": ""}},
        {"originalCommit": {"oid": "not-an-object"}},
        {"id": ""},
        {"fullDatabaseId": "0"},
    ):
        (thread,) = await discussion(monkeypatch, **kwargs)
        assert not compare(thread)["thread_history"][0].get("dismissal_candidate")
    (thread,) = await discussion(
        monkeypatch,
        reply={
            "author": {"login": "maintainer", "__typename": "User"},
            "authorAssociation": "NONE",
        },
    )
    assert compare(thread)["thread_history"][0].get("dismissal_candidate")
    for change in ({"is_resolved": False}, {"is_outdated": True}, {"thread_id": ""}):
        assert not compare(replace(thread, **change))["thread_history"][0].get(
            "dismissal_candidate"
        )
    assert not compare(thread, number=42)["thread_history"][0].get("dismissal_candidate")


@pytest.mark.parametrize("status", ["inconclusive", "confirmed"])
async def test_current_receipt_links_the_closed_thread_without_clearing_human_review(
    monkeypatch, status
):
    manifest, detail, _ = sample([status], new_format=True)
    pr = replace(
        PR, repo="service", number=14, head_sha=detail["head_sha"], base_sha=detail["base_sha"]
    )
    draft = replace(DRAFT, path="guards.py", line=1)
    (thread,) = await discussion(monkeypatch, pr=pr, path=draft.path, line=1)
    history = shortlist(pr, vars(draft), [(pr.number, thread)])
    assert history[0].get("dismissal_candidate")
    item = detail["items"][0]
    item["candidate"].update(title=draft.title, body=draft.body)
    manifest["finding_verification"]["verdicts"][0].update(title=draft.title)
    verdict = assess_history(
        history,
        {**item["verdict"], "disposition": status, "comparison": {"1": "repeat"}},
        unchanged_heads={PREVIOUS},
    )
    item["verdict"] = verdict
    receipts = reuse_receipts(pr, [{"key": "0", "candidate": draft, "verdict": verdict}], [thread])
    projected, review = project_finding_verification(manifest, detail, threads=receipts)
    row = projected["finding_verification"]["verdicts"][0]
    assert row["thread_delivery"]["linked"] and row["queue_status"] == status
    assert not review.approval_allowed and not review.groups["new"]
    assert review.groups["pending" if status == "inconclusive" else "prior"]
    assert projected["verification_pending"] == (status == "inconclusive")
    receipt = receipts["0"]
    for changed in ({"status": "posted"}, {"comment_id": 4}, {"thread_id": "other"}):
        stale, _ = project_finding_verification(
            manifest, detail, threads={"0": {**receipt, **changed}}
        )
        assert not stale["finding_verification"]["verdicts"][0]["thread_delivery"].get("linked")


async def test_rejected_scope_requires_an_explicit_uncontested_dismissal(monkeypatch):
    for body in (
        "Rechazado, fuera del alcance de este correctivo. See guard.py:3",
        "**Rechazada** — fuera del alcance de este cambio.",
        "Rejected. This guard already existed in the base commit.",
    ):
        (thread,) = await discussion(monkeypatch, reply={"body": body})
        history = compare(thread)["thread_history"]
        assert history[0]["closure"] == "dismissed"
        assert history[0]["dismissal_candidate"]
        for heads, expected in ((set(), False), ({PREVIOUS}, True)):
            result = assess_history(
                history,
                {"disposition": "confirmed", "comparison": {"1": "repeat"}},
                unchanged_heads=heads,
            )
            assert result["thread_history"]["reuse"] is expected
            assert result["disposition"] == "confirmed"

    for body in (
        "Rechazado por el banco. See guard.py:3",
        "Rejected requests never reach this point.",
        "Rechazado, pero hay una regresión.",
        "Rejected. Has this been fixed?",
        "Rechazado?",
    ):
        (thread,) = await discussion(monkeypatch, reply={"body": body})
        assert not compare(thread)["thread_history"][0]["dismissal_candidate"]
