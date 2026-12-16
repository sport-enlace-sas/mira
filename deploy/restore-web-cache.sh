#!/bin/bash
# GitHub clears the runner temp directory before invoking this job hook.
# https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/run-scripts
set -euo pipefail
test "$RUNNER_TEMP" = "$HOME/_work/_temp"
test ! -L "$RUNNER_TEMP"
test -d "$HOME/mira-web-pnpm/data/pnpm/store"
test ! -e "$RUNNER_TEMP/mira-web-pnpm"
# One local rename on a fresh private disk, never shared with the next job.
mv -T -- "$HOME/mira-web-pnpm" "$RUNNER_TEMP/mira-web-pnpm"
echo "MIRA Web · pnpm store restored from checkpoint"
