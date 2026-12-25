"""Cài đặt › Admin & nhân viên, Dọn dữ liệu. Mọi thao tác gọi lại đúng hàm của web cũ (admin.py)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, Form, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.organization import (
    AdminAccount,
    AdminNotification,
    AdminRole,
    BotInstance,
    StaffBotAccess,
)
from app.services.tenancy import get_default_context
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.orders import go
from app.web.moi.sources import run_old, with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
Bots = Annotated[list[uuid.UUID] | None, Form()]
STAFF = f"{P}/nhan-vien"
CLEAN = f"{P}/don-du-lieu"


@router.get("/nhan-vien")
async def staff_page(request: Request, identity: Owner, session: Session):
    store, _ = await get_default_context(session)
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.display_name)
        )
    )
    accounts = list(
        await session.scalars(
            select(AdminAccount)
            .where(AdminAccount.store_id == store.id, AdminAccount.role == AdminRole.STAFF)
            .order_by(AdminAccount.username)
        )
    )
    given: dict[uuid.UUID, set[uuid.UUID]] = {}
    for account_id, bot_id in (
        await session.execute(
            select(StaffBotAccess.account_id, StaffBotAccess.bot_instance_id).where(
                StaffBotAccess.account_id.in_([a.id for a in accounts])
            )
        )
    ).all():
        given.setdefault(account_id, set()).add(bot_id)
    return await render(
        request,
        session,
        identity,
        "nhan_vien.html",
        title="Admin & nhân viên",
        section="cai-dat",
        owner=get_settings().admin_username,
        bot_list=bots,
        staff=[{"a": a, "bots": given.get(a.id, set())} for a in accounts],
    )


@router.post("/nhan-vien")
async def create_staff(
    identity: Checked,
    session: Session,
    username: Annotated[str, Form(min_length=4, max_length=64)],
    password: Annotated[str, Form(min_length=10, max_length=200)],
    bot_ids: Bots = None,
):
    return await run_old(
        STAFF,
        lambda: old.create_staff_account(
            identity.username, session, username=username, password=password, bot_ids=bot_ids
        ),
        "Đã tạo tài khoản nhân viên. Lần đầu đăng nhập họ phải đổi mật khẩu",
    )


@router.post("/nhan-vien/{account_id}/bot")
async def staff_bots(
    account_id: uuid.UUID, identity: Checked, session: Session, bot_ids: Bots = None
):
    return await run_old(
        STAFF,
        lambda: old.update_staff_bots(account_id, identity.username, session, bot_ids=bot_ids),
        "Đã lưu bot được giao",
    )


@router.post("/nhan-vien/{account_id}/bat-tat")
async def staff_toggle(
    account_id: uuid.UUID, identity: Checked, session: Session, enabled: Annotated[bool, Form()]
):
    return await run_old(
        STAFF,
        lambda: old.toggle_staff_account(account_id, identity.username, session, enabled=enabled),
        "Đã mở lại tài khoản" if enabled else "Đã khoá tài khoản, nhân viên bị đăng xuất",
    )


@router.post("/nhan-vien/{account_id}/mat-khau")
async def staff_password(
    account_id: uuid.UUID,
    identity: Checked,
    session: Session,
    password: Annotated[str, Form(min_length=10, max_length=200)],
):
    return await run_old(
        STAFF,
        lambda: old.reset_staff_password(account_id, identity.username, session, password=password),
        "Đã đặt lại mật khẩu. Nhân viên phải đổi lại khi đăng nhập",
    )


@router.post("/nhan-vien/{account_id}/telegram")
async def staff_telegram(
    account_id: uuid.UUID,
    identity: Checked,
    session: Session,
    telegram_id: Annotated[str, Form(max_length=20)] = "",
):
    """ID Telegram của nhân viên: nhận báo đơn của sản phẩm được gán và trả lời tin để giao."""
    account = await session.get(AdminAccount, account_id)
    if account is None or account.role != AdminRole.STAFF:
        return go(with_msg(STAFF, "loi", "Không tìm thấy nhân viên"))
    raw = telegram_id.strip()
    if raw and not (raw.isdigit() and 0 < int(raw) < 10**15):
        return go(with_msg(STAFF, "loi", "ID Telegram là dãy số, ví dụ 123456789"))
    account.telegram_user_id = int(raw) if raw else None
    session.add(AuditLog(
        actor=identity.username, action="STAFF_TELEGRAM_SET", entity_type="admin_account",
        entity_id=account.id, details={"telegram_user_id": account.telegram_user_id},
    ))
    await session.commit()
    return go(with_msg(STAFF, "ok", "Đã lưu ID Telegram của nhân viên"))


# ---------- Dọn dữ liệu ----------
@router.get("/don-du-lieu")
async def cleanup_page(request: Request, identity: Owner, session: Session):
    now = datetime.now(UTC)

    async def orders_before(cutoff: datetime) -> int:
        query = old._purgeable_orders_query(cutoff).subquery()
        return int(await session.scalar(select(func.count()).select_from(query)) or 0)

    production = get_settings().is_production
    old_orders = await orders_before(now - timedelta(days=30))
    notices = int(
        await session.scalar(
            select(func.count(AdminNotification.id)).where(
                AdminNotification.is_read.is_(True),
                AdminNotification.created_at < now - timedelta(days=90),
            )
        )
        or 0
    )
    return await render(
        request,
        session,
        identity,
        "don_du_lieu.html",
        title="Dọn dữ liệu",
        section="cai-dat",
        old_orders=old_orders,
        test_orders=old_orders if production else await orders_before(now),
        notices=notices,
        production=production,
    )


@router.post("/don-du-lieu")
async def cleanup(
    identity: Checked,
    session: Session,
    password: Annotated[str, Form(max_length=255)],
    confirmation: Annotated[str, Form(max_length=20)],
    include_recent: Annotated[bool, Form()] = False,
):
    response = await old.purge_old_data(
        identity.username,
        session,
        password=password,
        confirmation=confirmation,
        include_recent=include_recent,
    )
    query = parse_qs(urlsplit(response.headers.get("location", "")).query)
    if "error" in query:
        return go(with_msg(CLEAN, "loi", query["error"][0]))
    return go(with_msg(CLEAN, "ok", f"Đã dọn {query.get('cleaned', ['0'])[0]} bản ghi"))
