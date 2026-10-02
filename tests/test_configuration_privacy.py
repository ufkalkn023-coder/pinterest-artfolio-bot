import pytest
from pydantic import ValidationError

from pinterest_art_bot.cli import EXIT_USAGE, main
from pinterest_art_bot.config.sandbox import SandboxConfiguration
from pinterest_art_bot.config.settings import Settings


def test_cli_configuration_error_never_prints_secret_inputs(monkeypatch, capsys):
    token = "fake-test-secret-must-not-appear"
    with pytest.raises(ValidationError) as captured:
        Settings(
            _env_file=None,
            pinterest_access_token=token,
            ai_api_key=token,
            sandbox_pin_writes_enabled=True,
        )

    def invalid_settings():
        raise captured.value

    monkeypatch.setattr("pinterest_art_bot.cli.get_settings", invalid_settings)
    assert main(["status", "--json"]) == EXIT_USAGE
    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert "Sandbox writes cannot use" in output.err


def test_sandbox_configuration_errors_hide_secret_inputs():
    token = "fake-sandbox-secret-must-not-appear"
    with pytest.raises(ValidationError) as captured:
        SandboxConfiguration(_env_file=None, access_token={"token": token})
    assert token not in str(captured.value)
