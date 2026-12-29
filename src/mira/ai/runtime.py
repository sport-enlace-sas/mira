"""Immutable scenario snapshots and the single retry/fallback authority."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from jsonschema import validate
from jsonschema.exceptions import ValidationError as SchemaValidationError

from mira.ai.account_routing import (
    AccountRoute,
    AccountRouter,
    account_wide_limit,
    effective_node,
    review_owner,
)
from mira.ai.account_routing import (
    quota_key as quota_key,
)
from mira.ai.adaptive_capacity import Capacity
from mira.ai.audit import AuditWriter
from mira.ai.catalog import catalog_ttl
from mira.ai.credentials import CredentialBroker
from mira.ai.inference_slots import AccountBusy
from mira.ai.live_routes import live_routes
from mira.ai.models import SCENARIOS, FlowInput, FlowNode
from mira.ai.review_turns import ReviewTurns
from mira.ai.store import AIStore, ConflictError, CredentialNotFound, new_id
from mira.config import LLMConfig, load_config
from mira.core.batch_checkpoints import mark_inference_started, waiting_batch
from mira.core.review_limits import dynamic_scaling, latest_only, verify_fast
from mira.exceptions import CoverageStage, LLMError, ReviewBatchHandoff, ReviewSnapshotChanged
from mira.llm.utils import OUTPUT_LANGUAGE

_runtime: AIRuntime | None = None


class FlowExhaustedError(LLMError):
    def __init__(self, run: dict) -> None:
        self.run_id = run["id"]
        self.causes = [
            {"node_id": s["node_id"], "cause": s["cause"], "action": s["action"]}
            for s in run["steps"]
        ]
        super().__init__("ai_flow_exhausted", run_id=self.run_id)


class _SessionTimeoutError(TimeoutError):
    """The node exhausted its budget while acquiring its exclusive session."""


class _RequeueTurn(Exception):
    """Priority changed while queued. Release every reservation before retrying."""


async def _revalidate_turn(
    historical: Callable[[], bool] | None, archived: bool | None = None
) -> bool:
    if historical is None:
        return False
    latest = bool(await asyncio.to_thread(historical))
    if latest and latest_only():
        raise ReviewSnapshotChanged("This revision no longer owns the review")
    batch = waiting_batch()
    if (archived is not None and archived != latest) or (
        latest and batch and await asyncio.to_thread(batch.turn_should_yield)
    ):
        raise _RequeueTurn
    return latest


class _RouteUnavailable(Exception):
    """The selected account became ineligible while its request was queued."""

    def __init__(self, cause: str, signal: dict | None = None) -> None:
        super().__init__(cause)
        self.signal = signal or {}


def configure(store: AIStore) -> AIRuntime:
    global _runtime
    if _runtime is None or _runtime.store.db is not store.db:
        policy = load_config().review
        _runtime = AIRuntime(
            store,
            codex_parallel_requests=policy.codex_parallel_requests,
            queue_workers=policy.queue_workers,
        )
    return _runtime


def current() -> AIRuntime | None:
    return _runtime


def for_scenario(provider: Any, scenario: str) -> Any:
    return provider.for_scenario(scenario) if isinstance(provider, FlowProvider) else provider


def batch_limit(provider: Any, configured: int) -> int:
    """Limit prepared batches to the strategy's usable inference capacity."""
    if isinstance(provider, FlowProvider) and provider.shared.get("job_id"):
        if provider.shared.get("review_strategy") == "v4":
            return min(configured, provider.batch_slots)
        return min(configured, provider.batch_capacity)
    return configured


def classify(error: Exception) -> tuple[str, str]:
    """Return only fixed codes/actions; upstream text can contain tokens."""
    if isinstance(error, _SessionTimeoutError):
        return "session_timeout", "Check the session wait time or choose another connection"
    if isinstance(error, TimeoutError):
        return "timeout", "Check the timeout and provider status"
    if isinstance(error, (json.JSONDecodeError, SchemaValidationError)) or str(error).startswith(
        "invalid_response"
    ):
        return "invalid", "Choose a model that supports the required response format"
    chain: list[str] = []
    seen: set[int] = set()
    cursor: BaseException | None = error
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        if getattr(cursor, "status", 0) == 403 or getattr(cursor, "code", "") in {
            "bedrock_access_denied",
            "bedrock_model_not_found",
        }:
            return "access", "Choose a model this account can access"
        if getattr(cursor, "code", "") in {
            "codex_malformed_json",
            "codex_non_object_json",
            "codex_no_json_object",
            "codex_empty_response",
            "no_tool_call",
        }:
            return "invalid", "Choose a model that supports the required response format"
        chain.extend(
            (str(cursor).lower(), str(getattr(cursor, "code", "")), type(cursor).__name__.lower())
        )
        cursor = cursor.__cause__ or cursor.__context__
    text = " ".join(chain)
    if any(
        word in text
        for word in (
            "model_not_found",
            "model_not_supported",
            "model is not supported",
            "model is not available for",
            "model is not available to",
        )
    ):
        return "access", "Choose a model this account can access"
    if any(word in text for word in ("almacén", "recuperación", "vault")):
        return "vault", "Restore the vault key and backup"
    if any(
        code in text
        for code in (
            "expiredtoken",
            "invalidclienttokenid",
            "token is expired",
            "signaturedoesnotmatch",
        )
    ):
        return "auth", "Reconnect the account or rotate the credential"
    if any(x in text for x in ("auth", "401", "403", "token_expired", "credential", "no_api_key")):
        return "auth", "Reconnect the account or rotate the credential"
    if any(
        x in text
        for x in (
            "quota",
            "429",
            "usage_limit",
            "rate limit",
            "hit your",
            "reached your",
            "throttl",
        )
    ):
        return "quota", "Wait for the quota to reset or choose another model"
    if "timeout" in text or "timed out" in text:
        return "timeout", "Check the timeout and provider status"
    if any(x in text for x in ("json", "schema", "invalid_response", "validationerror")):
        return "invalid", "Choose a model that supports the required response format"
    return "provider", "Check the provider and configuration"


@dataclass
class _WorkerSession:
    capacity: int
    owners: list[int] = field(default_factory=list)
    attempts: int = 0
    slots: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.slots = asyncio.Semaphore(self.capacity)

    @asynccontextmanager
    async def claim(self, worker: int) -> AsyncIterator[None]:
        async with self.slots:
            self.owners.append(worker)
            try:
                yield
            finally:
                self.owners.remove(worker)


def record_acquisition(run: dict, step: dict, acquired_at: float) -> None:
    """Charge route selection, failed probes and requeues once to the acquired step."""
    step["session_acquired_at"] = acquired_at
    elapsed = round((acquired_at - run["created_at"]) * 1000)
    accounted = sum(
        prior.get("session_wait_ms", 0) + prior.get("inference_ms", 0)
        for prior in run["steps"]
        if prior is not step and prior.get("result") != "skipped"
    )
    credential = step.get("credential_wait_ms", 0)
    current = step.get("turn_wait_ms", 0)
    step["turn_wait_ms"] = max(
        current, elapsed - accounted - step.get("inference_ms", 0) - credential
    )
    step["session_wait_ms"] = step["turn_wait_ms"] + credential


class AIRuntime:
    def __init__(
        self, store: AIStore, *, codex_parallel_requests: int = 1, queue_workers: int = 1
    ) -> None:
        self.store = store
        self.owner_id = new_id()
        self.scaling = dynamic_scaling() and max(queue_workers, codex_parallel_requests) > 4
        self.capacity = Capacity(queue_workers, codex_parallel_requests)
        self.codex_parallel_requests = self.capacity.slots
        self.account_router = AccountRouter(store, self.codex_parallel_requests)
        self.broker = CredentialBroker(store)
        self.audit_writer = AuditWriter(store)
        self._worker_sessions: dict[str, _WorkerSession] = {}
        self._review_turns: dict[str, ReviewTurns] = {}

    def apply_capacity(self) -> None:
        limit = self.capacity.slots
        self.codex_parallel_requests = self.account_router.codex_slots = limit
        for turns in self._review_turns.values():
            # Only native Codex credentials have numbered concurrent slots.
            if turns.capacity > 1 and turns.capacity != limit:
                turns.resize(limit)
        for session in self._worker_sessions.values():
            if 1 < session.capacity < limit:
                for _ in range(limit - session.capacity):
                    session.slots.release()
                session.capacity = limit

    def inference_capacity(self, connection: dict) -> int:
        return self.codex_parallel_requests if connection["provider"] == "codex-cli" else 1

    def managed(self) -> bool:
        latched = (self.store.root / "managed").exists()
        mode = self.store.state("mode", "legacy")  # Fail closed on DB errors.
        if latched and mode != "managed":
            raise ValueError("MIRA uses database-managed mode. Restore its configuration")
        return mode == "managed" or latched

    def snapshot(self) -> dict[str, dict]:
        return {
            scenario: self.store.flow(flow_id)
            for scenario, flow_id in self.store.assignments().items()
        }

    def provider(self, config: LLMConfig) -> FlowProvider:
        return FlowProvider(self, config, config.ai_scenario, self.snapshot())

    def review_capacity(self) -> int:
        """Count distinct available accounts in the assigned review flow."""
        return len(self._scenario_capacities("review"))

    def available_coverage_stages(self) -> CoverageStage:
        stages = CoverageStage(0)
        for stage in CoverageStage:
            if self._scenario_capacities(stage.name.lower(), free_only=True):
                stages |= stage
        return stages

    def finding_verification_capacity(self) -> int:
        # Account capacities are deduplicated across both flows. Claude API
        # routes may only select accounts explicitly present in their own flow.
        accounts = self._scenario_capacities("self_critique")
        accounts.update(self._scenario_capacities("fix_verification"))
        return sum(accounts.values())

    def _scenario_capacities(self, scenario: str, *, free_only: bool = False) -> dict[str, int]:
        flow_id = self.store.assignments().get(scenario)
        if not flow_id:
            return {}
        flow = self.store.flow(flow_id)
        return self.account_capacities(
            [FlowNode.model_validate(n) for n in flow["nodes"]],
            free_only=free_only,
            adaptive=flow.get("routing") == "adaptive",
            native_review=True,
        )

    def account_capacities(
        self,
        nodes: list[FlowNode],
        *,
        free_only: bool = False,
        flow_connections: set[str] | None = None,
        adaptive: bool = False,
        native_review: bool = False,
    ) -> dict[str, int]:
        connections = flow_connections or {node.connection_id for node in nodes}
        capacities = {}
        for node in nodes:
            connection = self.store.connection(node.connection_id)
            for route in self.account_router.candidates(
                node, connection, connections, adaptive=adaptive, native_review=native_review
            ):
                if (
                    route.connection["enabled"]
                    and route.credential.get("status") == "ready"
                    and not route.credential.get("paused")
                    and not route.blocked_reason
                    and (
                        not adaptive
                        or not self.account_router.session_expiring(
                            route.credential, node, time.time()
                        )
                    )
                    and route.reason != "account_unavailable"
                    and (
                        route.signal
                        if route.account_key
                        else self.account_router.cooldown(route, node.model)
                    ).get("until", 0)
                    <= time.time()
                    and (
                        not free_only
                        or (
                            self.account_router.demand.get(route.capacity_key, 0)
                            < self.inference_capacity(route.connection)
                            if route.account_key
                            else self.worker_connection_free(route.connection["id"])
                        )
                    )
                ):
                    capacities[route.capacity_key] = self.inference_capacity(route.connection)
        return capacities

    def worker_connection_busy(self, connection_id: str, worker: int) -> bool:
        session = self._worker_sessions.get(connection_id)
        return (
            session is not None
            and session.attempts >= session.capacity
            and worker not in session.owners
        )

    def worker_connection_free(self, connection_id: str) -> bool:
        # Include any queued attempts during handoff, before the next owner wakes.
        session = self._worker_sessions.get(connection_id)
        return session is None or session.attempts < session.capacity

    @contextmanager
    def _track_worker_connection(
        self, connection_id: str, capacity: int
    ) -> Iterator[_WorkerSession]:
        session = self._worker_sessions.get(connection_id)
        if session is None:
            session = self._worker_sessions[connection_id] = _WorkerSession(capacity)
        session.attempts += 1
        try:
            yield session
        finally:
            session.attempts -= 1
            if not session.attempts:
                del self._worker_sessions[connection_id]

    @asynccontextmanager
    async def worker_connection(
        self, connection_id: str, worker: int | None
    ) -> AsyncIterator[None]:
        if worker is None:
            yield
            return
        session = self._worker_sessions.get(connection_id)
        capacity = (
            session.capacity
            if session is not None
            else self.inference_capacity(self.store.connection(connection_id))
        )
        with self._track_worker_connection(connection_id, capacity) as session:
            async with session.claim(worker):
                yield

    def activate(self, actor: int) -> None:
        snapshot = self.snapshot()
        if set(snapshot) != set(SCENARIOS):
            raise ValueError("Assign a flow to each scenario")
        for flow in snapshot.values():
            available = False
            nodes = [FlowNode.model_validate(raw) for raw in flow["nodes"]]
            adaptive = flow.get("routing") == "adaptive"
            connections = {node.connection_id for node in nodes}
            for node in nodes:
                connection = self.store.connection(node.connection_id)
                if not connection["enabled"] or not connection["active_credential"]:
                    raise ValueError("Some connections have no active credential")
                statuses = {
                    self.store.state(
                        f"access:{r.credential_id}:{node.model}:{node.reasoning_effort}", {}
                    ).get("status")
                    for r in self.account_router.candidates(
                        node, connection, connections, adaptive=adaptive
                    )
                    if r.credential.get("status") == "ready"
                    and not r.credential.get("paused")
                    and r.reason != "account_unavailable"
                }
                if not statuses.intersection({"verified", "quota"}):
                    raise ValueError(
                        "Verify all models and reasoning effort levels before activation"
                    )
                available |= "verified" in statuses
            if not available:
                raise ValueError("Each flow needs at least one model with verified access")
            if adaptive and not self.account_capacities(nodes, adaptive=True):
                raise ValueError("Each adaptive flow needs an eligible session before activation")
        self.store._private_dir()
        path = self.store.root / "managed"
        with path.open("w") as handle:
            handle.write("managed\n")
            handle.flush()
            os.fsync(handle.fileno())
        path.chmod(0o600)
        self.store.set_state("mode", "managed")
        self.store.audit(actor, "runtime.activated", "managed")


class FlowProvider:
    supports_json_mode = True
    supports_tool_calling = False

    def __init__(
        self,
        runtime: AIRuntime,
        config: LLMConfig,
        scenario: str,
        snapshot: dict[str, dict],
        shared: dict | None = None,
    ) -> None:
        self.runtime, self.scenario, self.snapshot = runtime, scenario, snapshot
        nodes = self._nodes(snapshot[scenario]) if scenario in snapshot else []
        node_connections = [runtime.store.connection(node.connection_id) for node in nodes]
        api_only = bool(node_connections) and all(
            c["provider"] not in {"claude-cli", "codex-cli"} for c in node_connections
        )
        self.supports_tool_calling = api_only
        self.supports_temperature = api_only
        self.supports_max_tokens = api_only
        self.config = config.model_copy(update={"ai_managed": True, "ai_scenario": scenario})
        if nodes:
            first = nodes[0]
            self.config = self.config.model_copy(
                update={"model": first.model, "max_context_tokens": first.context_window}
            )
        self.shared: dict[str, Any] = (
            shared
            if shared is not None
            else {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "models": [],
                "providers": [],
                "fallback": False,
                "job_id": "",
            }
        )
        self.last_provider = "primary"

    def _native_review(self) -> bool:
        # Only deployment-owned review jobs can reserve a second native CLI.
        # Interactive prompts, diagnostics and other owners keep their own route.
        owner = review_owner()
        return bool(
            owner
            and self.shared.get("job_id")
            and str(self.shared.get("pr_key") or "").casefold().startswith(owner + "/")
            and self.scenario
            in {
                "review",
                "security",
                "indexing",
                "dependencies",
                "fix_verification",
                "self_critique",
                "summary",
                "walkthrough",
                "overlap",
            }
        )

    @cached_property
    def _capacities(self) -> dict[str, int]:
        flow = self.snapshot.get(self.scenario)
        if not flow:
            return {}
        return self.runtime.account_capacities(
            self._nodes(flow),
            adaptive=flow.get("routing") == "adaptive",
            native_review=self._native_review(),
        )

    @property
    def batch_capacity(self) -> int:
        return max(1, len(self._capacities))

    @property
    def batch_slots(self) -> int:
        return max(1, sum(self._capacities.values()))

    def _nodes(self, flow: dict) -> list[FlowNode]:
        return FlowInput.model_validate(
            {key: value for key, value in flow.items() if key in {"name", "nodes", "edges"}}
        ).ordered_nodes()

    def _routing_profile(self, request_size: int, review_group: tuple[str, int] | None) -> str:
        from mira.core.flow_orchestrator import review_needs_deep_model

        if self.scenario in {"security", "fix_verification"}:
            return "deep"
        if self.scenario == "review":
            domain = review_group[0].casefold() if review_group else ""
            if (
                request_size >= 24_000
                or review_needs_deep_model.get()
                or domain
                in {
                    "authorization",
                    "database",
                    "identity",
                    "infrastructure",
                    "payments",
                }
            ):
                return "deep"
        return "routine"

    def _record_model_attempt(self, provider: str, model: str, preferred: tuple[str, str]) -> None:
        fallback = (provider, model) != preferred
        self.last_provider = "fallback" if fallback else "primary"
        self.shared["fallback"] |= fallback
        for key, value in (("models", model), ("providers", provider)):
            if value not in self.shared[key]:
                self.shared[key].append(value)

    def for_scenario(self, scenario: str) -> FlowProvider:
        return FlowProvider(self.runtime, self.config, scenario, self.snapshot, self.shared)

    def _publish_run(self, run: dict) -> None:
        run["updated_at"] = time.time()
        if self.runtime.scaling:
            self.runtime.capacity.observe(run, time.monotonic())
        trace = self.shared.get("audit_trace")
        if trace is not None:
            trace.observe(run)
        else:
            self.runtime.store.save_run(run)

    def _record_access(self, credential_id: str, node: FlowNode, status: str) -> None:
        # A retired saved credential may disappear after the inference lease is
        # released. Keep its measured run, without recreating its deleted catalog.
        store = self.runtime.store
        with store.transaction(write=True) as cur:
            if store.db._backend != "sqlite":
                # Deletion locks the connection first. Share that order and use
                # a fresh statement snapshot after any concurrent deletion.
                cur.execute(
                    store.sql(
                        "SELECT n.id FROM ai_connections n JOIN ai_credentials c ON c.connection_id=n.id "
                        "WHERE c.id=? FOR KEY SHARE OF n"
                    ),
                    (credential_id,),
                )
            cur.execute(
                store.sql(
                    "INSERT INTO ai_state(id,data) SELECT ?,? FROM ai_credentials WHERE id=? "
                    "ON CONFLICT(id) DO UPDATE SET data=excluded.data"
                ),
                (
                    f"access:{credential_id}:{node.model}:{node.reasoning_effort}",
                    json.dumps({"status": status, "checked_at": time.time()}),
                    credential_id,
                ),
            )

    def _record_provider_limit(
        self, route: AccountRoute, node: FlowNode, error: Exception, step: dict
    ) -> None:
        cursor: BaseException | None = error
        retry_at, reset_at = time.time() + 30, None
        account_wide = False
        visited: set[int] = set()
        while cursor is not None and id(cursor) not in visited:
            visited.add(id(cursor))
            retry_at = getattr(cursor, "retry_at", retry_at)
            reset_at = getattr(cursor, "reset_at", reset_at)
            account_wide |= getattr(cursor, "quota_scope", None) == "account" or account_wide_limit(
                str(cursor)
            )
            cursor = cursor.__cause__ or cursor.__context__
        signal = {"until": reset_at or retry_at, "reset_at": reset_at, "cause": "quota"}
        self.runtime.account_router.record_quota(
            route, node.model, signal, account_wide=account_wide
        )
        if not route.adaptive:
            self._record_access(route.credential_id, node, "quota")
        step.update(retry_at=signal["until"], reset_at=reset_at)

    @property
    def attempted_models(self) -> list[str]:
        return self.shared["models"]

    @property
    def attempted_providers(self) -> list[str]:
        return self.shared["providers"]

    @property
    def fallback_attempted(self) -> bool:
        return self.shared["fallback"]

    @property
    def usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.shared["prompt_tokens"],
            "completion_tokens": self.shared["completion_tokens"],
            "total_tokens": self.shared["prompt_tokens"] + self.shared["completion_tokens"],
        }

    @property
    def total_prompt_tokens(self) -> int:
        return self.shared["prompt_tokens"]

    @property
    def total_completion_tokens(self) -> int:
        return self.shared["completion_tokens"]

    def count_tokens(self, text: str) -> int:
        import tiktoken

        return (
            len(tiktoken.get_encoding("cl100k_base").encode(text, disallowed_special=()))
            if text
            else 0
        )

    @staticmethod
    def _forced_tool(tools: list[dict], name: str) -> dict:
        for tool in tools:
            if tool["function"]["name"] == name:
                return tool
        raise ValueError("invalid_response: unknown forced tool")

    @staticmethod
    def _validate(method: str, value: Any, kwargs: dict) -> None:
        from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL, SUBMIT_WALKTHROUGH_TOOL

        if method == "complete_agentic":
            if not isinstance(value, dict) or not (value.get("content") or value.get("tool_calls")):
                raise ValueError("invalid_response")
            tools = {t["function"]["name"]: t["function"] for t in kwargs.get("tools", [])}
            for call in value.get("tool_calls", []):
                function = call.get("function", {})
                if function.get("name") not in tools:
                    raise ValueError("invalid_response: unknown tool")
                arguments = function.get("arguments", "{}")
                validate(
                    json.loads(arguments) if isinstance(arguments, str) else arguments,
                    tools[function["name"]]["parameters"],
                )
            return
        if not isinstance(value, str) or not value.strip():
            raise ValueError("invalid_response")
        tools = kwargs.get("tools") or []
        force_tool = kwargs.get("force_tool")
        if method == "review":
            tool = SUBMIT_REVIEW_TOOL
        elif method == "walkthrough":
            tool = SUBMIT_WALKTHROUGH_TOOL
        elif force_tool is not None:
            tool = FlowProvider._forced_tool(tools, force_tool)
        else:
            tool = tools[0] if tools else None
        if tool is not None:
            validate(json.loads(value), tool["function"]["parameters"])
        elif kwargs.get("json_mode", True) and not isinstance(json.loads(value), dict):
            raise ValueError("invalid_response: expected JSON object")

    async def _execute_node(
        self,
        connection: dict,
        node: Any,
        method: str,
        messages: list,
        kwargs: dict,
        active_id: str,
        metadata: dict,
        step: dict,
        run: dict,
        *,
        worker: int | None,
        route: AccountRoute,
        preferred: tuple[str, str],
    ) -> Any:
        config = self.config.model_copy(
            update={
                "provider": connection["provider"],
                "base_url": connection["base_url"],
                "api_style": "responses" if connection["provider"] == "responses" else "chat",
                "region": connection["region"],
                "model": node.model,
                "reasoning_effort": None
                if node.reasoning_effort == "off"
                else node.reasoning_effort,
                "fallback_model": None,
                "fallback_provider": None,
                "max_retries": 1,
                "request_timeout": node.timeout,
                "codex_timeout_seconds": node.timeout,
                "claude_timeout_seconds": node.timeout,
                "max_context_tokens": node.context_window,
            }
        )
        session_remaining = inference_remaining = float(node.timeout)
        # Keep the reservation on auth retry, but retry with the exclusive broker.
        capacity = self.runtime.inference_capacity(connection)
        control = (
            self.runtime.capacity
            if self.runtime.scaling and connection["provider"] == "codex-cli"
            else None
        )
        pr_key = self.shared.get("pr_key")
        historical = None
        archived = False
        slot = None
        async with AsyncExitStack() as reservation:
            if route.account_key and route.reason != "pinned_credential":
                reservation.enter_context(
                    self.runtime.account_router.track_demand(route.capacity_key)
                )
            if (
                route.adaptive
                and not route.wait_for_slot
                and not route.account_key
                and worker is not None
                and self.runtime.worker_connection_busy(connection["id"], worker)
            ):
                turns = self.runtime._review_turns.get(active_id)
                route.busy_for_same_pr = bool(
                    pr_key and route.starred and turns and turns.owned_only_by(str(pr_key))
                )
                raise AccountBusy
            demand = None
            if (
                worker is not None
                and self.shared.get("finding_verification")
                and not route.account_key
                and active_id == connection["active_credential"]
            ):
                # Announce demand for fallback selection. Claim the session after the fair
                # turn, in the same order as a technical review.
                demand = reservation.enter_context(
                    self.runtime._track_worker_connection(connection["id"], capacity)
                )
            for renewal in range(2):
                try:
                    step["phase"] = "waiting_for_session"
                    self._publish_run(run)
                    async with AsyncExitStack() as session:
                        # Waiting for MIRA's own turn is cancellable queue time,
                        # not a failed OAuth acquisition or an inference attempt.
                        wait_started = time.monotonic()
                        if renewal == 0:
                            wait_started -= step.get("turn_wait_ms", 0) / 1000
                            deferred = self.scenario in {
                                "learning",
                                "walkthrough",
                                "summary",
                                "overlap",
                            } or (
                                verify_fast()
                                and self.scenario == "indexing"
                                and not self.shared.get("job_id")
                                and not pr_key
                                and route.reason != "pinned_credential"
                            )
                            if (
                                deferred
                                or self.shared.get("job_id")
                                or pr_key
                                or self.shared.get("adaptive_audit")
                                or self.shared.get("fair_turns")
                            ):
                                session_turns = self.runtime._review_turns.setdefault(
                                    active_id, ReviewTurns(capacity=capacity)
                                )
                                historical = self.shared.get("is_historical")
                                archived = await _revalidate_turn(historical)
                                # A saved finding may outlive multiple pushes. Its
                                # claim-time priority is only a fallback without a
                                # live lookup. Reports still have their own priority.
                                live_finding = historical is not None and self.shared.get(
                                    "finding_verification"
                                )
                                background = bool(
                                    archived
                                    or deferred
                                    or (self.shared.get("background") and not live_finding)
                                )
                                rank = 2 if self.scenario == "learning" else int(deferred)
                                step["turn_rank"] = rank
                                step["priority"] = "background" if background else "technical"
                                pr = str(pr_key or self.shared.get("job_id") or run["id"])
                                try:
                                    slot = (
                                        route.reserved_slot
                                        or await reservation.enter_async_context(
                                            session_turns.acquire(
                                                pr,
                                                background=background,
                                                verification=bool(
                                                    verify_fast()
                                                    and self.shared.get("finding_verification")
                                                ),
                                                rank=rank,
                                                phase=self.scenario,
                                                parallel_batches=self.shared.get("review_strategy")
                                                == "v4",
                                                wait=route.wait_for_slot
                                                if route.adaptive
                                                else True,
                                            )
                                        )
                                    )
                                except AccountBusy:
                                    route.busy_for_same_pr = (
                                        bool(pr_key)
                                        and route.starred
                                        and session_turns.owned_only_by(pr)
                                    )
                                    raise
                                await _revalidate_turn(historical, archived)
                                step["session_slot"] = slot
                                step["session_capacity"] = capacity
                                step["turn_wait_ms"] = int((time.monotonic() - wait_started) * 1000)
                            if control:
                                await reservation.enter_async_context(
                                    control.admit(wait=not route.adaptive or route.wait_for_slot)
                                )
                                capacity = control.slots
                                step["session_capacity"] = capacity
                                step["turn_wait_ms"] = int((time.monotonic() - wait_started) * 1000)
                            if route.account_key:
                                slot = await reservation.enter_async_context(
                                    self.runtime.account_router.inference_slot(route, slot)
                                )
                                step["session_slot"] = slot
                                step["session_capacity"] = capacity
                                step["turn_wait_ms"] = int((time.monotonic() - wait_started) * 1000)
                        wait_started = time.monotonic()
                        try:
                            if not route.account_key and session_remaining <= 0:
                                raise TimeoutError()
                            # A busy managed account retains the requested model.
                            # Its credential lease is cancellable independently of inference.
                            async with asyncio.timeout(
                                None if route.account_key else session_remaining
                            ):
                                # Saved accounts on one connection have independent capacity.
                                if (
                                    renewal == 0
                                    and active_id == connection["active_credential"]
                                    and not (route.adaptive and route.account_key)
                                ):
                                    await reservation.enter_async_context(
                                        demand.claim(worker)
                                        if demand is not None and worker is not None
                                        else self.runtime.worker_connection(
                                            connection["id"], worker
                                        )
                                    )
                                options = (
                                    {"parallel_slot": slot}
                                    if capacity > 1 and slot and not renewal
                                    else {}
                                )
                                nonblocking = (
                                    route.adaptive and not route.wait_for_slot and renewal == 0
                                )
                                if nonblocking:
                                    options["wait"] = False
                                try:
                                    provider = await session.enter_async_context(
                                        self.runtime.broker.provider(
                                            connection, config, active_id, **options
                                        )
                                    )
                                except ConflictError as error:
                                    if nonblocking:
                                        raise AccountBusy from error
                                    raise
                                if route.account_key or route.adaptive:
                                    # The credential lease is held. Recheck administrative
                                    # changes and rate-limit signals learned while waiting.
                                    unavailable = await asyncio.to_thread(
                                        self.runtime.account_router.unavailable, route, node
                                    )
                                    if unavailable:
                                        signal = (
                                            await asyncio.to_thread(
                                                self.runtime.account_router.cooldown,
                                                route,
                                                node.model,
                                            )
                                            if unavailable == "quota"
                                            else None
                                        )
                                        raise _RouteUnavailable(unavailable, signal)
                                shared_revision = getattr(provider, "shared_revision", None)
                                step["session_mode"] = (
                                    "shared" if shared_revision is not None else "exclusive"
                                )
                        except TimeoutError as error:
                            raise _SessionTimeoutError() from error
                        finally:
                            session_remaining -= time.monotonic() - wait_started
                            step["credential_wait_ms"] = int(
                                (node.timeout - session_remaining) * 1000
                            )
                            step["session_wait_ms"] = (
                                step.get("turn_wait_ms", 0) + step["credential_wait_ms"]
                            )

                        if not renewal or latest_only():
                            # The account or credential can have its own cross-process wait.
                            await _revalidate_turn(historical, archived)
                        if not renewal:
                            if self.scenario == "learning":
                                run["budget_lane"] = "learning"
                            elif archived:
                                run["budget_lane"] = "history"
                            mark_inference_started()
                        record_acquisition(run, step, time.time())
                        step["phase"] = "requesting"
                        if route.adaptive:
                            self._record_model_attempt(
                                connection["provider"], node.model, preferred
                            )
                        self._publish_run(run)
                        inference_started = time.monotonic()
                        token = (
                            control.start(inference_started, step["session_wait_ms"])
                            if control
                            else None
                        )
                        failed = False
                        try:
                            if inference_remaining <= 0:
                                raise TimeoutError()
                            async with asyncio.timeout(inference_remaining):
                                result = await getattr(provider, method)(messages, **kwargs)
                        except Exception as error:
                            failed = True
                            if control and classify(error)[0] == "quota":
                                control.limit(time.monotonic())
                                self.runtime.apply_capacity()
                            if route.adaptive and classify(error)[0] == "quota":
                                self._record_provider_limit(route, node, error, step)
                            raise
                        finally:
                            if control and token is not None:
                                control.finish(token, time.monotonic(), failed)
                            inference_remaining -= time.monotonic() - inference_started
                            step["inference_finished_at"] = time.time()
                            step["inference_ms"] = int((node.timeout - inference_remaining) * 1000)
                            usage = provider.usage
                            step["usage"] = (
                                usage if getattr(provider, "usage_available", True) else {}
                            )
                            self.shared["prompt_tokens"] += usage.get("prompt_tokens", 0)
                            self.shared["completion_tokens"] += usage.get("completion_tokens", 0)
                    self._validate(method, result, kwargs)
                    if shared_revision is not None:
                        self.runtime.broker.touch_shared(active_id, shared_revision)
                    return result
                except (CredentialNotFound, _RouteUnavailable, _RequeueTurn, ReviewSnapshotChanged):
                    raise
                except Exception as error:
                    if renewal == 0 and metadata.get("renewable") and classify(error)[0] == "auth":
                        step["refresh_attempted"] = True
                        continue  # Native client refreshes once on a freshly loaded snapshot.
                    raise

        raise LLMError("ai_provider_failed")

    async def _call(
        self,
        method: str,
        messages: list,
        *,
        flow: dict | None = None,
        mode: str = "real",
        faults: dict | None = None,
        credential_id: str | None = None,
        **kwargs: Any,
    ) -> Any:
        if (
            mode == "real"
            and self.scenario == "learning"
            and not await asyncio.to_thread(self.runtime.store.learning_budget_available)
        ):
            raise LLMError("daily_learning_budget")
        flow = flow or self.snapshot.get(self.scenario)
        if not flow:
            raise LLMError("ai_scenario_unassigned", scenario=self.scenario)
        nodes = self._nodes(flow)
        if not nodes:
            raise LLMError("ai_scenario_unassigned", scenario=self.scenario)
        run = {
            "id": new_id(),
            "owner_id": self.runtime.owner_id,
            **{
                k: self.shared[k]
                for k in (
                    "verification_manifest_id",
                    "verification_candidate_key",
                    "verification_attempt",
                )
                if self.shared.get(k)
            },
            "created_at": time.time(),
            "job_id": self.shared["job_id"],
            "scenario": self.scenario,
            "flow_id": flow.get("id", "diagnostic"),
            "flow_version": flow.get("version", 0),
            "mode": mode,
            "status": "running",
            "steps": [],
        }
        from mira.core.flow_orchestrator import active_review_group

        review_group = active_review_group.get()
        if review_group is not None:
            run["review_group"], run["review_batch"] = review_group
        if self.shared.get("worker") is not None:
            run["worker"] = self.shared["worker"]
        if self.shared.get("feedback_ids"):
            run["feedback_ids"] = list(self.shared["feedback_ids"])
        self.last_run_id = run["id"]
        request_size = self.count_tokens(
            OUTPUT_LANGUAGE
            + json.dumps(messages, ensure_ascii=False)
            + json.dumps(kwargs.get("tools", []))
        )
        worker = self.shared.get("worker") if mode == "real" else None
        profiled = credential_id is None and flow.get("routing") == "adaptive"
        adaptive = mode == "real" and profiled
        pr_key = self.shared.get("pr_key")
        profile = self._routing_profile(request_size, review_group) if profiled else None
        if profile:
            run["routing_profile"] = profile
        node_order = list(enumerate(nodes))
        if profile:
            node_order.sort(
                key=lambda entry: (
                    entry[1].routing_profile not in {profile, "any"},
                    entry[1].routing_profile != profile,
                )
            )
        self._publish_run(run)
        primary = node_order[0][1]
        preferred = (
            self.runtime.store.connection(primary.connection_id)["provider"],
            primary.model,
        )
        failed_accounts: dict[tuple, str] = {}
        compact_walkthrough = bool(
            mode == "real" and self.shared.get("compact_report") and self.scenario == "walkthrough"
        )
        technical = self.scenario in {"review", "security"} and latest_only()
        fast_route = bool(
            adaptive
            and pr_key
            and verify_fast()
            and (technical or self.shared.get("finding_verification"))
            and not self.shared.get("background")
        )
        routes = self.runtime.account_router.routes(
            node_order,
            pinned=credential_id,
            managed=mode == "real",
            flow_connections={node.connection_id for node in nodes},
            compact_walkthrough=compact_walkthrough,
            adaptive=adaptive,
            prefer_starred_for_pr=bool(adaptive and pr_key and not fast_route),
            native_review=mode == "real" and self._native_review(),
        )
        if fast_route:
            routes = live_routes(
                routes,
                self.runtime,
                str(pr_key),
                run,
                self._publish_run,
                phase=self.scenario if technical else "",
                parallel=self.shared.get("review_strategy") == "v4",
            )
        timed_out_sessions: set[str] = set()
        strategy = self.shared.get("review_strategy") or self.shared.get("live_trial")
        try:
            async for position, index, node, route in routes:
                connection, metadata = route.connection, route.credential
                active_id = route.credential_id
                catalog = self.runtime.store.state(f"catalog:{active_id}", {})
                info: dict = next(
                    (m for m in catalog.get("models", []) if m["id"] == node.model), {}
                )
                if adaptive and time.time() - (catalog.get("checked_at") or 0) >= catalog_ttl(
                    catalog
                ):
                    info = {}
                configured_effort = node.reasoning_effort
                node = (
                    node.model_copy(update={"reasoning_effort": route.selected_effort})
                    if route.selected_effort
                    else effective_node(node, connection["provider"], compact_walkthrough, info)
                )
                incompatible = route.blocked_reason
                account_attempt = (
                    connection["provider"],
                    node.model,
                    node.reasoning_effort,
                    node.timeout,
                    node.retries,
                    node.context_window,
                )
                if route.account_key and any(
                    failed_accounts.get((identity, *account_attempt)) not in {None, node.id}
                    for identity in route.identities
                ):
                    incompatible = "account_already_attempted"
                if connection["provider"] == "codex-cli" and (
                    method == "review" or kwargs.get("force_tool") == "submit_review"
                ):
                    from mira.llm.codex_cli import CodexCLIProvider

                    if CodexCLIProvider.review_input_too_large(messages):
                        incompatible = "input_too_large"
                if active_id in timed_out_sessions:
                    incompatible = "session_timeout"
                output_budget = kwargs.get("max_tokens") or self.config.max_tokens
                context_limit = min(
                    node.context_window, info.get("context_window") or node.context_window
                )
                if request_size + output_budget > context_limit:
                    incompatible = "context_incompatible"
                if (
                    route.selected_effort is None
                    and info.get("reasoning_efforts")
                    and node.reasoning_effort != "off"
                    and node.reasoning_effort not in info["reasoning_efforts"]
                ):
                    incompatible = "reasoning_incompatible"
                if (
                    info.get("tools") is False
                    and method
                    in {"complete_with_tools", "review", "walkthrough", "complete_agentic"}
                    and connection["provider"] not in {"codex-cli", "claude-cli"}
                ):
                    incompatible = "tools_incompatible"
                for attempt in range(node.retries + 1):
                    step = {
                        "scenario": self.scenario,
                        **({"review_strategy": strategy} if strategy else {}),
                        "node_id": node.id,
                        "node_name": node.name,
                        "provider": connection["provider"],
                        "configured_connection_id": node.connection_id,
                        "connection_id": connection["id"],
                        "selection_reason": route.reason,
                        "selection_detail": route.detail or route.reason,
                        **(
                            {"routing_profile": profile, "model_profile": node.routing_profile}
                            if profile
                            else {}
                        ),
                        "credential_id": active_id,
                        "credential_revision": metadata.get("revision", 0),
                        "connection_name": connection["name"],
                        "model": node.model,
                        "configured_effort": configured_effort,
                        "reasoning_effort": node.reasoning_effort,
                        "attempt": attempt + 1,
                        "result": "running",
                        "phase": "preparing",
                        "cause": "",
                        "action": "",
                        "duration_ms": 0,
                        "session_wait_ms": 0,
                        "inference_ms": 0,
                        "usage": {},
                        "refresh_attempted": False,
                        "input_tokens_estimated": request_size,
                        "output_tokens_reserved": output_budget,
                        "context_window": context_limit,
                    }
                    run["steps"].append(step)
                    if not attempt and route.reserved_ms:
                        step["turn_wait_ms"] = step["session_wait_ms"] = route.reserved_ms
                    started = time.monotonic()
                    if not attempt:
                        started -= route.reserved_ms / 1000
                    if incompatible or not connection["enabled"]:
                        route.login_failed = not connection["enabled"]
                        step.update(
                            result="skipped",
                            cause=incompatible or "connection_disabled",
                            action=(
                                f"The request needs about {request_size + output_budget} "
                                f"tokens and the node supports {context_limit}. Reduce the context or choose another model"
                                if incompatible == "context_incompatible"
                                else "Split the batch before sending it to Codex"
                                if incompatible == "input_too_large"
                                else "Wait for the busy session to become available"
                                if incompatible == "session_timeout"
                                else "Edit the node or enable the connection"
                            ),
                        )
                        break
                    if mode == "real" and (
                        not active_id
                        or (
                            (metadata.get("status") != "ready" or metadata.get("paused"))
                            and not credential_id
                        )
                        or route.reason == "account_unavailable"
                    ):
                        route.login_failed = True
                        step.update(
                            result="skipped",
                            cause="auth",
                            action="Reconnect the account or rotate the credential",
                        )
                        break
                    if adaptive and self.runtime.account_router.session_expiring(
                        metadata, node, time.time()
                    ):
                        route.login_failed = True
                        renewable = metadata.get("renewable")
                        step.update(
                            result="skipped",
                            phase="finished",
                            cause="session_expiring" if renewable else "auth",
                            selection_detail="session_expiring",
                            action="Wait for native renewal"
                            if renewable
                            else "Reconnect the account",
                        )
                        break
                    cooldown = (
                        route.signal
                        if route.account_key
                        else self.runtime.account_router.cooldown(route, node.model)
                    )
                    if mode == "real" and cooldown.get("until", 0) > time.time():
                        step.update(
                            result="skipped",
                            cause="quota",
                            action="Wait for the quota to reset",
                            **(
                                {"selection_detail": "quota_reserve"}
                                if cooldown.get("cause") == "quota_reserve"
                                else {}
                            ),
                            retry_at=cooldown["until"],
                            reset_at=cooldown.get("reset_at"),
                        )
                        break
                    if (
                        worker is not None
                        and not adaptive
                        and not route.account_key
                        and position < len(nodes)
                        and self.runtime.worker_connection_busy(node.connection_id, worker)
                        and await asyncio.to_thread(
                            self.runtime.account_capacities,
                            nodes[index + 1 :],
                            free_only=True,
                            flow_connections={item.connection_id for item in nodes},
                        )
                    ):
                        step.update(
                            result="skipped",
                            cause="capacity_busy",
                            action="Try the next node in this flow",
                        )
                        # If the other nodes fail, revisit this node under its normal
                        # timeout, including the wait for its connection.
                        node_order.append((index, node))
                        break
                    if not adaptive:
                        self._record_model_attempt(connection["provider"], node.model, preferred)
                    try:
                        if mode == "simulation":
                            fault = (faults or {}).get(node.id, "success")
                            if fault != "success":
                                raise (
                                    TimeoutError()
                                    if fault == "timeout"
                                    else ValueError(
                                        {
                                            "quota": "quota",
                                            "auth": "auth",
                                            "invalid": "invalid_response",
                                        }[fault]
                                    )
                                )
                            result = '{"ok":true}'
                        else:
                            while True:
                                try:
                                    result = await self._execute_node(
                                        connection,
                                        node,
                                        method,
                                        messages,
                                        kwargs,
                                        active_id,
                                        metadata,
                                        step,
                                        run,
                                        worker=worker,
                                        route=route,
                                        preferred=preferred,
                                    )
                                    break
                                except _RequeueTurn:
                                    step["turn_wait_ms"] = int((time.monotonic() - started) * 1000)
                                    if batch := waiting_batch():
                                        await batch.yield_turn()
                            if step.get("session_mode") != "shared":
                                await self.runtime.broker.health(active_id, "ready")
                            self._record_access(active_id, node, "verified")
                        step.update(
                            result="success",
                            phase="finished",
                            duration_ms=int((time.monotonic() - started) * 1000),
                        )
                        self.shared["last_success_provider"] = connection["provider"]
                        self.shared["last_success_model"] = node.model
                        run["status"] = "success"
                        return result
                    except ReviewSnapshotChanged:
                        step.update(result="cancelled", phase="finished", cause="superseded")
                        run["status"] = "cancelled"
                        raise
                    except ReviewBatchHandoff:
                        step.update(result="skipped", phase="finished", cause="history_handoff")
                        run["status"] = "cancelled"
                        raise
                    except asyncio.CancelledError:
                        step.update(result="cancelled", phase="finished", cause="cancelled")
                        raise
                    except (CredentialNotFound, _RouteUnavailable) as error:
                        cause = (
                            "credential_removed"
                            if isinstance(error, CredentialNotFound)
                            else str(error)
                        )
                        route.login_failed = cause in {
                            "auth",
                            "connection_disabled",
                            "credential_changed",
                            "credential_removed",
                            "session_expiring",
                        }
                        step.update(
                            result="skipped",
                            phase="finished",
                            cause=cause,
                            action="Try another eligible account",
                        )
                        if isinstance(error, _RouteUnavailable) and error.signal:
                            step.update(
                                retry_at=error.signal.get("until"),
                                reset_at=error.signal.get("reset_at"),
                            )
                            if error.signal.get("cause") == "quota_reserve":
                                step["selection_detail"] = "quota_reserve"
                        break
                    except AccountBusy:
                        route.busy = True
                        step.update(
                            result="skipped",
                            phase="finished",
                            cause="capacity_busy",
                            action=(
                                "Try another preferred session or wait for this PR's turn"
                                if route.busy_for_same_pr
                                else "Try another account for this model"
                            ),
                        )
                        break
                    except Exception as error:
                        cause, action = classify(error)
                        if adaptive and getattr(error, "code", None) == "completion_blocked":
                            step.update(
                                result="failed",
                                phase="finished",
                                cause="policy",
                                action="Send for human review",
                            )
                            run["status"] = "failed"
                            raise FlowExhaustedError(run) from None
                        route.login_failed = cause == "auth"
                        if (
                            not route.login_failed
                            and route.account_key
                            and step.get("session_acquired_at")
                        ):
                            for identity in route.identities:
                                failed_accounts[(identity, *account_attempt)] = node.id
                        step.update(result="failed", phase="finished", cause=cause, action=action)
                        if mode == "real":
                            if cause == "auth":
                                await self.runtime.broker.health(active_id, "auth_blocked")
                            elif cause == "access" and (route.account_key or adaptive):
                                self._record_access(active_id, node, "denied")
                            elif cause == "quota" and "retry_at" not in step:
                                self._record_provider_limit(route, node, error, step)
                        if strategy in {"v3", "v4"} and cause == "session_timeout":
                            timed_out_sessions.add(active_id)
                            break
                        if cause in {"auth", "quota", "access"}:
                            break
                    finally:
                        step["duration_ms"] = int((time.monotonic() - started) * 1000)
                        self._publish_run(run)
            run["status"] = "failed"
            raise FlowExhaustedError(run) from None
        except asyncio.CancelledError:
            run["status"] = "cancelled"
            raise
        finally:
            await routes.aclose()
            run["finished_at"] = time.time()
            self._publish_run(run)

    async def complete(
        self,
        messages: list,
        json_mode: bool = True,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        return await self._call(
            "complete",
            messages,
            json_mode=json_mode,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def complete_with_tools(
        self,
        messages: list,
        tools: list,
        temperature: float | None = None,
        force_tool: str | None = None,
    ) -> str:
        tool_options = {}
        if force_tool is not None:
            self._forced_tool(tools, force_tool)
            tool_options["force_tool"] = force_tool
        return await self._call(
            "complete_with_tools", messages, tools=tools, temperature=temperature, **tool_options
        )

    async def complete_agentic(
        self, messages: list, tools: list, temperature: float | None = None
    ) -> dict:
        return await self._call("complete_agentic", messages, tools=tools, temperature=temperature)

    async def review(self, messages: list, temperature: float | None = None) -> str:
        return await self._call("review", messages, temperature=temperature)

    async def walkthrough(self, messages: list) -> str:
        return await self.for_scenario("walkthrough")._call("walkthrough", messages)
