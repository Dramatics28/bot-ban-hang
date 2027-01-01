"""Manual-order alerts on the admins' Telegram, and delivery by replying to them.

Admin ids live per bot in BotConfiguration.admin_telegram_ids. Everything is sent from the
delivery worker, so a Telegram failure is only logged and never blocks order processing.
"""

import html
import logging
import re
from datetime import UTC, datetime, timedelta, timezone

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import exists, func, select, update

from app import ext
from app.core.security import encrypt_secret
from app.db.session import SessionLocal
from app.models.audit import AuditLog
from app.models.bot_config import BotConfiguration
from app.models.catalog import Product, ProductType
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import AdminAccount, AdminNotification, BotInstance
from app.models.payment import (
    LedgerEntryType,
    PaymentAttempt,
    PaymentStatus,
    ServiceWorkOrder,
    ServiceWorkStatus,
    WalletLedger,
)
from app.models.user import User
from app.services.admin_notifications import add_admin_notification, store_alert_bot_id
from app.services.supplier_orders import _credit_wallet
from app.services.short_orders import refund_if_short
from app.services.telegram_sender import send_for_bot_user

logger = logging.getLogger(__name__)
ORDER_CODE = re.compile(r"\bDH-[A-Z0-9]{5}-[A-Z0-9]{5}\b")
REPLY_HINT = "↩️ Trả lời (reply) tin này bằng nội dung giao cho khách để giao đơn."
MAX_RESULT_LENGTH = 10000
KEEP_UNSENT_FOR = timedelta(days=2)  # older unsent alerts are dropped, not delivered late
# Orders fulfilled before this moment (the deploy) never get a "Hoàn thành" alert.
FULFILLED_ALERTS_FROM = datetime(2026, 12, 5, 5, 55, tzinfo=UTC)
FULFILLED_TITLE = "Hoàn thành "
CANCEL = "adm_cancel:"  # nút Huỷ trên tin báo đơn lỗi (FAILED): hỏi lại trước khi huỷ
CANCEL_OK = "adm_cancel_ok:"
CANCEL_NO = "adm_cancel_no:"


def cancel_keyboard(order_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Huỷ đơn · hoàn số dư khách", callback_data=f"{CANCEL}{order_id}")
    ]])


def confirm_cancel_keyboard(order_id, amount_vnd: int) -> InlineKeyboardMarkup:
    amount = f"{amount_vnd:,}đ".replace(",", ".")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"✅ Chắc chắn huỷ, hoàn {amount}", callback_data=f"{CANCEL_OK}{order_id}")],
        [InlineKeyboardButton(text="↩️ Thôi, không huỷ", callback_data=f"{CANCEL_NO}{order_id}")],
    ])


def parse_admin_ids(raw: str) -> list[int]:
    """'123, 456' -> [123, 456]; raises ValueError on anything that is not a Telegram user id."""
    ids = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or not 0 < int(part) < 10**15:
            raise ValueError(part)
        if int(part) not in ids:
            ids.append(int(part))
    return ids


async def admin_ids_for_bot(session, bot_instance_id) -> list[int]:
    if bot_instance_id is None:
        bot_instance_id = await session.scalar(
            select(BotInstance.id).where(BotInstance.is_default.is_(True)).limit(1)
        )
    raw = await session.scalar(
        select(BotConfiguration.admin_telegram_ids).where(
            BotConfiguration.bot_instance_id == bot_instance_id
        )
    )
    try:
        return parse_admin_ids(raw or "")
    except ValueError:
        return []


async def staff_ids_for_order(session, order_id) -> list[int]:
    """Telegram của nhân viên được gán sản phẩm của đơn (tài khoản còn mở, đã điền ID)."""
    staff_id = await session.scalar(
        select(AdminAccount.telegram_user_id)
        .join(Product, Product.assigned_staff_id == AdminAccount.id)
        .join(OrderItem, OrderItem.product_id == Product.id)
        .where(
            OrderItem.order_id == order_id,
            AdminAccount.is_active.is_(True),
            AdminAccount.telegram_user_id.is_not(None),
        )
        .limit(1)
    )
    return [staff_id] if staff_id else []


async def submit_service_result(session, order_id, result: str) -> bool:
    """Same step as the web form: the delivery worker then sends the normal delivery message."""
    claimed = await session.scalar(
        update(ServiceWorkOrder)
        .where(
            ServiceWorkOrder.order_id == order_id,
            ServiceWorkOrder.status.in_((ServiceWorkStatus.READY, ServiceWorkStatus.FAILED)),
        )
        .values(
            result_encrypted=encrypt_secret(result.strip()),
            status=ServiceWorkStatus.SUBMITTED,
            last_error=None,
        )
        .returning(ServiceWorkOrder.id)
    )
    return claimed is not None


async def notify_paid_manual_orders(bot: Bot | None = None) -> int:
    """One alert per paid manual-service order: what was bought, by whom, how it was paid."""
    async with SessionLocal() as session:
        job_ids = list(
            await session.scalars(
                select(ServiceWorkOrder.id)
                .join(Order, Order.id == ServiceWorkOrder.order_id)
                .join(OrderItem, OrderItem.order_id == Order.id)
                .join(Product, Product.id == OrderItem.product_id)
                .where(
                    Order.status == OrderStatus.PAID,
                    ServiceWorkOrder.status == ServiceWorkStatus.READY,
                    ServiceWorkOrder.admin_notified_at.is_(None),
                    Product.product_type == ProductType.MANUAL_SERVICE,
                    Product.otp_service_id.is_(None),  # OTP rentals are automatic
                    *ext.not_service_products(Product.id),  # so are these
                )
                .limit(20)
            )
        )
    job_ids = [job_id for job_id in job_ids if not await refund_if_short(job_id, bot)]
    async with SessionLocal() as session:
        for job_id in job_ids:
            order_id = await session.scalar(
                update(ServiceWorkOrder)
                .where(ServiceWorkOrder.id == job_id, ServiceWorkOrder.admin_notified_at.is_(None))
                .values(admin_notified_at=datetime.now(UTC))
                .returning(ServiceWorkOrder.order_id)
            )
            if order_id is None:
                continue
            order = await session.get(Order, order_id)
            item = await session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
            user = await session.get(User, order.user_id)
            paid_by_bank = await session.scalar(
                select(
                    exists().where(
                        PaymentAttempt.order_id == order.id,
                        PaymentAttempt.status == PaymentStatus.PAID,
                    )
                )
            )
            amount = f"{order.total_vnd:,}đ".replace(",", ".")
            await add_admin_notification(
                session,
                store_id=order.store_id,
                bot_instance_id=order.bot_instance_id,
                category="ORDER",
                severity="WARNING",
                title=f"Đơn giao tay {order.order_code}",
                message=(
                    f"📦 {item.product_name_snapshot} × {item.quantity}\n"
                    f"💰 {amount} · {'Chuyển khoản' if paid_by_bank else 'Số dư ví'}\n"
                    f"👤 {user.first_name or '—'} · "
                    f"{'@' + user.telegram_username if user.telegram_username else 'không có @'}"
                    f" · ID {user.telegram_user_id}"
                ),
                entity_type="order",
                entity_id=order.id,
                to_telegram=True,
            )
        await session.commit()
    return len(job_ids)


async def fulfilled_orders_to_notify(session, limit: int = 20) -> list[Order]:
    """FULFILLED orders (any delivery kind) that have no "Hoàn thành" alert yet, recent only.

    shortcut: no "fulfilled_at" column, so updated_at stands in; the alert row itself is the
    once-only mark. Upgrade to a real column if fulfilled orders start being edited later.
    """
    since = max(FULFILLED_ALERTS_FROM, datetime.now(UTC) - KEEP_UNSENT_FOR)
    return list(
        await session.scalars(
            select(Order)
            .where(
                Order.status == OrderStatus.FULFILLED,
                Order.updated_at >= since,
                ~exists().where(
                    AdminNotification.entity_type == "order",
                    AdminNotification.entity_id == Order.id,
                    AdminNotification.title.startswith(FULFILLED_TITLE),
                ),
            )
            .order_by(Order.updated_at)
            .limit(limit)
        )
    )


async def notify_fulfilled_orders() -> int:
    """One short alert per completed order: who, what, how much, how paid. Never the delivered data."""
    async with SessionLocal() as session:
        orders = await fulfilled_orders_to_notify(session)
        for order in orders:
            items = list(await session.scalars(select(OrderItem).where(OrderItem.order_id == order.id)))
            user = await session.get(User, order.user_id)
            paid_by_bank = await session.scalar(
                select(
                    exists().where(
                        PaymentAttempt.order_id == order.id,
                        PaymentAttempt.status == PaymentStatus.PAID,
                    )
                )
            )
            amount = f"{order.total_vnd:,}đ".replace(",", ".")
            at = (order.updated_at.astimezone(timezone(timedelta(hours=7)))).strftime("%H:%M %d/%m")
            note = await add_admin_notification(
                session,
                store_id=order.store_id,
                bot_instance_id=order.bot_instance_id,
                category="ORDER",
                severity="SUCCESS",
                title=f"{FULFILLED_TITLE}{order.order_code}",
                message=(
                    f"📦 {', '.join(f'{i.product_name_snapshot} × {i.quantity}' for i in items)}\n"
                    f"💰 {amount} · {'Chuyển khoản' if paid_by_bank else 'Số dư ví'}\n"
                    f"👤 {user.first_name or '—'} · "
                    f"{'@' + user.telegram_username if user.telegram_username else 'không có @'}\n"
                    f"🕐 {at}"
                ),
                entity_type="order",
                entity_id=order.id,
                to_telegram=True,
            )
            if note is not None:
                note.is_read = True  # a Telegram heads-up, not something to act on in the web list
        await session.commit()
    return len(orders)


async def forward_admin_notifications(bot: Bot | None = None) -> int:
    """Send alerts marked telegram_pending to the bot's admin ids, once each."""
    async with SessionLocal() as session:
        pending = list(
            await session.scalars(
                select(AdminNotification.id)
                .where(AdminNotification.telegram_pending.is_(True))
                .order_by(AdminNotification.created_at)
                .limit(200)
            )
        )
    sent = 0
    keep_since = datetime.now(UTC) - KEEP_UNSENT_FOR
    for notification_id in pending:
        async with SessionLocal() as session:
            waiting = await session.get(AdminNotification, notification_id)
            if waiting is None:
                continue
            # tin chung của shop: bot mặc định có thể chưa có token/ID admin
            bot_id = waiting.bot_instance_id or await store_alert_bot_id(session)
            if (
                waiting.created_at > keep_since
                and not await admin_ids_for_bot(session, bot_id)
                and not (
                    waiting.entity_type == "order" and waiting.entity_id
                    and await staff_ids_for_order(session, waiting.entity_id)
                )
            ):
                # No admin id entered yet: keep recent alerts so they arrive once one is.
                continue
            claimed = await session.scalar(
                update(AdminNotification)
                .where(
                    AdminNotification.id == notification_id,
                    AdminNotification.telegram_pending.is_(True),
                )
                .values(telegram_pending=False)
                .returning(AdminNotification.id)
            )
            await session.commit()
            if claimed is None:
                continue
            notification = await session.get(AdminNotification, notification_id)
            admin_ids = await admin_ids_for_bot(session, bot_id)
            markup = None
            lines = [f"🔔 <b>{html.escape(notification.title)}</b>"]
            if notification.message:
                lines.append(html.escape(notification.message))
            order = (
                await session.get(Order, notification.entity_id)
                if notification.entity_type == "order" and notification.entity_id
                else None
            )
            if order is not None:
                lines.append(f"🧾 Mã đơn: <code>{html.escape(order.order_code)}</code>")
                staff = await staff_ids_for_order(session, order.id)
                admin_ids += [s for s in staff if s not in admin_ids]
                job_status = await session.scalar(
                    select(ServiceWorkOrder.status).where(ServiceWorkOrder.order_id == order.id)
                )
                if order.status == OrderStatus.PAID and job_status in (
                    ServiceWorkStatus.READY, ServiceWorkStatus.FAILED
                ):
                    lines.append(REPLY_HINT)
                if order.status == OrderStatus.PAID and job_status == ServiceWorkStatus.FAILED:
                    markup = cancel_keyboard(order.id)  # FAILED: không worker nào còn chạy đơn này
        for admin_id in admin_ids:
            try:
                await send_for_bot_user(
                    bot_instance_id=bot_id,
                    user_id=None,
                    fallback_chat_id=admin_id,
                    text="\n".join(lines),
                    fallback_bot=bot,
                    reply_markup=markup,
                )
                sent += 1
            except Exception:
                logger.warning(
                    "Không gửi được thông báo %s tới Telegram %s", notification.title, admin_id
                )
    return sent


async def is_admin_delivery_reply(session, bot_instance_id, telegram_user_id, replied_text) -> bool:
    """Admin của bot hoặc nhân viên còn mở trả lời tin báo đơn; quyền theo đơn kiểm lúc giao."""
    if REPLY_HINT not in replied_text:
        return False
    if telegram_user_id in await admin_ids_for_bot(session, bot_instance_id):
        return True
    return bool(await session.scalar(
        select(AdminAccount.id).where(
            AdminAccount.telegram_user_id == telegram_user_id, AdminAccount.is_active.is_(True)
        ).limit(1)
    ))


async def deliver_from_admin_reply(
    session, *, bot_instance_id, admin_telegram_id: int, replied_text: str, result: str
) -> str:
    """Complete a manual order from an admin's Telegram reply; returns the answer for the admin."""
    match = ORDER_CODE.search(replied_text)
    if match is None:
        return "⚠️ Không thấy mã đơn trong tin bạn trả lời."
    code = match.group(0)
    result = result.strip()
    if not result or len(result) > MAX_RESULT_LENGTH:
        return f"⚠️ Nội dung giao phải từ 1 đến {MAX_RESULT_LENGTH} ký tự."
    order = await session.scalar(
        select(Order).where(Order.order_code == code, Order.bot_instance_id == bot_instance_id)
    )
    if order is None:
        return f"⚠️ Không tìm thấy đơn <code>{code}</code> của bot này."
    if admin_telegram_id not in await admin_ids_for_bot(
        session, bot_instance_id
    ) and admin_telegram_id not in await staff_ids_for_order(session, order.id):
        return f"⛔ Đơn <code>{code}</code> không thuộc sản phẩm được gán cho bạn."
    if order.status != OrderStatus.PAID or not await submit_service_result(
        session, order.id, result
    ):
        return f"⛔ Đơn <code>{code}</code> đã giao hoặc không còn chờ giao; không giao lại."
    session.add(
        AuditLog(
            actor=f"telegram:{admin_telegram_id}",
            action="SERVICE_RESULT_SUBMITTED",
            entity_type="order",
            entity_id=order.id,
            details={"length": len(result), "via": "telegram_reply"},
        )
    )
    await session.commit()
    return f"✅ Đã giao đơn <code>{code}</code>. Bot đang gửi nội dung cho khách."


async def may_act_on_order(session, bot_instance_id, telegram_user_id: int, order_id) -> bool:
    """Admin của bot, hoặc nhân viên được gán sản phẩm của đơn."""
    return telegram_user_id in await admin_ids_for_bot(
        session, bot_instance_id
    ) or telegram_user_id in await staff_ids_for_order(session, order_id)


async def refund_left(session, order: Order) -> int:
    """Tiền khách trả trừ phần đã hoàn vào ví cho đơn này (nếu có)."""
    refunded = await session.scalar(
        select(func.coalesce(func.sum(WalletLedger.amount_vnd), 0)).where(
            WalletLedger.order_id == order.id, WalletLedger.entry_type == LedgerEntryType.REFUND
        )
    )
    return max(order.total_vnd - int(refunded or 0), 0)


async def cancellable_order(session, bot_instance_id, order_id) -> Order | None:
    """Đơn của bot này, đã trả tiền, việc đang FAILED: huỷ được."""
    order = await session.scalar(
        select(Order).where(
            Order.id == order_id,
            Order.bot_instance_id == bot_instance_id,
            Order.status == OrderStatus.PAID,
        )
    )
    if order is None:
        return None
    status = await session.scalar(
        select(ServiceWorkOrder.status).where(ServiceWorkOrder.order_id == order.id)
    )
    return order if status == ServiceWorkStatus.FAILED else None


async def cancel_failed_order(
    session, *, bot_instance_id, admin_telegram_id: int, order_id
) -> tuple[Order | None, int, str]:
    """Huỷ đơn FAILED và hoàn phần còn lại vào số dư bot của khách, một lần duy nhất.

    Khoá việc + đơn (FOR UPDATE) rồi mới đổi trạng thái: bấm 2 lần, 2 admin cùng bấm, hay admin
    vừa reply giao đơn cùng lúc thì chỉ một bên thắng; khoá idempotency của sổ ví chặn cộng 2 lần.
    Trả về (đơn, số tiền đã hoàn, câu trả lời cho admin); đơn None nghĩa là không huỷ.
    """
    job = await session.scalar(
        select(ServiceWorkOrder)
        .join(Order, Order.id == ServiceWorkOrder.order_id)
        .where(
            ServiceWorkOrder.order_id == order_id,
            Order.bot_instance_id == bot_instance_id,
            ServiceWorkOrder.status == ServiceWorkStatus.FAILED,
        )
        .with_for_update()
    )
    order = (
        await session.scalar(
            select(Order).where(Order.id == order_id, Order.status == OrderStatus.PAID).with_for_update()
        )
        if job is not None
        else None
    )
    if order is None:
        await session.rollback()
        return None, 0, "⛔ Đơn này đã được giao, huỷ hoặc hoàn tiền rồi; bot không làm lại."
    if not await may_act_on_order(session, bot_instance_id, admin_telegram_id, order.id):
        code = order.order_code
        await session.rollback()
        return None, 0, f"⛔ Đơn <code>{code}</code> không thuộc sản phẩm được gán cho bạn."
    amount = await refund_left(session, order)
    if amount:
        await _credit_wallet(
            session, order, amount, f"admin-cancel:{order.id}",
            f"Huỷ đơn, hoàn tiền · {order.order_code}",
        )
    order.status = OrderStatus.PAID_OUT_OF_STOCK  # web: "Đã hoàn tiền vào ví"
    job.status = ServiceWorkStatus.CANCELLED
    job.last_error = f"Admin huỷ qua Telegram (trước đó: {job.last_error or 'lỗi'})"[:500]
    session.add(
        AuditLog(
            actor=f"telegram:{admin_telegram_id}",
            action="ORDER_CANCELLED_REFUNDED",
            entity_type="order",
            entity_id=order.id,
            details={"amount_vnd": amount, "via": "telegram_cancel_button"},
        )
    )
    await session.commit()
    money = f"{amount:,}đ".replace(",", ".")
    return order, amount, f"✅ Đã huỷ đơn <code>{order.order_code}</code>, hoàn {money} vào số dư bot của khách."
