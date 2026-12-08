"""Deterministic rules that run before (and instead of) the LLM where they are reliable.

Spam is caught by signals that need no model; supplier invoices have regular fields
(number, amount, due date) that regexes read more reliably than an LLM. Contact fields
come from the e-mail headers. Only what rules cannot decide goes to the LLM.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from inboxcrm.ops.triage.schema import Company, Contact, Currency, InboundEmail, InvoiceInfo

FREE_MAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "yahoo.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
        "gmx.de",
        "gmx.net",
        "web.de",
        "aol.com",
        "mail.example",
    }
)
ROLE_MAILBOXES = frozenset(
    {
        "accounts",
        "admin",
        "ap",
        "ar",
        "billing",
        "info",
        "invoices",
        "noreply",
        "no-reply",
        "office",
        "offers",
        "sales",
        "support",
        "winner",
    }
)
SPAM_PHRASES = (
    "you have won",
    "claim your prize",
    "guaranteed first page",
    "seo services",
    "crypto opportunity",
    "wire the fee",
    "limited time offer",
    "act now",
    "100% free",
    "work from home and earn",
    "verify your account password",
)
SPAM_THRESHOLD = 2
_LINK = re.compile(r"https?://", re.I)
_INVOICE_SUBJECT = re.compile(r"\b(invoice|inv\b|bill(ing)? statement|payment due)", re.I)
_INVOICE_NO = re.compile(
    r"\b(?:invoice|inv)\s*(?:no\.?|number|#|:)?\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{2,19})\b", re.I
)
_AMOUNT = re.compile(
    r"(?:(?P<c1>EUR|USD|GBP|€|\$|£)\s?(?P<a1>\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{2})?))"
    r"|(?:(?P<a2>\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{2})?)\s?(?P<c2>EUR|USD|GBP|€|\$|£))"
)
_TOTAL_LINE = re.compile(r"(total|amount due|balance due|to pay)[^\n]*", re.I)
_DUE = re.compile(r"due(?:\s+date)?\s*(?:on|by|:)?\s*(\d{4}-\d{2}-\d{2})", re.I)
_PHONE = re.compile(r"(?:\+|00)\d[\d ()./-]{6,18}\d")
_CURRENCY_SYMBOLS: dict[str, Currency] = {
    "€": "EUR",
    "$": "USD",
    "£": "GBP",
    "EUR": "EUR",
    "USD": "USD",
    "GBP": "GBP",
}


@dataclass
class RuleVerdict:
    """What the rules concluded; `category` is None when the LLM must decide."""

    category: str | None
    hits: list[str] = field(default_factory=list)
    invoice: InvoiceInfo | None = None


def parse_amount(raw: str) -> float:
    """Parse '1,234.50', '1.234,50' or '1 234,50' into a float."""
    raw = raw.replace(" ", "")
    if re.search(r",\d{2}$", raw):
        raw = raw.replace(".", "").replace(",", ".")
    else:
        raw = raw.replace(",", "")
    return float(raw)


def spam_signals(email: InboundEmail) -> list[str]:
    """Return the spam signals that fire for this e-mail."""
    text = f"{email.subject}\n{email.text}".lower()
    hits = [f"phrase:{p}" for p in SPAM_PHRASES if p in text]
    if len(_LINK.findall(email.text)) > 5:
        hits.append("many-links")
    letters = [c for c in email.subject if c.isalpha()]
    if len(letters) >= 12 and sum(c.isupper() for c in letters) / len(letters) > 0.8:
        hits.append("shouting-subject")
    if email.from_email.split("@")[-1].endswith((".zip", ".top", ".click")):
        hits.append("suspicious-tld")
    return hits


def read_invoice(email: InboundEmail) -> InvoiceInfo | None:
    """Read invoice number, total, currency and due date if this looks like an invoice."""
    has_pdf = any(a.lower().endswith(".pdf") for a in email.attachments)
    if not (_INVOICE_SUBJECT.search(email.subject) or has_pdf):
        return None
    number = _INVOICE_NO.search(f"{email.subject}\n{email.text}")
    if not number or not any(ch.isdigit() for ch in number.group(1)):
        return None
    amount: float | None = None
    currency: Currency | None = None
    total_line = _TOTAL_LINE.search(email.text)
    match = _AMOUNT.search(total_line.group(0)) if total_line else _AMOUNT.search(email.text)
    if match:
        symbol = match.group("c1") or match.group("c2")
        amount = parse_amount(match.group("a1") or match.group("a2"))
        currency = _CURRENCY_SYMBOLS[symbol]
    due = _DUE.search(email.text)
    due_date: date | None = None
    if due:
        try:
            due_date = date.fromisoformat(due.group(1))
        except ValueError:
            due_date = None
    if amount is None and not has_pdf:
        return None
    return InvoiceInfo(
        invoice_number=number.group(1).upper(), amount=amount, currency=currency, due_date=due_date
    )


def apply_rules(email: InboundEmail) -> RuleVerdict:
    """Spam first (cheapest, and spam never reaches the LLM), then invoices."""
    hits = spam_signals(email)
    if len(hits) >= SPAM_THRESHOLD:
        return RuleVerdict(category="spam", hits=hits)
    invoice = read_invoice(email)
    if invoice:
        return RuleVerdict(category="invoice", hits=[*hits, "invoice-fields"], invoice=invoice)
    return RuleVerdict(category=None, hits=hits)


def split_name(display_name: str) -> tuple[str | None, str | None]:
    """'Jane Doe' -> ('Jane', 'Doe'); 'Doe, Jane' -> ('Jane', 'Doe'); '' -> (None, None)."""
    name = re.sub(r"[\"<>]", "", display_name).strip()
    if not name or "@" in name:
        return None, None
    if "," in name:
        last, _, first = name.partition(",")
        return first.strip() or None, last.strip() or None
    parts = name.split()
    if len(parts) == 1:
        return parts[0], None
    return " ".join(parts[:-1]), parts[-1]


def contact_from(email: InboundEmail, job_title: str | None) -> Contact:
    """Contact properties from the From header and the signature's phone number."""
    local = email.from_email.split("@", 1)[0]
    first, last = (None, None) if local in ROLE_MAILBOXES else split_name(email.from_name)
    phone = _PHONE.search(email.text)
    return Contact(
        email=email.from_email,
        firstname=first,
        lastname=last,
        phone=re.sub(r"[^\d+]", "", phone.group(0)) if phone else None,
        jobtitle=job_title,
    )


def company_from(email: InboundEmail, llm_company_name: str | None) -> Company | None:
    """Company keyed by the sender's domain; free-mail senders have no company."""
    domain = email.from_email.rsplit("@", 1)[-1]
    if domain in FREE_MAIL_DOMAINS:
        return None
    label = domain.split(".")[0].replace("-", " ").title()
    return Company(name=llm_company_name or label, domain=domain)
