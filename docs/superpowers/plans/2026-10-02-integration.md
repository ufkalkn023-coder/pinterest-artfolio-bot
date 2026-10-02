# Pinterest integration implementation plan

Goal: implement the user's integration specification on the verified AI baseline.
Architecture: retain existing museum, deterministic rights/dedup, analysis, routing,
planning and PublicationService boundaries. Bootstrap remains the only wiring site.
Tech stack: Python, Pydantic, httpx, POSIX flock, SQLite FULL/WAL, uv.
Spec: the user's attached 13-phase request; this plan records implementation choices.

Constraints: production switches OFF; no production writes, board writes, push or
credential rotation. One final local commit only after offline verification.
Live work requires existing supported credentials; missing configuration is a
reported blocker. Unknown rights, classification/safety failures and AI exhaustion
skip candidates. Sandbox Pin POST is single-shot with 1/run and 1/day limits.

- [x] AI: extend current provider's strict schema compatibility, typed failures,
  per-attempt retry accounting, optional token prices and atomic monthly+daily
  reservation. Default dollar budgets zero; soft target $1, ceiling $3. Mocked
  contracts plus durable budgeting tests precede implementation.
- [x] Boards: preserve bounded complete pagination (including empty Sandbox pages);
  report exact/normalized unique, missing and ambiguous matches. Clear stale IDs;
  reject conflicting mappings. Expose read-only report and optional local persistence.
- [x] Sandbox: separate dedicated token and root for boards/state/lock; reject
  endpoint substitution, symlink/shared paths and production tokens. Label SQLite
  environment so copied publication/ambiguity/cache/metrics cannot cross environments.
  Reuse entire pipeline and read reconciliation, with mock one-write/failure tests.
- [x] Analytics: client-mediated rate-limited GET; nullable provenance/window/identity
  snapshots, idempotent ingestion and explicit record budgets/cursors. Mock API tests.
- [x] Optimizer: pure minimum-sample smoothed 30-day rates and configurable exploration;
  integrate ranking of already-gated candidates only. Determinism and zero-data tests.
- [x] Operations: preserve at most 24 attempts/day, one write/run and hourly actual
  spacing; SQLite-aware backup/restore and restart persistence verification. No deploy.
- [x] Integrate, review consequential isolation/accounting paths, run requested Ruff,
  format, mypy, pytest and coverage commands; report live prerequisites separately.
- [x] Record evidence and blockers in `docs/integration-verification.md`.

Final authorized Git step after offline verification: explicitly stage reviewed paths
and create exactly one local commit; identity is reported outside its own contents.
Live AI, Pinterest board/analytics reads and Sandbox canary remain blocked by missing
credentials. This checklist marks implemented/tested code, not live readiness.

Review focus: incomplete scans never prove missing resources; no stale unresolved ID;
failed retries/cancellation retain spend reservations; copied state refuses the wrong
environment; overlapping analytics cannot inflate samples; optimizer cannot create
eligibility or override planner diversity; restart cannot retry ambiguous writes.
