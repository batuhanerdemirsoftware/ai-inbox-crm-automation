"""The ops API as the workflows use it, against a real PostgreSQL."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlencode

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from inboxcrm.ops.slack import sign
from tests.helpers import email
from tests.integration.conftest import SECRET, FakeN8n

RESUME = "http://n8n:5678/webhook-waiting/42?signature=abc"


def payload(key: str = "lead-halden-centrifuges", **kw: Any) -> dict[str, Any]:
    return json.loads(email(key, **kw).model_dump_json())


def click(
    ops: TestClient,
    approval: str,
    action: str = "approve",
    user: str = "U0ALEXM",
    secret: str = SECRET,
    ts: int | None = None,
    view_text: str | None = None,
) -> Any:
    if view_text is None:
        data: dict[str, Any] = {
            "type": "block_actions",
            "trigger_id": "trig",
            "user": {"id": user, "name": "Alex Morgan"},
            "actions": [{"action_id": action, "value": approval}],
        }
    else:
        data = {
            "type": "view_submission",
            "user": {"id": user, "name": "Sam"},
            "view": {
                "callback_id": "edit_reply",
                "private_metadata": approval,
                "state": {"values": {"reply": {"body": {"value": view_text}}}},
            },
        }
    body = urlencode({"payload": json.dumps(data)}).encode()
    stamp = str(ts or int(time.time()))
    return ops.post(
        "/slack/interactions",
        content=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": stamp,
            "X-Slack-Signature": sign(secret, stamp, body),
        },
    )


def until_card(ops: TestClient, key: str = "lead-halden-centrifuges") -> dict[str, Any]:
    """Claim, triage, sync and register an approval like the main workflow does."""
    e = payload(key)
    assert ops.post("/v1/messages/claim", json={"email": e, "execution_id": "1"}).json()["claimed"]
    t = ops.post("/v1/triage", json={"email": e}).json()
    assert ops.post(
        "/v1/messages/update",
        json={"message_id": e["message_id"], "status": "crm_synced", "crm_contact_id": "100001"},
    ).json()["ok"]
    card = ops.post(
        "/v1/approvals", json={"message_id": e["message_id"], "resume_url": RESUME}
    ).json()
    assert ops.post(
        "/v1/approvals/posted",
        json={"approval_id": card["approval_id"], "channel": "C0APPROVALS", "ts": "1.000001"},
    ).json()["ok"]
    return {"email": e, "triage": t, **card}


def test_token_is_required(ops: TestClient) -> None:
    assert ops.get("/v1/config", headers={"X-Api-Key": "wrong"}).status_code == 401
    cfg = ops.get("/v1/config").json()
    assert cfg["approval_channel"] == "C0APPROVALS" and "token" not in json.dumps(cfg).lower()
    assert ops.get("/health").json()["status"] == "ok"


def test_claim_is_idempotent(ops: TestClient) -> None:
    e = payload()
    first = ops.post("/v1/messages/claim", json={"email": e, "execution_id": "1"}).json()
    again = ops.post("/v1/messages/claim", json={"email": e, "execution_id": "2"}).json()
    assert first["claimed"] and not again["claimed"]
    assert first["config"]["crm_base_url"]


def test_rejects_unknown_fields_and_bad_email(ops: TestClient) -> None:
    e = payload()
    assert ops.post("/v1/triage", json={"email": {**e, "bcc": "x"}}).status_code == 422
    assert ops.post("/v1/triage", json={"email": {**e, "from_email": "nope"}}).status_code == 422


def test_triage_records_llm_call_without_text(ops: TestClient, owner_engine: Engine) -> None:
    e = payload("support-calibration-pii")
    ops.post("/v1/messages/claim", json={"email": e})
    t = ops.post("/v1/triage", json={"email": e}).json()
    assert t["category"] == "support"
    with owner_engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM ops.llm_calls")).mappings().one()
    assert row["masked_entities"] >= 3 and len(row["prompt_sha256"]) == 64
    assert "Calibration" not in json.dumps({k: str(v) for k, v in row.items()})


def test_full_approval_flow(ops: TestClient, n8n: FakeN8n) -> None:
    card = until_card(ops)
    assert card["channel"] == "C0APPROVALS" and card["blocks"][-1]["type"] == "actions"
    res = click(ops, card["approval_id"])
    assert res.status_code == 200
    path, sent = n8n.calls[-1]
    assert path == "/webhook-waiting/42"
    assert sent["decision"] == "approved" and sent["decided_by_name"] == "Alex Morgan"
    assert str(sent["final_body"]).startswith("Hello Mara,")
    lock = ops.post("/v1/messages/send-lock", json={"message_id": card["email"]["message_id"]})
    assert lock.json()["acquired"] is True
    again = ops.post("/v1/messages/send-lock", json={"message_id": card["email"]["message_id"]})
    assert again.json()["acquired"] is False
    out = ops.post(
        "/v1/approvals/outcome", json={"approval_id": card["approval_id"], "outcome": "sent"}
    ).json()
    assert out["ts"] == "1.000001" and "Reply sent" in out["text"]
    assert click(ops, card["approval_id"], "reject").status_code == 409


def test_edit_opens_editor_then_submission_resumes(ops: TestClient, n8n: FakeN8n) -> None:
    card = until_card(ops, "support-damaged-glassware")
    res = click(ops, card["approval_id"], "edit", user="U0SAMRV")
    assert res.status_code == 200
    path, sent = n8n.calls[-1]
    assert path == "/webhook/open-reply-editor" and sent["trigger_id"] == "trig"
    done = click(ops, card["approval_id"], user="U0SAMRV", view_text="New reply")
    assert done.json() == {"response_action": "clear"}
    assert n8n.calls[-1][1]["final_body"] == "New reply"


def test_security_checks_on_interactions(ops: TestClient, owner_engine: Engine) -> None:
    card = until_card(ops)
    assert click(ops, card["approval_id"], secret="wrong").status_code == 401
    assert click(ops, card["approval_id"], ts=int(time.time()) - 3600).status_code == 401
    assert click(ops, card["approval_id"], user="U0JORDN").status_code == 403
    assert click(ops, "apr_unknown").status_code == 404
    bad = ops.post(
        "/slack/interactions",
        content=b"payload=%7B%7D",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": str(int(time.time())),
            "X-Slack-Signature": sign(SECRET, str(int(time.time())), b"payload=%7B%7D"),
        },
    )
    assert bad.status_code == 400
    stamp = int(time.time())
    assert click(ops, card["approval_id"], "reject", ts=stamp).status_code == 200
    assert click(ops, card["approval_id"], "reject", ts=stamp).status_code == 401  # replay
    with owner_engine.connect() as conn:
        events = {r[0] for r in conn.execute(text("SELECT event FROM ops.audit_log"))}
    assert {
        "slack.rejected_request",
        "approval.denied",
        "slack.replay",
        "approval.decided",
    } <= events


def test_unreachable_n8n_reopens_the_approval(ops: TestClient, n8n: FakeN8n) -> None:
    card = until_card(ops)
    n8n.fail = True
    stamp = int(time.time())
    assert click(ops, card["approval_id"], ts=stamp).status_code == 503
    assert click(ops, card["approval_id"], "edit", ts=stamp).status_code == 503
    n8n.fail = False
    assert click(ops, card["approval_id"], ts=stamp - 1).status_code == 200


def test_resume_url_must_point_at_n8n(ops: TestClient) -> None:
    e = payload()
    ops.post("/v1/messages/claim", json={"email": e})
    ops.post("/v1/triage", json={"email": e})
    res = ops.post(
        "/v1/approvals",
        json={"message_id": e["message_id"], "resume_url": "http://evil.example/webhook-waiting/1"},
    )
    assert res.status_code == 422


def test_spam_has_no_approval(ops: TestClient) -> None:
    e = payload("spam-prize")
    ops.post("/v1/messages/claim", json={"email": e})
    assert ops.post("/v1/triage", json={"email": e}).json()["draft"] is None
    res = ops.post("/v1/approvals", json={"message_id": e["message_id"], "resume_url": RESUME})
    assert res.status_code == 422


def test_new_approval_supersedes_and_expiry(ops: TestClient) -> None:
    first = until_card(ops)
    second = ops.post(
        "/v1/approvals", json={"message_id": first["email"]["message_id"], "resume_url": RESUME}
    ).json()
    assert click(ops, first["approval_id"]).status_code == 409
    out = ops.post(
        "/v1/approvals/outcome", json={"approval_id": second["approval_id"], "outcome": "expired"}
    ).json()
    assert "Expired" in out["text"]


def test_dead_letters_backoff_redrive_and_give_up(ops: TestClient, owner_engine: Engine) -> None:
    e = payload()
    ops.post("/v1/messages/claim", json={"email": e, "execution_id": "77"})
    fail = {
        "workflow": "Inbox · Process e-mail",
        "node": "Create deal",
        "error": "503",
        "execution_id": "77",
    }
    first = ops.post("/v1/dead-letters", json=fail).json()
    assert first["status"] == "pending" and "Retry 1" in json.dumps(first["blocks"])
    assert ops.get("/v1/dead-letters/due").json()["items"] == []  # backoff not elapsed
    last: dict[str, Any] = first
    for n in (78, 79, 80):
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE ops.dead_letters SET next_attempt_at = now() - "
                    "interval '1 second' WHERE status = 'pending'"
                )
            )
        due = ops.get("/v1/dead-letters/due").json()["items"]
        assert [d["email"]["message_id"] for d in due] == [e["message_id"]]
        again = ops.post(
            "/v1/messages/claim", json={"email": due[0]["email"], "execution_id": str(n)}
        ).json()
        assert again["claimed"] and again["redrive"]
        last = ops.post("/v1/dead-letters", json={**fail, "execution_id": str(n)}).json()
    assert last["status"] == "abandoned" and "Not retried" in json.dumps(last["blocks"])
    other = ops.post(
        "/v1/dead-letters", json={**fail, "workflow": "Ops · Daily digest", "execution_id": None}
    ).json()
    assert other["status"] == "manual"


def test_failure_after_send_lock_is_never_redriven(ops: TestClient) -> None:
    card = until_card(ops)
    mid = card["email"]["message_id"]
    assert ops.post("/v1/messages/send-lock", json={"message_id": mid}).json()["acquired"]
    out = ops.post(
        "/v1/dead-letters",
        json={
            "workflow": "Inbox · Process e-mail",
            "node": "Send reply (SMTP)",
            "error": "timeout",
            "execution_id": "1",
        },
    ).json()
    assert out["status"] == "abandoned"


def test_sent_outcome_resolves_the_dead_letter(ops: TestClient, owner_engine: Engine) -> None:
    card = until_card(ops)
    ops.post(
        "/v1/dead-letters", json={"workflow": "w", "node": "n", "error": "x", "execution_id": "1"}
    )
    ops.post(
        "/v1/approvals/outcome", json={"approval_id": card["approval_id"], "outcome": "rejected"}
    )
    with owner_engine.connect() as conn:
        status = conn.execute(text("SELECT status FROM ops.dead_letters")).scalar_one()
        msg = conn.execute(text("SELECT status FROM ops.messages")).scalar_one()
    assert (status, msg) == ("resolved", "rejected")


def test_digest(ops: TestClient) -> None:
    until_card(ops)
    from datetime import date

    out = ops.get("/v1/digest", params={"day": date.today().isoformat()}).json()
    assert out["digest"]["received"] == 1 and out["digest"]["pending_approvals"] == 1


def test_dedupe_plan_apply_and_undo_plan(ops: TestClient) -> None:
    from inboxcrm.fixtures.emails import CRM_SEED_CONTACTS

    contacts = [
        {
            "id": str(100 + i),
            "properties": dict(p),
            "associations": {"companies": {"results": [{"id": "900"}]}},
        }
        for i, p in enumerate(CRM_SEED_CONTACTS)
    ]
    dry = ops.post("/v1/dedupe/plan", json={"mode": "dry_run", "contacts": contacts}).json()
    assert len(dry["groups"]) == 3 and dry["merges"] == []
    run = ops.post("/v1/dedupe/plan", json={"mode": "apply", "contacts": contacts}).json()
    assert len(run["merges"]) == 2
    for m in run["merges"]:
        assert ops.post("/v1/dedupe/merged", json=m).json()["ok"]
    assert ops.post(
        "/v1/dedupe/finish", json={"run_id": run["run_id"], "status": "applied"}
    ).json()["ok"]
    undo = ops.get("/v1/dedupe/undo-plan", params={"run_id": run["run_id"]}).json()["items"]
    assert len(undo) == 2
    mara = next(u for u in undo if u["primary_id"] == "100")
    assert mara["merged_properties"]["email"] == "Mara.Lindqvist+events@halden-bio.example"
    assert mara["company_ids"] == ["900"]
    assert mara["primary_properties"]["jobtitle"] == ""  # cleared: was empty before
    for u in undo:
        assert ops.post(
            "/v1/dedupe/undone", json={"undo_id": u["undo_id"], "restored_id": "555"}
        ).json()["ok"]
    assert ops.get("/v1/dedupe/undo-plan", params={"run_id": run["run_id"]}).json()["items"] == []
    none = ops.post("/v1/dedupe/plan", json={"mode": "apply", "contacts": contacts[6:]}).json()
    assert none["merges"] == []


def test_import_validate_and_finish(ops: TestClient) -> None:
    rows = [{"Email": "a@lab.example"}, {"Email": "bad"}]
    out = ops.post("/v1/imports/validate", json={"filename": "x.csv", "rows": rows}).json()
    assert len(out["valid"]) == 1 and out["invalid"][0]["row"] == 2
    assert ops.post(
        "/v1/imports/finish", json={"import_id": out["import_id"], "imported": 1, "failed": 0}
    ).json()["ok"]
    assert (
        ops.post(
            "/v1/imports/finish", json={"import_id": 999, "imported": 1, "failed": 0}
        ).status_code
        == 404
    )


def test_failure_after_a_final_decision_does_not_reopen_the_email(
    ops: TestClient, owner_engine: Engine
) -> None:
    card = until_card(ops)
    ops.post(
        "/v1/approvals/outcome", json={"approval_id": card["approval_id"], "outcome": "rejected"}
    )
    out = ops.post(
        "/v1/dead-letters",
        json={
            "workflow": "w",
            "node": "Update card",
            "error": "message_not_found",
            "execution_id": "1",
        },
    ).json()
    assert out["status"] == "manual"
    with owner_engine.connect() as conn:
        msg = conn.execute(text("SELECT status FROM ops.messages")).scalar_one()
    assert msg == "rejected"


def test_the_write_it_yourself_placeholder_is_never_sent(
    ops: TestClient, owner_engine: Engine, n8n: FakeN8n
) -> None:
    from inboxcrm.ops.triage.drafts import STUB

    card = until_card(ops)
    with owner_engine.begin() as conn:
        conn.execute(
            text("UPDATE ops.approvals SET draft_body = :b"), {"b": f"Hello,\n\n{STUB}\n\nBye"}
        )
    assert click(ops, card["approval_id"]).status_code == 422
    assert click(ops, card["approval_id"], view_text=f"Hi {STUB}").status_code == 422
    assert not [c for c in n8n.calls if "webhook-waiting" in c[0]]
    assert click(ops, card["approval_id"], view_text="Hello, all fixed.").status_code == 200


def test_body_limits_allow_bulk_endpoints_only(ops: TestClient) -> None:
    big = {"email": {**payload(), "text": "x" * 300_000}}
    assert ops.post("/v1/triage", json=big).status_code == 413
    rows = [
        {
            "Email": f"person{i}@lab{i % 50}.example",
            "First name": "Pat",
            "Company": "Lab (fictional)",
        }
        for i in range(5000)
    ]
    out = ops.post("/v1/imports/validate", json={"filename": "big.csv", "rows": rows})
    assert out.status_code == 200 and len(out.json()["valid"]) == 5000
