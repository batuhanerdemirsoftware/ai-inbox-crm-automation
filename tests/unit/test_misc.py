from __future__ import annotations

import json
import smtplib
from email import message_from_bytes

import httpx
import pytest
from typer.testing import CliRunner

from inboxcrm import cli
from inboxcrm.fixtures import send
from inboxcrm.fixtures.emails import CRM_SEED_CONTACTS, EMAILS, by_key
from inboxcrm.logging import configure_logging, get_logger


def test_fixtures_are_synthetic_and_unique() -> None:
    keys = [e.key for e in EMAILS]
    assert len(keys) == len(set(keys)) == 21
    for e in EMAILS:
        assert e.from_email.endswith(".example")
        assert e.message_id.endswith("@fixtures.kestrel-labware.example")
    with pytest.raises(KeyError):
        by_key("nope")


def test_build_sets_message_id_and_attachments() -> None:
    e = next(e for e in EMAILS if e.attachments)
    raw = bytes(send.build(e))
    msg = message_from_bytes(raw)
    assert msg["Message-ID"] == f"<{e.message_id}>"
    assert any(p.get_filename() == e.attachments[0] for p in msg.walk())


def test_send_and_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            pass

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def send_message(self, msg: object) -> None:
            sent.append(str(msg["Message-ID"]))  # type: ignore[index]

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    assert send.send(EMAILS[:2], "mailpit", 1025) == 2
    assert len(sent) == 2

    seen: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        return httpx.Response(409 if len(seen) == 1 else 201, json={"id": str(len(seen))})

    real = httpx.Client
    monkeypatch.setattr(
        send.httpx, "Client", lambda **kw: real(**kw, transport=httpx.MockTransport(handle))
    )
    assert len(send.seed_crm("http://crm", "t")) == len(CRM_SEED_CONTACTS) - 1


def test_cli_send_fixtures_selects_demo_or_key(monkeypatch: pytest.MonkeyPatch) -> None:
    picked: list[list[str]] = []
    monkeypatch.setattr(
        cli,
        "send",
        lambda emails, host, port: picked.append([e.key for e in emails]) or len(emails),
    )
    runner = CliRunner()
    assert runner.invoke(cli.app, ["send-fixtures", "--key", "spam-seo"]).exit_code == 0
    assert picked[-1] == ["spam-seo"]
    assert runner.invoke(cli.app, ["send-fixtures", "--demo"]).exit_code == 0
    assert picked[-1] == [e.key for e in EMAILS if e.demo]
    bad = runner.invoke(cli.app, ["send-fixtures", "--key", "nope"])
    assert bad.exit_code == 2 and "unknown fixture" in bad.output


def test_logs_are_json_and_redact_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")
    get_logger("t").info("event", api_key="k-123", password="p", ok="visible")
    line = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert line["api_key"] == "***" and line["password"] == "***" and line["ok"] == "visible"
