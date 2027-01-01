"""Completed orders get one Telegram alert to admins: only new ones, once each, no delivered data.

Run: pytest tests/test_fulfilled_order_alert.py
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from test_order_notification_merge import factory, new_order, seed  # noqa: F401

from app.models.order import Order, OrderStatus
from app.models.organization import AdminNotification
from app.services import admin_telegram as at


async def fulfil(factory, order_id, when):
    async with factory() as session:
        await session.execute(
            update(Order).where(Order.id == order_id).values(status=OrderStatus.FULFILLED, updated_at=when)
        )
        await session.commit()


async def test_only_new_fulfilled_orders_once(factory, monkeypatch):
    ids = await seed(factory)
    monkeypatch.setattr(at, "FULFILLED_ALERTS_FROM", datetime.now(UTC) - timedelta(hours=1))
    now = datetime.now(UTC)
    old, _ = await new_order(factory, ids)  # fulfilled before the deploy moment
    fresh, code = await new_order(factory, ids)
    unpaid, _ = await new_order(factory, ids)  # still waiting: no alert
    await fulfil(factory, old, now - timedelta(hours=3))
    await fulfil(factory, fresh, now)
    async with factory() as session:
        assert [o.id for o in await at.fulfilled_orders_to_notify(session)] == [fresh]
        order = await session.get(Order, fresh)
        await at.add_admin_notification(
            session, store_id=order.store_id, bot_instance_id=order.bot_instance_id,
            category="ORDER", title=f"{at.FULFILLED_TITLE}{code}", message="x",
            entity_type="order", entity_id=fresh, to_telegram=True,
        )
        await session.commit()
        assert await at.fulfilled_orders_to_notify(session) == []  # the runner rerunning: no repeat
    done = [r.entity_id for r in await _rows(factory) if r.title.startswith(at.FULFILLED_TITLE)]
    assert done == [fresh]


async def _rows(factory):
    async with factory() as session:
        return list(await session.scalars(select(AdminNotification)))
