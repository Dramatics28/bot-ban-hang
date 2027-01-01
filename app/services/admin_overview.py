"""Numbers the admin shares between the sidebar, the dashboard and the "Đơn giao tay" page.

Everything here only reads rows that already exist (no new status, no migration, no supplier API
call), so a failure can only hide a number, never break a page.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import selectinload

from app import ext
from app.models.catalog import Product, ProductType
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import AdminNotification
from app.models.payment import Delivery, DeliveryStatus, ServiceWorkOrder, ServiceWorkStatus

logger = logging.getLogger(__name__)

LOW_BALANCE_VND = 50_000  # mặc định khi nguồn chưa đặt ngưỡng riêng


def low_balance_of(connection) -> int:
    """Ngưỡng báo sắp hết tiền của nguồn; 0 = đã tắt báo."""
    own = getattr(connection, "low_balance_vnd", None)
    return LOW_BALANCE_VND if own is None else own
BALANCE_STALE_AFTER = timedelta(minutes=15)  # same freshness the shop uses for supplier stock
# Paid-but-out-of-stock orders are refunded to the customer's wallet automatically and never
# change status again, so they only count as "waiting" for a few days after the payment.
OUT_OF_STOCK_WATCH = timedelta(days=3)
LIST_LIMIT = 100  # shortcut: no paging on the manual-orders page, upgrade if one page overflows

# The bot gave up (any product: the source returned nothing, an OTP rental failed) or Telegram
# may not have delivered: the admin delivers by hand or checks. Same set the Telegram reply
# delivery accepts (READY/FAILED) plus REVIEW.
NEEDS_ADMIN_JOB_STATUSES = (ServiceWorkStatus.FAILED, ServiceWorkStatus.REVIEW)
# Already handed to the delivery worker or delivered.
DONE_JOB_STATUSES = (
    ServiceWorkStatus.SUBMITTED,
    ServiceWorkStatus.SENDING,
    ServiceWorkStatus.SENT,
)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def time_ago_vi(then: datetime | None, now: datetime | None = None) -> str:
    if then is None:
        return "chưa có"
    seconds = int(((now or datetime.now(UTC)) - _aware(then)).total_seconds())
    if seconds < 60:
        return "vừa xong"
    if seconds < 3600:
        return f"{seconds // 60} phút trước"
    if seconds < 86400:
        return f"{seconds // 3600} giờ trước"
    return f"{seconds // 86400} ngày trước"


@dataclass(frozen=True)
class BalanceState:
    key: str  # ok | low | stale | no_key | off
    label: str
    tone: str  # badge-<tone>


def supplier_balance_state(connection, now: datetime | None = None) -> BalanceState:
    """One verdict per supplier from the saved balance only (the sync writes it every few minutes).

    A failed sync leaves balance_checked_at untouched, so "stale" also means "API unreachable".
    """
    now = now or datetime.now(UTC)
    if not connection.is_enabled:
        return BalanceState("off", "Đang tắt", "neutral")
    if not connection.api_key_encrypted:
        return BalanceState("no_key", "Thiếu API key", "warning")
    checked_at = connection.balance_checked_at
    if (
        checked_at is None
        or connection.balance_vnd is None
        or now - _aware(checked_at) > BALANCE_STALE_AFTER
    ):
        return BalanceState("stale", "Chưa cập nhật / lỗi", "warning")
    if low_balance_of(connection) and connection.balance_vnd < low_balance_of(connection):
        return BalanceState(
            "low", "Hết số dư" if connection.balance_vnd <= 0 else "Sắp hết", "danger"
        )
    return BalanceState("ok", "Đủ", "success")


def _is_manual_item():
    # OTP rentals are MANUAL_SERVICE too, but the bot delivers them itself.
    return exists(
        select(OrderItem.id)
        .join(Product, Product.id == OrderItem.product_id)
        .where(
            OrderItem.order_id == Order.id,
            Product.product_type == ProductType.MANUAL_SERVICE,
            Product.otp_service_id.is_(None),
            *ext.not_service_products(Product.id),  # the bot delivers these too
        )
    )


def _job_in(statuses):
    return exists(
        select(ServiceWorkOrder.id).where(
            ServiceWorkOrder.order_id == Order.id, ServiceWorkOrder.status.in_(statuses)
        )
    )


def waiting_condition(now: datetime):
    """The orders the admin must handle by hand.

    Paid order whose "Order dịch vụ" is waiting for the admin (READY: the rule of the Telegram
    "Đơn giao tay" alert), or whose job failed / needs a check (any product type), or whose stock
    delivery may not have reached the customer; plus paid orders that ran out of stock.
    """
    return or_(
        and_(
            Order.status == OrderStatus.PAID,
            or_(
                _job_in(NEEDS_ADMIN_JOB_STATUSES),
                and_(_job_in((ServiceWorkStatus.READY,)), _is_manual_item()),
                exists(
                    select(Delivery.id).where(
                        Delivery.order_id == Order.id, Delivery.status == DeliveryStatus.REVIEW
                    )
                ),
            ),
        ),
        and_(
            Order.status == OrderStatus.PAID_OUT_OF_STOCK,
            Order.paid_at >= now - OUT_OF_STOCK_WATCH,
        ),
    )


def done_condition():
    return and_(
        Order.status.in_((OrderStatus.PAID, OrderStatus.FULFILLED)),
        _job_in(DONE_JOB_STATUSES),
        _is_manual_item(),
    )


# shortcut: orders.status has no index, so this scans the orders table (fine for a few thousand
# rows on SQLite); add an index with a migration if the table grows by orders of magnitude.
async def count_manual_waiting(session, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    count = await session.scalar(select(func.count(Order.id)).where(waiting_condition(now)))
    return int(count or 0)


# Admin notification groups: new paid orders first; "about to pay" and new supplier
# products are kept apart. Derived from category/title, so no migration and old rows sort too.
NOTIFICATION_GROUPS = {
    "orders": "Đơn mới",
    "alerts": "Cần xử lý",
    "waiting": "Chuẩn bị thanh toán",
    "source": "Nguồn thêm sản phẩm",
}
SIDEBAR_GROUPS = ("orders", "alerts")  # the unread number leaves out the two quiet groups


PAID_ORDER_STATUSES = (OrderStatus.PAID, OrderStatus.FULFILLED, OrderStatus.PAID_OUT_OF_STOCK)
WAITING_STATUS_LINES = {
    OrderStatus.PENDING_PAYMENT: "Trạng thái: Đang chờ thanh toán",
    OrderStatus.EXPIRED: "Trạng thái: Không thanh toán / hết hạn",
    OrderStatus.CANCELLED: "Trạng thái: Khách đã hủy đơn",
}


def notification_group_condition(group: str):
    # One order = one line. The "Đơn mới <code>" row made when the order is created stays in
    # "waiting" until the order is paid; paying turns that same row into a PAYMENT/SUCCESS one
    # (notify_order_paid). Rows of orders paid before that change are still there as a second
    # line, so they are hidden (`superseded`) instead of being rewritten.
    created = and_(
        AdminNotification.category == "ORDER", AdminNotification.title.startswith("Đơn mới ")
    )
    paid_order = AdminNotification.entity_id.in_(
        select(Order.id).where(Order.status.in_(PAID_ORDER_STATUSES))
    )
    waiting = and_(created, ~paid_order)
    superseded = and_(created, paid_order)
    source = AdminNotification.category == "STOCK"
    orders = or_(
        and_(AdminNotification.category == "PAYMENT", AdminNotification.severity == "SUCCESS"),
        AdminNotification.title.startswith("Đơn giao tay "),
    )
    return {
        "waiting": waiting,
        "source": source,
        "orders": orders,
        "alerts": ~or_(waiting, superseded, source, orders),
    }[group]


async def notification_order_texts(session, items) -> dict:
    """Customer + product lines for notification rows that point at an order, built from the live
    order. Fills rows made before notify_order_paid existed (they only say "Đã khớp 65,000 VND").
    A waiting row also gets whether the order is still open, expired or cancelled.
    """
    from app.services.admin_notifications import order_notification_text

    def waiting(i):
        return i.category == "ORDER" and i.title.startswith("Đơn mới ")

    items = [
        i
        for i in items
        if i.entity_type == "order"
        and i.entity_id
        and (waiting(i) or not i.message.startswith("Khách:"))
    ]
    if not items:
        return {}
    orders = {
        order.id: order
        for order in await session.scalars(
            select(Order)
            .where(Order.id.in_([i.entity_id for i in items]))
            .options(selectinload(Order.user), selectinload(Order.items))
        )
    }
    texts = {}
    for item in items:
        order = orders.get(item.entity_id)
        if order is None:
            continue
        status = (
            WAITING_STATUS_LINES.get(order.status, "Trạng thái: Đã thanh toán")
            if waiting(item)
            else item.message
        )
        texts[item.id] = order_notification_text(order, order.user, status)
    return texts


def _sidebar_condition():
    return or_(*(notification_group_condition(group) for group in SIDEBAR_GROUPS))


async def count_unread_notifications(session) -> int:
    return int(
        await session.scalar(
            select(func.count(AdminNotification.id)).where(
                AdminNotification.is_read.is_(False), _sidebar_condition()
            )
        )
        or 0
    )


async def latest_unread_notifications(session, limit: int = 5) -> list[AdminNotification]:
    return list(
        await session.scalars(
            select(AdminNotification)
            .where(AdminNotification.is_read.is_(False), _sidebar_condition())
            .order_by(AdminNotification.created_at.desc())
            .limit(limit)
        )
    )


@dataclass(frozen=True)
class ManualOrderRow:
    order: Order
    job: ServiceWorkOrder | None


async def list_manual_orders(
    session, *, done: bool = False, now: datetime | None = None
) -> list[ManualOrderRow]:
    """Waiting: longest-waiting first. Done: most recent first."""
    now = now or datetime.now(UTC)
    when = func.coalesce(Order.paid_at, Order.created_at)
    orders = list(
        await session.scalars(
            select(Order)
            .where(done_condition() if done else waiting_condition(now))
            .options(selectinload(Order.user), selectinload(Order.items))
            .order_by(when.desc() if done else when.asc())
            .limit(LIST_LIMIT)
        )
    )
    jobs = (
        {
            job.order_id: job
            for job in await session.scalars(
                select(ServiceWorkOrder).where(
                    ServiceWorkOrder.order_id.in_([order.id for order in orders])
                )
            )
        }
        if orders
        else {}
    )
    return [ManualOrderRow(order, jobs.get(order.id)) for order in orders]


def manual_order_state(order: Order, job: ServiceWorkOrder | None) -> tuple[str, str]:
    """(label, badge tone) of one row on the manual-orders page."""
    if order.status == OrderStatus.PAID_OUT_OF_STOCK:
        return "Hết hàng · đã hoàn vào ví khách", "warning"
    status = job.status if job else None
    if status == ServiceWorkStatus.REVIEW:
        return "Cần kiểm tra đã gửi chưa", "danger"
    if status == ServiceWorkStatus.FAILED:
        return "Cần xử lý giao hàng", "danger"
    if status == ServiceWorkStatus.READY:
        if job.info_requested_at and not job.customer_info:
            return "Chờ khách gửi thông tin", "neutral"
        return "Chờ bạn giao", "warning"
    if status in (ServiceWorkStatus.SUBMITTED, ServiceWorkStatus.SENDING):
        return "Đang gửi cho khách", "neutral"
    return "Đã giao", "success"
