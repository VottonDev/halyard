#!/usr/bin/env bash
# Use the SDK revision recorded by this Halyard checkout. A previous checkout
# can leave a populated submodule at an older revision.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SDK_DIR="$REPO_ROOT/proton-sdk"

if [ "$(git -C "$REPO_ROOT" rev-parse --show-toplevel 2>/dev/null || true)" = "$REPO_ROOT" ]; then
    PINNED_REV="$(git -C "$REPO_ROOT" rev-parse HEAD:proton-sdk)"
    CURRENT_REV="$(git -C "$SDK_DIR" rev-parse HEAD 2>/dev/null || true)"
    if [ "$CURRENT_REV" != "$PINNED_REV" ]; then
        printf 'Updating Proton SDK submodule to Halyard\047s pinned revision\n'
        git -C "$REPO_ROOT" submodule update --init proton-sdk
    fi
    CURRENT_REV="$(git -C "$SDK_DIR" rev-parse HEAD 2>/dev/null || true)"
    if [ "$CURRENT_REV" != "$PINNED_REV" ]; then
        printf 'Proton SDK revision does not match this Halyard checkout.\n' >&2
        exit 1
    fi
fi

if [ ! -f "$SDK_DIR/client/js/package.json" ]; then
    printf 'Proton SDK source is missing. Clone with --recurse-submodules.\n' >&2
    exit 1
fi
