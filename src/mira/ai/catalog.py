"""Per-credential discovery. Listed models are never labelled access-verified."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from mira.ai.store import AIStore, ConflictError, Vault
from mira.llm.codex_cli import _SAFE_ENV_KEYS, CodexCLIProvider

logger = logging.getLogger(__name__)
CODEX_CATALOG_TTL = 3600
CLAUDE_CATALOG_TTL = 24 * 3600
CODEX_CATALOG_POLL_INTERVAL = 300


def _codex_catalog_due(catalog: dict, version: str, now: float) -> bool:
    if catalog.get("client_version") != version:
        return True
    interval = CODEX_CATALOG_POLL_INTERVAL if catalog.get("cause") else CODEX_CATALOG_TTL
    return now - (catalog.get("last_attempt_at") or 0) >= interval


def catalog_ttl(catalog: dict) -> int:
    return (
        CLAUDE_CATALOG_TTL if catalog.get("discovery") == "claude:initialize" else CODEX_CATALOG_TTL
    )


def _due(provider: str, catalog: dict, now: float) -> bool:
    if provider == "codex-cli":
        return _codex_catalog_due(catalog, os.environ.get("MIRA_CODEX_CLI_VERSION", ""), now)
    if catalog.get("cause"):
        return now - (catalog.get("last_attempt_at") or 0) >= CODEX_CATALOG_POLL_INTERVAL
    return (
        catalog.get("discovery") != "claude:initialize"
        or now - (catalog.get("checked_at") or 0) >= CLAUDE_CATALOG_TTL
    )


async def refresh_due_codex_catalogs(store: AIStore) -> None:
    await refresh_due_catalogs(store, provider="codex-cli")


async def refresh_due_catalogs(store: AIStore, *, provider: str | None = None) -> None:
    """Refresh eligible native clients without waiting behind a review."""
    for connection in store.connections():
        if provider and provider != connection["provider"]:
            continue
        for credential_id in _catalog_accounts(store, connection):
            cached = store.state(f"catalog:{credential_id}", {})
            if not _due(connection["provider"], cached, time.time()):
                continue
            try:
                await discover(store, connection["id"], credential_id, automatic=True)
            except ConflictError:
                continue
            except ValueError as error:
                # A session can be removed, rotated, or temporarily inaccessible.
                logger.warning("Automatic model catalog refresh skipped: %s", type(error).__name__)


def _catalog_accounts(store: AIStore, connection: dict) -> list[str]:
    active = connection["active_credential"]
    if (
        connection["provider"] not in {"codex-cli", "claude-cli"}
        or not connection["enabled"]
        or not active
    ):
        return []
    mode = store.credential_auth_mode(active)
    return [
        entry["id"]
        for entry in store.routing_credentials(connection["id"])
        if entry["id"] == active or (mode == "session" and entry["auth_mode"] == mode)
    ]


async def maintain_catalogs(store: AIStore) -> None:
    while True:
        try:
            await refresh_due_catalogs(store)
        except Exception as error:
            logger.warning("Automatic model catalog refresh failed: %s", type(error).__name__)
        await asyncio.sleep(CODEX_CATALOG_POLL_INTERVAL)


@asynccontextmanager
async def codex_app_server(
    auth: dict, persist: Callable[[dict], None] | None, *, timeout: int = 45
) -> AsyncIterator[Callable[[str, dict], Awaitable[dict]]]:
    with tempfile.TemporaryDirectory(prefix="mira-catalog-") as temporary:
        home = Path(temporary)
        CodexCLIProvider._write_auth(home / "auth.json", auth)
        env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}
        env.update(HOME=temporary, CODEX_HOME=temporary)
        process = await asyncio.create_subprocess_exec(
            "codex",
            "app-server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=temporary,
            env=env,
            start_new_session=True,
            limit=4 * 1024 * 1024,
        )

        stdin, stdout = process.stdin, process.stdout
        assert stdin is not None and stdout is not None

        identifier = 0

        async def request(method: str, params: dict) -> dict:
            nonlocal identifier
            identifier += 1
            stdin.write(
                (json.dumps({"id": identifier, "method": method, "params": params}) + "\n").encode()
            )
            await stdin.drain()
            while line := await stdout.readline():
                response = json.loads(line)
                if response.get("id") == identifier:
                    if "error" in response:
                        raise ValueError("Codex could not complete the request")
                    return response.get("result", {})
            raise ValueError("The Codex client exited before sending a response")

        try:
            async with asyncio.timeout(timeout):
                await request(
                    "initialize",
                    {
                        "clientInfo": {"name": "mira", "version": "0.8.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                stdin.write(b'{"method":"initialized","params":{}}\n')
                await stdin.drain()
                yield request
        finally:
            await CodexCLIProvider._terminate_process_tree(process)
            if persist is not None:
                refreshed = CodexCLIProvider._read_auth(home / "auth.json")
                if refreshed and refreshed != auth:
                    persist(refreshed)


async def codex_models(secret: dict, persist: Callable[[dict], None]) -> list[dict]:
    auth = secret.get("auth") or {"OPENAI_API_KEY": secret["api_key"]}
    async with codex_app_server(auth, persist if secret.get("auth") else None) as request:
        models, cursor = [], None
        while True:
            result = await request(
                "model/list",
                {"cursor": cursor, "limit": 100, "includeHidden": False},
            )
            for item in result.get("data", []):
                model_id = item.get("model") or item.get("id")
                if model_id:
                    models.append(
                        {
                            "id": model_id,
                            "name": item.get("displayName", model_id),
                            "reasoning_efforts": [
                                e["reasoningEffort"]
                                for e in item.get("supportedReasoningEfforts", [])
                            ],
                            "source": "codex:model/list",
                            "status": "listed",
                        }
                    )
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return models


def claude_native_models(models: list) -> list[dict]:
    """Keep resolved native IDs, never prose, aliases or account data."""
    found: dict[str, dict] = {}
    for item in models:
        if not isinstance(item, dict):
            continue
        value = item.get("resolvedModel") or item.get("value")
        if not isinstance(value, str):
            continue
        identifier = value.removesuffix("[1m]")
        if not re.fullmatch(r"claude-[a-z0-9][a-z0-9.-]{0,119}", identifier):
            continue
        entry = found.setdefault(
            identifier,
            {
                "id": identifier,
                "name": identifier,
                "source": "claude:initialize",
                "status": "listed",
            },
        )
        if value.endswith("[1m]"):
            entry["context_window"] = 1_000_000
    return list(found.values())


def curated(provider: str) -> list[dict]:
    from mira.llm import registry

    ids = list(registry.all_models())
    if provider == "claude-cli":
        ids = [m for m in ids if m.startswith("anthropic/")]
        ids = list(
            dict.fromkeys(
                [
                    *ids,
                    "anthropic/claude-fable-5-1",
                    "anthropic/claude-opus-5-5",
                    "anthropic/claude-sonnet-5-5",
                    "anthropic/claude-haiku-5-5",
                ]
            )
        )
    elif provider == "codex-cli":
        ids = ["gpt-6.1-sol", "gpt-6-astra", "gpt-6.1-terra", "gpt-5.6-sol"]
    elif provider == "bedrock":
        # OpenRouter IDs are not valid Bedrock IDs. Discovery remains available
        # with AWS credentials; imported flows preserve their original IDs.
        ids = []
    models = [
        {
            "id": m.split("/", 1)[-1] if provider in {"codex-cli", "claude-cli"} else m,
            "name": m,
            "source": "registry",
            "status": "unverified",
        }
        for m in ids
    ]
    for model in models:
        identifier = model["id"].replace(".", "-")
        if provider == "claude-cli":
            if identifier.startswith(
                (
                    "claude-fable-5",
                    "claude-opus-4-7",
                    "claude-opus-4-8",
                    "claude-opus-5",
                    "claude-sonnet-5",
                    "claude-haiku-5-5",
                )
            ):
                model["context_window"] = 1_000_000
            elif identifier.startswith("claude-haiku-4-5"):
                model["context_window"] = 200_000
        elif provider == "codex-cli" and identifier == "gpt-6-1-sol":
            # Keep the supported ceiling separate from the native default.
            model["context_window"] = 1_050_000
            model["default_context_window"] = 500_000
    return models


def _catalog_connection(
    store: AIStore, connection_id: str, credential_id: str | None
) -> tuple[dict, str]:
    connection = store.connection(connection_id)
    if credential_id and store.credential_metadata(credential_id)["connection_id"] != connection_id:
        raise ValueError("This session does not belong to this connection")
    return connection, credential_id or connection["active_credential"]


def catalog_view(store: AIStore, connection_id: str, credential_id: str | None = None) -> dict:
    """Keep discovery and proven access separate, including unlisted working models."""
    from mira.ai.runtime import quota_key

    connection, credential_id = _catalog_connection(store, connection_id, credential_id)
    provider = connection["provider"]
    result = store.state(
        f"catalog:{credential_id}",
        {"models": curated(provider), "status": "unverified", "checked_at": None},
    )

    def model_id(value: str) -> str:
        if provider == "claude-cli":
            value = value.removeprefix("anthropic/")
            return re.sub(r"^(claude-[a-z0-9-]+-\d+)\.(\d+)$", r"\1-\2", value)
        return value

    # Older native clients may omit a model that accepts real requests. Registry
    # entries remain explicitly unverified; discovery never erases probe evidence.
    registry = curated(provider) if provider in {"claude-cli", "codex-cli"} else []
    models = {}
    for item in [*registry, *result["models"]]:
        identifier = model_id(item["id"])
        models[identifier] = {**models.get(identifier, {}), **item, "id": identifier, "access": {}}
    if credential_id:
        prefix = f"access:{credential_id}:"
        for key, value in store.rows(
            "SELECT id,data FROM ai_state WHERE id LIKE ?", (prefix + "%",)
        ):
            raw_model, effort = key[len(prefix) :].rsplit(":", 1)
            access = json.loads(value)
            if effort not in {"off", "low", "medium", "high", "xhigh", "max"}:
                continue
            identifier = model_id(raw_model)
            item = models.setdefault(
                identifier,
                {
                    "id": identifier,
                    "name": identifier,
                    "source": "diagnostic",
                    "status": "unverified",
                    "access": {},
                },
            )
            previous = item["access"].get(effort, {})
            if access.get("checked_at", 0) >= previous.get("checked_at", 0):
                item["access"][effort] = access
    for item in models.values():
        item["quota"] = store.state(f"quota:{credential_id}:{quota_key(provider, item['id'])}", {})
    return {**result, "models": list(models.values())}


async def discover(
    store: AIStore,
    connection_id: str,
    credential_id: str | None = None,
    *,
    automatic: bool = False,
) -> dict:
    connection, credential_id = _catalog_connection(store, connection_id, credential_id)
    if not credential_id:
        return {
            "models": curated(connection["provider"]),
            "checked_at": None,
            "status": "unverified",
        }
    vault = Vault(store)
    async with store.session_lock(credential_id, wait=not automatic):
        key = f"catalog:{credential_id}"
        cached = store.state(key, {})
        version = os.environ.get("MIRA_CODEX_CLI_VERSION", "")
        if automatic:
            # Recheck inside the lock in case another process refreshed or rotated it.
            connection = store.connection(connection_id)
            if credential_id not in _catalog_accounts(store, connection) or not _due(
                connection["provider"], cached, time.time()
            ):
                return cached
        secret, revision = vault.read(credential_id)
        provider = connection["provider"]
        try:
            if provider in {"codex-cli", "claude-cli"}:

                def persist(refreshed: dict) -> None:
                    nonlocal revision
                    if provider == "claude-cli":
                        auth = refreshed.get("claudeAiOauth") or {}
                        if not auth.get("accessToken") or (
                            secret.get("renewable") and not auth.get("refreshToken")
                        ):
                            return
                    secret["auth"] = refreshed
                    vault.update(credential_id, revision, secret)
                    revision += 1

                if provider == "codex-cli":
                    models = await codex_models(secret, persist)
                else:
                    from mira.ai.session_usage import _claude_account

                    account = await _claude_account(secret, persist)
                    models = claude_native_models(account.models)
                if not models:
                    raise ValueError("The native client did not return a model catalog")
            elif provider in {"openai", "responses"}:
                async with httpx.AsyncClient(timeout=20) as client:
                    response = await client.get(
                        connection["base_url"].rstrip("/") + "/models",
                        headers={"Authorization": "Bearer " + secret["api_key"]},
                    )
                    response.raise_for_status()
                    models = [
                        {
                            "id": m["id"],
                            "name": m.get("name", m["id"]),
                            "source": "api:models",
                            "status": "listed",
                            "context_window": m.get("context_length"),
                            "tools": "tools" in m["supported_parameters"]
                            if "supported_parameters" in m
                            else None,
                        }
                        for m in response.json().get("data", [])
                    ]
            elif provider == "bedrock":
                import boto3

                aws = secret["aws"]
                client = boto3.Session(
                    aws_access_key_id=aws["access_key_id"],
                    aws_secret_access_key=aws["secret_access_key"],
                    aws_session_token=aws.get("session_token"),
                    region_name=connection["region"],
                ).client("bedrock")
                result = await asyncio.to_thread(client.list_foundation_models)
                models = [
                    {
                        "id": m["modelId"],
                        "name": m["modelName"],
                        "source": "bedrock:models",
                        "status": "listed",
                    }
                    for m in result["modelSummaries"]
                    if "TEXT" in m.get("outputModalities", [])
                ]
            else:
                models = curated(provider)
            result = {
                "models": models,
                "checked_at": time.time(),
                "status": "listed",
            }
            if provider == "claude-cli":
                result["discovery"] = "claude:initialize"
        except ConflictError:
            raise
        except Exception:
            # Retain the last successful list if the provider is temporarily unavailable.
            result = {
                **(
                    cached
                    or {"models": curated(provider), "checked_at": None, "status": "unverified"}
                ),
                "cause": "catalog_unavailable",
            }
        result["last_attempt_at"] = time.time()
        if provider == "codex-cli":
            result["client_version"] = version
        if automatic:
            result["refresh_mode"] = "automatic"
        else:
            result.pop("refresh_mode", None)
        store.set_state(key, result)
        return result
