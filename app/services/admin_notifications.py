import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bot_config import BotConfiguration
from app.models.order import Order, OrderStatus
from app.models.organization import AdminNotification, BotInstance
from app.models.user import User

logger = logging.getLogger(__name__)


async def store_alert_bot_id(session: AsyncSession) -> uuid.UUID | None:
    """Bot nhắn tin chung của shop (không gắn bot nào) tới admin.

    Bot mặc định nếu đã điền ID admin; chưa điền thì bot khác của chủ shop có token và ID admin,
    để tin không nằm chờ mãi. Không bao giờ chọn bot của CTV: tin chung có số dư nguồn.
    """
    return await session.scalar(
        select(BotInstance.id)
        .join(BotConfiguration, BotConfiguration.bot_instance_id == BotInstance.id)
        .where(
            BotInstance.partner_id.is_(None),
            func.trim(func.coalesce(BotConfiguration.admin_telegram_ids, "")) != "",
            or_(
                BotInstance.is_default.is_(True),
                and_(BotInstance.is_enabled.is_(True), BotInstance.token_encrypted.is_not(None)),
            ),
        )
        .order_by(BotInstance.is_default.desc(), BotInstance.created_at)
        .limit(1)
    )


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
    always: bool = False,
) -> AdminNotification | None:
    """always: tạo cả khi chủ shop tắt loại tin này (ví nguồn hết tiền thì bot ngừng bán)."""
    preference_by_category = {
        "ORDER": "admin_notify_order",
        "PAYMENT": "admin_notify_payment",
        "STOCK": "admin_notify_stock",
        "BOT": "admin_notify_bot",
        "SYSTEM": "admin_notify_system",
    }
    preference = None if always else preference_by_category.get(category)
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


def _customer(user: User | None) -> str:
    if user is None:
        return "không rõ"
    name = " ".join(part for part in (user.first_name, user.last_name) if part) or "(không tên)"
    username = f" · @{user.telegram_username}" if user.telegram_username else ""
    return f"{name}{username} · ID {user.telegram_user_id}"


def _vnd(value: int) -> str:
    return f"{value:,}đ".replace(",", ".")


def order_notification_text(order: Order, user: User | None, status_line: str) -> str:
    """One order, one block of text: who, what, how much, and where the order stands."""
    customer = _customer(user)
    products = ", ".join(f"{item.product_name_snapshot} × {item.quantity}" for item in order.items)
    return (
        f"Khách: {customer}\nSản phẩm: {products}\n"
        f"Số tiền: {order.total_vnd:,} VND\n{status_line}"
    )


async def notify_topup(
    session: AsyncSession, attempt, amount_vnd: int, *, via: str, balance_vnd: int | None
) -> None:
    """Có người nạp tiền vào ví: nhắn Telegram admin là ai, bao nhiêu.

    balance_vnd None = tiền đã tới nhưng chưa cộng ví (sai số tiền / quá hạn), cần xử lý tay.
    Khách nạp vào ví ở shop CTV thì không báo chủ shop. Chạy trong giao dịch cộng tiền nên mọi lỗi
    ở đây đều nuốt (savepoint): lỗi báo tin không được làm mất tiền đã cộng.
    """
    if attempt.partner_id is not None:
        return
    try:
        async with session.begin_nested():
            bot_id = await store_alert_bot_id(session)
            store_id = await session.scalar(
                select(BotInstance.store_id)
                .where(BotInstance.id == bot_id if bot_id else BotInstance.is_default.is_(True))
                .limit(1)
            )
            if store_id is None:
                return
            user = await session.get(User, attempt.user_id)
            credited = balance_vnd is not None
            lines = [
                f"👤 {_customer(user)}",
                f"💳 {via} · mã {attempt.payment_code}",
                f"👛 Số dư ví sau nạp: {_vnd(balance_vnd)}"
                if credited
                else f"Khách tạo lệnh nạp {_vnd(attempt.expected_vnd)}, nhưng tiền tới sai "
                "số, quá hạn hoặc mã đã dùng rồi nên bot chưa cộng ví. Kiểm tra rồi cộng tay cho khách.",
            ]
            note = await add_admin_notification(
                session,
                store_id=store_id,
                bot_instance_id=bot_id,
                category="PAYMENT",
                severity="SUCCESS" if credited else "ERROR",
                title=f"Khách nạp {_vnd(amount_vnd)}" + ("" if credited else ", chưa cộng ví"),
                message="\n".join(lines),
                entity_type="wallet_topup",
                entity_id=attempt.id,
                to_telegram=True,
            )
            if note is not None and credited:
                note.is_read = True  # tin báo cho biết, không phải việc cần làm
    except Exception:
        logger.warning("Không tạo được thông báo nạp tiền", exc_info=True)


async def notify_unsettled_payment(
    session: AsyncSession, attempt, amount_vnd: int, transaction_id: str
) -> None:
    """Khách chuyển khoản đúng mã đơn nhưng bot không nhận: trễ, sai số tiền, hoặc đơn đã đóng.

    Chạy trong giao dịch ghi nhận tiền nên lỗi báo tin bị nuốt, không làm mất dòng tiền đó.
    """
    order = attempt.order
    if order is None:
        return
    try:
        async with session.begin_nested():
            user = await session.get(User, order.user_id)
            status = {
                OrderStatus.PENDING_PAYMENT: "đang chờ thanh toán",
                OrderStatus.EXPIRED: "đã hết hạn",
                OrderStatus.CANCELLED: "đã huỷ",
            }.get(order.status, "đã nhận tiền từ trước")
            await add_admin_notification(
                session,
                store_id=order.store_id,
                bot_instance_id=order.bot_instance_id,
                category="PAYMENT",
                severity="ERROR",
                title=f"Nhận {_vnd(amount_vnd)} chưa xử lý · {order.order_code}",
                message=order_notification_text(
                    order,
                    user,
                    f"Đơn {status}. Khách chuyển {_vnd(amount_vnd)} · {transaction_id}\n"
                    "Bot chưa giao hàng, chưa cộng ví cho khoản này. Kiểm tra rồi cộng ví hoặc "
                    "hoàn tiền cho khách.",
                ),
                # không phải "order": tin đó còn gửi nhân viên giao đơn và kèm nút huỷ đơn
                entity_type="payment_attempt",
                entity_id=attempt.id,
            )
    except Exception:
        logger.warning("Không báo được khoản tiền chưa xử lý", exc_info=True)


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
