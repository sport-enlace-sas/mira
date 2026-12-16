"""Targeted regressions for immutable admission, fair scheduling and contextual routing."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import subprocess

import pytest

from mira.ai.review_turns import ReviewTurns
from mira.core.diff_parser import parse_diff
from mira.core.flow_orchestrator import assign_flow_domains, plan_flow_chunks
from mira.core.patch_archive import ArchivedPatch
from mira.core.symbol_consumers import consumer_uses, exported_symbols
from mira.dashboard.db import AppDatabase
from mira.models import FileChangeType, FileDiff, HunkInfo


def test_ready_versions_survive_later_pushes_drafts_and_restart(tmp_path):
    db = AppDatabase(str(tmp_path / "app.db"))
    args = {
        "owner": "acme",
        "repo": "lib",
        "pr_number": 2,
        "pr_url": "https://github.com/acme/lib/pull/2",
        "pr_title": "PR",
        "installation_id": 33,
        "is_private": True,
    }

    def enqueue(head, when, previous=""):
        return db.enqueue_review_job(
            **args,
            head_sha=head,
            snapshot_data=json.dumps({"base_sha": "0" * 40, "head_sha": head}),
            version_time=when,
            previous_sha=previous,
        )

    assert enqueue("a" * 40, 12)
    assert enqueue("c" * 40, 15, "b" * 40)
    assert enqueue("b" * 40, 14, "a" * 40)  # Received out of order.
    assert not enqueue("a" * 40, 12)
    active = db.claim_next_review_job()
    assert active.head_sha == "c" * 40 and db.review_publication_allowed(active.id)
    assert db.claim_next_review_job(prefer_history=True).head_sha == "a" * 40
    db.archive_review_versions("acme", "lib", 2)
    db.cancel_pr_review_jobs("acme", "lib", 2, reason="pr_draft")
    assert not db.review_publication_allowed(active.id)
    db.recover_interrupted_review_jobs()
    seen = []
    while job := db.claim_next_review_job():
        assert job.historical and json.loads(job.snapshot_data)["head_sha"] == job.head_sha
        seen.append(job.head_sha)
        db.finish_review_job(job.id)
    assert set(seen) == {k * 40 for k in "abc"}


@pytest.mark.asyncio
async def test_session_rotates_prs_charges_elapsed_time_and_recovers_cancelled_waiter():
    now = [0.0]
    turns = ReviewTurns(lambda: now[0])
    order = []

    async def request(pr, background=False):
        async with turns.acquire(pr, background=background):
            order.append(pr)
            now[0] += 120 if background else 30
            await asyncio.sleep(0)

    async with turns.acquire("A", background=False):
        tasks = [
            asyncio.create_task(request(p, p == "H"))
            for p in ("A", "A", "A", "A", "B", "B", "H", "X")
        ]
        await asyncio.sleep(0)
        tasks[-1].cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert order[:4] == ["B", "A", "B", "H"]
    assert order.count("A") == 4 and "X" not in order and turns.owner is None


def test_adaptive_batches_join_contract_tests_and_keep_independent_payments_and_signup():
    def file(path, text):
        return FileDiff(
            path,
            FileChangeType.MODIFIED,
            [HunkInfo(1, 1, 1, 1, "@@ -1 +1 @@\n-old\n+" + text + "\n")],
        )

    files = [
        file("apps/payments/settlement.ts", "export class PaidEvent {}"),
        file("packages/contracts/events.ts", "export interface PaidEvent {}"),
        file("tests/settlement.spec.ts", "expect(PaidEvent)"),
        file("apps/registration/form.ts", "export class NewAccount {}"),
    ]
    assignments = assign_flow_domains(files)
    planned = plan_flow_chunks(files, 3000, len, assignments=assignments)
    assert {key: [f.path for f in batch.files] for key, batch in planned} == {
        "payments": [f.path for f in files[:3]],
        "registration": [files[3].path],
    }
    assert "PaidEvent" in exported_symbols(files)


def test_private_archive_can_replay_each_git_section_without_joining_raw_diff(tmp_path):
    raw = "".join(
        f"diff --git a/{c} b/{c}\n--- a/{c}\n+++ b/{c}\n@@ -1 +1 @@\n-old\n+new\n" for c in "ab"
    )
    path = tmp_path / "patch.gz"
    with gzip.open(path, "wt") as stream:
        stream.write(raw)
    cached = ArchivedPatch(path, len(raw))
    assert list(cached.lines()) == raw.splitlines(keepends=True)
    assert parse_diff(cached) == parse_diff(raw)


def test_symbol_probe_reads_real_use_and_test_at_pinned_consumer(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    repo = tmp_path / "source"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.email=mira@example.invalid", "-c", "user.name=Mira", *args],
            cwd=repo,
            text=True,
        ).strip()

    git("init", "-q")
    for path, body in (
        ("logger.ts", "function configure() { return new LoggerService(); }"),
        ("logger.spec.ts", "expect(LoggerService).toBeDefined();"),
        ("import-only.ts", ""),
    ):
        (repo / path).write_text("import { LoggerService } from '@acme/common';\n" + body + "\n")
    git("add", ".")
    git("commit", "-qm", "Consumer")
    head = git("rev-parse", "HEAD")
    # The cache mirrors a fetched immutable repository. No network or credentials are used.
    key = hashlib.sha256(f"acme/consumer@{head}".encode()).hexdigest()
    cache = tmp_path / "_consumer_objects" / key
    cache.parent.mkdir()
    subprocess.run(["git", "clone", "--bare", "--quiet", str(repo), str(cache)], check=True)
    result = consumer_uses("acme", "consumer", head, "", "@acme/common", ["LoggerService"])
    assert {(r["kind"], r["path"], r["line"]) for r in result} == {
        ("consumer", "logger.ts", 2),
        ("test", "logger.spec.ts", 2),
    }


async def test_each_review_pins_consumer_sha_through_retries(tmp_path, monkeypatch):
    from mira.core.patch_archive import pin_consumer_head
    from mira.models import PRInfo

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    pr = PRInfo("", "", "dev", "change", "", 1, "acme", "lib", "a" * 40, "b" * 40)
    calls = []

    async def resolve(*args):
        calls.append(args)
        return str(len(calls)) * 40

    assert await pin_consumer_head(pr, "acme", "api", resolve) == "1" * 40
    assert await pin_consumer_head(pr, "acme", "api", resolve) == "1" * 40
    pr.head_sha = "c" * 40
    assert await pin_consumer_head(pr, "acme", "api", resolve) == "2" * 40


async def test_adaptive_critic_keeps_infrastructure_failure_separate_from_disagreement():
    from unittest.mock import AsyncMock

    from mira.core.passes import self_critique
    from mira.models import ReviewComment, Severity

    model = AsyncMock()
    model.complete_with_tools.return_value = '{"verdicts":[]}'
    c = ReviewComment(
        path="src/a.ts",
        line=2,
        end_line=2,
        severity=Severity.WARNING,
        category="logic",
        title="x",
        body="y",
        confidence=0.9,
    )
    with pytest.raises(ValueError, match="Missing finding verdicts"):
        await self_critique(model, [c], indexing_llm=model, strict=True)
    model.complete_with_tools.return_value = '{"verdicts":[{"index":0,"evidence":"unsupported","reason":"Original code handles this case"}]}'
    assert await self_critique(model, [c], indexing_llm=model, strict=True) == []


async def test_cancelling_next_waiter_immediately_before_release_grants_the_next_live_request():
    turns = ReviewTurns()
    visits = []

    async def enter(pr):
        async with turns.acquire(pr, background=False):
            visits.append(pr)

    async with turns.acquire("active", background=False):
        first = asyncio.create_task(enter("cancelled"))
        second = asyncio.create_task(enter("live"))
        await asyncio.sleep(0)
        first.cancel()
    await asyncio.gather(first, second, return_exceptions=True)
    assert visits == ["live"]
    assert turns.turn == 2


def test_long_human_authored_line_is_covered_without_changing_its_line_number():
    content = "安cdef" * 4096
    file = FileDiff(
        "apps/payments/source.ts",
        FileChangeType.MODIFIED,
        [HunkInfo(10, 1, 10, 1, "@@ -10 +10 @@\n-old\n+" + content + "\n")],
    )
    groups = plan_flow_chunks([file], 3000, len, assignments=assign_flow_domains([file]))
    assert len(groups) > 2
    fragments = [h for _, chunk in groups for f in chunk.files for h in f.hunks if h.target_length]
    assert all(h.target_start == 10 and h.target_length == 1 for h in fragments)
    assert "".join(h.content.splitlines()[1][1:] for h in fragments) == content
    assert all(chunk.token_estimate <= 1500 for _, chunk in groups)


def test_low_risk_inline_must_quote_the_exact_new_lines():
    from mira.core.engine import _anchored_source_matches
    from mira.models import ReviewComment, Severity

    file = FileDiff(
        "a.ts",
        FileChangeType.MODIFIED,
        [HunkInfo(4, 2, 4, 2, "@@ -4,2 +4,2 @@\n-stale();\n+actual();\n adjacent();\n")],
    )
    c = ReviewComment(
        "a.ts",
        4,
        4,
        Severity.SUGGESTION,
        "logic",
        "Issue",
        "Details",
        0.9,
        existing_code="stale();",
    )
    assert not _anchored_source_matches(c, [file])
    c.existing_code = "adjacent();"
    assert not _anchored_source_matches(c, [file])
    c.existing_code = "actual();"
    assert _anchored_source_matches(c, [file])


def test_consumer_evidence_links_injected_alias_to_its_business_call():
    import re

    from mira.core.symbol_consumers import _calls_in_file

    source = """import { LoggerService as SharedLogger } from '@acme/common';
class Payout {
  constructor(private log: SharedLogger) {}
  run() {
    this.log.info({ amount: 1 });
  }
}"""
    result = list(
        _calls_in_file(source, "src/jobs/payout.ts", re.compile(r"(LoggerService)"), "@acme/common")
    )
    assert len(result) == 1
    symbol, rank, line, excerpt = result[0]
    assert (symbol, line) == ("LoggerService", 5)
    assert "3: " in excerpt and "this.log.info" in excerpt
    assert rank[0] > 2


@pytest.mark.asyncio
async def test_cached_frozen_patch_is_available_without_github_token(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from mira.models import PRInfo
    from mira.providers.github import GitHubProvider

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    pr = PRInfo(
        "PR",
        "",
        "main",
        "feature",
        "https://github.com/acme/lib/pull/2",
        2,
        "acme",
        "lib",
        "a" * 40,
        "b" * 40,
    )
    identity = [pr.owner, pr.repo, pr.base_sha, pr.head_sha, None]
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    cache = tmp_path / "_review_snapshots" / key[:2] / key
    cache.mkdir(parents=True)
    raw = "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-old\n+new\n"
    with gzip.open(cache / "patch.gz", "wt") as patch:
        patch.write(raw)
    (cache / "inventory.json").write_text(
        json.dumps(
            {
                "size": len(raw),
                "paths": [{"path": "a.ts"}],
                "exclusions": [],
                "merge_base": pr.base_sha,
                "policy_source": "repository",
            }
        )
    )
    token = AsyncMock(side_effect=TimeoutError)
    snapshot = await GitHubProvider(token).get_review_snapshot(pr, archive=True)
    assert [entry.path for entry in snapshot.paths] == ["a.ts"]
    assert parse_diff(snapshot.diff) == parse_diff(raw)
    token.assert_not_awaited()


@pytest.mark.asyncio
async def test_duration_budget_defers_long_reports_and_caps_background_age():
    now = [0.0]
    turns = ReviewTurns(lambda: now[0])
    seen = []

    async def run(name, seconds, background=False):
        async with turns.acquire(name, background=background):
            seen.append(name)
            now[0] += seconds

    async with turns.acquire("live", background=False):
        work = [
            asyncio.create_task(run("report", 270, True)),
            asyncio.create_task(run("learn", 1, True)),
        ]
        work += [asyncio.create_task(run("live", 30)) for _ in range(18)]
        await asyncio.sleep(0)
    await asyncio.gather(*work)
    assert seen[:4] == ["live", "live", "live", "report"]
    assert seen.index("learn") == 12
    assert not turns.foreground and not turns.background and turns.owner is None


def test_bounded_control_and_specialist_pair_preserve_every_deleted_line():
    def item(name, n, removed=False):
        path = "payments/" + name
        prefix = "-" if removed else "+"
        body = "".join(prefix + str(i) + " changed behavior\n" for i in range(n))
        return FileDiff(
            path,
            FileChangeType.DELETED if removed else FileChangeType.ADDED,
            [HunkInfo(1, n if removed else 0, 1, 0 if removed else n, body)],
        )

    files = [
        item("route.ts", 480),
        item("old.ts", 1650, True),
        item("route.spec.ts", 490),
        item("b.ts", 630),
    ]
    for adaptive in (False, True):
        plan = plan_flow_chunks(
            files, 500_000, len, assignments=assign_flow_domains(files) if adaptive else None
        )
        assert len(plan) > 1
        assert all(batch.token_estimate <= 48000 for _, batch in plan)
        assert sorted(f.path for _, b in plan for f in b.files) == sorted(f.path for f in files)
        if adaptive:
            assert any(
                {"payments/route.ts", "payments/route.spec.ts"} <= {f.path for f in b.files}
                for _, b in plan
            )
        assert (
            next(f for _, b in plan for f in b.files if f.path == "payments/old.ts").hunks
            == files[1].hunks
        )


@pytest.mark.asyncio
async def test_security_oversized_deletion_reaches_last_line(monkeypatch):
    from types import SimpleNamespace

    from mira.core import passes

    file = FileDiff(
        "payments/legacy.ts",
        FileChangeType.DELETED,
        [
            HunkInfo(
                1,
                700,
                0,
                0,
                "@@ -1,700 +0,0 @@\n" + "".join(f"-lostGuard({i})\n" for i in range(700)),
            )
        ],
    )
    seen = []

    async def scan(provider, fallback, files, title, **kwargs):
        seen.extend(
            line
            for f in files
            for h in f.hunks
            for line in h.content.splitlines()
            if line.startswith("-")
        )
        return SimpleNamespace(failure=None, comments=[])

    monkeypatch.setattr(passes, "_security_scan_once", scan)
    monkeypatch.setattr(
        passes,
        "load_config",
        lambda: SimpleNamespace(
            llm=SimpleNamespace(max_context_tokens=8000),
            review=SimpleNamespace(max_concurrent_chunks=1),
        ),
    )
    llm = SimpleNamespace(count_tokens=len)
    await passes.security_review_pass(llm, [file], [file], "cleanup", security_llm=llm)
    assert seen == [f"-lostGuard({i})" for i in range(700)]


@pytest.mark.asyncio
async def test_old_feedback_gets_a_turn_before_new_historical_or_report_work():
    now = [0.0]
    turns = ReviewTurns(lambda: now[0])
    seen = []

    async def work(name, rank):
        async with turns.acquire(name, background=True, rank=rank):
            seen.append(name)

    async with turns.acquire("live", background=False):
        tasks = [asyncio.create_task(work("old", 2))]
        await asyncio.sleep(0)
        now[0] += 601
        tasks.extend(
            asyncio.create_task(work(k, r))
            for k, r in [("learn", 2), ("report", 1), ("history", 0)]
        )
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert seen == ["old", "history", "report", "learn"]
    assert not turns._queued and not turns._ranks


def test_scoped_rules_keep_global_rules_and_both_sides_of_renames():
    from types import SimpleNamespace

    from mira.core.review_evidence import rules_for_files

    def rule(path, text):
        return SimpleNamespace(rule_text=text, path_pattern=path)

    rules = [rule("registration/**", f"unrelated {n}") for n in range(15)]
    rules += [
        rule("", "global"),
        rule("wallet/", "before"),
        rule("payments/**", "after"),
        rule("payments/", "global"),
        rule("__llm_pattern_12__", "synthesized"),
    ]
    file = FileDiff("payments/test.ts", FileChangeType.RENAMED, old_path="wallet/test.ts")
    assert rules_for_files(rules, [file]) == ["global", "before", "after", "synthesized"]


@pytest.mark.asyncio
async def test_security_packs_independent_flows_without_extra_calls_or_truncation(monkeypatch):
    from types import SimpleNamespace

    from mira.core import passes

    files = [
        FileDiff(
            f"{flow}/service.py",
            FileChangeType.ADDED,
            [HunkInfo(0, 0, 1, 1, "+" + flow + "x" * 24980 + "\n")],
        )
        for flow in ("payments", "casino", "registration", "shared", "identity")
    ]
    seen = []

    async def scan(provider, fallback, group, title, **kwargs):
        seen.append(group)
        return SimpleNamespace(failure=None, comments=[])

    monkeypatch.setattr(passes, "_security_scan_once", scan)
    monkeypatch.setattr(
        passes,
        "load_config",
        lambda: SimpleNamespace(
            llm=SimpleNamespace(max_context_tokens=500_000),
            review=SimpleNamespace(max_concurrent_chunks=2),
        ),
    )
    llm = SimpleNamespace(count_tokens=len)
    await passes.security_review_pass(llm, files, files, "cross-flow", security_llm=llm)
    assert len(seen) == 2
    assert sorted(f.path for group in seen for f in group) == sorted(f.path for f in files)
    assert all(sum(len(f.hunks[0].content) for f in group) <= 88000 for group in seen)


@pytest.mark.asyncio
async def test_one_ready_request_per_pr_phase_alternates_even_after_cancellation():
    turns = ReviewTurns()
    order = []

    async def run(phase):
        async with turns.acquire("1355", background=False, phase=phase):
            order.append(phase)
            await asyncio.sleep(0)

    async with turns.acquire("busy", background=False):
        tasks = [asyncio.create_task(run(p)) for p in ["security"] * 4 + ["review"] * 3]
        await asyncio.sleep(0)
        assert len(turns.foreground["1355"]) == 2
        tasks[2].cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert order == ["security", "review"] * 3
    assert not turns._admission and not turns._users and not turns.foreground
    assert turns.owner is None


async def test_v4_gives_the_next_free_slot_to_a_waiting_pr():
    turns = ReviewTurns(capacity=2)
    order = []
    first = asyncio.Event()
    second = asyncio.Event()

    async def review(pr, release=None):
        async with turns.acquire(pr, phase="review", background=False, parallel_batches=True):
            order.append(pr)
            if release is not None:
                await release.wait()

    async with asyncio.TaskGroup() as workers:
        workers.create_task(review("A", first))
        workers.create_task(review("A", second))
        await asyncio.sleep(0)
        assert order == ["A", "A"]
        workers.create_task(review("A"))
        workers.create_task(review("B"))
        await asyncio.sleep(0)
        first.set()
        await asyncio.sleep(0)
        second.set()
    assert order == ["A", "A", "B", "A"]
    assert not turns._admission and not turns.foreground and turns.owner is None


async def test_reachability_critic_holds_speculation_but_preserves_security_and_proven():
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from mira.core.passes import self_critique
    from mira.models import ReviewComment, Severity

    model = AsyncMock()
    model.complete_with_tools.return_value = '{"verdicts":[{"index":0,"evidence":"plausible","reason":"missing caller"},{"index":1,"evidence":"proven","reason":"direct evidence"},{"index":2,"evidence":"plausible","reason":"security"}]}'
    draft = ReviewComment("a.ts", 1, None, Severity.WARNING, "logic", "claim", "why", 0.95)
    proven = replace(draft, line=2)
    security = replace(draft, line=3, source_pass="security")
    held = []
    audit = []
    result = await self_critique(
        model,
        [draft, proven, security],
        indexing_llm=model,
        strict=True,
        audit_verdicts=True,
        held_back=held,
        audit=audit,
    )
    assert result == [proven, security] and held == [draft]
    assert len(audit) == 3


async def test_critic_requires_caller_only_for_application_specific_claims():
    from unittest.mock import AsyncMock

    from mira.core.passes import self_critique
    from mira.llm.tool_schemas import SUBMIT_CRITIQUE_TOOL
    from mira.models import ReviewComment, Severity

    baseline = json.dumps(SUBMIT_CRITIQUE_TOOL)
    model = AsyncMock()
    cases = [
        ("caller", 0.95, "plausible"),
        ("public_contract", 0.95, "plausible"),
        ("local", 0.95, "plausible"),
        ("public_contract", 0.45, "plausible"),
        ("local", 0.95, "unsupported"),
    ]
    verdicts = [
        {"index": i, "basis": basis, "evidence": grade, "reason": "evidence"}
        for i, (basis, _, grade) in enumerate(cases)
    ]
    model.complete_with_tools.return_value = json.dumps({"verdicts": verdicts})
    drafts = [
        ReviewComment("main.ts", i + 1, None, Severity.WARNING, "bug", "claim", "why", score)
        for i, (_, score, _) in enumerate(cases)
    ]
    held, audit = [], []
    kept = await self_critique(
        model,
        drafts,
        indexing_llm=model,
        strict=True,
        audit_verdicts=True,
        audit=audit,
        held_back=held,
    )
    assert kept == drafts[1:3] and held == [drafts[0], drafts[3]]
    assert [row["basis"] for row in audit] == [case[0] for case in cases]
    schema = model.complete_with_tools.await_args.kwargs["tools"][0]["function"]["parameters"]
    assert "basis" in schema["properties"]["verdicts"]["items"]["required"]
    assert json.dumps(SUBMIT_CRITIQUE_TOOL) == baseline


async def test_finding_context_follows_wrapper_at_frozen_head_without_following_reply_urls():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from mira.core.finding_context import finding_context
    from mira.models import PRInfo

    pr = PRInfo("", "", "main", "dev", "url", 1, "org", "repo", head_sha="a" * 40)

    async def lookup(owner, repo, sha, package, names):
        assert (owner, repo, sha, package) == ("org", "repo", "a" * 40, "")
        if "useData" in names:
            return [
                {
                    "path": "ui/payment-cashier.tsx",
                    "symbol": "useData",
                    "kind": "consumer",
                    "line": 20,
                    "excerpt": "20: useData(currency)",
                }
            ]
        assert "PaymentCashier" in names
        return [
            {
                "path": "ui/wallet.tsx",
                "symbol": "PaymentCashier",
                "kind": "consumer",
                "line": 12,
                "excerpt": "12: <PaymentCashier key={currency} />",
            }
        ]

    provider = SimpleNamespace(
        find_consumer_uses=lookup,
        get_file_content=AsyncMock(),
        get_repo_tree=AsyncMock(return_value=["a/item.ts", "b/item.ts"]),
    )
    refs, status = await finding_context(
        provider, pr, pr.head_sha, ["ui/use-data.ts"], "useData", reply="item.ts:4 and ../../.env:1"
    )
    assert status == "searched" and len(refs) == 2
    assert refs[-1].path == "ui/wallet.tsx" and refs[-1].sha == pr.head_sha
    provider.get_file_content.assert_not_awaited()


def test_jsx_consumer_preserves_keys_from_distinct_mounts():
    import re

    from mira.core.symbol_consumers import _calls_in_file

    source = (
        "import { PaymentCashier } from './payment-cashier';\n"
        "const component = PaymentCashier;\n"
        "<PaymentCashier\n key={depositCurrency}\n operation='deposit'\n />\n"
        + "\n" * 15
        + "<PaymentCashier\n key={withdrawCurrency}\n operation='withdraw'\n />\n"
    )
    matches = list(_calls_in_file(source, "wallet.tsx", re.compile("(PaymentCashier)"), ""))
    assert len(matches) == 1
    symbol, _, line, excerpt = matches[0]
    assert symbol == "PaymentCashier" and line == 3
    assert "key={depositCurrency}" in excerpt and "key={withdrawCurrency}" in excerpt
    assert "operation='withdraw'" in excerpt


@pytest.mark.asyncio
async def test_finding_context_reserves_parent_for_the_changed_hook():
    from types import SimpleNamespace

    from mira.core.finding_context import finding_context
    from mira.models import PRInfo

    pr = PRInfo("", "", "main", "dev", "url", 1, "org", "repo", head_sha="a" * 40)
    lookups = []

    async def lookup(owner, repo, sha, package, names):
        lookups.append(names)
        if "usePaymentData" in names:
            path, symbol = "cashier/payment-cashier.tsx", "usePaymentData"
        else:
            assert "PaymentCashier" in names
            path, symbol = "wallet/cartera.tsx", "PaymentCashier"
        return [
            {"path": path, "symbol": symbol, "kind": "consumer", "line": 1, "excerpt": "1: caller"}
        ]

    refs, status = await finding_context(
        SimpleNamespace(find_consumer_uses=lookup),
        pr,
        pr.head_sha,
        ["cashier/use-payment-data.ts", "api/route.ts"],
        "keepPreviousData, httpStatus, placeholderData, usePreloadPayments and unrelatedCode",
        symbols=["route", "usePaymentData", "POST"],
    )
    assert status == "searched" and [r.symbol for r in refs] == ["usePaymentData", "PaymentCashier"]
    assert set(lookups[0]) == {"usePaymentData", "UsePaymentData", "usePreloadPayments"}


async def test_current_first_turns_never_promote_waiting_history(monkeypatch):
    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    now = [0]
    turns = ReviewTurns(lambda: now[0])
    order = []

    async def run(key, background):
        async with turns.acquire(key, background=background):
            order.append(key)

    async with turns.acquire("busy", background=False):
        past = asyncio.create_task(run("history", True))
        await asyncio.sleep(0)
        now[0] = 900
        live = asyncio.create_task(run("live", False))
        await asyncio.sleep(0)
    await asyncio.gather(past, live)
    assert order == ["live", "history"]
