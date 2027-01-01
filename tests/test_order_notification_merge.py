"""One order = one admin notification line.

Created -> "Chuẩn bị thanh toán" (customer + product + waiting). Paid by wallet or bank transfer ->
the same row moves to "Đơn mới" (top, unread). Expired stays under "Chuẩn bị thanh toán" and says
so. Paid but out of stock stays under "Cần xử lý". A failing notification never undoes the payment.

Run: pytest tests/test_order_notification_merge.py (SQLite temp file, no network).
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.types import DateTime

import app.models  # noqa: F401
from app.db.base import Base
from app.db.session import _UTCDateTime
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, InventoryItem, Product, ProductStatus, ProductType
from app.models.order import Order, OrderStatus
from app.models.organization import AdminNotification, BotInstance, Store
from app.models.payment import PaymentAttempt, PaymentKind, PaymentStatus, Wallet
from app.models.user import User
from app.services import admin_notifications, payments
from app.services import admin_overview as overview
from app.services.orders import create_pending_order

PRICE = 120_000


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _UTCDateTime}
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def seed(factory, *, stock=3, wallet=500_000):
    async with factory() as session:
        store = Store(name="Shop", slug="shop")
        session.add(store)
        await session.flush()
        bot = BotInstance(store_id=store.id, is_default=True)
        session.add(bot)
        await session.flush()
        session.add(BotConfiguration(bot_instance_id=bot.id, store_id=store.id))
        user = User(
            telegram_user_id=4242,
            telegram_chat_id=4242,
            telegram_username="khach_a",
            first_name="Lan",
            last_name="Nguyễn",
            store_id=store.id,
        )
        category = Category(name="AI", slug="ai", is_active=True)
        session.add_all([user, category])
        await session.flush()
        product = Product(
            category_id=category.id,
            product_type=ProductType.AUTO_STOCK,
            name="ChatGPT Plus 1 tháng",
            price_vnd=PRICE,
            cost_price_vnd=80_000,
            status=ProductStatus.ACTIVE,
            is_available=True,
            store_id=store.id,
        )
        session.add_all([product, Wallet(user_id=user.id, balance_vnd=wallet)])
        await session.flush()
        for _ in range(stock):
            session.add(InventoryItem(product_id=product.id, encrypted_payload=b"x"))
        await session.commit()
        return user.id, product.id, bot.id


async def new_order(factory, ids, *, transfer=False, quantity=1):
    user_id, product_id, bot_id = ids
    async with factory() as session:
        order = await create_pending_order(
            session,
            user_id=user_id,
            product_id=product_id,
            bot_instance_id=bot_id,
            quantity=quantity,
        )
        if transfer:
            session.add(
                PaymentAttempt(
                    kind=PaymentKind.ORDER,
                    user_id=user_id,
                    order_id=order.id,
                    payment_code="TT123456",
                    expected_vnd=order.total_vnd,
                    status=PaymentStatus.PENDING,
                    expires_at=datetime.now(UTC) + timedelta(minutes=10),
                )
            )
        await session.commit()
        return order.id, order.order_code


async def rows(factory, order_id):
    async with factory() as session:
        return list(
            await session.scalars(
                select(AdminNotification).where(AdminNotification.entity_id == order_id)
            )
        )


async def group_titles(factory, group):
    async with factory() as session:
        return list(
            await session.scalars(
                select(AdminNotification.title)
                .where(overview.notification_group_condition(group))
                .order_by(AdminNotification.created_at.desc())
            )
        )


async def waiting_text(factory):
    async with factory() as session:
        items = list(
            await session.scalars(
                select(AdminNotification).where(overview.notification_group_condition("waiting"))
            )
        )
        return await overview.notification_order_texts(session, items)


def assert_customer_and_product(text):
    assert "Lan Nguyễn" in text and "@khach_a" in text and "4242" in text
    assert "ChatGPT Plus 1 tháng × 1" in text and "120,000" in text


async def test_waiting_row_names_customer_and_product(factory):
    ids = await seed(factory)
    order_id, code = await new_order(factory, ids)
    (row,) = await rows(factory, order_id)
    assert_customer_and_product(row.message)
    assert "Đang chờ thanh toán" in row.message
    assert await group_titles(factory, "waiting") == [f"Đơn mới {code}"]
    assert await group_titles(factory, "orders") == []


async def test_wallet_payment_moves_the_same_row_to_new_orders(factory):
    ids = await seed(factory)
    old_order, _ = await new_order(factory, ids, quantity=2)  # another order: not reused
    order_id, code = await new_order(factory, ids)
    async with factory() as session:  # the other order's row is older and already read
        await session.execute(update(AdminNotification).values(is_read=True))
        await session.commit()
    async with factory() as session:
        await payments.pay_order_with_wallet(
            session, order_id=order_id, user_id=ids[0], bot_instance_id=ids[2]
        )
        await session.commit()
    (row,) = await rows(factory, order_id)  # still exactly one line for this order
    assert row.title == f"Đã thanh toán {code}" and row.is_read is False
    assert_customer_and_product(row.message)
    assert "Ví" in row.message and code in row.message
    assert await group_titles(factory, "orders") == [row.title]
    assert row.title not in await group_titles(factory, "waiting")
    assert len(await group_titles(factory, "waiting")) == 1  # the unpaid order stays
    async with factory() as session:
        order = await session.get(Order, order_id)
        assert order.status == OrderStatus.PAID
        assert await session.scalar(select(Wallet.balance_vnd)) == 500_000 - PRICE
    assert len(await rows(factory, old_order)) == 1


async def test_bank_transfer_moves_the_same_row_to_new_orders(factory):
    ids = await seed(factory)
    order_id, code = await new_order(factory, ids, transfer=True)
    async with factory() as session:
        await payments.process_provider_transaction(
            session,
            transaction_id="FT999",
            direction="IN",
            amount_vnd=PRICE,
            description="Khach chuyen TT123456",
            raw_payload={},
        )
        await session.commit()
    (row,) = await rows(factory, order_id)
    assert row.title == f"Đã thanh toán {code}" and row.is_read is False
    assert_customer_and_product(row.message)
    assert "Chuyển khoản" in row.message and "FT999" in row.message
    assert await group_titles(factory, "orders") == [row.title]
    assert await group_titles(factory, "waiting") == []
    async with factory() as session:
        assert (await session.get(Order, order_id)).status == OrderStatus.PAID


async def test_expired_order_stays_in_waiting_and_says_so(factory):
    ids = await seed(factory)
    order_id, code = await new_order(factory, ids)
    async with factory() as session:
        await session.execute(update(Order).values(status=OrderStatus.EXPIRED))
        await session.commit()
    assert await group_titles(factory, "waiting") == [f"Đơn mới {code}"]
    (text,) = (await waiting_text(factory)).values()
    assert "Không thanh toán / hết hạn" in text
    assert_customer_and_product(text)


async def test_out_of_stock_goes_to_alerts_only(factory):
    ids = await seed(factory, stock=1)
    order_id, code = await new_order(factory, ids, transfer=True)
    async with factory() as session:  # someone else took the last unit before the money came
        await session.execute(delete(InventoryItem))
        await session.commit()
    async with factory() as session:
        await payments.process_provider_transaction(
            session,
            transaction_id="FT1000",
            direction="IN",
            amount_vnd=PRICE,
            description="TT123456",
            raw_payload={},
        )
        await session.commit()
    assert await group_titles(factory, "alerts") == [f"Đã nhận tiền nhưng hết hàng {code}"]
    assert await group_titles(factory, "waiting") == []
    assert await group_titles(factory, "orders") == []


async def test_orders_paid_before_the_change_do_not_stay_in_waiting(factory):
    ids = await seed(factory)
    order_id, code = await new_order(factory, ids)
    async with factory() as session:  # old behaviour: the ORDER row stayed, a PAYMENT row was added
        order = await session.get(Order, order_id)
        order.status = OrderStatus.PAID
        session.add(
            AdminNotification(
                store_id=order.store_id,
                category="PAYMENT",
                severity="SUCCESS",
                title=f"Đã thanh toán {code}",
                message="Đã khớp",
                entity_type="order",
                entity_id=order_id,
            )
        )
        await session.commit()
    assert await group_titles(factory, "waiting") == []
    assert await group_titles(factory, "orders") == [f"Đã thanh toán {code}"]
    assert await group_titles(factory, "alerts") == []  # the old "Đơn mới" row is hidden
    async with factory() as session:  # the old "Đã khớp" line still shows who bought what
        paid_row = await session.scalar(
            select(AdminNotification).where(overview.notification_group_condition("orders"))
        )
        text = (await overview.notification_order_texts(session, [paid_row]))[paid_row.id]
    assert_customer_and_product(text)
    assert "Đã khớp" in text


async def test_order_paid_when_its_row_is_old_format_still_gets_one_line(factory):
    ids = await seed(factory)
    order_id, code = await new_order(factory, ids)
    async with factory() as session:  # row made by the old code: no customer, no status line
        old_text = "ChatGPT Plus x1 · 120,000 VND"
        await session.execute(update(AdminNotification).values(message=old_text))
        await session.commit()
        await payments.pay_order_with_wallet(
            session, order_id=order_id, user_id=ids[0], bot_instance_id=ids[2]
        )
        await session.commit()
    (row,) = await rows(factory, order_id)
    assert_customer_and_product(row.message)


async def test_notification_failure_never_undoes_wallet_payment(factory, monkeypatch):
    ids = await seed(factory)
    order_id, _ = await new_order(factory, ids)

    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(admin_notifications, "order_notification_text", broken)
    async with factory() as session:
        await payments.pay_order_with_wallet(
            session, order_id=order_id, user_id=ids[0], bot_instance_id=ids[2]
        )
        await session.commit()
    async with factory() as session:
        assert (await session.get(Order, order_id)).status == OrderStatus.PAID
        assert await session.scalar(select(Wallet.balance_vnd)) == 500_000 - PRICE


async def test_notification_failure_never_undoes_bank_payment(factory, monkeypatch):
    ids = await seed(factory)
    order_id, _ = await new_order(factory, ids, transfer=True)

    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(admin_notifications, "order_notification_text", broken)
    async with factory() as session:
        event = await payments.process_provider_transaction(
            session,
            transaction_id="FT1",
            direction="IN",
            amount_vnd=PRICE,
            description="TT123456",
            raw_payload={},
        )
        await session.commit()
    assert event is not None
    async with factory() as session:
        assert (await session.get(Order, order_id)).status == OrderStatus.PAID
        attempt = await session.scalar(select(PaymentAttempt))
        assert attempt.status == PaymentStatus.PAID
