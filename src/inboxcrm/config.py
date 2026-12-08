"""Settings for each service, read from environment variables (see .env.example)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class _Base(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"


class OpsSettings(_Base):
    """The ops API: triage, approvals, dead letters, dedupe plans, imports and the console."""

    database_url: str = "postgresql+psycopg://ops_app@localhost:5432/ops"
    ops_api_token: SecretStr = SecretStr("")
    # Slack request signing (https://api.slack.com/authentication/verifying-requests-from-slack)
    slack_signing_secret: SecretStr = SecretStr("")
    slack_approver_ids: str = ""  # comma-separated Slack user IDs allowed to decide
    slack_max_skew_seconds: int = 300
    # Where n8n is reachable from this service, and the header token its webhooks require.
    n8n_internal_url: str = "http://n8n:5678"
    n8n_webhook_token: SecretStr = SecretStr("")
    # Provider choice handed to the workflows (non-secret; credentials live in n8n).
    mail_provider: Literal["smtp", "gmail"] = "smtp"
    crm_base_url: str = "http://crm-mock:8000"
    chat_base_url: str = "http://chat-mock:8000/api"
    approval_channel: str = "C0APPROVALS"
    alerts_channel: str = "C0OPSALERTS"
    reply_from: str = "Kestrel Labware Sales <sales@kestrel-labware.example>"
    company_website: str = "https://kestrel-labware.example"
    # LLM
    llm_provider: Literal["mock", "gemini"] = "mock"
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = "gemini-2.5-flash"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    llm_timeout_seconds: float = 20.0
    llm_daily_token_budget: int = Field(default=200_000, ge=0)
    min_confidence: float = Field(default=0.6, ge=0, le=1)
    # Dead letters: retry after base * 2^attempt seconds, give up after max attempts.
    redrive_base_seconds: int = Field(default=60, ge=1)
    redrive_max_attempts: int = Field(default=5, ge=1)
    payload_retention_days: int = Field(default=14, ge=1)
    # Console login
    console_username: str = "admin"
    console_password: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    console_secure_cookie: bool = False
    public_n8n_url: str = "http://localhost:5680"

    @property
    def approver_ids(self) -> frozenset[str]:
        """Slack user IDs that may approve, edit or reject."""
        return frozenset(i.strip() for i in self.slack_approver_ids.split(",") if i.strip())


class CrmMockSettings(_Base):
    """The HubSpot-compatible mock CRM."""

    database_url: str = "postgresql+psycopg://crm_mock@localhost:5432/mocks"
    crm_mock_token: SecretStr = SecretStr("")
    enable_fault_injection: bool = False


class ChatMockSettings(_Base):
    """The Slack-compatible mock chat with the approval desk UI."""

    database_url: str = "postgresql+psycopg://chat_mock@localhost:5432/mocks"
    chat_mock_token: SecretStr = SecretStr("")
    # Interactions are signed with this secret and posted here, exactly like Slack does.
    slack_signing_secret: SecretStr = SecretStr("")
    interactions_url: str = "http://ops:8000/slack/interactions"
    public_ops_url: str = "http://localhost:8300"
    public_crm_url: str = "http://localhost:8301"
