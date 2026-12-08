"""Find duplicate CRM contacts and plan merges (pure logic; the workflow does the API calls).

Two contacts are linked when they share a normalised e-mail (case and `+tag` ignored) or a
normalised phone number (high confidence), or the same full name at the same e-mail domain
(medium confidence). Linked contacts form a group; the record with the most filled fields
(then the oldest) is kept as primary. By default only high-confidence groups are merged;
medium ones are listed for a person to review.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Literal

from pydantic import BaseModel

Confidence = Literal["high", "medium"]
COMPARED = ("email", "firstname", "lastname", "phone", "company", "jobtitle")
READ_ONLY = frozenset({"createdate", "lastmodifieddate", "hs_object_id", "hs_merged_object_ids"})


class DedupeGroup(BaseModel):
    """One set of contacts that look like the same person."""

    primary_id: str
    secondary_ids: list[str]
    reasons: list[str]
    confidence: Confidence
    records: dict[str, dict[str, str | None]]


def email_key(email: str | None) -> str | None:
    """'Mara.Lindqvist+events@Halden-Bio.example' -> 'mara.lindqvist@halden-bio.example'."""
    if not email or "@" not in email:
        return None
    local, _, domain = email.strip().lower().partition("@")
    return f"{local.split('+', 1)[0]}@{domain}"


def phone_key(phone: str | None) -> str | None:
    """Digits only, international prefix unified; None when too short to be meaningful."""
    if not phone:
        return None
    digits = re.sub(
        r"\D", "", phone.replace("+", "00", 1) if phone.strip().startswith("+") else phone
    )
    digits = digits[2:] if digits.startswith("00") else digits
    return digits if len(digits) >= 8 else None


def name_key(props: dict[str, Any]) -> str | None:
    """Full name plus e-mail domain; None for initials or missing parts."""
    first = re.sub(r"[^a-z]", "", str(props.get("firstname") or "").lower())
    last = re.sub(r"[^a-z]", "", str(props.get("lastname") or "").lower())
    domain = str(props.get("email") or "").lower().rpartition("@")[2]
    if len(first) < 2 or len(last) < 2 or not domain:
        return None
    return f"{first} {last}@{domain}"


def _filled(props: dict[str, Any]) -> int:
    return sum(1 for k in COMPARED if props.get(k))


def plan(contacts: list[dict[str, Any]]) -> list[DedupeGroup]:
    """Group duplicate contacts. `contacts` are HubSpot API objects (`id`, `properties`)."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    edges: dict[frozenset[str], set[str]] = defaultdict(set)
    by_key: dict[tuple[str, str], list[str]] = defaultdict(list)
    props_by_id = {str(c["id"]): dict(c.get("properties") or {}) for c in contacts}
    for cid, props in props_by_id.items():
        for kind, key in (
            ("same e-mail", email_key(props.get("email"))),
            ("same phone", phone_key(props.get("phone"))),
            ("same name and domain", name_key(props)),
        ):
            if key:
                by_key[(kind, key)].append(cid)
    for (kind, _), ids in by_key.items():
        for other in ids[1:]:
            parent[find(other)] = find(ids[0])
            edges[frozenset((ids[0], other))].add(kind)

    members: dict[str, list[str]] = defaultdict(list)
    for cid in props_by_id:
        members[find(cid)].append(cid)
    groups: list[DedupeGroup] = []
    for ids in members.values():
        if len(ids) < 2:
            continue
        reasons = sorted({r for pair, rs in edges.items() if pair <= set(ids) for r in rs})
        high = any(r in ("same e-mail", "same phone") for r in reasons)
        ordered = sorted(
            ids,
            key=lambda i: (
                -_filled(props_by_id[i]),
                str(props_by_id[i].get("createdate") or ""),
                int(i) if i.isdigit() else i,
            ),
        )
        groups.append(
            DedupeGroup(
                primary_id=ordered[0],
                secondary_ids=ordered[1:],
                reasons=reasons,
                confidence="high" if high else "medium",
                records={i: {k: props_by_id[i].get(k) for k in COMPARED} for i in ordered},
            )
        )
    return sorted(groups, key=lambda g: (g.confidence != "high", g.primary_id))


def restorable(properties: dict[str, Any]) -> dict[str, Any]:
    """Properties that can be written back through the API (read-only ones dropped)."""
    return {k: v for k, v in properties.items() if k not in READ_ONLY and v not in (None, "")}
