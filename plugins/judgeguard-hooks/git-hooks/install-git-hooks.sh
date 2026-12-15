#!/usr/bin/env bash
# Install JudgeGuard post-commit hook into target git repository without destroying existing hooks.
set -euo pipefail

TARGET_REPO="${1:-$(pwd)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HOOKS_DIR="$(git -C "$TARGET_REPO" rev-parse --git-path hooks 2>/dev/null)"
[ -n "$HOOKS_DIR" ] || { echo "Not a git repo: $TARGET_REPO" >&2; exit 1; }
case "$HOOKS_DIR" in
  /*) ;;
  *) HOOKS_DIR="${TARGET_REPO}/${HOOKS_DIR}" ;;
esac

mkdir -p "$HOOKS_DIR"
DEST="${HOOKS_DIR}/post-commit"
if [ -f "$DEST" ] && ! grep -q "JudgeGuard Git post-commit hook" "$DEST" 2>/dev/null; then
  mv "$DEST" "${DEST}.user"
  chmod +x "${DEST}.user"
fi

cp "${SCRIPT_DIR}/post-commit" "$DEST"
chmod +x "$DEST"
echo "Installed JudgeGuard post-commit hook at: $DEST"
