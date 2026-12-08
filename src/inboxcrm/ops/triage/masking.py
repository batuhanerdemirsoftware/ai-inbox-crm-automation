"""PII masking before any text reaches an LLM, and unmasking of what comes back.

E-mail addresses, phone numbers, IBANs, payment card numbers (Luhn-checked) and the
sender's own name are replaced by stable placeholders such as `[EMAIL_1]`. The mapping
stays in this process: it is never logged, stored or sent anywhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

PLACEHOLDER_RE = re.compile(r"\[(EMAIL|PHONE|IBAN|CARD|NAME)_(\d{1,3})\]")
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,4})?\b")
_CARD = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")
_PHONE = re.compile(
    r"(?<![\w+])(?:\+|00)\d[\d ().\-/]{6,18}\d|(?<![\w+])\(?0\d{2,4}\)?[ /-]\d{3,4}[ -]?\d{2,5}\b"
)
_SELF_INTRO = re.compile(r"\b(?i:my name is|this is|i am|i'm)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)")


def luhn_ok(number: str) -> bool:
    """Check the Luhn checksum used by payment card numbers."""
    digits = [int(c) for c in number if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass
class Masked:
    """Masked text plus the private placeholder -> original mapping."""

    text: str
    mapping: dict[str, str] = field(default_factory=dict)

    @property
    def count(self) -> int:
        """Number of distinct values that were masked."""
        return len(self.mapping)


class _Masker:
    def __init__(self) -> None:
        self.mapping: dict[str, str] = {}
        self._by_value: dict[tuple[str, str], str] = {}
        self._counters: dict[str, int] = {}

    def token(self, kind: str, value: str) -> str:
        key = (kind, value.lower())
        if key not in self._by_value:
            self._counters[kind] = self._counters.get(kind, 0) + 1
            placeholder = f"[{kind}_{self._counters[kind]}]"
            self._by_value[key] = placeholder
            self.mapping[placeholder] = value
        return self._by_value[key]

    def sub(self, pattern: re.Pattern[str], kind: str, text: str) -> str:
        def repl(match: re.Match[str]) -> str:
            value = match.group(0)
            if kind == "CARD" and not luhn_ok(value):
                return value
            return self.token(kind, value)

        return pattern.sub(repl, text)


def mask(text: str, known_names: list[str] | None = None) -> Masked:
    """Replace personal data in `text` with placeholders.

    `known_names` are the sender's name parts (from the From header); they are masked
    wherever they appear, as are names introduced with "my name is ...". Placeholder-like
    strings already in the input are defused first so they cannot be unmasked later.
    """
    m = _Masker()
    out = PLACEHOLDER_RE.sub(lambda mt: f"({mt.group(1)} {mt.group(2)})", text)
    out = m.sub(_EMAIL, "EMAIL", out)
    out = m.sub(_IBAN, "IBAN", out)
    out = m.sub(_CARD, "CARD", out)
    out = m.sub(_PHONE, "PHONE", out)
    names = {n for n in (known_names or []) if len(n) >= 2}
    names.update(part for mt in _SELF_INTRO.finditer(out) for part in mt.group(1).split())
    for name in sorted(names, key=len, reverse=True):
        out = re.sub(
            rf"(?<![\w\[]){re.escape(name)}(?![\w\]])",
            lambda mt: m.token("NAME", mt.group(0)),
            out,
            flags=re.IGNORECASE,
        )
    return Masked(text=out, mapping=m.mapping)


def unmask(text: str, mapping: dict[str, str]) -> str:
    """Put the original values back; unknown placeholders are dropped, not leaked."""
    return PLACEHOLDER_RE.sub(lambda mt: mapping.get(mt.group(0), ""), text)


def contains_pii(text: str) -> bool:
    """Tell whether `text` still has an e-mail address, IBAN, valid card number or phone."""
    if _EMAIL.search(text) or _IBAN.search(text) or _PHONE.search(text):
        return True
    return any(luhn_ok(mt.group(0)) for mt in _CARD.finditer(text))
