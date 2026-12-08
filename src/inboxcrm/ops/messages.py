"""Block Kit cards for alerts, the daily digest, dedupe runs and imports."""

from __future__ import annotations

from typing import Any

Blocks = list[dict[str, Any]]


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _header(text: str) -> dict[str, Any]:
    return {"type": "header", "text": {"type": "plain_text", "text": text[:150]}}


def _context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def alert(row: dict[str, Any]) -> tuple[str, Blocks]:
    """Describe a failed execution and whether it will be retried."""
    retry = (
        f"Retry {row['attempts'] + 1} scheduled for {row['next_attempt_at']:%H:%M:%S} UTC."
        if row["status"] == "pending" and row["next_attempt_at"]
        else "Not retried automatically: open the ops console."
    )
    text = f"Workflow failed: {row['workflow']}"
    return text, [
        _header(f"Workflow failed: {row['workflow']}"),
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Node*\n{row['node'] or '-'}"},
                {"type": "mrkdwn", "text": f"*Status*\n{row['status']}"},
            ],
        },
        _section(f"```{str(row['error'])[:500]}```"),
        _context(f"{retry} · dead letter #{row['id']}"),
    ]


def digest(data: dict[str, Any]) -> tuple[str, Blocks]:
    """Build the daily digest card."""
    cats = data["by_category"]
    status = data["by_status"]
    mix = " · ".join(f"{k} {v}" for k, v in sorted(cats.items())) or "no e-mail"
    text = f"Inbox digest {data['day']}: {data['received']} e-mails"
    return text, [
        _header(f"Inbox digest · {data['day']}"),
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Received*\n{data['received']}"},
                {"type": "mrkdwn", "text": f"*Replies sent*\n{status.get('sent', 0)}"},
                {"type": "mrkdwn", "text": f"*Waiting for approval*\n{data['pending_approvals']}"},
                {"type": "mrkdwn", "text": f"*Open dead letters*\n{data['open_dead_letters']}"},
            ],
        },
        _section(f"*By category*\n{mix}"),
        _context(
            f"Rejected {status.get('rejected', 0)} · expired {status.get('expired', 0)} · "
            f"gave up after retries {data['abandoned']}"
        ),
    ]


def dedupe_summary(
    run_id: int, mode: str, scanned: int, groups: list[dict[str, Any]]
) -> tuple[str, Blocks]:
    """Summarise what a dedupe run found (and, for apply, is about to merge)."""
    high = [g for g in groups if g["confidence"] == "high"]
    medium = len(groups) - len(high)
    merges = sum(len(g["secondary_ids"]) for g in high)
    verb = "will merge" if mode == "apply" else "would merge"
    text = f"CRM dedupe run #{run_id} ({mode}): {len(groups)} duplicate groups"
    return text, [
        _header(f"CRM duplicates · run #{run_id} · {mode.replace('_', ' ')}"),
        _section(
            f"Scanned *{scanned}* contacts, found *{len(groups)}* groups. "
            f"{verb.capitalize()} *{merges}* records ({len(high)} high-confidence groups); "
            f"*{medium}* medium-confidence groups need a person."
        ),
        _context("Report and undo: ops console → Dedupe runs"),
    ]


def import_summary(import_id: int, filename: str, report: dict[str, Any]) -> tuple[str, Blocks]:
    """Summarise the validation result of a spreadsheet import."""
    text = (
        f"Import #{import_id} {filename}: {len(report['valid'])} valid, "
        f"{len(report['invalid'])} rejected"
    )
    lines = [f"• row {e['row']}: {', '.join(e['errors'])}" for e in report["invalid"][:8]]
    blocks: Blocks = [
        _header(f"Contact import · {filename}"[:150]),
        _section(
            f"*{report['total']}* rows · *{len(report['valid'])}* valid · "
            f"*{len(report['invalid'])}* rejected"
        ),
    ]
    if lines:
        blocks.append(_section("*Rejected rows*\n" + "\n".join(lines)))
    if report["warnings"]:
        blocks.append(_context(" · ".join(report["warnings"])))
    return text, blocks
