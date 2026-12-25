"""CTV: thêm, tạm dừng/bật lại, duyệt bot của CTV. Trang làm việc của chính CTV ở app/web/partner.py."""

import uuid
from typing import Annotated

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.order import Order
from app.models.organization import (
    AdminAccount,
    AdminRole,
    BotApprovalStatus,
    BotInstance,
    Partner,
    PartnerStatus,
)
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.sources import run_old

Session = Annotated[AsyncSession, Depends(get_session)]
CTV = f"{P}/ctv"
STATUS = {
    PartnerStatus.ACTIVE: ("ok", "Hoạt động"),
    PartnerStatus.PAUSED: ("warn", "Tạm dừng"),
    PartnerStatus.SUSPENDED: ("bad", "Đã khoá"),
    PartnerStatus.ARCHIVED: ("idle", "Lưu trữ"),
}


@router.get("/ctv")
async def partners_page(request: Request, identity: Owner, session: Session):
    partners = list(await session.scalars(select(Partner).order_by(Partner.created_at.desc())))
    logins = {
        a.partner_id: a.username
        for a in await session.scalars(
            select(AdminAccount).where(AdminAccount.role == AdminRole.PARTNER)
        )
    }
    orders = dict(
        (
            await session.execute(
                select(Order.partner_id, func.count(Order.id))
                .where(Order.partner_id.is_not(None))
                .group_by(Order.partner_id)
            )
        ).all()
    )
    names = {p.id: p.display_name for p in partners}
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.partner_id.is_not(None))
            .order_by(BotInstance.display_name)
        )
    )
    return await render(
        request,
        session,
        identity,
        "ctv.html",
        title="CTV",
        section="ctv",
        rows=[
            {
                "p": p,
                "login": logins.get(p.id, "Chưa có"),
                "orders": orders.get(p.id, 0),
                "st": STATUS[p.status],
            }
            for p in partners
        ],
        ctv_bots=[
            {
                "b": b,
                "ctv": names.get(b.partner_id, "—"),
                "approved": b.approval_status == BotApprovalStatus.APPROVED,
            }
            for b in bots
        ],
    )


@router.post("/ctv")
async def add_partner(
    identity: Checked,
    session: Session,
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    login_username: Annotated[str, Form(min_length=4, max_length=64)],
    login_password: Annotated[str, Form(min_length=8, max_length=128)],
    telegram_username: Annotated[str, Form(max_length=64)] = "",
    commission_percent: Annotated[float, Form(ge=0, le=100)] = 0,
    notes: Annotated[str, Form(max_length=1000)] = "",
):
    return await run_old(
        CTV,
        lambda: old.create_partner(
            identity.username,
            session,
            display_name=display_name,
            telegram_username=telegram_username,
            login_username=login_username,
            login_password=login_password,
            commission_percent=commission_percent,
            notes=notes,
        ),
        "Đã thêm CTV",
    )


@router.post("/ctv/{partner_id}/trang-thai")
async def partner_status(
    partner_id: uuid.UUID,
    identity: Checked,
    session: Session,
    new_status: Annotated[PartnerStatus, Form()],
):
    return await run_old(
        CTV,
        lambda: old.update_partner_status(
            partner_id, identity.username, session, new_status=new_status
        ),
        "Đã bật lại CTV. Bot của CTV vẫn tắt, bật từng bot ở dưới"
        if new_status == PartnerStatus.ACTIVE
        else "Đã tạm dừng CTV và tắt bot của họ",
    )


@router.post("/ctv/bot/{bot_id}/{viec}")
async def partner_bot(bot_id: uuid.UUID, viec: str, identity: Checked, session: Session):
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.partner_id is None or viec not in ("duyet", "bat-tat"):
        raise HTTPException(404, "Không tìm thấy bot CTV")
    if viec == "duyet":
        return await run_old(
            CTV,
            lambda: old.approve_partner_bot(bot_id, identity.username, session),
            "Đã duyệt và bật bot",
        )
    return await run_old(
        CTV,
        lambda: old.toggle_bot_instance(bot_id, identity.username, session),
        "Đã tắt bot" if bot.is_enabled else "Đã bật bot",
    )
