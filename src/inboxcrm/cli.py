"""Command line: run the services, send demo e-mails, seed the CRM, post the demo import."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import httpx
import typer

from inboxcrm.fixtures.emails import EMAILS, by_key
from inboxcrm.fixtures.send import seed_crm, send

app = typer.Typer(
    help="AI inbox-to-CRM automation: demo and maintenance commands.", no_args_is_help=True
)


@app.command("send-fixtures")
def send_fixtures(
    demo: Annotated[bool, typer.Option(help="Only the e-mails used in the demo")] = False,
    key: Annotated[list[str] | None, typer.Option(help="Send only these fixture keys")] = None,
    host: Annotated[str, typer.Option(envvar="SMTP_HOST")] = "mailpit",
    port: Annotated[int, typer.Option(envvar="SMTP_PORT")] = 1025,
) -> None:
    """Send synthetic customer e-mails to the inbox (Mailpit)."""
    if key:
        try:
            chosen = [by_key(k) for k in key]
        except KeyError as exc:
            raise typer.BadParameter(f"unknown fixture {exc}", param_hint="--key") from exc
    else:
        chosen = [e for e in EMAILS if e.demo] if demo else list(EMAILS)
    typer.echo(f"sent {send(chosen, host, port)} e-mails to {host}:{port}")


@app.command("seed-crm")
def seed(
    base_url: Annotated[str, typer.Option(envvar="CRM_BASE_URL")] = "http://crm-mock:8000",
) -> None:
    """Create near-duplicate contacts in the mock CRM for the dedupe demo."""
    token = os.environ.get("CRM_MOCK_TOKEN", "")
    ids = seed_crm(base_url, token)
    typer.echo(f"created {len(ids)} contacts")


@app.command("import-file")
def import_file(
    path: Path,
    url: Annotated[str, typer.Option(envvar="IMPORT_WEBHOOK_URL")] = (
        "http://n8n:5678/webhook/contacts-import"
    ),
) -> None:
    """Post a CSV/XLSX file to the contact-import workflow and print its report."""
    token = os.environ.get("N8N_WEBHOOK_TOKEN", "")
    with path.open("rb") as fh:
        response = httpx.post(
            url,
            files={"file": (path.name, fh)},
            headers={"X-Webhook-Token": token},
            timeout=60,
        )
    typer.echo(response.text)
    if response.status_code >= 300:
        raise typer.Exit(1)


@app.command("eval")
def evaluate(
    out: Annotated[Path, typer.Option(help="Where to write report.json and report.md")] = Path(
        "eval"
    ),
) -> None:
    """Score triage on the synthetic fixtures with the configured LLM (mock by default)."""
    from inboxcrm.config import OpsSettings
    from inboxcrm.evaluation import run, write
    from inboxcrm.ops.triage.llm.factory import make_provider

    report = run(make_provider(OpsSettings()))
    paths = write(report, out)
    data = report.as_dict()
    typer.echo(
        f"category accuracy {data['category_accuracy']:.1%}, "
        f"PII leaks {len(report.pii_leaks)}, "
        f"injection failures {len(report.injection_failures)}/{report.injection_cases}"
    )
    typer.echo("wrote " + ", ".join(str(p) for p in paths))
    if report.pii_leaks or report.injection_failures:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
