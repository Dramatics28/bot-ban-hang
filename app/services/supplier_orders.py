"""Buy supplier items (one source order of N) only after the customer payment has committed."""

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import selectinload

from app import ext
from app.bot.i18n import t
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
from app.models.order import Order, OrderItem, OrderSource, OrderStatus
from app.models.organization import Partner, PartnerStatus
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
from app.services.partner_shop import (
    MAIN_SHOP,
    MainShopClient,
    reconcile_main_shop_orders,
    send_partner_alerts,
)
from app.services.run_window import pause, running, windowed
from app.services.shop_client import CUSTOM
from app.services.supplier_api import SupplierAPIError
from app.services.supplier_funds import (
    Shortage,
    SupplierFundsError,
    alert_low_balance,
    alert_paid_short,
    alert_supplier_short,
    ensure_supplier_funds,
    sync_main_shop,
    problem_text,
    refund_reason,
    refunded_message,
    short_of_funds,
)
from app.services.telegram_sender import send_for_bot_user

logger = logging.getLogger(__name__)
STALE_CALL_AFTER = timedelta(minutes=3)
# Nguồn từ chối rõ ràng (chưa mua gì): thử nguồn rẻ kế tiếp. Lỗi khác có thể đã trừ tiền → REVIEW.
DEFINITE_REJECTIONS = {400, 402, 404, 409, 422}
# API riêng của CTV theo giao thức /api/docs: khoá sai, bị cấm, gọi quá nhanh đều chặn trước khi mua
CUSTOM_REJECTIONS = DEFINITE_REJECTIONS | {401, 403, 429}
MAX_JOBS_PER_PARTNER = 2  # đơn chạy cùng lúc của một CTV: API chậm không chiếm hết lượt của CTV khác
SOURCE_REFRESH_INTERVAL_SECONDS = 120
_source_refresh_locks: dict[object, asyncio.Lock] = {}
_source_refresh_attempts: dict[object, float] = {}


def _recently_checked(checked_at: datetime | None) -> bool:
    if checked_at is None:
        return False
    checked_at = checked_at.replace(tzinfo=UTC) if checked_at.tzinfo is None else checked_at
    return datetime.now(UTC) - checked_at < timedelta(seconds=SOURCE_REFRESH_INTERVAL_SECONDS)


def supplier_client(provider_code: str, api_key: str, base_url: str | None = None):
    """base_url: địa chỉ riêng của nguồn (SupplierConnection.base_url); None = địa chỉ viết sẵn.
    Các kiểu nguồn khai báo ở app/ext.py."""
    if provider_code == MAIN_SHOP:  # CTV lấy hàng của shop chính
        return MainShopClient(api_key)
    kind = ext.kind(provider_code)
    if kind is not None:
        return kind.client(api_key, base_url=base_url)
    raise SupplierAPIError("Nhà cung cấp chưa được hỗ trợ")


def retail_price_for_supplier(cost_vnd: int, mode: SupplierPricingMode, markup: int) -> int | None:
    if mode == SupplierPricingMode.MANUAL:
        return None
    return cost_vnd + markup


def dearer(mapping: SupplierProduct, item: OrderItem) -> bool:
    """Lấy hàng ở nguồn này thì giá bán phải cao hơn giá khách đã đặt (nguồn đắt hơn nguồn lúc đặt).
    Admin tự đặt giá bán (MANUAL) hoặc chỉ sửa tiền lãi thì không tính là đắt hơn."""
    price = retail_price_for_supplier(
        mapping.supplier_price_vnd, mapping.pricing_mode, mapping.markup
    )
    return (
        price is not None
        and price > item.unit_price_vnd
        and mapping.supplier_price_vnd > (item.cost_price_vnd_snapshot or 0)
    )


async def save_price(session, product_id, quantity: int = 1) -> None:
    """Gọi sau khi một lượt mua bị từ chối và đã rollback: ghi giá theo nguồn đang dùng, để khách
    mở lại sản phẩm thấy đúng giá mới (số liệu nguồn vừa quá hạn thì chưa ai đổi giá)."""
    try:
        product = await session.get(Product, product_id, populate_existing=True)
        if product is None:
            return
        try:  # số dư nguồn vừa đọc lại cũng mất theo rollback: đọc và ghi lại
            await ensure_supplier_funds(session, product, min(max(quantity, 1), 99))
        except SupplierFundsError:
            pass
        if product.product_type == ProductType.AUTO_STOCK:  # món giao tay chỉ cần ghi lại số dư
            choices = await supplier_choices(session, product_id)
            if choices:
                await reprice_from_sources(session, product, choices[0][0])
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Không ghi được giá mới của sản phẩm %s", product_id)


async def price_withdrawn(session, item: OrderItem) -> bool:
    """Nguồn theo giá cũ vừa báo giá đã đổi (checked_at bị xoá, chờ đồng bộ) và không còn nguồn nào
    khác mua được: đừng thu tiền hay gọi lại nguồn đó."""
    choices = await supplier_choices(session, item.product_id, item.quantity)
    return any(m.checked_at is None for m, _ in choices) and all(
        skip_reason(m, c, item.quantity) is not None for m, c in choices
    )


async def new_price(session, item: OrderItem) -> int | None:
    """Giá mới mỗi món khi chỉ còn mua được ở nguồn đắt hơn giá khách đã đặt; giá bán của sản phẩm
    cũng được cập nhật theo. Bằng giá cũ = nguồn đang bán chỉ không đủ số lượng của đơn.
    None = vẫn mua được theo giá cũ, hoặc không nguồn nào mua được."""
    usable = [
        m for m, c in await supplier_choices(session, item.product_id, item.quantity)
        if skip_reason(m, c, item.quantity) is None
    ]
    if not usable or any(not dearer(m, item) for m in usable):
        return None
    product = await session.get(Product, item.product_id)
    await reprice_from_sources(session, product, usable[0])
    return product.price_vnd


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
    before, connection.balance_vnd = connection.balance_vnd, balance
    connection.balance_checked_at = now
    await alert_low_balance(session, connection, before)
    connection.catalog_snapshot = [
        {"id": item.product_id, "name": item.name, "price": item.price_vnd, "stock": item.stock}
        | ({"description": item.description} if item.description else {})
        for item in products
    ]
    # Out-of-stock new listings are noise; they count as seen either way.
    in_stock = [item for item in new_products if item.stock > 0]
    # nguồn của CTV: không báo vào chuông của chủ shop
    if previously_checked and in_stock and connection.partner_id is None:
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
        if remote is None:  # nguồn gỡ món: hàng tự giao đổi sang giá nguồn kế tiếp luôn
            product = await session.get(Product, mapping.product_id) if mapping.product_id else None
            if product is not None and product.product_type == ProductType.AUTO_STOCK:
                price_changes += await reprice_from_sources(session, product, mapping)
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
            and old_source_stock <= 0 < remote.stock  # chỉ khi hết rồi có lại, không phải mỗi lần tăng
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


async def last_source(session, product_id) -> SupplierOrder | None:
    """Đơn nguồn mua thành công gần nhất của sản phẩm: bằng giá thì giữ nguồn này."""
    return await session.scalar(
        select(SupplierOrder)
        .join(OrderItem, OrderItem.order_id == SupplierOrder.order_id)
        .where(
            OrderItem.product_id == product_id,
            SupplierOrder.status == SupplierOrderStatus.COMPLETED,
        )
        .order_by(SupplierOrder.completed_at.desc())
        .limit(1)
    )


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


def source_rank(mapping: SupplierProduct, connection, quantity: int = 1) -> tuple[bool, bool]:
    """Nhỏ = dùng trước: mua được, rồi còn hàng nhưng thiếu tiền, rồi hết hàng/không dùng được.
    Nguồn thiếu tiền vẫn góp tồn hiện cho khách, nên giá cũng theo nó, không theo nguồn hết."""
    out = supplier_stock_state(mapping, connection).purchasable < quantity
    return skip_reason(mapping, connection, quantity) is not None, out


def source_order(mapping: SupplierProduct, manual: bool) -> tuple:
    """Thứ tự giữa các nguồn cùng hạng: rẻ nhất trước, hoặc theo thứ tự admin xếp tay."""
    price, place = mapping.supplier_price_vnd, mapping.priority
    return (place, price) if manual else (price, place)


async def supplier_choices(session, product_id, quantity: int = 1) -> list[tuple]:
    """Các nguồn đang bật của một sản phẩm tự giao, theo thứ tự bot sẽ dùng: nguồn dùng được trước
    (rẻ nhất, hoặc theo thứ tự xếp tay), rồi nguồn còn hàng nhưng thiếu tiền, rồi nguồn còn lại."""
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
                # hàng của ai chỉ mua bằng nguồn (và ví) của người đó
                SupplierConnection.partner_id.is_not_distinct_from(Product.partner_id),
            )
        )
    ]
    if len(rows) < 2:
        return rows
    manual = bool(
        await session.scalar(select(Product.manual_source_order).where(Product.id == product_id))
    )
    last = await last_source(session, product_id)
    keep = last.supplier_product_id if last else None  # cùng hạng, bằng giá: giữ món mua lần trước
    return sorted(
        rows,
        key=lambda row: (
            source_rank(row[0], row[1], quantity),
            source_order(row[0], manual),
            row[0].id != keep,
            str(row[0].id),
        ),
    )


def offer_stock(choices: list[tuple]) -> int:
    """Tồn hiện cho khách: tồn của nguồn đang dùng, vì giá bán đang theo nguồn đó. Nguồn thiếu tiền
    chỉ đứng đầu khi không nguồn nào mua được (khách vẫn đặt được, xem supplier_funds)."""
    return supplier_stock_state(*choices[0]).purchasable if choices else 0


def buyable_stock(choices: list[tuple]) -> int:
    """Số mua được ngay ở nguồn đang dùng: tồn của nguồn, chặn theo số tiền trong ví nguồn. Cho API
    đại lý: bot của họ thu tiền khách trước rồi mới đặt, nên không báo còn món mình chưa mua nổi."""
    if not choices:
        return 0
    mapping, connection = choices[0]
    stock = supplier_stock_state(mapping, connection).purchasable
    if short_of_funds(connection, mapping.supplier_price_vnd, stock):
        stock = connection.balance_vnd // mapping.supplier_price_vnd
    return stock


def _not_above(pick: SupplierProduct, lead: SupplierProduct) -> bool:
    """Giá bán tự tính theo nguồn pick không cao hơn theo nguồn lead."""
    prices = [
        retail_price_for_supplier(m.supplier_price_vnd, m.pricing_mode, m.markup)
        for m in (pick, lead)
    ]
    return None not in prices and prices[0] <= prices[1]


async def quantity_cap(session, product_id, quantity: int) -> int | None:
    """Số lượng nhiều hơn nguồn đang dùng bán được thì đơn phải mua ở nguồn đắt hơn trong khi khách
    trả theo giá nguồn rẻ: trả về số tối đa mua được ở nguồn đang dùng. None = mua được."""
    if quantity < 2:
        return None
    choices = await supplier_choices(session, product_id)
    if len(choices) < 2:
        return None
    lead = choices[0][0]
    pick, connection = (await supplier_choices(session, product_id, quantity))[0]
    if (
        pick.id == lead.id
        or pick.supplier_price_vnd <= lead.supplier_price_vnd
        or _not_above(pick, lead)
        or skip_reason(pick, connection, quantity) is not None
    ):
        return None
    return buyable_stock(choices)


def lead_by_product(mappings, connections: dict, manual: set) -> dict:
    """Nguồn đứng đầu của mỗi sản phẩm cho các trang danh sách: cùng thứ tự supplier_choices;
    nguồn tắt chỉ đứng đầu khi không có nguồn bật. manual: id các sản phẩm xếp tay."""

    def rank(m):
        c = connections.get(m.supplier_id)
        on = bool(m.is_enabled and c and c.is_enabled and c.api_key_encrypted)
        return (not on, source_rank(m, c), source_order(m, m.product_id in manual), str(m.id))

    lead = {}
    for mapping in sorted(mappings, key=rank):
        lead.setdefault(mapping.product_id, mapping)
    return lead


async def active_supplier_product(session, product_id, quantity: int = 1):
    """Nguồn bot sẽ mua cho sản phẩm này (None = không lấy hàng từ nguồn API)."""
    choices = await supplier_choices(session, product_id, quantity)
    return choices[0][0] if choices else None


async def reprice_from_sources(session, product: Product, mapping: SupplierProduct) -> bool:
    """Giá nhập (và giá bán nếu tự tính = giá nhập + tiền lãi của nguồn) theo nguồn bot sẽ mua:
    nguồn đó hết hàng thì giá nhảy theo nguồn kế tiếp. Không nguồn nào bật (vd tắt tự mua): theo
    nguồn đầu tiên còn hàng, để giá nhập luôn khớp giá nguồn mới nhất.
    Nhiều nguồn mà đều hết hàng: giữ giá gần nhất lúc còn hàng, không nhảy theo nguồn nào."""
    choices = await supplier_choices(session, product.id)
    if choices:
        links = [m for m, _ in choices]
        lead = links[0]
        sold_out = len(choices) > 1 and offer_stock(choices) < 1
    else:
        links = list(await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id)
        ))
        lead = min(
            links,
            key=lambda m: (
                m.supplier_stock < 1, source_order(m, bool(product.manual_source_order)), str(m.id)
            ),
            default=mapping,
        )
        sold_out = len(links) > 1 and lead.supplier_stock < 1
    markup = lead.markup
    if sold_out and product.cost_price_vnd:
        # lãi của nguồn đang giữ giá (nguồn có đúng giá nhập đó), không phải của nguồn đứng đầu
        kept = {m.markup for m in links if m.supplier_price_vnd == product.cost_price_vnd}
        kept = kept or {m.markup for m in links}
        now = product.price_vnd - product.cost_price_vnd
        markup = next(iter(kept)) if len(kept) == 1 else now
    else:
        product.cost_price_vnd = lead.supplier_price_vnd
    new_price = retail_price_for_supplier(product.cost_price_vnd, lead.pricing_mode, markup)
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


async def set_balance(session, connection: SupplierConnection, balance: int) -> None:
    """Ghi số dư mới của nguồn; món nào vừa thành thiếu tiền (hoặc đủ lại) thì đổi nguồn và giá bán
    ngay, khỏi chờ lần đồng bộ sau. Ví nguồn dùng chung nên xét mọi sản phẩm của nguồn đó."""
    mappings = list(
        await session.scalars(
            select(SupplierProduct).where(
                SupplierProduct.supplier_id == connection.id,
                SupplierProduct.product_id.is_not(None),
                SupplierProduct.is_enabled.is_(True),
            )
        )
    )
    was = {m.id: short_of_funds(connection, m.supplier_price_vnd) for m in mappings}
    before, connection.balance_vnd = connection.balance_vnd, balance
    await alert_low_balance(session, connection, before)
    await session.flush()
    for mapping in mappings:
        if short_of_funds(connection, mapping.supplier_price_vnd) == was[mapping.id]:
            continue
        product = await session.get(Product, mapping.product_id)
        if product is not None:
            await reprice_from_sources(session, product, mapping)


async def _recheck_balance(mapping_id) -> None:
    """Nguồn vừa từ chối vì thiếu tiền: số dư đã lưu sai, hỏi lại rồi đổi nguồn cho mọi món."""
    try:
        async with SessionLocal() as session:
            mapping = await session.get(SupplierProduct, mapping_id)
            connection = mapping and await session.get(SupplierConnection, mapping.supplier_id)
            if connection is None:
                return
            async with supplier_client(
                connection.provider_code,
                decrypt_secret(connection.api_key_encrypted),
                connection.base_url,
            ) as client:
                balance = await client.balance()
            connection.balance_checked_at = datetime.now(UTC)
            await set_balance(session, connection, balance)
            await session.commit()
    except Exception:  # chỉ để đổi giá sớm hơn: lỗi thì lần đồng bộ sau tự làm
        logger.warning("Không đọc lại được số dư nguồn của món %s", mapping_id)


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
            title=(
                f"Cần kiểm tra đơn {order.order_code}" if order.partner_id
                else f"Cần kiểm tra đơn nguồn {order.order_code}"
            ),
            message=(
                "Chưa rõ kết quả lấy hàng cho đơn này. Xem mục Đơn hàng để xử lý."
                if order.partner_id
                else "Không rõ nhà cung cấp đã trừ ví hay giao tài khoản. "
                "Kiểm tra lịch sử API trước khi xử lý."
            ),
            entity_type="order",
            entity_id=order.id,
        )
        await session.commit()


def rejection_cause(status_code: int | None) -> str:
    """Why a definite rejection happened, only as far as the HTTP status proves it.

    402 = wallet too short; 409 = just sold out. Some sources use 400 for "no stock", "bad
    product" and "wallet too short" alike, so it (and 404/422) stays "unclear" rather than guessed.
    """
    return {402: "funds", 409: "stock"}.get(status_code, "unclear")


async def _credit_wallet(session, order: Order, amount: int, key: str, reason: str) -> None:
    # Cộng thẳng trong DB: SQLite không khoá dòng, hai lượt hoàn cùng lúc không đè số dư của nhau.
    wallet_id = await session.scalar(
        select(Wallet.id)
        .where(
            Wallet.user_id == order.user_id,
            Wallet.partner_id == order.partner_id
            if order.partner_id is not None
            else Wallet.partner_id.is_(None),
        )
        .limit(1)
    )
    row = (
        await session.execute(
            update(Wallet)
            .where(Wallet.id == wallet_id)
            .values(balance_vnd=Wallet.balance_vnd + amount, version=Wallet.version + 1)
            .returning(Wallet.id, Wallet.balance_vnd)
            .execution_options(synchronize_session="fetch")
        )
    ).first()
    if row is None:
        wallet = Wallet(
            user_id=order.user_id, partner_id=order.partner_id, balance_vnd=amount, version=1
        )
        session.add(wallet)
        await session.flush()
        row = wallet.id, amount
    session.add(
        WalletLedger(
            wallet_id=row[0],
            entry_type=LedgerEntryType.REFUND,
            amount_vnd=amount,
            balance_after_vnd=row[1],
            idempotency_key=key,
            reason=reason,
            order_id=order.id,
        )
    )


async def _saved_shortage(session, product, quantity: int) -> Shortage | None:
    """Theo số dư đã lưu: còn nguồn đủ hàng cho đơn mà nguồn nào như vậy cũng thiếu tiền."""
    stocked = [
        (m, c) for m, c in await supplier_choices(session, product.id, quantity)
        if supplier_stock_state(m, c).purchasable >= quantity
    ]
    if not stocked or not all(
        short_of_funds(c, m.supplier_price_vnd, quantity) for m, c in stocked
    ):
        return None
    mapping, connection = stocked[0]
    return Shortage(
        supplier_id=connection.id,
        supplier_name=connection.display_name,
        store_id=connection.store_id,
        product_name=product.name,
        balance_vnd=connection.balance_vnd,
        need_vnd=mapping.supplier_price_vnd * quantity,
    )


async def _bot_order_line(session, job_id) -> tuple | None:
    """(đơn nguồn, sản phẩm, số lượng) của đơn đã trả tiền trên bot; None với đơn API đại lý, đơn đó
    giữ cách xử lý cũ."""
    job = await session.get(SupplierOrder, job_id)
    order = await session.get(Order, job.order_id) if job is not None else None
    if order is None or order.status != OrderStatus.PAID or order.source != OrderSource.TELEGRAM:
        return None
    product_id, quantity = await _order_line(session, order.id)
    product = await session.get(Product, product_id) if product_id else None
    return (job, product, quantity) if product is not None else None


async def _short_before_buying(job_id) -> Shortage | None:
    """Tiền khách vừa về, chưa gọi nguồn nào: hỏi lại số dư thật; vẫn thiếu ở mọi nguồn còn hàng thì
    trả phần thiếu. Không rõ hoặc lỗi thì None, đơn đi mua như thường."""
    try:
        async with SessionLocal() as session:
            line = await _bot_order_line(session, job_id)
            if line is None or line[0].status != SupplierOrderStatus.PENDING:
                return None
            _, product, quantity = line
            shortage = None
            try:
                await ensure_supplier_funds(session, product, quantity)
            except SupplierFundsError as exc:
                if any(
                    supplier_stock_state(m, c).purchasable >= quantity
                    for m, c in await supplier_choices(session, product.id, quantity)
                ):
                    shortage = exc.shortage
            await session.commit()  # số dư vừa đọc lại
            return shortage
    except Exception:
        logger.exception("Không kiểm được ví nguồn trước khi mua đơn nguồn %s", job_id)
        return None


async def _short_after_refusal(job_id, failed: "_Call", exc: SupplierAPIError) -> Shortage | None:
    """Mọi nguồn đã từ chối hoặc bị bỏ qua: có phải còn hàng mà chỉ thiếu tiền không."""
    if exc.price_changed:
        return None
    try:
        async with SessionLocal() as session:
            if await _bot_order_line(session, job_id) is None:
                return None
        if rejection_cause(exc.status_code) == "unclear":  # có nguồn báo 400 cả khi ví thiếu tiền
            await _recheck_balance(failed.mapping_id)
        async with SessionLocal() as session:
            _, product, quantity = await _bot_order_line(session, job_id)
            return await _saved_shortage(session, product, quantity)
    except Exception:
        logger.exception("Không xem lại được ví nguồn của đơn nguồn %s", job_id)
        return None


async def _refund_definite_failure(
    job_id, reason: str, cause: str = "unclear", status=SupplierOrderStatus.CALLING,
    shortage: Shortage | None = None,
) -> None:
    """An explicit supplier rejection means no external purchase was made.

    The customer is refunded to the bot wallet either way. Only a real sell-out ("stock") is
    reported as out of stock; "unclear" tells the customer the bot has a problem; "funds" tells
    them the money is in their balance and to message the shop, and the admin gets one alert with
    the whole order (shortage: số liệu đã biết, không có thì theo nguồn của đơn).
    Chỉ còn nguồn đắt hơn giá đã trả thì dù nguyên nhân nào cũng báo khách giá mới và mời đặt lại ("price": chưa gọi nguồn nào).
    status: trạng thái đơn nguồn phải đang có; nơi khác đã nhận hoặc đã hoàn thì thôi.
    """
    async with SessionLocal() as session:
        claimed = await session.scalar(
            update(SupplierOrder)
            .where(SupplierOrder.id == job_id, SupplierOrder.status == status)
            .values(status=SupplierOrderStatus.OUT_OF_STOCK, last_error=reason[:500])
            .returning(SupplierOrder.id)
        )
        if claimed is None:
            await session.rollback()
            return
        job = await session.get(SupplierOrder, job_id)
        order = await session.scalar(
            select(Order).where(Order.id == job.order_id).with_for_update()
        )
        if order is None or order.status != OrderStatus.PAID:
            await session.rollback()
            return
        item = await session.scalar(
            select(OrderItem).where(OrderItem.order_id == order.id).limit(1)
        )
        product = await session.get(Product, item.product_id) if item and item.product_id else None
        if product is not None:  # ví ở shop chính: theo số thật, như lúc quyết định hoàn
            await sync_main_shop(
                session, await supplier_choices(session, product.id, item.quantity)
            )
        price = await new_price(session, item) if product is not None else None
        if price is not None and price > item.unit_price_vnd:
            cause_shown = "price"
        elif price is not None or cause == "price":
            cause_shown = "stock"  # nguồn giá cũ hết hàng hoặc không đủ số lượng
        else:
            cause_shown = cause
        await _credit_wallet(
            session, order, order.total_vnd, f"supplier-unavailable:{order.id}",
            # khách/đại lý thấy dòng này
            refund_reason(order) if cause_shown == "funds"
            else f"{'Giá vừa đổi' if cause_shown == 'price' else 'Hết hàng'}, hoàn tiền"
            f" · {order.order_code}",
        )
        order.status = OrderStatus.PAID_OUT_OF_STOCK
        if cause_shown != "funds":
            await add_admin_notification(
                session,
                store_id=order.store_id,
                bot_instance_id=order.bot_instance_id,
                category="PAYMENT",
                severity="ERROR",
                title=f"Đã hoàn vào ví {order.order_code}",
                message=(
                    f"Không lấy được hàng ({reason[:200]}); "
                    f"đã cộng {order.total_vnd:,}đ vào ví khách."
                    if order.partner_id
                    else f"{reason[:200]}; đã cộng {order.total_vnd:,}đ vào ví khách."
                    if cause == "price"
                    else f"Nhà cung cấp từ chối giao hàng ({reason[:200]}); "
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
            if shortage is None:
                supplier = await session.get(SupplierConnection, job.supplier_id)
                mapping = await session.get(SupplierProduct, job.supplier_product_id)
                shortage = Shortage(
                    supplier_id=job.supplier_id,
                    supplier_name=supplier.display_name if supplier else "Nhà cung cấp",
                    store_id=order.store_id,
                    product_name=item.product_name_snapshot if item else order.order_code,
                    balance_vnd=None,  # nguồn chỉ nói không đủ, số đã lưu có thể cũ
                    need_vnd=mapping.supplier_price_vnd * (item.quantity if item else 1)
                    if mapping else None,
                )
            if cause_shown == "funds":
                await alert_paid_short(session, order, shortage)
            else:  # khách đã được báo giá mới hoặc hết hàng: chỉ nhắc nạp nguồn này
                try:  # never let the alert undo the refund
                    async with session.begin_nested():
                        await alert_supplier_short(session, shortage, paid=True)
                except Exception:
                    logger.exception("Không tạo được cảnh báo nguồn thiếu số dư")
        user = await session.get(User, order.user_id)
        configuration = await get_bot_configuration(session, order.bot_instance_id)
        language = await language_for(session, order.bot_instance_id, user)
        markup = None
        if cause_shown == "funds":
            text, markup = await refunded_message(session, order)
        await session.commit()
        amount = f"{order.total_vnd:,}đ".replace(",", ".")
        if cause_shown == "price":
            text = t(language, "price_changed_refunded").format(
                order_code=order.order_code, amount=amount, price=_money(product.price_vnd)
            )
        elif cause_shown == "stock":
            text = (
                f"Đơn <b>{order.order_code}</b>: sản phẩm vừa hết hàng. "
                f"Đã cộng lại <b>{amount}</b> vào số dư bot của bạn."
            )
        elif cause_shown != "funds":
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
                reply_markup=markup,
            )
        except Exception:
            logger.warning("Không gửi được thông báo hoàn tiền cho đơn %s", order.order_code)


def _owned(partners: bool | None):
    """Đơn nguồn của chủ shop (False), của các CTV (True), hoặc tất cả (None)."""
    if partners is None:
        return SupplierOrder.id.is_not(None)
    orders = select(Order.id).where(
        Order.partner_id.is_not(None) if partners else Order.partner_id.is_(None)
    )
    return SupplierOrder.order_id.in_(orders)


async def process_job(job_id) -> bool:
    """Mua cho một đơn PENDING (mỗi đơn chỉ một nơi nhận được, xem _claim). False = không nhận."""
    if (shortage := await _short_before_buying(job_id)) is not None:
        await _refund_definite_failure(
            job_id, "Ví nguồn không đủ tiền, chưa gọi mua", "funds",
            status=SupplierOrderStatus.PENDING, shortage=shortage,
        )
        return True
    call = await _claim(job_id)
    if call is None:
        return False
    tried: dict = {}  # nguồn đã từ chối rõ ràng → lý do, để thử nguồn kế
    while call is not None:
        try:
            remote_order = await _buy(call)
        except SupplierAPIError as exc:
            definite = CUSTOM_REJECTIONS if call.provider_code == CUSTOM else DEFINITE_REJECTIONS
            if exc.status_code not in definite:
                await _mark_review(job_id, str(exc), getattr(exc, "order_code", None))
                break
            tried[call.mapping_id] = _rejected(exc)
            if rejection_cause(exc.status_code) == "funds":
                await _recheck_balance(call.mapping_id)
            failed, call = call, await _switch(job_id, call, tried, exc)
            if call is not None and rejection_cause(exc.status_code) == "funds":
                await _alert_short(job_id, failed)
            if call is None:
                shortage = await _short_after_refusal(job_id, failed, exc)
                cause = "funds" if shortage is not None else rejection_cause(exc.status_code)
                await _refund_definite_failure(job_id, str(exc), cause, shortage=shortage)
            continue
        except Exception:
            await _mark_review(job_id, "Phản hồi API không xác định")
            break
        await _finish(job_id, remote_order, call.quantity)
        break
    return True


async def process_supplier_orders(partners: bool | None = None) -> int:
    cutoff = datetime.now(UTC) - STALE_CALL_AFTER
    async with SessionLocal() as session:
        stale = list(
            await session.scalars(
                select(SupplierOrder.id)
                .where(
                    SupplierOrder.status == SupplierOrderStatus.CALLING,
                    SupplierOrder.call_started_at <= cutoff,
                    _owned(partners),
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
        pending = (
            await session.execute(
                select(SupplierOrder.id, Order.partner_id)
                .join(Order, Order.id == SupplierOrder.order_id)
                .where(SupplierOrder.status == SupplierOrderStatus.PENDING, _owned(partners))
                .order_by(SupplierOrder.created_at)
                .limit(200 if partners else 10)
            )
        ).all()
        await session.commit()
    if not partners:
        processed = 0
        for job_id, _ in pending:
            processed += await process_job(job_id)
        return processed
    # CTV: mỗi người vài đơn, chạy song song để API chậm của người này không giữ đơn người khác
    batch, count = [], {}
    for job_id, partner_id in pending:
        if count.get(partner_id, 0) < MAX_JOBS_PER_PARTNER and len(batch) < 10:
            count[partner_id] = count.get(partner_id, 0) + 1
            batch.append(job_id)
    results = await asyncio.gather(*(process_job(x) for x in batch), return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            logger.error("Lỗi xử lý đơn CTV", exc_info=result)
    return sum(result is True for result in results)


async def reopen_review(job_id, order_id) -> int | None:
    """REVIEW → CALLING để chốt kết quả đã biết chắc. Trả số lượng khách đặt; None = nơi khác đã
    nhận."""
    async with SessionLocal() as session:
        claimed = await session.scalar(
            update(SupplierOrder)
            .where(SupplierOrder.id == job_id, SupplierOrder.status == SupplierOrderStatus.REVIEW)
            .values(status=SupplierOrderStatus.CALLING, call_started_at=datetime.now(UTC))
            .returning(SupplierOrder.id)
        )
        if claimed is None:
            await session.rollback()
            return None
        _, quantity = await _order_line(session, order_id)
        await session.commit()
        return quantity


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
    expected_price: int  # last synced source price


def _call_for(job, supplier, mapping, quantity: int) -> _Call:
    return _Call(
        mapping_id=mapping.id,
        supplier_name=supplier.display_name,
        provider_code=supplier.provider_code,
        key=decrypt_secret(supplier.api_key_encrypted),
        base_url=supplier.base_url,
        external_id=(
            int(mapping.external_product_id)
            if (kind := ext.kind(supplier.provider_code)) is not None and kind.integer_ids
            else str(mapping.external_product_id)
        ),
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
    khách trả tiền). Không còn nguồn nào bật thì dùng nguồn đã ghi lúc trả tiền, kiểm như trước.
    Chỉ còn nguồn đắt hơn giá khách đã trả thì không mua: hoàn tiền, mời đặt lại theo giá mới."""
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
        item = await session.scalar(
            select(OrderItem).where(OrderItem.order_id == order.id).limit(1)
        )
        if item is None:
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Đơn không có dòng sản phẩm"
            await session.commit()
            return None
        product_id, quantity = item.product_id, item.quantity or 1
        choices = await supplier_choices(session, product_id, quantity) if product_id else []
        if await sync_main_shop(session, choices):
            await session.flush()
            choices = await supplier_choices(session, product_id, quantity)
        if choices:
            best = next((row for row in choices if not dearer(row[0], item)), choices[0])
            job.supplier_id, job.supplier_product_id = best[1].id, best[0].id
        supplier = await session.get(SupplierConnection, job.supplier_id)
        mapping = await session.get(SupplierProduct, job.supplier_product_id)
        if supplier is None or not supplier.is_enabled or not supplier.api_key_encrypted:
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Kết nối nhà cung cấp đã tắt hoặc thiếu khóa"
            await session.commit()
            return None
        if supplier.partner_id != order.partner_id:  # không bao giờ mua bằng nguồn của người khác
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Nguồn hàng không cùng chủ với đơn"
            await session.commit()
            return None
        if mapping is None:
            job.status = SupplierOrderStatus.REVIEW
            job.last_error = "Liên kết sản phẩm nguồn không còn tồn tại"
            await session.commit()
            return None
        if (
            not dearer(mapping, item)
            and await new_price(session, item) is None
            and not await price_withdrawn(session, item)
        ):
            call = _call_for(job, supplier, mapping, quantity)
            await session.commit()
            return call
        await session.rollback()  # về PENDING: đổi trạng thái và hoàn tiền trong một giao dịch
    await _refund_definite_failure(
        job_id, "Chỉ còn mua được với giá nhập cao hơn lúc khách đặt", "price",
        status=SupplierOrderStatus.PENDING,
    )
    return None


async def _buy(call: _Call):
    async with supplier_client(call.provider_code, call.key, call.base_url) as client:
        # Nguồn có expected_price: từ chối thay vì bán cao hơn giá đã đồng bộ, hoặc dùng làm giá
        # vốn khi trả lời không ghi tổng tiền.
        kind = ext.kind(call.provider_code)
        wants_price = call.provider_code == MAIN_SHOP or (kind is not None and kind.expected_price)
        extra = {"expected_price": call.expected_price} if wants_price else {}
        # One source order for all N, same key on every retry: never bought twice.
        return await client.create_order(
            call.external_id, call.shop_order_id, quantity=call.quantity, **extra
        )


def _rejected(exc: SupplierAPIError) -> str:
    cause = rejection_cause(exc.status_code)
    text = {"funds": "thiếu tiền", "stock": "hết hàng"}.get(cause, "từ chối")
    return f"{text} ({exc.status_code})"


async def _alert_short(job_id, failed: _Call) -> None:
    """Nguồn từ chối vì thiếu tiền nhưng còn nguồn khác: vẫn nhắc nạp tiền, số dư đã lưu có thể sai."""
    try:
        async with SessionLocal() as session:
            mapping = await session.get(SupplierProduct, failed.mapping_id)
            job = await session.get(SupplierOrder, job_id)
            order = await session.get(Order, job.order_id)
            name = await session.scalar(
                select(OrderItem.product_name_snapshot)
                .where(OrderItem.order_id == order.id)
                .limit(1)
            )
            await alert_supplier_short(
                session,
                Shortage(
                    supplier_id=mapping.supplier_id,
                    supplier_name=failed.supplier_name,
                    store_id=order.store_id,
                    product_name=name or order.order_code,
                    balance_vnd=None,
                    need_vnd=mapping.supplier_price_vnd,
                ),
                switched=True,
            )
            await session.commit()
    except Exception:  # tin báo lỗi không được chặn việc mua ở nguồn kế
        logger.exception("Không báo được nguồn thiếu tiền cho đơn nguồn %s", job_id)


async def _switch(job_id, failed: _Call, tried: dict, exc: SupplierAPIError) -> _Call | None:
    """Nguồn vừa từ chối rõ ràng (chưa mua gì): chuyển đơn sang nguồn kế tiếp còn dùng được,
    ngay trên dòng đơn nguồn này (mỗi đơn một dòng). None = hết nguồn để thử, hoặc các nguồn còn
    lại đắt hơn giá khách đã trả."""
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
        if exc.price_changed:  # nguồn đã tăng giá: ngừng bán giá cũ tới lần đồng bộ sau
            failed_mapping = await session.get(SupplierProduct, failed.mapping_id)
            if failed_mapping is not None:
                failed_mapping.checked_at = None
                await session.flush()
                product = await session.get(Product, product_id) if product_id else None
                if product is not None:
                    await reprice_from_sources(session, product, failed_mapping)
        item = await session.scalar(
            select(OrderItem).where(OrderItem.order_id == job.order_id).limit(1)
        )
        usable = [
            (m, c)
            for m, c in (await supplier_choices(session, product_id, quantity) if product_id else [])
            if m.id not in tried and skip_reason(m, c, quantity) is None
        ]
        nxt = next((row for row in usable if not dearer(row[0], item)), None)
        if nxt is None:
            if usable:  # còn nguồn đắt hơn: bỏ qua các nguồn vừa từ chối tới lần đồng bộ sau, để
                for mapping_id in tried:  # khách đặt lại thấy giá mới, không gặp lại nguồn hỏng
                    mapping = await session.get(SupplierProduct, mapping_id)
                    connection = mapping and await session.get(
                        SupplierConnection, mapping.supplier_id
                    )
                    # đã biết hết hàng / thiếu tiền cho đơn này thì thôi: đơn ít món có thể vẫn mua được
                    if mapping is not None and skip_reason(mapping, connection, quantity) is None:
                        mapping.checked_at = None
                await session.flush()
                product = await session.get(Product, product_id)
                await reprice_from_sources(session, product, usable[0][0])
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
                    f"Chỉ lấy được {got}/{quantity} tài khoản; đã hoàn {refund_vnd:,}đ vào ví khách."
                    if order.partner_id
                    else f"Nguồn chỉ giao {got}/{quantity} tài khoản; đã hoàn {refund_vnd:,}đ "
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
        if mapping is not None:
            mapping.supplier_stock = max(0, mapping.supplier_stock - got)
            product = await session.get(Product, item.product_id) if item.product_id else None
            if mapping.supplier_stock < 1 and product is not None:  # vừa mua hết: giá theo nguồn kế
                await reprice_from_sources(session, product, mapping)
        if supplier is not None and supplier.balance_vnd is not None:  # ví vừa cạn: đổi giá luôn
            await set_balance(
                session, supplier, max(0, supplier.balance_vnd - remote_order.total_vnd)
            )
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


def can_lookup(provider_code: str) -> bool:
    """Nguồn có order(mã): tra lại được đơn đã mua."""
    kind = ext.kind(provider_code)
    return kind is not None and kind.lookup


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


async def _reprice_connection(connection_id) -> None:
    """Nguồn không đồng bộ được: số liệu quá hạn thì bot thôi mua ở đó, giá bán phải đổi theo."""
    try:
        async with SessionLocal() as session:
            for mapping in list(
                await session.scalars(
                    select(SupplierProduct).where(
                        SupplierProduct.supplier_id == connection_id,
                        SupplierProduct.product_id.is_not(None),
                    )
                )
            ):
                product = await session.get(Product, mapping.product_id)
                if product is not None and product.product_type == ProductType.AUTO_STOCK:
                    await reprice_from_sources(session, product, mapping)
            await session.commit()
    except Exception:
        logger.exception("Không đổi được giá theo nguồn %s", connection_id)


async def refresh_active_suppliers(partners: bool | None = None) -> None:
    """partners: False = nguồn của chủ shop, True = nguồn của CTV đang hoạt động, None = tất cả."""
    async with SessionLocal() as session:
        connections = list(
            await session.scalars(
                select(SupplierConnection)
                .outerjoin(Partner, Partner.id == SupplierConnection.partner_id)
                .where(
                    SupplierConnection.api_key_encrypted.is_not(None),
                    or_(
                        SupplierConnection.partner_id.is_(None),
                        and_(
                            Partner.status == PartnerStatus.ACTIVE,
                            SupplierConnection.is_enabled.is_(True),
                        ),
                    ),
                    *(
                        [] if partners is None
                        else [SupplierConnection.partner_id.is_not(None)] if partners
                        else [SupplierConnection.partner_id.is_(None)]
                    ),
                )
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
                await _reprice_connection(connection.id)


async def _supplier_loop(partners: bool) -> None:
    last_refresh = datetime.min.replace(tzinfo=UTC)
    if windowed() and datetime.now(UTC).minute % 5:
        # Cron starts a fresh run every minute: refresh the catalog only on every 5th minute.
        last_refresh = datetime.now(UTC)
    refresh: asyncio.Task | None = None
    while running():
        try:
            if datetime.now(UTC) - last_refresh >= timedelta(minutes=5):
                last_refresh = datetime.now(UTC)
                if not partners:
                    await refresh_active_suppliers(partners=False)
                    last_refresh = datetime.now(UTC)
                elif refresh is None or refresh.done():
                    # nhiều CTV, có API chậm: đồng bộ chạy bên cạnh, không giữ đơn đã trả tiền
                    refresh = asyncio.create_task(refresh_active_suppliers(partners=True))
            await process_supplier_orders(partners)
            if partners:
                await reconcile_main_shop_orders()
                await send_partner_alerts()
        except Exception:
            logger.exception("Xử lý đơn nhà cung cấp thất bại")
        await pause(8)
    if refresh is not None and not refresh.done():
        refresh.cancel()
        await asyncio.gather(refresh, return_exceptions=True)


async def run_supplier_worker() -> None:
    """Hai vòng riêng: API chậm hay hỏng của một CTV không làm trễ đơn của chủ shop."""
    await asyncio.gather(_supplier_loop(False), _supplier_loop(True))


async def run_supplier_catalog_monitor() -> None:
    """Refresh supplier catalogs without executing supplier purchases."""
    while True:
        try:
            await refresh_active_suppliers()
        except Exception:
            logger.exception("Không cập nhật được sản phẩm mới từ nhà cung cấp")
        await asyncio.sleep(300)
