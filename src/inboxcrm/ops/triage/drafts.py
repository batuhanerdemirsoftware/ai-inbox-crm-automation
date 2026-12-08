"""Reply drafts: a fixed frame around the LLM's reply points, then an output guard.

The greeting, sign-off and policy sentences are templates; only the middle sentences come
from the model. The guard removes links that are not ours and flags amounts and dates so
the approver checks them. Nothing is ever sent without a person approving it.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from inboxcrm.ops.triage.masking import PLACEHOLDER_RE, contains_pii
from inboxcrm.ops.triage.schema import Draft, InvoiceInfo

_URL = re.compile(r"https?://[^\s)>\]]+", re.I)
# Bare domains such as "evil.io/reset" or "www.evil.io": a link the mail client will render.
_BARE = re.compile(r"(?<![@\w.-])(?:www\.)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s)>\]]*)?", re.I)
STUB = "[Write the reply here.]"


def _ours(url: str, website: str) -> bool:
    """Tell whether a link is on exactly our site (same scheme and host, no user info)."""
    ours, theirs = urlsplit(website), urlsplit(url.rstrip(".,;:!?"))
    return (
        theirs.scheme.lower() == ours.scheme.lower()
        and "@" not in theirs.netloc
        and (theirs.hostname or "") == (ours.hostname or "").lower()
        and theirs.port == ours.port
    )


_MONEY = re.compile(r"(?:€|\$|£|\b(?:EUR|USD|GBP))\s?\d|\d\s?(?:€|\$|£|\b(?:EUR|USD|GBP))")
_DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|tomorrow|next week)\b", re.I)
SIGNATURE = "Best regards,\nKestrel Labware Customer Team\n{website}"


def guard_points(points: list[str], website: str) -> tuple[list[str], list[str]]:
    """Clean the model's reply sentences; return (sentences, flags for the approver)."""
    flags: list[str] = []
    clean: list[str] = []
    for point in points:
        sentence = PLACEHOLDER_RE.sub("", point)
        for url in _URL.findall(sentence):
            if not _ours(url, website):
                sentence = sentence.replace(url, "").strip()
                flags.append("removed a link that is not on our website")
        host = (urlsplit(website).hostname or "").lower()
        for bare in _BARE.findall(_URL.sub("", sentence)):
            if bare.lower().split("/")[0].removeprefix("www.") != host:
                sentence = sentence.replace(bare, "").strip()
                flags.append("removed a link that is not on our website")
        if _MONEY.search(sentence):
            flags.append("mentions an amount: check it before sending")
        if _DATE.search(sentence):
            flags.append("mentions a date: check it before sending")
        if contains_pii(sentence):
            flags.append("dropped a sentence that contained personal data")
            continue
        sentence = " ".join(sentence.split())
        if sentence:
            clean.append(sentence)
    return clean, sorted(set(flags))


def compose(
    category: str,
    subject: str,
    first_name: str | None,
    points: list[str],
    website: str,
    invoice: InvoiceInfo | None = None,
) -> Draft | None:
    """Build the draft for a category; spam gets none, unclear mail gets a stub to edit."""
    if category == "spam":
        return None
    greeting = f"Hello {first_name}," if first_name else "Hello,"
    reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}".strip()
    sentences, flags = guard_points(points, website)
    if category == "invoice":
        number = invoice.invoice_number if invoice else "your invoice"
        sentences = [
            f"Thank you for sending invoice {number}.",
            "It has been forwarded to our accounts payable team for review.",
        ]
    elif category == "needs_review":
        sentences = [f"Thank you for your message. {STUB}"]
        flags = ["the assistant could not classify this e-mail: write the reply yourself"]
    elif not sentences:
        sentences = ["Thank you for your message. We will get back to you shortly."]
        flags.append("no reply points from the model: generic text used")
    body = "\n\n".join([greeting, " ".join(sentences), SIGNATURE.format(website=website)])
    return Draft(subject=reply_subject[:200], body=body, flags=flags)
