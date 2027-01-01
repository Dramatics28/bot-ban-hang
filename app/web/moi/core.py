"""Lõi web quản trị mới /admin-moi: đăng nhập (chỉ chủ cửa hàng), CSRF, khung trang B/D.

Chạy song song với /admin cũ, dùng chung dữ liệu và cookie đăng nhập `admin_session`.
Thao tác ghi đều gọi lại đúng hàm của web cũ/service, web mới chỉ vẽ lại giao diện.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ext
from app.core.config import get_settings
from app.models.organization import AdminRole, AdminUiPref, BotApprovalStatus, BotInstance
from app.models.supplier import SupplierConnection
from app.services.admin_auth import SessionIdentity, read_session_token
from app.services.admin_overview import (
    count_manual_waiting,
    count_unread_notifications,
    latest_unread_notifications,
    supplier_balance_state,
    time_ago_vi,
)
from app.services.tenancy import get_or_create_default_store

P = "/admin-moi"
HERE = Path(__file__).parent
# trang riêng của shop (nếu có) để templates/ và static/ ở app/rieng/web
WEB_DIRS = [HERE] + ([HERE.parents[1] / "rieng" / "web"] if ext.private_package() else [])
STATICS = [d / "static" for d in WEB_DIRS]
VN = ZoneInfo("Asia/Ho_Chi_Minh")
HEARTBEAT_FRESH = timedelta(seconds=75)  # như Tổng quan web cũ: cron chạy bot mỗi phút

# Kiểu B/D + bộ màu như bản mẫu (tokens.css); bo góc, cỡ chữ: moi.css.
THEMES = {"b": "Kiểu B", "d": "Kiểu D"}
PALETTES = {
    "": ("Màu gốc", "Màu riêng của từng kiểu"),
    "xanh": ("Xanh dương", "Tươi, dễ nhìn"),
    "tim": ("Tím", "Nhấn vàng"),
    "ngoc": ("Xanh ngọc", "Dịu mắt"),
    "cam": ("Cam ấm", "Ấm, nổi bật"),
    "toi": ("Nền tối", "Đỡ chói ban đêm"),
}
RADII = {"it": "Ít", "": "Vừa", "nhieu": "Nhiều"}
SIZES = {"nho": "Nhỏ", "": "Vừa", "lon": "Lớn"}
DEFAULT_PREFS = {"kieu": "b", "mau": "", "bo": "", "co": ""}


def vnd(value) -> str:
    return f"{int(value or 0):,}".replace(",", ".") + "đ"


def kk(value) -> str:
    value = int(value or 0)
    if abs(value) < 1000:
        return f"{value}đ"
    if round(abs(value) / 1000, 1) >= 1000:  # 1.112.300 → "1,11tr" (trước hiện "1112,3k")
        return f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".").replace(".", ",") + "tr"
    return f"{value / 1000:.1f}".rstrip("0").rstrip(".").replace(".", ",") + "k"


def aware(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def dt(moment: datetime | None, fmt: str = "%d/%m/%Y · %H:%M") -> str:
    return aware(moment).astimezone(VN).strftime(fmt) if moment else "—"


ENV = Environment(
    loader=ChoiceLoader([FileSystemLoader(d / "templates") for d in WEB_DIRS]),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)
ENV.filters.update(vnd=vnd, kk=kk, dt=dt, q=lambda v: quote(str(v or ""), safe=""))
ENV.globals.update(P=P, ext_nav=ext.nav, otp_label=ext.otp_label, type_label=ext.type_label)


def _asset_version() -> str:
    digest = hashlib.sha1()
    for path in sorted(p for static in STATICS for p in static.rglob("*")):
        if path.is_file():
            digest.update(f"{path.name}{path.stat().st_mtime_ns}".encode())
    return digest.hexdigest()[:10]


ENV.globals["V"] = _asset_version()


# ---------- đăng nhập + CSRF ----------
def owner(request: Request) -> SessionIdentity:
    identity = read_session_token(request.cookies.get("admin_session", ""))
    if identity is None:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise HTTPException(
            status.HTTP_303_SEE_OTHER,
            "Cần đăng nhập",
            headers={"Location": f"{P}/dang-nhap?next={quote(target, safe='')}"},
        )
    if identity.role != AdminRole.OWNER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Web quản trị mới chỉ dành cho chủ cửa hàng")
    return identity


Owner = Annotated[SessionIdentity, Depends(owner)]


def _nonce(request: Request) -> str:
    nonce = request.cookies.get("moi_csrf")
    if not nonce:
        nonce = getattr(request.state, "new_csrf", None) or secrets.token_urlsafe(24)
        request.state.new_csrf = nonce
    return nonce


def csrf_token(request: Request, username: str) -> str:
    message = f"csrf|{_nonce(request)}|{username}".encode()
    return hmac.new(get_settings().app_secret.encode(), message, hashlib.sha256).hexdigest()[:40]


def csrf_valid(request: Request, token: str, username: str) -> bool:
    # Phải có sẵn cookie: không có thì mã trong form chắc chắn không phải do trang này cấp.
    return bool(request.cookies.get("moi_csrf")) and hmac.compare_digest(
        token, csrf_token(request, username)
    )


def checked(
    request: Request, identity: Owner, csrf: Annotated[str, Form()] = ""
) -> SessionIdentity:
    """Mọi form POST của web mới: phải là chủ cửa hàng + mã CSRF đúng."""
    if not csrf_valid(request, csrf, identity.username):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Phiên làm việc đã đổi, hãy tải lại trang rồi thử lại"
        )
    return identity


Checked = Annotated[SessionIdentity, Depends(checked)]


def with_csrf_cookie(request: Request, response):
    nonce = getattr(request.state, "new_csrf", None)
    if nonce:
        response.set_cookie(
            "moi_csrf",
            nonce,
            httponly=True,
            secure=get_settings().is_production,
            samesite="strict",
            path=P,
        )
    return response


# ---------- giao diện theo admin ----------
async def load_prefs(session: AsyncSession, username: str) -> dict:
    row = await session.get(AdminUiPref, username)
    prefs = {**DEFAULT_PREFS, **(row.prefs if row else {})}
    return prefs


def clean_prefs(kieu: str, mau: str, bo: str, co: str) -> dict:
    return {
        "kieu": kieu if kieu in THEMES else "b",
        "mau": mau if mau in PALETTES else "",
        "bo": bo if bo in RADII else "",
        "co": co if co in SIZES else "",
    }


# ---------- dữ liệu khung trang: trạng thái bot, chuông, huy hiệu nguồn ----------
@dataclass
class BotRow:
    id: object
    name: str
    sub: str
    tone: str  # ok | bad | idle
    label: str
    last: str


def bot_rows(bots: list[BotInstance], now: datetime) -> list[BotRow]:
    rows = []
    for bot in bots:
        seen = aware(bot.last_runtime_heartbeat_at)
        sub = f"@{bot.telegram_username}" if bot.telegram_username else "chưa có username"
        last = f"Lần chạy cuối {time_ago_vi(seen, now)}" if seen else "Chưa chạy lần nào"
        if not bot.is_enabled or bot.approval_status != BotApprovalStatus.APPROVED:
            rows.append(BotRow(bot.id, bot.display_name, sub, "idle", "Đang tắt", last))
        elif seen and now - seen <= HEARTBEAT_FRESH:
            rows.append(BotRow(bot.id, bot.display_name, sub, "ok", "Đang chạy", last))
        elif seen:
            stop = "Dừng " + time_ago_vi(seen, now).removesuffix(" trước")
            rows.append(BotRow(bot.id, bot.display_name, sub, "bad", stop, last))
        else:
            rows.append(BotRow(bot.id, bot.display_name, sub, "idle", "Chưa chạy", last))
    return rows


SEVERITY_TONE = {"ERROR": "bad", "WARNING": "warn", "SUCCESS": "ok", "INFO": "ok"}


def notification_href(item) -> str:
    if item.entity_type == "order" and item.entity_id:
        return f"{P}/don-hang/{item.entity_id}"
    if item.entity_type == "payment_attempt":
        return f"{P}/tai-chinh?loc=can-doi-soat"
    if item.entity_type == "supplier_connection" and item.entity_id:
        return f"{P}/nguon-api/{item.entity_id}"
    return ""


def scope_bot_id(request: Request) -> str:
    """Bot đang xem (menu tài khoản › Đang xem): lọc Tổng quan và Đơn hàng. Rỗng = tất cả bot."""
    return request.cookies.get("moi_bot", "")


async def shell_data(request: Request, session: AsyncSession, identity: SessionIdentity) -> dict:
    now = datetime.now(UTC)
    store = await get_or_create_default_store(session)
    bots = list(
        await session.scalars(
            select(BotInstance).order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )
    rows = bot_rows(bots, now)
    active = [r for r in rows if r.label != "Đang tắt"]
    worst = next((r for r in active if r.tone == "bad"), None)
    if worst:
        bot_head = (worst.tone, f"Bot {worst.label[0].lower()}{worst.label[1:]}")
    elif any(r.tone == "ok" for r in active):
        bot_head = ("ok", "Bot đang chạy")
    else:
        bot_head = ("idle", "Bot chưa chạy")
    sources = list(await session.scalars(
        select(SupplierConnection).where(SupplierConnection.partner_id.is_(None))
    ))
    empty = sum(
        supplier_balance_state(c, now).key == "low" and (c.balance_vnd or 0) <= 0 for c in sources
    )
    low = sum(supplier_balance_state(c, now).key == "low" for c in sources) - empty
    bell = [
        {
            "tone": SEVERITY_TONE.get(item.severity, "ok"),
            "title": item.title,
            "text": item.message.splitlines()[0][:140] if item.message else "",
            "ago": time_ago_vi(item.created_at, now).replace(" trước", ""),
            "href": notification_href(item) or f"{P}/thong-bao?loc=chua-doc",
        }
        for item in await latest_unread_notifications(session, limit=7)
    ]
    bell.sort(key=lambda x: {"bad": 0, "warn": 1}.get(x["tone"], 2))
    scope = scope_bot_id(request)
    return {
        "prefs": await load_prefs(session, identity.username),
        "shop_name": store.name or "Telegram Store",
        "scope_bot": next((r for r in rows if str(r.id) == scope), None),
        "bots": rows,
        "bot_head": bot_head,
        "src_empty": empty,
        "src_low": low,
        "src_badge": empty + low,
        "unread": await count_unread_notifications(session),
        "bell": bell,
        "manual_waiting": await count_manual_waiting(session, now),
    }


async def render(
    request: Request,
    session: AsyncSession,
    identity: SessionIdentity,
    template: str,
    **context,
) -> HTMLResponse:
    page = ENV.get_template(template).render(
        me=identity,
        csrf=csrf_token(request, identity.username),
        path=request.url.path,
        **(await shell_data(request, session, identity)),
        **context,
    )
    return with_csrf_cookie(request, HTMLResponse(page, headers={"Cache-Control": "no-store"}))
