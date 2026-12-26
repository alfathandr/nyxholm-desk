"""Regression tests: phone masking never damages numeric ids, separated phones are masked."""

from __future__ import annotations

import pytest

from app.notifications import scrub_event_payload
from app.redaction import redact, scrub_text

ID_LIKE = "6281234567890"  # numeric broker id that happens to look like a phone number


@pytest.mark.parametrize("key", ["positionId", "orderId", "id", "dealId", "ticket"])
def test_redact_keeps_numeric_ids(key: str) -> None:
    out = redact({key: ID_LIKE, "nested": [{key: "081234567890"}]})
    assert out[key] == ID_LIKE
    assert out["nested"][0][key] == "081234567890"


def test_redact_still_masks_phone_in_free_text_and_strips_secrets_on_id_keys() -> None:
    out = redact(
        {
            "positionId": ID_LIKE,
            "message": "hubungi 081234567890 untuk posisi",
            "orderId": "abc-rahasia-123",
        },
        secrets=["rahasia"],
    )
    assert out["positionId"] == ID_LIKE
    assert "081234567890" not in out["message"]
    assert "rahasia" not in out["orderId"]


@pytest.mark.parametrize(
    "phone",
    ["0812-3456-7890", "+62 812 3456 7890", "+62-812-3456-7890", "0812 3456 789", "081234567890"],
)
def test_scrub_text_masks_separated_phones(phone: str) -> None:
    out = scrub_text(f"Kirim ke {phone} ya.")
    assert phone not in out
    digits = "".join(c for c in phone if c.isdigit())
    assert digits not in "".join(c for c in out if c.isdigit())
    assert out.startswith("Kirim ke ") and out.endswith(" ya.")
    red = redact({"note": f"WA {phone}"})
    assert phone not in red["note"]


def test_scrub_text_leaves_hash_ids_prices_and_dates() -> None:
    text = f"Posisi #{ID_LIKE} ditutup di 3502.20 pada 2026-12-13 08:15 WIB"
    assert scrub_text(text) == text


def test_event_payload_keeps_ids_masks_free_text() -> None:
    out = scrub_event_payload(
        {
            "positionId": ID_LIKE,
            "ticket": "081234567890",
            "reason": "Pemilik 0812-3456-7890 menutup posisi",
        },
        (),
    )
    assert out["positionId"] == ID_LIKE and out["ticket"] == "081234567890"
    assert "0812-3456-7890" not in out["reason"]
