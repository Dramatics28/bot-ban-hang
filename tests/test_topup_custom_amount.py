"""Customers can type their own top-up amount.

Run: pytest tests/test_topup_custom_amount.py
"""

import pytest
from test_order_notification_merge import factory, seed  # noqa: F401

from app.bot.keyboards import topup_keyboard
from app.services.payments import create_topup_attempt, parse_topup_amount


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("150000", 150_000), ("150.000", 150_000), ("150,000", 150_000), (" 150k ", 150_000),
        ("15K", 15_000), ("1tr", 1_000_000), ("1.5tr", 1_500_000), ("1,5tr", 1_500_000),
        ("150.000đ", 150_000), ("10000", 10_000), ("100000000", 100_000_000), ("1.5k", None),
        ("9999", None), ("0", None), ("-50000", None), ("abc", None), ("", None),
        ("100000001", None), ("1.5", None), ("12.34.5", None), ("1e6", None),
    ],
)
def test_parse_topup_amount(text, expected):
    assert parse_topup_amount(text) == expected


def test_keyboard_keeps_five_amounts_and_adds_other():
    data = [b.callback_data for row in topup_keyboard().inline_keyboard for b in row]
    assert [d for d in data if d.startswith("topup:")] == [
        f"topup:{a}" for a in (50_000, 100_000, 200_000, 500_000, 1_000_000)
    ]
    assert "topup_other" in data


async def test_topup_attempt_with_typed_amount(factory):
    user_id, _, _ = await seed(factory)
    async with factory() as session:
        attempt = await create_topup_attempt(
            session, user_id=user_id, amount_vnd=parse_topup_amount("15k")
        )
        assert attempt.expected_vnd == 15_000
        with pytest.raises(ValueError):
            await create_topup_attempt(session, user_id=user_id, amount_vnd=9_999)
