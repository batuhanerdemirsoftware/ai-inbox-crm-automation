"""Pick the configured provider."""

from __future__ import annotations

from inboxcrm.config import OpsSettings
from inboxcrm.ops.triage.llm.base import Provider
from inboxcrm.ops.triage.llm.gemini import GeminiProvider
from inboxcrm.ops.triage.llm.mock import MockProvider


def make_provider(settings: OpsSettings) -> Provider:
    """`mock` (offline, default) or `gemini` (needs GEMINI_API_KEY; the free tier works)."""
    if settings.llm_provider == "gemini":
        return GeminiProvider(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.gemini_model,
            base_url=settings.gemini_base_url,
            timeout=settings.llm_timeout_seconds,
        )
    return MockProvider()
