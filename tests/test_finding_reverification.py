"""Managed GitHub findings retain their final disposition at the reviewed SHA."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.config import MiraConfig
from mira.core.engine import ReviewEngine
from mira.core.related_review_context import RelatedContext
from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
from mira.llm.provider import LLMProvider
from mira.models import PRInfo

HEAD = "a" * 40
PATH = "src/worker.py"
CALLER = "src/runner.py"
PATCH = (
    "diff --git a/src/worker.py b/src/worker.py\n--- a/src/worker.py\n+++ b/src/worker.py\n"
    "@@ -1,2 +1,2 @@\n-old_value = get_value()\n-old_count = 1\n"
    "+value = get_value()\n+count = 0\n"
)


def grade(index, evidence, relation, reason, path=None, line=1, quote=""):
    return {
        "index": index,
        "basis": "caller" if path != PATH else "local",
        "evidence": evidence,
        "relation": relation,
        "reachability": {
            "kind": "direct",
            "origin": 1,
            "effect": 1,
            "same_claim": True,
            "guards_checked": True,
        },
        "reason": reason,
        "citations": [{"repository": "acme/jobs", "path": path, "line": line, "quote": quote}]
        if path
        else [],
    }


@pytest.fixture
def managed_review(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))

    async def run(
        verdicts, lookup=None, *, include_local=True, files=None, initial_refs=None, excluded=()
    ):
        proposals = [
            ("Missing runner guard", 1, "The runner consumes the value without validation."),
            ("Lost starting count", 2, "The worker resets the initial count to zero."),
        ]
        if not include_local:
            proposals.pop()
        comments = [
            {
                "path": PATH,
                "line": line,
                "severity": "warning",
                "category": "bug",
                "title": title,
                "body": body,
                "existing_code": ["value = get_value()", "count = 0"][line - 1],
                "confidence": 0.98,
            }
            for title, line, body in proposals
        ]
        model = MagicMock(spec=LLMProvider)
        model.count_tokens.return_value = 100
        model.usage = {}
        model.review = AsyncMock(
            return_value=json.dumps(
                {
                    "comments": comments,
                    "key_issues": [],
                    "summary": "",
                    "metadata": {"reviewed_files": 1},
                }
            )
        )
        model.complete_with_tools = AsyncMock(
            side_effect=[
                json.dumps({"verdicts": result}) if isinstance(result, list) else result
                for result in verdicts
            ]
        )
        provider = SimpleNamespace(
            get_file_history=AsyncMock(return_value={}),
            find_consumer_uses=AsyncMock(return_value=[]),
        )
        if files:

            async def source(pr, path, sha):
                assert (pr.owner, pr.repo, sha) == ("acme", "jobs", HEAD)
                assert path not in excluded
                return files[path]

            provider.get_repo_tree = AsyncMock(return_value=list(files))
            provider.get_file_content = source
        if initial_refs is not None:
            monkeypatch.setattr(
                "mira.core.finding_context.finding_context",
                AsyncMock(return_value=(initial_refs, "searched")),
            )
        if lookup is not None:
            monkeypatch.setattr("mira.core.finding_context.missing_finding_context", lookup)
        config = MiraConfig()
        config.filter.exclude_patterns.extend(excluded)
        config.review.exact_coverage = True
        config.review.walkthrough = config.review.agentic_tools = config.review.code_context = False
        config.review.security_pass = config.review.dependency_overlap = config.review.osv_scan = (
            False
        )
        engine = ReviewEngine(config, model, provider=provider)
        engine._defer_narrative = True
        engine._pr_info = PRInfo("", "", "main", "feature", "", 1, "acme", "jobs", HEAD, "b" * 40)
        engine._review_snapshot = ReviewSnapshot(PATCH, (ChangedPath(PATH),), (), "b" * 40)
        result = await engine._review_diff_internal(PATCH)
        return result, model

    return run


@pytest.mark.parametrize(
    ("new_grade", "relation", "actual_line", "expected"),
    [
        ("proven", "supports", "publish(value)", "accepted"),
        ("unsupported", "contradicts", "publish(validate(value))", "discarded"),
    ],
)
async def test_rechecks_only_missing_candidate_using_inspected_frozen_source(
    managed_review,
    new_grade,
    relation,
    actual_line,
    expected,
):
    async def lookup(reader, pr, sha, candidate, reason, *, known):
        assert (pr.owner, pr.repo, sha) == ("acme", "jobs", HEAD)
        assert candidate.title == "Missing runner guard" and "runner" in reason
        return [
            RelatedContext("acme/jobs", HEAD, CALLER, f"12: {actual_line}", "caller", "", 12)
        ], "searched"

    first = [
        grade(0, "unsupported", "missing_context", "The runner implementation is missing."),
        grade(
            1,
            "proven",
            "supports",
            "The changed worker sets the count to zero.",
            PATH,
            2,
            "count = 0",
        ),
    ]
    reason = (
        "The runner publishes the value directly."
        if expected == "accepted"
        else "The runner validates the value before publishing."
    )
    result, model = await managed_review(
        [first, [grade(0, new_grade, relation, reason, CALLER, 12, actual_line)]],
        lookup,
    )
    assert not result.verification_pending
    rows = result.coverage_manifest["finding_verification"]["verdicts"]
    assert [(r["title"], r.get("disposition")) for r in rows] == [
        ("Missing runner guard", expected),
        ("Lost starting count", "accepted"),
    ]
    assert rows[0]["sources"] == [
        {"repository": "acme/jobs", "sha": HEAD, "path": CALLER, "line": 12}
    ]
    assert rows[0]["lookup_status"] == "searched" and rows[0]["reason"] == reason
    assert rows[1]["sources"] == [{"repository": "acme/jobs", "sha": HEAD, "path": PATH, "line": 2}]
    expected_inline = (
        ["Missing runner guard", "Lost starting count"]
        if expected == "accepted"
        else ["Lost starting count"]
    )
    assert [c.title for c in result.comments] == expected_inline
    assert not result.unverified_findings
    assert model.review.await_count == 1 and model.complete_with_tools.await_count == 2
    second_prompt = model.complete_with_tools.await_args_list[1].kwargs["messages"][0]["content"]
    assert actual_line in second_prompt and "Lost starting count" not in second_prompt
    assert "The runner implementation is missing." in second_prompt
    assert actual_line not in json.dumps(rows)


@pytest.mark.parametrize("status", ["no_matches", "unavailable", "partial"])
async def test_absent_context_never_becomes_a_clean_technical_check(managed_review, status):
    ref = RelatedContext("acme/jobs", HEAD, CALLER, "12: consume(value)", "caller", "", 12)
    lookup = AsyncMock(return_value=([ref] if status == "partial" else [], status))
    # An unsupported label plus an invented “contradiction” does not settle the claim.
    initial = grade(
        0,
        "unsupported",
        "contradicts",
        "Cannot see a runner guard.",
        CALLER,
        12,
        "nothing ever reads this value",
    )
    result, model = await managed_review([[initial]], lookup, include_local=False)
    assert result.verification_pending and result.coverage_manifest["verification_pending"]
    assert (
        ReviewEngine(MiraConfig(), model)._check_status_key(
            PRInfo("", "", "", "", "", 1, "acme", "jobs"),
            result,
        )
        == "incomplete"
    )
    (row,) = result.coverage_manifest["finding_verification"]["verdicts"]
    assert row["disposition"] == "pending" and row["lookup_status"] == status
    assert row["reason"] and row["sources"] == []
    assert not result.comments and [c.title for c in result.unverified_findings] == [row["title"]]
    assert "pending" in result.summary.casefold()
    assert model.complete_with_tools.await_count == 1


@pytest.mark.parametrize("second", ["inference_error", "plausible", "invented", "diff_only"])
async def test_failed_or_uninspected_second_verdict_preserves_other_outcomes(
    managed_review, second
):
    src = RelatedContext("acme/jobs", HEAD, CALLER, "12: dispatch(value)", "caller", "", 12)
    lookup = AsyncMock(return_value=([src], "searched"))
    stable = grade(
        1,
        "unsupported",
        "contradicts",
        "Zero is assigned on the changed line.",
        PATH,
        2,
        "count = 0",
    )
    initial = grade(0, "plausible", "missing_context", "Need the dispatch implementation.")
    responses = {
        "inference_error": RuntimeError("private upstream details"),
        "plausible": [
            grade(
                0,
                "plausible",
                "missing_context",
                "The call is visible but its input is unknown.",
                CALLER,
                12,
                "dispatch(value)",
            )
        ],
        "invented": [
            grade(
                0,
                "unsupported",
                "contradicts",
                "The call validates explicitly.",
                CALLER,
                12,
                "dispatch(validate(value))",
            )
        ],
        "diff_only": [
            grade(
                0,
                "unsupported",
                "contradicts",
                "The worker obtains the value.",
                PATH,
                1,
                "value = get_value()",
            )
        ],
    }
    result, model = await managed_review([[initial, stable], responses[second]], lookup)
    rows = result.coverage_manifest["finding_verification"]["verdicts"]
    assert [(r.get("disposition"), r.get("lookup_status")) for r in rows] == [
        ("pending", "searched"),
        ("discarded", "not_required"),
    ]
    assert result.verification_pending and not result.comments
    assert [c.title for c in result.unverified_findings] == ["Missing runner guard"]
    assert "private upstream details" not in json.dumps(rows)
    assert model.complete_with_tools.await_count == 2


@pytest.mark.parametrize(
    "gap",
    [
        "The dependency type is not shown in the diff, so it cannot be verified.",
        "El esquema de salida no se muestra en el diff y falta contexto para verificarlo.",
    ],
)
async def test_a_real_quote_does_not_turn_an_admitted_source_gap_into_a_contradiction(
    managed_review, gap
):
    initial = grade(0, "unsupported", "contradicts", gap, PATH, 1, "value = get_value()")
    lookup = AsyncMock(return_value=([], "no_matches"))
    result, _ = await managed_review([[initial]], lookup, include_local=False)
    (row,) = result.coverage_manifest["finding_verification"]["verdicts"]
    assert (row["disposition"], row["lookup_status"]) == ("pending", "no_matches")
    assert result.verification_pending and not result.comments


@pytest.mark.parametrize("malformed", ["grade", "relation"])
async def test_malformed_verdict_cannot_erase_another_candidates_verified_result(
    managed_review, malformed
):
    good = grade(1, "proven", "supports", "The count is reset.", PATH, 2, "count = 0")
    bad = grade(0, "unsupported", "contradicts", "The runner already handled this.")
    bad["evidence" if malformed == "grade" else "relation"] = {"unexpected": "shape"}
    result, _ = await managed_review([[bad, good]], AsyncMock(return_value=([], "no_matches")))
    rows = result.coverage_manifest["finding_verification"]["verdicts"]
    assert [r["disposition"] for r in rows] == ["pending", "accepted"]
    assert result.verification_pending and [c.title for c in result.comments] == [
        "Lost starting count"
    ]


async def test_prefetched_excluded_path_cannot_be_used_as_a_contradiction(managed_review):
    actual = "publish(validate(value))"
    ref = RelatedContext("acme/jobs", HEAD, CALLER, f"12: {actual}", "consumer", "publish", 12)
    first = grade(
        0, "unsupported", "contradicts", f"The runner validates in {CALLER}:12.", CALLER, 12, actual
    )
    files = {PATH: "value = get_value()\ncount = 0", CALLER: "\n" * 11 + actual}
    result, _ = await managed_review(
        [[first]], include_local=False, initial_refs=[ref], files=files, excluded=(CALLER,)
    )
    (row,) = result.coverage_manifest["finding_verification"]["verdicts"]
    assert row["disposition"] == "pending" and row["sources"] == []
    assert not result.coverage_manifest["finding_verification"]["sources"]


async def test_real_reader_resolves_explicit_source_for_the_second_managed_verdict(managed_review):
    actual = "publish(validate(value))"
    files = {
        PATH: "value = get_value()\ncount = 0",
        CALLER: "\n" * 10 + "if value is not None:\n    " + actual,
    }
    first = grade(0, "plausible", "missing_context", f"Need the caller in {CALLER}:12.")
    second = grade(
        0,
        "unsupported",
        "contradicts",
        "The runner checks the value before publishing.",
        CALLER,
        12,
        actual,
    )
    result, model = await managed_review([[first], [second]], include_local=False, files=files)
    (row,) = result.coverage_manifest["finding_verification"]["verdicts"]
    assert row["disposition"] == "discarded" and row["sources"] == [
        {"sha": HEAD, "repository": "acme/jobs", "path": CALLER, "line": 12},
    ]
    assert not result.verification_pending and model.complete_with_tools.await_count == 2
    prompt = model.complete_with_tools.await_args_list[1].kwargs["messages"][0]["content"]
    assert "11: if value is not None:\n12:     publish(validate(value))" in prompt


async def test_second_pass_keeps_connected_contract_and_mock_without_repeating_windows(
    managed_review,
):
    # The resolver returned both ends of a long but bounded contract and the real call site.
    lines = [f"{i}: const field_{i} = schema.describe('{str(i) * 62}');" for i in range(1, 36)]
    contract = "src/output.ts"
    root = RelatedContext(
        "acme/jobs", HEAD, contract, "\n".join(lines[:23]), "reference", "schema", 1
    )
    tail_source = "35: const sample = schema.nullable();"
    tail = RelatedContext(
        "acme/jobs",
        HEAD,
        contract,
        "\n".join(lines[20:34] + [tail_source]),
        "reference",
        "sample",
        35,
    )
    mock = RelatedContext(
        "acme/jobs", HEAD, CALLER, "12: publish({id: job.id})", "reference", "publish", 12
    )
    router = RelatedContext(
        "acme/jobs", HEAD, "src/router.ts", "5: route.output(outputSchema)", "reference", "route", 5
    )
    first = grade(0, "plausible", "missing_context", "Need the mock and the output contract.")
    last = grade(
        0,
        "proven",
        "supports",
        "The call lacks the required output field.",
        contract,
        35,
        "const sample = schema.nullable();",
    )
    last["reachability"].update(kind="caller", origin=2)
    last["citations"].append(
        {"repository": "acme/jobs", "path": CALLER, "line": 12, "quote": "publish({id: job.id})"}
    )
    for n in (5, 21, 24):
        last["citations"].append(
            {
                "repository": "acme/jobs",
                "path": contract,
                "line": n,
                "quote": lines[n - 1].split(": ", 1)[1],
            }
        )
    last["citations"].append(
        {
            "repository": "acme/jobs",
            "path": router.path,
            "line": 5,
            "quote": "route.output(outputSchema)",
        }
    )
    result, model = await managed_review(
        [[first], [last]],
        AsyncMock(return_value=([root, tail, mock, router], "searched")),
        include_local=False,
    )
    (row,) = result.coverage_manifest["finding_verification"]["verdicts"]
    assert row["disposition"] == "accepted" and len(row["sources"]) == 6
    assert [r["path"] for r in row["sources"][:3]] == [contract, CALLER, router.path]
    prompt = model.complete_with_tools.await_args_list[1].kwargs["messages"][0]["content"]
    assert prompt.count(lines[21]) == 1


async def test_supplemental_grading_accepts_one_frozen_source_without_replaying_a_review(
    monkeypatch,
):
    from mira.core import passes
    from mira.models import ReviewComment, Severity

    finding = ReviewComment(
        PATH, 1, None, Severity.WARNING, "bug", "Caller guard", "Needs validation.", 0.9
    )
    source = RelatedContext(
        "acme/jobs", HEAD, CALLER, "12: publish(validate(value))", "reference", "", 12
    )
    stale = RelatedContext(
        "acme/jobs", "main", CALLER, "13: skip_check(value)", "reference", "", 13
    )
    model = AsyncMock()

    def unexpected_provider(_):
        raise AssertionError("The thread's verifier was already selected")

    monkeypatch.setattr(passes, "_indexing_llm", unexpected_provider)
    model.complete_with_tools.return_value = json.dumps(
        {
            "verdicts": [
                grade(
                    0,
                    "unsupported",
                    "contradicts",
                    "The caller validates before publishing.",
                    CALLER,
                    12,
                    "publish(validate(value))",
                ),
                grade(
                    1,
                    "unsupported",
                    "contradicts",
                    "The caller skips the check.",
                    CALLER,
                    13,
                    "skip_check(value)",
                ),
            ]
        }
    )
    rows = await passes.grade_finding_sources(
        model,
        [finding, finding],
        [[source], [stale]],
        supporting_evidence="Original caller question",
        supplemental=True,
    )
    assert [(r["disposition"], r["lookup_status"]) for r in rows] == [
        ("discarded", "searched"),
        ("pending", "searched"),
    ]
    assert rows[0]["sources"] == [
        {"repository": "acme/jobs", "sha": HEAD, "path": CALLER, "line": 12}
    ]
    assert rows[1]["sources"] == [] and model.complete_with_tools.await_count == 1


@pytest.mark.parametrize("invalid_last", [False, True])
async def test_provider_exceeding_citation_limit_retains_decisive_sources_and_checks_extras(
    invalid_last,
):
    from mira.core.passes import grade_finding_sources
    from mira.models import ReviewComment, Severity

    finding = ReviewComment(
        PATH, 1, None, Severity.WARNING, "bug", "Contract guard", "Checks dispatch.", 0.9
    )
    locations = [(PATH, n, f"check({n})") for n in range(1, 12)]
    locations.extend(
        [(CALLER, 31, "dispatch(validate(value))"), ("src/output.py", 52, "return validated")]
    )
    refs = [
        RelatedContext("acme/jobs", HEAD, p, f"{n}: {code}", "reference", "", n)
        for p, n, code in locations
    ]
    proposed = grade(0, "unsupported", "contradicts", "The caller enforces the checked contract.")
    proposed["citations"] = [
        {"repository": "acme/jobs", "path": p, "line": n, "quote": code} for p, n, code in locations
    ]
    if invalid_last:
        proposed["citations"][-1]["quote"] = "return unverified"
    model = AsyncMock()
    model.complete_with_tools.return_value = json.dumps({"verdicts": [proposed]})
    (row,) = await grade_finding_sources(
        model, [finding], [refs], indexing_llm=model, supplemental=True
    )
    assert row["disposition"] == ("pending" if invalid_last else "discarded")
    assert len(row["sources"]) <= 12
    if not invalid_last:
        assert [r["path"] for r in row["sources"][:3]] == [PATH, CALLER, "src/output.py"]
    schema = model.complete_with_tools.await_args.kwargs["tools"][0]["function"]["parameters"]
    assert schema["properties"]["verdicts"]["items"]["properties"]["citations"]["maxItems"] == 12
