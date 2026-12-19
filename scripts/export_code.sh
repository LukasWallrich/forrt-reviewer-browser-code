#!/usr/bin/env bash
# Refresh a code-only copy of this repo (no data, config or tokens) in TARGET,
# a clone of the public code repository. Files marked export-ignore in
# .gitattributes are left out. Only committed files are exported.
#   scripts/export_code.sh ../forrt-reviewer-browser-code
set -euo pipefail
TARGET=${1:?usage: scripts/export_code.sh TARGET_DIR}
cd "$(dirname "$0")/.."
test -d "$TARGET/.git" || { echo "$TARGET is not a git clone"; exit 1; }
find "$TARGET" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
git archive HEAD | tar -x -C "$TARGET"
echo "Exported $(git rev-parse --short HEAD) to $TARGET; review, commit and push there."
