#!/bin/bash
# Run once as root on a fresh isolated x86_64 Railway Sandbox. Supply only the
# protected pnpm lock and the restore hook alongside this script. Never capture
# a disk after registering the GitHub runner or checking out application code.
# https://docs.railway.com/sandboxes#checkpoints
set -euo pipefail
test "$(id -u)" = 0
test "$(uname -m)" = x86_64
test ! -e /home/miraweb
test ! -e /opt/mira-web
cd "$(dirname "$0")"
echo 'b5f5feed07c4f4b5864f37dcfe397d6229dbf0d70718655b63e4dfbd3285cdce  pnpm-lock.yaml' | sha256sum -c -
export DEBIAN_FRONTEND=noninteractive
icu=$(apt-cache search '^libicu[0-9]+$' | awk 'NR == 1 {print $1}')
if test -z "$icu"; then
  apt-get update -qq
  icu=$(apt-cache search '^libicu[0-9]+$' | awk 'NR == 1 {print $1}')
fi
test -n "$icu"
apt-get install --no-install-recommends -y -qq "$icu" zstd xz-utils
command -v bwrap
command -v git
useradd --create-home --shell /bin/bash miraweb
install -d -m 0755 /opt/mira-web
install -m 0755 restore-web-cache.sh /opt/mira-web/restore.sh
install -d -o miraweb -g miraweb /home/miraweb/fetch
install -m 0444 pnpm-lock.yaml /home/miraweb/fetch/pnpm-lock.yaml
cd /opt/mira-web

# Keep verified archives outside the writable runner home until the guest boots.
curl -fsSL --max-time 90 --retry 2 -o runner.tgz https://github.com/actions/runner/releases/download/v2.339.0/actions-runner-linux-x64-2.339.0.tar.gz
echo 'f0838d46be1acab720e7d01fdb60ff7b3b5b6c763c3de9d045aadfcbbb4a1599  runner.tgz' | sha256sum -c -
curl -fsSL --max-time 90 --retry 2 -o node.tar.xz https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-x64.tar.xz
echo 'e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17  node.tar.xz' | sha256sum -c -
curl -fsSL --max-time 90 --retry 2 -o pnpm.tgz https://registry.npmjs.org/pnpm/-/pnpm-11.9.0.tgz
echo 'bd682d5d03fe525ef7c9fd6780c6884d1e756ac4c9c9fe00c538782824310dcf90e3ddc4f53835f06dfaebd5085e41855e0bcbb3b60de2ac5bbab89e5036f03b  pnpm.tgz' | sha512sum -c -
mkdir node pnpm
tar --no-same-owner -xJf node.tar.xz --strip-components=1 -C node
tar --no-same-owner -xzf pnpm.tgz --strip-components=1 -C pnpm
rm node.tar.xz pnpm.tgz
test "$(node/bin/node -v)" = v24.24.0

# https://pnpm.io/cli/fetch uses only the lock. No project scripts or auth files.
cd /home/miraweb/fetch
runuser -u miraweb -- env -i HOME=/home/miraweb CI=true LANG=C.UTF-8 \
  PATH=/opt/mira-web/node/bin:/usr/bin:/bin \
  XDG_DATA_HOME=/home/miraweb/mira-web-pnpm/data \
  XDG_CACHE_HOME=/home/miraweb/mira-web-pnpm/cache \
  node /opt/mira-web/pnpm/bin/pnpm.mjs fetch --config.ignore-scripts=true --config.ignore-pnpmfile=true
# Equivalent to a frozen, --ignore-scripts package prefetch. Discard the virtual
# store and the lockfile. The protected job still performs its own frozen install.
cd /home/miraweb
test -d mira-web-pnpm/data/pnpm/store
test "$(du -sk mira-web-pnpm/data/pnpm/store | cut -f1)" -gt 100000
du -sh mira-web-pnpm/data/pnpm/store
rm -rf -- fetch
test ! -e _work
test ! -e .runner
test ! -e .credentials
printf '%s\n' 'mira-web-v1-b5f5feed07c4' > /opt/mira-web/image
echo "MIRA Web checkpoint ready"
