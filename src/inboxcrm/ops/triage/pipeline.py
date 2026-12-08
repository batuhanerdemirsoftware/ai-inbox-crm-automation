"""Triage one e-mail: rules -> PII masking -> LLM (schema-validated) -> CRM fields + draft."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from inboxcrm.logging import get_logger
from inboxcrm.ops.triage.drafts import compose
from inboxcrm.ops.triage.llm.base import LlmError, Provider, TransientLlmError
from inboxcrm.ops.triage.masking import Masked, mask, unmask
from inboxcrm.ops.triage.prompt import build_prompt, email_text
from inboxcrm.ops.triage.rules import (
    RuleVerdict,
    apply_rules,
    company_from,
    contact_from,
    split_name,
)
from inboxcrm.ops.triage.schema import (
    Category,
    Deal,
    InboundEmail,
    LlmTriage,
    LlmUsage,
    SupportInfo,
    TriageResult,
)

log = get_logger(__name__)
MAX_ATTEMPTS = 3  # transient errors: up to 3 calls; an invalid answer is retried once


@dataclass(frozen=True)
class TriageOptions:
    """Tunables that come from settings."""

    min_confidence: float
    website: str
    backoff_seconds: float = 1.0


class BudgetExceededError(LlmError):
    """The daily LLM token budget is used up; the e-mail goes to a person unclassified."""


def mask_email(email: InboundEmail) -> Masked:
    """Mask subject and body together; the sender's name parts are masked wherever they occur."""
    names = [n for part in split_name(email.from_name) if part for n in part.split()]
    return mask(email_text(email.subject, email.text), known_names=names)


def call_llm(
    provider: Provider,
    email: InboundEmail,
    masked: Masked,
    sleep: Callable[[float], None] = time.sleep,
    backoff: float = 1.0,
) -> tuple[LlmTriage | None, LlmUsage]:
    """Ask the model; retry transient failures with backoff and an invalid answer once.

    Returns (None, usage) when no valid answer was obtained: the caller falls back to
    "needs_review" so a person decides. Raises nothing for provider errors.
    """
    prompt = build_prompt(masked.text)
    usage = LlmUsage(provider=provider.name, model="", input_tokens=0, output_tokens=0, attempts=0)
    invalid_answers = 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        usage.attempts = attempt
        try:
            completion = provider.complete(prompt)
        except TransientLlmError as exc:
            log.warning("llm.transient_error", attempt=attempt, error=str(exc))
            if attempt < MAX_ATTEMPTS:
                sleep(backoff * 2 ** (attempt - 1))
            continue
        except LlmError as exc:
            log.error("llm.error", error=str(exc))
            return None, usage
        usage.model = completion.model
        usage.input_tokens += completion.input_tokens
        usage.output_tokens += completion.output_tokens
        try:
            return LlmTriage.model_validate(json.loads(completion.text)), usage
        except (ValueError, ValidationError) as exc:
            invalid_answers += 1
            log.warning("llm.invalid_answer", attempt=attempt, error=type(exc).__name__)
            if invalid_answers >= 2:
                break
    return None, usage


def triage(
    email: InboundEmail,
    provider: Provider,
    options: TriageOptions,
    budget_left: Callable[[], bool] = lambda: True,
    sleep: Callable[[float], None] = time.sleep,
) -> TriageResult:
    """Classify, extract and draft. Rules decide spam and invoices without the LLM."""
    verdict = apply_rules(email)
    masked = mask_email(email)
    answer: LlmTriage | None = None
    usage: LlmUsage | None = None
    decided_by: Literal["rules", "llm", "fallback"] = "rules"
    category: Category
    if verdict.category in ("spam", "invoice"):
        category = "spam" if verdict.category == "spam" else "invoice"
        confidence = 0.99
    elif not budget_left():
        log.warning("llm.budget_exhausted", message_id=email.message_id)
        category, confidence, decided_by = "needs_review", 0.0, "fallback"
        verdict.hits.append("llm-budget-exhausted")
    else:
        answer, usage = call_llm(provider, email, masked, sleep, options.backoff_seconds)
        if answer is None:
            category, confidence, decided_by = "needs_review", 0.0, "fallback"
        elif answer.confidence < options.min_confidence:
            category, confidence, decided_by = "needs_review", answer.confidence, "llm"
            verdict.hits.append(f"low-confidence:{answer.category}")
        else:
            category, confidence, decided_by = answer.category, answer.confidence, "llm"

    summary = unmask(answer.summary, masked.mapping) if answer else _rule_summary(email, verdict)
    contact = contact_from(email, answer.job_title if answer else None)
    company = (
        None if category == "spam" else company_from(email, answer.company_name if answer else None)
    )
    deal = None
    if category == "lead" and answer:
        what = answer.product_interest or "equipment"
        org = company.name if company else contact.email
        deal = Deal(
            dealname=f"{org}: {what}"[:120],
            amount=answer.budget_amount,
            deal_currency_code=answer.currency if answer.budget_amount else None,
            inbox_message_id=email.message_id,
            description=summary,
        )
    support = (
        SupportInfo(priority=answer.priority, order_number=answer.order_number)
        if category == "support" and answer
        else None
    )
    points = [unmask(p, masked.mapping) for p in answer.reply_points] if answer else []
    draft = compose(
        category, email.subject, contact.firstname, points, options.website, verdict.invoice
    )
    return TriageResult(
        message_id=email.message_id,
        category=category,
        confidence=round(confidence, 3),
        decided_by=decided_by,
        rule_hits=verdict.hits,
        summary=summary,
        contact=contact,
        company=company,
        deal=deal,
        support=support,
        invoice=verdict.invoice if category == "invoice" else None,
        draft=draft,
        masked_entities=masked.count,
        llm=usage,
    )


def _rule_summary(email: InboundEmail, verdict: RuleVerdict) -> str:
    invoice = verdict.invoice
    if invoice is not None:
        amount = f" for {invoice.amount:,.2f} {invoice.currency}" if invoice.amount else ""
        return f"Invoice {invoice.invoice_number}{amount}."
    return (email.subject or "(no subject)")[:200]
