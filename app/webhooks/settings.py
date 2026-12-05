"""The webhook settings, read once from the environment (see app.config)."""

from __future__ import annotations

import functools
from dataclasses import dataclass

from app.config import load_settings


@dataclass(frozen=True)
class WebhookSettings:
    retry_base_seconds: float
    allowed_hosts: tuple[str, ...]  # lowercased, exact names


@functools.lru_cache(maxsize=1)
def webhook_settings() -> WebhookSettings:
    settings = load_settings()
    return WebhookSettings(
        retry_base_seconds=settings.webhook_retry_base_seconds,
        allowed_hosts=settings.webhook_allowed_hosts,
    )
