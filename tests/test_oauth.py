from __future__ import annotations

import base64
import json
import os
import stat
import threading
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from pinterest_art_bot.bootstrap import build_application
from pinterest_art_bot.cli import EXIT_ERROR, EXIT_OK, main
from pinterest_art_bot.config.settings import Settings
from pinterest_art_bot.pinterest.errors import PinterestAuthError
from pinterest_art_bot.pinterest.oauth import (
    PINTEREST_OAUTH_AUTHORIZE_URL,
    PINTEREST_OAUTH_SCOPES,
    PINTEREST_OAUTH_TOKEN_URL,
    OAuthTokenResult,
    build_authorize_url,
    exchange_authorization_code,
    generate_oauth_state,
    persist_oauth_tokens,
    refresh_access_token,
    wait_for_oauth_callback,
)
from pinterest_art_bot.pipeline.preflight import CheckStatus, PreflightReport, _check_switches

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _mock_token_client(
    *,
    access_token: str = "secret-access-token-123",
    refresh_token: str | None = "secret-refresh-token-456",
    expires_in: int = 2592000,
    scope: str = "boards:read,boards:write,pins:read,pins:write,user_accounts:read",
    status_code: int = 200,
    captured: list[httpx.Request] | None = None,
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        if status_code >= 400:
            return httpx.Response(status_code, json={"error": "invalid_grant", "message": "bad"})
        body: dict[str, object] = {
            "access_token": access_token,
            "expires_in": expires_in,
            "refresh_token_expires_in": 31536000,
            "scope": scope,
        }
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        return httpx.Response(200, json=body)

    return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler))


def test_settings_oauth_secrets_hidden_in_repr() -> None:
    s = Settings(
        _env_file=None,
        pinterest_app_id="secret-app-id-xyz",
        pinterest_app_secret="secret-app-secret-xyz",
        pinterest_refresh_token="secret-refresh-xyz",
        pinterest_access_token_expires_at="",
    )
    rendered = repr(s)
    assert "secret-app-id-xyz" not in rendered
    assert "secret-app-secret-xyz" not in rendered
    assert "secret-refresh-xyz" not in rendered
    assert s.pinterest_access_token_expires_at is None
    assert s.pinterest_oauth_redirect_uri == "http://localhost:3000/callback"


def test_build_authorize_url_and_state() -> None:
    s1 = generate_oauth_state()
    s2 = generate_oauth_state()
    assert s1 != s2
    assert len(s1) >= 32

    url = build_authorize_url(
        client_id="app-123",
        redirect_uri="http://localhost:3000/callback",
        state=s1,
    )
    assert url.startswith(PINTEREST_OAUTH_AUTHORIZE_URL)
    parsed = urlsplit(url)
    params = parse_qs(parsed.query)
    assert params["client_id"] == ["app-123"]
    assert params["redirect_uri"] == ["http://localhost:3000/callback"]
    assert params["response_type"] == ["code"]
    assert params["scope"] == [",".join(PINTEREST_OAUTH_SCOPES)]
    assert params["state"] == [s1]


def _send_callback_in_thread(
    port_holder: dict[str, int],
    ready_event: threading.Event,
    query: str,
    status_holder: dict[str, int] | None = None,
) -> threading.Thread:
    def worker() -> None:
        ready_event.wait(timeout=5.0)
        port = port_holder["port"]
        url = f"http://127.0.0.1:{port}/callback?{query}"
        try:
            with urllib.request.urlopen(url, timeout=5.0) as resp:
                if status_holder is not None:
                    status_holder["status"] = resp.status
        except urllib.error.HTTPError as err:
            if status_holder is not None:
                status_holder["status"] = err.code

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


def test_callback_accepts_matching_state() -> None:
    port_holder: dict[str, int] = {}
    ready = threading.Event()
    status_holder: dict[str, int] = {}

    def on_ready(port: int) -> None:
        port_holder["port"] = port
        ready.set()

    thread = _send_callback_in_thread(
        port_holder,
        ready,
        "code=auth-code-secret-999&state=expected-state-abc",
        status_holder,
    )
    code = wait_for_oauth_callback(
        port=0,
        path="/callback",
        expected_state="expected-state-abc",
        timeout_seconds=5.0,
        on_ready=on_ready,
    )
    thread.join(timeout=5.0)
    assert code == "auth-code-secret-999"
    assert status_holder["status"] == 200


def test_callback_rejects_state_mismatch() -> None:
    port_holder: dict[str, int] = {}
    ready = threading.Event()
    status_holder: dict[str, int] = {}

    def on_ready(port: int) -> None:
        port_holder["port"] = port
        ready.set()

    thread = _send_callback_in_thread(
        port_holder,
        ready,
        "code=auth-code-secret-999&state=wrong-state",
        status_holder,
    )
    with pytest.raises(PinterestAuthError, match="state mismatch"):
        wait_for_oauth_callback(
            port=0,
            path="/callback",
            expected_state="expected-state-abc",
            timeout_seconds=5.0,
            on_ready=on_ready,
        )
    thread.join(timeout=5.0)
    assert status_holder["status"] == 400


def test_callback_rejects_error_param() -> None:
    port_holder: dict[str, int] = {}
    ready = threading.Event()
    status_holder: dict[str, int] = {}

    def on_ready(port: int) -> None:
        port_holder["port"] = port
        ready.set()

    thread = _send_callback_in_thread(
        port_holder,
        ready,
        "error=access_denied&state=expected-state-abc",
        status_holder,
    )
    with pytest.raises(PinterestAuthError, match="access_denied"):
        wait_for_oauth_callback(
            port=0,
            path="/callback",
            expected_state="expected-state-abc",
            timeout_seconds=5.0,
            on_ready=on_ready,
        )
    thread.join(timeout=5.0)
    assert status_holder["status"] == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("granted_scope", "expected_missing", "unexpected_missing"),
    [
        (
            "boards:read,boards:write,pins:read,user_accounts:read",
            ("pins:write",),
            ("boards:write",),
        ),
        (
            "boards:read,pins:read,pins:write,user_accounts:read",
            ("boards:write",),
            ("pins:write",),
        ),
        ("boards:read,pins:read,user_accounts:read", ("boards:write", "pins:write"), ()),
    ],
)
async def test_exchange_rejects_missing_required_write_scopes(
    granted_scope: str,
    expected_missing: tuple[str, ...],
    unexpected_missing: tuple[str, ...],
) -> None:
    client = _mock_token_client(scope=granted_scope)
    async with client:
        with pytest.raises(PinterestAuthError) as exc_info:
            await exchange_authorization_code(
                app_id="app-1",
                app_secret="secret-1",
                code="code-1",
                redirect_uri="http://localhost:3000/callback",
                http_client=client,
            )
    message = str(exc_info.value)
    missing_part = message.split("(granted:", 1)[0]
    for scope in expected_missing:
        assert scope in missing_part
    for scope in unexpected_missing:
        assert scope not in missing_part


@pytest.mark.asyncio
async def test_exchange_and_refresh_send_basic_auth_and_form_body() -> None:
    captured: list[httpx.Request] = []
    client = _mock_token_client(captured=captured)
    async with client:
        result = await exchange_authorization_code(
            app_id="my-app",
            app_secret="my-secret",
            code="my-code",
            redirect_uri="http://localhost:3000/callback",
            http_client=client,
        )
        assert result.access_token == "secret-access-token-123"
        assert result.refresh_token == "secret-refresh-token-456"
        assert "boards:write" in result.scopes
        assert "pins:write" in result.scopes

        refreshed = await refresh_access_token(
            app_id="my-app",
            app_secret="my-secret",
            refresh_token="secret-refresh-token-456",
            http_client=client,
        )
        assert refreshed.access_token == "secret-access-token-123"

    expected_auth = "Basic " + base64.b64encode(b"my-app:my-secret").decode("ascii")
    assert len(captured) == 2
    assert str(captured[0].url) == PINTEREST_OAUTH_TOKEN_URL
    assert captured[0].headers["Authorization"] == expected_auth
    assert "grant_type=authorization_code" in captured[0].content.decode()
    assert "grant_type=refresh_token" in captured[1].content.decode()


def test_persist_oauth_tokens_preserves_lines_sets_0600_and_is_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Header comment\n"
        "PUBLISH_TO_PINTEREST=false\n"
        "PINTEREST_ACCESS_TOKEN=old-token\n"
        "# Mid comment\n"
        "DEFAULT_MUSEUM=cleveland\n",
        encoding="utf-8",
    )
    os.chmod(env_file, 0o644)

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)

    result = OAuthTokenResult(
        access_token="new-access-tok",
        refresh_token="new-refresh-tok",
        expires_at=datetime(2027, 1, 6, 12, 0, 0, tzinfo=UTC),
        expires_in=2592000,
        scopes=("boards:read", "pins:read", "pins:write"),
    )
    persist_oauth_tokens(env_file, result)

    assert len(replace_calls) == 1
    assert replace_calls[0][1] == env_file
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    content = env_file.read_text(encoding="utf-8")
    assert "# Header comment\n" in content
    assert "PUBLISH_TO_PINTEREST=false\n" in content
    assert "# Mid comment\n" in content
    assert "DEFAULT_MUSEUM=cleveland\n" in content
    assert "PINTEREST_ACCESS_TOKEN=new-access-tok\n" in content
    assert "PINTEREST_REFRESH_TOKEN=new-refresh-tok\n" in content
    assert "PINTEREST_ACCESS_TOKEN_EXPIRES_AT=2027-01-06T12:00:00Z\n" in content
    assert "old-token" not in content


def test_cli_oauth_login_and_refresh_hide_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DEFAULT_MUSEUM=cleveland\n", encoding="utf-8")

    app_secret = "super-secret-app-secret-DO-NOT-PRINT"
    auth_code = "super-secret-auth-code-DO-NOT-PRINT"
    access_token = "super-secret-access-token-DO-NOT-PRINT"
    refresh_token = "super-secret-refresh-token-DO-NOT-PRINT"
    rotated_refresh = "super-secret-rotated-refresh-DO-NOT-PRINT"

    settings = Settings(
        _env_file=None,
        pinterest_app_id="app-id-123",
        pinterest_app_secret=app_secret,
        pinterest_refresh_token=refresh_token,
        pinterest_oauth_redirect_uri="http://localhost:3000/callback",
    )
    monkeypatch.setattr("pinterest_art_bot.cli.get_settings", lambda: settings)
    monkeypatch.setattr("pinterest_art_bot.cli.webbrowser.open", lambda _url: False)

    def fake_wait_for_callback(**_kwargs: object) -> str:
        return auth_code

    monkeypatch.setattr(
        "pinterest_art_bot.pinterest.oauth.wait_for_oauth_callback",
        fake_wait_for_callback,
    )
    monkeypatch.setattr(
        "pinterest_art_bot.pinterest.oauth.httpx.AsyncClient",
        lambda **_kw: _mock_token_client(
            access_token=access_token,
            refresh_token=refresh_token,
        ),
    )

    with caplog.at_level("DEBUG"):
        rc = main(["oauth-login", "--env-file", str(env_file)])
    assert rc == EXIT_OK
    out = capsys.readouterr()
    combined = out.out + out.err + caplog.text
    assert "saved" in out.out
    assert "boards:write" in out.out
    assert "pins:write" in out.out
    assert "expires_at:" in out.out
    for secret in (app_secret, auth_code, access_token, refresh_token):
        assert secret not in combined

    monkeypatch.setattr(
        "pinterest_art_bot.pinterest.oauth.httpx.AsyncClient",
        lambda **_kw: _mock_token_client(
            access_token="refreshed-access-secret-DO-NOT-PRINT",
            refresh_token=rotated_refresh,
        ),
    )
    with caplog.at_level("DEBUG"):
        rc2 = main(["oauth-refresh", "--env-file", str(env_file)])
    assert rc2 == EXIT_OK
    out2 = capsys.readouterr()
    combined2 = out2.out + out2.err + caplog.text
    assert "saved" in out2.out
    for secret in (
        app_secret,
        refresh_token,
        rotated_refresh,
        "refreshed-access-secret-DO-NOT-PRINT",
    ):
        assert secret not in combined2


def test_cli_oauth_login_failure_returns_error_without_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    env_file = tmp_path / ".env"
    app_secret = "super-secret-app-secret-FAIL"
    settings = Settings(
        _env_file=None,
        pinterest_app_id="app-id-123",
        pinterest_app_secret=app_secret,
    )
    monkeypatch.setattr("pinterest_art_bot.cli.get_settings", lambda: settings)
    monkeypatch.setattr("pinterest_art_bot.cli.webbrowser.open", lambda _url: False)
    monkeypatch.setattr(
        "pinterest_art_bot.pinterest.oauth.wait_for_oauth_callback",
        lambda **_kw: "secret-code-FAIL",
    )
    monkeypatch.setattr(
        "pinterest_art_bot.pinterest.oauth.httpx.AsyncClient",
        lambda **_kw: _mock_token_client(status_code=401),
    )

    with caplog.at_level("DEBUG"):
        rc = main(["oauth-login", "--env-file", str(env_file)])
    assert rc == EXIT_ERROR
    out = capsys.readouterr()
    combined = out.out + out.err + caplog.text
    assert app_secret not in combined
    assert "secret-code-FAIL" not in combined
    assert not env_file.exists()


def test_preflight_warns_under_7_days_and_blocks_expired() -> None:
    now = datetime.now(UTC)

    expiring_soon = Settings(
        _env_file=None,
        pinterest_access_token="tok",
        pinterest_access_token_expires_at=now + timedelta(days=3),
    )
    warn_report = PreflightReport(museum="cleveland")
    _check_switches(warn_report, expiring_soon)
    expiry_checks = [c for c in warn_report.checks if c.name == "token expiry"]
    assert len(expiry_checks) == 1
    assert expiry_checks[0].status == CheckStatus.WARNING
    assert "oauth-refresh" in (expiry_checks[0].remedy or "")

    expired = Settings(
        _env_file=None,
        pinterest_access_token="tok",
        pinterest_access_token_expires_at=now - timedelta(hours=1),
    )
    block_report = PreflightReport(museum="cleveland")
    _check_switches(block_report, expired)
    blocked_checks = [c for c in block_report.checks if c.name == "token expiry"]
    assert len(blocked_checks) == 1
    assert blocked_checks[0].status == CheckStatus.BLOCKER
    assert "oauth-refresh" in (blocked_checks[0].remedy or "")
    assert block_report.ready is False


def test_status_reports_access_token_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expires_at = datetime.now(UTC) + timedelta(days=2)
    settings = Settings(
        _env_file=None,
        pinterest_access_token="tok",
        pinterest_access_token_expires_at=expires_at,
        state_db_path=str(tmp_path / "state.db"),
        boards_config_path=str(tmp_path / "missing-boards.yaml"),
    )
    app = build_application(settings, in_memory_state=True)
    monkeypatch.setattr("pinterest_art_bot.cli.get_settings", lambda: settings)
    monkeypatch.setattr("pinterest_art_bot.cli.build_application", lambda _s: app)

    assert main(["status", "--json"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["capabilities"]["access_token_expires_at"] is not None
    assert any("oauth-refresh" in w for w in payload["warnings"])
