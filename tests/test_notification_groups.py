"""Admin notifications split into groups: new orders, needs action, about to pay, new source products.

Run: pytest tests/test_notification_groups.py (in-memory SQLite).
"""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.db.base import Base
from app.models.organization import AdminNotification, Store
from app.services import admin_overview as overview

ROWS = [  # (category, severity, title) -> expected group
    ("PAYMENT", "SUCCESS", "Đã thanh toán DH-1", "orders"),
    ("PAYMENT", "SUCCESS", "Đã thanh toán ví DH-2", "orders"),
    ("ORDER", "WARNING", "Đơn giao tay DH-3", "orders"),
    ("ORDER", "INFO", "Đơn mới DH-4", "waiting"),
    ("STOCK", "INFO", "Nguồn A: thêm 78 sản phẩm nguồn mới", "source"),
    ("PAYMENT", "ERROR", "Đã nhận tiền nhưng hết hàng DH-5", "alerts"),
    ("PAYMENT", "ERROR", "Nguồn thiếu số dư, cần nạp tiền", "alerts"),
    ("ORDER", "INFO", "Khách gửi thông tin đơn DH-6", "alerts"),
    ("SYSTEM", "INFO", "Tin hệ thống", "alerts"),
]


@pytest.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_every_notification_lands_in_exactly_one_group(maker):
    async with maker() as session:
        store = Store(name="Shop", slug="shop")
        session.add(store)
        await session.flush()
        session.add_all(
            AdminNotification(store_id=store.id, category=c, severity=s, title=t, message="")
            for c, s, t, _ in ROWS
        )
        await session.commit()
        for group in overview.NOTIFICATION_GROUPS:
            titles = set(
                await session.scalars(
                    select(AdminNotification.title).where(
                        overview.notification_group_condition(group)
                    )
                )
            )
            assert titles == {t for _, _, t, g in ROWS if g == group}, group
        # The sidebar/dashboard number leaves out "about to pay" and "new source products".
        assert await overview.count_unread_notifications(session) == 7
        latest = await overview.latest_unread_notifications(session, limit=20)
        assert {i.title for i in latest}.isdisjoint(
            {"Đơn mới DH-4", "Nguồn A: thêm 78 sản phẩm nguồn mới"}
        )
