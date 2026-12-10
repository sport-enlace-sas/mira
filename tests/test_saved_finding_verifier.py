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


@pytest.mark.parametrize("bad", ["malformed", "model_unavailable", "invalid_quote"])
async def test_invalid_inference_is_retryable_not_terminal(frozen, bad):
    from mira.core.saved_finding_verifier import FindingVerificationUnavailable

    model = AsyncMock()
    if bad == "model_unavailable":
        model.complete_with_tools.side_effect = TimeoutError("simulated model timeout")
    elif bad == "malformed":
        model.complete_with_tools.return_value = "{}"
    else:
        model.complete_with_tools.return_value = decision(
            cites=[(OWN, CALLER, 2, "invented validation")]
        )
    with pytest.raises(FindingVerificationUnavailable):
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


async def test_related_package_alias_is_followed_only_at_authorized_pin(frozen, tmp_path):
    other = "acme/consumer"
    path = "legacy/payments.ts"
    sha = save_objects(
        tmp_path,
        other,
        {
            path: "import { dispatch_invoice as postInvoice } from '@acme/billing';\n"
            "if (ready) postInvoice(invoice);\n",
        },
    )
    model = AsyncMock()
    model.complete_with_tools.return_value = decision(
        "proven",
        "supports",
        "The actual caller only checks readiness.",
        [(other, path, 2, "if (ready) postInvoice(invoice);")],
    )
    result = await verify(
        frozen,
        candidate(),
        model,
        {"related": [{"repository": other, "sha": sha, "package": "@acme/billing"}]},
    )
    assert result["disposition"] == "confirmed"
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
