"""Store-wide revenue per Vietnam calendar day for an external dashboard, counted like the /admin dashboard:
an order counts on the day it was paid (status PAID or FULFILLED), a warranty refund on the day
it was transferred, together with the matching share of the order's cost (the source refunds
the shop before the shop refunds the customer); cost is the items' cost snapshot, on the order's
paid day; new_users counts
bot users on the day they first opened the bot. The dashboard sums the
days into any period it shows. Aggregates only: nothing about customers leaves this module.
"""

import uuid
from collections import defaultdict
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order, OrderItem, OrderStatus
from app.models.user import User
from app.models.warranty import WarrantyRefund

VIETNAM_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
PAID_STATUSES = (OrderStatus.PAID, OrderStatus.FULFILLED)


def recovered_cost(refund_vnd: int, order_cost_vnd: int, order_total_vnd: int) -> int:
    """Giá nhập lấy lại theo tỷ lệ tiền hoàn trên tiền khách trả (hoàn hết = lấy lại hết)."""
    if refund_vnd <= 0 or order_cost_vnd <= 0 or order_total_vnd <= 0:
        return 0
    return min(order_cost_vnd, order_cost_vnd * refund_vnd // order_total_vnd)


def vietnam_day(moment: datetime) -> str:
    if moment.tzinfo is None:  # SQLite hands back naive UTC
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(VIETNAM_TIMEZONE).date().isoformat()


def shop_scope(bot_id: uuid.UUID | None = None):
    """Đơn được tính vào số liệu của shop. Đơn của khách CTV là của CTV; shop đã thu tiền món đó ở
    đơn CTV mua tại Shop chính, tính cả hai là cộng trùng. Chọn riêng một bot (kể cả bot CTV) thì
    xem số của bot đó."""
    return Order.bot_instance_id == bot_id if bot_id else Order.partner_id.is_(None)


async def revenue_summary(
    session: AsyncSession, now: datetime | None = None, bot_id: uuid.UUID | None = None
) -> dict:
    """bot_id: chỉ tính đơn của một bot (Tổng quan web mới › Đang xem); None = cả cửa hàng, không gồm
    đơn của khách CTV."""
    scope = (shop_scope(bot_id),)
    days: dict[str, dict[str, int]] = defaultdict(
        lambda: {"orders": 0, "revenue_vnd": 0, "refunds_vnd": 0, "cost_vnd": 0, "new_users": 0}
    )
    cost = (
        select(
            OrderItem.order_id,
            func.sum(OrderItem.cost_price_vnd_snapshot * OrderItem.quantity).label("cost"),
        )
        .group_by(OrderItem.order_id)
        .subquery()
    )
    orders = await session.execute(
        select(Order.paid_at, Order.total_vnd, func.coalesce(cost.c.cost, 0))
        .outerjoin(cost, cost.c.order_id == Order.id)
        .where(Order.status.in_(PAID_STATUSES), Order.paid_at.is_not(None), *scope)
    )
    for paid_at, total, order_cost in orders:
        day = days[vietnam_day(paid_at)]
        day["orders"] += 1
        day["revenue_vnd"] += int(total)
        day["cost_vnd"] += int(order_cost)
    refunds = await session.execute(
        select(
            WarrantyRefund.transferred_at,
            WarrantyRefund.amount_vnd,
            func.coalesce(cost.c.cost, 0),
            Order.total_vnd,
        )
        .join(Order, Order.id == WarrantyRefund.order_id)
        .outerjoin(cost, cost.c.order_id == Order.id)
        .where(WarrantyRefund.transferred_at.is_not(None), *scope)
    )
    for transferred_at, amount, order_cost, total in refunds:
        day = days[vietnam_day(transferred_at)]
        day["revenue_vnd"] -= int(amount)
        day["refunds_vnd"] += int(amount)
        # Chỉ hoàn bảo hành khi nguồn đã bảo hành / trả lại tiền nhập, nên
        # phần giá nhập tương ứng được lấy lại cùng ngày hoàn: lãi chỉ mất phần lãi của đơn.
        day["cost_vnd"] -= recovered_cost(int(amount), int(order_cost), int(total))
    for (created_at,) in await session.execute(select(User.created_at)):
        days[vietnam_day(created_at)]["new_users"] += 1
    return {
        "generated_at": (now or datetime.now(UTC))
        .astimezone(VIETNAM_TIMEZONE)
        .isoformat(timespec="seconds"),
        "daily": [{"date": date, **days[date]} for date in sorted(days)],
    }
