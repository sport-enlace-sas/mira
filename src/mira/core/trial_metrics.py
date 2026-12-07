"""Attribute reviews, assessment costs and feedback to immutable pilot versions."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from statistics import mean


def assessment_rows(db, start: float) -> list[dict]:
    if db._backend == "sqlite":
        from mira.index.store import list_learned_rules_org_wide_sqlite

        return [
            row
            for row in list_learned_rules_org_wide_sqlite(limit=None)
            if row["platform"] == "github"
            and row["source_signal"] == "thread_assessment"
            and row["created_at"] >= start
        ]
    if not db._rows("SELECT to_regclass('learned_rules')")[0][0]:
        return []
    return [
        {
            "owner": owner,
            "repo": repo,
            "id": rule,
            "status": status,
            "created_at": created,
            "evidence": json.loads(data),
            "decided_by": actor,
        }
        for owner, repo, rule, status, created, data, actor in db._rows(
            "SELECT owner,repo,id,status,created_at,evidence,decided_by FROM learned_rules "
            "WHERE source_signal='thread_assessment' AND created_at>=?",
            (start,),
        )
    ]


def attribute_feedback(versions: list[dict], rows: list[dict]) -> int:
    """One vote per original finding, never count a new reply as a new hit."""
    targets = defaultdict(list)
    votes = {}
    ambiguous = set()
    for version in versions:
        key = (version["repository"].casefold(), version["pr"], version["head"])
        targets[key].append(version)
        version["feedback"] = []
        version["feedback_tokens_observed"] = 0
        version["feedback_missing_usage"] = 0
    billed: set[tuple] = set()
    for row in rows:
        evidence = row["evidence"]
        key = (f"{row['owner']}/{row['repo']}".casefold(), evidence.get("pr"), evidence.get("sha"))
        root = evidence.get("finding_comment_id")
        verdict = evidence.get("verdict")
        if (
            key not in targets
            or not root
            or verdict not in {"correct", "incorrect", "inconclusive"}
        ):
            continue
        if len(targets[key]) != 1:
            ambiguous.add((key, root))
            continue  # Same head against different bases cannot be attributed safely.
        version = targets[key][0]
        if row["created_at"] < version["received_at"]:
            continue
        usage = evidence.get("usage") or {}
        batch_id = evidence.get("batch_run_id")
        if batch_id and (key, batch_id) in billed:
            pass  # All verdicts remain independent, but a shared run is billed once.
        elif usage.get("prompt_tokens") is not None and usage.get("completion_tokens") is not None:
            if batch_id:
                billed.add((key, batch_id))
            version["feedback_tokens_observed"] += (
                usage["prompt_tokens"] + usage["completion_tokens"]
            )
        elif evidence.get("model_attempts"):
            version["feedback_missing_usage"] += 1
        approved = row["status"] == "approved" and bool(row.get("decided_by"))
        rank = (
            approved,
            row["status"] != "rejected",
            verdict != "inconclusive",
            evidence.get("reply_comment_id") or 0,
            row["id"],
        )
        entry = (key, root)
        if entry not in votes or rank > votes[entry][0]:
            votes[entry] = (
                rank,
                version,
                {
                    "finding": root,
                    "pr": version["pr"],
                    "repository": version["repository"],
                    "assessment": row["id"],
                    "verdict": verdict,
                    "decision": row["status"],
                    "approved": approved,
                    "fixed": evidence.get("fix_status") == "fixed",
                },
            )
    for _, version, vote in votes.values():
        version["feedback"].append(vote)
    return len(ambiguous)


def quality(sample: list[dict]) -> dict:
    votes = [vote for v in sample for vote in v["feedback"]]

    def score(rows: list[dict]) -> dict:
        counts = Counter(item["verdict"] for item in rows)
        decided = counts["correct"] + counts["incorrect"]
        by_pr = defaultdict(list)
        for item in rows:
            if item["verdict"] != "inconclusive":
                by_pr[(item["repository"].casefold(), item["pr"])].append(
                    item["verdict"] == "correct"
                )
        return {
            "prs": len(by_pr),
            "precision_per_pr": mean(mean(values) for values in by_pr.values()) if by_pr else None,
            "correct": counts["correct"],
            "incorrect": counts["incorrect"],
            "inconclusive": counts["inconclusive"],
            "decided": decided,
            "precision": counts["correct"] / decided if decided else None,
            "fixed": sum(v["fixed"] for v in rows if v["verdict"] == "correct"),
        }

    return {
        "threads": len(votes),
        "pending": sum(v["decision"] == "pending" for v in votes),
        "rejected_assessments": sum(v["decision"] == "rejected" for v in votes),
        "provisional": score([v for v in votes if v["decision"] != "rejected"]),
        "approved": score([v for v in votes if v["approved"]]),
    }
