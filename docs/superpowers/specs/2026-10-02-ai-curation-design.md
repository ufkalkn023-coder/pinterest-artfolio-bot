# AI-assisted Pinterest curation baseline

Implement the supplied 15-phase request on the verified clean local checkpoint. Real Pinterest writes, board changes, production scheduling and pushing are prohibited during this work. One local commit follows successful verification.

Reuse museum adapters, deterministic rights evaluation, original-byte media fingerprints, canonical artwork IDs, configured boards and PublicationService. Preserve existing offline diagnostic discovery. Autonomous publishing additionally requires validated visual AI analysis; missing providers, uncertain safety, conflicts and budgets skip without operator intervention.

Add a vendor-independent async structured-analysis protocol and an HTTP adapter for Chat Completions compatible vision/JSON-schema endpoints. Pydantic validates every response locally. Prompts contain bounded museum fields and validated image bytes, never raw API payloads, application context or credentials. One request evaluates classification, suitability, safety, source consistency, board and constrained copy. Copy selects factual source-backed segments/templates; AI cannot introduce arbitrary factual prose. Licence disclosure remains owned by PinComposer.

Analysis cache keys include canonical ID, metadata/image digest, provider/model identity and prompt/schema/policy versions. Atomic durable daily reservations bound AI requests and worst-case configured costs before calls. Failures consume their reservation; cancellation never releases uncertain spend. Unknown usage does not count as free. No automatic retries.

Reject source conflicts and implausible chronology before AI. Medium evidence can be strengthened only by source-backed AI reconciliation. Low, conflicting or unsupported analysis skips. Rights and visual safety are hard gates, never scoring inputs.

A bounded pool is evaluated before selecting publication plans. A configurable UTC daily target defaults to 24 with hourly opportunities, daily/per-run caps, board and artist diversity, same-day identity/image dedup and lifetime publication protection. Dry-run planning data is separate from publication state. Dispatch rechecks all existing publication gates and stops on ambiguous outcomes.

Retain existing curated movement boards; reject invalid/ambiguous configuration rather than silently dropping it. Prepare a small shared artwork snapshot and nullable metric snapshots with an async analytics interface and local storage only. No ingestion, training, website, RSS or other repository changes.

Verification: focused regression tests, full Ruff/format/mypy/pytest/85% branch coverage, read-only museum dry run with rendered image/text, complete diff review and one local commit. Policy confirmation, real AI configuration, board IDs and authorized canary remain activation prerequisites.
