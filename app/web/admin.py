import asyncio
import ipaddress
import re
import secrets
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from fastapi import (
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import RedirectResponse
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app import ext
from app.core.config import get_settings
from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.bot_config import BotConfiguration
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import (
    AdminAccount,
    AdminNotification,
    AdminRole,
    BotApprovalStatus,
    BotInstance,
    BotPaymentAccount,
    NotificationAudience,
    Partner,
    PartnerStatus,
    PaymentAccount,
    PaymentAccountCurrency,
    StaffBotAccess,
)
from app.models.payment import (
    Delivery,
    DeliveryStatus,
    PaymentAttempt,
    PaymentConfiguration,
    PaymentEvent,
    PaymentProviderCode,
    PaymentProviderConfiguration,
    ServiceWorkOrder,
    ServiceWorkStatus,
    WalletLedger,
)
from app.models.user import User, UserStatus
from app.models.supplier import (
    SupplierOrder,
    SupplierProduct,
)
from app.models.warranty import WarrantyClaim, WarrantyCoverage, WarrantyStatus
from app.services.admin_auth import (
    hash_password,
)
from app.services.bot_config import get_bot_configuration
from app.services.admin_overview import (
    NOTIFICATION_GROUPS,
    notification_group_condition,
)
from app.services.admin_telegram import parse_admin_ids
from app.services.admin_telegram import submit_service_result as submit_service_result_job
from app.services.catalog_icons import normalize_catalog_icon, normalize_custom_emoji_id
from app.services.external_accounts import validate_account_url
from app.services.notifications import (
    announce_new_product_if_ready,
    check_campaign_media,
    queue_campaign,
    queue_stock_added_notifications,
    save_campaign_media,
)
from app.services.payments import adjust_wallet, get_payment_configuration
from app.services.supplier_orders import reprice_from_sources
from app.services.tenancy import get_default_context, get_or_create_default_store

VIETNAM_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
MAX_PRODUCT_IMAGE_BYTES = 2_000_000


def catalog_icon_or_400(value: str) -> str | None:
    try:
        return normalize_catalog_icon(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def custom_emoji_or_400(value: str) -> str | None:
    try:
        return normalize_custom_emoji_id(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def otp_marker_or_400(enabled: bool, product_type: ProductType) -> int | None:
    """Not None đánh dấu sản phẩm thuê OTP; mã dịch vụ bên nguồn tra lúc thuê."""
    if not enabled:
        return None
    if product_type != ProductType.MANUAL_SERVICE:
        raise HTTPException(400, "Thuê OTP chỉ dùng cho hình thức Order dịch vụ")
    if ext.otp_label() is None:
        raise HTTPException(400, "Bản này chưa có dịch vụ thuê OTP")
    return 0


VN_BANK_NAMES = (
    "Vietcombank",
    "VietinBank",
    "BIDV",
    "Agribank",
    "Techcombank",
    "MB Bank",
    "ACB",
    "VPBank",
    "TPBank",
    "Sacombank",
    "HDBank",
    "VIB",
    "SHB",
    "OCB",
    "MSB",
    "SeABank",
    "Eximbank",
    "Nam A Bank",
    "PVcomBank",
    "Bac A Bank",
)


def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.replace("đ", "d").replace("Đ", "D"))
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"(^-|-$)", "", re.sub(r"[^a-z0-9]+", "-", ascii_value)) or "danh-muc"


async def unique_category_slug(session: AsyncSession, value: str) -> str:
    base = slugify(value)
    existing = set(
        await session.scalars(select(Category.slug).where(Category.slug.like(f"{base}%")))
    )
    if base not in existing:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    return f"{base}-{suffix}"


async def _valid_staff_bots(
    session: AsyncSession, store_id: uuid.UUID, bot_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    unique_ids = set(bot_ids)
    valid_ids = set(
        await session.scalars(
            select(BotInstance.id).where(
                BotInstance.store_id == store_id, BotInstance.id.in_(unique_ids)
            )
        )
    )
    if valid_ids != unique_ids:
        raise HTTPException(400, "Có bot không thuộc cửa hàng")
    return valid_ids


async def create_staff_account(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    username: Annotated[str, Form(min_length=4, max_length=64)],
    password: Annotated[str, Form(min_length=10, max_length=200)],
    bot_ids: Annotated[list[uuid.UUID] | None, Form()] = None,
) -> RedirectResponse:
    normalized = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{4,64}", normalized):
        raise HTTPException(400, "Tên đăng nhập chỉ gồm chữ thường, số, dấu chấm, gạch dưới")
    if normalized == get_settings().admin_username.lower() or await session.scalar(
        select(AdminAccount.id).where(AdminAccount.username == normalized)
    ):
        return RedirectResponse(
            "/admin/staff?error=" + quote("Tên đăng nhập đã được dùng."), status_code=303
        )
    store, _ = await get_default_context(session)
    assigned = await _valid_staff_bots(session, store.id, bot_ids or [])
    account = AdminAccount(
        store_id=store.id,
        username=normalized,
        password_hash=await asyncio.to_thread(hash_password, password),
        role=AdminRole.STAFF,
        is_active=True,
        must_change_password=True,
    )
    session.add(account)
    await session.flush()
    session.add_all(
        StaffBotAccess(account_id=account.id, bot_instance_id=bot_id) for bot_id in assigned
    )
    session.add(
        AuditLog(
            actor=admin,
            action="STAFF_CREATED",
            entity_type="admin_account",
            entity_id=account.id,
            details={"bot_ids": [str(item) for item in assigned]},
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/staff?notice=" + quote("Đã tạo tài khoản nhân viên."), status_code=303
    )


async def _owner_staff_account(session: AsyncSession, account_id: uuid.UUID) -> AdminAccount:
    store, _ = await get_default_context(session)
    account = await session.get(AdminAccount, account_id)
    if account is None or account.role != AdminRole.STAFF or account.store_id != store.id:
        raise HTTPException(404, "Không tìm thấy nhân viên")
    return account


async def update_staff_bots(
    account_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    bot_ids: Annotated[list[uuid.UUID] | None, Form()] = None,
) -> RedirectResponse:
    account = await _owner_staff_account(session, account_id)
    assigned = await _valid_staff_bots(session, account.store_id, bot_ids or [])
    await session.execute(delete(StaffBotAccess).where(StaffBotAccess.account_id == account.id))
    session.add_all(
        StaffBotAccess(account_id=account.id, bot_instance_id=bot_id) for bot_id in assigned
    )
    session.add(
        AuditLog(
            actor=admin,
            action="STAFF_BOTS_UPDATED",
            entity_type="admin_account",
            entity_id=account.id,
            details={"bot_ids": [str(item) for item in assigned]},
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/staff?notice=" + quote("Đã cập nhật bot được giao."), status_code=303
    )


async def toggle_staff_account(
    account_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    enabled: Annotated[bool, Form()],
) -> RedirectResponse:
    account = await _owner_staff_account(session, account_id)
    account.is_active = enabled
    account.auth_version += 1
    session.add(
        AuditLog(
            actor=admin,
            action="STAFF_ENABLED" if enabled else "STAFF_DISABLED",
            entity_type="admin_account",
            entity_id=account.id,
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/staff?notice=" + quote("Đã cập nhật trạng thái nhân viên."), status_code=303
    )


async def reset_staff_password(
    account_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    password: Annotated[str, Form(min_length=10, max_length=200)],
) -> RedirectResponse:
    account = await _owner_staff_account(session, account_id)
    account.password_hash = await asyncio.to_thread(hash_password, password)
    account.must_change_password = True
    account.auth_version += 1
    session.add(
        AuditLog(
            actor=admin,
            action="STAFF_PASSWORD_RESET",
            entity_type="admin_account",
            entity_id=account.id,
        )
    )
    await session.commit()
    return RedirectResponse("/admin/staff?notice=" + quote("Đã đặt lại mật khẩu."), status_code=303)


async def submit_service_result(
    order_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    result: Annotated[str, Form(min_length=1, max_length=10000)],
) -> RedirectResponse:
    if not await submit_service_result_job(session, order_id, result):
        raise HTTPException(409, "Đơn chưa sẵn sàng để trả kết quả")
    session.add(
        AuditLog(
            actor=admin,
            action="SERVICE_RESULT_SUBMITTED",
            entity_type="order",
            entity_id=order_id,
            details={"length": len(result.strip())},
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/orders/{order_id}", status_code=status.HTTP_303_SEE_OTHER)


async def resolve_delivery_review(
    order_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    resolution: Annotated[str, Form()],
) -> RedirectResponse:
    if resolution not in {"delivered", "retry"}:
        raise HTTPException(400, "Cách xử lý không hợp lệ")
    order = await session.get(Order, order_id)
    if order is None or order.status != OrderStatus.PAID:
        raise HTTPException(409, "Đơn không ở trạng thái chờ giao")
    delivery = await session.scalar(select(Delivery).where(Delivery.order_id == order_id))
    job = await session.scalar(
        select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order_id)
    )
    if delivery is not None and delivery.status == DeliveryStatus.REVIEW:
        next_status = DeliveryStatus.SENT if resolution == "delivered" else DeliveryStatus.PENDING
        changed = await session.scalar(
            update(Delivery)
            .where(Delivery.id == delivery.id, Delivery.status == DeliveryStatus.REVIEW)
            .values(
                status=next_status,
                sent_at=datetime.now(UTC) if resolution == "delivered" else None,
                last_error=None,
            )
            .returning(Delivery.id)
        )
        if changed is None:
            raise HTTPException(409, "Trạng thái giao hàng đã thay đổi")
        if resolution == "delivered":
            order.status = OrderStatus.FULFILLED
            order.delivered_at = datetime.now(UTC)
            # đơn nhiều tài khoản: Delivery chỉ trỏ cái đầu, các cái còn lại giữ theo mã đơn
            await session.execute(
                update(InventoryItem)
                .where(
                    or_(
                        InventoryItem.id == delivery.inventory_item_id,
                        and_(
                            InventoryItem.reserved_order_id == order.id,
                            InventoryItem.status == InventoryStatus.RESERVED,
                        ),
                    )
                )
                .values(
                    status=InventoryStatus.SOLD, sold_order_id=order.id, reserved_order_id=None
                )
            )
    elif job is not None and job.status == ServiceWorkStatus.REVIEW:
        next_status = (
            ServiceWorkStatus.SENT if resolution == "delivered" else ServiceWorkStatus.SUBMITTED
        )
        changed = await session.scalar(
            update(ServiceWorkOrder)
            .where(
                ServiceWorkOrder.id == job.id, ServiceWorkOrder.status == ServiceWorkStatus.REVIEW
            )
            .values(
                status=next_status,
                sent_at=datetime.now(UTC) if resolution == "delivered" else None,
                last_error=None,
            )
            .returning(ServiceWorkOrder.id)
        )
        if changed is None:
            raise HTTPException(409, "Trạng thái giao hàng đã thay đổi")
        if resolution == "delivered":
            order.status = OrderStatus.FULFILLED
            order.delivered_at = datetime.now(UTC)
    else:
        raise HTTPException(409, "Đơn này không cần kiểm tra giao hàng")
    session.add(
        AuditLog(
            actor=admin,
            action="DELIVERY_REVIEW_RESOLVED",
            entity_type="order",
            entity_id=order_id,
            details={"resolution": resolution},
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/orders/{order_id}", status_code=status.HTTP_303_SEE_OTHER)


def _purgeable_orders_query(cutoff: datetime):
    has_payment_event = (
        select(PaymentEvent.id)
        .join(PaymentAttempt, PaymentEvent.payment_attempt_id == PaymentAttempt.id)
        .where(PaymentAttempt.order_id == Order.id)
        .exists()
    )
    return select(Order.id).where(
        Order.status.in_((OrderStatus.EXPIRED, OrderStatus.CANCELLED)),
        Order.created_at < cutoff,
        ~has_payment_event,
    )


async def purge_old_data(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    password: Annotated[str, Form(max_length=255)],
    confirmation: Annotated[str, Form(max_length=20)],
    include_recent: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    settings = get_settings()
    if not secrets.compare_digest(password, settings.admin_password):
        return RedirectResponse(
            "/admin/maintenance?error=" + quote("Mật khẩu admin không đúng."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if confirmation.strip() != "XÓA DỮ LIỆU":
        return RedirectResponse(
            "/admin/maintenance?error=" + quote("Câu xác nhận chưa chính xác."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    include_recent = include_recent and not settings.is_production
    order_cutoff = datetime.now(UTC) if include_recent else datetime.now(UTC) - timedelta(days=30)
    notification_cutoff = datetime.now(UTC) - timedelta(days=90)
    order_ids = list(await session.scalars(_purgeable_orders_query(order_cutoff).limit(5000)))
    if order_ids:
        await session.execute(
            update(InventoryItem)
            .where(InventoryItem.reserved_order_id.in_(order_ids))
            .values(status=InventoryStatus.AVAILABLE, reserved_order_id=None)
        )
        await session.execute(
            delete(ServiceWorkOrder).where(ServiceWorkOrder.order_id.in_(order_ids))
        )
        await session.execute(delete(PaymentAttempt).where(PaymentAttempt.order_id.in_(order_ids)))
        await session.execute(delete(OrderItem).where(OrderItem.order_id.in_(order_ids)))
        await session.execute(delete(Order).where(Order.id.in_(order_ids)))
    notification_result = await session.execute(
        delete(AdminNotification).where(
            AdminNotification.is_read.is_(True),
            AdminNotification.created_at < notification_cutoff,
        )
    )
    notification_count = int(notification_result.rowcount or 0)
    cleaned = len(order_ids) + notification_count
    session.add(
        AuditLog(
            actor=admin,
            action="SAFE_DATA_PURGE",
            entity_type="maintenance",
            details={
                "orders": len(order_ids),
                "notifications": notification_count,
                "order_cutoff_days": 30,
                "included_recent_test_orders": include_recent,
            },
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/maintenance?cleaned={cleaned}", status_code=status.HTTP_303_SEE_OTHER
    )


async def update_customer_status(
    user_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    new_status: Annotated[UserStatus, Form()],
) -> RedirectResponse:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Không tìm thấy khách Telegram")
    if new_status not in {UserStatus.ACTIVE, UserStatus.BLOCKED}:
        raise HTTPException(400, "Trạng thái này chỉ được cập nhật tự động bởi Telegram")
    old_status = user.status
    user.status = new_status
    session.add(
        AuditLog(
            actor=admin,
            action="CUSTOMER_STATUS_UPDATED",
            entity_type="user",
            entity_id=user.id,
            details={"old": old_status.value, "new": new_status.value},
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/customers/{user.id}", status_code=status.HTTP_303_SEE_OTHER)


async def update_customer_notifications(
    user_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    enabled: Annotated[bool, Form()],
) -> RedirectResponse:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Không tìm thấy khách Telegram")
    user.notification_enabled = enabled
    session.add(
        AuditLog(
            actor=admin,
            action="CUSTOMER_NOTIFICATIONS_UPDATED",
            entity_type="user",
            entity_id=user.id,
            details={"enabled": enabled},
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/customers/{user.id}", status_code=status.HTTP_303_SEE_OTHER)


async def update_customer_wallet(
    user_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    amount_vnd: Annotated[int, Form(ge=-100_000_000, le=100_000_000)],
    reason: Annotated[str, Form(min_length=3, max_length=500)],
    request_id: Annotated[uuid.UUID | None, Form()] = None,
) -> RedirectResponse:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Không tìm thấy khách Telegram")
    back = RedirectResponse(f"/admin/customers/{user.id}", status_code=status.HTTP_303_SEE_OTHER)
    # Mỗi lần mở form có một mã riêng: bấm đúp / gửi lại form thì lần sau trùng mã, bỏ qua.
    idempotency_key = f"admin:{request_id or uuid.uuid4()}"
    if await session.scalar(
        select(WalletLedger.id).where(WalletLedger.idempotency_key == idempotency_key)
    ):
        return back
    try:
        wallet = await adjust_wallet(
            session,
            user_id=user.id,
            amount_vnd=amount_vnd,
            reason=reason,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except IntegrityError:  # hai lần bấm tới cùng lúc: lần sau đụng mã trùng
        await session.rollback()
        return back
    session.add(
        AuditLog(
            actor=admin,
            action="WALLET_ADJUSTED",
            entity_type="user",
            entity_id=user.id,
            details={
                "amount_vnd": amount_vnd,
                "balance_after_vnd": wallet.balance_vnd,
                "reason": reason,
            },
        )
    )
    await session.commit()
    return back


async def save_notification_settings(
    bot_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    customer_notifications_enabled: Annotated[bool, Form()] = False,
    notify_order_expired: Annotated[bool, Form()] = False,
    notify_paid_out_of_stock: Annotated[bool, Form()] = False,
    admin_notify_order: Annotated[bool, Form()] = False,
    admin_notify_payment: Annotated[bool, Form()] = False,
    admin_notify_stock: Annotated[bool, Form()] = False,
    admin_notify_bot: Annotated[bool, Form()] = False,
    admin_notify_system: Annotated[bool, Form()] = False,
    admin_telegram_ids: Annotated[str, Form(max_length=500)] = "",
) -> RedirectResponse:
    bot = await session.get(BotInstance, bot_id)
    if bot is None:
        raise HTTPException(404, "Không tìm thấy bot")
    try:
        admin_ids = parse_admin_ids(admin_telegram_ids)
    except ValueError as exc:
        raise HTTPException(400, f"ID Telegram không hợp lệ: {exc}. Chỉ nhập số, cách nhau bằng dấu phẩy") from exc
    configuration = await session.scalar(
        select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id)
    )
    if configuration is None:
        configuration = BotConfiguration(store_id=bot.store_id, bot_instance_id=bot.id)
        session.add(configuration)
    for field_name, value in {
        "customer_notifications_enabled": customer_notifications_enabled,
        "notify_order_expired": notify_order_expired,
        "notify_paid_out_of_stock": notify_paid_out_of_stock,
        "admin_notify_order": admin_notify_order,
        "admin_notify_payment": admin_notify_payment,
        "admin_notify_stock": admin_notify_stock,
        "admin_notify_bot": admin_notify_bot,
        "admin_notify_system": admin_notify_system,
        "admin_telegram_ids": ",".join(str(item) for item in admin_ids),
    }.items():
        setattr(configuration, field_name, value)
    session.add(
        AuditLog(
            actor=admin,
            action="NOTIFICATION_SETTINGS_UPDATED",
            entity_type="bot_instance",
            entity_id=bot.id,
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/settings/notifications?notice=" + quote("Đã lưu cấu hình thông báo."),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def send_customer_notification(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    bot_id: Annotated[uuid.UUID, Form()],
    audience: Annotated[NotificationAudience, Form()],
    message: Annotated[str, Form(min_length=1, max_length=3500)],
    telegram_user_id: Annotated[str, Form(max_length=24)] = "",
    product_id: Annotated[str, Form(max_length=36)] = "",
    media: Annotated[UploadFile | None, File()] = None,
) -> RedirectResponse:
    store, _default_bot = await get_default_context(session)
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.store_id != store.id:
        raise HTTPException(404, "Không tìm thấy bot")
    target_user_id = None
    if audience == NotificationAudience.USER:
        if not telegram_user_id.strip().isdigit():
            return RedirectResponse(
                "/admin/customer-notifications?error=" + quote("Telegram User ID không hợp lệ."),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        target_user_id = int(telegram_user_id.strip())
    try:
        selected_product_id = uuid.UUID(product_id) if product_id else None
    except ValueError:
        return RedirectResponse(
            "/admin/customer-notifications?error=" + quote("Sản phẩm không hợp lệ."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    media_data = await media.read(50 * 1024 * 1024 + 1) if media is not None and media.filename else b""
    try:
        media_kind = check_campaign_media(media_data) if media_data else None
        campaign = await queue_campaign(
            session,
            store_id=store.id,
            bot_instance_id=bot.id,
            audience=audience,
            message=message.strip(),
            created_by=admin,
            telegram_user_id=target_user_id,
            product_id=selected_product_id,
        )
    except ValueError as exc:
        return RedirectResponse(
            "/admin/customer-notifications?error=" + quote(str(exc)),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    session.add(
        AuditLog(
            actor=admin,
            action="CUSTOMER_NOTIFICATION_QUEUED",
            entity_type="notification_campaign",
            entity_id=campaign.id,
            details={
                "bot_id": str(bot.id),
                "targets": campaign.target_count,
                "product_id": product_id or None,
                "media": media_kind,
            },
        )
    )
    if media_kind:  # on disk before the commit: the worker never sends this campaign without it
        save_campaign_media(campaign.id, media_kind, media_data)
    await session.commit()
    return RedirectResponse(
        "/admin/customer-notifications?notice="
        + quote(f"Đã xếp hàng gửi tới {campaign.target_count} khách."),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def toggle_customer_notifications(
    bot_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    enabled: Annotated[bool, Form()],
) -> RedirectResponse:
    bot = await session.get(BotInstance, bot_id)
    if bot is None:
        raise HTTPException(404, "Không tìm thấy bot")
    configuration = await get_bot_configuration(session, bot.id)
    if configuration is None:
        configuration = BotConfiguration(
            store_id=bot.store_id,
            bot_instance_id=bot.id,
            shop_name=bot.display_name,
        )
        session.add(configuration)
    configuration.customer_notifications_enabled = enabled
    session.add(
        AuditLog(
            actor=admin,
            action="CUSTOMER_NOTIFICATION_SETTING_UPDATED",
            entity_type="bot_instance",
            entity_id=bot.id,
            details={"enabled": enabled},
        )
    )
    await session.commit()
    return RedirectResponse("/admin/customer-notifications", status_code=status.HTTP_303_SEE_OTHER)


async def mark_all_admin_notifications_read(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    group: Annotated[str, Form()] = "",
) -> RedirectResponse:
    store, _bot = await get_default_context(session)
    scope = (notification_group_condition(group),) if group in NOTIFICATION_GROUPS else ()
    await session.execute(
        update(AdminNotification)
        .where(AdminNotification.store_id == store.id, AdminNotification.is_read.is_(False), *scope)
        .values(is_read=True)
    )
    session.add(
        AuditLog(
            actor=admin, action="ADMIN_NOTIFICATIONS_READ_ALL", entity_type="admin_notification"
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/notifications" + (f"?group={group}" if group in NOTIFICATION_GROUPS else ""),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def delete_selected_admin_notifications(
    request: Request,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    store, _bot = await get_default_context(session)
    form = await request.form()
    group = str(form.get("group", ""))
    selected_ids = []
    for raw_id in form.getlist("notification_ids"):
        try:
            selected_ids.append(uuid.UUID(str(raw_id)))
        except ValueError:
            continue
    if selected_ids:
        await session.execute(
            delete(AdminNotification).where(
                AdminNotification.store_id == store.id,
                AdminNotification.id.in_(selected_ids),
            )
        )
        session.add(
            AuditLog(
                actor=admin,
                action="ADMIN_NOTIFICATIONS_DELETED_SELECTED",
                entity_type="admin_notification",
            )
        )
        await session.commit()
    return RedirectResponse(
        "/admin/notifications" + (f"?group={group}" if group in NOTIFICATION_GROUPS else ""),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def delete_all_admin_notifications(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    group: Annotated[str, Form()] = "",
) -> RedirectResponse:
    store, _bot = await get_default_context(session)
    scope = (notification_group_condition(group),) if group in NOTIFICATION_GROUPS else ()
    await session.execute(
        delete(AdminNotification).where(AdminNotification.store_id == store.id, *scope)
    )
    session.add(
        AuditLog(
            actor=admin, action="ADMIN_NOTIFICATIONS_DELETED_ALL", entity_type="admin_notification"
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/notifications" + (f"?group={group}" if group in NOTIFICATION_GROUPS else ""),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def create_partner(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    telegram_username: Annotated[str, Form(max_length=64)] = "",
    login_username: Annotated[str, Form(min_length=4, max_length=64)] = "",
    login_password: Annotated[str, Form(min_length=8, max_length=128)] = "",
    commission_percent: Annotated[float, Form(ge=0, le=100)] = 0,
    notes: Annotated[str, Form(max_length=1000)] = "",
) -> RedirectResponse:
    store = await get_or_create_default_store(session)
    normalized_login = login_username.strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{4,64}", normalized_login):
        raise HTTPException(400, "Tài khoản CTV chỉ gồm chữ thường, số, chấm, gạch ngang")
    if normalized_login == get_settings().admin_username.strip().lower() or await session.scalar(
        select(AdminAccount).where(AdminAccount.username == normalized_login)
    ):
        raise HTTPException(400, "Tài khoản đăng nhập CTV đã tồn tại")
    partner = Partner(
        store_id=store.id,
        display_name=display_name.strip(),
        telegram_username=telegram_username.strip().removeprefix("@") or None,
        commission_basis_points=round(commission_percent * 100),
        notes=notes.strip(),
        status=PartnerStatus.ACTIVE,
    )
    session.add(partner)
    await session.flush()
    session.add(
        AdminAccount(
            store_id=store.id,
            partner_id=partner.id,
            username=normalized_login,
            password_hash=await asyncio.to_thread(hash_password, login_password),
            role=AdminRole.PARTNER,
            is_active=True,
            must_change_password=True,
        )
    )
    session.add(
        AuditLog(
            actor=admin,
            action="PARTNER_CREATED",
            entity_type="partner",
            entity_id=partner.id,
        )
    )
    await session.commit()
    return RedirectResponse("/admin/partners", status_code=status.HTTP_303_SEE_OTHER)


async def update_partner_status(
    partner_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    new_status: Annotated[PartnerStatus, Form()],
) -> RedirectResponse:
    partner = await session.get(Partner, partner_id)
    if partner is None:
        raise HTTPException(404, "Không tìm thấy CTV")
    if new_status not in {PartnerStatus.ACTIVE, PartnerStatus.PAUSED}:
        raise HTTPException(400, "Trạng thái này cần thao tác quản trị nâng cao")
    partner.status = new_status
    account = await session.scalar(
        select(AdminAccount).where(AdminAccount.partner_id == partner.id)
    )
    if account is not None:
        account.is_active = new_status == PartnerStatus.ACTIVE
    if new_status != PartnerStatus.ACTIVE:
        bots = list(
            await session.scalars(select(BotInstance).where(BotInstance.partner_id == partner.id))
        )
        for bot in bots:
            bot.is_enabled = False
    session.add(
        AuditLog(
            actor=admin,
            action="PARTNER_STATUS_UPDATED",
            entity_type="partner",
            entity_id=partner.id,
            details={"status": new_status.value},
        )
    )
    await session.commit()
    return RedirectResponse("/admin/partners", status_code=status.HTTP_303_SEE_OTHER)


def payment_callback_url(public_base_url: str, account_id: uuid.UUID | None = None) -> str:
    base = public_base_url.strip().rstrip("/")
    try:
        parsed = urlsplit(base)
        hostname = parsed.hostname
        _port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return ""
    hostname = hostname.lower()
    if hostname == "localhost" or hostname.endswith(".local"):
        return ""
    try:
        if not ipaddress.ip_address(hostname).is_global:
            return ""
    except ValueError:
        pass
    path = f"/webhooks/sieuthicode/{account_id}" if account_id else "/webhooks/sieuthicode"
    return f"{base}{path}"


async def update_payment_settings(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    payment_account_id: Annotated[str, Form(max_length=36)] = "",
    display_name: Annotated[str, Form(max_length=120)] = "",
    partner_id: Annotated[str, Form(max_length=36)] = "",
    bank_name: Annotated[str, Form(max_length=120)] = "",
    account_number: Annotated[str, Form(max_length=50)] = "",
    account_name: Annotated[str, Form(max_length=120)] = "",
    bank_bin: Annotated[str, Form(max_length=20)] = "",
    webhook_signature: Annotated[str, Form(max_length=255)] = "",
    callback_url: Annotated[str, Form(max_length=500)] = "",
    payment_expiry_minutes: Annotated[int, Form(ge=5, le=1440)] = 10,
    payment_code_prefix: Annotated[str, Form(min_length=1, max_length=8)] = "TT",
    transfer_instructions: Annotated[str, Form(max_length=1000)] = "",
    is_enabled: Annotated[bool, Form()] = False,
) -> Response:
    configuration = await get_payment_configuration(session)
    store, _default_bot = await get_default_context(session)
    if not re.fullmatch(r"[A-Za-z0-9]{1,8}", payment_code_prefix.strip()):
        raise HTTPException(400, "Tiền tố mã thanh toán chỉ được gồm chữ và số")
    callback_url = callback_url.strip()
    selected_account: PaymentAccount | None = None
    create_account = payment_account_id == "new"
    if payment_account_id and not create_account:
        try:
            selected_account_id = uuid.UUID(payment_account_id)
        except ValueError as exc:
            raise HTTPException(400, "Tài khoản nhận tiền không hợp lệ") from exc
        selected_account = await session.get(PaymentAccount, selected_account_id)
        if (
            selected_account is None
            or selected_account.store_id != store.id
            or selected_account.provider_code != PaymentProviderCode.SIEUTHICODE.value
        ):
            raise HTTPException(400, "Không tìm thấy tài khoản Siêu Thị Code của cửa hàng")
    if callback_url:
        parsed_callback = urlsplit(callback_url)
        origin = f"{parsed_callback.scheme}://{parsed_callback.netloc}"
        allowed_callbacks = {payment_callback_url(origin)}
        if selected_account is not None:
            allowed_callbacks.add(payment_callback_url(origin, selected_account.id))
        if callback_url not in allowed_callbacks:
            raise HTTPException(400, "URL callback phải là HTTPS và thuộc đúng tài khoản đã chọn")
    if create_account:
        if not display_name.strip() or not account_number.strip() or not account_name.strip():
            raise HTTPException(400, "Cần nhập đủ tên, số tài khoản và tên chủ tài khoản")
        if bank_name.strip() not in VN_BANK_NAMES:
            raise HTTPException(400, "Vui lòng chọn ngân hàng trong danh sách")
        try:
            parsed_partner_id = uuid.UUID(partner_id) if partner_id else None
        except ValueError as exc:
            raise HTTPException(400, "CTV không hợp lệ") from exc
        partner = await session.get(Partner, parsed_partner_id) if parsed_partner_id else None
        if parsed_partner_id and (partner is None or partner.store_id != store.id):
            raise HTTPException(400, "CTV không thuộc cửa hàng hiện tại")
        duplicate = await session.scalar(
            select(PaymentAccount.id).where(
                PaymentAccount.store_id == store.id,
                PaymentAccount.provider_code == PaymentProviderCode.SIEUTHICODE.value,
                PaymentAccount.bank_name == bank_name.strip(),
                PaymentAccount.account_number == account_number.strip(),
            )
        )
        if duplicate:
            raise HTTPException(400, "Số tài khoản này đã được lưu; hãy chọn trong danh sách")
    if is_enabled and not (
        webhook_signature.strip() or (configuration and configuration.webhook_signature_encrypted)
    ):
        return RedirectResponse(
            "/admin/settings/payments?error="
            + quote("Cần API Signature trước khi bật xác nhận chuyển khoản."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if create_account:
        selected_account = PaymentAccount(
            store_id=store.id,
            partner_id=parsed_partner_id,
            provider_code=PaymentProviderCode.SIEUTHICODE.value,
            display_name=display_name.strip(),
            currency=PaymentAccountCurrency.VND,
            bank_name=bank_name.strip(),
            account_number=account_number.strip(),
            account_name=account_name.strip().upper(),
            is_enabled=is_enabled,
        )
        session.add(selected_account)
        await session.flush()
        session.add(
            AuditLog(
                actor=admin,
                action="PAYMENT_ACCOUNT_CREATED",
                entity_type="payment_account",
                entity_id=selected_account.id,
                details={"provider": PaymentProviderCode.SIEUTHICODE.value},
            )
        )
    elif selected_account is not None:
        selected_account.is_enabled = is_enabled
    if configuration is None:
        configuration = PaymentConfiguration(store_id=store.id)
        session.add(configuration)
    elif configuration.store_id is None:
        configuration.store_id = store.id
    configuration.bank_name = selected_account.bank_name if selected_account else bank_name.strip()
    configuration.bank_bin = bank_bin.strip()
    configuration.account_number = (
        selected_account.account_number if selected_account else account_number.strip()
    )
    configuration.account_name = (
        selected_account.account_name if selected_account else account_name.strip().upper()
    )
    configuration.is_enabled = is_enabled
    configuration.payment_expiry_minutes = payment_expiry_minutes
    configuration.payment_code_prefix = payment_code_prefix.strip().upper()
    configuration.transfer_instructions = transfer_instructions.strip()
    if webhook_signature:
        configuration.webhook_signature_encrypted = encrypt_secret(webhook_signature.strip())
    provider_configuration = await session.scalar(
        select(PaymentProviderConfiguration).where(
            PaymentProviderConfiguration.provider_code == PaymentProviderCode.SIEUTHICODE
        )
    )
    if provider_configuration is not None:
        provider_configuration.is_enabled = is_enabled
        provider_configuration.settings = {
            "webhook_path": "/webhooks/sieuthicode",
            "callback_url": callback_url,
        }
    await session.flush()
    session.add(
        AuditLog(
            actor=admin,
            action="PAYMENT_CONFIGURATION_UPDATED",
            entity_type="payment_configuration",
            entity_id=configuration.id,
            details={
                "provider": configuration.provider,
                "enabled": is_enabled,
                "signature_changed": bool(webhook_signature),
                "payment_account_id": str(selected_account.id) if selected_account else None,
            },
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/settings/payments?saved=1", status_code=status.HTTP_303_SEE_OTHER
    )


async def create_payment_account(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    provider_code: Annotated[PaymentProviderCode, Form()],
    partner_id: Annotated[str, Form(max_length=36)] = "",
    bank_name: Annotated[str, Form(max_length=120)] = "",
    account_number: Annotated[str, Form(max_length=80)] = "",
    account_name: Annotated[str, Form(max_length=120)] = "",
    wallet_address: Annotated[str, Form(max_length=255)] = "",
    credential: Annotated[str, Form(max_length=1000)] = "",
) -> RedirectResponse:
    store = await get_or_create_default_store(session)
    parsed_partner_id = uuid.UUID(partner_id) if partner_id else None
    partner = await session.get(Partner, parsed_partner_id) if parsed_partner_id else None
    if parsed_partner_id and (partner is None or partner.store_id != store.id):
        raise HTTPException(400, "CTV không thuộc cửa hàng hiện tại")
    is_sieuthicode = provider_code == PaymentProviderCode.SIEUTHICODE
    is_usdt = provider_code == PaymentProviderCode.QUYEN_BANK_USDT
    if is_usdt and not wallet_address.strip():
        raise HTTPException(400, "Cần nhập địa chỉ ví cho Quyến Bank - USDT")
    if not is_usdt and not (bank_name.strip() and account_number.strip() and account_name.strip()):
        raise HTTPException(400, "Cần nhập đủ ngân hàng, số tài khoản và tên chủ tài khoản")
    if not is_usdt and bank_name.strip() not in VN_BANK_NAMES:
        raise HTTPException(400, "Vui lòng chọn ngân hàng trong danh sách")
    account = PaymentAccount(
        store_id=store.id,
        partner_id=parsed_partner_id,
        provider_code=provider_code.value,
        display_name=display_name.strip(),
        currency=(PaymentAccountCurrency.USDT if is_usdt else PaymentAccountCurrency.VND),
        bank_name="" if is_usdt else bank_name.strip(),
        account_number="" if is_usdt else account_number.strip(),
        account_name="" if is_usdt else account_name.strip().upper(),
        wallet_address=wallet_address.strip() if is_usdt else "",
        credentials_encrypted=(
            encrypt_secret(credential.strip())
            if credential.strip() and not is_sieuthicode
            else None
        ),
        is_enabled=False,
        poll_interval_seconds=30,
    )
    session.add(account)
    await session.flush()
    session.add(
        AuditLog(
            actor=admin,
            action="PAYMENT_ACCOUNT_CREATED",
            entity_type="payment_account",
            entity_id=account.id,
            details={
                "provider": provider_code.value,
                "currency": account.currency.value,
                "partner_id": str(parsed_partner_id) if parsed_partner_id else None,
            },
        )
    )
    await session.commit()
    return RedirectResponse("/admin/settings/payments", status_code=status.HTTP_303_SEE_OTHER)


async def delete_payment_account(
    account_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    account = await session.scalar(
        select(PaymentAccount).where(PaymentAccount.id == account_id).with_for_update()
    )
    if account is None:
        raise HTTPException(404, "Không tìm thấy tài khoản nhận tiền")
    if account.is_enabled:
        raise HTTPException(409, "Hãy tắt tài khoản trước khi xóa")
    for model in (Order, PaymentAttempt, PaymentEvent):
        used = await session.scalar(
            select(model.id).where(model.payment_account_id == account.id).limit(1)
        )
        if used is not None:
            raise HTTPException(409, "Tài khoản đã có lịch sử thanh toán nên không thể xóa")
    await session.execute(
        delete(BotPaymentAccount).where(BotPaymentAccount.payment_account_id == account.id)
    )
    configuration = await get_payment_configuration(session)
    if (
        configuration
        and configuration.bank_name == account.bank_name
        and configuration.account_number == account.account_number
    ):
        configuration.bank_name = ""
        configuration.account_number = ""
        configuration.account_name = ""
    session.add(
        AuditLog(
            actor=admin,
            action="PAYMENT_ACCOUNT_DELETED",
            entity_type="payment_account",
            entity_id=account.id,
            details={"provider": account.provider_code},
        )
    )
    await session.delete(account)
    await session.commit()
    return RedirectResponse("/admin/settings/payments", status_code=status.HTTP_303_SEE_OTHER)


async def toggle_payment_account(
    account_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    await session.scalar(
        select(PaymentConfiguration)
        .order_by(PaymentConfiguration.created_at)
        .limit(1)
        .with_for_update()
    )
    account = await session.get(PaymentAccount, account_id)
    if account is None:
        raise HTTPException(404, "Không tìm thấy tài khoản nhận tiền")
    if account.provider_code != PaymentProviderCode.SIEUTHICODE.value:
        raise HTTPException(400, "Kênh Quyến Bank chưa có tài liệu API nên chưa thể bật")
    configuration = await get_payment_configuration(session)
    if not account.is_enabled and (
        configuration is None
        or not configuration.is_enabled
        or not configuration.webhook_signature_encrypted
    ):
        raise HTTPException(400, "Cần bật kết nối webhook Siêu Thị Code trước")
    account.is_enabled = not account.is_enabled
    session.add(
        AuditLog(
            actor=admin,
            action="PAYMENT_ACCOUNT_STATUS_UPDATED",
            entity_type="payment_account",
            entity_id=account.id,
            details={"enabled": account.is_enabled},
        )
    )
    await session.commit()
    return RedirectResponse("/admin/settings/payments", status_code=status.HTTP_303_SEE_OTHER)


async def toggle_bot_instance(
    bot_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    bot = await session.get(BotInstance, bot_id)
    if bot is None:
        raise HTTPException(404, "Không tìm thấy bot")
    if bot.approval_status != BotApprovalStatus.APPROVED:
        raise HTTPException(400, "Cần duyệt bot trước khi bật")
    bot.is_enabled = not bot.is_enabled
    configuration = await get_bot_configuration(session, bot.id)
    if configuration is not None:
        configuration.is_enabled = bot.is_enabled
    session.add(
        AuditLog(
            actor=admin,
            action="BOT_INSTANCE_STATUS_UPDATED",
            entity_type="bot_instance",
            entity_id=bot.id,
            details={"enabled": bot.is_enabled},
        )
    )
    await session.commit()
    return RedirectResponse("/admin/bots", status_code=status.HTTP_303_SEE_OTHER)


async def approve_partner_bot(
    bot_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.partner_id is None:
        raise HTTPException(404, "Không tìm thấy bot CTV")
    bot.approval_status = BotApprovalStatus.APPROVED
    bot.is_enabled = True
    configuration = await get_bot_configuration(session, bot.id)
    if configuration is not None:
        configuration.is_enabled = True
    session.add(
        AuditLog(
            actor=admin,
            action="PARTNER_BOT_APPROVED",
            entity_type="bot_instance",
            entity_id=bot.id,
        )
    )
    await session.commit()
    return RedirectResponse("/admin/bots", status_code=status.HTTP_303_SEE_OTHER)


async def toggle_bot_payment_account(
    bot_id: uuid.UUID,
    account_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    bot = await session.get(BotInstance, bot_id)
    account = await session.get(PaymentAccount, account_id)
    if bot is None or account is None or bot.store_id != account.store_id:
        raise HTTPException(404, "Không tìm thấy bot hoặc tài khoản thanh toán")
    if account.partner_id != bot.partner_id:
        raise HTTPException(400, "Tài khoản thanh toán không được cấp cho CTV này")
    mapping = await session.scalar(
        select(BotPaymentAccount).where(
            BotPaymentAccount.bot_instance_id == bot.id,
            BotPaymentAccount.payment_account_id == account.id,
        )
    )
    if mapping is None:
        await session.execute(
            update(BotPaymentAccount)
            .where(BotPaymentAccount.bot_instance_id == bot.id)
            .values(is_enabled=False)
        )
        mapping = BotPaymentAccount(
            bot_instance_id=bot.id,
            payment_account_id=account.id,
            is_enabled=True,
            priority=account.priority,
        )
        session.add(mapping)
    else:
        enabling = not mapping.is_enabled
        if enabling:
            await session.execute(
                update(BotPaymentAccount)
                .where(
                    BotPaymentAccount.bot_instance_id == bot.id,
                    BotPaymentAccount.id != mapping.id,
                )
                .values(is_enabled=False)
            )
        mapping.is_enabled = enabling
    await session.flush()
    session.add(
        AuditLog(
            actor=admin,
            action="BOT_PAYMENT_ACCOUNT_UPDATED",
            entity_type="bot_payment_account",
            entity_id=mapping.id,
            details={
                "bot_id": str(bot.id),
                "payment_account_id": str(account.id),
                "enabled": mapping.is_enabled,
            },
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/bots/{bot.id}", status_code=status.HTTP_303_SEE_OTHER)


async def create_category(
    _: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    slug: Annotated[str, Form(max_length=255)] = "",
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",
    image: Annotated[UploadFile | None, File()] = None,
) -> RedirectResponse:
    slug_source = slug.strip() or name.strip()
    store = await get_or_create_default_store(session)
    image_result = await read_product_image(image)
    last_position = await session.scalar(
        select(func.max(Category.sort_order)).where(
            Category.store_id == store.id, Category.partner_id.is_(None)
        )
    )
    category = Category(
        store_id=store.id,
        name=name.strip(),
        icon_emoji=catalog_icon_or_400(icon_emoji),
        custom_emoji_id=custom_emoji_or_400(custom_emoji_id),
        image_data=image_result[0] if image_result else None,
        image_mime=image_result[1] if image_result else None,
        slug=await unique_category_slug(session, slug_source),
        sort_order=(last_position if last_position is not None else -1) + 1,
    )
    session.add(category)
    session.add(AuditLog(actor="owner", action="CATEGORY_CREATED", entity_type="category"))
    await session.commit()
    return RedirectResponse("/admin/catalog", status_code=status.HTTP_303_SEE_OTHER)


async def toggle_category(
    category_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    store = await get_or_create_default_store(session)
    category = await session.scalar(
        select(Category)
        .where(Category.id == category_id, Category.store_id == store.id, Category.partner_id.is_(None))
        .with_for_update()
    )
    if category is None:
        raise HTTPException(404, "Không tìm thấy danh mục")
    category.is_active = not category.is_active
    session.add(
        AuditLog(
            actor=admin, action="CATEGORY_VISIBILITY_CHANGED", entity_type="category",
            entity_id=category.id, details={"is_active": category.is_active},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/catalog?category={category.id}#category-{category.id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def update_category(
    category_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    icon_emoji: Annotated[str | None, Form(max_length=16)] = None,
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",  # "" arrives as default: clears
    image: Annotated[UploadFile | None, File()] = None,
    remove_image: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    category = await session.get(Category, category_id)
    if category is None:
        raise HTTPException(404, "Không tìm thấy danh mục")
    category.name = name.strip()
    if icon_emoji is not None:
        category.icon_emoji = catalog_icon_or_400(icon_emoji)
    category.custom_emoji_id = custom_emoji_or_400(custom_emoji_id)
    image_result = await read_product_image(image)
    if image_result:
        category.image_data, category.image_mime = image_result
    elif remove_image:
        category.image_data = None
        category.image_mime = None
    session.add(
        AuditLog(
            actor=admin, action="CATEGORY_UPDATED", entity_type="category", entity_id=category.id
        )
    )
    await session.commit()
    return RedirectResponse(
        "/admin/catalog?notice=" + quote("Đã cập nhật danh mục."),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def delete_category(
    category_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    category = await session.get(Category, category_id)
    if category is None:
        raise HTTPException(404, "Không tìm thấy danh mục")
    if category.slug == "tai-khoan":
        return RedirectResponse(
            "/admin/catalog?error="
            + quote("Danh mục Tài khoản là danh mục mặc định và không thể xóa."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    product_count = int(
        await session.scalar(
            select(func.count(Product.id)).where(Product.category_id == category.id)
        )
        or 0
    )
    if product_count:
        return RedirectResponse(
            "/admin/catalog?error="
            + quote("Không thể xóa danh mục đang có sản phẩm. Hãy chuyển hoặc xóa sản phẩm trước."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    session.add(
        AuditLog(
            actor=admin, action="CATEGORY_DELETED", entity_type="category", entity_id=category.id
        )
    )
    await session.delete(category)
    await session.commit()
    return RedirectResponse(
        "/admin/catalog?notice=" + quote("Đã xóa danh mục trống."),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def read_product_image(image: UploadFile | None) -> tuple[bytes, str] | None:
    if image is None or not image.filename:
        return None
    data = await image.read(MAX_PRODUCT_IMAGE_BYTES + 1)
    if len(data) > MAX_PRODUCT_IMAGE_BYTES:
        raise HTTPException(400, "Ảnh sản phẩm phải nhỏ hơn 2 MB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        mime = "image/jpeg"
    else:
        raise HTTPException(400, "Chỉ hỗ trợ ảnh JPG hoặc PNG hợp lệ")
    return data, mime


async def create_product(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    category_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",
    description: Annotated[str, Form(max_length=5000)] = "",
    image: Annotated[UploadFile | None, File()] = None,
    post_purchase_note: Annotated[str, Form(max_length=2000)] = "",
    customer_info_prompt: Annotated[str, Form(max_length=1000)] = "",
    otp_vip: Annotated[bool, Form()] = False,
    price_vnd: Annotated[int, Form(ge=0)] = 0,
    cost_price_vnd: Annotated[int, Form(ge=0)] = 0,
    product_type: Annotated[ProductType, Form()] = ProductType.AUTO_STOCK,
    warranty_days: Annotated[int, Form(ge=0)] = 0,
    warranty_hours: Annotated[int, Form(ge=0, le=999)] = 0,
    duration_days: Annotated[int | None, Form(ge=0)] = None,
    external_account_url: Annotated[str, Form(max_length=500)] = "",
    is_pinned: Annotated[bool, Form()] = False,
    show_on_shop_home: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
    is_available: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    category = await session.get(Category, category_id)
    if category is None or category.partner_id is not None:
        raise HTTPException(400, "Danh mục không hợp lệ")
    store = await get_or_create_default_store(session)
    image_result = await read_product_image(image)
    try:
        validated_url = validate_account_url(external_account_url) if external_account_url else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if product_type != ProductType.API_ACCOUNT and validated_url:
        raise HTTPException(400, "Link API chỉ dùng cho sản phẩm lấy tài khoản qua API")
    last_position = await session.scalar(
        select(func.max(Product.sort_order)).where(
            Product.category_id == category_id, Product.partner_id.is_(None)
        )
    )
    product = Product(
        store_id=category.store_id or store.id,
        category_id=category_id,
        name=name.strip(),
        icon_emoji=catalog_icon_or_400(icon_emoji),
        custom_emoji_id=custom_emoji_or_400(custom_emoji_id),
        description=description.strip(),
        sort_order=(last_position if last_position is not None else -1) + 1,
        is_pinned=is_pinned,
        image_data=image_result[0] if image_result else None,
        image_mime=image_result[1] if image_result else None,
        post_purchase_note=post_purchase_note.strip(),
        customer_info_prompt=customer_info_prompt.strip() or None,
        otp_service_id=otp_marker_or_400(otp_vip, product_type),
        price_vnd=price_vnd,
        cost_price_vnd=cost_price_vnd,
        product_type=product_type,
        warranty_days=warranty_days,
        warranty_hours=warranty_hours,
        duration_days=duration_days,
        external_account_url_encrypted=(encrypt_secret(validated_url) if validated_url else None),
        status=(ProductStatus.DRAFT if product_type == ProductType.API_ACCOUNT else ProductStatus.ACTIVE),
        show_on_shop_home=show_on_shop_home,
        show_stock_stats=show_stock_stats,
        is_available=True if product_type == ProductType.AUTO_STOCK else is_available,
    )
    session.add(product)
    await session.flush()
    await announce_new_product_if_ready(session, product=product, created_by=admin)
    session.add(
        AuditLog(
            actor=admin,
            action="PRODUCT_CREATED",
            entity_type="product",
            entity_id=product.id,
        )
    )
    await session.commit()
    return RedirectResponse("/admin/products", status_code=status.HTTP_303_SEE_OTHER)


async def toggle_product(
    product_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    store = await get_or_create_default_store(session)
    product = await session.scalar(
        select(Product)
        .where(Product.id == product_id, Product.store_id == store.id, Product.partner_id.is_(None))
        .with_for_update()
    )
    if product is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    if product.status not in (ProductStatus.ACTIVE, ProductStatus.HIDDEN):
        raise HTTPException(409, "Hãy hoàn tất bản nháp trong trang sửa sản phẩm trước khi mở bán")
    category = await session.get(Category, product.category_id)
    if category is None or not category.is_active:
        raise HTTPException(409, "Hãy bật danh mục trước khi đổi trạng thái sản phẩm")
    product.status = (
        ProductStatus.HIDDEN if product.status == ProductStatus.ACTIVE else ProductStatus.ACTIVE
    )
    if product.status == ProductStatus.ACTIVE:
        await session.flush()
        await announce_new_product_if_ready(session, product=product, created_by=admin)
    session.add(
        AuditLog(
            actor=admin, action="PRODUCT_VISIBILITY_CHANGED", entity_type="product",
            entity_id=product.id, details={"status": product.status.value},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/products#category-{product.category_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def product_type_change_problem(
    session: AsyncSession, product: Product, new_type: ProductType | None
) -> str:
    """Only AUTO_STOCK <-> MANUAL_SERVICE, and only when nothing in flight depends on the old type."""
    if new_type is None or new_type == product.product_type:
        return ""
    allowed = {ProductType.AUTO_STOCK, ProductType.MANUAL_SERVICE}
    if new_type not in allowed or product.product_type not in allowed:
        return "Chỉ đổi được giữa Giao tự động từ kho và Order dịch vụ."
    if await session.scalar(
        select(SupplierProduct.id).where(
            SupplierProduct.product_id == product.id, SupplierProduct.is_enabled.is_(True)
        ).limit(1)
    ):
        return "Sản phẩm đang bật Tự mua từ nguồn. Hãy Tắt tự mua ở trang Nguồn hàng trước."
    return await stock_in_use_problem(session, product)


async def stock_in_use_problem(session: AsyncSession, product: Product) -> str:
    if await session.scalar(
        select(InventoryItem.id).where(
            InventoryItem.product_id == product.id,
            InventoryItem.status.in_([InventoryStatus.AVAILABLE, InventoryStatus.RESERVED]),
        ).limit(1)
    ):
        return "Kho của sản phẩm vẫn còn hàng. Hãy dùng hết hoặc xóa kho trước khi đổi."
    if await session.scalar(
        select(Order.id).join(OrderItem, OrderItem.order_id == Order.id).where(
            OrderItem.product_id == product.id,
            Order.status.in_([OrderStatus.PENDING_PAYMENT, OrderStatus.PAID]),
        ).limit(1)
    ):
        return "Sản phẩm còn đơn đang chờ thanh toán hoặc chờ giao. Xử lý xong rồi mới đổi."
    return ""


async def update_product(
    product_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    category_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    icon_emoji: Annotated[str | None, Form(max_length=16)] = None,
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",  # "" arrives as default: clears
    description: Annotated[str, Form(max_length=5000)] = "",
    image: Annotated[UploadFile | None, File()] = None,
    remove_image: Annotated[bool, Form()] = False,
    post_purchase_note: Annotated[str, Form(max_length=2000)] = "",
    post_purchase_image: Annotated[UploadFile | None, File()] = None,
    remove_post_purchase_image: Annotated[bool, Form()] = False,
    customer_info_prompt: Annotated[str, Form(max_length=1000)] = "",
    otp_vip: Annotated[bool, Form()] = False,
    price_vnd: Annotated[int, Form(ge=0)] = 0,
    cost_price_vnd: Annotated[int, Form(ge=0)] = 0,
    product_status: Annotated[ProductStatus, Form()] = ProductStatus.DRAFT,
    warranty_days: Annotated[int, Form(ge=0)] = 0,
    warranty_hours: Annotated[int, Form(ge=0, le=999)] = 0,
    duration_days: Annotated[int | None, Form(ge=0)] = None,
    external_account_url: Annotated[str, Form(max_length=500)] = "",
    is_pinned: Annotated[bool, Form()] = False,
    show_on_shop_home: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
    is_available: Annotated[bool, Form()] = False,
    product_type: Annotated[ProductType | None, Form()] = None,
) -> RedirectResponse:
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    type_problem = await product_type_change_problem(session, product, product_type)
    if type_problem:
        return RedirectResponse(
            f"/admin/products/{product_id}/edit?error=" + quote(type_problem), status_code=303
        )
    switched_to_manual = (
        product_type == ProductType.MANUAL_SERVICE
        and product.product_type == ProductType.AUTO_STOCK
    )
    if product_type is not None:
        product.product_type = product_type
    try:
        validated_url = validate_account_url(external_account_url) if external_account_url else None
    except ValueError as exc:
        return RedirectResponse(
            f"/admin/products/{product_id}/edit?error=" + quote(str(exc)), status_code=303
        )
    if product.product_type == ProductType.API_ACCOUNT:
        if product_status == ProductStatus.ACTIVE:
            if price_vnd <= 0:
                problem = "Nhập giá bán lớn hơn 0đ trước khi mở bán."
            elif not duration_days:
                problem = "Nhập thời hạn thuê (số ngày) trước khi mở bán."
            elif not (validated_url or product.external_account_url_encrypted):
                problem = "Thêm link API tài khoản trước khi mở bán."
            else:
                problem = ""
            if problem:
                return RedirectResponse(
                    f"/admin/products/{product_id}/edit?error=" + quote(problem), status_code=303
                )
    elif validated_url:
        return RedirectResponse(
            f"/admin/products/{product_id}/edit?error="
            + quote("Link API chỉ dùng cho sản phẩm lấy tài khoản qua API."),
            status_code=303,
        )
    category = await session.get(Category, category_id)
    if category is None or category.partner_id != product.partner_id:
        raise HTTPException(400, "Danh mục không hợp lệ")
    if product.category_id != category.id:
        last_position = await session.scalar(
            select(func.max(Product.sort_order)).where(
                Product.category_id == category.id,
                Product.partner_id == product.partner_id
                if product.partner_id is not None
                else Product.partner_id.is_(None),
            )
        )
        product.sort_order = (last_position if last_position is not None else -1) + 1
    product.category_id = category.id
    product.name = name.strip()
    if icon_emoji is not None:
        product.icon_emoji = catalog_icon_or_400(icon_emoji)
    product.custom_emoji_id = custom_emoji_or_400(custom_emoji_id)
    product.description = description.strip()
    image_result = await read_product_image(image)
    if image_result:
        product.image_data, product.image_mime = image_result
    elif remove_image:
        product.image_data = None
        product.image_mime = None
    product.post_purchase_note = post_purchase_note.strip()
    guide_result = await read_product_image(post_purchase_image)
    if guide_result:
        product.post_purchase_image_data, product.post_purchase_image_mime = guide_result
    elif remove_post_purchase_image:
        product.post_purchase_image_data = None
        product.post_purchase_image_mime = None
    product.customer_info_prompt = customer_info_prompt.strip() or None
    product.otp_service_id = otp_marker_or_400(otp_vip, product.product_type)
    product.price_vnd = price_vnd
    product.cost_price_vnd = cost_price_vnd
    source = await session.scalar(
        select(SupplierProduct).where(SupplierProduct.product_id == product.id).limit(1)
    )
    if source is not None:  # hàng nguồn API: giá nhập (và giá bán nếu tự tính) luôn theo nguồn,
        # không theo số cũ trong form (form mở từ trước khi nguồn đổi giá sẽ ghi đè giá nhập cũ)
        await reprice_from_sources(session, product, source)
    product.status = product_status
    product.warranty_days = warranty_days
    product.warranty_hours = warranty_hours
    product.duration_days = duration_days
    product.is_pinned = is_pinned
    if validated_url:
        product.external_account_url_encrypted = encrypt_secret(validated_url)
    product.show_on_shop_home = show_on_shop_home
    product.show_stock_stats = show_stock_stats
    # The AUTO_STOCK form has no "Nhận đơn" switch, so a fresh switch to manual starts open.
    product.is_available = (
        True if product.product_type == ProductType.AUTO_STOCK or switched_to_manual else is_available
    )
    await session.flush()
    if await announce_new_product_if_ready(session, product=product, created_by=admin):
        mapping = await session.scalar(
            select(SupplierProduct).where(
                SupplierProduct.product_id == product.id,
                SupplierProduct.is_enabled.is_(True),
                SupplierProduct.last_restock_notified_at.is_(None),
            )
        )
        if mapping is not None:
            mapping.last_restock_notified_at = datetime.now(UTC)
    session.add(
        AuditLog(actor=admin, action="PRODUCT_UPDATED", entity_type="product", entity_id=product.id)
    )
    await session.commit()
    return RedirectResponse(
        "/admin/products?notice=" + quote("Đã cập nhật sản phẩm."),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def delete_product(
    product_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    inventory_count = int(
        await session.scalar(
            select(func.count(InventoryItem.id)).where(InventoryItem.product_id == product.id)
        )
        or 0
    )
    order_count = int(
        await session.scalar(
            select(func.count(OrderItem.id)).where(OrderItem.product_id == product.id)
        )
        or 0
    )
    # Supplier link blocks DELETE (FK RESTRICT); drop it unless a supplier purchase used it.
    links = list(
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id)
        )
    )
    if links and await session.scalar(
        select(SupplierOrder.id)
        .where(SupplierOrder.supplier_product_id.in_([m.id for m in links]))
        .limit(1)
    ):
        order_count += 1
    if inventory_count or order_count:
        product.status = ProductStatus.ARCHIVED
        action = "PRODUCT_ARCHIVED"
        message = "Sản phẩm có dữ liệu liên quan nên đã được lưu trữ, không xóa lịch sử."
    else:
        action = "PRODUCT_DELETED"
        message = "Đã xóa sản phẩm."
    session.add(AuditLog(actor=admin, action=action, entity_type="product", entity_id=product.id))
    if action == "PRODUCT_DELETED":
        for mapping in links:
            await session.delete(mapping)
        await session.flush()  # mapping rows must go before the product row
        await session.delete(product)
    await session.commit()
    return RedirectResponse(
        "/admin/products?notice=" + quote(message),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def add_inventory(
    product_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    payloads: Annotated[str, Form(min_length=1)],
    cost_vnd: Annotated[int, Form(ge=0)] = 0,
    on_added=None,
) -> RedirectResponse:
    """on_added(các dòng kho mới, đúng thứ tự dán): trang kho riêng ghi thêm trong cùng giao dịch."""
    product = await session.get(Product, product_id)
    if product is None or product.product_type != ProductType.AUTO_STOCK:
        raise HTTPException(400, "Chỉ sản phẩm AUTO_STOCK mới có kho")
    from app.services.supplier_orders import active_supplier_product

    if await active_supplier_product(session, product.id) is not None:
        raise HTTPException(
            409, "Sản phẩm đang dùng nguồn API; hãy tắt tự mua trước khi nhập kho tự quản."
        )
    lines = [line.strip() for line in payloads.splitlines() if line.strip()]
    items = [
        InventoryItem(
            product_id=product.id,
            encrypted_payload=encrypt_secret(line),
            cost_vnd=cost_vnd,
            status=InventoryStatus.AVAILABLE,
        )
        for line in lines
    ]
    session.add_all(items)
    await session.flush()
    if on_added is not None:
        on_added(items)
    if not await announce_new_product_if_ready(session, product=product, created_by=admin):
        await queue_stock_added_notifications(
            session, product=product, added_count=len(lines), created_by=admin
        )
    session.add(
        AuditLog(
            actor=admin,
            action="INVENTORY_IMPORTED",
            entity_type="product",
            entity_id=product.id,
            details={"count": len(lines)},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/products/{product.id}/inventory", status_code=status.HTTP_303_SEE_OTHER
    )


async def update_inventory_item(
    item_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    payload: Annotated[str, Form(min_length=1, max_length=10000)],
    cost_vnd: Annotated[int, Form(ge=0)] = 0,
    item_status: Annotated[InventoryStatus, Form()] = InventoryStatus.AVAILABLE,
) -> RedirectResponse:
    item = await session.get(InventoryItem, item_id)
    if item is None:
        raise HTTPException(404, "Không tìm thấy dữ liệu kho")
    if item.status not in (InventoryStatus.AVAILABLE, InventoryStatus.DISABLED):
        raise HTTPException(409, "Dữ liệu đang gắn với đơn hoặc đã bán nên không thể sửa")
    if item_status not in (InventoryStatus.AVAILABLE, InventoryStatus.DISABLED):
        raise HTTPException(400, "Trạng thái kho không hợp lệ")
    item.encrypted_payload = encrypt_secret(payload.strip())
    item.cost_vnd = cost_vnd
    item.status = item_status
    session.add(
        AuditLog(
            actor=admin,
            action="INVENTORY_ITEM_UPDATED",
            entity_type="inventory_item",
            entity_id=item.id,
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/products/{item.product_id}/inventory", status_code=status.HTTP_303_SEE_OTHER
    )


async def delete_inventory_item(
    item_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    return_product_id: Annotated[uuid.UUID | None, Form()] = None,
) -> RedirectResponse:
    item = await session.get(InventoryItem, item_id)
    if item is None:
        raise HTTPException(404, "Không tìm thấy dữ liệu kho")
    product_id = item.product_id
    if item.status == InventoryStatus.RESERVED:
        return RedirectResponse(
            "/admin/inventory/items?error="
            + quote("Mục này đang được giữ cho một đơn hàng nên chưa thể xóa."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if item.status == InventoryStatus.SOLD:
        item.encrypted_payload = encrypt_secret("[ĐÃ XÓA NỘI DUNG SAU KHI BÁN]")
        action = "INVENTORY_ITEM_SCRUBBED"
    else:
        await session.delete(item)
        action = "INVENTORY_ITEM_DELETED"
    session.add(
        AuditLog(actor=admin, action=action, entity_type="inventory_item", entity_id=item_id)
    )
    await session.commit()
    destination = (
        f"/admin/products/{product_id}/inventory"
        if return_product_id == product_id
        else "/admin/inventory/items"
    )
    return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)


async def bulk_delete_inventory_items(
    product_id: uuid.UUID, admin: str, session: AsyncSession, selected_ids: list[uuid.UUID]
) -> RedirectResponse:
    """Xoá nhiều dòng kho của một sản phẩm; dòng đã bán chỉ xoá nội dung, dòng đang giữ đơn bỏ qua."""
    destination = f"/admin/products/{product_id}/inventory"
    if not selected_ids:
        return RedirectResponse(
            destination + "?error=" + quote("Bạn chưa chọn dữ liệu kho nào."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    items = list(
        await session.scalars(select(InventoryItem).where(
                InventoryItem.id.in_(selected_ids), InventoryItem.product_id == product_id
            ))
    )
    deleted_count = 0
    scrubbed_count = 0
    skipped_count = 0
    for item in items:
        if item.status == InventoryStatus.RESERVED:
            skipped_count += 1
        elif item.status == InventoryStatus.SOLD:
            item.encrypted_payload = encrypt_secret("[ĐÃ XÓA NỘI DUNG SAU KHI BÁN]")
            scrubbed_count += 1
        else:
            await session.delete(item)
            deleted_count += 1
    session.add(
        AuditLog(
            actor=admin,
            action="INVENTORY_ITEMS_BULK_DELETED",
            entity_type="inventory_item",
            details={
                "selected": len(selected_ids),
                "deleted": deleted_count,
                "scrubbed": scrubbed_count,
                "skipped_reserved": skipped_count,
            },
        )
    )
    await session.commit()
    message = f"Đã xóa {deleted_count} mục"
    if scrubbed_count:
        message += f", xóa nội dung {scrubbed_count} mục đã bán"
    if skipped_count:
        message += f"; bỏ qua {skipped_count} mục đang giữ đơn"
    return RedirectResponse(
        destination + "?notice=" + quote(message + "."),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def sold_matches(
    session: AsyncSession,
    q: str,
    selected_product: uuid.UUID | None,
    selected_category: uuid.UUID | None,
    selected_bot: uuid.UUID | None,
    warranty: str,
    from_at: datetime | None,
    to_at: datetime | None,
    shop_only: bool = False,
) -> list[tuple]:
    """Tài khoản đã bán (kho + nguồn API) khớp bộ lọc, mới giao trước; web mới dùng chung."""
    query = (
        select(InventoryItem, Product, Category, Order, OrderItem, User, BotInstance, Delivery)
        .join(Product, Product.id == InventoryItem.product_id)
        .join(Category, Category.id == Product.category_id)
        .outerjoin(Order, Order.id == InventoryItem.sold_order_id)
        .outerjoin(
            OrderItem,
            (OrderItem.order_id == Order.id) & (OrderItem.product_id == InventoryItem.product_id),
        )
        .outerjoin(User, User.id == Order.user_id)
        .outerjoin(BotInstance, BotInstance.id == Order.bot_instance_id)
        .outerjoin(Delivery, Delivery.inventory_item_id == InventoryItem.id)
        .where(InventoryItem.status == InventoryStatus.SOLD)
        .order_by(Order.delivered_at.desc(), InventoryItem.created_at.desc())
    )
    if shop_only:
        query = query.where(Product.partner_id.is_(None))
    if selected_product:
        query = query.where(InventoryItem.product_id == selected_product)
    if selected_category:
        query = query.where(Product.category_id == selected_category)
    if selected_bot:
        query = query.where(Order.bot_instance_id == selected_bot)
    # Sale dates come from delivery, not the day a credential entered stock.
    sale_at = func.coalesce(Order.delivered_at, Delivery.sent_at)
    if from_at:
        query = query.where(sale_at >= from_at)
    if to_at:
        query = query.where(sale_at < to_at)

    now = datetime.now(UTC)
    coverages = list(await session.scalars(select(WarrantyCoverage)))
    coverage_by_stock = {}
    for entry in coverages:
        coverage_by_stock[entry.original_inventory_item_id] = entry
        coverage_by_stock[entry.current_inventory_item_id] = entry
    replacement_claims = list(
        await session.scalars(
            select(WarrantyClaim).where(WarrantyClaim.status == WarrantyStatus.REPLACED)
        )
    )
    replacement_sent = {
        entry.replacement_inventory_item_id: entry.replacement_sent_at
        for entry in replacement_claims
        if entry.replacement_inventory_item_id
    }
    matched = []
    for stock, product, category, order, item, user, bot, delivery in (
        await session.execute(query)
    ).all():
        try:
            payload = decrypt_secret(stock.encrypted_payload)
        except Exception:
            payload = "[Không thể đọc tài khoản; kiểm tra khóa mã hóa]"
        keyword = q.strip().casefold()
        if keyword and not any(
            keyword in str(value or "").casefold()
            for value in (
                payload,
                stock.id,
                product.name,
                category.name,
                order.order_code if order else "",
                user.telegram_username if user else "",
                user.telegram_user_id if user else "",
            )
        ):
            continue
        delivered_at = (
            replacement_sent.get(stock.id)
            or (order.delivered_at if order else None)
            or (delivery.sent_at if delivery else None)
        )
        span = item.warranty_span if item else None
        coverage = coverage_by_stock.get(stock.id)
        if coverage is not None and coverage.current_inventory_item_id != stock.id:
            warranty_state, warranty_text, warranty_end = "replaced", "Đã thay thế", None
        elif coverage is not None and coverage.refunded_at is not None:
            warranty_state, warranty_text, warranty_end = "refunded", "Đã hoàn tiền", None
        elif coverage is not None:
            warranty_end = coverage.warranty_expires_at
            end_aware = (
                warranty_end.replace(tzinfo=UTC) if warranty_end.tzinfo is None else warranty_end
            )
            warranty_state = "active" if end_aware > now else "expired"
            warranty_text = "Còn bảo hành" if warranty_state == "active" else "Hết bảo hành"
        elif span is None:
            warranty_state, warranty_text, warranty_end = "unknown", "Chưa rõ", None
        elif not span:
            warranty_state, warranty_text, warranty_end = "none", "Không bảo hành", None
        elif delivered_at is None:
            warranty_state, warranty_text, warranty_end = "unknown", "Chưa rõ ngày giao", None
        else:
            start = (
                delivered_at.replace(tzinfo=UTC) if delivered_at.tzinfo is None else delivered_at
            )
            warranty_end = start + span
            warranty_state = "active" if warranty_end > now else "expired"
            warranty_text = "Còn bảo hành" if warranty_state == "active" else "Hết bảo hành"
        if warranty and warranty_state != warranty:
            continue
        matched.append(
            (
                stock,
                product,
                category,
                order,
                user,
                bot,
                delivered_at,
                payload,
                warranty_state,
                warranty_text,
                warranty_end,
            )
        )

    api_query = (
        select(ServiceWorkOrder, Order, OrderItem, Product, Category, User, BotInstance)
        .join(Order, Order.id == ServiceWorkOrder.order_id)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(Product, Product.id == OrderItem.product_id)
        .join(Category, Category.id == Product.category_id)
        .join(User, User.id == Order.user_id)
        .outerjoin(BotInstance, BotInstance.id == Order.bot_instance_id)
        .where(
            Product.product_type == ProductType.API_ACCOUNT,
            ServiceWorkOrder.status == ServiceWorkStatus.SENT,
        )
    )
    if shop_only:
        api_query = api_query.where(Product.partner_id.is_(None))
    if selected_product:
        api_query = api_query.where(Product.id == selected_product)
    if selected_category:
        api_query = api_query.where(Product.category_id == selected_category)
    if selected_bot:
        api_query = api_query.where(Order.bot_instance_id == selected_bot)
    if from_at:
        api_query = api_query.where(Order.delivered_at >= from_at)
    if to_at:
        api_query = api_query.where(Order.delivered_at < to_at)
    for job, order, item, product, category, user, bot in (await session.execute(api_query)).all():
        try:
            payload = decrypt_secret(job.result_encrypted) if job.result_encrypted else ""
        except Exception:
            payload = "[Không thể đọc tài khoản; kiểm tra khóa mã hóa]"
        keyword = q.strip().casefold()
        if keyword and not any(
            keyword in str(value or "").casefold()
            for value in (payload, product.name, category.name, order.order_code,
                          user.telegram_username, user.telegram_user_id)
        ):
            continue
        delivered_at = order.delivered_at or job.sent_at
        if not item.warranty_span:
            warranty_state, warranty_text, warranty_end = "none", "Không bảo hành", None
        elif delivered_at is None:
            warranty_state, warranty_text, warranty_end = "unknown", "Chưa rõ ngày giao", None
        else:
            start = delivered_at.replace(tzinfo=UTC) if delivered_at.tzinfo is None else delivered_at
            warranty_end = start + item.warranty_span
            warranty_state = "active" if warranty_end > now else "expired"
            warranty_text = "Còn bảo hành" if warranty_state == "active" else "Hết bảo hành"
        if warranty and warranty_state != warranty:
            continue
        matched.append((None, product, category, order, user, bot, delivered_at,
                        payload, warranty_state, warranty_text, warranty_end))
    matched.sort(
        key=lambda row: (
            row[6].replace(tzinfo=UTC) if row[6] and row[6].tzinfo is None
            else row[6] or datetime.min.replace(tzinfo=UTC)
        ),
        reverse=True,
    )
    return matched


