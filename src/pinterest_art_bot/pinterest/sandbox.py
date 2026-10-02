"""Controlled Sandbox execution through the existing fully gated pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from pinterest_art_bot.pinterest.boards_sync import BoardSyncReport, sync_board_ids
from pinterest_art_bot.pinterest.errors import PinterestError
from pinterest_art_bot.pinterest.reconciliation import AmbiguousWriteReconciler
from pinterest_art_bot.pipeline.lock import ProcessLock
from pinterest_art_bot.pipeline.models import DiscoveryMode, DiscoveryRequest

if TYPE_CHECKING:
    from pinterest_art_bot.bootstrap import Application


async def discover_sandbox_boards(app: Application, *, max_pages: int) -> BoardSyncReport:
    """Resolve only boards owned by the token user; group-board ownership is denied."""
    if app.settings.pinterest_environment != "sandbox" or app.pinterest_client is None:
        raise ValueError("An isolated configured Sandbox application is required")
    account = await app.pinterest_client.get_user_account()
    username = account.get("username")
    if not isinstance(username, str) or not username.strip():
        raise PinterestError("Sandbox account ownership could not be verified")
    return await sync_board_ids(
        app.boards_config, app.pinterest_client, max_pages=max_pages, owned_by_username=username
    )


async def run_sandbox_canary(
    app: Application,
    *,
    object_id: str,
    max_pages: int = 10,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """At most one write; all museum/rights/media/dedup/AI/planner gates still apply."""
    s = app.settings
    if s.pinterest_environment != "sandbox" or not s.can_publish:
        raise ValueError("Sandbox canary requires explicit Sandbox write enablement")
    if app.pinterest_client is None or app.runner.analysis_service is None:
        raise ValueError("Sandbox canary requires configured Pinterest and AI providers")
    if not object_id.strip():
        raise ValueError("One explicit Cleveland object ID is required")
    lock = ProcessLock(Path(s.scheduler_lock_path))
    lock.acquire()
    try:
        report = await discover_sandbox_boards(app, max_pages=max_pages)
        if not report.matched:
            raise ValueError("No uniquely matched owned Sandbox board is available")
        summary = await app.runner.run(
            DiscoveryRequest(
                museum="cleveland",
                limit=1,
                mode=DiscoveryMode.OBJECT_ID,
                object_ids=[object_id],
                rotate=False,
                publish=True,
            ),
            http_client=http_client,
        )
        reconciliation: list[dict[str, Any]] = []
        for item in summary.items:
            if item.pin_id:
                pin = await app.pinterest_client.get_pin(item.pin_id)
                record = await app.state_repo.get_record(item.canonical_id)
                confirmed = bool(
                    pin
                    and record
                    and record.board_target
                    and pin.board_id == record.board_target.board_id
                    and pin.link == record.link
                )
                reconciliation.append(
                    {"artwork_id": item.canonical_id, "pin_id": item.pin_id, "confirmed": confirmed}
                )
        if summary.publish_ambiguous:
            resolved = await AmbiguousWriteReconciler(
                app.pinterest_client,
                app.state_repo,
                max_records=1,
                max_pages_per_board=max_pages,
            ).reconcile_all()
            reconciliation.extend(r.model_dump(mode="json") for r in resolved.results)
        return {
            "boards": report.model_dump(mode="json"),
            "run": summary.model_dump(mode="json"),
            "reconciliation": reconciliation,
        }
    finally:
        lock.release()
