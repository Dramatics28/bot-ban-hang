"""Ask a paid manual-service customer for what the admin needs (e.g. an email), store the reply.

State lives in the DB (ServiceWorkOrder.info_requested_at / customer_info), so a runner restart
or a reply days later still lands on the right order.
"""

import html
import logging
import re
from datetime import UTC, datetime

from aiogram import Bot
from sqlalchemy import or_, select, true, update

from app import ext
from app.db.session import SessionLocal
from app.models.catalog import Product
from app.models.order import Order, OrderItem, OrderStatus
from app.models.payment import ServiceWorkOrder, ServiceWorkStatus
from app.models.user import User
from app.services.admin_notifications import add_admin_notification
from app.services.catalog_icons import premium_html
from app.services.short_orders import refund_if_short
from app.services.telegram_sender import send_for_bot_user

logger = logging.getLogger(__name__)
EMAIL_PATTERN = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[A-Za-z]{2,}")
MAX_INFO_LENGTH = 500


def _wants_email(prompt: str) -> bool:
    return "mail" in prompt.lower()


def _money(value: int) -> str:
    return f"{value:,}đ".replace(",", ".")


def _waiting_query(user_id, bot_instance_id, order_id=None):
    return (
        select(
            ServiceWorkOrder,
            Order,
            OrderItem.product_name_snapshot,
            Product.customer_info_prompt,
            OrderItem.product_id,
        )
        .join(Order, Order.id == ServiceWorkOrder.order_id)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(Product, Product.id == OrderItem.product_id)
        .where(
            Order.user_id == user_id,
            true() if order_id is None else Order.id == order_id,
            Order.bot_instance_id == bot_instance_id,
            Order.status == OrderStatus.PAID,
            ServiceWorkOrder.status == ServiceWorkStatus.READY,
            ServiceWorkOrder.info_requested_at.is_not(None),
            ServiceWorkOrder.customer_info.is_(None),
        )
        .order_by(ServiceWorkOrder.info_requested_at)
        .limit(1)
    )


async def _asking_service(session, product_id):
    """Dịch vụ tự hỏi khách sau khi trả tiền (kể cả khi sản phẩm không có câu hỏi riêng)."""
    found = await ext.service_for(session, product_id)
    return found[0] if found is not None and found[0].after_paid_prompt else None


async def _next_prompt(session, row) -> str:
    if row[3]:
        return f"✍️ {html.escape(row[3])}"
    asking = await _asking_service(session, row[4])
    return f"🔐 {asking.after_paid_prompt}" if asking else ""


async def request_customer_info(bot: Bot | None = None) -> int:
    """Send the product's prompt once to every paid manual-service order that needs it."""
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
                    ServiceWorkOrder.info_requested_at.is_(None),
                    or_(
                        Product.customer_info_prompt.is_not(None)
                        & (Product.customer_info_prompt != ""),
                        *(
                            Product.id.in_(service.product_ids())
                            for service in ext.services() if service.after_paid_prompt
                        ),
                    ),
                )
                .limit(20)
            )
        )
    sent = 0
    for job_id in job_ids:
        if await refund_if_short(job_id, bot):
            continue
        async with SessionLocal() as session:
            claimed = await session.scalar(
                update(ServiceWorkOrder)
                .where(ServiceWorkOrder.id == job_id, ServiceWorkOrder.info_requested_at.is_(None))
                .values(info_requested_at=datetime.now(UTC))
                .returning(ServiceWorkOrder.order_id)
            )
            if claimed is None:
                await session.rollback()
                continue
            order = await session.get(Order, claimed)
            item = await session.scalar(select(OrderItem).where(OrderItem.order_id == order.id))
            product = await session.get(Product, item.product_id)
            user = await session.get(User, order.user_id)
            asking = None
            if not product.customer_info_prompt:  # no prompt of its own
                asking = await _asking_service(session, product.id)
                if asking is None:  # vừa gỡ liên kết hoặc xoá câu hỏi: chưa đánh dấu là đã hỏi
                    await session.rollback()
                    continue
            await session.commit()
        text = (
            "✅ <b>Thanh toán thành công!</b>\n"
            f"🧾 Đơn <code>{html.escape(order.order_code)}</code>\n"
            f"📦 {html.escape(item.product_name_snapshot)} x{item.quantity} · "
            f"<b>{_money(order.total_vnd)}</b>\n\n"
            + (
                f"✍️ {premium_html(product.customer_info_prompt)}"
                if product.customer_info_prompt
                else f"🔐 {asking.after_paid_prompt}"  # HTML on purpose
            )
        )
        try:
            await send_for_bot_user(
                bot_instance_id=order.bot_instance_id,
                user_id=order.user_id,
                fallback_chat_id=user.telegram_chat_id,
                text=text,
                fallback_bot=bot,
            )
            sent += 1
        except Exception:
            # Not resent: the order page shows "waiting", and a reply is still accepted.
            logger.warning("Không gửi được yêu cầu thông tin cho đơn %s", order.order_code)
    return sent


async def save_customer_info(
    session, *, user_id, bot_instance_id, text: str, order_id=None
) -> str | None:
    """Store a reply on the oldest waiting order (or on order_id, when the customer picked one);
    returns the bot's answer, None if none waits."""
    row = (await session.execute(_waiting_query(user_id, bot_instance_id, order_id))).first()
    if row is None:
        return None
    job, order, product_name, prompt, product_id = row
    prompt = prompt or ""
    value = text.strip()
    if (asking := await _asking_service(session, product_id)) is not None:
        info, answer = asking.take_info(value)
        if info is not None:
            job.customer_info = info  # the service's own worker picks it up and checks it
            await session.commit()
        first, _, rest = answer.partition("\n")
        code = f"🧾 Đơn <code>{html.escape(order.order_code)}</code>"
        return "\n".join(x for x in (first, code, rest) if x)
    if (
        not value
        or len(value) > MAX_INFO_LENGTH
        or (_wants_email(prompt) and not EMAIL_PATTERN.fullmatch(value))
    ):
        hint = (
            "một email hợp lệ (ví dụ: ten@gmail.com)"
            if _wants_email(prompt)
            else f"nội dung tối đa {MAX_INFO_LENGTH} ký tự"
        )
        return (
            f"⚠️ Thông tin chưa hợp lệ. Vui lòng gửi lại {hint}.\n"
            f"🧾 Đơn <code>{html.escape(order.order_code)}</code>"
        )
    job.customer_info = value
    await add_admin_notification(
        session,
        store_id=order.store_id,
        bot_instance_id=order.bot_instance_id,
        category="ORDER",
        title=f"Khách gửi thông tin đơn {order.order_code}",
        message=f"{product_name}: {value}",
        entity_type="order",
        entity_id=order.id,
        to_telegram=True,
    )
    await session.commit()
    reply = (
        f"✅ Đã nhận thông tin: <code>{html.escape(value)}</code>\n"
        f"🧾 Đơn <code>{html.escape(order.order_code)}</code>\n"
        "⏳ Admin đang xử lý, vui lòng chờ…"
    )
    following = (await session.execute(_waiting_query(user_id, bot_instance_id))).first()
    if following is not None:
        reply += (
            f"\n\n📝 Đơn <code>{html.escape(following[1].order_code)}</code> cũng cần thông tin:\n"
            + await _next_prompt(session, following)
        )
    return reply


def customer_info_html(job: ServiceWorkOrder | None) -> str:
    """Admin/staff order page block: what the customer sent, or that we are still waiting."""
    if job is None:
        return ""
    if job.customer_info:
        return (
            "<div class='field'><strong>Thông tin khách gửi</strong>"
            "<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>"
            f"{html.escape(job.customer_info)}</pre></div>"
        )
    if job.info_requested_at and job.status == ServiceWorkStatus.READY:
        return "<p class='notice'>Đang chờ khách gửi thông tin qua bot.</p>"
    return ""
