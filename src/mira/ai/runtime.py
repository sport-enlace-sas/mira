"""Immutable scenario snapshots and the single retry/fallback authority."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from jsonschema import validate
from jsonschema.exceptions import ValidationError as SchemaValidationError

from mira.ai.audit import AuditWriter
from mira.ai.credentials import CredentialBroker
from mira.ai.models import SCENARIOS, FlowInput, FlowNode
from mira.ai.review_turns import ReviewTurns
from mira.ai.store import AIStore, new_id
from mira.config import LLMConfig, load_config
from mira.exceptions import LLMError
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


def configure(store: AIStore) -> AIRuntime:
    global _runtime
    if _runtime is None or _runtime.store.db is not store.db:
        _runtime = AIRuntime(
            store, codex_parallel_requests=load_config().review.codex_parallel_requests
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


def quota_key(provider: str, model: str) -> str:
    if provider == "claude-cli" and "fable" in model.lower():
        return "claude-fable"
    return model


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


class AIRuntime:
    def __init__(self, store: AIStore, *, codex_parallel_requests: int = 1) -> None:
        self.store = store
        self.codex_parallel_requests = codex_parallel_requests
        self.broker = CredentialBroker(store)
        self.audit_writer = AuditWriter(store)
        self._worker_sessions: dict[str, _WorkerSession] = {}
        self._review_turns: dict[str, ReviewTurns] = {}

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
        """Count available active connections in the assigned review flow."""
        review_id = self.store.assignments().get("review")
        if not review_id:
            return 0
        flow = self.store.flow(review_id)
        return len(
            {
                node["connection_id"]
                for node in flow["nodes"]
                if self._node_available(self.store.connection(node["connection_id"]), node["model"])
            }
        )

    def _node_available(self, connection: dict, model: str) -> bool:
        active = connection["active_credential"]
        if not connection["enabled"] or not active:
            return False
        quota = self.store.state(f"quota:{active}:{quota_key(connection['provider'], model)}", {})
        return (
            self.store.credential_metadata(active)["status"] == "ready"
            and quota.get("until", 0) <= time.time()
        )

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

    @asynccontextmanager
    async def worker_connection(
        self, connection_id: str, worker: int | None
    ) -> AsyncIterator[None]:
        if worker is None:
            yield
            return
        session = self._worker_sessions.get(connection_id)
        if session is None:
            capacity = self.inference_capacity(self.store.connection(connection_id))
            session = self._worker_sessions[connection_id] = _WorkerSession(capacity)
        session.attempts += 1
        try:
            async with session.slots:
                session.owners.append(worker)
                try:
                    yield
                finally:
                    session.owners.remove(worker)
        finally:
            session.attempts -= 1
            if not session.attempts:
                del self._worker_sessions[connection_id]

    def activate(self, actor: int) -> None:
        snapshot = self.snapshot()
        if set(snapshot) != set(SCENARIOS):
            raise ValueError("Assign a flow to each scenario")
        for flow in snapshot.values():
            available = False
            for node in flow["nodes"]:
                connection = self.store.connection(node["connection_id"])
                if not connection["enabled"] or not connection["active_credential"]:
                    raise ValueError("Some connections have no active credential")
                credential = self.store.credential_metadata(connection["active_credential"])
                access = self.store.state(
                    f"access:{credential['id']}:{node['model']}:{node['reasoning_effort']}", {}
                )
                if credential["status"] != "ready" or access.get("status") not in {
                    "verified",
                    "quota",
                }:
                    raise ValueError(
                        "Verify all models and reasoning effort levels before activation"
                    )
                available |= access.get("status") == "verified"
            if not available:
                raise ValueError("Each flow needs at least one model with verified access")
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
        # Fallback nodes can share the same credential and its two Codex slots.
        capacities = {
            connection["active_credential"]: runtime.inference_capacity(connection)
            for connection in node_connections
            if connection.get("enabled") and connection.get("active_credential")
        }
        self.batch_capacity = max(1, len(capacities))
        self.batch_slots = max(1, sum(capacities.values()))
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

    def _nodes(self, flow: dict) -> list[FlowNode]:
        return FlowInput.model_validate(
            {key: value for key, value in flow.items() if key in {"name", "nodes", "edges"}}
        ).ordered_nodes()

    def for_scenario(self, scenario: str) -> FlowProvider:
        return FlowProvider(self.runtime, self.config, scenario, self.snapshot, self.shared)

    def _publish_run(self, run: dict) -> None:
        trace = self.shared.get("audit_trace")
        if trace is not None:
            trace.observe(run)
        else:
            self.runtime.store.save_run(run)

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
        slot = None
        async with AsyncExitStack() as reservation:
            for renewal in range(2):
                try:
                    step["phase"] = "waiting_for_session"
                    self._publish_run(run)
                    async with AsyncExitStack() as session:
                        # Waiting for MIRA's own turn is cancellable queue time,
                        # not a failed OAuth acquisition or an inference attempt.
                        wait_started = time.monotonic()
                        if renewal == 0:
                            deferred = self.scenario in {
                                "learning",
                                "walkthrough",
                                "summary",
                                "overlap",
                            }
                            if (
                                deferred
                                or self.shared.get("job_id")
                                or self.shared.get("adaptive_audit")
                                or self.shared.get("fair_turns")
                            ):
                                session_turns = self.runtime._review_turns.setdefault(
                                    active_id, ReviewTurns(capacity=capacity)
                                )
                                historical = self.shared.get("is_historical")
                                background = bool(
                                    self.shared.get("background")
                                    or (historical and await asyncio.to_thread(historical))
                                    or deferred
                                )
                                rank = 2 if self.scenario == "learning" else int(deferred)
                                step["turn_rank"] = rank
                                step["priority"] = "background" if background else "technical"
                                pr = (
                                    self.shared.get("pr_key")
                                    or self.shared.get("job_id")
                                    or run["id"]
                                )
                                slot = await reservation.enter_async_context(
                                    session_turns.acquire(
                                        str(pr),
                                        background=background,
                                        rank=rank,
                                        phase=self.scenario,
                                        parallel_batches=self.shared.get("review_strategy") == "v4",
                                    )
                                )
                                step["session_slot"] = slot
                                step["session_capacity"] = capacity
                                step["turn_wait_ms"] = int((time.monotonic() - wait_started) * 1000)
                        wait_started = time.monotonic()
                        try:
                            if session_remaining <= 0:
                                raise TimeoutError()
                            async with asyncio.timeout(session_remaining):
                                if renewal == 0:
                                    await reservation.enter_async_context(
                                        self.runtime.worker_connection(node.connection_id, worker)
                                    )
                                options = (
                                    {"parallel_slot": slot}
                                    if capacity == 2 and slot and not renewal
                                    else {}
                                )
                                provider = await session.enter_async_context(
                                    self.runtime.broker.provider(
                                        connection, config, active_id, **options
                                    )
                                )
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

                        step["session_acquired_at"] = time.time()
                        step["phase"] = "requesting"
                        self._publish_run(run)
                        inference_started = time.monotonic()
                        try:
                            if inference_remaining <= 0:
                                raise TimeoutError()
                            async with asyncio.timeout(inference_remaining):
                                result = await getattr(provider, method)(messages, **kwargs)
                        finally:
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
        flow = flow or self.snapshot.get(self.scenario)
        if not flow:
            raise LLMError("ai_scenario_unassigned", scenario=self.scenario)
        nodes = self._nodes(flow)
        if not nodes:
            raise LLMError("ai_scenario_unassigned", scenario=self.scenario)
        run = {
            "id": new_id(),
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
        self._publish_run(run)
        request_size = self.count_tokens(
            OUTPUT_LANGUAGE
            + json.dumps(messages, ensure_ascii=False)
            + json.dumps(kwargs.get("tools", []))
        )
        worker = self.shared.get("worker") if mode == "real" else None
        node_order = list(enumerate(nodes))
        timed_out_sessions: set[str] = set()
        strategy = self.shared.get("review_strategy") or self.shared.get("live_trial")
        try:
            for position, (index, node) in enumerate(node_order):
                connection = self.runtime.store.connection(node.connection_id)
                active_id = credential_id or connection["active_credential"]
                metadata = self.runtime.store.credential_metadata(active_id) if active_id else {}
                catalog = self.runtime.store.state(f"catalog:{active_id}", {})
                info: dict = next(
                    (m for m in catalog.get("models", []) if m["id"] == node.model), {}
                )
                configured_effort = node.reasoning_effort
                if (
                    mode == "real"
                    and self.shared.get("compact_report")
                    and self.scenario == "walkthrough"
                    and connection["provider"] == "codex-cli"
                    and node.model in {"gpt-6.1-sol", "gpt-6.2-sol"}
                    and configured_effort in {"high", "xhigh", "max"}
                    and (not info.get("reasoning_efforts") or "medium" in info["reasoning_efforts"])
                ):
                    node = node.model_copy(update={"reasoning_effort": "medium"})
                incompatible = ""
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
                    info.get("reasoning_efforts")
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
                        "connection_id": node.connection_id,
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
                    started = time.monotonic()
                    if incompatible or not connection["enabled"]:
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
                        or (metadata.get("status") == "auth_blocked" and not credential_id)
                    ):
                        step.update(
                            result="skipped",
                            cause="auth",
                            action="Reconnect the account or rotate the credential",
                        )
                        break
                    quota_scope = quota_key(connection["provider"], node.model)
                    cooldown = self.runtime.store.state(f"quota:{active_id}:{quota_scope}", {})
                    if mode == "real" and cooldown.get("until", 0) > time.time():
                        step.update(
                            result="skipped",
                            cause="quota",
                            action="Wait for the quota to reset",
                            retry_at=cooldown["until"],
                            reset_at=cooldown.get("reset_at"),
                        )
                        break
                    if (
                        worker is not None
                        and position < len(nodes)
                        and self.runtime.worker_connection_busy(node.connection_id, worker)
                        and any(
                            self.runtime.worker_connection_free(other.connection_id)
                            and self.runtime._node_available(
                                self.runtime.store.connection(other.connection_id), other.model
                            )
                            for other in nodes[index + 1 :]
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
                    self.last_provider = "primary" if index == 0 else "fallback"
                    self.shared["fallback"] |= index > 0
                    for key, value in (
                        ("models", node.model),
                        ("providers", connection["provider"]),
                    ):
                        if value not in self.shared[key]:
                            self.shared[key].append(value)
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
                            )
                            if step.get("session_mode") != "shared":
                                await self.runtime.broker.health(active_id, "ready")
                            self.runtime.store.set_state(
                                f"access:{active_id}:{node.model}:{node.reasoning_effort}",
                                {"status": "verified", "checked_at": time.time()},
                            )
                        step.update(
                            result="success",
                            phase="finished",
                            duration_ms=int((time.monotonic() - started) * 1000),
                        )
                        self.shared["last_success_provider"] = connection["provider"]
                        self.shared["last_success_model"] = node.model
                        run["status"] = "success"
                        return result
                    except asyncio.CancelledError:
                        step.update(result="cancelled", phase="finished", cause="cancelled")
                        raise
                    except Exception as error:
                        cause, action = classify(error)
                        step.update(result="failed", phase="finished", cause=cause, action=action)
                        if mode == "real":
                            if cause == "auth":
                                await self.runtime.broker.health(active_id, "auth_blocked")
                            elif cause == "quota":
                                self.runtime.store.set_state(
                                    f"access:{active_id}:{node.model}:{node.reasoning_effort}",
                                    {"status": "quota", "checked_at": time.time()},
                                )
                                cursor: BaseException | None = error
                                retry_at, reset_at = time.time() + 30, None
                                visited: set[int] = set()
                                while cursor is not None and id(cursor) not in visited:
                                    visited.add(id(cursor))
                                    retry_at = getattr(cursor, "retry_at", retry_at)
                                    reset_at = getattr(cursor, "reset_at", reset_at)
                                    cursor = cursor.__cause__ or cursor.__context__
                                self.runtime.store.set_state(
                                    f"quota:{active_id}:{quota_scope}",
                                    {
                                        "until": reset_at or retry_at,
                                        "reset_at": reset_at,
                                        "cause": "quota",
                                    },
                                )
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
