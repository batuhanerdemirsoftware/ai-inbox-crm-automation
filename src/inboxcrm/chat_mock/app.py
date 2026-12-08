"""A Slack-compatible mock: the Web API methods the workflows call, and an approval desk UI.

API: `chat.postMessage`, `chat.update`, `views.open`, `auth.test`, `conversations.history`,
with Bearer auth and Slack's convention of HTTP 200 + `{"ok": false, "error": ...}`.

UI: renders the Block Kit cards. A click is sent to the interactions URL exactly like Slack
sends it: a form-encoded `payload`, signed with the signing secret (`X-Slack-Signature`).
"""

from __future__ import annotations

import hmac
import json
import time
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from inboxcrm import __version__
from inboxcrm.chat_mock.mrkdwn import render
from inboxcrm.chat_mock.store import ChatStore
from inboxcrm.config import ChatMockSettings
from inboxcrm.db.engine import make_engine
from inboxcrm.logging import configure_logging, get_logger
from inboxcrm.ops.slack import sign
from inboxcrm.web import install_basics, templates

log = get_logger(__name__)
TEMPLATES = templates(Path(__file__).parent / "templates")
CHANNELS = {
    "C0APPROVALS": ("inbox-approvals", "Reply drafts waiting for a person"),
    "C0OPSALERTS": ("ops-alerts", "Failures, dedupe runs, imports and the daily digest"),
}
# Fictional workspace members. Only the first two are on the approver allow-list in .env.
USERS = {
    "U0ALEXM": ("Alex Morgan", "Sales lead"),
    "U0SAMRV": ("Sam Rivera", "Support lead"),
    "U0JORDN": ("Jordan Lee", "Intern (not an approver)"),
}
BOT = ("Inbox Assistant", "app")


class ActionIn(BaseModel):
    """A button click in the desk UI."""

    channel: str
    ts: str
    action_id: str = Field(max_length=50)
    value: str = Field(max_length=100)
    user_id: str


class SubmitIn(BaseModel):
    """A modal submitted from the desk UI."""

    user_id: str
    value: str = Field(min_length=1, max_length=3000)


def bearer(request: Request, authorization: Annotated[str, Header()] = "") -> bool:
    """Slack-style bot token check (the API answers ok=false instead of HTTP 401)."""
    token: str = request.app.state.token
    return bool(token) and hmac.compare_digest(authorization, f"Bearer {token}")


Authed = Annotated[bool, Depends(bearer)]


async def _body(request: Request) -> dict[str, Any]:
    """Slack accepts JSON and form-encoded bodies; so does the mock."""
    if request.headers.get("content-type", "").startswith("application/json"):
        data = await request.json()
        return data if isinstance(data, dict) else {}
    form = await request.form()
    out: dict[str, Any] = {}
    for key, value in form.items():
        raw = str(value)
        out[key] = json.loads(raw) if key in ("blocks", "view") and raw else raw
    return out


def _fail(error: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error})


def create_app(
    settings: ChatMockSettings | None = None, client: httpx.Client | None = None
) -> FastAPI:
    """Build the mock chat app; tests inject an HTTP client for outgoing interactions."""
    s = settings or ChatMockSettings()
    configure_logging(s.log_level, s.log_format)
    store = ChatStore(make_engine(s.database_url))
    store.create_schema()
    http = client or httpx.Client(timeout=10.0)
    app = FastAPI(
        title="Mock chat (Slack-compatible)",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    install_basics(app)
    app.state.token = s.chat_mock_token.get_secret_value()
    names = {uid: name for uid, (name, _) in USERS.items()}

    @app.get("/health")
    def health() -> dict[str, Any]:
        with store.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "messages": store.counts()}

    @app.post("/api/auth.test")
    def auth_test(ok: Authed) -> JSONResponse:
        if not ok:
            return _fail("invalid_auth")
        return JSONResponse(
            {
                "ok": True,
                "team": "Kestrel Labware (fictional)",
                "user": "inbox-assistant",
                "user_id": "B0INBOX",
            }
        )

    @app.post("/api/chat.postMessage")
    async def post_message(request: Request, ok: Authed) -> JSONResponse:
        if not ok:
            return _fail("invalid_auth")
        body = await _body(request)
        channel = str(body.get("channel", ""))
        if channel not in CHANNELS:
            return _fail("channel_not_found")
        blocks = body.get("blocks") or []
        if not body.get("text") and not blocks:
            return _fail("no_text")
        if not isinstance(blocks, list) or len(blocks) > 50:
            return _fail("invalid_blocks")
        row = store.post(channel, str(body.get("text", ""))[:4000], blocks)
        return JSONResponse(
            {
                "ok": True,
                "channel": channel,
                "ts": row["ts"],
                "message": {"text": row["text"], "blocks": blocks},
            }
        )

    @app.post("/api/chat.update")
    async def update_message(request: Request, ok: Authed) -> JSONResponse:
        if not ok:
            return _fail("invalid_auth")
        body = await _body(request)
        blocks = body.get("blocks") or []
        if not isinstance(blocks, list) or len(blocks) > 50:
            return _fail("invalid_blocks")
        row = store.update(
            str(body.get("channel", "")),
            str(body.get("ts", "")),
            str(body.get("text", ""))[:4000],
            blocks,
        )
        if row is None:
            return _fail("message_not_found")
        return JSONResponse({"ok": True, "channel": row["channel"], "ts": row["ts"]})

    @app.post("/api/views.open")
    async def views_open(request: Request, ok: Authed) -> JSONResponse:
        if not ok:
            return _fail("invalid_auth")
        body = await _body(request)
        view = body.get("view")
        if not isinstance(view, dict) or view.get("type") != "modal":
            return _fail("invalid_arguments")
        opened = store.open_view(str(body.get("trigger_id", "")), view)
        if opened is None:
            return _fail("expired_trigger_id")
        return JSONResponse({"ok": True, "view": opened})

    @app.api_route("/api/conversations.history", methods=["GET", "POST"])
    def history(ok: Authed, channel: str = "C0APPROVALS", limit: int = 100) -> JSONResponse:
        if not ok:
            return _fail("invalid_auth")
        rows = store.history(channel, max(1, min(limit, 200)))
        return JSONResponse(
            {
                "ok": True,
                "messages": [
                    {"ts": r["ts"], "text": r["text"], "blocks": r["blocks"]} for r in rows
                ],
            }
        )

    @app.post("/__admin/reset")
    def reset(ok: Authed) -> JSONResponse:
        if not ok:
            raise HTTPException(status_code=401)
        store.reset()
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------------ desk UI
    def _signed_post(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        body = urlencode({"payload": json.dumps(payload)}).encode()
        ts = str(int(time.time()))
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": ts,
            "X-Slack-Signature": sign(s.slack_signing_secret.get_secret_value(), ts, body),
        }
        try:
            response = http.post(s.interactions_url, content=body, headers=headers)
        except httpx.HTTPError as exc:
            log.warning("interaction.unreachable", error=type(exc).__name__)
            return 502, {"error": "the approval service is unreachable"}
        try:
            data = response.json() if response.content else {}
        except ValueError:
            data = {}
        return response.status_code, data if isinstance(data, dict) else {}

    def _user(user_id: str) -> dict[str, str]:
        if user_id not in USERS:
            raise HTTPException(status_code=400, detail="unknown user")
        return {"id": user_id, "username": user_id.lower(), "name": USERS[user_id][0]}

    @app.get("/")
    def root() -> RedirectResponse:
        return RedirectResponse("/channels/C0APPROVALS", status_code=303)

    @app.get("/channels/{channel}", response_class=HTMLResponse)
    def channel_page(request: Request, channel: str, as_user: str = "U0ALEXM") -> HTMLResponse:
        if channel not in CHANNELS:
            raise HTTPException(status_code=404)
        if as_user not in USERS:
            as_user = "U0ALEXM"
        rows = list(reversed(store.history(channel, 60)))
        return TEMPLATES.TemplateResponse(
            request,
            "desk.html",
            {
                "channel": channel,
                "channels": CHANNELS,
                "counts": store.counts(),
                "messages": rows,
                "users": USERS,
                "as_user": as_user,
                "bot": BOT,
                "md": lambda t: render(t, names),
                "ops_url": s.public_ops_url,
                "crm_url": s.public_crm_url,
            },
        )

    @app.get("/ui/channels/{channel}/messages", response_class=HTMLResponse)
    def channel_fragment(request: Request, channel: str) -> HTMLResponse:
        rows = list(reversed(store.history(channel, 60)))
        return TEMPLATES.TemplateResponse(
            request,
            "_messages.html",
            {"messages": rows, "bot": BOT, "md": lambda t: render(t, names)},
        )

    @app.post("/ui/actions")
    def click(body: ActionIn) -> JSONResponse:
        message = store.get(body.channel, body.ts)
        if message is None:
            raise HTTPException(status_code=404, detail="message not found")
        trigger_id = store.issue_trigger(body.user_id)
        payload = {
            "type": "block_actions",
            "user": _user(body.user_id),
            "team": {"id": "T0KESTREL", "domain": "kestrel-labware"},
            "channel": {"id": body.channel, "name": CHANNELS[body.channel][0]},
            "message": {"ts": body.ts, "text": message["text"]},
            "container": {"type": "message", "message_ts": body.ts, "channel_id": body.channel},
            "trigger_id": trigger_id,
            "actions": [
                {
                    "type": "button",
                    "action_id": body.action_id,
                    "value": body.value,
                    "block_id": f"approval:{body.value}",
                    "action_ts": f"{time.time():.6f}",
                }
            ],
        }
        status, data = _signed_post(payload)
        return JSONResponse(
            {**data, "http_status": status}, status_code=200 if status < 500 else 502
        )

    @app.get("/ui/views")
    def my_views(user_id: str) -> JSONResponse:
        return JSONResponse(
            {"views": [{"id": v["id"], "view": v["view"]} for v in store.open_views(user_id)]}
        )

    @app.post("/ui/views/{view_id}/submit")
    def submit(view_id: str, body: SubmitIn) -> JSONResponse:
        opened = [v for v in store.open_views(body.user_id) if v["id"] == view_id]
        if not opened:
            raise HTTPException(status_code=404, detail="view not open")
        view = opened[0]["view"]
        input_block = next(b for b in view["blocks"] if b.get("type") == "input")
        payload = {
            "type": "view_submission",
            "user": _user(body.user_id),
            "team": {"id": "T0KESTREL", "domain": "kestrel-labware"},
            "view": {
                "id": view_id,
                "callback_id": view.get("callback_id"),
                "private_metadata": view.get("private_metadata", ""),
                "state": {
                    "values": {
                        input_block["block_id"]: {
                            input_block["element"]["action_id"]: {
                                "type": "plain_text_input",
                                "value": body.value,
                            }
                        }
                    }
                },
            },
        }
        status, data = _signed_post(payload)
        if status < 300:
            store.close_view(view_id, "submitted")
        return JSONResponse(
            {**data, "http_status": status}, status_code=200 if status < 500 else 502
        )

    @app.post("/ui/views/{view_id}/cancel")
    def cancel(view_id: str) -> JSONResponse:
        store.close_view(view_id, "closed")
        return JSONResponse({"ok": True})

    return app
