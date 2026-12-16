"""Permission-checked dashboard API. All responses are secret-free projections."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from mira.ai.account_routing import assigned_review_profiles
from mira.ai.catalog import catalog_view, discover
from mira.ai.login import LoginManager
from mira.ai.models import (
    SCENARIOS,
    ConnectionInput,
    CredentialInput,
    DiagnosticInput,
    FlowInput,
    FlowNode,
    SessionSettingsInput,
)
from mira.ai.runtime import FlowExhaustedError, FlowProvider, configure
from mira.ai.session_usage import session_usage
from mira.ai.store import AIStore, ConflictError, Vault
from mira.config import LLMConfig

# Older runs stored system guidance as Spanish text. Only translate known generated
# fields in the response. The audit row and operator-defined flow and node names stay intact.
_LEGACY_RUN_ACTIONS = {
    "Revisar la espera por la sesión o elegir otra conexión": "Check the session wait time or choose another connection",
    "Revisar timeout o proveedor": "Check the timeout and provider status",
    "Elegir un modelo compatible con el contrato": "Choose a model that supports the required response format",
    "Elegir un modelo disponible para esta cuenta": "Choose a model this account can access",
    "Restaurar la clave y el respaldo del almacén": "Restore the vault key and backup",
    "Reconectar o rotar la credencial": "Reconnect the account or rotate the credential",
    "Esperar el reinicio de cuota o elegir otro modelo": "Wait for the quota to reset or choose another model",
    "Revisar el proveedor y la configuración": "Check the provider and configuration",
    "Dividir el lote antes de enviarlo a Codex": "Split the batch before sending it to Codex",
    "Esperar un turno de la sesión ocupada": "Wait for the busy session to become available",
    "Editar el nodo o habilitar la conexión": "Edit the node or enable the connection",
    "Esperar el reinicio de cuota": "Wait for the quota to reset",
    "Probar el siguiente nodo del mismo flujo": "Try the next node in this flow",
}
_LEGACY_CONTEXT_ACTION = re.compile(
    r"La solicitud requiere aproximadamente ([0-9]+) tokens y el nodo admite ([0-9]+)\. "
    r"Ajusta el contexto o elige otro modelo"
)


def _run_for_display(run: dict) -> dict:
    """Project a freshly decoded run without modifying its stored audit record."""
    for step in run.get("steps", []):
        action = step.get("action")
        if isinstance(action, str):
            if action in _LEGACY_RUN_ACTIONS:
                step["action"] = _LEGACY_RUN_ACTIONS[action]
            elif match := _LEGACY_CONTEXT_ACTION.fullmatch(action):
                required, supported = match.groups()
                step["action"] = (
                    f"The request needs about {required} tokens and the node supports {supported}. "
                    "Reduce the context or choose another model"
                )
        if (
            run.get("flow_id") == "diagnostic"
            and step.get("node_id") == "connection-test"
            and step.get("node_name") == "Prueba de conexión"
        ):
            step["node_name"] = "Connection test"
    return run


def get_store(db: Any) -> AIStore:
    if not hasattr(db, "_ai_store"):
        db._ai_store = AIStore(db)
    return db._ai_store


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except RequestValidationError as error:
                # FastAPI's default includes `input`, potentially the entire secret.
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": [
                            {"loc": e["loc"], "type": e["type"], "msg": "Invalid value"}
                            for e in error.errors()
                        ]
                    },
                )
            except ConflictError as error:
                return JSONResponse(status_code=409, content={"detail": str(error)})
            except ValueError as error:
                # Only our fixed validation messages cross this boundary.
                return JSONResponse(
                    status_code=400,
                    content={
                        "detail": str(error)
                        if not error.__cause__ and len(str(error)) < 200
                        else "Invalid AI configuration"
                    },
                )

        return handler


class LoginCode(BaseModel):
    code: str = Field(repr=False)


class PermissionsInput(BaseModel):
    permissions: list[str]


def create_ai_router(db: Any) -> APIRouter:
    store = get_store(db)
    runtime = configure(store)
    logins = LoginManager(store)
    tasks: dict[str, asyncio.Task] = {}
    task_results: dict[str, dict] = {}
    router = APIRouter(prefix="/api/ai", tags=["ai"], route_class=PrivateRoute)

    def require(permission: str):
        def check(request: Request) -> Any:
            user = getattr(request.state, "user", None)
            if user is None or permission not in store.permissions(user):
                raise HTTPException(403, "AI permission required")
            if request.method not in {"GET", "HEAD"} and request.headers.get("origin"):
                origin = urlsplit(request.headers["origin"])
                if origin.netloc != request.url.netloc and request.headers["origin"] not in {
                    "http://localhost:5173",
                    "http://localhost:3000",
                }:
                    raise HTTPException(403, "Origin not allowed")
            return user

        return check

    view = Depends(require("ai.view"))
    manage_credentials = Depends(require("ai.credentials.manage"))
    manage_flows = Depends(require("ai.flows.manage"))
    diagnostics = Depends(require("ai.diagnostics.run"))

    @router.get("/status")
    def status(user: Any = view) -> dict:
        return {
            "mode": "managed" if runtime.managed() else "legacy",
            "permissions": store.permissions(user),
            "scenarios": SCENARIOS,
            "key_present": (store.root / "vault.key").is_file(),
        }

    @router.get("/connections")
    def connections(response: Response, user: Any = view) -> list[dict]:
        response.headers["Cache-Control"] = "private, no-store"
        result = []
        for connection in store.connections():
            credentials = store.credentials(connection["id"], include_account=True)
            assigned = assigned_review_profiles(store, connection)
            for entry in credentials:
                if entry["id"] in assigned:
                    entry["assigned_to_reviews"] = True
            result.append({**connection, "credentials": credentials})
        return result

    @router.post("/connections")
    def create_connection(body: ConnectionInput, user: Any = manage_credentials) -> dict:
        return {"id": store.save_connection(body.model_dump(), user.id)}

    @router.put("/connections/{connection_id}")
    def update_connection(
        connection_id: str, body: ConnectionInput, user: Any = manage_credentials
    ) -> dict:
        store.connection(connection_id)
        return {"id": store.save_connection(body.model_dump(), user.id, connection_id)}

    @router.delete("/connections/{connection_id}", status_code=204)
    async def delete_connection(connection_id: str, user: Any = manage_credentials) -> None:
        try:
            async with asyncio.timeout(2), store.session_lock("login:" + connection_id):
                store.delete_connection(connection_id, user.id)
        except TimeoutError:
            raise ConflictError("A sign-in is in progress for this connection") from None

    @router.post("/connections/{connection_id}/credentials")
    def stage(connection_id: str, body: CredentialInput, user: Any = manage_credentials) -> dict:
        return {"id": Vault(store).stage(connection_id, body.kind, body.secret, user.id)}

    @router.post("/connections/{connection_id}/credentials/{credential_id}/activate")
    def activate_credential(
        connection_id: str, credential_id: str, user: Any = manage_credentials
    ) -> dict:
        store.prefer_credential(connection_id, credential_id, user.id)
        return {"ok": True}

    @router.put("/connections/{connection_id}/credentials/{credential_id}/settings")
    def session_settings(
        connection_id: str,
        credential_id: str,
        body: SessionSettingsInput,
        user: Any = manage_credentials,
    ) -> dict:
        store.save_session_settings(connection_id, credential_id, body.model_dump(), user.id)
        return {"ok": True}

    @router.delete("/connections/{connection_id}/credentials/{credential_id}", status_code=204)
    async def delete_credential(
        connection_id: str, credential_id: str, user: Any = manage_credentials
    ) -> None:
        try:
            async with asyncio.timeout(2), store.session_lock(credential_id):
                store.delete_credential(connection_id, credential_id, user.id)
        except TimeoutError:
            raise ConflictError(
                "This session is in use. Try deleting it after it finishes."
            ) from None

    @router.get("/connections/{connection_id}/credentials/{credential_id}/usage")
    async def credential_usage(
        connection_id: str, credential_id: str, response: Response, user: Any = view
    ) -> dict:
        response.headers["Cache-Control"] = "private, no-store"
        return await session_usage(store, connection_id, credential_id)

    @router.get("/connections/{connection_id}/models")
    def models(connection_id: str, credential_id: str | None = None, user: Any = view) -> dict:
        return catalog_view(store, connection_id, credential_id)

    @router.post("/connections/{connection_id}/models/refresh")
    async def refresh_models(
        connection_id: str, credential_id: str | None = None, user: Any = diagnostics
    ) -> dict:
        await discover(store, connection_id, credential_id)
        store.audit(user.id, "catalog.refreshed", connection_id)
        return catalog_view(store, connection_id, credential_id)

    @router.post("/connections/{connection_id}/login")
    async def start_login(connection_id: str, user: Any = manage_credentials) -> dict:
        return await logins.start(connection_id, user.id)

    @router.get("/logins/{login_id}")
    def login_status(login_id: str, user: Any = manage_credentials) -> dict:
        return logins.public(login_id, user.id)

    @router.get("/connections/{connection_id}/login")
    def resume_login(connection_id: str, user: Any = manage_credentials) -> dict | None:
        store.connection(connection_id)
        return logins.latest(connection_id, user.id)

    @router.post("/logins/{login_id}/code")
    async def login_code(login_id: str, body: LoginCode, user: Any = manage_credentials) -> dict:
        return await logins.submit(login_id, user.id, body.code)

    @router.delete("/logins/{login_id}")
    async def cancel_login(login_id: str, user: Any = manage_credentials) -> dict:
        await logins.cancel(login_id, user.id)
        return {"ok": True}

    @router.get("/flows")
    def flows(user: Any = view) -> list[dict]:
        return store.flows()

    @router.get("/flows/{flow_id}")
    def flow(flow_id: str, version: int | None = None, user: Any = view) -> dict:
        return store.flow(flow_id, version)

    @router.get("/flows/{flow_id}/versions")
    def flow_versions(flow_id: str, user: Any = view) -> list[int]:
        return [
            r[0]
            for r in store.rows(
                "SELECT version FROM ai_flow_versions WHERE flow_id=? ORDER BY version DESC",
                (flow_id,),
            )
        ]

    @router.post("/flows")
    def create_flow(body: FlowInput, user: Any = manage_flows) -> dict:
        return {"id": store.publish(body, user.id)}

    @router.put("/flows/{flow_id}")
    def publish_flow(flow_id: str, body: FlowInput, user: Any = manage_flows) -> dict:
        return {"id": store.publish(body, user.id, flow_id)}

    @router.get("/assignments")
    def assignments(user: Any = view) -> dict:
        return store.assignments()

    @router.put("/assignments")
    def assign(body: dict[str, str], user: Any = manage_flows) -> dict:
        store.assign(body, user.id)
        return {"ok": True}

    async def run_diagnostic(body: DiagnosticInput, actor: int) -> dict:
        credential_id = body.credential_id
        expected_active = (
            store.connection(body.connection_id)["active_credential"]
            if body.connection_id
            else None
        )
        if body.flow_id:
            target = store.flow(body.flow_id)
        elif body.connection_id:
            connection = store.connection(body.connection_id)
            credential_id = credential_id or connection["active_credential"]
            if (
                credential_id
                and store.credential_metadata(credential_id)["connection_id"] != body.connection_id
            ):
                raise ValueError("This session does not belong to this connection")
            model = body.model or (
                "gpt-6.1-sol"
                if connection["provider"] == "codex-cli"
                else "claude-haiku-4-5"
                if connection["provider"] == "claude-cli"
                else ""
            )
            if not model:
                raise ValueError("Select a model to test the connection")
            target = FlowInput(
                name="Connection test",
                nodes=[
                    FlowNode.model_validate(
                        {
                            "id": "connection-test",
                            "name": "Connection test",
                            "connection_id": connection["id"],
                            "model": model,
                            "reasoning_effort": body.reasoning_effort,
                            "timeout": 120,
                        }
                    )
                ],
                edges=[],
            ).model_dump()
        else:
            raise ValueError("Select a connection or a flow")
        probe = FlowProvider(
            runtime,
            LLMConfig(max_tokens=512 if body.prompt else 4096),
            body.scenario or "diagnostic",
            {},
        )
        output = None
        try:
            if body.prompt:
                output = await probe._call(
                    "complete",
                    [{"role": "user", "content": body.prompt}],
                    flow=target,
                    mode=body.mode,
                    faults=body.faults,
                    credential_id=credential_id,
                    json_mode=False,
                )
            else:
                await probe._call(
                    "complete_with_tools",
                    [{"role": "user", "content": 'Return only this JSON: {"ok": true}'}],
                    flow=target,
                    mode=body.mode,
                    faults=body.faults,
                    credential_id=credential_id,
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                "name": "mira_connection_probe",
                                "description": "Return a valid health result",
                                "parameters": {
                                    "type": "object",
                                    "properties": {"ok": {"type": "boolean", "const": True}},
                                    "required": ["ok"],
                                    "additionalProperties": False,
                                },
                            },
                        }
                    ],
                )
        except FlowExhaustedError as error:
            result = json.loads(
                store.rows("SELECT data FROM ai_runs WHERE id=?", (error.run_id,))[0][0]
            )
        else:
            result = json.loads(
                store.rows("SELECT data FROM ai_runs WHERE id=?", (probe.last_run_id,))[0][0]
            )
            if isinstance(output, str):
                # Return the output to this request only, never to review history.
                result["output"] = output[:4000]
        if (
            body.action == "rotation"
            and result["status"] == "success"
            and body.mode == "real"
            and body.connection_id
            and credential_id
        ):
            async with store.session_lock(credential_id):
                Vault(store).activate(body.connection_id, credential_id, actor, expected_active)
        store.audit(actor, "diagnostic." + body.mode, result["id"])
        return result

    @router.post("/diagnostics")
    async def diagnostic(body: DiagnosticInput, user: Any = diagnostics) -> dict:
        if body.action == "rotation" and "ai.credentials.manage" not in store.permissions(user):
            raise HTTPException(403, "Credential rotation permission required")
        return await run_diagnostic(body, user.id)

    @router.post("/diagnostics/start")
    async def start_diagnostic(body: DiagnosticInput, user: Any = diagnostics) -> dict:
        from mira.ai.store import new_id

        if body.action == "rotation" and "ai.credentials.manage" not in store.permissions(user):
            raise HTTPException(403)
        identifier = new_id()
        task_results[identifier] = {"id": identifier, "status": "running", "actor": user.id}

        async def perform() -> None:
            try:
                result = await run_diagnostic(body, user.id)
                task_results[identifier].update(status=result["status"], result=result)
            except asyncio.CancelledError:
                task_results[identifier]["status"] = "cancelled"
                raise
            except Exception:
                task_results[identifier].update(
                    status="failed", error="The diagnostic could not be completed"
                )

        tasks[identifier] = asyncio.create_task(perform())
        return task_results[identifier]

    @router.get("/diagnostics/{diagnostic_id}")
    def diagnostic_status(diagnostic_id: str, user: Any = diagnostics) -> dict:
        result = task_results.get(diagnostic_id)
        if not result or result["actor"] != user.id:
            raise HTTPException(404)
        return result

    @router.delete("/diagnostics/{diagnostic_id}")
    async def cancel_diagnostic(diagnostic_id: str, user: Any = diagnostics) -> dict:
        diagnostic_status(diagnostic_id, user)
        tasks[diagnostic_id].cancel()
        return {"ok": True}

    @router.get("/runs")
    def runs(job_id: str | None = None, user: Any = view) -> list[dict]:
        return [_run_for_display(row) for row in store.runs(job_id)]

    @router.get("/runs/{run_id}")
    def run(run_id: str, user: Any = view) -> dict:
        rows = store.rows("SELECT data FROM ai_runs WHERE id=?", (run_id,))
        if not rows:
            raise HTTPException(404)
        return _run_for_display(json.loads(rows[0][0]))

    @router.post("/activate")
    async def activate(user: Any = manage_flows) -> dict:
        if not user.is_admin:
            raise HTTPException(403, "Only an administrator can enable database-managed mode")
        async with store.session_lock("runtime-activation"):
            runtime.activate(user.id)
        return {"ok": True}

    @router.post("/migration/prepare")
    async def migrate(user: Any = manage_credentials) -> dict:
        from mira.ai.migration import prepare

        if not user.is_admin:
            raise HTTPException(403)
        if runtime.managed():
            raise HTTPException(409, "Database-managed configuration is already active")
        return await prepare(store, user.id)

    @router.put("/users/{user_id}/permissions")
    def permissions(user_id: int, body: PermissionsInput, user: Any = view) -> dict:
        if not user.is_admin:
            raise HTTPException(403, "Only an administrator can delegate permissions")
        store.grant(user_id, body.permissions, user.id)
        return {"ok": True, "permissions": body.permissions}

    @router.get("/audit")
    def audit(user: Any = view) -> list[dict]:
        return [
            {"id": r[0], "created_at": r[1], "actor": r[2], "action": r[3], "resource": r[4]}
            for r in store.rows(
                "SELECT id,created_at,actor,action,resource FROM ai_audit ORDER BY created_at DESC LIMIT 200"
            )
        ]

    return router
