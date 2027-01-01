import asyncio
import logging
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.types import BufferedInputFile
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app import ext
from app.core.security import decrypt_secret
from app.db.session import SessionLocal
from app.models.catalog import InventoryItem, InventoryStatus, Product
from app.models.order import Order, OrderStatus
from app.models.organization import AdminNotification
from app.models.payment import Delivery, DeliveryStatus, ServiceWorkOrder, ServiceWorkStatus
from app.services.orders import (
    build_delivery_caption,
    build_delivery_document,
    build_delivery_message,
    delivery_copy_keyboard,
)
from app.services.admin_telegram import (
    forward_admin_notifications,
    notify_fulfilled_orders,
    notify_paid_manual_orders,
)
from app.services.order_info import request_customer_info
from app.services.telegram_sender import send_for_bot_user
from app.services.run_window import pause, running

logger = logging.getLogger(__name__)


async def send_purchase_guide(order: Order, product_id, bot: Bot | None) -> None:
    """The product's guide picture right under the delivery message, if it has one.

    shortcut: uses the product's current picture, not a per-order snapshot (pictures are big);
    snapshot it like post_purchase_note if guides ever need to differ per order.
    """
    async with SessionLocal() as session:
        product = await session.get(Product, product_id)
        data = product.post_purchase_image_data if product else None
        mime = product.post_purchase_image_mime if product else None
    if not data:
        return
    try:
        await send_for_bot_user(
            bot_instance_id=order.bot_instance_id,
            user_id=order.user_id,
            fallback_chat_id=order.user.telegram_chat_id,
            text="📖 <b>Hướng dẫn sử dụng</b>",
            photo=BufferedInputFile(
                data, filename="huong-dan.png" if mime == "image/png" else "huong-dan.jpg"
            ),
            fallback_bot=bot,
        )
    except Exception:
        logger.warning("Không gửi được ảnh hướng dẫn cho đơn %s", order.order_code)
STALE_SEND_AFTER = timedelta(minutes=5)
TELEGRAM_SEND_TIMEOUT_SECONDS = 90


def _review_notice(order: Order, reason: str) -> AdminNotification:
    return AdminNotification(
        store_id=order.store_id,
        bot_instance_id=order.bot_instance_id,
        category="SYSTEM",
        severity="ERROR",
        title=f"Cần kiểm tra giao hàng {order.order_code}",
        message=reason,
        entity_type="order",
        entity_id=order.id,
        is_read=False,
        telegram_pending=True,
    )


async def _review_stale_sends() -> None:
    """Never resend a Telegram request whose result is uncertain."""
    cutoff = datetime.now(UTC) - STALE_SEND_AFTER
    async with SessionLocal() as session:
        stale_deliveries = list(
            await session.scalars(
                select(Delivery)
                .options(selectinload(Delivery.order))
                .where(Delivery.status == DeliveryStatus.SENDING, Delivery.updated_at <= cutoff)
                .limit(20)
            )
        )
        for delivery in stale_deliveries:
            changed = await session.scalar(
                update(Delivery)
                .where(
                    Delivery.id == delivery.id,
                    Delivery.status == DeliveryStatus.SENDING,
                    Delivery.updated_at <= cutoff,
                )
                .values(status=DeliveryStatus.REVIEW, last_error="Tiến trình gửi dừng giữa chừng")
                .returning(Delivery.id)
                .execution_options(synchronize_session=False)
            )
            if changed is not None:
                session.add(
                    _review_notice(
                        delivery.order,
                        "Chưa rõ khách đã nhận mã hàng. Kiểm tra Telegram trước khi gửi lại.",
                    )
                )

        stale_services = list(
            await session.scalars(
                select(ServiceWorkOrder)
                .options(selectinload(ServiceWorkOrder.order))
                .where(
                    ServiceWorkOrder.status == ServiceWorkStatus.SENDING,
                    ServiceWorkOrder.updated_at <= cutoff,
                )
                .limit(20)
            )
        )
        for job in stale_services:
            changed = await session.scalar(
                update(ServiceWorkOrder)
                .where(
                    ServiceWorkOrder.id == job.id,
                    ServiceWorkOrder.status == ServiceWorkStatus.SENDING,
                    ServiceWorkOrder.updated_at <= cutoff,
                )
                .values(
                    status=ServiceWorkStatus.REVIEW,
                    last_error="Tiến trình gửi dừng giữa chừng",
                )
                .returning(ServiceWorkOrder.id)
                .execution_options(synchronize_session=False)
            )
            if changed is not None:
                session.add(
                    _review_notice(
                        job.order,
                        "Chưa rõ khách đã nhận kết quả. Kiểm tra Telegram trước khi gửi lại.",
                    )
                )
        await session.commit()


async def _claim_deliveries() -> list[Delivery]:
    async with SessionLocal() as session:
        candidates = list(
            await session.scalars(
                select(Delivery.id)
                .where(Delivery.status == DeliveryStatus.PENDING)
                .order_by(Delivery.created_at)
                .limit(20)
            )
        )
        claimed_ids = []
        for delivery_id in candidates:
            claimed_id = await session.scalar(
                update(Delivery)
                .where(Delivery.id == delivery_id, Delivery.status == DeliveryStatus.PENDING)
                .values(
                    status=DeliveryStatus.SENDING,
                    attempts=Delivery.attempts + 1,
                    last_error=None,
                )
                .returning(Delivery.id)
            )
            if claimed_id is not None:
                claimed_ids.append(claimed_id)
        await session.commit()
        if not claimed_ids:
            return []
        return list(
            await session.scalars(
                select(Delivery)
                .options(
                    selectinload(Delivery.order).selectinload(Order.user),
                    selectinload(Delivery.order).selectinload(Order.items),
                    selectinload(Delivery.inventory_item),
                )
                .where(Delivery.id.in_(claimed_ids))
            )
        )


async def _claim_service_jobs() -> list[ServiceWorkOrder]:
    async with SessionLocal() as session:
        candidates = list(
            await session.scalars(
                select(ServiceWorkOrder.id)
                .where(ServiceWorkOrder.status == ServiceWorkStatus.SUBMITTED)
                .order_by(ServiceWorkOrder.updated_at)
                .limit(20)
            )
        )
        claimed_ids = []
        for job_id in candidates:
            claimed_id = await session.scalar(
                update(ServiceWorkOrder)
                .where(
                    ServiceWorkOrder.id == job_id,
                    ServiceWorkOrder.status == ServiceWorkStatus.SUBMITTED,
                )
                .values(
                    status=ServiceWorkStatus.SENDING,
                    attempts=ServiceWorkOrder.attempts + 1,
                    last_error=None,
                )
                .returning(ServiceWorkOrder.id)
            )
            if claimed_id is not None:
                claimed_ids.append(claimed_id)
        await session.commit()
        if not claimed_ids:
            return []
        return list(
            await session.scalars(
                select(ServiceWorkOrder)
                .options(
                    selectinload(ServiceWorkOrder.order).selectinload(Order.user),
                    selectinload(ServiceWorkOrder.order).selectinload(Order.items),
                )
                .where(ServiceWorkOrder.id.in_(claimed_ids))
            )
        )


async def _mark_delivery_uncertain(delivery_id, attempt_number: int, reason: str) -> None:
    async with SessionLocal() as session:
        changed = await session.scalar(
            update(Delivery)
            .where(
                Delivery.id == delivery_id,
                Delivery.status == DeliveryStatus.SENDING,
                Delivery.attempts == attempt_number,
            )
            .values(status=DeliveryStatus.REVIEW, last_error=reason[:500])
            .returning(Delivery.id)
        )
        if changed is not None:
            delivery = await session.scalar(
                select(Delivery)
                .options(selectinload(Delivery.order))
                .where(Delivery.id == delivery_id)
            )
            session.add(
                _review_notice(
                    delivery.order,
                    "Chưa rõ khách đã nhận mã hàng. Kiểm tra Telegram trước khi gửi lại.",
                )
            )
        await session.commit()


async def _mark_service_uncertain(job_id, attempt_number: int, reason: str) -> None:
    async with SessionLocal() as session:
        changed = await session.scalar(
            update(ServiceWorkOrder)
            .where(
                ServiceWorkOrder.id == job_id,
                ServiceWorkOrder.status == ServiceWorkStatus.SENDING,
                ServiceWorkOrder.attempts == attempt_number,
            )
            .values(status=ServiceWorkStatus.REVIEW, last_error=reason[:500])
            .returning(ServiceWorkOrder.id)
        )
        if changed is not None:
            job = await session.scalar(
                select(ServiceWorkOrder)
                .options(selectinload(ServiceWorkOrder.order))
                .where(ServiceWorkOrder.id == job_id)
            )
            session.add(
                _review_notice(
                    job.order,
                    "Chưa rõ khách đã nhận kết quả. Kiểm tra Telegram trước khi gửi lại.",
                )
            )
        await session.commit()


async def deliver_pending_orders(bot: Bot | None = None) -> int:
    await _review_stale_sends()
    deliveries = await _claim_deliveries()
    for delivery in deliveries:
        order = delivery.order
        try:
            item = order.items[0]
            async with SessionLocal() as session:
                reserved = list(
                    await session.scalars(
                        select(InventoryItem)
                        .where(
                            InventoryItem.reserved_order_id == order.id,
                            InventoryItem.status == InventoryStatus.RESERVED,
                        )
                        .order_by(InventoryItem.created_at, InventoryItem.id)
                    )
                )
            if (
                not reserved
                and item.quantity == 1
                and delivery.inventory_item.status == InventoryStatus.RESERVED
            ):
                reserved = [delivery.inventory_item]
            if len(reserved) != item.quantity:
                raise ValueError("Số tài khoản đã giữ không khớp số lượng đơn")
            credentials = [decrypt_secret(stock.encrypted_payload) for stock in reserved]
            payload = (
                credentials[0]
                if len(credentials) == 1
                else "\n\n".join(
                    f"Tài khoản {index}:\n{credential}"
                    for index, credential in enumerate(credentials, 1)
                )
            )
            message = build_delivery_message(
                product_name=item.product_name_snapshot,
                delivery_payload=payload,
                warranty_days=item.warranty_days_snapshot,
                warranty_hours=item.warranty_hours_snapshot,
                post_purchase_note=item.post_purchase_note_snapshot,
                order_code=order.order_code,
                total_vnd=order.total_vnd,
            )
            async with SessionLocal() as session:
                extra, keyboard = await ext.delivery_extra(
                    session, item.product_id, order, payload
                )
            if len(message + extra) <= 4096:
                message += extra
            sent = await asyncio.wait_for(
                send_for_bot_user(
                    bot_instance_id=order.bot_instance_id,
                    user_id=order.user_id,
                    fallback_chat_id=order.user.telegram_chat_id,
                    text=build_delivery_caption(
                        order_code=order.order_code,
                        product_name=item.product_name_snapshot,
                        total_vnd=order.total_vnd,
                    ),
                    document=BufferedInputFile(
                        build_delivery_document(
                            order_code=order.order_code,
                            product_name=item.product_name_snapshot,
                            delivery_payload=payload,
                            post_purchase_note=item.post_purchase_note_snapshot,
                        ),
                        filename=f"{order.order_code}.txt",
                    ),
                    fallback_bot=bot,
                ),
                timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            await _mark_delivery_uncertain(delivery.id, delivery.attempts, str(exc))
            logger.warning("Cần kiểm tra giao đơn %s", order.order_code)
            continue
        async with SessionLocal() as session:
            changed = await session.scalar(
                update(Delivery)
                .where(
                    Delivery.id == delivery.id,
                    Delivery.status == DeliveryStatus.SENDING,
                    Delivery.attempts == delivery.attempts,
                )
                .values(
                    status=DeliveryStatus.SENT,
                    sent_at=datetime.now(UTC),
                    telegram_message_id=sent.message_id,
                )
                .returning(Delivery.id)
            )
            if changed is not None:
                stored = await session.scalar(
                    select(Delivery)
                    .options(selectinload(Delivery.order), selectinload(Delivery.inventory_item))
                    .where(Delivery.id == delivery.id)
                )
                stored.order.status = OrderStatus.FULFILLED
                stored.order.delivered_at = stored.sent_at
                reserved_items = list(
                    await session.scalars(
                        select(InventoryItem).where(
                            InventoryItem.reserved_order_id == stored.order_id,
                            InventoryItem.status == InventoryStatus.RESERVED,
                        )
                    )
                )
                if not reserved_items and item.quantity == 1:
                    reserved_items = [stored.inventory_item]
                for stock in reserved_items:
                    stock.status = InventoryStatus.SOLD
                    stock.sold_order_id = stored.order_id
                    stock.reserved_order_id = None
            await session.commit()
        if changed is not None and len(message) <= 4096:
            try:
                await send_for_bot_user(
                    bot_instance_id=order.bot_instance_id,
                    user_id=order.user_id,
                    fallback_chat_id=order.user.telegram_chat_id,
                    text=message,
                    reply_markup=keyboard or delivery_copy_keyboard(payload),
                    fallback_bot=bot,
                )
            except Exception:
                logger.warning(
                    "Đã giao file nhưng không gửi được bản sao tin đơn %s", order.order_code
                )
        if changed is not None:
            await send_purchase_guide(order, item.product_id, bot)
    return len(deliveries)


async def deliver_submitted_services(bot: Bot | None = None) -> int:
    await _review_stale_sends()
    jobs = await _claim_service_jobs()
    for job in jobs:
        order = job.order
        try:
            item = order.items[0]
            result = decrypt_secret(job.result_encrypted) if job.result_encrypted else ""
            attachment = None  # vài dịch vụ giao kèm tệp riêng
            for service in ext.services():
                result, attachment = service.split_result(result)
                if attachment is not None:
                    break
            message = build_delivery_message(
                product_name=item.product_name_snapshot,
                delivery_payload=result,
                warranty_days=item.warranty_days_snapshot,
                warranty_hours=item.warranty_hours_snapshot,
                post_purchase_note=item.post_purchase_note_snapshot,
                order_code=order.order_code,
                total_vnd=order.total_vnd,
            )
            sent = await asyncio.wait_for(
                send_for_bot_user(
                    bot_instance_id=order.bot_instance_id,
                    user_id=order.user_id,
                    fallback_chat_id=order.user.telegram_chat_id,
                    text=build_delivery_caption(
                        order_code=order.order_code,
                        product_name=item.product_name_snapshot,
                        total_vnd=order.total_vnd,
                    ),
                    document=BufferedInputFile(
                        attachment[0], filename=f"{order.order_code}.{attachment[1]}"
                    )
                    if attachment is not None
                    else BufferedInputFile(
                        build_delivery_document(
                            order_code=order.order_code,
                            product_name=item.product_name_snapshot,
                            delivery_payload=result,
                            post_purchase_note=item.post_purchase_note_snapshot,
                        ),
                        filename=f"{order.order_code}.txt",
                    ),
                    fallback_bot=bot,
                ),
                timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            await _mark_service_uncertain(job.id, job.attempts, str(exc))
            logger.warning("Cần kiểm tra gửi kết quả đơn %s", order.order_code)
            continue
        async with SessionLocal() as session:
            changed = await session.scalar(
                update(ServiceWorkOrder)
                .where(
                    ServiceWorkOrder.id == job.id,
                    ServiceWorkOrder.status == ServiceWorkStatus.SENDING,
                    ServiceWorkOrder.attempts == job.attempts,
                )
                .values(
                    status=ServiceWorkStatus.SENT,
                    sent_at=datetime.now(UTC),
                    telegram_message_id=sent.message_id,
                )
                .returning(ServiceWorkOrder.id)
            )
            if changed is not None:
                stored = await session.scalar(
                    select(ServiceWorkOrder)
                    .options(selectinload(ServiceWorkOrder.order))
                    .where(ServiceWorkOrder.id == job.id)
                )
                stored.order.status = OrderStatus.FULFILLED
                stored.order.delivered_at = stored.sent_at
            await session.commit()
        if changed is not None and len(message) <= 4096:
            try:
                await send_for_bot_user(
                    bot_instance_id=order.bot_instance_id,
                    user_id=order.user_id,
                    fallback_chat_id=order.user.telegram_chat_id,
                    text=message,
                    reply_markup=delivery_copy_keyboard(result),
                    fallback_bot=bot,
                )
            except Exception:
                logger.warning(
                    "Đã giao file nhưng không gửi được bản sao tin đơn %s", order.order_code
                )
        if changed is not None:
            await send_purchase_guide(order, item.product_id, bot)
    return len(jobs)


async def run_delivery_worker(bot: Bot | None = None) -> None:
    while running():
        try:
            await deliver_pending_orders(bot)
            await deliver_submitted_services(bot)
            await request_customer_info(bot)
            await notify_paid_manual_orders(bot)
            await notify_fulfilled_orders()
            await forward_admin_notifications(bot)
            for service in ext.services():
                await service.process_jobs(bot)
        except Exception:
            logger.exception("Tác vụ giao hàng gặp lỗi")
        await pause(3)
