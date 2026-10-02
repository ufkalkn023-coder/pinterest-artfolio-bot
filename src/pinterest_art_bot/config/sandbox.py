"""Dedicated Sandbox configuration; never derives credentials or IDs from production."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from pinterest_art_bot.config.settings import Settings

SANDBOX_API_URL = "https://api-sandbox.pinterest.com/v5"


class SandboxConfiguration(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PINTEREST_SANDBOX_",
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
    )
    access_token: str = Field(default="", repr=False)
    root_path: Path = Path("data/sandbox")
    pin_writes_enabled: bool = False
    pin_write_limit_per_run: int = Field(
        default=1, ge=0, le=1, validation_alias="SANDBOX_PIN_WRITE_LIMIT_PER_RUN"
    )
    pin_write_limit_per_day: int = Field(
        default=1, ge=0, le=1, validation_alias="SANDBOX_PIN_WRITE_LIMIT_PER_DAY"
    )


def sandbox_settings(production: Settings, sandbox: SandboxConfiguration) -> Settings:
    """Construct isolated effective settings, preserving the production OFF switches."""
    if production.publish_to_pinterest or production.can_schedule or production.can_create_boards:
        raise ValueError("Production switches must be OFF before Sandbox execution")
    if (
        sandbox.access_token.strip()
        and sandbox.access_token.strip() == production.pinterest_access_token.strip()
    ):
        raise ValueError("Sandbox token must differ from the production token")
    root = sandbox.root_path.absolute()
    if any(part.is_symlink() for part in (root, *root.parents)):
        raise ValueError("Sandbox root must not use symlinks")
    root = root.resolve()
    paths = [root / "state.db", root / "scheduler.lock", root / "boards.yaml"]
    prod_paths = [
        Path(p).resolve()
        for p in (
            production.state_db_path,
            production.scheduler_lock_path,
            production.boards_config_path,
        )
    ]
    for path in paths:
        if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
            raise ValueError("Sandbox paths must not use symlinks or hardlinks")
        if path.resolve() in prod_paths:
            raise ValueError("Sandbox paths must be isolated from production")
        if any(p.exists() and path.exists() and path.samefile(p) for p in prod_paths):
            raise ValueError("Sandbox paths must be isolated from production")
    config = production.model_dump() | {
        "pinterest_environment": "sandbox",
        "sandbox_root_path": str(root),
        "pinterest_access_token": "",
        "pinterest_sandbox_access_token": sandbox.access_token,
        "sandbox_pin_writes_enabled": sandbox.pin_writes_enabled,
        "pinterest_api_base_url": SANDBOX_API_URL,
        "state_db_path": str(paths[0]),
        "scheduler_lock_path": str(paths[1]),
        "boards_config_path": str(paths[2]),
        "pinterest_max_pins_per_run": sandbox.pin_write_limit_per_run,
        "pinterest_max_pins_per_day": sandbox.pin_write_limit_per_day,
        "pin_media_mode": "base64",
        "ai_curation_enabled": True,
    }
    return Settings(_env_file=None, **config)  # type: ignore[call-arg]
