"""CTV: thêm, tạm dừng/bật lại, duyệt bot của CTV. Trang làm việc của chính CTV ở app/web/partner.py."""

import uuid
from typing import Annotated

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.order import Order
from app.models.organization import (
    AdminAccount,
    AdminRole,
    BotApprovalStatus,
    BotInstance,
    BotPaymentAccount,
    Partner,
    PartnerStatus,
    PaymentAccount,
)
from app.models.payment import PaymentProviderCode
from app.services.tenancy import get_or_create_default_store
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.sources import go, run_old, with_msg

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
    accounts = list(
        await session.scalars(
            select(PaymentAccount)
            .where(PaymentAccount.partner_id.is_not(None))
            .order_by(PaymentAccount.created_at)
        )
    )
    receiving = dict(
        (
            await session.execute(
                select(BotPaymentAccount.bot_instance_id, BotPaymentAccount.payment_account_id)
                .where(BotPaymentAccount.is_enabled.is_(True))
            )
        ).all()
    )
    store = await get_or_create_default_store(session)
    return await render(
        request,
        session,
        identity,
        "ctv.html",
        signup=store.partner_signup,
        signup_url=(get_settings().public_base_url or str(request.base_url)).rstrip("/")
        + f"{P}/dang-ky",
        banks=old.VN_BANK_NAMES,
        accounts=[{"a": a, "ctv": names.get(a.partner_id, "—")} for a in accounts],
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
                "choices": [a for a in accounts if a.partner_id == b.partner_id],
                "now": receiving.get(b.id),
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


@router.post("/ctv/dang-ky")
async def toggle_signup(
    identity: Checked, session: Session, mo: Annotated[bool, Form()] = False
):
    """Công tắc "Cho phép tạo tài khoản". Tắt: không tạo mới được, tài khoản đã có vẫn dùng."""
    store = await get_or_create_default_store(session)
    store.partner_signup = mo
    session.add(
        AuditLog(
            actor=identity.username,
            action="PARTNER_SIGNUP_TOGGLED",
            entity_type="store",
            entity_id=store.id,
            details={"open": mo},
        )
    )
    await session.commit()
    return go(with_msg(CTV, "ok", "Đã mở đăng ký CTV" if mo else "Đã tắt đăng ký CTV"))


# ---------- tài khoản nhận tiền riêng của từng CTV ----------
async def _partner_account(session: AsyncSession, account_id: uuid.UUID) -> PaymentAccount:
    account = await session.get(PaymentAccount, account_id)
    if account is None or account.partner_id is None:  # tài khoản của shop: trang Thanh toán
        raise HTTPException(404, "Không tìm thấy tài khoản nhận tiền của CTV")
    return account


@router.post("/ctv/tai-khoan")
async def add_partner_account(
    identity: Checked,
    session: Session,
    partner_id: Annotated[uuid.UUID, Form()],
    bank_name: Annotated[str, Form(max_length=120)],
    account_number: Annotated[str, Form(max_length=80)],
    account_name: Annotated[str, Form(max_length=120)],
):
    partner = await session.get(Partner, partner_id)
    if partner is None:
        raise HTTPException(404, "Không tìm thấy CTV")
    return await run_old(
        CTV,
        lambda: old.create_payment_account(
            identity.username,
            session,
            display_name=f"{partner.display_name} · {bank_name.strip()}"[:120],
            provider_code=PaymentProviderCode.SIEUTHICODE,
            partner_id=str(partner_id),
            bank_name=bank_name,
            account_number=account_number,
            account_name=account_name,
            wallet_address="",
            credential="",
        ),
        "Đã thêm, đang tắt. Mở Webhook để lấy URL dán vào Siêu Thị Code rồi mới bật",
    )


@router.post("/ctv/tai-khoan/{account_id}/bat-tat")
async def toggle_partner_account(account_id: uuid.UUID, identity: Checked, session: Session):
    account = await _partner_account(session, account_id)
    return await run_old(
        CTV,
        lambda: old.toggle_payment_account(account_id, identity.username, session),
        "Đã tắt tài khoản nhận tiền" if account.is_enabled else "Đã bật tài khoản nhận tiền",
    )


@router.post("/ctv/tai-khoan/{account_id}/xoa")
async def delete_partner_account(account_id: uuid.UUID, identity: Checked, session: Session):
    await _partner_account(session, account_id)
    return await run_old(
        CTV,
        lambda: old.delete_payment_account(account_id, identity.username, session),
        "Đã xoá tài khoản nhận tiền",
    )


@router.post("/ctv/bot/{bot_id}/nhan-tien")
async def bot_receives(
    bot_id: uuid.UUID,
    identity: Checked,
    session: Session,
    account_id: Annotated[str, Form(max_length=36)] = "",
):
    """Bot của CTV nhận tiền vào tài khoản nào; chỉ chọn được tài khoản của đúng CTV đó."""
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.partner_id is None:
        raise HTTPException(404, "Không tìm thấy bot CTV")
    now = await session.scalar(
        select(BotPaymentAccount.payment_account_id).where(
            BotPaymentAccount.bot_instance_id == bot.id, BotPaymentAccount.is_enabled.is_(True)
        )
    )
    try:
        want = uuid.UUID(account_id) if account_id else None
    except ValueError:
        raise HTTPException(400, "Tài khoản không hợp lệ") from None
    if want is not None:
        account = await _partner_account(session, want)
        if account.partner_id != bot.partner_id:
            raise HTTPException(400, "Tài khoản này của CTV khác")
    if want == now:
        return go(with_msg(CTV, "ok", "Không có gì thay đổi"))
    return await run_old(  # hàm này đổi trạng thái: bật cái mới (tự tắt cái cũ) hoặc tắt cái cũ
        CTV,
        lambda: old.toggle_bot_payment_account(bot_id, want or now, identity.username, session),
        "Đã đổi tài khoản nhận tiền của bot" if want else "Đã bỏ tài khoản nhận tiền của bot",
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
