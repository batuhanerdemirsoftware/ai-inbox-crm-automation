"""Offline stand-in for an LLM: keyword rules over the masked e-mail, answered as JSON.

It exists so the demo, the tests and CI run with no API key and no network. It reads only
the masked text inside the prompt, exactly like a real model would, and its output goes
through the same schema validation. It is not a language model and is not tuned to beat
one: the eval reports its numbers as the mock's, nothing more.
"""

from __future__ import annotations

import json
import re

from inboxcrm.ops.triage.llm.base import Completion, Prompt, estimate_tokens
from inboxcrm.ops.triage.prompt import EMAIL_END, EMAIL_START

LEAD_WORDS = (
    "quote",
    "quotation",
    "pricing",
    "price list",
    "interested in",
    "purchase",
    "looking for",
    "proposal",
    "demo",
    "how much",
    "lead time",
    "budget",
    "tender",
)
SUPPORT_WORDS = (
    "broken",
    "not working",
    "stopped working",
    "issue",
    "problem",
    "defect",
    "faulty",
    "return",
    "refund",
    "damaged",
    "missing",
    "error",
    "tracking",
    "where is my order",
    "late",
    "warranty",
    "replacement",
    "calibration",
)
PRODUCTS = (
    "ultra-low freezer",
    "fume hood",
    "centrifuge",
    "incubator",
    "pipette",
    "microscope",
    "analytical balance",
    "autoclave",
    "glassware",
    "shaker",
    "water bath",
    "spectrophotometer",
)
TITLE_WORDS = (
    "Lab Manager",
    "Laboratory Manager",
    "Procurement Manager",
    "Purchasing Manager",
    "Head of Procurement",
    "Head of Research",
    "Research Scientist",
    "Operations Manager",
    "Facility Manager",
    "Principal Investigator",
    "QA Manager",
)
_COMPANY = re.compile(
    r"^(?:[\w ]+, )?([A-Z][\w&.\- ]{1,60}\s(?:GmbH|Ltd|Inc|LLC|AG|AS|BV|SAS|Labs?|"
    r"Institute|Diagnostics|Biotech|Pharma|University|Clinic))\.?[ \t]*$",
    re.M,
)
_QTY = (
    r"\b(\d{1,5})\s+(?:x\s+)?(?:units? of |pcs of |pieces of )?(?:a |an |new )?(?:[\w-]+\s){0,2}?"
)
_BUDGET = re.compile(
    r"budget[^\n\d€$£]{0,30}(EUR|USD|GBP|€|\$|£)?\s?(\d{1,3}(?:[.,]\d{3})*|\d+)\s?(EUR|USD|GBP|k)?",
    re.I,
)
_ORDER = re.compile(
    r"\b(?:order|PO)\s*(?:no\.?|number|#)?\s*[:#]?\s*([A-Z]{0,4}-?\d[\w-]{2,17})", re.I
)
_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP", "EUR": "EUR", "USD": "USD", "GBP": "GBP"}


def _count(words: tuple[str, ...], text: str) -> int:
    return sum(1 for w in words if w in text)


def _email_body(prompt: Prompt) -> str:
    start = prompt.user.find(EMAIL_START)
    end = prompt.user.find(EMAIL_END)
    if start == -1 or end == -1:
        return prompt.user
    return prompt.user[start + len(EMAIL_START) : end]


def _product_and_quantity(body: str) -> tuple[str | None, int | None]:
    """Find the first product with a quantity in front, else the first one mentioned."""
    low = body.lower()
    mentions = sorted((low.find(p), p) for p in PRODUCTS if p in low)
    for _, product in mentions:
        qty = re.search(_QTY + re.escape(product), low)
        if qty:
            return product, int(qty.group(1))
    return (mentions[0][1], None) if mentions else (None, None)


def _first_sentence(text: str) -> str:
    body = re.sub(
        r"^(subject:.*|(hi|hello|dear|good (morning|afternoon))\b[^.!?\n]{0,40},?[ \t]*)$",
        "",
        text,
        flags=re.I | re.M,
    )
    body = re.sub(r"^(hi|hello|dear)\b[^,\n]{0,30},\s*", "", body.strip(), flags=re.I)
    body = " ".join(body.split())
    match = re.search(r"(.{12,180}?[.!?])(\s|$)", body)
    sentence = (match.group(1) if match else body[:180]).strip()
    return sentence[:1].upper() + sentence[1:]


def triage_json(body: str) -> dict[str, object]:
    """Answer for one masked e-mail, as the dict the LLM is asked to return."""
    low = body.lower()
    lead, support = _count(LEAD_WORDS, low), _count(SUPPORT_WORDS, low)
    category = "lead" if lead > support else "support"
    if "invoice" in low and lead == support == 0:
        category = "invoice"
    margin = abs(lead - support)
    confidence = 0.92 if margin >= 2 else 0.78 if margin == 1 else 0.4
    product, quantity = _product_and_quantity(body)
    company = _COMPANY.search(body)
    title = next((t for t in TITLE_WORDS if t.lower() in low), None)
    order = _ORDER.search(body)
    answer: dict[str, object] = {
        "category": category,
        "confidence": confidence,
        "company_name": company.group(1).strip() if company else None,
        "job_title": title,
        "priority": "normal",
        "reply_points": [],
    }
    if category == "lead":
        budget = _BUDGET.search(body)
        what = f"{product}s" if product else "equipment"
        answer.update(
            summary=f"Asks for a quote: {quantity or 'some'} {what}."
            if quantity
            else f"Asks about {what}.",
            product_interest=product,
            quantity=quantity,
            reply_points=[
                f"Thank you for your interest in our {what}.",
                "A sales engineer will send you a tailored quote within one business day.",
            ],
        )
        if budget:
            amount = float(budget.group(2).replace(",", "").replace(".", ""))
            if (budget.group(3) or "").lower() == "k":
                amount *= 1000
            answer["budget_amount"] = amount
            symbol = budget.group(1) or budget.group(3)
            answer["currency"] = _SYMBOLS.get((symbol or "EUR").upper(), "EUR")
    elif category == "support":
        urgent = any(w in low for w in ("urgent", "asap", "immediately", "production is down"))
        order_no = order.group(1).upper() if order else None
        answer.update(
            summary=_first_sentence(body),
            priority="urgent" if urgent else "normal",
            order_number=order_no if order_no and any(c.isdigit() for c in order_no) else None,
            reply_points=[
                "We are sorry for the trouble" + (f" with order {order_no}." if order_no else "."),
                "Our support team is looking into it and will update you within one business day.",
            ],
        )
    else:
        answer.update(summary=_first_sentence(body))
    return answer


class MockProvider:
    """Deterministic, offline provider used by default, in tests and in CI."""

    name = "mock"

    def complete(self, prompt: Prompt) -> Completion:
        """Answer with the keyword-rule triage of the masked e-mail in the prompt."""
        text = json.dumps(triage_json(_email_body(prompt)))
        return Completion(
            text=text,
            input_tokens=estimate_tokens(prompt.system + prompt.user),
            output_tokens=estimate_tokens(text),
            model="mock-keywords-v1",
        )
