#!/bin/bash
# GitHub clears the runner temp directory before invoking this job hook.
# https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/run-scripts
set -euo pipefail
test "$RUNNER_TEMP" = "$HOME/_work/_temp"
test ! -L "$RUNNER_TEMP"
test -d "$HOME/mira-web-pnpm/data/pnpm/store"
test -d "$HOME/mira-web-modules/node_modules"
test -f "$HOME/mira-web-modules/inputs.sha256"
for name in mira-web-pnpm mira-web-modules; do
  test ! -L "$HOME/$name"
  test ! -e "$RUNNER_TEMP/$name" && test ! -L "$RUNNER_TEMP/$name" || exit 1
done
# Local renames on a fresh private disk, never shared with the next job.
mv -T -- "$HOME/mira-web-pnpm" "$RUNNER_TEMP/mira-web-pnpm"
mv -T -- "$HOME/mira-web-modules" "$RUNNER_TEMP/mira-web-modules"
echo "MIRA Web · pnpm store restored from checkpoint"
