"""The HubSpot- and Slack-compatible mocks speak the subset of the APIs the workflows use."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from inboxcrm.chat_mock.app import create_app as chat_app
from inboxcrm.config import ChatMockSettings, CrmMockSettings
from inboxcrm.crm_mock.app import create_app as crm_app
from inboxcrm.ops.slack import verify
from tests.integration.conftest import URLS


@pytest.fixture
def crm() -> Iterator[TestClient]:
    app = crm_app(
        CrmMockSettings(
            database_url=URLS["crm"] or "",
            crm_mock_token=SecretStr("c"),
            enable_fault_injection=True,
            log_format="console",
        )
    )
    with TestClient(app, headers={"Authorization": "Bearer c"}) as tc:
        tc.post("/__admin/reset")
        tc.post("/__admin/faults", json={"count": 0})
        yield tc


def test_crm_requires_bearer(crm: TestClient) -> None:
    assert (
        crm.get("/crm/v3/objects/contacts", headers={"Authorization": "Bearer x"}).status_code
        == 401
    )
    assert crm.get("/health").json()["status"] == "ok"


def test_crm_upsert_is_idempotent_and_create_conflicts(crm: TestClient) -> None:
    body = {
        "inputs": [
            {
                "idProperty": "email",
                "id": "a@x.example",
                "properties": {"email": "a@x.example", "firstname": "A"},
            }
        ]
    }
    first = crm.post("/crm/v3/objects/contacts/batch/upsert", json=body).json()["results"][0]
    again = crm.post("/crm/v3/objects/contacts/batch/upsert", json=body).json()["results"][0]
    assert first["id"] == again["id"] and first["new"] is True and again["new"] is False
    dup = crm.post("/crm/v3/objects/contacts", json={"properties": {"email": "A@x.example"}})
    assert dup.status_code == 409
    assert crm.get("/__admin/state").json()["counts"]["contacts"] == 1


def test_crm_search_paging_patch_delete(crm: TestClient) -> None:
    for i in range(5):
        crm.post(
            "/crm/v3/objects/contacts",
            json={
                "properties": {"email": f"u{i}@x.example", "lastname": "Same" if i < 3 else "Other"}
            },
        )
    res = crm.post(
        "/crm/v3/objects/contacts/search",
        json={
            "filterGroups": [
                {"filters": [{"propertyName": "lastname", "operator": "EQ", "value": "Same"}]}
            ],
            "limit": 2,
        },
    ).json()
    assert res["total"] == 3 and len(res["results"]) == 2 and res["paging"]["next"]["after"]
    page = crm.get("/crm/v3/objects/contacts", params={"limit": 3}).json()
    assert len(page["results"]) == 3
    rest = crm.get(
        "/crm/v3/objects/contacts", params={"limit": 3, "after": page["paging"]["next"]["after"]}
    )
    assert len(rest.json()["results"]) == 2 and "paging" not in rest.json()
    cid = page["results"][0]["id"]
    crm.patch(f"/crm/v3/objects/contacts/{cid}", json={"properties": {"phone": "+1 555"}})
    assert (
        crm.get(f"/crm/v3/objects/contacts/{cid}", params={"properties": "phone"}).json()[
            "properties"
        ]["phone"]
        == "+1 555"
    )
    assert crm.delete(f"/crm/v3/objects/contacts/{cid}").status_code == 204
    assert crm.get(f"/crm/v3/objects/contacts/{cid}").status_code == 404
    assert crm.get("/crm/v3/objects/widgets").status_code == 404


def test_crm_associations_and_merge(crm: TestClient) -> None:
    a = crm.post(
        "/crm/v3/objects/contacts",
        json={"properties": {"email": "m@h.example", "firstname": "Mara"}},
    ).json()["id"]
    b = crm.post(
        "/crm/v3/objects/contacts",
        json={"properties": {"email": "m+x@h.example", "phone": "+49 30 1"}},
    ).json()["id"]
    co = crm.post(
        "/crm/v3/objects/companies", json={"properties": {"name": "H", "domain": "h.example"}}
    )
    deal = crm.post(
        "/crm/v3/objects/deals",
        json={
            "properties": {"dealname": "D"},
            "associations": [
                {
                    "to": {"id": b},
                    "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 3}],
                }
            ],
        },
    ).json()
    co_id = co.json()["id"]
    assert (
        crm.put(f"/crm/v4/objects/contacts/{b}/associations/default/companies/{co_id}").status_code
        == 200
    )
    merged = crm.post(
        "/crm/v3/objects/contacts/merge", json={"primaryObjectId": a, "objectIdToMerge": b}
    ).json()
    assert merged["id"] == a and merged["properties"]["phone"] == "+49 30 1"
    assert "m+x@h.example" in merged["properties"]["hs_additional_emails"]
    deals = crm.get(f"/crm/v4/objects/contacts/{a}/associations/deals").json()["results"]
    assert [d["toObjectId"] for d in deals] == [int(deal["id"])]
    assert crm.get(f"/crm/v3/objects/contacts/{b}").status_code == 404
    html = crm.get("/").text + crm.get("/contacts").text + crm.get(f"/contacts/{a}").text
    assert "Mara" in html


def test_crm_fault_injection(crm: TestClient) -> None:
    crm.post("/__admin/faults", json={"count": 2, "status": 503})
    codes = [crm.get("/crm/v3/objects/contacts").status_code for _ in range(3)]
    assert codes == [503, 503, 200]


def test_crm_rejects_bad_input(crm: TestClient) -> None:
    assert (
        crm.post(
            "/crm/v3/objects/contacts/search",
            json={
                "filterGroups": [
                    {"filters": [{"propertyName": "x", "operator": "LIKE", "value": "1"}]}
                ]
            },
        ).status_code
        == 400
    )
    assert crm.get("/crm/v3/objects/contacts/abc").status_code in (400, 404)


class Recorder:
    def __init__(self, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status, self.body = status, body or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
def chat(recorder: Recorder) -> Iterator[TestClient]:
    settings = ChatMockSettings(
        database_url=URLS["chat"] or "",
        chat_mock_token=SecretStr("t"),
        slack_signing_secret=SecretStr("sig"),
        log_format="console",
    )
    app = chat_app(settings, httpx.Client(transport=httpx.MockTransport(recorder)))
    with TestClient(app) as tc:
        tc.post("/__admin/reset", headers={"Authorization": "Bearer t"})
        yield tc


AUTH = {"Authorization": "Bearer t"}


def card() -> list[dict[str, Any]]:
    return [
        {"type": "header", "text": {"type": "plain_text", "text": "New lead: X"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Hi* <script>"}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": "approve",
                    "text": {"type": "plain_text", "text": "Go"},
                    "value": "apr_1",
                }
            ],
        },
    ]


def test_chat_api_follows_slack_conventions(chat: TestClient) -> None:
    assert chat.post("/api/auth.test").json() == {"ok": False, "error": "invalid_auth"}
    assert chat.post("/api/auth.test", headers=AUTH).json()["ok"]
    bad = chat.post("/api/chat.postMessage", headers=AUTH, json={"channel": "C0NOPE", "text": "x"})
    assert bad.status_code == 200 and bad.json()["error"] == "channel_not_found"
    assert (
        chat.post("/api/chat.postMessage", headers=AUTH, json={"channel": "C0APPROVALS"}).json()[
            "error"
        ]
        == "no_text"
    )
    posted = chat.post(
        "/api/chat.postMessage",
        headers=AUTH,
        json={"channel": "C0APPROVALS", "text": "t", "blocks": card()},
    ).json()
    assert posted["ok"] and posted["ts"]
    form = chat.post(
        "/api/chat.update",
        headers=AUTH,
        data={
            "channel": "C0APPROVALS",
            "ts": posted["ts"],
            "text": "done",
            "blocks": json.dumps(card()[:2]),
        },
    ).json()
    assert form["ok"]
    assert (
        chat.post(
            "/api/chat.update",
            headers=AUTH,
            json={"channel": "C0APPROVALS", "ts": "1.1", "text": "x"},
        ).json()["error"]
        == "message_not_found"
    )
    hist = chat.get("/api/conversations.history", headers=AUTH).json()["messages"]
    assert hist[0]["text"] == "done" and len(hist[0]["blocks"]) == 2
    page = chat.get("/channels/C0APPROVALS").text
    assert "<strong>Hi</strong>" in page and "<script>" not in page
    assert chat.get("/channels/C0NOPE").status_code == 404
    assert "<strong>Hi</strong>" in chat.get("/ui/channels/C0APPROVALS/messages").text


def test_desk_clicks_are_signed_like_slack(chat: TestClient, recorder: Recorder) -> None:
    posted = chat.post(
        "/api/chat.postMessage",
        headers=AUTH,
        json={"channel": "C0APPROVALS", "text": "t", "blocks": card()},
    ).json()
    res = chat.post(
        "/ui/actions",
        json={
            "channel": "C0APPROVALS",
            "ts": posted["ts"],
            "action_id": "approve",
            "value": "apr_1",
            "user_id": "U0ALEXM",
        },
    )
    assert res.json() == {"http_status": 200}
    sent = recorder.requests[-1]
    verify(
        "sig",
        sent.headers["X-Slack-Request-Timestamp"],
        sent.headers["X-Slack-Signature"],
        sent.content,
        float(sent.headers["X-Slack-Request-Timestamp"]),
        300,
    )
    data = json.loads(parse_qs(sent.content.decode())["payload"][0])
    assert data["user"]["name"] == "Alex Morgan" and data["actions"][0]["value"] == "apr_1"
    assert (
        chat.post(
            "/ui/actions",
            json={
                "channel": "C0APPROVALS",
                "ts": "9.9",
                "action_id": "approve",
                "value": "a",
                "user_id": "U0ALEXM",
            },
        ).status_code
        == 404
    )
    assert (
        chat.post(
            "/ui/actions",
            json={
                "channel": "C0APPROVALS",
                "ts": posted["ts"],
                "action_id": "approve",
                "value": "a",
                "user_id": "U0EVIL",
            },
        ).status_code
        == 400
    )


def test_modal_open_submit_cancel(chat: TestClient, recorder: Recorder) -> None:
    posted = chat.post(
        "/api/chat.postMessage",
        headers=AUTH,
        json={"channel": "C0APPROVALS", "text": "t", "blocks": card()},
    ).json()
    chat.post(
        "/ui/actions",
        json={
            "channel": "C0APPROVALS",
            "ts": posted["ts"],
            "action_id": "edit",
            "value": "apr_1",
            "user_id": "U0SAMRV",
        },
    )
    trigger = json.loads(parse_qs(recorder.requests[-1].content.decode())["payload"][0])[
        "trigger_id"
    ]
    view = {
        "type": "modal",
        "callback_id": "edit_reply",
        "private_metadata": "apr_1",
        "blocks": [
            {
                "type": "input",
                "block_id": "reply",
                "element": {
                    "type": "plain_text_input",
                    "action_id": "body",
                    "initial_value": "Draft",
                },
            }
        ],
    }
    assert (
        chat.post(
            "/api/views.open", headers=AUTH, json={"trigger_id": "bogus", "view": view}
        ).json()["error"]
        == "expired_trigger_id"
    )
    assert (
        chat.post("/api/views.open", headers=AUTH, json={"trigger_id": trigger, "view": {}}).json()[
            "error"
        ]
        == "invalid_arguments"
    )
    assert chat.post(
        "/api/views.open", headers=AUTH, json={"trigger_id": trigger, "view": view}
    ).json()["ok"]
    views = chat.get("/ui/views", params={"user_id": "U0SAMRV"}).json()["views"]
    assert len(views) == 1
    out = chat.post(
        f"/ui/views/{views[0]['id']}/submit", json={"user_id": "U0SAMRV", "value": "Edited"}
    ).json()
    assert out["http_status"] == 200
    data = json.loads(parse_qs(recorder.requests[-1].content.decode())["payload"][0])
    assert data["view"]["state"]["values"]["reply"]["body"]["value"] == "Edited"
    assert chat.get("/ui/views", params={"user_id": "U0SAMRV"}).json()["views"] == []
    assert (
        chat.post("/ui/views/nope/submit", json={"user_id": "U0SAMRV", "value": "x"}).status_code
        == 404
    )
    assert chat.post("/ui/views/nope/cancel").json() == {"ok": True}


def test_desk_reports_an_unreachable_ops_api(recorder: Recorder) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    settings = ChatMockSettings(
        database_url=URLS["chat"] or "",
        chat_mock_token=SecretStr("t"),
        slack_signing_secret=SecretStr("sig"),
        log_format="console",
    )
    with TestClient(chat_app(settings, httpx.Client(transport=httpx.MockTransport(down)))) as tc:
        posted = tc.post(
            "/api/chat.postMessage", headers=AUTH, json={"channel": "C0APPROVALS", "text": "t"}
        ).json()
        res = tc.post(
            "/ui/actions",
            json={
                "channel": "C0APPROVALS",
                "ts": posted["ts"],
                "action_id": "approve",
                "value": "a",
                "user_id": "U0ALEXM",
            },
        )
        assert res.status_code == 502
