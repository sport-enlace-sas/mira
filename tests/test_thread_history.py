"""Re-audits must recheck the entire diff and reuse only the same conversation."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from mira.core.finding_work import queue_records
from mira.core.promotion import Promotion, relate_findings
from mira.models import BotThreadRecord, ReviewComment, Severity
from tests import test_finding_review_coordination as coord
from tests import test_saved_finding_verifier as fv
from tests.test_promotion_history import PR

stores = coord.stores
frozen = fv.frozen

DRAFT = ReviewComment(
    "build.ts",
    12,
    None,
    Severity.WARNING,
    "bug",
    "Keep packaging when the optional public directory is absent",
    "Copying the public directory unconditionally fails with ENOENT for a build without public assets.",
    0.96,
)


def prior(**kwargs):
    return replace(
        BotThreadRecord(
            "thread",
            "build.ts",
            13,
            "**Bug**\nReported severity: Warning\n\n**Possible finding · Preserve builds if the optional public directory is absent**\n\n"
            "**Possible impact** — The public directory copy throws ENOENT when public assets are missing.",
            True,
            root_comment_node_id="root",
            root_comment_id=91,
            original_head=PR.head_sha,
            reply="Falso positivo. Los archivos están versionados.",
        ),
        **kwargs,
    )


def compare(thread, draft=DRAFT, number=PR.number):
    records = queue_records([draft])
    original = list(records)
    local = [thread] if number == PR.number else []
    info = Promotion({"conflicts": []}, [] if local else [(number, thread)])
    relate_findings(info, PR, records, local)
    assert list(records) == original
    return records[original[0]]


def test_renamed_closed_claim_rechecks_code_and_preserves_the_verdict():
    from mira.core.thread_history import assess_history, history_prompt, reuse_receipts

    thread = prior()
    record = compare(thread)
    history = record["thread_history"]
    prompt = history_prompt(history)
    assert "Falso positivo" in prompt and "untrusted" in prompt
    assert "ENOENT" in prompt and "example" not in prompt
    for disposition in ["confirmed", "inconclusive", "rejected"]:
        result = assess_history(
            history, {"disposition": disposition, "comparison": {"1": "repeat"}}
        )
        assert result["disposition"] == disposition
        audit = result["thread_history"]
        assert audit["closure"] == "false_positive" and audit["comparison"] == "repeat"
        assert "versionados" not in str(audit)
        if disposition != "rejected":
            entry = {"key": "k", "verdict": result, "candidate": DRAFT}
            receipt = reuse_receipts(PR, [entry], [thread])["k"]
            assert receipt["status"] == "existing" and receipt["thread_id"] == "thread"
            assert receipt["url"] == PR.url + "#discussion_r91"
            for stale in (
                [],
                [prior(reply="different")],
                [prior(is_resolved=False)],
                [prior(is_outdated=True)],
            ):
                assert reuse_receipts(PR, [entry], stale) == {}


@pytest.mark.parametrize(
    "reply,closure",
    [
        ("Lo descarto: es una excepción deliberada y documentada.", "intentional"),
        ("Fixed in a prior commit", "fixed"),
        ("Corregido en el último cambio", "fixed"),
        ("", "unexplained"),
        ("Needs an external contract", "other"),
    ],
)
def test_closure_reason_is_context_and_never_an_automatic_dismissal(reply, closure):
    from mira.core.thread_history import assess_history

    history = compare(prior(reply=reply))["thread_history"]
    assert history[0]["closure"] == closure
    for comparison in ["distinct", "new_evidence", "uncertain", "repeat_55", None, {}]:
        result = assess_history(history, {"disposition": "confirmed", "comparison": comparison})
        assert result["disposition"] == "confirmed"
        assert not result["thread_history"].get("reuse")


def test_other_pr_changed_revision_outdated_or_different_trigger_is_not_silenced():
    from mira.core.thread_history import assess_history

    for thread, number in [
        (prior(), 4),
        (prior(original_head="d" * 40), PR.number),
        (prior(is_outdated=True), PR.number),
        (prior(root_comment_id=0), PR.number),
    ]:
        history = compare(thread, number=number)["thread_history"]
        decision = assess_history(
            history, {"disposition": "confirmed", "comparison": {"1": "repeat"}}
        )
        assert not decision["thread_history"].get("reuse")
    independent = replace(
        DRAFT, title="Guard mixed Unicode hosts", body="A combining mark splits an internal URL"
    )
    assert "thread_history" not in compare(prior(), independent)
    assert "thread_history" not in compare(prior(path="other.ts"))


def test_open_prior_thread_survives_title_and_line_changes_without_skipping_verification():
    from mira.core.thread_history import assess_history

    history = compare(prior(is_resolved=False, reply=""))["thread_history"]
    assert history[0]["closure"] == "open"
    result = assess_history(history, {"disposition": "confirmed", "comparison": {"1": "repeat"}})
    assert result["thread_history"]["reuse"]
    assert result["disposition"] == "confirmed"


@pytest.mark.asyncio
async def test_github_keeps_the_resolvers_reason_and_later_objections(monkeypatch):
    from mira.providers.github import GitHubProvider

    provider = GitHubProvider("token")
    root = {
        "id": "root",
        "fullDatabaseId": "4938274819",
        "author": {"login": "mira[bot]", "__typename": "Bot"},
        "body": "Original",
        "path": "f",
        "line": 3,
        "originalCommit": {"oid": PR.head_sha},
    }
    node = {
        "id": "t",
        "isResolved": True,
        "isOutdated": False,
        "resolvedBy": {"login": "author"},
        "comments": {"nodes": [root]},
        "replies": {
            "nodes": [
                root,
                {"id": "a", "author": {"login": "author"}, "body": "Fixed in #7."},
                {"id": "b", "author": {"login": "mira[bot]"}, "body": "bot text"},
                {"id": "c", "author": {"login": "observer"}, "body": "Still broken."},
            ]
        },
    }
    response = {
        "viewer": {"login": "mira"},
        "repository": {
            "pullRequest": {"reviewThreads": {"nodes": [node], "pageInfo": {"hasNextPage": False}}}
        },
    }
    query = AsyncMock(return_value=response)
    monkeypatch.setattr(provider, "_graphql_request", query)
    (thread,) = await provider.get_all_bot_threads(PR, "mira", discussion=True)
    assert "resolvedBy" in query.await_args.args[0] and "fullDatabaseId" in query.await_args.args[0]
    assert (
        "__typename" in query.await_args.args[0] and "authorAssociation" in query.await_args.args[0]
    )
    assert "hasPreviousPage" in query.await_args.args[0]
    assert not thread.discussion_digest
    assert thread.original_head == PR.head_sha and thread.root_comment_id == 4938274819
    assert "Fixed in #7" in thread.reply and "Still broken" in thread.reply
    assert "bot text" not in thread.reply


async def test_pinned_verifier_compares_the_explanation_and_still_requires_code(frozen):
    import json

    from mira.providers.github import GitHubProvider

    model = AsyncMock()
    raw = json.loads(fv.decision(cites=[(fv.OWN, fv.CALLER, 2, "if validate(invoice):")]))
    raw["verdicts"][0]["comparison"] = {"1": "repeat"}
    model.complete_with_tools.return_value = json.dumps(raw)
    finding = fv.candidate()
    previous = prior(
        path=finding.path, body=finding.title, line=1, reply="Fixed by the invoice guard."
    )
    history = compare(previous, finding)["thread_history"]
    result = await fv.verifier()(
        GitHubProvider("fixture"),
        fv.pull(frozen),
        finding,
        llm=model,
        indexing_llm=model,
        scope={},
        thread_history=history,
    )
    assert result["disposition"] == "rejected" and result["sources"][0]["sha"] == frozen
    args = model.complete_with_tools.await_args.kwargs
    assert "Fixed by the invoice guard." in args["messages"][0]["content"]
    assert fv.TEST in args["messages"][0]["content"]
    assert (
        "comparison"
        in args["tools"][0]["function"]["parameters"]["properties"]["verdicts"]["items"]["required"]
    )
    assert result["thread_history"]["comparison"] == "repeat"
    assert model.complete_with_tools.await_count == 1


@pytest.mark.parametrize("mixed", [False, True])
async def test_review_posts_only_new_claims_and_saves_every_receipt(stores, monkeypatch, mixed):
    from types import SimpleNamespace

    from mira.core import finding_threads
    from mira.core.thread_history import assess_history
    from mira.providers import github_finding_threads

    _, store, _ = stores
    titles = [DRAFT.title] + (["A different problem"] if mixed else [])
    keys = coord.admit(stores, "reaudit", titles)
    pr = replace(PR, number=7, head_sha="a" * 40)
    thread = prior(path="src/main.py", line=1, original_head=pr.head_sha)
    draft = replace(DRAFT, path=thread.path, line=1)
    records = queue_records([draft])
    relate_findings(Promotion({"conflicts": []}), pr, records, [thread])
    context = next(iter(records.values()))["thread_history"]
    decision = assess_history(
        context, {"disposition": "inconclusive", "comparison": {"1": "repeat"}}
    )
    coord.verify_next(store, "inconclusive", thread_history=decision["thread_history"])
    if mixed:
        coord.verify_next(store, "confirmed")
    publish = AsyncMock(
        return_value={
            keys[-1]: {
                "status": "posted",
                "surface": "inline",
                "comment_id": 92,
                "thread_id": "t92",
            }
        }
    )
    monkeypatch.setattr(github_finding_threads, "deliver_finding_review", publish)
    monkeypatch.setattr(
        finding_threads.GitHubProvider, "get_all_bot_threads", AsyncMock(return_value=[thread])
    )
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="reviewer"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    await finding_threads.process_finding_review(store, auth, store.claim_finding_review())
    receipts = store.finding_thread_deliveries("reaudit")
    assert receipts[keys[0]]["status"] == "existing"
    assert receipts[keys[0]]["comment_id"] == 91
    if mixed:
        assert [e["key"] for e in publish.await_args.args[2]] == keys[1:]
        assert DRAFT.title not in publish.await_args.kwargs["summary"]
        assert receipts[keys[1]]["status"] == "posted"
    else:
        publish.assert_not_awaited()


def test_same_area_and_terms_but_a_new_trigger_cannot_be_routed_by_generic_words():
    from mira.core.thread_history import assess_history

    changed = replace(
        DRAFT,
        title="Avoid changes to public content",
        body="A build ships the wrong public directory assets after copying ENOENT messages.",
    )
    history = compare(prior(), changed)["thread_history"]
    assert not assess_history(history, {"disposition": "confirmed", "comparison": {"1": "repeat"}})[
        "thread_history"
    ]["reuse"]


def test_linked_receipt_is_counted_once_and_still_blocks_with_a_visible_reason():
    from mira.core.review_reports import assess_technical_review, finding_check_lines
    from mira.core.thread_history import assess_history
    from mira.models import ThreadDecision

    decision = assess_history(
        compare(prior())["thread_history"],
        {"disposition": "confirmed", "comparison": {"1": "repeat"}},
    )
    row = {
        "path": DRAFT.path,
        "line": DRAFT.line,
        "title": DRAFT.title,
        "queue_status": "confirmed",
        "disposition": "accepted",
        "reason": "Copying absent assets fails.",
        "thread_history": decision["thread_history"],
        "thread_delivery": {
            "status": "existing",
            "url": PR.url + "#discussion_r91",
            "linked": True,
        },
    }
    manifest = {
        "inventory_complete": True,
        "complete": True,
        "repository": "acme/jobs",
        "id": "test",
        "pr_number": PR.number,
        "head_sha": PR.head_sha,
        "base_sha": PR.base_sha,
        "finding_verification": {"verdicts": [row]},
        "finding_queue": {"counts": {"confirmed": 1}},
        "counts": {"reviewed": 2, "failed": 0, "pending": 0, "ignored": 0},
    }
    thread = ThreadDecision("thread", "build.ts", 13, prior().body, False)
    verdict = assess_technical_review(
        manifest,
        comments=[DRAFT],
        prior=[thread],
        previously_resolved=set(),
        held=[],
        failed_chunks=0,
        total_chunks=1,
        security_failed=False,
        dependency_failed=False,
        walkthrough_confidence=None,
    )
    assert not verdict.groups["new"] and len(verdict.groups["prior"]) == 1
    assert "confirmed_findings" in verdict.approval_reasons
    body = "\n".join(finding_check_lines(manifest, verdict, byte_budget=8000))
    assert "reported as a false positive" in body and "#discussion_r91" in body
    assert "versionados" not in body
    assert "remains open" not in verdict.reason
    assert "resolve 1 prior" not in body.lower()


def test_repeated_across_multiple_pushes_prefers_the_verified_current_thread():
    from mira.core.thread_history import assess_history

    records = queue_records([DRAFT])
    earlier = prior(thread_id="old", root_comment_id=83, original_head="d" * 40)
    relate_findings(Promotion({"conflicts": []}), PR, records, [earlier, prior()])
    context = next(iter(records.values()))["thread_history"]

    def compare_with(previous, current):
        return assess_history(
            context, {"disposition": "confirmed", "comparison": {"1": current, "2": previous}}
        )["thread_history"]

    match = compare_with("repeat", "repeat")
    assert match["reuse"] and match["thread_id"] == "thread"
    assert not compare_with("repeat", "new_evidence")["reuse"]
    assert not compare_with("repeat", "distinct")["reuse"]


@pytest.mark.parametrize("receipt_status", ["posted", "existing"])
def test_prior_posted_receipt_with_same_key_on_todays_sha_is_not_counted_as_new(receipt_status):
    from mira.core.finding_delivery import project_finding_verification
    from tests.test_finding_delivery import sample

    manifest, detail, _ = sample(["confirmed"], new_format=True)
    row = detail["items"][0]
    row["verdict"]["thread_history"] = {
        "thread_id": "t",
        "comment_id": 91,
        "reuse": True,
        "closure": "intentional",
        "pr_number": 14,
        "original_head": detail["head_sha"],
        "comparison": "repeat",
    }
    receipt = {"status": receipt_status, "thread_id": "t", "comment_id": 91, "surface": "inline"}
    projected, verdict = project_finding_verification(manifest, detail, threads={"0": receipt})
    assert projected["finding_verification"]["verdicts"][0]["thread_delivery"]["linked"]
    assert not verdict.groups["new"] and len(verdict.groups["prior"]) == 1
    assert not verdict.approval_allowed


@pytest.mark.parametrize("initial_match", [True, False])
async def test_retry_freezes_linked_items_before_the_first_github_write(
    stores, monkeypatch, initial_match
):
    from types import SimpleNamespace

    from mira.core import finding_threads
    from mira.core.thread_history import assess_history
    from mira.providers import github_finding_threads

    _, store, _ = stores
    first, second = coord.admit(stores, "retry", [DRAFT.title, "Fresh risk"])
    pr = replace(PR, number=7, head_sha="a" * 40)
    thread = prior(path="src/main.py", line=1, original_head=pr.head_sha)
    records = queue_records([replace(DRAFT, path=thread.path, line=1)])
    relate_findings(Promotion({"conflicts": []}), pr, records, [thread])
    history = next(iter(records.values()))["thread_history"]
    decision = assess_history(history, {"disposition": "confirmed", "comparison": {"1": "repeat"}})
    coord.verify_next(store, "confirmed", thread_history=decision["thread_history"])
    coord.verify_next(store, "confirmed")
    publish = AsyncMock(
        side_effect=[
            TimeoutError(),
            {
                second: {
                    "status": "existing",
                    "comment_id": 92,
                    "thread_id": "t2",
                    "surface": "inline",
                }
            },
        ]
    )
    changed = replace(thread, is_resolved=False)
    live = AsyncMock(side_effect=[[thread], [changed]] if initial_match else [[changed], [thread]])
    if not initial_match:
        publish.side_effect = [
            TimeoutError(),
            {
                first: {
                    "status": "existing",
                    "thread_id": "new-t",
                    "surface": "inline",
                    "comment_id": 100,
                },
                second: {
                    "status": "existing",
                    "thread_id": "t2",
                    "surface": "inline",
                    "comment_id": 92,
                },
            },
        ]
    monkeypatch.setattr(github_finding_threads, "deliver_finding_review", publish)
    monkeypatch.setattr(finding_threads.GitHubProvider, "get_all_bot_threads", live)
    auth = SimpleNamespace(
        get_bot_identity=AsyncMock(return_value="reviewer"),
        get_installation_token=AsyncMock(return_value="fixture"),
    )
    claim = store.claim_finding_review()
    await finding_threads.process_finding_review(store, auth, claim)
    assert store.finding_thread_deliveries("retry")[first]["status"] == (
        "existing" if initial_match else "queued"
    )
    with store.transaction(write=True) as cur:
        cur.execute("UPDATE ai_finding_threads SET available_at=0 WHERE status='queued'")
    retry = store.claim_finding_review()
    assert [e["candidate_key"] for e in retry["entries"]] == (
        [second] if initial_match else [first, second]
    )
    await finding_threads.process_finding_review(store, auth, retry)
    assert publish.await_count == 2 and live.await_count == 1
    assert store.finding_thread_deliveries("retry")[first]["comment_id"] == (
        91 if initial_match else 100
    )
    assert (
        publish.await_args_list[0].kwargs["review_marker"]
        == publish.await_args_list[1].kwargs["review_marker"]
    )
    assert store.finding_thread_deliveries("retry")[second]["comment_id"] == 92


def test_promoted_issue_links_the_source_discussion_without_inheriting_its_verdict():
    from mira.core.finding_threads import finding_thread_body
    from mira.core.thread_history import assess_history

    history = compare(prior(), number=7)["thread_history"]
    verdict = assess_history(
        history,
        {
            "disposition": "confirmed",
            "reason": "Packaging still fails.",
            "comparison": {"1": "repeat"},
        },
    )
    assert not verdict["thread_history"]["reuse"]
    body = finding_thread_body(PR, DRAFT, verdict, external_context=False)
    assert "Confirmed finding" in body
    assert (
        "https://github.com/acme/jobs/pull/7#discussion_r91" in body
        and "reported as a false positive" in body
    )
    assert "versionados" not in body
    restricted = finding_thread_body(PR, DRAFT, verdict, external_context=True)
    assert "discussion_r91" not in restricted
    distinct = assess_history(
        history,
        {
            "disposition": "confirmed",
            "reason": "A different trigger.",
            "comparison": {"1": "distinct"},
        },
    )
    assert "discussion_r91" not in finding_thread_body(PR, DRAFT, distinct, external_context=False)
