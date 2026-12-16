#!/bin/bash
# Run once on a never-registered v1 checkpoint. Only protected manifests,
# no checkout. See https://pnpm.io/cli/install#--offline
set -euo pipefail
test "$(id -u)" = 0
cd "$(dirname "$0")"
test "$(cat /opt/mira-web/image)" = 'mira-web-v1-b5f5feed07c4'
test "$(uname -m)" = x86_64
test "$(/opt/mira-web/node/bin/node -v)" = v24.24.0
home=/home/miraweb
for path in _work .git .credentials .runner .credentials_rsaparams .env _diag run.sh mira-web-modules; do
  test ! -e "$home/$path" && test ! -L "$home/$path" || exit 1
done
# The tar hash covers the exact paths, modes and bytes before extraction.
echo '54f7721a44c869f605f55d83b76aa86f120ed9e008b571e77c0350bc97561698  inputs.tar' | sha256sum -c -
echo '9c1297bcf6be32701673e4aa88e0707122c0abb32e401d9373dd40ff11695179  inputs.sha256' | sha256sum -c -
echo '42110dbcc7fac063a5b237362c3ddeeab9dd71f1062782ce6141e3677883196e  restore-web-cache.sh' | sha256sum -c -
src="$home/_work/_temp/mira-web-source"
seed="$home/mira-web-modules"
install -d -o miraweb -g miraweb "$src" "$seed"
install -m 0444 inputs.sha256 "$seed/inputs.sha256"
install -m 0755 restore-web-cache.sh /opt/mira-web/restore.sh
tar --no-same-owner -xf inputs.tar -C "$src"
chown -R miraweb:miraweb "$src"
cd "$src"
sha256sum -c "$seed/inputs.sha256"
# Preserve the final installation path in pnpm's generated command launchers.
runuser -u miraweb -- env -i HOME="$home" CI=true LANG=C.UTF-8 \
  PATH=/opt/mira-web/node/bin:/usr/bin:/bin \
  XDG_DATA_HOME="$home/mira-web-pnpm/data" XDG_CACHE_HOME="$home/mira-web-pnpm/cache" \
  node /opt/mira-web/pnpm/bin/pnpm.mjs install --frozen-lockfile --offline \
  --ignore-scripts --ignore-pnpmfile --store-dir "$home/mira-web-pnpm/data/pnpm/store"
test -x apps/frontends/gannar-web/node_modules/.bin/vitest
test -x node_modules/.bin/turbo
sha256sum -c "$seed/inputs.sha256"
for dir in node_modules apps/*/*/node_modules packages/*/node_modules; do
  test -d "$dir" || continue
  test ! -L "$dir"
  install -d -o miraweb -g miraweb "$seed/$(dirname "$dir")"
  mv -T -- "$dir" "$seed/$dir"
done
cd "$home"
rm -rf -- _work
test -d "$seed/node_modules/.pnpm"
test -d "$seed/apps/frontends/gannar-web/node_modules"
printf '%s\n' 'mira-web-v2-9c1297bcf6be' > /opt/mira-web/image
echo 'MIRA Web modules ready'
