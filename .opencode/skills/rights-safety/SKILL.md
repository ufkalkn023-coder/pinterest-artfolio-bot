---
name: rights-safety
description: Use when modifying museum adapters, rights or license parsing, public-domain logic, attribution handling, or publication eligibility. Covers the default-deny gate and the licence-disclosure requirements.
license: MIT
compatibility: opencode
---

# Rights safety

`AGENTS.md` invariant 1 and its "Rights Policy" section are the source of truth. This
skill is the working detail. The gate is **default-deny**: anything not positively
proven reusable is denied.

## Rules

1. **Unknown rights = DENY.** Missing, empty, or unparseable rights metadata must deny.
   Never default an unknown status to something publishable.
2. **Never infer reuse rights from artwork age alone.** An old artwork is not
   automatically free of copyright. Age may support a decision only alongside a positive
   rights signal from the source.
3. **Automatic publishing follows the configured allowlist** —
   `RIGHTS_AUTO_PUBLISHABLE_STATUSES` (default `public_domain`, `cc0`).
   `open_access`, `cc_by`, and `cc_by_sa` are permanently blocked, and there is no
   override command. Do not add one without an explicit decision.
4. **Never silently drop attribution or licence disclosure.** `PinComposer` appends the
   licence block *after* the templated copy precisely so a template or copy change
   cannot remove a disclosure. Keep that ordering.
5. **Adapter uncertainty fails safely.** If a museum field is missing, renamed, or
   unexpectedly shaped, the adapter must degrade to "no rights signal" (deny), never to a
   permissive guess. Museum adapters must not know about Pinterest.
6. **Widen the policy through configuration, not code.** Change
   `RIGHTS_AUTO_PUBLISHABLE_STATUSES` or its setting; do not edit the default set in
   source. A code change to the default set is a policy change and needs an explicit
   decision.
7. **Tests must use representative payloads.** An adapter change needs cases built on
   realistic museum responses — including the awkward ones: empty strings, absent keys,
   and `open_access: true` with a restrictive licence. `tests/test_contracts.py` holds
   recorded upstream fixtures; re-record them only when the upstream schema genuinely
   changed, and never weaken a contract assertion to make it pass.

## High-risk edits

- Any `rights`/`licence`/`public_domain` field in a museum adapter
- `AUTO_PUBLISHABLE_STATUSES`, `RIGHTS_*` settings, or `rights_enforce_strict`
- `PinComposer` or `config/pin_templates.yaml`
- `rights/evaluator.py` and the `RIGHTS_REVIEW_REQUIRED` decision

## Key files

- `src/pinterest_art_bot/rights/evaluator.py` — the gate
- `src/pinterest_art_bot/domain/rights.py` — statuses and the allowlist
- `src/pinterest_art_bot/pipeline/pin_composer.py` — licence disclosure
- `config/pin_templates.yaml` — copy templates
- `tests/test_contracts.py` — recorded upstream fixtures
