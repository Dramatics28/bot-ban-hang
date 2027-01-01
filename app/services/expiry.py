import asyncio
import contextlib
import html
import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db.session import SessionLocal
from app.models.bot_config import BotConfiguration
from app.models.catalog import InventoryItem, InventoryStatus, Product
from app.models.order import Order, OrderItem, OrderStatus
from app.models.payment import PaymentStatus, ServiceWorkOrder, ServiceWorkStatus
from app.services.orders import close_pending_order
from app.services.run_window import pause, running
from app.services.telegram_sender import send_for_bot_user

logger = logging.getLogger(__name__)


async def expire_due_orders(bot: Bot | None = None) -> int:
    now = datetime.now(UTC)
    async with SessionLocal() as session:
        orders = list(
            await session.scalars(
                select(Order)
                .options(selectinload(Order.user), selectinload(Order.payment_attempts))
                .where(
                    Order.status == OrderStatus.PENDING_PAYMENT,
                    Order.expires_at <= now,
                    Order.expiry_notified_at.is_(None),
                )
                .order_by(Order.expires_at)
                .limit(100)
            )
        )
        notifications: list[tuple] = []
        for order in orders:
            if not await close_pending_order(session, order, OrderStatus.EXPIRED):
                continue
            order.expiry_notified_at = now
            for attempt in order.payment_attempts:
                if attempt.status == PaymentStatus.PENDING:
                    attempt.status = PaymentStatus.EXPIRED
            inventory = await session.scalar(
                select(InventoryItem).where(
                    InventoryItem.reserved_order_id == order.id,
                    InventoryItem.status == InventoryStatus.RESERVED,
                )
            )
            if inventory is not None:
                inventory.status = InventoryStatus.AVAILABLE
                inventory.reserved_order_id = None
            service_work = await session.scalar(
                select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id)
            )
            if service_work is not None:
                service_work.status = ServiceWorkStatus.CANCELLED
            # No admin notice for unpaid expiries (less noise).
            configuration = await session.scalar(
                select(BotConfiguration).where(
                    BotConfiguration.bot_instance_id == order.bot_instance_id
                )
            )
            if configuration is None or configuration.notify_order_expired:
                notifications.append(
                    (
                        order.bot_instance_id,
                        order.user_id,
                        order.user.telegram_chat_id,
                        order.order_code,
                    )
                )
        await session.commit()
    for bot_instance_id, user_id, chat_id, order_code in notifications:
        try:
            await send_for_bot_user(
                bot_instance_id=bot_instance_id,
                user_id=user_id,
                fallback_chat_id=chat_id,
                text=(
                    f"Đơn <b>{order_code}</b> đã hết hạn vì chưa nhận được thanh toán. "
                    "Nếu bạn đã chuyển tiền, vui lòng liên hệ hỗ trợ để được kiểm tra."
                ),
                fallback_bot=bot,
            )
        except Exception:
            logger.warning("Không thể gửi thông báo hết hạn cho đơn %s", order_code)
    return len(notifications)


VIETNAM_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
REMIND_BEFORE = timedelta(days=3)
# Expiries older than this are marked without messaging: they predate the feature or a
# duration filled in later, and a customer should not get a stale "expired" note weeks on.
NOTICE_GRACE = timedelta(days=2)


def usage_expiry_message(
    item: OrderItem, order: Order, expires_at: datetime, *, expired: bool
) -> tuple[str, InlineKeyboardMarkup]:
    when = expires_at.astimezone(VIETNAM_TIMEZONE).strftime("%H:%M ngày %d/%m/%Y")
    product = html.escape(item.product_name_snapshot)
    if expired:
        text = (
            f"⌛ <b>Gói của bạn đã hết hạn</b>\n\n📦 {product} × {item.quantity}\n"
            f"🧾 Đơn: <code>{order.order_code}</code>\n📅 Hết hạn lúc {when}\n\n"
            "Bấm nút bên dưới để mua lại."
        )
        button = "🛒 Mua lại"
    else:
        text = (
            f"⏳ <b>Gói của bạn sắp hết hạn</b>\n\n📦 {product} × {item.quantity}\n"
            f"🧾 Đơn: <code>{order.order_code}</code>\n📅 Hết hạn lúc {when}\n\n"
            "Gia hạn sớm để không bị gián đoạn."
        )
        button = "🔁 Gia hạn ngay"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=button, callback_data=f"renew:{item.product_id}")]
        ]
    )
    return text, keyboard


async def notify_usage_expiry(bot: Bot | None = None, now: datetime | None = None) -> int:
    """Message customers 3 days before (only for plans longer than 3 days) and when the usage
    period ends: delivered_at + the product's current duration_days."""
    now = now or datetime.now(UTC)
    messages: list[tuple] = []
    async with SessionLocal() as session:
        # shortcut: scans every delivered item that has not had its final notice; fine for
        # thousands of orders, add an indexed expires_at column if it ever grows past that.
        rows = (
            await session.execute(
                select(OrderItem, Order, Product.duration_days)
                .join(Order, Order.id == OrderItem.order_id)
                .join(Product, Product.id == OrderItem.product_id)
                .options(selectinload(Order.user))
                .where(
                    Order.status == OrderStatus.FULFILLED,
                    Order.delivered_at.is_not(None),
                    Product.duration_days > 0,
                    OrderItem.expiry_notice_sent_at.is_(None),
                )
            )
        ).all()
        for item, order, duration_days in rows:
            expires_at = order.delivered_at + timedelta(days=duration_days)
            if now >= expires_at:
                item.expiry_notice_sent_at = now
                if now - expires_at <= NOTICE_GRACE:
                    message = usage_expiry_message(item, order, expires_at, expired=True)
                    messages.append((order, message))
            elif (
                item.expiry_reminder_sent_at is None
                and timedelta(days=duration_days) > REMIND_BEFORE
                and expires_at - now <= REMIND_BEFORE
            ):
                item.expiry_reminder_sent_at = now
                message = usage_expiry_message(item, order, expires_at, expired=False)
                messages.append((order, message))
        # Mark before sending, like expired orders: a crash never sends the same note twice.
        await session.commit()
    for order, (text, keyboard) in messages:
        try:
            await send_for_bot_user(
                bot_instance_id=order.bot_instance_id,
                user_id=order.user_id,
                fallback_chat_id=order.user.telegram_chat_id,
                text=text,
                reply_markup=keyboard,
                fallback_bot=bot,
            )
        except Exception:
            logger.warning("Không gửi được thông báo hạn dùng cho đơn %s", order.order_code)
    return len(messages)


async def run_expiry_worker(bot: Bot | None = None) -> None:
    while running():
        try:
            await expire_due_orders(bot)
        except Exception:
            logger.exception("Tác vụ hết hạn đơn gặp lỗi")
        try:
            await notify_usage_expiry(bot)
        except Exception:
            logger.exception("Tác vụ nhắc hạn dùng gặp lỗi")
        await pause(60)


async def stop_worker(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
