from __future__ import annotations

from pathlib import Path

import pytest
from scripts.run_review_pilot import (
    balanced_order,
    load,
    managed_quota_block,
    usage_total,
    write_blind_markdown,
)

from tests.benchmarks.review_pilot import blind_bundle, case_id, evaluate, validate_cohort

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_shared_pilot_yields_before_deferred_pr_can_claim_its_session():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock

    from scripts.run_review_pilot import PilotPaused, production_priority

    store = SimpleNamespace(queue_pressure=Mock(return_value={"deferred": 1}), pause=None)
    with pytest.raises(PilotPaused):
        async with production_priority(store):
            pytest.fail("A scheduled push must win before the pilot claims a slot")
    assert store.pause == {"reason": "production_activity"}

    store.pause = None
    store.queue_pressure.side_effect = [{"deferred": 0}, {"running": 1}]
    released = asyncio.Event()

    async def in_flight():
        async with production_priority(store, poll_seconds=0.001):
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.create_task(in_flight()), timeout=3)
    assert released.is_set() and store.pause == {"reason": "production_activity"}


def example_pair():
    case = {
        "repository": "sport-enlace-sas/gannar-monorepo",
        "pr": 1326,
        "base": "a" * 40,
        "head": "b" * 40,
        "consumer_heads": {},
    }
    cohort = {"cases": [case]}
    common = {
        "case": case_id(case),
        "base": case["base"],
        "head": case["head"],
        "consumer_heads": {},
        "status": "complete",
        "input_digest": "frozen",
        "profile_digest": "shared",
        "inventory_complete": True,
        "eligible": ["payment.ts"],
        "reviewed": ["payment.ts"],
        "comments": [
            {"path": "payment.ts", "line": 2, "body": "One decision is wrong.", "title": "Decision"}
        ],
        "historical_queue_age_seconds": 47,
        "ocr": {"expected": False, "status": "disabled"},
    }
    results = [
        {**common, "version": "baseline", "time_to_technical_check_ms": 100, "total_tokens": 100},
        {**common, "version": "candidate", "time_to_technical_check_ms": 70, "total_tokens": 69},
    ]
    bundle, key = blind_bundle(cohort, results)
    adjudication = bundle["adjudication_template"]
    for item in adjudication["truth"].values():
        item.update(
            complete=True,
            reviewer="human",
            findings=[
                {
                    "id": "F1",
                    "severity": "high",
                    "kind": "behavior",
                    "description": "Decision branch is wrong",
                },
            ],
        )
    for run in adjudication["verdicts"]:
        adjudication["verdicts"][run] = [
            {"comment_index": 0, "addresses_finding": "F1", "reason": "Matches branch decision"},
        ]
    return cohort, results, key, adjudication, bundle


def test_pinned_cohort_has_both_controls_and_consumers():
    cohort = load(ROOT / "tests/benchmarks/private/review-latency-cohort.json")
    validate_cohort(cohort)
    controls = {case["pr"]: case for case in cohort["cases"] if case["pr"] in {1326, 174}}
    assert controls[1326]["head"] == "5d5a49ad11f028fe4794220cb47114f50ea84441"
    assert controls[174]["base"] == "46b2a2a14621851430eb9f4e04dd5061a5d056c9"
    assert len(controls[174]["consumer_heads"]) == 3
    assert [item["kind"] for item in controls[1326]["human_thread_evidence"]].count("behavior") == 2
    assert len({case["repository"] for case in cohort["cases"]}) == 7


def test_balanced_plan_finishes_a_pair_before_moving_to_the_next_case():
    cohort = load(ROOT / "tests/benchmarks/private/review-latency-cohort.json")
    plan = balanced_order(cohort["cases"])
    assert len(plan) == 30
    assert sum(item["arms"][0] == "baseline" for item in plan) == 15
    assert sum(item["arms"][0] == "candidate" for item in plan) == 15
    assert {tuple(item["arms"]) for item in plan} == {
        ("baseline", "candidate"),
        ("candidate", "baseline"),
    }
    assert plan[0]["pr"] == 1326
    assert plan[1]["pr"] == 174


def test_blind_markdown_gives_reviewers_human_readable_observations(tmp_path):
    _, _, _, _, bundle = example_pair()
    report = tmp_path / "blind-review.md"
    write_blind_markdown(report, bundle)
    body = report.read_text()
    assert "Observation 0" in body and "Blind review" in body
    assert "payment.ts:2" in body
    assert "baseline" not in body and "candidate" not in body


def test_provider_quota_suspension_respects_enabled_fallback_and_reported_reset():
    ready = {"enabled": True, "health": "ready"}
    profile = {
        "review": [{**ready, "quota_until": 151}, {**ready, "quota_until": None}],
        "security": [
            {**ready, "quota_until": 201},
            {**ready, "enabled": False, "quota_until": None},
        ],
    }
    result = managed_quota_block(profile)
    assert result["retry_at_epoch"] == 201
    assert result["blocked_scenarios"] == {"security": 201}
    profile["security"][0]["quota_until"] = None
    assert managed_quota_block(profile) is None


def test_blind_adjudication_measures_and_accepts_exact_threshold():
    cohort, results, key, adjudication, bundle = example_pair()
    assert all(set(card) == {"case", "run", "observations"} for card in bundle["cards"])
    scored = evaluate(cohort, results, key, adjudication)
    assert scored["eligible_for_rollout"]
    assert scored["historical_queue_age_seconds"]["p90"] == 47
    assert scored["telemetry"]["candidate"]["time_to_technical_check_ms"]["p90"] == 70
    assert scored["quality"]["scores"]["candidate"]["precision"] == 1


def test_pilot_blocks_rollout_for_missing_evidence_or_unmatched_grave():
    cohort, results, key, adjudication, _ = example_pair()
    candidate = next(run for run, value in key["runs"].items() if value["version"] == "candidate")
    adjudication["verdicts"][candidate][0]["addresses_finding"] = None
    results[1]["total_tokens"] = None
    results[1]["reviewed"] = []
    score = evaluate(cohort, results, key, adjudication)
    assert not score["eligible_for_rollout"]
    assert score["gates"]["total_token_median_at_least_30_percent_lower"] is None
    assert score["gates"]["candidate_covers_every_eligible_file"] is False
    assert score["gates"]["all_confirmed_high_and_critical_found"] is False
    assert score["gates"]["precision_and_recall_not_below_baseline"] is False


def test_unadjudicated_cases_and_profiles_do_not_clear_gates():
    cohort, results, key, _, bundle = example_pair()
    results[1]["profile_digest"] = "different"
    template = bundle["adjudication_template"]
    for truth in template["truth"].values():
        truth["complete"] = False
    score = evaluate(cohort, results, key, template)
    assert not score["eligible_for_rollout"]
    assert not score["gates"]["all_pairs_comparable"]
    assert score["gates"]["technical_check_median_at_least_30_percent_faster"] is None
    assert score["gates"]["precision_and_recall_not_below_baseline"] is None


def test_a_confirmed_human_reply_cannot_drop_out_of_ground_truth():
    cohort, results, key, adjudication, _ = example_pair()
    cohort["cases"][0]["human_thread_evidence"] = [{"human_reply": 12, "kind": "test_gap"}]
    with pytest.raises(ValueError, match="Confirmed behavior and test-gap"):
        evaluate(cohort, results, key, adjudication)


def test_provider_without_measured_usage_cannot_qualify():
    measured = {"result": "success", "usage": {"prompt_tokens": 60, "completion_tokens": 40}}
    missing = {"result": "failed", "inference_ms": 1, "usage": {}}
    skipped = {"result": "skipped", "usage": {}}
    assert usage_total({"r1": {"steps": [measured, skipped]}}) == (100, 1)
    assert usage_total({"r1": {"steps": [measured, missing]}}) == (None, 2)


async def test_offline_provider_replays_base_policy_and_records_check_without_github(monkeypatch):
    import subprocess
    import tempfile
    import time

    from scripts.run_review_pilot import local_provider

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source = root / "fixture"
        source.mkdir()
        env = {
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }

        def git(*args):
            return subprocess.check_output(
                [
                    "git",
                    "-c",
                    "user.email=pilot@example.com",
                    "-c",
                    "user.name=Pilot",
                    "-C",
                    str(source),
                    *args,
                ],
                env=env,
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()

        git("init", "--quiet", "--initial-branch=main")
        (source / ".mira.yaml").write_text(
            "coverage:\n  exclude:\n    - pattern: '*_snapshot.json'\n      reason: Generated by script\n"
        )
        (source / "code.py").write_text("value = 1\n")
        (source / "db_snapshot.json").write_text('{"value":1}\n')
        git("add", ".")
        git("commit", "-qm", "Base")
        base = git("rev-parse", "HEAD")
        (source / ".mira.yaml").write_text("coverage:\n  exclude: []\n")
        (source / "code.py").write_text("value = 2\n")
        (source / "db_snapshot.json").write_text('{"value":2}\n')
        (source / "consumer.ts").write_text(
            'import { Example } from "@org/shared";\nconst example = new Example();\n'
        )
        git("add", "consumer.ts")
        git("commit", "-qam", "Change behavior")
        head = git("rev-parse", "HEAD")
        repository = root / "org/repo.git"
        repository.parent.mkdir()
        git("clone", "--bare", "--quiet", ".", str(repository))
        git("clone", "--bare", "--quiet", ".", str(root / "org/consumer.git"))
        monkeypatch.setenv("MIRA_INDEX_DIR", str(root))
        pin = {
            "base": base,
            "head": head,
            "repository": "org/repo",
            "pr": 1,
            "base_ref": "main",
            "consumer_heads": {"org/consumer": head},
        }
        provider = local_provider(pin, root, time.monotonic())
        snapshot = await provider.get_review_snapshot(provider.info)
        assert {file.path for file in snapshot.paths} == {
            ".mira.yaml",
            "code.py",
            "consumer.ts",
            "db_snapshot.json",
        }
        assert "db_snapshot.json" not in snapshot.diff
        assert "+value = 2" in snapshot.diff
        archived = await provider.get_review_snapshot(provider.info, archive=True)
        assert "".join(archived.diff.lines()) == snapshot.diff
        uses = await provider.find_consumer_uses(
            "org", "consumer", head, "@org/shared", ["Example"]
        )
        assert [(use["path"], use["line"]) for use in uses] == [("consumer.ts", 2)]
        assert provider.info.title == "Change behavior"
        assert await provider.get_file_content(provider.info, "code.py", head) == "value = 2\n"
        with pytest.raises(ValueError, match="Unpinned"):
            await provider.get_file_content(provider.info, "code.py", "mutable-head")
        check = await provider.start_check_run(provider.info)
        await provider.finish_check_run(provider.info, check, "success")
        assert provider.check_time is not None


def test_attempt_totals_include_previous_inference_and_schedule_wait():
    from tests.benchmarks.review_pilot import attempt_totals

    attempts = [
        {
            "attempt_id": "incomplete",
            "entered_at": 100,
            "finished_at": 115,
            "elapsed_ms": 15000,
            "total_tokens": 55,
            "background_tokens": 5,
        },
        {
            "attempt_id": "suspension",
            "entered_at": 120,
            "finished_at": 122,
            "elapsed_ms": 2000,
            "total_tokens": 20,
            "background_tokens": 20,
        },
        {
            "attempt_id": "complete",
            "entered_at": 140,
            "finished_at": 160,
            "elapsed_ms": 20000,
            "total_tokens": 50,
            "background_tokens": 20,
            "technical_check_at": 145,
        },
    ]
    totals = attempt_totals(attempts)
    assert totals["total_tokens"] == 125
    assert totals["background_tokens"] == 45
    assert totals["time_to_technical_check_ms"] == 45000
    assert totals["elapsed_ms"] == 60000
    assert totals["active_ms"] == 37000
    assert totals["between_attempts_ms"] == 23000
    attempts[1]["total_tokens"] = None
    assert attempt_totals(attempts)["total_tokens"] is None


def test_scoring_reads_previous_attempts_even_when_cached_result_is_older(tmp_path):
    from types import SimpleNamespace

    from scripts.run_review_pilot import PilotAttempts, publish, scored_results

    cohort, results, _, _, _ = example_pair()
    case = cohort["cases"][0]
    args = SimpleNamespace(output=tmp_path, version="baseline", app_revision="rev")
    ledger = PilotAttempts(args, case, "shared", None)
    ledger.write(
        "suspension",
        {
            "entered_at": 10,
            "finished_at": 20,
            "elapsed_ms": 10000,
            "status": "suspended",
            "total_tokens": 10,
            "background_tokens": 2,
        },
    )
    ledger.finalize(
        "complete",
        {
            "entered_at": 30,
            "finished_at": 35,
            "elapsed_ms": 5000,
            "status": "complete",
            "total_tokens": 69,
            "background_tokens": 8,
            "technical_check_at": 34,
        },
    )
    path = tmp_path / "baseline" / (ledger.key + ".json")
    publish(path, {**results[0], **ledger.identity})
    report = scored_results(tmp_path)[0]
    assert report["total_tokens"] == 79
    assert report["background_tokens"] == 10
    assert report["time_to_technical_check_ms"] == 24000
    assert {row["status"] for row in ledger.read()} == {"suspended", "complete"}


def test_required_consumer_gate_accepts_actual_uses_only_at_the_fixed_sha():
    cohort, results, key, adjudication, _ = example_pair()
    case = cohort["cases"][0]
    case["require_related_context"] = True
    name = "sport-enlace-sas/consumer"
    pin = "c" * 40
    case["consumer_heads"][name] = pin
    for row in results:
        row["consumer_heads"][name] = pin
        row["related_context"] = [{"repository": name, "sha": pin, "path": "package.json"}]
    assert not evaluate(cohort, results, key, adjudication)["gates"][
        "required_consumer_context_collected"
    ]
    results[1]["related_context"].append(
        {"repository": name, "sha": pin, "path": "src/main.ts", "kind": "consumer"}
    )
    assert evaluate(cohort, results, key, adjudication)["gates"][
        "required_consumer_context_collected"
    ]
    results[1]["related_context"][-1]["sha"] = "d" * 40
    assert not evaluate(cohort, results, key, adjudication)["gates"][
        "required_consumer_context_collected"
    ]


def test_register_review_repositories_marks_root_and_consumers_private(tmp_path, monkeypatch):
    from scripts.run_review_pilot import register_review_repositories

    from mira.dashboard.db import AppDatabase

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    database = AppDatabase(str(tmp_path / "_app.db"), admin_password="test")
    case = {"repository": "org/library", "consumer_heads": {"org/consumer": "c" * 40}}
    register_review_repositories(database, case)
    for repo in ("library", "consumer"):
        entry = database.get_repo("org", repo)
        assert entry.private is True and entry.status == "ready"


def test_ocr_gate_rejects_degraded_or_different_plans():
    cohort, results, key, adjudication, _ = example_pair()
    plan = {
        "expected": True,
        "status": "used",
        "version": "ocr 1",
        "from_sha": "a" * 40,
        "plan_digest": "plan",
        "checkout": "frozen-git-ocr-v2",
    }
    for result in results:
        result["ocr"] = dict(plan)
    assert evaluate(cohort, results, key, adjudication)["eligible_for_rollout"]
    results[1]["ocr"]["plan_digest"] = "other"
    assert not evaluate(cohort, results, key, adjudication)["gates"][
        "ocr_plan_matches_for_all_pairs"
    ]
    results[1]["ocr"] = {**plan, "status": "degraded"}
    assert not evaluate(cohort, results, key, adjudication)["gates"]["all_pairs_comparable"]


def test_incomplete_verifier_cannot_count_as_a_fast_technical_result():
    from types import SimpleNamespace

    from scripts.run_review_pilot import technical_result

    provider = SimpleNamespace(
        snapshot=None, check_time=10, check_conclusion="neutral", filed=[], digest="test"
    )
    result = SimpleNamespace(
        coverage_manifest={"complete": True, "inventory_complete": True, "files": []},
        all_chunks_failed=False,
        failed_chunks=[],
        dependency_failures=[],
        security_failures=[],
        verification_pending=True,
    )
    pending = technical_result(provider, result, 100)
    assert pending["technical_check_at"] is None and not pending["checkpointable"]
    result.verification_pending = False
    ready = technical_result(provider, result, 100)
    assert ready["checkpointable"] and ready["technical_check_at"] == 100.01
