import ipaddress
import asyncio
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import quote

import httpx

from fastapi import Depends, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ext
from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierPricingMode,
    SupplierProduct,
    SupplierOrderStatus,
)
from app.services.supplier_api import SupplierAPIError
from app.services.catalog import get_stock_count
from app.services.notifications import (
    announce_new_product_if_ready,
    queue_stock_added_notifications,
)
from app.services.supplier_orders import (
    apply_supplier_snapshot,
    reprice_from_sources,
    supplier_client,
)
from app.services.tenancy import get_or_create_default_store


# slug → (mã, tên, đầu khoá). Slug = mã viết thường: trang quản trị tạo link ?provider= theo đó.
PROVIDERS = {k.code.lower(): (k.code, k.name, k.key_prefix) for k in ext.kinds().values()}
DEFAULT_SLUG = next(iter(PROVIDERS))
_egress_cache: tuple[float, str, str, str] | None = None


async def _public_ip_for(local_address: str) -> str:
    try:
        transport = httpx.AsyncHTTPTransport(local_address=local_address)
        async with httpx.AsyncClient(transport=transport, timeout=5, follow_redirects=False) as client:
            response = await client.get("https://www.cloudflare.com/cdn-cgi/trace")
        response.raise_for_status()
        ip_text = next(
            line[3:].strip() for line in response.text.splitlines() if line.startswith("ip=")
        )
        address = ipaddress.ip_address(ip_text)
        if not address.is_global:
            raise ValueError("Địa chỉ không công khai")
        if (local_address == "0.0.0.0" and address.version != 4) or (
            local_address == "::" and address.version != 6
        ):
            raise ValueError("Nguồn trả sai loại IP")
        return str(address)
    except (httpx.HTTPError, StopIteration, ValueError):
        return "Chưa xác định được"


async def public_egress_ip() -> tuple[str, str, str]:
    global _egress_cache
    if _egress_cache and time.monotonic() - _egress_cache[0] < 600:
        return _egress_cache[1], _egress_cache[2], _egress_cache[3]
    checked_at = datetime.now(UTC).strftime("%d/%m/%Y %H:%M UTC")
    ipv4, ipv6 = await asyncio.gather(_public_ip_for("0.0.0.0"), _public_ip_for("::"))
    result = ipv4, ipv6, checked_at
    _egress_cache = (time.monotonic(), *result)
    return result


def provider_details(slug: str) -> tuple[str, str, str]:
    details = PROVIDERS.get(slug)
    if details is None:
        raise HTTPException(404, "Nhà cung cấp chưa được hỗ trợ")
    return details


def _linkable_kind(slug: str) -> ext.SourceKind:
    code, name, _ = provider_details(slug)
    kind = ext.kind(code)
    if not kind.linkable:
        raise HTTPException(400, f"{name} chỉ phục vụ dịch vụ riêng, không liên kết sản phẩm")
    return kind


# Web mới (/admin-moi) gọi lại các hàm theo kiểu nguồn ở đây; khi có nhiều nguồn cùng kiểu nó ghim
# đúng nguồn đang mở. Không ghim: lấy nguồn cùng kiểu tạo sớm nhất như trước.
PINNED_CONNECTION: ContextVar[uuid.UUID | None] = ContextVar("pinned_connection", default=None)


async def _connection(session: AsyncSession, provider_slug: str = DEFAULT_SLUG) -> SupplierConnection | None:
    provider_code, _, _ = provider_details(provider_slug)
    store = await get_or_create_default_store(session)
    query = select(SupplierConnection).where(
        SupplierConnection.store_id == store.id,
        SupplierConnection.provider_code == provider_code,
        SupplierConnection.partner_id.is_(None),  # nguồn riêng của CTV không bao giờ lẫn vào đây
    )
    if pinned := PINNED_CONNECTION.get():
        query = query.where(SupplierConnection.id == pinned)
    return await session.scalar(query.order_by(SupplierConnection.created_at).limit(1))


async def _mapping_connection(
    session: AsyncSession, mapping: SupplierProduct | None
) -> tuple[SupplierConnection | None, str]:
    supplier = await session.get(SupplierConnection, mapping.supplier_id) if mapping else None
    slug = next(
        (slug for slug, details in PROVIDERS.items() if supplier and details[0] == supplier.provider_code),
        DEFAULT_SLUG,
    )
    return await _connection(session, slug), slug


async def _free_mapping(
    session: AsyncSession, supplier_id: uuid.UUID, external_product_id: str
) -> SupplierProduct:
    """Row to (re)link this source product: an unlinked-but-kept row is reused, else a new one."""
    mapping = await session.scalar(
        select(SupplierProduct).where(
            SupplierProduct.supplier_id == supplier_id,
            SupplierProduct.external_product_id == external_product_id,
        )
    )
    if mapping is None:
        mapping = SupplierProduct(supplier_id=supplier_id, external_product_id=external_product_id)
        session.add(mapping)
    elif mapping.product_id is not None:
        raise HTTPException(400, "Sản phẩm nguồn này đã được dùng")
    return mapping


async def auto_buy_blocker(
    session: AsyncSession, product: Product, connection: SupplierConnection
) -> str | None:
    """Vì sao chưa bật tự mua được khi vừa liên kết; None = bật được (cùng điều kiện nút bật)."""
    if product.product_type != ProductType.AUTO_STOCK:
        return "sản phẩm giao tay chỉ theo giá nguồn"
    if not connection.is_enabled or not connection.api_key_encrypted:
        return "kết nối nguồn đang tắt"
    if await session.scalar(
        select(InventoryItem.id)
        .where(
            InventoryItem.product_id == product.id,
            InventoryItem.status.in_([InventoryStatus.AVAILABLE, InventoryStatus.RESERVED]),
        )
        .limit(1)
    ):
        return "sản phẩm còn kho tự nhập, dùng hết hoặc chuyển kho rồi bật"
    return None


async def _detach_mapping(session: AsyncSession, mapping: SupplierProduct) -> None:
    """Drop the link: keep the row (product_id NULL) if supplier_orders reference it, else delete it."""
    if await session.scalar(
        select(SupplierOrder.id).where(SupplierOrder.supplier_product_id == mapping.id).limit(1)
    ):
        # supplier_orders point here (FK RESTRICT): keep the row for reconciliation, detach it.
        mapping.product_id = None
        mapping.is_enabled = False
        mapping.own_markup_vnd = None
    else:
        await session.delete(mapping)
    await session.flush()


async def save_connection(
    provider_slug: str,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key: Annotated[str, Form()] = "",
    is_enabled: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    provider_code, provider_name, key_prefix = provider_details(provider_slug)
    connection = await _connection(session, provider_slug)
    if connection is None:
        store = await get_or_create_default_store(session)
        connection = SupplierConnection(
            store_id=store.id,
            provider_code=provider_code,
            display_name=provider_name,
            catalog_snapshot=[],
        )
        session.add(connection)
    key = api_key.strip()
    if key:
        if not key.startswith(key_prefix) or len(key) < 20 or len(key) > 256:
            raise HTTPException(400, "API key không đúng định dạng")
        connection.api_key_encrypted = encrypt_secret(key)
    if is_enabled and not connection.api_key_encrypted:
        raise HTTPException(400, "Cần nhập API key trước khi bật")
    connection.is_enabled = is_enabled
    await session.flush()
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_CONNECTION_UPDATED",
            entity_type="supplier_connection",
            entity_id=connection.id,
            details={"enabled": is_enabled, "key_changed": bool(key)},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice=" + quote("Đã lưu kết nối."),
        status_code=303,
    )


async def sync_supplier(
    provider_slug: str,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    provider_details(provider_slug)
    connection = await _connection(session, provider_slug)
    if connection is None or not connection.api_key_encrypted:
        raise HTTPException(400, "Chưa có API key")
    try:
        async with supplier_client(
            connection.provider_code,
            decrypt_secret(connection.api_key_encrypted),
            connection.base_url,
        ) as client:
            balance = await client.balance()
            remote_products = await client.products()
    except SupplierAPIError as exc:
        return RedirectResponse(
            f"/admin/suppliers?provider={provider_slug}&error=" + quote(str(exc)), status_code=303
        )
    price_changes, announcements = await apply_supplier_snapshot(
        session, connection, remote_products, balance
    )
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_SYNCED",
            entity_type="supplier_connection",
            entity_id=connection.id,
            details={
                "product_count": len(remote_products),
                "price_changes": price_changes,
                "restock_announcements": announcements,
            },
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice="
        + quote("Đã cập nhật số dư và sản phẩm nguồn."),
        status_code=303,
    )


async def link_supplier_product(
    provider_slug: str,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    product_id: Annotated[uuid.UUID, Form()],
    external_product_id: Annotated[str, Form(min_length=1, max_length=255)],
    add_source: Annotated[bool, Form()] = False,  # web mới: thêm nguồn cho SP đã có nguồn khác
) -> RedirectResponse:
    provider_details(provider_slug)
    kind = _linkable_kind(provider_slug)
    connection = await _connection(session, provider_slug)
    if connection is None or not connection.catalog_snapshot:
        raise HTTPException(400, "Chưa có danh sách sản phẩm nguồn")
    product = await session.get(Product, product_id)
    if product is None or product.store_id != connection.store_id or product.partner_id is not None:
        raise HTTPException(400, "Sản phẩm cửa hàng không hợp lệ")
    if product.product_type not in (ProductType.AUTO_STOCK, ProductType.MANUAL_SERVICE):
        raise HTTPException(400, "Chỉ liên kết sản phẩm giao từ kho hoặc Order dịch vụ")
    if await ext.stock_kind_for(session, product.id):
        raise HTTPException(400, "Sản phẩm này có kho riêng, không lấy từ nguồn API")
    remote = next(
        (row for row in connection.catalog_snapshot or [] if str(row.get("id")) == external_product_id),
        None,
    )
    if remote is None:
        raise HTTPException(400, "Hãy cập nhật danh sách sản phẩm nguồn trước")
    others = list(
        await session.scalars(select(SupplierProduct).where(SupplierProduct.product_id == product_id))
    )
    if others and not add_source:
        raise HTTPException(400, "Sản phẩm đã được liên kết")
    if others and (
        product.product_type != ProductType.AUTO_STOCK
        or not kind.stock
        or ext.service_item(kind.code, external_product_id) is not None
    ):
        raise HTTPException(400, "Chỉ hàng giao tự động mới lấy được từ nhiều nguồn")
    # cùng một nguồn được nhiều món (vd nhiều gói cùng loại): bot tự nhảy món kế tiếp
    special = ext.service_item(kind.code, external_product_id)  # món dịch vụ: giá tự đặt
    if special and product.product_type != ProductType.MANUAL_SERVICE:
        raise HTTPException(400, f"{special.item_name} chỉ liên kết với sản phẩm “Order dịch vụ”")
    mapping = await _free_mapping(session, connection.id, external_product_id)
    mapping.product_id = product_id
    mapping.external_name = str(remote["name"])
    mapping.supplier_price_vnd = int(remote["price"])
    mapping.supplier_stock = int(remote["stock"])
    # Giá bán = giá nhập nguồn + lãi: giữ đúng lãi đang có làm tiền lãi mong muốn;
    # chưa có lãi (giá bán <= giá nguồn) thì để tự đặt, trang Sửa sản phẩm báo đỏ.
    mapping.markup_value = max(0, product.price_vnd - int(remote["price"]))
    mapping.pricing_mode = (
        SupplierPricingMode.FIXED
        if mapping.markup_value > 0 and not special
        else SupplierPricingMode.MANUAL
    )
    mapping.notify_on_restock = not special  # tồn của món dịch vụ chỉ cho biết nguồn có nhận đơn
    mapping.last_restock_notified_at = None
    mapping.checked_at = datetime.now(UTC)
    # Đã liên kết thì bật tự mua luôn (món dịch vụ: để ensure_supplier_funds kiểm ví nguồn)
    why_off = await auto_buy_blocker(session, product, connection)
    mapping.is_enabled = special is not None or why_off is None
    mapping.priority = max((m.priority for m in others), default=0) + 1  # nguồn mới xếp cuối
    if others:  # thêm nguồn: cùng cách tính giá với nguồn đang có
        mapping.pricing_mode = others[0].pricing_mode
        mapping.markup_value = others[0].markup_value
        mapping.notify_on_restock = others[0].notify_on_restock
    await session.flush()
    if not special:  # giá nhập theo nguồn ngay khi liên kết, kể cả nguồn đầu tiên
        await reprice_from_sources(session, product, mapping)
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_PRODUCT_LINKED",
            entity_type="supplier_product",
            entity_id=mapping.id,
        )
    )
    await session.commit()
    notice = "Đã liên kết nguồn hàng" + (
        ", đã bật tự mua." if mapping.is_enabled
        else f". Chưa bật tự mua: {why_off}."
    )
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice=" + quote(notice), status_code=303,
    )


async def import_supplier_product(
    provider_slug: str,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    external_product_id: Annotated[str, Form(min_length=1, max_length=255)],
    category_id: Annotated[uuid.UUID, Form()],
    markup_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)],
    warranty_days: Annotated[int, Form(ge=0)] = 0,
    warranty_hours: Annotated[int, Form(ge=0, le=999)] = 0,
    description: Annotated[str, Form(max_length=5000)] = "",
    post_purchase_note: Annotated[str, Form(max_length=2000)] = "",
    auto_price: Annotated[bool, Form()] = False,
    notify_on_restock: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    provider_details(provider_slug)
    kind = _linkable_kind(provider_slug)
    connection = await _connection(session, provider_slug)
    if connection is None or not connection.catalog_snapshot:
        raise HTTPException(400, "Chưa có danh sách sản phẩm nguồn")
    category = await session.get(Category, category_id)
    if (
        category is None
        or category.store_id != connection.store_id
        or category.partner_id is not None
        or not category.is_active
    ):
        raise HTTPException(400, "Danh mục không hợp lệ")
    remote = next(
        (row for row in connection.catalog_snapshot or [] if str(row.get("id")) == external_product_id),
        None,
    )
    if remote is None:
        raise HTTPException(400, "Chưa tìm thấy sản phẩm nguồn")
    price_vnd = int(remote["price"]) + markup_vnd
    mapping = await _free_mapping(session, connection.id, external_product_id)
    name = str(remote["name"]).strip()
    name = kind.product_name(name)
    special = ext.service_item(kind.code, external_product_id) is not None
    as_service = special or not kind.stock  # nguồn chỉ phục vụ dịch vụ: bán dạng Order dịch vụ
    product = Product(
        store_id=connection.store_id,
        category_id=category.id,
        product_type=ProductType.MANUAL_SERVICE if as_service else ProductType.AUTO_STOCK,
        name=name,
        description=description.strip(),
        post_purchase_note=post_purchase_note.strip(),
        # Premium emoji and its fallback icon come from the category, like the shop's other products.
        icon_emoji=category.icon_emoji,
        custom_emoji_id=category.custom_emoji_id,
        price_vnd=price_vnd,
        cost_price_vnd=int(remote["price"]),
        warranty_days=warranty_days,
        warranty_hours=warranty_hours,
        status=ProductStatus.DRAFT,
        is_available=True,
    )
    session.add(product)
    await session.flush()
    mapping.product_id = product.id
    mapping.external_name = str(remote["name"])
    mapping.supplier_price_vnd = int(remote["price"])
    mapping.supplier_stock = int(remote["stock"])
    # Món dịch vụ: giá tự đặt, không chạy theo giá nguồn.
    mapping.pricing_mode = (
        SupplierPricingMode.FIXED if auto_price and not special else SupplierPricingMode.MANUAL
    )
    mapping.markup_value = markup_vnd
    mapping.notify_on_restock = notify_on_restock and not special
    mapping.last_restock_notified_at = None
    mapping.checked_at = datetime.now(UTC)
    # lets ensure_supplier_funds check the wallet before a sale; hàng tự giao: bật tự mua luôn
    mapping.is_enabled = as_service or await auto_buy_blocker(session, product, connection) is None
    mapping.priority = 1
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_PRODUCT_IMPORTED",
            entity_type="product",
            entity_id=product.id,
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/products/{product.id}/edit", status_code=303)


async def save_service_price(
    mapping_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    price_vnd: Annotated[int, Form(ge=1, le=1_000_000_000)],
    bulk_min_qty: Annotated[str, Form(max_length=10)] = "",
    bulk_price_vnd: Annotated[str, Form(max_length=12)] = "",
) -> RedirectResponse:
    """Món dịch vụ: giá tự đặt cho mỗi đơn vị, có thể rẻ hơn khi mua từ N đơn vị."""
    mapping = await session.get(SupplierProduct, mapping_id)
    connection, provider_slug = await _mapping_connection(session, mapping)
    if (
        connection is None or mapping is None or mapping.supplier_id != connection.id
        or mapping.product_id is None
        or (special := ext.service_item(connection.provider_code, mapping.external_product_id))
        is None
    ):
        raise HTTPException(404, "Không tìm thấy liên kết món dịch vụ")
    product = await session.get(Product, mapping.product_id)
    if product is None or product.store_id != connection.store_id:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    min_text, bulk_text = bulk_min_qty.strip(), bulk_price_vnd.strip()
    if bool(min_text) != bool(bulk_text):
        raise HTTPException(400, f"Giá mua nhiều cần cả số {special.unit} và giá mỗi {special.unit} (hoặc để trống cả hai)")
    try:
        bulk_min = int(min_text) if min_text else None
        bulk_price = int(bulk_text) if bulk_text else None
    except ValueError:
        raise HTTPException(400, f"Số {special.unit} và giá phải là số nguyên") from None
    if bulk_min is not None and not (2 <= bulk_min <= 600 and 1 <= bulk_price <= 1_000_000_000):
        raise HTTPException(400, f"Mua từ 2 đến 600 {special.unit}, giá mỗi {special.unit} từ 1đ")
    old = {"price_vnd": product.price_vnd, "bulk_min_qty": mapping.bulk_min_qty,
           "bulk_price_vnd": mapping.bulk_price_vnd}
    product.price_vnd = price_vnd
    mapping.pricing_mode = SupplierPricingMode.MANUAL
    mapping.markup_value = max(0, price_vnd - mapping.supplier_price_vnd)
    mapping.bulk_min_qty, mapping.bulk_price_vnd = bulk_min, bulk_price
    session.add(
        AuditLog(
            actor=admin,
            action="SERVICE_PRICE_UPDATED",
            entity_type="supplier_product",
            entity_id=mapping.id,
            details={"old": old, "price_vnd": price_vnd, "bulk_min_qty": bulk_min,
                     "bulk_price_vnd": bulk_price},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice="
        + quote(f"Đã lưu giá bán {special.item_name}.")
        + f"#mapping-{mapping.id}",
        status_code=303,
    )


async def toggle_supplier_product(
    mapping_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    mapping = await session.get(SupplierProduct, mapping_id)
    connection, provider_slug = await _mapping_connection(session, mapping)
    if (
        connection is None or mapping is None or mapping.supplier_id != connection.id
        or mapping.product_id is None
    ):
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    if not mapping.is_enabled:
        linked_product = await session.get(Product, mapping.product_id)
        if linked_product is not None and linked_product.product_type != ProductType.AUTO_STOCK:
            raise HTTPException(400, "Sản phẩm giao tay chỉ theo giá nguồn, không bật tự mua")
        if not connection.is_enabled or not connection.api_key_encrypted:
            raise HTTPException(400, "Bật kết nối nhà cung cấp trước")
        local_stock = await session.scalar(
            select(InventoryItem.id)
            .where(
                InventoryItem.product_id == mapping.product_id,
                InventoryItem.status.in_([InventoryStatus.AVAILABLE, InventoryStatus.RESERVED]),
            )
            .limit(1)
        )
        if local_stock is not None:
            raise HTTPException(
                400, "Sản phẩm vẫn có kho nội bộ; hãy dùng hết hoặc chuyển kho trước"
            )
        if mapping.supplier_stock < 1:
            raise HTTPException(400, "Nhà cung cấp đang hết hàng")
        if mapping.checked_at is None:
            raise HTTPException(400, "Hãy cập nhật sản phẩm nguồn trước")
        checked_at = (
            mapping.checked_at.replace(tzinfo=UTC)
            if mapping.checked_at.tzinfo is None
            else mapping.checked_at
        )
        if checked_at < datetime.now(UTC) - timedelta(minutes=15):
            raise HTTPException(400, "Dữ liệu nguồn hàng đã cũ; hãy cập nhật lại")
    mapping.is_enabled = not mapping.is_enabled
    if mapping.is_enabled:
        product = await session.get(Product, mapping.product_id)
        if product is not None and product.status == ProductStatus.ACTIVE:
            await session.flush()
            available = await get_stock_count(session, product.id)
            if available > 0:
                if await announce_new_product_if_ready(
                    session, product=product, created_by=admin
                ):
                    mapping.last_restock_notified_at = datetime.now(UTC)
                elif mapping.notify_on_restock and mapping.last_restock_notified_at is None:
                    count = await queue_stock_added_notifications(
                        session, product=product, added_count=available, created_by=admin
                    )
                    if count:
                        mapping.last_restock_notified_at = datetime.now(UTC)
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_PRODUCT_TOGGLED",
            entity_type="supplier_product",
            entity_id=mapping.id,
            details={"enabled": mapping.is_enabled},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice="
        + quote("Đã cập nhật trạng thái nguồn hàng.")
        + f"#mapping-{mapping.id}",
        status_code=303,
    )


async def unlink_supplier_product(
    mapping_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    """Drop the link to the supplier product; the shop product itself is kept."""
    mapping = await session.get(SupplierProduct, mapping_id)
    if mapping is None:
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    _, provider_slug = await _mapping_connection(session, mapping)
    if mapping.product_id is None:
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    session.add(AuditLog(
        actor=admin, action="SUPPLIER_PRODUCT_UNLINKED", entity_type="supplier_product",
        entity_id=mapping.id, details={"product_id": str(mapping.product_id)},
    ))
    product_id = mapping.product_id
    await _detach_mapping(session, mapping)
    product = await session.get(Product, product_id)
    rest = await session.scalar(
        select(SupplierProduct).where(SupplierProduct.product_id == product_id).limit(1)
    )
    if product is not None and rest is not None:  # còn nguồn khác: giá theo nguồn đứng đầu mới
        await reprice_from_sources(session, product, rest)
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice=" + quote("Đã hủy liên kết sản phẩm nguồn."),
        status_code=303,
    )


async def relink_supplier_product(
    mapping_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    source: Annotated[str, Form(min_length=3, max_length=300)],
) -> RedirectResponse:
    """Move a shop product to another source product in one step: unlink + link, settings kept."""
    mapping = await session.get(SupplierProduct, mapping_id)
    if mapping is None or mapping.product_id is None:
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    old_connection = await session.get(SupplierConnection, mapping.supplier_id)
    product = await session.get(Product, mapping.product_id)
    if old_connection is None or product is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    supplier_id_text, _, external_id = source.partition(":")
    special = ext.service_item(old_connection.provider_code, mapping.external_product_id)
    try:
        supplier_id = uuid.UUID(supplier_id_text)
    except ValueError:
        raise HTTPException(400, "Sản phẩm nguồn mới không hợp lệ") from None
    new_connection = await session.get(SupplierConnection, supplier_id)
    if new_connection is not None:
        special = special or ext.service_item(new_connection.provider_code, external_id)
    if special is not None:
        raise HTTPException(
            400, f"{special.item_name} không đổi liên kết được; hãy hủy liên kết rồi liên kết lại"
        )
    if (
        new_connection is None or new_connection.store_id != old_connection.store_id
        or new_connection.partner_id != old_connection.partner_id
        or not getattr(ext.kind(new_connection.provider_code), "linkable", True)
        or not new_connection.api_key_encrypted
    ):
        raise HTTPException(400, "Nguồn mới không hợp lệ")
    remote = next(
        (row for row in new_connection.catalog_snapshot or []
         if isinstance(row, dict) and str(row.get("id")) == external_id),
        None,
    )
    if remote is None:
        raise HTTPException(400, "Hãy cập nhật danh sách sản phẩm nguồn trước")
    if new_connection.id == mapping.supplier_id and external_id == str(mapping.external_product_id):
        raise HTTPException(400, "Sản phẩm đang liên kết với nguồn này rồi")
    if await session.scalar(
        select(SupplierProduct.id).where(
            SupplierProduct.supplier_id == new_connection.id,
            SupplierProduct.external_product_id == external_id,
            SupplierProduct.product_id.is_not(None),
        )
    ):
        raise HTTPException(400, "Sản phẩm nguồn này đã liên kết với sản phẩm khác")
    if await session.scalar(
        select(SupplierOrder.id).where(
            SupplierOrder.supplier_product_id == mapping.id,
            SupplierOrder.status.in_(
                [SupplierOrderStatus.PENDING, SupplierOrderStatus.CALLING, SupplierOrderStatus.REVIEW]
            ),
        ).limit(1)
    ):
        raise HTTPException(400, "Sản phẩm đang có đơn mua từ nhà cung cấp chưa xong; chờ xong hoặc đối soát rồi hãy đổi")
    kept = {
        "priority": mapping.priority,
        "pricing_mode": mapping.pricing_mode,
        "markup_value": mapping.markup_value,
        "own_markup_vnd": mapping.own_markup_vnd,
        "notify_on_restock": mapping.notify_on_restock,
        "is_enabled": mapping.is_enabled,
    }
    old = {
        "supplier_product_id": str(mapping.id), "supplier": old_connection.provider_code,
        "external_product_id": mapping.external_product_id, "external_name": mapping.external_name,
        "supplier_price_vnd": mapping.supplier_price_vnd, "retail_price_vnd": product.price_vnd,
    }
    await _detach_mapping(session, mapping)
    new_mapping = await _free_mapping(session, new_connection.id, external_id)
    price = int(remote["price"])
    new_mapping.product_id = product.id
    new_mapping.external_name = str(remote["name"])
    new_mapping.supplier_price_vnd = price
    new_mapping.supplier_stock = int(remote["stock"])
    new_mapping.pricing_mode = kept["pricing_mode"]
    new_mapping.notify_on_restock = kept["notify_on_restock"]
    new_mapping.is_enabled = kept["is_enabled"]
    new_mapping.priority = kept["priority"]  # đổi món giữ nguyên chỗ trong thứ tự ưu tiên
    new_mapping.last_restock_notified_at = None
    new_mapping.checked_at = datetime.now(UTC)
    if kept["pricing_mode"] == SupplierPricingMode.FIXED:
        new_mapping.markup_value = kept["markup_value"]
        new_mapping.own_markup_vnd = kept["own_markup_vnd"]
    else:
        new_mapping.markup_value = max(0, product.price_vnd - price)
    await session.flush()
    await reprice_from_sources(session, product, new_mapping)  # nhiều nguồn: theo nguồn đứng đầu
    session.add(AuditLog(
        actor=admin, action="SUPPLIER_PRODUCT_RELINKED", entity_type="supplier_product",
        entity_id=new_mapping.id,
        details={
            "product_id": str(product.id), "old": old,
            "new": {
                "supplier": new_connection.provider_code, "external_product_id": external_id,
                "external_name": new_mapping.external_name, "supplier_price_vnd": price,
                "retail_price_vnd": product.price_vnd,
            },
        },
    ))
    await session.commit()
    new_slug = next(
        (slug for slug, details in PROVIDERS.items() if details[0] == new_connection.provider_code),
        DEFAULT_SLUG,
    )
    return RedirectResponse(
        f"/admin/suppliers?provider={new_slug}&notice=" + quote("Đã đổi liên kết sang sản phẩm nguồn mới.")
        + f"#mapping-{new_mapping.id}",
        status_code=303,
    )
