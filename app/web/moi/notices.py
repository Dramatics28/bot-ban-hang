"""Mục Thông báo: Nội bộ (chuông › Xem tất cả), Gửi khách (tin hàng loạt), Cài đặt theo bot.

Đọc hết, xoá, gửi, bật/tắt, lưu cài đặt gọi lại đúng hàm của web cũ (app/web/admin.py).
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Depends, File, Form, Query, Request, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.bot_config import BotConfiguration
from app.models.catalog import Product, ProductStatus
from app.models.organization import (
    AdminNotification,
    BotInstance,
    NotificationAudience,
    NotificationCampaign,
    NotificationCampaignStatus,
)
from app.services.admin_overview import (
    NOTIFICATION_GROUPS,
    notification_group_condition,
    notification_order_texts,
    time_ago_vi,
)
from app.services.tenancy import get_default_context
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import SEVERITY_TONE, Checked, Owner, P, notification_href, render
from app.web.moi.orders import go
from app.web.moi.sources import run_old, with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
CATEGORY = {
    "ORDER": "Đơn hàng",
    "PAYMENT": "Thanh toán",
    "BOT": "Bot",
    "STOCK": "Kho hàng",
    "SYSTEM": "Hệ thống",
}


def page_of(group: str, **extra: str) -> str:
    query = {"nhom": group if group in NOTIFICATION_GROUPS else "orders", **extra}
    return f"{P}/thong-bao?" + urlencode({k: v for k, v in query.items() if v})


@router.get("/thong-bao")
async def notices_page(
    request: Request,
    identity: Owner,
    session: Session,
    nhom: Annotated[str, Query(max_length=12)] = "",
    loc: Annotated[str, Query(max_length=10)] = "",
    bot: Annotated[str, Query(max_length=36)] = "",
):
    unread_only = loc == "chua-doc"
    try:
        bot_id = uuid.UUID(bot) if bot else None
    except ValueError:
        bot_id = None
    store, _ = await get_default_context(session)
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )
    names = {b.id: b.display_name for b in bots}
    unread = {
        key: int(
            await session.scalar(
                select(func.count(AdminNotification.id)).where(
                    AdminNotification.store_id == store.id,
                    AdminNotification.is_read.is_(False),
                    notification_group_condition(key),
                )
            )
            or 0
        )
        for key in NOTIFICATION_GROUPS
    }
    # mở từ chuông (không chọn nhóm): vào nhóm đầu tiên còn thông báo chưa đọc
    group = (
        nhom if nhom in NOTIFICATION_GROUPS else next((k for k, v in unread.items() if v), "orders")
    )
    query = select(AdminNotification).where(
        AdminNotification.store_id == store.id, notification_group_condition(group)
    )
    if bot_id:
        query = query.where(AdminNotification.bot_instance_id == bot_id)
    if unread_only:
        query = query.where(AdminNotification.is_read.is_(False))
    # như web cũ: 200 thông báo mới nhất của nhóm
    items = list(
        await session.scalars(query.order_by(AdminNotification.created_at.desc()).limit(200))
    )
    texts = await notification_order_texts(session, items)
    now = datetime.now(UTC)
    return await render(
        request,
        session,
        identity,
        "thong_bao.html",
        title="Thông báo",
        section="thong-bao",
        group=group,
        loc="chua-doc" if unread_only else "",
        bot_id=bot_id,
        bot_list=bots,
        GROUPS=NOTIFICATION_GROUPS,
        n_unread=unread,
        rows=[
            {
                "n": n,
                "href": notification_href(n),
                "text": texts.get(n.id, n.message),
                "bot": names.get(n.bot_instance_id, "Toàn hệ thống"),
                "cat": CATEGORY.get(n.category, n.category),
                "tone": SEVERITY_TONE.get(n.severity, "idle"),
                "ago": time_ago_vi(n.created_at, now),
            }
            for n in items
        ],
        back=page_of(group, loc=loc, bot=str(bot_id or "")),
    )


@router.post("/thong-bao/doc-nhom")
async def read_group(identity: Checked, session: Session, group: Annotated[str, Form()] = ""):
    await old.mark_all_admin_notifications_read(identity.username, session, group=group)
    return go(with_msg(page_of(group), "ok", "Đã đánh dấu đọc hết nhóm này"))


@router.post("/thong-bao/xoa")
async def delete_selected(request: Request, identity: Checked, session: Session):
    form = await request.form()
    group, picked = str(form.get("group", "")), len(form.getlist("notification_ids"))
    if not picked:
        return go(with_msg(page_of(group), "loi", "Chưa chọn thông báo nào"))
    await old.delete_selected_admin_notifications(request, identity.username, session)
    return go(with_msg(page_of(group), "ok", f"Đã xoá {picked} thông báo"))


@router.post("/thong-bao/xoa-nhom")
async def delete_group(identity: Checked, session: Session, group: Annotated[str, Form()] = ""):
    if group not in NOTIFICATION_GROUPS:  # nhóm rỗng ở web cũ = xoá mọi thông báo
        return go(with_msg(page_of(group), "loi", "Nhóm thông báo không hợp lệ"))
    await old.delete_all_admin_notifications(identity.username, session, group=group)
    return go(with_msg(page_of(group), "ok", "Đã xoá cả nhóm"))


# ---------- Gửi khách: soạn tin hàng loạt, bật/tắt theo bot, lịch sử ----------
AUDIENCE = {
    NotificationAudience.ALL: "Tất cả khách của bot",
    NotificationAudience.BUYERS: "Khách đã mua hàng",
    NotificationAudience.USER: "Một khách (ID Telegram)",
}
CAMPAIGN = {
    NotificationCampaignStatus.QUEUED: ("idle", "Đang chờ"),
    NotificationCampaignStatus.SENDING: ("warn", "Đang gửi"),
    NotificationCampaignStatus.COMPLETED: ("ok", "Hoàn tất"),
    NotificationCampaignStatus.PARTIAL: ("warn", "Một phần"),
    NotificationCampaignStatus.FAILED: ("bad", "Thất bại"),
}
SEND = f"{P}/thong-bao/gui-khach"
SETTINGS = f"{P}/thong-bao/cai-dat"


async def bots_and_configs(session: AsyncSession):
    store, _ = await get_default_context(session)
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )
    configs = {
        c.bot_instance_id: c
        for c in await session.scalars(
            select(BotConfiguration).where(BotConfiguration.store_id == store.id)
        )
    }
    return store, bots, configs


def is_on(config: BotConfiguration | None, field: str) -> bool:
    return config is None or bool(getattr(config, field, True))  # như web cũ: chưa lưu = bật


@router.get("/thong-bao/gui-khach")
async def send_page(
    request: Request,
    identity: Owner,
    session: Session,
    trang: Annotated[int, Query(ge=1, le=50)] = 1,
):
    store, bots, configs = await bots_and_configs(session)
    total = int(
        await session.scalar(
            select(func.count(NotificationCampaign.id)).where(
                NotificationCampaign.store_id == store.id
            )
        )
        or 0
    )
    campaigns = list(
        await session.scalars(
            select(NotificationCampaign)
            .where(NotificationCampaign.store_id == store.id)
            .order_by(NotificationCampaign.created_at.desc())
            .limit(20 * trang)
        )
    )
    # shortcut: chỉ sản phẩm của shop (CTV đang tạm dừng); bot CTV gửi tin chung không nút mua
    products = list(
        await session.scalars(
            select(Product)
            .where(
                Product.store_id == store.id,
                Product.status == ProductStatus.ACTIVE,
                Product.partner_id.is_(None),
            )
            .order_by(Product.name)
        )
    )
    names = {b.id: b.display_name for b in bots}
    product_names = {p.id: p.name for p in products}
    return await render(
        request,
        session,
        identity,
        "thong_bao_gui.html",
        title="Gửi thông báo cho khách",
        section="thong-bao",
        bot_list=[
            {"b": b, "on": is_on(configs.get(b.id), "customer_notifications_enabled")} for b in bots
        ],
        products=products,
        AUDIENCE=AUDIENCE,
        history=[
            {
                "c": c,
                "bot": names.get(c.bot_instance_id, "Bot đã xoá"),
                "who": AUDIENCE.get(c.audience, c.audience.value),
                "product": product_names.get(c.product_id, "Sản phẩm khác") if c.product_id else "",
                "state": CAMPAIGN.get(c.status, ("idle", c.status.value)),
            }
            for c in campaigns
        ],
        total=total,
        more=trang + 1 if 20 * trang < total else 0,
    )


@router.post("/thong-bao/gui-khach")
async def send_campaign(
    identity: Checked,
    session: Session,
    bot_id: Annotated[uuid.UUID, Form()],
    audience: Annotated[NotificationAudience, Form()],
    message: Annotated[str, Form(min_length=1, max_length=3500)],
    telegram_user_id: Annotated[str, Form(max_length=24)] = "",
    product_id: Annotated[str, Form(max_length=36)] = "",
    media: Annotated[UploadFile | None, File()] = None,
):
    return await run_old(
        SEND,
        lambda: old.send_customer_notification(
            identity.username,
            session,
            bot_id=bot_id,
            audience=audience,
            message=message,
            telegram_user_id=telegram_user_id if audience == NotificationAudience.USER else "",
            product_id=product_id,
            media=media,
        ),
    )


@router.post("/thong-bao/gui-khach/{bot_id}/bat-tat")
async def toggle_send(
    bot_id: uuid.UUID, identity: Checked, session: Session, enabled: Annotated[bool, Form()]
):
    ok = "Đã bật gửi khách cho bot" if enabled else "Đã tắt gửi khách cho bot"
    return await run_old(
        SEND,
        lambda: old.toggle_customer_notifications(
            bot_id, identity.username, session, enabled=enabled
        ),
        ok,
    )


# ---------- Cài đặt thông báo theo bot ----------
FLAGS = (
    "customer_notifications_enabled",
    "notify_order_expired",
    "notify_paid_out_of_stock",
    "admin_notify_order",
    "admin_notify_payment",
    "admin_notify_stock",
    "admin_notify_bot",
    "admin_notify_system",
)


@router.get("/thong-bao/cai-dat")
async def settings_page(request: Request, identity: Owner, session: Session):
    _, bots, configs = await bots_and_configs(session)
    return await render(
        request,
        session,
        identity,
        "thong_bao_cai_dat.html",
        title="Cài đặt thông báo",
        section="thong-bao",
        panels=[
            {
                "b": b,
                "on": {f: is_on(configs.get(b.id), f) for f in FLAGS},
                "ids": configs[b.id].admin_telegram_ids if b.id in configs else "",
            }
            for b in bots
        ],
    )


@router.post("/thong-bao/cai-dat/{bot_id}")
async def save_settings(bot_id: uuid.UUID, request: Request, identity: Checked, session: Session):
    form = await request.form()
    ids = str(form.get("admin_telegram_ids", ""))[:500]
    flags = {f: form.get(f) == "true" for f in FLAGS}
    return await run_old(
        f"{SETTINGS}#bot-{bot_id}",
        lambda: old.save_notification_settings(
            bot_id, identity.username, session, admin_telegram_ids=ids, **flags
        ),
        "Đã lưu cài đặt thông báo",
    )
