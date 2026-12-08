"""ASGI app of the ops service: API for n8n, Slack interactions, console, health."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware

from inboxcrm import __version__
from inboxcrm.config import OpsSettings
from inboxcrm.db.engine import make_engine
from inboxcrm.logging import configure_logging
from inboxcrm.ops import api, console
from inboxcrm.ops.n8n import N8nClient
from inboxcrm.ops.store import Store
from inboxcrm.ops.triage.llm.base import Provider
from inboxcrm.ops.triage.llm.factory import make_provider
from inboxcrm.web import install_basics


def create_app(
    settings: OpsSettings | None = None,
    provider: Provider | None = None,
    n8n: N8nClient | None = None,
) -> FastAPI:
    """Build the app; tests inject settings, a provider and an n8n client."""
    s = settings or OpsSettings()
    configure_logging(s.log_level, s.log_format)
    if not s.session_secret.get_secret_value():
        raise RuntimeError("SESSION_SECRET must be set")
    store = Store(make_engine(s.database_url))
    app = FastAPI(
        title="Inbox automation ops API",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.services = api.Services(
        settings=s,
        store=store,
        provider=provider or make_provider(s),
        n8n=n8n or N8nClient(s.n8n_internal_url, s.n8n_webhook_token.get_secret_value()),
    )
    # Bulk endpoints: a full CRM contact export (dedupe) and a 5,000-row spreadsheet.
    bulk = 16 * 1024 * 1024
    install_basics(app, large_bodies={"/v1/dedupe/plan": bulk, "/v1/imports/validate": bulk})
    app.add_middleware(
        SessionMiddleware,
        secret_key=s.session_secret.get_secret_value(),
        session_cookie="ops_session",
        same_site="strict",
        https_only=s.console_secure_cookie,
        max_age=8 * 3600,
    )

    @app.exception_handler(console.LoginRequiredError)
    def to_login(_: Request, __: console.LoginRequiredError) -> Response:
        return RedirectResponse("/login", status_code=303)

    @app.get("/health")
    def health() -> JSONResponse:
        try:
            with store.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503)
        return JSONResponse(
            {"status": "ok", "version": __version__, "llm_provider": s.llm_provider}
        )

    app.include_router(api.router)
    app.include_router(api.slack_router)
    app.include_router(console.router)
    return app
