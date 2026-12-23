#!/bin/bash
# Regenerate the hash-locked requirements of the standalone runtime (#63).
#
# The runtime is built on a macOS 15 runner but must run on macOS 14 (the
# menu bar app's minimum), so the lock is resolved for macOS 14 on arm64.
# EXCLUDE_NEWER keeps the resolution reproducible and only takes releases
# that have been public for a while; move it forward on purpose.
#
# After a dependency change in pyproject.toml, run this and commit the result:
#   bash scripts/lock-runtime.sh
# Existing pins are kept; to move one package, pass uv options through:
#   bash scripts/lock-runtime.sh --upgrade-package torch
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
RUNTIME_DIR="$SCRIPT_DIR/runtime"
EXCLUDE_NEWER="2026-10-20"
# Security fixes released after EXCLUDE_NEWER, per package (#92).
EXCLUDE_NEWER_SECURITY=(
    --exclude-newer-package "filelock=2026-11-23"
)

if ! command -v uv >/dev/null 2>&1; then
    echo "ERROR: uv is required to lock the runtime: https://docs.astral.sh/uv/" >&2
    exit 1
fi

cd "$PROJECT_DIR"
export MACOSX_DEPLOYMENT_TARGET=14.0
common=(
    --python-platform aarch64-apple-darwin
    --python-version 3.12
    --only-binary :all:
    --generate-hashes
    --exclude-newer "$EXCLUDE_NEWER"
    "${EXCLUDE_NEWER_SECURITY[@]}"
    --custom-compile-command "bash scripts/lock-runtime.sh"
    --quiet
    "$@"
)
uv pip compile pyproject.toml --extra mlx --extra macos "${common[@]}" \
    -o scripts/runtime/requirements.txt
uv pip compile scripts/runtime/build-requirements.in "${common[@]}" \
    -o scripts/runtime/build-requirements.txt
echo "Locked: $RUNTIME_DIR/requirements.txt, $RUNTIME_DIR/build-requirements.txt"
