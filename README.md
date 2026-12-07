# pinterest-art-bot

Automated Pinterest art publishing system — museum ingestion, artwork intelligence, curation, and Pinterest publishing.

> ⚠️ **All production switches are OFF by default.**
>
> Nothing publishes until you explicitly set `PUBLISH_TO_PINTEREST=true` *and* provide a
> `PINTEREST_ACCESS_TOKEN`. Dry-run is the default mode for every command.

## Purpose

1. Query official museum APIs (Met, Art Institute of Chicago, Cleveland, Rijksmuseum)
2. Discover high-quality, public-domain artworks
3. Classify artworks by art movement with evidence-based confidence
4. Route artworks to the correct Pinterest board
5. Publish Pins through the official Pinterest API
6. Prevent duplicates and handle failures safely

## Quick start

```bash
uv sync --locked --all-extras
source .venv/bin/activate
cp .env.example .env

pinterest-art-bot status                    # inspect switches, museums, boards
pinterest-art-bot ingest --limit 5         # dry-run: never writes to Pinterest
uv run --locked pytest                     # live network tests deselected
```

Before enabling publishing, review [production prerequisites](docs/production-readiness.md).
Pinterest's Create Pin endpoint is documented for user-created content; the curated
museum-artwork use case needs confirmation from Pinterest before any production canary.

Then work through `preflight` — it reports blockers and what to do about
each, and never writes to Pinterest:

```bash
pinterest-art-bot preflight                 # resolves blockers, one at a time
export PINTEREST_ACCESS_TOKEN=...          # credentials
pinterest-art-bot boards-sync               # resolve board IDs into config/boards.yaml
pinterest-art-bot preflight                 # must report no blockers

# Canary first: one artwork, one day. Then open up.
export PUBLISH_TO_PINTEREST=true
export PINTEREST_MAX_PINS_PER_DAY=1
pinterest-art-bot ingest --publish --limit 1
pinterest-art-bot reconcile                 # confirm the outcome from Pinterest
```

`preflight` checks: production switches, credentials, the rights policy in force,
the pin budget, AI provider configuration and budget, board configuration and ID
resolution, open ambiguous/failed records, live museum reachability, observed
dry-run yield, and the Pinterest connection. It names the actual bottleneck rather than just a yield number —
a zero yield caused by classification confidence looks completely different from
one caused by unusable images.

## Measured dry-run yield

Sample of 40 artworks per museum, dry-run, September 2026:

| Museum | Fetched | Rights approved | HIGH confidence | Ready plans |
| ------ | ------- | --------------- | --------------- | ----------- |
| `cleveland` | 40 | 40 | 13 (33%) | 13 |
| `met` | 40 | 40 | 10 (25%) | 10 |
| `artic` | 30 | 30 | 0 | 0 |

Two things this measured, both worth knowing before you enable publishing:

- **Classification confidence, not rights, is the limiting factor.** Every
  artwork passed the rights gate. Yield is capped by the rule that only HIGH
  confidence auto-routes. Widening `classification/artists.py` is the fix; the
  0.8 bar is not.
- **The sampled `artic` image CDN returned a Cloudflare challenge on that
  network.** This historical observation does not establish a global outage.
  Repeat a bounded dry run from the deployment host before selecting a museum;
  `preflight` separates API reachability, image validation and classification.

A bounded read-only check on October 2, 2026 found Cleveland's API and images
usable: 8 fetched, 8 rights approved, 8 valid images and 2 ready plans. ArtIC's
API answered, but all 8 image requests returned HTTP 403; Met discovery/search
returned HTTP 410 on this network. The default is now `cleveland`, based on this
current sample. Recheck access and yield from the actual deployment host.

## Architecture

```
Museum APIs
    ↓
Ingestion adapters (per museum)          museums/<source>/adapter.py
    ↓
Normalized Artwork domain model          domain/artwork.py
    ↓
Rights eligibility gate (default: DENY)  rights/evaluator.py
    ↓
Media validation + fingerprints         media/validation.py, media/hashing.py
    ↓
Deduplication (exact + perceptual)       state/
    ↓
Movement classification (evidence-based) classification/
    ↓
Curation eligibility                     curation/eligibility.py
    ↓
Board routing (deterministic, config)    boards/router.py
    ↓
Reservation + publication pipeline        pipeline/runner.py
    ↓
Pinterest client (guarded)               pinterest/client.py
    ↓
State / deduplication / reconciliation   state/sqlite.py
```

Each layer is independent. Museum adapters don't know about Pinterest. Pinterest code doesn't contain museum-specific logic. `bootstrap.py` is the single place where the graph is wired.

## Safety Model

All production features are **OFF by default**:

| Switch | Default | Purpose |
|--------|---------|---------|
| `PUBLISH_TO_PINTEREST` | `false` | Master publishing switch |
| `PINTEREST_AUTO_CREATE_BOARDS` | `false` | Board auto-creation (requires the master switch) |
| `PINTEREST_PRODUCTION_SCHEDULE_ENABLED` | `false` | Scheduled runs |
| `RIGHTS_ENFORCE_STRICT` | `true` | Deny attribution-requiring work with no credit line |
| `CROSS_SOURCE_DEDUP_ENABLED` | `true` | Detect the same work held by several museums |
| `BOARD_ROUND_ROBIN` | `true` | Spread a run's Pins across boards |

### Rights policy

Only `public_domain` and `cc0` may be published automatically. `open_access`,
`cc_by`, and `cc_by_sa` are **blocked by default** — reported as
`rights_review_required` under the default policy, with no per-artwork override
command. Any widening requires an explicit policy decision and configuration via
`RIGHTS_AUTO_PUBLISHABLE_STATUSES`. Unknown and restrictive statuses cannot be
configured for automatic publication. “No Known Copyright” remains unknown and
denied, including beside a positive public-domain flag. Restrictive evidence wins;
CC BY and share-alike obligations survive conflicting public-domain/CC0 flags.

Every Pin retains its complete licence disclosure (`License:` line, canonical URL
for CC) and required credit. Copy is shortened around that block; a description
limit too small for the disclosure fails closed before a write.

Invalid combinations are rejected by `Settings` at construction time:
- `PUBLISH_TO_PINTEREST=true` without a token → `ValidationError`
- `RIGHTS_ENFORCE_STRICT=false` while publishing → `ValidationError`
- `PINTEREST_AUTO_CREATE_BOARDS=true` while publishing is off → `ValidationError`

Hard gates:
- **Unknown rights = DENY** — artworks without explicit open-access evidence are never published
- **Low confidence = SKIP** — only `HIGH` confidence auto-routes; `LOW`/`NONE` never do
- **Ambiguous writes = RECONCILE** — a write that may have landed is never retried; `pinterest-art-bot reconcile` proves the outcome from Pinterest itself
- **Budgets are hard caps** — `PINTEREST_MAX_PINS_PER_RUN` never exceeds `PINTEREST_MAX_PINS_PER_DAY`
- **Reservations prevent double writes** — a second run cannot publish an artwork another run holds
- **Dry-run is unpublishable** — `DryRunPlan.publishable` is always `false`, and dry-run never touches publication history

## Commands

| Command | What it does |
|---------|--------------|
| `status` | Safety switches, capabilities, museums, board sync state |
| `ingest` | Discovery + gates; `--publish` for real writes; `--json` for machine output |
| `boards-sync` | Resolve board IDs by name; `--create` (needs the board switch) |
| `reconcile` | Resolve `AMBIGUOUS` writes (`--limit` for a larger batch) |
| `retry` | Re-attempt artworks whose previous write definitively failed |
| `state counts\|list\|ambiguous\|dry-runs\|runs` | Inspect state, plans, and run history |
| `state backup` | Create a SQLite-aware snapshot; `--destination` is required |
| `state restore` | Restore a snapshot to a new path; `--environment` must match |
| `schedule` | Interval loop; requires the schedule switch and a single-instance lock |

`ingest` discovery modes: `--mode highlights` (default), `--mode search --query "..."`, `--mode object-id --object-ids 1 2`.

Add `--fallback` to move to the next configured museum when the selected source
fails discovery (for example HTTP 410) or returns no candidates. Fallback only
covers discovery, which runs before rights, media, reservations, and writes; a
source that returned candidates is authoritative for that run. It is not valid
with `--mode object-id`. The summary reports every source tried.

Logs are structured JSON on **stderr**; stdout carries command output only, so `--json` stays machine-parseable.

## Museum Adapters

| Museum | Source ID | API Key | Status |
|--------|-----------|---------|--------|
| Metropolitan Museum of Art | `met` | No | Implemented |
| Art Institute of Chicago | `artic` | No | Implemented |
| Cleveland Museum of Art | `cleveland` | No | Implemented |
| Rijksmuseum | `rijksmuseum` | Yes | Implemented (skipped when the key is absent) |

Adding a museum:
1. Create `src/pinterest_art_bot/museums/<source>/adapter.py`
2. Implement the `MuseumProvider` protocol from `museums/base.py`
3. Translate API responses to the canonical `Artwork` model
4. Register it in `museums/factory.py`
5. Add tests

Both API calls and image downloads are resilient to transient failures: museum
APIs retry idempotent GETs with backoff and honour `Retry-After`, and image
downloads retry `429`/`5xx`/transport errors up to a small bounded budget. Stable
answers (`403`, `404`, `410`) are never retried. A CDN hiccup therefore does not
silently discard an artwork that already passed every other gate.

## Art Movement Taxonomy

35+ canonical movements from Ancient through Contemporary, with 130+ aliases for normalization. Classification is evidence-based with three priority layers:

1. **Museum metadata** — explicit movement, style, period fields (highest weight)
2. **Artist mappings** — 200+ known artist → movement associations, tolerant of museum name formats (`"Monet, Claude (French, 1840-1926)"`, `"El Greco (Domenikos Theotokopoulos)"`)
3. **Date heuristics** — weak signal only, never definitive (capped at 0.35 confidence)

Confidence levels: `HIGH` (auto-route) → `MEDIUM` (opt-in) → `LOW` (skip) → `NONE` (unclassified)

Aliases are matched on **word boundaries**, so a museum tag such as `Popes` is never read as
`POP_ART` just because `pop` is a substring. A wrong movement is worse than no movement.

## Board Routing

Movement → board mapping is configuration, not code. See `config/boards.yaml`; IDs are filled in by `boards-sync` and never hardcoded in Python.

## Safe Incremental Work

- A **dry run writes nothing** that can change a later run: no publication
  records, no work identities, no fingerprints. Dry-run plans are stored in their
  own table for inspection.
- One `PipelineRunner` drives **one run at a time**; concurrent callers are
  serialised rather than sharing per-run budgets and counters.
- Housekeeping failures never fail a run — they are logged and skipped.
- A **crash mid-publish cannot wedge a record**: on the next run, a write left
  in flight beyond `STATE_INFLIGHT_TIMEOUT_SECONDS` is recovered —
  `PUBLISHING` becomes `AMBIGUOUS` (the write may have landed, so it is
  reconciled, never retried) and `RESERVED` becomes `FAILED` (nothing was sent,
  so it is retryable).
- `boards-sync` edits `config/boards.yaml` **in place**, so hand-written
  comments, key order, and inline notes survive. Pinterest boards with identical
  names are reported as ambiguous and never matched by guesswork.

## Discovery Progression

Each run resumes where the previous one stopped: the discovery cursor is persisted per museum,
so scheduled runs walk through the collection instead of rescanning its head. The cursor wraps
to the start when a listing is exhausted. Pass `--offset` to pin a position, or `rotate: false`
in the request to disable it.

## Deduplication

Four layers, in order:
1. **Canonical ID + state** — `PUBLISHED` is never republished, `AMBIGUOUS` is never retried, `FAILED`/`RECONCILED` are retryable (`retry`)
2. **Exact media** — SHA-256 of the original downloaded bytes
3. **Near-duplicate** — 64-bit dHash within `PERCEPTUAL_HASH_MAX_DISTANCE`; degenerate hashes (flat images) are ignored
4. **Cross-source work identity** — the same painting in two museums' catalogues, matched on normalized artist + title overlap + compatible dates. Conservative by design: a wrong merge hides an artwork, so anything short of strong agreement stays separate (`domain/work_identity.py`)

Fingerprints always come from the **original** bytes, so re-encoding for publishing never weakens deduplication.

## Pin text

Copy is configuration, not code: `config/pin_templates.yaml` holds board- and
movement-specific templates, rendered with safe placeholders (unknown ones are
dropped, never fatal). Museum annotations are stripped from public text
("Claude Lorrain (Claude Gellée)" → "Claude Lorrain"), and a single generated
hashtag line is appended — no duplicates, no noise from long department names.

## Board diversity

`MAX_PINS_PER_BOARD_PER_DAY` caps Pins per board per day, and
`BOARD_ROUND_ROBIN` processes the least-used boards first, so one movement
cannot dominate a run. Board usage is counted from authoritative state.

## Rate limiting

Pinterest's hourly quota is spent deliberately, not discovered through 429s:
`PINTEREST_CALLS_PER_HOUR` and `PINTEREST_CALLS_BURST` throttle the client
before each request. Writes are still never retried.

## Observability

`status` shows safety switches, capabilities, and 24-hour activity
(`published_24h`, `runs_24h`, `errors_24h`, `ambiguous_open`, `failed_open`) plus
warnings that need attention. `state runs` lists run history, and the runner
persists every run — including failed discoveries — to the state database.

Reconciliation is budgeted (`RECONCILE_MAX_RECORDS`,
`RECONCILE_MAX_PAGES_PER_BOARD`) and reports what it left for a later pass. A
board scan that hits its budget never concludes "the Pin does not exist" — the
record stays `AMBIGUOUS` for manual review.

## State Storage

`SqliteStateRepository` is the authoritative local store: WAL journaling with
FULL synchronization, off-loop writes serialized until their worker finishes
(including cancellation), crash recovery, and retention for
reservations, dry-run plans, run history, and media fingerprints.

Plan and run-history retention apply in every mode. Only publishing runs sweep
stale publication records, prune reservations, and prune rejected fingerprints;
dry runs leave authoritative publication and deduplication data untouched. Media fingerprints are only purged for artworks that can
*never* publish (`rights_denied`, `rejected`) — a lost fingerprint on a
published, failed, or ambiguous artwork would allow a double publish, so those
are always kept.

Deploy one publishing process on one persistent host with retained local state.
Do not overlap the scheduler with manual publishing/retry commands. Stateless
runners require a retained local volume; see [deployment requirements](docs/production-readiness.md).
The scheduler lock file persists after release: never delete it while a scheduler
can be running, and stop the old PID-lock scheduler before upgrading to this version.

### Backup and restore

`state backup` uses SQLite's online backup API, so it is safe while the live
database is open, and it refuses to overwrite an existing destination:

```bash
pinterest-art-bot state backup --destination backups/state-2026-12-05.db
pinterest-art-bot state restore \
  --source backups/state-2026-12-05.db \
  --destination data/state-restored.db \
  --environment production
```

A restore always writes a new file and verifies the database's environment label
(`production`, `sandbox`, or `ai-budget`) before copying. Use
`--environment ai-budget` for a snapshot of `AI_BUDGET_DB_PATH`; never point it at
a publication database.

## Development

```bash
uv sync --locked --all-extras
uv run --locked pytest -q              # live network tests deselected
uv run --locked pytest -m live -v      # opt-in read-only museum checks
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy
uv run --locked pytest --cov=pinterest_art_bot --cov-fail-under=85
```

Contract tests in `tests/test_contracts.py` assert adapter behaviour against
payloads recorded from the real museum APIs (`tests/fixtures/*.json`) to detect
adapter regressions. Live smoke tests run only when explicitly selected (or via
manual CI dispatch); upstream drift requires live validation and deliberate fixture refresh.

## Project Structure

```
src/pinterest_art_bot/
├── domain/           # Core models (Artwork, Rights, Movement, Publication)
├── museums/          # Museum adapters (met, artic, cleveland, rijksmuseum) + registry
├── rights/           # Rights eligibility evaluation (hard gate)
├── classification/   # Movement classification + alias normalization
├── boards/           # Board routing configuration + router
├── pinterest/        # HTTP client, board sync, reconciliation
├── media/            # Media validation, perceptual hashing, preparation
├── observability/    # Metrics derived from authoritative state
├── curation/         # Publication eligibility evaluation
├── state/            # State repository protocol, in-memory + SQLite
├── pipeline/         # Runner, publication service, pin composer, scheduler
├── config/           # Application settings
├── logging/          # Structured logging setup
├── bootstrap.py      # Application graph wiring
└── cli.py            # Command-line interface
```

Python 3.12 and 3.13 are verified by CI; metadata requires Python >=3.12.
Commit `uv.lock` changes deliberately and use `--locked` to prevent implicit resolution.

## License

Project metadata declares MIT. A root licence file still requires confirmation
of the copyright holder; the placeholder Git author does not establish one.

AI-assisted planning and its disabled-production activation requirements are documented
in [the curation baseline](docs/ai-curation.md).

## Integration operation

Read [integration readiness and safe operation](docs/integration-readiness.md) for
live AI budgets, GET-only board discovery, isolated Sandbox canaries, bounded
analytics ingestion, deterministic growth guidance and SQLite backup/restore.
Production publishing and scheduling remain OFF by default.
