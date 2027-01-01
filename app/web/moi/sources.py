"""Nguồn API: thẻ từng nguồn + chi tiết (Đã liên kết / Hàng của nguồn / Đơn đã mua / Kết nối).

Đồng bộ, tự mua, liên kết, tạo nhanh, lưu khoá API gọi lại đúng hàm của web cũ
(app/web/suppliers.py).
Viết mới chỉ phần sửa Tên nguồn (display_name) và Địa chỉ nguồn (base_url).
"""

import ipaddress
import re
import uuid
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from fastapi import Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import ext
from app.core.security import encrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierProduct,
)
from app.services.admin_overview import low_balance_of, supplier_balance_state
from app.services.safe_http import check_url
from app.services.supplier_api import SupplierAPIError
from app.services.supplier_orders import active_supplier_product, supplier_client
from app.services.tenancy import get_or_create_default_store
from app.web import suppliers as old
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.orders import go

Session = Annotated[AsyncSession, Depends(get_session)]

SLUG = {code: slug for slug, (code, _, _) in old.PROVIDERS.items()}
# dịch vụ riêng tìm nguồn theo kiểu: mỗi kiểu chỉ một nguồn
SINGLE = {k.code for k in ext.kinds().values() if k.single}
DEFAULT_URL = {k.code: k.base_url for k in ext.kinds().values() if k.base_url}
NEED_URL = "Nhập địa chỉ API của nguồn, dạng https://tên-miền/api/v1"
STATE_PILL = {
    "ok": ("ok", "Kết nối tốt"),
    "low": ("ok", "Kết nối tốt"),
    "stale": ("warn", "Chưa cập nhật / lỗi"),
    "off": ("idle", "Đang tắt"),
    "no_key": ("warn", "Thiếu khoá API"),
}
BUY_STATUS = {
    SupplierOrderStatus.COMPLETED: ("ok", "Đã nhận hàng"),
    SupplierOrderStatus.PENDING: ("warn", "Đang mua"),
    SupplierOrderStatus.CALLING: ("warn", "Đang mua"),
    SupplierOrderStatus.REVIEW: ("bad", "Cần kiểm tra"),
    SupplierOrderStatus.OUT_OF_STOCK: ("idle", "Nguồn hết hàng"),
}
CATALOG_FILTER = {"chua": "Chưa liên kết", "da": "Đã liên kết", "con": "Còn hàng"}


def clean_base_url(value: str) -> str | None:
    """Rỗng = dùng địa chỉ viết sẵn trong code. Chỉ nhận https://tên-miền/…

    Khoá API được gửi tới địa chỉ này nên chỉ nhận https, không kèm tài khoản hay tham số.
    """
    value = value.strip().rstrip("/")
    if not value:
        return None
    parts = urlsplit(value)
    if (
        len(value) > 255
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Địa chỉ nguồn phải có dạng https://tên-miền/…")
    host = parts.hostname
    try:
        local_ip = not ipaddress.ip_address(host).is_global
    except ValueError:
        local_ip = False
    if local_ip or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("Địa chỉ nguồn phải là tên miền công khai")
    return value


def balance_view(conn: SupplierConnection) -> dict:
    if conn.balance_vnd is None:
        return {"cls": "", "note": "Chưa có số dư"}
    limit = low_balance_of(conn)
    if conn.balance_vnd <= 0:
        if not limit:
            return {"cls": "", "note": "Đã hết tiền · tắt báo"}
        return {"cls": "bad", "note": "Đã hết tiền"}
    if conn.balance_vnd < limit:
        return {"cls": "warn", "note": f"Sắp hết · dưới {limit:,}đ".replace(",", ".")}
    return {"cls": "", "note": "Số dư"}


def with_msg(back: str, key: str, text: str) -> str:
    target, _, frag = back.partition("#")
    sep = "&" if "?" in target else "?"
    return f"{target}{sep}{key}={quote(str(text))}" + (f"#{frag}" if frag else "")


async def run_old(back: str, action, ok: str = "") -> RedirectResponse:
    """Gọi hàm web cũ; lỗi (HTTPException hoặc ?error=) thành ?loi=, còn lại ?ok=."""
    try:
        response = await action()
    except HTTPException as exc:
        return go(with_msg(back, "loi", exc.detail))
    query = parse_qs(urlsplit(response.headers.get("location", "")).query)
    if "error" in query:
        return go(with_msg(back, "loi", query["error"][0]))
    return go(with_msg(back, "ok", ok or query.get("notice", ["Đã lưu"])[0]))


async def get_conn(session: AsyncSession, connection_id: uuid.UUID) -> SupplierConnection:
    conn = await session.get(SupplierConnection, connection_id)
    store = await get_or_create_default_store(session)
    # hàm web cũ tìm nguồn theo mã nhà cung cấp trong cửa hàng chính: chỉ mở đúng nguồn đó
    if conn is None or conn.provider_code not in SLUG or conn.store_id != store.id or conn.partner_id:
        raise HTTPException(404, "Không tìm thấy nguồn")
    old.PINNED_CONNECTION.set(conn.id)  # hàm web cũ gọi sau trong request này dùng đúng nguồn này
    return conn


@router.get("/nguon-api")
async def sources_page(request: Request, identity: Owner, session: Session):
    now = datetime.now(UTC)
    store = await get_or_create_default_store(session)
    conns = list(
        await session.scalars(
            select(SupplierConnection)
            .where(
                SupplierConnection.store_id == store.id, SupplierConnection.partner_id.is_(None)
            )
            .order_by(SupplierConnection.display_name)
        )
    )
    rows = (
        await session.execute(
            select(SupplierProduct.supplier_id, SupplierProduct.supplier_stock, Product.status)
            .join(Product, Product.id == SupplierProduct.product_id)
        )
    ).all()
    errors = dict(
        (
            await session.execute(
                select(SupplierOrder.supplier_id, func.count(SupplierOrder.id))
                .where(
                    SupplierOrder.status == SupplierOrderStatus.REVIEW,
                    SupplierOrder.supplier_id.in_([c.id for c in conns]),
                )
                .group_by(SupplierOrder.supplier_id)
            )
        ).all()
    )
    cards = []
    for c in conns:
        state = supplier_balance_state(c, now)
        cards.append(
            {
                "c": c,
                "pill": STATE_PILL.get(state.key, ("warn", state.label)),
                "bal": balance_view(c),
                "linked": sum(r.supplier_id == c.id for r in rows),
                "instock": sum(
                    r.supplier_id == c.id
                    and r.status == ProductStatus.ACTIVE
                    and r.supplier_stock > 0
                    for r in rows
                ),
                "errors": errors.get(c.id, 0),
            }
        )
    empty = sum(c.balance_vnd is not None and c.balance_vnd <= 0 for c in conns)
    low = sum(c.balance_vnd is not None and 0 < c.balance_vnd < low_balance_of(c) for c in conns)
    return await render(
        request,
        session,
        identity,
        "nguon_api.html",
        title="Nguồn API",
        section="nguon-api",
        cards=cards,
        n_empty=empty,
        n_low=low,
        n_errors=sum(errors.values()),
        DEFAULT_URL=DEFAULT_URL,
        kinds=[
            (code, name)
            for code, name, _ in old.PROVIDERS.values()
            if code not in SINGLE or all(c.provider_code != code for c in conns)
        ],
    )


async def probe(code: str, key: str, base_url: str | None) -> int:
    async with supplier_client(code, key, base_url) as client:
        return await client.balance()


def source_url(kind: str, value: str) -> str | None:
    """Kiểu API không có địa chỉ sẵn: bắt buộc nhập, và phải là địa chỉ mà client chịu gọi."""
    url = clean_base_url(value)
    if kind in DEFAULT_URL:
        return url
    if url is None:
        raise ValueError(NEED_URL)
    return check_url(url)


def check_new_source(kind: str, key: str, base_url: str) -> tuple[str, str, str | None]:
    """Kiểm tra dữ liệu Thêm nguồn; sai thì ValueError với câu báo cho người dùng."""
    found = next((v for v in old.PROVIDERS.values() if v[0] == kind), None)
    if found is None:
        raise ValueError("Kiểu API không có sẵn")
    key = key.strip()
    if not key.startswith(found[2]) or not 20 <= len(key) <= 256:
        need = f" (phải bắt đầu bằng {found[2]})" if found[2] else ""
        raise ValueError(f"Khoá API không đúng định dạng{need}")
    url = source_url(kind, base_url)
    return kind, key, url


@router.post("/nguon-api/kiem-tra")
async def test_new_source(
    identity: Checked,
    kind: Annotated[str, Form(max_length=40)],
    api_key: Annotated[str, Form(max_length=300)],
    base_url: Annotated[str, Form(max_length=300)] = "",
):
    try:
        code, key, url = check_new_source(kind, api_key, base_url)
        balance = await probe(code, key, url)
    except (ValueError, SupplierAPIError, httpx.HTTPError) as exc:
        return JSONResponse({"ok": False, "text": str(exc) or "Không kết nối được"})
    text = f"Kết nối được · số dư {balance:,}đ".replace(",", ".")
    return JSONResponse({"ok": True, "text": text})


@router.post("/nguon-api/them")
async def add_source(
    identity: Checked,
    session: Session,
    display_name: Annotated[str, Form(min_length=1, max_length=255)],
    kind: Annotated[str, Form(max_length=40)],
    api_key: Annotated[str, Form(max_length=300)],
    base_url: Annotated[str, Form(max_length=300)] = "",
):
    store = await get_or_create_default_store(session)
    try:
        code, key, url = check_new_source(kind, api_key, base_url)
        if code in SINGLE and await session.scalar(
            select(SupplierConnection.id).where(
                SupplierConnection.store_id == store.id,
                SupplierConnection.provider_code == code,
                SupplierConnection.partner_id.is_(None),
            )
        ):
            raise ValueError("Kiểu API này chỉ có một nguồn; sửa nguồn đang có thay vì thêm")
        balance = await probe(code, key, url)  # chỉ lưu nguồn đã kết nối được
    except (ValueError, SupplierAPIError, httpx.HTTPError) as exc:
        return go(with_msg(f"{P}/nguon-api", "loi", str(exc) or "Không kết nối được"))
    conn = SupplierConnection(
        store_id=store.id, provider_code=code, display_name=display_name.strip(), base_url=url,
        api_key_encrypted=encrypt_secret(key), is_enabled=True, balance_vnd=balance,
        catalog_snapshot=[],
    )
    session.add(conn)
    await session.flush()
    session.add(AuditLog(
        actor=identity.username, action="SUPPLIER_CONNECTION_CREATED",
        entity_type="supplier_connection", entity_id=conn.id,
        details={"provider": code, "base_url": url},
    ))
    await session.commit()
    old.PINNED_CONNECTION.set(conn.id)
    return await run_old(
        f"{P}/nguon-api/{conn.id}/hang",
        lambda: old.sync_supplier(SLUG[code], identity.username, session),
        "Đã thêm nguồn và lấy danh sách hàng",
    )


async def _detail(request, identity, session, connection_id, tab, **extra):
    conn = await get_conn(session, connection_id)
    state = supplier_balance_state(conn, datetime.now(UTC))
    n_linked = await session.scalar(
        select(func.count(SupplierProduct.id)).where(
            SupplierProduct.supplier_id == conn.id, SupplierProduct.product_id.is_not(None)
        )
    )
    n_orders = await session.scalar(
        select(func.count(SupplierOrder.id)).where(SupplierOrder.supplier_id == conn.id)
    )
    return await render(
        request,
        session,
        identity,
        "nguon_chi_tiet.html",
        title=conn.display_name,
        section="nguon-api",
        c=conn,
        slug=SLUG[conn.provider_code],
        tab=tab,
        state_label=STATE_PILL.get(state.key, ("", state.label))[1],
        n_linked=n_linked,
        n_orders=n_orders,
        base=f"{P}/nguon-api/{conn.id}",
        **extra,
    )


@router.get("/nguon-api/{connection_id}")
async def linked_tab(connection_id: uuid.UUID, request: Request, identity: Owner, session: Session):
    await get_conn(session, connection_id)
    rows = (
        await session.execute(
            select(SupplierProduct, Product, Category)
            .join(Product, Product.id == SupplierProduct.product_id)
            .outerjoin(Category, Category.id == Product.category_id)
            .where(SupplierProduct.supplier_id == connection_id)
            .order_by(Product.name)
        )
    ).all()
    n_src = dict(  # sản phẩm lấy hàng từ mấy nguồn
        (
            await session.execute(
                select(SupplierProduct.product_id, func.count(SupplierProduct.id))
                .where(SupplierProduct.product_id.in_([p.id for _, p, _ in rows]))
                .group_by(SupplierProduct.product_id)
            )
        ).all()
    )
    linked = []
    conn = await get_conn(session, connection_id)
    for m, p, c in rows:
        many = n_src.get(p.id, 1) > 1
        using = await active_supplier_product(session, p.id) if many else None
        linked.append({
            "m": m,
            "p": p,
            "c": c,
            "lai": p.price_vnd - m.supplier_price_vnd,
            "manual": p.product_type != ProductType.AUTO_STOCK,
            # món giao tay còn bật Tự mua thì có nút tắt, để đổi được sang giao tự động
            "service": ext.service_item(conn.provider_code, m.external_product_id) is not None
            or not ext.kind(conn.provider_code).stock,
            "n_src": n_src.get(p.id, 1),
            "using": bool(using and using.id == m.id),
        })
    taken = {x["m"].external_product_id for x in linked}
    choices = [  # món còn trống của cùng nguồn để Đổi liên kết
        {"id": str(r.get("id")), "name": r.get("name"), "price": int(r.get("price") or 0),
         "stock": int(r.get("stock") or 0)}
        for r in conn.catalog_snapshot or []
        if isinstance(r, dict) and str(r.get("id")) not in taken
    ]
    return await _detail(
        request, identity, session, connection_id, "lien-ket", linked=linked, choices=choices,
        can_relink=ext.kind(conn.provider_code).linkable,
    )


@router.get("/nguon-api/{connection_id}/hang")
async def catalog_tab(
    connection_id: uuid.UUID,
    request: Request,
    identity: Owner,
    session: Session,
    q: Annotated[str, Query(max_length=120)] = "",
    loc: Annotated[str, Query(max_length=10)] = "",
):
    conn = await get_conn(session, connection_id)
    mapped = {
        m.external_product_id: m
        for m in await session.scalars(
            select(SupplierProduct).where(
                SupplierProduct.supplier_id == conn.id, SupplierProduct.product_id.is_not(None)
            )
        )
    }
    text = q.strip().lower()
    items = []
    for row in conn.catalog_snapshot or []:
        mapping = mapped.get(str(row.get("id")))
        stock = int(row.get("stock") or 0)
        if text and text not in str(row.get("name", "")).lower():
            continue
        if (
            (loc == "chua" and mapping)
            or (loc == "da" and not mapping)
            or (loc == "con" and stock < 1)
        ):
            continue
        items.append({"r": row, "m": mapping, "stock": stock, "price": int(row.get("price") or 0)})
    sources_of: dict = {}  # sản phẩm → nguồn đang lấy hàng
    for product_id, supplier_id in await session.execute(
        select(SupplierProduct.product_id, SupplierProduct.supplier_id).where(
            SupplierProduct.product_id.is_not(None)
        )
    ):
        sources_of.setdefault(product_id, set()).add(supplier_id)
    # hàng tự giao lấy được từ nhiều nguồn, cả nhiều món cùng nguồn (bot mua theo thứ tự ưu tiên);
    # hàng giao tay chỉ một nguồn
    products = [
        p
        for p in await session.scalars(
            select(Product)
            .options(selectinload(Product.category))
            .where(
                Product.store_id == conn.store_id,
                Product.partner_id.is_(None),
                Product.status != ProductStatus.ARCHIVED,
                Product.product_type.in_([ProductType.AUTO_STOCK, ProductType.MANUAL_SERVICE]),
                *ext.not_stock_kinds(Product.id),
            )
            .order_by(Product.name)
        )
        if p.id not in sources_of
        or (p.product_type == ProductType.AUTO_STOCK
            and ext.kind(conn.provider_code).stock)
    ]
    categories = list(
        await session.scalars(
            select(Category)
            .where(
                Category.store_id == conn.store_id,
                Category.partner_id.is_(None),
                Category.is_active.is_(True),
            )
            .order_by(Category.sort_order, Category.name)
        )
    )
    return await _detail(
        request,
        identity,
        session,
        connection_id,
        "hang",
        items=items,
        total=len(conn.catalog_snapshot or []),
        q=q,
        loc=loc if loc in CATALOG_FILTER else "",
        CATALOG_FILTER=CATALOG_FILTER,
        products=products,
        n_sources={p.id: len(sources_of.get(p.id, ())) for p in products},
        categories=categories,
        can_link=ext.kind(conn.provider_code).linkable,
    )


@router.get("/nguon-api/{connection_id}/don")
async def orders_tab(connection_id: uuid.UUID, request: Request, identity: Owner, session: Session):
    await get_conn(session, connection_id)
    rows = (
        await session.execute(
            select(SupplierOrder, Order.order_code, SupplierProduct.external_name)
            .join(Order, Order.id == SupplierOrder.order_id)
            .join(SupplierProduct, SupplierProduct.id == SupplierOrder.supplier_product_id)
            .where(SupplierOrder.supplier_id == connection_id)
            .order_by(SupplierOrder.created_at.desc())
            .limit(200)  # shortcut: 200 đơn mới nhất, thêm trang khi một nguồn có nhiều hơn
        )
    ).all()
    buys = [
        {"o": o, "code": code, "name": name, "st": BUY_STATUS.get(o.status, ("idle", o.status))}
        for o, code, name in rows
    ]
    return await _detail(request, identity, session, connection_id, "don", buys=buys)


@router.get("/nguon-api/{connection_id}/ket-noi")
async def connection_tab(
    connection_id: uuid.UUID, request: Request, identity: Owner, session: Session
):
    conn = await get_conn(session, connection_id)
    ipv4, ipv6, ip_checked = await old.public_egress_ip()
    panel = ext.kind(conn.provider_code).panel
    extra = await panel(conn) if panel and conn.api_key_encrypted else None
    return await _detail(
        request,
        identity,
        session,
        connection_id,
        "ket-noi",
        default_url=DEFAULT_URL.get(conn.provider_code, ""),
        low_balance=low_balance_of(conn),
        ipv4=ipv4,
        ipv6=ipv6,
        ip_checked=ip_checked,
        extra=extra,
    )


# ---------- thao tác ----------
@router.post("/nguon-api/{connection_id}/dong-bo")
async def sync(connection_id: uuid.UUID, identity: Checked, session: Session):
    conn = await get_conn(session, connection_id)
    return await run_old(
        f"{P}/nguon-api/{conn.id}",
        lambda: old.sync_supplier(SLUG[conn.provider_code], identity.username, session),
    )


async def _mapping(session, connection_id, mapping_id) -> SupplierProduct:
    await get_conn(session, connection_id)  # chỉ nguồn của chủ shop
    mapping = await session.get(SupplierProduct, mapping_id)
    if mapping is None or mapping.supplier_id != connection_id:
        raise HTTPException(404, "Không tìm thấy liên kết")
    return mapping


@router.post("/nguon-api/{connection_id}/tu-mua/{mapping_id}")
async def toggle_auto_buy(
    connection_id: uuid.UUID, mapping_id: uuid.UUID, identity: Checked, session: Session
):
    mapping = await _mapping(session, connection_id, mapping_id)
    return await run_old(
        f"{P}/nguon-api/{connection_id}#sp-{mapping.product_id}",
        lambda: old.toggle_supplier_product(mapping_id, identity.username, session),
        "Đã đổi tự mua",
    )


@router.post("/nguon-api/{connection_id}/doi-lien-ket/{mapping_id}")
async def relink(
    connection_id: uuid.UUID,
    mapping_id: uuid.UUID,
    identity: Checked,
    session: Session,
    external_product_id: Annotated[str, Form(min_length=1, max_length=200)],
):
    conn = await get_conn(session, connection_id)
    mapping = await _mapping(session, conn.id, mapping_id)
    back = f"{P}/nguon-api/{conn.id}#sp-{mapping.product_id}"
    return await run_old(
        back,
        lambda: old.relink_supplier_product(
            mapping.id, identity.username, session, source=f"{conn.id}:{external_product_id}"
        ),
        "Đã đổi liên kết",
    )


@router.post("/nguon-api/{connection_id}/huy-lien-ket/{mapping_id}")
async def unlink(
    connection_id: uuid.UUID, mapping_id: uuid.UUID, identity: Checked, session: Session
):
    await _mapping(session, connection_id, mapping_id)
    return await run_old(
        f"{P}/nguon-api/{connection_id}",
        lambda: old.unlink_supplier_product(mapping_id, identity.username, session),
    )


@router.post("/nguon-api/{connection_id}/lien-ket")
async def link(
    connection_id: uuid.UUID,
    identity: Checked,
    session: Session,
    product_id: Annotated[uuid.UUID, Form()],
    external_product_id: Annotated[str, Form(min_length=1, max_length=255)],
):
    conn = await get_conn(session, connection_id)
    return await run_old(
        f"{P}/nguon-api/{conn.id}",
        lambda: old.link_supplier_product(
            SLUG[conn.provider_code], identity.username, session, product_id, external_product_id,
            add_source=True,  # sản phẩm đã có nguồn khác: thêm nguồn này, không thay
        ),
    )


@router.post("/nguon-api/{connection_id}/tao-nhanh")
async def quick_create(
    connection_id: uuid.UUID,
    identity: Checked,
    session: Session,
    external_product_id: Annotated[str, Form(min_length=1, max_length=255)],
    category_id: Annotated[uuid.UUID, Form()],
    markup_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)],
    warranty_days: Annotated[int, Form(ge=0)] = 0,
    warranty_hours: Annotated[int, Form(ge=0, le=999)] = 0,
    auto_price: Annotated[bool, Form()] = False,
    notify_on_restock: Annotated[bool, Form()] = False,
    description: Annotated[str | None, Form(max_length=5000)] = None,
):
    conn = await get_conn(session, connection_id)
    back = f"{P}/nguon-api/{conn.id}/hang"
    try:
        response = await old.import_supplier_product(
            SLUG[conn.provider_code],
            identity.username,
            session,
            external_product_id=external_product_id,
            category_id=category_id,
            markup_vnd=markup_vnd,
            warranty_days=warranty_days,
            warranty_hours=warranty_hours,
            # mô tả từ ô trong popup (đã điền sẵn mô tả nguồn); không gửi ô thì lấy của nguồn
            description=description.strip() if description is not None else next(
                (str(r.get("description") or "").strip()[:5000]
                 for r in conn.catalog_snapshot or []
                 if isinstance(r, dict) and str(r.get("id")) == external_product_id),
                "",
            ),
            auto_price=auto_price,
            notify_on_restock=notify_on_restock,
        )
    except HTTPException as exc:
        return go(with_msg(back, "loi", exc.detail))
    # web cũ chuyển tới /admin/products/{id}/edit: mở trang sửa của web mới thay vào đó
    product_id = response.headers.get("location", "").split("/admin/products/", 1)[-1].split("/")[0]
    return go(with_msg(f"{P}/san-pham/{product_id}", "ok", "Đã tạo bản nháp, sửa rồi bật Đang bán"))


@router.post("/nguon-api/{connection_id}/ket-noi")
async def save_connection(
    connection_id: uuid.UUID,
    identity: Checked,
    session: Session,
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    base_url: Annotated[str, Form(max_length=300)] = "",
    api_key: Annotated[str, Form(max_length=300)] = "",
    is_enabled: Annotated[bool, Form()] = False,
    nguong: Annotated[str, Form(max_length=30)] = "",
):
    conn = await get_conn(session, connection_id)
    back = f"{P}/nguon-api/{conn.id}/ket-noi"
    name = display_name.strip()
    digits = re.sub(r"[\s.,đ]", "", nguong.lower())
    if digits and (not digits.isdigit() or int(digits) > 1_000_000_000):
        note = "Ngưỡng báo phải là số tiền, ví dụ 50000. Nhập 0 để tắt báo"
        return go(with_msg(back, "loi", note))
    limit = int(digits) if digits else None
    if limit != conn.low_balance_vnd:
        session.add(
            AuditLog(
                actor=identity.username,
                action="SUPPLIER_LOW_BALANCE_SET",
                entity_type="supplier_connection",
                entity_id=conn.id,
                details={"low_balance_vnd": limit},
            )
        )
        conn.low_balance_vnd = limit
    try:
        url = source_url(conn.provider_code, base_url)
    except ValueError as exc:
        return go(with_msg(back, "loi", exc))
    if not name:
        return go(with_msg(back, "loi", "Nhập tên nguồn"))
    if (name, url) != (conn.display_name, conn.base_url):
        session.add(
            AuditLog(
                actor=identity.username,
                action="SUPPLIER_CONNECTION_RENAMED",
                entity_type="supplier_connection",
                entity_id=conn.id,
                details={"display_name": name, "base_url": url},
            )
        )
        conn.display_name, conn.base_url = name, url
    # Khoá API + bật/tắt: hàm web cũ kiểm tra định dạng khoá rồi lưu chung một lần (commit).
    return await run_old(
        back,
        lambda: old.save_connection(
            SLUG[conn.provider_code],
            identity.username,
            session,
            api_key=api_key,
            is_enabled=is_enabled,
        ),
        "Đã lưu kết nối",
    )
