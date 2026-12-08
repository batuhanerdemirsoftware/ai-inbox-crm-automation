from __future__ import annotations

import json
from urllib.parse import urlencode

import pytest

from inboxcrm.ops.slack import (
    SignatureError,
    approval_message,
    editor_view,
    outcome_message,
    parse_interaction,
    sign,
    verify,
)
from inboxcrm.ops.triage.llm.mock import MockProvider
from inboxcrm.ops.triage.pipeline import TriageOptions, triage
from tests.helpers import email

OPTS = TriageOptions(0.6, "https://kestrel-labware.example", 0)
NOW = 1_800_000_000


def body(payload: dict[str, object]) -> bytes:
    return urlencode({"payload": json.dumps(payload)}).encode()


def test_known_signature_vector() -> None:
    # Example from Slack's "Verifying requests" documentation.
    secret = "8f742231b10e8888abcd99yyyzzz85a5"
    raw = (
        b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow&"
        b"channel_id=G8PSS9T3V&channel_name=foobar&user_id=U2CERLKJA&user_name=roadrunner&"
        b"command=%2Fwebhook-collect&text=&response_url=https%3A%2F%2Fhooks.slack.com%2F"
        b"commands%2FT1DC2JH3J%2F397700885554%2F96rGlfmibIGlgcZRskXaIFfN&"
        b"trigger_id=398738663015.47445629121.803a0bc887a14d10d2c447fce8b6703c"
    )
    assert sign(secret, "1531420618", raw) == (
        "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503"
    )


def test_verify_accepts_fresh_valid_and_rejects_the_rest() -> None:
    raw = b"payload=x"
    good = sign("s", str(NOW), raw)
    verify("s", str(NOW), good, raw, NOW + 10, 300)
    cases = [
        ("", str(NOW), good, raw),  # no secret configured
        ("s", None, good, raw),  # missing header
        ("s", "abc", good, raw),  # malformed timestamp
        ("s", str(NOW - 301), sign("s", str(NOW - 301), raw), raw),  # stale
        ("s", str(NOW), good, b"payload=y"),  # body changed
        ("t", str(NOW), good, raw),  # other secret
    ]
    for secret, ts, sig, data in cases:
        with pytest.raises(SignatureError):
            verify(secret, ts, sig, data, NOW, 300)


def test_parse_button_click_and_view_submission() -> None:
    click = parse_interaction(
        body(
            {
                "type": "block_actions",
                "trigger_id": "tr",
                "user": {"id": "U1", "name": "Alex"},
                "actions": [{"action_id": "approve", "value": "apr_1"}],
            }
        )
    )
    assert (click.action, click.approval_id, click.user_name, click.trigger_id) == (
        "approve",
        "apr_1",
        "Alex",
        "tr",
    )
    view = {
        "callback_id": "edit_reply",
        "private_metadata": "apr_1",
        "state": {"values": {"reply": {"body": {"value": "  New text  "}}}},
    }
    sub = parse_interaction(body({"type": "view_submission", "user": {"id": "U1"}, "view": view}))
    assert sub.action == "submit_edit" and sub.text == "New text"


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "block_actions", "user": {}, "actions": [{"action_id": "approve", "value": "a"}]},
        {
            "type": "block_actions",
            "user": {"id": "U"},
            "actions": [{"action_id": "delete", "value": "a"}],
        },
        {"type": "view_submission", "user": {"id": "U"}, "view": {"callback_id": "other"}},
        {
            "type": "view_submission",
            "user": {"id": "U"},
            "view": {
                "callback_id": "edit_reply",
                "private_metadata": "a",
                "state": {"values": {"reply": {"body": {"value": "   "}}}},
            },
        },
        {"type": "shortcut", "user": {"id": "U"}},
    ],
)
def test_parse_rejects_unexpected_payloads(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        parse_interaction(body(payload))


def test_cards_escape_content_and_carry_the_message_id() -> None:
    hostile = email(
        text="We need <@U0ALEXM> <https://evil.example|click> & 2 freezers, quote please.",
        from_name="Eve <script>",
    )
    t = triage(hostile, MockProvider(), OPTS)
    _, blocks = approval_message("apr_1", t)
    dumped = json.dumps(blocks)
    assert "<script>" not in dumped and "<https://evil" not in dumped
    assert t.message_id in dumped
    assert [e["action_id"] for e in blocks[-1]["elements"]] == ["approve", "edit", "reject"]
    _, done = outcome_message(t, "sent", "U0ALEXM", "Final text")
    assert any(b.get("block_id") == "outcome:sent" for b in done)
    assert "Final text" in json.dumps(done) and t.message_id in json.dumps(done)
    assert "actions" not in [b["type"] for b in done]


def test_spam_has_nothing_to_approve_and_editor_is_prefilled() -> None:
    t = triage(email("spam-seo"), MockProvider(), OPTS)
    with pytest.raises(ValueError):
        approval_message("apr", t)
    view = editor_view("apr_9", "x" * 5000)
    assert view["private_metadata"] == "apr_9"
    assert len(view["blocks"][0]["element"]["initial_value"]) == 3000


def test_needs_review_card_cannot_be_approved_as_is() -> None:
    t = triage(email(), MockProvider(), OPTS).model_copy(update={"category": "needs_review"})
    _, blocks = approval_message("apr_2", t)
    assert [e["action_id"] for e in blocks[-1]["elements"]] == ["edit", "reject"]
