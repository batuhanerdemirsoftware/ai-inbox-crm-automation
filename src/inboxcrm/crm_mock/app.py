"""A HubSpot-compatible mock CRM: the subset of the CRM v3/v4 API the workflows use.

The workflows call this exactly as they would call api.hubapi.com (same paths, bodies and
Bearer-token auth), so switching to a real HubSpot portal is a base-URL and credential
change. Read-only pages show the records for the demo.
"""

from __future__ import annotations

import hmac
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from inboxcrm import __version__
from inboxcrm.config import CrmMockSettings
from inboxcrm.crm_mock.store import TYPE_IDS, ConflictError, CrmStore, canonical
from inboxcrm.db.engine import make_engine
from inboxcrm.logging import configure_logging, get_logger
from inboxcrm.web import install_basics, templates

log = get_logger(__name__)
TEMPLATES = templates(Path(__file__).parent / "templates")
STAGES = (
    ("appointmentscheduled", "New inquiry"),
    ("qualifiedtobuy", "Qualified"),
    ("presentationscheduled", "Quote sent"),
    ("decisionmakerboughtin", "Negotiation"),
    ("closedwon", "Won"),
)


class Faults:
    """Fault injection for resilience tests: fail the next N API calls with a status."""

    def __init__(self) -> None:
        self.remaining = 0
        self.status = 503
        self._lock = threading.Lock()

    def take(self) -> int | None:
        """Return the status to fail this request with, or None."""
        with self._lock:
            if self.remaining <= 0:
                return None
            self.remaining -= 1
            return self.status


class AssocTo(BaseModel):
    """`{"to": {"id": ...}, "types": [...]}` in a create body."""

    to: dict[str, Any]
    types: list[dict[str, Any]] = Field(default_factory=list)


class CreateIn(BaseModel):
    """Create body."""

    properties: dict[str, Any]
    associations: list[AssocTo] = Field(default_factory=list)


class UpdateIn(BaseModel):
    """Update body."""

    properties: dict[str, Any]


class SearchIn(BaseModel):
    """Search body."""

    filterGroups: list[dict[str, Any]] = Field(default_factory=list)  # noqa: N815 - API name
    properties: list[str] = Field(default_factory=list)
    limit: int = Field(default=10, ge=1, le=200)
    after: int = Field(default=0, ge=0)


class UpsertInput(BaseModel):
    """One batch upsert input."""

    idProperty: str  # noqa: N815 - API name
    id: str
    properties: dict[str, Any] = Field(default_factory=dict)


class UpsertIn(BaseModel):
    """Batch upsert body."""

    inputs: list[UpsertInput] = Field(min_length=1, max_length=100)


class MergeIn(BaseModel):
    """Merge body."""

    primaryObjectId: str  # noqa: N815 - API name
    objectIdToMerge: str  # noqa: N815 - API name


class FaultIn(BaseModel):
    """Fail the next `count` API calls with `status`."""

    count: int = Field(ge=0, le=100)
    status: int = Field(default=503, ge=400, le=599)


def _type(object_type: str) -> str:
    try:
        return canonical(object_type)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="unknown object type") from exc


def _id(value: str) -> int:
    if not value.isdigit():
        raise HTTPException(status_code=404, detail="not found")
    return int(value)


def create_app(settings: CrmMockSettings | None = None) -> FastAPI:
    """Build the mock CRM app."""
    s = settings or CrmMockSettings()
    configure_logging(s.log_level, s.log_format)
    store = CrmStore(make_engine(s.database_url))
    store.create_schema()
    faults = Faults()
    app = FastAPI(
        title="Mock CRM (HubSpot-compatible)",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    install_basics(app, max_body_bytes=4 * 1024 * 1024)
    token = s.crm_mock_token.get_secret_value()

    def auth(authorization: Annotated[str, Header()] = "") -> None:
        if not token or not hmac.compare_digest(authorization, f"Bearer {token}"):
            raise HTTPException(status_code=401, detail="Authentication credentials not found.")

    @app.middleware("http")
    async def inject_faults(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path.startswith("/crm/"):
            status = faults.take()
            if status is not None:
                log.info("crm.fault_injected", status=status, path=request.url.path)
                return JSONResponse(
                    {"status": "error", "message": "injected fault"}, status_code=status
                )
        return await call_next(request)

    @app.exception_handler(ConflictError)
    def conflict(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(
            {"status": "error", "message": str(exc), "category": "CONFLICT"}, status_code=409
        )

    @app.exception_handler(LookupError)
    def missing(_: Request, exc: LookupError) -> JSONResponse:
        return JSONResponse({"status": "error", "message": str(exc)}, status_code=404)

    api = [Depends(auth)]

    @app.get("/health")
    def health() -> JSONResponse:
        with store.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return JSONResponse({"status": "ok", "objects": store.counts()})

    def _render(row: Any, props: str | None, assoc: str | None) -> dict[str, Any]:
        return store.to_api(
            row,
            [p for p in (props or "").split(",") if p] or None,
            [a for a in (assoc or "").split(",") if a] or None,
        )

    @app.post("/crm/v3/objects/{object_type}/search", dependencies=api)
    def search(object_type: str, body: SearchIn) -> dict[str, Any]:
        t = _type(object_type)
        try:
            rows, total = store.search(t, body.filterGroups, body.limit, body.after)
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        out: dict[str, Any] = {
            "total": total,
            "results": [store.to_api(r, body.properties or None) for r in rows],
        }
        if body.after + len(rows) < total:
            out["paging"] = {"next": {"after": str(body.after + len(rows))}}
        return out

    @app.post("/crm/v3/objects/{object_type}/batch/upsert", dependencies=api)
    def batch_upsert(object_type: str, body: UpsertIn) -> dict[str, Any]:
        t = _type(object_type)
        results = [store.upsert(t, i.idProperty, i.id, i.properties) for i in body.inputs]
        return {
            "status": "COMPLETE",
            "results": [{**store.to_api(r), "new": new} for r, new in results],
        }

    @app.post("/crm/v3/objects/contacts/merge", dependencies=api)
    def merge(body: MergeIn) -> dict[str, Any]:
        try:
            row = store.merge("contacts", _id(body.primaryObjectId), _id(body.objectIdToMerge))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return store.to_api(row)

    @app.post("/crm/v3/objects/{object_type}", status_code=201, dependencies=api)
    def create(object_type: str, body: CreateIn) -> dict[str, Any]:
        t = _type(object_type)
        links: list[tuple[str, int]] = []
        for a in body.associations:
            type_id = a.types[0].get("associationTypeId") if a.types else None
            to_type = next(
                (b for (f, b), tid in TYPE_IDS.items() if f == t and tid == type_id), None
            )
            if to_type is None:
                raise HTTPException(status_code=400, detail="unknown associationTypeId")
            links.append((to_type, _id(str(a.to.get("id", "")))))
        return store.to_api(store.create(t, body.properties, links))

    @app.get("/crm/v3/objects/{object_type}", dependencies=api)
    def list_objects(
        object_type: str,
        limit: int = 10,
        after: str = "0",
        properties: str | None = None,
        associations: str | None = None,
    ) -> dict[str, Any]:
        t = _type(object_type)
        rows, next_after = store.page(t, max(1, min(limit, 100)), _id(after or "0"))
        out: dict[str, Any] = {"results": [_render(r, properties, associations) for r in rows]}
        if next_after is not None:
            out["paging"] = {"next": {"after": str(next_after)}}
        return out

    @app.get("/crm/v3/objects/{object_type}/{object_id}", dependencies=api)
    def get_object(
        object_type: str,
        object_id: str,
        properties: str | None = None,
        associations: str | None = None,
    ) -> dict[str, Any]:
        row = store.get(_type(object_type), _id(object_id))
        if row is None:
            raise HTTPException(status_code=404, detail="resource not found")
        return _render(row, properties, associations)

    @app.patch("/crm/v3/objects/{object_type}/{object_id}", dependencies=api)
    def patch_object(object_type: str, object_id: str, body: UpdateIn) -> dict[str, Any]:
        row = store.update(_type(object_type), _id(object_id), body.properties)
        if row is None:
            raise HTTPException(status_code=404, detail="resource not found")
        return store.to_api(row)

    @app.delete("/crm/v3/objects/{object_type}/{object_id}", status_code=204, dependencies=api)
    def delete_object(object_type: str, object_id: str) -> Response:
        if not store.archive(_type(object_type), _id(object_id)):
            raise HTTPException(status_code=404, detail="resource not found")
        return Response(status_code=204)

    @app.put(
        "/crm/v4/objects/{from_type}/{from_id}/associations/default/{to_type}/{to_id}",
        dependencies=api,
    )
    def associate(from_type: str, from_id: str, to_type: str, to_id: str) -> dict[str, Any]:
        f, t = _type(from_type), _type(to_type)
        store.associate(f, _id(from_id), t, _id(to_id))
        return {"status": "COMPLETE", "results": [{"from": {"id": from_id}, "to": {"id": to_id}}]}

    @app.get("/crm/v4/objects/{from_type}/{from_id}/associations/{to_type}", dependencies=api)
    def get_associations(from_type: str, from_id: str, to_type: str) -> dict[str, Any]:
        f, t = _type(from_type), _type(to_type)
        return {
            "results": [
                {"toObjectId": i, "associationTypes": [{"category": "HUBSPOT_DEFINED"}]}
                for i in store.associated(f, _id(from_id), t)
            ]
        }

    # ------------------------------------------------------------------ mock-only admin
    @app.get("/__admin/state", dependencies=api)
    def state() -> dict[str, Any]:
        return {"counts": store.counts(), "faults_remaining": faults.remaining}

    @app.post("/__admin/reset", dependencies=api)
    def reset() -> dict[str, bool]:
        store.reset()
        return {"ok": True}

    @app.post("/__admin/faults", dependencies=api)
    def set_faults(body: FaultIn) -> dict[str, int]:
        if not s.enable_fault_injection:
            raise HTTPException(status_code=403, detail="fault injection is disabled")
        faults.remaining, faults.status = body.count, body.status
        return {"remaining": faults.remaining}

    # ------------------------------------------------------------------ read-only UI
    @app.get("/", response_class=HTMLResponse)
    def board(request: Request) -> HTMLResponse:
        deals = store.recent("deals", 200)
        notes = store.recent("notes", 12)
        contact_ids = {d.id: store.associated("deals", d.id, "contacts") for d in deals}
        company_ids = {d.id: store.associated("deals", d.id, "companies") for d in deals}
        note_contacts = {n.id: store.associated("notes", n.id, "contacts") for n in notes}
        people = store.by_ids(
            [
                i
                for v in [*contact_ids.values(), *company_ids.values(), *note_contacts.values()]
                for i in v
            ]
        )
        columns = [
            (key, label, [d for d in deals if d.properties.get("dealstage") == key])
            for key, label in STAGES
        ]
        return TEMPLATES.TemplateResponse(
            request,
            "board.html",
            {
                "page": "board",
                "columns": columns,
                "contact_ids": contact_ids,
                "company_ids": company_ids,
                "people": people,
                "notes": notes,
                "note_contacts": note_contacts,
                "counts": store.counts(),
            },
        )

    @app.get("/contacts", response_class=HTMLResponse)
    def contacts(request: Request) -> HTMLResponse:
        rows = store.recent("contacts", 300)
        companies = {r.id: store.associated("contacts", r.id, "companies") for r in rows}
        names = store.by_ids([i for v in companies.values() for i in v])
        return TEMPLATES.TemplateResponse(
            request,
            "contacts.html",
            {
                "page": "contacts",
                "rows": rows,
                "companies": companies,
                "names": names,
                "counts": store.counts(),
            },
        )

    @app.get("/contacts/{contact_id}", response_class=HTMLResponse)
    def contact(request: Request, contact_id: str) -> HTMLResponse:
        row = store.get("contacts", _id(contact_id))
        if row is None:
            raise HTTPException(status_code=404)
        linked = {
            t: list(store.by_ids(store.associated("contacts", row.id, t)).values())
            for t in ("companies", "deals", "notes")
        }
        linked["notes"].sort(key=lambda n: n.created_at, reverse=True)
        return TEMPLATES.TemplateResponse(
            request,
            "contact.html",
            {"page": "contacts", "c": row, "linked": linked, "counts": store.counts()},
        )

    return app
