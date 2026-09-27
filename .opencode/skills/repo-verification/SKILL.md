---
name: repo-verification
description: Use when validating a change, auditing a diff, running tests, or checking repository quality gates before reporting completion. Covers the exact verification commands this repo uses, focused-vs-full test selection, and the rules that keep verification honest.
license: MIT
compatibility: opencode
---

# Repository verification

`AGENTS.md` holds the durable invariants. This skill covers *how to verify* a change
in this repository. Read `AGENTS.md` first; do not restate it here.

## 1. Inspect before validating

Never run tests blind against an unknown diff.

```bash
git status --short          # what changed, and what is untracked
git diff --stat
git diff
```

Classify every touched file as intended or not. An unexpected file — a lock file, a
state database, a generated artifact — means stop and report, not commit around it.

## 2. Pick focused tests

Map each changed file to the tests that cover it, then run only those first:

| Changed | Focused tests |
| --- | --- |
| `pinterest/client.py` | `tests/test_pinterest_http_client.py` |
| `pipeline/publication.py` | `tests/test_pipeline_publish.py` |
| `domain/publication.py` | `tests/test_properties.py`, `tests/test_state_sqlite.py` |
| `museums/<source>/adapter.py` | `tests/test_contracts.py` |
| `classification/*` | `tests/test_classification.py` |
| `state/*` | `tests/test_state_sqlite.py` |
| `cli.py` | `tests/test_cli.py` |

## 3. Run focused, then full

This repo uses a local `.venv`. Both invocations are valid; do not invent a third
and do not force a global toolchain.

```bash
.venv/bin/python -m pytest tests/test_pinterest_http_client.py   # focused
.venv/bin/pytest                                                   # equivalent
```

Only after focused tests pass, run the full gates:

```bash
.venv/bin/python -m pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy
```

CI enforces a coverage floor of 85% (`pyproject.toml`). Reproduce it locally with:

```bash
.venv/bin/python -m pytest -q --cov=pinterest_art_bot --cov-fail-under=85
```

Five live-network tests are deselected by default; `-m live` selects them. Do not
require them for a local change.

## Rules

- **Never weaken a test to make it pass.** No deletions, no relaxed assertions, no
  new skips, no loosened thresholds.
- **Never lower the coverage floor.**
- **Distinguish pre-existing failures from new ones.** Re-run against the base commit
  (`git stash` or `git worktree`) before blaming or crediting a change.
- **Report exact counts.** `147 passed, 5 deselected` — not "tests pass".
- **Inspect `git status` and `git diff` again at the end.** Report what remains
  modified and untracked.
- **Never `git commit` or `git push`** unless the user explicitly asked for it.
  Commit only when asked, and stage only the intended files.

## Report format

State the change, the focused result, the full result with counts, the diff scope,
and anything deliberately left untouched.
