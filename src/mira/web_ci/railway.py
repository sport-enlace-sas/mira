"""Railway Sandbox lifecycle. Project token only, no inherited service variables."""

import asyncio
import logging
import os
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from mira.web_ci.queue import COMMAND_SECONDS, RUNNER_MINUTES

# https://docs.railway.com/sandboxes#checkpoints and /sandboxes/http-api
# MIRA logs estimates for manual monitoring.
log = logging.getLogger(__name__)
BACKBOARD = "https://backboard.railway.com"
CHECKPOINT = "mira-web-v2-9c1297bcf6be"
QUALITY_CHECKPOINT = "mira-quality-v3-20261217"
QUALITY_SEED = r"""
test "$(cat /opt/mira-quality/image)" = "__QUALITY_CHECKPOINT__"
test -s /opt/mira-quality/common.tar
test -s /opt/mira-quality/postgres.tar
test -d /opt/mira-quality/pulumi/node_modules
test -d /opt/mira-quality/browsers
test ! -e /home/miraweb/.quality-ns
command -v rootlesskit >/dev/null
command -v dockerd >/dev/null
""".replace("__QUALITY_CHECKPOINT__", QUALITY_CHECKPOINT)

# One subordinate user namespace and RootlessKit API per Docker job.
# Keepers carry no runner credentials. Never recycle a slot within a PR.
# The full plan includes 4 API, 4 API E2E, 3 PostgreSQL and 1 repository job.
QUALITY_NS = r"""
runuser -u miraweb -- mkdir -m 0700 /home/miraweb/.quality-ns
keepers=''
trap 'for keeper in $keepers; do kill "$keeper" 2>/dev/null || true; done' EXIT
for slot in $(seq 1 12); do
  dir=/home/miraweb/.quality-ns/$slot
  runuser -u miraweb -- env -i HOME=/home/miraweb PATH=/usr/local/bin:/usr/bin:/bin \
    rootlesskit --state-dir="$dir" --net=host \
    sh -c 'echo $$ > "$1/holder"; exec sleep __LIFETIME__' sh "$dir" &
  keepers="$keepers $!"
done
for slot in $(seq 1 12); do
  dir=/home/miraweb/.quality-ns/$slot
  for i in $(seq 1 100); do
    test -s "$dir/holder" && test -S "$dir/api.sock" && break
    sleep .1
  done
  test -S "$dir/api.sock"
  test -e "/proc/$(cat "$dir/holder")/ns/user"
done
""".replace("__LIFETIME__", str(COMMAND_SECONDS + 10))

# Check the clean guest before asking GitHub for credentials. Repeat those
# preconditions at launch. A checkpoint never contains a registered runner.
VERIFY_SEED = r"""
set -eu
test "$(id -u)" = 0
test "$(uname -m)" = x86_64
test "$(cat /opt/mira-web/image)" = "__CHECKPOINT__"
cd /opt/mira-web
echo 'f0838d46be1acab720e7d01fdb60ff7b3b5b6c763c3de9d045aadfcbbb4a1599  runner.tgz' | sha256sum -c -
echo '42110dbcc7fac063a5b237362c3ddeeab9dd71f1062782ce6141e3677883196e  restore.sh' | sha256sum -c -
test -x restore.sh
test -x node/bin/node
command -v git >/dev/null
command -v bwrap >/dev/null
command -v setpriv >/dev/null
command -v pkill >/dev/null
if test -S /var/run/docker.sock && runuser -u miraweb -- test -w /var/run/docker.sock; then
  exit 1
fi
cd /home/miraweb
test -d mira-web-pnpm/data/pnpm/store
test -d mira-web-modules/node_modules/.pnpm
test -d mira-web-modules/apps/frontends/gannar-web/node_modules
echo '9c1297bcf6be32701673e4aa88e0707122c0abb32e401d9373dd40ff11695179  mira-web-modules/inputs.sha256' | sha256sum -c -
for path in .runner .credentials .credentials_rsaparams .env .git _work _diag run.sh; do
  test ! -e "$path" && test ! -L "$path" || exit 1
done
""".replace("__CHECKPOINT__", CHECKPOINT)

BOOTSTRAP = (
    VERIFY_SEED
    + r"""
# The network meter belongs to root, outside the unprivileged runner tree.
iface=$(ip -4 route show default | awk 'NR == 1 {print $5}')
meter=/sys/class/net/$iface/statistics/tx_bytes
test -n "$iface" && test -r "$meter" || exit 1
runuser -u miraweb -- tar xzf /opt/mira-web/runner.tgz
# setup-node looks up versions in the runner tool cache. The temp directory
# is wiped by GitHub, so the job hook moves the package store into place later.
tools=_work/_tool/node/24.24.0
runuser -u miraweb -- mkdir -p "$tools"
mv /opt/mira-web/node "$tools/x64"
touch "$tools/x64.complete"
timeout -k 10s __RUNNER_MINUTES__m runuser -u miraweb -- setpriv --no-new-privs env -i \
  HOME=/home/miraweb USER=miraweb PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
  ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/mira-web/restore.sh ./run.sh --jitconfig "$JIT_CONFIG" &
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
).replace("__RUNNER_MINUTES__", str(RUNNER_MINUTES))


class Railway:
    def __init__(self, client: httpx.AsyncClient, project_token: str) -> None:
        self.client = client
        self.headers = {"Project-Access-Token": project_token}
        self.environment = os.getenv("RAILWAY_ENVIRONMENT_ID")
        self.revision = os.getenv("MIRA_WEB_CHECKPOINT_REVISION", "")
        self.quality = self.revision.startswith(QUALITY_CHECKPOINT + "@")
        self.checkpoint = QUALITY_CHECKPOINT if self.quality else CHECKPOINT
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
        # Railway includes destroyed sandboxes in the cursor connection.
        # https://github.com/railwayapp/railway-ts-sdk/blob/main/src/graphql/operations/sandbox.graphql
        live: dict[str, str] = {}
        seen: set[str] = set()
        after = None
        while True:
            response = await self.graphql(
                """
                query($env:String!, $after:String) {
                  sandboxes(environmentId:$env, first:100, after:$after) {
                    edges {node {id status}} pageInfo {hasNextPage endCursor}
                  }
                }""",
                env=self.environment,
                **({"after": after} if after else {}),
            )
            page = response["sandboxes"]
            for edge in page["edges"]:
                node = edge["node"]
                if node["status"] != "DESTROYED":
                    live[node["id"]] = node["status"]
            info = page["pageInfo"]
            if info["hasNextPage"] is False:
                return live
            after = info.get("endCursor")
            if not isinstance(after, str) or not after or after in seen:
                raise RuntimeError("Cannot confirm sole sandbox")
            seen.add(after)

    async def empty(self) -> bool:
        return not await self.live()

    @property
    def configured(self) -> bool:
        identity, _, created = self.revision.partition("@")
        return bool(identity.strip() and created.strip())

    async def verify_checkpoint(self) -> None:
        # Railway can reuse the key as ID. Pin the creation timestamp as well
        # on both sides of restoration, before handing over a JIT token.
        if not self.configured or not self.environment:
            raise RuntimeError("Web checkpoint is not configured")
        response = await self.graphql(
            """query($env:String!) {
                sandboxCheckpoints(environmentId:$env) { id key environmentId createdAt }
            }""",
            env=self.environment,
        )
        images = [c for c in response["sandboxCheckpoints"] if c["key"] == self.checkpoint]
        if (
            len(images) != 1
            or f"{images[0]['id']}@{images[0]['createdAt']}" != self.revision
            or images[0]["environmentId"] != self.environment
        ):
            raise RuntimeError("Missing or replaced Web checkpoint")

    async def verify_guest(self, vm: str) -> None:
        # The first read of the restored runner archive can take longer than
        # eight seconds. Allow the sandbox its ten-second termination window
        # before the HTTP deadline, still within the original startup budget.
        result = await self.shell(
            vm,
            "POST",
            "/http/exec",
            timeout=36,
            json={
                "command": VERIFY_SEED + (QUALITY_SEED if self.quality else ""),
                "timeoutSec": 24,
                "wait": True,
            },
        )
        if result.get("exitCode") != 0 or result.get("timedOut") or result.get("running"):
            cause = (
                "timeout"
                if result.get("timedOut")
                else "incomplete"
                if result.get("running")
                else "rejected"
            )
            log.warning("MIRA Web CI preflight %s", cause)
            raise RuntimeError("Web checkpoint preflight failed")

    async def create(self) -> str:
        # Never replay this mutation on a timeout. The queue remains in creating.
        data = await self.graphql(
            """
            mutation($input:SandboxCreateInput!){sandboxCreate(input:$input){id}}
        """,
            input={
                "environmentId": self.environment,
                "template": {"name": self.checkpoint},
                "idleTimeoutMinutes": 2,
                "networkIsolation": "ISOLATED",
                "resources": {"cpu": 24, "memoryGB": 24},
            },
        )
        return str(data["sandboxCreate"]["id"])

    async def destroy(self, vm: str) -> datetime | None:
        if vm not in await self.live():
            return None
        result = await self.graphql(
            """
            mutation($id:String!,$env:String!){
                sandboxDestroy(id:$id,environmentId:$env){id status createdAt}
            }
        """,
            id=vm,
            env=self.environment,
        )
        # Inventory can lag a successful destroy. Poll only the read, keeping
        # the queue slot and the original creation time until removal is confirmed.
        # https://docs.railway.com/sandboxes
        for delay in (0, 1, 2, 4, 8):
            if delay:
                await asyncio.sleep(delay)
            if vm not in await self.live():
                break
        else:
            raise RuntimeError("Sandbox removal unconfirmed")
        # Railway does not expose a destroyedAt value. Use its creation time
        # only when it belongs to the VM whose removal we just confirmed.
        guest = result.get("sandboxDestroy") or {}
        if guest.get("id") != vm:
            return None
        try:
            created = datetime.fromisoformat(guest.get("createdAt") or "")
        except (TypeError, ValueError):
            return None
        return created if created.tzinfo else None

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
                "command": (
                    BOOTSTRAP.replace(VERIFY_SEED, VERIFY_SEED + QUALITY_SEED + QUALITY_NS, 1)
                    if self.quality
                    else BOOTSTRAP
                ),
                "env": {"JIT_CONFIG": config},
                "sessionName": "runner",
                "timeoutSec": COMMAND_SECONDS,
                "wait": False,
            },
        )
        if not data.get("running"):
            raise RuntimeError("Runner could not start")

    async def running(self, vm: str) -> bool:
        data = await self.shell(vm, "GET", "/http/exec/runner")
        return bool(data["running"])
