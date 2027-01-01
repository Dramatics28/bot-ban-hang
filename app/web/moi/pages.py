"""Trang khung của web mới: tệp tĩnh, đăng nhập/đăng xuất, Giao diện, Menu, tìm nhanh, chọn bot."""

import re
import unicodedata
import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.db.session import get_session
from app.models.catalog import Product, ProductStatus
from app.models.order import Order, OrderItem
from app.models.organization import AdminRole, AdminUiPref, Store
from app.models.supplier import SupplierConnection, SupplierProduct
from app.models.user import User
from app.services.admin_auth import (
    SESSION_SECONDS,
    authenticate,
    client_ip,
    create_session_token,
    login_blocked,
    read_session_token,
    record_login_failure,
)
from app.services.revenue_summary import revenue_summary
from app.web.admin import mark_all_admin_notifications_read
from app.web.moi import router
from app.web.moi.core import (
    DEFAULT_PREFS,
    ENV,
    PALETTES,
    RADII,
    SIZES,
    STATICS,
    THEMES,
    VN,
    Checked,
    Owner,
    P,
    clean_prefs,
    csrf_token,
    csrf_valid,
    dt,
    render,
    vnd,
    with_csrf_cookie,
)
from app.web.moi.images import thumb_url
from app.web.moi.orders import order_state

Session = Annotated[AsyncSession, Depends(get_session)]


def safe_next(target: str, fallback: str = P) -> str:
    """Chỉ quay về trang trong web mới (chặn chuyển hướng ra ngoài: //evil, https://…)."""
    if target == P or (target.startswith(P + "/") and not target.startswith("//")):
        return target
    return fallback


def go(target: str) -> RedirectResponse:
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


# ---------- tệp tĩnh (css, js, phông) ----------
@router.get("/tep/{name:path}")
async def static_file(name: str) -> FileResponse:
    for static in STATICS:
        path = (static / name).resolve()
        if path.is_relative_to(static.resolve()) and path.is_file():
            break
    else:
        raise HTTPException(404)
    # Đường dẫn luôn kèm ?v=<mã phiên bản tệp> nên cho trình duyệt giữ lâu.
    return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})


# ---------- đăng nhập ----------
async def _login_page(
    request: Request, session: AsyncSession, nxt: str, error: str = ""
) -> HTMLResponse:
    signup = await session.scalar(select(Store.partner_signup).order_by(Store.created_at).limit(1))
    page = ENV.get_template("dang_nhap.html").render(
        csrf=csrf_token(request, ""), next=nxt, error=error, prefs=DEFAULT_PREFS,
        signup=bool(signup),
    )
    return with_csrf_cookie(request, HTMLResponse(page, headers={"Cache-Control": "no-store"}))


@router.get("/dang-nhap")
async def login_page(request: Request, session: Session, next: str = P):
    identity = read_session_token(request.cookies.get("admin_session", ""))
    if identity and identity.role == AdminRole.OWNER:
        return go(safe_next(next))
    return await _login_page(request, session, safe_next(next))


@router.post("/dang-nhap")
async def login(
    request: Request,
    session: Session,
    username: Annotated[str, Form(max_length=255)] = "",
    password: Annotated[str, Form(max_length=255)] = "",
    csrf: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = P,
):
    nxt = safe_next(next)
    if not csrf_valid(request, csrf, ""):
        return await _login_page(request, session, nxt, "Trang đăng nhập đã cũ, hãy thử lại.")
    ip = client_ip(request)
    if await login_blocked(session, username, ip):
        return await _login_page(request, session, nxt, "Sai quá nhiều lần. Hãy đợi 15 phút rồi thử lại.")
    identity = await authenticate(session, username, password)
    if identity is None:
        await record_login_failure(session, username, ip)
        return await _login_page(request, session, nxt, "Sai tên đăng nhập hoặc mật khẩu.")
    # Nhân viên / CTV vẫn vào được trang của họ như ở trang đăng nhập cũ.
    destination = {AdminRole.PARTNER: "/partner", AdminRole.STAFF: "/staff"}.get(identity.role, nxt)
    response = go(destination)
    response.set_cookie(
        "admin_session",
        create_session_token(identity),
        httponly=True,
        secure=get_settings().is_production,
        samesite="strict",
        max_age=SESSION_SECONDS,
    )
    return response


@router.post("/dang-xuat")
async def logout(_: Checked):
    response = go(f"{P}/dang-nhap")
    response.delete_cookie("admin_session")
    return response


# ---------- Giao diện (lưu theo từng admin) ----------
@router.get("/giao-dien")
async def appearance(request: Request, identity: Owner, session: Session):
    # Khung xem trước dùng số thật hôm nay + một sản phẩm đang bán, không dùng số mẫu.
    today = (await revenue_summary(session))["daily"][-1:]
    row = today[0] if today and today[0]["date"] == datetime.now(VN).date().isoformat() else None
    product = await session.scalar(
        select(Product)
        .options(selectinload(Product.category))
        .where(Product.status == ProductStatus.ACTIVE)
        .order_by(Product.is_pinned.desc(), Product.sort_order)
        .limit(1)
    )
    return await render(
        request,
        session,
        identity,
        "giao_dien.html",
        title="Giao diện",
        section="cai-dat",
        THEMES=THEMES,
        PALETTES=PALETTES,
        RADII=RADII,
        SIZES=SIZES,
        prev_rev=row["revenue_vnd"] if row else 0,
        prev_lai=(row["revenue_vnd"] - row["cost_vnd"]) if row else 0,
        prev_orders=row["orders"] if row else 0,
        prev_product=product,
    )


@router.post("/giao-dien")
async def save_appearance(
    identity: Checked,
    session: Session,
    kieu: Annotated[str, Form()] = "b",
    doi_kieu: Annotated[str, Form()] = "",
    mau: Annotated[str, Form()] = "",
    bo: Annotated[str, Form()] = "",
    co: Annotated[str, Form()] = "",
    mac_dinh: Annotated[str, Form()] = "",
):
    prefs = dict(DEFAULT_PREFS) if mac_dinh else clean_prefs(doi_kieu or kieu, mau, bo, co)
    row = await session.get(AdminUiPref, identity.username)
    if row and row.prefs.get("anh"):
        prefs["anh"] = row.prefs["anh"]  # giữ ảnh đại diện (avatar.py)
    if row is None:
        session.add(AdminUiPref(username=identity.username, prefs=prefs))
    else:
        row.prefs = prefs
    await session.commit()
    return go(f"{P}/giao-dien?ok=" + quote("Đã lưu giao diện"))


# ---------- Menu (điện thoại) ----------
@router.get("/menu")
async def menu(request: Request, identity: Owner, session: Session):
    customers = int(await session.scalar(select(func.count(User.id))) or 0)
    return await render(
        request, session, identity, "menu.html", title="Menu", section="menu", customers=customers
    )


# ---------- chọn bot đang xem ----------
@router.get("/xem")
async def pick_bot(_: Owner, bot: str = "", next: str = P):
    response = go(safe_next(next))
    try:
        value = str(uuid.UUID(bot)) if bot else ""
    except ValueError:
        value = ""
    if value:
        response.set_cookie("moi_bot", value, httponly=True, samesite="lax", path=P)
    else:
        response.delete_cookie("moi_bot", path=P)
    return response


# ---------- chuông: đánh dấu đã đọc hết ----------
@router.post("/thong-bao/doc-het")
async def read_all(identity: Checked, session: Session, next: Annotated[str, Form()] = P):
    await mark_all_admin_notifications_read(admin=identity.username, session=session, group="")
    return go(safe_next(next))


# ---------- tìm nhanh (Ctrl+K, /) ----------
@router.get("/tim")
async def quick_search(
    _: Owner, session: Session, q: Annotated[str, Query(max_length=100)] = ""
) -> JSONResponse:
    text = q.strip()
    empty = {"don": [], "kh": [], "sp": [], "nguon": []}
    if not text:
        return JSONResponse(empty)
    like = f"%{text}%"
    uname = f"%{text.lstrip('@')}%"
    # Mã đơn gõ thiếu gạch ("p5czw evtv9") vẫn ra DH-P5CZW-EVTV9.
    code = "%" + "%".join(c for c in text.upper() if c.isalnum()) + "%"
    orders = list(
        await session.scalars(
            select(Order)
            .join(User)
            .options(selectinload(Order.user), selectinload(Order.items))
            .where(
                or_(
                    Order.order_code.ilike(like),
                    func.replace(Order.order_code, "-", "").ilike(code),
                    User.telegram_username.ilike(uname),
                    User.first_name.ilike(like),
                    cast(User.telegram_user_id, String).like(like),
                    Order.items.any(OrderItem.product_name_snapshot.ilike(like)),
                )
            )
            .order_by(Order.created_at.desc())
            .limit(20)
        )
    )
    users = list(
        await session.scalars(
            select(User)
            .where(
                or_(
                    User.telegram_username.ilike(uname),
                    User.first_name.ilike(like),
                    User.last_name.ilike(like),
                    cast(User.telegram_user_id, String).like(like),
                )
            )
            .order_by(User.last_seen_at.desc())
            .limit(20)
        )
    )
    counts = (
        dict(
            (
                await session.execute(
                    select(Order.user_id, func.count(Order.id))
                    .where(Order.user_id.in_([u.id for u in users]))
                    .group_by(Order.user_id)
                )
            ).all()
        )
        if users
        else {}
    )
    products = list(
        await session.scalars(
            select(Product)
            .options(selectinload(Product.category))
            .where(Product.name.ilike(like))
            .order_by(Product.name)
            .limit(20)
        )
    )
    def user_name(u: User) -> str:
        return " ".join(x for x in (u.first_name, u.last_name) if x) or "Khách Telegram"

    result = {
        "don": [
            {
                "id": o.order_code,
                "ten": user_name(o.user),
                "u": f"@{o.user.telegram_username}" if o.user.telegram_username else "",
                "tid": str(o.user.telegram_user_id),
                "sp": o.items[0].product_name_snapshot if o.items else "—",
                "luc": dt(o.created_at, "%d/%m %H:%M"),
                "tien": vnd(o.total_vnd),
                "tt": order_state(o)[0],
                "tone": order_state(o)[1],
                "h": f"{P}/don-hang/{o.id}",
            }
            for o in orders
        ],
        "kh": [
            {
                "ten": user_name(u),
                "u": f"@{u.telegram_username}" if u.telegram_username else "",
                "tid": str(u.telegram_user_id),
                "don": str(counts.get(u.id, 0)),
                "h": f"{P}/khach-hang/{u.id}",
            }
            for u in users
        ],
        "sp": [
            {
                "ten": p.name,
                "dm": p.category.name if p.category else "",
                "tt": "Đang bán" if p.status.value == "ACTIVE" else "Đang ẩn",
                "gia": vnd(p.price_vnd),
                "img": thumb_url(p, "sp", p.category),
                "em": p.icon_emoji or "",
                "h": f"{P}/san-pham/{p.id}",
            }
            for p in products
        ],
        "nguon": await _source_hits(session, text),
    }
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _fold(text: str) -> str:
    """Như nz() ở tim.js: bỏ dấu, đ→d, chữ thường."""
    text = unicodedata.normalize("NFD", text.replace("đ", "d").replace("Đ", "d"))
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


async def _source_hits(session: AsyncSession, text: str) -> list[dict]:
    """Hàng của mọi nguồn API, cả món chưa có trong shop và món hết hàng (bản lưu lúc đồng bộ)."""
    folded, packed = _fold(text).strip(), re.sub(r"[^a-z0-9]", "", _fold(text))
    linked = {
        (m.supplier_id, m.external_product_id)
        for m in await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id.is_not(None))
        )
    }
    hits = []
    for conn in await session.scalars(
        select(SupplierConnection).where(SupplierConnection.partner_id.is_(None))
    ):
        for row in conn.catalog_snapshot or []:
            name, ext = str(row.get("name") or ""), str(row.get("id") or "")
            if not name:
                continue
            fname = _fold(name)
            if not (
                folded in fname
                or (len(packed) > 1 and packed in re.sub(r"[^a-z0-9]", "", fname))
                or text == ext
            ):
                continue
            hits.append({
                "ten": name,
                "id": ext,
                "nguon": conn.display_name,
                "gia": vnd(int(row.get("price") or 0)),
                "ton": int(row.get("stock") or 0),
                "lk": (conn.id, ext) in linked,
                "h": f"{P}/nguon-api/{conn.id}/hang?q={quote(name)}",
            })
    hits.sort(key=lambda h: (h["ton"] < 1, _fold(h["ten"])))  # còn hàng lên trước
    return hits[:50]
