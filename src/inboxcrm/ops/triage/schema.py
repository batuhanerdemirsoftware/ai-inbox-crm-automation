"""Strict data contracts: the e-mail n8n hands over, the LLM's answer, and the triage result.

Every model forbids unknown fields, so a field the LLM invents (or a typo in a workflow)
fails validation instead of silently flowing into the CRM.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Category = Literal["lead", "support", "invoice", "spam", "needs_review"]
LlmCategory = Literal["lead", "support", "invoice", "spam"]
Currency = Literal["EUR", "USD", "GBP"]
Priority = Literal["low", "normal", "high", "urgent"]

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+$")
Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class Strict(BaseModel):
    """Base model: unknown fields are an error, strings are stripped."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _email(value: str) -> str:
    value = value.strip().lower()
    if not EMAIL_RE.fullmatch(value):
        raise ValueError("not a valid e-mail address")
    return value


class InboundEmail(Strict):
    """One customer e-mail, normalised by the intake workflow (Mailpit, Gmail or CSV)."""

    message_id: Annotated[str, StringConstraints(min_length=3, max_length=500)]
    source: Literal["mailpit", "gmail"] = "mailpit"
    provider_id: Annotated[str, StringConstraints(max_length=200)] | None = None
    from_email: str
    from_name: Annotated[str, StringConstraints(max_length=200)] = ""
    to: Annotated[str, StringConstraints(max_length=500)] = ""
    subject: Annotated[str, StringConstraints(max_length=500)] = ""
    text: Annotated[str, StringConstraints(max_length=50_000)] = ""
    received_at: datetime | None = None
    attachments: list[Annotated[str, StringConstraints(max_length=200)]] = Field(
        default_factory=list, max_length=20
    )

    _check_email = field_validator("from_email")(_email)

    @field_validator("text", "subject")
    @classmethod
    def _newlines(cls, value: str) -> str:
        return value.replace("\r\n", "\n").replace("\r", "\n")


class LlmTriage(Strict):
    """The only shape accepted from the LLM. It sees masked text, so it returns no PII."""

    category: LlmCategory
    confidence: float = Field(ge=0, le=1)
    summary: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    company_name: Annotated[str, StringConstraints(max_length=120)] | None = None
    job_title: Annotated[str, StringConstraints(max_length=80)] | None = None
    product_interest: Annotated[str, StringConstraints(max_length=120)] | None = None
    quantity: int | None = Field(default=None, ge=1, le=1_000_000)
    budget_amount: float | None = Field(default=None, ge=0, le=100_000_000)
    currency: Currency | None = None
    order_number: Annotated[str, StringConstraints(pattern=r"^[A-Z0-9-]{3,20}$")] | None = None
    priority: Priority = "normal"
    reply_points: list[Annotated[str, StringConstraints(min_length=1, max_length=240)]] = Field(
        default_factory=list, max_length=4
    )


class Contact(Strict):
    """HubSpot contact properties (deterministic: from headers and regexes, not the LLM)."""

    email: str
    firstname: str | None = None
    lastname: str | None = None
    phone: str | None = None
    jobtitle: str | None = None


class Company(Strict):
    """HubSpot company properties. Free-mail senders get no company."""

    name: str
    domain: str


class Deal(Strict):
    """HubSpot deal properties for a lead; `inbox_message_id` makes creation idempotent."""

    dealname: str
    pipeline: str = "default"
    dealstage: str = "appointmentscheduled"
    amount: float | None = None
    deal_currency_code: Currency | None = None
    inbox_message_id: str
    description: str


class SupportInfo(Strict):
    """What a support request is about."""

    priority: Priority
    order_number: str | None = None


class InvoiceInfo(Strict):
    """Fields read from an invoice e-mail by rules (never by the LLM)."""

    invoice_number: str
    amount: float | None = None
    currency: Currency | None = None
    due_date: date | None = None


class Draft(Strict):
    """A reply for a person to approve. `flags` tell the approver what to double-check."""

    subject: str
    body: str
    flags: list[str] = Field(default_factory=list)


class LlmUsage(Strict):
    """Which model answered, and what it cost (no prompt text is kept)."""

    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    attempts: int


class TriageResult(Strict):
    """Everything the workflow needs to update the CRM and ask for approval."""

    message_id: str
    category: Category
    confidence: float
    decided_by: Literal["rules", "llm", "fallback"]
    rule_hits: list[str]
    summary: str
    contact: Contact
    company: Company | None
    deal: Deal | None
    support: SupportInfo | None
    invoice: InvoiceInfo | None
    draft: Draft | None
    masked_entities: int
    llm: LlmUsage | None
