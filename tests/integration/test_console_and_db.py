"""Ops console (login, CSRF, pages, actions) and least-privilege database roles."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from inboxcrm.ops.app import create_app
from tests.integration.conftest import URLS, FakeN8n, ops_settings
from tests.integration.test_ops_api import until_card


def csrf(client: TestClient, path: str = "/login") -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', client.get(path).text)
    assert match, path
    return match.group(1)


def login(client: TestClient, password: str = "console-pass") -> int:
    return client.post(
        "/login",
        data={"username": "admin", "password": password, "csrf": csrf(client)},
        follow_redirects=False,
    ).status_code


def test_pages_need_login_and_render(ops: TestClient, n8n: FakeN8n) -> None:
    assert ops.get("/", follow_redirects=False).headers["location"] == "/login"
    until_card(ops)
    assert login(ops) == 303
    for path in ("/", "/dead-letters", "/dedupe", "/imports", "/audit"):
        page = ops.get(path)
        assert page.status_code == 200, path
        assert "Content-Security-Policy" in page.headers
    assert "Mara Lindqvist" in ops.get("/").text
    assert ops.get("/dedupe/999").status_code == 404
    assert ops.get("/imports/999").status_code == 404


def test_wrong_password_is_throttled(ops: TestClient) -> None:
    for _ in range(5):
        assert login(ops, "nope") == 401
    blocked = ops.post(
        "/login", data={"username": "admin", "password": "console-pass", "csrf": csrf(ops)}
    )
    assert blocked.status_code == 401 and "Too many attempts" in blocked.text


def test_forms_require_the_csrf_token(ops: TestClient, n8n: FakeN8n) -> None:
    assert (
        ops.post(
            "/login", data={"username": "admin", "password": "console-pass", "csrf": "forged"}
        ).status_code
        == 403
    )
    login(ops)
    assert ops.post("/dedupe/start", data={"mode": "apply", "csrf": "forged"}).status_code == 403
    token = csrf(ops, "/dedupe")
    res = ops.post("/dedupe/start", data={"mode": "dry_run", "csrf": token}, follow_redirects=False)
    assert res.headers["location"] == "/dedupe?flash=started"
    assert n8n.calls[-1] == ("/webhook/crm-dedupe", {"mode": "dry_run", "requested_by": "admin"})
    assert ops.post("/dedupe/start", data={"mode": "drop", "csrf": token}).status_code == 400
    n8n.fail = True
    res = ops.post("/dedupe/start", data={"mode": "dry_run", "csrf": token}, follow_redirects=False)
    assert res.headers["location"] == "/dedupe?flash=n8n-unavailable"
    res = ops.post("/dedupe/4/undo", data={"csrf": token}, follow_redirects=False)
    assert res.headers["location"] == "/dedupe?flash=n8n-unavailable"
    n8n.fail = False
    assert (
        ops.post("/dedupe/4/undo", data={"csrf": token}, follow_redirects=False).headers["location"]
        == "/dedupe/4"
    )
    assert ops.post("/logout", data={"csrf": token}, follow_redirects=False).status_code == 303
    assert ops.get("/", follow_redirects=False).status_code == 303


def test_retry_dead_letter_from_console(ops: TestClient) -> None:
    card = until_card(ops)
    ops.post(
        "/v1/dead-letters", json={"workflow": "w", "node": "n", "error": "x", "execution_id": "1"}
    )
    login(ops)
    token = csrf(ops, "/dead-letters")
    assert "Retry" in ops.get("/dead-letters").text
    res = ops.post("/dead-letters/1/retry", data={"csrf": token}, follow_redirects=False)
    assert res.status_code == 303
    assert (
        ops.get("/v1/dead-letters/due").json()["items"][0]["email"]["message_id"]
        == (card["email"]["message_id"])
    )


def test_app_refuses_to_start_without_session_secret(owner_engine: Engine) -> None:
    from pydantic import SecretStr

    with pytest.raises(RuntimeError):
        create_app(ops_settings(session_secret=SecretStr("")))


def test_app_role_cannot_change_schema_or_history(owner_engine: Engine, ops: TestClient) -> None:
    until_card(ops)
    app = create_engine(URLS["ops_app"] or "")
    forbidden = [
        "DROP TABLE ops.messages",
        "ALTER TABLE ops.messages ADD COLUMN x int",
        "CREATE TABLE ops.evil (id int)",
        "UPDATE ops.llm_calls SET model = 'x'",
        "DELETE FROM ops.audit_log",
        "TRUNCATE ops.messages",
    ]
    for sql in forbidden:
        with app.connect() as conn, pytest.raises(DBAPIError):
            conn.execute(text(sql))
    with app.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM ops.messages")).scalar_one() == 1
    mocks = create_engine((URLS["ops_app"] or "").rsplit("/", 1)[0] + "/mocks_test")
    with pytest.raises(DBAPIError):
        mocks.connect().close()
