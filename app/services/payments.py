import hashlib
import json
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.bot.i18n import t, user_language
from app.core.security import encrypt_secret
from app.models.catalog import InventoryItem, InventoryStatus, Product
from app.models.order import Order, OrderStatus
from app.models.payment import (
    Delivery,
    DeliveryStatus,
    LedgerEntryType,
    PaymentAttempt,
    PaymentConfiguration,
    PaymentEvent,
    PaymentKind,
    PaymentMatchStatus,
    PaymentProviderCode,
    PaymentStatus,
    ServiceWorkOrder,
    ServiceWorkStatus,
    Wallet,
    WalletLedger,
)
from app.models.user import User
from app.services.admin_notifications import (
    add_admin_notification,
    notify_order_paid,
    notify_topup,
    notify_unsettled_payment,
)
from app.services.supplier_funds import ensure_supplier_funds

PAYMENT_WINDOW_MINUTES = 10
MIN_TOPUP_VND = 10_000
MAX_TOPUP_VND = 100_000_000
_AMOUNT_PLAIN = re.compile(r"\d+|\d{1,3}(?:[.,]\d{3})+")
_AMOUNT_SUFFIX = re.compile(r"(\d+(?:[.,]\d+)?)(k|tr|m)")


def parse_topup_amount(text: str) -> int | None:
    """'150000', '150.000', '150,000', '150k', '1tr', '1.5tr' -> VND; None if unreadable or
    outside the top-up limits."""
    raw = re.sub(r"\s+|đ$|vnd$|vnđ$", "", text.strip().lower())
    if match := _AMOUNT_SUFFIX.fullmatch(raw):
        value = Decimal(match[1].replace(",", ".")) * (1_000 if match[2] == "k" else 1_000_000)
    elif _AMOUNT_PLAIN.fullmatch(raw):
        value = Decimal(re.sub(r"[.,]", "", raw))
    else:
        return None
    if value != value.to_integral_value() or not MIN_TOPUP_VND <= value <= MAX_TOPUP_VND:
        return None
    return int(value)


class WalletPurchaseError(ValueError):
    pass


async def _reserve_order_stock(session: AsyncSession, order: Order) -> list[InventoryItem]:
    """Reserve all units in the same transaction; caller rolls back on shortage."""
    quantity = order.items[0].quantity
    items: list[InventoryItem] = []
    for _ in range(quantity):
        candidate_id = (
            select(InventoryItem.id)
            .where(
                InventoryItem.product_id == order.items[0].product_id,
                InventoryItem.status == InventoryStatus.AVAILABLE,
            )
            .order_by(InventoryItem.created_at)
            .limit(1)
            .scalar_subquery()
        )
        item_id = await session.scalar(
            update(InventoryItem)
            .where(
                InventoryItem.id == candidate_id, InventoryItem.status == InventoryStatus.AVAILABLE
            )
            .values(status=InventoryStatus.RESERVED, reserved_order_id=order.id)
            .returning(InventoryItem.id)
            .execution_options(synchronize_session="fetch")
        )
        if item_id is None:
            for item in items:
                item.status = InventoryStatus.AVAILABLE
                item.reserved_order_id = None
            return []
        item = await session.get(InventoryItem, item_id)
        if item is not None:
            item.status = InventoryStatus.RESERVED
            item.reserved_order_id = order.id
            items.append(item)
    return items


def utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# Mã ngắn để ví/app (như MoMo) chèn thêm chuỗi số vào nội dung CK không cắt mất đuôi.
# Bỏ các ký tự dễ nhầm (0/O, 1/I/L); 31^6 ≈ 887 triệu tổ hợp, đủ tránh trùng.
PAYMENT_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
PAYMENT_CODE_RANDOM_LENGTH = 6


def new_payment_code(prefix: str = "TT") -> str:
    safe_prefix = re.sub(r"[^A-Z0-9]", "", prefix.upper())[:8] or "TT"
    suffix = "".join(
        secrets.choice(PAYMENT_CODE_ALPHABET) for _ in range(PAYMENT_CODE_RANDOM_LENGTH)
    )
    return f"{safe_prefix}{suffix}"


async def get_payment_configuration(session: AsyncSession) -> PaymentConfiguration | None:
    return await session.scalar(
        select(PaymentConfiguration).order_by(PaymentConfiguration.created_at).limit(1)
    )


async def create_order_payment_attempt(session: AsyncSession, *, order, user_id) -> PaymentAttempt:
    configuration = await get_payment_configuration(session)
    expiry_minutes = (
        configuration.payment_expiry_minutes if configuration else PAYMENT_WINDOW_MINUTES
    )
    prefix = configuration.payment_code_prefix if configuration else "TT"
    expires_at = utc_now() + timedelta(minutes=expiry_minutes)
    order.expires_at = expires_at
    attempt = PaymentAttempt(
        payment_account_id=order.payment_account_id,
        partner_id=order.partner_id,
        kind=PaymentKind.ORDER,
        user_id=user_id,
        payment_code=new_payment_code(prefix),
        expected_vnd=order.total_vnd,
        status=PaymentStatus.PENDING,
        expires_at=expires_at,
    )
    order.payment_attempts.append(attempt)
    session.add(attempt)
    await session.flush()
    return attempt


async def create_topup_attempt(
    session: AsyncSession, *, user_id, amount_vnd: int, partner_id=None
) -> PaymentAttempt:
    if not MIN_TOPUP_VND <= amount_vnd <= MAX_TOPUP_VND:
        raise ValueError("Số tiền nạp phải từ 10.000đ đến 100.000.000đ")
    configuration = await get_payment_configuration(session)
    expiry_minutes = (
        configuration.payment_expiry_minutes if configuration else PAYMENT_WINDOW_MINUTES
    )
    prefix = configuration.payment_code_prefix if configuration else "TT"
    attempt = PaymentAttempt(
        partner_id=partner_id,
        kind=PaymentKind.WALLET_TOPUP,
        user_id=user_id,
        payment_code=new_payment_code(prefix),
        expected_vnd=amount_vnd,
        status=PaymentStatus.PENDING,
        expires_at=utc_now() + timedelta(minutes=expiry_minutes),
    )
    session.add(attempt)
    await session.flush()
    return attempt


def _payment_code_from_description(
    description: str, attempts: list[PaymentAttempt]
) -> PaymentAttempt | None:
    text = description.upper()
    normalized = re.sub(r"\s+", " ", text)
    exact = next((item for item in attempts if item.payment_code.upper() in normalized), None)
    if exact is not None:
        return exact
    # Có ngân hàng chèn khoảng trắng, xuống dòng hay dấu vào giữa mã: bỏ hết rồi so lại đủ cả mã.
    # Dính mã của nhiều lượt thì không đoán, để giao dịch chưa khớp cho người xem.
    compact = re.sub(r"[\W_]+", "", text)
    found = [item for item in attempts if item.payment_code.upper() in compact]
    return found[0] if len(found) == 1 else None


async def _closed_attempt(
    session: AsyncSession, description: str, payment_account_id: uuid.UUID | None
) -> PaymentAttempt | None:
    """Lượt thanh toán không còn nhận tiền mà khách vẫn chuyển vào đúng mã của nó."""
    compact = re.sub(r"[\W_]+", "", description.upper())
    query = (
        select(PaymentAttempt)
        .where(literal(compact).contains(func.upper(PaymentAttempt.payment_code)))
        .options(selectinload(PaymentAttempt.order).selectinload(Order.items))
    )
    if payment_account_id is not None:
        query = query.where(PaymentAttempt.payment_account_id == payment_account_id)
    found = list(await session.scalars(query.limit(2)))
    # dính mã của nhiều khách thì không đoán, để giao dịch chưa khớp cho người xem
    return found[0] if len(found) == 1 else None


async def _credit_topup(
    session: AsyncSession,
    attempt: PaymentAttempt,
    amount_vnd: int,
    transaction_id: str,
    *,
    prefix: str = "sieuthicode",
    via: str = "webhook",
) -> None:
    wallet = await session.scalar(
        select(Wallet)
        .where(
            Wallet.user_id == attempt.user_id,
            Wallet.partner_id == attempt.partner_id
            if attempt.partner_id is not None
            else Wallet.partner_id.is_(None),
        )
        .with_for_update()
    )
    if wallet is None:
        wallet = Wallet(
            user_id=attempt.user_id,
            partner_id=attempt.partner_id,
            balance_vnd=0,
            version=0,
        )
        session.add(wallet)
        await session.flush()
    wallet.balance_vnd += amount_vnd
    wallet.version += 1
    session.add(
        WalletLedger(
            wallet=wallet,
            entry_type=LedgerEntryType.TOPUP,
            amount_vnd=amount_vnd,
            balance_after_vnd=wallet.balance_vnd,
            idempotency_key=f"{prefix}:{transaction_id}",
            reason=f"Nạp tiền qua {via} · {attempt.payment_code}",
            payment_attempt_id=attempt.id,
        )
    )
    await notify_topup(session, attempt, amount_vnd, via=via, balance_vnd=wallet.balance_vnd)


async def _credit_out_of_stock(
    session: AsyncSession,
    attempt: PaymentAttempt,
    amount_vnd: int,
    transaction_id: str,
) -> None:
    wallet = await session.scalar(
        select(Wallet)
        .where(
            Wallet.user_id == attempt.user_id,
            Wallet.partner_id == attempt.partner_id
            if attempt.partner_id is not None
            else Wallet.partner_id.is_(None),
        )
        .with_for_update()
    )
    if wallet is None:
        wallet = Wallet(
            user_id=attempt.user_id,
            partner_id=attempt.partner_id,
            balance_vnd=0,
            version=0,
        )
        session.add(wallet)
        await session.flush()
    wallet.balance_vnd += amount_vnd
    wallet.version += 1
    session.add(
        WalletLedger(
            wallet=wallet,
            entry_type=LedgerEntryType.REFUND,
            amount_vnd=amount_vnd,
            balance_after_vnd=wallet.balance_vnd,
            idempotency_key=f"out-of-stock:{transaction_id}",
            reason=f"Hoàn vào số dư vì hết hàng · {attempt.payment_code}",
            payment_attempt_id=attempt.id,
            order_id=attempt.order_id,
        )
    )


async def adjust_wallet(
    session: AsyncSession,
    *,
    user_id,
    amount_vnd: int,
    reason: str,
    idempotency_key: str,
    partner_id=None,
) -> Wallet:
    mine = (
        Wallet.user_id == user_id,
        Wallet.partner_id == partner_id if partner_id is not None else Wallet.partner_id.is_(None),
    )
    # SQLite không khoá dòng khi đọc: ghi trước để giữ khoá, lượt hoàn tiền cùng lúc không bị đè
    await session.execute(
        update(Wallet).where(*mine).values(version=Wallet.version)
        .execution_options(synchronize_session=False)
    )
    wallet = await session.scalar(
        select(Wallet).where(*mine).with_for_update().execution_options(populate_existing=True)
    )
    if wallet is None:
        wallet = Wallet(user_id=user_id, partner_id=partner_id, balance_vnd=0, version=0)
        session.add(wallet)
        await session.flush()
    new_balance = wallet.balance_vnd + amount_vnd
    if amount_vnd == 0:
        raise ValueError("Số tiền điều chỉnh phải khác 0")
    if new_balance < 0:
        raise ValueError("Không thể trừ vượt quá số dư hiện tại")
    wallet.balance_vnd = new_balance
    wallet.version += 1
    session.add(
        WalletLedger(
            wallet=wallet,
            entry_type=LedgerEntryType.ADJUSTMENT,
            amount_vnd=amount_vnd,
            balance_after_vnd=new_balance,
            idempotency_key=idempotency_key,
            reason=reason.strip(),
        )
    )
    await session.flush()
    return wallet


async def hold_pending_order(session: AsyncSession, order: Order) -> bool:
    """Giữ khoá ghi và kiểm lại đơn còn chờ thanh toán: SQLite không khoá dòng khi đọc, khách có thể
    đã huỷ hoặc trả bằng cách khác trong lúc bot hỏi số dư nguồn."""
    held = await session.scalar(
        update(Order)
        .where(
            Order.id == order.id,
            Order.status == OrderStatus.PENDING_PAYMENT,
            or_(Order.expires_at.is_(None), Order.expires_at > utc_now()),
        )
        .values(status=OrderStatus.PENDING_PAYMENT)
        .returning(Order.id)
        .execution_options(synchronize_session=False)
    )
    return held is not None


async def price_change_notice(session: AsyncSession, order: Order) -> str | None:
    """Đơn chưa trả tiền mà nguồn lúc đặt không còn bán, chỉ còn nguồn đắt hơn: câu báo giá mới cho
    khách. None = vẫn trả theo giá đã đặt được."""
    from app.services.supplier_orders import new_price, price_withdrawn

    if not order.items:
        return None
    price = await new_price(session, order.items[0])
    if price is None and not await price_withdrawn(session, order.items[0]):
        return None
    user = await session.get(User, order.user_id)
    language = user_language(user.language_code if user else None)
    if price is None or price <= order.items[0].unit_price_vnd:  # nguồn đang dùng chỉ thiếu số lượng
        return t(language, "quantity_changed")
    return t(language, "price_changed").format(price=f"{price:,}đ".replace(",", "."))


async def pay_order_with_wallet(
    session: AsyncSession, *, order_id: uuid.UUID, user_id: uuid.UUID, bot_instance_id: uuid.UUID
) -> Order:
    """Pay one existing order and reserve its stock in the same database transaction."""
    attempts = list(
        await session.scalars(
            select(PaymentAttempt).where(PaymentAttempt.order_id == order_id).with_for_update()
        )
    )
    order = await session.scalar(
        select(Order)
        .where(
            Order.id == order_id,
            Order.user_id == user_id,
            Order.bot_instance_id == bot_instance_id,
        )
        .options(selectinload(Order.items))
        .with_for_update()
    )
    if order is None:
        raise WalletPurchaseError("Không tìm thấy đơn hàng của bạn")
    ledger_key = f"wallet-purchase:{order.id}"
    if order.status != OrderStatus.PENDING_PAYMENT:
        previous = await session.scalar(
            select(WalletLedger.id).where(WalletLedger.idempotency_key == ledger_key)
        )
        if previous is not None:
            return order
        raise WalletPurchaseError("Đơn hàng này không còn chờ thanh toán")
    if order.expires_at is not None and _as_utc(order.expires_at) <= utc_now():
        raise WalletPurchaseError("Đơn hàng đã hết hạn")
    if len(order.items) != 1 or order.total_vnd <= 0:
        raise WalletPurchaseError("Đơn hàng không hợp lệ")
    product = await session.get(Product, order.items[0].product_id)
    if product is not None:  # source wallet known to be short: stop before the wallet is charged
        await ensure_supplier_funds(session, product, order.items[0].quantity)
        if (notice := await price_change_notice(session, order)) is not None:
            raise WalletPurchaseError(notice)
    if not await hold_pending_order(session, order):
        raise WalletPurchaseError("Đơn hàng này không còn chờ thanh toán")

    wallet = await session.scalar(
        select(Wallet).where(
            Wallet.user_id == user_id,
            Wallet.partner_id == order.partner_id
            if order.partner_id is not None
            else Wallet.partner_id.is_(None),
        )
    )
    if wallet is None or wallet.balance_vnd < order.total_vnd:
        raise WalletPurchaseError("Số dư ví không đủ để thanh toán")

    service_work = await session.scalar(
        select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id).with_for_update()
    )
    from app.services.supplier_orders import active_supplier_product, queue_supplier_order

    supplier_mapping = (
        await active_supplier_product(session, order.items[0].product_id)
        if service_work is None
        else None
    )
    if supplier_mapping is not None:
        await queue_supplier_order(session, order, supplier_mapping)
    elif service_work is None:
        reserved = await _reserve_order_stock(session, order)
        if not reserved:
            raise WalletPurchaseError("Sản phẩm vừa hết hàng; ví chưa bị trừ")
        order.items[0].cost_price_vnd_snapshot = (
            sum(item.cost_vnd or 0 for item in reserved) // len(reserved)
        )
        session.add(
            Delivery(
                order_id=order.id,
                inventory_item_id=reserved[0].id,
                status=DeliveryStatus.PENDING,
            )
        )
    else:
        service_work.status = ServiceWorkStatus.READY

    wallet = await session.scalar(
        select(Wallet)
        .where(Wallet.id == wallet.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if wallet is None or wallet.balance_vnd < order.total_vnd:
        raise WalletPurchaseError("Số dư ví không đủ để thanh toán")
    new_balance = await session.scalar(
        update(Wallet)
        .where(Wallet.id == wallet.id, Wallet.balance_vnd >= order.total_vnd)
        .values(
            balance_vnd=Wallet.balance_vnd - order.total_vnd,
            version=Wallet.version + 1,
        )
        .returning(Wallet.balance_vnd)
        .execution_options(synchronize_session="fetch")
    )
    if new_balance is None:
        raise WalletPurchaseError("Số dư ví không đủ để thanh toán")
    session.add(
        WalletLedger(
            wallet_id=wallet.id,
            entry_type=LedgerEntryType.PURCHASE,
            amount_vnd=-order.total_vnd,
            balance_after_vnd=new_balance,
            idempotency_key=ledger_key,
            reason=f"Thanh toán đơn {order.order_code}",
            order_id=order.id,
        )
    )
    now = utc_now()
    order.status = OrderStatus.PAID
    order.paid_at = now
    for attempt in attempts:
        if attempt.status == PaymentStatus.PENDING:
            attempt.status = PaymentStatus.CANCELLED
    await notify_order_paid(session, order, via="Ví")
    await session.flush()
    return order


async def settle_paid_attempt(
    session: AsyncSession,
    attempt: PaymentAttempt,
    amount_vnd: int,
    ledger_transaction_key: str,
    transaction_id: str,
    now: datetime,
    *,
    via: str = "Chuyển khoản",
    ledger_prefix: str = "sieuthicode",
) -> None:
    """Tiền đã khớp đúng lượt: cộng ví (nạp) hoặc chốt đơn. Dùng chung cho VND và USDT."""
    if attempt.kind == PaymentKind.WALLET_TOPUP:
        await _credit_topup(
            session, attempt, amount_vnd, ledger_transaction_key, prefix=ledger_prefix, via=via
        )
    elif attempt.order is not None:
        service_work = await session.scalar(
            select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == attempt.order.id)
        )
        if service_work is not None:
            attempt.order.status = OrderStatus.PAID
            attempt.order.paid_at = now
            service_work.status = ServiceWorkStatus.READY
        else:
            from app.services.supplier_orders import (
                active_supplier_product,
                queue_supplier_order,
            )

            product_id = attempt.order.items[0].product_id
            supplier_mapping = await active_supplier_product(session, product_id)
            if supplier_mapping is not None:
                attempt.order.status = OrderStatus.PAID
                attempt.order.paid_at = now
                await queue_supplier_order(session, attempt.order, supplier_mapping)
            else:
                reserved = await _reserve_order_stock(session, attempt.order)
                if not reserved:
                    attempt.order.status = OrderStatus.PAID_OUT_OF_STOCK
                    attempt.order.paid_at = now
                    await _credit_out_of_stock(
                        session, attempt, amount_vnd, ledger_transaction_key
                    )
                else:
                    attempt.order.status = OrderStatus.PAID
                    attempt.order.paid_at = now
                    attempt.order.items[0].cost_price_vnd_snapshot = (
                        sum(item.cost_vnd or 0 for item in reserved) // len(reserved)
                    )
                    session.add(
                        Delivery(
                            order_id=attempt.order.id,
                            inventory_item_id=reserved[0].id,
                            status=DeliveryStatus.PENDING,
                        )
                    )
        if attempt.order.status == OrderStatus.PAID_OUT_OF_STOCK:
            await add_admin_notification(
                session,
                store_id=attempt.order.store_id,
                bot_instance_id=attempt.order.bot_instance_id,
                category="PAYMENT",
                severity="ERROR",
                title=f"Đã nhận tiền nhưng hết hàng {attempt.order.order_code}",
                message=(
                    f"Đã cộng lại {amount_vnd:,} VND vào số dư khách · {transaction_id}"
                ),
                entity_type="order",
                entity_id=attempt.order.id,
            )
        else:
            await notify_order_paid(
                session, attempt.order, via=via, detail=transaction_id
            )


async def process_provider_transaction(
    session: AsyncSession,
    *,
    transaction_id: str,
    direction: str,
    amount_vnd: int,
    description: str,
    raw_payload: dict,
    payment_account_id: uuid.UUID | None = None,
    allow_unscoped_match: bool = True,
) -> PaymentEvent | None:
    existing = await session.scalar(
        select(PaymentEvent).where(
            PaymentEvent.provider == PaymentProviderCode.SIEUTHICODE.value,
            PaymentEvent.provider_transaction_id == transaction_id,
            (
                PaymentEvent.payment_account_id == payment_account_id
                if payment_account_id is not None
                else PaymentEvent.payment_account_id.is_(None)
            ),
        )
    )
    if existing is not None:
        return None
    if payment_account_id is not None:
        legacy_event = await session.scalar(
            select(PaymentEvent.id).where(
                PaymentEvent.provider == PaymentProviderCode.SIEUTHICODE.value,
                PaymentEvent.provider_transaction_id == transaction_id,
                PaymentEvent.payment_account_id.is_(None),
            )
        )
        if legacy_event is not None:
            return None
    ledger_transaction_key = (
        hashlib.sha256(f"{payment_account_id}:{transaction_id}".encode()).hexdigest()
        if payment_account_id is not None
        else transaction_id
    )

    direction = direction.upper().strip()
    attempts = []
    if payment_account_id is not None or allow_unscoped_match:
        attempt_query = select(PaymentAttempt).where(
            PaymentAttempt.status.in_([PaymentStatus.PENDING, PaymentStatus.EXPIRED])
        )
        if payment_account_id is not None:
            attempt_query = attempt_query.where(
                PaymentAttempt.payment_account_id == payment_account_id
            )
        attempts = list(
            await session.scalars(
                attempt_query.options(selectinload(PaymentAttempt.order).selectinload(Order.items))
            )
        )
    attempt = _payment_code_from_description(description, attempts)
    match_status = PaymentMatchStatus.UNMATCHED
    if direction != "IN":
        attempt = None
        match_status = PaymentMatchStatus.IGNORED
    elif attempt is not None:
        attempt = await session.scalar(
            select(PaymentAttempt)
            .where(PaymentAttempt.id == attempt.id)
            .options(selectinload(PaymentAttempt.order).selectinload(Order.items))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if attempt is not None and attempt.order_id is not None:
            await session.scalar(
                select(Order)
                .where(Order.id == attempt.order_id)
                .options(selectinload(Order.items))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        if attempt is None or attempt.status not in (PaymentStatus.PENDING, PaymentStatus.EXPIRED):
            attempt = None
        elif attempt.order is not None and attempt.order.status not in (
            OrderStatus.PENDING_PAYMENT,
            OrderStatus.EXPIRED,
        ):
            attempt = None
    if direction == "IN" and attempt is not None:
        now = utc_now()
        if _as_utc(attempt.expires_at) < now or attempt.status == PaymentStatus.EXPIRED:
            attempt.status = PaymentStatus.REVIEW
            match_status = PaymentMatchStatus.EXPIRED
        elif amount_vnd != attempt.expected_vnd:
            attempt.status = PaymentStatus.REVIEW
            match_status = PaymentMatchStatus.AMOUNT_MISMATCH
        else:
            attempt.status = PaymentStatus.PAID
            attempt.paid_at = now
            match_status = PaymentMatchStatus.MATCHED
            await settle_paid_attempt(
                session, attempt, amount_vnd, ledger_transaction_key, transaction_id, now
            )
    elif direction == "IN" and (payment_account_id is not None or allow_unscoped_match):
        # Mã của lượt đã đóng: khách huỷ đơn, đã trả bằng cách khác, hoặc chuyển thêm lần nữa.
        attempt = await _closed_attempt(session, description, payment_account_id)
    if direction == "IN" and attempt is not None and match_status != PaymentMatchStatus.MATCHED:
        if attempt.kind == PaymentKind.WALLET_TOPUP:
            await notify_topup(
                session, attempt, amount_vnd, via="Chuyển khoản", balance_vnd=None
            )
        else:
            await notify_unsettled_payment(session, attempt, amount_vnd, transaction_id)

    event = PaymentEvent(
        payment_account_id=payment_account_id,
        provider_transaction_id=transaction_id,
        direction=direction,
        amount_vnd=amount_vnd,
        description=description,
        match_status=match_status,
        payment_attempt=attempt,
        raw_payload_encrypted=encrypt_secret(
            json.dumps(raw_payload, ensure_ascii=False, separators=(",", ":"))
        ),
    )
    session.add(event)
    await session.flush()
    return event
