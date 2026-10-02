# Pinterest integration operation

Production remains disabled. This milestone supplies integration entry points;
missing credentials and unresolved external policy/host prerequisites still block
end-to-end readiness. Do not enable publishing or scheduling based on offline tests.

## AI configuration

Use `AI_API_KEY`, `AI_MODEL` (default `gpt-6-luna`) and the HTTPS `AI_BASE_URL`.
Set daily and monthly dollar limits explicitly; both default zero. The $1 monthly
soft target is guidance. The configured monthly hard limit cannot exceed $3.
`AI_MAX_REQUEST_COST_USD` must cover a verified worst-case complete request,
including image input and maximum completion tokens. The ledger reserves that
amount for every attempt and never refunds failures. It does not enforce the
provider's account billing policy; set an account budget independently.

The shared `AI_BUDGET_DB_PATH` contains only request/cost/token counters and a
namespace marker. Production, Sandbox and paid dry runs share this ledger; caches,
publication history, fingerprints, identities, plans and analytics remain in their
own environment's state database. Use the same absolute budget path for all
processes. Moving/recreating that ledger would lose prior spend reservations.

```sh
uv run --locked pinterest-art-bot ai-usage
uv run --locked pinterest-art-bot ingest --museum cleveland --limit 5 --json
```

The ingest example is read-only toward Pinterest. Live AI requires an explicitly
funded budget; missing keys/budget or uncertain analysis skip candidates. Cached
analyses are validated against current safety policy without another paid request.
See [AI provider contract](ai-provider.md).

## Board discovery

```sh
uv run --locked pinterest-art-bot boards-sync --report-only --max-pages 10 --json
uv run --locked pinterest-art-bot boards-sync --max-pages 10 --json
```

Both commands default to GET-only Pinterest operations. The second persists IDs
locally. Do not pass `--create` in this task. Matching uses exact or safely normalized
unique names. Ambiguous/missing names clear stale IDs only after a complete scan;
truncated scans fail without mutating mapping. Reports include desired key/name,
remote name/ID and match kind, missing keys and ambiguous keys. Twenty configured
boards do not imply twenty remotely existing boards.

## Isolated Sandbox canary

Official [Sandbox documentation](https://developers.pinterest.com/docs/developer-tools/sandbox/)
defines `https://api-sandbox.pinterest.com/v5` and a separate Sandbox token.
Configure `PINTEREST_SANDBOX_ACCESS_TOKEN`; never copy a production token. The
root defaults to `data/sandbox` and contains `boards.yaml`, `state.db` and
`scheduler.lock`. Roots/files must not alias production paths. The state DB carries
a durable environment marker: copied production state and unlabelled existing
Sandbox files are refused. Do not rename production publication history into Sandbox.

```sh
uv run --locked pinterest-art-bot sandbox-boards --max-pages 10 --persist
uv run --locked pinterest-art-bot sandbox-canary --object-id <verified-cleveland-id>
uv run --locked pinterest-art-bot sandbox-reconcile --limit 1
```

Discovery verifies the token user and uniquely matches owned boards with explicit
`collaborator_count=0`. Unknown collaborator count, group/unowned boards and
ambiguous names remain unresolved. This field is documented in Pinterest's official
[OpenAPI BoardBase schema](https://raw.githubusercontent.com/pinterest/api-description/main/v5/openapi.yaml).
Empty pages with a bookmark remain incomplete; request subsequent pages within
the explicit budget. Never guess a board ID or create boards for the canary.

The canary requires `PINTEREST_SANDBOX_PIN_WRITES_ENABLED=true`, configured live
AI, explicit budget and one verified Cleveland object ID. Production master,
board-creation and scheduler flags must remain false. The full rights/media/dedup/
AI/safety/routing/disclosure/planning pipeline runs. A Sandbox runner cannot use
unrestricted remote-name fallback. A process lock surrounds the canary and its
read reconciliation. Caps are one POST per run and one durable attempt per UTC day.
There are no Create Pin retries. Identity and reservation are persisted before POST.
After success, GET verifies Pin ID/board/link; lost responses enter AMBIGUOUS and
bounded GET reconciliation. Unconfirmed or ambiguous results block completion.
Do not treat GET absence from a partial board scan as evidence of no write.

No credential, model output, fixture or config ID is a substitute for live validation.
The service-policy question about curated museum content remains an operational
prerequisite from the existing [production readiness record](production-readiness.md).

## Analytics and deterministic growth

```sh
uv run --locked pinterest-art-bot analytics-ingest \
  --start 2026-09-03 --end 2026-10-02 --record-budget 100
```

Add `--cursor <timestamp> <artwork-id>` from the preceding report to continue.
`--sandbox` selects isolated state/token; Sandbox support for analytics must be
verified and unavailable data remains nullable. Collection uses published records,
not guessed IDs. Windows span at most 90 inclusive dates; reports distinguish
malformed reads, failure and budget truncation. Metrics are replaced idempotently
by Pin/window key; identity, board, observation time and provenance are retained.
The per-Pin analytics endpoint has no pagination; publication records use keyset
pagination. All HTTP reads use the Pinterest client's rate limiter and bounded
retry policy. See [analytics and growth contract](growth-analytics.md).

`GROWTH_OPTIMIZER_ENABLED` defaults false. When enabled, a bounded complete recent
snapshot scan feeds already-gated candidate ranking. Sparse or absent data stays
neutral. Overlapping windows are counted once, full windows must fit 30-day recency,
and save rates are smoothed toward baseline with minimum Pin/impression samples.
Exploration is scheduled deterministically across hourly opportunities; the default
0.2 targets roughly one in five eligible slots. Hard planner caps and safe-candidate
availability take priority; this is not a guarantee of five exploratory publications.
History exceeding the snapshot budget disables optimization for that run. No ML
training, rights override or rate increase occurs. Source-backed eligibility is
unchanged by score/explanation adjustments.

## Deployment, backup and restore

Supported topology: one active publisher, one persistent POSIX host, durable local
SQLite storage and reliable advisory locks. Containers need persistent volumes for
all state plus the shared budget ledger. Ephemeral storage, separate state copies,
multiple hosts and horizontal publishing are unsupported. The scheduler stays OFF.

Stop scheduling/publishing and paid analysis for a consistent multi-file operational
backup. Online SQLite backup includes committed WAL content; copying only `.db`
while WAL is live is unsafe. Snapshot the production DB, separate Sandbox DB if used,
and shared AI budget ledger, plus matching config files. Store dated backups outside
the live volume with restricted permissions. No secrets belong in a Git backup.

The tested `pinterest_art_bot.state.backup.backup_database(source, destination)` API
uses SQLite backup and integrity checks, refusing an existing destination. The
`restore_database(backup, new_path, environment='production'|'sandbox'|'ai-budget')`
API validates integrity and namespace and restores only to a new path. Stop every
writer first; point the matching settings at restored paths, retain the process lock
path and verify state before resuming. Never reset an AI spend ledger during restore.

Restart verification must retain authoritative published history, AMBIGUOUS records,
work identities, hourly/daily actual attempt counters, AI cache, budget reservations,
metrics and queued plans. Existing housekeeping sweeps abandoned PUBLISHING to
AMBIGUOUS and RESERVED to FAILED under the publisher lock; it never retries an
uncertain write. Scheduler restart releases/reacquires POSIX ownership and missed
opportunities expire. Autonomous limits clamp to 24/day, 1/run and at least 3600
seconds between actual attempts. There are no catch-up bursts; board/artist caps,
same-day and lifetime dedup continue to apply.

Do a restore drill on the actual deployment filesystem before activation. This
local test result does not establish remote-host storage durability, backup quality,
API/CDN health, scopes, billing or service-policy approval.
