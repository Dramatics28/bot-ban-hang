"""OTP rental: rent a number for a paid order, wait for the code, refund if none comes.

A product is an OTP product when it is a MANUAL_SERVICE with `otp_service_id` set. Its
ServiceWorkOrder goes READY -> FETCHING (number rented, waiting) -> SUBMITTED (the normal
delivery worker sends "number + code") or CANCELLED (refunded to the in-bot wallet).
Anything uncertain becomes FAILED with an admin alert, never an automatic second rental.
"""

import html
import logging
import time
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from sqlalchemy import select, update

from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import SessionLocal
from app.models.catalog import Product
from app.models.order import Order, OrderItem, OrderStatus
from app.models.payment import (
    LedgerEntryType,
    ServiceWorkOrder,
    ServiceWorkStatus,
    Wallet,
    WalletLedger,
)
from app.models.supplier import SupplierConnection, SupplierProduct
from app.models.user import User
from app.services.admin_notifications import add_admin_notification
from app.services.bot_config import get_bot_configuration
from app.services.bot_home import language_for
from app.services.supplier_funds import Shortage, alert_supplier_short, problem_text
from app.services.supplier_kinds.otp import OtpClient, OtpError
from app.services.telegram_sender import send_for_bot_user

logger = logging.getLogger(__name__)
PROVIDER_CODE = "KIEU_OTP"
CHECK_EVERY_SECONDS = 5
GRACE = timedelta(seconds=30)  # wait a little past the source's own expiry before giving up
DEFAULT_RENTAL = timedelta(minutes=10)  # used when the source returns no expiration
STALE_RENT = timedelta(minutes=2)
# /rent errors that mean no number was rented and nothing was charged.
NOT_RENTED = {
    "INVALID_PARAMETERS",
    "SERVICE_NOT_FOUND",
    "RENTAL_LIMIT_EXCEEDED",
    "INSUFFICIENT_BALANCE",
    "SERVICE_UNAVAILABLE",
    "NO_NUMBER_AVAILABLE",
}
_last_run = 0.0


def _money(value: int) -> str:
    return f"{value:,}đ".replace(",", ".")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def international(phone: str) -> str:
    digits = phone.lstrip("+")
    return "+84" + digits[1:] if digits.startswith("0") else "+" + digits


def _job_in(job_id, status: ServiceWorkStatus):
    return ServiceWorkOrder.id == job_id, ServiceWorkOrder.status == status


def _otp_jobs(*conditions):
    return (
        select(ServiceWorkOrder.id)
        .join(Order, Order.id == ServiceWorkOrder.order_id)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(Product, Product.id == OrderItem.product_id)
        .where(Product.otp_service_id.is_not(None), Order.status == OrderStatus.PAID, *conditions)
    )


async def _tell_customer(order: Order, text: str, bot: Bot | None) -> None:
    async with SessionLocal() as session:
        user = await session.get(User, order.user_id)
    try:
        await send_for_bot_user(
            bot_instance_id=order.bot_instance_id,
            user_id=order.user_id,
            fallback_chat_id=user.telegram_chat_id,
            text=text,
            fallback_bot=bot,
        )
    except Exception:
        logger.warning("Không gửi được tin OTP cho đơn %s", order.order_code)


async def _fail(job_id, reason: str, bot: Bot | None) -> None:
    """Outcome unknown (a number may be rented): stop and let an admin decide."""
    async with SessionLocal() as session:
        changed = await session.scalar(
            update(ServiceWorkOrder)
            .where(*_job_in(job_id, ServiceWorkStatus.FETCHING))
            .values(status=ServiceWorkStatus.FAILED, last_error=reason[:500])
            .returning(ServiceWorkOrder.order_id)
        )
        if changed is None:
            await session.rollback()
            return
        order = await session.get(Order, changed)
        await add_admin_notification(
            session,
            store_id=order.store_id,
            bot_instance_id=order.bot_instance_id,
            category="ORDER",
            severity="ERROR",
            title=f"Cần kiểm tra đơn OTP {order.order_code}",
            message=f"{reason}. Kiểm tra lịch sử thuê ở nguồn rồi giao tay hoặc hoàn tiền.",
            entity_type="order",
            entity_id=order.id,
        )
        await session.commit()
    await _tell_customer(
        order,
        f"⚠️ Đơn <code>{html.escape(order.order_code)}</code> gặp sự cố khi lấy mã OTP. "
        "Admin sẽ kiểm tra và xử lý cho bạn.",
        bot,
    )


async def _alert_funds(session, order: Order) -> None:
    """The source refused the rental for lack of balance: tell the admin to top it up."""
    item = await session.scalar(select(OrderItem).where(OrderItem.order_id == order.id).limit(1))
    mapping = (
        await session.scalar(
            select(SupplierProduct).where(SupplierProduct.product_id == item.product_id)
        )
        if item is not None
        else None
    )
    connection = await session.get(SupplierConnection, mapping.supplier_id) if mapping else None
    if connection is None:
        return
    try:  # never let the alert undo the refund
        async with session.begin_nested():
            await alert_supplier_short(
                session,
                Shortage(
                    supplier_id=connection.id,
                    supplier_name=connection.display_name,
                    store_id=connection.store_id,
                    product_name=item.product_name_snapshot,
                    balance_vnd=None,  # the source only said INSUFFICIENT_BALANCE
                    need_vnd=mapping.supplier_price_vnd,
                ),
                paid=True,
            )
    except Exception:
        logger.exception("Không tạo được cảnh báo nguồn thiếu số dư")


async def _refund(
    job_id, reason: str, bot: Bot | None, *, alert: bool, funds: bool = False
) -> None:
    """No code will be delivered: give the customer their money back in the bot wallet.

    funds: the source had too little balance. The customer is told the bot has a problem (not that
    no code came) and the admin is alerted to top up.
    """
    async with SessionLocal() as session:
        job = await session.scalar(
            select(ServiceWorkOrder)
            .where(*_job_in(job_id, ServiceWorkStatus.FETCHING))
            .with_for_update()
        )
        if job is None:
            return
        order = await session.scalar(
            select(Order).where(Order.id == job.order_id, Order.status == OrderStatus.PAID)
            .with_for_update()
        )
        if order is None:
            return
        wallet = await session.scalar(
            select(Wallet)
            .where(
                Wallet.user_id == order.user_id,
                Wallet.partner_id == order.partner_id
                if order.partner_id is not None
                else Wallet.partner_id.is_(None),
            )
            .with_for_update()
        )
        if wallet is None:
            wallet = Wallet(
                user_id=order.user_id, partner_id=order.partner_id, balance_vnd=0, version=0
            )
            session.add(wallet)
            await session.flush()
        wallet.balance_vnd += order.total_vnd
        wallet.version += 1
        session.add(
            WalletLedger(
                wallet_id=wallet.id,
                entry_type=LedgerEntryType.REFUND,
                amount_vnd=order.total_vnd,
                balance_after_vnd=wallet.balance_vnd,
                idempotency_key=f"otp-refund:{order.id}",
                reason=f"Không nhận được OTP · {order.order_code}",
                order_id=order.id,
            )
        )
        order.status = OrderStatus.PAID_OUT_OF_STOCK
        job.status = ServiceWorkStatus.CANCELLED
        job.last_error = reason[:500]
        await add_admin_notification(
            session,
            store_id=order.store_id,
            bot_instance_id=order.bot_instance_id,
            category="ORDER",
            severity="ERROR" if alert else "WARNING",
            title=f"Đã hoàn ví đơn OTP {order.order_code}",
            message=f"{reason}. Đã cộng {_money(order.total_vnd)} vào ví khách.",
            entity_type="order",
            entity_id=order.id,
        )
        if funds:
            await _alert_funds(session, order)
            user = await session.get(User, order.user_id)
            configuration = await get_bot_configuration(session, order.bot_instance_id)
            language = await language_for(session, order.bot_instance_id, user)
        await session.commit()
    if funds:
        text = problem_text(
            language,
            configuration.support_username if configuration else None,
            order_code=order.order_code,
            amount_vnd=order.total_vnd,
        )
    else:
        text = (
            f"⏱️ Đơn <code>{html.escape(order.order_code)}</code> không nhận được mã OTP. "
            f"Đã hoàn <b>{_money(order.total_vnd)}</b> vào số dư bot, bạn có thể mua lại."
        )
    await _tell_customer(order, text, bot)


async def _rent(client: OtpClient, job_id, bot: Bot | None) -> None:
    async with SessionLocal() as session:
        order_id = await session.scalar(
            update(ServiceWorkOrder)
            .where(*_job_in(job_id, ServiceWorkStatus.READY))
            .values(
                status=ServiceWorkStatus.FETCHING,
                attempts=ServiceWorkOrder.attempts + 1,
                last_error=None,
            )
            .returning(ServiceWorkOrder.order_id)
        )
        await session.commit()
        if order_id is None:
            return
        order = await session.get(Order, order_id)
        service_id = await session.scalar(
            select(Product.otp_service_id)
            .join(OrderItem, OrderItem.product_id == Product.id)
            .where(OrderItem.order_id == order_id)
            .limit(1)
        )
    if not service_id:
        await _refund(job_id, "Sản phẩm chưa có mã dịch vụ OTP", bot, alert=True)
        return
    try:
        rental = await client.rent(service_id)
    except OtpError as exc:
        if exc.code == "RATE_LIMIT":
            async with SessionLocal() as session:
                await session.execute(
                    update(ServiceWorkOrder)
                    .where(*_job_in(job_id, ServiceWorkStatus.FETCHING))
                    .values(status=ServiceWorkStatus.READY)
                )
                await session.commit()
        elif exc.code in NOT_RENTED:
            await _refund(
                job_id,
                f"Không thuê được số ({exc.code})",
                bot,
                alert=True,
                funds=exc.code == "INSUFFICIENT_BALANCE",
            )
        else:
            await _fail(job_id, f"Thuê số không rõ kết quả ({exc})", bot)
        return
    expires_at = rental.expires_at or datetime.now(UTC) + DEFAULT_RENTAL
    async with SessionLocal() as session:
        job = await session.get(ServiceWorkOrder, job_id)
        job.otp_order_id = rental.order_id
        job.otp_phone = rental.phone
        job.otp_expires_at = expires_at
        await session.commit()
    minutes = max(1, round((expires_at - datetime.now(UTC)).total_seconds() / 60))
    await _tell_customer(
        order,
        "📱 <b>Số điện thoại của bạn</b>: "
        f"<code>{html.escape(international(rental.phone))}</code>\n"
        f"(số trong nước: <code>{html.escape(rental.phone)}</code>)\n"
        f"🧾 Đơn <code>{html.escape(order.order_code)}</code>\n\n"
        "Nhập số này vào nơi cần xác minh rồi bấm gửi mã. Bot sẽ gửi mã OTP ngay khi nhận được "
        f"(chờ tối đa khoảng {minutes} phút). Không có mã thì bot tự hoàn tiền vào số dư.",
        bot,
    )


async def _poll(client: OtpClient, job_id) -> tuple[str, str] | None:
    """Returns ("refund", reason) when the rental ended without a code, else None."""
    async with SessionLocal() as session:
        job = await session.get(ServiceWorkOrder, job_id)
        if job is None or job.status != ServiceWorkStatus.FETCHING or not job.otp_order_id:
            return None
        order_id, phone = job.otp_order_id, job.otp_phone or ""
        deadline = _aware(job.otp_expires_at) + GRACE if job.otp_expires_at else None
    now = datetime.now(UTC)
    try:
        state = await client.check(order_id)
    except OtpError as exc:
        if deadline and now > deadline + timedelta(minutes=5):
            return ("fail", f"Không kiểm tra được đơn thuê {order_id} ({exc})")
        return None  # try again on the next turn
    if state.status == "success" and state.otp:
        result = f"Số điện thoại: {phone}\nMã OTP: {state.otp}"
        if state.sms and state.sms != state.otp:
            result += f"\nTin nhắn: {state.sms}"
        async with SessionLocal() as session:
            await session.execute(
                update(ServiceWorkOrder)
                .where(*_job_in(job_id, ServiceWorkStatus.FETCHING))
                .values(status=ServiceWorkStatus.SUBMITTED, result_encrypted=encrypt_secret(result))
            )
            await session.commit()
        return None
    if state.status in {"cancelled", "expired"}:
        return ("refund", f"Số {phone} hết hạn, không nhận được OTP ({state.status})")
    if deadline and now > deadline:
        try:
            await client.cancel(order_id)
        except OtpError as exc:
            if exc.code == "OTP_ALREADY_RECEIVED":
                return None  # the code arrived meanwhile: picked up on the next check
            # Other codes (CANCEL_NOT_SUPPORTED, ORDER_EXPIRED, …): the customer is refunded anyway.
        return ("refund", f"Số {phone} quá thời gian, không nhận được OTP")
    return None


async def process_otp_jobs(bot: Bot | None = None) -> None:
    global _last_run
    if time.monotonic() - _last_run < CHECK_EVERY_SECONDS:
        return
    _last_run = time.monotonic()
    async with SessionLocal() as session:
        ready = list(await session.scalars(
            _otp_jobs(ServiceWorkOrder.status == ServiceWorkStatus.READY).limit(5)
        ))
        waiting = list(await session.scalars(
            _otp_jobs(
                ServiceWorkOrder.status == ServiceWorkStatus.FETCHING,
                ServiceWorkOrder.otp_order_id.is_not(None),
            ).limit(20)
        ))
        stale = list(await session.scalars(
            _otp_jobs(
                ServiceWorkOrder.status == ServiceWorkStatus.FETCHING,
                ServiceWorkOrder.otp_order_id.is_(None),
                ServiceWorkOrder.updated_at <= datetime.now(UTC) - STALE_RENT,
            ).limit(20)
        ))
        if not (ready or waiting or stale):
            return
        connection = await session.scalar(
            select(SupplierConnection).where(
                SupplierConnection.provider_code == PROVIDER_CODE,
                SupplierConnection.is_enabled.is_(True),
                SupplierConnection.api_key_encrypted.is_not(None),
            )
        )
        encrypted_key = connection.api_key_encrypted if connection else None
        base_url = connection.base_url if connection else None
    for job_id in stale:
        await _fail(job_id, "Thuê số bị gián đoạn, không rõ đã thuê chưa", bot)
    if encrypted_key is None:
        return  # paid OTP orders wait (READY) until the OTP source is enabled
    async with OtpClient(decrypt_secret(encrypted_key), base_url=base_url) as client:
        for job_id in ready:
            await _rent(client, job_id, bot)
        for job_id in waiting:
            outcome = await _poll(client, job_id)
            if outcome and outcome[0] == "refund":
                await _refund(job_id, outcome[1], bot, alert=False)
            elif outcome:
                await _fail(job_id, outcome[1], bot)


def otp_html(job: ServiceWorkOrder | None) -> str:
    """Admin order page line for an OTP rental."""
    if job is None or not job.otp_order_id or not job.otp_phone:
        return ""
    expires = _aware(job.otp_expires_at).strftime("%H:%M %d/%m UTC") if job.otp_expires_at else "—"
    return (
        f"<p class='subtle'>Số thuê: <strong>{html.escape(job.otp_phone or '')}</strong>"
        f" · Đơn thuê: <code>{html.escape(job.otp_order_id)}</code> · Hết hạn: {expires}</p>"
    )
