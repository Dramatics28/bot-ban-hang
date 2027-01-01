"""/partner/nguon-api: API riêng của CTV, Shop chính có sẵn, liên kết Telegram, đơn chờ xử lý.

CTV chỉ thêm được API theo giao thức /api/docs (CUSTOM). Các kiểu kết nối của chủ shop không bao giờ
xuất hiện ở đây. Mọi truy vấn đi qua own_connection / own_product nên đổi id trên địa chỉ là 404.
"""

import time
import uuid
from collections import defaultdict, deque
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Form, HTTPException, Query, Request
from sqlalchemy import func, select

from app.core.security import decrypt_secret, encrypt_secret
from app.models.audit import AuditLog
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order
from app.models.partner_shop import PartnerShopLink
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierPricingMode,
    SupplierProduct,
)
from app.models.user import User
from app.services import partner_shop as shop
from app.services import supplier_orders as jobs
from app.services.catalog_icons import normalize_catalog_icon
from app.services.supplier_api import SupplierAPIError
from app.services.notifications import announce_new_product_if_ready
from app.services.partner_shop import MAIN_SHOP
from app.services.safe_http import UnsafeAddress, check_url
from app.services.shop_client import CUSTOM
from app.services.tenancy import get_default_context
from app.web.partner import (
    Checked,
    Principal,
    Session,
    go,
    links_of,
    own_categories,
    own_product,
    page,
    router,
    unique_partner_slug,
)
from app.web.suppliers import _detach_mapping, _free_mapping, auto_buy_blocker

HOME = "/partner/nguon-api"
MAX_SOURCES = 10
MAX_PICK = 100
OPEN_JOBS = [SupplierOrderStatus.PENDING, SupplierOrderStatus.CALLING, SupplierOrderStatus.REVIEW]
FILTERS = {"con": "Còn hàng", "chua": "Chưa bán", "da": "Đang bán"}
_calls: dict[uuid.UUID, deque[float]] = defaultdict(deque)


def _may_call(partner_id: uuid.UUID) -> bool:
    """Mỗi CTV tối đa 20 lượt bấm gọi API trong 10 phút (không dùng shop để dội máy khác)."""
    now, calls = time.monotonic(), _calls[partner_id]
    while calls and calls[0] < now - 600:
        calls.popleft()
    if len(calls) >= 20:
        return False
    calls.append(now)
    return True


SLOW = "Bạn gọi API quá nhiều lần, đợi vài phút rồi thử lại"


async def own_connection(session, principal, connection_id) -> SupplierConnection:
    conn = await session.get(SupplierConnection, connection_id)
    if (
        conn is None or conn.partner_id != principal.partner.id
        or conn.provider_code not in (CUSTOM, MAIN_SHOP) or not conn.api_key_encrypted
    ):
        raise HTTPException(404, "Không tìm thấy kết nối")
    return conn


def _log(session, principal, action: str, conn: SupplierConnection, **details) -> None:
    session.add(AuditLog(
        actor=principal.account.username, action=action, entity_type="supplier_connection",
        entity_id=conn.id, details=details,
    ))


async def _pull(conn: SupplierConnection):
    async with jobs.supplier_client(
        conn.provider_code, decrypt_secret(conn.api_key_encrypted), conn.base_url
    ) as client:
        return await client.balance(), await client.products()


async def _sync(session, conn: SupplierConnection) -> None:
    balance, products = await _pull(conn)
    await jobs.apply_supplier_snapshot(session, conn, products, balance)


async def _linked(session, principal) -> tuple[User | None, int]:
    user = await session.scalar(
        select(User)
        .join(PartnerShopLink, PartnerShopLink.user_id == User.id)
        .where(PartnerShopLink.partner_id == principal.partner.id)
    )
    return user, await shop.wallet_balance(session, user.id) if user else 0


# ---------- trang ----------
@router.get("/nguon-api")
async def sources(request: Request, principal: Principal, session: Session):
    main = await shop.ensure_main_shop(session, principal.partner)
    await session.commit()
    conns = list(
        await session.scalars(
            select(SupplierConnection)
            .where(
                SupplierConnection.partner_id == principal.partner.id,
                SupplierConnection.provider_code == CUSTOM,
                SupplierConnection.api_key_encrypted.is_not(None),  # đã xoá thì không còn khoá
            )
            .order_by(SupplierConnection.created_at)
        )
    )
    selling = dict(
        (
            await session.execute(
                select(SupplierProduct.supplier_id, func.count(SupplierProduct.id))
                .where(
                    SupplierProduct.product_id.is_not(None),
                    SupplierProduct.supplier_id.in_([main.id, *(c.id for c in conns)]),
                )
                .group_by(SupplierProduct.supplier_id)
            )
        ).all()
    )
    user, wallet = await _linked(session, principal)
    return page(
        request, principal, "nguon.html", "Nguồn API", "nguon-api",
        main=main, conns=conns, selling=selling, tele=user, wallet=wallet,
        full=len(conns) >= MAX_SOURCES,
    )


@router.get("/nguon-api/{connection_id}")
async def source_goods(
    connection_id: uuid.UUID,
    request: Request,
    principal: Principal,
    session: Session,
    q: Annotated[str, Query(max_length=120)] = "",
    loc: Annotated[str, Query(max_length=10)] = "",
):
    conn = await own_connection(session, principal, connection_id)
    if conn.provider_code == MAIN_SHOP and not jobs._recently_checked(conn.balance_checked_at):
        await _sync(session, conn)  # đọc trong máy, không gọi mạng
        await session.commit()
    linked = {
        m.external_product_id: (m, p)
        for m, p in await session.execute(
            select(SupplierProduct, Product)
            .join(Product, Product.id == SupplierProduct.product_id)
            .where(
                SupplierProduct.supplier_id == conn.id,
                Product.partner_id == principal.partner.id,
            )
        )
    }
    loc = loc if loc in FILTERS else ""
    needle, items = q.strip().lower(), []
    for row in conn.catalog_snapshot or []:
        pair = linked.get(str(row.get("id")))
        stock = int(row.get("stock") or 0)
        if (
            (needle and needle not in str(row.get("name", "")).lower())
            or (loc == "con" and stock < 1) or (loc == "chua" and pair) or (loc == "da" and not pair)
        ):
            continue
        items.append({
            "id": str(row.get("id")), "name": row.get("name"), "price": int(row.get("price") or 0),
            "stock": stock, "m": pair[0] if pair else None, "p": pair[1] if pair else None,
        })
    mine = list(
        await session.scalars(
            select(Product)
            .where(
                Product.partner_id == principal.partner.id,
                Product.product_type == ProductType.AUTO_STOCK,
                Product.status != ProductStatus.ARCHIVED,
            )
            .order_by(Product.name)
        )
    )
    user, wallet = await _linked(session, principal)
    return page(
        request, principal, "nguon_hang.html", conn.display_name, "nguon-api",
        c=conn, is_main=conn.provider_code == MAIN_SHOP, items=items[:500], n_found=len(items),
        total=len(conn.catalog_snapshot or []), q=q, loc=loc, FILTERS=FILTERS, mine=mine,
        categories=await own_categories(session, principal), tele=user, wallet=wallet,
    )


# ---------- API riêng ----------
@router.post("/nguon-api/them")
async def add_source(
    principal: Checked,
    session: Session,
    display_name: Annotated[str, Form(max_length=80)] = "",
    base_url: Annotated[str, Form(max_length=300)] = "",
    api_key: Annotated[str, Form(max_length=300)] = "",
):
    name, key = display_name.strip(), api_key.strip()
    if not name:
        return go(HOME, loi="Nhập tên để dễ nhận ra API này")
    if not 8 <= len(key) <= 256 or not key.isascii() or not key.isprintable() or " " in key:
        return go(HOME, loi="Khoá API không đúng định dạng")
    try:
        url = check_url(base_url)
    except UnsafeAddress as exc:
        return go(HOME, loi=str(exc))
    count = await session.scalar(
        select(func.count(SupplierConnection.id)).where(
            SupplierConnection.partner_id == principal.partner.id,
            SupplierConnection.provider_code == CUSTOM,
            SupplierConnection.api_key_encrypted.is_not(None),
        )
    )
    if count >= MAX_SOURCES:
        return go(HOME, loi=f"Mỗi tài khoản tối đa {MAX_SOURCES} API")
    if not _may_call(principal.partner.id):
        return go(HOME, loi=SLOW)
    conn = SupplierConnection(
        store_id=principal.partner.store_id, partner_id=principal.partner.id, provider_code=CUSTOM,
        display_name=name, base_url=url, api_key_encrypted=encrypt_secret(key), is_enabled=True,
        catalog_snapshot=[],
    )
    try:
        balance, products = await _pull(conn)  # chỉ lưu API đã gọi được
    except SupplierAPIError as exc:
        return go(HOME, loi=f"Chưa thêm được: {exc}")
    session.add(conn)
    await session.flush()
    await jobs.apply_supplier_snapshot(session, conn, products, balance)
    _log(session, principal, "PARTNER_API_ADDED", conn, base_url=url)
    await session.commit()
    return go(f"{HOME}/{conn.id}", ok=f"Kết nối được, có {len(products)} sản phẩm. Chọn món để bán")


@router.post("/nguon-api/{connection_id}/kiem-tra")
async def test_source(connection_id: uuid.UUID, principal: Checked, session: Session):
    """Kiểm tra kết nối và lấy lại danh sách hàng."""
    conn = await own_connection(session, principal, connection_id)
    back = f"{HOME}/{conn.id}"
    if not _may_call(principal.partner.id):
        return go(back, loi=SLOW)
    try:
        await _sync(session, conn)
    except SupplierAPIError as exc:
        await session.rollback()
        return go(back, loi=str(exc))
    text = f"{conn.balance_vnd:,}đ".replace(",", ".")
    await session.commit()
    return go(back, ok=f"Kết nối tốt, số dư {text}. Đã cập nhật danh sách hàng")


@router.post("/nguon-api/{connection_id}/bat-tat")
async def toggle_source(connection_id: uuid.UUID, principal: Checked, session: Session):
    conn = await own_connection(session, principal, connection_id)
    conn.is_enabled = not conn.is_enabled
    _log(session, principal, "PARTNER_API_TOGGLED", conn, enabled=conn.is_enabled)
    done = "Đã bật" if conn.is_enabled else "Đã tắt"
    name = conn.display_name
    await session.commit()
    return go(HOME, ok=f"{done} {name}")


@router.post("/nguon-api/{connection_id}/xoa")
async def delete_source(connection_id: uuid.UUID, principal: Checked, session: Session):
    conn = await own_connection(session, principal, connection_id)
    if conn.provider_code == MAIN_SHOP:
        return go(HOME, loi="Shop chính luôn có sẵn, không xoá được. Bạn có thể tắt đi")
    if await session.scalar(
        select(SupplierOrder.id)
        .where(SupplierOrder.supplier_id == conn.id, SupplierOrder.status.in_(OPEN_JOBS))
        .limit(1)
    ):
        return go(HOME, loi="Còn đơn đang lấy hàng ở API này. Xử lý xong ở mục Đơn hàng rồi xoá")
    _log(session, principal, "PARTNER_API_DELETED", conn, name=conn.display_name)
    used = await session.scalar(
        select(SupplierOrder.id).where(SupplierOrder.supplier_id == conn.id).limit(1)
    )
    for mapping in list(
        await session.scalars(select(SupplierProduct).where(SupplierProduct.supplier_id == conn.id))
    ):
        await _detach_mapping(session, mapping)
    if used:  # đơn cũ còn trỏ tới: giữ dòng để tra, xoá khoá và địa chỉ
        conn.is_enabled, conn.api_key_encrypted, conn.base_url = False, None, None
        conn.catalog_snapshot = []
    else:
        await session.delete(conn)
    await session.commit()
    return go(HOME, ok="Đã xoá API. Sản phẩm vẫn giữ, tạm hết hàng tới khi chọn chỗ lấy khác")


# ---------- chọn hàng ----------
def _row(conn: SupplierConnection, external_id: str) -> dict | None:
    return next(
        (r for r in conn.catalog_snapshot or [] if str(r.get("id")) == external_id), None
    )


def _fill(mapping: SupplierProduct, product: Product, row: dict, markup: int) -> None:
    mapping.product_id = product.id
    mapping.external_name = str(row["name"])[:255]
    mapping.supplier_price_vnd = int(row["price"])
    mapping.supplier_stock = int(row["stock"])
    mapping.pricing_mode = SupplierPricingMode.FIXED
    mapping.markup_value = markup
    mapping.is_enabled = True
    mapping.last_restock_notified_at = None
    mapping.checked_at = datetime.now(UTC)


@router.post("/nguon-api/{connection_id}/ban")
async def sell(
    connection_id: uuid.UUID,
    principal: Checked,
    session: Session,
    ids: Annotated[list[str], Form()],
    markup_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)],
    category_id: Annotated[str, Form(max_length=36)] = "",
    new_category: Annotated[str, Form(max_length=255)] = "",
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    bao_khach: Annotated[bool, Form()] = False,
):
    """Tạo sản phẩm bán ngay cho các món đã chọn: giá bán = giá lấy hàng + tiền lãi."""
    conn = await own_connection(session, principal, connection_id)
    back = f"{HOME}/{conn.id}"
    ids = list(dict.fromkeys(ids))
    if not 0 < len(ids) <= MAX_PICK:
        return go(back, loi=f"Chọn từ 1 đến {MAX_PICK} món")
    if new_category.strip():
        try:
            icon = normalize_catalog_icon(icon_emoji)
        except ValueError as exc:
            return go(back, loi=str(exc))
        category = Category(
            store_id=principal.partner.store_id, partner_id=principal.partner.id,
            name=new_category.strip(), icon_emoji=icon,
            slug=await unique_partner_slug(session, principal.partner.id, new_category),
            is_active=True,
        )
        session.add(category)
        await session.flush()
    else:
        try:
            category = await session.get(Category, uuid.UUID(category_id))
        except ValueError:
            category = None
        if category is None or category.partner_id != principal.partner.id:
            return go(back, loi="Chọn danh mục hoặc nhập tên danh mục mới")
    made = 0
    for external_id in ids:
        row = _row(conn, external_id)
        if row is None:
            continue
        try:
            mapping = await _free_mapping(session, conn.id, external_id)
        except HTTPException:  # món này đang bán rồi
            continue
        now = datetime.now(UTC)
        product = Product(
            store_id=principal.partner.store_id, partner_id=principal.partner.id,
            category_id=category.id, product_type=ProductType.AUTO_STOCK,
            name=str(row["name"])[:255], description=str(row.get("description") or "")[:5000],
            icon_emoji=category.icon_emoji, price_vnd=int(row["price"]) + markup_vnd,
            cost_price_vnd=int(row["price"]), status=ProductStatus.ACTIVE, is_available=True,
            show_stock_stats=True,
            # không nhắn khách: coi như đã báo, để lần sửa sau cũng không tự nhắn
            first_published_at=None if bao_khach else now,
        )
        session.add(product)
        await session.flush()
        _fill(mapping, product, row, markup_vnd)
        mapping.notify_on_restock = bao_khach
        await session.flush()
        if bao_khach:
            await announce_new_product_if_ready(
                session, product=product, created_by=principal.account.username
            )
        made += 1
    if not made:
        await session.rollback()
        return go(back, loi="Các món này đang bán rồi hoặc không còn trong danh sách")
    _log(session, principal, "PARTNER_GOODS_ADDED", conn, count=made)
    await session.commit()
    return go(back, ok=f"Đã đưa {made} món lên bán")


@router.post("/nguon-api/{connection_id}/lien-ket")
async def link_existing(
    connection_id: uuid.UUID,
    principal: Checked,
    session: Session,
    external_id: Annotated[str, Form(max_length=255)],
    product_id: Annotated[uuid.UUID, Form()],
    markup_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)],
):
    """Sản phẩm đã có của CTV lấy hàng từ món này (thêm chỗ lấy hàng dự phòng nếu đã có)."""
    conn = await own_connection(session, principal, connection_id)
    product = await own_product(session, principal, product_id)
    back = f"{HOME}/{conn.id}"
    row = _row(conn, external_id)
    if row is None or product.product_type != ProductType.AUTO_STOCK:
        return go(back, loi="Món này không còn trong danh sách, bấm Cập nhật rồi thử lại")
    if why := await auto_buy_blocker(session, product, conn):
        return go(back, loi=(
            "API này đang tắt" if "kết nối" in why
            else "Sản phẩm còn hàng trong kho, bán hết rồi mới liên kết"
        ))
    others = (await links_of(session, [product.id])).get(product.id, [])
    try:
        mapping = await _free_mapping(session, conn.id, external_id)
    except HTTPException:
        return go(back, loi="Món này đang bán rồi")
    _fill(mapping, product, row, markup_vnd)
    mapping.priority = max((m.priority for m, _ in others), default=0) + 1
    for other, _ in others:  # một sản phẩm một mức lãi, dù lấy hàng ở đâu
        other.pricing_mode, other.markup_value = SupplierPricingMode.FIXED, markup_vnd
    await session.flush()
    await jobs.reprice_from_sources(session, product, mapping)
    _log(session, principal, "PARTNER_GOODS_LINKED", conn, product_id=str(product.id))
    await session.commit()
    return go(back, ok="Đã liên kết")


@router.post("/nguon-api/{connection_id}/huy/{mapping_id}")
async def unlink_goods(
    connection_id: uuid.UUID, mapping_id: uuid.UUID, principal: Checked, session: Session
):
    conn = await own_connection(session, principal, connection_id)
    mapping = await session.get(SupplierProduct, mapping_id)
    if mapping is None or mapping.supplier_id != conn.id or mapping.product_id is None:
        raise HTTPException(404, "Không tìm thấy liên kết")
    product = await own_product(session, principal, mapping.product_id)
    if await session.scalar(
        select(SupplierOrder.id)
        .where(
            SupplierOrder.supplier_product_id == mapping.id, SupplierOrder.status.in_(OPEN_JOBS)
        )
        .limit(1)
    ):
        return go(f"{HOME}/{conn.id}", loi="Món này còn đơn đang lấy hàng, đợi xong rồi bỏ")
    await _detach_mapping(session, mapping)
    if rest := (await links_of(session, [product.id])).get(product.id):
        await jobs.reprice_from_sources(session, product, rest[0][0])
    _log(session, principal, "PARTNER_GOODS_UNLINKED", conn, product_id=str(product.id))
    await session.commit()
    return go(f"{HOME}/{conn.id}", ok="Đã bỏ liên kết, sản phẩm vẫn còn ở mục Sản phẩm")


# ---------- liên kết Telegram ----------
@router.post("/telegram/lien-ket")
async def telegram_link(request: Request, principal: Checked, session: Session):
    _, bot = await get_default_context(session)
    username = bot.telegram_username
    if not username or not bot.is_enabled:
        return go(HOME, loi="Bot của Shop chính đang tạm ngưng, thử lại sau")
    try:
        code = await shop.new_link_code(session, principal.partner.id)
    except shop.LinkError as exc:
        await session.rollback()
        return go(HOME, loi=str(exc))
    await session.commit()
    return page(  # hiện thẳng, không để mã trong địa chỉ trang
        request, principal, "lien_ket.html", "Liên kết Telegram", "nguon-api",
        url=f"https://t.me/{username}?start=lk_{code}", bot=username,
        minutes=int(shop.CODE_LIFE.total_seconds() // 60),
    )


@router.post("/telegram/huy")
async def telegram_unlink(principal: Checked, session: Session):
    had = await shop.unlink(session, principal.partner.id, principal.account.username)
    await session.commit()
    return go(HOME, ok="Đã huỷ liên kết Telegram" if had else "Chưa liên kết Telegram")


# ---------- đơn chờ xử lý ----------
async def _own_review(session, principal, order_id) -> tuple[SupplierOrder, SupplierConnection]:
    row = (
        await session.execute(
            select(SupplierOrder, SupplierConnection)
            .join(Order, Order.id == SupplierOrder.order_id)
            .join(SupplierConnection, SupplierConnection.id == SupplierOrder.supplier_id)
            .where(
                Order.id == order_id,
                Order.partner_id == principal.partner.id,
                SupplierConnection.partner_id == principal.partner.id,
                SupplierOrder.status == SupplierOrderStatus.REVIEW,
            )
        )
    ).first()
    if row is None:
        raise HTTPException(404, "Đơn này không còn chờ xử lý")
    return row[0], row[1]


ORDERS = "/partner/orders"


@router.post("/orders/{order_id}/ma-don")
async def deliver_by_code(
    order_id: uuid.UUID,
    principal: Checked,
    session: Session,
    code: Annotated[str, Form(max_length=64)] = "",
):
    """API riêng: hàng đã có bên đó, tra theo mã đơn rồi bot giao cho khách."""
    _, conn = await _own_review(session, principal, order_id)
    if conn.provider_code != CUSTOM:
        return go(ORDERS, loi="Đơn lấy ở Shop chính tự chốt kết quả, bạn không cần nhập mã")
    code = code.strip()
    await session.rollback()  # recover_review_order dùng phiên riêng
    if not _may_call(principal.partner.id):
        return go(ORDERS, loi=SLOW)
    try:
        await jobs.recover_review_order(order_id, code, principal.account.username)
    except jobs.RecoverError as exc:
        text = str(exc)
        if "không lấy được đơn" in text.lower() and exc.__cause__ is not None:
            text = str(exc.__cause__)
        elif "nguồn" in text.lower():
            text = "Mã đơn này không dùng được, kiểm tra lại mã"
        return go(ORDERS, loi=text)
    return go(ORDERS, ok="Đã lấy hàng, bot đang giao cho khách")


@router.post("/orders/{order_id}/da-gui")
async def sent_by_hand(order_id: uuid.UUID, principal: Checked, session: Session):
    await _own_review(session, principal, order_id)
    await session.rollback()
    try:
        await jobs.mark_review_sent_manually(order_id, principal.account.username)
    except jobs.RecoverError:
        return go(ORDERS, loi="Đơn này không còn chờ xử lý")
    return go(ORDERS, ok="Đã ghi nhận bạn tự gửi hàng")


@router.post("/orders/{order_id}/hoan-tien")
async def refund_review(order_id: uuid.UUID, principal: Checked, session: Session):
    job, conn = await _own_review(session, principal, order_id)
    if conn.provider_code != CUSTOM:
        return go(ORDERS, loi="Đơn lấy ở Shop chính tự chốt kết quả, chờ thêm vài phút")
    job_id = job.id
    session.add(AuditLog(
        actor=principal.account.username, action="PARTNER_ORDER_REFUNDED", entity_type="order",
        entity_id=order_id, details={},
    ))
    await session.commit()
    if await jobs.reopen_review(job_id, order_id) is None:
        return go(ORDERS, loi="Đơn này không còn chờ xử lý")
    await jobs._refund_definite_failure(job_id, "CTV hoàn tiền cho khách")
    return go(ORDERS, ok="Đã hoàn tiền vào ví của khách")
