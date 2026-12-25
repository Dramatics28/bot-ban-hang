"""Buy supplier items (one source order of N) only after the customer payment has committed."""

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import SessionLocal
from app.models.audit import AuditLog
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import AdminNotification
from app.models.payment import Delivery, DeliveryStatus, LedgerEntryType, Wallet, WalletLedger
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierPricingMode,
    SupplierProduct,
)
from app.models.user import User
from app.services.admin_notifications import add_admin_notification
from app.services.bot_config import get_bot_configuration
from app.services.bot_home import language_for
from app.services.catalog import supplier_stock_state
from app.services.notifications import queue_stock_added_notifications
from app.services.run_window import pause, running, windowed
from app.services.supplier_api import CustomApiClient, SupplierAPIError
from app.services.supplier_funds import (
    Shortage,
    alert_supplier_short,
    problem_text,
    short_of_funds,
)
from app.services.supplier_kinds.kind_a import KindAClient
from app.services.supplier_kinds.kind_b import KindBClient
from app.services.supplier_kinds.kind_c import KindCClient
from app.services.supplier_kinds.kind_d import KindDClient
from app.services.supplier_kinds.kind_e import KindEClient
from app.services.supplier_kinds.kind_f import KindFClient
from app.services.supplier_kinds.kind_g import KindGClient
from app.services.supplier_kinds.otp import OtpClient
from app.services.telegram_sender import send_for_bot_user

logger = logging.getLogger(__name__)
STALE_CALL_AFTER = timedelta(minutes=3)
# Nguồn từ chối rõ ràng (chưa mua gì): thử nguồn rẻ kế tiếp. Lỗi khác có thể đã trừ tiền → REVIEW.
DEFINITE_REJECTIONS = {400, 402, 404, 409, 422}
SOURCE_REFRESH_INTERVAL_SECONDS = 120
_source_refresh_locks: dict[object, asyncio.Lock] = {}
_source_refresh_attempts: dict[object, float] = {}


def _recently_checked(checked_at: datetime | None) -> bool:
    if checked_at is None:
        return False
    checked_at = checked_at.replace(tzinfo=UTC) if checked_at.tzinfo is None else checked_at
    return datetime.now(UTC) - checked_at < timedelta(seconds=SOURCE_REFRESH_INTERVAL_SECONDS)


CLIENTS = {
    "CUSTOM": CustomApiClient,
    "KIEU_A": KindAClient,
    "KIEU_B": KindBClient,
    "KIEU_C": KindCClient,
    "KIEU_D": KindDClient,
    "KIEU_E": KindEClient,
    "KIEU_F": KindFClient,
    "KIEU_G": KindGClient,
    "KIEU_OTP": OtpClient,  # chỉ thuê số (otp_rental.py), không bán hàng trong kho
}
# E và G từ chối bán cao hơn giá đã đồng bộ; F dùng làm giá vốn khi đơn trả về không ghi tổng tiền
WITH_EXPECTED_PRICE = ("KIEU_E", "KIEU_F", "KIEU_G")


def supplier_client(provider_code: str, api_key: str, base_url: str | None = None):
    """base_url: địa chỉ riêng của nguồn (SupplierConnection.base_url); nguồn API tùy chỉnh
    bắt buộc phải có. Thêm kiểu API khác: viết client cùng các hàm rồi khai báo ở đây."""
    client = CLIENTS.get(provider_code)
    if client is not None:
        return client(api_key, base_url=base_url)
    raise SupplierAPIError("Nhà cung cấp chưa được hỗ trợ")


def retail_price_for_supplier(cost_vnd: int, mode: SupplierPricingMode, markup: int) -> int | None:
    if mode == SupplierPricingMode.MANUAL:
        return None
    return cost_vnd + markup


async def apply_supplier_snapshot(session, connection, products, balance: int) -> tuple[int, int]:
    """Track newly listed supplier products and refresh linked prices and stock."""
    now = datetime.now(UTC)
    previously_checked = connection.balance_checked_at is not None
    seen_ids = {str(item) for item in (connection.seen_external_product_ids or [])}
    # Existing installations already have a catalog snapshot but no discovery history.
    seen_ids.update(str(item["id"]) for item in (connection.catalog_snapshot or []) if "id" in item)
    new_products = []
    for item in products:
        remote_id = str(item.product_id)
        if remote_id not in seen_ids:
            new_products.append(item)
            seen_ids.add(remote_id)
    connection.seen_external_product_ids = sorted(seen_ids)
    connection.balance_vnd = balance
    connection.balance_checked_at = now
    connection.catalog_snapshot = [
        {"id": item.product_id, "name": item.name, "price": item.price_vnd, "stock": item.stock}
        | ({"description": item.description} if item.description else {})
        for item in products
    ]
    # Out-of-stock new listings are noise; they count as seen either way.
    in_stock = [item for item in new_products if item.stock > 0]
    if previously_checked and in_stock:
        lines = [
            f"• {item.name} (mã {item.product_id}) · Giá nhập {item.price_vnd:,}đ · Tồn {item.stock}"
            for item in in_stock
        ]
        await add_admin_notification(
            session,
            store_id=connection.store_id,
            category="STOCK",
            title=f"{connection.display_name}: thêm {len(in_stock)} sản phẩm nguồn mới",
            message="Sản phẩm mới trên nguồn hàng API:\n" + "\n".join(lines),
            entity_type="supplier_connection",
            entity_id=connection.id,
        )
    by_id = {str(item.product_id): item for item in products}
    mappings = list(
        await session.scalars(
            select(SupplierProduct)
            .where(SupplierProduct.supplier_id == connection.id)
            .with_for_update()
        )
    )
    price_changes = 0
    announcements = 0
    for mapping in mappings:
        remote = by_id.get(str(mapping.external_product_id))
        old_source_stock = mapping.supplier_stock
        mapping.supplier_stock = remote.stock if remote else 0
        mapping.checked_at = now
        if remote is None:
            continue
        mapping.external_name = remote.name
        mapping.supplier_price_vnd = remote.price_vnd
        product = await session.get(Product, mapping.product_id) if mapping.product_id else None
        if product is None:
            continue
        remote_description = getattr(remote, "description", "")
        if remote_description and not (product.description or "").strip():
            product.description = remote_description  # mô tả trống: tự lấy mô tả nguồn gửi kèm
        if await reprice_from_sources(session, product, mapping):
            price_changes += 1
        if (
            connection.is_enabled
            and mapping.is_enabled
            and mapping.notify_on_restock
            and product.status == ProductStatus.ACTIVE
            and product.is_available
            and remote.stock > old_source_stock
            # nhiều nguồn: chỉ nguồn bot đang dùng mới báo hàng về
            and getattr(await active_supplier_product(session, product.id), "id", None)
            == mapping.id
        ):
            await session.flush()
            count = await queue_stock_added_notifications(
                session,
                product=product,
                added_count=remote.stock - old_source_stock,
                created_by=f"supplier:{mapping.id}",
            )
            if count:
                mapping.last_restock_notified_at = now
                announcements += count
    return price_changes, announcements


async def refresh_category_suppliers(session, category_id, partner_id=None) -> None:
    """Refresh mapped sources if the background snapshot is older than two minutes."""
    connection_ids = list(await session.scalars(
        select(SupplierConnection.id)
        .join(SupplierProduct, SupplierProduct.supplier_id == SupplierConnection.id)
        .join(Product, Product.id == SupplierProduct.product_id)
        .join(Category, Category.id == Product.category_id)
        .where(
            Product.category_id == category_id,
            Category.is_active.is_(True),
            Product.partner_id == partner_id
            if partner_id is not None else Product.partner_id.is_(None),
            SupplierConnection.api_key_encrypted.is_not(None),
        )
        .distinct()
    ))
    for connection_id in connection_ids:
        connection = await session.get(SupplierConnection, connection_id)
        if connection is None:
            continue
        lock = _source_refresh_locks.setdefault(connection.id, asyncio.Lock())
        async with lock:
            await session.refresh(connection)
            now = time.monotonic()
            last_attempt = _source_refresh_attempts.get(connection.id)
            if last_attempt is not None and now - last_attempt < SOURCE_REFRESH_INTERVAL_SECONDS:
                continue
            if _recently_checked(connection.balance_checked_at):
                continue
            _source_refresh_attempts[connection.id] = now
            try:
                async with supplier_client(
                    connection.provider_code,
                    decrypt_secret(connection.api_key_encrypted),
                    connection.base_url,
                ) as client:
                    balance = await client.balance()
                    products = await client.products()
                await apply_supplier_snapshot(session, connection, products, balance)
                await session.commit()
            except Exception:
                await session.rollback()
                logger.exception("Không cập nhật được tồn nguồn khi mở danh mục %s", category_id)


async def last_source(session, product_id, exclude_job_id=None) -> SupplierOrder | None:
    """Đơn nguồn mua thành công gần nhất của sản phẩm: bằng giá thì giữ nguồn này, khác thì báo."""
    query = (
        select(SupplierOrder)
        .join(OrderItem, OrderItem.order_id == SupplierOrder.order_id)
        .where(
            OrderItem.product_id == product_id,
            SupplierOrder.status == SupplierOrderStatus.COMPLETED,
        )
        .order_by(SupplierOrder.completed_at.desc())
        .limit(1)
    )
    if exclude_job_id is not None:
        query = query.where(SupplierOrder.id != exclude_job_id)
    return await session.scalar(query)


def skip_reason(mapping: SupplierProduct, connection, quantity: int = 1) -> str | None:
    """Vì sao bot không mua ở nguồn này lúc này; None = dùng được."""
    state = supplier_stock_state(mapping, connection)
    if state.purchasable >= quantity:
        if short_of_funds(connection, mapping.supplier_price_vnd, quantity):
            return "thiếu tiền"
        return None
    if state.purchasable:
        return "không đủ hàng"
    return "hết hàng" if state.reason == "Nguồn đã hết hàng" else state.reason.lower()


async def supplier_choices(session, product_id, quantity: int = 1) -> list[tuple]:
    """Các nguồn đang bật của một sản phẩm tự giao, theo thứ tự bot sẽ dùng: nguồn dùng được trước,
    theo thứ tự ưu tiên admin xếp (đắt hơn vẫn dùng khi nguồn trên hết hàng), rồi nguồn còn lại."""
    rows = [
        tuple(row)
        for row in await session.execute(
            select(SupplierProduct, SupplierConnection)
            .join(SupplierConnection, SupplierConnection.id == SupplierProduct.supplier_id)
            .join(Product, Product.id == SupplierProduct.product_id)
            .where(
                SupplierProduct.product_id == product_id,
                Product.product_type == ProductType.AUTO_STOCK,  # manual products only follow price
                SupplierProduct.is_enabled.is_(True),
                SupplierConnection.is_enabled.is_(True),
                SupplierConnection.api_key_encrypted.is_not(None),
            )
        )
    ]
    if len(rows) < 2:
        return rows
    last = await last_source(session, product_id)
    keep = last.supplier_product_id if last else None  # cùng hạng, bằng giá: giữ món mua lần trước
    return sorted(
        rows,
        key=lambda row: (
            skip_reason(row[0], row[1], quantity) is not None,
            row[0].priority,
            row[0].supplier_price_vnd,
            row[0].id != keep,
            str(row[0].id),
        ),
    )


def offer_stock(choices: list[tuple]) -> int:
    """Tồn hiện cho khách: tồn lớn nhất của MỘT nguồn (mỗi đơn chỉ mua ở một nguồn). Nguồn thiếu
    tiền chỉ tính khi không nguồn nào khác có hàng (khách đặt khi đó được báo bot gặp sự cố)."""
    stocks = [(supplier_stock_state(m, c).purchasable, m, c) for m, c in choices]
    funded = [n for n, m, c in stocks if n and not short_of_funds(c, m.supplier_price_vnd)]
    return max(funded or [n for n, _, _ in stocks], default=0)


def lead_by_product(mappings, connections: dict) -> dict:
    """Nguồn đứng đầu của mỗi sản phẩm cho các trang danh sách: cùng thứ tự supplier_choices;
    nguồn tắt chỉ đứng đầu khi không có nguồn bật."""

    def rank(m):
        c = connections.get(m.supplier_id)
        on = bool(m.is_enabled and c and c.is_enabled and c.api_key_encrypted)
        return (not on, skip_reason(m, c) is not None, m.priority, m.supplier_price_vnd, str(m.id))

    lead = {}
    for mapping in sorted(mappings, key=rank):
        lead.setdefault(mapping.product_id, mapping)
    return lead


async def active_supplier_product(session, product_id, quantity: int = 1):
    """Nguồn bot sẽ mua cho sản phẩm này (None = không lấy hàng từ nguồn API)."""
    choices = await supplier_choices(session, product_id, quantity)
    return choices[0][0] if choices else None


async def reprice_from_sources(session, product: Product, mapping: SupplierProduct) -> bool:
    """Giá nhập (và giá bán nếu tự tính = giá nhập + tiền lãi) theo nguồn bot sẽ mua: nguồn trên
    hết hàng thì giá bán nhảy theo nguồn kế tiếp, lãi giữ nguyên. Không nguồn nào bật (vd tắt tự
    mua): theo nguồn ưu tiên nhất còn hàng, để giá nhập luôn khớp giá nguồn mới nhất."""
    lead = await active_supplier_product(session, product.id)
    if lead is None:
        links = list(await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id)
        ))
        lead = min(
            links,
            key=lambda m: (m.supplier_stock < 1, m.priority, m.supplier_price_vnd, str(m.id)),
            default=mapping,
        )
    product.cost_price_vnd = lead.supplier_price_vnd
    new_price = retail_price_for_supplier(
        lead.supplier_price_vnd, lead.pricing_mode, lead.markup_value
    )
    if new_price is not None and new_price != product.price_vnd:
        old_price = product.price_vnd
        product.price_vnd = new_price
        session.add(
            AuditLog(
                actor="system:supplier_sync",
                action="SUPPLIER_PRICE_AUTO_UPDATED",
                entity_type="product",
                entity_id=product.id,
                details={"old_price_vnd": old_price, "new_price_vnd": new_price},
            )
        )
        return True
    return False


async def queue_supplier_order(session, order: Order, mapping: SupplierProduct) -> None:
    session.add(
        SupplierOrder(
            supplier_id=mapping.supplier_id,
            supplier_product_id=mapping.id,
            order_id=order.id,
            shop_order_id=order.order_code,
            status=SupplierOrderStatus.PENDING,
        )
    )
    await session.flush()


async def _mark_review(job_id, reason: str, supplier_code: str | None = None) -> None:
    async with SessionLocal() as session:
        job = await session.scalar(
            select(SupplierOrder).where(SupplierOrder.id == job_id).with_for_update()
        )
        if job is None or job.status != SupplierOrderStatus.CALLING:
            return
        job.status = SupplierOrderStatus.REVIEW
        job.last_error = reason[:500]
        if supplier_code:
            job.supplier_order_code = supplier_code
        order = await session.get(Order, job.order_id)
        await add_admin_notification(
            session,
            store_id=order.store_id,
            bot_instance_id=order.bot_instance_id,
            category="ORDER",
            severity="ERROR",
            title=f"Cần kiểm tra đơn nguồn {order.order_code}",
            message=(
                "Không rõ nhà cung cấp đã trừ ví hay giao tài khoản. "
                "Kiểm tra lịch sử API trước khi xử lý."
            ),
            entity_type="order",
            entity_id=order.id,
        )
        await session.commit()


def rejection_cause(status_code: int | None) -> str:
    """Why a definite rejection happened, only as far as the HTTP status proves it.

    402 = wallet too short; 409 = just sold out. Sources use 400 for several reasons, so it (and
    404/422) stays "unclear" rather than guessed.
    """
    return {402: "funds", 409: "stock"}.get(status_code, "unclear")


async def _credit_wallet(session, order: Order, amount: int, key: str, reason: str) -> None:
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
    wallet.balance_vnd += amount
    wallet.version += 1
    session.add(
        WalletLedger(
            wallet_id=wallet.id,
            entry_type=LedgerEntryType.REFUND,
            amount_vnd=amount,
            balance_after_vnd=wallet.balance_vnd,
            idempotency_key=key,
            reason=reason,
            order_id=order.id,
        )
    )


async def _refund_definite_failure(job_id, reason: str, cause: str = "unclear") -> None:
    """An explicit supplier rejection means no external purchase was made.

    The customer is refunded to the bot wallet either way. Only a real sell-out ("stock") is
    reported as out of stock; "funds" and "unclear" tell the customer the bot has a problem, and
    "funds" also alerts the admin to top up the source.
    """
    async with SessionLocal() as session:
        job = await session.scalar(
            select(SupplierOrder).where(SupplierOrder.id == job_id).with_for_update()
        )
        if job is None or job.status != SupplierOrderStatus.CALLING:
            return
        order = await session.scalar(
            select(Order).where(Order.id == job.order_id).with_for_update()
        )
        if order is None or order.status != OrderStatus.PAID:
            return
        await _credit_wallet(
            session, order, order.total_vnd, f"supplier-unavailable:{order.id}",
            f"Hết hàng, hoàn tiền · {order.order_code}",  # khách/đại lý thấy dòng này
        )
        order.status = OrderStatus.PAID_OUT_OF_STOCK
        job.status = SupplierOrderStatus.OUT_OF_STOCK
        job.last_error = reason[:500]
        await add_admin_notification(
            session,
            store_id=order.store_id,
            bot_instance_id=order.bot_instance_id,
            category="PAYMENT",
            severity="ERROR",
            title=f"Đã hoàn vào ví {order.order_code}",
            message=(
                f"Nhà cung cấp từ chối giao hàng ({reason[:200]}); "
                f"đã cộng {order.total_vnd:,}đ vào ví khách. "
                + (
                    "Ví nguồn không đủ tiền: hãy nạp thêm ở nhà cung cấp."
                    if cause == "funds"
                    else "Nếu do ví nguồn hết tiền, hãy nạp thêm ở nhà cung cấp."
                )
            ),
            entity_type="order",
            entity_id=order.id,
        )
        if cause == "funds":
            supplier = await session.get(SupplierConnection, job.supplier_id)
            mapping = await session.get(SupplierProduct, job.supplier_product_id)
            product_name = await session.scalar(
                select(OrderItem.product_name_snapshot)
                .where(OrderItem.order_id == order.id)
                .limit(1)
            )
            try:  # never let the alert undo the refund
                async with session.begin_nested():
                    await alert_supplier_short(
                        session,
                        Shortage(
                            supplier_id=job.supplier_id,
                            supplier_name=supplier.display_name if supplier else "Nhà cung cấp",
                            store_id=order.store_id,
                            product_name=product_name or order.order_code,
                            balance_vnd=None,  # saved balance may be stale
                            need_vnd=mapping.supplier_price_vnd if mapping else None,
                        ),
                        paid=True,
                    )
            except Exception:
                logger.exception("Không tạo được cảnh báo nguồn thiếu số dư")
        user = await session.get(User, order.user_id)
        configuration = await get_bot_configuration(session, order.bot_instance_id)
        language = await language_for(session, order.bot_instance_id, user)
        await session.commit()
        amount = f"{order.total_vnd:,}đ".replace(",", ".")
        if cause == "stock":
            text = (
                f"Đơn <b>{order.order_code}</b>: sản phẩm vừa hết hàng. "
                f"Đã cộng lại <b>{amount}</b> vào số dư bot của bạn."
            )
        else:
            text = problem_text(
                language,
                configuration.support_username if configuration else None,
                order_code=order.order_code,
                amount_vnd=order.total_vnd,
            )
        try:
            await send_for_bot_user(
                bot_instance_id=order.bot_instance_id,
                user_id=order.user_id,
                fallback_chat_id=user.telegram_chat_id if user else None,
                text=text,
            )
        except Exception:
            logger.warning("Không gửi được thông báo hoàn tiền cho đơn %s", order.order_code)


async def process_supplier_orders() -> int:
    cutoff = datetime.now(UTC) - STALE_CALL_AFTER
    async with SessionLocal() as session:
        stale = list(
            await session.scalars(
                select(SupplierOrder.id)
                .where(
                    SupplierOrder.status == SupplierOrderStatus.CALLING,
                    SupplierOrder.call_started_at <= cutoff,
                )
                .limit(20)
            )
        )
        for job_id in stale:
            await session.execute(
                update(SupplierOrder)
                .where(
                    SupplierOrder.id == job_id,
                    SupplierOrder.status == SupplierOrderStatus.CALLING,
                )
                .values(
                    status=SupplierOrderStatus.REVIEW,
                    last_error="Gọi API bị gián đoạn; kiểm tra đơn tại nhà cung cấp",
                )
            )
        pending = list(
            await session.scalars(
                select(SupplierOrder.id)
                .where(SupplierOrder.status == SupplierOrderStatus.PENDING)
                .order_by(SupplierOrder.created_at)
                .limit(10)
            )
        )
        await session.commit()
    processed = 0
    for job_id in pending:
        call = await _claim(job_id)
        if call is None:
            continue
        tried: dict = {}  # nguồn đã từ chối rõ ràng → lý do, để thử nguồn kế và báo đổi nguồn
        while call is not None:
            try:
                remote_order = await _buy(call)
            except SupplierAPIError as exc:
                if exc.status_code not in DEFINITE_REJECTIONS:
                    await _mark_review(job_id, str(exc), exc.order_code)
                    break
                tried[call.mapping_id] = _rejected(exc)
                call = await _switch(job_id, call, tried, exc)
                if call is None:
                    await _refund_definite_failure(
                        job_id, str(exc), rejection_cause(exc.status_code)
                    )
                continue
            except Exception:
                await _mark_review(job_id, "Phản hồi API không xác định")
                break
            await _finish(job_id, remote_order, call.quantity)
            await _report_switch(job_id, tried)
            break
        processed += 1
    return processed


@dataclass(frozen=True)
class _Call:
    mapping_id: object
    supplier_name: str
    provider_code: str
    key: str
    base_url: str | None
    external_id: object
    shop_order_id: str
    quantity: int
    expected_price: int  # giá nguồn lúc đồng bộ gần nhất


def _call_for(job, supplier, mapping, quantity: int) -> _Call:
    return _Call(
        mapping_id=mapping.id,
        supplier_name=supplier.display_name,
        provider_code=supplier.provider_code,
        key=decrypt_secret(supplier.api_key_encrypted),
        base_url=supplier.base_url,
        external_id=str(mapping.external_product_id),
        shop_order_id=job.shop_order_id,
        quantity=quantity,
        expected_price=mapping.supplier_price_vnd,
    )


async def _order_line(session, order_id) -> tuple:
    row = (
        await session.execute(
            select(OrderItem.product_id, OrderItem.quantity)
            .where(OrderItem.order_id == order_id)
            .limit(1)
        )
    ).first()
    return (row[0], row[1] or 1) if row else (None, 1)


async def _claim(job_id) -> _Call | None:
    """PENDING → CALLING, chọn nguồn ưu tiên nhất dùng được lúc này (giá/tồn/ví có thể đã đổi từ lúc
    khách trả tiền). Không còn nguồn nào bật thì dùng nguồn đã ghi lúc trả tiền, kiểm như trước."""
    async with SessionLocal() as session:
        claimed = await session.scalar(
            update(SupplierOrder)
            .where(
                SupplierOrder.id == job_id,
                SupplierOrder.status == SupplierOrderStatus.PENDING,
            )
            .values(status=SupplierOrderStatus.CALLING, call_started_at=datetime.now(UTC))
            .returning(SupplierOrder.id)
        )
        if claimed is None:
            await session.rollback()
            return None
        job = await session.get(SupplierOrder, job_id)
        order = await session.get(Order, job.order_id)
        if order is None or order.status != OrderStatus.PAID:
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Đơn nội bộ không còn ở trạng thái đã thanh toán"
            await session.commit()
            return None
        product_id, quantity = await _order_line(session, order.id)
        choices = await supplier_choices(session, product_id, quantity) if product_id else []
        if choices:
            job.supplier_id, job.supplier_product_id = choices[0][1].id, choices[0][0].id
        supplier = await session.get(SupplierConnection, job.supplier_id)
        mapping = await session.get(SupplierProduct, job.supplier_product_id)
        if supplier is None or not supplier.is_enabled or not supplier.api_key_encrypted:
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Kết nối nhà cung cấp đã tắt hoặc thiếu khóa"
            await session.commit()
            return None
        if mapping is None:
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Liên kết sản phẩm nguồn không còn tồn tại"
            await session.commit()
            return None
        call = _call_for(job, supplier, mapping, quantity)
        await session.commit()
        return call


async def _buy(call: _Call):
    async with supplier_client(call.provider_code, call.key, call.base_url) as client:
        extra = (
            {"expected_price": call.expected_price}
            if call.provider_code in WITH_EXPECTED_PRICE
            else {}
        )
        # One source order for all N, same key on every retry: never bought twice.
        return await client.create_order(
            call.external_id, call.shop_order_id, quantity=call.quantity, **extra
        )


def _rejected(exc: SupplierAPIError) -> str:
    cause = rejection_cause(exc.status_code)
    text = {"funds": "thiếu tiền", "stock": "hết hàng"}.get(cause, "từ chối")
    return f"{text} ({exc.status_code})"


async def _switch(job_id, failed: _Call, tried: dict, exc: SupplierAPIError) -> _Call | None:
    """Nguồn vừa từ chối rõ ràng (chưa mua gì): chuyển đơn sang nguồn kế tiếp còn dùng được,
    ngay trên dòng đơn nguồn này (mỗi đơn một dòng). None = hết nguồn để thử."""
    async with SessionLocal() as session:
        job = await session.scalar(
            select(SupplierOrder)
            .where(SupplierOrder.id == job_id, SupplierOrder.status == SupplierOrderStatus.CALLING)
            .with_for_update()
        )
        if job is None:
            return None
        product_id, quantity = await _order_line(session, job.order_id)
        if exc.status_code == 409:  # nguồn vừa báo hết: đơn sau khỏi thử lại trước lần đồng bộ tới
            failed_mapping = await session.get(SupplierProduct, failed.mapping_id)
            if failed_mapping is not None:
                failed_mapping.supplier_stock = 0
                product = await session.get(Product, product_id) if product_id else None
                if product is not None:  # giá bán nhảy theo nguồn kế tiếp ngay, khỏi chờ đồng bộ
                    await reprice_from_sources(session, product, failed_mapping)
        nxt = next(
            (
                (m, c)
                for m, c in await supplier_choices(session, product_id, quantity)
                if m.id not in tried and skip_reason(m, c, quantity) is None
            ),
            None,
        ) if product_id else None
        if nxt is None:
            await session.commit()
            return None
        mapping, supplier = nxt
        session.add(
            AuditLog(
                actor="system:supplier_worker",
                action="SUPPLIER_SOURCE_SWITCHED",
                entity_type="order",
                entity_id=job.order_id,
                details={
                    "from": failed.supplier_name,
                    "to": supplier.display_name,
                    "reason": tried[failed.mapping_id],
                    "error": str(exc)[:200],
                },
            )
        )
        job.supplier_id, job.supplier_product_id = supplier.id, mapping.id
        job.call_started_at = datetime.now(UTC)
        call = _call_for(job, supplier, mapping, quantity)
        await session.commit()
        return call


def _money(value: int) -> str:
    return f"{value:,}đ".replace(",", ".")


def _margin_note(order, item, job) -> str:
    """Tiền chênh: khách trả theo giá lúc đặt; nguồn đổi giữa chừng thì shop chịu phần chênh, lãi
    đơn tính theo giá nhập thật (doanh thu/lãi trong báo cáo khớp số tiền đã chi)."""
    if not job.actual_cost_vnd:
        return ""
    profit = item.unit_price_vnd * item.quantity - job.actual_cost_vnd
    return f" Lãi đơn này {'-' if profit < 0 else ''}{_money(abs(profit))}."


async def _report_switch(job_id, tried: dict) -> None:
    """Đơn vừa mua ở nguồn khác lần mua trước của cùng sản phẩm → báo admin một lần mỗi lần đổi."""
    try:
        async with SessionLocal() as session:
            job = await session.get(SupplierOrder, job_id)
            if job is None or job.status != SupplierOrderStatus.COMPLETED:
                return
            order = await session.get(Order, job.order_id)
            item = await session.scalar(
                select(OrderItem).where(OrderItem.order_id == job.order_id).limit(1)
            )
            prev = await last_source(session, item.product_id, exclude_job_id=job.id)
            if prev is None or prev.supplier_product_id == job.supplier_product_id:
                return
            old = await session.get(SupplierConnection, prev.supplier_id)
            new = await session.get(SupplierConnection, job.supplier_id)
            new_mapping = await session.get(SupplierProduct, job.supplier_product_id)
            old_mapping = await session.get(SupplierProduct, prev.supplier_product_id)
            if old_mapping is not None and old_mapping.product_id != item.product_id:
                old_mapping = None  # món cũ đã bỏ liên kết khỏi sản phẩm này
            old_name = old.display_name if old else "nguồn cũ"
            new_name = new.display_name if new else "nguồn mới"
            if prev.supplier_id == job.supplier_id:  # hai món của cùng một nguồn
                old_name = f"{old_name} ({old_mapping.external_name if old_mapping else 'món cũ'})"
                new_name = f"{new_name} ({new_mapping.external_name if new_mapping else 'món mới'})"
            title = f"Đổi nguồn {item.product_name_snapshot}: {old_name} → {new_name}"
            if await session.scalar(  # hai lượt chạy cùng lúc: lần đổi này đã báo rồi
                select(AdminNotification.id)
                .where(
                    AdminNotification.entity_type == "product_source",
                    AdminNotification.entity_id == item.product_id,
                    AdminNotification.title == title[:180],
                    AdminNotification.created_at >= prev.completed_at,
                )
                .limit(1)
            ):
                return
            if old_mapping is not None and old_mapping.id in tried:
                reason = f"{old_name} {tried[old_mapping.id]}"
            elif old_mapping is None or not old_mapping.is_enabled or old is None or not (
                old.is_enabled and old.api_key_encrypted
            ):
                reason = f"{old_name} đã tắt hoặc bỏ liên kết"
            elif why := skip_reason(old_mapping, old, item.quantity):
                reason = f"{old_name} {why}"
            elif new_mapping and new_mapping.priority < old_mapping.priority:
                reason = f"{new_name} xếp ưu tiên trên {old_name}"
            elif (
                new_mapping and new_mapping.priority == old_mapping.priority
                and new_mapping.supplier_price_vnd < old_mapping.supplier_price_vnd
            ):  # cùng hạng ưu tiên: rẻ hơn đứng trước
                reason = (
                    f"{new_name} rẻ hơn ({_money(new_mapping.supplier_price_vnd)} so với "
                    f"{_money(old_mapping.supplier_price_vnd)})"
                )
            else:
                reason = f"{old_name} không dùng được lúc mua"
            await add_admin_notification(
                session,
                store_id=order.store_id,
                category="STOCK",
                severity="WARNING",
                title=title,
                message=(
                    f"Lý do: {reason}. Đơn {order.order_code} đã mua ở {new_name}"
                    + (f", giá nhập {_money(job.actual_cost_vnd)}." if job.actual_cost_vnd else ".")
                    + _margin_note(order, item, job)
                    + " Các đơn sau mua theo thứ tự ưu tiên nguồn; giá bán tự theo nguồn đang dùng."
                ),
                entity_type="product_source",
                entity_id=item.product_id,
                to_telegram=True,
            )
            await session.commit()
    except Exception:  # the order is already delivered: a failed report must not touch it
        logger.exception("Không báo được đổi nguồn cho đơn nguồn %s", job_id)


async def _finish(job_id, remote_order, quantity: int, already_sent: bool = False) -> None:
    """Nguồn đã trả hàng cho một đơn đang CALLING: tạo kho, giao, hoàn phần thiếu (nếu có).
    already_sent: admin đã tự gửi hàng cho khách → chỉ ghi nhận đã giao, bot không gửi lại."""
    got = len(remote_order.accounts)  # parsers already refuse an empty delivery
    if got > quantity:
        await _mark_review(
            job_id,
            f"Nhà cung cấp trả {got} tài khoản cho đơn {quantity} món",
            remote_order.code,
        )
        return
    refund_vnd, chat_id = 0, None
    async with SessionLocal() as session:
        job = await session.scalar(
            select(SupplierOrder)
            .where(
                SupplierOrder.id == job_id, SupplierOrder.status == SupplierOrderStatus.CALLING
            )
            .with_for_update()
        )
        if job is None:
            return
        order = await session.scalar(
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.id == job.order_id, Order.status == OrderStatus.PAID)
            .with_for_update()
        )
        if order is None:
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Đơn nội bộ đã đổi trạng thái sau khi mua nguồn"
            await session.commit()
            return
        item = order.items[0]
        unit_cost = remote_order.total_vnd // got
        stocks = [
            InventoryItem(
                product_id=item.product_id,
                encrypted_payload=encrypt_secret(account),
                status=InventoryStatus.SOLD if already_sent else InventoryStatus.RESERVED,
                cost_vnd=unit_cost,
                sold_order_id=order.id if already_sent else None,
                reserved_order_id=None if already_sent else order.id,
            )
            for account in remote_order.accounts
        ]
        session.add_all(stocks)
        await session.flush()
        item.cost_price_vnd_snapshot = unit_cost
        if got < quantity:
            # Source sold only part: deliver what came, refund the rest at the paid unit price.
            refund_vnd = min(order.total_vnd, (quantity - got) * item.unit_price_vnd)
            item.quantity = got
            order.total_vnd -= refund_vnd  # revenue and profit count only what was delivered
            user = await session.get(User, order.user_id)
            chat_id = user.telegram_chat_id if user else None
            await _credit_wallet(
                session, order, refund_vnd, f"supplier-partial:{order.id}",
                f"Chỉ giao được {got}/{quantity}, hoàn phần thiếu · {order.order_code}",
            )
            await add_admin_notification(
                session,
                store_id=order.store_id,
                bot_instance_id=order.bot_instance_id,
                category="ORDER",
                severity="WARNING",
                title=f"Giao một phần đơn {order.order_code}: {got}/{quantity}",
                message=(
                    f"Nguồn chỉ giao {got}/{quantity} tài khoản; đã hoàn {refund_vnd:,}đ "
                    "vào ví khách. Kiểm tra ở nhà cung cấp xem có bị trừ tiền đủ "
                    f"{quantity} món không."
                ),
                entity_type="order",
                entity_id=order.id,
            )
        supplier = await session.scalar(
            select(SupplierConnection)
            .where(SupplierConnection.id == job.supplier_id)
            .with_for_update()
        )
        mapping = await session.get(SupplierProduct, job.supplier_product_id)
        if supplier is not None and supplier.balance_vnd is not None:
            supplier.balance_vnd = max(0, supplier.balance_vnd - remote_order.total_vnd)
        if mapping is not None:
            mapping.supplier_stock = max(0, mapping.supplier_stock - got)
            product = await session.get(Product, item.product_id) if item.product_id else None
            if mapping.supplier_stock < 1 and product is not None:  # vừa mua hết: giá theo nguồn kế
                await reprice_from_sources(session, product, mapping)
        now = datetime.now(UTC)
        session.add(
            Delivery(
                order_id=order.id,
                inventory_item_id=stocks[0].id,
                status=DeliveryStatus.SENT if already_sent else DeliveryStatus.PENDING,
                sent_at=now if already_sent else None,
            )
        )
        if already_sent:
            order.status = OrderStatus.FULFILLED
            order.delivered_at = now
        job.status = SupplierOrderStatus.COMPLETED
        job.supplier_order_code = remote_order.code
        job.actual_cost_vnd = remote_order.total_vnd
        job.completed_at = now
        await session.commit()
    if refund_vnd:
        amount = f"{refund_vnd:,}đ".replace(",", ".")
        try:
            await send_for_bot_user(
                bot_instance_id=order.bot_instance_id,
                user_id=order.user_id,
                fallback_chat_id=chat_id,
                text=(
                    f"Đơn <b>{order.order_code}</b>: bot chỉ còn giao được "
                    f"<b>{got}/{quantity}</b> tài khoản. Đã cộng lại <b>{amount}</b> vào "
                    f"số dư bot của bạn cho {quantity - got} tài khoản còn thiếu."
                ),
            )
        except Exception:
            logger.warning("Không gửi được tin hoàn một phần đơn %s", order.order_code)


class RecoverError(ValueError):
    pass


LOOKUP_PROVIDERS = ("CUSTOM", "KIEU_A", "KIEU_B", "KIEU_G")  # client có order(mã): tra lại đơn đã mua


async def recover_review_order(
    order_id, remote_code: str, actor: str, already_sent: bool = False
) -> None:
    """Admin: đơn nguồn REVIEW (vd. nguồn trả lời chậm) mà nguồn ĐÃ giao → tra đơn theo mã bên nguồn
    (chỉ GET, không mua) rồi giao cho khách y như bot. Mỗi mã đơn nguồn chỉ dùng cho một đơn."""
    remote_code = (remote_code or "").strip()
    async with SessionLocal() as session:
        job = await session.scalar(
            select(SupplierOrder)
            .where(SupplierOrder.order_id == order_id)
            .order_by(SupplierOrder.created_at.desc())
            .limit(1)
        )
        if job is None or job.status != SupplierOrderStatus.REVIEW:
            raise RecoverError("Đơn này không có đơn nguồn đang chờ kiểm tra")
        if not remote_code:
            raise RecoverError("Hãy dán mã đơn bên nguồn")
        if await session.scalar(
            select(SupplierOrder.id).where(
                SupplierOrder.supplier_order_code == remote_code, SupplierOrder.id != job.id
            )
        ):
            raise RecoverError("Mã đơn nguồn này đã dùng cho đơn khác")
        supplier = await session.get(SupplierConnection, job.supplier_id)
        if supplier is None or not supplier.api_key_encrypted:
            raise RecoverError("Nguồn đã bị xoá hoặc thiếu khoá")
        provider, key, base = (
            supplier.provider_code, decrypt_secret(supplier.api_key_encrypted), supplier.base_url
        )
        quantity = await session.scalar(
            select(OrderItem.quantity).where(OrderItem.order_id == order_id).limit(1)
        ) or 1
        job_id = job.id
    try:
        async with supplier_client(provider, key, base) as client:
            if not hasattr(client, "order"):
                raise RecoverError("Nguồn này chưa hỗ trợ tra đơn theo mã")
            remote = await client.order(remote_code)
    except SupplierAPIError as exc:
        raise RecoverError(f"Không lấy được đơn bên nguồn: {exc}") from exc
    async with SessionLocal() as session:
        claimed = await session.scalar(
            update(SupplierOrder)
            .where(SupplierOrder.id == job_id, SupplierOrder.status == SupplierOrderStatus.REVIEW)
            .values(status=SupplierOrderStatus.CALLING, call_started_at=datetime.now(UTC))
            .returning(SupplierOrder.id)
        )
        if claimed is None:
            await session.rollback()
            raise RecoverError("Đơn nguồn vừa được xử lý ở nơi khác")
        session.add(
            AuditLog(
                actor=actor,
                action="SUPPLIER_REVIEW_RECOVERED",
                entity_type="order",
                entity_id=order_id,
                details={
                    "supplier_order_code": remote_code,
                    "accounts": len(remote.accounts),
                    "already_sent": already_sent,
                },
            )
        )
        await session.commit()
    await _finish(job_id, remote, quantity, already_sent)


MANUAL_NOTE = "Admin tự gửi hàng cho khách, không có mã đơn nguồn"


async def mark_review_sent_manually(order_id, actor: str) -> None:
    """Admin: đơn nguồn REVIEW mà admin đã tự lấy hàng (vd. nhắn admin nguồn) và tự gửi cho khách,
    không có mã đơn bên nguồn → chỉ ghi nhận đơn đã giao. Không gọi nguồn, không gửi gì cho khách,
    không trừ số dư nguồn (không biết nguồn trừ bao nhiêu)."""
    async with SessionLocal() as session:
        job = await session.scalar(
            select(SupplierOrder)
            .where(SupplierOrder.order_id == order_id)
            .order_by(SupplierOrder.created_at.desc())
            .limit(1)
            .with_for_update()
        )
        if job is None or job.status != SupplierOrderStatus.REVIEW:
            raise RecoverError("Đơn này không có đơn nguồn đang chờ kiểm tra")
        order = await session.scalar(
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.id == order_id, Order.status == OrderStatus.PAID)
            .with_for_update()
        )
        if order is None or not order.items:
            raise RecoverError("Đơn không còn ở trạng thái đã thanh toán, chưa giao")
        item = order.items[0]
        cost = item.cost_price_vnd_snapshot or 0
        stocks = [
            InventoryItem(
                product_id=item.product_id,
                encrypted_payload=encrypt_secret(MANUAL_NOTE),
                status=InventoryStatus.SOLD,
                cost_vnd=cost,
                sold_order_id=order.id,
            )
            for _ in range(max(1, item.quantity))
        ]
        session.add_all(stocks)
        await session.flush()
        now = datetime.now(UTC)
        session.add(
            Delivery(
                order_id=order.id,
                inventory_item_id=stocks[0].id,
                status=DeliveryStatus.SENT,
                sent_at=now,
            )
        )
        order.status = OrderStatus.FULFILLED
        order.delivered_at = now
        job.status = SupplierOrderStatus.COMPLETED
        job.completed_at = now
        job.last_error = MANUAL_NOTE
        # trang đơn lấy giá nhập đơn nguồn từ actual_cost_vnd: dùng giá nhập chụp lúc khách đặt đơn
        job.actual_cost_vnd = cost * item.quantity if cost > 0 else None
        session.add(
            AuditLog(
                actor=actor,
                action="SUPPLIER_REVIEW_MANUAL_SENT",
                entity_type="order",
                entity_id=order_id,
                details={"supplier_order_id": str(job.id), "quantity": item.quantity},
            )
        )
        await session.commit()


async def refresh_active_suppliers() -> None:
    async with SessionLocal() as session:
        connections = list(
            await session.scalars(
                select(SupplierConnection).where(SupplierConnection.api_key_encrypted.is_not(None))
            )
        )
    for connection in connections:
        lock = _source_refresh_locks.setdefault(connection.id, asyncio.Lock())
        async with lock:
            async with SessionLocal() as session:
                current = await session.get(SupplierConnection, connection.id)
                if current is None or _recently_checked(current.balance_checked_at):
                    continue
                last_attempt = _source_refresh_attempts.get(connection.id)
                now = time.monotonic()
                if last_attempt is not None and now - last_attempt < SOURCE_REFRESH_INTERVAL_SECONDS:
                    continue
                _source_refresh_attempts[connection.id] = now
                encrypted_key = current.api_key_encrypted
                provider_code = current.provider_code
                base_url = current.base_url
            try:
                async with supplier_client(
                    provider_code, decrypt_secret(encrypted_key), base_url
                ) as client:
                    balance = await client.balance()
                    products = await client.products()
                async with SessionLocal() as session:
                    current = await session.scalar(
                        select(SupplierConnection)
                        .where(SupplierConnection.id == connection.id)
                        .with_for_update()
                    )
                    if current is None:
                        continue
                    await apply_supplier_snapshot(session, current, products, balance)
                    await session.commit()
            except Exception:
                logger.exception("Không cập nhật được tồn nguồn của nhà cung cấp %s", connection.id)


async def run_supplier_worker() -> None:
    last_refresh = datetime.min.replace(tzinfo=UTC)
    if windowed() and datetime.now(UTC).minute % 5:
        # Cron starts a fresh run every minute: refresh the catalog only on every 5th minute.
        last_refresh = datetime.now(UTC)
    while running():
        try:
            if datetime.now(UTC) - last_refresh >= timedelta(minutes=5):
                await refresh_active_suppliers()
                last_refresh = datetime.now(UTC)
            await process_supplier_orders()
        except Exception:
            logger.exception("Xử lý đơn nhà cung cấp thất bại")
        await pause(8)


async def run_supplier_catalog_monitor() -> None:
    """Refresh supplier catalogs without executing supplier purchases."""
    while True:
        try:
            await refresh_active_suppliers()
        except Exception:
            logger.exception("Không cập nhật được sản phẩm mới từ nhà cung cấp")
        await asyncio.sleep(300)
