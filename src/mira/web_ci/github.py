"""Just-in-time GitHub runner registration, restricted to a single trusted workflow."""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from mira.web_ci.admission import WORKFLOW
from mira.web_ci.queue import Run

API = "https://api.github.com/orgs/sport-enlace-sas/actions"


class Runners:
    def __init__(
        self, client: httpx.AsyncClient, token: str | Callable[[], Awaitable[str]]
    ) -> None:
        self.client = client
        self.token = token

    async def headers(self) -> dict[str, str]:
        token = self.token if isinstance(self.token, str) else await self.token()
        return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}

    async def group(self) -> int:
        # https://docs.github.com/en/rest/actions/self-hosted-runner-groups
        r = await self.client.get(API + "/runner-groups?per_page=100", headers=await self.headers())
        groups = r.raise_for_status().json()["runner_groups"]
        allowed = [
            g
            for g in groups
            if g["name"] == "mira-web"
            and g.get("visibility") == "selected"
            and g.get("restricted_to_workflows") is True
            and g.get("selected_workflows") == [WORKFLOW]
            and g.get("allows_public_repositories") is False
            and not g.get("inherited")
        ]
        if len(allowed) != 1:
            raise RuntimeError("Missing restricted mira-web runner group")
        group_id = int(allowed[0]["id"])
        response = await self.client.get(
            API + f"/runner-groups/{group_id}/repositories", headers=await self.headers()
        )
        repos = response.raise_for_status().json()
        if repos["total_count"] != 1 or repos["repositories"][0]["id"] != 1162929952:
            raise RuntimeError("Unexpected mira-web runner scope")
        return group_id

    async def jit(self, run: Run, group: int) -> tuple[int, str]:
        # https://docs.github.com/en/rest/actions/self-hosted-runners#create-configuration-for-a-just-in-time-runner-for-an-organization
        r = await self.client.post(
            API + "/runners/generate-jitconfig",
            headers=await self.headers(),
            json={
                "name": run.label,
                "runner_group_id": group,
                "labels": [run.label],
                "work_folder": "_work",
            },
        )
        data = r.raise_for_status().json()
        return int(data["runner"]["id"]), str(data["encoded_jit_config"])

    async def status(self, runner: int) -> dict[str, Any] | None:
        r = await self.client.get(API + f"/runners/{runner}", headers=await self.headers())
        return None if r.status_code == 404 else r.raise_for_status().json()

    async def lookup(self, run: Run) -> int | None:
        response = await self.client.get(
            API + "/runners",
            headers=await self.headers(),
            params={"name": run.label, "per_page": 100},
        )
        body = response.raise_for_status().json()
        ids = [
            int(item["id"])
            for item in body["runners"]
            if item["name"] == run.label
            and any(label["name"] == run.label for label in item["labels"])
        ]
        if len(ids) > 1 or body["total_count"] > len(body["runners"]):
            raise RuntimeError("Ambiguous JIT registration")
        return ids[0] if ids else None

    async def remove(self, runner: int) -> None:
        r = await self.client.delete(API + f"/runners/{runner}", headers=await self.headers())
        if r.status_code != 404:
            r.raise_for_status()
