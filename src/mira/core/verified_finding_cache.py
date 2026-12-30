"""Reuse only a complete independent inference, never a previous review or its actions."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, replace

from mira.core.citation_recovery import grade_receipt, restore_citations
from mira.core.evidence_sources import valid_pin
from mira.core.passes import _critique_request
from mira.llm.utils import OUTPUT_LANGUAGE


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class VerifiedFindingCache:
    """One candidate, one page. All current source and policy checks still run."""

    def __init__(self, model, pr, scope, tree, behavior, shown, policy):
        self.model = model
        self.store = model.runtime.store
        self.pr = pr
        self.scope = scope
        self.tree = tree
        self.behavior = behavior
        self.shown = shown
        self.policy = policy
        self.status = self.key = self.origin = self.receipt = None
        self.pair = model.shared.get("verification_batch")
        self.accounts = set()

    def _account_scope(self, flow):
        # AccountRouter can use compatible Codex subscriptions outside the named
        # flow. Hash account identities, never provider tokens or remaining quota.
        connections = {c["id"]: c for c in self.store.connections()}
        accounts = {n["connection_id"]: connections[n["connection_id"]] for n in flow["nodes"]}
        if any(not c.get("provider") for c in accounts.values()):
            return None
        if any(c["provider"] == "codex-cli" for c in accounts.values()):
            accounts.update(
                {
                    k: c
                    for k, c in connections.items()
                    if c["provider"] == "codex-cli" and c.get("enabled")
                }
            )
        pools = self.store.routing_credentials_for(accounts)
        members = {
            k: [
                [m["id"], m["account_key"], m["auth_mode"], m.get("account_aliases")]
                for m in pools[k]
            ]
            for k in accounts
        }
        if not any(members.values()):
            return None
        self.accounts = {(k, m["id"]) for k in accounts for m in pools[k]}
        return accounts, members

    def _key(self, finding, refs, directions):
        shared = self.model.shared
        flow = self.model.snapshot.get(self.model.scenario)
        if (
            not flow
            or not flow.get("nodes")
            or not shared.get("verification_installation_id")
            or not shared.get("verification_policy")
            or not shared.get("review_strategy")
            or shared.get("force_full_review") is not False
            or shared.get("verification_conflict") is not False
            or not valid_pin(self.pr.owner, self.pr.repo, self.pr.base_sha)
            or not self.scope.get("evidence_policy")
            or self.behavior.incomplete
            or self.behavior.windows_seen > len(self.behavior.windows)
            or not self.behavior.units
            or self.behavior.artifacts
        ):
            return None
        tree = self.tree
        paths = set(self.behavior.paths(tree.repository))
        units = []
        for unit in self.behavior.ordered():
            if unit.repository != tree.repository or unit.sha != tree.sha:
                return None
            receipt = unit.receipt(self.shown[unit.repository, unit.sha, unit.path])
            if not receipt["complete"] or receipt.get("redacted"):
                return None
            paths.add(unit.path)
            units.append({**receipt, "sha": ""})
        normalized = []
        for ref in refs:
            if (
                ref.repository != tree.repository
                or ref.sha != tree.sha
                or "[redacted]" in ref.excerpt
            ):
                return None
            paths.add(ref.path)
            normalized.append(replace(ref, sha="HEAD"))
        if not normalized or not paths <= tree.blobs.keys():
            return None
        # Normalize only the structural HEAD field, never text inside a source or claim.
        request = _critique_request(
            [finding],
            strict=True,
            supporting_evidence=directions,
            audit_verdicts=True,
            sources_by_finding=[normalized],
        )
        accounts = self._account_scope(flow)
        if not accounts:
            return None
        return "verified-finding-v2:" + _digest(
            [
                self.policy,
                self.scope,
                asdict(replace(self.pr, head_sha="")),
                asdict(finding),
                shared["verification_installation_id"],
                shared["verification_policy"],
                shared["review_strategy"],
                shared.get("live_trial"),
                self.model.scenario,
                flow,
                self.model.config.model_dump(mode="json"),
                accounts,
                OUTPUT_LANGUAGE,
                {p: tree.blobs[p][0].hex() for p in paths},
                [self.behavior.gap, self.behavior.presence_claim, self.behavior.fields],
                units,
                [asdict(ref) for ref in normalized],
                request,
            ]
        )

    def lookup(self, finding, refs, directions):
        """A cache outage or malformed entry must fall back to fresh inference."""
        try:
            self.key = self._key(finding, refs, directions)
            if not self.key:
                return None
            entry = self.store.get_review_checkpoint(self.key)
        except Exception:
            self.status = "unavailable"
            return None
        self.status = "miss"
        if entry is None:
            return None
        self.status = "invalid"
        try:
            origin, grade = entry["head_sha"], entry["grade"]
            if (
                not valid_pin(self.pr.owner, self.pr.repo, origin)
                or entry["digest"] != _digest([self.key, origin, grade])
                or not grade["positions"]
            ):
                return None
            restored = restore_citations(grade, refs)
        except (IndexError, KeyError, TypeError, ValueError):
            return None
        self.status = "hit"
        self.origin = origin
        return restored

    def remember(self, grade, refs):
        if self.status != "miss" or self.model.shared.get("fallback"):
            return
        # A joint prompt included the peer's claim and evidence. Its answer
        # cannot establish an independent decision for either candidate.
        if self.pair and self.pair.receipt(self.model.shared["verification_candidate_key"]):
            return
        # Adaptive routing can reduce the requested effort or pick another
        # credential. A run outside the captured account scope cannot seed it.
        trace = self.model.shared.get("audit_trace")
        steps = [
            step
            for run in getattr(trace, "runs", {}).values()
            for step in run.get("steps", ())
            if step.get("result") == "success"
        ]
        if len(steps) != 1:
            return
        step = steps[0]
        if (
            (step.get("connection_id"), step.get("credential_id")) not in self.accounts
            or not any(
                node["connection_id"] == step.get("configured_connection_id")
                and node.get("model") == step.get("model")
                and node.get("reasoning_effort", "off") == step.get("configured_effort")
                for node in self.model.snapshot[self.model.scenario]["nodes"]
            )
            or not step.get("configured_effort")
            or step["configured_effort"] != step.get("reasoning_effort")
            or self.tree.sha[:7] in grade["reason"].lower()
        ):
            return
        self.receipt = grade_receipt(grade, refs)

    async def finish(self, result):
        if not self.status:
            return
        result["verification_cache"] = self.status
        if (
            result["disposition"] not in {"confirmed", "rejected"}
            or result["lookup_status"] != "searched"
            or not result["sources"]
            or not result["behavior_context"]["complete"]
            or result.get("dependency_evidence")
        ):
            return
        if self.origin:
            result["reused_from_sha"] = self.origin
        elif self.receipt:
            entry = {
                "head_sha": self.tree.sha,
                "grade": self.receipt,
                "digest": _digest([self.key, self.tree.sha, self.receipt]),
            }
            try:
                await asyncio.to_thread(self.store.save_review_checkpoint, self.key, entry)
            except Exception:
                result["verification_cache"] = "unavailable"
