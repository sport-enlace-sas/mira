#!/bin/bash
# Extend a never-registered Web v2 guest. Stage only this recipe and the two
# infrastructure/pulumi manifests from sport-enlace-sas/gannar-monorepo dev
# 9ff50704e9d6af41e2007c182f3a2685fdb2eae1. Remove the staging directory
# before capturing the checkpoint. The Web restore hook still expects v2.
set -euo pipefail
umask 022
test "$(id -u)" = 0
test "$(uname -m)" = x86_64
test "$(cat /opt/mira-web/image)" = 'mira-web-v2-9c1297bcf6be'
test "$(/opt/mira-web/node/bin/node -v)" = v24.24.0
test ! -e /opt/mira-quality && test ! -L /opt/mira-quality || exit 1
home=/home/miraweb
for path in _work .git .credentials .runner .credentials_rsaparams .env _diag run.sh; do
  test ! -e "$home/$path" && test ! -L "$home/$path" || exit 1
done
seed="$home/mira-web-modules"
echo "9c1297bcf6be32701673e4aa88e0707122c0abb32e401d9373dd40ff11695179  $seed/inputs.sha256" | sha256sum -c -
test -d "$home/mira-web-pnpm/data/pnpm/store"
playwright="$seed/node_modules/.pnpm/playwright@1.61.1/node_modules/playwright/cli.js"
test -f "$playwright"

cd "$(dirname "$0")"
scratch=$(mktemp -d)
created=false
cleanup() {
  rm -rf -- "$scratch"
  if [[ "$created" == true && ! -f /opt/mira-quality/tools ]]; then
    rm -rf -- /opt/mira-quality
  fi
}
trap cleanup EXIT
cat > "$scratch/inputs.sha256" <<'HASHES'
f7aea851744dcfb1cc82ba743939429f80d1d12af8835534789de30e5c29fb86  package.json
9d3997de5f106a98181f6bb0306845b80f343d6e7e01c5cd1947cc021cffd889  pnpm-lock.yaml
HASHES
sha256sum -c "$scratch/inputs.sha256"

export PATH=/opt/mira-web/node/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DEBIAN_FRONTEND=noninteractive
# Refuse removals, including in the apt invocation inside Playwright.
export APT_CONFIG="$scratch/apt.conf"
printf 'APT::Get::Remove "false";\n' > "$APT_CONFIG"
apt-get update -qq
apt-get install -y --no-remove --no-install-recommends uidmap rootlesskit iptables
for tool in newuidmap newgidmap rootlesskit iptables; do
  command -v "$tool"
done
if ! env -i PATH="$PATH" HOME="$scratch" DEBIAN_FRONTEND=noninteractive \
  APT_CONFIG="$APT_CONFIG" node "$playwright" install-deps chromium; then
  # Playwright 1.61.1, ubuntu26.04-x64 Chromium libraries. Some minimal
  # mirrors omit Xvfb or optional fonts. Never mask a broken apt transaction.
  apt-get check
  test -z "$(dpkg --audit)"
  apt-get install -y --no-remove --no-install-recommends \
    fonts-liberation fonts-noto-color-emoji libfontconfig1 libfreetype6 \
    libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 \
    libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 \
    libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
    libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2
fi
apt-get check
test -z "$(dpkg --audit)"

# Keep all downloads and transient stores separate from the Web cache.
mkdir /opt/mira-quality
created=true
pulumi=/opt/mira-quality/pulumi
export PLAYWRIGHT_BROWSERS_PATH=/opt/mira-quality/browsers
chmod 0711 "$scratch"
install -d -o miraweb -g miraweb "$scratch/home" "$pulumi" "$PLAYWRIGHT_BROWSERS_PATH"
as_miraweb() {
  runuser -u miraweb -- env -i HOME="$scratch/home" CI=true LANG=C.UTF-8 \
    PATH=/opt/mira-web/node/bin:/usr/bin:/bin \
    PLAYWRIGHT_BROWSERS_PATH="$PLAYWRIGHT_BROWSERS_PATH" "$@"
}
install -m 0444 package.json pnpm-lock.yaml "$scratch/inputs.sha256" "$pulumi/"
cd "$pulumi"
sha256sum -c inputs.sha256
as_miraweb node /opt/mira-web/pnpm/bin/pnpm.mjs install --frozen-lockfile \
  --ignore-workspace --ignore-scripts --ignore-pnpmfile --store-dir "$scratch/home/store"
sha256sum -c inputs.sha256
rm -f -- package.json pnpm-lock.yaml
for dep in @aws-sdk/client-cloudfront @pulumi/aws @pulumi/pulumi @pulumi/random @types/node esbuild; do
  test -f "node_modules/$dep/package.json"
done
as_miraweb node_modules/.bin/tsc --version

# The same pinned CLI serves Web and Back Office. Install both headless modes.
as_miraweb node "$playwright" install chromium
for browser in \
  "$PLAYWRIGHT_BROWSERS_PATH/chromium-1228/chrome-linux64/chrome" \
  "$PLAYWRIGHT_BROWSERS_PATH/chromium_headless_shell-1228/chrome-headless-shell-linux64/chrome-headless-shell"; do
  test -x "$browser"
  as_miraweb "$browser" --version
done
chown -R root:root /opt/mira-quality
chmod -R a+rX,go-w /opt/mira-quality
printf '%s\n' 'mira-quality-v3' > /opt/mira-quality/tools
