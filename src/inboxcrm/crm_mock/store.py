"""Storage of the mock CRM: HubSpot-style objects with JSON properties and associations."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Engine,
    Index,
    MetaData,
    Sequence,
    Table,
    Text,
    and_,
    delete,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert

SCHEMA = "crm"
metadata = MetaData(schema=SCHEMA)
ids = Sequence("object_ids", start=100001, metadata=metadata)
objects = Table(
    "objects",
    metadata,
    Column("id", BigInteger, ids, primary_key=True, server_default=ids.next_value()),
    Column("type", Text, nullable=False),
    Column("properties", JSONB, nullable=False),
    Column("archived", Boolean, nullable=False, server_default="false"),
    Column("merged_into", BigInteger),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
# Like HubSpot, a live contact's e-mail is unique (case-insensitive).
Index(
    "contacts_email_unique",
    objects.c.type,
    func.lower(objects.c.properties["email"].astext),
    unique=True,
    postgresql_where=and_(objects.c.type == "contacts", objects.c.archived.is_(False)),
)
associations = Table(
    "associations",
    metadata,
    Column("from_type", Text, primary_key=True),
    Column("from_id", BigInteger, primary_key=True),
    Column("to_type", Text, primary_key=True),
    Column("to_id", BigInteger, primary_key=True),
    Column("type_id", BigInteger, nullable=False),
)
TYPES = ("contacts", "companies", "deals", "notes")
# HubSpot default association type ids (from -> to).
TYPE_IDS = {
    ("contacts", "companies"): 279,
    ("companies", "contacts"): 280,
    ("deals", "contacts"): 3,
    ("contacts", "deals"): 4,
    ("deals", "companies"): 341,
    ("companies", "deals"): 342,
    ("notes", "contacts"): 202,
    ("contacts", "notes"): 201,
    ("notes", "deals"): 214,
    ("deals", "notes"): 213,
    ("notes", "companies"): 190,
    ("companies", "notes"): 189,
}


class ConflictError(Exception):
    """A contact with this e-mail exists (HubSpot answers 409 with the existing id)."""

    def __init__(self, existing_id: int) -> None:
        super().__init__(f"Contact already exists. Existing ID: {existing_id}")
        self.existing_id = existing_id


def canonical(object_type: str) -> str:
    """'contact' / 'CONTACTS' / '0-1' -> 'contacts'."""
    aliases = {"0-1": "contacts", "0-2": "companies", "0-3": "deals", "0-46": "notes"}
    t = aliases.get(object_type, object_type.lower())
    t = t if t.endswith("s") else ("companies" if t == "company" else f"{t}s")
    if t not in TYPES:
        raise KeyError(object_type)
    return t


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _clean(props: dict[str, Any]) -> dict[str, str]:
    return {str(k): ("" if v is None else str(v)) for k, v in props.items()}


class CrmStore:
    """Persistence plus HubSpot-like semantics (unique e-mail, merge, associations)."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def create_schema(self) -> None:
        """Create the mock's tables (the mock owns its schema; no migrations needed)."""
        metadata.create_all(self.engine)

    # ------------------------------------------------------------------ objects
    def to_api(
        self, row: Any, wanted: list[str] | None = None, assoc: list[str] | None = None
    ) -> dict[str, Any]:
        """Render a row the way the HubSpot API does."""
        props: dict[str, Any] = dict(row.properties)
        props.update(
            hs_object_id=str(row.id),
            createdate=_iso(row.created_at),
            lastmodifieddate=_iso(row.updated_at),
        )
        if wanted:
            base = {"hs_object_id", "createdate", "lastmodifieddate"}
            props = {k: props.get(k) for k in set(wanted) | base}
        out: dict[str, Any] = {
            "id": str(row.id),
            "properties": props,
            "createdAt": _iso(row.created_at),
            "updatedAt": _iso(row.updated_at),
            "archived": bool(row.archived),
        }
        if assoc:
            links: dict[str, Any] = {}
            for to_type in assoc:
                found = self.associated(row.type, row.id, canonical(to_type))
                if found:
                    links[canonical(to_type)] = {
                        "results": [
                            {"id": str(i), "type": f"{row.type[:-1]}_to_{canonical(to_type)[:-1]}"}
                            for i in found
                        ]
                    }
            out["associations"] = links
        return out

    def get(self, object_type: str, object_id: int, archived: bool = False) -> Any | None:
        """One live object (or archived, if asked)."""
        with self.engine.connect() as conn:
            return conn.execute(
                select(objects).where(
                    objects.c.id == object_id,
                    objects.c.type == object_type,
                    objects.c.archived.is_(archived),
                )
            ).first()

    def _email_owner(self, conn: Any, email: str, exclude: int | None = None) -> int | None:
        query = select(objects.c.id).where(
            objects.c.type == "contacts",
            objects.c.archived.is_(False),
            # Like HubSpot: an e-mail is taken if it is a contact's primary *or* secondary one.
            or_(
                func.lower(objects.c.properties["email"].astext) == email.lower(),
                func.lower(
                    func.concat(";", objects.c.properties["hs_additional_emails"].astext, ";")
                ).contains(f";{email.lower()};"),
            ),
        )
        if exclude is not None:
            query = query.where(objects.c.id != exclude)
        found: int | None = conn.execute(query).scalar()
        return found

    def create(
        self,
        object_type: str,
        properties: dict[str, Any],
        links: list[tuple[str, int]] | None = None,
    ) -> Any:
        """Create an object, optionally associated to others in the same call."""
        props = _clean(properties)
        with self.engine.begin() as conn:
            if object_type == "contacts" and props.get("email"):
                existing = self._email_owner(conn, props["email"])
                if existing:
                    raise ConflictError(existing)
            row = conn.execute(
                insert(objects).values(type=object_type, properties=props).returning(objects)
            ).one()
            for to_type, to_id in links or []:
                self._associate(conn, object_type, row.id, to_type, to_id)
        return row

    def update(self, object_type: str, object_id: int, properties: dict[str, Any]) -> Any | None:
        """Merge properties into the object (an empty string clears a property)."""
        props = _clean(properties)
        with self.engine.begin() as conn:
            if object_type == "contacts" and props.get("email"):
                existing = self._email_owner(conn, props["email"], exclude=object_id)
                if existing:
                    raise ConflictError(existing)
            row = conn.execute(
                update(objects)
                .where(
                    objects.c.id == object_id,
                    objects.c.type == object_type,
                    objects.c.archived.is_(False),
                )
                .values(properties=objects.c.properties.op("||")(props), updated_at=func.now())
                .returning(objects)
            ).first()
        return row

    def archive(self, object_type: str, object_id: int) -> bool:
        """Soft-delete, like HubSpot's DELETE."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(objects)
                .where(objects.c.id == object_id, objects.c.type == object_type)
                .values(archived=True, updated_at=func.now())
                .returning(objects.c.id)
            ).first()
        return row is not None

    def page(self, object_type: str, limit: int, after: int) -> tuple[list[Any], int | None]:
        """Page through live objects by id."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(objects)
                .where(
                    objects.c.type == object_type,
                    objects.c.archived.is_(False),
                    objects.c.id > after,
                )
                .order_by(objects.c.id)
                .limit(limit + 1)
            ).all()
        more = len(rows) > limit
        kept = list(rows[:limit])
        return kept, (kept[-1].id if more and kept else None)

    def search(
        self, object_type: str, filter_groups: list[dict[str, Any]], limit: int, after: int
    ) -> tuple[list[Any], int]:
        """FilterGroups are OR-ed, filters within a group AND-ed (HubSpot semantics)."""
        groups = []
        for group in filter_groups:
            conds = []
            for f in group.get("filters", []):
                prop = objects.c.properties[f["propertyName"]].astext
                op = f.get("operator", "EQ")
                value = str(f.get("value", ""))
                if op == "EQ":
                    conds.append(func.lower(prop) == value.lower())
                elif op == "NEQ":
                    conds.append(or_(prop.is_(None), func.lower(prop) != value.lower()))
                elif op == "HAS_PROPERTY":
                    conds.append(and_(prop.is_not(None), prop != ""))
                elif op == "NOT_HAS_PROPERTY":
                    conds.append(or_(prop.is_(None), prop == ""))
                elif op == "CONTAINS_TOKEN":
                    conds.append(func.lower(prop).contains(value.lower().strip("*")))
                else:
                    raise ValueError(f"unsupported operator {op}")
            groups.append(and_(*conds) if conds else text("true"))
        where = [objects.c.type == object_type, objects.c.archived.is_(False)]
        if groups:
            where.append(or_(*groups))
        with self.engine.connect() as conn:
            total = conn.execute(select(func.count()).where(*where)).scalar_one()
            rows = conn.execute(
                select(objects).where(*where).order_by(objects.c.id).offset(after).limit(limit)
            ).all()
        return list(rows), int(total)

    def upsert(
        self, object_type: str, id_property: str, value: str, props: dict[str, Any]
    ) -> tuple[Any, bool]:
        """Update the object whose `id_property` equals `value`, else create it.

        Returns the row and whether it is new. Serialised per value with an advisory
        lock, so a race cannot create a duplicate (HubSpot batch-upsert semantics).
        """
        with self.engine.begin() as conn:
            conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                {"k": f"{object_type}:{id_property}:{value.lower()}"},
            )
            found = conn.execute(
                select(objects.c.id).where(
                    objects.c.type == object_type,
                    objects.c.archived.is_(False),
                    func.lower(objects.c.properties[id_property].astext) == value.lower(),
                )
            ).scalar()
            merged = _clean({**props, id_property: value})
            if found:
                row = conn.execute(
                    update(objects)
                    .where(objects.c.id == found)
                    .values(properties=objects.c.properties.op("||")(merged), updated_at=func.now())
                    .returning(objects)
                ).one()
                return row, False
            row = conn.execute(
                insert(objects).values(type=object_type, properties=merged).returning(objects)
            ).one()
            return row, True

    # ------------------------------------------------------------------ associations
    def _associate(self, conn: Any, from_type: str, from_id: int, to_type: str, to_id: int) -> None:
        exists = conn.execute(
            select(objects.c.id).where(
                objects.c.id == to_id, objects.c.type == to_type, objects.c.archived.is_(False)
            )
        ).first()
        if not exists:
            raise LookupError(f"{to_type} {to_id} not found")
        for a, a_id, b, b_id in (
            (from_type, from_id, to_type, to_id),
            (to_type, to_id, from_type, from_id),
        ):
            conn.execute(
                pg_insert(associations)
                .values(
                    from_type=a,
                    from_id=a_id,
                    to_type=b,
                    to_id=b_id,
                    type_id=TYPE_IDS.get((a, b), 0),
                )
                .on_conflict_do_nothing()
            )

    def associate(self, from_type: str, from_id: int, to_type: str, to_id: int) -> None:
        """Create the default association in both directions (idempotent)."""
        with self.engine.begin() as conn:
            if not conn.execute(
                select(objects.c.id).where(objects.c.id == from_id, objects.c.type == from_type)
            ).first():
                raise LookupError(f"{from_type} {from_id} not found")
            self._associate(conn, from_type, from_id, to_type, to_id)

    def associated(self, from_type: str, from_id: int, to_type: str) -> list[int]:
        """Ids of live objects of `to_type` associated with this object."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(associations.c.to_id)
                .join(objects, objects.c.id == associations.c.to_id)
                .where(
                    associations.c.from_type == from_type,
                    associations.c.from_id == from_id,
                    associations.c.to_type == to_type,
                    objects.c.archived.is_(False),
                )
                .order_by(associations.c.to_id)
            ).all()
        return [r.to_id for r in rows]

    # ------------------------------------------------------------------ merge
    def merge(self, object_type: str, primary_id: int, merged_id: int) -> Any:
        """Merge `merged_id` into `primary_id`.

        The primary keeps its values and gains the other's where it has none;
        associations move over; the other is archived.
        """
        if primary_id == merged_id:
            raise ValueError("cannot merge an object into itself")
        with self.engine.begin() as conn:
            rows = {
                r.id: r
                for r in conn.execute(
                    select(objects)
                    .where(
                        objects.c.id.in_((primary_id, merged_id)),
                        objects.c.type == object_type,
                        objects.c.archived.is_(False),
                    )
                    .with_for_update()
                ).all()
            }
            if len(rows) != 2:
                raise LookupError("both objects must exist and be live")
            primary, other = rows[primary_id], rows[merged_id]
            props = {k: v for k, v in other.properties.items() if v and k != "email"}
            props.update({k: v for k, v in primary.properties.items() if v})
            previous = [
                p for p in str(primary.properties.get("hs_merged_object_ids", "")).split(";") if p
            ]
            props["hs_merged_object_ids"] = ";".join([*previous, str(merged_id)])
            if other.properties.get("email"):
                extra = [
                    e
                    for e in str(primary.properties.get("hs_additional_emails", "")).split(";")
                    if e
                ]
                props["hs_additional_emails"] = ";".join([*extra, other.properties["email"]])
            conn.execute(
                update(objects)
                .where(objects.c.id == merged_id)
                .values(archived=True, merged_into=primary_id, updated_at=func.now())
            )
            for link in conn.execute(
                select(associations).where(
                    associations.c.from_type == object_type, associations.c.from_id == merged_id
                )
            ).all():
                self._associate(conn, object_type, primary_id, link.to_type, link.to_id)
            conn.execute(
                delete(associations).where(
                    or_(
                        and_(
                            associations.c.from_type == object_type,
                            associations.c.from_id == merged_id,
                        ),
                        and_(
                            associations.c.to_type == object_type, associations.c.to_id == merged_id
                        ),
                    )
                )
            )
            return conn.execute(
                update(objects)
                .where(objects.c.id == primary_id)
                .values(properties=props, updated_at=func.now())
                .returning(objects)
            ).one()

    # ------------------------------------------------------------------ admin
    def reset(self) -> None:
        """Delete everything (test and demo use only)."""
        with self.engine.begin() as conn:
            conn.execute(delete(associations))
            conn.execute(delete(objects))

    def counts(self) -> dict[str, int]:
        """Live objects per type."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(objects.c.type, func.count())
                .where(objects.c.archived.is_(False))
                .group_by(objects.c.type)
            ).all()
        return dict.fromkeys(TYPES, 0) | {r[0]: int(r[1]) for r in rows}

    def recent(self, object_type: str, limit: int = 100) -> list[Any]:
        """Newest live objects of a type (for the UI)."""
        with self.engine.connect() as conn:
            return list(
                conn.execute(
                    select(objects)
                    .where(objects.c.type == object_type, objects.c.archived.is_(False))
                    .order_by(objects.c.updated_at.desc(), objects.c.id.desc())
                    .limit(limit)
                ).all()
            )

    def by_ids(self, object_ids: list[int]) -> dict[int, Any]:
        """Objects by id (live or not), for joining in the UI."""
        if not object_ids:
            return {}
        with self.engine.connect() as conn:
            return {
                r.id: r
                for r in conn.execute(select(objects).where(objects.c.id.in_(object_ids))).all()
            }
