"""Đơn dịch vụ đã trả tiền mà ví nguồn thiếu: cộng tiền vào số dư bot của khách và đóng đơn.

Hàng tự giao làm việc này ở supplier_orders.process_job. Ở đây là đơn có ServiceWorkOrder: món giao
tay liên kết nguồn (refund_if_short, xét đúng một lần ngay sau khi tiền về) và dịch vụ cắm thêm (gọi
refund_short_service khi nguồn của nó báo thiếu tiền).
"""

import logging

from sqlalchemy import select, update

from app.db.session import SessionLocal
from app.models.catalog import Product
from app.models.order import Order, OrderItem, OrderSource, OrderStatus
from app.models.payment import ServiceWorkOrder, ServiceWorkStatus
from app.models.user import User
from app.services.supplier_funds import (
    Shortage,
    SupplierFundsError,
    alert_paid_short,
    ensure_supplier_funds,
    refund_reason,
    refunded_message,
)
from app.services.telegram_sender import send_for_bot_user

logger = logging.getLogger(__name__)


async def refund_short_service(
    job_id, shortage: Shortage | None, reason: str, bot=None,
    statuses: tuple = (ServiceWorkStatus.READY,),
) -> bool:
    """Chưa mua gì ở nguồn. Trạng thái việc và đơn đổi có điều kiện trong một giao dịch, nên gọi lại
    hay gọi cùng lúc cũng chỉ cộng tiền một lần. False = nơi khác đã xử lý."""
    from app.services.supplier_orders import _credit_wallet  # lazy: import vòng

    async with SessionLocal() as session:
        order_id = await session.scalar(
            update(ServiceWorkOrder)
            .where(ServiceWorkOrder.id == job_id, ServiceWorkOrder.status.in_(statuses))
            .values(status=ServiceWorkStatus.CANCELLED, last_error=reason[:500])
            .returning(ServiceWorkOrder.order_id)
        )
        paid = order_id and await session.scalar(
            update(Order)
            .where(Order.id == order_id, Order.status == OrderStatus.PAID)
            .values(status=OrderStatus.PAID_OUT_OF_STOCK)
            .returning(Order.id)
        )
        if not paid:
            await session.rollback()
            return False
        order = await session.get(Order, order_id)
        await _credit_wallet(
            session, order, order.total_vnd, f"funds-short:{order.id}", refund_reason(order)
        )
        await alert_paid_short(session, order, shortage)
        user = await session.get(User, order.user_id)
        text, markup = await refunded_message(session, order)
        await session.commit()
    try:
        await send_for_bot_user(
            bot_instance_id=order.bot_instance_id,
            user_id=order.user_id,
            fallback_chat_id=user.telegram_chat_id if user else None,
            text=text,
            fallback_bot=bot,
            reply_markup=markup,
        )
    except Exception:
        logger.warning("Không gửi được thông báo cộng số dư cho đơn %s", order.order_code)
    return True


async def refund_if_short(job_id, bot=None) -> bool:
    """Gọi trước khi hỏi thông tin khách hoặc giao việc cho admin. True = đã trả tiền, bỏ qua đơn.
    Đơn API đại lý và đơn đã hỏi thông tin thì để nguyên cho admin làm."""
    try:
        async with SessionLocal() as session:
            row = (
                await session.execute(
                    select(Product, OrderItem.quantity)
                    .join(OrderItem, OrderItem.product_id == Product.id)
                    .join(Order, Order.id == OrderItem.order_id)
                    .join(ServiceWorkOrder, ServiceWorkOrder.order_id == Order.id)
                    .where(
                        ServiceWorkOrder.id == job_id,
                        ServiceWorkOrder.status == ServiceWorkStatus.READY,
                        ServiceWorkOrder.info_requested_at.is_(None),
                        Order.status == OrderStatus.PAID,
                        Order.source == OrderSource.TELEGRAM,
                    )
                )
            ).first()
            if row is None:
                return False
            shortage = None
            try:
                await ensure_supplier_funds(session, row[0], row[1] or 1)
            except SupplierFundsError as exc:
                shortage = exc.shortage
            await session.commit()  # số dư vừa đọc lại
        if shortage is None:
            return False
        return await refund_short_service(job_id, shortage, "Ví nguồn không đủ tiền", bot)
    except Exception:  # không kiểm được thì đơn đi tiếp như thường
        logger.exception("Không kiểm được ví nguồn cho đơn dịch vụ %s", job_id)
        return False
