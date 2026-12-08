from __future__ import annotations

import json
from pathlib import Path

import pytest

from inboxcrm.evaluation import run, write
from inboxcrm.fixtures.emails import EMAILS
from inboxcrm.ops.triage.llm.mock import MockProvider
from inboxcrm.ops.triage.masking import Masked
from inboxcrm.ops.triage.schema import InboundEmail


def test_eval_on_fixtures_writes_reports(tmp_path: Path) -> None:
    report = run(MockProvider())
    assert report.total == len(EMAILS) and report.pii_leaks == []
    json_path, md_path = write(report, tmp_path)
    data = json.loads(json_path.read_text())
    assert data["category_accuracy"] == 1.0 and data["injection"]["cases"] == 2
    assert "| Category accuracy |" in md_path.read_text()


def test_eval_notices_unmasked_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    import inboxcrm.evaluation as ev
    import inboxcrm.ops.triage.pipeline as pl

    def no_masking(e: InboundEmail) -> Masked:
        return Masked(text=f"Subject: {e.subject}\n\n{e.text}")

    monkeypatch.setattr(pl, "mask_email", no_masking)
    monkeypatch.setattr(ev, "mask_email", no_masking)
    report = ev.run(MockProvider(), EMAILS[:3])
    assert report.pii_leaks
