#!/bin/bash
# On a clean, never registered quality guest only. Preserve Docker's digest
# references and the pinned tag markers from Gannar scripts/ci/container-images.mjs.
# The job unpacks a private cold data-root. No host Docker API, credentials,
# registry access or shared writable daemon are needed while tests run.
set -euo pipefail
test "$(id -u)" = 0
test "$(cat /opt/mira-quality/tools)" = mira-quality-v3
cd /home/miraweb
for name in .runner .credentials .env _work _diag .git run.sh; do
  test ! -e "$name" && test ! -L "$name" || exit 1
done
install -d -m 0700 -o miraweb -g miraweb /home/miraweb/bake
runuser -u miraweb -- env -i HOME=/home/miraweb PATH=/usr/local/bin:/usr/sbin:/usr/bin:/bin \
  XDG_RUNTIME_DIR=/home/miraweb/bake rootlesskit --net=host --state-dir=/home/miraweb/bake/state bash -se <<'INNER'
set -euo pipefail
cd "$HOME/bake"
export DOCKER_HOST="unix://$PWD/builder.sock" ROOTLESSKIT_STATE_DIR="$PWD/state"
start() {
  dockerd --rootless --host="$DOCKER_HOST" --data-root="$PWD/data" --exec-root="$PWD/runtime" \
    --pidfile="$PWD/engine.pid" --storage-driver=overlay2 --feature containerd-snapshotter=false \
    --bridge=none --iptables=false --ip6tables=false --ip-forward=false --ip-masq=false >engine.log 2>&1 &
  engine=$!
  trap 'kill "$engine" || true; wait "$engine" || true' EXIT
  for _ in {1..100}; do
    if docker info >/dev/null 2>&1; then return; fi
    kill -0 "$engine" 2>/dev/null || break
    sleep .2
  done
  tail -8 engine.log >&2
  exit 1
}
snapshot() {
  kill -TERM "$engine"
  wait "$engine"
  trap - EXIT
  # tar the stopped graph only. The UID map will be identical on restore.
  tar --numeric-owner --xattrs -cf "$1" -C data .
}
pull() {
  local image="public.ecr.aws/docker/library/$1" tag="${2:-}"
  for attempt in {1..5}; do
    if docker pull --quiet --platform linux/amd64 "$image"; then break; fi
    sleep "$((attempt*2))"
  done
  test "$(docker image inspect --format '{{.Architecture}}' "$image")" = amd64
  if test -n "$tag"; then
    local repo="${image%@*}" hash="${image##*@sha256:}"
    docker tag "$image" "$repo:gannar-ci-${hash:0:20}"
    docker tag "$image" "$repo:$tag"
  fi
}
start
pull postgres@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71 18-alpine
pull redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe 7-alpine
pull redis@sha256:5af80107c1eeecb484a2269b80a26d12bfa6521787da4663bd9f19f60a163483 8-alpine
snapshot common.tar
start
pull node@sha256:3d27e5c11e5786e309ec3e03f93ae536eb36e6e5eb3714d5eb3300a36157add0
pull postgres@sha256:77f585114c32fbca283dc835b0596f4e52b51b4c6662d7810b2f4084f60a1873
snapshot postgres.tar
INNER
for name in common postgres; do
  test -s "bake/$name.tar"
  install -m 0444 "bake/$name.tar" "/opt/mira-quality/$name.tar"
done
rm -rf -- /home/miraweb/bake
printf '%s\n' mira-quality-v3-20261217 >/opt/mira-quality/image
