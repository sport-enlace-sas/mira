"""Static verification against immutable, local Git objects without executing repository code."""

import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import AsyncMock

import pytest

from mira.config import MiraConfig, RelatedReviewContract
from mira.models import PRInfo, ReviewComment, Severity
from mira.providers.github import GitHubProvider

OWN = "acme/billing"
ANCHOR = "src/ledger.py"
CALLER = "legacy/settlement.py"
TEST = "tests/regression/test_dispatch.py"


def save_objects(tmp_path, repository, files):
    checkout = Path(mkdtemp(prefix=repository.replace("/", "-"), dir=tmp_path))

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Mira",
                "-c",
                "user.email=mira@example.invalid",
                *args,
            ],
            cwd=checkout,
            text=True,
        ).strip()

    git("init", "-q")
    for name, contents in files.items():
        dest = checkout / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(contents)
    git("add", ".")
    git("commit", "-qm", "pinned source")
    sha = git("rev-parse", "HEAD")
    digest = hashlib.sha256(f"{repository}@{sha}".encode()).hexdigest()
    mirror = tmp_path / "_consumer_objects" / digest
    mirror.parent.mkdir(exist_ok=True)
    git("clone", "--bare", "-q", str(checkout), str(mirror))
    return sha


def pull(sha):
    return PRInfo("review", "", "main", "feature", "", 1, *OWN.split("/"), sha, "a" * 40)


def candidate(path=ANCHOR, line=1):
    return ReviewComment(
        path,
        line,
        None,
        Severity.WARNING,
        "bug",
        "Missing publication guard",
        "An unchanged caller can dispatch_invoice before validating the invoice.",
        0.95,
    )


def decision(
    evidence="unsupported",
    relation="contradicts",
    reason="All invoices are validated before dispatch.",
    cites=(),
):
    return json.dumps(
        {
            "verdicts": [
                {
                    "index": 0,
                    "basis": "caller",
                    "reachability": {
                        "kind": "direct",
                        "origin": 1,
                        "effect": 1,
                        "same_claim": True,
                        "guards_checked": True,
                    },
                    "evidence": evidence,
                    "relation": relation,
                    "reason": reason,
                    "citations": [
                        {"repository": repo, "path": path, "line": line, "quote": quote}
                        for repo, path, line, quote in cites
                    ],
                }
            ]
        }
    )


def verifier():
    from mira.core.saved_finding_verifier import verify_saved_finding

    return verify_saved_finding


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    return save_objects(
        tmp_path,
        OWN,
        {
            ANCHOR: "def dispatch_invoice(invoice):\n    return publish(invoice)\n",
            CALLER: "from src.ledger import dispatch_invoice\nif validate(invoice):\n    dispatch_invoice(invoice)\n",
            TEST: "from src.ledger import dispatch_invoice\nassert dispatch_invoice(validated_invoice)\n",
            "internal/private.py": "dispatch_invoice(unauthorized_invoice)\n",
            "vendor/dependency.py": "dispatch_invoice(vendor_sentinel)\n",
        },
    )


async def verify(sha, finding, model, scope=None):
    return await verifier()(
        GitHubProvider("local-fixture"),
        pull(sha),
        finding,
        llm=model,
        indexing_llm=model,
        scope=scope or {},
        reason="",
    )


@pytest.mark.parametrize("from_test", [False, True])
async def test_changed_ui_and_browser_test_share_pinned_evidence_across_review_batches(
    tmp_path, monkeypatch, from_test
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    component = "src/widgets/picker.tsx"
    browser = "tests/e2e/catalog.spec.ts"
    ignored = "tests/e2e/output.spec.ts"
    locator = (
        'await page.getByTestId("product-backdrop").click()'
        if from_test
        else """await page.addStyleTag({content: '[data-testid="product-backdrop"] {transition: 2s}'})"""
    )
    decoys = {
        "tests/a.md": locator,
        "tests/a.ts": locator,
        "tests/b.ts": locator,
        "tests/b.spec.ts": "// " + locator,
        "tests/c.spec.ts": "// " + locator,
        "src/a.md": '<div data-testid="product-backdrop" />',
        "src/b.tsx": '// <div data-testid="product-backdrop" />',
        "src/c.tsx": '// <div data-testid="product-backdrop" />',
    }
    sha = save_objects(
        tmp_path,
        OWN,
        {
            **decoys,
            component: 'if (!open) resetPointer()\n<div data-testid="product-backdrop" />\n',
            browser: "expect(dialog).toBeVisible()\n"
            + ("// Open the dialog and record its position\n" * 13 if from_test else "")
            + locator
            + "\n"
            + "// Let the transition continue\n" * 8
            + "await page.mouse.click(x, y)\nexpect(reopened).toBeTruthy()\n",
            ignored: "page.getByTestId('product-backdrop').click()\nforbidden_example()\n",
        },
    )
    path, proof = (browser, "expect(dialog)") if from_test else (component, "if (!open)")
    finding = candidate(path)
    finding.title = "Missing implementation" if from_test else "Missing browser test"
    finding.body = "A click during exit may be swallowed."
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(cites=[(OWN, path, 1, proof)])
    await verify(
        sha,
        finding,
        model,
        {
            "changed_paths": dict.fromkeys([component, browser, ignored, *decoys]),
            "coverage_exclusions": [[ignored, "Generated output"]],
        },
    )
    prompt = model.complete_with_tools.await_args.kwargs["messages"][0]["content"]
    assert component in prompt and browser in prompt
    assert "resetPointer()" in prompt and "expect(reopened)" in prompt
    assert "forbidden_example" not in prompt
    assert "same test ID" in prompt


async def test_rejects_with_unchanged_caller_guard_and_searches_tests_outside_diff(frozen):
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        cites=[(OWN, CALLER, 2, "if validate(invoice):")]
    )
    result = await verify(
        frozen, candidate(), model, {"coverage_exclusions": [["internal/private.py", "Private"]]}
    )
    assert result["disposition"] == "rejected" and result["sources"] == [
        {"repository": OWN, "sha": frozen, "path": CALLER, "line": 2}
    ]
    prompt = model.complete_with_tools.await_args.kwargs["messages"][0]["content"]
    assert CALLER in prompt and TEST in prompt and "validated_invoice" in prompt
    assert "unauthorized_invoice" not in prompt and "vendor_sentinel" not in prompt
    assert {(r["repository"], r["sha"]) for r in result["inspected_sources"]} == {(OWN, frozen)}
    assert "validate(invoice)" not in json.dumps(result["sources"])


async def test_supersession_is_not_a_verification_failure(frozen):
    from mira.exceptions import ReviewSnapshotChanged

    model = AsyncMock()
    model.complete_with_tools.side_effect = ReviewSnapshotChanged
    with pytest.raises(ReviewSnapshotChanged):
        await verify(frozen, candidate(), model)


@pytest.mark.parametrize("bad", ["malformed", "model_unavailable", "invalid_quote"])
async def test_invalid_inference_is_retryable_not_terminal(frozen, bad):
    from mira.core.saved_finding_verifier import (
        FindingCitationMismatch,
        FindingVerificationUnavailable,
    )

    model = AsyncMock()
    if bad == "model_unavailable":
        model.complete_with_tools.side_effect = TimeoutError("simulated model timeout")
    elif bad == "malformed":
        model.complete_with_tools.return_value = "{}"
    else:
        model.complete_with_tools.return_value = decision(
            cites=[(OWN, CALLER, 2, "invented validation")]
        )
    error = FindingCitationMismatch if bad == "invalid_quote" else FindingVerificationUnavailable
    with pytest.raises(error):
        await verify(frozen, candidate(), model)


async def test_missing_runtime_input_remains_inconclusive_with_specific_reason(frozen):
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "plausible",
        "missing_context",
        "The signed invoice format negotiated by the external provider is unavailable.",
    )
    row = await verify(frozen, candidate(), model)
    assert row["disposition"] == "inconclusive" and "signed invoice format" in row["reason"]
    assert any(r["path"] == CALLER for r in row["inspected_sources"])


@pytest.mark.parametrize("property_literal", [False, True])
async def test_followup_reads_named_helper_outcome_caller_and_contract_before_noisy_imports(
    tmp_path, monkeypatch, property_literal
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    anchor = "src/entry.ts"
    implementation = "src/units.ts"
    contract = "contracts/result.ts"
    imports = [f"import {{ auditPart{i} }} from './part{i}';" for i in range(9)]
    parts = " + ".join(f"auditPart{i}(value)" for i in range(9))
    lines = [
        "export function allowedUnits(value: number) {",
        *["  // Preserve the original units until validation finishes."] * 15,
        "  return value > 0;",
        "}",
        *([""] * 12),
        "export class InvoiceCalculator {",
        "  scoreInvoice(value: number) {",
        "    if (value === 0) return { accepted: 0 };",
        *["    // Record each adjustment before calculating the result."] * 12,
        "    if (!allowedUnits(value)) return 0;",
        "    const accepted = value * 2;",
        *["    // Record the calculation before returning the result."] * 12,
        "    return { accepted };",
        "  }",
        "}",
    ]
    guard = "if (!allowedUnits(value)) return 0;"
    sha = save_objects(
        tmp_path,
        OWN,
        {
            anchor: "\n".join(
                [
                    *imports,
                    "export function dispatch_invoice(value: number) {",
                    f"  return {parts};",
                    "}",
                ]
            ),
            **{
                f"src/part{i}.ts": f"export function auditPart{i}(value: number) {{ return dispatch_invoice(value); }}\n"
                for i in range(9)
            },
            implementation: "\n".join(lines),
            contract: "export interface UnitResult {\n  accepted: number;\n}\n",
        },
    )
    missing = (
        f"The excerpts omit `allowedUnits`, the caller InvoiceCalculator.scoreInvoice "
        f"and the response contract {contract}. How is `accepted` returned?"
    )
    if property_literal:
        missing = (
            f"The excerpts omit `allowedUnits` and InvoiceCalculator’s score-mode return. "
            f"Can this response from {contract} reach accepted: 0?"
        )
    prompts = []
    required = [
        "export function allowedUnits",
        "return value > 0;",
        "export class InvoiceCalculator",
        "scoreInvoice(value: number)",
        guard,
        "return { accepted: 0 };",
        "return { accepted };",
        "accepted: number",
    ]

    async def grade(*, messages, **kwargs):
        prompt = messages[0]["content"]
        prompts.append(prompt)
        if len(prompts) == 1 or not all(fragment in prompt for fragment in required):
            return decision("plausible", "missing_context", missing)
        return decision(
            "proven",
            "supports",
            "The calculator converts nonpositive inputs to zero.",
            [(OWN, implementation, lines.index("    " + guard) + 1, guard)],
        )

    model = AsyncMock()
    model.complete_with_tools.side_effect = grade
    row = await verify(sha, candidate(anchor, len(imports) + 1), model)
    assert len(prompts) == 2
    assert not [fragment for fragment in required if fragment not in prompts[1]]
    assert "return value > 0;" not in prompts[0] and "accepted: number" not in prompts[0]
    assert row["disposition"] == "confirmed"
    assert {ref["sha"] for ref in row["inspected_sources"]} == {sha}


async def test_named_markdown_contract_is_resolved_only_inside_authorized_pins(frozen, tmp_path):
    other = "acme/unit-contract"
    path = "reference/unit-policy.md"
    sha = save_objects(
        tmp_path,
        other,
        {
            path: "# Unit policy\n"
            + "Overview of the unit service.\n" * 40
            + "The unitScore field measures accepted units.\n"
            + '{"unitScore": 7}\n',
            **{
                f"adapters/consumer{i}.ts": "import { unitScore } from '@acme/units';\nif (ready) unitScore();\n"
                for i in range(9)
            },
            "other/general.md": "AMBIGUOUS_DOCUMENT_ONE\n",
            "reference/general.md": "AMBIGUOUS_DOCUMENT_TWO\n",
            "reference/local.md": "MACHINE_ONLY_DOCUMENT\n",
            "reference/archive.md": "REMOTE_URL_DOCUMENT\n",
            "vendor/internal.md": "EXCLUDED_DOCUMENT\n",
        },
    )
    finding = candidate()
    finding.body += " Check the documented field in unit-policy.md."
    request = (
        "What does the unitScore field mean? The prose lists general.md, /tmp/local.md, "
        "https://manual.example.invalid/archive.md and vendor/internal.md."
    )
    model = AsyncMock()
    model.complete_with_tools.return_value = decision("plausible", "missing_context", request)
    row = await verify(
        frozen,
        finding,
        model,
        {"related": [{"repository": other, "sha": sha, "package": "@acme/units"}]},
    )
    prompt = model.complete_with_tools.await_args.kwargs["messages"][0]["content"]
    assert "The unitScore field measures accepted units." in prompt and '{"unitScore": 7}' in prompt
    assert all(
        word not in prompt
        for word in (
            "AMBIGUOUS_DOCUMENT_",
            "MACHINE_ONLY_DOCUMENT",
            "REMOTE_URL_DOCUMENT",
            "EXCLUDED_DOCUMENT",
        )
    )
    assert any(
        r["repository"] == other and r["sha"] == sha and r["path"] == path
        for r in row["inspected_sources"]
    )
    assert all(r["repository"] == OWN for r in row["highlights"])


@pytest.mark.parametrize("location", [":50", ":50-60", "#L50-L60"])
async def test_pinned_source_range_uses_its_first_line_and_ignores_unsafe_paths(
    tmp_path, monkeypatch, location
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "src/module.ts"
    sha = save_objects(
        tmp_path,
        OWN,
        {
            ANCHOR: "def dispatch_invoice(invoice):\n    return publish(invoice)\n",
            path: "\n".join(
                ["// Unrelated line."] * 49
                + ["const recorded = 24;"]
                + ["// No change."] * 9
                + ["const distant = 31;"]
            ),
            "src/extra.ts": "\n".join(["// Unrelated line."] * 49 + ["const remoteOnly = 8;"]),
            "policy.md": "Index\n" * 39 + "AMBIGUOUS_ROOT_POLICY\n",
            "docs/policy.md": "Index\n" * 39 + "AMBIGUOUS_NESTED_POLICY\n",
        },
    )
    finding = candidate()
    finding.body += (
        f" The source is at {path}{location}. Other records refer to "
        "https://docs.example.invalid/src/extra.ts:50-60, /work/src/extra.ts#L50-L60, "
        "archive/../src/extra.ts:50-60, src/extra.ts:1000000-1000001 and policy.md:40."
    )
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "plausible", "missing_context", "The external input is unknown."
    )
    await verify(sha, finding, model)
    prompt = model.complete_with_tools.await_args_list[0].kwargs["messages"][0]["content"]
    assert "50: const recorded = 24;" in prompt
    assert "const distant" not in prompt and "const remoteOnly" not in prompt
    assert "AMBIGUOUS_" not in prompt


@pytest.mark.parametrize(
    ("explicit", "expression", "cited_line", "expected"),
    [
        (True, "dispatch_invoice(value)", 3, "confirmed"),
        (True, "dispatch_invoice(value)", 4, "inconclusive"),
        (False, "dispatch_invoice(value)", 4, "inconclusive"),
        (True, 'record_metric("dispatch_invoice")', 3, "inconclusive"),
        (True, "record_metric(value, dispatch_invoice)", 3, "inconclusive"),
    ],
)
async def test_caller_citation_uses_the_matched_call_line_in_a_grouped_file(
    tmp_path, monkeypatch, explicit, expression, cited_line, expected
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    lines = [
        "from src.ledger import dispatch_invoice",
        "def run(value):",
        f"    {expression}",
        "    tick_metric()",
    ]
    sha = save_objects(
        tmp_path,
        OWN,
        {
            ANCHOR: "def dispatch_invoice(value):\n    return publish(value)\n",
            CALLER: "\n".join(lines),
        },
    )
    finding = candidate()
    if explicit:
        finding.body += f" See {CALLER}:2 for context."
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "proven",
        "supports",
        "The dispatch call receives the input directly.",
        [(OWN, CALLER, cited_line, lines[cited_line - 1].strip())],
    )
    result = await verify(sha, finding, model)
    assert result["disposition"] == expected


def test_generic_question_keeps_the_original_blob_reads_and_named_helper_returns_its_implementation(
    tmp_path, monkeypatch
):
    from mira.core.saved_finding_verifier import _inspect, _pinned_trees

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "src/units.py"
    sha = save_objects(
        tmp_path,
        OWN,
        {
            ANCHOR: "def dispatch_invoice(amount):\n    return cents(amount)\n",
            path: "def cents(value):\n"
            + "    # Retain the input.\n" * 15
            + "    return value * 100\n",
            "docs/overview.md": "The data is not returned.\n",
        },
    )
    trees = _pinned_trees(pull(sha), "", {})
    tree = trees[0][1]
    matches = tree.matches
    opened = []

    def track_matches(terms, explicit):
        for filename, source in matches(terms, explicit):
            opened.append(filename)
            yield filename, source

    monkeypatch.setattr(tree, "matches", track_matches)
    finding = candidate()
    finding.body += " Invoice data reaches the publisher."
    _inspect(trees, finding, "")
    initial = set(opened)
    opened.clear()
    _inspect(trees, finding, "What data is not returned by this helper?")
    assert set(opened) == initial
    refs, _ = _inspect(trees, finding, "How is cents computed?")
    assert any(ref.path == path and "return value * 100" in ref.excerpt for ref in refs)


@pytest.mark.parametrize(
    "explanation",
    [
        "No callers were found in the repository to demonstrate this scenario.",
        "The search found no evidence that production could reach this path.",
        "No se encontraron pruebas de que el llamador alcance este caso.",
    ],
)
async def test_absence_of_evidence_with_a_real_line_does_not_reject_a_finding(frozen, explanation):
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "unsupported",
        "contradicts",
        explanation,
        [(OWN, ANCHOR, 1, "def dispatch_invoice(invoice):")],
    )
    row = await verify(frozen, candidate(), model)
    assert row["disposition"] == "inconclusive" and row["question"]
    assert row["sources"][0]["sha"] == frozen


async def test_unreadable_git_object_cache_retries_without_a_human_verdict(tmp_path, monkeypatch):
    from mira.core.saved_finding_verifier import FindingVerificationUnavailable

    sha = "2" * 40
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    cache = hashlib.sha256(f"{OWN}@{sha}".encode()).hexdigest()
    (tmp_path / "_consumer_objects" / cache).mkdir(parents=True)
    model = AsyncMock()
    with pytest.raises(FindingVerificationUnavailable):
        await verify(sha, candidate(), model)
    model.complete_with_tools.assert_not_called()


@pytest.mark.parametrize("basis", ["caller", "public_contract"])
@pytest.mark.parametrize(
    ("evidence", "relation"), [("proven", "supports"), ("unsupported", "contradicts")]
)
async def test_bare_declaration_cannot_settle_a_caller_or_public_contract(
    frozen, basis, evidence, relation
):
    model = AsyncMock()
    response = json.loads(
        decision(
            evidence,
            relation,
            "The declaration establishes all legal caller inputs.",
            [(OWN, ANCHOR, 1, "def dispatch_invoice(invoice):")],
        )
    )
    response["verdicts"][0]["basis"] = basis
    model.complete_with_tools.return_value = json.dumps(response)
    row = await verify(frozen, candidate(), model)
    assert row["disposition"] == "inconclusive" and row["question"]


@pytest.mark.parametrize("relation", ["supports", "contradicts"])
async def test_declaration_named_like_a_guard_does_not_prove_an_unchanged_caller(
    tmp_path, monkeypatch, relation
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    sha = save_objects(
        tmp_path, OWN, {ANCHOR: "def validate_invoice(invoice):\n    return invoice\n"}
    )
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "proven" if relation == "supports" else "unsupported",
        relation,
        "All callers are protected.",
        [(OWN, ANCHOR, 1, "def validate_invoice(invoice):")],
    )
    row = await verify(sha, candidate(), model)
    assert row["disposition"] == "inconclusive"


async def test_admitted_absence_without_a_quote_gets_a_real_question(frozen):
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "unsupported", "contradicts", "No callers were found in the source."
    )
    row = await verify(frozen, candidate(), model)
    assert row["disposition"] == "inconclusive" and row["question"] and row["sources"]


@pytest.mark.parametrize("renamed", [False, True])
async def test_historical_source_uses_original_path_and_never_settles_current_behavior(
    tmp_path, monkeypatch, renamed
):
    from dataclasses import replace

    from mira.core.saved_finding_verifier import build_finding_scope, verify_saved_finding

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    old, new = "src/removed_feature.py", "src/renamed_feature.py"
    base = save_objects(tmp_path, OWN, {old: "def retired_feature():\n    return 14\n"})
    head = save_objects(
        tmp_path,
        OWN,
        {new if renamed else "other.py": "def continuing_feature():\n    return 37\n"},
    )
    pr = replace(pull(head), base_sha=base)
    record = {"path": new if renamed else old, "status": "reviewed"}
    if renamed:
        record["previous_path"] = old
    scope = build_finding_scope(MiraConfig(), pr, {"files": [record], "merge_base_sha": base}, ())
    finding = replace(
        candidate(record["path"], 2),
        title="Removing the old result breaks invoices",
        body="The previous implementation returned 14. Verify whether downstream behavior still depends on it.",
    )
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "proven",
        "supports",
        "The historical line establishes the current behavior.",
        [(OWN, old, 2, "return 14")],
    )
    row = await verify_saved_finding(
        GitHubProvider("local-fixture"), pr, finding, llm=model, indexing_llm=model, scope=scope
    )
    assert row["disposition"] == "inconclusive" and row["question"]
    history = {"repository": OWN, "sha": base, "path": old, "line": 2, "kind": "historical"}
    assert history in row["historical_sources"] and history in row["sources"]
    assert history in row["inspected_sources"] and row["anchor_side"] == (
        "RIGHT" if renamed else "LEFT"
    )
    assert all(ref["sha"] != head for ref in row["inspected_sources"] if ref["path"] == old)
    if renamed:
        prompt = model.complete_with_tools.call_args.kwargs["messages"][0]["content"]
        assert base in prompt and head in prompt and "historical" in prompt.lower()


async def test_historical_comparison_can_confirm_only_with_current_source(tmp_path, monkeypatch):
    from dataclasses import replace

    from mira.core.saved_finding_verifier import build_finding_scope, verify_saved_finding

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    base = save_objects(tmp_path, OWN, {ANCHOR: "def threshold():\n    return 14\n"})
    head = save_objects(tmp_path, OWN, {ANCHOR: "def threshold():\n    return 37\n"})
    pr = replace(pull(head), base_sha=base)
    scope = build_finding_scope(
        MiraConfig(),
        pr,
        {"files": [{"path": ANCHOR, "status": "reviewed"}], "merge_base_sha": base},
        (),
    )
    finding = replace(
        candidate(line=2),
        title="Threshold changed from 14 to 37",
        body="Previously the threshold was 14.",
    )
    raw = json.loads(
        decision(
            "proven",
            "supports",
            "The current return changed to 37.",
            [(OWN, ANCHOR, 2, "return 37")],
        )
    )
    raw["verdicts"][0]["basis"] = "local"
    model = AsyncMock()
    model.complete_with_tools.return_value = json.dumps(raw)
    row = await verify_saved_finding(
        GitHubProvider("local-fixture"), pr, finding, llm=model, indexing_llm=model, scope=scope
    )
    assert row["reachability"]["origin"]["sha"] == head
    assert row["disposition"] == "confirmed" and row["sources"] == [
        {"repository": OWN, "sha": head, "path": ANCHOR, "line": 2}
    ]
    assert row["historical_sources"][0]["sha"] == base


def test_empty_consumer_query_preserves_zero_repository_reads(monkeypatch):
    from mira.core import symbol_consumers

    def unexpected(*args):
        raise AssertionError("Repository objects opened for an empty symbol search")

    monkeypatch.setattr(symbol_consumers, "pinned_git", unexpected)
    assert symbol_consumers.consumer_uses("acme", "jobs", "a" * 40, "", "", ["not a symbol"]) == []
    with pytest.raises(ValueError):
        symbol_consumers.consumer_uses("acme", "jobs", "main", "", "", [])


def test_scope_intersects_configured_contract_current_permissions_and_unique_frozen_pin():
    from mira.core.saved_finding_verifier import build_finding_scope

    cfg = MiraConfig()
    cfg.review.related_contracts = {
        OWN: RelatedReviewContract(
            package="@acme/billing",
            consumers={
                "acme/app": ["package.json"],
                "acme/denied": ["package.json"],
                "acme/stale": ["package.json"],
            },
        )
    }
    manifest = {
        "related_context": [
            {"repository": repo, "sha": sha, "path": "package.json"}
            for repo, sha in (
                ("acme/app", "c" * 40),
                ("acme/unconfigured", "d" * 40),
                ("acme/denied", "e" * 40),
                ("acme/stale", "main"),
                ("x/app", "c" * 40),
            )
        ]
    }
    scope = build_finding_scope(
        cfg,
        pull("a" * 40),
        manifest,
        (("src/ignored.py", "Internal"),),
        permitted_repositories={"acme/app", "acme/unconfigured", "acme/stale", "x/app"},
    )
    assert scope["related"] == [
        {"repository": "acme/app", "sha": "c" * 40, "package": "@acme/billing"}
    ]
    assert list(map(tuple, scope["coverage_exclusions"])) == [("src/ignored.py", "Internal")]
    assert build_finding_scope(cfg, pull("a" * 40), manifest, ())["related"] == []


async def test_secret_fixture_and_candidate_literals_are_redacted_before_grading(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    secret = "ghp_" + "A" * 40
    anchor = "tests/test_credentials.py"
    sha = save_objects(
        tmp_path,
        OWN,
        {
            anchor: '# Static parser fixture literal\nSAMPLE = "'
            + secret
            + '"\nassert parse_example(SAMPLE)\n'
        },
    )
    finding = candidate(anchor, line=2)
    finding.title = "Hardcoded credential"
    finding.body = "The value is " + secret
    finding.existing_code = secret
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "unsupported",
        "contradicts",
        "The numbered source labels and exercises the value as a parser fixture.",
        [
            (OWN, anchor, 1, "# Static parser fixture literal"),
            (OWN, anchor, 3, "assert parse_example(SAMPLE)"),
        ],
    )
    result = await verify(sha, finding, model)
    prompt = model.complete_with_tools.await_args.kwargs["messages"][0]["content"]
    assert secret not in prompt and secret not in json.dumps(result)
    assert "Static parser fixture literal" in prompt and result["disposition"] == "rejected"


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("if (ready) postInvoice(invoice);", "confirmed"),
        ("postInvoice(invoice);", "confirmed"),
        ('recordMetric("postInvoice(invoice)");', "inconclusive"),
        ("recordMetric(invoice, postInvoice);", "inconclusive"),
    ],
)
async def test_related_package_alias_is_followed_only_at_authorized_pin(
    frozen, tmp_path, expression, expected
):
    other = "acme/consumer"
    path = "legacy/payments.ts"
    sha = save_objects(
        tmp_path,
        other,
        {
            path: f"import {{ dispatch_invoice as postInvoice }} from '@acme/billing';\n{expression}\n",
        },
    )
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "proven",
        "supports",
        "The consumer directly passes its invoice to the dispatcher.",
        [(other, path, 2, expression)],
    )
    result = await verify(
        frozen,
        candidate(),
        model,
        {"related": [{"repository": other, "sha": sha, "package": "@acme/billing"}]},
    )
    assert result["disposition"] == expected
    assert result["sources"] == [{"repository": other, "sha": sha, "path": path, "line": 2}]
    assert all(h["repository"] == OWN for h in result["highlights"])


async def test_genuine_gap_has_human_question_and_numbered_public_evidence(frozen):
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "plausible",
        "missing_context",
        "The invoice issuer's retry header semantics are unavailable.",
    )
    row = await verify(frozen, candidate(), model)
    assert row["disposition"] == "inconclusive"
    assert "retry header" in row["question"] and row["question"].endswith("?")
    assert row["sources"] and all(r["sha"] == frozen for r in row["sources"])
    assert any(
        r["path"] == ANCHOR and r["line"] == 1 and "dispatch_invoice" in r["quote"]
        for r in row["highlights"]
    )


async def test_filtered_anchor_cannot_be_confirmed_from_an_unrelated_match(frozen):
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "proven",
        "supports",
        "This unrelated line resembles the candidate.",
        [(OWN, CALLER, 2, "if validate(invoice):")],
    )
    row = await verify(frozen, candidate(), model, {"exclude_patterns": [ANCHOR]})
    assert row["disposition"] == "inconclusive" and ANCHOR in row["reason"]
    assert "source" in row["question"].lower()


@pytest.mark.parametrize("name,kind", [("test_dispatch", "test"), ("dispatch_invoice", "function")])
@pytest.mark.parametrize("crowded", [False, True])
async def test_first_grade_reads_whole_anchor_and_keeps_consumer_and_test(
    tmp_path, monkeypatch, name, kind, crowded
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    secret = "ghp_" + "x" * 40
    path = f"src/{name}.py"
    lines = [
        "@observe",
        f"def {name}(invoice):",
        "    prepared = validate(invoice)",
        *[f"    # Check invoice transition {i}: " + "x" * 86 for i in range(94)],
        f"    fixture = '{secret}'",
        "    assert prepared.ready",
    ]
    sha = save_objects(
        tmp_path,
        OWN,
        {
            path: "\n".join(lines),
            CALLER: "if validate(invoice):\n    dispatch_invoice(invoice)",
            TEST: "assert dispatch_invoice(validated_invoice)",
            **{
                f"other/unit_{i}.py": "def dispatch_invoice(invoice):\n"
                + ("    # Unrelated declaration details " + "x" * 232 + "\n") * 5
                + "    return invoice"
                for i in range(6 if crowded else 0)
            },
        },
    )
    finding = candidate(path, 46)
    finding.title = f"Invoice validation in {name}"
    finding.body += f" Inspect {CALLER}:2 and {TEST}:1."
    expected = [f"{n}: {line.replace(secret, '[redacted]')}" for n, line in enumerate(lines, 1)]
    model = AsyncMock()

    async def grade(*, messages, **kwargs):
        prompt = messages[0]["content"]
        if all(row in prompt.split("\n") for row in expected):
            return decision(cites=[(OWN, path, len(lines), "assert prepared.ready")])
        return decision("plausible", "missing_context", f"Which assertion does {name} make?")

    model.complete_with_tools.side_effect = grade
    result = await verify(sha, finding, model)
    prompt = model.complete_with_tools.await_args_list[0].kwargs["messages"][0]["content"]
    assert all(row in prompt.split("\n") for row in expected)
    assert "2:     dispatch_invoice(invoice)" in prompt
    assert "1: assert dispatch_invoice(validated_invoice)" in prompt
    assert secret not in prompt and secret not in json.dumps(result)
    assert len(prompt) < 28_000 and model.complete_with_tools.await_count == 1
    assert result["disposition"] == "rejected"
    assert result["sources"] == [{"repository": OWN, "sha": sha, "path": path, "line": len(lines)}]
    assert {
        "repository": OWN,
        "sha": sha,
        "path": path,
        "kind": kind,
        "symbol": name,
        "line": 1,
        "end_line": len(lines),
        "read_ranges": [[1, len(lines)]],
        "complete": True,
        "redacted": True,
    } in result["inspected_sources"]


@pytest.mark.parametrize("has_contract", [False, True])
async def test_missing_context_searches_again_and_only_grades_new_pinned_evidence(
    tmp_path, monkeypatch, has_contract
):
    from mira.core.pinned_finding_tree import PinnedFindingTree

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    contract = "rules/invoice.md"
    rule = "InvoiceSignature is required before submission."
    files = {ANCHOR: "def dispatch_invoice(invoice):\n    return publish(invoice)"}
    if has_contract:
        files[contract] = rule
    sha = save_objects(tmp_path, OWN, files)
    searches = []
    matches = PinnedFindingTree.matches

    def track_matches(self, terms, explicit):
        searches.append(set(terms))
        yield from matches(self, terms, explicit)

    monkeypatch.setattr(PinnedFindingTree, "matches", track_matches)
    model = AsyncMock()

    async def grade(*, messages, **kwargs):
        if f"1: {rule}" in messages[0]["content"]:
            answer = json.loads(decision(cites=[(OWN, contract, 1, rule)]))
            answer["verdicts"][0]["basis"] = "public_contract"
            return json.dumps(answer)
        return decision(
            "plausible", "missing_context", f"Is InvoiceSignature required by {contract}:1?"
        )

    model.complete_with_tools.side_effect = grade
    result = await verify(sha, candidate(), model)
    assert "InvoiceSignature" not in searches[0]
    assert any("InvoiceSignature" in search for search in searches[1:])
    assert model.complete_with_tools.await_count == (2 if has_contract else 1)
    assert result["disposition"] == ("rejected" if has_contract else "inconclusive")
    assert any(
        source.get("complete") and source["read_ranges"] == [[1, 2]]
        for source in result["inspected_sources"]
    )


async def test_first_grade_of_oversized_anchor_records_only_lines_the_model_received(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    lines = [
        "def dispatch_invoice(invoice):",
        *[f"    # Invoice state {i}: " + "x" * 110 for i in range(180)],
        "    return publish(invoice)",
    ]
    sha = save_objects(
        tmp_path,
        OWN,
        {ANCHOR: "\n".join(lines), CALLER: "if validate(invoice): dispatch_invoice(invoice)"},
    )
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        cites=[(OWN, CALLER, 1, "if validate(invoice)")]
    )
    result = await verify(sha, candidate(line=78), model)
    assert result["disposition"] == "rejected" and model.complete_with_tools.await_count == 1
    prompt = model.complete_with_tools.await_args.kwargs["messages"][0]["content"].split("\n")
    receipt = next(r for r in result["inspected_sources"] if r.get("kind") == "function")
    assert receipt["sha"] == sha and receipt["path"] == ANCHOR
    assert (receipt["line"], receipt["end_line"], receipt["complete"]) == (1, len(lines), False)
    actual = {n for n, line in enumerate(lines, 1) if f"{n}: {line}" in prompt}
    assert 78 in actual and len(actual) < len(lines)
    assert {n for start, end in receipt["read_ranges"] for n in range(start, end + 1)} == actual


async def test_same_url_refresh_question_reads_the_complete_distant_tsx_test(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "tests/unit/tab-marker-runner.spec.tsx"
    lines = [
        "import { render } from '@testing-library/react';",
        *["// Navigation mock setup."] * 8,
        "const useSearchParams = () => new URLSearchParams(route.search);",
        "function routerReplacesState() { history.replaceState({}, ''); }",
        "describe('TabMarkerRunner', () => {",
        "  it('cambia la ruta', () => {",
        "    route.pathname = '/home';",
        "    routerReplacesState();",
        "    rerender(<TabMarkerRunner />);",
        "  });",
        *[""] * 50,
        "  it('se refresca sin cambiar la URL, como tras el login', async () => {",
        "    const { TabMarkerRunner, key } = await load();",
        "    const { rerender, unmount } = render(<TabMarkerRunner />);",
        "    const { id } = historyMarker(key)!;",
        "",
        "    // router.refresh() reescribe history.state con la misma ruta y query.",
        "    const bracket = /[})]/;",
        "    routerReplacesState();",
        "    rerender(<TabMarkerRunner />);",
        "",
        "    expect(historyMarker(key)).toMatchObject({ id });",
        "    unmount();",
        "  });",
        "});",
    ]
    sha = save_objects(tmp_path, OWN, {path: "\n".join(lines)})
    finding = candidate(path, 10)
    finding.title = "Search params may mask missing same-URL refresh coverage"
    finding.body = "Verify whether the same-URL refresh case actually checks marker recovery."
    expected = [f"{n}: {lines[n - 1]}" for n in range(68, 81)]
    prompts = []

    async def grade(*, messages, **kwargs):
        prompt = messages[0]["content"]
        prompts.append(prompt)
        if all(line in prompt.splitlines() for line in expected):
            return decision(
                cites=[(OWN, path, 78, "expect(historyMarker(key)).toMatchObject({ id });")]
            )
        return decision(
            "plausible",
            "missing_context",
            "Does the same-URL refresh test replace history.state, rerender and assert the marker?",
        )

    model = AsyncMock()
    model.complete_with_tools.side_effect = grade
    row = await verify(sha, finding, model)
    assert row["disposition"] == "rejected"
    assert row["sources"] == [{"repository": OWN, "sha": sha, "path": path, "line": 78}]
    unit = next(
        s for s in row["inspected_sources"] if s.get("kind") == "test" and s.get("line") == 68
    )
    assert (unit["end_line"], unit["read_ranges"], unit["complete"]) == (80, [[68, 80]], True)
    assert any(all(line in p.splitlines() for line in expected) for p in prompts)


async def test_large_named_python_test_is_paged_and_carries_pinned_setup_into_final_grade(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "checks/test_checkout.py"
    anchor_return = "    return prepare_order()  # " + "x" * 10_150
    lines = [
        "def create_order():",
        anchor_return,
        *[""] * 33,
        "@pytest.mark.regression",
        "async def test_reuses_checkout():",
        "    retained_input = construct_checkout()",
        *[f"    # Exercise checkout state transition {i}: " + "x" * 65 for i in range(940)],
        "    assert retained_input.identifier == expected",
        "",
        "def test_another_order():",
        "    assert unrelated_result()",
    ]
    sha = save_objects(tmp_path, OWN, {path: "\n".join(lines)})
    prompts = []
    setup = "retained_input = construct_checkout()"
    assertion = "assert retained_input.identifier == expected"

    async def grade(*, messages, **kwargs):
        prompt = messages[0]["content"]
        prompts.append(prompt)
        if "38:     " + setup in prompt and "979:     " + assertion in prompt:
            return decision(cites=[(OWN, path, 979, assertion)])
        return decision(
            "plausible",
            "missing_context",
            "Can the complete test_reuses_checkout show where its input was created and checked?",
            [(OWN, path, 38, setup)] if "38:     " + setup in prompt else [],
        )

    model = AsyncMock()
    model.complete_with_tools.side_effect = grade
    row = await verify(sha, candidate(path), model)
    assert row["disposition"] == "rejected"
    assert "2: " + anchor_return in prompts[0].splitlines()
    assert {f"{n}: {lines[n - 1]}" for n in range(36, 980)} <= {
        line for prompt in prompts for line in prompt.splitlines()
    }
    assert max(map(len, prompts)) < 28_000
    unit = next(
        s for s in row["inspected_sources"] if s.get("kind") == "test" and s.get("line") == 36
    )
    assert (unit["end_line"], unit["read_ranges"], unit["complete"]) == (979, [[36, 979]], True)


async def test_long_javascript_line_is_read_in_verified_fragments_after_redaction(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "src/refresh.js"
    secret = "ghp_" + "x" * 40
    lines = [
        "export function refreshHistory() {",
        "  const token = '" + secret + "';",
        "  const packed = '" + "a" * 9_500 + "middle-of-line" + "b" * 12_500 + "';",
        "  return refresh(token, packed);",
        "}",
    ]
    sha = save_objects(tmp_path, OWN, {path: "\n".join(lines)})
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "plausible", "missing_context", "Which value does the function refreshHistory return?"
    )
    row = await verify(sha, candidate(path), model)
    assert row["disposition"] == "inconclusive"
    unit = next(s for s in row["inspected_sources"] if s.get("kind") == "function")
    assert (unit["line"], unit["end_line"], unit["read_ranges"], unit["complete"]) == (
        1,
        5,
        [[1, 5]],
        True,
    )
    assert unit["redacted"]
    prompts = [
        call.kwargs["messages"][0]["content"] for call in model.complete_with_tools.await_args_list
    ]
    parts = [
        line.removeprefix("3: ")
        for prompt in prompts
        for line in prompt.splitlines()
        if line.startswith("3: ") and ("aaaaaaaa" in line or "bbbbbbbb" in line)
    ]
    assert "".join(parts) == lines[2]
    assert len(parts) >= 3 and max(map(len, prompts)) < 28_000
    assert len(prompts) == 1 + len(parts)
    assert secret not in json.dumps(row) and all(secret not in p for p in prompts)


async def test_source_without_recognized_syntax_traces_file_scope_not_a_guessed_function(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "lib/policy.rb"
    source = "def resolve_policy(user)\n  authorize(user)\nend\n"
    sha = save_objects(tmp_path, OWN, {path: source})
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "plausible", "missing_context", "How does resolve_policy obtain external user permissions?"
    )
    row = await verify(sha, candidate(path), model)
    scopes = [s for s in row["inspected_sources"] if "read_ranges" in s]
    assert [(s["kind"], s["line"], s["end_line"], s["complete"]) for s in scopes] == [
        ("file", 1, 3, True)
    ]


async def test_evidence_policy_identifies_new_manifests_and_results_even_without_an_anchor(frozen):
    from mira.core.saved_finding_verifier import build_finding_scope

    scope = build_finding_scope(MiraConfig(), pull(frozen), {}, ())
    assert scope.get("evidence_policy") == "reachable-behavior-v6"
    legacy_scope = {"evidence_policy": "complete-units-v1"}
    row = await verify(frozen, candidate("missing.py"), AsyncMock(), scope=legacy_scope)
    assert row.get("evidence_policy") == scope["evidence_policy"]
    assert legacy_scope["evidence_policy"] == "complete-units-v1"
    assert row["disposition"] == "inconclusive"
    assert not any(s.get("complete") for s in row["inspected_sources"])


async def test_repeated_local_question_expands_ambiguous_test_file_before_asking(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "src/restore.spec.ts"
    lines = [
        "const setup = 1;",
        "it('same URL refresh', () => { tick(); });",
        *["// Fixture details."] * 65,
        "it('restablece el estado previo', () => {",
        "  const previous = bootstrap();",
        "  updateSession(previous);",
        "  expect(observedMarker()).toEqual(previous.id);",
        "});",
    ]
    sha = save_objects(tmp_path, OWN, {path: "\n".join(lines)})
    model = AsyncMock()

    async def grade(*, messages, **kwargs):
        if "71:   expect(observedMarker()).toEqual(previous.id);" in messages[0]["content"]:
            return decision(
                cites=[(OWN, path, 71, "expect(observedMarker()).toEqual(previous.id);")]
            )
        return decision(
            "plausible",
            "missing_context",
            "Does the same URL refresh test assert that the original marker survives?",
        )

    model.complete_with_tools.side_effect = grade
    row = await verify(sha, candidate(path), model)
    assert row["disposition"] == "rejected"
    assert row["sources"] == [{"repository": OWN, "sha": sha, "path": path, "line": 71}]


async def test_unicode_separator_inside_literal_preserves_git_lines_in_unit_and_citations(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "src/history.js"
    literal = "  const label = `one\u202842: synthetic();`;"
    quote = "if (label.length) return label;"
    lines = ["export function lookupLabel() {", literal, "  " + quote, "}"]
    sha = save_objects(tmp_path, OWN, {path: "\n".join(lines)})
    prompts = []

    async def grade(*, messages, **kwargs):
        prompt = messages[0]["content"]
        prompts.append(prompt)
        if "2: " + literal in prompt.split("\n"):
            return decision(cites=[(OWN, path, 3, quote)])
        return decision(
            "plausible", "missing_context", "Does the lookupLabel function guard the length?"
        )

    model = AsyncMock()
    model.complete_with_tools.side_effect = grade
    row = await verify(sha, candidate(path), model)
    assert row["disposition"] == "rejected"
    assert row["sources"] == [{"repository": OWN, "sha": sha, "path": path, "line": 3}]
    unit = next(s for s in row["inspected_sources"] if s.get("kind") == "function")
    assert unit["read_ranges"] == [[1, 4]] and unit["complete"]
    assert len(prompts) == 1
    assert not any("42: synthetic();`;" in p.split("\n") for p in prompts)


@pytest.mark.parametrize(
    "unanchorable", ["", "    # " + "x" * 820], ids=["blank-line", "long-line"]
)
async def test_unanchorable_line_in_readable_function_gets_its_complete_pinned_body(
    tmp_path, monkeypatch, unanchorable
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "src/lookup.py"
    source = "\n".join(
        [
            "def lookup_marker(state):",
            unanchorable,
            "    if state.marker: return state.marker",
            "    return None",
        ]
    )
    sha = save_objects(tmp_path, OWN, {path: source})
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        cites=[(OWN, path, 3, "if state.marker: return state.marker")]
    )
    row = await verify(sha, candidate(path, line=2), model)
    assert row["disposition"] == "rejected" and row["anchor_side"] == "FILE"
    assert row["sources"] == [{"repository": OWN, "sha": sha, "path": path, "line": 3}]
    assert any(s.get("complete") and s["read_ranges"] == [[1, 4]] for s in row["inspected_sources"])


async def test_unanchorable_finding_requires_a_citation_inside_its_identified_local_unit(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "src/lookup.py"
    other = "src/other.py"
    sha = save_objects(
        tmp_path,
        OWN,
        {
            path: "def lookup_marker(state):\n\n    return state.marker\n",
            other: "def dispatch_invoice(state):\n    if state.invoice: return state.invoice\n",
        },
    )
    finding = candidate(path, line=2)
    finding.body += f" See {other}:2 for the dispatch guard."
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        cites=[(OWN, other, 2, "if state.invoice: return state.invoice")]
    )
    row = await verify(sha, finding, model)
    assert row["disposition"] == "inconclusive"
    assert any(s.get("complete") and s["path"] == path for s in row["inspected_sources"])
    assert path in row["question"]


async def test_followup_citation_in_a_sibling_function_cannot_settle_a_missing_anchor(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    lines = [
        "def lookup_marker(state):",
        "",
        "    return state.marker",
        *[""] * 84,
        "def approve_shipment(shipment):",
        "    if shipment: return shipment",
    ]
    sha = save_objects(tmp_path, OWN, {ANCHOR: "\n".join(lines)})
    model = AsyncMock()

    async def grade(*, messages, **kwargs):
        if f"{len(lines)}: {lines[-1]}" in messages[0]["content"]:
            return decision(cites=[(OWN, ANCHOR, len(lines), lines[-1].strip())])
        return decision(
            "plausible", "missing_context", f"Does approve_shipment guard {ANCHOR}:{len(lines)}?"
        )

    model.complete_with_tools.side_effect = grade
    row = await verify(sha, candidate(line=2), model)
    assert model.complete_with_tools.await_count == 2
    assert any(
        r.get("symbol") == "approve_shipment" and r.get("complete")
        for r in row["inspected_sources"]
    )
    assert row["disposition"] == "inconclusive" and ANCHOR in row["question"]


@pytest.mark.parametrize("scenario", ["progressing-pages", "stalled-page", "flow-session-turn"])
async def test_worker_deadlines_follow_external_operations_without_restarting_paged_evidence(
    tmp_path, monkeypatch, scenario
):
    import asyncio
    from dataclasses import asdict
    from unittest.mock import MagicMock

    from mira.ai.runtime import FlowProvider
    from mira.core.finding_work import _consume_finding

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = "tests/test_checkout.py"
    lines = [
        "def build_input(): return seed()",
        *[""] * 25,
        "def test_checkout_state():",
        *[f"    # Read phase {i}: " + "x" * 120 for i in range(490)],
        "    assert persisted_state == current_state",
    ]
    sha = save_objects(tmp_path, OWN, {path: "\n".join(lines)})
    claim = {
        "manifest_id": "active",
        "candidate_key": "one",
        "claim_token": "held",
        "attempt": 1,
        "job_id": 7,
        "context": {"pr": asdict(pull(sha)), "installation_id": 4, "scope": {}},
        "candidate": {**asdict(candidate(path)), "severity": "WARNING"},
    }
    loop = asyncio.get_running_loop()
    real_clock = loop.time
    elapsed = 0
    monkeypatch.setattr(loop, "time", lambda: real_clock() + elapsed)
    prompts = []

    async def grade(*, messages, **kwargs):
        nonlocal elapsed
        prompt = messages[0]["content"]
        prompts.append(prompt)
        if scenario == "progressing-pages":
            elapsed += 6 * 60  # each page fits, the full unit exceeds 18 minutes
        elif len(prompts) == 1:
            elapsed += 21 * 60  # one stalled direct call, or admission to a managed flow
        await asyncio.sleep(0.005)
        if f"{len(lines)}: {lines[-1]}" in prompt:
            return decision(cites=[(OWN, path, len(lines), lines[-1].strip())])
        return decision(
            "plausible", "missing_context", "Does test_checkout_state check the persisted state?"
        )

    if scenario == "flow-session-turn":
        model = MagicMock(spec=FlowProvider)
        # A managed adapter without a scenario uses the default verification flow.
        assert not hasattr(model, "scenario")
        model.shared = {}
        model.for_scenario.return_value = model
    else:
        model = AsyncMock()
    model.complete_with_tools = AsyncMock(side_effect=grade)
    monkeypatch.setattr("mira.llm.create_llm", lambda *args: model)
    monkeypatch.setattr("mira.ai.runtime.current", lambda: None)
    app_auth = AsyncMock()
    app_auth.get_installation_token.return_value = "local-fixture"
    store = MagicMock()
    await _consume_finding(store, app_auth, claim)
    if scenario == "stalled-page":
        store.finish_finding_verification.assert_not_called()
        assert store.retry_finding_verification.call_args.args[:3] == ("active", "one", "held")
        assert len(prompts) == 1
    else:
        store.retry_finding_verification.assert_not_called()
        result = store.finish_finding_verification.call_args.args[3]
        assert result["disposition"] == "rejected" and len(prompts) > 4
        assert any(
            s.get("complete") and s["end_line"] == len(lines) for s in result["inspected_sources"]
        )
    store.renew_finding_claim.assert_called()


async def test_saved_finding_does_not_change_the_assigned_deep_verification_flow(monkeypatch):
    from unittest.mock import MagicMock

    from mira.ai.runtime import FlowProvider
    from mira.core import saved_finding_verifier as verifier

    llm = MagicMock(spec=FlowProvider)
    llm.scenario = "fix_verification"
    submit = AsyncMock(return_value={})
    monkeypatch.setattr(verifier, "_critique_verdicts", submit)
    finding = ReviewComment(ANCHOR, 1, None, Severity.BLOCKER, "bug", "Claim", "Trace it", 0.95)

    with pytest.raises(verifier.FindingVerificationUnavailable):
        await verifier._grade(llm, llm, finding, [], "", [])
    assert submit.await_args.kwargs["scenario"] == "fix_verification"
    directions = submit.await_args.kwargs["supporting_evidence"]
    assert "triggering input or state" in directions
    assert "observable consequence" in directions
    assert "smallest supported correction" in directions


async def test_yield_reuses_only_preparation_and_rechecks_immutable_tree(frozen, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from mira.core import saved_finding_verifier as verifier
    from mira.core.citation_recovery import FindingTurnYield, PreparedEvidence

    monkeypatch.setattr(verifier, "prepared_evidence", PreparedEvidence())
    state = SimpleNamespace(key="same-candidate", metrics={})
    monkeypatch.setattr(verifier.CitationRecovery, "open", AsyncMock(return_value=state))
    prepare = Mock(wraps=verifier._initial_evidence)
    pin = Mock(wraps=verifier._pinned_trees)
    monkeypatch.setattr(verifier, "_initial_evidence", prepare)
    monkeypatch.setattr(verifier, "_pinned_trees", pin)
    page = AsyncMock(side_effect=FindingTurnYield)
    monkeypatch.setattr(verifier, "_grade", page)
    for key in ("same-candidate", "same-candidate", "new-policy"):
        state.key = key
        with pytest.raises(FindingTurnYield):
            await verify(frozen, candidate(), AsyncMock(), {"changed_paths": {ANCHOR: None}})
    assert pin.call_count == page.await_count == 3
    assert prepare.call_count == 2
    assert state.metrics["reused_preparation"] == 1
