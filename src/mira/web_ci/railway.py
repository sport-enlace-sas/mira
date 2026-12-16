"""Railway Sandbox lifecycle. Project token only, no inherited service variables."""

import os
import time
from typing import Any
from urllib.parse import urlparse

import httpx

# https://docs.railway.com/sandboxes#pricing and /sandboxes/http-api
# 24 vCPU and 24 GB at full use cost < USD 1.01 for 30 min. The guest stops
# the runner if the interface counter reaches 1 GB. A USD 1.75 reservation is never recycled.
BACKBOARD = "https://backboard.railway.com"
# Project admin credentials never enter the guest. Do not give the runner sudo,
# access to the Docker group, or a second job. Require a readable egress counter.
BOOTSTRAP = r"""
set -eu
test "$(id -u)" = 0
test "$(uname -m)" = x86_64
export DEBIAN_FRONTEND=noninteractive
# Railway's Linux kernel lacks CONFIG_NET_SCHED. Monitor the network device
# from the supervisor, outside the unprivileged runner and its process tree.
iface=$(ip -4 route show default | awk 'NR == 1 {print $5}')
meter=/sys/class/net/$iface/statistics/tx_bytes
test -n "$iface" && test -r "$meter" || exit 1
# The standard Ubuntu image does not include ICU, required by Runner.Listener.
icu=$(apt-cache search '^libicu[0-9]+$' | awk 'NR==1 {print $1}')
if test -z "$icu"; then
  apt-get update -qq
  icu=$(apt-cache search '^libicu[0-9]+$' | awk 'NR==1 {print $1}')
fi
test -n "$icu"
# actions/cache uses zstd on Linux when available. Only ICU is required by the runner.
apt-get install --no-install-recommends -y -qq "$icu" zstd || apt-get install --no-install-recommends -y -qq "$icu"
useradd --create-home --shell /bin/bash miraweb
cd /home/miraweb
curl -fsSL --max-time 90 -o runner.tgz https://github.com/actions/runner/releases/download/v2.339.0/actions-runner-linux-x64-2.339.0.tar.gz
echo 'f0838d46be1acab720e7d01fdb60ff7b3b5b6c763c3de9d045aadfcbbb4a1599  runner.tgz' | sha256sum -c -
runuser -u miraweb -- tar xzf runner.tgz
rm runner.tgz
command -v git >/dev/null
command -v setpriv >/dev/null
command -v pkill >/dev/null
if test -S /var/run/docker.sock && runuser -u miraweb -- test -w /var/run/docker.sock; then
  exit 1
fi
timeout -k 10s 22m runuser -u miraweb -- setpriv --no-new-privs env -i HOME=/home/miraweb USER=miraweb PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 ./run.sh --jitconfig "$JIT_CONFIG" &
pid=$!
unset JIT_CONFIG
while kill -0 "$pid" 2>/dev/null; do
  if ! test "$(cat "$meter")" -lt 1000000000; then
    pkill -KILL -u miraweb || true
    exit 1
  fi
  sleep 1
done
wait "$pid"
"""


class Railway:
    def __init__(self, client: httpx.AsyncClient, project_token: str) -> None:
        self.client = client
        self.headers = {"Project-Access-Token": project_token}
        self.environment = os.getenv("RAILWAY_ENVIRONMENT_ID")
        self.session: tuple[str, str, str, float] | None = None

    async def graphql(self, query: str, **variables: Any) -> dict[str, Any]:
        # https://github.com/railwayapp/railway-ts-sdk/blob/main/src/graphql/operations/sandbox.graphql
        r = await self.client.post(
            BACKBOARD + "/graphql/v2",
            headers=self.headers,
            json={"query": query, "variables": variables},
        )
        body = r.raise_for_status().json()
        if body.get("errors") or not body.get("data"):
            raise RuntimeError("Railway rejected sandbox operation")
        return body["data"]

    async def live(self) -> dict[str, str]:
        response = await self.graphql(
            """
            query($env:String!) {sandboxes(environmentId:$env,first:100) {
              edges {node {id status}} pageInfo {hasNextPage}
            }}""",
            env=self.environment,
        )
        page = response["sandboxes"]
        if page["pageInfo"]["hasNextPage"]:
            raise RuntimeError("Cannot confirm sole sandbox")
        return {
            e["node"]["id"]: e["node"]["status"]
            for e in page["edges"]
            if e["node"]["status"] != "DESTROYED"
        }

    async def empty(self) -> bool:
        return not await self.live()

    async def create(self) -> str:
        # Never replay this mutation on a timeout. The queue remains in creating.
        data = await self.graphql(
            """
            mutation($input:SandboxCreateInput!){sandboxCreate(input:$input){id}}
        """,
            input={
                "environmentId": self.environment,
                "idleTimeoutMinutes": 2,
                "networkIsolation": "ISOLATED",
                "resources": {"cpu": 24, "memoryGB": 24},
            },
        )
        return str(data["sandboxCreate"]["id"])

    async def destroy(self, vm: str) -> None:
        if vm not in await self.live():
            return
        await self.graphql(
            """
            mutation($id:String!,$env:String!){sandboxDestroy(id:$id,environmentId:$env){id status}}
        """,
            id=vm,
            env=self.environment,
        )
        if vm in await self.live():
            raise RuntimeError("Sandbox removal unconfirmed")

    async def shell(self, vm: str, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if not self.session or self.session[0] != vm or self.session[3] <= time.monotonic():
            r = await self.client.post(
                BACKBOARD + "/api/v1/shell-sessions",
                headers=self.headers,
                json={
                    "environmentId": self.environment,
                    "instanceId": vm,
                    "kind": "sandbox",
                    "scope": "shell",
                },
            )
            data = r.raise_for_status().json()
            base = data["baseUrl"].rstrip("/")
            url = urlparse(base)
            if url.scheme != "https" or not (url.hostname or "").endswith(".railway.com"):
                raise RuntimeError("Unexpected sandbox gateway")
            self.session = (
                vm,
                base,
                data["token"],
                time.monotonic() + int(data.get("expiresInSec", 300)) - 30,
            )
        _, base, token, _ = self.session
        r = await self.client.request(
            method, base + path, headers={"Authorization": "Bearer " + token}, **kwargs
        )
        return r.raise_for_status().json()

    async def launch(self, vm: str, config: str) -> None:
        data = await self.shell(
            vm,
            "POST",
            "/http/exec",
            json={
                "command": BOOTSTRAP,
                "env": {"JIT_CONFIG": config},
                "sessionName": "runner",
                "timeoutSec": 1380,
                "wait": False,
            },
        )
        if not data.get("running"):
            raise RuntimeError("Runner could not start")

    async def running(self, vm: str) -> bool:
        data = await self.shell(vm, "GET", "/http/exec/runner")
        return bool(data["running"])
