"""Đăng ký tài khoản CTV (/admin-moi/dang-ky). Chỉ mở khi chủ shop bật công tắc ở trang CTV."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.models.audit import AuditLog
from app.models.organization import AdminAccount, AdminRole, Partner, PartnerStatus, Store
from app.services.admin_auth import (
    SESSION_SECONDS,
    SessionIdentity,
    client_ip,
    create_session_token,
    hash_password,
)
from app.services.admin_notifications import add_admin_notification
from app.services.partner_shop import ensure_main_shop
from app.services.tenancy import get_or_create_default_store
from app.web.moi import router
from app.web.moi.core import DEFAULT_PREFS, ENV, csrf_token, csrf_valid, with_csrf_cookie
from app.web.moi.pages import Session, go

USERNAME = re.compile(r"[a-z0-9._-]{4,64}")
MAX_TRIES = 10  # mỗi IP, trong 1 giờ
MAX_ACCOUNTS = 3  # mỗi IP, trong 24 giờ
CLOSED = "Hiện chưa mở đăng ký tài khoản mới."


async def signup_open(session) -> bool:
    return bool(
        await session.scalar(select(Store.partner_signup).order_by(Store.created_at).limit(1))
    )


def _page(request: Request, opened: bool, error: str = "", code: int = 200, **old) -> HTMLResponse:
    html = ENV.get_template("dang_ky.html").render(
        csrf=csrf_token(request, ""), prefs=DEFAULT_PREFS, opened=opened, error=error, old=old
    )
    return with_csrf_cookie(
        request, HTMLResponse(html, status_code=code, headers={"Cache-Control": "no-store"})
    )


async def _count(session, action: str, ip: str, hours: int) -> int:
    return int(
        await session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == action, AuditLog.reason == ip,
                AuditLog.created_at >= datetime.now(UTC) - timedelta(hours=hours),
            )
        )
        or 0
    )


@router.get("/dang-ky")
async def signup_page(request: Request, session: Session):
    opened = await signup_open(session)
    return _page(request, opened, code=200 if opened else 403)


@router.post("/dang-ky")
async def signup(
    request: Request,
    session: Session,
    display_name: Annotated[str, Form(max_length=255)] = "",
    username: Annotated[str, Form(max_length=255)] = "",
    password: Annotated[str, Form(max_length=255)] = "",
    password2: Annotated[str, Form(max_length=255)] = "",
    csrf: Annotated[str, Form()] = "",
):
    store = await get_or_create_default_store(session)
    if not store.partner_signup:
        return _page(request, False, code=403)
    name, login = display_name.strip(), username.strip().lower()

    def again(error: str, code: int = 400):
        return _page(request, True, error, code, display_name=name, username=login)

    if not csrf_valid(request, csrf, ""):
        return again("Trang đăng ký đã cũ, hãy thử lại.", 403)
    ip = client_ip(request)
    if (
        await _count(session, "PARTNER_SIGNUP_TRY", ip, 1) >= MAX_TRIES
        or await _count(session, "PARTNER_SIGNED_UP", ip, 24) >= MAX_ACCOUNTS
    ):
        return again("Bạn đăng ký quá nhiều lần. Hãy thử lại sau.", 429)
    store_id = store.id
    session.add(AuditLog(
        actor=login[:255] or "?", action="PARTNER_SIGNUP_TRY", entity_type="admin_account",
        reason=ip, details={},
    ))
    await session.commit()

    if not 2 <= len(name) <= 120:
        return again("Tên hiển thị cần từ 2 đến 120 ký tự.")
    if not USERNAME.fullmatch(login):
        return again("Tên đăng nhập từ 4 ký tự, chỉ gồm chữ không dấu, số, dấu . _ -")
    if not 8 <= len(password) <= 128:
        return again("Mật khẩu cần từ 8 đến 128 ký tự.")
    if password != password2:
        return again("Hai lần nhập mật khẩu chưa giống nhau.")
    taken = "Tên đăng nhập này đã có người dùng."
    if login == get_settings().admin_username.strip().lower() or await session.scalar(
        select(AdminAccount.id).where(func.lower(AdminAccount.username) == login)
    ):
        return again(taken)
    password_hash = await asyncio.to_thread(hash_password, password)
    partner = Partner(
        store_id=store_id, display_name=name, commission_basis_points=0, notes="Tự đăng ký",
        status=PartnerStatus.ACTIVE,
    )
    session.add(partner)
    try:
        await session.flush()
        account = AdminAccount(
            store_id=store_id, partner_id=partner.id, username=login, password_hash=password_hash,
            role=AdminRole.PARTNER, is_active=True, must_change_password=False,
        )
        session.add(account)
        await session.flush()
    except IntegrityError:  # hai người bấm cùng lúc
        await session.rollback()
        return again(taken)
    await ensure_main_shop(session, partner)
    session.add(AuditLog(
        actor=login, action="PARTNER_SIGNED_UP", entity_type="partner", entity_id=partner.id,
        reason=ip, details={},
    ))
    await add_admin_notification(
        session, store_id=store_id, category="SYSTEM", severity="INFO",
        title=f"CTV mới đăng ký: {name}", message=f"Tên đăng nhập {login}. Xem ở trang CTV.",
        entity_type="partner", entity_id=partner.id,
    )
    identity = SessionIdentity(role=AdminRole.PARTNER, username=login, account_id=account.id)
    await session.commit()
    response = go("/partner")
    response.set_cookie(
        "admin_session", create_session_token(identity), httponly=True,
        secure=get_settings().is_production, samesite="strict", max_age=SESSION_SECONDS,
    )
    return response


