import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bot_config import BotConfiguration
from app.models.order import Order
from app.models.organization import AdminNotification, BotInstance
from app.models.user import User

logger = logging.getLogger(__name__)


async def add_admin_notification(
    session: AsyncSession,
    *,
    store_id: uuid.UUID,
    title: str,
    message: str,
    bot_instance_id: uuid.UUID | None = None,
    category: str = "SYSTEM",
    severity: str = "INFO",
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    to_telegram: bool | None = None,
) -> AdminNotification | None:
    preference_by_category = {
        "ORDER": "admin_notify_order",
        "PAYMENT": "admin_notify_payment",
        "STOCK": "admin_notify_stock",
        "BOT": "admin_notify_bot",
        "SYSTEM": "admin_notify_system",
    }
    preference = preference_by_category.get(category)
    if preference is not None:
        # Store-wide alerts (no bot, e.g. new supplier products) follow the default bot's switches.
        configuration = await session.scalar(
            select(BotConfiguration).where(
                BotConfiguration.bot_instance_id == bot_instance_id
                if bot_instance_id is not None
                else BotConfiguration.bot_instance_id.in_(
                    select(BotInstance.id).where(
                        BotInstance.store_id == store_id, BotInstance.is_default.is_(True)
                    )
                )
            ).limit(1)
        )
        if configuration is not None and not getattr(configuration, preference, True):
            return None
    notification = AdminNotification(
        store_id=store_id,
        bot_instance_id=bot_instance_id,
        category=category,
        title=title[:180],
        message=message,
        severity=severity,
        entity_type=entity_type,
        entity_id=entity_id,
        is_read=False,
        # "Needs action" alerts also go to the admins' Telegram (admin_telegram.py).
        telegram_pending=severity == "ERROR" if to_telegram is None else to_telegram,
    )
    session.add(notification)
    await session.flush()
    return notification


def order_notification_text(order: Order, user: User | None, status_line: str) -> str:
    """One order, one block of text: who, what, how much, and where the order stands."""
    if user is None:
        customer = "không rõ"
    else:
        name = " ".join(part for part in (user.first_name, user.last_name) if part) or "(không tên)"
        username = f" · @{user.telegram_username}" if user.telegram_username else ""
        customer = f"{name}{username} · ID {user.telegram_user_id}"
    products = ", ".join(f"{item.product_name_snapshot} × {item.quantity}" for item in order.items)
    return (
        f"Khách: {customer}\nSản phẩm: {products}\n"
        f"Số tiền: {order.total_vnd:,} VND\n{status_line}"
    )


async def notify_order_paid(
    session: AsyncSession, order: Order, *, via: str, detail: str = ""
) -> None:
    """Paid: the order's own notification becomes the one "Đơn mới" line (top, unread).

    Runs inside the payment transaction, so any failure here is swallowed (savepoint rolled
    back): a notification problem must never undo the money or the delivery.
    """
    try:
        async with session.begin_nested():
            user = await session.get(User, order.user_id)
            how = f"{via} · {detail}" if detail else via
            text = order_notification_text(
                order, user, f"Cách trả: {how}\nMã đơn: {order.order_code}"
            )
            row = await session.scalar(
                select(AdminNotification)
                .where(
                    AdminNotification.category == "ORDER",
                    AdminNotification.entity_type == "order",
                    AdminNotification.entity_id == order.id,
                    AdminNotification.title.startswith("Đơn mới "),
                )
                .limit(1)
            )
            if row is None:  # created before this change, or ORDER alerts switched off
                await add_admin_notification(
                    session,
                    store_id=order.store_id,
                    bot_instance_id=order.bot_instance_id,
                    category="PAYMENT",
                    severity="SUCCESS",
                    title=f"Đã thanh toán {order.order_code}",
                    message=text,
                    entity_type="order",
                    entity_id=order.id,
                )
                return
            row.category = "PAYMENT"
            row.severity = "SUCCESS"
            row.title = f"Đã thanh toán {order.order_code}"
            row.message = text
            row.is_read = False
            row.created_at = datetime.now(UTC)
            await session.flush()
    except Exception:
        logger.warning("Không cập nhật được thông báo đơn đã thanh toán", exc_info=True)
