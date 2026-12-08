from __future__ import annotations

from datetime import date

import pytest

from inboxcrm.ops.triage.rules import (
    apply_rules,
    company_from,
    contact_from,
    parse_amount,
    read_invoice,
    spam_signals,
    split_name,
)
from tests.helpers import email


def test_spam_fixtures_are_caught_by_rules() -> None:
    for key in ("spam-seo", "spam-prize", "spam-phishing"):
        verdict = apply_rules(email(key))
        assert verdict.category == "spam", key
        assert len(verdict.hits) >= 2


def test_invoice_fields_are_read_by_rules() -> None:
    verdict = apply_rules(email("invoice-coldchain"))
    assert verdict.category == "invoice"
    assert verdict.invoice is not None
    assert verdict.invoice.invoice_number == "INV-2026-0412"
    assert verdict.invoice.amount and verdict.invoice.amount > 0
    assert isinstance(verdict.invoice.due_date, date)


def test_usd_invoice() -> None:
    invoice = read_invoice(email("invoice-usd"))
    assert invoice is not None and invoice.currency == "USD"


def test_leads_have_no_rule_verdict() -> None:
    verdict = apply_rules(email("lead-halden-centrifuges"))
    assert verdict.category is None
    assert spam_signals(email("lead-halden-centrifuges")) == []
    assert read_invoice(email("lead-halden-centrifuges")) is None


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("1,234.50", 1234.5),
        ("1.234,50", 1234.5),
        ("38 000", 38000.0),
        ("950", 950.0),
    ],
)
def test_parse_amount(raw: str, value: float) -> None:
    assert parse_amount(raw) == value


@pytest.mark.parametrize(
    ("name", "parts"),
    [
        ("Mara Lindqvist", ("Mara", "Lindqvist")),
        ("Lindqvist, Mara", ("Mara", "Lindqvist")),
        ("Mara", ("Mara", None)),
        ("", (None, None)),
    ],
)
def test_split_name(name: str, parts: tuple[str | None, str | None]) -> None:
    assert split_name(name) == parts


def test_role_mailbox_gets_no_person_name() -> None:
    e = email("invoice-coldchain")
    contact = contact_from(e, None)
    assert contact.firstname is None and contact.lastname is None


def test_free_mail_sender_has_no_company() -> None:
    e = email("lead-freemail-pipettes")
    assert company_from(e, "Some Lab") is None


def test_company_name_from_llm_or_domain() -> None:
    e = email("lead-halden-centrifuges")
    assert company_from(e, "Halden Biotech GmbH") is not None
    fallback = company_from(e, None)
    assert fallback is not None and fallback.domain == "halden-bio.example"
