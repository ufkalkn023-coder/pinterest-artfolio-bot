"""Pinterest OAuth 2.0 authorization-code and refresh-token flow (production)."""

from __future__ import annotations

import base64
import hmac
import http.server
import os
import re
import secrets
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from pinterest_art_bot.pinterest.errors import PinterestAuthError

PINTEREST_OAUTH_AUTHORIZE_URL = "https://www.pinterest.com/oauth/"
PINTEREST_OAUTH_TOKEN_URL = "https://api.pinterest.com/v5/oauth/token"
PINTEREST_OAUTH_SCOPES: tuple[str, ...] = (
    "boards:read",
    "boards:write",
    "pins:read",
    "pins:write",
    "user_accounts:read",
)
REQUIRED_WRITE_SCOPES: tuple[str, ...] = ("boards:write", "pins:write")
OAUTH_CALLBACK_TIMEOUT_SECONDS = 300.0

_ENV_ASSIGNMENT_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_SAFE_ERROR_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.: -]")


@dataclass(frozen=True)
class OAuthTokenResult:
    """Result of a Pinterest OAuth token exchange or refresh."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: datetime
    expires_in: int
    scopes: tuple[str, ...]
    refresh_token_expires_in: int | None = None

    @property
    def expires_at_iso(self) -> str:
        """ISO-8601 UTC timestamp string ending in 'Z'."""
        return (
            self.expires_at.astimezone(UTC)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )


def generate_oauth_state() -> str:
    """Generate a cryptographically random OAuth state parameter."""
    return secrets.token_urlsafe(32)


def build_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    scopes: Sequence[str] = PINTEREST_OAUTH_SCOPES,
) -> str:
    """Build the Pinterest OAuth authorization URL."""
    if not client_id.strip():
        raise PinterestAuthError("PINTEREST_APP_ID is required to build the authorize URL.")
    if not redirect_uri.strip():
        raise PinterestAuthError("PINTEREST_OAUTH_REDIRECT_URI is required.")
    if not state.strip():
        raise PinterestAuthError("OAuth state must not be empty.")
    query = urlencode(
        {
            "client_id": client_id.strip(),
            "redirect_uri": redirect_uri.strip(),
            "response_type": "code",
            "scope": ",".join(scopes),
            "state": state,
        }
    )
    return f"{PINTEREST_OAUTH_AUTHORIZE_URL}?{query}"


def parse_redirect_uri(redirect_uri: str) -> tuple[int, str]:
    """Validate a localhost redirect URI and return ``(port, path)``."""
    parsed = urlsplit(redirect_uri.strip())
    if parsed.scheme.lower() != "http":
        raise PinterestAuthError(
            "PINTEREST_OAUTH_REDIRECT_URI must use http:// for local callback."
        )
    if parsed.hostname not in {"localhost", "127.0.0.1"}:
        raise PinterestAuthError(
            "PINTEREST_OAUTH_REDIRECT_URI host must be localhost or 127.0.0.1."
        )
    if parsed.port is None:
        raise PinterestAuthError("PINTEREST_OAUTH_REDIRECT_URI must include an explicit port.")
    return parsed.port, (parsed.path or "/")


class _ReusableHTTPServer(http.server.HTTPServer):
    allow_reuse_address = True


def wait_for_oauth_callback(
    *,
    port: int,
    path: str,
    expected_state: str,
    timeout_seconds: float = OAUTH_CALLBACK_TIMEOUT_SECONDS,
    on_ready: Callable[[int], None] | None = None,
) -> str:
    """Listen on 127.0.0.1 for one OAuth callback and return the authorization code."""
    expected_path = path if path.startswith("/") else f"/{path}"
    outcome: dict[str, Any] = {}

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path != expected_path:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Not found.")
                return

            params = parse_qs(parsed.query, keep_blank_values=True)
            if "error" in params:
                err_name = _sanitize_error_value(params["error"][0])
                outcome["error"] = f"OAuth authorization rejected by Pinterest (error={err_name})."
                self._write_html(
                    400,
                    "<html><body><h1>Authorization failed</h1>"
                    "<p>You may close this window and return to the terminal.</p></body></html>",
                )
                return

            returned_state = params.get("state", [""])[0]
            if not returned_state or not hmac.compare_digest(returned_state, expected_state):
                outcome["error"] = "OAuth callback state mismatch."
                self._write_html(
                    400,
                    "<html><body><h1>State mismatch</h1>"
                    "<p>Authorization aborted. You may close this window.</p></body></html>",
                )
                return

            code = params.get("code", [""])[0].strip()
            if not code:
                outcome["error"] = "OAuth callback did not include an authorization code."
                self._write_html(
                    400,
                    "<html><body><h1>Missing code</h1>"
                    "<p>Authorization aborted. You may close this window.</p></body></html>",
                )
                return

            outcome["code"] = code
            self._write_html(
                200,
                "<html><body><h1>Authorization received</h1>"
                "<p>You may close this window and return to the terminal.</p></body></html>",
            )

        def _write_html(self, status: int, body: str) -> None:
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            # Never log request lines: they contain the authorization code and state.
            return

    server = _ReusableHTTPServer(("127.0.0.1", port), _CallbackHandler)
    try:
        if on_ready is not None:
            on_ready(int(server.server_port))
        deadline = time.monotonic() + timeout_seconds
        while "code" not in outcome and "error" not in outcome:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PinterestAuthError("Timed out waiting for OAuth callback.")
            server.timeout = remaining
            server.handle_request()
        if "error" in outcome:
            raise PinterestAuthError(str(outcome["error"]))
        return str(outcome["code"])
    finally:
        server.server_close()


async def exchange_authorization_code(
    *,
    app_id: str,
    app_secret: str,
    code: str,
    redirect_uri: str,
    timeout_seconds: float = 20.0,
    http_client: httpx.AsyncClient | None = None,
) -> OAuthTokenResult:
    """Exchange an authorization code for access and refresh tokens."""
    if not app_id.strip() or not app_secret.strip():
        raise PinterestAuthError("PINTEREST_APP_ID and PINTEREST_APP_SECRET are required.")
    if not code.strip():
        raise PinterestAuthError("Authorization code must not be empty.")

    result = await _post_token_request(
        app_id=app_id,
        app_secret=app_secret,
        form_data={
            "grant_type": "authorization_code",
            "code": code.strip(),
            "redirect_uri": redirect_uri.strip(),
        },
        require_refresh_token=True,
        timeout_seconds=timeout_seconds,
        http_client=http_client,
    )
    missing_scopes = [scope for scope in REQUIRED_WRITE_SCOPES if scope not in result.scopes]
    if missing_scopes:
        missing_str = ", ".join(missing_scopes)
        granted_str = ", ".join(result.scopes) or "none"
        raise PinterestAuthError(
            f"OAuth token is missing required scope(s): {missing_str} (granted: {granted_str})."
        )
    return result


async def refresh_access_token(
    *,
    app_id: str,
    app_secret: str,
    refresh_token: str,
    timeout_seconds: float = 20.0,
    http_client: httpx.AsyncClient | None = None,
) -> OAuthTokenResult:
    """Exchange a refresh token for a new access token (and refresh token if returned)."""
    if not app_id.strip() or not app_secret.strip():
        raise PinterestAuthError("PINTEREST_APP_ID and PINTEREST_APP_SECRET are required.")
    if not refresh_token.strip():
        raise PinterestAuthError("PINTEREST_REFRESH_TOKEN is required.")

    return await _post_token_request(
        app_id=app_id,
        app_secret=app_secret,
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token.strip(),
        },
        require_refresh_token=False,
        timeout_seconds=timeout_seconds,
        http_client=http_client,
    )


async def _post_token_request(
    *,
    app_id: str,
    app_secret: str,
    form_data: dict[str, str],
    require_refresh_token: bool,
    timeout_seconds: float,
    http_client: httpx.AsyncClient | None,
) -> OAuthTokenResult:
    headers = {
        "Authorization": _basic_auth_header(app_id.strip(), app_secret.strip()),
        "Accept": "application/json",
    }
    try:
        if http_client is None:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=10.0)) as c:
                response = await c.post(PINTEREST_OAUTH_TOKEN_URL, headers=headers, data=form_data)
        else:
            response = await http_client.post(
                PINTEREST_OAUTH_TOKEN_URL, headers=headers, data=form_data
            )
    except httpx.HTTPError as exc:
        raise PinterestAuthError(
            f"Pinterest OAuth token request failed ({type(exc).__name__})."
        ) from None

    if response.status_code >= 400:
        detail = _safe_oauth_error_detail(response)
        raise PinterestAuthError(
            f"Pinterest OAuth token endpoint returned HTTP {response.status_code}: {detail}",
            status_code=response.status_code,
        )

    try:
        payload = response.json()
    except ValueError:
        raise PinterestAuthError(
            "Pinterest OAuth token endpoint returned non-JSON response."
        ) from None

    if not isinstance(payload, dict):
        raise PinterestAuthError("Pinterest OAuth token endpoint returned unexpected JSON shape.")

    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise PinterestAuthError("Pinterest OAuth response is missing access_token.")

    raw_refresh = payload.get("refresh_token")
    refresh_token = raw_refresh.strip() if isinstance(raw_refresh, str) else ""
    if require_refresh_token and not refresh_token:
        raise PinterestAuthError("Pinterest OAuth response is missing refresh_token.")

    raw_expires_in = payload.get("expires_in")
    if (
        not isinstance(raw_expires_in, int)
        or isinstance(raw_expires_in, bool)
        or raw_expires_in <= 0
    ):
        raise PinterestAuthError("Pinterest OAuth response is missing a valid expires_in.")

    raw_rt_expires = payload.get("refresh_token_expires_in")
    refresh_token_expires_in: int | None = None
    if (
        isinstance(raw_rt_expires, int)
        and not isinstance(raw_rt_expires, bool)
        and raw_rt_expires > 0
    ):
        refresh_token_expires_in = raw_rt_expires

    scopes = _parse_scopes(payload.get("scope"))
    expires_at = datetime.now(UTC) + timedelta(seconds=raw_expires_in)
    return OAuthTokenResult(
        access_token=access_token.strip(),
        refresh_token=refresh_token,
        expires_at=expires_at,
        expires_in=raw_expires_in,
        scopes=scopes,
        refresh_token_expires_in=refresh_token_expires_in,
    )


def persist_oauth_tokens(env_path: Path, result: OAuthTokenResult) -> None:
    """Update OAuth token keys in ``env_path`` atomically with mode 0600."""
    updates: dict[str, str] = {
        "PINTEREST_ACCESS_TOKEN": result.access_token,
        "PINTEREST_ACCESS_TOKEN_EXPIRES_AT": result.expires_at_iso,
    }
    if result.refresh_token:
        updates["PINTEREST_REFRESH_TOKEN"] = result.refresh_token

    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True)
    else:
        existing_lines = []

    seen: set[str] = set()
    output_lines: list[str] = []
    for line in existing_lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            output_lines.append(line)
            continue
        match = _ENV_ASSIGNMENT_RE.match(line)
        if match:
            key = match.group(1)
            if key in updates and key not in seen:
                ending = "\r\n" if line.endswith("\r\n") else "\n"
                output_lines.append(f"{key}={updates[key]}{ending}")
                seen.add(key)
                continue
        output_lines.append(line)

    if output_lines and not output_lines[-1].endswith(("\n", "\r\n")):
        output_lines[-1] = output_lines[-1] + "\n"

    for key, value in updates.items():
        if key not in seen:
            output_lines.append(f"{key}={value}\n")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=env_path.parent,
            prefix=".env.oauth.",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            os.fchmod(tmp.fileno(), 0o600)
            tmp.writelines(output_lines)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, env_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _basic_auth_header(app_id: str, app_secret: str) -> str:
    raw = f"{app_id}:{app_secret}".encode()
    encoded = base64.b64encode(raw).decode("ascii")
    return f"Basic {encoded}"


def _parse_scopes(raw_scope: object) -> tuple[str, ...]:
    if not isinstance(raw_scope, str) or not raw_scope.strip():
        return ()
    return tuple(part for part in raw_scope.replace(",", " ").split() if part)


def _sanitize_error_value(value: str) -> str:
    return _SAFE_ERROR_TOKEN_RE.sub("", value)[:64] or "unknown"


def _safe_oauth_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return "invalid_response"
    if isinstance(payload, dict):
        err = payload.get("error")
        msg = payload.get("message") or payload.get("error_description")
        parts: list[str] = []
        if isinstance(err, str) and err.strip():
            parts.append(_sanitize_error_value(err.strip()))
        if isinstance(msg, str) and msg.strip():
            parts.append(msg.strip()[:120])
        if parts:
            return " - ".join(parts)
    return "oauth_error"
