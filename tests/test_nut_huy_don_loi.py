"""Nút Huỷ trên tin báo đơn lỗi: huỷ + hoàn số dư bot đúng một lần.

Run: pytest tests/test_nut_huy_don_loi.py
"""

from datetime import UTC, datetime

from sqlalchemy import select
from test_admin_moi import maker  # noqa: F401  (fixture maker)

from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import BotInstance, Store
from app.models.payment import ServiceWorkOrder, ServiceWorkStatus, Wallet, WalletLedger
from app.models.user import User
from app.services.admin_telegram import cancel_failed_order, cancellable_order

ADMIN = 111


async def seed(maker, status=ServiceWorkStatus.FAILED):  # noqa: F811
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        bot = BotInstance(store_id=store.id, is_default=True, display_name="Shop")
        s.add(bot)
        await s.flush()
        s.add(BotConfiguration(bot_instance_id=bot.id, store_id=store.id,
                               admin_telegram_ids=str(ADMIN)))
        user = User(telegram_user_id=7, telegram_chat_id=7, first_name="An", store_id=store.id)
        cat = Category(name="AI", slug="ai", is_active=True)
        s.add_all([user, cat])
        await s.flush()
        p = Product(category_id=cat.id, product_type=ProductType.MANUAL_SERVICE, name="Giao tay",
                    price_vnd=50_000, status=ProductStatus.ACTIVE, store_id=store.id)
        s.add(p)
        await s.flush()
        o = Order(order_code="DH-FMDTL-VYPHQ", user_id=user.id, status=OrderStatus.PAID,
                  total_vnd=100_000, paid_at=datetime.now(UTC), store_id=store.id,
                  bot_instance_id=bot.id)
        o.items = [OrderItem(product_id=p.id, product_name_snapshot="Giao tay",
                             unit_price_vnd=50_000, quantity=2)]
        s.add(o)
        await s.flush()
        s.add(ServiceWorkOrder(order_id=o.id, status=status, last_error="quá lâu"))
        await s.commit()
        return bot.id, o.id, user.id


async def test_huy_hoan_dung_mot_lan(maker):  # noqa: F811
    bot_id, order_id, user_id = await seed(maker)
    async with maker() as s:
        assert await cancellable_order(s, bot_id, order_id) is not None
        order, amount, answer = await cancel_failed_order(
            s, bot_instance_id=bot_id, admin_telegram_id=ADMIN, order_id=order_id
        )
    assert order is not None and amount == 100_000 and "Đã huỷ" in answer
    async with maker() as s:  # bấm lần 2
        again, amount2, answer2 = await cancel_failed_order(
            s, bot_instance_id=bot_id, admin_telegram_id=ADMIN, order_id=order_id
        )
        assert again is None and amount2 == 0 and "rồi" in answer2
        assert await cancellable_order(s, bot_id, order_id) is None
        wallet = await s.scalar(select(Wallet).where(Wallet.user_id == user_id))
        assert wallet.balance_vnd == 100_000
        assert len(list(await s.scalars(select(WalletLedger)))) == 1
        assert (await s.get(Order, order_id)).status == OrderStatus.PAID_OUT_OF_STOCK
        job = await s.scalar(select(ServiceWorkOrder))
        assert job.status == ServiceWorkStatus.CANCELLED


async def test_nguoi_la_khong_huy_duoc(maker):  # noqa: F811
    bot_id, order_id, _ = await seed(maker)
    async with maker() as s:
        order, _, answer = await cancel_failed_order(
            s, bot_instance_id=bot_id, admin_telegram_id=999, order_id=order_id
        )
        assert order is None and "không thuộc" in answer
        assert (await s.get(Order, order_id)).status == OrderStatus.PAID
        assert await s.scalar(select(Wallet)) is None


async def test_don_dang_chay_khong_huy(maker):  # noqa: F811
    bot_id, order_id, _ = await seed(maker, ServiceWorkStatus.FETCHING)
    async with maker() as s:
        assert await cancellable_order(s, bot_id, order_id) is None
        order, _, _ = await cancel_failed_order(
            s, bot_instance_id=bot_id, admin_telegram_id=ADMIN, order_id=order_id
        )
        assert order is None
