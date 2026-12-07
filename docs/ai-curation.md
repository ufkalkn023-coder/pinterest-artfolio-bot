# AI-assisted Pinterest curation baseline

Production remains disabled while Pinterest Developer Support confirmation for
fully unattended museum-art publishing is pending. No real Pin/board write or
production scheduler run was used to develop this baseline.

## Flow and contracts

The existing museum adapters (Cleveland, ArtIC, Met, keyed Rijksmuseum) remain
independent of Pinterest. `PipelineRunner` evaluates deterministic rights,
required title/source metadata, streamed media validation and original-byte
SHA-256/dHash/cross-source/lifetime duplicates before AI. Explicit source conflicts,
impossible chronology, date-only classification and weak evidence skip. Repeated
tags cannot accumulate into HIGH confidence. Bare tags/classification fields
cannot produce HIGH without stronger museum or artist evidence.

With `AI_CURATION_ENABLED=true`, a bounded pool is evaluated before daily selection.
MEDIUM source evidence can be reconciled using supported source fields and a
validated HIGH AI result. LOW/NONE/conflicting evidence skips. Source movement
wins over an artist's secondary movement. Classification code makes no API calls.
All source movement normalization uses the existing aliases.

The injected `AnalysisProvider` protocol returns `ProviderResponse`; business
logic consumes only locally validated `ArtworkAnalysis`. The included httpx
adapter targets explicitly configured HTTPS Chat Completions compatible endpoints
supporting vision and JSON Schema. It makes one single-shot request per candidate
for movement, suitability, safety, consistency, board and copy selections. No SDK
or additional dependency was added. Unsupported endpoints/models fail closed.
Credentials/model are operator-supplied; the application supplies no default model.

AI is untrusted. Enums, required fields, bounds, empty responses, malformed JSON,
refusals, truncation, timeouts, missing evidence and mismatched boards reject.
Source metadata controls facts. AI chooses a title style and ordered factual copy
segments; arbitrary model-generated prose is audit-only and never published.
`PinComposer` renders source values and an intact licence/credit block. Overlength
copy skips instead of cutting out identifying facts or disclosure.

Rights remain deterministic/default-deny. The AI schema has no rights override.
Unknown/restrictive/conflicting rights cannot become a score tradeoff. Source text
suggesting explicit content is rejected cheaply; remaining images require actual
visual review, SAFE verdict and at least 0.95 safety confidence. Uncertain or blocked
content skips automatically. No operator approval queue or censorship is introduced.
The conservative nudity policy is intentionally narrower than relying on an art
exception in platform moderation.

## Configuration (defaults)

| Setting | Default | Purpose |
| --- | --- | --- |
| `AI_CURATION_ENABLED` | false | Enable autonomous AI planning; independent of production |
| `AI_BASE_URL` | https://api.openai.com/v1 | Compatible HTTPS endpoint |
| `AI_API_KEY`, `AI_MODEL` | empty | Explicit operator configuration; never log credentials |
| `AI_TIMEOUT_SECONDS` | 30 | Whole-analysis timeout |
| `AI_MAX_OUTPUT_TOKENS` | 1200 | Provider output bound |
| `AI_MAX_IMAGE_BYTES` | 5000000 | Reject oversized visual input |
| `AI_DAILY_REQUEST_LIMIT` | 72 | Atomic daily request ceiling |
| `AI_DAILY_COST_LIMIT_USD` | 0 | No paid request until a cost budget is supplied |
| `AI_MAX_REQUEST_COST_USD` | 1 | Operator-verified worst-case reservation per request |
| `AI_SAFETY_CONFIDENCE_THRESHOLD` | 0.95 | Cannot be lowered below 0.95 |
| `AI_SUITABILITY_THRESHOLD` | 0.7 | Minimum suitability after hard gates |
| `CURATION_DAILY_TARGET` | 24 | Configurable opportunities per UTC calendar day |
| `CURATION_PER_RUN_LIMIT` | 24 | Maximum newly planned slots per invocation |
| `CURATION_CANDIDATE_POOL_LIMIT` | 72 | Three candidates per target Pin, bounded by existing discovery limits |
| `CURATION_MAX_PER_BOARD` | 6 | Maximum planned Pins per board/day |
| `CURATION_MAX_PER_ARTIST` | 2 | Maximum planned Pins per normalized artist/day |
| `CURATION_MIN_SPACING_SECONDS` | 3600 | Planned spacing and minimum actual write-attempt spacing |
| `PINTEREST_MAX_PINS_PER_RUN` | 1 | Maximum writes per run |
| `PINTEREST_MAX_PINS_PER_DAY` | 24 | Maximum daily write-attempt budget |

Automatic classification threshold cannot be configured below 0.8. The existing
20 movement boards remain intact rather than replacing an established curated
system. Board IDs remain unresolved; invalid enum values and duplicate keys or
movement mappings now fail configuration instead of being silently discarded.

`preflight` reports the AI layer explicitly: curation disabled, a missing key or
model, a non-HTTPS endpoint, and a zero daily/monthly/request budget are blockers,
because each of them turns every candidate into `AI_SKIPPED`. Missing token cost
rates are a warning: reservations still work, but observed usage cost stays
unknown. The budget ledger path must stay separate from the publication database.

Cost reservations are durable and atomic before requests. Provider failures or
cancellation consume reservations conservatively; unknown usage is not free.
Recorded token counts are nullable at the provider boundary; missing usage is
flagged. The local dollar limit bounds operator-configured reservations, not a
provider billing API. Verify `AI_MAX_REQUEST_COST_USD` against the selected model,
bounded text/image input and output pricing before authorizing paid analysis.
Request caps apply independently. No production AI calls were made in this task.

Cache keys include canonical source identity, bounded metadata/image fingerprint,
provider endpoint/model, board taxonomy, schema/prompt/safety version and thresholds.
Valid structured rejected analyses are cached too; every read rechecks current
policy. Metadata/image changes invalidate the key. One composite request batches
compatible analysis tasks; multi-artwork/provider batch APIs are not assumed.

## Planning and dispatch

`DailyPlanner` ranks validated candidates by suitability/confidence and selects
across the least-used boards/artists with deterministic tie-breaking. Rights and
safety are admission gates, never scores. It limits the pool, daily target, per-run
selection, board and artist counts; tracks canonical/image identities within the
day; and distributes slots evenly across UTC. Unknown artists share a conservative
artist bucket. Insufficient candidates leave opportunities empty; no gate is
bypassed to reach 24.

Dry-run schedules persist separately from publications, fingerprints and work
identities. Repeated invocations use the daily ledger rather than replanning the
same artwork. Planning can populate remaining future slots, while dispatch uses
at most one current opportunity, never a catch-up burst. Queued due source objects
are fetched again within a bounded budget so discovery rotation does not lose
scheduled work. Changed images/boards/movements/artists or failed gates skip.
Dispatch rechecks rights, media, authoritative history and validated cached AI.
Actual attempts are atomically budgeted with spacing across midnight and restart.

Autonomous publishing requires inspected-byte base64 uploads. URL mode or missing
preparation disables that path; failed preparation cannot fall back to a museum
URL that Pinterest might fetch with different content. Re-encoding/downscaling
uses the existing whole-image preparer, never censorship or crop-to-evade rules.
Original-byte fingerprints remain authoritative.

`Settings.can_publish` and `SafePinterestClient` still guard every production
write; `PublicationService` remains the only writer. An ambiguous outcome stops
later candidates and stops the scheduler. Reconciliation is explicit and bounded;
uncertain writes are never blindly retried. Existing crash recovery is preserved.

For offline diagnostic discovery, leave AI disabled and run the existing `ingest`
command without `--publish`. For paid AI dry-run planning, separately configure a
vision-capable model, credential, verified request reservation and positive cost
budget, set AI curation on, and still omit `--publish`. All three production
switches must stay false until policy confirmation and separately authorized canary.

## Identity and analytics

`SharedArtworkSnapshot` carries existing stable source/object identity, original
content/perceptual hashes, classification/evidence, board and publication state/Pin
ID. Source object IDs remain case-sensitive and historical canonical IDs remain
unchanged. No cross-repository service or Tumblr/Instagram change was introduced.

`PinMetricSnapshot` and `AnalyticsProvider` define a read-only future boundary for
impressions, saves, Pin clicks and outbound clicks with ordered date intervals and
aware observation timestamps. Missing metrics remain missing. SQLite/in-memory
snapshot storage supports attribution by canonical artwork ID. No live analytics
collector, optimization loop, model training or fine-tuning was implemented.

## Verification and activation prerequisites

Regression coverage includes structured outputs/provider errors/timeouts/refusals,
cache invalidation, budgets/concurrent SQLite admission, source conflicts, safety,
copy limits/disclosure, planner diversity/caps/dedup, disabled writes, inspected media
and ambiguous-write/scheduler behavior. All existing production safety assertions
remain, with explicit safe AI fixtures in offline write tests.

A read-only Cleveland sample returned 8 valid images and 2 diagnostic plans. The
original image for `cleveland:151904` and new factual copy were inspected with intact
CC0 disclosure and source link. Copy used an offline schema fixture; no live AI
analysis or automated safety certification was claimed.

Activation blockers: Pinterest policy/support confirmation; real board IDs;
vision-provider/model and verified cost configuration; healthy deployment-host
museum/CDN access; existing legal-holder/operational prerequisites; and a separately
authorized controlled canary. Continue the existing single persistent POSIX publisher
constraint and durable SQLite backups. Production and scheduling remain OFF.

Primary references: [Pinterest community guidelines](https://policy.pinterest.com/en/community-guidelines),
[OpenAI structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs),
[Chat Completions API](https://platform.openai.com/docs/api-reference/chat).
