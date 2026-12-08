"""The ops API that the n8n workflows call (token-protected) and the Slack interactions endpoint.

n8n does the orchestration and all calls to Gmail, HubSpot and Slack with its own stored
credentials. This service does what n8n is weak at: PII masking, schema-validated LLM
triage, signed-request verification, atomic approval state, dedupe planning, validation.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from inboxcrm.config import OpsSettings
from inboxcrm.logging import get_logger
from inboxcrm.ops import messages as msg
from inboxcrm.ops.csv_intake import validate_rows
from inboxcrm.ops.dedupe import COMPARED, plan, restorable
from inboxcrm.ops.n8n import AlreadyResumedError, N8nClient, N8nError
from inboxcrm.ops.slack import (
    SignatureError,
    approval_message,
    editor_view,
    outcome_message,
    parse_interaction,
    verify,
)
from inboxcrm.ops.store import Store
from inboxcrm.ops.triage.drafts import STUB
from inboxcrm.ops.triage.llm.base import Provider
from inboxcrm.ops.triage.pipeline import TriageOptions, mask_email, triage
from inboxcrm.ops.triage.prompt import build_prompt
from inboxcrm.ops.triage.schema import InboundEmail, Strict, TriageResult

log = get_logger(__name__)


class Services:
    """Everything a request handler needs, built once at startup."""

    def __init__(
        self, settings: OpsSettings, store: Store, provider: Provider, n8n: N8nClient
    ) -> None:
        self.settings = settings
        self.store = store
        self.provider = provider
        self.n8n = n8n


def services(request: Request) -> Services:
    """FastAPI dependency: the app's services."""
    svc: Services = request.app.state.services
    return svc


Svc = Annotated[Services, Depends(services)]


def require_token(svc: Svc, x_api_key: Annotated[str, Header()] = "") -> None:
    """n8n authenticates with a header credential; compare in constant time."""
    expected = svc.settings.ops_api_token.get_secret_value()
    if not expected or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="invalid API token")


router = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])
slack_router = APIRouter()


# ---------------------------------------------------------------- request models
class ClaimIn(Strict):
    """An e-mail to claim, and the n8n execution that will process it."""

    email: InboundEmail
    execution_id: str | None = None


class TriageIn(Strict):
    """An e-mail to triage."""

    email: InboundEmail


class MessageUpdate(Strict):
    """Status and CRM ids reported back by the workflow."""

    message_id: str
    status: (
        Literal["crm_synced", "sent", "rejected", "expired", "send_failed", "needs_manual_check"]
        | None
    ) = None
    crm_contact_id: str | None = None
    crm_company_id: str | None = None
    crm_deal_id: str | None = None
    crm_note_id: str | None = None


class MessageRef(Strict):
    """Just the Message-ID."""

    message_id: str


class ApprovalIn(Strict):
    """Register an approval; `resume_url` is the waiting execution's `$execution.resumeUrl`."""

    message_id: str
    resume_url: str


class ApprovalPosted(Strict):
    """Where the approval card landed."""

    approval_id: str
    channel: str
    ts: str


class OutcomeIn(Strict):
    """What happened after the decision."""

    approval_id: str
    outcome: Literal["sent", "rejected", "expired", "failed", "already_sent"]


class FailureIn(Strict):
    """What n8n's Error Trigger reports."""

    workflow: str = Field(max_length=200)
    node: str | None = Field(default=None, max_length=200)
    error: str = Field(max_length=5000)
    execution_id: str | None = None


class DedupeIn(Strict):
    """All CRM contacts (with associations) and whether to merge or only report."""

    mode: Literal["dry_run", "apply"]
    contacts: list[dict[str, Any]] = Field(max_length=20_000)


class MergedIn(Strict):
    """A merge that succeeded."""

    run_id: int
    primary_id: str
    merged_id: str


class FinishRunIn(Strict):
    """Close a dedupe run."""

    run_id: int
    status: Literal["applied", "dry_run", "undone", "failed"]


class UndoneIn(Strict):
    """One merge reversed."""

    undo_id: int
    restored_id: str


class ImportIn(Strict):
    """Rows read by n8n's Extract From File node."""

    filename: str = Field(max_length=200)
    rows: list[dict[str, Any]] = Field(max_length=20_000)


class ImportDone(Strict):
    """Result of writing the valid rows."""

    import_id: int
    imported: int
    failed: int


# ---------------------------------------------------------------- e-mail flow
def _config(s: OpsSettings) -> dict[str, str]:
    return {
        "mail_provider": s.mail_provider,
        "crm_base_url": s.crm_base_url.rstrip("/"),
        "chat_base_url": s.chat_base_url.rstrip("/"),
        "approval_channel": s.approval_channel,
        "alerts_channel": s.alerts_channel,
        "reply_from": s.reply_from,
    }


@router.get("/config")
def config(svc: Svc) -> dict[str, str]:
    """Non-secret provider settings for the workflows (n8n blocks env access in nodes)."""
    return _config(svc.settings)


@router.post("/messages/claim")
def claim(body: ClaimIn, svc: Svc) -> dict[str, Any]:
    """Idempotency gate: only the first delivery of a Message-ID is processed."""
    result = svc.store.claim(body.email, body.execution_id)
    log.info("message.claim", claimed=result.claimed, status=result.status, redrive=result.redrive)
    return {
        "claimed": result.claimed,
        "status": result.status,
        "redrive": result.redrive,
        "crm_note_id": result.crm_note_id,
        "config": _config(svc.settings),
    }


@router.post("/triage")
def run_triage(body: TriageIn, svc: Svc) -> TriageResult:
    """Rules, masking, LLM and schema validation; the result is stored and returned."""
    s = svc.settings
    options = TriageOptions(min_confidence=s.min_confidence, website=s.company_website)
    budget = s.llm_daily_token_budget

    def budget_left() -> bool:
        return budget == 0 or svc.store.tokens_used_today() < budget

    result = triage(body.email, svc.provider, options, budget_left=budget_left)
    if svc.store.get_message(result.message_id) is None:
        raise HTTPException(status_code=409, detail="claim the message first")
    svc.store.save_triage(result)
    if result.llm is not None:
        prompt = build_prompt(mask_email(body.email).text)
        digest = hashlib.sha256((prompt.system + prompt.user).encode()).hexdigest()
        outcome = "ok" if result.decided_by == "llm" else "fallback"
        svc.store.record_llm_call(result, digest, outcome)
    log.info(
        "message.triaged",
        category=result.category,
        decided_by=result.decided_by,
        masked=result.masked_entities,
    )
    return result


@router.post("/messages/update")
def update_message(body: MessageUpdate, svc: Svc) -> dict[str, bool]:
    """Record CRM ids and status changes."""
    values = body.model_dump(exclude={"message_id"})
    if not svc.store.update_message(body.message_id, **values):
        raise HTTPException(status_code=404, detail="unknown message")
    return {"ok": True}


@router.post("/messages/send-lock")
def send_lock(body: MessageRef, svc: Svc) -> dict[str, bool]:
    """Grant the send lock once per e-mail: replies go out at most once, even on re-drive."""
    return {"acquired": svc.store.acquire_send_lock(body.message_id)}


# ---------------------------------------------------------------- approvals
def _triage_of(row: dict[str, Any]) -> TriageResult:
    return TriageResult.model_validate(row["triage"])


@router.post("/approvals")
def create_approval(body: ApprovalIn, svc: Svc) -> dict[str, Any]:
    """Create the approval and return the Block Kit card for chat.postMessage."""
    if not svc.n8n.is_resume_url(body.resume_url):
        raise HTTPException(status_code=422, detail="resume_url must point at n8n")
    message = svc.store.get_message(body.message_id)
    if message is None or message["triage"] is None:
        raise HTTPException(status_code=409, detail="triage the message first")
    result = TriageResult.model_validate(message["triage"])
    if result.draft is None:
        raise HTTPException(status_code=422, detail="nothing to approve")
    approval_id = svc.store.create_approval(
        body.message_id, body.resume_url, result.draft.subject, result.draft.body
    )
    text, blocks = approval_message(approval_id, result)
    return {
        "approval_id": approval_id,
        "channel": svc.settings.approval_channel,
        "text": text,
        "blocks": blocks,
        "draft": result.draft.model_dump(),
    }


@router.post("/approvals/posted")
def approval_posted(body: ApprovalPosted, svc: Svc) -> dict[str, bool]:
    """Store channel and message ts of the card."""
    if not svc.store.approval_posted(body.approval_id, body.channel, body.ts):
        raise HTTPException(status_code=404, detail="unknown approval")
    return {"ok": True}


OUTCOME_STATUS = {
    "sent": "sent",
    "rejected": "rejected",
    "expired": "expired",
    "failed": "send_failed",
    "already_sent": "needs_manual_check",
}


@router.post("/approvals/outcome")
def approval_outcome(body: OutcomeIn, svc: Svc) -> dict[str, Any]:
    """Record the outcome and return the updated card for chat.update."""
    if body.outcome == "expired":
        svc.store.decide(body.approval_id, "expired", "system", None)
    row = svc.store.set_outcome(body.approval_id, body.outcome)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown approval")
    approval = svc.store.get_approval(body.approval_id)
    assert approval is not None  # noqa: S101 - just updated in the same request
    svc.store.update_message(approval["message_id"], status=OUTCOME_STATUS[body.outcome])
    decided_by = approval["decided_by"] if approval["decided_by"] != "system" else None
    text, blocks = outcome_message(
        _triage_of(approval), body.outcome, decided_by, approval["final_body"]
    )
    svc.store.audit("approval.outcome", decided_by, body.approval_id, outcome=body.outcome)
    return {
        "channel": approval["channel"],
        "ts": approval["chat_ts"],
        "text": text,
        "blocks": blocks,
    }


@slack_router.post("/slack/interactions")
async def slack_interactions(
    request: Request,
    svc: Svc,
    x_slack_request_timestamp: Annotated[str | None, Header()] = None,
    x_slack_signature: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Approve / Edit / Reject from Slack. Verified, allow-listed, idempotent."""
    s = svc.settings
    body = await request.body()
    try:
        verify(
            s.slack_signing_secret.get_secret_value(),
            x_slack_request_timestamp,
            x_slack_signature,
            body,
            now=time.time(),
            skew=s.slack_max_skew_seconds,
        )
    except SignatureError as exc:
        svc.store.audit("slack.rejected_request", None, None, reason=str(exc))
        return JSONResponse({"error": "invalid signature"}, status_code=401)
    assert x_slack_signature is not None  # noqa: S101 - verify() checked it
    if not svc.store.remember_signature(
        x_slack_signature, timedelta(seconds=2 * s.slack_max_skew_seconds)
    ):
        svc.store.audit("slack.replay", None, None)
        return JSONResponse({"error": "replayed request"}, status_code=401)
    try:
        action = parse_interaction(body)
    except (ValueError, KeyError, TypeError, IndexError):
        return JSONResponse({"error": "unsupported payload"}, status_code=400)
    if action.user_id not in s.approver_ids:
        svc.store.audit("approval.denied", action.user_id, action.approval_id, action=action.action)
        return JSONResponse({"error": "not_an_approver"}, status_code=403)
    approval = svc.store.get_approval(action.approval_id)
    if approval is None:
        return JSONResponse({"error": "unknown approval"}, status_code=404)
    if approval["status"] != "pending":
        return JSONResponse(
            {"error": "already_decided", "status": approval["status"]}, status_code=409
        )
    if action.action == "edit":
        try:
            svc.n8n.webhook(
                "open-reply-editor",
                {
                    "trigger_id": action.trigger_id,
                    "view": editor_view(action.approval_id, approval["draft_body"]),
                },
            )
        except N8nError:
            return JSONResponse({"error": "editor unavailable"}, status_code=503)
        return JSONResponse({})
    status = {"approve": "approved", "reject": "rejected", "submit_edit": "edited"}[action.action]
    final_text = action.text if status == "edited" else approval["draft_body"]
    if status != "rejected" and STUB in (final_text or ""):
        # The "needs a person" placeholder must be replaced before anything is sent.
        return JSONResponse({"error": "write_the_reply_first"}, status_code=422)
    final = (
        action.text
        if status == "edited"
        else approval["draft_body"]
        if status == "approved"
        else None
    )
    decided = svc.store.decide(action.approval_id, status, action.user_id, final)
    if decided is None:
        return JSONResponse({"error": "already_decided"}, status_code=409)
    try:
        svc.n8n.resume(
            decided["resume_url"],
            {
                "approval_id": action.approval_id,
                "decision": status,
                "final_body": final,
                "decided_by": action.user_id,
                "decided_by_name": action.user_name or action.user_id,
            },
        )
    except AlreadyResumedError:
        # An earlier attempt got through; the decision stands and the workflow carries on.
        log.warning("approval.resume_ambiguous")
    except N8nError:
        svc.store.reopen(action.approval_id)
        return JSONResponse({"error": "workflow unavailable, try again"}, status_code=503)
    svc.store.audit(
        "approval.decided",
        action.user_id,
        action.approval_id,
        decision=status,
        edited=status == "edited",
    )
    log.info("approval.decided", decision=status)
    return JSONResponse({"response_action": "clear"} if status == "edited" else {})


# ---------------------------------------------------------------- errors and digest
@router.post("/dead-letters")
def dead_letter(body: FailureIn, svc: Svc) -> dict[str, Any]:
    """Record a failed execution (called by the error workflow)."""
    s = svc.settings
    row = svc.store.record_failure(
        body.workflow,
        body.node,
        body.error,
        body.execution_id,
        s.redrive_base_seconds,
        s.redrive_max_attempts,
    )
    log.warning("execution.failed", workflow=body.workflow, node=body.node, status=row["status"])
    text, blocks = msg.alert(row)
    return {
        "id": row["id"],
        "status": row["status"],
        "channel": s.alerts_channel,
        "text": text,
        "blocks": blocks,
    }


@router.get("/dead-letters/due")
def due(svc: Svc) -> dict[str, Any]:
    """E-mails whose re-drive backoff has elapsed (each handed out once)."""
    svc.store.purge_payloads(svc.settings.payload_retention_days)
    return {"items": svc.store.due_redrives()}


@router.get("/digest")
def digest(svc: Svc, day: date | None = None) -> dict[str, Any]:
    """Yesterday's numbers (or `day`) as data and as a Slack card."""
    target = day or (date.today() - timedelta(days=1))
    data = svc.store.digest(target)
    text, blocks = msg.digest(data)
    return {"digest": data, "channel": svc.settings.alerts_channel, "text": text, "blocks": blocks}


# ---------------------------------------------------------------- dedupe
@router.post("/dedupe/plan")
def dedupe_plan(body: DedupeIn, svc: Svc) -> dict[str, Any]:
    """Group duplicates; for `apply`, store before-images first, then return the merges."""
    groups = plan(body.contacts)
    snapshots = {str(c["id"]): c for c in body.contacts}
    group_dicts = [g.model_dump() for g in groups]
    run_id = svc.store.create_dedupe_run(body.mode, len(body.contacts), group_dicts, snapshots)
    merges = (
        [
            {"run_id": run_id, "primary_id": g.primary_id, "merged_id": m}
            for g in groups
            if g.confidence == "high"
            for m in g.secondary_ids
        ]
        if body.mode == "apply"
        else []
    )
    if body.mode == "dry_run" or not merges:
        svc.store.finish_run(run_id, "dry_run" if body.mode == "dry_run" else "applied")
    text, blocks = msg.dedupe_summary(run_id, body.mode, len(body.contacts), group_dicts)
    return {
        "run_id": run_id,
        "groups": group_dicts,
        "merges": merges,
        "channel": svc.settings.alerts_channel,
        "text": text,
        "blocks": blocks,
    }


@router.post("/dedupe/merged")
def dedupe_merged(body: MergedIn, svc: Svc) -> dict[str, bool]:
    """Mark one merge as done."""
    if not svc.store.mark_merged(body.run_id, body.primary_id, body.merged_id):
        raise HTTPException(status_code=404, detail="unknown merge")
    return {"ok": True}


@router.post("/dedupe/finish")
def dedupe_finish(body: FinishRunIn, svc: Svc) -> dict[str, bool]:
    """Close a run."""
    svc.store.finish_run(body.run_id, body.status)
    return {"ok": True}


@router.get("/dedupe/undo-plan")
def undo_plan(run_id: int, svc: Svc) -> dict[str, Any]:
    """List what to re-create and restore, newest merge first."""
    items = []
    for row in svc.store.undo_entries(run_id):
        merged = row["merged_before"]
        assoc = merged.get("associations") or {}
        before = restorable(row["primary_before"].get("properties") or {})
        cleared = {k: "" for k in COMPARED if k not in before}  # filled in by the merge
        # The merge added the other contact's e-mail as a secondary one; put the list back.
        extra = str(
            (row["primary_before"].get("properties") or {}).get("hs_additional_emails") or ""
        )
        before["hs_additional_emails"] = extra
        items.append(
            {
                "undo_id": row["id"],
                "run_id": run_id,
                "primary_id": row["primary_id"],
                "primary_properties": {**cleared, **before},
                "merged_properties": restorable(merged.get("properties") or {}),
                "company_ids": [
                    str(a["id"]) for a in (assoc.get("companies") or {}).get("results", [])
                ],
                "deal_ids": [str(a["id"]) for a in (assoc.get("deals") or {}).get("results", [])],
            }
        )
    return {"items": items}


@router.post("/dedupe/undone")
def dedupe_undone(body: UndoneIn, svc: Svc) -> dict[str, bool]:
    """Mark one merge as reversed."""
    if not svc.store.mark_undone(body.undo_id, body.restored_id):
        raise HTTPException(status_code=404, detail="unknown or already undone")
    return {"ok": True}


# ---------------------------------------------------------------- imports
@router.post("/imports/validate")
def import_validate(body: ImportIn, svc: Svc) -> dict[str, Any]:
    """Validate spreadsheet rows; the workflow writes only the valid ones."""
    report = validate_rows(body.rows)
    data = report.model_dump()
    import_id = svc.store.create_import(body.filename, data)
    text, blocks = msg.import_summary(import_id, body.filename, data)
    return {
        "import_id": import_id,
        **data,
        "channel": svc.settings.alerts_channel,
        "text": text,
        "blocks": blocks,
    }


@router.post("/imports/finish")
def import_finish(body: ImportDone, svc: Svc) -> dict[str, bool]:
    """Record how many valid rows reached the CRM."""
    if not svc.store.finish_import(body.import_id, body.imported, body.failed):
        raise HTTPException(status_code=404, detail="unknown import")
    return {"ok": True}
