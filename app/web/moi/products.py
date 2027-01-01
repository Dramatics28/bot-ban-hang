"""Sản phẩm: danh sách gộp danh mục (bật/tắt, sắp xếp danh mục) và trang Sửa sản phẩm.

Bật/tắt, lưu, xoá gọi lại đúng hàm của web cũ (app/web/admin.py); chỉ "Lưu thứ tự" danh mục là
viết mới vì web cũ chỉ có nút đẩy lên/xuống từng bước.
"""

import uuid
from typing import Annotated, Literal
from urllib.parse import quote, urlencode

from fastapi import Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ext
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
from app.models.organization import AdminAccount, AdminRole, BotHiddenProduct, BotInstance
from app.models.supplier import SupplierConnection, SupplierPricingMode, SupplierProduct
from app.services.catalog import get_sold_counts, supplier_stock_state
from app.services.supplier_orders import (
    active_supplier_product,
    lead_by_product,
    reprice_from_sources,
    skip_reason,
    source_order,
)
from app.services.tenancy import get_or_create_default_store
from app.services.translate import TranslateError, translate
from app.web import admin as old
from app.web import suppliers as old_sources
from app.web.moi import router
from app.web.moi.catalog import delivery_choice, stock_kind_forms
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.images import SOURCE_TEXT, picture_for, read_web_image, save_web_image
from app.web.moi.orders import go, hue
from app.web.moi.sources import SLUG, get_conn, run_old

Session = Annotated[AsyncSession, Depends(get_session)]

STATUS_FILTER = {
    "dang-ban": "Đang bán",
    "tam-an": "Tạm ẩn",
    "nhap": "Bản nháp",
    "het-hang": "Hết hàng",
    "luu-tru": "Đã xoá (lưu trữ)",
}
SOURCE_FILTER = {
    "api": "Nguồn API",
    "kho": "Kho hàng",
    "nhan-don": "Nhận đơn",
    "tk-api": "Link API",
}
STATUS_KEY = {
    ProductStatus.ACTIVE: "dang-ban",
    ProductStatus.HIDDEN: "tam-an",
    ProductStatus.DRAFT: "nhap",
    ProductStatus.ARCHIVED: "luu-tru",
}


def back_to(nxt: str, fallback: str = f"{P}/san-pham") -> str:
    return nxt if nxt == fallback or nxt.startswith(fallback + "?") else fallback


async def owner_catalog(session: AsyncSession):
    categories = list(
        await session.scalars(
            select(Category)
            .where(Category.partner_id.is_(None))
            .order_by(Category.sort_order, Category.name, Category.id)
        )
    )
    products = list(
        await session.scalars(
            select(Product)
            .where(Product.partner_id.is_(None))
            .order_by(Product.is_pinned.desc(), Product.sort_order, Product.name, Product.id)
        )
    )
    connections = {c.id: c for c in await session.scalars(
        select(SupplierConnection).where(SupplierConnection.partner_id.is_(None))
    )}
    mappings = lead_by_product(  # nhiều nguồn: ô Còn hàng theo nguồn đang đứng đầu
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id.in_([p.id for p in products]))
        ),
        connections,
        {p.id for p in products if p.manual_source_order},
    )
    return categories, products, mappings, connections


def stock_cell(product: Product, mapping, connection, own: int) -> dict:
    """Ô "Còn hàng": cùng quy tắc với cột tồn của web cũ, viết theo chữ của bản mẫu."""
    src = connection.display_name if connection else "nguồn đã xoá"
    if product.product_type == ProductType.MANUAL_SERVICE:
        base = {"src": "Nhận đơn", "key": "nhan-don", "tone": "manual", "text": "Giao tay"}
    elif product.product_type == ProductType.API_ACCOUNT:
        base = {"src": "Link API", "key": "tk-api", "tone": "manual", "text": "Giao qua link API"}
    elif mapping is None:
        base = {"src": "Kho hàng", "key": "kho", "tone": "" if own else "out"}
        base["text"] = f"{own} có thể bán" if own else "Kho đã hết hàng"
    else:
        state = supplier_stock_state(mapping, connection)
        base = {"src": f"Nguồn: {src}", "key": "api"}
        if state.purchasable:
            base.update(tone="", text=f"{state.purchasable} có thể bán")
        elif state.reason == "Nguồn đã hết hàng":
            base.update(tone="out", text="Nguồn đã hết hàng")
        else:
            base.update(tone="manual", text=f"Tồn nguồn {mapping.supplier_stock}")
            base["src"] = f"{base['src']} · {state.reason.lower()}"
    if product.status != ProductStatus.ACTIVE:
        draft = product.status == ProductStatus.DRAFT
        base.update(tone="manual", text="Chưa mở bán" if draft else "Đang ẩn")
    elif not product.is_available:
        base.update(tone="manual", text="Tạm dừng nhận đơn")
    return base


@router.get("/san-pham")
async def products_page(
    request: Request,
    identity: Owner,
    session: Session,
    q: Annotated[str, Query(max_length=120)] = "",
    tt: Annotated[str, Query(max_length=20)] = "",
    nguon: Annotated[str, Query(max_length=20)] = "",
):
    categories, products, mappings, connections = await owner_catalog(session)
    sold = await get_sold_counts(session)
    own_stock = dict(
        (
            await session.execute(
                select(InventoryItem.product_id, func.count(InventoryItem.id))
                .where(InventoryItem.status == InventoryStatus.AVAILABLE)
                .group_by(InventoryItem.product_id)
            )
        ).all()
    )
    text = q.strip().lower()
    groups = {c.id: [] for c in categories}
    shown = 0
    for p in products:
        mapping = mappings.get(p.id)
        conn = connections.get(mapping.supplier_id) if mapping else None
        cell = stock_cell(p, mapping, conn, own_stock.get(p.id, 0))
        if tt != "luu-tru" and p.status == ProductStatus.ARCHIVED:
            continue
        if tt == "het-hang" and cell["tone"] != "out":
            continue
        if tt and tt != "het-hang" and STATUS_KEY[p.status] != tt:
            continue
        if nguon and cell["key"] != nguon:
            continue
        if text and text not in p.name.lower():
            continue
        cost = p.cost_price_vnd or 0
        groups.setdefault(p.category_id, []).append(
            {
                "p": p,
                "cell": cell,
                "sold": sold.get(p.id, 0),
                "cost": cost,
                "lai": p.price_vnd - cost if cost else None,
                "img": bool(p.image_mime),
                "hue": hue(p.name),
                "mapping": mapping,
            }
        )
        shown += 1
    filtered = bool(text or tt or nguon)
    sections = [
        {
            "c": c,
            "rows": groups[c.id],
            "out": sum(r["cell"]["tone"] == "out" for r in groups[c.id]),
            "hidden": sum(r["p"].status == ProductStatus.HIDDEN for r in groups[c.id]),
            "n": len(groups[c.id]),
            "hue": hue(c.name),
        }
        for c in categories
        if groups[c.id] or not filtered
    ]
    query = urlencode({k: v for k, v in (("q", q), ("tt", tt), ("nguon", nguon)) if v})
    live = [p for p in products if p.status != ProductStatus.ARCHIVED]
    return await render(
        request,
        session,
        identity,
        "san_pham.html",
        title="Sản phẩm",
        section="san-pham",
        sections=sections,
        all_categories=categories,
        cat_counts={c.id: sum(p.category_id == c.id for p in live) for c in categories},
        cat_products={c.id: [p for p in live if p.category_id == c.id] for c in categories},
        n_products=len(live),
        n_shown=shown,
        n_stock=sum(own_stock.values()),
        q=q,
        tt=tt if tt in STATUS_FILTER else "",
        nguon=nguon if nguon in SOURCE_FILTER else "",
        filtered=filtered,
        STATUS_FILTER=STATUS_FILTER,
        SOURCE_FILTER=SOURCE_FILTER,
        here=f"{P}/san-pham" + (f"?{query}" if query else ""),
        has_api_account=any(p.product_type == ProductType.API_ACCOUNT for p in live),
    )


async def _call_old(back: str, ok: str, action) -> RedirectResponse:
    target, _, frag = back.partition("#")
    sep = "&" if "?" in target else "?"
    tail = f"#{frag}" if frag else ""
    try:
        await action()
    except HTTPException as exc:
        return go(f"{target}{sep}loi={quote(str(exc.detail))}{tail}")
    return go(f"{target}{sep}ok={quote(ok)}{tail}")


@router.post("/san-pham/danh-muc/{category_id}/bat-tat")
async def toggle_category(
    category_id: uuid.UUID,
    identity: Checked,
    session: Session,
    next: Annotated[str, Form(max_length=300)] = "",
):
    back = back_to(next) + f"#c-{category_id}"
    return await _call_old(
        back,
        "Đã đổi hiện/ẩn danh mục",
        lambda: old.toggle_category(category_id, identity.username, session),
    )


@router.post("/san-pham/{product_id}/bat-tat")
async def toggle_product(
    product_id: uuid.UUID,
    identity: Checked,
    session: Session,
    next: Annotated[str, Form(max_length=300)] = "",
):
    product = await session.get(Product, product_id)
    back = back_to(next) + (f"#c-{product.category_id}" if product else "")
    return await _call_old(
        back,
        "Đã đổi trạng thái bán",
        lambda: old.toggle_product(product_id, identity.username, session),
    )


@router.post("/san-pham/sap-xep")
async def sort_categories(
    identity: Checked,
    session: Session,
    thu_tu: Annotated[list[uuid.UUID], Form()],
):
    """Lưu cả thứ tự danh mục một lần (cùng phạm vi với nút ↑↓ của web cũ)."""
    store = await get_or_create_default_store(session)
    categories = {
        c.id: c
        for c in await session.scalars(
            select(Category)
            .where(Category.store_id == store.id, Category.partner_id.is_(None))
            .with_for_update()
        )
    }
    if len(thu_tu) != len(categories) or set(thu_tu) != set(categories):
        problem = "Danh sách danh mục vừa đổi, hãy tải lại trang rồi xếp lại"
        return go(f"{P}/san-pham?loi={quote(problem)}")
    for index, category_id in enumerate(thu_tu):
        categories[category_id].sort_order = index
    session.add(
        AuditLog(
            actor=identity.username,
            action="CATEGORY_REORDERED",
            entity_type="category",
            entity_id=thu_tu[0],
            details={"order": [str(x) for x in thu_tu]},
        )
    )
    await session.commit()
    return go(f"{P}/san-pham?ok={quote('Đã lưu thứ tự danh mục')}")


@router.post("/san-pham/danh-muc/{category_id}/sap-xep")
async def sort_products(
    request: Request,
    category_id: uuid.UUID,
    identity: Checked,
    session: Session,
    thu_tu: Annotated[list[uuid.UUID], Form()],
):
    """Lưu thứ tự sản phẩm trong một danh mục (kéo thả). Bot vẫn đẩy sản phẩm hết hàng xuống
    cuối và sản phẩm ghim lên đầu lúc hiển thị; ở đây chỉ lưu thứ tự admin xếp."""
    inline = request.headers.get("x-sap-xep") == "1"  # kéo thả ngay trên danh sách: trả JSON

    def done(ok: bool, message: str):
        if inline:
            return JSONResponse({"ok": ok, "message": message}, status_code=200 if ok else 409)
        return go(f"{back}?{'ok' if ok else 'loi'}={quote(message)}#c-{category_id}")

    category = await session.get(Category, category_id)
    back = f"{P}/san-pham"
    if category is None or category.partner_id is not None:
        return done(False, "Không tìm thấy danh mục")
    products = list(
        await session.scalars(
            select(Product)
            .where(Product.category_id == category_id, Product.partner_id.is_(None))
            .order_by(Product.sort_order, Product.name, Product.id)
            .with_for_update()
        )
    )
    live = {p.id: p for p in products if p.status != ProductStatus.ARCHIVED}
    if len(thu_tu) != len(live) or set(thu_tu) != set(live):
        return done(False, "Danh sách sản phẩm vừa đổi, hãy tải lại trang rồi xếp lại")
    for index, product_id in enumerate(thu_tu):
        live[product_id].sort_order = index
    archived = [p for p in products if p.id not in live]
    for index, product in enumerate(archived, start=len(thu_tu)):  # đã xoá: đứng sau cùng
        product.sort_order = index
    session.add(
        AuditLog(
            actor=identity.username,
            action="PRODUCT_REORDERED",
            entity_type="category",
            entity_id=category_id,
            details={"order": [str(x) for x in thu_tu]},
        )
    )
    await session.commit()
    return done(True, "Đã lưu thứ tự sản phẩm")


# ---------- Sửa sản phẩm ----------
def source_rows(product: Product, links, conns: dict, using) -> list[dict]:
    """Sửa sản phẩm › Nguồn hàng: mọi nguồn đã liên kết, rẻ nhất trước hoặc theo thứ tự xếp tay (bot
    mua ở nguồn đầu tiên còn dùng được), kèm giá bán/lãi nếu bot dùng nguồn đó."""
    rows = []
    manual = bool(product.manual_source_order)
    for m in sorted(links, key=lambda m: (source_order(m, manual), str(m.id))):
        c = conns.get(m.supplier_id)
        why = skip_reason(m, c)
        if why is None and not (m.is_enabled and c and c.is_enabled):
            why = "tự mua đang tắt"
        auto = m.pricing_mode == SupplierPricingMode.FIXED
        rows.append({
            "m": m,
            "c": c,
            "using": using is not None and m.id == using.id,
            "why": None if using is not None and m.id == using.id else why,
            # tự tính: lãi luôn = tiền lãi, giá bán nhảy theo nguồn; tự đặt: giá bán giữ nguyên
            "ban": m.supplier_price_vnd + m.markup if auto else product.price_vnd,
            "lai": m.markup if auto else product.price_vnd - m.supplier_price_vnd,
        })
    return rows


def addable(taken: set, conns: dict) -> list[tuple[str, list[dict]]]:
    """Món của mọi nguồn chưa liên kết sản phẩm nào (taken = {(nguồn, mã món)} đã liên kết), chia
    nhóm theo nguồn; một nguồn thêm được nhiều món. Bỏ nguồn và món của dịch vụ riêng (app/ext.py)."""
    groups = []
    for c in sorted(conns.values(), key=lambda c: c.display_name.lower()):
        if not c.api_key_encrypted or not getattr(ext.kind(c.provider_code), "stock", True):
            continue
        rows = sorted(
            (
                {"id": str(r["id"]), "name": str(r.get("name") or r["id"]),
                 "price": int(r.get("price") or 0), "stock": int(r.get("stock") or 0)}
                for r in c.catalog_snapshot or []
                if isinstance(r, dict) and "id" in r and ext.service_item(c.provider_code, r["id"]) is None
                and (c.id, str(r["id"])) not in taken
            ),
            key=lambda r: r["name"].lower(),
        )
        if rows:
            groups.append((c, rows))
    return groups


async def linked_pairs(session) -> set:
    return {
        (sid, str(ext))
        for sid, ext in await session.execute(
            select(SupplierProduct.supplier_id, SupplierProduct.external_product_id).where(
                SupplierProduct.product_id.is_not(None)
            )
        )
    }


def source_description(links: list, conns: dict) -> str:
    """Mô tả nguồn API gửi kèm món (chỉ vài nguồn có), lấy từ bản chụp danh sách hàng gần nhất."""
    for m in links:
        conn = conns.get(m.supplier_id)
        for row in (conn.catalog_snapshot or []) if conn else []:
            if isinstance(row, dict) and str(row.get("id")) == str(m.external_product_id):
                if str(row.get("description") or "").strip():
                    return str(row["description"]).strip()
    return ""


@router.post("/dich")
async def translate_text(
    identity: Checked, text: Annotated[str, Form(max_length=5000)] = ""
) -> dict:
    """Nút "Dịch tự động": tiếng Việt → tiếng Anh, giữ emoji Premium."""
    try:
        return {"text": await translate(text)}
    except TranslateError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/san-pham/{product_id}")
async def edit_page(
    product_id: uuid.UUID,
    request: Request,
    identity: Owner,
    session: Session,
):
    product = await session.get(Product, product_id)
    if product is None or product.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    categories = list(
        await session.scalars(
            select(Category)
            .where(Category.partner_id.is_(None))
            .order_by(Category.sort_order, Category.name)
        )
    )
    links = list(
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id)
        )
    )
    conns = {c.id: c for c in await session.scalars(
        select(SupplierConnection).where(SupplierConnection.partner_id.is_(None))
    )}
    using = await active_supplier_product(session, product.id) if links else None
    mapping = using or lead_by_product(  # nguồn đứng đầu
        links, conns, {product.id} if product.manual_source_order else set()
    ).get(product.id)
    connection = conns.get(mapping.supplier_id) if mapping else None
    state = supplier_stock_state(mapping, connection) if mapping else None
    stock_kind = await ext.stock_kind_for(session, product.id)
    auto = product.product_type == ProductType.AUTO_STOCK and stock_kind is None
    sold = (await get_sold_counts(session)).get(product.id, 0)
    category = next((c for c in categories if c.id == product.category_id), None)
    found = await picture_for(session, product)
    special = (
        ext.service_item(connection.provider_code, mapping.external_product_id)
        if mapping and connection else None
    )
    kind = ext.kind(connection.provider_code) if connection else None
    return await render(
        request,
        session,
        identity,
        "san_pham_sua.html",
        title="Sửa sản phẩm",
        section="san-pham",
        p=product,
        category=category,
        categories=categories,
        stock_kind=stock_kind,
        kind_forms=await stock_kind_forms(session, product.id),
        mapping=mapping,
        # giá bán = giá nhập nguồn + tiền lãi (trừ món dịch vụ có bảng giá riêng)
        price_auto=mapping is not None and special is None,
        special=special,
        service_only=kind is not None and not kind.stock,  # nguồn chỉ phục vụ một dịch vụ riêng
        connection=connection,
        state=state,
        sources=source_rows(product, links, conns, using) if auto else [],
        add_groups=addable(await linked_pairs(session), conns) if auto else [],
        staff_list=list(await session.scalars(
            select(AdminAccount)
            .where(AdminAccount.role == AdminRole.STAFF, AdminAccount.is_active.is_(True))
            .order_by(AdminAccount.username)
        )),
        sold=sold,
        src_desc=source_description(
            sorted(links, key=lambda m: m.id != getattr(mapping, "id", None)), conns
        ),
        hue=hue(product.name),
        web_src=SOURCE_TEXT[found[2] if found else None],
        shop_bots=await shop_bots(session),
        hidden_bots=set(await session.scalars(
            select(BotHiddenProduct.bot_instance_id).where(BotHiddenProduct.product_id == product.id)
        )),
        T=ProductType,
        S=ProductStatus,
    )


async def shop_bots(session: AsyncSession) -> list[BotInstance]:
    """Bot của shop đã có token (bot mặc định trống không bán hàng nên bỏ qua)."""
    return list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.partner_id.is_(None), BotInstance.token_encrypted.is_not(None))
            .order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )


@router.post("/san-pham/{product_id}")
async def save_product(
    product_id: uuid.UUID,
    request: Request,
    identity: Checked,
    session: Session,
    category_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",
    description: Annotated[str, Form(max_length=5000)] = "",
    name_en: Annotated[str, Form(max_length=255)] = "",
    description_en: Annotated[str, Form(max_length=5000)] = "",
    post_purchase_note_en: Annotated[str, Form(max_length=2000)] = "",
    image: Annotated[UploadFile | None, File()] = None,
    remove_image: Annotated[bool, Form()] = False,
    web_image: Annotated[UploadFile | None, File()] = None,
    remove_web_image: Annotated[bool, Form()] = False,
    post_purchase_note: Annotated[str, Form(max_length=2000)] = "",
    post_purchase_image: Annotated[UploadFile | None, File()] = None,
    remove_post_purchase_image: Annotated[bool, Form()] = False,
    customer_info_prompt: Annotated[str, Form(max_length=1000)] = "",
    otp_vip: Annotated[bool, Form()] = False,
    price_vnd: Annotated[int, Form(ge=0)] = 0,
    cost_price_vnd: Annotated[int, Form(ge=0)] = 0,
    product_status: Annotated[ProductStatus, Form()] = ProductStatus.DRAFT,
    warranty_days: Annotated[int, Form(ge=0)] = 0,
    warranty_hours: Annotated[int, Form(ge=0, le=999)] = 0,
    duration_days: Annotated[int | None, Form(ge=0)] = None,
    external_account_url: Annotated[str, Form(max_length=500)] = "",
    is_pinned: Annotated[bool, Form()] = False,
    show_on_shop_home: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
    is_available: Annotated[bool, Form()] = False,
    product_type: Annotated[str | None, Form(max_length=40)] = None,  # None = ô không có trên form
    markup_vnd: Annotated[str, Form(max_length=15)] = "",
    auto_price: Annotated[bool, Form()] = False,
    co_bao_hang: Annotated[bool, Form()] = False,  # form có ô "Báo khách khi nguồn có hàng lại"
    notify_on_restock: Annotated[bool, Form()] = False,
    bulk_min_qty: Annotated[str | None, Form(max_length=10)] = None,  # chỉ có ở món dịch vụ
    bulk_price_vnd: Annotated[str, Form(max_length=20)] = "",
    nhan_vien: Annotated[str | None, Form(max_length=40)] = None,  # None = ô không có trên form
    co_bot: Annotated[list[uuid.UUID] | None, Form()] = None,  # các bot có ô chọn trên form
    hien_bot: Annotated[list[uuid.UUID] | None, Form()] = None,  # bot được chọn hiện sản phẩm này
):
    back = f"{P}/san-pham/{product_id}"
    product = await session.get(Product, product_id)
    if product is None or product.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    if product_status == ProductStatus.ARCHIVED:
        return go(f"{back}?loi={quote('Trạng thái không hợp lệ')}")
    base_type = None
    if product_type is not None:
        form = await request.form()
        try:
            base_type, kind = delivery_choice(product_type, form, duration_days)
        except HTTPException as exc:
            return go(f"{back}?loi={quote(str(exc.detail))}#nguon")
        before = await ext.stock_kind_for(session, product.id)
        if kind is not before:  # dòng kho của hai kiểu khác nhau: hết kho, hết đơn dở mới đổi được
            problem = await old.stock_in_use_problem(session, product)
            if kind is not None and await session.scalar(
                select(SupplierProduct.id).where(SupplierProduct.product_id == product.id).limit(1)
            ):
                problem = "Sản phẩm đang liên kết nguồn API, hãy bỏ nguồn trước khi đổi"
            if problem:
                return go(f"{back}?loi={quote(problem)}#nguon")
            if before is not None:
                await before.clear(session, product)
        if kind is not None:
            await kind.save(session, product, form)
    if markup_vnd.strip():  # hàng nguồn API: giá bán = giá nhập nguồn + tiền lãi mong muốn
        digits = markup_vnd.replace(".", "").replace(",", "").strip()
        if not digits.isdigit() or int(digits) > 1_000_000_000:
            return go(f"{back}?loi={quote('Tiền lãi mong muốn phải là số đồng từ 0')}#gia")
        own_markups: dict[uuid.UUID, int | None] = {}
        for key, value in (await request.form()).items():  # lãi riêng từng nguồn, trống = lãi chung
            if not key.startswith("lai_nguon_"):
                continue
            value = str(value).replace(".", "").replace(",", "").strip()
            try:
                source_id = uuid.UUID(key.removeprefix("lai_nguon_"))
                own_markups[source_id] = int(value) if value else None
                if value and not (value.isdigit() and int(value) <= 1_000_000_000):
                    raise ValueError
            except ValueError:
                return go(f"{back}?loi={quote('Lãi riêng của nguồn phải là số đồng từ 0')}#nguon")
        rows = await session.execute(  # mọi nguồn của sản phẩm dùng chung cách tính giá
            select(SupplierProduct, SupplierConnection.provider_code)
            .join(SupplierConnection, SupplierConnection.id == SupplierProduct.supplier_id)
            .where(SupplierProduct.product_id == product.id)
        )
        for each, provider_code in rows.all():
            if ext.service_item(provider_code, each.external_product_id) is not None:
                continue
            each.pricing_mode = (
                SupplierPricingMode.FIXED if auto_price else SupplierPricingMode.MANUAL
            )
            each.markup_value = int(digits)
            if each.id in own_markups:
                each.own_markup_vnd = own_markups[each.id]
            if co_bao_hang:
                each.notify_on_restock = notify_on_restock
    if nhan_vien is not None:
        staff = None
        if nhan_vien:
            try:
                staff = await session.get(AdminAccount, uuid.UUID(nhan_vien))
            except ValueError:
                staff = None
            if staff is None or staff.role != AdminRole.STAFF:
                return go(f"{back}?loi={quote('Nhân viên không hợp lệ')}")
        if product.assigned_staff_id != (staff.id if staff else None):
            product.assigned_staff_id = staff.id if staff else None
            session.add(AuditLog(
                actor=identity.username, action="PRODUCT_STAFF_ASSIGNED", entity_type="product",
                entity_id=product.id, details={"staff": staff.username if staff else None},
            ))
    try:
        web = await read_web_image(web_image)
        response = await old.update_product(
            product_id,
            identity.username,
            session,
            category_id=category_id,
            name=name,
            icon_emoji=icon_emoji,
            custom_emoji_id=custom_emoji_id,
            description=description,
            image=image,
            remove_image=remove_image,
            post_purchase_note=post_purchase_note,
            post_purchase_image=post_purchase_image,
            remove_post_purchase_image=remove_post_purchase_image,
            customer_info_prompt=customer_info_prompt,
            otp_vip=otp_vip,
            price_vnd=price_vnd,
            cost_price_vnd=cost_price_vnd,
            product_status=product_status,
            warranty_days=warranty_days,
            warranty_hours=warranty_hours,
            duration_days=duration_days,
            external_account_url=external_account_url,
            is_pinned=is_pinned,
            show_on_shop_home=show_on_shop_home,
            show_stock_stats=show_stock_stats,
            is_available=is_available,
            product_type=base_type,
        )
    except HTTPException as exc:
        return go(f"{back}?loi={quote(str(exc.detail))}")
    location = response.headers.get("location", "")
    if "error=" in location:  # web cũ báo lỗi bằng ?error=… trên trang sửa của nó
        return go(f"{back}?loi={location.split('error=', 1)[1]}")
    product = await session.get(Product, product_id)
    product.name_en = name_en.strip()
    product.description_en = description_en.strip()
    product.post_purchase_note_en = post_purchase_note_en.strip()
    if co_bot:
        bot_ids = {bot.id for bot in await shop_bots(session)} & set(co_bot)
        await session.execute(
            delete(BotHiddenProduct).where(
                BotHiddenProduct.product_id == product_id,
                BotHiddenProduct.bot_instance_id.in_(bot_ids),
            )
        )
        session.add_all(
            BotHiddenProduct(bot_instance_id=x, product_id=product_id)
            for x in bot_ids - set(hien_bot or [])
        )
    await session.commit()
    await save_web_image(session, product, web, remove_web_image)
    if bulk_min_qty is not None:  # món dịch vụ: giá mỗi đơn vị khi mua nhiều
        links = list(
            await session.scalars(
                select(SupplierProduct).where(
                    SupplierProduct.product_id == product_id,
                    SupplierProduct.external_product_id.in_(ext.service_item_ids()),
                )
            )
        )
        conns = {c.id: c for c in await session.scalars(
            select(SupplierConnection).where(SupplierConnection.partner_id.is_(None))
        )}
        mapping = await active_supplier_product(session, product_id) or lead_by_product(
            links, conns, {product_id} if product.manual_source_order else set()
        ).get(product_id)
        source = conns.get(mapping.supplier_id) if mapping is not None else None
        if source is not None and ext.service_item(
            source.provider_code, mapping.external_product_id
        ) is not None:
            old_sources.PINNED_CONNECTION.set(mapping.supplier_id)
            return await run_old(
                back,
                lambda: old_sources.save_service_price(
                    mapping.id,
                    identity.username,
                    session,
                    price_vnd=price_vnd,
                    bulk_min_qty=bulk_min_qty,
                    bulk_price_vnd=bulk_price_vnd.replace(".", "").replace(",", ""),
                ),
                "Đã lưu sản phẩm",
            )
    return go(f"{back}?ok={quote('Đã lưu sản phẩm')}")


@router.post("/san-pham/{product_id}/nguon/them")
async def add_source(
    product_id: uuid.UUID,
    identity: Checked,
    session: Session,
    nguon: Annotated[str, Form(min_length=3, max_length=300)],
):
    """Thêm một nguồn cho sản phẩm tự giao: xếp tay thì nguồn mới nằm cuối thứ tự."""
    back = f"{P}/san-pham/{product_id}#nguon"
    conn_id, _, external_id = nguon.partition(":")
    try:
        conn = await get_conn(session, uuid.UUID(conn_id))
    except ValueError:
        return go(f"{P}/san-pham/{product_id}?loi={quote('Hãy chọn món của nguồn')}#nguon")
    return await run_old(
        back,
        lambda: old_sources.link_supplier_product(
            SLUG[conn.provider_code], identity.username, session, product_id, external_id,
            add_source=True,
        ),
        f"Đã thêm nguồn {conn.display_name}",
    )


@router.post("/san-pham/{product_id}/nguon/{mapping_id}/bo")
async def drop_source(
    product_id: uuid.UUID, mapping_id: uuid.UUID, identity: Checked, session: Session
):
    mapping = await session.get(SupplierProduct, mapping_id)
    if mapping is None or mapping.product_id != product_id:
        raise HTTPException(404, "Không tìm thấy nguồn của sản phẩm")
    name = (await get_conn(session, mapping.supplier_id)).display_name
    response = await run_old(
        f"{P}/san-pham/{product_id}#nguon",
        lambda: old_sources.unlink_supplier_product(mapping_id, identity.username, session),
        f"Đã bỏ nguồn {name}",
    )
    rest = await session.scalar(
        select(SupplierProduct).where(SupplierProduct.product_id == product_id).limit(1)
    )
    product = await session.get(Product, product_id)
    if rest is not None and product is not None:  # giá nhập theo nguồn đứng đầu mới
        await reprice_from_sources(session, product, rest)
        await session.commit()
    return response


@router.post("/san-pham/{product_id}/nguon/che-do/{che_do}")
async def source_mode(
    product_id: uuid.UUID,
    che_do: Literal["tu-dong", "xep-tay"],
    identity: Checked,
    session: Session,
):
    """Tự chọn nguồn rẻ nhất, hoặc xếp tay ↑↓. Xếp tay bắt đầu từ đúng thứ tự đang thấy."""
    product = await session.get(Product, product_id)
    if product is None or product.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    manual = che_do == "xep-tay"
    if manual != product.manual_source_order:
        links = sorted(
            await session.scalars(
                select(SupplierProduct).where(SupplierProduct.product_id == product_id)
            ),
            key=lambda m: (source_order(m, not manual), str(m.id)),
        )
        if manual:
            for i, m in enumerate(links, 1):
                m.priority = i
        product.manual_source_order = manual
        await session.flush()
        if links:
            await reprice_from_sources(session, product, links[0])
        session.add(
            AuditLog(
                actor=identity.username,
                action="SUPPLIER_ORDER_MODE_CHANGED",
                entity_type="product",
                entity_id=product_id,
                details={"manual": manual},
            )
        )
        await session.commit()
    ok = "Đã chuyển sang xếp tay" if manual else "Bot tự chọn nguồn rẻ nhất"
    return go(f"{P}/san-pham/{product_id}?ok={quote(ok)}#nguon")


@router.post("/san-pham/{product_id}/nguon/{mapping_id}/thu-tu/{huong}")
async def move_source(
    product_id: uuid.UUID,
    mapping_id: uuid.UUID,
    huong: Literal["len", "xuong"],
    identity: Checked,
    session: Session,
):
    """Kéo lên / đẩy xuống một nguồn trong thứ tự ưu tiên; giá bán theo nguồn đứng đầu mới."""
    links = sorted(
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id == product_id)
        ),
        key=lambda m: (m.priority, m.supplier_price_vnd, str(m.id)),
    )
    at = next((i for i, m in enumerate(links) if m.id == mapping_id), None)
    if at is None:
        raise HTTPException(404, "Không tìm thấy nguồn của sản phẩm")
    to = at - 1 if huong == "len" else at + 1
    if 0 <= to < len(links):
        links[at], links[to] = links[to], links[at]
    for i, m in enumerate(links, 1):  # đánh lại 1..n để thứ tự luôn rõ ràng
        m.priority = i
    product = await session.get(Product, product_id)
    if product is not None:
        await reprice_from_sources(session, product, links[0])
    session.add(
        AuditLog(
            actor=identity.username,
            action="SUPPLIER_PRIORITY_CHANGED",
            entity_type="product",
            entity_id=product_id,
            details={"order": [str(m.id) for m in links]},
        )
    )
    await session.commit()
    return go(f"{P}/san-pham/{product_id}?ok={quote('Đã đổi thứ tự nguồn')}#nguon-api")


@router.post("/san-pham/{product_id}/xoa")
async def delete_product(product_id: uuid.UUID, identity: Checked, session: Session):
    product = await session.get(Product, product_id)
    if product is None or product.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    category_id = product.category_id  # sản phẩm có thể bị xoá hẳn ngay sau đây
    response = await old.delete_product(product_id, identity.username, session)
    notice = response.headers.get("location", "").split("notice=", 1)[-1]
    return go(f"{P}/san-pham?ok={notice}#c-{category_id}")
