# AI curation verification — 2026-10-02

Decision: **AI_CURATION_BASELINE_READY** for the tested local implementation.
Production activation remains blocked by external and operational prerequisites.

## Repository evidence

- Clean starting checkout on `main` at `87317f067049d24429e58d650375a9ede34528c7`.
- Local `origin/main`: `542fb6f41719e99e7aee2fa3833f46d3a333533b`; six ahead, zero behind at start.
- Existing checkpoint and scheduler commits preserved. No fetch, reset, stash, rebase or push.
- Exactly one local commit is the finalization step for this reviewed patch.
  Its immutable SHA and stat are available through `git show --stat --oneline HEAD`.

## Final validation

All commands ran with `UV_CACHE_DIR=/tmp/artfolio-uv-cache` to avoid the restricted default cache.

| Exact command | Result |
| --- | --- |
| `uv sync --all-extras --locked` | PASS; resolved 35 packages, checked 34; lockfile unchanged |
| `uv run --locked ruff check .` | PASS; all checks passed |
| `uv run --locked ruff format --check .` | PASS; 140 files already formatted |
| `uv run --locked mypy` | PASS; 76 source files |
| `uv run --locked pytest -q` | PASS; 1006 passed, 5 live tests deselected, 36.69s |
| `uv run --locked pytest tests/test_contracts.py -q` | PASS; 17 passed, 0.08s |
| `uv run --locked pytest -q --cov=pinterest_art_bot --cov-report=term-missing --cov-report=xml --cov-fail-under=85` | PASS; 1006 passed, 5 deselected, 40.50s; 89.40% branch coverage, 85% gate preserved |
| `git diff --check` | PASS |

New failure regressions were observed before their fixes, including historical
classification conflicts, provider errors, atomic reservations, midnight slot
admission, flat-image false merges, prior publication accounting and zero-cost
budget rejection. Existing publication assertions remain; offline write fixtures
explicitly inject a safe fake analysis provider. No live AI request was made.

Read-only Cleveland verification fetched 8 valid images and produced 2 HIGH
legacy diagnostic plans with zero writes. The original `cleveland:151904` image
and new source-backed text were visually inspected, with intact CC0 disclosure,
artist, movement, museum and source URL. The copy used an offline schema fixture;
this did not certify live provider safety. Temporary artifacts were kept outside
the repository. No full live multi-museum suite was claimed.

Loaded production publishing, board creation, production scheduler, AI curation
and `can_publish` all remained false. All 20 configured board IDs remain unresolved.

## Reviewed files

- `README.md`
- `docs/ai-curation-verification.md`
- `docs/ai-curation.md`
- `docs/superpowers/plans/2026-10-02-ai-curation.md`
- `docs/superpowers/specs/2026-10-02-ai-curation-design.md`
- `src/pinterest_art_bot/ai/__init__.py`
- `src/pinterest_art_bot/ai/models.py`
- `src/pinterest_art_bot/ai/provider.py`
- `src/pinterest_art_bot/ai/service.py`
- `src/pinterest_art_bot/analytics/__init__.py`
- `src/pinterest_art_bot/analytics/models.py`
- `src/pinterest_art_bot/boards/config.py`
- `src/pinterest_art_bot/boards/router.py`
- `src/pinterest_art_bot/bootstrap.py`
- `src/pinterest_art_bot/classification/classifier.py`
- `src/pinterest_art_bot/classification/consistency.py`
- `src/pinterest_art_bot/cli.py`
- `src/pinterest_art_bot/config/settings.py`
- `src/pinterest_art_bot/curation/planning.py`
- `src/pinterest_art_bot/curation/safety.py`
- `src/pinterest_art_bot/domain/artfolio.py`
- `src/pinterest_art_bot/pipeline/models.py`
- `src/pinterest_art_bot/pipeline/pin_composer.py`
- `src/pinterest_art_bot/pipeline/publication.py`
- `src/pinterest_art_bot/pipeline/runner.py`
- `src/pinterest_art_bot/pipeline/scheduler.py`
- `src/pinterest_art_bot/state/planning.py`
- `src/pinterest_art_bot/state/repository.py`
- `src/pinterest_art_bot/state/sqlite.py`
- `tests/ai_fixtures.py`
- `tests/test_ai_analysis.py`
- `tests/test_ai_copy.py`
- `tests/test_ai_pipeline.py`
- `tests/test_analytics_models.py`
- `tests/test_board_config_validation.py`
- `tests/test_classification_consistency.py`
- `tests/test_content_safety.py`
- `tests/test_curation_state.py`
- `tests/test_daily_planning.py`
- `tests/test_inspected_media.py`
- `tests/test_pipeline.py`
- `tests/test_pipeline_publish.py`
- `tests/test_scheduler_lock.py`

## Remaining activation blockers

- Pinterest policy/Developer Support confirmation for fully unattended museum-art publishing is pending.
- All 20 real board IDs remain unresolved.
- Vision-capable provider/model, operator-supplied credential and verified worst-case request cost require configuration. Dollar ceilings bound reservations, not actual provider billing.
- A controlled production/Sandbox canary has not been authorized.
- Prior legal-holder, deployment-host API/CDN health, single persistent POSIX publisher and durable SQLite backup prerequisites still apply.
- Analytics is a schema/storage/interface foundation; live ingestion and optimization are future work.

## Safety confirmation

- Real Pinterest Pin write: NO
- Real Pinterest board write: NO
- Production publishing enabled: NO
- Production scheduler enabled: NO
- Website/RSS implementation: NO
- Tumblr repository modified: NO
- Instagram repository modified: NO
- Git push: NO
- Secret modification: NO
