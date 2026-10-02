"""Pinterest API client.

Layered design:

    HttpPinterestClient   real Pinterest v5 REST calls
    SafePinterestClient   hard gate in front of every write
    StubPinterestClient   deterministic in-memory double for tests

SAFETY INVARIANTS enforced here, not in calling code:
  - A write that may have reached the server but did not return a definitive
    response is AMBIGUOUS. It raises PinterestAmbiguousWriteError and is never
    retried automatically.
  - Idempotent reads (GET) are retried with bounded exponential backoff.
  - Credentials are only ever sent as a bearer header and never logged.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any, NoReturn, Protocol, runtime_checkable
from urllib.parse import quote

import httpx
import structlog
from pydantic import ValidationError

from pinterest_art_bot.config.settings import Settings, build_settings
from pinterest_art_bot.pinterest.errors import (
    PinterestAmbiguousWriteError,
    PinterestAuthError,
    PinterestError,
    PinterestIncompleteScanError,
    PinterestNotFoundError,
    PinterestRateLimitError,
    ProductionWriteDisabledError,
)
from pinterest_art_bot.pinterest.models import (
    CreateBoardRequest,
    CreatePinRequest,
    PinterestBoard,
    PinterestPin,
)
from pinterest_art_bot.pinterest.rate_limit import TokenBucketRateLimiter, build_rate_limiter

logger = structlog.get_logger()

INITIAL_BACKOFF_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 8.0
DEFAULT_BOARD_PAGE_SIZE = 100
MAX_BOARD_PAGE_SIZE = 250
# Hard ceiling on board scanning, so one reconciliation cannot drain the quota.
DEFAULT_MAX_BOARD_PAGES = 10
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


@runtime_checkable
class PinterestClient(Protocol):
    """Protocol for Pinterest API interactions."""

    async def list_boards(
        self, *, max_pages: int = DEFAULT_MAX_BOARD_PAGES
    ) -> list[PinterestBoard]:
        """List all boards for the authenticated user."""
        ...

    async def list_board_pins(
        self,
        board_id: str,
        *,
        limit: int | None = None,
        max_pages: int = 10,
    ) -> list[PinterestPin]:
        """List Pins on a board. Used for reconciliation and audit.

        ``max_pages`` bounds the scan so one call cannot drain the API budget.
        """
        ...

    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, Any]: ...

    async def get_user_account(self) -> dict[str, Any]: ...

    async def create_board(self, request: CreateBoardRequest) -> PinterestBoard:
        """Create a new board. Raises PinterestAmbiguousWriteError on network failure."""
        ...

    async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
        """Create a new Pin. Raises PinterestAmbiguousWriteError on network failure."""
        ...

    async def get_pin(self, pin_id: str) -> PinterestPin | None:
        """Get a Pin by ID. Returns None if not found."""
        ...


class HttpPinterestClient:
    """Real Pinterest v5 client.

    Writes are single-shot: any transport-level failure is surfaced as an
    ambiguous write rather than being retried, because the server may already
    have created the resource.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        limiter: TokenBucketRateLimiter | None = None,
    ) -> None:
        self._settings = settings or build_settings(load_env_file=False)
        if not self._settings.is_pinterest_configured:
            raise PinterestAuthError(
                "Pinterest access token is not configured (PINTEREST_ACCESS_TOKEN is empty)."
            )
        if self._settings.pinterest_environment == "sandbox":
            expected = "https://api-sandbox.pinterest.com/v5"
            if self._settings.pinterest_api_base_url.rstrip("/") != expected or (
                client is not None and str(client.base_url).rstrip("/") != expected
            ):
                raise ValueError("Sandbox transport endpoint must be the official Sandbox API")
        # Headers are attached per request so an injected client is never mutated
        # and can never accidentally send requests without credentials.
        self._headers = {
            "Authorization": f"Bearer {self._settings.effective_pinterest_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._limiter = limiter or build_rate_limiter(
            max_calls=self._settings.pinterest_calls_per_hour,
            window_seconds=3600.0,
            burst=self._settings.pinterest_calls_burst,
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self._settings.pinterest_api_base_url,
            timeout=httpx.Timeout(self._settings.pinterest_request_timeout_seconds, connect=10.0),
        )

    # ── Reads (idempotent, retried) ──────────────────────────────────
    async def list_boards(
        self, *, max_pages: int = DEFAULT_MAX_BOARD_PAGES
    ) -> list[PinterestBoard]:
        """List boards within a page budget; incomplete lists fail closed."""
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        boards: list[PinterestBoard] = []
        bookmark: str | None = None
        page_size = min(MAX_BOARD_PAGE_SIZE, DEFAULT_BOARD_PAGE_SIZE)

        seen_bookmarks: set[str] = set()
        for page in range(max_pages):
            params: dict[str, str] = {"page_size": str(page_size)}
            if bookmark:
                params["bookmark"] = bookmark
            payload = await self._get_json("/boards", params=params)
            boards.extend(_parse_boards(payload))
            bookmark = _parse_bookmark(payload, "/boards")
            if bookmark is None:
                break
            if bookmark in seen_bookmarks or page + 1 == max_pages:
                raise PinterestIncompleteScanError(
                    f"Board listing is incomplete after {page + 1} pages; "
                    "a continuation bookmark remains. No missing boards can be inferred.",
                    pages_scanned=page + 1,
                    bookmark=bookmark,
                )
            seen_bookmarks.add(bookmark)

        logger.info("pinterest_boards_listed", count=len(boards))
        return boards

    async def list_board_pins(
        self,
        board_id: str,
        *,
        limit: int | None = None,
        max_pages: int = DEFAULT_MAX_BOARD_PAGES,
    ) -> list[PinterestPin]:
        """List Pins on a board, following bookmark pagination.

        ``max_pages`` bounds the scan: a board with thousands of Pins would
        otherwise spend the whole hourly API budget on a single reconciliation.
        """
        pins: list[PinterestPin] = []
        bookmark: str | None = None
        pages = 0
        malformed = False
        seen_bookmarks: set[str] = set()
        if max_pages < 1:
            raise ValueError("max_pages must be positive")

        while pages < max_pages:
            params: dict[str, str] = {"page_size": str(DEFAULT_BOARD_PAGE_SIZE)}
            if bookmark:
                params["bookmark"] = bookmark
            payload = await self._get_json(f"/boards/{board_id}/pins", params=params)
            items = payload.get("items")
            if not isinstance(items, list):
                malformed = True
            else:
                for item in items:
                    try:
                        pins.extend(_parse_pins({"items": [item]}))
                    except PinterestError:
                        malformed = True
            try:
                bookmark = _parse_bookmark(payload, f"/boards/{board_id}/pins")
            except PinterestError:
                malformed = True
                bookmark = None
            pages += 1
            if bookmark is None:
                break
            if limit is not None and len(pins) >= limit:
                break
            if bookmark in seen_bookmarks:
                break
            seen_bookmarks.add(bookmark)

        if malformed or (bookmark is not None and limit is None):
            raise PinterestIncompleteScanError(
                f"Pin scan on board {board_id} is incomplete after {pages} pages "
                "(continuation bookmark or malformed items). Absence cannot be established.",
                partial_pins=pins,
                pages_scanned=pages,
                bookmark=bookmark,
            )

        return pins[:limit] if limit is not None else pins

    async def get_pin(self, pin_id: str) -> PinterestPin | None:
        """Fetch a single Pin. Returns None when it does not exist."""
        try:
            payload = await self._get_json(f"/pins/{pin_id}")
        except PinterestNotFoundError:
            return None
        parsed = _parse_pins({"items": [payload]})
        if not parsed or parsed[0].id != pin_id:
            raise PinterestError(f"Pinterest GET /pins/{pin_id} returned no matching Pin.")
        return parsed[0]

    async def get_user_account(self) -> dict[str, Any]:
        return await self._get_json("/user_account")

    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, Any]:
        if not pin_id.strip() or start > end or (end - start).days > 89:
            raise ValueError("Analytics requires a Pin ID and an ordered window up to 90 days")
        return await self._get_json(
            f"/pins/{quote(pin_id, safe='')}/analytics",
            params={
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "metric_types": "IMPRESSION,SAVE,PIN_CLICK,OUTBOUND_CLICK",
            },
        )

    # ── Writes (single-shot, never auto-retried) ────────────────────
    async def create_board(self, request: CreateBoardRequest) -> PinterestBoard:
        """Create a board.

        A transport failure here is AMBIGUOUS: the board may exist on Pinterest
        even though we never saw the response.
        """
        payload, status = await self._post_json(
            "/boards", json_body=request.model_dump(exclude_none=True)
        )
        try:
            board = _parse_boards({"items": [payload]})
        except PinterestError:
            self._raise_ambiguous(
                "/boards", status=status, reason="the successful board payload was malformed"
            )
        created = board[0]
        logger.info("pinterest_board_created", board_id=created.id, name=created.name)
        return created

    async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
        """Create a Pin.

        A transport failure here is AMBIGUOUS and must be reconciled, never retried.
        """
        body = request.model_dump(exclude_none=True, exclude={"media_source_url", "media_base64"})
        if request.media_base64 is not None:
            body["media_source"] = {
                "source_type": "image_base64",
                "content_type": "image/jpeg",
                "data": request.media_base64,
            }
        elif request.media_source_url is not None:
            body["media_source"] = {"source_type": "image_url", "url": request.media_source_url}
        payload, status = await self._post_json("/pins", json_body=body)
        try:
            pins = _parse_pins({"items": [payload]})
        except PinterestError:
            self._raise_ambiguous(
                "/pins",
                status=status,
                reason="the server returned an empty pin payload or malformed Pin model",
            )
        created = pins[0]
        logger.info(
            "pinterest_pin_created",
            pin_id=created.id,
            board_id=created.board_id,
            title=created.title,
        )
        return created

    # ── Transport ───────────────────────────────────────────────────
    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """GET with bounded retries. Safe because reads are idempotent."""
        attempt = 0
        while True:
            attempt += 1
            await self._acquire_budget()
            try:
                response = await self._client.get(path, params=params, headers=self._headers)
            except httpx.HTTPError as e:
                if attempt > self._settings.pinterest_max_retries:
                    raise PinterestError(
                        f"Pinterest GET {path} failed after {attempt} attempts: {e}"
                    ) from e
                await self._sleep_backoff(attempt, None)
                continue

            if response.status_code == 200:
                return _as_json_object(response, path)

            if response.status_code in RETRYABLE_STATUS_CODES and attempt <= max(
                1, self._settings.pinterest_max_retries
            ):
                if response.status_code == 429:
                    self._raise_rate_limit(response, path)
                await self._sleep_backoff(attempt, _retry_after_seconds(response))
                continue

            self._raise_for_status(response, path)

    async def _post_json(
        self, path: str, *, json_body: dict[str, Any]
    ) -> tuple[dict[str, Any], int]:
        """POST exactly once. Any unprovable outcome becomes an ambiguous write.

        INVARIANT: never retry. A write is only reported as a failure when the
        server positively rejected it before creating anything. Anything else —
        a transport error, a 5xx, or a success we cannot read back — is
        ambiguous, because the server may already have created the resource.
        """
        await self._acquire_budget()
        try:
            response = await self._client.post(
                path, json=json_body, headers=self._headers, follow_redirects=False
            )
        except httpx.HTTPError as e:
            # The request was sent; we simply never saw the outcome.
            logger.error("pinterest_write_ambiguous", path=path, reason="transport", error=str(e))
            self._raise_ambiguous(path, reason=f"no response after the request was sent ({e})")

        if response.status_code in (200, 201):
            try:
                return _as_json_object(response, path), response.status_code
            except PinterestError as e:
                # The server said it created the resource, but we cannot read it
                # back. It exists; we just cannot prove which id it got.
                logger.error(
                    "pinterest_write_ambiguous",
                    path=path,
                    reason="unreadable_success_body",
                    status=response.status_code,
                )
                self._raise_ambiguous(
                    path,
                    status=response.status_code,
                    reason=(
                        f"the server reported success but the response could not be read ({e})"
                    ),
                )

        if response.status_code == 429:
            # Rate limited before processing: definitively NOT created, safe to surface.
            self._raise_rate_limit(response, path)

        if response.status_code >= 500 or 200 <= response.status_code < 400:
            # Server errors, unexpected success codes, and redirects do not
            # prove rejection. A committed write must never be sent again.
            logger.error(
                "pinterest_write_ambiguous",
                path=path,
                reason="unprovable_response",
                status=response.status_code,
            )
            self._raise_ambiguous(
                path,
                status=response.status_code,
                reason=(
                    f"the server returned an error instead of a result ({_safe_detail(response)})"
                ),
            )

        self._raise_for_status(response, path)

    async def _acquire_budget(self) -> None:
        """Wait for rate-limit budget before spending a call."""
        if self._limiter is not None:
            await self._limiter.acquire()

    async def _sleep_backoff(self, attempt: int, retry_after: float | None) -> None:
        """Sleep with exponential backoff, honouring Retry-After when present."""
        if retry_after is not None:
            delay = min(retry_after, MAX_BACKOFF_SECONDS)
        else:
            delay = min(INITIAL_BACKOFF_SECONDS * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)
        logger.info("pinterest_retry_backoff", attempt=attempt, delay_seconds=delay)
        await asyncio.sleep(delay)

    def _raise_rate_limit(self, response: httpx.Response, path: str) -> NoReturn:
        raise PinterestRateLimitError(
            f"Pinterest rate limit hit for {path}.",
            retry_after=_retry_after_seconds(response),
        )

    def _raise_ambiguous(
        self,
        path: str,
        *,
        status: int | None = None,
        reason: str,
    ) -> NoReturn:
        """Report an outcome we cannot prove either way.

        The message carries only what an operator needs to reconcile: the
        endpoint, the status when known, why it is ambiguous, and the fact that
        a retry would risk a duplicate. Credentials and request bodies are never
        included.
        """
        status_text = f"HTTP {status}" if status is not None else "no response"
        raise PinterestAmbiguousWriteError(
            f"Ambiguous Pinterest write: POST {path} returned {status_text} — {reason}. "
            "The Pin may have been created, so this write must not be retried: "
            "it must be reconciled against Pinterest first.",
            status_code=status,
        )

    def _raise_for_status(self, response: httpx.Response, path: str) -> NoReturn:
        """Translate HTTP status codes into the Pinterest error taxonomy."""
        status = response.status_code
        detail = _safe_detail(response)
        message = f"Pinterest {path} failed with HTTP {status}: {detail}"

        if status in (401, 403):
            raise PinterestAuthError(message, status_code=status)
        if status == 404:
            raise PinterestNotFoundError(message)
        if status == 429:
            self._raise_rate_limit(response, path)
        raise PinterestError(message, status_code=status)

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this instance created it."""
        if self._owns_client:
            await self._client.aclose()


class StubPinterestClient:
    """Stub Pinterest client for development and testing.

    Never makes real API calls. Always returns fake responses.
    """

    def __init__(self) -> None:
        self._boards: list[PinterestBoard] = []
        self._pins: list[PinterestPin] = []
        self._next_board_id = 1000
        self._next_pin_id = 2000
        self._should_fail = False
        self._should_ambiguous = False

    async def list_boards(
        self, *, max_pages: int = DEFAULT_MAX_BOARD_PAGES
    ) -> list[PinterestBoard]:
        logger.debug("stub_pinterest_list_boards", count=len(self._boards))
        return list(self._boards)

    async def list_board_pins(
        self,
        board_id: str,
        *,
        limit: int | None = None,
        max_pages: int = 10,
    ) -> list[PinterestPin]:
        pins = [pin for pin in self._pins if pin.board_id == board_id]
        if limit is None and len(pins) > max_pages * DEFAULT_BOARD_PAGE_SIZE:
            raise PinterestIncompleteScanError(
                "Stub board scan exceeded its page budget.",
                partial_pins=pins[: max_pages * DEFAULT_BOARD_PAGE_SIZE],
                pages_scanned=max_pages,
                bookmark="more",
            )
        return pins[:limit] if limit is not None else pins

    async def create_board(self, request: CreateBoardRequest) -> PinterestBoard:
        if self._should_ambiguous:
            raise PinterestAmbiguousWriteError(
                "Stub: simulating ambiguous write (network failure after send)."
            )
        if self._should_fail:
            raise PinterestError("Stub: simulating definitive failure.")
        board = PinterestBoard(
            id=str(self._next_board_id),
            name=request.name,
            description=request.description,
        )
        self._next_board_id += 1
        self._boards.append(board)
        logger.debug("stub_pinterest_create_board", board_id=board.id, name=board.name)
        return board

    async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
        if self._should_ambiguous:
            raise PinterestAmbiguousWriteError(
                "Stub: simulating ambiguous write (network failure after send)."
            )
        if self._should_fail:
            raise PinterestError("Stub: simulating definitive failure.")
        pin = PinterestPin(
            id=str(self._next_pin_id),
            board_id=request.board_id,
            title=request.title,
            description=request.description,
            link=request.link,
            alt_text=request.alt_text,
            media_url=request.media_source_url,
        )
        self._next_pin_id += 1
        self._pins.append(pin)
        logger.debug("stub_pinterest_create_pin", pin_id=pin.id, board_id=pin.board_id)
        return pin

    async def get_pin(self, pin_id: str) -> PinterestPin | None:
        for pin in self._pins:
            if pin.id == pin_id:
                return pin
        return None

    async def get_user_account(self) -> dict[str, Any]:
        return {"username": "stub"}

    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, Any]:
        return {}

    def set_ambiguous_mode(self, enabled: bool = True) -> None:
        """Test helper: make writes raise PinterestAmbiguousWriteError."""
        self._should_ambiguous = enabled

    def set_failure_mode(self, enabled: bool = True) -> None:
        """Test helper: make writes raise a definitive PinterestError."""
        self._should_fail = enabled


class SafePinterestClient:
    """Safety wrapper that guards Pinterest writes against accidental execution.

    If publish_to_pinterest is False in settings (default), create_pin raises
    ProductionWriteDisabledError immediately before any network call.
    If pinterest_auto_create_boards is False (default), create_board raises
    ProductionWriteDisabledError.
    """

    def __init__(
        self,
        inner: PinterestClient,
        settings: Settings | None = None,
    ) -> None:
        self._inner = inner
        self._sandbox_attempts = 0
        self._settings = settings or build_settings(load_env_file=False)

    @property
    def inner(self) -> PinterestClient:
        return self._inner

    async def list_boards(
        self, *, max_pages: int = DEFAULT_MAX_BOARD_PAGES
    ) -> list[PinterestBoard]:
        return await self._inner.list_boards(max_pages=max_pages)

    async def list_board_pins(
        self,
        board_id: str,
        *,
        limit: int | None = None,
        max_pages: int = 10,
    ) -> list[PinterestPin]:
        return await self._inner.list_board_pins(board_id, limit=limit, max_pages=max_pages)

    async def get_user_account(self) -> dict[str, Any]:
        return await self._inner.get_user_account()

    async def get_pin_analytics(self, pin_id: str, start: date, end: date) -> dict[str, Any]:
        return await self._inner.get_pin_analytics(pin_id, start, end)

    async def create_board(self, request: CreateBoardRequest) -> PinterestBoard:
        if not self._settings.can_create_boards:
            raise ProductionWriteDisabledError(
                "Pinterest board creation is disabled "
                "(PINTEREST_AUTO_CREATE_BOARDS=false or publishing disabled)."
            )
        return await self._inner.create_board(request)

    async def create_pin(self, request: CreatePinRequest) -> PinterestPin:
        if not self._settings.can_publish:
            raise ProductionWriteDisabledError(
                "Pinterest publishing is disabled (PUBLISH_TO_PINTEREST=false "
                "or access token missing)."
            )
        if self._settings.pinterest_environment == "sandbox":
            if self._sandbox_attempts >= self._settings.effective_max_pins_per_run:
                raise ProductionWriteDisabledError("Sandbox single-write cap exhausted")
            self._sandbox_attempts += 1
        return await self._inner.create_pin(request)

    async def get_pin(self, pin_id: str) -> PinterestPin | None:
        return await self._inner.get_pin(pin_id)


# ── Response parsing helpers ─────────────────────────────────────────


def _as_json_object(response: httpx.Response, path: str) -> dict[str, Any]:
    """Parse a JSON object body, raising a typed error when malformed."""
    try:
        payload = response.json()
    except ValueError as e:
        raise PinterestError(f"Pinterest {path} returned a non-JSON body.") from e
    if not isinstance(payload, dict):
        raise PinterestError(f"Pinterest {path} returned an unexpected JSON shape.")
    return payload


def _parse_bookmark(payload: dict[str, Any], path: str) -> str | None:
    if "bookmark" not in payload:
        raise PinterestError(
            f"Pinterest {path} omitted its pagination bookmark; exhaustion cannot be established."
        )
    bookmark = payload.get("bookmark")
    if bookmark is not None and (not isinstance(bookmark, str) or not bookmark):
        raise PinterestError(f"Pinterest {path} returned a malformed bookmark.")
    return bookmark


def _parse_boards(payload: dict[str, Any]) -> list[PinterestBoard]:
    """Extract board objects from a Pinterest list response."""
    items = payload.get("items")
    if not isinstance(items, list):
        raise PinterestError("Pinterest returned a malformed board listing.")
    boards: list[PinterestBoard] = []
    for item in items:
        if not isinstance(item, dict):
            raise PinterestError("Pinterest returned a malformed board item.")
        board_id = item.get("id")
        name = item.get("name")
        if (
            not board_id
            or not isinstance(board_id, str | int)
            or isinstance(board_id, bool)
            or not isinstance(name, str)
            or not name
        ):
            raise PinterestError("Pinterest returned a board without an ID or name.")
        try:
            boards.append(
                PinterestBoard(
                    id=str(board_id),
                    name=name,
                    description=item.get("description"),
                    privacy=str(item.get("privacy", "PUBLIC")),
                    pin_count=item.get("pin_count"),
                    collaborator_count=item.get("collaborator_count"),
                    owner_username=(
                        item["owner"].get("username")
                        if isinstance(item.get("owner"), dict)
                        else None
                    ),
                )
            )
        except ValidationError as error:
            raise PinterestError("Pinterest returned a malformed board model.") from error
    return boards


def _parse_pins(payload: dict[str, Any]) -> list[PinterestPin]:
    """Extract pin objects from a Pinterest list or single-item response."""
    items = payload.get("items")
    if items is None:
        items = [payload] if payload.get("id") else []
    if not isinstance(items, list):
        raise PinterestError("Pinterest returned a malformed Pin listing.")
    pins: list[PinterestPin] = []
    for item in items:
        if not isinstance(item, dict):
            raise PinterestError("Pinterest returned a malformed Pin item.")
        pin_id = item.get("id")
        if not pin_id or not isinstance(pin_id, str | int) or isinstance(pin_id, bool):
            raise PinterestError("Pinterest returned a Pin without an ID.")
        board = item.get("board")
        board_id = item.get("board_id") or (board.get("id") if isinstance(board, dict) else None)
        try:
            pins.append(
                PinterestPin(
                    id=str(pin_id),
                    board_id=str(board_id) if board_id else "",
                    title=item.get("title"),
                    description=item.get("description") or item.get("note"),
                    link=item.get("link"),
                    media_url=item.get("media_url"),
                    alt_text=item.get("alt_text"),
                    created_at=item.get("created_at"),
                    url=item.get("url"),
                )
            )
        except ValidationError as error:
            raise PinterestError("Pinterest returned a malformed Pin model.") from error
    return pins


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse a Retry-After header expressed in seconds."""
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _safe_detail(response: httpx.Response) -> str:
    """Extract a short, non-sensitive error detail from a response body."""
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(payload, dict):
        message = payload.get("message") or payload.get("error")
        if isinstance(message, str):
            return message[:200]
    return str(payload)[:200]
