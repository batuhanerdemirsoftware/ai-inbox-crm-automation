"""The ops console: what the automation did today, failures, dedupe runs, imports, audit."""

from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from inboxcrm.ops.api import Svc
from inboxcrm.ops.n8n import N8nError
from inboxcrm.web import templates

TEMPLATES = templates(Path(__file__).parent / "templates")
router = APIRouter()
CATEGORY_ORDER = ("lead", "support", "invoice", "needs_review", "spam")
STATUS_CHIP = {
    "sent": "ok",
    "crm_synced": "info",
    "triaged": "info",
    "awaiting_approval": "signal",
    "claimed": "info",
    "rejected": "warn",
    "expired": "warn",
    "spam": "",
    "failed": "bad",
    "send_failed": "bad",
    "needs_manual_check": "bad",
    "pending": "signal",
    "retrying": "info",
    "resolved": "ok",
    "abandoned": "bad",
    "manual": "bad",
}


class LoginThrottle:
    """At most 5 failed logins per client per 5 minutes (in memory)."""

    def __init__(self, limit: int = 5, window: float = 300.0) -> None:
        self.limit, self.window = limit, window
        self._fails: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        """Tell whether this client has used up its attempts."""
        with self._lock:
            q = self._fails.setdefault(key, deque())
            while q and q[0] < time.monotonic() - self.window:
                q.popleft()
            return len(q) >= self.limit

    def fail(self, key: str) -> None:
        """Record a failed attempt."""
        with self._lock:
            self._fails.setdefault(key, deque()).append(time.monotonic())


THROTTLE = LoginThrottle()


class LoginRequiredError(Exception):
    """Raised by `user`; the app turns it into a redirect to /login."""


def user(request: Request) -> str:
    """Return the logged-in console user, or redirect to the login page."""
    name = request.session.get("user")
    if not name:
        raise LoginRequiredError
    return str(name)


User = Annotated[str, Depends(user)]


def csrf_token(request: Request) -> str:
    """Per-session token that every console form posts back."""
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        request.session["csrf"] = token
    return str(token)


def check_csrf(request: Request, token: str) -> None:
    """Reject a form post without the session's token."""
    if not hmac.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(status_code=403, detail="invalid form token")


def _render(request: Request, name: str, svc: Svc, **context: Any) -> HTMLResponse:
    context.setdefault("open_dead_letters", svc.store.open_dead_letter_count())
    return TEMPLATES.TemplateResponse(
        request,
        name,
        {
            "csrf": csrf_token(request),
            "user": request.session.get("user"),
            "chip": STATUS_CHIP,
            "n8n_url": svc.settings.public_n8n_url,
            "now": datetime.now(UTC),
            **context,
        },
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, svc: Svc) -> HTMLResponse:
    """Show the login form."""
    return TEMPLATES.TemplateResponse(
        request, "login.html", {"csrf": csrf_token(request), "error": None}
    )


@router.post("/login", response_model=None)
def login(
    request: Request,
    svc: Svc,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    csrf: Annotated[str, Form()],
) -> Response:
    """Check credentials in constant time; throttle repeated failures."""
    check_csrf(request, csrf)
    client = request.client.host if request.client else "unknown"
    s = svc.settings
    if THROTTLE.blocked(client):
        error = "Too many attempts. Wait a few minutes."
    elif (
        hmac.compare_digest(username, s.console_username)
        and hmac.compare_digest(password, s.console_password.get_secret_value())
        and s.console_password.get_secret_value()
    ):
        request.session.clear()
        request.session["user"] = username
        svc.store.audit("console.login", username, None)
        return RedirectResponse("/", status_code=303)
    else:
        THROTTLE.fail(client)
        error = "Wrong username or password."
    return TEMPLATES.TemplateResponse(
        request, "login.html", {"csrf": csrf_token(request), "error": error}, status_code=401
    )


@router.post("/logout")
def logout(request: Request, csrf: Annotated[str, Form()]) -> RedirectResponse:
    """End the session."""
    check_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/", response_class=HTMLResponse)
def overview(request: Request, svc: Svc, who: User) -> HTMLResponse:
    """Today's numbers, the category mix and the newest e-mails."""
    today = datetime.now(UTC).date()
    data = svc.store.digest(today)
    total = sum(data["by_category"].values()) or 1
    mix = [
        (c, data["by_category"].get(c, 0), 100 * data["by_category"].get(c, 0) / total)
        for c in CATEGORY_ORDER
    ]
    return _render(
        request,
        "overview.html",
        svc,
        page="overview",
        digest=data,
        mix=mix,
        messages=svc.store.recent_messages(40),
    )


@router.get("/dead-letters", response_class=HTMLResponse)
def dead_letters(request: Request, svc: Svc, who: User) -> HTMLResponse:
    """Failed executions, their retry schedule and what was given up on."""
    return _render(
        request,
        "dead_letters.html",
        svc,
        page="dead",
        rows=svc.store.list_rows("dead_letters"),
    )


@router.post("/dead-letters/{dl_id}/retry")
def retry(
    request: Request, dl_id: int, svc: Svc, who: User, csrf: Annotated[str, Form()]
) -> RedirectResponse:
    """Re-drive one dead letter at the next scheduler tick."""
    check_csrf(request, csrf)
    if svc.store.retry_now(dl_id):
        svc.store.audit("dead_letter.retry_now", who, str(dl_id))
    return RedirectResponse("/dead-letters", status_code=303)


@router.get("/dedupe", response_class=HTMLResponse)
def dedupe_runs(request: Request, svc: Svc, who: User) -> HTMLResponse:
    """Dedupe runs (dry runs and merges)."""
    return _render(
        request,
        "dedupe.html",
        svc,
        page="dedupe",
        runs=svc.store.list_rows("dedupe_runs"),
        flash=request.query_params.get("flash"),
    )


@router.get("/dedupe/{run_id}", response_class=HTMLResponse)
def dedupe_run(request: Request, run_id: int, svc: Svc, who: User) -> HTMLResponse:
    """One run: every group, why it matched, which record is kept, what was undone."""
    run = svc.store.get_row("dedupe_runs", run_id)
    if run is None:
        raise HTTPException(status_code=404)
    undo = svc.store.run_undo_rows(run_id)
    return _render(
        request,
        "dedupe_run.html",
        svc,
        page="dedupe",
        run=run,
        undo=undo,
        can_undo=any(u["applied"] and not u["undone_at"] for u in undo),
    )


@router.post("/dedupe/start")
def dedupe_start(
    request: Request,
    svc: Svc,
    who: User,
    mode: Annotated[str, Form()],
    csrf: Annotated[str, Form()],
) -> RedirectResponse:
    """Start the dedupe workflow in n8n (dry run or apply)."""
    check_csrf(request, csrf)
    if mode not in ("dry_run", "apply"):
        raise HTTPException(status_code=400)
    try:
        svc.n8n.webhook("crm-dedupe", {"mode": mode, "requested_by": who})
    except N8nError:
        return RedirectResponse("/dedupe?flash=n8n-unavailable", status_code=303)
    svc.store.audit("dedupe.started", who, None, mode=mode)
    return RedirectResponse("/dedupe?flash=started", status_code=303)


@router.post("/dedupe/{run_id}/undo")
def dedupe_undo(
    request: Request, run_id: int, svc: Svc, who: User, csrf: Annotated[str, Form()]
) -> RedirectResponse:
    """Start the undo workflow for a run."""
    check_csrf(request, csrf)
    try:
        svc.n8n.webhook("crm-dedupe-undo", {"run_id": run_id, "requested_by": who})
    except N8nError:
        return RedirectResponse("/dedupe?flash=n8n-unavailable", status_code=303)
    svc.store.audit("dedupe.undo_started", who, str(run_id))
    return RedirectResponse(f"/dedupe/{run_id}", status_code=303)


@router.get("/imports", response_class=HTMLResponse)
def import_list(request: Request, svc: Svc, who: User) -> HTMLResponse:
    """Spreadsheet imports and their validation results."""
    return _render(
        request, "imports.html", svc, page="imports", rows=svc.store.list_rows("imports")
    )


@router.get("/imports/{import_id}", response_class=HTMLResponse)
def import_detail(request: Request, import_id: int, svc: Svc, who: User) -> HTMLResponse:
    """One import: rejected rows with reasons."""
    row = svc.store.get_row("imports", import_id)
    if row is None:
        raise HTTPException(status_code=404)
    return _render(request, "import_detail.html", svc, page="imports", imp=row)


@router.get("/audit", response_class=HTMLResponse)
def audit(request: Request, svc: Svc, who: User) -> HTMLResponse:
    """Approvals, denials, rejected Slack requests and console actions."""
    return _render(request, "audit.html", svc, page="audit", rows=svc.store.list_rows("audit_log"))
