"""Shared test helpers: e-mails, scripted LLM providers, settings."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from inboxcrm.fixtures.emails import by_key
from inboxcrm.ops.triage.llm.base import Completion, LlmError, Prompt
from inboxcrm.ops.triage.schema import InboundEmail


def email(key: str = "lead-halden-centrifuges", **overrides: Any) -> InboundEmail:
    """An InboundEmail built from a fixture, as the intake workflow would send it."""
    f = by_key(key)
    data: dict[str, Any] = {
        "message_id": f.message_id,
        "from_email": f.from_email,
        "from_name": f.from_name,
        "to": "inbox@kestrel-labware.example",
        "subject": f.subject,
        "text": f.text,
        "attachments": list(f.attachments),
    }
    data.update(overrides)
    return InboundEmail.model_validate(data)


def answer(**fields: Any) -> str:
    """A valid LLM answer as JSON text, with defaults for a lead."""
    base: dict[str, Any] = {
        "category": "lead",
        "confidence": 0.9,
        "summary": "Wants a quote for 4 centrifuges.",
        "company_name": "Halden Biotech GmbH",
        "product_interest": "centrifuge",
        "quantity": 4,
        "budget_amount": 38000,
        "currency": "EUR",
        "reply_points": ["A sales engineer will send a tailored quote within one business day."],
    }
    base.update(fields)
    return json.dumps(base)


class Scripted:
    """A provider that returns (or raises) the scripted items in order."""

    name = "scripted"

    def __init__(self, items: Iterable[str | Exception]) -> None:
        self.items = list(items)
        self.prompts: list[Prompt] = []

    def complete(self, prompt: Prompt) -> Completion:
        self.prompts.append(prompt)
        if not self.items:
            raise LlmError("script exhausted")
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return Completion(text=item, input_tokens=100, output_tokens=40, model="scripted-1")
