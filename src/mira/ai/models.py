"""Public, secret-free contracts for AI administration."""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

PERMISSIONS = ("ai.view", "ai.credentials.manage", "ai.flows.manage", "ai.diagnostics.run")
SCENARIOS = {
    "review": "PR review",
    "security": "Security",
    "indexing": "Indexing",
    "walkthrough": "Walkthrough",
    "summary": "Summaries",
    "self_critique": "Self-critique",
    "fix_verification": "Fix verification",
    "conversation": "Conversations",
    "thread_reply": "Thread replies",
    "learning": "Learning",
    "dependencies": "Dependencies",
    "overlap": "PR overlap analysis",
}


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    provider: Literal["claude-cli", "codex-cli", "openai", "responses", "bedrock"]
    base_url: str = "https://api.openai.com/v1"
    region: str = "us-east-1"
    enabled: bool = True

    @model_validator(mode="after")
    def safe_endpoint(self) -> ConnectionInput:
        from mira.config import LLMConfig

        parts = urlsplit(self.base_url)
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("Use an endpoint without credentials, a query string, or a fragment")
        LLMConfig(base_url=self.base_url)
        return self


class CredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["api_key", "session", "oauth_token", "aws"]
    # Only accepted in request bodies; never included in response DTOs or audit events.
    secret: dict | str = Field(repr=False)


class SessionSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    monthly_amount: str | None = Field(default=None, pattern=r"^[0-9]{1,7}(?:\.[0-9]{1,2})?$")
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")


class FlowNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=120)
    connection_id: str
    model: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_./:@+-]+$")
    reasoning_effort: Literal["off", "low", "medium", "high", "xhigh", "max"] = "off"
    timeout: int = Field(default=120, ge=1, le=7200)
    retries: int = Field(default=0, ge=0, le=10)
    # Explicit capability budget, also validated against discovered limits.
    context_window: int = Field(default=120000, ge=1024)
    routing_profile: Literal["any", "routine", "deep"] = "any"
    position: dict[str, float] = Field(default_factory=dict)


class FlowEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str
    target: str


class FlowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    routing: Literal["ordered", "adaptive"] = "ordered"
    nodes: list[FlowNode] = Field(min_length=1)
    edges: list[FlowEdge]
    expected_version: int = Field(default=0, ge=0)

    def ordered_nodes(self) -> list[FlowNode]:
        nodes = {n.id: n for n in self.nodes}
        if len(nodes) != len(self.nodes) or len(self.edges) != len(nodes) - 1:
            raise ValueError("The flow must form a single connected chain")
        outgoing: dict[str, str] = {}
        incoming: set[str] = set()
        for edge in self.edges:
            if (
                edge.source not in nodes
                or edge.target not in nodes
                or edge.source in outgoing
                or edge.target in incoming
            ):
                raise ValueError("The flow cannot have branches or disconnected nodes")
            outgoing[edge.source] = edge.target
            incoming.add(edge.target)
        roots = set(nodes) - incoming
        if len(roots) != 1:
            raise ValueError("The flow must have one starting node and no cycles")
        current = roots.pop()
        ordered: list[FlowNode] = []
        seen: set[str] = set()
        while current not in seen:
            seen.add(current)
            ordered.append(nodes[current])
            if current not in outgoing:
                break
            current = outgoing[current]
        if len(ordered) != len(nodes):
            raise ValueError("The flow cannot contain cycles or disconnected nodes")
        return ordered

    @model_validator(mode="after")
    def linear(self) -> FlowInput:
        self.ordered_nodes()
        return self


class DiagnosticInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["simulation", "real"] = "simulation"
    flow_id: str | None = None
    scenario: str | None = None
    connection_id: str | None = None
    credential_id: str | None = None
    model: str | None = None
    reasoning_effort: Literal["off", "low", "medium", "high", "xhigh", "max"] = "off"
    faults: dict[str, Literal["quota", "auth", "timeout", "invalid", "success"]] = Field(
        default_factory=dict
    )
    action: Literal["connection", "model", "rotation", "flow"] = "flow"
    prompt: str | None = Field(default=None, max_length=1000, repr=False)

    @model_validator(mode="after")
    def session_prompt(self) -> DiagnosticInput:
        if self.scenario is not None and (
            self.scenario not in SCENARIOS or not self.flow_id or self.action != "flow"
        ):
            raise ValueError("Select a published flow and a review stage")
        if self.prompt is not None and (
            not self.prompt.strip()
            or self.action != "model"
            or self.mode != "real"
            or not self.connection_id
            or not self.credential_id
            or self.flow_id
        ):
            raise ValueError("Select a specific session and model to send a test message")
        return self
