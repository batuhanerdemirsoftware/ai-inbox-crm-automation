"""Shared web plumbing for the three UIs: security headers, body limits, templates, static."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, select_autoescape

HERE = Path(__file__).parent
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; object-src 'none'"
    ),
}


def install_basics(
    app: FastAPI, max_body_bytes: int = 256 * 1024, large_bodies: dict[str, int] | None = None
) -> None:
    """Security headers on every response, and a hard request-body limit.

    `large_bodies` raises the limit for named paths (bulk endpoints such as an import).
    """
    large = large_bodies or {}

    @app.middleware("http")
    async def basics(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        length = request.headers.get("content-length")
        limit = large.get(request.url.path, max_body_bytes)
        if length is not None and (not length.isdigit() or int(length) > limit):
            response = Response("request body too large", status_code=413)
        elif length is None and request.headers.get("transfer-encoding"):
            response = Response("Content-Length required", status_code=411)
        else:
            response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def templates(app_dir: Path) -> Jinja2Templates:
    """Templates of one app, falling back to the shared layout and icons."""
    env = Environment(
        loader=ChoiceLoader([FileSystemLoader(app_dir), FileSystemLoader(HERE / "templates")]),
        autoescape=select_autoescape(["html"]),
    )
    return Jinja2Templates(env=env)
