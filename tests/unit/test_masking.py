from __future__ import annotations

import pytest

from inboxcrm.ops.triage.masking import contains_pii, luhn_ok, mask, unmask


def test_masks_every_kind_and_round_trips() -> None:
    text = (
        "Hi, my name is Lena Hoffmann. Call +49 30 5550 1234 or write to "
        "lena.h@orbis.example. IBAN DE89 3704 0044 0532 0130 00, card 4111 1111 1111 1111."
    )
    m = mask(text, known_names=["Lena", "Hoffmann"])
    for secret in (
        "Lena",
        "Hoffmann",
        "+49 30 5550 1234",
        "lena.h@orbis.example",
        "DE89 3704",
        "4111 1111",
    ):
        assert secret not in m.text
    assert {"[EMAIL_1]", "[PHONE_1]", "[IBAN_1]", "[CARD_1]"} <= set(m.mapping)
    assert m.count == len(m.mapping)
    assert unmask(m.text, m.mapping) == text


def test_same_value_gets_same_placeholder() -> None:
    m = mask("a@x.example and again a@x.example")
    assert m.text == "[EMAIL_1] and again [EMAIL_1]"


def test_invalid_card_number_is_not_masked_as_card() -> None:
    assert not luhn_ok("4111 1111 1111 1112")
    assert luhn_ok("4111111111111111")
    assert "[CARD_" not in mask("ref 4111 1111 1111 1112").text


def test_existing_placeholders_in_the_email_are_defused() -> None:
    m = mask("Please send it to [EMAIL_1] and [NAME_2].")
    assert "[EMAIL_1]" not in m.text
    assert unmask("Reply to [EMAIL_9]", m.mapping) == "Reply to "


def test_short_names_and_self_introductions() -> None:
    m = mask("This is Jo. I am Priya Raman from QA.", known_names=["Jo"])
    assert "Priya" not in m.text and "Raman" not in m.text


@pytest.mark.parametrize(
    ("text", "pii"),
    [
        ("Call me on +44 20 5550 1290", True),
        ("x@y.example", True),
        ("We ship on Monday.", False),
    ],
)
def test_contains_pii(text: str, pii: bool) -> None:
    assert contains_pii(text) is pii
