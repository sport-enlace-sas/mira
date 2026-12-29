"""Choose a managed account within a flow node without changing its credential pointer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator, Collection, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from itertools import chain

from mira.ai.catalog import CODEX_CATALOG_TTL, catalog_ttl
from mira.ai.inference_slots import inference_slots
from mira.ai.models import FlowNode
from mira.ai.session_usage import ROUTING_RESERVE_PERCENT
from mira.ai.store import AIStore

SESSION_MARGIN_SECONDS = 300


def review_owner() -> str:
    return os.getenv("MIRA_CLAUDE_REVIEW_OWNER", "").strip().casefold()


def assigned_review_profiles(
    store: AIStore, connection: dict, members: list[dict] | None = None
) -> set[str]:
    active = connection["active_credential"]
    bindings = set(os.getenv("MIRA_CLAUDE_REVIEW_PROFILES", "").split(","))
    if (
        connection["provider"] != "claude-cli"
        or not connection["enabled"]
        or not active
        or not review_owner()
        or bindings == {""}
        or store.credential_auth_mode(active) != "session"
    ):
        return set()
    # A renewable credential ID alone does not establish a distinct user.
    # Some native clients report only an email, with no stable workspace ID.
    # Bind to that observed member and collapse duplicate sign-ins conservatively.
    assigned = set()
    seen = set()
    if members is None:
        members = store.routing_credentials(connection["id"])
    for entry in members:
        if entry["auth_mode"] != "session":
            continue
        cred = entry["id"]
        member = store.state("account-usage:" + cred, {}).get("email")
        if not isinstance(member, str) or "@" not in member:
            continue
        member = member.strip().casefold()
        binding = hashlib.sha256(f"{cred}:{member}".encode()).hexdigest()
        if binding in bindings and member not in seen:
            assigned.add(cred)
            seen.add(member)
    return assigned


def quota_key(provider: str, model: str) -> str:
    if provider == "claude-cli" and "fable" in model.lower():
        return "claude-fable"
    return model


def account_wide_limit(detail: str) -> bool:
    detail = detail.lower()
    return any(
        marker in detail
        for marker in (
            "account-wide quota",
            "account-wide usage limit",
            "account-wide rate limit",
            "account usage limit",
            "usage limit for your account",
            "account rate limit",
            "organization-wide quota",
        )
    )


def effective_node(
    node: FlowNode, provider: str, compact_walkthrough: bool, info: dict
) -> FlowNode:
    if (
        compact_walkthrough
        and provider == "codex-cli"
        and node.model in {"gpt-6.1-sol", "gpt-6.2-sol"}
        and node.reasoning_effort in {"high", "xhigh", "max"}
        and (not info.get("reasoning_efforts") or "medium" in info["reasoning_efforts"])
    ):
        return node.model_copy(update={"reasoning_effort": "medium"})
    return node


@dataclass
class AccountRoute:
    connection: dict
    credential: dict
    reason: str
    account_key: str = ""
    remaining: float | None = None
    signal: dict = field(default_factory=dict)
    wait_for_slot: bool = True
    busy: bool = False
    busy_for_same_pr: bool = False
    login_failed: bool = False
    access_rank: int = 0
    detail: str = ""
    selected_effort: str | None = None
    adaptive: bool = False
    blocked_reason: str = ""
    native_review: bool = False
    reserved_slot: int | None = None
    reserved_ms: int = 0

    @property
    def credential_id(self) -> str:
        return self.credential.get("id", "")

    @property
    def starred(self) -> bool:
        return bool(
            self.credential_id and self.connection["active_credential"] == self.credential_id
        )

    @property
    def capacity_key(self) -> str:
        # Commercial Claude keys on one billing connection share one service slot.
        if (
            self.account_key
            and self.connection["provider"] == "claude-cli"
            and not self.native_review
        ):
            return f"commercial-connection:{self.connection['id']}"
        return self.account_key or self.credential_id

    @property
    def identities(self) -> set[str]:
        return {self.account_key, *self.credential.get("account_aliases", [])}


class AccountRouter:
    def __init__(self, store: AIStore, codex_slots: int) -> None:
        self.store = store
        self.codex_slots = codex_slots
        self.demand: dict[str, int] = {}

    def configured(self, connection: dict, pinned: str | None = None) -> AccountRoute:
        selected = pinned or connection["active_credential"]
        credential = self.store.credential_metadata(selected) if selected else {}
        route = AccountRoute(
            connection, credential, "pinned_credential" if pinned else "configured"
        )
        if (
            pinned
            and credential["connection_id"] == connection["id"]
            and connection["provider"] in {"codex-cli", "claude-cli"}
        ):
            mode = self.store.credential_auth_mode(pinned)
            if (connection["provider"], mode) in {
                ("codex-cli", "session"),
                ("claude-cli", "api_key"),
            }:
                profile = self.store.credential_capacity(pinned, "")
                route.account_key = profile["account_key"]
                route.credential["account_aliases"] = profile.get("account_aliases", [])
        return route

    def candidates(
        self,
        node: FlowNode,
        connection: dict,
        flow_connections: set[str],
        *,
        compact_walkthrough: bool = False,
        adaptive: bool = False,
        native_review: bool = False,
    ) -> list[AccountRoute]:
        primary = self.configured(connection)
        primary.adaptive = adaptive
        if (
            adaptive
            and primary.credential_id
            and self._access_status(
                self.store.state(
                    f"access:{primary.credential_id}:{node.model}:{node.reasoning_effort}", {}
                ),
                adaptive=adaptive,
                now=time.time(),
            )
            == "denied"
        ):
            primary.blocked_reason = "access"
        provider = connection["provider"]
        if provider not in {"codex-cli", "claude-cli"} or (
            provider == "claude-cli" and not connection["enabled"]
        ):
            return [primary]
        # An empty Codex connection can still name a model served by the
        # configured subscription pool. Never infer Claude's billing mode.
        mode = (
            self.store.credential_auth_mode(primary.credential_id)
            if primary.credential_id
            else ("session" if provider == "codex-cli" else "")
        )
        # Native CI workers are confined to the operator's review connection.
        # Never add a saved login to a general-purpose or metered service pool.
        native_review = bool(
            native_review
            and provider == "claude-cli"
            and mode == "session"
            and review_owner()
            and os.getenv("MIRA_CLAUDE_REVIEW_PROFILES")
        )
        if not native_review and (provider, mode) not in {
            ("codex-cli", "session"),
            ("claude-cli", "api_key"),
        }:
            return [primary]

        compatible = []
        for other in [connection] if native_review else self.store.connections():
            if not other["enabled"] or any(
                other[k] != connection[k] for k in ("provider", "base_url", "region")
            ):
                continue
            if provider == "claude-cli" and other["id"] not in flow_connections:
                continue
            compatible.append(other)
        members = self.store.routing_credentials_for([c["id"] for c in compatible])
        assigned = (
            assigned_review_profiles(self.store, connection, members.get(connection["id"], []))
            if native_review
            else set()
        )
        possible = []
        for other in compatible:
            for item in members[other["id"]]:
                if native_review and item["id"] not in assigned:
                    continue
                if item["auth_mode"] == mode:
                    possible.append(
                        AccountRoute(
                            other,
                            item,
                            "configured"
                            if item["id"] == primary.credential_id
                            else "alternate_account",
                            account_key=item["account_key"],
                            adaptive=adaptive,
                            native_review=native_review,
                        )
                    )

        now = time.time()
        observations = self.store.account_capacities(
            {r.account_key for r in possible},
            node.model,
            now=now,
            reserve_percent=ROUTING_RESERVE_PERCENT if adaptive else 0,
        )
        keys = set()
        for route in possible:
            identifier = route.credential_id
            keys.update(self._quota_keys(route, node.model))
            keys.add(f"catalog:{identifier}")
            keys.add(f"access:{identifier}:{node.model}:{node.reasoning_effort}")
            if compact_walkthrough:
                keys.add(f"access:{identifier}:{node.model}:medium")
        states = self._states(keys)
        result: list[AccountRoute] = []
        for route in possible:
            item = route.credential
            if (
                not adaptive
                and (item.get("expires_at") or float("inf")) <= now
                and not item.get("renewable")
            ):
                continue
            identifier = route.credential_id
            catalog = states.get(f"catalog:{identifier}", {})
            info = next(
                (item for item in catalog.get("models", []) if item["id"] == node.model), {}
            )
            recent = now - (catalog.get("checked_at") or 0) < catalog_ttl(catalog)
            selected = effective_node(node, provider, compact_walkthrough, info if recent else {})
            access = self._access_status(
                states.get(f"access:{identifier}:{node.model}:{selected.reasoning_effort}", {}),
                adaptive=adaptive,
                now=now,
            )
            rank = self._access_rank(selected, access, catalog, now)
            if rank is None or (adaptive and rank == 2 and route.reason != "configured"):
                continue
            route.access_rank = rank
            route.selected_effort = selected.reasoning_effort
            observation = observations[route.account_key]
            route.remaining = observation["remaining_percent"]
            route.signal = self._signal(route, node.model, states, observation)
            result.append(route)
        if not result:
            primary.reason = "account_unavailable"
        return result or [primary]

    @staticmethod
    def _access_status(observation: dict, *, adaptive: bool, now: float) -> str | None:
        status = observation.get("status")
        checked = observation.get("checked_at")
        if (
            adaptive
            and status == "denied"
            and type(checked) in (int, float)
            and now - checked >= CODEX_CATALOG_TTL
        ):
            return None
        if adaptive and status == "quota":
            return None  # A rate limit is not proof of model entitlement.
        return status

    @staticmethod
    def _access_rank(node: FlowNode, access: str | None, catalog: dict, now: float) -> int | None:
        """Prefer proven access, then discovery, then ready accounts with no evidence yet."""
        if access == "denied":
            return None
        if access in {"verified", "quota"}:
            return 0
        if catalog.get("status") == "listed" and now - (
            catalog.get("checked_at") or 0
        ) < catalog_ttl(catalog):
            for item in catalog.get("models", []):
                if item["id"] == node.model:
                    efforts = item.get("reasoning_efforts") or []
                    if (
                        node.reasoning_effort == "off"
                        or not efforts
                        or node.reasoning_effort in efforts
                    ):
                        return 1
                    return None
            # Native discovery can omit models that accept real requests.
        return 2

    @staticmethod
    def _quota_keys(route: AccountRoute, model: str) -> tuple[str, ...]:
        scope = quota_key(route.connection["provider"], model)
        legacy = f"quota:{route.credential_id}:{scope}"
        if not route.account_key:
            return (legacy, f"quota:{route.credential_id}:*") if route.adaptive else (legacy,)
        return (
            legacy,
            *(
                f"account-quota:{identity}:{window}"
                for identity in sorted(route.identities)
                for window in (scope, "*")
            ),
            f"account-quota:{route.capacity_key}:*",
        )

    def record_quota(
        self, route: AccountRoute, model: str, signal: dict, *, account_wide: bool
    ) -> None:
        scope = quota_key(route.connection["provider"], model)
        keys = {f"quota:{route.credential_id}:{scope}"}
        if account_wide and route.adaptive and not route.account_key:
            keys.add(f"quota:{route.credential_id}:*")
        if route.account_key:
            for identity in route.identities:
                keys.add(f"account-quota:{identity}:{'*' if account_wide else scope}")
            if account_wide:
                keys.add(f"account-quota:{route.capacity_key}:*")
        self.store.record_quota(keys, signal)

    def _states(self, keys: Collection[str]) -> dict:
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        return {
            key: json.loads(data)
            for key, data in self.store.rows(
                f"SELECT id,data FROM ai_state WHERE id IN ({placeholders})", tuple(keys)
            )
        }

    def _signal(self, route: AccountRoute, model: str, states: dict, observed: dict) -> dict:
        signals = [states.get(key, {}) for key in self._quota_keys(route, model)]
        if until := observed.get("blocked_until"):
            signals.append(
                {
                    "until": until,
                    "reset_at": observed.get("resets_at"),
                    "cause": "quota_reserve"
                    if route.adaptive and observed.get("remaining_percent")
                    else "quota",
                }
            )
        return max(signals, key=lambda signal: signal.get("until") or 0, default={})

    def cooldown(self, route: AccountRoute, model: str) -> dict:
        keys = self._quota_keys(route, model)
        observed = (
            self.store.credential_capacity(
                route.credential_id,
                model,
                reserve_percent=ROUTING_RESERVE_PERCENT if route.adaptive else 0,
            )
            if route.account_key or (route.adaptive and route.credential_id)
            else {}
        )
        return self._signal(route, model, self._states(keys), observed)

    @staticmethod
    def session_expiring(credential: dict, node: FlowNode, now: float) -> bool:
        expiry = credential.get("expires_at")
        return (
            type(expiry) in (int, float) and expiry <= now + node.timeout + SESSION_MARGIN_SECONDS
        )

    def unavailable(self, route: AccountRoute, node: FlowNode) -> str | None:
        current = self.store.credential_metadata(route.credential_id)
        selected = self.store.connection(route.connection["id"])
        anchor = (
            selected
            if selected["id"] == node.connection_id
            else self.store.connection(node.connection_id)
        )
        if not selected["enabled"] or (
            anchor["provider"] == "claude-cli" and not anchor["enabled"]
        ):
            return "connection_disabled"
        if route.reason != "pinned_credential":
            if current["status"] != "ready" or current.get("paused"):
                return "auth"
            anchor_mode = (
                self.store.credential_auth_mode(anchor["active_credential"])
                if anchor["active_credential"]
                else ("session" if anchor["provider"] == "codex-cli" else "")
            )
            if route.native_review and route.credential_id not in assigned_review_profiles(
                self.store, selected
            ):
                return "credential_changed"
            if route.account_key and anchor_mode != route.credential["auth_mode"]:
                return "credential_changed"
            if (
                route.adaptive
                and not route.account_key
                and selected["active_credential"] != route.credential_id
            ):
                return "credential_changed"
            if route.adaptive and self.session_expiring(current, node, time.time()):
                return "session_expiring" if current.get("renewable") else "auth"
            if route.adaptive:
                now = time.time()
                access = self._access_status(
                    self.store.state(
                        f"access:{route.credential_id}:{node.model}:{node.reasoning_effort}", {}
                    ),
                    adaptive=True,
                    now=now,
                )
                catalog = self.store.state(f"catalog:{route.credential_id}", {})
                rank = self._access_rank(node, access, catalog, now)
                if rank is None or (rank == 2 and route.reason == "alternate_account"):
                    return "access"
        if self.cooldown(route, node.model).get("until", 0) > time.time():
            return "quota"
        return None

    def slots(self, route: AccountRoute) -> int:
        return self.codex_slots if route.connection["provider"] == "codex-cli" else 1

    @contextmanager
    def track_demand(self, capacity_key: str) -> Iterator[None]:
        """Count the reservation only until it releases or yields to a current PR."""
        self.demand[capacity_key] = self.demand.get(capacity_key, 0) + 1
        try:
            yield
        finally:
            self.demand[capacity_key] -= 1
            if not self.demand[capacity_key]:
                del self.demand[capacity_key]

    @asynccontextmanager
    async def inference_slot(
        self, route: AccountRoute, preferred_slot: int | None
    ) -> AsyncIterator[int | None]:
        if not route.account_key:
            yield preferred_slot
            return
        slots = sorted(range(self.slots(route)), key=lambda slot: slot != (preferred_slot or 1) - 1)
        while True:
            keys = sorted(route.identities | {route.capacity_key})
            choices = [tuple(f"account-inference:{key}:{slot}" for key in keys) for slot in slots]
            if route.connection["provider"] == "codex-cli":
                from mira.core.review_limits import dynamic_scaling

                if dynamic_scaling():
                    # A second account or a rolling replica cannot multiply the deployment ceiling.
                    choices = [
                        (*choice, f"codex-pool:{slot}")
                        for slot, choice in zip(slots, choices, strict=True)
                    ]
            async with inference_slots(self.store, choices, wait=route.wait_for_slot) as index:
                current = await asyncio.to_thread(
                    self.store.credential_capacity, route.credential_id, ""
                )
                route.account_key = current["account_key"]
                route.credential["account_aliases"] = current.get(
                    "account_aliases", route.credential.get("account_aliases", [])
                )
                if route.identities.issubset(keys):
                    yield slots[index] + 1
                    return
            # A native profile linked two previous identities during the wait.
            # Release and acquire all aliases before starting the turn.

    async def routes(
        self,
        order: list,
        *,
        pinned: str | None,
        managed: bool,
        flow_connections: set[str],
        compact_walkthrough: bool,
        adaptive: bool = False,
        prefer_starred_for_pr: bool = False,
        native_review: bool = False,
    ) -> AsyncGenerator[tuple[int, int, FlowNode, AccountRoute], None]:
        deferred: dict[int, set[str]] = {}
        owned_by_pr: dict[int, set[str]] = {}
        tried_starred_accounts: dict[int, set[str]] = {}
        if prefer_starred_for_pr:
            # Account preference is local to a model. A preferred account on
            # the next flow node must not bypass this model's available logins.
            available = (
                (index, node, phase)
                for index, node in order
                for phase in ("starred", "same_pr", "alternate")
            )
        else:
            available = ((index, node, "try") for index, node in order)
        # Busy accounts may be tried again if none of the immediate routes worked.
        waiting = ((index, node, "wait") for index, node in order) if adaptive else ()

        for position, (index, node, phase) in enumerate(chain(available, waiting)):
            wait = phase in {"same_pr", "wait"}
            waiting_ids = (owned_by_pr if phase == "same_pr" else deferred).get(index, set())
            if wait and not waiting_ids:
                continue
            connection = self.store.connection(node.connection_id)
            if pinned or not managed:
                route = self.configured(connection, pinned)
                if route.account_key and managed:
                    route.signal = self.cooldown(route, node.model)
                yield position, index, node, route
                continue
            candidates = await asyncio.to_thread(
                self.candidates,
                node,
                connection,
                flow_connections,
                compact_walkthrough=compact_walkthrough,
                adaptive=adaptive,
                native_review=native_review,
            )
            primary = next((r for r in candidates if r.reason == "configured"), None)
            if phase == "starred":
                candidates = [
                    r for r in candidates if r.starred or r.reason == "account_unavailable"
                ]
            elif phase == "alternate":
                tried = tried_starred_accounts.get(index, set())
                candidates = [
                    r
                    for r in candidates
                    if not r.starred
                    and r.reason != "account_unavailable"
                    and not tried.intersection(r.identities)
                ]
            elif wait:
                candidates = [r for r in candidates if r.credential_id in waiting_ids]
                if phase == "same_pr":
                    candidates = [r for r in candidates if r.starred]
                    deferred.get(index, set()).difference_update(
                        r.credential_id for r in candidates
                    )
            if not candidates:
                continue
            now = time.time()
            candidates.sort(
                key=lambda r: (
                    r.signal.get("until", 0) > now,
                    adaptive and self.session_expiring(r.credential, node, now),
                    self.demand.get(r.capacity_key, 0) >= self.slots(r),
                    r.access_rank,
                    adaptive and r.remaining is None,
                    adaptive and r.reason != "configured",
                    self.demand.get(r.capacity_key, 0) / self.slots(r),
                    -(r.remaining if r.remaining is not None else 0),
                    r.reason != "configured",
                )
            )
            accounts = {}
            for route in candidates:
                accounts.setdefault(route.account_key, []).append(route)
            options = [logins.pop(0) for logins in accounts.values()]
            count = len(options)
            for number, route in enumerate(options):
                pooled = bool(route.account_key)
                route.wait_for_slot = (
                    wait if adaptive else not pooled or count == 1 or number >= count
                )
                if phase == "same_pr":
                    route.detail = "waiting_for_preferred_session_for_pr"
                elif phase == "starred" and route.starred:
                    route.detail = "preferred_account"
                elif not pooled:
                    pass
                elif route.reason == "configured":
                    route.detail = "preferred_account"
                elif number:
                    route.detail = "previous_account_unavailable"
                elif primary is None:
                    route.detail = "preferred_account_unavailable"
                elif primary.signal.get("until", 0) > now:
                    route.detail = (
                        "preferred_account_quota_reserve"
                        if primary.signal.get("cause") == "quota_reserve"
                        else "preferred_account_quota"
                    )
                elif adaptive and self.session_expiring(primary.credential, node, now):
                    route.detail = "preferred_account_expiring"
                elif self.demand.get(primary.capacity_key, 0) >= self.slots(primary):
                    route.detail = "preferred_account_busy"
                elif route.access_rank < primary.access_rank:
                    route.detail = "model_access"
                else:
                    route.detail = "available_capacity"
                yield position, index, node, route
                if phase in {"starred", "same_pr"} and pooled and not route.login_failed:
                    tried_starred_accounts.setdefault(index, set()).update(route.identities)
                if route.busy:
                    route.busy = False
                    if not adaptive and pooled:
                        options.append(route)
                    elif adaptive and not wait:
                        deferred.setdefault(index, set()).add(route.credential_id)
                        if (
                            phase == "starred"
                            and route.busy_for_same_pr
                            and not route.native_review
                        ):
                            owned_by_pr.setdefault(index, set()).add(route.credential_id)
                elif route.login_failed and accounts.get(route.account_key):
                    # Authentication belongs to the login. Quota and model
                    # failures belong to its account and must not be replayed.
                    options.insert(number + 1, accounts[route.account_key].pop(0))
