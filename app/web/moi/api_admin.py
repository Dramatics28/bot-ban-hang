"""Quản lý API (/admin-moi/api): công tắc khách tự tạo key, thêm người dùng API, cấp/thu hồi key,
link tài liệu /api/docs (luôn bật). Key thật chỉ hiện ngay trên trang trả về, không qua URL."""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_session
from app.models.api_key import CustomerApiKey
from app.models.audit import AuditLog
from app.models.organization import BotApprovalStatus, BotInstance
from app.models.user import User
from app.services.customer_api import create_key, find_customer, revoke_all
from app.services.tenancy import get_or_create_default_store
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.orders import go
from app.web.moi.sources import with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
BACK = f"{P}/api"


def _name(u: User) -> str:
    return " ".join(x for x in (u.first_name, u.last_name) if x) or "Khách Telegram"


async def _store_bots(session, store) -> list[BotInstance]:
    return list(
        await session.scalars(
            select(BotInstance)
            .where(
                BotInstance.store_id == store.id,
                BotInstance.is_enabled.is_(True),
                BotInstance.approval_status == BotApprovalStatus.APPROVED,
            )
            .order_by(BotInstance.is_default.desc(), BotInstance.created_at)
        )
    )


async def api_view(request: Request, identity, session: AsyncSession, new_key: str = "", new_for=None):
    store = await get_or_create_default_store(session)
    bots = await _store_bots(session, store)
    with_key = select(CustomerApiKey.user_id)
    users = list(
        await session.scalars(
            select(User)
            .where(or_(User.api_enabled.is_(True), User.id.in_(with_key)))
            .order_by(User.api_enabled.desc(), User.created_at.desc())
            .limit(200)
        )
    )
    keys: dict[uuid.UUID, list[CustomerApiKey]] = {}
    if users:
        for key in await session.scalars(
            select(CustomerApiKey)
            .where(CustomerApiKey.user_id.in_([u.id for u in users]))
            .order_by(CustomerApiKey.revoked_at.is_not(None), CustomerApiKey.created_at.desc())
        ):
            keys.setdefault(key.user_id, []).append(key)
    base = (get_settings().public_base_url or str(request.base_url)).rstrip("/")
    return await render(
        request,
        session,
        identity,
        "api_quan_ly.html",
        title="Quản lý API",
        section="api",
        store=store,
        api_bots=bots,
        bot_names={b.id: ("@" + b.telegram_username if b.telegram_username else b.display_name) for b in bots},
        rows=[{"u": u, "name": _name(u), "ks": keys.get(u.id, [])} for u in users],
        docs_url=f"{base}/api/docs",
        api_url=f"{base}/api/v1",
        new_key=new_key,
        new_for=new_for,
    )


@router.get("/api")
async def api_page(request: Request, identity: Owner, session: Session):
    return await api_view(request, identity, session)


@router.post("/api/cai-dat")
async def api_settings(identity: Checked, session: Session, self_serve: Annotated[bool, Form()] = False):
    store = await get_or_create_default_store(session)
    store.api_self_serve = self_serve
    session.add(
        AuditLog(
            actor=identity.username, action="API_SELF_SERVE", entity_type="store",
            entity_id=store.id, details={"on": self_serve},
        )
    )
    await session.commit()
    msg = "Khách nào cũng tự tạo key được" if self_serve else "Chỉ người được thêm mới dùng API"
    return go(with_msg(BACK, "ok", msg))


async def _issue(request, identity, session, user: User, bot_id: uuid.UUID, name: str):
    store = await get_or_create_default_store(session)
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.store_id != store.id:
        raise HTTPException(404, "Không tìm thấy bot")
    user.api_enabled = True
    try:
        key, raw = await create_key(session, user=user, bot=bot, name=name, created_by=identity.username)
    except ValueError as exc:
        await session.commit()
        return go(with_msg(BACK, "loi", str(exc)))
    session.add(
        AuditLog(
            actor=identity.username, action="CUSTOMER_API_KEY_CREATED",
            entity_type="customer_api_key", entity_id=key.id,
            details={"user": str(user.id), "bot_id": str(bot.id), "prefix": key.key_prefix},
        )
    )
    await session.commit()
    response = await api_view(request, identity, session, new_key=raw, new_for=user)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/them")
async def api_add(
    request: Request,
    identity: Checked,
    session: Session,
    who: Annotated[str, Form(max_length=80)],
    bot_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(max_length=80)] = "",
    make_key: Annotated[bool, Form()] = False,
):
    user = await find_customer(session, who)
    if user is None:
        return go(with_msg(BACK, "loi", "Không thấy người này. Họ cần bấm /start với bot trước, rồi nhập đúng Telegram ID hoặc @username"))
    if make_key:
        return await _issue(request, identity, session, user, bot_id, name)
    user.api_enabled = True
    session.add(
        AuditLog(
            actor=identity.username, action="CUSTOMER_API_ENABLED", entity_type="user",
            entity_id=user.id, details={},
        )
    )
    await session.commit()
    return go(with_msg(BACK, "ok", f"Đã cho {_name(user)} dùng API. Họ bấm 🔑 API trên bot để tự tạo key"))


@router.post("/api/{user_id}/key")
async def api_new_key(
    request: Request,
    user_id: uuid.UUID,
    identity: Checked,
    session: Session,
    bot_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(max_length=80)] = "",
):
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Không tìm thấy khách")
    return await _issue(request, identity, session, user, bot_id, name)


@router.post("/api/key/{key_id}/thu-hoi")
async def api_revoke(key_id: uuid.UUID, identity: Checked, session: Session):
    key = await session.get(CustomerApiKey, key_id)
    if key is None:
        raise HTTPException(404, "Không tìm thấy key")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        session.add(
            AuditLog(
                actor=identity.username, action="CUSTOMER_API_KEY_REVOKED",
                entity_type="customer_api_key", entity_id=key.id,
                details={"user": str(key.user_id), "prefix": key.key_prefix},
            )
        )
        await session.commit()
    return go(with_msg(BACK, "ok", "Đã thu hồi key"))


@router.post("/api/{user_id}/bo-quyen")
async def api_remove(user_id: uuid.UUID, identity: Checked, session: Session):
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Không tìm thấy khách")
    user.api_enabled = False
    count = await revoke_all(session, user.id)
    session.add(
        AuditLog(
            actor=identity.username, action="CUSTOMER_API_DISABLED", entity_type="user",
            entity_id=user.id, details={"revoked": count},
        )
    )
    await session.commit()
    return go(with_msg(BACK, "ok", f"Đã bỏ quyền API của {_name(user)} và thu hồi {count} key"))
