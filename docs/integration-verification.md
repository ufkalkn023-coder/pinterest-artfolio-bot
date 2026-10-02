# Pinterest integration verification — 2026-10-02

Decision: **PINTEREST_INTEGRATION_BASELINE_BLOCKED**. Implementation and offline
verification are complete; end-to-end live integration and deployment activation
remain unverified. Production publishing, board creation and scheduling stay OFF.

## Repository checkpoint

The starting checkout was clean on `main`, with HEAD
`c32454007c2f7c1ff78940abe885af8498f9c69d`, seven ahead/zero behind fetched
`origin/main` at `542fb6f41719e99e7aee2fa3833f46d3a333533b`.
The immutable starting commit was separately tested: 1006 passed, 5 deselected,
89.40% branch coverage. The final local commit identity is reported in the task's
completion report and shared project checkpoint; this document belongs to that
commit. No push is authorized or performed.

## Implemented and reviewed

- Configurable HTTPS Chat Completions vision provider (`gpt-6-luna` default),
  strict structured output with full local validation, safe error categories,
  bounded AI-only retries, usage capture and persistent cache.
- Atomic daily/monthly reservations shared across production, paid dry runs and
  Sandbox through a separate budget-only SQLite ledger. Both dollar budgets
  default zero, soft target $1/month and enforced configured ceiling $3/month.
  Every HTTP attempt reserves its verified maximum cost; failed/unknown requests
  retain reservations. Optional token-price estimates are informational, not
  an invoice guarantee. Image-inclusive worst-case reserve needs verification.
- Complete bounded GET-only board matching, local mapping persistence, exact or
  normalized unique matches, explicit missing/ambiguous reporting and stale-ID
  clearing only after complete discovery. No board creation was performed.
- Official Sandbox URL, separate token/config/state/lock/history/reconciliation,
  durable environment binding, owned non-group board discovery, one POST/run
  and one durable attempt/day, full gated Cleveland canary and read verification.
  No Create Pin POST retries; ambiguous outcomes require bounded reconciliation.
- Bounded published-record keyset pagination and idempotent nullable analytics
  snapshots carrying Pin/artwork/board identities, windows and provenance.
  GET reads retain existing rate limiting and bounded retries.
- Pure explainable board save-rate optimization with recency, overlap exclusion,
  minimum samples, smoothing and configurable exploration (default 0.2). The
  optimizer changes ranking only after eligibility and diversity gates.
- Autonomous limits of at most 24 attempts/day, one write/run and at least
  3600 seconds between actual attempts; missed opportunities never burst.
- SQLite online backup/checked restore to new paths, environment safeguards and
  persistence tests for ambiguity, cache, analytics, attempt and budget counters.

Consequential safety review found and resolved shared-budget, Sandbox ownership/
group-board and remote routing fallback problems. Final configuration review also
fixed ignored programmatic zero-write caps, input disclosure in Sandbox validation
errors and premature symlink resolution at the bootstrap budget boundary.

## Exact offline validation

All commands ran from the repository with
`UV_CACHE_DIR=/private/tmp/pinterest-uv-cache` because the default cache was outside
the permitted filesystem paths. No dependency or lockfile upgrade was introduced.

```sh
uv sync --all-extras --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy
uv run --locked pytest -q
uv run --locked pytest -q \
  --cov=pinterest_art_bot \
  --cov-report=term-missing \
  --cov-report=xml \
  --cov-fail-under=85
```

- Sync: 35 packages resolved, 34 checked; passed.
- Ruff: all checks passed.
- Format: 167 files already formatted on the final check.
- Mypy: no issues in 84 source files.
- Plain pytest: 1083 passed, 5 live tests deselected, 39.14 seconds.
- Coverage pytest: 1083 passed, 5 live tests deselected, 45.94 seconds; branch
  coverage 89.07%, passing the unchanged 85% gate. Coverage XML generated locally.
- Diff whitespace checks: passed.

## Live read-only evidence

```sh
uv run --locked pytest -q -m live \
  tests/test_live_smoke.py::TestLiveMuseumReads::test_live_cleveland_discover
```

Passed: 1 test in 1.83 seconds. A separate Cleveland dry run used a temporary
state database, explicit OFF switches and disabled AI:

```sh
STATE_DB_PATH=/private/tmp/pinterest-integration-live-dry-run.db \
AI_CURATION_ENABLED=false PUBLISH_TO_PINTEREST=false \
PINTEREST_AUTO_CREATE_BOARDS=false \
PINTEREST_PRODUCTION_SCHEDULE_ENABLED=false \
uv run --locked pinterest-art-bot ingest --museum cleveland \
  --limit 5 --max-pages 1 --page-size 5 --json
```

Result: fetched 5, ready diagnostic plans 2 (`cleveland:151904` and
`cleveland:137259`), published 0, ambiguous 0, errors 0, writes 0.
The temporary SQLite database had zero publication and work-identity records.
These are museum/deterministic checks, not live AI classification or safety evidence.

## Live and operational blockers

- `AI_API_KEY` absent: real AI requests 0; no live structured classification,
  generated copy, visual assessment, cache or token billing validation. Configure
  verified cost limits and image-inclusive maximum reservation before paid use.
- `PINTEREST_ACCESS_TOKEN` absent: real board discovery and analytics were not run.
  Remote total/matched/missing/ambiguous counts are **unknown**. All 20 local board
  IDs remain unresolved; that does not prove remote boards are missing.
- `PINTEREST_SANDBOX_ACCESS_TOKEN` absent: no artwork or board selected for a real
  canary, POST attempts 0, Pins 0, no Pin ID, reconciliation not run. Isolation and
  success/lost-response/reconciliation paths passed mocked tests only.
- No deployment host was inspected. Verify persistent POSIX storage, one active
  publisher, locks, network/scopes, dated backups and a restore drill before activation.
- Previously recorded Pinterest curated-third-party-content policy/support and
  repository copyright-holder questions remain unresolved; no permission inferred.

## Scope and safety

Production Pinterest Pin writes **0**; production board writes **0**; Sandbox Pin
writes **0**. Production publishing, board creation and scheduler enabled **NO**.
No automatic Create Pin POST retry, website/RSS work, Tumblr/Instagram repository
change, credential rotation, destructive production-state operation or Git push.
No credentials were printed or added to versioned files; `.env.example` contains
only empty secret placeholders. Sandbox runtime state is ignored by Git.

See [integration operation](integration-readiness.md), [AI provider contract](ai-provider.md)
and [analytics/growth contract](growth-analytics.md) for activation requirements.
