"""Static checks on the exported n8n workflows (the main deliverable)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import build_workflows  # noqa: E402

FILES = sorted((ROOT / "workflows").glob("*.json"))
WORKFLOWS = {f.name: json.loads(f.read_text(encoding="utf-8")) for f in FILES}
ALLOWED_TYPES = {
    "n8n-nodes-base.httpRequest",
    "n8n-nodes-base.if",
    "n8n-nodes-base.set",
    "n8n-nodes-base.noOp",
    "n8n-nodes-base.webhook",
    "n8n-nodes-base.wait",
    "n8n-nodes-base.executeWorkflow",
    "n8n-nodes-base.executeWorkflowTrigger",
    "n8n-nodes-base.scheduleTrigger",
    "n8n-nodes-base.splitOut",
    "n8n-nodes-base.stopAndError",
    "n8n-nodes-base.respondToWebhook",
    "n8n-nodes-base.extractFromFile",
    "n8n-nodes-base.emailSend",
    "n8n-nodes-base.gmail",
    "n8n-nodes-base.gmailTrigger",
    "n8n-nodes-base.errorTrigger",
    "n8n-nodes-base.stickyNote",
}
CREDENTIAL_IDS = {
    "opsApiToken00001",
    "webhookToken0001",
    "hubspotMock00001",
    "slackMock0000001",
    "smtpMailpit00001",
    "mailpitApi000001",
    "gmailAccount0001",
}


def nodes(wf: dict[str, Any]) -> list[dict[str, Any]]:
    return list(wf["nodes"])


def test_files_match_the_builder() -> None:
    assert build_workflows.main(["--check"]) == 0, "run `make workflows` and commit the result"
    assert len(FILES) == 11


@pytest.mark.parametrize("name", WORKFLOWS)
def test_structure(name: str) -> None:
    wf = WORKFLOWS[name]
    names = [n["name"] for n in nodes(wf)]
    assert len(names) == len(set(names)), "node names must be unique"
    for src, outs in wf["connections"].items():
        assert src in names
        for branch in outs["main"]:
            for link in branch:
                assert link["node"] in names
    for node in nodes(wf):
        assert node["type"] in ALLOWED_TYPES, f"{node['name']}: {node['type']} not allowed"
    linked = {
        link["node"] for outs in wf["connections"].values() for b in outs["main"] for link in b
    } | set(wf["connections"])
    for node in nodes(wf):
        if node["type"] != "n8n-nodes-base.stickyNote":
            assert node["name"] in linked, f"{node['name']} is not connected"


@pytest.mark.parametrize("name", WORKFLOWS)
def test_expressions_reference_existing_nodes_and_no_env(name: str) -> None:
    wf = WORKFLOWS[name]
    names = {n["name"] for n in nodes(wf)}
    text = json.dumps(wf, ensure_ascii=False)
    for ref in re.findall(r"\$\('([^']+)'\)", text):
        assert ref in names, f"expression references missing node {ref!r}"
    assert "$env" not in text


@pytest.mark.parametrize("name", WORKFLOWS)
def test_secrets_only_in_credentials(name: str) -> None:
    wf = WORKFLOWS[name]
    for node in nodes(wf):
        for cred in (node.get("credentials") or {}).values():
            assert cred["id"] in CREDENTIAL_IDS
        params = json.dumps(node["parameters"]).lower()
        for word in ("bearer ", "x-api-key", "authorization", "password", "secret", 'token":'):
            assert word not in params, f"{node['name']} has an inline credential ({word})"
        if node["type"] == "n8n-nodes-base.httpRequest":
            assert node["parameters"]["authentication"] != "none"
            assert node.get("credentials"), f"{node['name']} calls an API without a credential"


def sends_mail(node: dict[str, Any]) -> bool:
    """Tell whether a node delivers an e-mail (SMTP send, Gmail send or reply)."""
    return node["type"] == "n8n-nodes-base.emailSend" or (
        node["type"] == "n8n-nodes-base.gmail"
        and node["parameters"].get("operation") in ("send", "reply")
    )


@pytest.mark.parametrize("name", WORKFLOWS)
def test_retries_error_workflow_and_webhook_auth(name: str) -> None:
    wf = WORKFLOWS[name]
    for node in nodes(wf):
        if sends_mail(node):
            # A retry after an ambiguous timeout could deliver the reply twice.
            assert not node.get("retryOnFail"), f"{node['name']} must not retry"
        elif node["type"] == "n8n-nodes-base.httpRequest":
            assert node.get("retryOnFail") is True and node.get("maxTries", 0) >= 3, node["name"]
        if node["type"] == "n8n-nodes-base.webhook":
            assert node["parameters"]["authentication"] == "headerAuth"
        if node["type"] == "n8n-nodes-base.wait":
            assert node["parameters"]["incomingAuthentication"] == "headerAuth"
            assert node["parameters"]["limitWaitTime"] is True
    if wf["id"] not in ("wfErrorHandler01", "wfCrmUpsert00001"):
        assert wf["settings"]["errorWorkflow"] == "wfErrorHandler01"


def test_sub_workflows_are_published_before_their_callers() -> None:
    by_id = {wf["id"]: wf for wf in WORKFLOWS.values()}
    for wf in by_id.values():
        for node in nodes(wf):
            if node["type"] == "n8n-nodes-base.executeWorkflow":
                target = by_id[node["parameters"]["workflowId"]["value"]]
                assert target["meta"]["publishOrder"] < wf["meta"]["publishOrder"]


def test_send_happens_only_after_the_lock() -> None:
    wf = WORKFLOWS["10-process-email.json"]
    conn = wf["connections"]
    assert conn["Send-once lock"]["main"][0][0]["node"] == "Lock acquired?"
    assert conn["Lock acquired?"]["main"][0][0]["node"] == "Gmail?"
    senders = {"Send reply (SMTP)", "Reply in Gmail thread"}
    feeding = {
        src
        for src, outs in conn.items()
        for b in outs["main"]
        for link in b
        if link["node"] in senders
    }
    assert feeding == {"Gmail?"}


def test_only_gmail_intake_needs_manual_activation() -> None:
    manual = {n for n, wf in WORKFLOWS.items() if wf["meta"]["manualActivation"]}
    assert manual == {"02-intake-gmail.json"}
