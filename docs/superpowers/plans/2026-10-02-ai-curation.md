# AI Curation Implementation Plan

**Goal:** Implement the supplied autonomous curation baseline with production disabled.
**Architecture:** Extend existing gates; inject AI and storage contracts from bootstrap. Pure daily selection precedes guarded dispatch.
**Tech stack:** Python 3.12+, Pydantic v2, httpx, existing SQLite/uv tooling.
**Spec:** ../specs/2026-10-02-ai-curation-design.md

## Constraints

No real Pin/board writes, scheduler enablement, pushes, credentials changes, website/RSS or other repository changes. Preserve rights, original-byte dedup, ambiguous-write recovery and 85% coverage. Exactly one final local commit.

## Review focus

Provider rejection/refusal/cancellation, stale or poisoned caches, concurrent budget reservations, source/AI conflicts, restart/same-day planning duplicates and ambiguous dispatch outcomes.

## Tasks

- [x] Add failing classification and configuration regressions; implement pure historical/source conflict guards and strict taxonomy loading. Owner: classification worker.
- [x] Add failing daily planner/identity/analytics model tests; implement pure bounded ranking and spaced diverse slots. Owner: planner worker.
- [x] Add failing schema/provider/cache/budget tests; implement validated AI contract, bounded HTTP vision adapter and durable budget/cache/analytics/plan storage. Owner: primary.
- [x] Add failing integration tests for deterministic-before-AI, rights/safety skips, metadata preservation, selected plans, missing provider and zero disabled writes. Wire bootstrap, CLI and pipeline; preserve legacy offline diagnostics and inject explicit safe AI fixture into publication regression tests. Owner: primary.
- [x] Verify rendered museum dry run; run repository standard full checks and coverage; independently review safety diff and repair actionable findings. Owner: primary plus selective read-only reviewer.
- [x] Prepare operational documentation and scoped checkpoint material; review explicit commit paths. Owner: primary.

Finalization after this file freeze: create exactly one local commit, verify its SHA/stat and clean state, then append the verified checkpoint to UfukOS. The final Git history and Codex checkpoint record establish those results.

Each task uses test-first regression checks and targeted verification, then integration verification. The user's autonomous execution and one-commit instructions override skill defaults requiring intermediate approvals/commits/worktrees. No unrelated refactoring.
