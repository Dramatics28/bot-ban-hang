"""Admin reply tin "Đơn giao tay" thì đơn phải được giao, dù đang dở bước nhập nào của bot.

Run: pytest tests/test_reply_don_giao_tay.py
"""

from datetime import UTC, datetime
from itertools import count
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import select
from test_admin_moi import maker  # noqa: F401  (fixture maker)
from test_nut_huy_don_loi import ADMIN, seed

from app.bot import handlers
from app.bot.handlers import PurchaseForm, TopupForm
from app.core.security import decrypt_secret
from app.models.payment import ServiceWorkOrder, ServiceWorkStatus
from app.services.admin_telegram import REPLY_HINT
from app.web.webhooks import telegram_dispatcher, telegram_rate_limiter

ALERT = f"🔔 Đơn giao tay DH-FMDTL-VYPHQ\n{REPLY_HINT}"
CUSTOMER = 7
STEPS = [None, PurchaseForm.quantity, PurchaseForm.payment, PurchaseForm.service_input,
         TopupForm.amount]
numbers = count(1)


class FakeBot(Bot):
    """Bot thật của aiogram, chỉ không gọi mạng: ghi lại các tin định gửi."""

    def __init__(self):
        super().__init__("42:TEST")
        self.sent = []

    async def __call__(self, method, request_timeout=None):
        if isinstance(method, SendMessage):
            self.sent.append(method.text)
        return AsyncMock()


@pytest.fixture
async def chat(maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    await seed(maker, ServiceWorkStatus.READY)
    telegram_dispatcher.storage.storage.clear()
    telegram_rate_limiter._events.clear()
    bot = FakeBot()

    async def send(text, *, step=None, sender=ADMIN, reply=ALERT):
        key = StorageKey(bot_id=bot.id, chat_id=sender, user_id=sender)
        await telegram_dispatcher.storage.set_state(key, step)
        now, room = datetime.now(UTC), Chat(id=sender, type="private")
        replied = reply and Message(
            message_id=1, date=now, chat=room, text=reply,
            from_user=User(id=bot.id, is_bot=True, first_name="Shop"),
        )
        await telegram_dispatcher.feed_update(bot, Update(
            update_id=next(numbers),
            message=Message(
                message_id=2, date=now, chat=room, text=text, reply_to_message=replied or None,
                from_user=User(id=sender, is_bot=False, first_name="A"),
            ),
        ))
        async with maker() as s:
            job = await s.scalar(select(ServiceWorkOrder))
        state = await telegram_dispatcher.storage.get_state(key)
        return bot.sent, job, state

    yield send
    telegram_dispatcher.storage.storage.clear()


@pytest.mark.parametrize("step", STEPS)
async def test_reply_giao_don_du_dang_do_buoc_nao(chat, step):
    sent, job, state = await chat("Tài khoản thử\nMật khẩu thử", step=step)
    assert len(sent) == 1 and "✅ Đã giao đơn" in sent[0]
    assert job.status == ServiceWorkStatus.SUBMITTED
    assert decrypt_secret(job.result_encrypted) == "Tài khoản thử\nMật khẩu thử"
    assert state == (step.state if step else None)  # món đang mua dở vẫn còn đó


async def test_reply_bang_so_la_noi_dung_giao_khong_phai_so_luong(chat):
    _, job, _ = await chat("2", step=PurchaseForm.quantity)
    assert decrypt_secret(job.result_encrypted) == "2"


@pytest.mark.parametrize("kwargs", [
    {"sender": CUSTOMER},  # khách reply, không phải admin
    {"reply": None},  # admin gõ thường, không reply
    {"reply": "🔢 Chọn số lượng muốn mua"},  # admin reply tin khác của bot
])
async def test_con_lai_van_la_buoc_nhap_so_luong(chat, kwargs):
    sent, job, _ = await chat("Done", step=PurchaseForm.quantity, **kwargs)
    assert len(sent) == 1 and "số nguyên" in sent[0]
    assert job.status == ServiceWorkStatus.READY


async def test_lenh_start_khong_bi_giao_cho_khach(chat):
    _, job, state = await chat("/start", step=PurchaseForm.quantity)
    assert job.status == ServiceWorkStatus.READY and state is None
