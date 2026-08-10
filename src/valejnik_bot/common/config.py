"""Everything that cannot change without a restart, plus the defaults for everything that can.

Env-only: `VALEJNIK_` prefix, `__` nested delimiter, optional `.env` file. Never reads a file
path supplied by a user, never calls `subprocess`, never imports `yaml`. Runtime defaults are
nested, so `VALEJNIK_DEFAULTS__POST_INTERVAL_SEC=600` populates `BootSettings().defaults`.
"""

from __future__ import annotations

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from valejnik_bot.common.models import RuntimeSettings


class BootSettings(BaseSettings):
    """Boot-time configuration. Constructed exactly once, in `app.run()`."""

    model_config = SettingsConfigDict(
        env_prefix="VALEJNIK_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    bot_token: SecretStr = SecretStr("")
    admin_password: SecretStr = SecretStr("")
    redis_url: str = "redis://localhost:6379/0"
    redis_max_connections: int = 32
    log_level: str = "INFO"

    ticket_ttl_open_sec: int = 604800
    ticket_ttl_closed_sec: int = 86400
    redraw_min_interval_sec: float = 1.0
    queue_block_sec: int = 5
    queue_max_attempts: int = 5
    queue_error_backoff_sec: int = 600
    admin_cooldown_sec: int = 3600
    admin_max_attempts: int = 4

    defaults: RuntimeSettings = RuntimeSettings()

    @field_validator("bot_token", "admin_password")
    @classmethod
    def _must_not_be_blank(cls, value: SecretStr) -> SecretStr:
        """Reject an unset or whitespace-only secret.

        Not optional: `hmac.compare_digest("", "")` is `True`, so an unset
        `VALEJNIK_ADMIN_PASSWORD` would turn the admin ladder into a comparison that any
        empty candidate satisfies. Failing here with a named field is also the only way an
        absent `VALEJNIK_BOT_TOKEN` produces a legible error instead of aiogram's
        `TokenValidationError` from deep inside `Bot.__init__`.
        """
        if not value.get_secret_value().strip():
            raise ValueError("must be set and non-empty")
        return value
