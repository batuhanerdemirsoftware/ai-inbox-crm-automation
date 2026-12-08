"""Find duplicate CRM contacts and plan merges (pure logic; the workflow does the API calls).

High-confidence links: the same normalised e-mail (case and `+tag` ignored), or the same
normalised phone number *and* the same last name (a shared switchboard number alone does not
make two people one). Medium-confidence links: the same phone alone, or the same full name at
the same e-mail domain. Merge groups are built from high-confidence links only, so a medium
link can never pull a contact into an automatic merge; medium groups are listed for a person
to review. The record with the most filled fields (then the oldest) is kept as primary.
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


def _last(props: dict[str, Any]) -> str:
    return re.sub(r"[^a-z]", "", str(props.get("lastname") or "").lower())


def _components(ids: list[str], pairs: dict[frozenset[str], set[str]]) -> list[list[str]]:
    parent = {i: i for i in ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for pair in pairs:
        a, b = sorted(pair)
        parent[find(b)] = find(a)
    members: dict[str, list[str]] = defaultdict(list)
    for i in ids:
        members[find(i)].append(i)
    return [m for m in members.values() if len(m) > 1]


def plan(contacts: list[dict[str, Any]]) -> list[DedupeGroup]:
    """Group duplicate contacts. `contacts` are HubSpot API objects (`id`, `properties`)."""
    props_by_id = {str(c["id"]): dict(c.get("properties") or {}) for c in contacts}
    ids = list(props_by_id)
    by_key: dict[tuple[str, str], list[str]] = defaultdict(list)
    for cid, props in props_by_id.items():
        for kind, key in (
            ("same e-mail", email_key(props.get("email"))),
            ("same phone", phone_key(props.get("phone"))),
            ("same name and domain", name_key(props)),
        ):
            if key:
                by_key[(kind, key)].append(cid)
    high: dict[frozenset[str], set[str]] = defaultdict(set)
    medium: dict[frozenset[str], set[str]] = defaultdict(set)
    for (kind, _), members in by_key.items():
        for i, a in enumerate(members):
            for b in members[i + 1 :]:
                pair = frozenset((a, b))
                strong = kind == "same e-mail" or (
                    kind == "same phone"
                    and _last(props_by_id[a])
                    and _last(props_by_id[a]) == _last(props_by_id[b])
                )
                (high if strong else medium)[pair].add(kind)

    edges: dict[frozenset[str], set[str]] = defaultdict(set)
    for links in (high, medium):
        for pair, kinds in links.items():
            edges[pair] |= kinds
    groups: list[DedupeGroup] = []
    merged_sets: list[set[str]] = []
    for members in _components(ids, high):
        merged_sets.append(set(members))
        groups.append(_group(members, edges, "high", props_by_id))
    for members in _components(ids, edges):
        # A medium group is worth a look only if a medium link crosses high groups.
        if any(set(members) <= m for m in merged_sets):
            continue
        groups.append(_group(members, edges, "medium", props_by_id))
    return sorted(groups, key=lambda g: (g.confidence != "high", g.primary_id))


def _group(
    ids: list[str],
    edges: dict[frozenset[str], set[str]],
    confidence: Confidence,
    props_by_id: dict[str, dict[str, Any]],
) -> DedupeGroup:
    members = set(ids)
    reasons = sorted({r for pair, rs in edges.items() if pair <= members for r in rs})
    ordered = sorted(
        ids,
        key=lambda i: (
            -_filled(props_by_id[i]),
            str(props_by_id[i].get("createdate") or ""),
            int(i) if i.isdigit() else i,
        ),
    )
    return DedupeGroup(
        primary_id=ordered[0],
        secondary_ids=ordered[1:],
        reasons=reasons,
        confidence=confidence,
        records={i: {k: props_by_id[i].get(k) for k in COMPARED} for i in ordered},
    )


def restorable(properties: dict[str, Any]) -> dict[str, Any]:
    """Properties that can be written back through the API (read-only ones dropped)."""
    return {k: v for k, v in properties.items() if k not in READ_ONLY and v not in (None, "")}
