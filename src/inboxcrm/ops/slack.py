"""Slack request signing, interaction parsing and the Block Kit messages the workflows post.

Signature check per https://api.slack.com/authentication/verifying-requests-from-slack:
HMAC-SHA256 over `v0:{timestamp}:{raw body}`, compared in constant time, with requests
older than the allowed skew rejected (and each signature accepted only once, in the store).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qs

from inboxcrm.ops.triage.schema import TriageResult

CATEGORY_LABEL = {
    "lead": "New lead",
    "support": "Support request",
    "invoice": "Supplier invoice",
    "needs_review": "Needs a person",
    "spam": "Spam",
}
OUTCOME_LABEL = {
    "sent": "Reply sent",
    "rejected": "Rejected, nothing sent",
    "expired": "Expired without a decision, nothing sent",
    "failed": "Sending failed, see the ops console",
    "already_sent": "Not re-sent: a send was already attempted, check the mailbox",
}
EDITOR_CALLBACK = "edit_reply"
EDITOR_BLOCK = "reply"
EDITOR_ACTION = "body"


class SignatureError(Exception):
    """The request is not provably from Slack (or is a replay)."""


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """Compute the `X-Slack-Signature` value for this body (mock chat and tests use it)."""
    base = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def verify(
    secret: str, timestamp: str | None, signature: str | None, body: bytes, now: float, skew: int
) -> None:
    """Raise SignatureError unless the signature is valid and the timestamp is fresh."""
    if not secret:
        raise SignatureError("signing secret is not configured")
    if not timestamp or not signature or not timestamp.isdigit():
        raise SignatureError("missing signature headers")
    if abs(now - int(timestamp)) > skew:
        raise SignatureError("stale timestamp")
    if not hmac.compare_digest(sign(secret, timestamp, body), signature):
        raise SignatureError("bad signature")


Action = Literal["approve", "reject", "edit", "submit_edit"]


@dataclass(frozen=True)
class Interaction:
    """A button click or a submitted edit, reduced to what the approval flow needs."""

    action: Action
    approval_id: str
    user_id: str
    user_name: str
    text: str | None = None
    trigger_id: str | None = None


def parse_interaction(body: bytes) -> Interaction:
    """Parse Slack's form-encoded `payload=` body; raise ValueError for anything else."""
    fields = parse_qs(body.decode("utf-8"), strict_parsing=True)
    payload: dict[str, Any] = json.loads(fields["payload"][0])
    user = payload.get("user") or {}
    user_id, user_name = str(user.get("id", "")), str(user.get("name") or user.get("username", ""))
    if not user_id:
        raise ValueError("no user")
    kind = payload.get("type")
    if kind == "block_actions":
        action = payload["actions"][0]
        action_id = action["action_id"]
        if action_id not in ("approve", "reject", "edit"):
            raise ValueError(f"unknown action {action_id!r}")
        return Interaction(
            action=action_id,
            approval_id=str(action["value"]),
            user_id=user_id,
            user_name=user_name,
            trigger_id=payload.get("trigger_id"),
        )
    if kind == "view_submission":
        view = payload["view"]
        if view.get("callback_id") != EDITOR_CALLBACK:
            raise ValueError("unknown view")
        text = view["state"]["values"][EDITOR_BLOCK][EDITOR_ACTION]["value"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError("empty reply")
        return Interaction(
            action="submit_edit",
            approval_id=str(view["private_metadata"]),
            user_id=user_id,
            user_name=user_name,
            text=text.strip(),
        )
    raise ValueError(f"unsupported interaction type {kind!r}")


def _mrkdwn(text: str) -> dict[str, Any]:
    return {"type": "mrkdwn", "text": text}


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _facts(t: TriageResult) -> list[dict[str, Any]]:
    name = " ".join(p for p in (t.contact.firstname, t.contact.lastname) if p) or "unknown"
    facts = [
        _mrkdwn(f"*From*\n{_escape(name)} · {_escape(t.contact.email)}"),
        _mrkdwn(f"*Company*\n{_escape(t.company.name) if t.company else 'free-mail sender'}"),
        _mrkdwn(f"*Category*\n{t.category} · {round(t.confidence * 100)}% ({t.decided_by})"),
    ]
    if t.deal:
        amount = (
            f"{t.deal.amount:,.0f} {t.deal.deal_currency_code}" if t.deal.amount else "no budget"
        )
        facts.append(_mrkdwn(f"*Deal*\n{_escape(t.deal.dealname)} · {amount}"))
    elif t.support:
        order = t.support.order_number or "no order no."
        facts.append(_mrkdwn(f"*Ticket*\n{t.support.priority} priority · {order}"))
    elif t.invoice:
        total = f"{t.invoice.amount:,.2f} {t.invoice.currency}" if t.invoice.amount else "no total"
        due = f" · due {t.invoice.due_date}" if t.invoice.due_date else ""
        facts.append(_mrkdwn(f"*Invoice*\n{t.invoice.invoice_number} · {total}{due}"))
    return facts


def _header(t: TriageResult) -> dict[str, Any]:
    who = t.company.name if t.company else t.contact.email
    return {
        "type": "header",
        "text": {"type": "plain_text", "text": f"{CATEGORY_LABEL[t.category]}: {who}"[:150]},
    }


def _context(t: TriageResult) -> dict[str, Any]:
    model = f"{t.llm.provider}/{t.llm.model}" if t.llm and t.llm.model else "rules only"
    return {
        "type": "context",
        "elements": [
            _mrkdwn(
                f"{model} · {t.masked_entities} personal data items masked before the LLM call"
                f" · `{_escape(t.message_id)}`"
            )
        ],
    }


def _quote(text: str) -> str:
    return "\n".join(f"> {_escape(line)}" if line else ">" for line in text.splitlines())


def approval_message(approval_id: str, t: TriageResult) -> tuple[str, list[dict[str, Any]]]:
    """Fallback text and blocks for the approval card with Approve / Edit / Reject."""
    if t.draft is None:
        raise ValueError("nothing to approve")
    blocks: list[dict[str, Any]] = [
        _header(t),
        {"type": "section", "fields": _facts(t)},
        {"type": "section", "text": _mrkdwn(f"*Summary*\n{_escape(t.summary)}")},
        _context(t),
        {"type": "divider"},
        {
            "type": "section",
            "text": _mrkdwn(f"*Draft reply* · {_escape(t.draft.subject)}\n{_quote(t.draft.body)}"),
        },
    ]
    if t.draft.flags:
        blocks.append(
            {"type": "context", "elements": [_mrkdwn(f"⚠ {_escape(f)}") for f in t.draft.flags]}
        )
    blocks.append(
        {
            "type": "actions",
            "block_id": f"approval:{approval_id}",
            "elements": [
                *(
                    []
                    if t.category == "needs_review"  # nothing to approve: a person writes it
                    else [
                        {
                            "type": "button",
                            "action_id": "approve",
                            "style": "primary",
                            "text": {"type": "plain_text", "text": "Approve & send"},
                            "value": approval_id,
                        }
                    ]
                ),
                {
                    "type": "button",
                    "action_id": "edit",
                    "text": {"type": "plain_text", "text": "Edit"},
                    "value": approval_id,
                },
                {
                    "type": "button",
                    "action_id": "reject",
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Reject"},
                    "value": approval_id,
                    "confirm": {
                        "title": {"type": "plain_text", "text": "Reject this reply?"},
                        "text": _mrkdwn("Nothing will be sent. The CRM gets a note."),
                        "confirm": {"type": "plain_text", "text": "Reject"},
                        "deny": {"type": "plain_text", "text": "Cancel"},
                    },
                },
            ],
        }
    )
    text = f"{CATEGORY_LABEL[t.category]} from {t.contact.email}: approval needed"
    return text, blocks


def outcome_message(
    t: TriageResult, outcome: str, decided_by: str | None, final_body: str | None
) -> tuple[str, list[dict[str, Any]]]:
    """Build the card after the decision: same facts, the text that was sent, no buttons."""
    who = f" by <@{decided_by}>" if decided_by else ""
    blocks: list[dict[str, Any]] = [
        _header(t),
        {"type": "section", "fields": _facts(t)},
        {"type": "section", "text": _mrkdwn(f"*Summary*\n{_escape(t.summary)}")},
        _context(t),
    ]
    if final_body and outcome == "sent":
        blocks.append({"type": "section", "text": _mrkdwn(f"*Sent reply*\n{_quote(final_body)}")})
    blocks.append(
        {
            "type": "context",
            "block_id": f"outcome:{outcome}",
            "elements": [_mrkdwn(f"*{OUTCOME_LABEL[outcome]}*{who}")],
        }
    )
    return f"{OUTCOME_LABEL[outcome]}: {t.contact.email}", blocks


def editor_view(approval_id: str, body: str) -> dict[str, Any]:
    """Build the modal Slack opens for "Edit" (`views.open`), pre-filled with the draft."""
    return {
        "type": "modal",
        "callback_id": EDITOR_CALLBACK,
        "private_metadata": approval_id,
        "title": {"type": "plain_text", "text": "Edit reply"},
        "submit": {"type": "plain_text", "text": "Send edited reply"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": EDITOR_BLOCK,
                "label": {"type": "plain_text", "text": "Reply"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": EDITOR_ACTION,
                    "multiline": True,
                    "initial_value": body[:3000],
                    "max_length": 3000,
                },
            }
        ],
    }
