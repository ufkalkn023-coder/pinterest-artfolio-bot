---
name: pinterest-publication-safety
description: Use when touching POST /pins, any Pinterest write, publication, retries, reconciliation, ambiguous writes, publication state transitions, reservations, or board-creation writes. Encodes the single-shot write rule and the duplicate-Pin prevention invariants.
license: MIT
compatibility: opencode
---

# Pinterest publication safety

`AGENTS.md` invariants 2, 3, 8, 9 and its "Publishing Changes" section are always in
force. This skill is the operational detail. The failure mode that matters most:
**a second `POST /pins` for an artwork that was already published.**

## Invariants

1. **Writes are single-shot.** Exactly one HTTP POST per publication attempt. Do not
   add automatic retries, a retry decorator, or 5xx/timeout retry around a write. GETs
   are idempotent and may keep their bounded retry.
2. **An unprovable write is never blindly retried.** If we cannot prove the write did
   *not* create a resource, it is `AMBIGUOUS`.
3. **Transport failures and ambiguous server outcomes go to reconciliation**, never to
   `FAILED`. This includes a timeout, a connection reset, and a response we cannot read.
4. **`AMBIGUOUS` never enters an automatic retry path.** `RETRYABLE_PUBLICATION_STATES`
   is `{FAILED, RECONCILED}` only. Reconciliation is the sole exit from `AMBIGUOUS`
   (to `PUBLISHED` or `RECONCILED`).
5. **Consult publication history first.** Check
   `StateRepository.artwork_was_published()` before any write attempt.
6. **Reservations stay in place.** They are what prevent concurrent duplicate writes.
   Release them on every terminal outcome, including `AMBIGUOUS`.
7. **Dry-run never writes.** It may write dry-run plans and run history — never
   publication records, fingerprints, or work identities.
8. **Production publishing defaults OFF.** `PUBLISH_TO_PINTEREST`,
   `PINTEREST_AUTO_CREATE_BOARDS`, and `PINTEREST_PRODUCTION_SCHEDULE_ENABLED` all
   default to `false`. Do not flip a default to make a path testable.
9. **Write-path changes need regression tests proving the exact POST count** — not just
   the resulting state. Assert `calls["post"] == 1` style counters, and assert a second
   run does not re-POST.
10. **Never log access tokens, `Authorization` headers, secrets, or sensitive bodies.**
    Error messages carry endpoint, status, and reason only.

## Hardened behavior (commit `d6c78c4`) — a safety invariant

`HttpPinterestClient._post_json()` classifies every POST outcome:

| Outcome | Result |
| --- | --- |
| 200/201 with readable body | `PUBLISHED` |
| 200/201 with empty or unreadable body | `AMBIGUOUS` — created, but the id is unreadable |
| 400/404/409/422 | `FAILED` (typed error) |
| 401/403 | `FAILED` (`PinterestAuthError`) |
| 429 | `FAILED` (`PinterestRateLimitError`) |
| **any 5xx** (500/502/503/504, 507, …) | `AMBIGUOUS` |
| transport error / timeout / reset | `AMBIGUOUS` |

Ambiguous outcomes raise `PinterestAmbiguousWriteError`; `PublicationService` parks the
record in `AMBIGUOUS` without incrementing `retry_count`.

Reverting any row of that table is a safety regression, not a refactor. A 5xx is the
server failing, not rejecting: it may have committed the Pin before failing to answer.

**Open question, deliberately undecided:** HTTP 429 is still treated as a definitive
failure. That rests on the assumption the gateway rejects before processing, which is
not a documented guarantee. Do not silently reclassify it; raising it is a decision, not
a cleanup.

## Where the code lives

- `src/pinterest_art_bot/pinterest/client.py` — transport, single-shot writes, error taxonomy
- `src/pinterest_art_bot/pipeline/publication.py` — reserve → persist → one write → park
- `src/pinterest_art_bot/domain/publication.py` — states, legal transitions, retryable set
- `src/pinterest_art_bot/pinterest/reconciliation.py` — the only way out of `AMBIGUOUS`

## Before finishing a write-path change

- [ ] Exactly one POST per attempt, proven by a counter assertion
- [ ] No unprovable outcome can reach `FAILED`
- [ ] `AMBIGUOUS` still absent from the retryable set
- [ ] Reservation released on every terminal path
- [ ] Dry-run still writes nothing authoritative
- [ ] No token or header in any log or error message
- [ ] Defaults still OFF
