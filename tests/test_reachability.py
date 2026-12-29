"""A legal input, a real transport failure, and an invented API payload differ."""

import json
from unittest.mock import AsyncMock

import pytest

from mira.core.passes import _grounded_verdict
from mira.core.related_review_context import RelatedContext
from tests.test_saved_finding_verifier import OWN, candidate, decision, save_objects, verify

PATH = "src/client.ts"
PIN = "a" * 40
BODY = "An HTTP 500 with JSON null reaches the handler and throws."


def scenario(kind="response", **kw):
    return {"kind": kind, "origin": 1, "effect": 2, "same_claim": True, "guards_checked": True} | kw


def check(proof, producer, *, path="src/server.ts", reason=BODY):
    lines = [(path, producer), (PATH, "return body.message;")]
    finding = candidate(PATH, 2)
    finding.body = reason
    evidence = [
        RelatedContext(OWN, PIN, f, f"{i}: {code}", "reference", line=i)
        for i, (f, code) in enumerate(lines, 1)
    ]
    grade = json.loads(
        decision(
            "proven",
            "supports",
            reason,
            [(OWN, f, i, code) for i, (f, code) in enumerate(lines, 1)],
        )
    )["verdicts"][0]
    grade["reachability"] = proof
    return _grounded_verdict(finding, grade, evidence, second=False)


@pytest.mark.parametrize(
    "proof,producer,path",
    [
        (scenario("direct"), "const body = await response.json();", PATH),
        (scenario(), "const example = 'Response.json(null, {status: 500})';", PATH),
        (scenario(), "return Response.json(null, {status: 400}); // 500", "src/route.ts"),
        (scenario(), "return Response.json({value:null}, {status:500});", "src/route.ts"),
        (scenario(), "return Response.json(null, {status: 500});", "docs/routes.md"),
        (scenario("contract"), "const r = await fetch(url);", PATH),
        (scenario(), "if (response.status === 500) return null;", PATH),
        (scenario(), "return Response.json(null, {status: 400});", "src/server.ts"),
        (scenario(), "return Response.json({message}, {status: 500});", "src/server.ts"),
        (scenario(), "return Response.json(null, {status: 500});", "tests/server.spec.ts"),
        (scenario(), "// return Response.json(null, {status: 500});", "src/server.ts"),
        (scenario(), "mockResolvedValue(Response.json(null, {status: 500}));", "src/server.ts"),
    ],
)
def test_client_cannot_invent_upstream_payload(proof, producer, path):
    row = check(proof, producer, path=path)
    assert row["disposition"] == "pending" and row["reason"].endswith("?")
    assert row["reachability"]["status"] == "unverified"


@pytest.mark.parametrize(
    "proof",
    [
        None,
        {},
        scenario(origin=True),
        scenario(effect=9),
        scenario(origin=0),
        scenario(same_claim=False),
        scenario(guards_checked=False),
        scenario("unknown"),
        scenario("transport"),
    ],
)
def test_invalid_or_shifted_scenario_cannot_confirm(proof):
    row = check(proof, "return publish(value);", reason="The value is published.")
    assert row["disposition"] == "pending"


def test_producer_and_effect_are_auditable():
    row = check(scenario(), "return Response.json(null, {status: 500});")
    assert row["disposition"] == "accepted"
    trace = row["reachability"]
    assert trace["origin"]["sha"] == PIN and trace["origin"]["line"] == 1
    assert trace["effect"]["path"] == PATH and trace["effect"]["line"] == 2


def test_network_failure_needs_real_io_without_an_invented_payload():
    row = check(
        scenario("transport"),
        "const r = await fetch(url);",
        reason="A network failure bypasses the guard.",
    )
    assert row["disposition"] == "accepted"


async def test_saved_verifier_asks_for_producer_before_confirming(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    sha = save_objects(tmp_path, OWN, {PATH: "const r = await fetch(url);\nreturn body.message;\n"})
    f = candidate(PATH, 2)
    f.body = BODY
    model = AsyncMock()
    reply = json.loads(
        decision(
            "proven",
            "supports",
            BODY,
            [(OWN, PATH, 1, "const r = await fetch(url);"), (OWN, PATH, 2, "return body.message;")],
        )
    )
    reply["verdicts"][0].update(basis="local", reachability=scenario("direct"))
    model.complete_with_tools.return_value = json.dumps(reply)
    result = await verify(sha, f, model)
    assert result["disposition"] == "inconclusive" and "producer" in result["question"]
    assert result["reachability"]["status"] == "unverified"
    item = model.complete_with_tools.await_args.kwargs["tools"][0]["function"]["parameters"][
        "properties"
    ]["verdicts"]["items"]
    assert "reachability" in item["required"]


def test_base_indices_cannot_be_reassigned_to_head():
    from mira.core.reachability import indices

    assert indices(scenario(), {2: 1}) == scenario(origin=0, effect=1)


def test_citation_retry_preserves_both_roles_without_source_text():
    from mira.core.citation_recovery import CitationRecovery

    page = CitationRecovery(None, "case", {})
    refs = [RelatedContext(OWN, PIN, PATH, "1: return save(x);", "anchor")]
    grade = json.loads(
        decision("proven", "supports", "The result is saved.", [(OWN, PATH, 1, "return save(x);")])
    )["verdicts"][0]
    grade["reachability"] = scenario("direct", effect=1)
    page.begin_page(refs, "rules")
    page.remember(grade, refs)
    assert "return save" not in str(page.pages)
    restored = CitationRecovery(None, "case", {"pages": page.pages})
    recovered, _ = restored.begin_page(refs, "rules")
    assert recovered["reachability"] == grade["reachability"]


def test_only_real_cleanup_in_the_affected_test_can_prove_a_harness_leak():
    from mira.core.reachability import verify_path

    path = "reports/database.pg.spec.ts"
    finding = candidate(path, 37)
    finding.title = "Release the client when rollback fails"
    finding.body = "If ROLLBACK rejects the client is not released."
    finding.category = "resource-leak"

    def loc(n):
        return {"path": path, "repository": OWN, "sha": PIN, "line": n}

    lines = [(loc(37), "await client.query('ROLLBACK');"), (loc(38), "client.release();")]
    grade = {"reachability": scenario("transport"), "reason": "The only client leaks."}
    assert verify_path(finding, grade, lines)["status"] == "verified"
    for fake in [
        (loc(37), "await mock.query('ROLLBACK');"),
        (loc(37), "await client.query('ROLLBACK'); // mock()"),
        ({**loc(37), "sha": "b" * 40}, lines[0][1]),
    ]:
        assert verify_path(finding, grade, [fake, lines[1]])["status"] == "unverified"
    finding.title = "Missing test coverage"
    assert verify_path(finding, grade, lines)["status"] == "unverified"
