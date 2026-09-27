---
name: state-integrity
description: Use when touching SQLite or any state backend, publication history, deduplication, SHA-256 or perceptual hashes, cross-source work identities, reservations, discovery cursors, state migrations, or reconciliation state. Covers durability rules that prevent duplicate publications.
license: MIT
compatibility: opencode
---

# State integrity

`AGENTS.md` invariants 2 and its "Deduplication" section govern. This skill covers the
durability angle. State is the only memory of what was already published — if it loses
that, the bot duplicates Pins.

## Rules

1. **State is safety-critical, not a cache.** Losing publication history means
   republishing artworks that are already live.
2. **Never weaken deduplication to make publishing easier.** A looser match is a
   duplicate Pin. A false merge hides an artwork; a false miss publishes a duplicate —
   treat the second as the worse failure.
3. **`PUBLISHED` and `AMBIGUOUS` must be durable enough to prevent duplicate writes.**
   A record that could be forgotten after a restart is a record that can be written
   twice. If a sweep, retention policy, or migration can drop or reset one of these
   states, it is a bug.
4. **A crash must never convert uncertainty into a retryable record.** In-flight records
   are swept on the next run: `PUBLISHING` → `AMBIGUOUS`, `RESERVED` → `FAILED`. Never
   let a crash produce a silently retryable write.
5. **Migrations preserve authoritative publication history.** Migrating to a new backend
   or schema must carry `publications`, `image_hashes`, `image_perceptual_hashes`,
   `work_identities`, and `reservations` across intact. Verify with a test that reads
   back a seeded record after migrating.
6. **State-safety changes need focused regression tests.** Assert the record survives a
   reopen, and assert the recovered *state*, not just that the call returned.
7. **Keep dry-run data separate from authoritative state.** Dry runs may write plans and
   run history; they must not write publication records, fingerprints, or work
   identities. A dry run that pollutes dedup state suppresses a later real publication.
8. **A new remote or distributed backend implements the existing `StateRepository`
   contract.** Do not leak backend specifics into pipeline business logic. If a
   capability genuinely cannot be expressed through the contract — a distributed
   `reserve_artwork` is the obvious case — record the architectural reason in
   `AGENTS.md` before widening the contract.

## Traps

- **Retention sweeps that treat `AMBIGUOUS` as garbage.** An ambiguous record needs
  reconciliation; deleting it re-enables a duplicate.
- **Fingerprints from re-encoded bytes.** Re-encoding changes the hash and defeats
  exact-hash dedup. Hash the original bytes.
- **Comparing only the in-memory copy.** SQLite state must survive `close()`/`reopen()`;
  a test that never reopens cannot catch a non-persisted write.
- **Counters drifting from reality.** `PipelineRunSummary` must stay truthful; a sweep or
  filter that changes what happened must not silently change what is reported.
- **Timestamp columns diverging from the record.** If `updated_at` is stored in both a
  column and the serialized record, both must be written, or crash-recovery sweeps will
  read a stale value.

## Key files

- `src/pinterest_art_bot/state/repository.py` — protocol contract
- `src/pinterest_art_bot/state/sqlite.py` — WAL, retention, crash recovery
- `src/pinterest_art_bot/domain/publication.py` — states and legal transitions
- `src/pinterest_art_bot/domain/work_identity.py` — cross-source identity
- `src/pinterest_art_bot/pipeline/runner.py` — `_check_duplicates`, housekeeping sweep
