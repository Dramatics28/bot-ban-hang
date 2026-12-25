"""Khách hàng: danh sách (tìm, lọc) và chi tiết khách.

Khoá/mở, bật/tắt thông báo, cộng/trừ ví gọi lại đúng hàm của web cũ (app/web/admin.py);
gửi tin riêng dùng queue_campaign (như Thông báo › Một khách) — không viết lại logic tiền.
"""

import uuid
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Depends, Form, HTTPException, Query, Request
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import get_session
from app.models.api_key import CustomerApiKey
from app.models.audit import AuditLog
from app.models.order import Order, OrderStatus
from app.models.organization import BotInstance, BotSubscriber, NotificationAudience
from app.models.payment import LedgerEntryType, Wallet, WalletLedger
from app.models.user import User, UserStatus
from app.services.customer_api import create_key
from app.services.notifications import queue_campaign
from app.services.tenancy import get_or_create_default_store
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.orders import go, jobs_for, order_state
from app.web.moi.sources import run_old, with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
PAGE = 25
SPENT = (OrderStatus.PAID, OrderStatus.FULFILLED)  # như doanh thu ở Tổng quan
STATE = {
    UserStatus.ACTIVE: ("Hoạt động", "ok"),
    UserStatus.BLOCKED: ("Đang khoá", "bad"),
    UserStatus.BOT_BLOCKED: ("Đã chặn bot", "idle"),
}
FILTERS = {
    "da-mua": "Đã mua",
    "co-vi": "Có số dư ví",
    "khoa": "Đang khoá",
    "chan-bot": "Đã chặn bot",
}
LEDGER = {
    LedgerEntryType.TOPUP: "Nạp tiền",
    LedgerEntryType.PURCHASE: "Mua hàng",
    LedgerEntryType.REFUND: "Hoàn vào ví",
    LedgerEntryType.ADJUSTMENT: "Admin chỉnh",
}


def full_name(u: User) -> str:
    return " ".join(x for x in (u.first_name, u.last_name) if x) or "Khách Telegram"


def own_wallet():
    return Wallet.partner_id.is_(None)  # ví với chủ shop (ví với CTV là ví khác), như web cũ


@router.get("/khach-hang")
async def customers_page(
    request: Request,
    identity: Owner,
    session: Session,
    q: Annotated[str, Query(max_length=100)] = "",
    loc: Annotated[str, Query(max_length=10)] = "",
    trang: Annotated[int, Query(ge=1, le=200)] = 1,
):
    loc = loc if loc in FILTERS else ""
    spent = (
        select(
            Order.user_id.label("uid"),
            func.count(Order.id).label("n"),
            func.coalesce(func.sum(Order.total_vnd).filter(Order.status.in_(SPENT)), 0).label(
                "vnd"
            ),
        )
        .group_by(Order.user_id)
        .subquery()
    )
    balance = (
        select(Wallet.user_id.label("uid"), Wallet.balance_vnd.label("vi"))
        .where(own_wallet())
        .subquery()
    )
    filters = []
    text = q.strip()
    if text:
        like, uname = f"%{text}%", f"%{text.lstrip('@')}%"
        filters.append(
            or_(
                User.telegram_username.ilike(uname),
                User.first_name.ilike(like),
                User.last_name.ilike(like),
                cast(User.telegram_user_id, String).like(like),
            )
        )
    if loc == "da-mua":
        filters.append(spent.c.vnd > 0)
    elif loc == "co-vi":
        filters.append(balance.c.vi > 0)
    elif loc == "khoa":
        filters.append(User.status == UserStatus.BLOCKED)
    elif loc == "chan-bot":
        filters.append(User.status == UserStatus.BOT_BLOCKED)
    base = (
        select(User, func.coalesce(spent.c.n, 0), spent.c.vnd, balance.c.vi)
        .outerjoin(spent, spent.c.uid == User.id)
        .outerjoin(balance, balance.c.uid == User.id)
        .where(*filters)
    )
    total = int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    rows = [
        {"u": u, "n": n, "vnd": vnd or 0, "vi": vi or 0, "state": STATE[u.status]}
        for u, n, vnd, vi in (
            await session.execute(base.order_by(User.created_at.desc()).limit(PAGE * trang))
        ).all()
    ]
    keep = {k: v for k, v in {"q": text, "loc": loc}.items() if v}
    return await render(
        request,
        session,
        identity,
        "khach_hang.html",
        title="Khách hàng",
        section="khach-hang",
        rows=rows,
        total=total,
        q=text,
        loc=loc,
        FILTERS=FILTERS,
        more=urlencode({**keep, "trang": trang + 1}) if PAGE * trang < total else "",
        all_count=int(await session.scalar(select(func.count(User.id))) or 0),
    )


async def get_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Không tìm thấy khách")
    return user


@router.get("/khach-hang/{user_id}")
async def customer_page(request: Request, identity: Owner, session: Session, user_id: uuid.UUID):
    return await customer_view(request, identity, session, user_id)


async def customer_view(request, identity, session, user_id: uuid.UUID, new_key: str = ""):
    user = await get_user(session, user_id)
    orders = list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items), selectinload(Order.user))
            .where(Order.user_id == user.id)
            .order_by(Order.created_at.desc())
            .limit(20)
        )
    )
    jobs, deliveries = await jobs_for(session, orders)
    n_orders, spent = (
        await session.execute(
            select(
                func.count(Order.id),
                func.coalesce(func.sum(Order.total_vnd).filter(Order.status.in_(SPENT)), 0),
            ).where(Order.user_id == user.id)
        )
    ).one()
    wallet = await session.scalar(select(Wallet).where(Wallet.user_id == user.id, own_wallet()))
    ledger, topup = [], 0
    if wallet:
        ledger = list(
            await session.scalars(
                select(WalletLedger)
                .where(WalletLedger.wallet_id == wallet.id)
                .order_by(WalletLedger.created_at.desc())
                .limit(10)
            )
        )
        topup = int(
            await session.scalar(
                select(func.coalesce(func.sum(WalletLedger.amount_vnd), 0)).where(
                    WalletLedger.wallet_id == wallet.id,
                    WalletLedger.entry_type == LedgerEntryType.TOPUP,
                )
            )
            or 0
        )
    bots = list(
        await session.scalars(
            select(BotInstance)
            .join(BotSubscriber, BotSubscriber.bot_instance_id == BotInstance.id)
            .where(BotSubscriber.user_id == user.id)
            .order_by(BotSubscriber.updated_at.desc())
        )
    )
    return await render(
        request,
        session,
        identity,
        "khach_chi_tiet.html",
        title=full_name(user),
        section="khach-hang",
        u=user,
        name=full_name(user),
        state=STATE[user.status],
        orders=[
            {"o": o, "state": order_state(o, jobs.get(o.id), deliveries.get(o.id))} for o in orders
        ],
        n_orders=n_orders,
        spent=spent,
        balance=wallet.balance_vnd if wallet else 0,
        topup=topup,
        ledger=ledger,
        LEDGER=LEDGER,
        user_bots=bots,
        request_id=uuid.uuid4(),  # chống bấm đúp ở form ví, như web cũ
        api_keys=list(
            await session.scalars(
                select(CustomerApiKey)
                .where(CustomerApiKey.user_id == user.id)
                .order_by(CustomerApiKey.revoked_at.is_not(None), CustomerApiKey.created_at.desc())
                .limit(20)
            )
        ),
        bot_names={b.id: ("@" + b.telegram_username if b.telegram_username else b.display_name) for b in bots},
        new_key=new_key,
    )


def back(user_id: uuid.UUID) -> str:
    return f"{P}/khach-hang/{user_id}"


@router.post("/khach-hang/{user_id}/trang-thai")
async def set_status(
    user_id: uuid.UUID,
    identity: Checked,
    session: Session,
    new_status: Annotated[UserStatus, Form()],
):
    ok = "Đã khoá khách" if new_status == UserStatus.BLOCKED else "Đã mở lại khách"
    return await run_old(
        back(user_id),
        lambda: old.update_customer_status(user_id, identity.username, session, new_status),
        ok,
    )


@router.post("/khach-hang/{user_id}/thong-bao")
async def set_notifications(
    user_id: uuid.UUID, identity: Checked, session: Session, enabled: Annotated[bool, Form()]
):
    ok = "Khách sẽ nhận thông báo từ shop" if enabled else "Đã tắt thông báo cho khách này"
    return await run_old(
        back(user_id),
        lambda: old.update_customer_notifications(user_id, identity.username, session, enabled),
        ok,
    )


@router.post("/khach-hang/{user_id}/vi")
async def adjust(
    user_id: uuid.UUID,
    identity: Checked,
    session: Session,
    amount_vnd: Annotated[int, Form(ge=-100_000_000, le=100_000_000)],
    reason: Annotated[str, Form(min_length=3, max_length=500)],
    request_id: Annotated[uuid.UUID, Form()],
):
    if amount_vnd == 0:
        return go(with_msg(back(user_id), "loi", "Số tiền phải khác 0"))
    ok = ("Đã cộng " if amount_vnd > 0 else "Đã trừ ") + f"{abs(amount_vnd):,}đ".replace(",", ".")
    return await run_old(
        back(user_id),
        lambda: old.update_customer_wallet(
            user_id, identity.username, session, amount_vnd, reason.strip(), request_id
        ),
        ok,
    )


@router.post("/khach-hang/{user_id}/gui-tin")
async def send_message(
    user_id: uuid.UUID,
    identity: Checked,
    session: Session,
    bot_id: Annotated[uuid.UUID, Form()],
    message: Annotated[str, Form(min_length=1, max_length=3500)],
):
    user = await get_user(session, user_id)
    store = await get_or_create_default_store(session)
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.store_id != store.id:
        raise HTTPException(404, "Không tìm thấy bot")
    try:
        campaign = await queue_campaign(
            session,
            store_id=store.id,
            bot_instance_id=bot.id,
            audience=NotificationAudience.USER,
            message=message.strip(),
            created_by=identity.username,
            telegram_user_id=user.telegram_user_id,
        )
    except ValueError as exc:
        return go(with_msg(back(user_id), "loi", str(exc)))
    session.add(
        AuditLog(
            actor=identity.username,
            action="CUSTOMER_NOTIFICATION_QUEUED",
            entity_type="notification_campaign",
            entity_id=campaign.id,
            details={"bot_id": str(bot.id), "targets": campaign.target_count, "user": str(user.id)},
        )
    )
    await session.commit()
    return go(with_msg(back(user_id), "ok", "Đã xếp tin, bot gửi trong ít phút"))


@router.post("/khach-hang/{user_id}/api-key")
async def new_api_key(
    request: Request,
    user_id: uuid.UUID,
    identity: Checked,
    session: Session,
    bot_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(max_length=80)] = "",
):
    """Key thật chỉ hiện ngay trên trang trả về (không qua URL, không lưu)."""
    user = await get_user(session, user_id)
    store = await get_or_create_default_store(session)
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.store_id != store.id:
        raise HTTPException(404, "Không tìm thấy bot")
    user.api_enabled = True  # admin cấp key = cho phép dùng API
    try:
        key, raw = await create_key(
            session, user=user, bot=bot, name=name, created_by=identity.username
        )
    except ValueError as exc:
        return go(with_msg(back(user_id), "loi", str(exc)))
    session.add(
        AuditLog(
            actor=identity.username,
            action="CUSTOMER_API_KEY_CREATED",
            entity_type="customer_api_key",
            entity_id=key.id,
            details={"user": str(user.id), "bot_id": str(bot.id), "prefix": key.key_prefix},
        )
    )
    await session.commit()
    response = await customer_view(request, identity, session, user_id, new_key=raw)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/khach-hang/{user_id}/api-key/{key_id}/thu-hoi")
async def revoke_api_key(user_id: uuid.UUID, key_id: uuid.UUID, identity: Checked, session: Session):
    key = await session.get(CustomerApiKey, key_id)
    if key is None or key.user_id != user_id:
        raise HTTPException(404, "Không tìm thấy key")
    if key.revoked_at is None:
        from datetime import UTC, datetime

        key.revoked_at = datetime.now(UTC)
        session.add(
            AuditLog(
                actor=identity.username,
                action="CUSTOMER_API_KEY_REVOKED",
                entity_type="customer_api_key",
                entity_id=key.id,
                details={"user": str(user_id), "prefix": key.key_prefix},
            )
        )
        await session.commit()
    return go(with_msg(back(user_id), "ok", "Đã thu hồi key, mọi lệnh dùng key này sẽ bị từ chối"))
