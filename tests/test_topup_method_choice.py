"""Nạp tiền: chọn cách nạp trước (VND, Binance Pay, BEP20, TRC20) rồi mới chọn số tiền.


Run: pytest tests/test_topup_method_choice.py
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.bot import handlers
from app.bot.keyboards import topup_keyboard, topup_method_keyboard


def _data(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def test_method_keyboard_lists_methods_in_order():
    markup = topup_method_keyboard(["vnd", "pay", "bep20", "trc20"])
    assert _data(markup) == [
        "topup_method:vnd", "topup_method:pay", "topup_method:bep20", "topup_method:trc20",
        "wallet_history",
    ]
    texts = _texts(markup)
    assert "🏦 Chuyển khoản VND" in texts
    assert "💲 USDT · TRC20 (Tron)" in texts


def test_amount_keyboard_carries_method():
    data = _data(topup_keyboard("vi", "bep20", can_change_method=True))
    assert [d for d in data if d.startswith("topup:")] == [
        f"topup:{a}:bep20" for a in (50_000, 100_000, 200_000, 500_000, 1_000_000)
    ]
    assert "topup_other:bep20" in data
    assert "wallet_topup" in data  # nút Đổi cách nạp
    assert "wallet_topup" not in _data(topup_keyboard("vi", "vnd"))


class FakeMessage:
    def __init__(self, photo=None):
        self.photo = photo
        self.calls = []

    async def edit_text(self, text, reply_markup=None):
        self.calls.append(("edit", text, reply_markup))

    async def answer(self, text, reply_markup=None):
        self.calls.append(("answer", text, reply_markup))

    async def answer_photo(self, photo, caption, reply_markup=None):
        self.calls.append(("photo", caption, reply_markup))


class FakeCallback:
    def __init__(self, data, message=None):
        self.data = data
        self.message = message or FakeMessage()
        self.bot = SimpleNamespace(id=1)
        self.from_user = SimpleNamespace(id=42)
        self.alerts = []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append((text, show_alert))


class FakeSession:
    @asynccontextmanager
    async def begin(self):
        yield


@asynccontextmanager
async def fake_session_local():
    yield FakeSession()


@pytest.fixture
def env(monkeypatch):
    """Giả lập cấu hình thanh toán: state['vnd'] bật/tắt ngân hàng, state['usdt'] là các mạng."""
    state = {"vnd": True, "usdt": ["pay", "bep20", "trc20"], "usdt_calls": []}
    bank = SimpleNamespace(
        id=7, bank_name="MB", account_number="123", account_name="SHOP"
    )

    async def payment_account(session, bot):
        return bank if state["vnd"] else None

    async def usdt_account(session, bot):
        return object() if state["usdt"] else None

    async def language(session, callback):
        return "vi"

    async def find_user(session, telegram_user_id):
        return SimpleNamespace(id=5, language_code="vi")

    async def find_bot(session, bot_id):
        return SimpleNamespace(partner_id=None)

    async def create_attempt(session, **kwargs):
        state["vnd_attempt"] = kwargs
        return SimpleNamespace(payment_code="NAP123", payment_account_id=None)

    async def payment_config(session):
        return None

    async def usdt_payment(target, bot_id, user_id, kind, ref, method, *, edit=False):
        state["usdt_calls"].append((kind, ref, method))
        return None

    monkeypatch.setattr(handlers, "SessionLocal", fake_session_local)
    monkeypatch.setattr(handlers, "_payment_account_for_bot", payment_account)
    monkeypatch.setattr(handlers, "ready_usdt_account", usdt_account)
    monkeypatch.setattr(
        handlers, "ready_methods", lambda account: list(state["usdt"]) if account else []
    )
    monkeypatch.setattr(handlers, "_callback_language", language)
    monkeypatch.setattr(handlers, "_find_user", find_user)
    monkeypatch.setattr(handlers, "_find_bot_instance", find_bot)
    monkeypatch.setattr(handlers, "create_topup_attempt", create_attempt)
    monkeypatch.setattr(handlers, "get_payment_configuration", payment_config)
    monkeypatch.setattr(handlers, "payment_qr_url", lambda **kwargs: None)
    monkeypatch.setattr(handlers, "_usdt_payment", usdt_payment)
    return state


async def test_topup_shows_method_chooser_first(env):
    callback = FakeCallback("wallet_topup")
    await handlers.wallet_topup(callback)
    kind, text, markup = callback.message.calls[-1]
    assert kind == "edit" and "Chọn cách nạp" in text
    assert _data(markup)[:4] == [
        "topup_method:vnd", "topup_method:pay", "topup_method:bep20", "topup_method:trc20"
    ]


async def test_single_method_goes_straight_to_amounts(env):
    env["usdt"] = []
    callback = FakeCallback("wallet_topup")
    await handlers.wallet_topup(callback)
    _, text, markup = callback.message.calls[-1]
    assert "Chuyển khoản VND" in text
    assert "topup:50000:vnd" in _data(markup)
    assert "wallet_topup" not in _data(markup)


async def test_no_method_alerts(env):
    env["usdt"], env["vnd"] = [], False
    callback = FakeCallback("wallet_topup")
    await handlers.wallet_topup(callback)
    assert callback.message.calls == []
    assert callback.alerts[-1][1] is True


async def test_choose_method_then_amount_for_trc20(env):
    callback = FakeCallback("topup_method:trc20")
    await handlers.choose_topup_method(callback)
    _, text, markup = callback.message.calls[-1]
    assert "TRC20" in text
    assert "topup:100000:trc20" in _data(markup)

    state = SimpleNamespace(clear=_noop)
    await handlers.create_wallet_topup(FakeCallback("topup:100000:trc20"), state)
    assert env["usdt_calls"] == [("t", "100000", "trc20")]
    assert "vnd_attempt" not in env  # không tạo lệnh chuyển khoản VND


async def test_disabled_method_is_refused(env):
    env["usdt"] = ["pay"]
    callback = FakeCallback("topup_method:bep20")
    await handlers.choose_topup_method(callback)
    assert callback.message.calls == []
    assert callback.alerts[-1][1] is True


async def test_vnd_shows_bank_without_usdt_button(env):
    callback = FakeCallback("topup:50000:vnd")
    await handlers.create_wallet_topup(callback, SimpleNamespace(clear=_noop))
    _, text, markup = callback.message.calls[-1]
    assert "NAP123" in text
    assert env["usdt_calls"] == []
    assert not any((d or "").startswith("usdt:") for d in _data(markup))


async def test_old_button_without_method_still_uses_vnd(env):
    callback = FakeCallback("topup:50000")
    await handlers.create_wallet_topup(callback, SimpleNamespace(clear=_noop))
    assert env["vnd_attempt"]["amount_vnd"] == 50_000


async def _noop():
    return None
