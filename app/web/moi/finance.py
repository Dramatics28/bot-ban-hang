"""Tài chính (chỉ xem, như web cũ): giao dịch ngân hàng từ webhook và biến động ví của khách."""

from typing import Annotated

from fastapi import Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import get_session
from app.models.organization import Partner, PaymentAccount
from app.models.payment import PaymentEvent, PaymentMatchStatus, Wallet, WalletLedger
from app.web.moi import router
from app.web.moi.core import Owner, render

Session = Annotated[AsyncSession, Depends(get_session)]
MATCH = {
    PaymentMatchStatus.MATCHED: ("ok", "Đã khớp"),
    PaymentMatchStatus.UNMATCHED: ("warn", "Chưa khớp"),
    PaymentMatchStatus.AMOUNT_MISMATCH: ("bad", "Sai số tiền"),
    PaymentMatchStatus.EXPIRED: ("warn", "Đến trễ"),
    PaymentMatchStatus.IGNORED: ("idle", "Đã bỏ qua"),
}
# như ô "Giao dịch cần đối soát" ở Tổng quan
NEED = (
    PaymentMatchStatus.UNMATCHED,
    PaymentMatchStatus.AMOUNT_MISMATCH,
    PaymentMatchStatus.EXPIRED,
)
LEDGER = {
    "TOPUP": "Nạp tiền",
    "PURCHASE": "Mua hàng",
    "REFUND": "Hoàn vào ví",
    "ADJUSTMENT": "Điều chỉnh",
}


@router.get("/tai-chinh")
async def bank_page(
    request: Request,
    identity: Owner,
    session: Session,
    loc: Annotated[str, Query(max_length=20)] = "",
):
    need_only = loc == "can-doi-soat"
    query = select(PaymentEvent).options(selectinload(PaymentEvent.payment_attempt))
    if need_only:
        query = query.where(PaymentEvent.match_status.in_(NEED))
    events = list(await session.scalars(query.order_by(PaymentEvent.created_at.desc()).limit(200)))
    n_need = int(
        await session.scalar(
            select(func.count(PaymentEvent.id)).where(PaymentEvent.match_status.in_(NEED))
        )
        or 0
    )
    accounts = {a.id: a.display_name for a in await session.scalars(select(PaymentAccount))}
    return await render(
        request,
        session,
        identity,
        "tai_chinh.html",
        title="Tài chính",
        section="tai-chinh",
        tab="ngan-hang",
        loc="can-doi-soat" if need_only else "",
        n_need=n_need,
        rows=[
            {
                "e": e,
                "acc": accounts.get(e.payment_account_id, "Chưa xác định"),
                "state": MATCH.get(e.match_status, ("idle", e.match_status.value)),
            }
            for e in events
        ],
    )


@router.get("/tai-chinh/vi")
async def ledger_page(request: Request, identity: Owner, session: Session):
    entries = list(
        await session.scalars(
            select(WalletLedger)
            .options(selectinload(WalletLedger.wallet).selectinload(Wallet.user))
            .order_by(WalletLedger.created_at.desc())
            .limit(200)
        )
    )
    partners = {p.id: p.display_name for p in await session.scalars(select(Partner))}
    n_need = int(
        await session.scalar(
            select(func.count(PaymentEvent.id)).where(PaymentEvent.match_status.in_(NEED))
        )
        or 0
    )
    return await render(
        request,
        session,
        identity,
        "tai_chinh.html",
        title="Tài chính · biến động ví",
        section="tai-chinh",
        tab="vi",
        n_need=n_need,
        rows=[
            {
                "l": e,
                "u": e.wallet.user,
                "scope": partners.get(e.wallet.partner_id, "Ví shop")
                if e.wallet.partner_id
                else "",
                "kind": LEDGER.get(e.entry_type.value, e.entry_type.value),
            }
            for e in entries
        ],
    )
