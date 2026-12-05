"""Environment configuration, read and validated once at startup.

Only the database settings are used in this slice. The remaining settings are
parsed now so that a bad value fails fast, before any request is served.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


class ConfigError(RuntimeError):
    """A setting is missing or invalid. Messages name the variable, never its value."""


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    name: str
    user: str
    password_file: Path

    def read_password(self) -> str:
        """Return the database password from its file. The value is never logged."""
        try:
            secret = self.password_file.read_text(encoding="utf-8").strip()
        except OSError:
            raise ConfigError(
                f"cannot read the database password file at {self.password_file}"
            ) from None
        if not secret:
            raise ConfigError(f"the database password file at {self.password_file} is empty")
        return secret


@dataclass(frozen=True)
class Settings:
    order_hold_seconds: int
    webhook_retry_base_seconds: float
    webhook_allowed_hosts: tuple[str, ...]
    database: DatabaseSettings


def _text(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise ConfigError(f"{name} is required")
    return value


# Security audit 23: the largest retry base accepted (one day). 2^3 days is the longest wait
# (attempt 4), far inside Postgres interval range; 1e20 would overflow make_interval.
MAX_WEBHOOK_RETRY_BASE_SECONDS = 86400.0


def _integer(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = (env.get(name) or "").strip() or str(default)
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    return value


def _positive_number(env: Mapping[str, str], name: str, default: float,
                     maximum: float = math.inf) -> float:
    raw = (env.get(name) or "").strip() or str(default)
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be a positive number")
    if value > maximum:
        raise ConfigError(f"{name} must be at most {maximum:g}")
    return value


def _hostnames(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    raw = env.get(name) or ""
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Parse every setting from the environment, raising ConfigError on the first problem."""
    source = os.environ if env is None else env
    try:
        port = int(_text(source, "DATABASE_PORT"))
    except ValueError:
        raise ConfigError("DATABASE_PORT must be a whole number") from None
    if not 1 <= port <= 65535:
        raise ConfigError("DATABASE_PORT must be between 1 and 65535")
    return Settings(
        order_hold_seconds=_integer(source, "ORDER_HOLD_SECONDS", default=600, minimum=1),
        webhook_retry_base_seconds=_positive_number(
            source, "WEBHOOK_RETRY_BASE_SECONDS", default=2,
            maximum=MAX_WEBHOOK_RETRY_BASE_SECONDS,
        ),
        webhook_allowed_hosts=_hostnames(source, "WEBHOOK_ALLOWED_HOSTS"),
        database=DatabaseSettings(
            host=_text(source, "DATABASE_HOST"),
            port=port,
            name=_text(source, "DATABASE_NAME"),
            user=_text(source, "DATABASE_USER"),
            password_file=Path(_text(source, "DATABASE_PASSWORD_FILE")),
        ),
    )
