"""Thêm/Sửa danh mục, Thêm sản phẩm, Kho (còn hàng, đã bán, nhập hàng, sửa/xoá từng dòng).

Mọi thao tác ghi gọi lại đúng hàm của web cũ (app/web/admin.py). Viết mới chỉ phần lọc dòng trùng
khi nhập kho (web cũ nhập trùng vẫn nhận) và cách che nội dung khi liệt kê.
"""

import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from urllib.parse import urlencode, urlsplit

from fastapi import Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ext
from app.core.security import decrypt_secret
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
from app.models.organization import BotInstance
from app.models.supplier import SupplierProduct
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.images import SOURCE_TEXT, read_web_image, save_web_image, web_picture
from app.web.moi.orders import go, hue
from app.web.moi.sources import run_old, with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
ITEM_STATUS = {
    InventoryStatus.AVAILABLE: ("ok", "Còn"),
    InventoryStatus.RESERVED: ("warn", "Đang giữ cho đơn"),
    InventoryStatus.DISABLED: ("idle", "Khoá tạm"),
    InventoryStatus.SOLD: ("idle", "Đã bán"),
}


def mask(item: InventoryItem, sold: bool = False) -> str:
    """Chỉ để nhận ra dòng nào: email (hàng đã bán che cả tên email) hoặc tên miền của link."""
    try:
        line = decrypt_secret(item.encrypted_payload).strip().splitlines()[0]
    except Exception:
        return "Không giải mã được"
    email = re.match(r"[^\s|;:,@]+@[^\s|;:,@]+\.[a-z]{2,}", line, re.I)
    if email:
        user, domain = email.group(0).split("@", 1)
        head = f"{'••••••' if sold else user}@{domain}"
    elif "://" in line:
        head = urlsplit(line.split()[0]).netloc or "link"
    else:
        # giống web cũ: đủ để nhận ra dòng trong kho của mình, không lộ cả dòng
        return "••••••" if sold or len(line) <= 8 else line[:4] + "••••" + line[-4:]
    return f"{head} | ••••••"


def new_lines(text: str, existing: set[str]) -> tuple[list[str], int]:
    """Bỏ dòng trống, dòng lặp trong lần dán và dòng đã có trong kho. Trả (dòng mới, số dòng bỏ)."""
    seen, fresh = set(existing), []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        if line not in seen:
            seen.add(line)
            fresh.append(line)
    return fresh, len(lines) - len(fresh)


async def owner_categories(session: AsyncSession) -> list[Category]:
    return list(
        await session.scalars(
            select(Category)
            .where(Category.partner_id.is_(None))
            .order_by(Category.sort_order, Category.name)
        )
    )


async def owner_category(session: AsyncSession, category_id: uuid.UUID) -> Category:
    category = await session.get(Category, category_id)
    if category is None or category.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy danh mục")
    return category


# ---------- Danh mục ----------
async def _category_page(request, identity, session, category: Category | None):
    n = (
        await session.scalar(
            # đếm cả sản phẩm đã xoá (lưu trữ): web cũ cũng chặn xoá danh mục khi còn chúng
            select(func.count(Product.id)).where(Product.category_id == category.id)
        )
        if category
        else 0
    )
    found = await web_picture(session, category) if category else None
    return await render(
        request,
        session,
        identity,
        "danh_muc_sua.html",
        title="Sửa danh mục" if category else "Thêm danh mục",
        section="san-pham",
        c=category,
        n=n,
        others=[x for x in await owner_categories(session) if category and x.id != category.id],
        hue=hue(category.name if category else ""),
        web_src=SOURCE_TEXT[found[2] if found else None],
    )


@router.get("/danh-muc/moi")
async def new_category_page(request: Request, identity: Owner, session: Session):
    return await _category_page(request, identity, session, None)


@router.get("/danh-muc/{category_id}")
async def category_page(
    category_id: uuid.UUID, request: Request, identity: Owner, session: Session
):
    return await _category_page(
        request, identity, session, await owner_category(session, category_id)
    )


@router.post("/danh-muc/moi")
async def create_category(
    identity: Checked,
    session: Session,
    name: Annotated[str, Form(min_length=1, max_length=255)],
    name_en: Annotated[str, Form(max_length=255)] = "",
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",
    image: Annotated[UploadFile | None, File()] = None,
    web_image: Annotated[UploadFile | None, File()] = None,
    is_active: Annotated[bool, Form()] = True,
):
    back = f"{P}/danh-muc/moi"
    before = {c.id for c in await owner_categories(session)}
    try:
        web = await read_web_image(web_image)
        await old.create_category(
            identity.username,
            session,
            name=name,
            icon_emoji=icon_emoji,
            custom_emoji_id=custom_emoji_id,
            image=image,
        )
    except HTTPException as exc:
        return go(with_msg(back, "loi", exc.detail))
    # web cũ không trả mã danh mục mới: so với danh sách trước khi tạo
    category = next(c for c in await owner_categories(session) if c.id not in before)
    category.name_en = name_en.strip()
    await session.commit()
    await save_web_image(session, category, web, False)
    if not is_active:
        await old.toggle_category(category.id, identity.username, session)
    return go(with_msg(f"{P}/san-pham#c-{category.id}", "ok", "Đã thêm danh mục"))


@router.post("/danh-muc/{category_id}")
async def save_category(
    category_id: uuid.UUID,
    identity: Checked,
    session: Session,
    name: Annotated[str, Form(min_length=1, max_length=255)],
    name_en: Annotated[str, Form(max_length=255)] = "",
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",
    image: Annotated[UploadFile | None, File()] = None,
    remove_image: Annotated[bool, Form()] = False,
    web_image: Annotated[UploadFile | None, File()] = None,
    remove_web_image: Annotated[bool, Form()] = False,
    is_active: Annotated[bool, Form()] = True,
):
    category = await owner_category(session, category_id)
    back = f"{P}/danh-muc/{category_id}"
    was_active = category.is_active
    try:
        web = await read_web_image(web_image)
        await old.update_category(
            category_id,
            identity.username,
            session,
            name=name,
            icon_emoji=icon_emoji,
            custom_emoji_id=custom_emoji_id,
            image=image,
            remove_image=remove_image,
        )
    except HTTPException as exc:
        return go(with_msg(back, "loi", exc.detail))
    category = await owner_category(session, category_id)
    category.name_en = name_en.strip()
    await session.commit()
    await save_web_image(session, category, web, remove_web_image)
    if is_active != was_active:
        await old.toggle_category(category_id, identity.username, session)
    return go(with_msg(back, "ok", "Đã lưu danh mục"))


@router.post("/danh-muc/{category_id}/xoa")
async def delete_category(
    category_id: uuid.UUID,
    identity: Checked,
    session: Session,
    chuyen_sang: Annotated[uuid.UUID | None, Form()] = None,
):
    await owner_category(session, category_id)
    if chuyen_sang is not None:  # còn sản phẩm: chuyển hết (kể cả đã lưu trữ) sang danh mục khác
        if chuyen_sang == category_id:
            return go(with_msg(f"{P}/danh-muc/{category_id}", "loi", "Chọn một danh mục khác"))
        target = await owner_category(session, chuyen_sang)
        moved = list(
            await session.scalars(select(Product).where(Product.category_id == category_id))
        )
        for product in moved:
            product.category_id = target.id
        session.add(AuditLog(
            actor=identity.username, action="CATEGORY_PRODUCTS_MOVED", entity_type="category",
            entity_id=category_id, details={"to": str(target.id), "count": len(moved)},
        ))
        await session.flush()
    response = await old.delete_category(category_id, identity.username, session)
    location = response.headers.get("location", "")
    if "error=" in location:
        await session.rollback()  # không xoá được thì sản phẩm cũng không bị chuyển
        return go(f"{P}/danh-muc/{category_id}?loi={location.split('error=', 1)[1]}")
    return go(with_msg(f"{P}/san-pham", "ok", "Đã xoá danh mục"))


# ---------- Thêm sản phẩm ----------
def delivery_choice(value: str, form, duration_days) -> tuple[ProductType, ext.StockKind | None]:
    """Ô Cách giao hàng: kiểu có sẵn hoặc một kiểu kho riêng (ext.StockKind). Sai thì HTTPException."""
    kind = next((k for k in ext.stock_kinds() if k.key == value), None)
    if kind is None:
        try:
            return ProductType(value), None
        except ValueError:
            raise HTTPException(400, "Cách giao hàng không hợp lệ") from None
    if kind.duration_hint and not duration_days:
        raise HTTPException(400, f"{kind.label}: hãy nhập thời hạn thuê (số ngày)")
    try:
        kind.check(form)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return ProductType.AUTO_STOCK, kind


async def stock_kind_forms(session, product_id=None) -> list[tuple[ext.StockKind, str]]:
    return [(k, await k.form_html(session, product_id)) for k in ext.stock_kinds()]


@router.get("/san-pham-moi")
async def new_product_page(
    request: Request, identity: Owner, session: Session, dm: uuid.UUID | None = None
):
    categories = await owner_categories(session)
    blank = Product(
        name="",
        category_id=dm or (categories[0].id if categories else None),
        product_type=ProductType.AUTO_STOCK,
        status=ProductStatus.ACTIVE,
        price_vnd=0,
        cost_price_vnd=0,
        warranty_days=0,
        warranty_hours=0,
        description="",
        post_purchase_note="",
        is_available=True,
        is_pinned=False,
        show_on_shop_home=False,
        show_stock_stats=False,
    )
    return await render(
        request,
        session,
        identity,
        "san_pham_sua.html",
        title="Thêm sản phẩm",
        section="san-pham",
        new=True,
        p=blank,
        category=next((c for c in categories if c.id == blank.category_id), None),
        categories=categories,
        mapping=None,
        kind_forms=await stock_kind_forms(session),
        hue=0,
    )


@router.post("/san-pham-moi")
async def create_product(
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
    web_image: Annotated[UploadFile | None, File()] = None,
    post_purchase_note: Annotated[str, Form(max_length=2000)] = "",
    customer_info_prompt: Annotated[str, Form(max_length=1000)] = "",
    otp_vip: Annotated[bool, Form()] = False,
    price_vnd: Annotated[int, Form(ge=0)] = 0,
    cost_price_vnd: Annotated[int, Form(ge=0)] = 0,
    product_type: Annotated[str, Form(max_length=40)] = ProductType.AUTO_STOCK.value,
    warranty_days: Annotated[int, Form(ge=0)] = 0,
    warranty_hours: Annotated[int, Form(ge=0, le=999)] = 0,
    duration_days: Annotated[int | None, Form(ge=0)] = None,
    external_account_url: Annotated[str, Form(max_length=500)] = "",
    is_pinned: Annotated[bool, Form()] = False,
    show_on_shop_home: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
    is_available: Annotated[bool, Form()] = False,
):
    back = f"{P}/san-pham-moi?dm={category_id}"
    await owner_category(session, category_id)
    in_category = select(Product.id).where(Product.category_id == category_id)
    before = set(await session.scalars(in_category))
    form = await request.form()
    try:
        base_type, kind = delivery_choice(product_type, form, duration_days)
        web = await read_web_image(web_image)
        await old.create_product(
            identity.username,
            session,
            category_id=category_id,
            name=name,
            icon_emoji=icon_emoji,
            custom_emoji_id=custom_emoji_id,
            description=description,
            image=image,
            post_purchase_note=post_purchase_note,
            customer_info_prompt=customer_info_prompt,
            otp_vip=otp_vip,
            price_vnd=price_vnd,
            cost_price_vnd=cost_price_vnd,
            product_type=base_type,
            warranty_days=warranty_days,
            warranty_hours=warranty_hours,
            duration_days=duration_days,
            external_account_url=external_account_url,
            is_pinned=is_pinned,
            show_on_shop_home=show_on_shop_home,
            show_stock_stats=show_stock_stats,
            is_available=is_available,
        )
    except HTTPException as exc:
        return go(with_msg(back, "loi", exc.detail))
    # web cũ không trả mã sản phẩm mới: so với danh mục trước khi tạo
    product_id = next(iter(set(await session.scalars(in_category)) - before))
    product = await session.get(Product, product_id)
    product.name_en = name_en.strip()
    product.description_en = description_en.strip()
    product.post_purchase_note_en = post_purchase_note_en.strip()
    if kind is not None:
        await kind.save(session, product, form)
    await session.commit()
    await save_web_image(session, product, web, False)
    note = "Đã thêm sản phẩm" + (
        ". Thêm hàng ở Kho để bot bán" if base_type == ProductType.AUTO_STOCK else ""
    )
    return go(with_msg(f"{P}/san-pham/{product_id}", "ok", note))


# ---------- Kho ----------
@router.get("/kho")
async def stock_page(request: Request, identity: Owner, session: Session):
    counts: dict[uuid.UUID, dict] = {}
    for product_id, item_status, n in await session.execute(
        select(
            InventoryItem.product_id, InventoryItem.status, func.count(InventoryItem.id)
        ).group_by(InventoryItem.product_id, InventoryItem.status)
    ):
        counts.setdefault(product_id, {})[item_status] = n
    mapped = set(
        await session.scalars(
            select(SupplierProduct.product_id).where(SupplierProduct.is_enabled.is_(True))
        )
    )
    rows = (
        await session.execute(
            select(Product, Category)
            .join(Category, Category.id == Product.category_id)
            .where(
                Product.partner_id.is_(None),
                Product.product_type == ProductType.AUTO_STOCK,
                Product.status != ProductStatus.ARCHIVED,
            )
            .order_by(Category.sort_order, Product.sort_order, Product.name)
        )
    ).all()
    items = [
        {
            "p": p,
            "c": c,
            "api": p.id in mapped,
            "left": counts.get(p.id, {}).get(InventoryStatus.AVAILABLE, 0),
            "sold": counts.get(p.id, {}).get(InventoryStatus.SOLD, 0),
        }
        for p, c in rows
    ]
    return await render(
        request,
        session,
        identity,
        "kho.html",
        title="Kho",
        section="san-pham",
        tab="con",
        items=items,
        n_left=sum(x["left"] for x in items),
    )


WARRANTY = {
    "active": ("ok", "Còn bảo hành"),
    "expired": ("idle", "Hết bảo hành"),
    "none": ("idle", "Không bảo hành"),
    "replaced": ("idle", "Đã thay thế"),
    "refunded": ("idle", "Đã hoàn tiền"),
    "unknown": ("warn", "Chưa rõ"),
}
SOLD_PAGE = 50


@router.get("/kho/da-ban")
async def sold_page(
    request: Request,
    identity: Owner,
    session: Session,
    q: Annotated[str, Query(max_length=200)] = "",
    sp: Annotated[str, Query(max_length=36)] = "",
    dm: Annotated[str, Query(max_length=36)] = "",
    bot: Annotated[str, Query(max_length=36)] = "",
    bh: Annotated[str, Query(max_length=20)] = "",
    tu: Annotated[str, Query(max_length=10)] = "",
    den: Annotated[str, Query(max_length=10)] = "",
    trang: Annotated[int, Query(ge=1, le=200)] = 1,
):
    """Tìm theo nội dung tài khoản, mã dòng kho, mã đơn, khách; lọc như /admin/inventory/sold."""

    def opt(kind, value: str):
        try:  # form gửi cả ô bỏ trống (dm=), giá trị sai thì coi như không lọc
            return kind(value) if value else None
        except ValueError:
            return None

    sp, dm, bot = opt(uuid.UUID, sp), opt(uuid.UUID, dm), opt(uuid.UUID, bot)
    tu, den = opt(date.fromisoformat, tu), opt(date.fromisoformat, den)
    bh = bh if bh in WARRANTY else ""

    def day(value: date | None, end: bool = False) -> datetime | None:
        if value is None:
            return None
        start = datetime.combine(value, time(), old.VIETNAM_TIMEZONE)
        return (start + timedelta(days=1) if end else start).astimezone(UTC)

    from_at, to_at = day(tu), day(den, True)
    if from_at and to_at and from_at >= to_at:
        from_at = to_at = None
    # shortcut: lọc trong bộ nhớ như web cũ (giải mã từng dòng); chậm khi đã bán vài chục nghìn dòng
    matched = await old.sold_matches(session, q, sp, dm, bot, bh, from_at, to_at, shop_only=True)
    sold = [
        {
            "i": stock,
            "p": product,
            "c": category,
            "o": order,
            "u": user,
            "bot": bot_row,
            "at": at,
            "bh": WARRANTY[state],
            "end": end,
        }
        for stock, product, category, order, user, bot_row, at, payload, state, _, end in matched[
            : SOLD_PAGE * trang
        ]
    ]
    filters = {"sp": sp, "dm": dm, "bot": bot, "tu": tu, "den": den}
    keep = {k: str(v) for k, v in {"q": q, "bh": bh, **filters}.items() if v}
    n_left = await session.scalar(
        select(func.count(InventoryItem.id))
        .join(Product, Product.id == InventoryItem.product_id)
        .where(InventoryItem.status == InventoryStatus.AVAILABLE, Product.partner_id.is_(None))
    )
    return await render(
        request,
        session,
        identity,
        "kho.html",
        title="Kho · đã bán",
        section="san-pham",
        tab="ban",
        sold=sold,
        total=len(matched),
        n_left=n_left,
        q=q,
        bh=bh,
        f=filters,
        n_filters=sum(1 for v in filters.values() if v),
        WARRANTY=WARRANTY,
        products=list(
            await session.scalars(
                select(Product)
                .where(
                    Product.product_type.in_((ProductType.AUTO_STOCK, ProductType.API_ACCOUNT)),
                    Product.partner_id.is_(None),
                )
                .order_by(Product.name)
            )
        ),
        categories=list(await session.scalars(select(Category).order_by(Category.name))),
        bot_list=list(
            await session.scalars(select(BotInstance).order_by(BotInstance.display_name))
        ),
        more=urlencode({**keep, "trang": trang + 1}) if SOLD_PAGE * trang < len(matched) else "",
    )


async def stock_product(session, product_id: uuid.UUID) -> Product:
    product = await session.get(Product, product_id)
    if product is None or product.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    await own_stock_page(session, product)
    return product


async def own_stock_page(session, product: Product) -> None:
    """Hàng kho riêng có trang kho của nó: chuyển sang đó, không sửa kho ở trang chung."""
    if kind := await ext.stock_kind_for(session, product.id):
        raise HTTPException(303, headers={"Location": f"{P}{kind.stock_path(product.id)}"})


@router.get("/kho/{product_id}")
async def product_stock_page(
    product_id: uuid.UUID, request: Request, identity: Owner, session: Session
):
    product = await stock_product(session, product_id)
    items = list(
        await session.scalars(
            select(InventoryItem)
            .where(InventoryItem.product_id == product.id)
            .order_by(
                InventoryItem.status != InventoryStatus.AVAILABLE, InventoryItem.created_at.desc()
            )
            .limit(300)  # shortcut: 300 dòng đầu (còn hàng trước), đủ cho kho hiện tại
        )
    )
    counts = dict(
        (
            await session.execute(
                select(InventoryItem.status, func.count(InventoryItem.id))
                .where(InventoryItem.product_id == product.id)
                .group_by(InventoryItem.status)
            )
        ).all()
    )
    mapping = await session.scalar(  # nhiều nguồn: nguồn đang bật tự mua (nếu có) quyết định
        select(SupplierProduct)
        .where(SupplierProduct.product_id == product.id)
        .order_by(SupplierProduct.is_enabled.desc())
        .limit(1)
    )
    return await render(
        request,
        session,
        identity,
        "kho_sp.html",
        title=f"Kho · {product.name}",
        section="san-pham",
        p=product,
        category=await session.get(Category, product.category_id),
        rows=[
            {"i": i, "text": mask(i, i.status == InventoryStatus.SOLD), "st": ITEM_STATUS[i.status]}
            for i in items
        ],
        n_left=counts.get(InventoryStatus.AVAILABLE, 0),
        n_sold=counts.get(InventoryStatus.SOLD, 0),
        n_total=sum(counts.values()),
        mapping=mapping,
        auto=product.product_type == ProductType.AUTO_STOCK,
    )


@router.post("/kho/{product_id}")
async def add_stock(
    product_id: uuid.UUID,
    identity: Checked,
    session: Session,
    payloads: Annotated[str, Form(min_length=1, max_length=500_000)],
    cost_vnd: Annotated[int, Form(ge=0)] = 0,
):
    product = await stock_product(session, product_id)
    back = f"{P}/kho/{product.id}"
    existing = set()
    for item in await session.scalars(
        select(InventoryItem).where(
            InventoryItem.product_id == product.id,
            InventoryItem.status != InventoryStatus.SOLD,
        )
    ):
        try:
            existing.add(decrypt_secret(item.encrypted_payload).strip())
        except Exception:
            pass
    fresh, skipped = new_lines(payloads, existing)
    if not fresh:
        return go(with_msg(back, "loi", "Không có dòng mới: các dòng trống hoặc đã có trong kho"))
    note = f"Đã thêm {len(fresh)} dòng vào kho" + (f", bỏ {skipped} dòng trùng" if skipped else "")
    return await run_old(
        back,
        lambda: old.add_inventory(
            product.id, identity.username, session, payloads="\n".join(fresh), cost_vnd=cost_vnd
        ),
        note,
    )


async def owner_item(session, item_id: uuid.UUID) -> tuple[InventoryItem, Product]:
    item = await session.get(InventoryItem, item_id)
    product = await session.get(Product, item.product_id) if item else None
    if product is None or product.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy dòng kho")
    await own_stock_page(session, product)
    return item, product


@router.post("/kho/{product_id}/xoa-nhieu")
async def delete_items(
    product_id: uuid.UUID,
    identity: Checked,
    session: Session,
    dong: Annotated[list[uuid.UUID] | None, Form()] = None,
):
    product = await stock_product(session, product_id)
    return await run_old(
        f"{P}/kho/{product.id}",
        lambda: old.bulk_delete_inventory_items(
            product.id, identity.username, session, dong or []
        ),
    )


@router.get("/kho/dong/{item_id}")
async def item_page(item_id: uuid.UUID, request: Request, identity: Owner, session: Session):
    item, product = await owner_item(session, item_id)
    editable = item.status in (InventoryStatus.AVAILABLE, InventoryStatus.DISABLED)
    return await render(
        request,
        session,
        identity,
        "kho_sua.html",
        title="Sửa dòng kho",
        section="san-pham",
        i=item,
        p=product,
        payload=decrypt_secret(item.encrypted_payload) if editable else "",
        editable=editable,
        st=ITEM_STATUS[item.status],
    )


@router.post("/kho/dong/{item_id}")
async def save_item(
    item_id: uuid.UUID,
    identity: Checked,
    session: Session,
    payload: Annotated[str, Form(min_length=1, max_length=10000)],
    cost_vnd: Annotated[int, Form(ge=0)] = 0,
    item_status: Annotated[InventoryStatus, Form()] = InventoryStatus.AVAILABLE,
):
    item, product = await owner_item(session, item_id)
    return await run_old(
        f"{P}/kho/{product.id}",
        lambda: old.update_inventory_item(
            item_id,
            identity.username,
            session,
            payload=payload,
            cost_vnd=cost_vnd,
            item_status=item_status,
        ),
        "Đã lưu dòng kho",
    )


@router.post("/kho/dong/{item_id}/xoa")
async def delete_item(item_id: uuid.UUID, identity: Checked, session: Session):
    item, product = await owner_item(session, item_id)
    sold = item.status == InventoryStatus.SOLD
    note = "Đã xoá nội dung (giữ lịch sử đơn)" if sold else "Đã xoá dòng kho"
    return await run_old(
        f"{P}/kho/{product.id}",
        lambda: old.delete_inventory_item(
            item_id, identity.username, session, return_product_id=product.id
        ),
        note,
    )
