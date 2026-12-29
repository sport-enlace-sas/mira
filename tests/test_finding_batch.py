"""Pin and account for each finding independently when sharing an inference."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from mira.core.passes import _critique_verdicts
from mira.core.related_review_context import RelatedContext
from mira.core.report_delivery import ReportMeter
from tests import test_finding_queue as queue
from tests.test_finding_work import draft

stores = queue.stores
OWN = "acme/jobs"
HEAD = "e" * 40
CAROUSEL = "apps/frontends/gannar-bo/src/_components/games/carousel-workspace.tsx"
SIDEBAR = "apps/frontends/gannar-bo/src/_components/games/sidebar-menu-manager.tsx"


def add_findings(store):
    queue.completed_job(
        store,
        "audit",
        job=17,
        head="e",
        candidates=(
            "first",
            "different",
            "history",
            "security",
            "peer",
            "later",
        ),
    )
    store.attach_finding_delivery("audit", comment_id=91)
    for key, path, extra in (
        ("first", CAROUSEL, {}),
        ("different", "apps/frontends/gannar-bo/src/_components/wallet/payout.tsx", {}),
        ("history", CAROUSEL, {"thread_history": [{"id": 2}]}),
        ("security", SIDEBAR, {"source_pass": "security"}),
        ("peer", SIDEBAR, {}),
        ("later", SIDEBAR, {}),
    ):
        store.execute(
            "UPDATE ai_finding_candidates SET candidate_data=? WHERE candidate_key=?",
            (json.dumps({"path": path, "severity": "WARNING", **extra}), key),
        )


def test_claim_pairs_related_first_attempts_with_independent_leases(stores, monkeypatch):
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    store = stores[0]
    add_findings(store)
    first = store.claim_finding_verification(lane="current", group_related=True)
    peer = first["companion"]
    assert first["candidate_key"] == "first" and peer["candidate_key"] == "peer"
    assert first["claim_token"] != peer["claim_token"]
    assert store.finding_claim_is_current("audit", "peer", peer["claim_token"])
    assert store.finish_finding_verification(
        "audit", "first", first["claim_token"], {"disposition": "confirmed"}
    )
    assert store.retry_finding_verification(
        "audit", "peer", peer["claim_token"], "invalid reply", delay=0
    )
    store.execute("UPDATE ai_finding_candidates SET available_at=0 WHERE candidate_key='peer'")
    again = store.claim_finding_verification(lane="current", group_related=True)
    assert again["candidate_key"] == "peer" and again["attempt"] == 2
    assert "companion" not in again
    assert not store.finding_claim_is_current("audit", "peer", peer["claim_token"])
    assert store.finding_verification_detail("audit")["counts"]["confirmed"] == 1


def test_batch_disabled_or_ineligible_claims_stay_separate(stores, monkeypatch):
    store = stores[0]
    add_findings(store)
    monkeypatch.delenv("MIRA_VERIFY_FAST", raising=False)
    assert "companion" not in store.claim_finding_verification(lane="current", group_related=True)
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    for expected in ["different", "history", "security"]:
        one = store.claim_finding_verification(lane="current", group_related=True)
        assert one["candidate_key"] == expected
        assert "companion" not in one
    assert "companion" not in store.claim_finding_verification(lane="current")


def mock_model(pair, path, *, complete=None, writer=None):
    return SimpleNamespace(
        shared={
            "verification_batch": pair,
            "verification_manifest_id": "audit",
            "verification_candidate_key": path,
            "verification_head_sha": HEAD,
            "job_id": "17",
            "pr_key": OWN + "#15",
            "is_historical": lambda: False,
            "audit_trace": ReportMeter(writer or Mock()),
        },
        snapshot={"self_critique": {"version": 2}},
        scenario="self_critique",
        complete_with_tools=complete,
    )


async def grade(model, path, *, batch_allowed=True, fn=_critique_verdicts, head=HEAD):
    from mira.core.finding_batch import grade_finding

    refs = [RelatedContext(OWN, head, path, "2: render()", "anchor")]
    return await grade_finding(
        fn,
        model,
        [draft(path)],
        None,
        None,
        model,
        strict=True,
        batch_allowed=batch_allowed,
        audit_verdicts=True,
        supporting_evidence="Lookup " + path,
        sources_by_finding=[refs],
    )


async def test_grouped_critique_keeps_per_candidate_results_and_one_bill():
    from mira.core.finding_batch import FindingPair

    writer = Mock()
    pair = FindingPair()
    models = [mock_model(pair, path, writer=writer) for path in (CAROUSEL, SIDEBAR)]
    billed = {
        "id": "run",
        "steps": [
            {
                "provider": "claude",
                "model": "test",
                "result": "success",
                "session_wait_ms": 123,
                "inference_ms": 43,
                "usage": {"prompt_tokens": 57, "completion_tokens": 25, "cached_input_tokens": 3},
            }
        ],
    }

    async def respond(llm, comments, *_args, **kwargs):
        assert [c.path for c in comments] == [CAROUSEL, SIDEBAR]
        assert [[r.path for r in refs] for refs in kwargs["sources_by_finding"]] == [
            [CAROUSEL],
            [SIDEBAR],
        ]
        assert not llm.shared["is_historical"]()
        models[1].shared["is_historical"] = lambda: True
        assert llm.shared["is_historical"]()
        llm.shared["audit_trace"].observe(billed)
        return {1: {"index": 1, "reason": "sidebar"}, 0: {"index": 0, "reason": "carousel"}}

    fn = AsyncMock(side_effect=respond)
    results = await asyncio.gather(
        grade(models[0], CAROUSEL, fn=fn), grade(models[1], SIDEBAR, fn=fn)
    )
    assert [v[0]["reason"] for v in results] == ["carousel", "sidebar"]
    assert fn.await_count == writer.submit.call_count == 1
    assert writer.submit.call_args.args[0]["steps"] == billed["steps"]
    meters = [m.shared["audit_trace"] for m in models]
    assert all(list(m.runs) == ["run"] for m in meters)
    for field, value in (
        ("input_tokens", 57),
        ("output_tokens", 25),
        ("cached_input_tokens", 3),
        ("session_wait_ms", 123),
        ("inference_ms", 43),
    ):
        assert sum(m.summary()[field] for m in meters) == value


async def test_grouped_reply_missing_a_grade_keeps_the_valid_one():
    from mira.core.finding_batch import FindingPair

    pair = FindingPair()

    def verdict(reason):
        return json.dumps({"verdicts": [{"index": 0, "evidence": "proven", "reason": reason}]})

    complete = AsyncMock(side_effect=[verdict("carousel"), verdict("sidebar")])
    left, right = (mock_model(pair, path, complete=complete) for path in (CAROUSEL, SIDEBAR))
    answers = await asyncio.gather(grade(left, CAROUSEL), grade(right, SIDEBAR))
    assert [v[0]["reason"] for v in answers] == ["carousel", "sidebar"]
    assert complete.await_count == 2
    first, second = [a.kwargs["messages"][0]["content"] for a in complete.await_args_list]
    assert "[0] " + CAROUSEL in first and "[1] " + SIDEBAR in first
    assert SIDEBAR in second and CAROUSEL not in second


async def test_grouping_does_not_cross_revisions_or_evidence_boundaries():
    from mira.core.finding_batch import FindingPair

    for changed in ("manifest", "scope", "flow", "history"):
        pair = FindingPair()
        left, right = (mock_model(pair, path) for path in (CAROUSEL, SIDEBAR))
        if changed == "manifest":
            right.shared["verification_manifest_id"] = "other"
        if changed == "flow":
            right.snapshot["self_critique"]["version"] += 1
        fn = AsyncMock(return_value={0: {"index": 0}})
        await asyncio.gather(
            grade(left, CAROUSEL, fn=fn),
            grade(
                right,
                SIDEBAR,
                fn=fn,
                batch_allowed=changed != "history",
                head="f" * 40 if changed == "scope" else HEAD,
            ),
        )
        assert fn.await_count == 2
        assert all(len(x.args[1]) == 1 for x in fn.await_args_list)


async def test_unpaired_request_proceeds_if_another_claim_has_no_page():
    from mira.core.finding_batch import FindingPair

    pair = FindingPair()
    fn = AsyncMock(return_value={0: {"index": 0}})
    task = asyncio.create_task(grade(mock_model(pair, CAROUSEL), CAROUSEL, fn=fn))
    await asyncio.sleep(0)
    pair.decline()
    assert await asyncio.wait_for(task, 1) == {0: {"index": 0}}
    assert fn.await_count == 1 and len(fn.await_args.args[1]) == 1


async def test_duplicates_only_regrade_the_invalid_candidate_and_record_why():
    from mira.core.finding_batch import FindingPair

    pair = FindingPair()

    def verdict(index, reason):
        return {"index": index, "evidence": "proven", "reason": reason}

    complete = AsyncMock(
        side_effect=[
            json.dumps({"verdicts": [verdict(1, "sidebar"), verdict(0, "a"), verdict(0, "b")]}),
            json.dumps({"verdicts": [verdict(0, "carousel")]}),
        ]
    )
    left, right = (mock_model(pair, path, complete=complete) for path in (CAROUSEL, SIDEBAR))
    answers = await asyncio.gather(grade(left, CAROUSEL), grade(right, SIDEBAR))
    assert [v[0]["reason"] for v in answers] == ["carousel", "sidebar"]
    assert complete.await_count == 2
    second = complete.await_args_list[1].kwargs["messages"][0]["content"]
    assert CAROUSEL in second and SIDEBAR not in second
    assert pair.receipt(CAROUSEL)["independent_retry"] == "missing_or_ambiguous_index"
    assert "independent_retry" not in pair.receipt(SIDEBAR)


async def test_worker_rejects_peer_citation_and_preserves_the_other_result(tmp_path, monkeypatch):
    from dataclasses import asdict
    from unittest.mock import MagicMock

    from mira.ai.runtime import FlowProvider
    from mira.core.finding_work import _consume_turn
    from tests.test_saved_finding_verifier import OWN as REPO
    from tests.test_saved_finding_verifier import pull, save_objects

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("MIRA_VERIFY_FAST", "1")
    monkeypatch.setenv("MIRA_LATEST_ONLY", "1")
    editor = CAROUSEL.replace("carousel-workspace", "casino-curation-editor")
    files = {
        CAROUSEL: "export function renderPlay() {\n  return displayCards();\n}\n",
        editor: "export function saveRows() {\n  return persistOrder();\n}\n",
    }
    sha = save_objects(tmp_path, REPO, files)
    paths = [editor, CAROUSEL]
    claims = [
        {
            "manifest_id": "audit",
            "candidate_key": str(position),
            "job_id": 17,
            "attempt": 1,
            "claim_token": f"lease-{position}",
            "context": {"pr": asdict(pull(sha)), "installation_id": 1, "scope": {}},
            "candidate": {**asdict(draft(path)), "severity": "WARNING"},
        }
        for position, path in enumerate(paths, start=2)
    ]
    claims[0]["companion"] = claims[1]
    store = MagicMock()
    store.finding_claim_is_current.return_value = True
    runtime = SimpleNamespace(store=store, audit_writer=Mock(), managed=lambda: True)
    monkeypatch.setattr("mira.ai.runtime.current", lambda: runtime)
    prompts = []

    class Model(FlowProvider):
        def __init__(self):
            self.shared = {}
            self.scenario = "self_critique"
            self.snapshot = {"self_critique": {"version": 5}}
            self.runtime = runtime

        def for_scenario(self, scenario):
            return self

        async def complete_with_tools(self, *, messages, **kwargs):
            prompts.append(messages[0]["content"])
            self.shared["audit_trace"].observe({"id": "shared-run", "steps": []})
            return json.dumps(
                {
                    "verdicts": [
                        {
                            "index": i,
                            "basis": "local",
                            "evidence": "proven",
                            "relation": "supports",
                            "reachability": {
                                "kind": "direct",
                                "origin": 1,
                                "effect": 1,
                                "same_claim": True,
                                "guards_checked": True,
                            },
                            "reason": "The carousel directly returns the cards.",
                            "citations": [
                                {
                                    "repository": REPO,
                                    "path": CAROUSEL,
                                    "line": 2,
                                    "quote": "return displayCards();",
                                }
                            ],
                        }
                        for i in (0, 1)
                    ]
                }
            )

    monkeypatch.setattr("mira.llm.create_llm", lambda _: Model())
    await _consume_turn(
        store,
        SimpleNamespace(get_installation_token=AsyncMock(return_value="local-fixture")),
        claims[0],
    )
    assert len(prompts) == 1
    assert CAROUSEL in prompts[0] and editor in prompts[0]
    done = store.finish_finding_verification.call_args.args
    retry = store.retry_finding_verification.call_args
    assert done[:3] == ("audit", "3", "lease-3") and done[3]["disposition"] == "confirmed"
    assert retry.args[:3] == ("audit", "2", "lease-2") and "citation" in retry.args[3]
    assert done[3]["metrics"]["run_ids"] == retry.kwargs["metrics"]["run_ids"] == ["shared-run"]
    assert done[3]["metrics"]["grouped_verification"]["peer"] == "2"
    assert retry.kwargs["metrics"]["grouped_verification"]["peer"] == "3"
