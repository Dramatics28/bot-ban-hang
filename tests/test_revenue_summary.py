"""Revenue numbers must match the /admin dashboard formula.

Run: pytest tests/test_revenue_summary.py
"""

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models  # noqa: E402,F401  (registers every table)
from app.db.base import Base  # noqa: E402
from app.models.catalog import Category, Product, ProductType  # noqa: E402
from app.models.order import Order, OrderItem, OrderStatus  # noqa: E402
from app.models.organization import Store  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.warranty import WarrantyRefund  # noqa: E402
from app.services.revenue_summary import revenue_summary  # noqa: E402

NOW = datetime(2026, 12, 3, 5, 0, tzinfo=UTC)  # 12:00 in Vietnam


@pytest.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection_:
        await connection_.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_revenue_windows(maker):
    async with maker() as session:
        store = Store(name="Shop", slug="shop")
        session.add(store)
        await session.flush()
        category = Category(store_id=store.id, name="A", slug="a")
        user = User(telegram_user_id=1, telegram_chat_id=1)
        session.add_all([category, user])
        await session.flush()
        product = Product(
            store_id=store.id, category_id=category.id, product_type=ProductType.AUTO_STOCK,
            name="P", price_vnd=100_000,
        )  # fmt: skip
        session.add(product)
        await session.flush()

        def order(code, status, paid_at, total, cost, qty=1):
            item = OrderItem(
                product_id=product.id, product_name_snapshot="P", unit_price_vnd=total // qty,
                cost_price_vnd_snapshot=cost, quantity=qty,
            )  # fmt: skip
            row = Order(
                order_code=code, user_id=user.id, status=status, total_vnd=total, paid_at=paid_at,
                items=[item],
            )  # fmt: skip
            session.add(row)
            return row

        # 06:00 Vietnam today, 2 items at cost 30k each.
        today = order("T1", OrderStatus.FULFILLED, NOW - timedelta(hours=6), 200_000, 30_000, 2)
        # 23:00 Vietnam yesterday: not today, but inside 7 days.
        order("Y1", OrderStatus.PAID, NOW - timedelta(hours=13), 50_000, 20_000)
        order("M1", OrderStatus.FULFILLED, NOW - timedelta(days=20), 70_000, 10_000)
        order("OLD", OrderStatus.FULFILLED, NOW - timedelta(days=90), 40_000, 0)
        # Never counted: unpaid, expired, paid but out of stock.
        order("U1", OrderStatus.PENDING_PAYMENT, None, 999_000, 0)
        order("E1", OrderStatus.EXPIRED, NOW - timedelta(hours=1), 999_000, 0)
        order("S1", OrderStatus.PAID_OUT_OF_STOCK, NOW - timedelta(hours=1), 999_000, 0)
        await session.flush()

        def refund(amount, at):
            session.add(
                WarrantyRefund(
                    claim_id=uuid.uuid4(),
                    order_id=today.id,
                    amount_vnd=amount,
                    bank_details_encrypted=b"x",
                    bank_account_last4="0000",
                    transferred_at=at,
                )  # fmt: skip
            )

        refund(15_000, NOW - timedelta(hours=1))
        refund(5_000, NOW - timedelta(days=10))
        refund(99_000, None)  # not transferred yet
        await session.commit()

        summary = await revenue_summary(session, NOW)

    # Vietnam days: NOW is 2026-12-03 12:00; 13 h earlier is 23:00 on 2026-12-02.
    def day(orders, revenue, refunds, cost):
        return {"orders": orders, "revenue_vnd": revenue, "refunds_vnd": refunds, "cost_vnd": cost}

    # khách mới tính theo ngày chạy thử: tách ra khỏi phần tiền
    money = [
        {k: v for k, v in d.items() if k != "new_users"} for d in summary["daily"]
        if d["orders"] or d["revenue_vnd"]
    ]
    assert money == [
        {"date": "2026-09-04", **day(1, 40_000, 0, 0)},
        {"date": "2026-11-13", **day(1, 70_000, 0, 10_000)},
        {"date": "2026-11-23", **day(0, -5_000, 5_000, -1_500)},
        {"date": "2026-12-02", **day(1, 50_000, 0, 20_000)},
        {"date": "2026-12-03", **day(1, 185_000, 15_000, 55_500)},
    ]
    # Same totals the admin "all time" card shows: paid orders minus transferred refunds.
    assert sum(d["revenue_vnd"] for d in summary["daily"]) == 340_000
    assert summary["generated_at"] == "2026-12-03T12:00:00+07:00"
