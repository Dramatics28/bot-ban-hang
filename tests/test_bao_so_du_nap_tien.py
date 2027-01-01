"""Tin Telegram cho admin: nguồn API sắp hết số dư, và ai vừa nạp tiền.

Chạy: pytest tests/test_bao_so_du_nap_tien.py (SQLite, không gọi mạng)
"""

import sys
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import DateTime, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.security import encrypt_secret
from app.db.base import Base
from app.db.session import _UTCDateTime
from app.models.bot_config import BotConfiguration
from app.models.organization import AdminNotification, BotInstance, Partner, Store
from app.models.payment import PaymentAttempt, PaymentStatus, Wallet
from app.models.supplier import SupplierConnection
from app.models.user import User
from app.services import admin_telegram, payments
from app.services import supplier_orders as jobs

ADMIN, CTV_ADMIN = 777, 888


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    # giờ đọc ra có múi giờ, đúng như app.db.session trên shop thật
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _UTCDateTime}
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    for name, module in list(sys.modules.items()):
        if name.startswith("app.") and hasattr(module, "SessionLocal"):
            monkeypatch.setattr(module, "SessionLocal", maker)
    yield maker
    await engine.dispose()


@pytest.fixture
async def shop(db, monkeypatch):
    """Giống shop thật: bot mặc định trống, bot đang bán mới có token + ID admin; thêm bot CTV."""
    async with db() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        partner = Partner(store_id=store.id, display_name="CTV")
        s.add(partner)
        await s.flush()
        token = encrypt_secret("1:x")
        empty = BotInstance(store_id=store.id, display_name="Trống", is_default=True)
        ctv = BotInstance(
            store_id=store.id, display_name="CTV", partner_id=partner.id, token_encrypted=token
        )
        s.add_all([empty, ctv])
        await s.flush()
        real = BotInstance(store_id=store.id, display_name="Bán", token_encrypted=token)
        user = User(
            telegram_user_id=55, telegram_chat_id=55, first_name="An <b>", telegram_username="an_ne"
        )
        s.add_all([real, user])
        await s.flush()
        s.add_all([
            BotConfiguration(
                bot_instance_id=ctv.id, store_id=store.id, admin_telegram_ids=str(CTV_ADMIN)
            ),
            BotConfiguration(
                bot_instance_id=real.id, store_id=store.id, admin_telegram_ids=str(ADMIN)
            ),
        ])
        await s.commit()
        ids = {
            "store": store.id, "partner": partner.id, "real": real.id, "user": user.id,
            "ctv": ctv.id,
        }
    sent = []

    async def fake_send(**kw):
        sent.append((kw["bot_instance_id"], kw["fallback_chat_id"], kw["text"]))

    monkeypatch.setattr(admin_telegram, "send_for_bot_user", fake_send)
    return db, ids, sent


async def source(maker, ids, *, balance, limit=None, partner_id=None, enabled=True):
    async with maker() as s:
        conn = SupplierConnection(
            store_id=ids["store"], provider_code="NGUON_A", display_name="Nguồn A",
            api_key_encrypted=b"k", is_enabled=enabled, balance_vnd=balance,
            low_balance_vnd=limit, partner_id=partner_id,
            balance_checked_at=datetime.now(UTC),
        )
        s.add(conn)
        await s.commit()
        return conn.id


async def sync(maker, conn_id, balance):
    async with maker() as s:
        await jobs.apply_supplier_snapshot(s, await s.get(SupplierConnection, conn_id), [], balance)
        await s.commit()
    await admin_telegram.forward_admin_notifications()


async def test_low_balance_once_per_drop_and_reaches_the_admin(shop):
    maker, ids, sent = shop
    conn = await source(maker, ids, balance=80_000)
    await sync(maker, conn, 50_000)  # đúng mức: chưa báo
    assert sent == []
    await sync(maker, conn, 49_000)
    await sync(maker, conn, 30_000)  # vẫn thấp: không nhắc lại
    assert [(b, chat) for b, chat, _ in sent] == [(ids["real"], ADMIN)]
    assert "Nguồn A sắp hết số dư API" in sent[0][2] and "Còn 49.000đ" in sent[0][2]
    await sync(maker, conn, 200_000)
    await sync(maker, conn, 10_000)  # tụt lại trong một giờ: chưa nhắn
    assert len(sent) == 1
    async with maker() as s:
        await s.execute(
            update(AdminNotification).values(created_at=datetime.now(UTC) - timedelta(hours=2))
        )
        await s.commit()
    await sync(maker, conn, 200_000)
    await sync(maker, conn, 0)
    assert len(sent) == 2 and "Nguồn A hết số dư API" in sent[1][2]


@pytest.mark.parametrize(
    "case", [{"limit": 0}, {"enabled": False}, {"ctv": True}, {"balance": None}, {"balance": 0}]
)
async def test_low_balance_stays_quiet(shop, case):
    maker, ids, sent = shop
    conn = await source(
        maker, ids, balance=case.get("balance", 80_000), limit=case.get("limit"),
        enabled=case.get("enabled", True), partner_id=ids["partner"] if case.get("ctv") else None,
    )
    await sync(maker, conn, 1_000)
    assert sent == []


async def topup(maker, ids, *, amount=100_000, paid=None, partner_id=None, late=False, tx="T1"):
    async with maker() as s:
        attempt = await payments.create_topup_attempt(
            s, user_id=ids["user"], amount_vnd=amount, partner_id=partner_id
        )
        if late:
            attempt.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await s.commit()
        for _ in range(2):  # ngân hàng gọi lại hai lần: chỉ một tin
            await payments.process_provider_transaction(
                s, transaction_id=tx, direction="IN", amount_vnd=paid or amount,
                description=f"CK {attempt.payment_code}", raw_payload={},
            )
            await s.commit()
        status = (await s.get(PaymentAttempt, attempt.id)).status
    await admin_telegram.forward_admin_notifications()
    return status


async def balance(maker):
    async with maker() as s:
        return await s.scalar(select(func.coalesce(func.sum(Wallet.balance_vnd), 0)))


async def test_topup_tells_who_and_how_much(shop):
    maker, ids, sent = shop
    assert await topup(maker, ids) == PaymentStatus.PAID
    assert [(b, chat) for b, chat, _ in sent] == [(ids["real"], ADMIN)]
    text = sent[0][2]
    for part in ("Khách nạp 100.000đ", "An &lt;b&gt; · @an_ne · ID 55", "sau nạp: 100.000đ"):
        assert part in text
    assert await balance(maker) == 100_000


@pytest.mark.parametrize("case", [{"paid": 90_000}, {"late": True}])
async def test_topup_not_credited_is_reported(shop, case):
    maker, ids, sent = shop
    assert await topup(maker, ids, **case) == PaymentStatus.REVIEW
    assert len(sent) == 1 and "chưa cộng ví" in sent[0][2]
    assert await balance(maker) == 0


async def test_ctv_customer_topup_is_not_reported_to_the_owner(shop):
    maker, ids, sent = shop
    assert await topup(maker, ids, partner_id=ids["partner"]) == PaymentStatus.PAID
    assert sent == [] and await balance(maker) == 100_000


async def test_topup_respects_the_payment_switch(shop):
    maker, ids, sent = shop
    async with maker() as s:
        await s.execute(update(BotConfiguration).values(admin_notify_payment=False))
        await s.commit()
    await topup(maker, ids)
    assert sent == [] and await balance(maker) == 100_000


async def test_notice_failure_keeps_the_money(shop, monkeypatch):
    from app.services import admin_notifications

    maker, ids, sent = shop

    async def boom(*a, **k):
        raise RuntimeError

    monkeypatch.setattr(admin_notifications, "add_admin_notification", boom)
    assert await topup(maker, ids) == PaymentStatus.PAID
    assert sent == [] and await balance(maker) == 100_000


async def test_shop_wide_notice_never_goes_through_a_ctv_bot(shop):
    maker, ids, sent = shop
    async with maker() as s:
        await s.execute(
            update(BotConfiguration)
            .where(BotConfiguration.bot_instance_id == ids["real"])
            .values(admin_telegram_ids="")
        )
        await s.commit()
    conn = await source(maker, ids, balance=80_000)
    await sync(maker, conn, 1_000)
    assert sent == []
    async with maker() as s:  # vẫn chờ, tới khi điền ID admin
        assert await s.scalar(select(AdminNotification.telegram_pending)) is True
