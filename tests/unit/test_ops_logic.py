from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from inboxcrm.chat_mock.mrkdwn import render
from inboxcrm.fixtures.emails import CRM_SEED_CONTACTS
from inboxcrm.ops import messages
from inboxcrm.ops.csv_intake import MAX_ROWS, validate_rows
from inboxcrm.ops.dedupe import email_key, name_key, phone_key, plan, restorable
from inboxcrm.ops.n8n import N8nClient, N8nError


def seeded() -> list[dict[str, object]]:
    return [{"id": str(100 + i), "properties": dict(p)} for i, p in enumerate(CRM_SEED_CONTACTS)]


def test_dedupe_groups_the_seeded_duplicates() -> None:
    groups = plan(seeded())
    assert [g.confidence for g in groups] == ["high", "high", "medium"]
    mara = next(g for g in groups if "100" in [g.primary_id, *g.secondary_ids])
    assert mara.primary_id == "100"  # more fields filled
    assert "same e-mail" in mara.reasons
    paolo = next(g for g in groups if "104" in [g.primary_id, *g.secondary_ids])
    assert paolo.reasons == ["same phone"]
    lena = groups[2]
    assert lena.reasons == ["same name and domain"]
    assert all("106" not in [g.primary_id, *g.secondary_ids] for g in groups)


def test_dedupe_keys() -> None:
    assert email_key("Mara.L+x@Halden.example") == "mara.l@halden.example"
    assert email_key("nope") is None
    assert phone_key("+39 02 5550 1188") == phone_key("0039 0255501188")
    assert phone_key("12") is None and phone_key(None) is None
    assert name_key({"firstname": "P.", "lastname": "Ferri", "email": "p@f.example"}) is None
    assert restorable({"email": "a", "hs_object_id": "1", "phone": "", "x": None}) == {"email": "a"}


def test_csv_validation_reasons() -> None:
    rows = [
        {"Email": "a@lab.example", "First Name": "A", "Website": "https://www.lab.example/x"},
        {"Email": "bad", "First Name": "B"},
        {"Email": "A@lab.example"},
        {"Email": "c@lab.example", "Company": "=cmd()"},
        {"Email": "d@lab.example", "Phone": "12"},
        {"Email": "e@mail.example", "Phone": "+44 20 5550 1290", "Fax": "x"},
    ]
    report = validate_rows(rows)
    assert report.total == 6 and [r.row for r in report.valid] == [1, 6]
    assert report.valid[0].company == {"name": "Lab", "domain": "lab.example"}
    assert report.valid[1].company is None  # free-mail
    errors = {e.row: e.errors[0] for e in report.invalid}
    assert errors == {
        2: "invalid e-mail address",
        3: "duplicate of row 1",
        4: "company looks like a spreadsheet formula",
        5: "phone number has an invalid length",
    }
    assert report.warnings == ["ignored columns: Fax"]


def test_csv_without_email_column_and_row_limit() -> None:
    assert validate_rows([{"Name": "x"}]).invalid[0].errors == ["no e-mail column"]
    big = validate_rows([{"email": f"u{i}@x.example"} for i in range(MAX_ROWS + 3)])
    assert big.total == MAX_ROWS and big.warnings[0].startswith("only the first")


def _client(handler: httpx.MockTransport) -> tuple[N8nClient, list[float]]:
    waits: list[float] = []
    return N8nClient("http://n8n:5678", "tok", httpx.Client(transport=handler), waits.append), waits


def test_n8n_client_retries_server_errors_and_sends_the_token() -> None:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503 if len(calls) < 3 else 200)

    client, waits = _client(httpx.MockTransport(handle))
    client.resume("http://n8n:5678/webhook-waiting/12?signature=x", {"decision": "approved"})
    assert len(calls) == 3 and waits == [0.3, 0.6]
    assert calls[0].headers["X-Webhook-Token"] == "tok"


def test_n8n_client_refuses_foreign_urls_and_gives_up() -> None:
    client, _ = _client(httpx.MockTransport(lambda r: httpx.Response(404)))
    for url in (
        "http://evil.example/webhook-waiting/1",
        "http://n8n:5678/webhook-waiting/../x",
        "http://n8n:5678/webhook-waiting/1@evil.example",
    ):
        with pytest.raises(N8nError):
            client.resume(url, {})
    with pytest.raises(N8nError):
        client.webhook("bad/path", {})
    with pytest.raises(N8nError):
        client.webhook("crm-dedupe", {})  # 404 is not retried

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    client, waits = _client(httpx.MockTransport(down))
    with pytest.raises(N8nError):
        client.webhook("crm-dedupe", {})
    assert len(waits) == 2


def test_message_builders() -> None:
    row = {
        "id": 7,
        "workflow": "Inbox",
        "node": None,
        "error": "boom",
        "status": "pending",
        "attempts": 0,
        "next_attempt_at": datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
    }
    text, blocks = messages.alert(row)
    assert text == "Workflow failed: Inbox" and "Retry 1 scheduled" in str(blocks)
    assert "Not retried" in str(messages.alert({**row, "status": "abandoned"})[1])
    _, d = messages.digest(
        {
            "day": "2026-01-01",
            "received": 3,
            "by_category": {"lead": 2},
            "by_status": {"sent": 1},
            "pending_approvals": 1,
            "open_dead_letters": 0,
            "abandoned": 0,
        }
    )
    assert "lead 2" in str(d)
    groups = [
        {"confidence": "high", "secondary_ids": ["2"]},
        {"confidence": "medium", "secondary_ids": ["4"]},
    ]
    assert "Would merge *1*" in str(messages.dedupe_summary(1, "dry_run", 8, groups)[1])
    report = {
        "total": 2,
        "valid": [{}],
        "invalid": [{"row": 2, "errors": ["bad"]}],
        "warnings": ["w"],
    }
    t, b = messages.import_summary(3, "c.csv", report)
    assert t == "Import #3 c.csv: 1 valid, 1 rejected" and len(b) == 4


def test_mrkdwn_renders_safely() -> None:
    html = str(
        render(
            "*bold* _it_ `code` <https://k.example|site> <javascript:x|x> <@U1> &lt;b&gt; <script>",
            {"U1": "Alex"},
        )
    )
    assert "<strong>bold</strong>" in html and "<em>it</em>" in html and "<code>code</code>" in html
    assert 'href="https://k.example"' in html and 'href="javascript' not in html
    assert "@Alex" in html and "<script>" not in html
    assert "<blockquote" in str(render("> quoted"))
    assert "<pre" in str(render("```x```"))


def _contact(cid: str, **props: str) -> dict[str, object]:
    return {"id": cid, "properties": props}


def test_dedupe_never_merges_through_a_medium_link() -> None:
    contacts = [
        # A and B: same name at the same domain only (medium) ...
        _contact("1", firstname="Ana", lastname="Pires", email="ana@lab.example"),
        _contact("2", firstname="Ana", lastname="Pires", email="a.pires@lab.example"),
        # ... B and C: same e-mail apart from a +tag (high).
        _contact("3", firstname="A.", lastname="Pires", email="a.pires+x@lab.example"),
        # Two people behind one switchboard number: medium, never merged.
        _contact(
            "4",
            firstname="Jo",
            lastname="Berg",
            email="jo@clinic.example",
            phone="+49 40 5550 0100",
        ),
        _contact(
            "5",
            firstname="Kim",
            lastname="Lund",
            email="kim@clinic.example",
            phone="+49 40 5550 0100",
        ),
    ]
    groups = plan(contacts)
    high = [g for g in groups if g.confidence == "high"]
    assert [sorted([g.primary_id, *g.secondary_ids]) for g in high] == [["2", "3"]]
    medium = [sorted([g.primary_id, *g.secondary_ids]) for g in groups if g.confidence == "medium"]
    assert ["1", "2", "3"] in medium and ["4", "5"] in medium


def test_n8n_client_treats_404_after_a_lost_response_as_already_resumed() -> None:
    from inboxcrm.ops.n8n import AlreadyResumedError

    seen: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) == 1:
            raise httpx.ReadTimeout("no answer")  # n8n may have resumed already
        return httpx.Response(404)

    client, _ = _client(httpx.MockTransport(flaky))
    with pytest.raises(AlreadyResumedError):
        client.resume("http://n8n:5678/webhook-waiting/7?signature=x", {})

    calls: list[int] = []

    def refused(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("down")  # never reached n8n
        return httpx.Response(404)

    client, _ = _client(httpx.MockTransport(refused))
    with pytest.raises(N8nError) as err:
        client.resume("http://n8n:5678/webhook-waiting/7?signature=x", {})
    assert not isinstance(err.value, AlreadyResumedError)
