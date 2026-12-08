"""Deliver fixture e-mails over SMTP (to Mailpit in the demo) and seed the mock CRM."""

from __future__ import annotations

import smtplib
from email.message import EmailMessage
from email.utils import formataddr, formatdate

import httpx

from inboxcrm.fixtures.emails import CRM_SEED_CONTACTS, INBOX, FixtureEmail

# A tiny valid PDF so invoice e-mails carry a real attachment (content is irrelevant).
MINI_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]"
    b"/Count 1>>endobj\n3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)


def build(email: FixtureEmail, message_id: str | None = None) -> EmailMessage:
    """Build the RFC 5322 message for a fixture, with its stable (or given) Message-ID."""
    msg = EmailMessage()
    msg["From"] = formataddr((email.from_name, email.from_email))
    msg["To"] = INBOX
    msg["Subject"] = email.subject
    msg["Message-ID"] = f"<{message_id or email.message_id}>"
    msg["Date"] = formatdate(localtime=False)
    msg.set_content(email.text)
    for name in email.attachments:
        msg.add_attachment(MINI_PDF, maintype="application", subtype="pdf", filename=name)
    return msg


def send(emails: list[FixtureEmail], host: str, port: int) -> int:
    """Send each fixture; returns how many were handed to the SMTP server."""
    with smtplib.SMTP(host, port, timeout=10) as smtp:
        for email in emails:
            smtp.send_message(build(email))
    return len(emails)


def seed_crm(base_url: str, token: str) -> list[str]:
    """Create the near-duplicate contacts used by the dedupe demo (skips existing e-mails)."""
    created: list[str] = []
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=base_url, headers=headers, timeout=10) as client:
        for props in CRM_SEED_CONTACTS:
            response = client.post("/crm/v3/objects/contacts", json={"properties": props})
            if response.status_code == 409:
                continue
            response.raise_for_status()
            created.append(str(response.json()["id"]))
    return created
