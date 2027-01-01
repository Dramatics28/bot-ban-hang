"""Khách chặn bot thì ngừng gửi tin hàng loạt; chỉ báo hàng về khi nguồn hết rồi có lại (27/12/2026)."""

from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import SendMessage
from sqlalchemy import func, select
from test_admin_moi import maker  # noqa: F401
from test_customer_api import seed
from test_gia_nguon_thieu_tien import link, sync

from app.models.organization import (
    BotInstance, BotSubscriber, NotificationAudience, NotificationCampaign, NotificationDelivery,
    NotificationDeliveryStatus as TT,
)
from app.models.user import User
from app.services import notifications as tin
from app.services.users import upsert_bot_subscriber

LENH = SendMessage(chat_id=1, text="x")


@pytest.fixture
async def khach(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    monkeypatch.setattr(tin, "SessionLocal", maker)
    async with maker() as s:
        user = await s.scalar(select(User))
        bot = await s.scalar(select(BotInstance))
        bot.is_enabled = True
        user.store_id = bot.store_id
        sub = await upsert_bot_subscriber(s, user=user, bot_instance_id=bot.id, telegram_chat_id=1)
        await s.commit()
        return SimpleNamespace(d=d, user=user.id, bot=bot.id, shop_id=bot.store_id, sub=sub.id)


async def gui(maker, k, monkeypatch, loi, luot=1):  # noqa: F811
    """Xếp một tin rồi chạy `luot` lượt gửi; trả về (trạng thái, số lần gọi Telegram, còn nhận tin)."""
    goi = []

    async def gia(*_):
        goi.append(1)
        if loi:
            raise loi
        return SimpleNamespace(message_id=7)

    monkeypatch.setattr(tin, "send_campaign_message", gia)
    async with maker() as s:
        c = await tin.queue_campaign(s, store_id=k.shop_id, bot_instance_id=k.bot,
                                     audience=NotificationAudience.ALL, message="Chào", created_by="t")
        cid = c.id
        await s.commit()
    for _ in range(luot):
        await tin.deliver_notification_batch(SimpleNamespace())
    async with maker() as s:
        row = await s.scalar(select(NotificationDelivery).where(NotificationDelivery.campaign_id == cid))
        return row.status, len(goi), (await s.get(BotSubscriber, k.sub)).notification_enabled


async def quay_lai(maker, k):  # noqa: F811
    async with maker() as s:
        sub = await upsert_bot_subscriber(s, user=await s.get(User, k.user),
                                          bot_instance_id=k.bot, telegram_chat_id=1)
        await s.commit()
        return sub.notification_enabled


async def test_chan_bot_thi_thu_mot_lan_roi_ngung_va_bat_lai_khi_quay_lai(maker, khach, monkeypatch):  # noqa: F811
    chan = TelegramForbiddenError(LENH, "Forbidden: bot was blocked by the user")
    assert await gui(maker, khach, monkeypatch, chan, luot=3) == (TT.FAILED, 1, False)
    async with maker() as s:  # không còn ai để gửi
        with pytest.raises(ValueError):
            await tin.queue_campaign(s, store_id=khach.shop_id, bot_instance_id=khach.bot,
                                     audience=NotificationAudience.ALL, message="x", created_by="t")
    assert await quay_lai(maker, khach) is True


async def test_khach_tu_tat_thi_khong_tu_bat_lai(maker, khach, monkeypatch):  # noqa: F811
    assert await gui(maker, khach, monkeypatch, None) == (TT.SENT, 1, True)
    async with maker() as s:
        (await s.get(BotSubscriber, khach.sub)).notification_enabled = False
        await s.commit()
    assert await quay_lai(maker, khach) is False


async def test_loi_khac_van_thu_lai_ba_lan(maker, khach, monkeypatch):  # noqa: F811
    loi = TelegramBadRequest(LENH, "Bad Request")
    assert await gui(maker, khach, monkeypatch, loi, luot=4) == (TT.FAILED, 3, True)


async def test_chi_bao_hang_ve_khi_nguon_het_roi_co_lai(maker):  # noqa: F811
    d = await seed(maker, stock=0)
    async with maker() as s:
        (await s.scalar(select(BotInstance))).is_enabled = True
        await s.commit()
    await link(maker, d["product"], [("NGUON_A", 50_000, 5, 5_000_000)])
    so_tin = []
    for ton in (6, 9, 3, 0, 4, 7):
        await sync(maker, d["product"], {"NGUON_A": (50_000, ton)})
        async with maker() as s:
            so_tin.append(await s.scalar(select(func.count(NotificationCampaign.id))))
    assert so_tin == [0, 0, 0, 0, 1, 1]
