"""Blind adjudication and release gates for paired, immutable review runs."""

from __future__ import annotations

import math
import re
import secrets
from collections import Counter
from datetime import datetime
from statistics import median
from typing import Any

from tests.benchmarks.judge import count_results, prf1

VERSIONS = ("baseline", "candidate")
SHA = re.compile(r"[a-f0-9]{40}")


def case_id(case: dict) -> str:
    return f"{case['repository']}#{case['pr']}@{case['head']}"


def validate_cohort(cohort: dict) -> None:
    if cohort.get("schema") != 1:
        raise ValueError("Unknown review pilot schema")
    cases = cohort["cases"]
    groups = Counter(
        "gannar" if row["repository"].endswith("/gannar-monorepo") else "commizzion"
        for row in cases
    )
    if groups != {"gannar": 15, "commizzion": 15} or len({case_id(row) for row in cases}) != 30:
        raise ValueError("Expected 15 unique Gannar and 15 unique Commizzion PR revisions")
    for row in cases:
        merge_base = row.get("merge_base")
        if not all(
            SHA.fullmatch(sha)
            for sha in (row["base"], row["head"], *row["consumer_heads"].values())
        ) or (merge_base is not None and not SHA.fullmatch(merge_base)):
            raise ValueError("Pilot contains an unpinned revision")
        if row["head"] == row["base"]:
            raise ValueError("Pilot comparison must contain a base and a distinct head")


def _pair_runs(cases: list[dict], results: list[dict]) -> dict[tuple[str, str], dict]:
    by_id = {case_id(case): case for case in cases}
    runs = {}
    for run in results:
        key = (run["case"], run["version"])
        case = by_id.get(run["case"])
        if (
            case is None
            or run["version"] not in VERSIONS
            or run["base"] != case["base"]
            or run["head"] != case["head"]
            or run["consumer_heads"] != case["consumer_heads"]
            or (case.get("merge_base") and case["merge_base"] != run.get("merge_base"))
            or key in runs
        ):
            raise ValueError("Duplicate run or result does not match the frozen cohort")
        runs[key] = run
    return runs


def blind_bundle(cohort: dict, results: list[dict]) -> tuple[dict, dict]:
    """Generate cards without version, usage metrics, PR identity, or provider metadata."""
    cases = cohort["cases"]
    runs = _pair_runs(cases, results)
    references: dict[str, Any] = {"cases": {}, "runs": {}}
    cards = []
    for case in cases:
        identifier = case_id(case)
        pair = [runs.get((identifier, version)) for version in VERSIONS]
        if any(run is None or run["status"] != "complete" for run in pair):
            continue
        blind_case = secrets.token_hex(12)
        references["cases"][blind_case] = case
        for run in pair:
            blind_run = secrets.token_hex(12)
            references["runs"][blind_run] = {"case": blind_case, "version": run["version"]}
            observations = [
                {key: item.get(key) for key in ("path", "line", "body", "title")}
                for item in run["comments"]
            ]
            cards.append({"case": blind_case, "run": blind_run, "observations": observations})
    secrets.SystemRandom().shuffle(cards)
    truth = {
        key: {"complete": False, "reviewer": "", "findings": []} for key in references["cases"]
    }
    verdicts = {card["run"]: [] for card in cards}
    return {
        "cards": cards,
        "adjudication_template": {"truth": truth, "verdicts": verdicts},
    }, references


def _duration(run: dict, field: str) -> float | None:
    value = run.get(field)
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    ):
        return value
    return None


def _summary(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "samples": len(ordered),
        "median": median(ordered) if ordered else None,
        "p90": ordered[math.ceil(len(ordered) * 0.9) - 1] if ordered else None,
    }


def attempt_totals(attempts: list[dict]) -> dict:
    """Count spent inference across every attempt and keep wall and active times distinct."""
    ordered = sorted(attempts, key=lambda attempt: attempt["entered_at"])

    def sum_known(field):
        values = [_duration(row, field) for row in ordered]
        return sum(values) if all(value is not None for value in values) else None

    entered = ordered[0]["entered_at"]
    ends = [row["finished_at"] for row in ordered if row.get("finished_at") is not None]
    recorded_checks = [
        row["technical_check_at"] for row in ordered if row.get("technical_check_at") is not None
    ]
    uncertain_clock = any(row.get("clock_estimated") for row in ordered)
    technical_at = min(recorded_checks) if recorded_checks else None
    effective_check_ms = (
        round((technical_at - entered) * 1000) if technical_at is not None else None
    )
    elapsed_ms = round((max(ends) - entered) * 1000) if ends else None
    active_ms = sum_known("elapsed_ms")
    return {
        "attempt_count": len(ordered),
        "attempt_ids": [row["attempt_id"] for row in ordered],
        "initial_entry_at": entered,
        "first_effective_technical_at": technical_at,
        "time_to_technical_check_ms": None if uncertain_clock else effective_check_ms,
        "elapsed_ms": None if uncertain_clock else elapsed_ms,
        "observed_elapsed_ms": elapsed_ms,
        "active_ms": active_ms,
        "between_attempts_ms": max(0, elapsed_ms - active_ms)
        if elapsed_ms is not None and active_ms is not None and not uncertain_clock
        else None,
        "total_tokens": sum_known("total_tokens"),
        "background_tokens": sum_known("background_tokens"),
        "review_calls": sum_known("review_calls"),
        "production_yield_ms": sum_known("production_yield_ms"),
    }


def _quality(results: dict, mapping: dict, adjudication: dict) -> dict:
    by_version = {version: [] for version in VERSIONS}
    missed_grave: list[dict] = []
    complete_cases = set()
    for blind_case, case in mapping["cases"].items():
        truth = adjudication.get("truth", {}).get(blind_case, {})
        if truth.get("complete") is not True or not str(truth.get("reviewer", "")).strip():
            continue
        findings = truth.get("findings")
        if not isinstance(findings, list) or any(
            not all(
                str(finding.get(key, "")).strip()
                for key in ("id", "description", "kind", "severity")
            )
            or finding["kind"] not in {"behavior", "test_gap", "other"}
            or finding["severity"] not in {"critical", "high", "medium", "low"}
            for finding in findings
        ):
            raise ValueError("Adjudicated findings must have an ID, explanation, kind and severity")
        identifiers = {f["id"] for f in findings}
        if len(identifiers) != len(findings):
            raise ValueError("Adjudication contains duplicate findings")
        expected_threads = {
            item["human_reply"]: item["kind"] for item in case.get("human_thread_evidence", [])
        }
        if expected_threads and any(
            not any(
                finding["kind"] == kind and reply in finding.get("human_reply_ids", [])
                for finding in findings
            )
            for reply, kind in expected_threads.items()
        ):
            raise ValueError("Confirmed behavior and test-gap evidence must be adjudicated")
        paired = {}
        for blind_run, reference in mapping["runs"].items():
            if reference["case"] != blind_case:
                continue
            version = reference["version"]
            if version not in VERSIONS or version in paired:
                raise ValueError("Duplicate or unknown version in blind key")
            comments = results[(case_id(case), version)]["comments"]
            verdicts = adjudication.get("verdicts", {}).get(blind_run)
            if not isinstance(verdicts, list) or len(verdicts) != len(comments):
                continue
            if sorted(str(v.get("comment_index")) for v in verdicts) != sorted(
                str(i) for i in range(len(comments))
            ):
                raise ValueError("Adjudicate each observation exactly once")
            for verdict in verdicts:
                index = verdict.get("comment_index")
                target = verdict.get("addresses_finding")
                earlier = verdict.get("duplicate_of_comment")
                if (
                    type(index) is not int
                    or "addresses_finding" not in verdict
                    or (target is not None and target not in identifiers)
                    or (
                        earlier is not None
                        and (type(earlier) is not int or not 0 <= earlier < index)
                    )
                    or not str(verdict.get("reason", "")).strip()
                ):
                    raise ValueError("Every verdict needs a valid finding or null and a reason")
            paired[version] = count_results(findings, comments, verdicts)
        if set(paired) != set(VERSIONS):
            continue
        complete_cases.add(case_id(case))
        for version, scored in paired.items():
            by_version[version].append(scored)
            if version == "candidate":
                missed_grave.extend(
                    {"case": blind_case, "finding": f["id"]}
                    for f in findings
                    if f["severity"] in {"critical", "high"} and f["id"] in scored.missed
                )
    scores = {}
    for version, counts in by_version.items():
        tp, fp, fn = (sum(getattr(row, key) for row in counts) for key in ("tp", "fp", "fn"))
        precision, recall, _ = prf1(tp, fp, fn)
        scores[version] = {"tp": tp, "fp": fp, "fn": fn, "precision": precision, "recall": recall}
    return {"adjudicated": len(complete_cases), "scores": scores, "missed_grave": missed_grave}


def _coverage_matches(run: dict) -> bool:
    return (
        run.get("inventory_complete") is True
        and len(run["reviewed"]) == len(run["eligible"])
        and set(run["reviewed"]) == set(run["eligible"])
    )


def _consumer_context_matches(case: dict, run: dict) -> bool:
    # The pinned Commizzion control was chosen specifically to test real consumers.
    required = case.get(
        "require_related_context",
        case["pr"] == 174 and case["repository"].endswith("/libs-backend-commizzion"),
    )
    if not required:
        return True
    pins = case["consumer_heads"]
    sources = {
        item["repository"]
        for item in run.get("related_context", [])
        if item.get("path")
        and pins.get(item.get("repository")) == item.get("sha")
        and (run["version"] == "baseline" or item.get("kind") == "consumer")
    }
    return bool(pins) and set(pins).issubset(sources)


def _ocr_matches(left: dict, right: dict) -> bool:
    first, second = left.get("ocr", {}), right.get("ocr", {})
    if first.get("expected") is False and second.get("expected") is False:
        return first.get("status") == second.get("status") == "disabled"
    return (
        first.get("expected") is True
        and second.get("expected") is True
        and first.get("status") == second.get("status") == "used"
        and all(
            first.get(field) and first.get(field) == second.get(field)
            for field in ("version", "from_sha", "plan_digest", "checkout")
        )
    )


def evaluate(cohort: dict, results: list[dict], mapping: dict, adjudication: dict) -> dict:
    cases = cohort["cases"]
    runs = _pair_runs(cases, results)
    pairs = []
    for case in cases:
        identifier = case_id(case)
        pair = tuple(runs.get((identifier, version)) for version in VERSIONS)
        if all(run is not None and run["status"] == "complete" for run in pair):
            pairs.append(pair)
    ocr_matches = all(_ocr_matches(first, second) for first, second in pairs)
    comparable = ocr_matches and all(
        first.get("input_digest")
        and first["input_digest"] == second.get("input_digest")
        and first.get("profile_digest")
        and first["profile_digest"] == second.get("profile_digest")
        for first, second in pairs
    )
    telemetry = {}
    for index, version in enumerate(VERSIONS):
        telemetry[version] = {
            field: _summary(
                [value for pair in pairs if (value := _duration(pair[index], field)) is not None]
            )
            for field in (
                "time_to_technical_check_ms",
                "total_tokens",
                "background_tokens",
                "elapsed_ms",
                "active_ms",
                "between_attempts_ms",
                "production_yield_ms",
            )
        }
    historical_ages = []
    for case in cases:
        for version in VERSIONS:
            run = runs.get((case_id(case), version), {})
            if (age := _duration(run, "historical_queue_age_seconds")) is not None:
                historical_ages.append(age)
                break
        else:
            if case.get("historical_started_at") and case.get("historical_queued_at"):
                enqueued = datetime.fromisoformat(case["historical_queued_at"])
                started = datetime.fromisoformat(case["historical_started_at"])
                if started >= enqueued:
                    historical_ages.append((started - enqueued).total_seconds())
    quality = _quality(runs, mapping, adjudication)
    scores = quality["scores"]
    complete = len(pairs) == len(cases)
    quality_ready = (
        complete
        and quality["adjudicated"] == len(cases)
        and (scores["baseline"]["tp"] + scores["baseline"]["fn"]) > 0
    )

    def reduction(field: str) -> bool | None:
        baseline, candidate = (telemetry[version][field] for version in VERSIONS)
        if (
            not complete
            or not comparable
            or any(m["samples"] != len(cases) or m["median"] is None for m in (baseline, candidate))
            or baseline["median"] <= 0
        ):
            return None
        return candidate["median"] <= baseline["median"] * 0.7

    median_reductions_percent = {}
    for field, baseline in telemetry["baseline"].items():
        candidate = telemetry["candidate"][field]
        median_reductions_percent[field] = (
            round((1 - candidate["median"] / baseline["median"]) * 100, 2)
            if comparable
            and baseline["samples"] == candidate["samples"] == len(pairs)
            and baseline["median"]
            and candidate["median"] is not None
            else None
        )

    gates = {
        "all_pairs_comparable": complete and comparable,
        "ocr_plan_matches_for_all_pairs": complete and ocr_matches,
        "technical_check_median_at_least_30_percent_faster": reduction(
            "time_to_technical_check_ms"
        ),
        "total_token_median_at_least_30_percent_lower": reduction("total_tokens"),
        "candidate_covers_every_eligible_file": complete
        and all(_coverage_matches(pair[1]) for pair in pairs),
        "required_consumer_context_collected": complete
        and all(
            _consumer_context_matches(case, runs[(case_id(case), version)])
            for case in cases
            for version in VERSIONS
        ),
        "all_confirmed_high_and_critical_found": not quality["missed_grave"]
        if quality_ready
        else None,
        "precision_and_recall_not_below_baseline": all(
            scores["candidate"][metric] >= scores["baseline"][metric]
            for metric in ("precision", "recall")
        )
        if quality_ready
        else None,
    }
    return {
        "expected_pairs": len(cases),
        "complete_pairs": len(pairs),
        "telemetry": telemetry,
        "median_reductions_percent": median_reductions_percent,
        "historical_queue_age_seconds": _summary(historical_ages),
        "quality": quality,
        "gates": gates,
        "eligible_for_rollout": all(value is True for value in gates.values()),
    }
