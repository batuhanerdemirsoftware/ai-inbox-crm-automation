"""End-to-end: fixture e-mails in, CRM records + chat cards + replies out."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from inboxcrm.fixtures.send import seed_crm
from tests.e2e.conftest import ENV, Stack, wait_for

pytestmark = pytest.mark.e2e
DATA = Path(__file__).resolve().parents[2] / "data"


def test_lead_is_triaged_synced_approved_and_answered(
    stack: Stack, approved_lead: tuple[Any, dict[str, Any]]
) -> None:
    email, card = approved_lead
    header = card["blocks"][0]["text"]["text"]
    assert header.startswith("New lead: Halden Biotech")
    assert stack.outcome(card) is None
    assert stack.status(email.message_id) == "awaiting_approval"

    contact = stack.search("contacts", "email", email.from_email)
    assert len(contact) == 1
    assert contact[0]["properties"]["firstname"] == "Mara"
    company = stack.search("companies", "domain", "halden-bio.example")
    assert len(company) == 1
    deal = stack.search("deals", "inbox_message_id", email.message_id)
    assert len(deal) == 1
    assert float(deal[0]["properties"]["amount"]) == 38000

    assert stack.click(card, "approve")["http_status"] == 200
    updated = wait_for(lambda: (c := stack.card(email.message_id)) and stack.outcome(c) and c)
    assert stack.outcome(updated) == "sent"
    reply = wait_for(
        lambda: [
            m for m in stack.replies_to(email.from_email) if m["Subject"] == f"Re: {email.subject}"
        ]
    )
    body = stack.message_text(reply[0]["ID"]).replace("\r\n", "\n")
    assert body.startswith("Hello Mara,")
    assert "tailored quote" in body
    wait_for(lambda: stack.status(email.message_id) == "sent", timeout=30)
    notes = stack.notes_of(contact[0]["id"])
    assert any(n.startswith("Reply sent (approved by Alex Morgan)") for n in notes)


def test_a_redelivered_email_is_processed_once(stack: Stack) -> None:
    first = stack.send("lead-orbis-freezer", tag="dup")
    wait_for(lambda: stack.card(first.message_id), timeout=90)
    again = stack.send("lead-orbis-freezer", tag="dup")  # same Message-ID
    assert again.message_id == first.message_id
    time.sleep(25)  # two intake cycles
    cards = [m for m in stack.history() if first.message_id in str(m["blocks"])]
    assert len(cards) == 1
    assert len(stack.search("deals", "inbox_message_id", first.message_id)) == 1


def test_edit_opens_a_modal_and_sends_the_edited_text(stack: Stack) -> None:
    email = stack.send("support-damaged-glassware")
    card = wait_for(lambda: stack.card(email.message_id), timeout=90)
    assert stack.click(card, "edit", user="U0SAMRV")["http_status"] == 200
    view = wait_for(
        lambda: stack.chat.get("/ui/views", params={"user_id": "U0SAMRV"}).json()["views"],
        timeout=30,
    )[-1]
    edited = "Hello Lena,\n\nA replacement for the broken beakers ships today.\n\nSam"
    submitted = stack.chat.post(
        f"/ui/views/{view['id']}/submit", json={"user_id": "U0SAMRV", "value": edited}
    ).json()
    assert submitted["http_status"] == 200
    reply = wait_for(lambda: stack.replies_to(email.from_email))
    assert stack.message_text(reply[0]["ID"]).replace("\r\n", "\n").strip() == edited
    row = stack.row(
        "SELECT status, decided_by FROM ops.approvals WHERE message_id = :m "
        "AND status <> 'superseded'",
        m=email.message_id,
    )
    assert row == {"status": "edited", "decided_by": "U0SAMRV"}
    wait_for(lambda: stack.status(email.message_id) == "sent", timeout=30)


def test_reject_sends_nothing_and_logs_a_note(stack: Stack) -> None:
    email = stack.send("invoice-coldchain")
    card = wait_for(lambda: stack.card(email.message_id), timeout=90)
    assert "INV-2026-0412" in str(card["blocks"])
    assert stack.click(card, "reject")["http_status"] == 200
    updated = wait_for(lambda: (c := stack.card(email.message_id)) and stack.outcome(c) and c)
    assert stack.outcome(updated) == "rejected"
    assert stack.replies_to(email.from_email) == []
    contact = stack.search("contacts", "email", email.from_email)[0]
    assert any("rejected by Alex Morgan" in n for n in stack.notes_of(contact["id"]))
    wait_for(lambda: stack.status(email.message_id) == "rejected", timeout=30)


def test_only_signed_allow_listed_unreplayed_clicks_count(stack: Stack) -> None:
    email = stack.send("lead-aurel-microscopes")
    card = wait_for(lambda: stack.card(email.message_id), timeout=90)
    approval = stack.approval_id(card)
    assert stack.click(card, "approve", user="U0JORDN") == {
        "error": "not_an_approver",
        "http_status": 403,
    }
    payload = {
        "type": "block_actions",
        "user": {"id": "U0ALEXM", "name": "Alex Morgan"},
        "trigger_id": "t",
        "actions": [{"action_id": "reject", "value": approval}],
    }
    assert stack.signed_post(payload, secret="not-the-secret").status_code == 401
    assert stack.signed_post(payload, ts=int(time.time()) - 3600).status_code == 401
    good = stack.signed_post(payload)
    assert good.status_code == 200
    ts = good.request.headers["X-Slack-Request-Timestamp"]
    replay = stack.signed_post(payload, ts=int(ts))
    assert replay.status_code == 401
    assert stack.row("SELECT status FROM ops.approvals WHERE id = :a", a=approval) == {
        "status": "rejected"
    }


def test_spam_creates_no_crm_record_and_no_card(stack: Stack) -> None:
    email = stack.send("spam-seo")
    wait_for(lambda: stack.status(email.message_id) == "spam", timeout=90)
    time.sleep(3)
    assert stack.card(email.message_id) is None
    assert stack.search("contacts", "email", email.from_email) == []


def test_pii_is_masked_before_the_llm_call(stack: Stack) -> None:
    email = stack.send("support-calibration-pii")
    wait_for(lambda: stack.card(email.message_id), timeout=90)
    call = stack.row(
        "SELECT masked_entities, provider FROM ops.llm_calls WHERE message_id = :m",
        m=email.message_id,
    )
    assert call is not None
    assert call["masked_entities"] >= 4  # sender name parts, phone, colleague e-mail, IBAN


def test_transient_crm_errors_are_retried_inside_the_node(stack: Stack) -> None:
    stack.faults(2)
    email = stack.send("lead-nordvik-fumehood")
    wait_for(lambda: stack.card(email.message_id), timeout=120)
    assert (
        stack.row("SELECT id FROM ops.dead_letters WHERE message_id = :m", m=email.message_id)
        is None
    )


def test_a_crm_outage_dead_letters_the_email_then_redrives_it(stack: Stack) -> None:
    stack.faults(100)
    email = stack.send("lead-greywater-balance")
    dead = wait_for(
        lambda: stack.row(
            "SELECT status, workflow, node FROM ops.dead_letters WHERE message_id = :m",
            m=email.message_id,
        ),
        timeout=150,
    )
    assert dead["workflow"] == "Inbox · Process e-mail"
    alerts = stack.history("C0OPSALERTS")
    assert any("Workflow failed: Inbox · Process e-mail" in a["text"] for a in alerts)
    stack.faults(0)
    card = wait_for(lambda: stack.card(email.message_id), timeout=180, every=3)
    assert card is not None
    wait_for(
        lambda: (
            (
                r := stack.row(
                    "SELECT status FROM ops.dead_letters WHERE message_id = :m", m=email.message_id
                )
            )
            and r["status"] == "retrying"
        )
    )


def test_spreadsheet_import_writes_only_valid_rows(stack: Stack) -> None:
    with (DATA / "contacts-demo.csv").open("rb") as fh:
        response = stack.n8n.post(
            "/webhook/contacts-import", files={"file": ("contacts-demo.csv", fh, "text/csv")}
        )
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["total"] == 8
    assert report["valid"] == 4
    reasons = {e["row"]: " ".join(e["errors"]) for e in report["invalid"]}
    assert "invalid e-mail" in reasons[4]
    assert "duplicate of row 1" in reasons[5]
    assert "formula" in reasons[6]
    assert "phone" in reasons[7]
    wait_for(
        lambda: (
            (r := stack.row("SELECT status FROM ops.imports WHERE id = :i", i=report["import_id"]))
            and r["status"] == "imported 4, failed 0"
        ),
        timeout=90,
    )
    assert stack.search("contacts", "email", "sanne.vos@polder-diagnostics.example")
    assert stack.search("contacts", "email", "eva.lind@norrsken-bio.example") == []


def test_dedupe_dry_run_merge_and_undo(stack: Stack) -> None:
    stack.crm.post("/__admin/reset")
    seed_crm(ENV["CRM_URL"], ENV["CRM_MOCK_TOKEN"])
    before = stack.crm.get("/__admin/state").json()["counts"]["contacts"]

    def latest_run() -> dict[str, Any] | None:
        return stack.row(
            "SELECT id, mode, status, jsonb_array_length(groups) AS groups "
            "FROM ops.dedupe_runs ORDER BY id DESC LIMIT 1"
        )

    previous = (latest_run() or {}).get("id", 0)
    assert stack.n8n.post("/webhook/crm-dedupe", json={"mode": "dry_run"}).status_code == 200
    dry = wait_for(
        lambda: (r := latest_run()) and r["id"] > previous and r["status"] == "dry_run" and r
    )
    assert dry["groups"] == 3
    assert stack.crm.get("/__admin/state").json()["counts"]["contacts"] == before

    assert stack.n8n.post("/webhook/crm-dedupe", json={"mode": "apply"}).status_code == 200
    applied = wait_for(
        lambda: (r := latest_run()) and r["id"] > dry["id"] and r["status"] == "applied" and r,
        timeout=90,
    )
    after = stack.crm.get("/__admin/state").json()["counts"]["contacts"]
    assert after == before - 2  # Mara (+tag) and Paolo (phone); Lena is medium -> review
    kept = stack.search("contacts", "email", "mara.lindqvist@halden-bio.example")[0]
    assert "Mara.Lindqvist+events@halden-bio.example" in kept["properties"].get(
        "hs_additional_emails", ""
    )

    assert (
        stack.n8n.post("/webhook/crm-dedupe-undo", json={"run_id": applied["id"]}).status_code
        == 200
    )
    wait_for(
        lambda: (
            (r := stack.row("SELECT status FROM ops.dedupe_runs WHERE id = :i", i=applied["id"]))
            and r["status"] == "undone"
        ),
        timeout=90,
    )
    assert stack.crm.get("/__admin/state").json()["counts"]["contacts"] == before
    assert stack.search("contacts", "email", "Mara.Lindqvist+events@halden-bio.example")
