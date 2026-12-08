"""Integration fixtures: a real PostgreSQL with the same roles as production.

The compose `tests` service and CI set TEST_OPS_OWNER_URL, TEST_OPS_APP_URL, TEST_CRM_URL
and TEST_CHAT_URL (separate *_test databases created by docker/db/init-db.sh).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, text

from inboxcrm.config import OpsSettings
from inboxcrm.ops import console
from inboxcrm.ops.app import create_app
from inboxcrm.ops.n8n import N8nClient
from inboxcrm.ops.triage.llm.mock import MockProvider

ROOT = Path(__file__).resolve().parents[2]
URLS = {k: os.environ.get(f"TEST_{k.upper()}_URL") for k in ("ops_owner", "ops_app", "crm", "chat")}
TOKEN = "test-ops-token"
SECRET = "test-signing-secret"

pytestmark = pytest.mark.integration


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if all(URLS.values()):
        return
    skip = pytest.mark.skip(reason="TEST_*_URL database URLs not set (run `make test`)")
    for item in items:
        if "integration" in str(item.path):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def owner_engine() -> Engine:
    os.environ["MIGRATIONS_DATABASE_URL"] = URLS["ops_owner"] or ""
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    return create_engine(URLS["ops_owner"] or "")


@pytest.fixture(autouse=True)
def clean_ops(request: pytest.FixtureRequest) -> None:
    if "ops" not in request.fixturenames and "owner_engine" not in request.fixturenames:
        return
    engine: Engine = request.getfixturevalue("owner_engine")
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE ops.messages, ops.approvals, ops.seen_signatures, ops.dead_letters, "
                "ops.dedupe_runs, ops.dedupe_undo, ops.imports, ops.llm_calls, ops.audit_log "
                "RESTART IDENTITY CASCADE"
            )
        )
    console.THROTTLE._fails.clear()


class FakeN8n:
    """Records what the ops API sends to n8n; `fail` makes every call return 503."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.fail = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        import json

        self.calls.append((request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(503 if self.fail else 200)


def ops_settings(**overrides: object) -> OpsSettings:
    base: dict[str, object] = {
        "database_url": URLS["ops_app"] or "",
        "ops_api_token": SecretStr(TOKEN),
        "slack_signing_secret": SecretStr(SECRET),
        "slack_approver_ids": "U0ALEXM,U0SAMRV",
        "n8n_webhook_token": SecretStr("hook"),
        "console_password": SecretStr("console-pass"),
        "session_secret": SecretStr("session-secret-for-tests"),
        "llm_daily_token_budget": 100_000,
        "redrive_base_seconds": 60,
        "redrive_max_attempts": 3,
        "log_format": "console",
    }
    base.update(overrides)
    return OpsSettings.model_validate(base)


@pytest.fixture
def n8n() -> FakeN8n:
    return FakeN8n()


@pytest.fixture
def ops(owner_engine: Engine, n8n: FakeN8n) -> Iterator[TestClient]:
    client = N8nClient(
        "http://n8n:5678",
        "hook",
        httpx.Client(transport=httpx.MockTransport(n8n.handle)),
        sleep=lambda _s: None,
    )
    app = create_app(ops_settings(), MockProvider(), client)
    with TestClient(app, headers={"X-Api-Key": TOKEN}) as tc:
        yield tc
