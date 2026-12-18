#!/bin/bash
# PostToolUse hook: after Claude edits a .py file, apply ruff's safe fixes and
# report what is left, so lint errors are fixed in the session instead of in CI.
# Uses the same ruff config (pyproject.toml) that the repo's CI step uses.
# Exit 2 hands the remaining diagnostics back to Claude; anything else stays quiet.

# Set to 1 only in repos whose CI also runs `ruff format --check`.
FORMAT=1

file=$(jq -r '.tool_input.file_path // .tool_input.notebook_path // empty')
case "$file" in *.py) ;; *) exit 0 ;; esac
[ -f "$file" ] || exit 0
cd "$CLAUDE_PROJECT_DIR" || exit 0

# Prefer the repo's pinned ruff (matches CI); fall back to the one on PATH.
if [ -x .venv/bin/ruff ]; then ruff=.venv/bin/ruff
elif command -v ruff >/dev/null 2>&1; then ruff=ruff
else exit 0
fi

"$ruff" check --fix --force-exclude --quiet "$file" >/dev/null 2>&1
[ "$FORMAT" = 1 ] && "$ruff" format --force-exclude --quiet "$file" >/dev/null 2>&1

if ! out=$("$ruff" check --force-exclude --output-format concise --quiet "$file" 2>&1); then
  echo "ruff still reports problems in $file (CI runs the same check):" >&2
  echo "$out" >&2
  exit 2
fi
exit 0
