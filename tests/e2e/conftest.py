"""End-to-end harness: drives the running compose stack (n8n with the imported workflows,
the ops API, the mocks and Mailpit) and asserts on CRM state, chat messages and mail.

Run with `make e2e` (it starts the stack with fault injection enabled and runs these tests
in a container on the internal network). Every test uses its own Message-IDs, so the
suite can run repeatedly against the same stack.
"""

from __future__ import annotations

import json
import os
import smtplib
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from sqlalchemy import create_engine, text

from inboxcrm.fixtures.emails import FixtureEmail, by_key
from inboxcrm.fixtures.send import build
from inboxcrm.ops.slack import sign

RUN = uuid.uuid4().hex[:8]
ENV = os.environ


def wait_for[T](probe: Callable[[], T | None], timeout: float = 60, every: float = 1.0) -> T:
    """Poll `probe` until it returns something truthy."""
    deadline = time.monotonic() + timeout
    last: T | None = None
    while time.monotonic() < deadline:
        last = probe()
        if last:
            return last
        time.sleep(every)
    raise AssertionError(f"timed out after {timeout}s (last value: {last!r})")


class Stack:
    """Clients for every service of the stack, plus helpers the tests share."""

    def __init__(self) -> None:
        self.crm = httpx.Client(
            base_url=ENV["CRM_URL"],
            timeout=20,
            headers={"Authorization": f"Bearer {ENV['CRM_MOCK_TOKEN']}"},
        )
        self.chat = httpx.Client(
            base_url=ENV["CHAT_URL"],
            timeout=20,
            headers={"Authorization": f"Bearer {ENV['CHAT_MOCK_TOKEN']}"},
        )
        self.mail = httpx.Client(
            base_url=ENV["MAILPIT_URL"],
            timeout=20,
            auth=(ENV["MAILPIT_USER"], ENV["MAILPIT_PASSWORD"]),
        )
        self.ops = httpx.Client(
            base_url=ENV["OPS_URL"], timeout=20, headers={"X-Api-Key": ENV["OPS_API_TOKEN"]}
        )
        self.n8n = httpx.Client(
            base_url=ENV["N8N_URL"],
            timeout=60,
            headers={"X-Webhook-Token": ENV["N8N_WEBHOOK_TOKEN"]},
        )
        self.db = create_engine(ENV["E2E_OPS_DB_URL"])

    # ---------------------------------------------------------------- mail
    def send(self, key: str, tag: str = "") -> FixtureEmail:
        """Deliver a fixture with a Message-ID unique to this test run."""
        email = by_key(key)
        unique = FixtureEmail(**{**email.__dict__, "key": f"{email.key}.{RUN}{tag}"})
        with smtplib.SMTP(ENV["SMTP_HOST"], 1025, timeout=10) as smtp:
            smtp.send_message(build(unique))
        return unique

    def replies_to(self, address: str) -> list[dict[str, Any]]:
        """Messages in Mailpit sent to `address` by the automation."""
        found = self.mail.get("/api/v1/search", params={"query": f"to:{address}"}).json()
        return [
            m for m in found["messages"] if m["From"]["Address"] == "sales@kestrel-labware.example"
        ]

    def message_text(self, mailpit_id: str) -> str:
        """Plain-text body of a Mailpit message."""
        return str(self.mail.get(f"/api/v1/message/{mailpit_id}").json()["Text"])

    # ---------------------------------------------------------------- chat
    def history(self, channel: str = "C0APPROVALS") -> list[dict[str, Any]]:
        """All messages in a mock channel, newest first."""
        data = self.chat.post(
            "/api/conversations.history", params={"channel": channel, "limit": 200}
        ).json()
        assert data["ok"], data
        return list(data["messages"])

    def card(self, message_id: str) -> dict[str, Any] | None:
        """The approval card that mentions this Message-ID."""
        for msg in self.history():
            if message_id in json.dumps(msg["blocks"]):
                return msg
        return None

    @staticmethod
    def approval_id(card: dict[str, Any]) -> str:
        """The approval id on the card's buttons."""
        actions = next(b for b in card["blocks"] if b["type"] == "actions")
        return str(actions["elements"][0]["value"])

    @staticmethod
    def outcome(card: dict[str, Any]) -> str | None:
        """'sent', 'rejected', ... once the card was updated; None while pending."""
        for block in card["blocks"]:
            if block.get("block_id", "").startswith("outcome:"):
                return str(block["block_id"].split(":", 1)[1])
        return None

    def click(self, card: dict[str, Any], action: str, user: str = "U0ALEXM") -> dict[str, Any]:
        """Click a card button in the desk UI (signed and posted like Slack does)."""
        response = self.chat.post(
            "/ui/actions",
            json={
                "channel": "C0APPROVALS",
                "ts": card["ts"],
                "action_id": action,
                "value": self.approval_id(card),
                "user_id": user,
            },
        )
        return dict(response.json())

    def signed_post(
        self, payload: dict[str, Any], secret: str | None = None, ts: int | None = None
    ) -> httpx.Response:
        """POST an interaction straight to the ops API, signed with `secret`."""
        body = urlencode({"payload": json.dumps(payload)}).encode()
        stamp = str(ts or int(time.time()))
        sig = sign(secret or ENV["SLACK_SIGNING_SECRET"], stamp, body)
        return self.ops.post(
            "/slack/interactions",
            content=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Slack-Request-Timestamp": stamp,
                "X-Slack-Signature": sig,
            },
        )

    # ---------------------------------------------------------------- crm
    def search(self, object_type: str, prop: str, value: str) -> list[dict[str, Any]]:
        """CRM search by one property."""
        body = {
            "filterGroups": [
                {"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}
            ],
            "limit": 100,
        }
        return list(
            self.crm.post(f"/crm/v3/objects/{object_type}/search", json=body).json()["results"]
        )

    def notes_of(self, contact_id: str) -> list[str]:
        """Bodies of the notes associated with a contact."""
        ids = self.crm.get(f"/crm/v4/objects/contacts/{contact_id}/associations/notes").json()
        return [
            self.crm.get(f"/crm/v3/objects/notes/{r['toObjectId']}").json()["properties"][
                "hs_note_body"
            ]
            for r in ids["results"]
        ]

    def faults(self, count: int) -> None:
        """Make the next `count` CRM API calls fail with HTTP 503."""
        response = self.crm.post("/__admin/faults", json={"count": count, "status": 503})
        assert response.status_code == 200, response.text

    # ---------------------------------------------------------------- ops db (read-only use)
    def row(self, sql: str, **params: Any) -> dict[str, Any] | None:
        """One row from the ops database."""
        with self.db.connect() as conn:
            found = conn.execute(text(sql), params).mappings().first()
        return dict(found) if found else None

    def status(self, message_id: str) -> str | None:
        """Processing status of an e-mail."""
        found = self.row("SELECT status FROM ops.messages WHERE message_id = :m", m=message_id)
        return str(found["status"]) if found else None


@pytest.fixture(scope="session")
def stack() -> Iterator[Stack]:
    """The running stack; waits until n8n and the ops API are ready."""
    if not ENV.get("E2E"):
        pytest.skip("end-to-end tests run only with `make e2e`")
    s = Stack()
    wait_for(lambda: s.n8n.get("/healthz/readiness").status_code == 200, timeout=180)
    wait_for(lambda: s.ops.get("/health").status_code == 200, timeout=60)
    s.faults(0)
    yield s
    s.faults(0)


@pytest.fixture
def approved_lead(stack: Stack) -> tuple[FixtureEmail, dict[str, Any]]:
    """A lead e-mail whose card has appeared (not yet decided)."""
    email = stack.send("lead-halden-centrifuges")
    card = wait_for(lambda: stack.card(email.message_id), timeout=90)
    return email, card
