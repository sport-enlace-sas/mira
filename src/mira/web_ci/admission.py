"""Accept only a short-lived GitHub identity from the trusted reusable job."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

import jwt
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from mira.web_ci.queue import Queue, Run

REPO = "sport-enlace-sas/gannar-monorepo"
WORKFLOW = f"{REPO}/.github/workflows/mira-web.yml@refs/heads/dev"
ISSUER = "https://token.actions.githubusercontent.com"
keys = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", timeout=5)
SHA = r"^[a-f0-9]{40}$"


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(pattern=SHA)
    base: str = Field(pattern=SHA)


def verify(token: str, source: str, base: str) -> Run:
    # https://docs.github.com/en/actions/reference/security/oidc#oidc-token-claims
    if len(token) > 16384 or jwt.get_unverified_header(token).get("alg") != "RS256":
        raise ValueError("Invalid OIDC header")
    claims = jwt.decode(
        token,
        keys.get_signing_key_from_jwt(token).key,
        algorithms=["RS256"],
        audience="mira-web-ci",
        issuer=ISSUER,
        options={"require": ["exp", "iat", "run_id", "run_attempt"]},
    )
    ref = claims.get("ref", "")
    pr = re.fullmatch(r"refs/pull/([1-9][0-9]*)/merge", ref)
    required = {
        "repository": REPO,
        "repository_id": "1162929952",
        "repository_owner_id": "110053408",
        "event_name": "pull_request",
        "runner_environment": "github-hosted",
        "workflow_ref": f"{REPO}/.github/workflows/pr-quality-gate.yml@{ref}",
        "job_workflow_ref": WORKFLOW,
    }
    if (
        not pr
        or any(claims.get(k) != v for k, v in required.items())
        or claims.get("base_ref") not in ("dev", "refs/heads/dev")
        or not re.fullmatch(SHA, claims.get("sha", ""))
    ):
        raise ValueError("Unexpected GitHub context")
    return Run(
        int(claims["run_id"]), int(claims["run_attempt"]), int(pr[1]), source, base, claims["sha"]
    )


def matches(run: Run, pr: dict[str, Any]) -> bool:
    head, base = pr.get("head") or {}, pr.get("base") or {}
    return (
        pr.get("state") == "open"
        and pr.get("draft") is False
        and pr.get("merge_commit_sha") == run.revision
        and base.get("ref") == "dev"
        and head.get("sha") == run.source
        and base.get("sha") == run.base
        and all((ref.get("repo") or {}).get("full_name") == REPO for ref in (head, base))
    )


def mount(app: FastAPI, queue: Queue, current: Callable[[Run], Awaitable[bool | None]]) -> None:
    @app.post("/github/ci/web")
    async def reserve(request: Request, body: Revision) -> dict[str, str]:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401)
        try:
            run = await asyncio.to_thread(verify, header[7:], body.source, body.base)
        except (jwt.PyJWTError, ValueError, TypeError):
            raise HTTPException(401) from None
        state = await current(run)
        if state is None:
            # The protected caller polls queued. No database slot or runner
            # is allocated while GitHub still reports a pending reservation.
            return {"state": "queued"}
        if not state:
            return {"state": "superseded"}
        return {"state": await asyncio.to_thread(queue.enqueue, run)}
