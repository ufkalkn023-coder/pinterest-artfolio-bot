# Production prerequisites

Reviewed on 2026-10-02. Publishing, board creation and production scheduling
remain disabled by default. This audit performed no Pinterest writes.

## Platform use case

Pinterest's official Create Pin specification describes user-created content and
directs curated third-party content to its Save button. Public-domain copyright
clearance alone does not establish permission to use that API for museum curation.
Confirm the proposed use case with Pinterest before enabling production; this
audit does not authorize a canary or change the publishing design.

Source: [Pinterest's official OpenAPI](https://raw.githubusercontent.com/pinterest/api-description/main/v5/openapi.yaml),
`/pins` POST description.

## Deployment and state

SQLite is appropriate for one publishing process on one persistent host. Retain
`STATE_DB_PATH` (default `data/state.db`) across upgrades and machine restarts.
Publication history, reservations, fingerprints, work identities, discovery
cursors and ambiguous writes are authoritative safety data. The implementation
uses WAL and FULL synchronization; cancellation waits for database workers to
finish before releasing connection serialization. Disk/volume loss still loses
these protections. Use SQLite-aware backups and verify restoration. The CLI
wraps the online backup API:

```bash
pinterest-art-bot state backup --destination backups/state-YYYY-MM-DD.db
pinterest-art-bot state restore \
  --source backups/state-YYYY-MM-DD.db \
  --destination data/state-restored.db \
  --environment production
```

Restores never overwrite an existing file and verify the source's environment
label first. Pass `--environment ai-budget` to restore `AI_BUDGET_DB_PATH`.

Do not run independent publishing runners concurrently: scheduler, manual
`ingest --publish` and retry commands must share one operational owner. Per-artwork
reservations do not coordinate aggregate budgets or different catalogue IDs
across independent runners. Publishing candidates within a runner are processed
in order so deduplication and writing cannot race. Dry runs stay concurrent.

A disposable CI runner, stateless container or serverless job with ephemeral
state is unsafe for publishing. A container can use a retained local volume on
one host; horizontal deployment needs a separately designed shared backend and
coordination. SQLite WAL is not a distributed/network-filesystem database.

The advisory scheduler lock is POSIX-only. Its file is a persistent rendezvous
point: existence is not ownership. Never unlink or replace it while a scheduler
may be running. All scheduler processes must use the same stable lock path and
inode. Stop the former PID-file scheduler before deploying this version; mixed
lock implementations do not coordinate.

[SQLite WAL constraints](https://www.sqlite.org/wal.html) and
[SQLite synchronization](https://www.sqlite.org/pragma.html#pragma_synchronous).

## Safety gates

Only public-domain and CC0 evidence pass the default automatic rights policy.
Unknown and No Known Copyright remain denied. Restrictions win; attribution and
share-alike licence obligations cannot be erased by a public-domain flag.
Descriptions preserve complete licence and credit, failing before a write if the
disclosure cannot fit. Cleveland licence fields are retained as evidence.

Pin and board POSTs are single-shot and disable redirects per request. Transport
failures, server errors, redirects, unexpected success codes and malformed
success bodies are ambiguous. Pin records remain parked for reconciliation; an
ambiguous board creation requires an operator to reconcile by a complete listing.
An HTTP 429 is surfaced without automatic POST retry.

Optional destination override and call-to-action settings:
- `PINTEREST_PIN_DESTINATION_URL`: optional absolute `https` URL with a host. When
  unset or empty, each Pin links to the artwork's museum object URL. When set, every
  Pin links to that URL and the description appends a short source collection line
  (with the museum object URL if it fits) alongside the licence disclosure. Keep
  `PINTEREST_MAX_PINS_PER_DAY` low at first when using a shared destination URL, as
  identical outbound links on every Pin can be treated as spam by Pinterest.
- `PINTEREST_PIN_CALL_TO_ACTION`: optional free-text block appended to every Pin
  description. Under the description length limit, the CTA is shortened or dropped
  before the licence disclosure or source attribution is ever truncated.

Non-AI publishing opt-in (`PUBLISH_WITHOUT_AI_REVIEW`, default `false`):
- When `AI_CURATION_ENABLED=false` and `PUBLISH_WITHOUT_AI_REVIEW=true`, autonomous
  publishing is permitted without paid AI visual analysis. When `AI_CURATION_ENABLED=true`,
  the AI-enabled path is unchanged.
- In this mode, `curation/safety.py` applies a stricter word-boundary text screen across
  artwork title, tags, classification, and description (explicit terms plus classical-art
  nudity subjects such as Venus, Aphrodite, Bathsheba, Susanna, Danae, Leda, Odalisque,
  bather/bathing, Three Graces, nymph, satyr, bacchanal, toilette, Diana and Actaeon,
  Andromeda, Galatea, Adam and Eve, Saint Sebastian, academy/figure study, "the toilet of",
  "nu", and "baigneuse"), recording the matched term in the rejection reason.
- Both live publishing and dry runs apply the same screen so operators can preview rejections.
- `preflight` reports a `WARNING` (not `BLOCKER`) noting that nudity without tell-tale
  words can still slip through; keep `PINTEREST_MAX_PINS_PER_DAY` low. `status` reports
  `publish_without_ai_review` and `visual_safety_mode=text_only_without_ai`.

Board listings and reconciliation have explicit page/record caps. A remaining
bookmark or malformed listing cannot prove absence. Only explicit pagination
completion can clear a negative scan; image-only negative matches require review.
A positive matching Pin can resolve a record even in a partial scan.

Dry runs can maintain their plans, cursors and run history; they do not create or
prune authoritative publication records, reservations, fingerprints or identities.
Crash recovery during a publishing run changes abandoned PUBLISHING to AMBIGUOUS,
and RESERVED to FAILED. Publication safety data is excluded from ordinary
retention; retries never bypass the published or ambiguous-state guards.

## Sandbox canary prerequisites

The verified sandbox base is `https://api-sandbox.pinterest.com/v5`. Set it with
`PINTEREST_API_BASE_URL` and a separate Sandbox token. Keep a separate state
database, lock path and board configuration to avoid mixing Sandbox history and
board IDs with production. The same explicit write gates apply in either
environment; no Sandbox write is authorized or performed by this audit.

Before a separately authorized canary, confirm the app's Sandbox access/scopes,
resolve an existing Sandbox board through a complete bounded read, inspect one
rights-cleared plan, limit the run/day budget to one, and reconcile the result.
Do not blindly retry any uncertain outcome.

[Official Sandbox documentation](https://developers.pinterest.com/docs/developer-tools/sandbox/)
([pagination](https://developers.pinterest.com/docs/reference/pagination/)).

## Controlled production canary prerequisites

Resolve Pinterest's curated-content API-use question first. Verify app access,
production token scopes, existing production board IDs, a healthy museum/API/CDN
from the deployment host, durable state/backup, one active publisher, no open
ambiguous records, complete rights evidence and final text/image inspection.
Then obtain separate authorization for one controlled Pin with run/day caps of
one and immediate reconciliation. Never enable production scheduling for a
first canary. The repository's board IDs remain unresolved in this audit.

## Production OAuth token setup and refresh

The Pinterest Developer Portal's quick "generate token" button only grants read
scopes. Production publishing requires `pins:write` and `boards:write` obtained via the OAuth 2.0
authorization-code flow:

1. Configure `PINTEREST_APP_ID`, `PINTEREST_APP_SECRET`, and optionally
   `PINTEREST_OAUTH_REDIRECT_URI` (default `http://localhost:3000/callback`) in
   `.env`, and register that exact redirect URI in the Pinterest app settings.
2. Run `pinterest-art-bot oauth-login`. The CLI prints the authorize URL
   (requesting `boards:read,boards:write,pins:read,pins:write,user_accounts:read`), opens it
   in the browser, listens on `127.0.0.1` for one callback (5-minute timeout),
   verifies `state`, `pins:write`, and `boards:write`, exchanges the code, and atomically writes
   `PINTEREST_ACCESS_TOKEN`, `PINTEREST_REFRESH_TOKEN`, and
   `PINTEREST_ACCESS_TOKEN_EXPIRES_AT` to `.env` with mode `0600`.
3. Access tokens expire (~30 days). `preflight` and `status` warn when under 7
   days remain and `preflight` blocks when expired. Run
   `pinterest-art-bot oauth-refresh` to exchange `PINTEREST_REFRESH_TOKEN` for a
   new access token (and rotated refresh token if returned).

## Museum check on October 2, 2026

Five read-only live smoke tests: three passed (ArtIC discovery, Cleveland
API discovery and Cleveland image download); two Met discovery/search tests
failed with HTTP 410. These are observed live-service/network failures,
not failing offline regression tests.

A bounded dry run used eight artworks per reachable source: Cleveland had
8/8 rights-approved valid images and two HIGH-confidence ready plans;
ArtIC had 8/8 rights-approved artworks but eight HTTP 403 image failures.
Met discovery returned HTTP 410 before a candidate page. The default is
Cleveland based on this current evidence. This small sample does not establish
collection-wide yield or accessibility from another deployment network.
The real Cleveland Pin text retained its CC0 URL and image was visually checked.
All probes used disabled write switches and disposable in-memory state: zero
publication records, fingerprints, work identities or Pinterest writes resulted.

## Repository limitations

Python metadata requires >=3.12; CI verifies 3.12 and 3.13. `uv.lock` preserves
the starting dependency versions, and CI installs with `uv sync --locked
--all-extras`. Live museum checks remain opt-in and may fail independently of
offline correctness.

MIT is declared in project metadata, but a root LICENSE cannot be added until
the copyright holder is confirmed. The current Git author is a placeholder and
the GitHub owner does not establish the required legal attribution.
