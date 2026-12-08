"""Generate the n8n workflow JSON files in ./workflows (the project's main deliverable).

The JSON is what you import into n8n; this script only keeps the eleven files consistent
(credential references, retry settings, error workflow, node layout). Edit here, run
`make workflows`, and commit both. A test fails if the files and this script disagree.

    python scripts/build_workflows.py            # write ./workflows/*.json
    python scripts/build_workflows.py --check    # exit 1 if a file is out of date
"""

from __future__ import annotations

import itertools
import json
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent.parent / "workflows"
OPS = "http://ops:8000"
MAILPIT = "http://mailpit:8025"
NS = uuid.UUID("6f1d2a8e-6c1b-4a8e-9a55-0b8f5f1c2d3e")

# Credential references (created by docker/n8n/render-credentials.js for the demo;
# replace them in the n8n UI to use real services: see docs/CUSTOMIZE.md).
OPS_CRED = {"httpHeaderAuth": {"id": "opsApiToken00001", "name": "Ops API token"}}
HOOK_CRED = {"httpHeaderAuth": {"id": "webhookToken0001", "name": "Inbound webhook token"}}
CRM_CRED = {"hubspotAppToken": {"id": "hubspotMock00001", "name": "HubSpot (mock CRM)"}}
CHAT_CRED = {"slackApi": {"id": "slackMock0000001", "name": "Slack (mock chat)"}}
SMTP_CRED = {"smtp": {"id": "smtpMailpit00001", "name": "Outbound SMTP (Mailpit)"}}
MAILPIT_CRED = {"httpBasicAuth": {"id": "mailpitApi000001", "name": "Mailpit API"}}
GMAIL_CRED = {"gmailOAuth2": {"id": "gmailAccount0001", "name": "Gmail account (not connected)"}}

IDS = {
    "process": "wfProcessEmail01",
    "intake_mailpit": "wfIntakeMailpit1",
    "intake_gmail": "wfIntakeGmail001",
    "editor": "wfOpenEditor0001",
    "crm_upsert": "wfCrmUpsert00001",
    "dedupe": "wfCrmDedupe00001",
    "undo": "wfCrmDedupeUndo1",
    "import": "wfSheetImport001",
    "errors": "wfErrorHandler01",
    "redrive": "wfRedrive0000001",
    "digest": "wfDailyDigest001",
}
PUBLISH_ORDER = (
    "errors",
    "crm_upsert",
    "process",
    "editor",
    "dedupe",
    "undo",
    "import",
    "redrive",
    "digest",
    "intake_mailpit",
    "intake_gmail",
)
RETRY = {"retryOnFail": True, "maxTries": 4, "waitBetweenTries": 3000}
CRM = "$('Load settings').first().json.crm_base_url"
CHAT = "$('Load settings').first().json.chat_base_url"


@dataclass
class Workflow:
    """A workflow under construction."""

    key: str
    name: str
    tags: list[str]
    description: str
    manual_activation: bool = False
    nodes: list[dict[str, Any]] = field(default_factory=list)
    connections: dict[str, Any] = field(default_factory=dict)

    def add(
        self,
        name: str,
        node_type: str,
        version: float,
        params: dict[str, Any],
        pos: tuple[int, int],
        creds: dict[str, Any] | None = None,
        **extra: Any,
    ) -> str:
        """Add a node; returns its name (n8n links nodes by name)."""
        node: dict[str, Any] = {
            "parameters": params,
            "id": str(uuid.uuid5(NS, f"{self.key}/{name}")),
            "name": name,
            "type": node_type,
            "typeVersion": version,
            "position": [pos[0] * 240, pos[1] * 200],
        }
        if creds:
            node["credentials"] = creds
        if node_type in ("n8n-nodes-base.webhook", "n8n-nodes-base.wait"):
            node["webhookId"] = str(uuid.uuid5(NS, f"{self.key}/{name}/webhook"))
        node.update(extra)
        self.nodes.append(node)
        return name

    def link(self, src: str, dst: str, output: int = 0) -> None:
        """Connect output `output` of `src` to the input of `dst`."""
        outs = self.connections.setdefault(src, {"main": []})["main"]
        while len(outs) <= output:
            outs.append([])
        outs[output].append({"node": dst, "type": "main", "index": 0})

    def chain(self, *names: str) -> None:
        """Connect nodes in a line."""
        for a, b in itertools.pairwise(names):
            self.link(a, b)

    def note(self, text: str, pos: tuple[int, int], width: int = 420, height: int = 160) -> None:
        """A sticky note on the canvas (documentation for whoever opens the workflow)."""
        self.add(
            f"Note {len(self.nodes)}",
            "n8n-nodes-base.stickyNote",
            1,
            {"content": text, "width": width, "height": height, "color": 7},
            pos,
        )

    def to_json(self) -> dict[str, Any]:
        """The importable workflow document."""
        settings: dict[str, Any] = {
            "executionOrder": "v1",
            "saveManualExecutions": True,
            "callerPolicy": "workflowsFromSameOwner",
        }
        # Sub-workflow failures surface in the caller, which records the dead letter.
        if self.key not in ("errors", "crm_upsert"):
            settings["errorWorkflow"] = IDS["errors"]
        doc: dict[str, Any] = {
            "id": IDS[self.key],
            "name": self.name,
            "active": False,
            "nodes": self.nodes,
            "connections": self.connections,
            "settings": settings,
            "pinData": {},
            "tags": [],
            "meta": {
                "description": self.description,
                "labels": self.tags,
                "manualActivation": self.manual_activation,
                # n8n publishes a workflow only after the sub-workflows it calls.
                "publishOrder": PUBLISH_ORDER.index(self.key),
            },
        }
        return doc


# --------------------------------------------------------------------------- node helpers
def _body(expr: str) -> dict[str, Any]:
    return {"sendBody": True, "specifyBody": "json", "jsonBody": "={{ " + expr + " }}"}


def ops(
    wf: Workflow,
    name: str,
    method: str,
    path: str,
    pos: tuple[int, int],
    body: str | None = None,
    **extra: Any,
) -> str:
    """Call the ops API with the header credential (retried on failure)."""
    params: dict[str, Any] = {
        "method": method,
        "url": f"{OPS}{path}" if "{{" not in path else f"={OPS}{path}",
        "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth",
        "options": {"timeout": 30000},
    }
    if body:
        params.update(_body(body))
    return wf.add(
        name, "n8n-nodes-base.httpRequest", 4.2, params, pos, OPS_CRED, **{**RETRY, **extra}
    )


def crm(
    wf: Workflow,
    name: str,
    method: str,
    path_expr: str,
    pos: tuple[int, int],
    body: str | None = None,
    **extra: Any,
) -> str:
    """Call HubSpot (or the mock) with the HubSpot credential (retried on failure)."""
    params: dict[str, Any] = {
        "method": method,
        "url": "={{ " + CRM + " }}" + path_expr,
        "authentication": "predefinedCredentialType",
        "nodeCredentialType": "hubspotAppToken",
        "options": {"timeout": 30000},
    }
    if body:
        params.update(_body(body))
    return wf.add(
        name, "n8n-nodes-base.httpRequest", 4.2, params, pos, CRM_CRED, **{**RETRY, **extra}
    )


def slack(
    wf: Workflow, name: str, method_name: str, body: str, pos: tuple[int, int], **extra: Any
) -> str:
    """Call a Slack Web API method. Slack answers HTTP 200 with ok=false on errors."""
    params: dict[str, Any] = {
        "method": "POST",
        "url": "={{ " + CHAT + " }}/" + method_name,
        "authentication": "predefinedCredentialType",
        "nodeCredentialType": "slackApi",
        "options": {"timeout": 30000},
        **_body(body),
    }
    return wf.add(
        name, "n8n-nodes-base.httpRequest", 4.2, params, pos, CHAT_CRED, **{**RETRY, **extra}
    )


def slack_ok(wf: Workflow, prefix: str, pos: tuple[int, int]) -> tuple[str, str]:
    """IF ok -> output 0; else stop with Slack's error (so the error workflow sees it)."""
    check = cond_if(wf, f"{prefix}: Slack ok?", "={{ $json.ok }}", "true", pos)
    stop = wf.add(
        f"{prefix}: Slack error",
        "n8n-nodes-base.stopAndError",
        1,
        {"errorMessage": "=Slack API error: {{ $json.error }}"},
        (pos[0] + 1, pos[1] + 1),
    )
    wf.link(check, stop, 1)
    return check, stop


def cond_if(
    wf: Workflow,
    name: str,
    left: str,
    op: str,
    pos: tuple[int, int],
    right: Any = None,
    kind: str = "boolean",
) -> str:
    """An IF node with one condition. Output 0 = true, 1 = false."""
    operator: dict[str, Any] = {"type": kind, "operation": op}
    if op in ("true", "false", "exists", "notExists", "empty", "notEmpty"):
        operator["singleValue"] = True
    condition: dict[str, Any] = {
        "id": str(uuid.uuid5(NS, f"{wf.key}/{name}/cond")),
        "leftValue": left,
        "rightValue": "" if right is None else right,
        "operator": operator,
    }
    params = {
        "conditions": {
            "options": {
                "caseSensitive": True,
                "leftValue": "",
                "typeValidation": "loose",
                "version": 2,
            },
            "conditions": [condition],
            "combinator": "and",
        },
        "looseTypeValidation": True,
        "options": {},
    }
    return wf.add(name, "n8n-nodes-base.if", 2.2, params, pos)


def set_json(wf: Workflow, name: str, expr: str, pos: tuple[int, int], **extra: Any) -> str:
    """A Set node in raw-JSON mode."""
    return wf.add(
        name,
        "n8n-nodes-base.set",
        3.4,
        {"mode": "raw", "jsonOutput": "={{ " + expr + " }}", "options": {}},
        pos,
        **extra,
    )


def noop(wf: Workflow, name: str, pos: tuple[int, int]) -> str:
    """A labelled end of a branch."""
    return wf.add(name, "n8n-nodes-base.noOp", 1, {}, pos)


def webhook(
    wf: Workflow,
    name: str,
    path: str,
    pos: tuple[int, int],
    response: str = "onReceived",
    options: dict[str, Any] | None = None,
) -> str:
    """A POST webhook that requires the shared header token."""
    return wf.add(
        name,
        "n8n-nodes-base.webhook",
        2,
        {
            "httpMethod": "POST",
            "path": path,
            "authentication": "headerAuth",
            "responseMode": response,
            "options": options or {},
        },
        pos,
        HOOK_CRED,
    )


def execute(
    wf: Workflow,
    name: str,
    target: str,
    pos: tuple[int, int],
    wait: bool,
    mode: str = "each",
    **extra: Any,
) -> str:
    """Call another workflow of this project."""
    return wf.add(
        name,
        "n8n-nodes-base.executeWorkflow",
        1.2,
        {
            "source": "database",
            "workflowId": {"__rl": True, "mode": "id", "value": IDS[target]},
            "mode": mode,
            "options": {"waitForSubWorkflow": wait},
        },
        pos,
        **extra,
    )


def called_by(wf: Workflow, name: str, pos: tuple[int, int]) -> str:
    """Entry point of a sub-workflow: receives the caller's items unchanged."""
    return wf.add(
        name, "n8n-nodes-base.executeWorkflowTrigger", 1.1, {"inputSource": "passthrough"}, pos
    )


def load_settings(wf: Workflow, pos: tuple[int, int]) -> str:
    """Provider URLs and channels from the ops API (n8n blocks env access in nodes)."""
    return ops(wf, "Load settings", "GET", "/v1/config", pos, executeOnce=True)


def schedule(wf: Workflow, name: str, interval: dict[str, Any], pos: tuple[int, int]) -> str:
    """A schedule trigger."""
    return wf.add(
        name, "n8n-nodes-base.scheduleTrigger", 1.2, {"rule": {"interval": [interval]}}, pos
    )


# --------------------------------------------------------------------------- workflows
def process_email() -> Workflow:
    """The main flow: claim -> triage -> CRM -> Slack approval -> send -> log."""
    wf = Workflow(
        "process",
        "Inbox · Process e-mail",
        ["inbox", "core"],
        "Classifies one customer e-mail, updates the CRM, asks for approval in Slack and "
        "sends the approved reply. Called by the intake and re-drive workflows.",
    )
    trig = called_by(wf, "E-mail from intake", (0, 2))
    claim = ops(
        wf,
        "Claim message (idempotency)",
        "POST",
        "/v1/messages/claim",
        (1, 2),
        body="{ email: $json.email, execution_id: $execution.id }",
    )
    claimed = cond_if(wf, "First delivery?", "={{ $json.claimed }}", "true", (2, 2))
    dup = noop(wf, "Duplicate: already processed", (3, 3))
    triage = ops(
        wf,
        "Triage: mask PII, LLM, schema",
        "POST",
        "/v1/triage",
        (3, 2),
        body="{ email: $('E-mail from intake').first().json.email }",
    )
    is_spam = cond_if(wf, "Spam?", "={{ $json.category }}", "equals", (4, 2), "spam", "string")
    spam_end = noop(wf, "Spam: no CRM record, no reply", (5, 1))
    prep = set_json(
        wf,
        "Prepare CRM records",
        "({ crm_base_url: $('Claim message (idempotency)').first().json.config.crm_base_url, "
        "contact: Object.fromEntries(Object.entries($json.contact).filter(([k, v]) => v)), "
        "company: $json.company })",
        (5, 2),
    )
    upsert = execute(wf, "Upsert contact & company", "crm_upsert", (6, 2), wait=True, mode="once")
    wf.chain(trig, claim, claimed)
    wf.link(claimed, triage, 0)
    wf.link(claimed, dup, 1)
    wf.chain(triage, is_spam)
    wf.link(is_spam, spam_end, 0)
    wf.link(is_spam, prep, 1)
    wf.chain(prep, upsert)

    # ---- deal for leads (idempotent: keyed by the e-mail's Message-ID)
    t = "$('Triage: mask PII, LLM, schema').first().json"
    is_lead = cond_if(wf, "Lead?", "={{ " + t + ".category }}", "equals", (7, 2), "lead", "string")
    find_deal = wf.add(
        "Find deal for this e-mail",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ $('Prepare CRM records').first().json.crm_base_url }}"
            "/crm/v3/objects/deals/search",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body(
                "{ filterGroups: [{ filters: [{ propertyName: 'inbox_message_id', "
                "operator: 'EQ', value: " + t + ".message_id }] }], limit: 1 }"
            ),
        },
        (8, 1),
        CRM_CRED,
        **RETRY,
    )
    deal_exists = cond_if(wf, "Deal exists?", "={{ $json.total }}", "gt", (9, 1), 0, "number")
    keep_deal = set_json(wf, "Existing deal", "({ deal_id: $json.results[0].id })", (10, 0))
    ids = "$('Upsert contact & company').first().json"
    create_deal = wf.add(
        "Create deal",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ $('Prepare CRM records').first().json.crm_base_url }}/crm/v3/objects/deals",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body(
                "{ properties: Object.fromEntries(Object.entries(" + t + ".deal)"
                ".filter(([k, v]) => v !== null).map(([k, v]) => [k, String(v)])), "
                "associations: [{ to: { id: " + ids + ".contact_id }, types: [{ "
                "associationCategory: 'HUBSPOT_DEFINED', associationTypeId: 3 }] }]"
                ".concat(" + ids + ".company_id ? [{ to: { id: " + ids + ".company_id }, "
                "types: [{ associationCategory: 'HUBSPOT_DEFINED', associationTypeId: 341 }] }]"
                " : []) }"
            ),
        },
        (10, 2),
        CRM_CRED,
        **RETRY,
    )
    new_deal = set_json(wf, "New deal", "({ deal_id: $json.id })", (11, 2))
    no_deal = set_json(wf, "No deal (not a lead)", "({ deal_id: null })", (9, 3))
    wf.chain(upsert, is_lead)
    wf.link(is_lead, find_deal, 0)
    wf.link(is_lead, no_deal, 1)
    wf.chain(find_deal, deal_exists)
    wf.link(deal_exists, keep_deal, 0)
    wf.link(deal_exists, create_deal, 1)
    wf.chain(create_deal, new_deal)

    log_in = wf.add(
        "Log e-mail in CRM",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ $('Prepare CRM records').first().json.crm_base_url }}/crm/v3/objects/notes",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body(
                "{ properties: { hs_timestamp: $now.toISO(), hs_note_body: 'Inbound e-mail ("
                "' + " + t + ".category + '): ' + " + t + ".summary }, associations: [{ to: { "
                "id: " + ids + ".contact_id }, types: [{ associationCategory: 'HUBSPOT_DEFINED', "
                "associationTypeId: 202 }] }].concat($json.deal_id ? [{ to: { id: $json.deal_id"
                " }, types: [{ associationCategory: 'HUBSPOT_DEFINED', associationTypeId: 214 }]"
                " }] : []) }"
            ),
        },
        (12, 2),
        CRM_CRED,
        **RETRY,
    )
    claim_note = "$('Claim message (idempotency)').first().json.crm_note_id"
    logged = cond_if(
        wf,
        "Inbound note already logged?",
        "={{ " + claim_note + " }}",
        "notEmpty",
        (11, 4),
        kind="string",
    )
    for src in (keep_deal, new_deal, no_deal):
        wf.link(src, logged)
    wf.link(logged, log_in, 1)
    report = ops(
        wf,
        "Report CRM ids",
        "POST",
        "/v1/messages/update",
        (13, 2),
        body="{ message_id: "
        + t
        + ".message_id, status: 'crm_synced', crm_contact_id: "
        + ids
        + ".contact_id, crm_company_id: "
        + ids
        + ".company_id, crm_deal_id: "
        "$('Existing deal').isExecuted ? $('Existing deal').first().json.deal_id : "
        "($('New deal').isExecuted ? $('New deal').first().json.deal_id : null), crm_note_id: "
        "$('Log e-mail in CRM').isExecuted ? $('Log e-mail in CRM').first().json.id : "
        + claim_note
        + " }",
    )
    wf.chain(log_in, report)
    wf.link(logged, report, 0)

    # ---- approval in Slack, then wait (up to 72 h) for the signed click
    register = ops(
        wf,
        "Register approval",
        "POST",
        "/v1/approvals",
        (14, 2),
        body="{ message_id: " + t + ".message_id, resume_url: $execution.resumeUrl }",
    )
    cfg = "$('Claim message (idempotency)').first().json.config"
    post = wf.add(
        "Post approval card",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ " + cfg + ".chat_base_url }}/chat.postMessage",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "slackApi",
            "options": {"timeout": 30000},
            **_body("{ channel: $json.channel, text: $json.text, blocks: $json.blocks }"),
        },
        (15, 2),
        CHAT_CRED,
        **RETRY,
    )
    ok, _ = slack_ok(wf, "Card", (16, 2))
    posted = ops(
        wf,
        "Remember card",
        "POST",
        "/v1/approvals/posted",
        (17, 2),
        body="{ approval_id: $('Register approval').first().json.approval_id, channel: "
        "$json.channel, ts: $json.ts }",
    )
    wait = wf.add(
        "Wait for approval in Slack",
        "n8n-nodes-base.wait",
        1.1,
        {
            "resume": "webhook",
            "httpMethod": "POST",
            "incomingAuthentication": "headerAuth",
            "limitWaitTime": True,
            "limitType": "afterTimeInterval",
            "resumeAmount": 72,
            "resumeUnit": "hours",
            "options": {},
        },
        (18, 2),
        HOOK_CRED,
    )
    wf.chain(report, register, post, ok)
    wf.link(ok, posted, 0)
    wf.chain(posted, wait)

    # ---- decision
    decision = "$('Wait for approval in Slack').first().json.body?.decision"
    send_it = cond_if(
        wf,
        "Approved or edited?",
        "={{ ['approved', 'edited'].includes(" + decision + ") }}",
        "true",
        (19, 2),
    )
    rejected = cond_if(
        wf, "Rejected?", "={{ " + decision + " }}", "equals", (20, 4), "rejected", "string"
    )
    lock = ops(
        wf,
        "Send-once lock",
        "POST",
        "/v1/messages/send-lock",
        (20, 1),
        body="{ message_id: " + t + ".message_id }",
    )
    got_lock = cond_if(wf, "Lock acquired?", "={{ $json.acquired }}", "true", (21, 1))
    gmail = cond_if(
        wf, "Gmail?", "={{ " + cfg + ".mail_provider }}", "equals", (22, 1), "gmail", "string"
    )
    final = "$('Wait for approval in Slack').first().json.body.final_body"
    email_in = "$('E-mail from intake').first().json.email"
    smtp = wf.add(
        "Send reply (SMTP)",
        "n8n-nodes-base.emailSend",
        2.1,
        {
            "fromEmail": "={{ " + cfg + ".reply_from }}",
            "toEmail": "={{ " + email_in + ".from_email }}",
            "subject": "={{ " + t + ".draft.subject }}",
            "emailFormat": "text",
            "text": "={{ " + final + " }}",
            "options": {"appendAttribution": False},
        },
        (23, 2),
        SMTP_CRED,
        # No in-node retry on the two send nodes: a retry after a timeout could send twice.
        # A failure here reaches the error handler, which flags the e-mail for a person.
    )
    gmail_send = wf.add(
        "Reply in Gmail thread",
        "n8n-nodes-base.gmail",
        2.1,
        {
            "resource": "message",
            "operation": "reply",
            "messageId": "={{ " + email_in + ".provider_id }}",
            "emailType": "text",
            "message": "={{ " + final + " }}",
            "options": {"appendAttribution": False},
        },
        (23, 0),
        GMAIL_CRED,
    )
    log_out = wf.add(
        "Log reply in CRM",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ $('Prepare CRM records').first().json.crm_base_url }}/crm/v3/objects/notes",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body(
                "{ properties: { hs_timestamp: $now.toISO(), hs_note_body: 'Reply sent ("
                "' + $('Wait for approval in Slack').first().json.body.decision + ' by ' + "
                "$('Wait for approval in Slack').first().json.body.decided_by_name + '):\\n' + "
                + final
                + " }, associations: [{ to: { id: "
                + ids
                + ".contact_id }, types: [{ "
                "associationCategory: 'HUBSPOT_DEFINED', associationTypeId: 202 }] }] }"
            ),
        },
        (24, 1),
        CRM_CRED,
        **RETRY,
    )
    approval = "$('Register approval').first().json.approval_id"
    sent = ops(
        wf,
        "Outcome: sent",
        "POST",
        "/v1/approvals/outcome",
        (25, 1),
        body="{ approval_id: " + approval + ", outcome: 'sent' }",
    )
    already = ops(
        wf,
        "Outcome: already sent",
        "POST",
        "/v1/approvals/outcome",
        (22, 3),
        body="{ approval_id: " + approval + ", outcome: 'already_sent' }",
    )
    log_rej = wf.add(
        "Log rejection in CRM",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ $('Prepare CRM records').first().json.crm_base_url }}/crm/v3/objects/notes",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body(
                "{ properties: { hs_timestamp: $now.toISO(), hs_note_body: 'Draft reply "
                "rejected by ' + $('Wait for approval in Slack').first().json.body.decided_by_name"
                " + '; nothing was sent.' }, associations: [{ to: { id: "
                + ids
                + ".contact_id }, types: [{ associationCategory: 'HUBSPOT_DEFINED', "
                "associationTypeId: 202 }] }] }"
            ),
        },
        (21, 4),
        CRM_CRED,
        **RETRY,
    )
    rej = ops(
        wf,
        "Outcome: rejected",
        "POST",
        "/v1/approvals/outcome",
        (22, 4),
        body="{ approval_id: " + approval + ", outcome: 'rejected' }",
    )
    exp = ops(
        wf,
        "Outcome: expired (72 h)",
        "POST",
        "/v1/approvals/outcome",
        (22, 5),
        body="{ approval_id: " + approval + ", outcome: 'expired' }",
    )
    update = wf.add(
        "Update card",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ " + cfg + ".chat_base_url }}/chat.update",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "slackApi",
            "options": {"timeout": 30000},
            **_body(
                "{ channel: $json.channel, ts: $json.ts, text: $json.text, blocks: $json.blocks }"
            ),
        },
        (26, 3),
        CHAT_CRED,
        **RETRY,
    )
    done_ok, _ = slack_ok(wf, "Update", (27, 3))
    done = noop(wf, "Done", (28, 3))
    wf.chain(wait, send_it)
    wf.link(send_it, lock, 0)
    wf.link(send_it, rejected, 1)
    wf.chain(lock, got_lock)
    wf.link(got_lock, gmail, 0)
    wf.link(got_lock, already, 1)
    wf.link(gmail, gmail_send, 0)
    wf.link(gmail, smtp, 1)
    wf.link(smtp, log_out)
    wf.link(gmail_send, log_out)
    wf.chain(log_out, sent)
    wf.link(rejected, log_rej, 0)
    wf.link(rejected, exp, 1)
    wf.chain(log_rej, rej)
    for src in (sent, already, rej, exp):
        wf.link(src, update)
    wf.chain(update, done_ok)
    wf.link(done_ok, done, 0)
    wf.note(
        "## Process one e-mail\n1. **Claim** by Message-ID: a duplicate delivery stops here.\n"
        "2. **Triage** in the ops API: rules, PII masking, LLM, strict schema.\n"
        "3. **CRM**: contact (upsert by e-mail), company (by domain), deal for leads (keyed "
        "by Message-ID), note.\n4. **Slack card** with Approve / Edit / Reject, then wait.\n"
        "5. **Send at most once**, log the reply, update the card.",
        (0, 0),
        width=560,
        height=230,
    )
    return wf


def crm_upsert() -> Workflow:
    """Sub-workflow: contact by e-mail (batch upsert), company by domain, association."""
    wf = Workflow(
        "crm_upsert",
        "CRM · Upsert contact & company",
        ["crm", "sub-workflow"],
        "Idempotent: contacts are upserted by e-mail; a company is found by domain or created; "
        "the two are associated. Input: crm_base_url, contact, company (or null).",
    )
    trig = called_by(wf, "Records to upsert", (0, 1))
    base = "$('Records to upsert').first().json.crm_base_url"
    contact = wf.add(
        "Upsert contact by e-mail",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ " + base + " }}/crm/v3/objects/contacts/batch/upsert",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body(
                "{ inputs: [{ idProperty: 'email', id: $json.contact.email, "
                "properties: $json.contact }] }"
            ),
        },
        (1, 1),
        CRM_CRED,
        **RETRY,
    )
    has_company = cond_if(
        wf,
        "Company known?",
        "={{ $('Records to upsert').first().json.company }}",
        "notEmpty",
        (2, 1),
        kind="object",
    )
    cid = "$('Upsert contact by e-mail').first().json.results[0].id"
    only = set_json(wf, "Contact only", "({ contact_id: " + cid + ", company_id: null })", (3, 2))
    find = wf.add(
        "Find company by domain",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ " + base + " }}/crm/v3/objects/companies/search",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body(
                "{ filterGroups: [{ filters: [{ propertyName: 'domain', operator: 'EQ', "
                "value: $('Records to upsert').first().json.company.domain }] }], "
                "properties: ['name', 'domain'], limit: 1 }"
            ),
        },
        (3, 0),
        CRM_CRED,
        **RETRY,
    )
    exists = cond_if(wf, "Company exists?", "={{ $json.total }}", "gt", (4, 0), 0, "number")
    use_old = set_json(wf, "Existing company", "({ company_id: $json.results[0].id })", (5, -1))
    create = wf.add(
        "Create company",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "POST",
            "url": "={{ " + base + " }}/crm/v3/objects/companies",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
            **_body("{ properties: $('Records to upsert').first().json.company }"),
        },
        (5, 1),
        CRM_CRED,
        **RETRY,
    )
    use_new = set_json(wf, "New company", "({ company_id: $json.id })", (6, 1))
    assoc = wf.add(
        "Associate contact with company",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "PUT",
            "url": "={{ "
            + base
            + " }}/crm/v4/objects/contacts/{{ "
            + cid
            + " }}/associations/default/companies/{{ $json.company_id }}",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "options": {"timeout": 30000},
        },
        (7, 0),
        CRM_CRED,
        **RETRY,
    )
    result = set_json(
        wf,
        "Contact and company ids",
        "({ contact_id: " + cid + ", company_id: $('Existing company').isExecuted ? "
        "$('Existing company').first().json.company_id : $('New company').first().json."
        "company_id })",
        (8, 0),
    )
    wf.chain(trig, contact, has_company)
    wf.link(has_company, find, 0)
    wf.link(has_company, only, 1)
    wf.chain(find, exists)
    wf.link(exists, use_old, 0)
    wf.link(exists, create, 1)
    wf.chain(create, use_new)
    wf.link(use_old, assoc)
    wf.link(use_new, assoc)
    wf.chain(assoc, result)
    return wf


def intake_mailpit() -> Workflow:
    """Poll the demo inbox (Mailpit API) and hand each new e-mail to the main flow."""
    wf = Workflow(
        "intake_mailpit",
        "Inbox · Intake (Mailpit, offline demo)",
        ["inbox", "intake"],
        "Every 10 seconds: unread mail to the inbox -> normalised e-mail -> Process e-mail.",
    )
    tick = schedule(wf, "Every 10 seconds", {"field": "seconds", "secondsInterval": 10}, (0, 1))
    search = wf.add(
        "Unread inbox mail",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "GET",
            "url": f"{MAILPIT}/api/v1/search",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpBasicAuth",
            "sendQuery": True,
            "queryParameters": {
                "parameters": [
                    {"name": "query", "value": "is:unread to:inbox@kestrel-labware.example"},
                    {"name": "limit", "value": "25"},
                ]
            },
            "options": {"timeout": 15000},
        },
        (1, 1),
        MAILPIT_CRED,
        **RETRY,
    )
    split = wf.add(
        "One item per message",
        "n8n-nodes-base.splitOut",
        1,
        {"fieldToSplitOut": "messages", "options": {}},
        (2, 1),
    )
    read = wf.add(
        "Read message (marks it read)",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "GET",
            "url": f"={MAILPIT}/api/v1/message/{{{{ $json.ID }}}}",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpBasicAuth",
            "options": {"timeout": 15000},
        },
        (3, 1),
        MAILPIT_CRED,
        **RETRY,
    )
    norm = set_json(
        wf,
        "Normalise e-mail",
        "({ email: { message_id: $json.MessageID || $json.ID, source: 'mailpit', "
        "from_email: $json.From.Address, from_name: $json.From.Name || '', "
        "to: ($json.To || []).map(a => a.Address).join(', '), subject: $json.Subject || '', "
        "text: ($json.Text || '').slice(0, 50000), received_at: $json.Date, "
        "attachments: ($json.Attachments || []).map(a => a.FileName).slice(0, 20) } })",
        (4, 1),
    )
    run = execute(wf, "Process e-mail", "process", (5, 1), wait=False)
    wf.chain(tick, search, split, read, norm, run)
    return wf


def intake_gmail() -> Workflow:
    """The same intake for a real Gmail inbox (activate after adding the credential)."""
    wf = Workflow(
        "intake_gmail",
        "Inbox · Intake (Gmail)",
        ["inbox", "intake", "gmail"],
        "Real-provider adapter: new unread Gmail messages -> Process e-mail -> mark as read. "
        "Add a Gmail OAuth2 credential and activate (docs/CUSTOMIZE.md).",
        manual_activation=True,
    )
    trig = wf.add(
        "New Gmail message",
        "n8n-nodes-base.gmailTrigger",
        1.2,
        {
            "pollTimes": {"item": [{"mode": "everyMinute"}]},
            "simple": False,
            "filters": {"labelIds": ["INBOX"], "readStatus": "unread"},
            "options": {},
        },
        (0, 1),
        GMAIL_CRED,
    )
    norm = set_json(
        wf,
        "Normalise e-mail",
        "({ email: { message_id: ($json.messageId || $json.id).replace(/^<|>$/g, ''), "
        "provider_id: $json.id, source: 'gmail', from_email: $json.from.value[0].address, "
        "from_name: $json.from.value[0].name || '', to: $json.to?.text || '', "
        "subject: $json.subject || '', text: ($json.text || '').slice(0, 50000), "
        "received_at: $json.date, attachments: Object.values($binary || {}).map(b => "
        "b.fileName).slice(0, 20) } })",
        (1, 1),
    )
    run = execute(wf, "Process e-mail", "process", (2, 1), wait=False)
    mark = wf.add(
        "Mark as read",
        "n8n-nodes-base.gmail",
        2.1,
        {
            "resource": "message",
            "operation": "markAsRead",
            "messageId": "={{ $('New Gmail message').item.json.id }}",
        },
        (3, 1),
        GMAIL_CRED,
        **RETRY,
    )
    wf.chain(trig, norm, run, mark)
    return wf


def open_editor() -> Workflow:
    """Slack 'Edit' button -> modal with the draft (views.open needs the bot token)."""
    wf = Workflow(
        "editor",
        "Slack · Open reply editor",
        ["slack"],
        "Called by the ops API after a verified 'Edit' click: opens the modal with the draft.",
    )
    hook = webhook(wf, "Edit clicked", "open-reply-editor", (0, 1))
    cfg = load_settings(wf, (1, 1))
    call = slack(
        wf,
        "Open modal (views.open)",
        "views.open",
        "{ trigger_id: $('Edit clicked').first().json.body.trigger_id, "
        "view: $('Edit clicked').first().json.body.view }",
        (2, 1),
    )
    ok, _ = slack_ok(wf, "Modal", (3, 1))
    done = noop(wf, "Editor open", (4, 0))
    wf.chain(hook, cfg, call, ok)
    wf.link(ok, done, 0)
    return wf


def dedupe() -> Workflow:
    """Find duplicate contacts; dry run reports, apply merges (with an undo log first)."""
    wf = Workflow(
        "dedupe",
        "CRM · Duplicate clean-up",
        ["crm", "maintenance"],
        "Dry run every Monday 06:00 UTC, or on demand from the ops console (dry run / apply). "
        "Apply stores a before-image of every record in the ops DB, then merges.",
    )
    hook = webhook(wf, "Run requested", "crm-dedupe", (0, 1))
    weekly = schedule(
        wf,
        "Every Monday 06:00",
        {"field": "weeks", "triggerAtDay": [1], "triggerAtHour": 6},
        (0, 3),
    )
    as_dry = set_json(wf, "Weekly dry run", "({ body: { mode: 'dry_run' } })", (1, 3))
    cfg = load_settings(wf, (2, 1))
    fetch = wf.add(
        "Fetch all contacts (paged)",
        "n8n-nodes-base.httpRequest",
        4.2,
        {
            "method": "GET",
            "url": "={{ $json.crm_base_url }}/crm/v3/objects/contacts",
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "hubspotAppToken",
            "sendQuery": True,
            "queryParameters": {
                "parameters": [
                    {"name": "limit", "value": "100"},
                    {
                        "name": "properties",
                        "value": "email,firstname,lastname,phone,company,jobtitle",
                    },
                    {"name": "associations", "value": "companies,deals"},
                ]
            },
            "options": {
                "timeout": 30000,
                "pagination": {
                    "pagination": {
                        "paginationMode": "updateAParameterInEachRequest",
                        "parameters": {
                            "parameters": [
                                {
                                    "type": "qs",
                                    "name": "after",
                                    "value": "={{ $response.body.paging?.next?.after }}",
                                },
                            ]
                        },
                        "paginationCompleteWhen": "other",
                        "completeExpression": "={{ !$response.body.paging }}",
                        "limitPagesFetched": True,
                        "maxRequests": 200,
                    }
                },
            },
        },
        (3, 1),
        CRM_CRED,
        **RETRY,
    )
    mode = "($('Run requested').isExecuted ? $('Run requested').first().json.body.mode : 'dry_run')"
    plan = ops(
        wf,
        "Plan merges",
        "POST",
        "/v1/dedupe/plan",
        (4, 1),
        body="{ mode: " + mode + ", contacts: $input.all().flatMap(i => i.json.results || []) }",
        executeOnce=True,
    )
    report = slack(
        wf,
        "Report to #ops-alerts",
        "chat.postMessage",
        "{ channel: $('Plan merges').first().json.channel, text: "
        "$('Plan merges').first().json.text, blocks: $('Plan merges').first().json"
        ".blocks }",
        (5, 0),
    )
    split = wf.add(
        "One item per merge",
        "n8n-nodes-base.splitOut",
        1,
        {"fieldToSplitOut": "merges", "options": {}},
        (5, 2),
    )
    merge = crm(
        wf,
        "Merge contacts",
        "POST",
        "/crm/v3/objects/contacts/merge",
        (6, 2),
        body="{ primaryObjectId: $json.primary_id, objectIdToMerge: $json.merged_id }",
    )
    mark = ops(
        wf,
        "Mark merged",
        "POST",
        "/v1/dedupe/merged",
        (7, 2),
        body="{ run_id: $('One item per merge').item.json.run_id, primary_id: "
        "$('One item per merge').item.json.primary_id, merged_id: "
        "$('One item per merge').item.json.merged_id }",
    )
    close = ops(
        wf,
        "Close run",
        "POST",
        "/v1/dedupe/finish",
        (8, 2),
        body="{ run_id: $('Plan merges').first().json.run_id, status: 'applied' }",
        executeOnce=True,
    )
    wf.chain(hook, cfg)
    wf.chain(weekly, as_dry, cfg)
    wf.chain(cfg, fetch, plan)
    wf.link(plan, report)
    wf.link(plan, split)
    wf.chain(split, merge, mark, close)
    return wf


def undo() -> Workflow:
    """Reverse an apply run: re-create merged contacts and restore the primaries."""
    wf = Workflow(
        "undo",
        "CRM · Undo duplicate clean-up",
        ["crm", "maintenance"],
        "Started from the ops console for one run. Re-creates each merged contact from its "
        "before-image (new record id), re-links its companies and deals, restores the primary.",
    )
    hook = webhook(wf, "Undo requested", "crm-dedupe-undo", (0, 1))
    cfg = load_settings(wf, (1, 1))
    plan = ops(
        wf,
        "Load undo plan",
        "GET",
        "/v1/dedupe/undo-plan?run_id={{ $('Undo requested').first().json.body.run_id }}",
        (2, 1),
    )
    split = wf.add(
        "One item per merge",
        "n8n-nodes-base.splitOut",
        1,
        {"fieldToSplitOut": "items", "options": {}},
        (3, 1),
    )
    recreate = crm(
        wf,
        "Re-create merged contact",
        "POST",
        "/crm/v3/objects/contacts",
        (5, 1),
        body="{ properties: $('One item per merge').item.json.merged_properties, associations: "
        "$('One item per merge').item.json.company_ids.map(id =>"
        " ({ to: { id }, types: [{ associationCategory: 'HUBSPOT_DEFINED', "
        "associationTypeId: 279 }] })).concat($('One item per merge').item.json.deal_ids.map("
        "id => ({ to: { id }, types: "
        "[{ associationCategory: 'HUBSPOT_DEFINED', associationTypeId: 4 }] }))) }",
    )
    restore = crm(
        wf,
        "Restore primary contact",
        "PATCH",
        "/crm/v3/objects/contacts/{{ $('One item per merge').item.json.primary_id }}",
        (4, 1),
        body="{ properties: $('One item per merge').item.json.primary_properties }",
    )
    mark = ops(
        wf,
        "Mark undone",
        "POST",
        "/v1/dedupe/undone",
        (6, 1),
        body="{ undo_id: $('One item per merge').item.json.undo_id, restored_id: "
        "$('Re-create merged contact').item.json.id }",
    )
    close = ops(
        wf,
        "Close run",
        "POST",
        "/v1/dedupe/finish",
        (7, 1),
        body="{ run_id: $('Undo requested').first().json.body.run_id, status: 'undone' }",
        executeOnce=True,
    )
    tell = slack(
        wf,
        "Tell #ops-alerts",
        "chat.postMessage",
        "{ channel: $('Load settings').first().json.alerts_channel, text: "
        "'Dedupe run #' + $('Undo requested').first().json.body.run_id + ' undone: ' + "
        "$('One item per merge').all().length + ' contacts restored.' }",
        (8, 1),
        executeOnce=True,
    )
    # Restore the primary first: it drops the merged e-mail from its additional e-mails,
    # so re-creating the merged contact with that e-mail does not conflict.
    wf.chain(hook, cfg, plan, split, restore, recreate, mark, close, tell)
    return wf


def sheet_import() -> Workflow:
    """CSV/XLSX contact list -> validation in the ops API -> CRM upsert of valid rows."""
    wf = Workflow(
        "import",
        "Contacts · Spreadsheet import",
        ["crm", "intake"],
        "POST a CSV or XLSX file (field `file`) with the webhook token. Rows are validated "
        "first; only valid rows are written, rejected rows are reported with the reason.",
    )
    hook = webhook(wf, "File posted", "contacts-import", (0, 1), response="responseNode")
    is_xlsx = cond_if(
        wf,
        "Excel file?",
        "={{ $('File posted').first().binary.file.fileName.toLowerCase() }}",
        "endsWith",
        (1, 1),
        ".xlsx",
        "string",
    )
    xlsx = wf.add(
        "Read XLSX",
        "n8n-nodes-base.extractFromFile",
        1,
        {"operation": "xlsx", "binaryPropertyName": "file", "options": {}},
        (2, 0),
    )
    csv = wf.add(
        "Read CSV",
        "n8n-nodes-base.extractFromFile",
        1,
        {"operation": "csv", "binaryPropertyName": "file", "options": {}},
        (2, 2),
    )
    cfg = load_settings(wf, (3, 1))
    validate = ops(
        wf,
        "Validate rows",
        "POST",
        "/v1/imports/validate",
        (4, 1),
        body="{ filename: $('File posted').first().binary.file.fileName, rows: "
        "($('Read CSV').isExecuted ? $('Read CSV') : $('Read XLSX')).all().map(i => i.json) }",
        executeOnce=True,
    )
    respond = wf.add(
        "Respond with validation report",
        "n8n-nodes-base.respondToWebhook",
        1.1,
        {
            "respondWith": "json",
            "responseBody": "={{ { import_id: $json.import_id, total: $json.total, valid: "
            "$json.valid.length, invalid: $json.invalid, warnings: $json.warnings }"
            " }}",
            "options": {},
        },
        (5, 0),
    )
    summary = slack(
        wf,
        "Summary to #ops-alerts",
        "chat.postMessage",
        "{ channel: $('Validate rows').first().json.channel, text: "
        "$('Validate rows').first().json.text, blocks: $('Validate rows').first()"
        ".json.blocks }",
        (5, 1),
    )
    split = wf.add(
        "One item per valid row",
        "n8n-nodes-base.splitOut",
        1,
        {"fieldToSplitOut": "valid", "options": {}},
        (5, 2),
    )
    prep = set_json(
        wf,
        "Prepare CRM records",
        "({ crm_base_url: $('Load settings').first().json.crm_base_url, "
        "contact: $json.contact, company: $json.company })",
        (6, 2),
    )
    upsert = execute(
        wf,
        "Upsert contact & company",
        "crm_upsert",
        (7, 2),
        wait=True,
        onError="continueRegularOutput",
    )
    finish = ops(
        wf,
        "Record result",
        "POST",
        "/v1/imports/finish",
        (8, 2),
        body="{ import_id: $('Validate rows').first().json.import_id, imported: "
        "$input.all().filter(i => i.json.contact_id).length, failed: "
        "$input.all().filter(i => !i.json.contact_id).length }",
        executeOnce=True,
    )
    wf.chain(hook, is_xlsx)
    wf.link(is_xlsx, xlsx, 0)
    wf.link(is_xlsx, csv, 1)
    wf.link(xlsx, cfg)
    wf.link(csv, cfg)
    wf.chain(cfg, validate)
    wf.link(validate, respond)
    wf.link(validate, summary)
    wf.link(validate, split)
    wf.chain(split, prep, upsert, finish)
    return wf


def error_handler() -> Workflow:
    """Every other workflow names this one as its error workflow."""
    wf = Workflow(
        "errors",
        "Ops · Error handler",
        ["ops"],
        "Records each failed execution as a dead letter (re-drive with backoff for e-mails) "
        "and alerts #ops-alerts.",
    )
    trig = wf.add("A workflow failed", "n8n-nodes-base.errorTrigger", 1, {}, (0, 1))
    record = ops(
        wf,
        "Record dead letter",
        "POST",
        "/v1/dead-letters",
        (1, 1),
        body="{ workflow: $json.workflow.name, node: $json.execution.lastNodeExecuted || null, "
        "error: String($json.execution.error?.message || 'unknown error').slice(0, 4000), "
        "execution_id: $json.execution.id ? String($json.execution.id) : null }",
    )
    cfg = load_settings(wf, (2, 1))
    alert = slack(
        wf,
        "Alert #ops-alerts",
        "chat.postMessage",
        "{ channel: $('Record dead letter').first().json.channel, text: "
        "$('Record dead letter').first().json.text, blocks: $('Record dead letter')"
        ".first().json.blocks }",
        (3, 1),
    )
    wf.chain(trig, record, cfg, alert)
    return wf


def redrive() -> Workflow:
    """Re-run e-mails whose processing failed, once their backoff has elapsed."""
    wf = Workflow(
        "redrive",
        "Ops · Re-drive dead letters",
        ["ops"],
        "Every minute: dead-lettered e-mails whose backoff has elapsed go through Process "
        "e-mail again (idempotent: CRM upserts, send-once lock).",
    )
    tick = schedule(wf, "Every minute", {"field": "minutes", "minutesInterval": 1}, (0, 1))
    due = ops(wf, "Due e-mails", "GET", "/v1/dead-letters/due", (1, 1))
    split = wf.add(
        "One item per e-mail",
        "n8n-nodes-base.splitOut",
        1,
        {"fieldToSplitOut": "items", "options": {}},
        (2, 1),
    )
    prep = set_json(wf, "E-mail payload", "({ email: $json.email })", (3, 1))
    run = execute(wf, "Process e-mail again", "process", (4, 1), wait=False)
    wf.chain(tick, due, split, prep, run)
    return wf


def digest() -> Workflow:
    """Yesterday in numbers, posted to #ops-alerts every morning."""
    wf = Workflow(
        "digest",
        "Ops · Daily digest",
        ["ops"],
        "07:00 UTC: e-mails per category, replies sent, approvals waiting, open dead letters.",
    )
    tick = schedule(wf, "Every day 07:00", {"field": "days", "triggerAtHour": 7}, (0, 1))
    cfg = load_settings(wf, (1, 1))
    numbers = ops(wf, "Yesterday's numbers", "GET", "/v1/digest", (2, 1))
    post = slack(
        wf,
        "Post digest",
        "chat.postMessage",
        "{ channel: $json.channel, text: $json.text, blocks: $json.blocks }",
        (3, 1),
    )
    ok, _ = slack_ok(wf, "Digest", (4, 1))
    done = noop(wf, "Posted", (5, 0))
    wf.chain(tick, cfg, numbers, post, ok)
    wf.link(ok, done, 0)
    return wf


BUILDERS = (
    process_email,
    crm_upsert,
    intake_mailpit,
    intake_gmail,
    open_editor,
    dedupe,
    undo,
    sheet_import,
    error_handler,
    redrive,
    digest,
)
FILE_NAMES = {
    "process": "10-process-email.json",
    "crm_upsert": "11-crm-upsert-contact-company.json",
    "intake_mailpit": "01-intake-mailpit.json",
    "intake_gmail": "02-intake-gmail.json",
    "editor": "20-slack-open-reply-editor.json",
    "dedupe": "30-crm-duplicate-cleanup.json",
    "undo": "31-crm-duplicate-cleanup-undo.json",
    "import": "40-contacts-spreadsheet-import.json",
    "errors": "90-error-handler.json",
    "redrive": "91-dead-letter-redrive.json",
    "digest": "92-daily-digest.json",
}


def render() -> dict[str, str]:
    """File name -> JSON text for every workflow."""
    out = {}
    for build in BUILDERS:
        wf = build()
        out[FILE_NAMES[wf.key]] = json.dumps(wf.to_json(), indent=2, ensure_ascii=False) + "\n"
    return out


def main(argv: list[str]) -> int:
    """Write the files, or with --check report whether they are up to date."""
    files = render()
    if "--check" in argv:
        stale = [
            n
            for n, text in files.items()
            if not (OUT / n).exists() or (OUT / n).read_text(encoding="utf-8") != text
        ]
        for name in stale:
            print(f"out of date: workflows/{name}")
        return 1 if stale else 0
    OUT.mkdir(exist_ok=True)
    for name, text in files.items():
        (OUT / name).write_text(text, encoding="utf-8")
    print(f"wrote {len(files)} workflows to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
