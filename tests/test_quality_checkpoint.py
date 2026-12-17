"""Static checks only. Never install packages or provision a guest in these tests."""

import subprocess
from pathlib import Path

RECIPE = Path(__file__).resolve().parents[1] / "deploy" / "prepare-quality-checkpoint.sh"


def test_quality_checkpoint_requires_an_unused_v2_and_publishes_tools_last():
    script = RECIPE.read_text()
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)
    checks, install = script.split("apt-get update", 1)
    assert "set -euo pipefail" in checks
    assert "test \"$(cat /opt/mira-web/image)\" = 'mira-web-v2-9c1297bcf6be'" in checks
    assert "9c1297bcf6be32701673e4aa88e0707122c0abb32e401d9373dd40ff11695179" in checks
    for path in ("_work", ".git", ".runner", ".credentials", ".credentials_rsaparams", ".env"):
        assert path in checks
    assert 'test ! -L "$home/$path"' in checks
    assert "> /opt/mira-web/image" not in script
    assert script.rstrip().endswith("'mira-quality-v3' > /opt/mira-quality/tools")
    assert "JIT_CONFIG" not in script and "TOKEN" not in script
    assert "git clone" not in script and "git checkout" not in script
    assert "node_modules/.bin/tsc" in install


def test_quality_checkpoint_uses_the_seeded_playwright_and_checks_both_browsers():
    script = RECIPE.read_text()
    assert "uidmap rootlesskit iptables" in script
    assert "playwright@1.61.1/node_modules/playwright/cli.js" in script
    assert "PLAYWRIGHT_BROWSERS_PATH=/opt/mira-quality/browsers" in script
    assert "npx " not in script
    _, fallback = script.split('node "$playwright" install-deps chromium', 1)
    deps, browsers = fallback.split('node "$playwright" install chromium', 1)
    assert "apt-get check" in deps and "--no-remove" in deps
    assert "libasound2t64" in deps and "libatk-bridge2.0-0t64" in deps
    assert "chromium-1228/chrome-linux64/chrome" in browsers
    assert (
        "chromium_headless_shell-1228/chrome-headless-shell-linux64/chrome-headless-shell"
        in browsers
    )
    assert '"$browser" --version' in browsers


def test_quality_checkpoint_verifies_pulumi_manifests_and_keeps_only_installed_modules():
    script = RECIPE.read_text()
    checks, _ = script.split("apt-get update", 1)
    assert "9ff50704e9d6af41e2007c182f3a2685fdb2eae1" in checks
    assert (
        "f7aea851744dcfb1cc82ba743939429f80d1d12af8835534789de30e5c29fb86  package.json" in checks
    )
    assert (
        "9d3997de5f106a98181f6bb0306845b80f343d6e7e01c5cd1947cc021cffd889  pnpm-lock.yaml" in checks
    )
    assert "sha256sum -c" in checks and "/opt/mira-quality/pulumi" in script
    assert "runuser -u miraweb -- env -i" in script
    assert "PATH=/opt/mira-web/node/bin:/usr/bin:/bin" in script
    _, install = script.split("node /opt/mira-web/pnpm/bin/pnpm.mjs install", 1)
    for flag in (
        "--frozen-lockfile",
        "--ignore-workspace",
        "--ignore-scripts",
        "--ignore-pnpmfile",
    ):
        assert flag in install
    assert "sha256sum -c inputs.sha256" in install
    assert "rm -f -- package.json pnpm-lock.yaml" in install
    assert "node_modules/.bin/tsc --version" in install
