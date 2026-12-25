import asyncio
import html
import ipaddress
import json
import logging
import re
import secrets
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.responses import Response

from app.bot.keyboards import parse_category_layout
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
    NotificationCampaign,
    NotificationCampaignStatus,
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
    PaymentKind,
    PaymentMatchStatus,
    PaymentProviderCode,
    PaymentProviderConfiguration,
    PaymentStatus,
    ServiceWorkOrder,
    ServiceWorkStatus,
    Wallet,
    WalletLedger,
)
from app.models.user import User, UserStatus
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierProduct,
)
from app.models.warranty import WarrantyClaim, WarrantyCoverage, WarrantyRefund, WarrantyStatus
from app.services.admin_auth import (
    SessionIdentity,
    authenticate,
    client_ip,
    create_session_token,
    hash_password,
    login_blocked,
    read_session_token,
    record_login_failure,
    SESSION_SECONDS,
)
from app.services.bot_commands import configure_bot_commands
from app.services.bot_config import get_bot_configuration, get_effective_bot_token
from app.services.catalog import get_sold_counts, get_stock_count, product_shop_state, supplier_stock_state
from app.services.admin_overview import (
    LIST_LIMIT,
    LOW_BALANCE_VND,
    count_manual_waiting,
    NOTIFICATION_GROUPS,
    count_unread_notifications,
    latest_unread_notifications,
    notification_group_condition,
    notification_order_texts,
    list_manual_orders,
    manual_order_state,
    supplier_balance_state,
    time_ago_vi,
)
from app.services.admin_telegram import parse_admin_ids
from app.services.admin_telegram import submit_service_result as submit_service_result_job
from app.services.order_info import customer_info_html
from app.services.otp_rental import otp_html
from app.services.catalog_icons import normalize_catalog_icon, normalize_custom_emoji_id
from app.services.external_accounts import validate_account_url
from app.services.notifications import (
    announce_new_product_if_ready,
    check_campaign_media,
    queue_campaign,
    queue_stock_added_notifications,
    save_campaign_media,
)
from app.services.order_display import order_status_label
from app.services.payments import adjust_wallet, get_payment_configuration
from app.services.supplier_orders import lead_by_product, reprice_from_sources
from app.services.tenancy import get_default_context, get_or_create_default_store
from app.services.warranty import original_sold_items
from app.web.admin_ui import (
    catalog_emoji_field,
    custom_emoji_field,
    icon,
    order_badge,
    render_admin_page,
    render_login_page,
)

router = APIRouter(prefix="/admin", tags=["admin"])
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


def otp_service_or_400(value: str, product_type: ProductType) -> int | None:
    """Mã dịch vụ thuê OTP ở nguồn; trống = không thuê số."""
    value = value.strip()
    if not value:
        return None
    if product_type != ProductType.MANUAL_SERVICE:
        raise HTTPException(400, "Thuê OTP chỉ dùng cho hình thức Order dịch vụ")
    if not value.isascii() or not value.isdigit() or not 0 < int(value) < 2**31:
        raise HTTPException(400, "Mã dịch vụ OTP phải là số nguyên dương")
    return int(value)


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


def format_vnd(value: int) -> str:
    return f"{value:,}".replace(",", ".") + "đ"


def format_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(VIETNAM_TIMEZONE).strftime("%d/%m/%Y · %H:%M")


def inventory_bulk_script() -> str:
    return """(() => {
      document.querySelectorAll('.inventory-bulk-form').forEach((form) => {
        const selectAll = form.querySelector('.inventory-select-all');
        const checks = [...form.querySelectorAll('.inventory-check')];
        const counter = form.querySelector('.inventory-selection-count');
        const deleteButton = form.querySelector('.inventory-delete-selected');
        const sync = () => {
          const selected = checks.filter((item) => item.checked).length;
          if (counter) counter.textContent = selected ? `Đã chọn ${selected} mục` : 'Chưa chọn mục nào';
          if (deleteButton) deleteButton.disabled = selected === 0;
          if (selectAll) {
            selectAll.checked = checks.length > 0 && selected === checks.length;
            selectAll.indeterminate = selected > 0 && selected < checks.length;
          }
        };
        selectAll?.addEventListener('change', () => {
          checks.forEach((item) => { item.checked = selectAll.checked; });
          sync();
        });
        checks.forEach((item) => item.addEventListener('change', sync));
        sync();
      });
    })();"""


def _session_token() -> str:
    settings = get_settings()
    return create_session_token(
        SessionIdentity(role=AdminRole.OWNER, username=settings.admin_username)
    )


def require_admin(request: Request) -> str:
    identity = read_session_token(request.cookies.get("admin_session", ""))
    if identity is None or identity.role != AdminRole.OWNER:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            detail="Cần đăng nhập",
            headers={"Location": "/admin/login"},
        )
    return get_settings().admin_username


@router.get("/login", response_class=HTMLResponse)
async def login_page(error: bool = False) -> HTMLResponse:
    return HTMLResponse(render_login_page(error))


@router.post("/login")
async def login(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
) -> RedirectResponse:
    ip = client_ip(request)
    identity = None
    if not await login_blocked(session, username, ip):
        identity = await authenticate(session, username, password)
        if identity is None:
            await record_login_failure(session, username, ip)
    if identity is None:
        return RedirectResponse("/admin/login?error=true", status_code=status.HTTP_303_SEE_OTHER)
    destination = {AdminRole.PARTNER: "/partner", AdminRole.STAFF: "/staff"}.get(
        identity.role, "/admin-moi"
    )
    response = RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        "admin_session",
        create_session_token(identity),
        httponly=True,
        secure=get_settings().is_production,
        samesite="strict",
        max_age=SESSION_SECONDS,
    )
    return response


@router.post("/logout")
async def logout() -> RedirectResponse:
    response = RedirectResponse("/admin/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie("admin_session")
    return response


@router.get("/staff", response_class=HTMLResponse)
async def staff_accounts(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: Annotated[str, Query(max_length=160)] = "",
    error: Annotated[str, Query(max_length=160)] = "",
) -> HTMLResponse:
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
    assigned_rows = (
        await session.execute(
            select(StaffBotAccess.account_id, StaffBotAccess.bot_instance_id).where(
                StaffBotAccess.account_id.in_([item.id for item in accounts])
            )
        )
    ).all()
    assignments: dict[uuid.UUID, set[uuid.UUID]] = {}
    for account_id, bot_id in assigned_rows:
        assignments.setdefault(account_id, set()).add(bot_id)

    def bot_choices(selected: set[uuid.UUID]) -> str:
        return (
            "".join(
                f"<label class='switch-row'><input type='checkbox' name='bot_ids' value='{bot.id}'"
                f" {'checked' if bot.id in selected else ''}>"
                f"<span><strong>{html.escape(bot.display_name)}</strong>"
                f"<small>@{html.escape(bot.telegram_username or 'chưa có username')}</small></span></label>"
                for bot in bots
            )
            or "<p class='subtle'>Chưa có bot để giao.</p>"
        )

    cards = (
        "".join(
            f"<section class='surface section-gap'><header class='surface-head'>"
            f"<div><h2>{html.escape(account.username)}</h2></div>"
            f"<span class='badge {'badge-success' if account.is_active else 'badge-neutral'}'>"
            f"{'Đang hoạt động' if account.is_active else 'Đã khóa'}</span></header>"
            f"<div class='surface-body staff-card'>"
            f"<form method='post' action='/admin/staff/{account.id}/bots'>{bot_choices(assignments.get(account.id, set()))}"
            f"<button class='btn' type='submit'>Lưu bot được giao</button></form>"
            f"<form method='post' action='/admin/staff/{account.id}/toggle' class='inline-form'>"
            f"<input type='hidden' name='enabled' value='{'false' if account.is_active else 'true'}'>"
            f"<button class='btn' type='submit'>{'Khóa tài khoản' if account.is_active else 'Mở lại'}</button></form>"
            f"<form method='post' action='/admin/staff/{account.id}/password' class='form-grid'>"
            f"<div class='field'><label for='staff-password-{account.id}'>Mật khẩu mới</label>"
            f"<input id='staff-password-{account.id}' type='password' name='password' minlength='10' required></div>"
            f"<button class='btn' type='submit'>Đặt lại mật khẩu</button></form>"
            f"</div></section>"
            for account in accounts
        )
        or "<section class='surface'><p class='empty'>Chưa có nhân viên.</p></section>"
    )
    body = f"""<section class='page-head'><div><h1>Nhân viên</h1>
      <p>Mỗi người có tài khoản riêng và chỉ thấy đơn thuộc bot được giao.</p></div></section>
      {f'<div class="notice">{html.escape(notice)}</div>' if notice else ""}
      {f'<div class="notice notice-error">{html.escape(error)}</div>' if error else ""}
      <section class='surface'><div class='surface-body'><h2>Thêm nhân viên xử lý đơn</h2>
      <form class='form-grid' method='post' action='/admin/staff'>
      <div class='field'><label for='staff-username'>Tên đăng nhập</label><input id='staff-username' name='username' minlength='4' maxlength='64' required></div>
      <div class='field'><label for='staff-new-password'>Mật khẩu ban đầu</label><input id='staff-new-password' name='password' type='password' minlength='10' required></div>
      <div class='field field-full'><label>Bot được giao</label>{bot_choices(set())}</div>
      <button class='btn btn-primary' type='submit'>Tạo nhân viên</button></form></div></section>
      <div class='section-gap'>{cards}</div>"""
    return HTMLResponse(render_admin_page("Nhân viên", body, "staff"))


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


@router.post("/staff")
async def create_staff_account(
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/staff/{account_id}/bots")
async def update_staff_bots(
    account_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/staff/{account_id}/toggle")
async def toggle_staff_account(
    account_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/staff/{account_id}/password")
async def reset_staff_password(
    account_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("")
async def admin_home(request: Request) -> RedirectResponse:
    """Từ 12/12 /admin là web mới; trang chủ cũ ở /admin-cu, các trang /admin/... giữ nguyên."""
    identity = read_session_token(request.cookies.get("admin_session", ""))
    role = identity.role if identity else None
    destination = {AdminRole.PARTNER: "/partner", AdminRole.STAFF: "/staff"}.get(role, "/admin-moi")
    return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)


@router.get("-cu", response_class=HTMLResponse)  # = /admin-cu (router có prefix /admin)
async def dashboard(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    days: Annotated[int, Query()] = 30,
    scope: Annotated[str, Query(max_length=50)] = "",
) -> HTMLResponse:
    days = days if days in {7, 30, 90} else 30
    store = await get_or_create_default_store(session)
    filter_bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.display_name, BotInstance.id)
        )
    )
    filter_partners = list(
        await session.scalars(
            select(Partner)
            .where(Partner.store_id == store.id)
            .order_by(Partner.display_name, Partner.id)
        )
    )
    order_scope = ()
    scope_label = "Toàn cửa hàng"
    if scope:
        try:
            kind, raw_id = scope.split(":", 1)
            selected_id = uuid.UUID(raw_id)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, "Bộ lọc không hợp lệ") from exc
        if kind == "bot":
            selected = next((bot for bot in filter_bots if bot.id == selected_id), None)
            if selected is None:
                raise HTTPException(400, "Bot lọc không hợp lệ")
            order_scope = (Order.bot_instance_id == selected.id,)
            scope_label = f"Bot {selected.display_name}"
        elif kind == "partner":
            selected = next(
                (partner for partner in filter_partners if partner.id == selected_id), None
            )
            if selected is None:
                raise HTTPException(400, "CTV lọc không hợp lệ")
            order_scope = (Order.partner_id == selected.id,)
            scope_label = f"CTV {selected.display_name}"
        else:
            raise HTTPException(400, "Bộ lọc không hợp lệ")
    scope_options = (
        '<option value="">Toàn cửa hàng</option>'
        + '<optgroup label="Theo bot">'
        + "".join(
            f'<option value="bot:{bot.id}"{" selected" if scope == f"bot:{bot.id}" else ""}>'
            f"{html.escape(bot.display_name)}</option>"
            for bot in filter_bots
        )
        + '</optgroup><optgroup label="Theo CTV">'
        + "".join(
            f'<option value="partner:{partner.id}"{" selected" if scope == f"partner:{partner.id}" else ""}>'
            f"{html.escape(partner.display_name)}</option>"
            for partner in filter_partners
        )
        + "</optgroup>"
    )
    scope_query = f"&scope={quote(scope)}" if scope else ""
    now_vn = datetime.now(VIETNAM_TIMEZONE)
    period_start = (now_vn - timedelta(days=days)).astimezone(UTC)
    previous_start = period_start - timedelta(days=days)
    paid_statuses = (OrderStatus.PAID, OrderStatus.FULFILLED)

    payment_configuration = await get_payment_configuration(session)
    payments_enabled = bool(payment_configuration and payment_configuration.is_enabled)
    products = await session.scalar(select(func.count(Product.id))) or 0
    orders = await session.scalar(select(func.count(Order.id))) or 0
    customers = await session.scalar(select(func.count(User.id))) or 0
    paid_waiting_delivery = int(
        await session.scalar(select(func.count(Order.id)).where(Order.status == OrderStatus.PAID))
        or 0
    )
    warranty_attention_statuses = (
        WarrantyStatus.OPEN,
        WarrantyStatus.NEED_INFO,
        WarrantyStatus.WAITING_STOCK,
        WarrantyStatus.REPLACEMENT_REVIEW,
    )
    warranty_attention = int(
        await session.scalar(
            select(func.count(WarrantyClaim.id)).where(
                WarrantyClaim.status.in_(warranty_attention_statuses)
            )
        )
        or 0
    )
    refund_waiting = int(
        await session.scalar(
            select(func.count(WarrantyClaim.id)).where(
                WarrantyClaim.status == WarrantyStatus.REFUND_PENDING
            )
        )
        or 0
    )
    supplier_reviews = list(
        (
            await session.execute(
                select(SupplierConnection.provider_code, func.count(SupplierOrder.id))
                .join(SupplierOrder, SupplierOrder.supplier_id == SupplierConnection.id)
                .where(SupplierOrder.status == SupplierOrderStatus.REVIEW)
                .group_by(SupplierConnection.provider_code)
            )
        ).all()
    )
    supplier_review_count = sum(count for _, count in supplier_reviews)
    supplier_review_links = (
        " · ".join(
            f'<a href="/admin/suppliers?provider={html.escape(code.lower())}&jobs=review">'
            f"{html.escape(code.title())}: {count}</a>"
            for code, count in supplier_reviews
        )
        or "Chưa có đơn cần đối soát"
    )
    revenue = (
        await session.scalar(
            select(func.coalesce(func.sum(Order.total_vnd), 0)).where(
                Order.status.in_(paid_statuses),
                Order.paid_at >= period_start,
                *order_scope,
            )
        )
        or 0
    )
    refunds_in_period = int(
        await session.scalar(
            select(func.coalesce(func.sum(WarrantyRefund.amount_vnd), 0))
            .where(
                WarrantyRefund.transferred_at >= period_start,
                *order_scope,
            )
            .join(Order, Order.id == WarrantyRefund.order_id)
        )
        or 0
    )
    revenue -= refunds_in_period
    all_time_revenue = int(
        await session.scalar(
            select(func.coalesce(func.sum(Order.total_vnd), 0)).where(
                Order.status.in_(paid_statuses),
                *order_scope,
            )
        )
        or 0
    )
    all_time_revenue -= int(
        await session.scalar(
            select(func.coalesce(func.sum(WarrantyRefund.amount_vnd), 0))
            .where(
                WarrantyRefund.transferred_at.is_not(None),
                *order_scope,
            )
            .join(Order, Order.id == WarrantyRefund.order_id)
        )
        or 0
    )
    total_deposited = int(
        await session.scalar(
            select(func.coalesce(func.sum(PaymentAttempt.expected_vnd), 0)).where(
                PaymentAttempt.kind == PaymentKind.WALLET_TOPUP,
                PaymentAttempt.status == PaymentStatus.PAID,
            )
        )
        or 0
    )
    system_wallet_balance = int(
        await session.scalar(select(func.coalesce(func.sum(Wallet.balance_vnd), 0))) or 0
    )
    previous_revenue = (
        await session.scalar(
            select(func.coalesce(func.sum(Order.total_vnd), 0)).where(
                Order.status.in_(paid_statuses),
                Order.paid_at >= previous_start,
                Order.paid_at < period_start,
                *order_scope,
            )
        )
        or 0
    )
    previous_revenue -= int(
        await session.scalar(
            select(func.coalesce(func.sum(WarrantyRefund.amount_vnd), 0))
            .where(
                WarrantyRefund.transferred_at >= previous_start,
                WarrantyRefund.transferred_at < period_start,
                *order_scope,
            )
            .join(Order, Order.id == WarrantyRefund.order_id)
        )
        or 0
    )
    cost_total = int(
        await session.scalar(
            select(
                func.coalesce(func.sum(OrderItem.cost_price_vnd_snapshot * OrderItem.quantity), 0)
            )
            .join(Order, Order.id == OrderItem.order_id)
            .where(Order.status.in_(paid_statuses), Order.paid_at >= period_start, *order_scope)
        )
        or 0
    )
    partner_share_total = int(
        await session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        (OrderItem.unit_price_vnd - OrderItem.cost_price_vnd_snapshot)
                        * OrderItem.quantity
                        * OrderItem.profit_share_basis_points_snapshot
                        / 10_000
                    ),
                    0,
                )
            )
            .join(Order, Order.id == OrderItem.order_id)
            .where(Order.status.in_(paid_statuses), Order.paid_at >= period_start, *order_scope)
        )
        or 0
    )
    gross_profit = int(revenue) - cost_total
    if previous_revenue:
        revenue_change = round((revenue - previous_revenue) * 100 / previous_revenue, 1)
        change_text = f"{revenue_change:+g}% so với kỳ trước"
        change_class = "positive" if revenue_change >= 0 else "negative"
    else:
        change_text = "Chưa có dữ liệu kỳ trước"
        change_class = "neutral"

    inventory = (
        await session.scalar(
            select(func.count(InventoryItem.id)).where(
                InventoryItem.status == InventoryStatus.AVAILABLE
            )
        )
        or 0
    )
    active_auto_products = list(
        await session.scalars(
            select(Product).where(
                Product.status == ProductStatus.ACTIVE,
                Product.product_type == ProductType.AUTO_STOCK,
            )
        )
    )
    auto_out_of_stock = 0
    for product in active_auto_products:
        if not (await product_shop_state(session, product)).available:
            auto_out_of_stock += 1
    manual_paused = (
        await session.scalar(
            select(func.count(Product.id)).where(
                Product.status == ProductStatus.ACTIVE,
                Product.product_type == ProductType.MANUAL_SERVICE,
                Product.is_available.is_(False),
            )
        )
        or 0
    )
    unavailable_products = auto_out_of_stock + manual_paused
    reconciliation_count = (
        await session.scalar(
            select(func.count(PaymentEvent.id)).where(
                PaymentEvent.match_status.in_(
                    (PaymentMatchStatus.UNMATCHED, PaymentMatchStatus.AMOUNT_MISMATCH)
                )
            )
        )
        or 0
    )
    bot_instances = list(
        await session.scalars(
            select(BotInstance).where(
                BotInstance.is_enabled.is_(True),
                BotInstance.approval_status == BotApprovalStatus.APPROVED,
            )
        )
    )
    heartbeat_cutoff = datetime.now(UTC) - timedelta(seconds=75)
    running_bots = sum(
        bot.last_runtime_heartbeat_at is not None
        and (
            bot.last_runtime_heartbeat_at
            if bot.last_runtime_heartbeat_at.tzinfo
            else bot.last_runtime_heartbeat_at.replace(tzinfo=UTC)
        )
        >= heartbeat_cutoff
        for bot in bot_instances
    )
    bot_has_token = bool(await get_effective_bot_token(session))
    if running_bots:
        bot_label, bot_note, bot_badge = (
            f"{running_bots} bot đang chạy",
            "Có nhịp hoạt động trong 75 giây gần đây",
            "badge-success",
        )
    elif bot_has_token:
        bot_label, bot_note, bot_badge = (
            "Chưa thấy bot chạy",
            "Không có nhịp hoạt động gần đây",
            "badge-warning",
        )
    else:
        bot_label, bot_note, bot_badge = ("Chưa cấu hình", "Chưa có token bot", "badge-neutral")
    now_utc = datetime.now(UTC)
    supplier_connections = list(
        await session.scalars(
            select(SupplierConnection).order_by(
                SupplierConnection.is_enabled.desc(), SupplierConnection.display_name
            )
        )
    )
    balance_rows = []
    balance_attention = 0
    for connection in supplier_connections:
        balance_state = supplier_balance_state(connection, now_utc)
        balance_attention += balance_state.key in ("low", "stale", "no_key")
        if balance_state.key == "off":
            balance_note = "Nguồn đang tắt"
        elif balance_state.key == "no_key":
            balance_note = "Chưa nhập API key"
        elif connection.balance_checked_at is None:
            balance_note = "Chưa từng cập nhật"
        else:
            balance_note = f"Cập nhật {time_ago_vi(connection.balance_checked_at, now_utc)}"
        balance_class = (
            " is-low"
            if balance_state.key == "low"
            else " is-muted"
            if balance_state.key in ("stale", "no_key", "off")
            else ""
        )
        balance_rows.append(
            f'<div class="system-row balance-row{" is-off" if balance_state.key == "off" else ""}">'
            f'<div><div class="system-name">{html.escape(connection.display_name)}</div>'
            f'<div class="system-note">{balance_note}</div></div>'
            f'<div class="balance-side"><span class="balance-amount{balance_class}">'
            f"{format_vnd(connection.balance_vnd) if connection.balance_vnd is not None else '—'}</span>"
            f'<a class="badge badge-{balance_state.tone}" '
            f'href="/admin/suppliers?provider={html.escape(connection.provider_code.lower())}">'
            f"{balance_state.label}</a></div></div>"
        )
    balance_card = f"""<section class="surface" aria-label="Số dư nguồn API">
      <header class="surface-head"><div><h2>Số dư nguồn API</h2>
        <p>Số đã lưu · dưới ngưỡng của từng nguồn (mặc định {format_vnd(LOW_BALANCE_VND)}) là sắp hết</p></div>
        {f'<span class="badge badge-warning">{balance_attention} cần chú ý</span>' if balance_attention else ""}
        </header>
      <div class="surface-body system-list">{"".join(balance_rows) or "<div class='system-note'>Chưa có nguồn API nào.</div>"}</div>
      <div class="quick-foot"><a class="table-action" href="/admin/suppliers">Mở Nguồn hàng API</a></div>
    </section>"""
    manual_waiting = await count_manual_waiting(session, now_utc)
    unread_notifications = await count_unread_notifications(session)
    severity_badges = {
        "ERROR": ("Cần xử lý", "danger"),
        "WARNING": ("Cảnh báo", "warning"),
        "SUCCESS": ("Thành công", "success"),
        "INFO": ("Thông tin", "neutral"),
    }
    quick_rows = []
    for item in await latest_unread_notifications(session):
        item_href = (
            f"/admin/orders/{item.entity_id}"
            if item.entity_type == "order" and item.entity_id
            else "/admin/notifications?unread_only=true"
        )
        severity_label, severity_tone = severity_badges.get(item.severity, (item.severity, "neutral"))
        quick_rows.append(
            f'<div class="quick-item"><div><a href="{item_href}"><strong>{html.escape(item.title)}</strong></a>'
            f"<small>{format_datetime(item.created_at)}</small></div>"
            f'<span class="badge badge-{severity_tone}">{html.escape(severity_label)}</span></div>'
        )
    quick_items = "".join(quick_rows) or '<div class="quick-empty">Không có thông báo chưa đọc.</div>'
    quick_card = f"""<section class="surface" aria-label="Thông báo nhanh">
      <header class="surface-head"><div><h2>Thông báo nhanh</h2>
        <p>Việc cần xem ngay · toàn cửa hàng</p></div></header>
      <div class="quick-tiles">
        <a class="{"hot" if manual_waiting else ""}" href="/admin/manual-orders"><strong>{manual_waiting}</strong><span>Đơn giao tay đang chờ</span></a>
        <a class="{"hot" if unread_notifications else ""}" href="/admin/notifications?unread_only=true"><strong>{unread_notifications}</strong><span>Thông báo chưa đọc</span></a>
      </div>
      <div class="quick-list">{quick_items}</div>
      <div class="quick-foot"><a class="table-action" href="/admin/manual-orders">Mở Đơn giao tay</a>
        <a class="table-action" href="/admin/notifications">Mở Thông báo nội bộ</a></div>
    </section>"""
    callback_note = (
        f"Callback hợp lệ gần nhất: {format_datetime(payment_configuration.last_successful_callback_at)}"
        if payment_configuration and payment_configuration.last_successful_callback_at
        else "Chưa ghi nhận callback hợp lệ kể từ bản cập nhật này"
    )
    assigned_payment_bots = int(
        await session.scalar(
            select(func.count(func.distinct(BotPaymentAccount.bot_instance_id)))
            .join(PaymentAccount, PaymentAccount.id == BotPaymentAccount.payment_account_id)
            .join(BotInstance, BotInstance.id == BotPaymentAccount.bot_instance_id)
            .where(
                PaymentAccount.is_enabled.is_(True),
                PaymentAccount.provider_code == PaymentProviderCode.SIEUTHICODE.value,
                PaymentAccount.currency == PaymentAccountCurrency.VND,
                BotInstance.is_enabled.is_(True),
                BotInstance.approval_status == BotApprovalStatus.APPROVED,
            )
        )
        or 0
    )
    if not payments_enabled:
        payment_label, payment_badge = "Đã tắt", "badge-neutral"
    elif not assigned_payment_bots:
        payment_label, payment_badge = "Chưa gán ngân hàng", "badge-warning"
    else:
        payment_label, payment_badge = f"Đã gán cho {assigned_payment_bots} bot", "badge-success"

    chart_start_vn = (now_vn - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    daily_revenue = {chart_start_vn.date() + timedelta(days=index): 0 for index in range(7)}
    daily_rows = await session.execute(
        select(Order.paid_at, Order.total_vnd).where(
            Order.status.in_(paid_statuses),
            Order.paid_at >= chart_start_vn.astimezone(UTC),
            *order_scope,
        )
    )
    for paid_at, total_vnd in daily_rows:
        if paid_at is None:
            continue
        aware_paid_at = paid_at if paid_at.tzinfo else paid_at.replace(tzinfo=UTC)
        paid_date = aware_paid_at.astimezone(VIETNAM_TIMEZONE).date()
        if paid_date in daily_revenue:
            daily_revenue[paid_date] += total_vnd
    refund_rows = await session.execute(
        select(WarrantyRefund.transferred_at, WarrantyRefund.amount_vnd)
        .where(
            WarrantyRefund.transferred_at >= chart_start_vn.astimezone(UTC),
            *order_scope,
        )
        .join(Order, Order.id == WarrantyRefund.order_id)
    )
    for transferred_at, amount_vnd in refund_rows:
        aware_at = transferred_at if transferred_at.tzinfo else transferred_at.replace(tzinfo=UTC)
        refund_date = aware_at.astimezone(VIETNAM_TIMEZONE).date()
        if refund_date in daily_revenue:
            daily_revenue[refund_date] -= amount_vnd
    max_daily_revenue = max(0, *daily_revenue.values())
    chart_columns = "".join(
        f"""<div class='bar-column' aria-label='{day.strftime("%d/%m")}: {format_vnd(value)}'>
          <span class='bar-value'>{format_vnd(value) if value else "0đ"}</span>
          <div class='bar-track'><span class='bar-fill' style='height:{max(3, round(max(0, value) * 100 / max_daily_revenue)) if max_daily_revenue else 3}%'></span></div>
          <span class='bar-label'>{day.strftime("%d/%m")}</span></div>"""
        for day, value in daily_revenue.items()
    )

    top_products = list(
        (
            await session.execute(
                select(
                    OrderItem.product_name_snapshot,
                    func.sum(OrderItem.unit_price_vnd * OrderItem.quantity).label("revenue"),
                    func.count(func.distinct(OrderItem.order_id)).label("order_count"),
                )
                .join(Order, Order.id == OrderItem.order_id)
                .where(Order.status.in_(paid_statuses), Order.paid_at >= period_start, *order_scope)
                .group_by(OrderItem.product_name_snapshot)
                .order_by(func.sum(OrderItem.unit_price_vnd * OrderItem.quantity).desc())
            )
        ).all()
    )
    refunded_products = dict(
        (
            await session.execute(
                select(OrderItem.product_name_snapshot, func.sum(WarrantyRefund.amount_vnd))
                .select_from(WarrantyRefund)
                .join(Order, Order.id == WarrantyRefund.order_id)
                .join(OrderItem, OrderItem.order_id == Order.id)
                .where(WarrantyRefund.transferred_at >= period_start, *order_scope)
                .group_by(OrderItem.product_name_snapshot)
            )
        ).all()
    )
    sales_by_product = {name: (int(value), count) for name, value, count in top_products}
    top_products = sorted(
        (
            (
                name,
                sales_by_product.get(name, (0, 0))[0] - int(refunded_products.get(name, 0)),
                sales_by_product.get(name, (0, 0))[1],
            )
            for name in sales_by_product.keys() | refunded_products.keys()
        ),
        key=lambda item: item[1],
        reverse=True,
    )[:5]
    top_product_rows = (
        "".join(
            f"""<div class='ranking-row'><div><strong>{html.escape(name)}</strong>
            <small>{order_count} đơn đã thanh toán</small></div><span>{format_vnd(int(value))}</span></div>"""
            for name, value, order_count in top_products
        )
        or "<div class='ranking-empty'>Chưa có sản phẩm phát sinh doanh thu trong kỳ.</div>"
    )

    recent_orders = list(
        await session.scalars(
            select(Order)
            .where(*order_scope)
            .options(selectinload(Order.user), selectinload(Order.items))
            .order_by(Order.created_at.desc())
            .limit(5)
        )
    )
    order_status_labels = {
        OrderStatus.PENDING_PAYMENT: ("Chờ thanh toán", "badge-warning"),
        OrderStatus.PAID: ("Đã thanh toán", "badge-success"),
        OrderStatus.FULFILLED: ("Đã giao", "badge-success"),
        OrderStatus.EXPIRED: ("Hết hạn", "badge-neutral"),
        OrderStatus.CANCELLED: ("Đã hủy", "badge-neutral"),
        OrderStatus.PAID_OUT_OF_STOCK: ("Đã trả tiền · hết hàng", "badge-warning"),
    }
    order_rows = (
        "".join(
            "<tr>"
            f"<td><strong>{html.escape(order.order_code)}</strong>"
            f"<span class='subtle' style='display:block'>{format_datetime(order.created_at)}</span></td>"
            f"<td>{html.escape(order.user.first_name or 'Khách Telegram')}</td>"
            f"<td>{format_vnd(order.total_vnd)}</td>"
            f"<td><span class='badge {order_status_labels[order.status][1]}'>"
            f"{order_status_labels[order.status][0]}</span></td>"
            "</tr>"
            for order in recent_orders
        )
        or "<tr><td colspan='4' class='empty'>Chưa có đơn hàng từ Telegram.</td></tr>"
    )
    body = f"""
    <section class="page-head"><div><h1>Tổng quan cửa hàng</h1>
      <p>Doanh thu thuần = tiền đơn đã thanh toán trừ khoản bảo hành đã chuyển hoàn; không cộng tiền nạp ví.</p></div>
      <div class="period-tabs" aria-label="Khoảng thời gian thống kê">
        <a class="{"active" if days == 7 else ""}" href="/admin-cu?days=7{scope_query}">7 ngày</a>
        <a class="{"active" if days == 30 else ""}" href="/admin-cu?days=30{scope_query}">30 ngày</a>
        <a class="{"active" if days == 90 else ""}" href="/admin-cu?days=90{scope_query}">90 ngày</a>
      </div></section>
    <div class="quick-grid">{quick_card}{balance_card}</div>
    <form class="surface dashboard-scope" method="get" action="/admin-cu">
      <label for="dashboard-scope-select">Xem doanh thu và đơn hàng của</label>
      <select id="dashboard-scope-select" name="scope">{scope_options}</select>
      <input type="hidden" name="days" value="{days}">
      <button class="btn btn-primary" type="submit">Áp dụng</button>
      <span>Số dư ví, trạng thái hệ thống và việc cần xử lý luôn tính toàn cửa hàng.</span>
    </form>
    <section class="metric-strip revenue-metrics" aria-label="Thống kê doanh thu">
      <div class="metric metric-primary"><div class="metric-icon">{icon("wallet")}</div>
        <div class="metric-value">{format_vnd(int(revenue))}</div>
        <div class="metric-label">Doanh thu {days} ngày · thuần · {html.escape(scope_label)}</div>
        <div class="metric-context neutral">Đã trừ hoàn bảo hành: {format_vnd(refunds_in_period)}</div>
        <div class="metric-context {change_class}">{change_text}</div></div>
      <div class="metric"><div class="metric-icon">{icon("card")}</div>
        <div class="metric-value">{format_vnd(cost_total)}</div>
        <div class="metric-label">Giá vốn đã bán</div></div>
      <div class="metric"><div class="metric-icon">{icon("activity")}</div>
        <div class="metric-value">{format_vnd(gross_profit)}</div>
        <div class="metric-label">Lợi nhuận gộp</div>
        <div class="metric-context neutral">Chưa trừ chi phí vận hành</div></div>
      <div class="metric"><div class="metric-icon">{icon("users")}</div>
        <div class="metric-value">{format_vnd(partner_share_total)}</div>
        <div class="metric-label">Phần CTV báo cáo</div></div>
    </section>
    <section class="stat-band" aria-label="Thống kê toàn thời gian">
      <div><strong>{format_vnd(all_time_revenue)}</strong><span>Doanh thu toàn thời gian · {html.escape(scope_label)}</span></div>
      <div><strong>{format_vnd(total_deposited)}</strong><span>Tổng tiền khách đã nạp · toàn cửa hàng</span></div>
      <div><strong>{format_vnd(system_wallet_balance)}</strong><span>Tổng số dư ví trong hệ thống · toàn cửa hàng</span></div>
    </section>
    <section class="surface section-gap" aria-label="Việc cần xử lý">
      <header class="surface-head"><div><h2>Việc cần xử lý</h2>
        <p>Các mục cần người quản trị kiểm tra hoặc thao tác · toàn cửa hàng.</p></div></header>
      <div class="ops-summary">
        <a href="/admin/orders?status=PAID"><strong>{paid_waiting_delivery}</strong><span>Đã trả tiền · chưa giao</span></a>
        <a href="/admin/suppliers/reviews"><strong>{supplier_review_count}</strong><span>Đơn nguồn API cần kiểm tra</span></a>
        <a href="/admin/warranty?status=needs_action"><strong>{warranty_attention}</strong><span>Bảo hành cần phản hồi</span></a>
        <a href="/admin/warranty?status=REFUND_PENDING"><strong>{refund_waiting}</strong><span>Hoàn tiền chờ chuyển khoản</span></a>
      </div>
      {f'<div class="surface-body field-hint">Theo nguồn: {supplier_review_links}</div>' if supplier_review_count else ""}
    </section>
    <div class="revenue-grid section-gap">
      <section class="surface"><header class="surface-head"><div><h2>Doanh thu 7 ngày gần nhất</h2>
        <p>Theo thời điểm đơn được xác nhận thanh toán · {html.escape(scope_label)}</p></div></header>
        <div class="bar-chart">{chart_columns}</div></section>
      <section class="surface"><header class="surface-head"><div><h2>Sản phẩm bán tốt</h2>
        <p>Xếp theo doanh thu trong {days} ngày · {html.escape(scope_label)}</p></div></header>
        <div class="ranking-list">{top_product_rows}</div></section>
    </div>
    <div class="dashboard-grid"><section class="surface"><header class="surface-head">
      <div><h2>Đơn hàng gần đây</h2><p>Hoạt động mới nhất · {html.escape(scope_label)}</p></div>
      <a class="table-action" href="/admin/orders{f"?scope={quote(scope)}" if scope else ""}">Xem tất cả</a></header>
      <div class="table-wrap"><table><thead><tr><th>Mã đơn</th><th>Khách hàng</th>
        <th>Giá trị</th><th>Trạng thái</th></tr></thead><tbody>{order_rows}</tbody></table></div></section>
      <aside class="surface"><header class="surface-head"><div><h2>Trạng thái hệ thống</h2>
        <p>Kiểm tra nhanh các thành phần</p></div></header><div class="surface-body system-list">
        <div class="system-row"><div><div class="system-name">Telegram Bot</div>
          <div class="system-note">{bot_note}</div></div><a href="/admin/bots" class="badge {bot_badge}">{bot_label}</a></div>
        <div class="system-row"><div><div class="system-name">Cơ sở dữ liệu</div>
          <div class="system-note">Kết nối ổn định</div></div><span class="badge badge-success">Hoạt động</span></div>
        <div class="system-row"><div><div class="system-name">Thanh toán VND</div>
          <div class="system-note">{callback_note}</div></div><a href="/admin/settings/payments" class="badge {payment_badge}">{payment_label}</a></div>
        <div class="system-row"><div><div class="system-name">Giao dịch cần đối soát</div>
          <div class="system-note">Tiền vào chưa khớp hoặc lệch số tiền</div></div><a href="/admin/transactions"><strong>{reconciliation_count}</strong></a></div>
        <div class="system-row"><div><div class="system-name">Sản phẩm chưa bán được</div>
          <div class="system-note">Tính theo tồn kho thực tế, gồm nguồn API</div></div><a href="/admin/products"><strong>{unavailable_products}</strong></a></div>
        <div class="system-row"><div><div class="system-name">Quy mô cửa hàng</div>
          <div class="system-note">{products} sản phẩm · {inventory} hàng nội bộ · {orders} tổng đơn · {customers} khách</div></div></div>
      </div></aside></div>
    """
    return HTMLResponse(render_admin_page("Tổng quan", body, "dashboard"))


def _portal_link(href: str, icon_name: str, title: str, note: str, tone: str = "") -> str:
    return (
        f"<a class='portal-link {tone}' href='{href}'>{icon(icon_name, 25)}"
        f"<div><strong>{html.escape(title)}</strong><span>{html.escape(note)}</span></div></a>"
    )


@router.get("/sales", response_class=HTMLResponse)
async def sales_center(_: Annotated[str, Depends(require_admin)]) -> HTMLResponse:
    body = f"""<section class='page-head'><div><h1>Bán hàng</h1>
      <p>Đi từ đơn hàng đến khách hàng và tài khoản CTV trong một khu vực.</p></div></section>
      <section class='portal-grid'>
      {_portal_link("/admin/orders", "receipt", "Đơn hàng", "Theo dõi thanh toán, giao hàng và xử lý dịch vụ.")}
      {_portal_link("/admin/customers", "users", "Khách Telegram", "Số dư, lịch sử mua và trạng thái từng khách.", "portal-green")}
      {_portal_link("/admin/partners", "users", "Đối tác / CTV", "Quản lý tài khoản con, bot và báo cáo lợi nhuận.", "portal-amber")}
      </section>"""
    return HTMLResponse(render_admin_page("Bán hàng", body, "sales"))


@router.get("/notification-center", response_class=HTMLResponse)
async def notification_center(_: Annotated[str, Depends(require_admin)]) -> HTMLResponse:
    body = f"""<section class='page-head'><div><h1>Trung tâm thông báo</h1>
      <p>Phân biệt rõ tin gửi tới khách và cảnh báo chỉ dành cho đội vận hành.</p></div></section>
      <section class='portal-grid'>
      {_portal_link("/admin/customer-notifications", "send", "Gửi tới khách hàng", "Tạo chiến dịch và chọn bot gửi tin.")}
      {_portal_link("/admin/notifications", "bell", "Thông báo nội bộ", "Đơn hàng, thanh toán, kho và cảnh báo hệ thống.", "portal-amber")}
      {_portal_link("/admin/settings/notifications", "gear", "Cài đặt thông báo", "Bật hoặc tắt từng loại thông báo theo bot.", "portal-green")}
      </section>"""
    return HTMLResponse(render_admin_page("Trung tâm thông báo", body, "notification-center"))


@router.get("/finance", response_class=HTMLResponse)
async def finance_center(_: Annotated[str, Depends(require_admin)]) -> HTMLResponse:
    body = f"""<section class='page-head'><div><h1>Tài chính</h1>
      <p>Đối soát dòng tiền ngân hàng, số dư khách và cấu hình nhận thanh toán.</p></div></section>
      <section class='portal-grid'>
      {_portal_link("/admin/transactions", "transfer", "Giao dịch ngân hàng", "Webhook, mã chuyển khoản và trạng thái khớp tiền.")}
      {_portal_link("/admin/wallet-ledger", "wallet", "Biến động số dư", "Mọi lần nạp, mua, hoàn và điều chỉnh ví.", "portal-green")}
      {_portal_link("/admin/settings/payments", "bank", "Cấu hình thanh toán", "Tài khoản nhận tiền và nhà cung cấp cho từng bot.", "portal-amber")}
      </section>"""
    return HTMLResponse(render_admin_page("Tài chính", body, "finance"))


@router.get("/system", response_class=HTMLResponse)
async def system_center(_: Annotated[str, Depends(require_admin)]) -> HTMLResponse:
    body = f"""<section class='page-head'><div><h1>Hệ thống</h1>
      <p>Các công cụ kỹ thuật ít dùng được gom riêng để thanh điều hướng luôn gọn.</p></div></section>
      <section class='portal-grid'>
      {_portal_link("/admin/bots", "bot", "Bot của tôi", "Tạo bot, token và trạng thái hoạt động.")}
      {_portal_link("/admin/maintenance", "trash", "Dọn dữ liệu", "Xóa dữ liệu vận hành cũ theo chính sách an toàn.", "portal-amber")}
      {_portal_link("/docs", "code", "Tài liệu API", "Điểm kết nối dành cho tích hợp nội bộ.", "portal-green")}
      </section>"""
    return HTMLResponse(render_admin_page("Hệ thống", body, "system"))


@router.get("/orders", response_class=HTMLResponse)
async def orders_history(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=100)] = "",
    order_status: Annotated[str, Query(alias="status", max_length=30)] = "",
    scope: Annotated[str, Query(max_length=50)] = "",
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    page_size = 25
    filters = []
    store = await get_or_create_default_store(session)
    filter_bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.display_name, BotInstance.id)
        )
    )
    filter_partners = list(
        await session.scalars(
            select(Partner)
            .where(Partner.store_id == store.id)
            .order_by(Partner.display_name, Partner.id)
        )
    )
    if scope:
        try:
            kind, raw_id = scope.split(":", 1)
            selected_id = uuid.UUID(raw_id)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, "Bộ lọc không hợp lệ") from exc
        if kind == "bot" and any(bot.id == selected_id for bot in filter_bots):
            filters.append(Order.bot_instance_id == selected_id)
        elif kind == "partner" and any(partner.id == selected_id for partner in filter_partners):
            filters.append(Order.partner_id == selected_id)
        else:
            raise HTTPException(400, "Bộ lọc không hợp lệ")
    scope_options = (
        '<option value="">Toàn cửa hàng</option><optgroup label="Theo bot">'
        + "".join(
            f'<option value="bot:{bot.id}"{" selected" if scope == f"bot:{bot.id}" else ""}>'
            f"{html.escape(bot.display_name)}</option>"
            for bot in filter_bots
        )
        + '</optgroup><optgroup label="Theo CTV">'
        + "".join(
            f'<option value="partner:{partner.id}"{" selected" if scope == f"partner:{partner.id}" else ""}>'
            f"{html.escape(partner.display_name)}</option>"
            for partner in filter_partners
        )
        + "</optgroup>"
    )
    if q.strip():
        keyword = f"%{q.strip()}%"
        filters.append(
            or_(
                Order.order_code.ilike(keyword),
                User.telegram_username.ilike(keyword),
                User.first_name.ilike(keyword),
            )
        )
    valid_statuses = {status_item.value for status_item in OrderStatus}
    if order_status in valid_statuses:
        filters.append(Order.status == OrderStatus(order_status))

    count_query = select(func.count(Order.id)).join(User)
    data_query = (
        select(Order)
        .join(User)
        .options(selectinload(Order.user), selectinload(Order.items))
        .order_by(Order.created_at.desc())
    )
    if filters:
        count_query = count_query.where(*filters)
        data_query = data_query.where(*filters)
    total = int(await session.scalar(count_query) or 0)
    orders = list(
        await session.scalars(data_query.offset((page_number - 1) * page_size).limit(page_size))
    )
    service_jobs = (
        {
            job.order_id: job
            for job in await session.scalars(
                select(ServiceWorkOrder).where(
                    ServiceWorkOrder.order_id.in_([order.id for order in orders])
                )
            )
        }
        if orders
        else {}
    )
    deliveries = (
        {
            delivery.order_id: delivery
            for delivery in await session.scalars(
                select(Delivery).where(Delivery.order_id.in_([order.id for order in orders]))
            )
        }
        if orders
        else {}
    )

    order_status_labels = {
        OrderStatus.PENDING_PAYMENT: ("Chờ thanh toán", "badge-warning"),
        OrderStatus.PAID: ("Đã thanh toán", "badge-success"),
        OrderStatus.FULFILLED: ("Đã giao", "badge-success"),
        OrderStatus.EXPIRED: ("Hết hạn", "badge-neutral"),
        OrderStatus.CANCELLED: ("Đã hủy", "badge-neutral"),
        OrderStatus.PAID_OUT_OF_STOCK: ("Đã trả tiền · hết hàng", "badge-warning"),
    }

    def fulfillment_label(order: Order) -> tuple[str, str]:
        job = service_jobs.get(order.id)
        delivery = deliveries.get(order.id)
        if (job and job.status == ServiceWorkStatus.REVIEW) or (
            delivery and delivery.status == DeliveryStatus.REVIEW
        ):
            return "Cần kiểm tra giao hàng", "badge-warning"
        if job and job.status == ServiceWorkStatus.READY:
            return "Chờ lấy hoặc xử lý sản phẩm", "badge-warning"
        if job and job.status == ServiceWorkStatus.FETCHING:
            return "Đang lấy tài khoản từ API", "badge-warning"
        if job and job.status == ServiceWorkStatus.FAILED:
            return "Cần xử lý giao hàng", "badge-warning"
        if (job and job.status == ServiceWorkStatus.SENDING) or (
            delivery and delivery.status == DeliveryStatus.SENDING
        ):
            return "Đang gửi cho khách", "badge-warning"
        return order_status_labels[order.status]

    rows = "".join(
        "<tr>"
        f"<td><a class='table-action' href='/admin/orders/{order.id}'><strong>{html.escape(order.order_code)}</strong></a>"
        f"<span class='subtle' style='display:block'>{format_datetime(order.created_at)}</span></td>"
        f"<td><div>{html.escape(order.user.first_name or 'Khách Telegram')}</div>"
        f"<span class='subtle'>@{html.escape(order.user.telegram_username or 'không_username')}</span></td>"
        f"<td>{html.escape(order.items[0].product_name_snapshot if order.items else '—')}</td>"
        f"<td><strong>{format_vnd(order.total_vnd)}</strong></td>"
        f"<td><span class='badge {fulfillment_label(order)[1]}'>"
        f"{fulfillment_label(order)[0]}</span></td>"
        "</tr>"
        for order in orders
    ) or (
        "<tr><td colspan='5' class='empty'>Không tìm thấy đơn hàng phù hợp. "
        "Hãy thử bỏ bộ lọc hoặc tạo đơn từ Telegram.</td></tr>"
    )
    previous_link = (
        f"<a class='btn' href='/admin/orders?page={page_number - 1}&q={quote(q)}"
        f"&status={quote(order_status)}&scope={quote(scope)}'>Trang trước</a>"
        if page_number > 1
        else ""
    )
    next_link = (
        f"<a class='btn' href='/admin/orders?page={page_number + 1}&q={quote(q)}"
        f"&status={quote(order_status)}&scope={quote(scope)}'>Trang sau</a>"
        if page_number * page_size < total
        else ""
    )
    body = f"""
    <section class="page-head"><div><h1>Lịch sử đơn hàng</h1>
      <p>Theo dõi toàn bộ đơn từ Telegram và trạng thái xử lý theo thời gian.</p></div></section>
    <section class="surface"><header class="surface-head filter-head">
      <form class="filters order-filters" method="get" action="/admin/orders">
        <div class="field"><label for="order-search">Tìm kiếm</label>
          <input id="order-search" name="q" value="{html.escape(q)}"
            placeholder="Mã đơn, tên hoặc username"></div>
        <div class="field"><label for="order-scope">Bot / CTV</label>
          <select id="order-scope" name="scope">{scope_options}</select></div>
        <div class="field"><label for="order-status">Trạng thái</label>
          <select id="order-status" name="status">
            <option value="">Tất cả trạng thái</option>
            <option value="PENDING_PAYMENT"{" selected" if order_status == "PENDING_PAYMENT" else ""}>
              Chờ thanh toán</option>
            <option value="PAID"{" selected" if order_status == "PAID" else ""}>Đã thanh toán</option>
            <option value="FULFILLED"{" selected" if order_status == "FULFILLED" else ""}>Đã giao</option>
            <option value="EXPIRED"{" selected" if order_status == "EXPIRED" else ""}>Hết hạn</option>
            <option value="CANCELLED"{" selected" if order_status == "CANCELLED" else ""}>
              Đã hủy</option>
            <option value="PAID_OUT_OF_STOCK"{" selected" if order_status == "PAID_OUT_OF_STOCK" else ""}>
              Đã trả tiền · hết hàng</option></select></div>
        <button class="btn btn-primary" type="submit">Lọc đơn hàng</button>
      </form></header><div class="table-wrap"><table><thead><tr><th>Mã đơn</th><th>Khách hàng</th>
        <th>Sản phẩm</th><th>Giá trị</th><th>Trạng thái</th></tr></thead><tbody>{rows}</tbody></table></div>
      <footer class="pagination"><span>Hiển thị {len(orders)} / {total} đơn</span>
        <div class="actions">{previous_link}{next_link}</div></footer></section>
    """
    return HTMLResponse(render_admin_page("Lịch sử đơn hàng", body, "orders"))


@router.get("/manual-orders", response_class=HTMLResponse)
async def manual_orders_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    tab: Annotated[str, Query(max_length=10)] = "waiting",
) -> HTMLResponse:
    done = tab == "done"
    now = datetime.now(UTC)
    waiting_count = await count_manual_waiting(session, now)
    entries = await list_manual_orders(session, done=done, now=now)
    rows = []
    for entry in entries:
        order, job = entry.order, entry.job
        label, tone = manual_order_state(order, job)
        item = order.items[0] if order.items else None
        when = order.paid_at or order.created_at
        # Out-of-stock orders are already refunded to the wallet: nothing to do, just look.
        needs_action = order.status == OrderStatus.PAID and not done
        if job and job.customer_info:
            info = html.escape(job.customer_info)
        elif job and job.info_requested_at:
            info = "<span class='subtle'>Khách chưa gửi</span>"
        else:
            info = "<span class='subtle'>—</span>"
        error_note = (
            f"<span class='subtle' style='display:block;margin-top:4px'>{html.escape(job.last_error[:120])}</span>"
            if job and job.last_error and needs_action
            else ""
        )
        rows.append(
            "<tr>"
            f"<td><a class='table-action' href='/admin/orders/{order.id}'><strong>{html.escape(order.order_code)}</strong></a>"
            f"<span class='subtle' style='display:block'>{format_datetime(when)}"
            f"{'' if done else ' · ' + time_ago_vi(when, now)}</span></td>"
            f"<td><div>{html.escape(order.user.first_name or 'Khách Telegram')}</div>"
            f"<span class='subtle'>@{html.escape(order.user.telegram_username or 'không_username')}</span></td>"
            f"<td>{html.escape(item.product_name_snapshot) if item else '—'}"
            f"{f' × {item.quantity}' if item and item.quantity > 1 else ''}"
            f"<span class='subtle' style='display:block'>{format_vnd(order.total_vnd)}</span></td>"
            f"<td class='info-cell'>{info}</td>"
            f"<td><span class='badge badge-{tone}'>{label}</span>{error_note}</td>"
            f"<td><a class='btn{' btn-primary' if needs_action else ''}' href='/admin/orders/{order.id}'>"
            f"{'Xử lý' if needs_action else 'Xem'}</a></td>"
            "</tr>"
        )
    empty = (
        "Chưa có đơn giao tay nào được xử lý."
        if done
        else "Không có đơn giao tay nào đang chờ. Bạn đã xử lý hết."
    )
    body = f"""
    <section class="page-head"><div><h1>Đơn giao tay</h1>
      <p>Đơn bạn phải tự tay xử lý: dịch vụ đã thanh toán chưa giao, đơn nguồn không giao được hoặc cần kiểm tra, và đơn đã trả tiền nhưng hết hàng (3 ngày gần nhất).</p></div>
      <div class="period-tabs" aria-label="Lọc đơn giao tay">
        <a class="{"" if done else "active"}" href="/admin/manual-orders">Đang chờ ({waiting_count})</a>
        <a class="{"active" if done else ""}" href="/admin/manual-orders?tab=done">Đã xử lý gần đây</a>
      </div></section>
    <section class="surface"><div class="table-wrap"><table><thead><tr><th>Mã đơn</th><th>Khách hàng</th>
      <th>Sản phẩm</th><th>Thông tin khách gửi</th><th>Trạng thái</th><th></th></tr></thead>
      <tbody>{"".join(rows) or f"<tr><td colspan='6' class='empty'>{empty}</td></tr>"}</tbody></table></div>
      <footer class="pagination"><span>{"Đã xử lý gần đây" if done else "Chờ lâu nhất ở trên"} · hiển thị {len(entries)} đơn{f" (tối đa {LIST_LIMIT})" if len(entries) >= LIST_LIMIT else ""}</span></footer></section>
    """
    return HTMLResponse(render_admin_page("Đơn giao tay", body, "manual-orders"))


@router.get("/orders/{order_id}", response_class=HTMLResponse)
async def order_detail(
    order_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.user), selectinload(Order.items))
        .where(Order.id == order_id)
    )
    if order is None:
        raise HTTPException(404, "Không tìm thấy đơn hàng")
    job = await session.scalar(
        select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id)
    )
    delivery = await session.scalar(
        select(Delivery)
        .options(selectinload(Delivery.inventory_item))
        .where(Delivery.order_id == order.id)
    )
    coverages = list(
        await session.scalars(select(WarrantyCoverage).where(WarrantyCoverage.order_id == order.id))
    )
    coverage_by_stock = {entry.original_inventory_item_id: entry for entry in coverages}
    item_name = html.escape(order.items[0].product_name_snapshot if order.items else "—")
    product_rows = (
        "".join(
            f"<tr><td><strong>{html.escape(item.product_name_snapshot)}</strong>"
            f"<span class='subtle' style='display:block'>"
            f"{item.warranty_days_snapshot} ngày bảo hành</span></td>"
            f"<td>{item.quantity}</td><td>{format_vnd(item.unit_price_vnd)}</td>"
            f"<td>{format_vnd(item.unit_price_vnd * item.quantity)}</td></tr>"
            for item in order.items
        )
        or "<tr><td colspan='4'>Không tìm thấy sản phẩm trong đơn.</td></tr>"
    )
    product_panel = f"""<section class='surface section-gap'><header class='surface-head'>
      <h2>Sản phẩm trong đơn</h2></header><div class='table-wrap'><table>
      <thead><tr><th>Sản phẩm</th><th>Số lượng</th><th>Đơn giá</th><th>Thành tiền</th></tr></thead>
      <tbody>{product_rows}</tbody></table></div></section>"""
    job_labels = {
        ServiceWorkStatus.WAITING_PAYMENT: "Chờ thanh toán",
        ServiceWorkStatus.READY: "Đã thanh toán · chờ xử lý",
        ServiceWorkStatus.FETCHING: "Đang lấy tài khoản từ API",
        ServiceWorkStatus.SUBMITTED: "Đang gửi kết quả",
        ServiceWorkStatus.SENDING: "Đang gửi kết quả",
        ServiceWorkStatus.SENT: "Đã gửi kết quả",
        ServiceWorkStatus.FAILED: "Gửi thất bại",
        ServiceWorkStatus.REVIEW: "Cần kiểm tra đã gửi hay chưa",
        ServiceWorkStatus.CANCELLED: "Đã hết hạn",
    }
    review_actions = f"""<p class='notice notice-error'>Telegram có thể đã nhận tin dù hệ thống chưa xác nhận được.
      Hãy kiểm tra cuộc trò chuyện với khách trước khi chọn một trong hai cách xử lý.</p>
      <form method='post' action='/admin/orders/{order.id}/delivery-review'>
      <input type='hidden' name='resolution' value='delivered'>
      <button class='btn' type='submit'>Khách đã nhận · đánh dấu đã giao</button></form>
      <form method='post' action='/admin/orders/{order.id}/delivery-review'
        onsubmit="return confirm('Bạn đã kiểm tra khách CHƯA nhận tin? Gửi lại có thể tạo tin trùng.')">
      <input type='hidden' name='resolution' value='retry'>
      <button class='btn btn-danger' type='submit'>Khách chưa nhận · gửi lại</button></form>"""
    service_panel = ""
    if job is not None:
        can_submit = job.status in {ServiceWorkStatus.READY, ServiceWorkStatus.FAILED}
        delivered_result = ""
        if job.status == ServiceWorkStatus.SENT and job.result_encrypted:
            try:
                readable_result = decrypt_secret(job.result_encrypted)
            except Exception:
                readable_result = "[Không thể đọc tài khoản; kiểm tra khóa mã hóa]"
            delivered_result = (
                "<div class='field'><strong>Tài khoản đã giao</strong>"
                f"<pre id='service-result-{job.id}' style='white-space:pre-wrap;overflow-wrap:anywhere'>"
                f"{html.escape(readable_result)}</pre>"
                f"<button class='btn' type='button' onclick=\"navigator.clipboard.writeText(document.getElementById('service-result-{job.id}').textContent)\">Sao chép</button>"
                "</div>"
            )
        form = (
            f"""<form class='form-grid' method='post' action='/admin/orders/{order.id}/service-result'>
          <div class='field field-full'><label for='service-result'>Kết quả trả cho khách</label>
          <textarea id='service-result' name='result' rows='10' maxlength='10000'
          placeholder='Tài khoản, đường dẫn hoặc nội dung hoàn thành dịch vụ' required></textarea>
          <span class='field-hint'>Kết quả được mã hóa; bot sẽ gửi kèm hướng dẫn sau mua.</span></div>
          <div class='form-actions'><button class='btn btn-primary' type='submit'>Lưu và gửi qua bot</button></div>
          </form>"""
            if can_submit
            else review_actions
            if job.status == ServiceWorkStatus.REVIEW
            else "<p class='subtle'>Phiếu này không cần thao tác thêm.</p>"
        )
        service_panel = f"""<section class='surface'><header class='surface-head'><div>
          <h2>Phiếu xử lý dịch vụ</h2><p>{job_labels[job.status]}</p></div></header>
          <div class='surface-body'>{otp_html(job)}{customer_info_html(job)}{delivered_result}{form}</div></section>"""
    if delivery is not None:
        delivery_labels = {
            DeliveryStatus.PENDING: "Chờ giao",
            DeliveryStatus.SENDING: "Đang gửi",
            DeliveryStatus.SENT: "Đã giao",
            DeliveryStatus.FAILED: "Gửi thất bại",
            DeliveryStatus.REVIEW: "Cần kiểm tra đã gửi hay chưa",
        }
        delivered_account = ""
        if delivery.status == DeliveryStatus.SENT:
            initial_stocks = await original_sold_items(session, order.id)
            if not initial_stocks and delivery.inventory_item is not None:
                initial_stocks = [delivery.inventory_item]
            account_rows = []
            for index, initial_stock in enumerate(initial_stocks, 1):
                coverage = coverage_by_stock.get(initial_stock.id)
                current_stock = (
                    await session.get(InventoryItem, coverage.current_inventory_item_id)
                    if coverage
                    else initial_stock
                )
                if coverage and coverage.refunded_at:
                    payload = "Đã hoàn tiền"
                else:
                    try:
                        payload = decrypt_secret(current_stock.encrypted_payload)
                    except Exception:
                        payload = "[Không thể đọc tài khoản; kiểm tra khóa mã hóa]"
                account_rows.append(
                    f"<div class='section-gap'><p><strong>Tài khoản {index} · "
                    f"{'Đã hoàn tiền' if coverage and coverage.refunded_at else 'Đã thay thế' if current_stock.id != initial_stock.id else 'Đã giao'}</strong></p>"
                    f"<code style='display:block;white-space:pre-wrap;overflow-wrap:anywhere'>"
                    f"{html.escape(payload)}</code>"
                    f"<p><a class='btn' href='/admin/inventory/sold?q={current_stock.id}'>"
                    "Xem trong Tài khoản đã bán</a></p></div>"
                )
            delivered_account = "".join(account_rows)
        service_panel += f"""<section class='surface'><header class='surface-head'>
          <h2>Giao mã hàng · {delivery_labels[delivery.status]}</h2></header>
          <div class='surface-body'>
          {delivered_account}
          {review_actions if delivery.status == DeliveryStatus.REVIEW else ""}</div>
          </section>"""
    body = f"""<section class='page-head compact-head'><div><a class='back-link' href='/admin/orders'>← Đơn hàng</a>
      <h1>{html.escape(order.order_code)}</h1><p>{item_name}</p></div></section>
      <div class='detail-grid'><section class='surface'><header class='surface-head'><h2>Thông tin đơn</h2></header>
      <dl class='detail-list'><div><dt>Khách Telegram</dt><dd>@{html.escape(order.user.telegram_username or str(order.user.telegram_user_id))}</dd></div>
      <div><dt>Số tiền</dt><dd>{format_vnd(order.total_vnd)}</dd></div><div><dt>Trạng thái</dt><dd>{order_badge(order.status, order_status_label(order.status))}</dd></div>
      <div><dt>Tạo lúc</dt><dd>{format_datetime(order.created_at)}</dd></div></dl></section>{service_panel}</div>
      {product_panel}
      {f'<section class="form-panel section-gap"><h2>Đổi trả & bảo hành</h2><p>Quản lý phiếu bảo hành và tài khoản thay thế cho đơn này.</p><a class="btn" href="/admin/warranty?order_id={order.id}">Mở bảo hành</a></section>' if order.status == OrderStatus.FULFILLED and order.items and order.items[0].warranty_days_snapshot > 0 else ""}"""
    return HTMLResponse(
        render_admin_page("Chi tiết đơn hàng", body, "orders"),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/orders/{order_id}/service-result")
async def submit_service_result(
    order_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/orders/{order_id}/delivery-review")
async def resolve_delivery_review(
    order_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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
            inventory = await session.get(InventoryItem, delivery.inventory_item_id)
            order.status = OrderStatus.FULFILLED
            order.delivered_at = datetime.now(UTC)
            inventory.status = InventoryStatus.SOLD
            inventory.sold_order_id = order.id
            inventory.reserved_order_id = None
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


@router.get("/maintenance", response_class=HTMLResponse)
async def maintenance_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    cleaned: Annotated[int, Query(ge=0)] = 0,
    error: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    order_cutoff = datetime.now(UTC) - timedelta(days=30)
    notification_cutoff = datetime.now(UTC) - timedelta(days=90)
    purgeable_orders = int(
        await session.scalar(
            select(func.count()).select_from(_purgeable_orders_query(order_cutoff).subquery())
        )
        or 0
    )
    test_purgeable_orders = (
        int(
            await session.scalar(
                select(func.count()).select_from(
                    _purgeable_orders_query(datetime.now(UTC)).subquery()
                )
            )
            or 0
        )
        if not get_settings().is_production
        else purgeable_orders
    )
    purgeable_notifications = int(
        await session.scalar(
            select(func.count(AdminNotification.id)).where(
                AdminNotification.is_read.is_(True),
                AdminNotification.created_at < notification_cutoff,
            )
        )
        or 0
    )
    body = f"""<section class='page-head'><div><h1>Dọn dữ liệu</h1>
      <p>Chỉ xóa dữ liệu vận hành cũ, không đụng đến đơn đã thanh toán, giao dịch ngân hàng,
      biến động số dư, khách hàng hoặc kho đã bán.</p></div></section>
      {f"<div class='notice'>Đã dọn {cleaned} bản ghi.</div>" if cleaned else ""}
      {f"<div class='notice notice-error'>{html.escape(error)}</div>" if error else ""}
      <div class='metric-strip'><div class='metric'><div class='metric-value'>{purgeable_orders}</div>
      <div class='metric-label'>Đơn hủy/hết hạn trên 30 ngày</div></div>
      <div class='metric'><div class='metric-value'>{test_purgeable_orders}</div>
      <div class='metric-label'>Đơn test có thể dọn ngay</div></div>
      <div class='metric'><div class='metric-value'>{purgeable_notifications}</div>
      <div class='metric-label'>Thông báo đã đọc trên 90 ngày</div></div>
      <div class='metric'><div class='metric-value'>0</div><div class='metric-label'>Dữ liệu tài chính bị xóa</div></div></div>
      <section class='settings-layout'><section class='settings-form'><form method='post' action='/admin/maintenance/purge'>
      <section class='settings-section'><div class='settings-section-head'><div><h2>Xác nhận dọn dữ liệu</h2>
      <p>Mỗi lần xử lý tối đa 5.000 đơn để không làm nghẽn máy chủ nhỏ.</p></div></div>
      <div class='settings-fields'><div class='field'><label for='maintenance-password'>Mật khẩu admin</label>
      <input id='maintenance-password' type='password' name='password' autocomplete='current-password' required></div>
      <div class='field'><label for='maintenance-confirm'>Nhập chính xác XÓA DỮ LIỆU</label>
      <input id='maintenance-confirm' name='confirmation' maxlength='20' required></div></div></section>
      {"<section class='settings-section'><label><input style='width:auto;min-height:auto;margin-right:8px' type='checkbox' name='include_recent' value='true'>Dọn cả đơn thử nghiệm hủy/hết hạn gần đây trên máy local</label></section>" if not get_settings().is_production else ""}
      <div class='settings-savebar'><span>{icon("shield", 18)} Hành động được ghi audit log</span>
      <button class='btn btn-primary' type='submit' {"disabled" if test_purgeable_orders + purgeable_notifications == 0 else ""}>
      Dọn dữ liệu đủ điều kiện</button></div></form></section>
      <aside class='settings-note'><h2>Dữ liệu luôn được giữ</h2><p>Đơn đã trả tiền, webhook ngân hàng,
      sổ biến động số dư, thông tin giao hàng và tài khoản khách không thể xóa tại đây.</p>
      <p>Trước khi dọn trên máy chủ thật, vẫn nên kiểm tra bản sao lưu PostgreSQL gần nhất trong aaPanel.</p></aside></section>"""
    return HTMLResponse(render_admin_page("Dọn dữ liệu", body, "maintenance"))


@router.post("/maintenance/purge")
async def purge_old_data(
    admin: Annotated[str, Depends(require_admin)],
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


def finance_placeholder(title: str, description: str, active: str) -> HTMLResponse:
    body = f"""
    <section class="page-head"><div><h1>{html.escape(title)}</h1>
      <p>{html.escape(description)}</p></div></section>
    <section class="surface empty-state"><div class="empty-icon">{icon("shield", 24)}</div>
      <h2>Chưa có dữ liệu tài chính</h2>
      <p>Module ví và thanh toán đang được để ở giai đoạn cuối. Màn hình này đã được
        tách riêng để sau này đối soát chính xác, không trộn với trạng thái đơn hàng.</p>
      <span class="badge badge-neutral">Thanh toán đang tắt</span></section>
    """
    return HTMLResponse(render_admin_page(title, body, active))


@router.get("/customers", response_class=HTMLResponse)
async def customers(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=100)] = "",
    customer_status: Annotated[str, Query(alias="status", max_length=20)] = "",
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    page_size = 25
    order_stats = (
        select(
            Order.user_id.label("user_id"),
            func.count(Order.id).label("order_count"),
            func.coalesce(func.sum(Order.total_vnd), 0).label("order_value"),
        )
        .group_by(Order.user_id)
        .subquery()
    )
    filters = []
    if q.strip():
        keyword = f"%{q.strip()}%"
        filters.append(
            or_(
                User.telegram_username.ilike(keyword),
                User.first_name.ilike(keyword),
                User.last_name.ilike(keyword),
            )
        )
        if q.strip().isdigit():
            filters[-1] = or_(filters[-1], User.telegram_user_id == int(q.strip()))
    valid_statuses = {status_item.value for status_item in UserStatus}
    if customer_status in valid_statuses:
        filters.append(User.status == UserStatus(customer_status))

    count_query = select(func.count(User.id))
    data_query = (
        select(
            User,
            func.coalesce(order_stats.c.order_count, 0),
            func.coalesce(order_stats.c.order_value, 0),
        )
        .outerjoin(order_stats, order_stats.c.user_id == User.id)
        .order_by(User.created_at.desc())
    )
    if filters:
        count_query = count_query.where(*filters)
        data_query = data_query.where(*filters)
    total = int(await session.scalar(count_query) or 0)
    records = list(
        (
            await session.execute(data_query.offset((page_number - 1) * page_size).limit(page_size))
        ).all()
    )
    status_labels = {
        UserStatus.ACTIVE: ("Đang hoạt động", "badge-success"),
        UserStatus.BLOCKED: ("Đã khóa", "badge-warning"),
        UserStatus.BOT_BLOCKED: ("Chặn bot", "badge-neutral"),
    }
    rows = (
        "".join(
            "<tr>"
            f"<td><div class='product-cell'><span class='product-mark'>{html.escape((user.first_name or 'T')[:1])}</span>"
            f"<span>{html.escape(' '.join(filter(None, [user.first_name, user.last_name])) or 'Khách Telegram')}"
            f"<span class='subtle' style='display:block'>@{html.escape(user.telegram_username or 'không_username')}</span>"
            "</span></div></td>"
            f"<td><span class='telegram-id'>{user.telegram_user_id}</span></td>"
            f"<td>{order_count}</td><td>{format_vnd(int(order_value))}</td>"
            f"<td><span class='badge {status_labels[user.status][1]}'>{status_labels[user.status][0]}</span></td>"
            f"<td><a class='table-action' href='/admin/customers/{user.id}'>Chi tiết</a></td></tr>"
            for user, order_count, order_value in records
        )
        or "<tr><td colspan='6' class='empty'>Chưa có khách phù hợp với bộ lọc.</td></tr>"
    )
    body = f"""
    <section class="page-head"><div><h1>Khách Telegram</h1>
      <p>Mỗi tài khoản được nhận diện cố định bằng Telegram User ID.</p></div></section>
    <section class="surface"><header class="surface-head filter-head">
      <form class="filters" method="get" action="/admin/customers">
        <div class="field"><label for="customer-search">Tìm kiếm</label>
          <input id="customer-search" name="q" value="{html.escape(q)}"
            placeholder="User ID, tên hoặc username"></div>
        <div class="field"><label for="customer-status">Trạng thái</label>
          <select id="customer-status" name="status"><option value="">Tất cả</option>
            <option value="ACTIVE"{" selected" if customer_status == "ACTIVE" else ""}>Hoạt động</option>
            <option value="BLOCKED"{" selected" if customer_status == "BLOCKED" else ""}>Đã khóa</option>
            <option value="BOT_BLOCKED"{" selected" if customer_status == "BOT_BLOCKED" else ""}>Chặn bot</option>
          </select></div><button class="btn btn-primary" type="submit">Lọc khách</button>
      </form></header><div class="table-wrap"><table><thead><tr><th>Khách hàng</th>
        <th>Telegram User ID</th><th>Đơn</th><th>Giá trị đơn</th><th>Trạng thái</th><th></th>
      </tr></thead><tbody>{rows}</tbody></table></div>
      <footer class="pagination"><span>Hiển thị {len(records)} / {total} khách</span></footer></section>
    """
    return HTMLResponse(render_admin_page("Khách Telegram", body, "customers"))


@router.get("/customers/{user_id}", response_class=HTMLResponse)
async def customer_detail(
    user_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Không tìm thấy khách Telegram")
    orders = list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.user_id == user.id)
            .order_by(Order.created_at.desc())
            .limit(20)
        )
    )
    wallet = await session.scalar(
        select(Wallet).where(
            Wallet.user_id == user.id,
            Wallet.partner_id.is_(None),
        )
    )
    order_rows = (
        "".join(
            f"<tr><td><strong>{html.escape(order.order_code)}</strong></td>"
            f"<td>{html.escape(order.items[0].product_name_snapshot if order.items else '—')}</td>"
            f"<td>{format_vnd(order.total_vnd)}</td><td>{format_datetime(order.created_at)}</td></tr>"
            for order in orders
        )
        or "<tr><td colspan='4' class='empty'>Khách chưa tạo đơn nào.</td></tr>"
    )
    display_name = html.escape(
        " ".join(filter(None, [user.first_name, user.last_name])) or "Khách Telegram"
    )
    body = f"""
    <section class="page-head compact-head"><div><a class="back-link" href="/admin/customers">← Khách Telegram</a>
      <h1>{display_name}</h1><p>@{html.escape(user.telegram_username or "không_username")}</p></div></section>
    <div class="detail-grid"><section class="surface"><header class="surface-head"><h2>Thông tin tài khoản</h2></header>
      <dl class="detail-list"><div><dt>Telegram User ID</dt><dd class="telegram-id">{user.telegram_user_id}</dd></div>
        <div><dt>Chat ID</dt><dd class="telegram-id">{user.telegram_chat_id}</dd></div>
        <div><dt>Ngôn ngữ</dt><dd>{html.escape(user.language_code)}</dd></div>
        <div><dt>Tham gia</dt><dd>{format_datetime(user.created_at)}</dd></div>
        <div><dt>Lần hoạt động cuối</dt><dd>{format_datetime(user.last_seen_at)}</dd></div></dl></section>
      <section class="surface"><header class="surface-head"><h2>Quản lý tài khoản</h2></header>
        <div class="surface-body action-stack"><form method="post" action="/admin/customers/{user.id}/status">
          <div class="field"><label for="user-status">Trạng thái truy cập</label><select id="user-status" name="new_status">
            <option value="ACTIVE"{" selected" if user.status == UserStatus.ACTIVE else ""}>Cho phép hoạt động</option>
            <option value="BLOCKED"{" selected" if user.status == UserStatus.BLOCKED else ""}>Khóa tài khoản</option>
          </select></div><button class="btn" type="submit">Lưu trạng thái</button></form>
          <form method="post" action="/admin/customers/{user.id}/notifications">
          <input type="hidden" name="enabled" value="{"false" if user.notification_enabled else "true"}">
          <div class="field"><label>Thông báo từ cửa hàng</label>
          <span class="badge {"badge-success" if user.notification_enabled else "badge-warning"}">
          {"Đang nhận" if user.notification_enabled else "Đã tắt"}</span></div>
          <button class="btn" type="submit">{"Tắt cho khách này" if user.notification_enabled else "Bật lại cho khách này"}</button></form>
          <form method="post" action="/admin/customers/{user.id}/wallet-adjustment">
            <input type="hidden" name="request_id" value="{uuid.uuid4()}">
            <div class="field"><label for="wallet-amount">Điều chỉnh ví · hiện có {format_vnd(wallet.balance_vnd if wallet else 0)}</label>
              <input id="wallet-amount" type="number" name="amount_vnd" step="1000"
                placeholder="Ví dụ: 100000 hoặc -50000" required></div>
            <div class="field"><label for="wallet-reason">Lý do</label>
              <input id="wallet-reason" name="reason" maxlength="500"
                placeholder="Đối soát giao dịch đến trễ" required></div>
            <button class="btn" type="submit">Ghi biến động</button></form></div></section></div>
    <section class="surface section-gap"><header class="surface-head"><div><h2>20 đơn gần nhất</h2>
      <p>Lịch sử mua của tài khoản Telegram này</p></div></header><div class="table-wrap"><table>
      <thead><tr><th>Mã đơn</th><th>Sản phẩm</th><th>Giá trị</th><th>Thời gian</th></tr></thead>
      <tbody>{order_rows}</tbody></table></div></section>
    """
    # no-store: form ví có mã chống bấm đúp, quay lại trang phải lấy mã mới
    return HTMLResponse(
        render_admin_page("Chi tiết khách", body, "customers"),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/customers/{user_id}/status")
async def update_customer_status(
    user_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/customers/{user_id}/notifications")
async def update_customer_notifications(
    user_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/customers/{user_id}/wallet-adjustment")
async def update_customer_wallet(
    user_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/settings/notifications", response_class=HTMLResponse)
async def notification_settings(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    store, _default_bot = await get_default_context(session)
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )
    configurations = {
        item.bot_instance_id: item
        for item in await session.scalars(
            select(BotConfiguration).where(BotConfiguration.store_id == store.id)
        )
    }

    def checked(configuration: BotConfiguration | None, field: str) -> str:
        return "checked" if configuration is None or getattr(configuration, field, True) else ""

    panels = (
        "".join(
            f"""<section class='settings-form section-gap'><form method='post'
          action='/admin/settings/notifications/{bot.id}'>
          <div class='settings-section'><div class='settings-section-head'><div>
          <h2>{html.escape(bot.display_name)}</h2><p>@{html.escape(bot.telegram_username or "chưa_có_username")}</p>
          </div><span class='connection-state'>{"Bot mặc định" if bot.is_default else "Bot phụ"}</span></div>
          <div class='settings-fields'>
          <label class='switch-row'><input type='checkbox' name='customer_notifications_enabled' value='true'
            {checked(configurations.get(bot.id), "customer_notifications_enabled")}>
            <span><strong>Chiến dịch gửi khách</strong><small>Cho phép gửi tin hàng loạt thủ công từ trang Gửi tới khách hàng.</small></span></label>
          <label class='switch-row'><input type='checkbox' name='notify_order_expired' value='true'
            {checked(configurations.get(bot.id), "notify_order_expired")}>
            <span><strong>Báo đơn hết hạn</strong><small>Tự báo khách khi quá thời gian thanh toán.</small></span></label>
          <label class='switch-row'><input type='checkbox' name='notify_paid_out_of_stock' value='true'
            {checked(configurations.get(bot.id), "notify_paid_out_of_stock")}>
            <span><strong>Báo đã trả tiền nhưng hết hàng</strong><small>Thông báo tiền đã được hoàn về ví để khách không phải chờ.</small></span></label>
          <label class='switch-row' aria-disabled='true'><input type='checkbox' checked disabled>
            <span><strong>Gửi kết quả mua hàng</strong><small>Luôn bật vì đây là bước giao sản phẩm, không phải tin quảng cáo.</small></span></label>
          </div></div>
          <div class='settings-section'><div class='settings-section-head'><div><h2>Admin nhận đơn giao tay qua Telegram</h2>
          <p>Bot gửi đơn giao tay và cảnh báo cần xử lý tới các ID này. Admin trả lời (reply) tin báo đơn để giao cho khách.</p></div></div>
          <div class='settings-fields'><div class='field field-full'><label for='admin-ids-{bot.id}'>ID Telegram của admin</label>
            <input id='admin-ids-{bot.id}' name='admin_telegram_ids' inputmode='numeric' maxlength='500'
              placeholder='Ví dụ: 123456789, 987654321' value='{html.escape((configurations.get(bot.id).admin_telegram_ids if configurations.get(bot.id) else ""), quote=True)}'>
            <span class='field-hint'>Chỉ nhập số, cách nhau bằng dấu phẩy. Mỗi admin phải bấm /start với @{html.escape(bot.telegram_username or "bot")} một lần, nếu không Telegram chặn bot nhắn cho họ. Xem ID bằng cách nhắn @userinfobot.</span></div>
          </div></div>
          <div class='settings-section'><div class='settings-section-head'><div><h2>Thông báo nội bộ</h2>
          <p>Chọn loại sự kiện sẽ xuất hiện trong danh sách quản trị.</p></div></div>
          <div class='settings-fields'>
          <label class='switch-row'><input type='checkbox' name='admin_notify_order' value='true' {checked(configurations.get(bot.id), "admin_notify_order")}><span><strong>Đơn hàng</strong><small>Tạo đơn, hủy và hết hạn.</small></span></label>
          <label class='switch-row'><input type='checkbox' name='admin_notify_payment' value='true' {checked(configurations.get(bot.id), "admin_notify_payment")}><span><strong>Thanh toán</strong><small>Khớp tiền và trường hợp cần đối soát.</small></span></label>
          <label class='switch-row'><input type='checkbox' name='admin_notify_stock' value='true' {checked(configurations.get(bot.id), "admin_notify_stock")}><span><strong>Kho hàng</strong><small>Sắp hết, hết hàng và lỗi giao kho.</small></span></label>
          <label class='switch-row'><input type='checkbox' name='admin_notify_bot' value='true' {checked(configurations.get(bot.id), "admin_notify_bot")}><span><strong>Bot</strong><small>Trạng thái bot và cấu hình kết nối.</small></span></label>
          <label class='switch-row'><input type='checkbox' name='admin_notify_system' value='true' {checked(configurations.get(bot.id), "admin_notify_system")}><span><strong>Hệ thống</strong><small>Cảnh báo vận hành chung.</small></span></label>
          </div></div><div class='settings-savebar'><span>Cài đặt chỉ áp dụng cho bot này.</span>
          <button class='btn btn-primary' type='submit'>Lưu cấu hình</button></div></form></section>"""
            for bot in bots
        )
        or "<section class='surface empty-state'><h2>Chưa có bot</h2><p>Hãy tạo bot trước khi cấu hình thông báo.</p></section>"
    )
    body = f"""<section class='page-head'><div><a class='back-link' href='/admin/notification-center'>← Trung tâm thông báo</a>
      <h1>Cài đặt thông báo</h1><p>Các tin tự động và cảnh báo nội bộ được bật/tắt độc lập theo từng bot.</p></div></section>
      {f'<div class="notice">{html.escape(notice)}</div>' if notice else ""}{panels}"""
    return HTMLResponse(render_admin_page("Cài đặt thông báo", body, "notification-settings"))


@router.post("/settings/notifications/{bot_id}")
async def save_notification_settings(
    bot_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/customer-notifications", response_class=HTMLResponse)
async def customer_notifications(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: Annotated[str, Query(max_length=160)] = "",
    error: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    store, _default_bot = await get_default_context(session)
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )
    configurations = {
        item.bot_instance_id: item
        for item in await session.scalars(
            select(BotConfiguration).where(BotConfiguration.store_id == store.id)
        )
    }
    campaigns = list(
        await session.scalars(
            select(NotificationCampaign)
            .where(NotificationCampaign.store_id == store.id)
            .order_by(NotificationCampaign.created_at.desc())
            .limit(100)
        )
    )
    bot_names = {bot.id: bot.display_name for bot in bots}
    products = list(
        await session.scalars(
            select(Product)
            .where(Product.store_id == store.id, Product.status == ProductStatus.ACTIVE)
            .order_by(Product.name)
        )
    )
    product_names = {
        product.id: f"{product.icon_emoji or '🛒'} {product.name}" for product in products
    }
    bot_options = "".join(
        f"<option value='{bot.id}' data-partner='{bot.partner_id or ''}'>"
        f"{html.escape(bot.display_name)}</option>"
        for bot in bots
    )
    product_options = "<option value=''>Thông báo chung (không có nút mua)</option>" + "".join(
        f"<option value='{product.id}' data-partner='{product.partner_id or ''}'>"
        f"{html.escape(product.icon_emoji or '🛒')} {html.escape(product.name)}</option>"
        for product in products
    )
    config_rows = "".join(
        f"<tr><td><strong>{html.escape(bot.display_name)}</strong></td>"
        f"<td><span class='badge {'badge-success' if configurations.get(bot.id) is None or configurations[bot.id].customer_notifications_enabled else 'badge-warning'}'>"
        f"{'Đang bật' if configurations.get(bot.id) is None or configurations[bot.id].customer_notifications_enabled else 'Đã tắt'}</span></td>"
        f"<td><form method='post' action='/admin/customer-notifications/{bot.id}/toggle'>"
        f"<input type='hidden' name='enabled' value='{'false' if configurations.get(bot.id) is None or configurations[bot.id].customer_notifications_enabled else 'true'}'>"
        f"<button class='table-action text-button' type='submit'>"
        f"{'Tắt gửi khách' if configurations.get(bot.id) is None or configurations[bot.id].customer_notifications_enabled else 'Bật gửi khách'}</button></form></td></tr>"
        for bot in bots
    )
    audience_labels = {
        NotificationAudience.ALL: "Tất cả khách",
        NotificationAudience.BUYERS: "Khách đã mua",
        NotificationAudience.USER: "Một khách",
    }
    campaign_status = {
        NotificationCampaignStatus.QUEUED: ("Đang chờ", "badge-neutral"),
        NotificationCampaignStatus.SENDING: ("Đang gửi", "badge-warning"),
        NotificationCampaignStatus.COMPLETED: ("Hoàn tất", "badge-success"),
        NotificationCampaignStatus.PARTIAL: ("Một phần", "badge-warning"),
        NotificationCampaignStatus.FAILED: ("Thất bại", "badge-warning"),
    }
    campaign_rows = (
        "".join(
            f"<tr><td><strong>{html.escape(bot_names.get(item.bot_instance_id, 'Bot đã xóa'))}</strong>"
            f"<span class='subtle' style='display:block'>{format_datetime(item.created_at)}</span></td>"
            f"<td>{audience_labels.get(item.audience, item.audience.value)}</td>"
            f"<td>{html.escape(item.message[:120])}"
            f"{' · ' + html.escape(product_names.get(item.product_id, 'Sản phẩm đã xóa')) if item.product_id else ''}</td>"
            f"<td>{item.sent_count}/{item.target_count}"
            f"{' · lỗi ' + str(item.failed_count) if item.failed_count else ''}</td>"
            f"<td><span class='badge {campaign_status[item.status][1]}'>"
            f"{campaign_status[item.status][0]}</span></td></tr>"
            for item in campaigns
        )
        or "<tr><td colspan='5' class='empty'>Chưa có thông báo nào gửi tới khách.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Thông báo khách hàng</h1>
      <p>Soạn tin và gửi bằng đúng bot khách đã sử dụng. Khách đã tắt nhận thông báo sẽ được bỏ qua.</p></div></section>
      {f'<div class="notice">{html.escape(notice)}</div>' if notice else ""}
      {f'<div class="notice notice-error">{html.escape(error)}</div>' if error else ""}
      <div class='settings-layout'><section class='form-panel'><h2>Gửi thông báo</h2>
      <form class='form-grid' method='post' action='/admin/customer-notifications/send' enctype='multipart/form-data'>
      <div class='field'><label for='campaign-bot'>Bot gửi</label><select id='campaign-bot' name='bot_id' required>{bot_options}</select></div>
      <div class='field'><label for='campaign-audience'>Người nhận</label><select id='campaign-audience' name='audience'>
      <option value='ALL'>Tất cả khách của bot</option><option value='BUYERS'>Khách đã mua hàng</option>
      <option value='USER'>Một Telegram User ID</option></select></div>
      <div class='field field-full' id='campaign-user-field' hidden><label for='campaign-user-id'>Telegram User ID</label>
      <input id='campaign-user-id' name='telegram_user_id' inputmode='numeric' placeholder='Ví dụ: 123456789'></div>
      <div class='field field-full'><label for='campaign-product'>Sản phẩm cho nút “Mua ngay”</label>
      <select id='campaign-product' name='product_id'>{product_options}</select>
      <span class='field-hint'>Chọn sản phẩm để khách mở đúng trang mua. Thông báo chung không hiện nút.</span></div>
      <div class='field field-full'><label for='campaign-message'>Nội dung</label>
      <textarea id='campaign-message' name='message' minlength='1' maxlength='3500' required
      placeholder='📣 Thông báo lên hàng mới!&#10;&#10;💎 Tên sản phẩm&#10;💰 Giá: ...&#10;📦 Tồn kho: ...'></textarea>
      <span class='field-hint'>Bạn có thể dán emoji vào từng dòng tin. Dòng đầu sẽ là tiêu đề trích dẫn; khách đã tắt thông báo sẽ không nhận tin.</span></div>
      <label for='campaign-media'>Ảnh hoặc video (không bắt buộc)</label>
      <input id='campaign-media' name='media' type='file' accept='image/jpeg,image/png,image/webp,video/mp4,video/quicktime'>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>Xếp hàng gửi</button></div></form></section>
      <aside class='settings-note'><h2>Cấu hình theo bot</h2><div class='table-wrap'><table>
      <thead><tr><th>Bot</th><th>Trạng thái</th><th>Thao tác</th></tr></thead><tbody>{config_rows}</tbody></table></div>
      <p>Tắt tại đây chỉ dừng thông báo chủ động tới khách của bot đó; thông báo nội bộ quản trị vẫn hoạt động.</p></aside></div>
      <section class='surface section-gap'><header class='surface-head'><div><h2>Lịch sử gửi</h2>
      <p>{len(campaigns)} chiến dịch gần nhất</p></div></header><div class='table-wrap'><table>
      <thead><tr><th>Bot</th><th>Đối tượng</th><th>Nội dung</th><th>Kết quả</th><th>Trạng thái</th></tr></thead>
      <tbody>{campaign_rows}</tbody></table></div></section>
      <script>(() => {{ const audience = document.getElementById('campaign-audience');
      const field = document.getElementById('campaign-user-field'); const sync = () => {{
      field.hidden = audience.value !== 'USER'; }}; audience.addEventListener('change', sync); sync();
      const bot = document.getElementById('campaign-bot');
      const product = document.getElementById('campaign-product');
      const syncProducts = () => {{
        const partner = bot.selectedOptions[0]?.dataset.partner || '';
        for (const option of product.options) {{
          option.hidden = !!option.value && option.dataset.partner !== partner;
          option.disabled = option.hidden;
        }}
        if (product.selectedOptions[0]?.disabled) product.value = '';
      }};
      bot.addEventListener('change', syncProducts); syncProducts(); }})();</script>"""
    return HTMLResponse(render_admin_page("Thông báo khách hàng", body, "customer-notifications"))


@router.post("/customer-notifications/send")
async def send_customer_notification(
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/customer-notifications/{bot_id}/toggle")
async def toggle_customer_notifications(
    bot_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/notifications", response_class=HTMLResponse)
async def admin_notifications(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    bot_id: Annotated[str, Query(max_length=36)] = "",
    unread_only: Annotated[bool, Query()] = False,
    group: Annotated[str, Query(max_length=12)] = "orders",
) -> HTMLResponse:
    if group not in NOTIFICATION_GROUPS:
        group = "orders"
    store, _default_bot = await get_default_context(session)
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )
    bot_names = {bot.id: bot.display_name for bot in bots}
    supplier_pages = {
        connection.id: "/admin/suppliers?provider=" + connection.provider_code.lower()
        for connection in await session.scalars(
            select(SupplierConnection).where(SupplierConnection.store_id == store.id)
        )
    }
    query = select(AdminNotification).where(
        AdminNotification.store_id == store.id, notification_group_condition(group)
    )
    selected_bot_id = None
    if bot_id:
        try:
            selected_bot_id = uuid.UUID(bot_id)
        except ValueError as exc:
            raise HTTPException(400, "Bot lọc không hợp lệ") from exc
        query = query.where(AdminNotification.bot_instance_id == selected_bot_id)
    if unread_only:
        query = query.where(AdminNotification.is_read.is_(False))
    notifications = list(
        await session.scalars(query.order_by(AdminNotification.created_at.desc()).limit(200))
    )
    waiting_texts = await notification_order_texts(session, notifications)
    unread_by_group = {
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
    unread_count = unread_by_group[group]
    group_tabs = "".join(
        f"<a class='btn {'btn-primary' if key == group else ''}' href='/admin/notifications?group={key}'>"
        f"{label}{f' ({unread_by_group[key]})' if unread_by_group[key] else ''}</a> "
        for key, label in NOTIFICATION_GROUPS.items()
    )
    severity_classes = {
        "SUCCESS": "badge-success",
        "WARNING": "badge-warning",
        "ERROR": "badge-warning",
        "INFO": "badge-neutral",
    }
    category_labels = {
        "ORDER": "Đơn hàng",
        "PAYMENT": "Thanh toán",
        "BOT": "Bot",
        "STOCK": "Kho hàng",
        "SYSTEM": "Hệ thống",
    }
    rows = (
        "".join(
            f"<tr><td><input class='table-check notification-check' type='checkbox' name='notification_ids' value='{item.id}' aria-label='Chọn {html.escape(item.title)}'></td>"
            f"<td><strong>{f'<a href=/admin/orders/{item.entity_id}>{html.escape(item.title)}</a>' if item.entity_type == 'order' and item.entity_id else f'<a href={supplier_pages[item.entity_id]}>{html.escape(item.title)}</a>' if item.entity_type == 'supplier_connection' and item.entity_id in supplier_pages else html.escape(item.title)}</strong>"
            f"<span class='subtle' style='display:block;white-space:pre-line'>{html.escape(waiting_texts.get(item.id, item.message))}</span></td>"
            f"<td>{html.escape(bot_names.get(item.bot_instance_id, 'Toàn hệ thống'))}</td>"
            f"<td><span class='badge {severity_classes.get(item.severity, 'badge-neutral')}'>"
            f"{html.escape(category_labels.get(item.category, item.category))}</span></td>"
            f"<td>{format_datetime(item.created_at)}</td>"
            f"<td><span class='badge {'badge-neutral' if item.is_read else 'badge-warning'}'>{'Đã đọc' if item.is_read else 'Chưa đọc'}</span></td></tr>"
            for item in notifications
        )
        or "<tr><td colspan='6' class='empty'>Không có thông báo phù hợp bộ lọc.</td></tr>"
    )
    bot_options = "".join(
        f"<option value='{bot.id}' {'selected' if bot.id == selected_bot_id else ''}>"
        f"{html.escape(bot.display_name)}</option>"
        for bot in bots
    )
    body = f"""<section class='page-head'><div><h1>Thông báo nội bộ</h1>
      <p>Đơn mới, thanh toán và cảnh báo vận hành chỉ hiển thị cho quản trị; không gửi cho khách.</p></div>
      <span class='badge {"badge-warning" if unread_count else "badge-success"}'>{unread_count} chưa đọc</span></section>
      <section class='surface'><header class='surface-head'><div class='actions'>{group_tabs}</div></header>
      <header class='surface-head filter-head'><form class='filters' method='get'><input type='hidden' name='group' value='{group}'>
      <div class='field'><label for='notification-bot-filter'>Bot</label><select id='notification-bot-filter' name='bot_id'>
      <option value=''>Tất cả bot</option>{bot_options}</select></div>
      <label class='switch-row'><input type='checkbox' name='unread_only' value='true' {"checked" if unread_only else ""}>
      <span><strong>Chỉ chưa đọc</strong><small>Ẩn thông báo đã xử lý.</small></span></label>
      <button class='btn' type='submit'>Lọc thông báo</button></form></header>
      <form method='post' action='/admin/notifications/delete-selected'>
      <input type='hidden' name='group' value='{group}'>
      <div class='bulk-bar'><label><input id='select-all-notifications' type='checkbox'> Chọn tất cả trên trang</label>
      <div class='actions'><button class='btn' type='submit' formaction='/admin/notifications/read-all'>Đọc tất cả nhóm này</button>
      <button class='btn' type='submit' onclick="return confirm('Xóa các thông báo đã chọn?')">Xóa đã chọn</button>
      <button class='btn btn-danger' type='submit' formaction='/admin/notifications/delete-all'
        onclick="return confirm('Xóa toàn bộ thông báo trong nhóm này? Thao tác này không thể hoàn tác.')">Xóa tất cả nhóm này</button></div></div>
      <div class='table-wrap'><table><thead><tr><th><span class='subtle'>Chọn</span></th><th>Nội dung</th><th>Bot</th><th>Loại</th>
      <th>Thời gian</th><th>Trạng thái</th></tr></thead><tbody>{rows}</tbody></table></div></form></section>
      <script>(() => {{ const all = document.getElementById('select-all-notifications');
        all?.addEventListener('change', () => document.querySelectorAll('.notification-check')
          .forEach(item => item.checked = all.checked)); }})();</script>"""
    return HTMLResponse(render_admin_page("Thông báo nội bộ", body, "notifications"))


@router.post("/notifications/item/{notification_id}/read")
async def mark_admin_notification_read(
    notification_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    notification = await session.get(AdminNotification, notification_id)
    if notification is None:
        raise HTTPException(404, "Không tìm thấy thông báo")
    notification.is_read = True
    session.add(
        AuditLog(
            actor=admin,
            action="ADMIN_NOTIFICATION_READ",
            entity_type="admin_notification",
            entity_id=notification.id,
        )
    )
    await session.commit()
    return RedirectResponse("/admin/notifications", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/notifications/read-all")
async def mark_all_admin_notifications_read(
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/notifications/delete-selected")
async def delete_selected_admin_notifications(
    request: Request,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/notifications/delete-all")
async def delete_all_admin_notifications(
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/partners", response_class=HTMLResponse)
async def partners_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    partners = list(await session.scalars(select(Partner).order_by(Partner.created_at.desc())))
    accounts = {
        account.partner_id: account
        for account in await session.scalars(
            select(AdminAccount).where(AdminAccount.role == AdminRole.PARTNER)
        )
    }
    account_counts = {
        partner_id: count
        for partner_id, count in (
            await session.execute(
                select(PaymentAccount.partner_id, func.count(PaymentAccount.id))
                .where(PaymentAccount.partner_id.is_not(None))
                .group_by(PaymentAccount.partner_id)
            )
        ).all()
    }
    order_counts = {
        partner_id: count
        for partner_id, count in (
            await session.execute(
                select(Order.partner_id, func.count(Order.id))
                .where(Order.partner_id.is_not(None))
                .group_by(Order.partner_id)
            )
        ).all()
    }
    labels = {
        PartnerStatus.ACTIVE: ("Hoạt động", "badge-success"),
        PartnerStatus.PAUSED: ("Tạm dừng", "badge-warning"),
        PartnerStatus.SUSPENDED: ("Đã khóa", "badge-warning"),
        PartnerStatus.ARCHIVED: ("Lưu trữ", "badge-neutral"),
    }
    rows = (
        "".join(
            f"<tr><td><strong>{html.escape(item.display_name)}</strong>"
            f"<span class='subtle' style='display:block'>@{html.escape(item.telegram_username or 'chưa_gắn')}</span></td>"
            f"<td>{html.escape(accounts[item.id].username) if item.id in accounts else 'Chưa có'}</td>"
            f"<td>{item.commission_basis_points / 100:g}%</td>"
            f"<td>{account_counts.get(item.id, 0)}</td><td>{order_counts.get(item.id, 0)}</td>"
            f"<td><span class='badge {labels[item.status][1]}'>{labels[item.status][0]}</span></td>"
            f"<td><form method='post' action='/admin/partners/{item.id}/status' class='inline-form'>"
            f"<input type='hidden' name='new_status' value='"
            f"{'PAUSED' if item.status == PartnerStatus.ACTIVE else 'ACTIVE'}'>"
            f"<button class='table-action text-button' type='submit'>"
            f"{'Tạm dừng' if item.status == PartnerStatus.ACTIVE else 'Bật lại'}</button></form></td></tr>"
            for item in partners
        )
        or "<tr><td colspan='7' class='empty'>Chưa có CTV. Tạo CTV đầu tiên ở biểu mẫu bên trên.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Đối tác / CTV</h1>
      <p>Kiểm soát trạng thái, tài khoản nhận tiền và phạm vi dữ liệu của từng cộng tác viên.</p></div></section>
      <section class='form-panel' style='max-width:900px'><h2>Thêm CTV</h2>
      <p>Tài khoản ngân hàng của CTV được thêm riêng trong phần cấu hình thanh toán.</p>
      <form class='form-grid' method='post' action='/admin/partners'>
      <div class='field'><label for='partner-name'>Tên hiển thị</label>
      <input id='partner-name' name='display_name' maxlength='120' required></div>
      <div class='field'><label for='partner-telegram'>Telegram username</label>
      <input id='partner-telegram' name='telegram_username' maxlength='64' placeholder='không cần nhập @'></div>
      <div class='field'><label for='partner-login'>Tài khoản đăng nhập</label>
      <input id='partner-login' name='login_username' minlength='4' maxlength='64' required></div>
      <div class='field'><label for='partner-password'>Mật khẩu ban đầu</label>
      <input id='partner-password' type='password' name='login_password' minlength='8'
      maxlength='128' autocomplete='new-password' required></div>
      <div class='field'><label for='partner-commission'>Tỷ lệ lợi nhuận mặc định (%)</label>
      <input id='partner-commission' type='number' name='commission_percent' value='0'
      min='0' max='100' step='0.01'></div>
      <div class='field'><label for='partner-notes'>Ghi chú nội bộ</label>
      <input id='partner-notes' name='notes' maxlength='1000'></div>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>Thêm CTV</button></div>
      </form></section><section class='surface section-gap'><header class='surface-head'><div>
      <h2>Danh sách CTV</h2><p>{len(partners)} tài khoản đối tác</p></div></header>
      <div class='table-wrap'><table><thead><tr><th>CTV</th><th>Đăng nhập</th><th>Chia lợi nhuận</th><th>Tài khoản nhận tiền</th>
      <th>Đơn hàng</th><th>Trạng thái</th><th>Thao tác</th></tr></thead><tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(render_admin_page("Đối tác / CTV", body, "partners"))


@router.post("/partners")
async def create_partner(
    admin: Annotated[str, Depends(require_admin)],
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
    if await session.scalar(select(AdminAccount).where(AdminAccount.username == normalized_login)):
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


@router.post("/partners/{partner_id}/status")
async def update_partner_status(
    partner_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/transactions", response_class=HTMLResponse)
async def transaction_history(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    events = list(
        await session.scalars(
            select(PaymentEvent)
            .options(selectinload(PaymentEvent.payment_attempt))
            .order_by(PaymentEvent.created_at.desc())
            .limit(200)
        )
    )
    labels = {
        PaymentMatchStatus.MATCHED: ("Đã khớp", "badge-success"),
        PaymentMatchStatus.UNMATCHED: ("Chưa khớp", "badge-warning"),
        PaymentMatchStatus.AMOUNT_MISMATCH: ("Sai số tiền", "badge-warning"),
        PaymentMatchStatus.EXPIRED: ("Đến trễ", "badge-warning"),
        PaymentMatchStatus.IGNORED: ("Đã bỏ qua", "badge-neutral"),
    }
    account_names = {
        account.id: account.display_name
        for account in await session.scalars(select(PaymentAccount))
    }
    rows = (
        "".join(
            f"<tr><td><strong>{html.escape(item.provider_transaction_id)}</strong>"
            f"<span class='subtle' style='display:block'>{format_datetime(item.created_at)}</span></td>"
            f"<td>{html.escape(item.direction)}</td><td>{format_vnd(item.amount_vnd)}</td>"
            f"<td>{html.escape(account_names.get(item.payment_account_id, 'Chưa xác định'))}</td>"
            f"<td>{html.escape(item.description)}</td>"
            f"<td>{html.escape(item.payment_attempt.payment_code) if item.payment_attempt else '—'}</td>"
            f"<td><span class='badge {labels[item.match_status][1]}'>{labels[item.match_status][0]}</span></td></tr>"
            for item in events
        )
        or "<tr><td colspan='7' class='empty'>Chưa nhận giao dịch ngân hàng nào.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Lịch sử giao dịch</h1>
      <p>Dữ liệu gốc từ webhook ngân hàng. Giao dịch sai tiền hoặc đến trễ luôn chờ quản trị kiểm tra.</p></div>
      <a class='btn' href='/admin/settings/payments'>Cấu hình webhook</a></section>
      <section class='surface'><div class='table-wrap'><table><thead><tr><th>Mã giao dịch</th>
      <th>Loại</th><th>Số tiền</th><th>Tài khoản nhận</th><th>Nội dung</th><th>Mã thanh toán</th><th>Đối soát</th>
      </tr></thead><tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(render_admin_page("Lịch sử giao dịch", body, "transactions"))


@router.get("/wallet-ledger", response_class=HTMLResponse)
async def wallet_ledger(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    entries = list(
        await session.scalars(
            select(WalletLedger)
            .options(selectinload(WalletLedger.wallet).selectinload(Wallet.user))
            .order_by(WalletLedger.created_at.desc())
            .limit(200)
        )
    )
    partner_names = {
        partner.id: partner.display_name for partner in await session.scalars(select(Partner))
    }
    ledger_labels = {
        "TOPUP": "Nạp tiền",
        "PURCHASE": "Mua hàng",
        "REFUND": "Hoàn vào ví",
        "ADJUSTMENT": "Điều chỉnh",
    }
    rows = (
        "".join(
            f"<tr><td>{format_datetime(item.created_at)}</td>"
            f"<td><a class='table-action' href='/admin/customers/{item.wallet.user.id}'>"
            f"{html.escape(item.wallet.user.telegram_username or str(item.wallet.user.telegram_user_id))}</a></td>"
            f"<td>{html.escape(partner_names.get(item.wallet.partner_id, 'Chủ cửa hàng'))}</td>"
            f"<td>{ledger_labels.get(item.entry_type.value, item.entry_type.value)}</td>"
            f"<td><strong>{'+' if item.amount_vnd > 0 else ''}{format_vnd(item.amount_vnd)}</strong></td>"
            f"<td>{format_vnd(item.balance_after_vnd)}</td><td>{html.escape(item.reason)}</td></tr>"
            for item in entries
        )
        or "<tr><td colspan='7' class='empty'>Chưa có biến động số dư.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Biến động số dư</h1>
      <p>Sổ cái bất biến: mỗi lần cộng hoặc trừ đều có số dư sau giao dịch và mã chống ghi lặp.</p></div></section>
      <section class='surface'><div class='table-wrap'><table><thead><tr><th>Thời gian</th><th>Khách</th>
      <th>Phạm vi ví</th><th>Loại</th><th>Biến động</th><th>Số dư sau</th><th>Lý do</th></tr></thead>
      <tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(render_admin_page("Biến động số dư", body, "ledger"))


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


def render_payment_settings_body(
    configuration: PaymentConfiguration | None,
    *,
    saved: bool = False,
    error: str = "",
    payment_accounts: list[PaymentAccount] | None = None,
    partners: list[Partner] | None = None,
    public_base_url: str = "",
    saved_callback_url: str = "",
    assigned_bot_count: int = 0,
) -> str:
    configured = bool(configuration and configuration.webhook_signature_encrypted)
    enabled = bool(configuration and configuration.is_enabled)
    expiry_minutes = (
        configuration.payment_expiry_minutes
        if configuration and configuration.payment_expiry_minutes
        else 10
    )
    callback_origin = public_base_url or (
        urlsplit(saved_callback_url).scheme + "://" + urlsplit(saved_callback_url).netloc
        if saved_callback_url
        else ""
    )

    def value(name: str) -> str:
        return html.escape(getattr(configuration, name, "") or "")

    payment_accounts = payment_accounts or []
    partners = partners or []
    active_sieuthicode_count = sum(
        account.is_enabled and account.provider_code == "SIEUTHICODE"
        for account in payment_accounts
    )
    payment_ready_in_settings = enabled and configured and active_sieuthicode_count == 1
    if not configured or not enabled:
        setup_detail = "Thêm tài khoản ngân hàng, rồi gắn URL callback với đúng tài khoản đó tại Siêu Thị Code."
    elif active_sieuthicode_count == 0:
        setup_detail = "Thêm rồi bật một tài khoản ngân hàng nhận tiền."
    elif active_sieuthicode_count > 1:
        setup_detail = (
            "Đã bật nhiều tài khoản. Hãy gắn URL webhook riêng cho từng số tại Siêu Thị Code "
            "và thử một giao dịch trên mỗi số."
        )
    else:
        setup_detail = (
            f"Đã gán cho {assigned_bot_count} bot. Hãy thử một đơn trước khi dùng thật."
            if assigned_bot_count
            else "Tiếp theo, gán tài khoản này cho bot và thử giao dịch trước khi dùng thật."
        )
    partner_names = {partner.id: partner.display_name for partner in partners}
    provider_labels = {
        "SIEUTHICODE": "Siêu Thị Code",
        "QUYEN_BANK_VND": "Quyến Bank - VND",
        "QUYEN_BANK_USDT": "Quyến Bank - USDT",
    }
    partner_options = "".join(
        f"<option value='{partner.id}'>{html.escape(partner.display_name)}</option>"
        for partner in partners
        if partner.status == PartnerStatus.ACTIVE
    )
    bank_options = "".join(
        f"<option value='{html.escape(bank)}'>{html.escape(bank)}</option>"
        for bank in VN_BANK_NAMES
    )
    saved_stc_accounts = [
        account for account in payment_accounts if account.provider_code == "SIEUTHICODE"
    ]
    selected_account = next(
        (account for account in saved_stc_accounts if account.is_enabled),
        saved_stc_accounts[0] if len(saved_stc_accounts) == 1 else None,
    )
    callback_url = payment_callback_url(
        callback_origin, selected_account.id if selected_account else None
    )
    callback_field = (
        "<div class='field field-full'><label for='callback-url'>URL callback cho tài khoản đã chọn</label>"
        f"<input id='callback-url' name='callback_url' type='url' maxlength='500' "
        f"value='{html.escape(callback_url, quote=True)}' "
        "placeholder='https://ten-mien-cua-ban/webhooks/sieuthicode'>"
        "<span class='field-hint'>Sao chép URL này vào webhook của đúng số tài khoản tại Siêu Thị Code. "
        "Nếu thêm tài khoản mới, lưu trước rồi mở “Xem webhook” để lấy URL riêng. "
        "Khi đổi domain, cập nhật URL tại Siêu Thị Code.</span></div>"
    )
    new_account_selected = selected_account is None
    account_choice_html = (
        "<div class='field field-full'><label for='payment-account-choice'>Số tài khoản gắn với webhook</label>"
        "<select id='payment-account-choice' name='payment_account_id'>"
        + "".join(
            f"<option value='{account.id}' data-callback='{html.escape(payment_callback_url(callback_origin, account.id), quote=True)}' {'selected' if account == selected_account else ''}>"
            f"{html.escape(account.bank_name)} · {html.escape(account.account_number)}"
            f"{' (đang bật)' if account.is_enabled else ''}</option>"
            for account in saved_stc_accounts
        )
        + f"<option value='new' {'selected' if new_account_selected else ''}>+ Thêm số tài khoản mới</option>"
        "</select></div>"
        if saved_stc_accounts
        else "<input type='hidden' name='payment_account_id' value='new'>"
    )
    new_account_attrs = "" if new_account_selected else " hidden"
    new_account_required = " required" if new_account_selected else ""
    account_rows = (
        "".join(
            f"<tr><td><strong>{html.escape(account.display_name)}</strong>"
            f"<span class='subtle' style='display:block'>"
            f"{html.escape(partner_names.get(account.partner_id, 'Cửa hàng'))}</span></td>"
            f"<td>{provider_labels.get(account.provider_code, html.escape(account.provider_code))}</td>"
            f"<td>{account.currency.value}</td><td>"
            f"{html.escape(account.account_number or account.wallet_address or '—')}"
            f"<span class='subtle' style='display:block'>{html.escape(account.bank_name or 'Ví USDT')}</span></td>"
            f"<td><span class='badge {'badge-success' if account.is_enabled else 'badge-warning' if account.provider_code != 'SIEUTHICODE' else 'badge-neutral'}'>"
            f"{'Đã bật' if account.is_enabled else 'Chưa hỗ trợ tự động' if account.provider_code != 'SIEUTHICODE' else 'Đang tắt'}</span></td>"
            f"<td><div class='row-actions payment-row-actions'>"
            f"<a class='table-action' href='/admin/payment-accounts/{account.id}/api'>{icon('key', 16)} Xem API</a>"
            f"<a class='table-action' href='/admin/payment-accounts/{account.id}/webhook'>{icon('link', 16)} Xem webhook</a>"
            f"<form class='inline-form' method='post' action='/admin/payment-accounts/{account.id}/toggle'>"
            f"<button class='table-action text-button' type='submit' {'disabled' if account.provider_code != 'SIEUTHICODE' else ''}>"
            f"{icon('power', 16)} {'Tắt' if account.is_enabled else 'Chưa dùng được' if account.provider_code != 'SIEUTHICODE' else 'Bật'}</button></form>"
            f"<a class='table-action text-danger' href='/admin/payment-accounts/{account.id}/delete'>{icon('trash', 16)} Xóa</a>"
            f"</div></td></tr>"
            for account in payment_accounts
        )
        or ""
    )
    account_list_html = (
        f"""<section class='surface section-gap'><header class='surface-head'><div>
      <h2>Tài khoản đã lưu</h2><p>{len(payment_accounts)} tài khoản nhận tiền</p></div></header>
      <div class='table-wrap'><table><thead><tr><th>Tài khoản</th><th>Kênh</th><th>Tiền tệ</th>
      <th>Thông tin</th><th>Trạng thái</th><th>Thao tác</th></tr></thead>
      <tbody>{account_rows}</tbody></table></div></section>"""
        if payment_accounts
        else "<section class='settings-note section-gap'><strong>Chưa có số tài khoản nào được lưu.</strong></section>"
    )
    account_fields_html = f"""<section class='settings-section'><div class='settings-section-head'><div>
      <h2>Tài khoản ngân hàng và webhook Siêu Thị Code</h2>
      <p>Chọn số tài khoản đã lưu hoặc thêm số mới. Tại Siêu Thị Code, chọn đúng số này khi tạo webhook.</p>
      </div></div><div class='form-grid payment-form-grid'>
      {account_choice_html}
      <div class='field new-account-field'{new_account_attrs}><label for='account-display-name'>Tên để bạn dễ nhận biết</label>
      <input id='account-display-name' name='display_name' maxlength='120'
      placeholder='Ví dụ: Tài khoản chính'{new_account_required}></div>
      <div class='field new-account-field'{new_account_attrs}><label for='additional-bank-name'>Ngân hàng</label>
      <select id='additional-bank-name' name='bank_name'><option value=''>Chọn ngân hàng</option>
      {bank_options}</select></div>
      <div class='field new-account-field'{new_account_attrs}><label for='additional-account-number'>Số tài khoản</label>
      <input id='additional-account-number' name='account_number' maxlength='80'{new_account_required}></div>
      <div class='field new-account-field'{new_account_attrs}><label for='additional-account-name'>Tên chủ tài khoản</label>
      <input id='additional-account-name' name='account_name' maxlength='120'{new_account_required}></div>
      {f"<div class='field field-full new-account-field'{new_account_attrs}><label for='account-partner'>Dùng cho</label><select id='account-partner' name='partner_id'><option value=''>Cửa hàng</option>{partner_options}</select></div>" if partner_options else "<input type='hidden' name='partner_id' value=''>"}
      </div></section>"""

    notice = (
        "<div class='notice'>Đã lưu cài đặt. Hãy kiểm tra đủ các bước bên dưới trước khi nhận tiền thật.</div>"
        if saved
        else ""
    )
    error_html = f"<div class='notice notice-error'>{html.escape(error)}</div>" if error else ""
    return f"""<section class='page-head compact-head'><div><h1>Thanh toán</h1>
      <p>Nhận chuyển khoản VND qua Siêu Thị Code.</p></div></section>
      {notice}{error_html}
      <div class='notice payment-summary'>
      <strong>{"Đã lưu cài đặt nhận tiền" if payment_ready_in_settings else "Cần kiểm tra cấu hình nhận tiền"}</strong>
      <span>{setup_detail}</span>
      </div>
      <form class='settings-form' method='post' action='/admin/settings/payments'>
      {account_fields_html}
      <section class='settings-section'><div class='settings-section-head'><div>
      <h2>URL callback và xác nhận giao dịch</h2>
      <p>Siêu Thị Code gửi giao dịch của số tài khoản đã chọn đến URL này.</p></div>
      <span class='connection-state'>{"Đã lưu API Signature" if configured else "Chưa có API Signature"}</span></div>
      <div class='settings-fields'>{callback_field}</div>
      <div class='settings-fields'><div class='field field-full'><label for='webhook-signature'>API Signature của Siêu Thị Code</label>
      <input id='webhook-signature' type='password' name='webhook_signature' autocomplete='new-password'
      placeholder='Để trống nếu không thay đổi' maxlength='255'>
      <span class='field-hint'>Theo mẫu webhook của Siêu Thị Code, mã này được gửi trong header “signature”. Website dùng nó để xác minh thông báo; mã được lưu kín và không hiển thị lại. Nếu đổi Signature tại Siêu Thị Code, hãy nhập mã mới ở đây và lưu. Không cần khởi động lại website; webhook dùng mã mới ngay sau khi lưu. Hãy kiểm thử callback sau khi đổi.</span></div>
      <label class='switch-row field-full'><input type='checkbox' name='is_enabled' value='true'
      {"checked" if enabled else ""}><span><strong>Bật xác nhận chuyển khoản tự động</strong>
      <small>Sau khi lưu, chọn tài khoản nhận tiền trong trang Bot của tôi.</small></span></label></div></section>
      <details class='settings-section payment-optional'><summary>Hướng dẫn gửi cho khách (tùy chọn)</summary>
      <div class='settings-fields'>
      <div class='field'><label for='payment-expiry'>Thời gian thanh toán (phút)</label>
      <input id='payment-expiry' type='number' name='payment_expiry_minutes' min='5' max='1440'
      value='{expiry_minutes}' required></div>
      <div class='field'><label for='payment-prefix'>Chữ đầu mã chuyển khoản</label>
      <input id='payment-prefix' name='payment_code_prefix' value='{value("payment_code_prefix") or "TT"}'
      maxlength='8' pattern='[A-Za-z0-9]{{1,8}}' required></div>
      <div class='field field-full'><label for='transfer-instructions'>Lưu ý thêm cho khách</label>
      <textarea id='transfer-instructions' name='transfer_instructions' maxlength='1000'
      placeholder='Ví dụ: Không ghi thêm nội dung khác. Liên hệ hỗ trợ nếu đã chuyển sau khi đơn hết hạn.'>{value("transfer_instructions")}</textarea></div>
      </div></details>
      <div class='settings-savebar'><span>{icon("shield", 18)} Mỗi tài khoản có URL webhook riêng; gắn đúng URL tại Siêu Thị Code</span>
      <button class='btn btn-primary' type='submit'>Lưu tài khoản và webhook</button></div></form>
      {account_list_html}
      <p class='field-hint section-gap'>Cần kiểm thử callback thực tế trước khi nhận tiền. Quyến Bank VND và USDT chưa hỗ trợ thanh toán tự động.</p>
      <script>(()=>{{const choice=document.getElementById('payment-account-choice');
      if(!choice)return;const fields=document.querySelectorAll('.new-account-field');
      const callback=document.getElementById('callback-url');
      const sync=()=>{{const fresh=choice.value==='new';fields.forEach(field=>{{field.hidden=!fresh;
      field.querySelectorAll('input,select').forEach(input=>{{input.disabled=!fresh;
      input.required=fresh && input.name!=='partner_id';}});}});
      if(callback && fresh){{try{{callback.value=new URL(callback.value).origin+'/webhooks/sieuthicode';}}catch(_e){{callback.value='';}}}}
      if(callback && !fresh){{const selected=choice.selectedOptions[0];
      const current=callback.value.trim();let origin='';
      try{{origin=new URL(current).origin;}}catch(_e){{}}
      const target=selected.dataset.callback;
      if(target){{try{{callback.value=origin+new URL(target).pathname;}}catch(_e){{callback.value=target;}}}}}}
      }};
      choice.addEventListener('change',sync);sync();}})();</script>"""


@router.get("/settings/payments", response_class=HTMLResponse)
async def payment_settings(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    saved: Annotated[bool, Query()] = False,
    error: Annotated[str, Query(max_length=300)] = "",
) -> HTMLResponse:
    configuration = await get_payment_configuration(session)
    payment_accounts = list(
        await session.scalars(select(PaymentAccount).order_by(PaymentAccount.created_at.desc()))
    )
    partners = list(await session.scalars(select(Partner).order_by(Partner.display_name)))
    provider_configuration = await session.scalar(
        select(PaymentProviderConfiguration).where(
            PaymentProviderConfiguration.provider_code == PaymentProviderCode.SIEUTHICODE
        )
    )
    assigned_bot_count = (
        await session.scalar(
            select(func.count(BotPaymentAccount.id))
            .join(PaymentAccount, BotPaymentAccount.payment_account_id == PaymentAccount.id)
            .where(BotPaymentAccount.is_enabled.is_(True), PaymentAccount.is_enabled.is_(True))
        )
        or 0
    )
    return HTMLResponse(
        render_admin_page(
            "Thanh toán",
            render_payment_settings_body(
                configuration,
                saved=saved,
                error=error,
                payment_accounts=payment_accounts,
                partners=partners,
                public_base_url=get_settings().public_base_url,
                saved_callback_url=(provider_configuration.settings or {}).get("callback_url", "")
                if provider_configuration
                else "",
                assigned_bot_count=assigned_bot_count,
            ),
            "payments",
        )
    )


@router.post("/settings/payments", response_class=HTMLResponse)
async def update_payment_settings(
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/payment-accounts")
async def create_payment_account(
    admin: Annotated[str, Depends(require_admin)],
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


def render_payment_account_detail(
    account: PaymentAccount,
    configuration: PaymentConfiguration | None,
    *,
    public_base_url: str,
    saved_callback_url: str = "",
    revealed_signature: str = "",
    error: str = "",
    section: str = "all",
) -> str:
    callback_origin = public_base_url or (
        urlsplit(saved_callback_url).scheme + "://" + urlsplit(saved_callback_url).netloc
        if saved_callback_url
        else ""
    )
    callback_url = payment_callback_url(callback_origin, account.id)
    is_stc = account.provider_code == PaymentProviderCode.SIEUTHICODE.value
    signature_saved = bool(configuration and configuration.webhook_signature_encrypted)
    api_content = (
        f"<p>API Signature đang được lưu và dùng để xác thực thông báo từ Siêu Thị Code. Theo mẫu bạn cung cấp, mã này cũng dùng làm Bearer token khi gọi API giao dịch.</p>"
        f"<form method='post' action='/admin/payment-accounts/{account.id}/reveal-api' class='payment-reveal-form'>"
        f"<label for='reveal-password'>Mật khẩu quản trị</label>"
        f"<input id='reveal-password' type='password' name='password' autocomplete='current-password' required>"
        f"<button class='btn' type='submit'>{icon('eye', 17)} Hiện API Signature</button></form>"
        if signature_saved and is_stc
        else "<p>Chưa có API Signature cho tài khoản này.</p>"
    )
    if revealed_signature:
        api_content += (
            "<div class='payment-secret'><strong>API Signature</strong>"
            f"<code>{html.escape(revealed_signature)}</code>"
            "<small>Chỉ hiển thị trong lần xem này. Không chia sẻ mã này.</small></div>"
        )
    if is_stc:
        api_content += (
            f"<p><a class='btn' href='/admin/settings/payments#webhook-signature'>"
            f"{icon('key', 17)} Cập nhật Signature</a></p>"
            "<p class='field-hint'>Nếu đổi Signature tại Siêu Thị Code, nhập mã mới ở "
            "<a href='/admin/settings/payments#webhook-signature'>Cấu hình thanh toán</a> "
            "và lưu. Website nhận mã mới ngay, không cần khởi động lại. "
            "Mã cũ sẽ bị từ chối; hãy kiểm thử webhook sau khi đổi.</p>"
        )
    webhook_content = (
        f"<p>Đường dẫn riêng của số tài khoản này: <code>/webhooks/sieuthicode/{account.id}</code></p>"
        f"<label for='account-callback'>URL callback · dán vào webhook của đúng số tài khoản tại Siêu Thị Code</label>"
        f"<input id='account-callback' readonly onclick='this.select()' "
        f"value='{html.escape(callback_url, quote=True)}'>"
        if callback_url and is_stc
        else "<p>Website chưa lưu tên miền HTTPS công khai. Đường dẫn nhận là "
        f"<code>/webhooks/sieuthicode/{account.id}</code>. "
        "Thêm domain HTTPS vào cấu hình rồi cập nhật URL ở Siêu Thị Code.</p>"
        if is_stc
        else "<p>Kênh này chưa hỗ trợ webhook tự động.</p>"
    )
    error_html = f"<div class='notice notice-error'>{html.escape(error)}</div>" if error else ""
    api_section = (
        "<section class='settings-section' id='api'><div class='settings-section-head'><div>"
        "<h2>API Signature</h2><p>Mã xác thực Siêu Thị Code.</p>"
        f"</div></div>{api_content}</section>"
        if section in {"api", "all"}
        else ""
    )
    webhook_section = (
        "<section class='settings-section' id='webhook'><div class='settings-section-head'><div>"
        "<h2>Webhook</h2><p>Siêu Thị Code gửi thông báo giao dịch tới website qua URL này.</p>"
        f"</div></div>{webhook_content}</section>"
        if section in {"webhook", "all"}
        else ""
    )
    heading = {"api": "API Signature", "webhook": "Webhook"}.get(section, "Kết nối thanh toán")
    return f"""<section class='page-head compact-head'><div>
      <a class='back-link' href='/admin/settings/payments'>← Thanh toán</a>
      <h1>{heading} · {html.escape(account.display_name)}</h1>
      <p>{html.escape(account.bank_name or "Ví USDT")} · {html.escape(account.account_number or account.wallet_address)}</p>
      </div></section>{error_html}
      <section class='settings-form payment-detail'>
      {api_section}{webhook_section}</section>"""


async def _payment_account_detail(
    account_id: uuid.UUID, session: AsyncSession, section: str = "all"
) -> HTMLResponse:
    account = await session.get(PaymentAccount, account_id)
    if account is None:
        raise HTTPException(404, "Không tìm thấy tài khoản nhận tiền")
    configuration = await get_payment_configuration(session)
    provider_configuration = await session.scalar(
        select(PaymentProviderConfiguration).where(
            PaymentProviderConfiguration.provider_code == PaymentProviderCode.SIEUTHICODE
        )
    )
    return HTMLResponse(
        render_admin_page(
            "Kết nối thanh toán",
            render_payment_account_detail(
                account,
                configuration,
                public_base_url=get_settings().public_base_url,
                saved_callback_url=(provider_configuration.settings or {}).get("callback_url", "")
                if provider_configuration
                else "",
                section=section,
            ),
            "payments",
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/payment-accounts/{account_id}", response_class=HTMLResponse)
async def payment_account_detail(
    account_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    return await _payment_account_detail(account_id, session)


@router.get("/payment-accounts/{account_id}/api", response_class=HTMLResponse)
async def payment_account_api(
    account_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    return await _payment_account_detail(account_id, session, "api")


@router.get("/payment-accounts/{account_id}/webhook", response_class=HTMLResponse)
async def payment_account_webhook(
    account_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    return await _payment_account_detail(account_id, session, "webhook")


@router.post("/payment-accounts/{account_id}/reveal-api", response_class=HTMLResponse)
async def reveal_payment_api(
    account_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    password: Annotated[str, Form(max_length=255)],
) -> HTMLResponse:
    account = await session.get(PaymentAccount, account_id)
    if account is None:
        raise HTTPException(404, "Không tìm thấy tài khoản nhận tiền")
    configuration = await get_payment_configuration(session)
    provider_configuration = await session.scalar(
        select(PaymentProviderConfiguration).where(
            PaymentProviderConfiguration.provider_code == PaymentProviderCode.SIEUTHICODE
        )
    )
    valid_password = secrets.compare_digest(password, get_settings().admin_password)
    revealed_signature = (
        decrypt_secret(configuration.webhook_signature_encrypted)
        if valid_password
        and account.provider_code == PaymentProviderCode.SIEUTHICODE.value
        and configuration
        and configuration.webhook_signature_encrypted
        else ""
    )
    body = render_payment_account_detail(
        account,
        configuration,
        public_base_url=get_settings().public_base_url,
        saved_callback_url=(provider_configuration.settings or {}).get("callback_url", "")
        if provider_configuration
        else "",
        revealed_signature=revealed_signature,
        error="" if valid_password else "Mật khẩu quản trị không đúng.",
        section="api",
    )
    return HTMLResponse(
        render_admin_page("Kết nối thanh toán", body, "payments"),
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/payment-accounts/{account_id}/delete", response_class=HTMLResponse)
async def confirm_delete_payment_account(
    account_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    account = await session.get(PaymentAccount, account_id)
    if account is None:
        raise HTTPException(404, "Không tìm thấy tài khoản nhận tiền")
    history_count = 0
    for model in (Order, PaymentAttempt, PaymentEvent):
        history_count += (
            await session.scalar(
                select(func.count(model.id)).where(model.payment_account_id == account.id)
            )
        ) or 0
    can_delete = not account.is_enabled and history_count == 0
    explanation = (
        "Tài khoản đã có đơn hoặc giao dịch nên không thể xóa. Bạn có thể tắt để ngừng nhận tiền mới."
        if history_count
        else "Tài khoản đang bật. Hãy tắt trước khi xóa."
        if account.is_enabled
        else "Tài khoản chưa có giao dịch; có thể xóa khỏi cửa hàng."
    )
    body = f"""<section class='page-head compact-head'><div>
      <a class='back-link' href='/admin/settings/payments'>← Thanh toán</a>
      <h1>Xóa tài khoản nhận tiền?</h1></div></section>
      <section class='settings-form payment-delete-confirm'><section class='settings-section'>
      <h2>{html.escape(account.display_name)}</h2>
      <p>{html.escape(account.bank_name)} · {html.escape(account.account_number or account.wallet_address)}</p>
      <p>{html.escape(explanation)}</p>
      <div class='row-actions'><a class='btn' href='/admin/settings/payments'>Quay lại</a>
      {f"<form method='post' action='/admin/payment-accounts/{account.id}/delete'><button class='btn btn-danger' type='submit'>Xác nhận xóa</button></form>" if can_delete else ""}
      </div></section></section>"""
    return HTMLResponse(render_admin_page("Xóa tài khoản", body, "payments"))


@router.post("/payment-accounts/{account_id}/delete")
async def delete_payment_account(
    account_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/payment-accounts/{account_id}/toggle")
async def toggle_payment_account(
    account_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/bots", response_class=HTMLResponse)
async def bots_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    created: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    store = await get_or_create_default_store(session)
    app_settings = get_settings()
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.store_id == store.id)
            .order_by(BotInstance.is_default.desc(), BotInstance.created_at)
        )
    )
    partner_names = {
        partner.id: partner.display_name for partner in await session.scalars(select(Partner))
    }
    bank_counts = {
        bot_id: count
        for bot_id, count in (
            await session.execute(
                select(
                    BotPaymentAccount.bot_instance_id,
                    func.count(BotPaymentAccount.id),
                )
                .where(BotPaymentAccount.is_enabled.is_(True))
                .group_by(BotPaymentAccount.bot_instance_id)
            )
        ).all()
    }
    rows = (
        "".join(
            f"<tr><td><a class='table-action' href='/admin/bots/{bot.id}'><strong>"
            f"{html.escape(bot.display_name)}</strong></a>"
            f"<span class='subtle' style='display:block'>@"
            f"{html.escape(bot.telegram_username or 'chưa_cấu_hình')}</span></td>"
            f"<td>{html.escape(partner_names.get(bot.partner_id, 'Chủ cửa hàng'))}</td>"
            f"<td>{bot.telegram_bot_id or '—'}</td><td>{bank_counts.get(bot.id, 0)}</td>"
            f"<td><span class='badge {'badge-success' if bot.is_enabled else 'badge-neutral'}'>"
            f"{'Đang hoạt động' if bot.is_enabled else 'Đang tắt'}</span></td>"
            f"<td><div class='row-actions'><a class='table-action' href='/admin/bots/{bot.id}'>"
            f"Cấu hình</a><form class='inline-form' method='post' action='/admin/bots/{bot.id}/toggle'>"
            f"<button class='table-action text-button' type='submit'>"
            f"{'Tắt bot' if bot.is_enabled else 'Bật bot'}</button></form>"
            f"""{'<form class="inline-form" method="post" action="/admin/bots/' + str(bot.id) + '/approve"><button class="table-action text-button" type="submit">Duyệt bot</button></form>' if bot.approval_status == BotApprovalStatus.PENDING else ''}"""
            f"</div></td></tr>"
            for bot in bots
        )
        or "<tr><td colspan='6' class='empty'>Chưa có bot nào.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Bot của tôi</h1>
      <p>Nhiều bot cùng chủ cửa hàng dùng chung danh mục và kho, nhưng chọn ngân hàng độc lập.</p></div></section>
      {"<div class='notice'>Đã thêm bot. Token đã được mã hóa.</div>" if created else ""}
      <section class='form-panel' style='max-width:920px'><h2>Thêm bot</h2>
      <p>Token chỉ dùng ở máy chủ và không bao giờ hiển thị lại sau khi lưu.</p>
      <form class='form-grid' method='post' action='/admin/bots'>
      <div class='field'><label for='new-bot-name'>Tên gợi nhớ</label>
      <input id='new-bot-name' name='display_name' maxlength='120' placeholder='Bot cửa hàng phụ' required></div>
      <div class='field'><label for='new-bot-username'>Username bot</label>
      <input id='new-bot-username' name='telegram_username' maxlength='64'
      placeholder='my_store_bot' required></div>
      <div class='field field-full'><label for='new-bot-token'>Bot token</label>
      <input id='new-bot-token' type='password' name='bot_token' maxlength='255'
      autocomplete='new-password' required></div>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>Thêm bot</button></div>
      </form></section><section class='settings-note section-gap' style='max-width:920px'>
      <div class='empty-icon'>{icon("activity", 24)}</div><h2>Cảnh báo máy chủ tại nhà</h2>
      <p>Máy chủ mất điện không thể tự gửi tin. Hệ thống phát nhịp sống ra một dịch vụ bên ngoài;
      dịch vụ đó sẽ báo Telegram khi không còn nhận được nhịp.</p><dl class='settings-facts'>
      <div><dt>Endpoint kiểm tra</dt><dd>/health</dd></div>
      <div><dt>Nhịp chủ động</dt><dd>{app_settings.healthchecks_interval_seconds} giây</dd></div>
      <div><dt>Trạng thái</dt><dd>{"Đã cấu hình" if app_settings.healthchecks_ping_url else "Chưa cấu hình HEALTHCHECKS_PING_URL"}</dd></div>
      </dl></section><section class='surface section-gap'><header class='surface-head'><div>
      <h2>Danh sách bot</h2><p>{len(bots)} bot dùng chung kho hàng</p></div></header>
      <div class='table-wrap'><table><thead><tr><th>Bot</th><th>Quản lý bởi</th><th>Telegram Bot ID</th>
      <th>Ngân hàng đang chọn</th><th>Trạng thái</th><th>Thao tác</th></tr></thead>
      <tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(render_admin_page("Bot của tôi", body, "bots"))


@router.post("/bots")
async def create_bot_instance(
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    telegram_username: Annotated[str, Form(min_length=5, max_length=64)],
    bot_token: Annotated[str, Form(min_length=20, max_length=255)],
) -> RedirectResponse:
    normalized_username = telegram_username.strip().removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,64}", normalized_username):
        raise HTTPException(400, "Username bot không đúng định dạng Telegram")
    try:
        telegram_bot_id = int(bot_token.strip().split(":", 1)[0])
    except (ValueError, IndexError) as exc:
        raise HTTPException(400, "Bot token không đúng định dạng BotFather") from exc
    if ":" not in bot_token or len(bot_token.strip().split(":", 1)[1]) < 10:
        raise HTTPException(400, "Bot token không đúng định dạng BotFather")
    existing = await session.scalar(
        select(BotInstance).where(BotInstance.telegram_bot_id == telegram_bot_id)
    )
    if existing is not None:
        raise HTTPException(400, "Bot này đã được thêm vào hệ thống")
    store = await get_or_create_default_store(session)
    bot = BotInstance(
        store_id=store.id,
        display_name=display_name.strip(),
        telegram_bot_id=telegram_bot_id,
        telegram_username=normalized_username,
        token_encrypted=encrypt_secret(bot_token.strip()),
        webhook_secret_encrypted=encrypt_secret(secrets.token_urlsafe(32)),
        is_default=False,
        is_enabled=True,
        approval_status=BotApprovalStatus.APPROVED,
    )
    session.add(bot)
    await session.flush()
    session.add(
        BotConfiguration(
            store_id=store.id,
            bot_instance_id=bot.id,
            shop_name=bot.display_name,
            bot_username=bot.telegram_username,
            bot_token_encrypted=bot.token_encrypted,
            is_enabled=True,
        )
    )
    session.add(
        AuditLog(
            actor=admin,
            action="BOT_INSTANCE_CREATED",
            entity_type="bot_instance",
            entity_id=bot.id,
            details={"telegram_bot_id": telegram_bot_id, "username": normalized_username},
        )
    )
    await session.commit()
    return RedirectResponse("/admin/bots?created=1", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/bots/{bot_id}", response_class=HTMLResponse)
async def bot_payment_routing_page(
    bot_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    registered: Annotated[bool, Query()] = False,
    saved: Annotated[bool, Query()] = False,
    error: Annotated[str, Query(max_length=300)] = "",
) -> HTMLResponse:
    bot = await session.get(BotInstance, bot_id)
    if bot is None:
        raise HTTPException(404, "Không tìm thấy bot")
    configuration = await get_bot_configuration(session, bot.id)
    accounts = list(
        await session.scalars(
            select(PaymentAccount)
            .where(
                PaymentAccount.store_id == bot.store_id,
                or_(
                    PaymentAccount.partner_id.is_(None),
                    PaymentAccount.partner_id == bot.partner_id,
                ),
            )
            .order_by(PaymentAccount.currency, PaymentAccount.priority, PaymentAccount.display_name)
        )
    )
    mappings = {
        mapping.payment_account_id: mapping
        for mapping in await session.scalars(
            select(BotPaymentAccount).where(BotPaymentAccount.bot_instance_id == bot.id)
        )
    }
    settings = get_settings()
    webhook_url = ""
    if settings.public_base_url and bot.token_encrypted and bot.webhook_secret_encrypted:
        webhook_secret = decrypt_secret(bot.webhook_secret_encrypted)
        webhook_url = (
            f"{settings.public_base_url.rstrip('/')}/webhooks/telegram/{bot.id}/{webhook_secret}"
        )
    provider_labels = {
        "SIEUTHICODE": "Siêu Thị Code",
        "QUYEN_BANK_VND": "Quyến Bank - VND",
        "QUYEN_BANK_USDT": "Quyến Bank - USDT",
    }
    rows = (
        "".join(
            f"<tr><td><strong>{html.escape(account.display_name)}</strong>"
            f"<span class='subtle' style='display:block'>"
            f"{provider_labels.get(account.provider_code, html.escape(account.provider_code))}</span></td>"
            f"<td>{account.currency.value}</td><td><span class='badge "
            f"{'badge-success' if account.is_enabled else 'badge-neutral'}'>"
            f"{'Sẵn sàng' if account.is_enabled else 'Tắt toàn cục'}</span></td>"
            f"<td><span class='badge "
            f"{'badge-success' if mappings.get(account.id) and mappings[account.id].is_enabled else 'badge-neutral'}'>"
            f"{'Hiện trên bot' if mappings.get(account.id) and mappings[account.id].is_enabled else 'Ẩn trên bot'}</span></td>"
            f"<td><form class='inline-form' method='post' action='/admin/bots/{bot.id}/payment-accounts/{account.id}/toggle'>"
            f"<button class='table-action text-button' type='submit'>"
            f"{'Ẩn khỏi bot' if mappings.get(account.id) and mappings[account.id].is_enabled else 'Bật cho bot'}"
            f"</button></form></td></tr>"
            for account in accounts
        )
        or "<tr><td colspan='5' class='empty'>Chưa có tài khoản của cửa hàng. Hãy thêm tại phần Thanh toán.</td></tr>"
    )
    body = f"""<section class='page-head compact-head'><div><a class='back-link' href='/admin/bots'>← Bot của tôi</a>
      <h1>{html.escape(bot.display_name)}</h1><p>@{html.escape(bot.telegram_username or "chưa_cấu_hình")}
      · dùng chung kho của cửa hàng</p></div><span class='badge {"badge-success" if bot.is_enabled else "badge-neutral"}'>
      {"Bot đang bật" if bot.is_enabled else "Bot đang tắt"}</span></section>
      {"<div class='notice'>Đã đăng ký webhook với Telegram.</div>" if registered else ""}
      {"<div class='notice'>Đã lưu nội dung và kết nối của bot.</div>" if saved else ""}
      {f"<div class='notice notice-error'>{html.escape(error)}</div>" if error else ""}
      {render_bot_instance_settings(bot, configuration)}
      <section class='settings-note section-gap'><h2>Hai lớp bật/tắt</h2>
      <p><strong>Tắt toàn cục</strong> dùng khi tài khoản/API ngừng hoạt động và ảnh hưởng mọi bot.
      <strong>Ẩn trên bot</strong> chỉ ảnh hưởng bot này; bot khác và tài khoản CTV không thay đổi.</p></section>
      <section class='settings-note' style='margin-bottom:20px'><h2>Webhook Telegram</h2>
      <p>{"Tên miền công khai đã sẵn sàng. Bấm đăng ký để bot nhận cập nhật qua webhook." if webhook_url else "Cần cấu hình PUBLIC_BASE_URL bằng tên miền HTTPS trước khi đăng ký webhook."}</p>
      <form method='post' action='/admin/bots/{bot.id}/register-webhook'>
      <button class='btn' type='submit' {"disabled" if not webhook_url else ""}>Đăng ký webhook</button></form></section>
      <section class='surface section-gap'><header class='surface-head'><div><h2>Phương thức nhận tiền của bot</h2>
      <p>Mỗi bot chọn một tài khoản VND đang bật. Webhook của số tài khoản đó cần dùng đúng URL riêng.</p></div>
      <a class='btn' href='/admin/settings/payments'>Thêm tài khoản</a></header>
      <div class='table-wrap'><table><thead><tr><th>Tài khoản</th><th>Tiền tệ</th>
      <th>Toàn hệ thống</th><th>Trên bot này</th><th>Thao tác</th></tr></thead>
      <tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(render_admin_page("Chi tiết bot", body, "bots"))


def render_bot_instance_settings(bot: BotInstance, configuration: BotConfiguration | None) -> str:
    welcome_vi = html.escape(
        configuration.welcome_message if configuration else "🛍 <b>Danh sách sản phẩm</b>"
    )
    welcome_en = html.escape(
        configuration.welcome_message_en if configuration else "🛍 <b>Product list</b>"
    )
    profile_description = html.escape(configuration.profile_description if configuration else "")
    profile_description_en = html.escape(
        configuration.profile_description_en if configuration else ""
    )
    profile_short_description = html.escape(
        configuration.profile_short_description if configuration else ""
    )
    profile_short_description_en = html.escape(
        configuration.profile_short_description_en if configuration else ""
    )
    token_state = "Đã mã hóa" if bot.token_encrypted else "Chưa có token"
    return f"""<section class='settings-form'><form method='post' action='/admin/bots/{bot.id}/settings'>
      <section class='settings-section'><div class='settings-section-head'><div>
      <h2>Cấu hình bot</h2><p>Nội dung /start và lời giới thiệu chỉ áp dụng cho bot này.</p></div>
      <span class='connection-state'>{token_state}</span></div><div class='settings-fields'>
      <div class='field'><label for='bot-display-name'>Tên hiển thị</label>
      <input id='bot-display-name' name='display_name' maxlength='120'
      value='{html.escape(bot.display_name)}' required></div>
      <div class='field field-full'><label for='bot-new-token'>Thay token BotFather</label>
      <input id='bot-new-token' type='password' name='bot_token' maxlength='255'
      autocomplete='new-password' placeholder='Để trống nếu không thay đổi'>
      <span class='field-hint'>Token được mã hóa và không bao giờ hiển thị lại.</span></div>
      <div class='field field-full'><label for='bot-profile-description'>Mô tả hồ sơ Telegram · Tiếng Việt</label>
      <textarea id='bot-profile-description' name='profile_description' maxlength='512'
      placeholder='Ví dụ: Cửa hàng tài khoản số tự động. Hỗ trợ: @username'>{profile_description}</textarea></div>
      <div class='field field-full'><label for='bot-profile-description-en'>Mô tả hồ sơ Telegram · English</label>
      <textarea id='bot-profile-description-en' name='profile_description_en' maxlength='512'
      placeholder='Digital products store. Support: @username'>{profile_description_en}</textarea></div>
      <div class='field'><label for='bot-short-description'>Mô tả ngắn · Tiếng Việt</label>
      <input id='bot-short-description' name='profile_short_description' maxlength='120'
      value='{profile_short_description}' placeholder='Hiển thị khi chia sẻ bot'></div>
      <div class='field'><label for='bot-short-description-en'>Mô tả ngắn · English</label>
      <input id='bot-short-description-en' name='profile_short_description_en' maxlength='120'
      value='{profile_short_description_en}' placeholder='Shown when the bot is shared'></div>
      <div class='field field-full'><label for='bot-welcome-vi'>Nội dung trang chủ /start · Tiếng Việt</label>
      <textarea id='bot-welcome-vi' name='welcome_message' maxlength='2000' required>{welcome_vi}</textarea></div>
      <div class='field field-full'><label for='bot-welcome-en'>Nội dung trang chủ /start · English</label>
      <textarea id='bot-welcome-en' name='welcome_message_en' maxlength='2000' required>{welcome_en}</textarea></div>
      <div class='field'><label for='bot-category-layout'>Bố cục nút danh mục</label>
      <input id='bot-category-layout' name='category_row_layout' maxlength='32'
      value='{html.escape(configuration.category_row_layout if configuration else "2,3", quote=True)}'
      placeholder='2,3'>
      <span class='field-hint'>Ví dụ 2,3: hàng đầu 2 nút, các hàng sau 3 nút. Mỗi số từ 1 đến 4.</span></div>
      </div></section><div class='settings-savebar'><span>{icon("shield", 18)} Cấu hình riêng từng bot</span>
      <button class='btn btn-primary' type='submit'>Lưu cấu hình bot</button></div></form></section>"""


@router.post("/bots/{bot_id}/settings")
async def update_bot_instance_settings(
    bot_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    welcome_message: Annotated[str, Form(min_length=1, max_length=2000)],
    welcome_message_en: Annotated[str, Form(min_length=1, max_length=2000)],
    profile_description: Annotated[str, Form(max_length=512)] = "",
    profile_description_en: Annotated[str, Form(max_length=512)] = "",
    profile_short_description: Annotated[str, Form(max_length=120)] = "",
    profile_short_description_en: Annotated[str, Form(max_length=120)] = "",
    bot_token: Annotated[str, Form(max_length=255)] = "",
    category_row_layout: Annotated[str, Form(max_length=32)] = "2,3",
) -> RedirectResponse:
    bot = await session.get(BotInstance, bot_id)
    if bot is None:
        raise HTTPException(404, "Không tìm thấy bot")
    if parse_category_layout(category_row_layout) is None:
        return RedirectResponse(
            f"/admin/bots/{bot.id}?error="
            + quote("Bố cục nút danh mục chưa đúng: dùng 1-6 số từ 1 đến 4, cách nhau dấu phẩy."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if bot_token and (":" not in bot_token or len(bot_token.strip()) < 20):
        return RedirectResponse(
            f"/admin/bots/{bot.id}?error=" + quote("Token BotFather không hợp lệ."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    configuration = await get_bot_configuration(session, bot.id)
    if configuration is None:
        configuration = BotConfiguration(
            store_id=bot.store_id,
            bot_instance_id=bot.id,
        )
        session.add(configuration)
    bot.display_name = display_name.strip()
    configuration.shop_name = bot.display_name
    configuration.bot_username = bot.telegram_username
    configuration.support_username = None
    configuration.category_row_layout = category_row_layout.replace(" ", "")
    configuration.welcome_message = welcome_message.strip()
    configuration.welcome_message_en = welcome_message_en.strip()
    configuration.profile_description = profile_description.strip()
    configuration.profile_description_en = profile_description_en.strip()
    configuration.profile_short_description = profile_short_description.strip()
    configuration.profile_short_description_en = profile_short_description_en.strip()
    configuration.is_enabled = bot.is_enabled
    if bot_token:
        from aiogram import Bot

        normalized_token = bot_token.strip()
        telegram_bot = Bot(token=normalized_token)
        try:
            telegram_profile = await telegram_bot.get_me()
        except Exception as exc:
            await telegram_bot.session.close()
            return RedirectResponse(
                f"/admin/bots/{bot.id}?error="
                + quote(f"Không thể kết nối Telegram bằng token này: {exc}"),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        await telegram_bot.session.close()
        encrypted_token = encrypt_secret(normalized_token)
        bot.token_encrypted = encrypted_token
        bot.telegram_bot_id = telegram_profile.id
        bot.telegram_username = telegram_profile.username
        if bot.webhook_secret_encrypted is None:
            bot.webhook_secret_encrypted = encrypt_secret(secrets.token_urlsafe(32))
        configuration.bot_token_encrypted = encrypted_token
        configuration.bot_username = telegram_profile.username
    sync_token_encrypted = bot.token_encrypted or configuration.bot_token_encrypted
    if sync_token_encrypted:
        from aiogram import Bot

        telegram_bot = Bot(token=decrypt_secret(sync_token_encrypted))
        try:
            await configure_bot_commands(
                telegram_bot,
                language=bot.language,
                profile_description=configuration.profile_description,
                profile_description_en=configuration.profile_description_en,
                profile_short_description=configuration.profile_short_description,
                profile_short_description_en=configuration.profile_short_description_en,
            )
        except Exception:
            logging.exception("Không thể đồng bộ menu hoặc mô tả Telegram cho bot %s", bot.id)
        finally:
            await telegram_bot.session.close()
    await session.flush()
    session.add(
        AuditLog(
            actor=admin,
            action="BOT_INSTANCE_CONFIGURATION_UPDATED",
            entity_type="bot_instance",
            entity_id=bot.id,
            details={"token_changed": bool(bot_token)},
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/bots/{bot.id}?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/bots/{bot_id}/register-webhook")
async def register_bot_webhook(
    bot_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    from aiogram import Bot

    bot_instance = await session.get(BotInstance, bot_id)
    settings = get_settings()
    if (
        bot_instance is None
        or bot_instance.approval_status != BotApprovalStatus.APPROVED
        or not bot_instance.token_encrypted
        or not bot_instance.webhook_secret_encrypted
        or not settings.public_base_url
    ):
        return RedirectResponse(
            f"/admin/bots/{bot_id}?error="
            + quote("Cần token bot, webhook secret và PUBLIC_BASE_URL trước khi đăng ký."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    webhook_url = (
        f"{settings.public_base_url.rstrip('/')}/webhooks/telegram/{bot_instance.id}/"
        f"{decrypt_secret(bot_instance.webhook_secret_encrypted)}"
    )
    telegram_bot = Bot(token=decrypt_secret(bot_instance.token_encrypted))
    try:
        await telegram_bot.set_webhook(webhook_url, drop_pending_updates=False)
    except Exception as exc:
        return RedirectResponse(
            f"/admin/bots/{bot_id}?error=" + quote(f"Telegram từ chối webhook: {exc}"),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    finally:
        await telegram_bot.session.close()
    session.add(
        AuditLog(
            actor=admin,
            action="BOT_WEBHOOK_REGISTERED",
            entity_type="bot_instance",
            entity_id=bot_instance.id,
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/bots/{bot_id}?registered=1", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/bots/{bot_id}/toggle")
async def toggle_bot_instance(
    bot_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/bots/{bot_id}/approve")
async def approve_partner_bot(
    bot_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/bots/{bot_id}/payment-accounts/{account_id}/toggle")
async def toggle_bot_payment_account(
    bot_id: uuid.UUID,
    account_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    bot = await session.get(BotInstance, bot_id)
    account = await session.get(PaymentAccount, account_id)
    if bot is None or account is None or bot.store_id != account.store_id:
        raise HTTPException(404, "Không tìm thấy bot hoặc tài khoản thanh toán")
    if account.partner_id not in {None, bot.partner_id}:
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


def render_bot_settings_body(
    configuration: BotConfiguration | None,
    error: str = "",
    saved: bool = False,
    stored: bool | None = None,
) -> str:
    if stored is None:
        stored = configuration is not None
    shop_name = html.escape(configuration.shop_name if configuration else "")
    support_username = html.escape(configuration.support_username or "") if configuration else ""
    bot_username = html.escape(configuration.bot_username or "") if configuration else ""
    welcome_message = html.escape(configuration.welcome_message if configuration else "")
    welcome_message_en = html.escape(
        (configuration.welcome_message_en or "") if configuration else ""
    )
    enabled = configuration.is_enabled if configuration else True
    has_token = bool(configuration and configuration.bot_token_encrypted)
    token_status = "Đã mã hóa trong database" if has_token else "Chưa có token"
    storage_status = "Đã lưu trong database" if stored else "Chưa có cấu hình được lưu"
    storage_badge = "badge-success" if stored else "badge-neutral"
    updated_at = (
        format_datetime(configuration.updated_at)
        if stored and configuration and configuration.updated_at
        else "Chưa có"
    )
    error_html = f"<div class='error field-full'>{html.escape(error)}</div>" if error else ""
    saved_html = (
        "<div class='notice'>Đã lưu cấu hình vào database và ghi nhật ký quản trị.</div>"
        if saved
        else ""
    )
    return f"""
    <section class="page-head compact-head"><div><h1>Cài đặt bot</h1>
      <p>Quản lý kết nối Telegram và nội dung bot trực tiếp trên web.</p></div>
      <span class="badge {storage_badge}">{storage_status}</span></section>
    {saved_html}
    <div class="settings-layout"><form class="settings-form" method="post"
      action="/admin/settings/bot">
      {error_html}
      <section class="settings-section"><div class="settings-section-head"><div>
        <h2>Nhận diện cửa hàng</h2><p>Thông tin khách hàng nhìn thấy khi sử dụng bot.</p></div></div>
        <div class="settings-fields">
          <div class="field field-full"><label for="shop-name">Tên cửa hàng</label>
            <input id="shop-name" name="shop_name" value="{shop_name}"
              placeholder="Ví dụ: My Store" maxlength="120" required></div>
          <div class="field"><label for="bot-username">Username bot</label>
            <input id="bot-username" name="bot_username" value="{bot_username}"
              placeholder="@my_store_bot" maxlength="32">
            <span class="field-hint">Username do BotFather cấp, có thể nhập kèm @.</span></div>
          <div class="field"><label for="support-username">Tài khoản hỗ trợ</label>
            <input id="support-username" name="support_username" value="{support_username}"
              placeholder="@my_support" maxlength="32">
            <span class="field-hint">Khách sẽ liên hệ tài khoản này khi cần trợ giúp.</span></div>
        </div></section>
      <section class="settings-section"><div class="settings-section-head"><div>
        <h2>Kết nối Telegram</h2><p>Token chỉ được nhập khi thêm mới hoặc thay đổi.</p></div>
        <span class="connection-state">{token_status}</span></div>
        <div class="settings-fields">
          <div class="field field-full"><label for="bot-token">Bot token</label>
            <input id="bot-token" type="password" name="bot_token" autocomplete="new-password"
              placeholder="Để trống nếu không thay token hiện tại" maxlength="255">
            <span class="field-hint">Token không bao giờ được đưa trở lại HTML sau khi lưu.</span></div>
          <label class="switch-row field-full"><input type="checkbox" name="is_enabled" value="true"
            {"checked" if enabled else ""}><span><strong>Cho phép bot hoạt động</strong>
            <small>Tắt khi bảo trì. Khởi động lại tiến trình bot trên aaPanel để áp dụng trạng thái mới.</small></span></label>
        </div></section>
      <section class="settings-section"><div class="settings-section-head"><div>
        <h2>Nội dung chào mừng</h2><p>Tin nhắn gửi khi khách bắt đầu bot bằng lệnh /start.</p></div></div>
        <div class="settings-fields"><div class="field field-full">
          <label for="welcome-message">Tin nhắn Tiếng Việt</label>
          <textarea id="welcome-message" name="welcome_message" maxlength="2000" required
            placeholder="Ví dụ: Chào bạn! Hãy chọn danh mục để xem sản phẩm.">{welcome_message}</textarea>
          <span class="field-hint">Tối đa 2.000 ký tự.</span></div>
          <div class="field field-full"><label for="welcome-message-en">English welcome message</label>
          <textarea id="welcome-message-en" name="welcome_message_en" maxlength="2000" required
            placeholder="Welcome! Choose a product to start shopping.">{welcome_message_en}</textarea></div>
          </div></section>
      <div class="settings-savebar"><span>{icon("shield", 18)} Lưu an toàn vào database</span>
        <button class="btn btn-primary" type="submit">Lưu thay đổi</button></div>
    </form><aside class="settings-note"><div class="empty-icon">{icon("shield", 24)}</div>
      <h2>Dữ liệu được lưu ở đâu?</h2>
      <dl class="settings-facts"><div><dt>Cấu hình</dt><dd>bot_configurations</dd></div>
        <div><dt>Trạng thái</dt><dd>{storage_status}</dd></div>
        <div><dt>Cập nhật cuối</dt><dd>{updated_at}</dd></div>
        <div><dt>Bot token</dt><dd>{token_status}</dd></div></dl>
      <p>HTML chỉ hiển thị dữ liệu lấy từ database. Token được mã hóa bằng
        <strong>APP_SECRET</strong> và không bao giờ hiển thị lại.</p>
      <p>Trên aaPanel, PostgreSQL nằm trong volume <strong>postgres_data</strong> để dữ liệu
        không mất khi cập nhật container.</p></aside></div>
    """


@router.get("/settings/bot", response_class=HTMLResponse)
async def bot_settings(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    saved: Annotated[bool, Query()] = False,
) -> RedirectResponse:
    _store, default_bot = await get_default_context(session)
    suffix = "?saved=1" if saved else ""
    return RedirectResponse(
        f"/admin/bots/{default_bot.id}{suffix}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/settings/bot", response_class=HTMLResponse)
async def update_bot_settings(
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    shop_name: Annotated[str, Form(min_length=1, max_length=120)],
    welcome_message: Annotated[str, Form(min_length=1, max_length=2000)],
    welcome_message_en: Annotated[str, Form(min_length=1, max_length=2000)],
    support_username: Annotated[str, Form(max_length=32)] = "",
    bot_username: Annotated[str, Form(max_length=32)] = "",
    bot_token: Annotated[str, Form(max_length=255)] = "",
    is_enabled: Annotated[bool, Form()] = False,
) -> Response:
    configuration = await get_bot_configuration(session)
    store, default_bot = await get_default_context(session)
    bot_instance = default_bot
    if configuration is not None and configuration.bot_instance_id is not None:
        configured_bot = await session.get(BotInstance, configuration.bot_instance_id)
        if configured_bot is not None:
            bot_instance = configured_bot
    support_username = support_username.strip().removeprefix("@")
    bot_username = bot_username.strip().removeprefix("@")
    submitted_configuration = BotConfiguration(
        shop_name=shop_name,
        support_username=support_username or None,
        bot_username=bot_username or None,
        welcome_message=welcome_message,
        welcome_message_en=welcome_message_en,
        is_enabled=is_enabled,
        bot_token_encrypted=configuration.bot_token_encrypted if configuration else None,
    )
    username_pattern = re.compile(r"^[A-Za-z0-9_]{5,32}$")
    if support_username and not username_pattern.fullmatch(support_username):
        return HTMLResponse(
            render_admin_page(
                "Cài đặt bot",
                render_bot_settings_body(
                    submitted_configuration,
                    "Username hỗ trợ chưa đúng định dạng Telegram.",
                    stored=configuration is not None,
                ),
                "settings",
            ),
            status_code=400,
        )
    if bot_username and not username_pattern.fullmatch(bot_username):
        return HTMLResponse(
            render_admin_page(
                "Cài đặt bot",
                render_bot_settings_body(
                    submitted_configuration,
                    "Username bot chưa đúng định dạng Telegram.",
                    stored=configuration is not None,
                ),
                "settings",
            ),
            status_code=400,
        )
    if bot_token and (":" not in bot_token or len(bot_token) < 20):
        return HTMLResponse(
            render_admin_page(
                "Cài đặt bot",
                render_bot_settings_body(
                    submitted_configuration,
                    "Bot token không đúng định dạng BotFather.",
                    stored=configuration is not None,
                ),
                "settings",
            ),
            status_code=400,
        )
    if configuration is None:
        configuration = BotConfiguration(store_id=store.id, bot_instance_id=bot_instance.id)
        session.add(configuration)
    elif configuration.store_id is None or configuration.bot_instance_id is None:
        configuration.store_id = configuration.store_id or store.id
        configuration.bot_instance_id = configuration.bot_instance_id or bot_instance.id
    configuration.shop_name = shop_name.strip()
    configuration.welcome_message = welcome_message.strip()
    configuration.welcome_message_en = welcome_message_en.strip()
    configuration.support_username = support_username or None
    configuration.bot_username = bot_username or None
    configuration.is_enabled = is_enabled
    bot_instance.display_name = shop_name.strip()
    bot_instance.telegram_username = bot_username or None
    bot_instance.is_enabled = is_enabled
    if bot_token:
        normalized_token = bot_token.strip()
        encrypted_token = encrypt_secret(normalized_token)
        configuration.bot_token_encrypted = encrypted_token
        bot_instance.token_encrypted = encrypted_token
        bot_instance.telegram_bot_id = int(normalized_token.split(":", 1)[0])
        if bot_instance.webhook_secret_encrypted is None:
            bot_instance.webhook_secret_encrypted = encrypt_secret(secrets.token_urlsafe(32))
    await session.flush()
    session.add(
        AuditLog(
            actor=admin,
            action="BOT_CONFIGURATION_UPDATED",
            entity_type="bot_configuration",
            entity_id=configuration.id,
            details={
                "shop_name": configuration.shop_name,
                "bot_username": configuration.bot_username,
                "support_username": configuration.support_username,
                "is_enabled": configuration.is_enabled,
                "token_changed": bool(bot_token),
            },
        )
    )
    await session.commit()
    return RedirectResponse("/admin/settings/bot?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/catalog", response_class=HTMLResponse)
async def catalog(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: Annotated[str, Query(max_length=120)] = "",
    error: Annotated[str, Query(max_length=160)] = "",
    selected_category: Annotated[str, Query(alias="category", max_length=36)] = "",
) -> HTMLResponse:
    return await _catalog_page(session, notice, error, selected_category, products_view=False)


@router.get("/products", response_class=HTMLResponse)
async def products_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: Annotated[str, Query(max_length=120)] = "",
    error: Annotated[str, Query(max_length=160)] = "",
    selected_category: Annotated[str, Query(alias="category", max_length=36)] = "",
) -> HTMLResponse:
    return await _catalog_page(session, notice, error, selected_category, products_view=True)


async def _catalog_page(
    session: AsyncSession, notice: str, error: str, selected_category: str, *, products_view: bool
) -> HTMLResponse:
    """Categories page (/admin/catalog) and products page (/admin/products) share one model."""
    categories = list(
        await session.scalars(
            select(Category).order_by(Category.sort_order, Category.name, Category.id)
        )
    )
    products = list(
        await session.scalars(
            select(Product)
            .options(selectinload(Product.category))
            .join(Category, Product.category_id == Category.id)
            .order_by(
                Category.sort_order, Category.name, Product.sort_order, Product.name, Product.id
            )
        )
    )
    owner_categories = [category for category in categories if category.partner_id is None]
    try:
        requested_category_id = uuid.UUID(selected_category) if selected_category else None
    except ValueError:
        requested_category_id = None
    category_ids_with_products = {product.category_id for product in products}
    default_category = next(
        (category for category in owner_categories if category.id in category_ids_with_products),
        owner_categories[0] if owner_categories else categories[0] if categories else None,
    )
    opened_category_id = (
        requested_category_id
        if any(category.id == requested_category_id for category in categories)
        else default_category.id if default_category else None
    )
    owner_category_positions = {
        category.id: index for index, category in enumerate(owner_categories)
    }
    owner_products_by_category: dict[uuid.UUID, list[Product]] = {}
    for product in products:
        if product.partner_id is None:
            owner_products_by_category.setdefault(product.category_id, []).append(product)
    owner_product_positions = {
        product.id: index
        for group in owner_products_by_category.values()
        for index, product in enumerate(group)
    }

    def move_controls(kind: str, item_id: uuid.UUID, position: int, count: int) -> str:
        return (
            f"<form class='catalog-order' method='post' action='/admin/{kind}/{item_id}/move'"
            f" aria-label='Đổi thứ tự'>"
            f"<button type='submit' name='direction' value='up'"
            f"{' disabled' if position == 0 else ''} aria-label='Đưa lên một vị trí' title='Đưa lên'>↑</button>"
            f"<button type='submit' name='direction' value='down'"
            f"{' disabled' if position == count - 1 else ''} aria-label='Đưa xuống một vị trí' title='Đưa xuống'>↓</button>"
            "</form>"
        )

    catalog_partner_names = {
        partner.id: partner.display_name for partner in await session.scalars(select(Partner))
    }
    category_options = "".join(
        f"<option value='{category.id}' {'selected' if category.id == opened_category_id else ''}>"
        f"{html.escape(category.icon_emoji or '📁')} {html.escape(category.name)}</option>"
        for category in categories
        if category.partner_id is None
    )
    product_status_labels = {
        ProductStatus.ACTIVE: ("Đang bán", "badge-success"),
        ProductStatus.HIDDEN: ("Tạm ẩn", "badge-warning"),
        ProductStatus.DRAFT: ("Bản nháp", "badge-neutral"),
        ProductStatus.ARCHIVED: ("Đã lưu trữ", "badge-neutral"),
    }
    stock_by_product = {
        product.id: await get_stock_count(session, product.id) for product in products
    }
    sold_by_product = await get_sold_counts(session)
    all_mappings = list(
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id.in_([p.id for p in products]))
        )
    )
    supplier_connections = {
        connection.id: connection
        for connection in await session.scalars(
            select(SupplierConnection).where(
                SupplierConnection.id.in_([m.supplier_id for m in all_mappings])
            )
        )
    }
    supplier_mappings = lead_by_product(all_mappings, supplier_connections)  # nhiều nguồn: nguồn đầu

    def stock_label(product: Product) -> str:
        if product.status != ProductStatus.ACTIVE:
            return "Chưa mở bán"
        if not product.is_available:
            return "Tạm dừng bán"
        if product.product_type == ProductType.MANUAL_SERVICE:
            return "Nhận đơn"
        if product.product_type == ProductType.API_ACCOUNT:
            return "Giao từ API"
        mapping = supplier_mappings.get(product.id)
        if mapping is None:
            return f"Còn {stock_by_product[product.id]}" if stock_by_product[product.id] else "Hết hàng"
        state = supplier_stock_state(mapping, supplier_connections.get(mapping.supplier_id))
        if state.purchasable:
            return f"Nguồn API · {state.purchasable} có thể bán"
        if stock_by_product[product.id]:
            return f"Kho tự nhập · {stock_by_product[product.id]}"
        return f"Nguồn API · {state.reason}"

    def product_inventory_action(product: Product) -> str:
        if product.product_type != ProductType.AUTO_STOCK:
            return ""
        mapping = supplier_mappings.get(product.id)
        if mapping is None:
            return f"<a class='table-action' href='/admin/products/{product.id}/inventory'>Kho hàng</a>"
        connection = supplier_connections.get(mapping.supplier_id)
        provider = connection.provider_code.lower() if connection else "custom"
        return f"<a class='table-action' href='/admin/suppliers?provider={provider}'>Nguồn API</a>"

    def render_product_row(product: Product, category: Category) -> str:
        position = owner_product_positions.get(product.id)
        display_position = position if position is not None else product.sort_order
        status_label, status_class = product_status_labels[product.status]
        if not category.is_active and product.status == ProductStatus.ACTIVE:
            status_label, status_class = "Ẩn theo danh mục", "badge-warning"
        toggle = ""
        if (
            product.partner_id is None
            and category.is_active
            and product.status in (ProductStatus.ACTIVE, ProductStatus.HIDDEN)
        ):
            toggle = (
                f"<form method='post' action='/admin/products/{product.id}/toggle'>"
                f"<button class='catalog-btn' type='submit'>"
                f"{'Ẩn' if product.status == ProductStatus.ACTIVE else 'Hiện'}</button></form>"
            )
        source_note = (
            f"<span class='subtle'>Tồn nguồn ghi nhận: {supplier_mappings[product.id].supplier_stock}</span>"
            if product.id in supplier_mappings else ""
        )
        return (
            "<div class='catalog-product-row'>"
            f"<div class='catalog-position'><span>{(display_position + 1):02d}</span>"
            f"{move_controls('products', product.id, position, len(owner_products_by_category[category.id])) if position is not None else ''}</div>"
            "<div class='catalog-product-name'>"
            + (
                f"<img class='product-mark product-thumb' src='/admin/products/{product.id}/image'"
                " alt='' loading='lazy' width='44' height='44'>"
                if product.image_data
                else f"<span class='product-mark'>{html.escape(product.icon_emoji or product.name[:1])}</span>"
            )
            + "<div>"
            f"<strong>{'⭐ ' if product.is_pinned else ''}{html.escape(product.name)}</strong><div class='catalog-inline-meta'>"
            f"{product_inventory_action(product)}{source_note}</div></div></div>"
            f"<div class='catalog-product-meta'><strong>{format_vnd(product.price_vnd)}</strong>"
            f"<span>{html.escape(stock_label(product))}</span>"
            f"<span class='subtle'>Đã bán {sold_by_product.get(product.id, 0)}</span></div>"
            f"<span class='badge {status_class}'>{html.escape(status_label)}</span>"
            f"<div class='catalog-row-actions'><a class='catalog-btn' href='/admin/products/{product.id}/edit'>Sửa</a>"
            f"{toggle}</div></div>"
        )

    def render_category_group(category: Category) -> str:
        group_products = [product for product in products if product.category_id == category.id]
        opened = products_view  # products page lists every group's products; categories page none
        category_controls = ""
        if category.partner_id is None and not products_view:  # category actions: categories page
            category_controls = (
                move_controls(
                    "categories", category.id, owner_category_positions[category.id],
                    len(owner_categories),
                )
                + f"<form method='post' action='/admin/categories/{category.id}/toggle'>"
                + f"<button class='catalog-btn' type='submit'>"
                + ("Tắt danh mục" if category.is_active else "Bật danh mục")
                + "</button></form>"
                + f"<a class='catalog-btn' href='/admin/categories/{category.id}/edit'>Sửa</a>"
            )
        content = ""
        if opened:
            content = (
                "<div class='catalog-group-content'>"
                + ("<p class='catalog-paused'>Danh mục đang tắt: bot ẩn mọi sản phẩm ở đây và không nhận đơn mới.</p>" if not category.is_active else "")
                + "<div class='catalog-list-head'><span>THỨ TỰ</span><span>SẢN PHẨM</span>"
                + "<span>GIÁ &amp; TỒN</span><span>HIỂN THỊ</span><span>THAO TÁC</span></div>"
                + ("".join(render_product_row(product, category) for product in group_products)
                   or "<div class='catalog-empty'>Danh mục này chưa có sản phẩm. Chọn ‘Thêm sản phẩm’ để bắt đầu.</div>")
                + "</div>"
            )
        return (
            f"<section class='catalog-group {'is-open' if opened else ''}' id='category-{category.id}'>"
            "<div class='catalog-group-head'>"
            f"<a class='catalog-group-link' href='/admin/products?category={category.id}'"
            f" aria-expanded='{'true' if opened else 'false'}'>"
            f"<span class='catalog-category-mark'>{html.escape(category.icon_emoji or '📁')}</span>"
            f"<span class='catalog-category-copy'><strong>{html.escape(category.name)}</strong>"
            f"<small>{len(group_products)} sản phẩm · {html.escape(catalog_partner_names.get(category.partner_id, 'Chủ cửa hàng'))}</small></span>"
            f"<span class='badge {'badge-success' if category.is_active else 'badge-neutral'}'>"
            f"{'Đang hiện' if category.is_active else 'Đã tắt'}</span>"
            f"{'' if opened else '<span class=catalog-chevron aria-hidden=true>›</span>'}</a>"
            + (f"<div class='catalog-group-actions'>{category_controls}</div>" if category_controls else "")
            + f"</div>{content}</section>"
        )

    category_filter = (
        requested_category_id
        if products_view and any(category.id == requested_category_id for category in categories)
        else None
    )
    if category_filter is not None:
        shown_categories = [category for category in categories if category.id == category_filter]
    elif products_view:  # all products: skip empty groups, they are only noise here
        shown_categories = [c for c in categories if c.id in category_ids_with_products]
    else:
        shown_categories = categories
    category_groups = "".join(render_category_group(category) for category in shown_categories) or (
        "<div class='catalog-empty'>"
        + ("Chưa có sản phẩm. Chọn ‘Thêm sản phẩm’ để bắt đầu." if products_view
           else "Chưa có danh mục. Hãy tạo danh mục đầu tiên.")
        + "</div>"
    )
    notices = (
        (f'<div class="notice">{html.escape(notice)}</div>' if notice else "")
        + (f'<div class="notice notice-error">{html.escape(error)}</div>' if error else "")
    )
    if not products_view:
        body = f"""
    <section class="page-head"><div><h1>Danh mục</h1>
      <p>Đổi thứ tự, bật/tắt hoặc sửa danh mục. Bấm vào một danh mục để xem sản phẩm của nó.</p></div>
      <div class="actions"><a class="btn" href="/admin/products">Xem tất cả sản phẩm</a>
        <button class="btn btn-primary" type="button"
        onclick="document.getElementById('category-dialog').showModal()">{icon("plus", 18)} Thêm danh mục</button></div></section>
    {notices}
    <div class="catalog-groups">{category_groups}</div>
    {_category_dialog_html()}"""
        return HTMLResponse(render_admin_page("Danh mục", body, "catalog"))
    filter_options = "<option value=''>Tất cả danh mục</option>" + "".join(
        f"<option value='{category.id}' {'selected' if category.id == category_filter else ''}>"
        f"{html.escape(category.icon_emoji or '📁')} {html.escape(category.name)}</option>"
        for category in categories
    )
    body = f"""
    <section class="page-head"><div><h1>Sản phẩm</h1>
      <p>Tất cả sản phẩm theo danh mục: đổi thứ tự, ẩn/hiện khỏi bot, sửa hoặc nhập kho.</p></div>
      <div class="actions"><a class="btn" href="/admin/catalog">Quản lý danh mục</a>
        <a class="btn btn-primary" href="#add-product">{icon("plus", 18)} Thêm sản phẩm</a></div></section>
    {notices}
    <section class="surface"><header class="surface-head filter-head">
      <form class="filters" method="get" action="/admin/products">
        <div class="field"><label for="product-filter-category">Danh mục</label>
          <select id="product-filter-category" name="category" onchange="this.form.submit()">{filter_options}</select></div>
        <button class="btn" type="submit">Lọc</button></form></header></section>
    <div class="catalog-groups section-gap">{category_groups}</div>
    <section class="form-panel section-gap" id="add-product"><h2>Thêm sản phẩm</h2>
      <p>Bot tự báo khách khi sản phẩm mới có thể mua: dịch vụ đang nhận đơn báo ngay;
      sản phẩm giao từ kho báo sau lần nhập hàng đầu tiên.</p>
      <form class="form-grid" method="post" action="/admin/products" enctype="multipart/form-data">
        <div class="field"><label for="product-category">Danh mục</label>
          <select id="product-category" name="category_id" required>{category_options}</select></div>
        <div class="field"><label for="product-name">Tên sản phẩm</label>
          <input id="product-name" name="name" placeholder="Tên hiển thị cho khách" required></div>
        {catalog_emoji_field("product-icon", None)}
        {custom_emoji_field("product-custom-emoji", None)}
        <div class="field field-full"><label for="product-description">Mô tả</label>
          <textarea id="product-description" name="description"
            placeholder="💎 Quyền lợi&#10;⏳ Thời hạn&#10;🛡️ Bảo hành và lưu ý"></textarea>
          <span class="field-hint">Có thể gõ hoặc dán emoji trực tiếp trong từng dòng mô tả.</span></div>
        <div class="field field-full"><label for="product-image">Ảnh sản phẩm</label>
          <input id="product-image" type="file" name="image" accept="image/jpeg,image/png">
          <span class="field-hint">JPG hoặc PNG, tối đa 2 MB. Bot sẽ gửi ảnh khi khách xem sản phẩm.</span></div>
        <div class="field field-full"><label for="post-purchase-note">
          Hướng dẫn sau khi mua (không bắt buộc)</label>
          <textarea id="post-purchase-note" name="post_purchase_note" maxlength="2000"
            placeholder="Ví dụ: Đổi mật khẩu ngay sau khi nhận. Không thay đổi email khôi phục trong 24 giờ đầu."></textarea>
          <span class="field-hint">Chỉ gửi sau khi bot giao tài khoản; khách chưa mua sẽ không thấy.</span></div>
        <div class="field field-full"><label for="customer-info-prompt">
          Yêu cầu khách gửi thông tin sau khi thanh toán (chỉ Order dịch vụ)</label>
          <textarea id="customer-info-prompt" name="customer_info_prompt" maxlength="1000"
            placeholder="Ví dụ: Vui lòng nhập email để admin thêm bạn vào team:"></textarea>
          <span class="field-hint">Để trống nếu không cần. Có chữ “email” thì bot chỉ nhận email hợp lệ. Thông tin khách gửi hiện trong trang đơn.</span></div>
        <div class="field"><label for="otp-service">Mã dịch vụ OTP</label>
          <input id="otp-service" name="otp_service_id" inputmode="numeric" maxlength="10">
          <span class="field-hint">Chỉ cho Order dịch vụ. Có mã thì sau thanh toán bot tự thuê số ở nguồn Kiểu OTP, gửi số và mã cho khách; không có mã về thì hoàn ví. Xem mã ở trang Nguồn API.</span></div>
        <div class="field"><label for="product-price">Giá bán (VND)</label>
          <input id="product-price" type="number" name="price_vnd" min="0" placeholder="49000" required></div>
        <div class="field"><label for="product-cost">Giá nhập mặc định (VND)</label>
          <input id="product-cost" type="number" name="cost_price_vnd" min="0" value="0" required></div>
        <div class="field"><label for="product-type">Hình thức xử lý</label>
          <select id="product-type" name="product_type"><option value="AUTO_STOCK">Giao tự động từ kho</option>
            <option value="MANUAL_SERVICE">Order dịch vụ · xử lý thủ công</option>
            <option value="API_ACCOUNT">Lấy tài khoản qua API · giao tự động</option></select></div>
        <div class="field field-full" id="external-account-setting" hidden>
          <label for="external-account-url">Link API tài khoản</label>
          <input id="external-account-url" name="external_account_url" type="url" autocomplete="off"
            placeholder="https://…">
          <span class="field-hint">Link được mã hóa. Sản phẩm sẽ lưu thành bản nháp; nhập giá và thời hạn rồi mới mở bán.</span></div>
        <div class="field"><label for="product-duration">Thời hạn thuê (ngày)</label>
          <input id="product-duration" type="number" name="duration_days" min="0" placeholder="Nhập sau nếu chưa rõ"></div>
        <div class="field"><label for="warranty-days">Bảo hành (ngày)</label>
          <input id="warranty-days" type="number" name="warranty_days" min="0" value="0"></div>
        <label class="switch-row switch-slider field-full"><input type="checkbox" name="is_pinned" value="true">
          <span class="switch-track" aria-hidden="true"></span><span class="switch-copy"><strong>⭐ Luôn ở trên cùng</strong><small>Ưu tiên ở trang chủ và trong danh mục; vẫn giữ thứ tự đã sắp xếp giữa các sản phẩm ghim.</small></span></label>
        <label class="switch-row switch-slider field-full"><input type="checkbox" name="show_on_shop_home" value="true">
          <span class="switch-track" aria-hidden="true"></span><span class="switch-copy"><strong>Hiện ngoài trang chủ bot</strong><small>Khách thấy sản phẩm ngay khi mở cửa hàng.</small></span></label>
        <label class="switch-row switch-slider field-full"><input type="checkbox" name="show_stock_stats" value="true" checked>
          <span class="switch-track" aria-hidden="true"></span><span class="switch-copy"><strong>Hiện số còn và đã bán trên bot</strong>
          <small>Đã bán chỉ tính đơn đã giao. Tắt để ẩn dòng thống kê trong chi tiết sản phẩm.</small></span></label>
        <div class="field-hint field-full" id="automatic-stock-note">
          Sản phẩm giao tự động hết kho vẫn hiển thị trên Telegram với trạng thái Hết hàng.
          Chỉ trạng thái Tạm ẩn mới loại sản phẩm khỏi danh sách.
        </div>
        <label class="switch-row switch-slider field-full" id="manual-order-setting" hidden>
          <input type="checkbox" name="is_available" value="true" checked>
          <span class="switch-track" aria-hidden="true"></span><span class="switch-copy"><strong>Nhận đơn dịch vụ</strong><small>Tắt khi bạn tạm thời không thể xử lý thêm đơn thủ công.</small></span></label>
        <div class="form-actions"><button class="btn btn-primary" type="submit">
          {icon("plus", 18)} Thêm và mở bán</button></div>
      </form></section>
    <script>
      (() => {{
        const productType = document.getElementById('product-type');
        const manualSetting = document.getElementById('manual-order-setting');
        const automaticNote = document.getElementById('automatic-stock-note');
        const externalSetting = document.getElementById('external-account-setting');
        const syncProductType = () => {{
          const isManual = productType.value !== 'AUTO_STOCK';
          manualSetting.hidden = !isManual;
          automaticNote.hidden = isManual;
          externalSetting.hidden = productType.value !== 'API_ACCOUNT';
        }};
        productType.addEventListener('change', syncProductType); syncProductType();
      }})();
    </script>
    """
    return HTMLResponse(render_admin_page("Sản phẩm", body, "products"))


def _category_dialog_html() -> str:
    return f"""
    <dialog class="modal" id="category-dialog"><header class="modal-head"><div><h2>Thêm danh mục</h2>
      <p>Sản phẩm thuộc danh mục Tài khoản sẽ hiện thẳng tại /start.</p></div>
      <button class="modal-close" type="button" aria-label="Đóng"
        onclick="this.closest('dialog').close()">×</button></header>
      <div class="modal-body"><form class="form-grid" method="post" action="/admin/categories" enctype="multipart/form-data">
        <div class="field field-full"><label for="category-name">Tên danh mục</label>
          <input id="category-name" name="name" placeholder="Ví dụ: Tài khoản AI" required></div>
        {catalog_emoji_field("category-icon", None, category=True)}
        {custom_emoji_field("category-custom-emoji", None)}
        <div class="field field-full"><label for="category-image">Ảnh bìa danh mục (không bắt buộc)</label>
          <input id="category-image" type="file" name="image" accept="image/jpeg,image/png">
          <span class="field-hint">JPG hoặc PNG, tối đa 2 MB. Bot gửi ảnh khi khách mở danh mục.</span></div>
        <input id="category-slug" type="hidden" name="slug">
        <div class="slug-preview">Đường dẫn sẽ tạo: <strong id="slug-preview">danh-muc-moi</strong></div>
        <div class="form-actions"><button class="btn" type="button"
          onclick="this.closest('dialog').close()">Hủy</button>
          <button class="btn btn-primary" type="submit">{icon("plus", 18)} Tạo danh mục</button></div>
      </form></div></dialog>
    <script>
      (() => {{
        const nameInput = document.getElementById('category-name');
        const slugInput = document.getElementById('category-slug');
        const preview = document.getElementById('slug-preview');
        const makeSlug = (value) => value.toLocaleLowerCase('vi')
          .replace(/đ/g, 'd').normalize('NFD').replace(/[\u0300-\u036f]/g, '')
          .replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'danh-muc-moi';
        const syncSlug = () => {{ slugInput.value = makeSlug(nameInput.value);
          preview.textContent = slugInput.value; }};
        nameInput.addEventListener('input', syncSlug); syncSlug();
      }})();
    </script>
    """


@router.post("/categories")
async def create_category(
    _: Annotated[str, Depends(require_admin)],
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


@router.post("/categories/{category_id}/move")
async def move_category(
    category_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    direction: Annotated[Literal["up", "down"], Form()],
) -> RedirectResponse:
    store = await get_or_create_default_store(session)
    categories = list(
        await session.scalars(
            select(Category)
            .where(Category.store_id == store.id, Category.partner_id.is_(None))
            .order_by(Category.sort_order, Category.name, Category.id)
            .with_for_update()
        )
    )
    position = next((i for i, item in enumerate(categories) if item.id == category_id), None)
    if position is None:
        raise HTTPException(404, "Không tìm thấy danh mục")
    neighbor = position + (-1 if direction == "up" else 1)
    if 0 <= neighbor < len(categories):
        categories[position], categories[neighbor] = categories[neighbor], categories[position]
        for index, item in enumerate(categories):
            item.sort_order = index
        session.add(
            AuditLog(
                actor=admin,
                action="CATEGORY_REORDERED",
                entity_type="category",
                entity_id=category_id,
                details={"direction": direction},
            )
        )
        await session.commit()
    return RedirectResponse(
        f"/admin/catalog?category={category_id}#category-{category_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/categories/{category_id}/toggle")
async def toggle_category(
    category_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/categories/{category_id}/edit", response_class=HTMLResponse)
async def edit_category_form(
    category_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    category = await session.get(Category, category_id)
    if category is None:
        raise HTTPException(404, "Không tìm thấy danh mục")
    body = f"""
    <section class="page-head compact-head"><div><a class="back-link" href="/admin/catalog?category={category.id}#category-{category.id}">← Danh mục</a>
      <h1>Sửa danh mục</h1><p>Slug hiện tại: /{html.escape(category.slug)}</p></div></section>
    <section class="form-panel" style="max-width:620px"><form class="form-grid" method="post" enctype="multipart/form-data"
      action="/admin/categories/{category.id}/edit"><div class="field field-full">
      <label for="edit-category-name">Tên danh mục</label><input id="edit-category-name" name="name"
        value="{html.escape(category.name)}" maxlength="255" required></div>
      {catalog_emoji_field("edit-category-icon", category.icon_emoji, category=True)}
      {custom_emoji_field("edit-category-custom-emoji", category.custom_emoji_id)}
      <div class="field field-full"><label for="edit-category-image">Ảnh bìa danh mục (không bắt buộc)</label>
        {f'<img class="product-image-preview" src="/admin/categories/{category.id}/image" alt="Ảnh bìa hiện tại">' if category.image_data else ""}
        <input id="edit-category-image" type="file" name="image" accept="image/jpeg,image/png">
        <span class="field-hint">JPG hoặc PNG, tối đa 2 MB. Để trống nếu giữ ảnh hiện tại.</span>
        {"<label class='field-hint'><input type='checkbox' name='remove_image' value='true'> Xóa ảnh hiện tại</label>" if category.image_data else ""}
      </div>
      <div class="form-actions"><button class="btn btn-primary" type="submit">Lưu danh mục</button></div>
    </form></section>
    {f'''<section class="form-panel section-gap" style="max-width:620px"><h2>Xóa danh mục</h2>
      <p>Chỉ xóa được khi danh mục không còn sản phẩm.</p>
      <form method="post" action="/admin/categories/{category.id}/delete"
        onsubmit="return confirm('Xóa danh mục trống này?')">
        <button class="btn btn-danger" type="submit">Xóa danh mục</button></form></section>'''
      if category.slug != 'tai-khoan' else ''}
    """
    return HTMLResponse(render_admin_page("Sửa danh mục", body, "catalog"))


@router.post("/categories/{category_id}/edit")
async def update_category(
    category_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/categories/{category_id}/image")
async def category_image(
    category_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    category = await session.get(Category, category_id)
    if category is None or not category.image_data or not category.image_mime:
        raise HTTPException(404, "Không tìm thấy ảnh danh mục")
    return Response(
        category.image_data,
        media_type=category.image_mime,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/categories/{category_id}/delete")
async def delete_category(
    category_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/products")
async def create_product(
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    category_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    custom_emoji_id: Annotated[str, Form(max_length=32)] = "",
    description: Annotated[str, Form(max_length=5000)] = "",
    image: Annotated[UploadFile | None, File()] = None,
    post_purchase_note: Annotated[str, Form(max_length=2000)] = "",
    customer_info_prompt: Annotated[str, Form(max_length=1000)] = "",
    otp_service_id: Annotated[str, Form(max_length=10)] = "",
    price_vnd: Annotated[int, Form(ge=0)] = 0,
    cost_price_vnd: Annotated[int, Form(ge=0)] = 0,
    product_type: Annotated[ProductType, Form()] = ProductType.AUTO_STOCK,
    warranty_days: Annotated[int, Form(ge=0)] = 0,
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
        otp_service_id=otp_service_or_400(otp_service_id, product_type),
        price_vnd=price_vnd,
        cost_price_vnd=cost_price_vnd,
        product_type=product_type,
        warranty_days=warranty_days,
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


@router.post("/products/{product_id}/move")
async def move_product(
    product_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    direction: Annotated[Literal["up", "down"], Form()],
) -> RedirectResponse:
    store = await get_or_create_default_store(session)
    product = await session.get(Product, product_id)
    if product is None or product.partner_id is not None or product.store_id != store.id:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    products = list(
        await session.scalars(
            select(Product)
            .where(
                Product.store_id == store.id,
                Product.partner_id.is_(None),
                Product.category_id == product.category_id,
            )
            .order_by(Product.sort_order, Product.name, Product.id)
            .with_for_update()
        )
    )
    position = next(i for i, item in enumerate(products) if item.id == product_id)
    neighbor = position + (-1 if direction == "up" else 1)
    if 0 <= neighbor < len(products):
        products[position], products[neighbor] = products[neighbor], products[position]
        for index, item in enumerate(products):
            item.sort_order = index
        session.add(
            AuditLog(
                actor=admin,
                action="PRODUCT_REORDERED",
                entity_type="product",
                entity_id=product_id,
                details={"direction": direction},
            )
        )
        await session.commit()
    return RedirectResponse(
        f"/admin/products#category-{product.category_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/products/{product_id}/toggle")
async def toggle_product(
    product_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/products/{product_id}/image")
async def product_image(
    product_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    product = await session.get(Product, product_id)
    if product is None or not product.image_data or not product.image_mime:
        raise HTTPException(404, "Sản phẩm chưa có ảnh")
    return Response(
        product.image_data,
        media_type=product.image_mime,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/products/{product_id}/guide-image")
async def product_guide_image(
    product_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    product = await session.get(Product, product_id)
    if product is None or not product.post_purchase_image_data or not product.post_purchase_image_mime:
        raise HTTPException(404, "Sản phẩm chưa có ảnh hướng dẫn")
    return Response(
        product.post_purchase_image_data,
        media_type=product.post_purchase_image_mime,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/products/{product_id}/edit", response_class=HTMLResponse)
async def edit_product_form(
    product_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    error: Annotated[str, Query(max_length=250)] = "",
) -> HTMLResponse:
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    categories = list(
        await session.scalars(
            select(Category)
            .where(
                Category.partner_id == product.partner_id
                if product.partner_id is not None
                else Category.partner_id.is_(None)
            )
            .order_by(Category.sort_order, Category.name)
        )
    )
    options = "".join(
        f"<option value='{category.id}'{' selected' if category.id == product.category_id else ''}>"
        f"{html.escape(category.icon_emoji or '📁')} {html.escape(category.name)}</option>"
        for category in categories
    )
    availability_control = (
        "<div class='field-hint field-full'>Tình trạng bán được tự động tính theo số lượng "
        "trong kho. Hết dữ liệu giao hàng thì bot sẽ hiện hết hàng.</div>"
        if product.product_type == ProductType.AUTO_STOCK
        else f"""<label class='switch-row switch-slider field-full'><input type='checkbox' name='is_available'
        value='true' {"checked" if product.is_available else ""}><span class='switch-track' aria-hidden='true'></span><span class='switch-copy'><strong>Nhận đơn</strong>
        <small>Tắt để tạm ngưng nhận đơn mới.</small></span></label>"""
    )
    # Python 3.11 forbids backslashes inside f-string expressions, so build this outside.
    server_error_json = json.dumps(error, ensure_ascii=False).replace("<", "\\u003c") if error else "null"
    body = f"""
    <section class="page-head compact-head"><div><a class="back-link" href="/admin/products">← Sản phẩm</a>
      <h1>Sửa sản phẩm</h1><p>Cập nhật thông tin đang hiển thị trên Telegram.</p></div></section>
    <section class="form-panel" style="max-width:820px"><form class="form-grid" id="edit-product-form"
      method="post" enctype="multipart/form-data" action="/admin/products/{product.id}/edit"
      data-api-account="{'true' if product.product_type == ProductType.API_ACCOUNT else 'false'}"
      data-source-saved="{'true' if product.external_account_url_encrypted else 'false'}">
      <div class="field"><label for="edit-product-category">Danh mục</label>
        <select id="edit-product-category" name="category_id">{options}</select></div>
      <div class="field"><label for="edit-product-name">Tên sản phẩm</label>
        <input id="edit-product-name" name="name" value="{html.escape(product.name)}" required></div>
      {catalog_emoji_field("edit-product-icon", product.icon_emoji)}
      {custom_emoji_field("edit-product-custom-emoji", product.custom_emoji_id)}
      <div class="field field-full"><label for="edit-product-description">Mô tả</label>
        <textarea id="edit-product-description" name="description">{html.escape(product.description)}</textarea>
        <span class="field-hint">Emoji trong mô tả được giữ nguyên khi bot hiển thị.</span></div>
      <div class="field field-full"><label for="edit-product-image">Ảnh sản phẩm</label>
        {f'<img class="product-image-preview" src="/admin/products/{product.id}/image" alt="Ảnh hiện tại của sản phẩm">' if product.image_data else ""}
        <input id="edit-product-image" type="file" name="image" accept="image/jpeg,image/png">
        <span class="field-hint">JPG hoặc PNG, tối đa 2 MB. Để trống nếu giữ ảnh hiện tại.</span>
        {"<label class='field-hint'><input type='checkbox' name='remove_image' value='true'> Xóa ảnh hiện tại</label>" if product.image_data else ""}
      </div>
      <div class="field field-full"><label for="edit-post-purchase-note">
        Hướng dẫn sau khi mua (không bắt buộc)</label>
        <textarea id="edit-post-purchase-note" name="post_purchase_note" maxlength="2000"
          placeholder="Ví dụ: Đổi mật khẩu ngay sau khi nhận. Không thay đổi email khôi phục trong 24 giờ đầu.">{html.escape(product.post_purchase_note)}</textarea>
        <span class="field-hint">Nội dung này đi kèm tài khoản khi giao hàng và không hiển thị trước khi mua.</span></div>
      <div class="field field-full"><label for="edit-post-purchase-image">
        Ảnh hướng dẫn sau khi mua (không bắt buộc)</label>
        {f'<img class="product-image-preview" src="/admin/products/{product.id}/guide-image" alt="Ảnh hướng dẫn hiện tại">' if product.post_purchase_image_data else ""}
        <input id="edit-post-purchase-image" type="file" name="post_purchase_image" accept="image/jpeg,image/png">
        <span class="field-hint">JPG hoặc PNG, tối đa 2 MB. Bot gửi ảnh này ngay sau tin giao hàng; khách chưa mua không thấy.</span>
        {"<label class='field-hint'><input type='checkbox' name='remove_post_purchase_image' value='true'> Xóa ảnh hướng dẫn</label>" if product.post_purchase_image_data else ""}
      </div>
      <div class="field field-full"><label for="edit-customer-info-prompt">
        Yêu cầu khách gửi thông tin sau khi thanh toán (chỉ Order dịch vụ)</label>
        <textarea id="edit-customer-info-prompt" name="customer_info_prompt" maxlength="1000"
          placeholder="Ví dụ: Vui lòng nhập email để admin thêm bạn vào team:">{html.escape(product.customer_info_prompt or "")}</textarea>
        <span class="field-hint">Để trống nếu không cần. Có chữ “email” thì bot chỉ nhận email hợp lệ. Thông tin khách gửi hiện trong trang đơn.</span></div>
      <div class="field"><label for="edit-otp-service">Mã dịch vụ OTP</label>
        <input id="edit-otp-service" name="otp_service_id" inputmode="numeric" maxlength="10" value="{product.otp_service_id or ''}">
        <span class="field-hint">Chỉ cho Order dịch vụ. Có mã thì sau thanh toán bot tự thuê số ở nguồn Kiểu OTP, gửi số và mã cho khách; không có mã về thì hoàn ví. Xem mã ở trang Nguồn API.</span></div>
      <div class="field"><label for="edit-product-price">Giá bán (VND)</label>
        <input id="edit-product-price" type="number" name="price_vnd" min="0" value="{product.price_vnd}" required></div>
      <div class="field"><label for="edit-product-cost">Giá nhập mặc định (VND)</label>
        <input id="edit-product-cost" type="number" name="cost_price_vnd" min="0"
        value="{product.cost_price_vnd}" required></div>
      {f'''<div class="field"><label for="edit-product-type">Hình thức xử lý</label>
        <select id="edit-product-type" name="product_type">
        <option value="AUTO_STOCK"{" selected" if product.product_type == ProductType.AUTO_STOCK else ""}>Giao tự động từ kho</option>
        <option value="MANUAL_SERVICE"{" selected" if product.product_type == ProductType.MANUAL_SERVICE else ""}>Order dịch vụ · xử lý thủ công</option></select>
        <span class="field-hint">Đổi sang Order dịch vụ khi bạn tự giao tay. Cần tắt tự mua và hết kho trước; liên kết nguồn vẫn giữ để tự theo giá.</span></div>''' if product.product_type != ProductType.API_ACCOUNT else ''}
      <div class="field"><label for="edit-product-status">Trạng thái</label><select id="edit-product-status" name="product_status">
        <option value="ACTIVE"{" selected" if product.status == ProductStatus.ACTIVE else ""}>Đang bán</option>
        <option value="HIDDEN"{" selected" if product.status == ProductStatus.HIDDEN else ""}>Tạm ẩn</option>
        <option value="DRAFT"{" selected" if product.status == ProductStatus.DRAFT else ""}>Bản nháp</option></select>
        <span class="field-hint">Đang bán vẫn hiện khi hết hàng; Tạm ẩn mới không hiện trên Telegram.</span></div>
      <div class="field"><label for="edit-warranty-days">Bảo hành (ngày)</label>
        <input id="edit-warranty-days" type="number" name="warranty_days" min="0" value="{product.warranty_days}"></div>
      <div class="field"><label for="edit-duration-days">Thời hạn thuê (ngày)</label>
        <input id="edit-duration-days" type="number" name="duration_days" min="0"
          value="{product.duration_days if product.duration_days is not None else ''}"></div>
      {f'''<div class="field field-full"><label for="edit-external-account-url">Link API tài khoản</label>
        <input id="edit-external-account-url" type="url" name="external_account_url" autocomplete="off"
          placeholder="Dán link mới nếu muốn thay">
        <span class="field-hint">{'Đã lưu link nguồn. ' if product.external_account_url_encrypted else 'Chưa có link nguồn. '}Link được mã hóa và không hiển thị lại. Chỉ mở bán khi đã nhập giá và thời hạn thuê.</span></div>''' if product.product_type == ProductType.API_ACCOUNT else ''}
      <label class="switch-row switch-slider field-full"><input type="checkbox" name="is_pinned" value="true"
        {"checked" if product.is_pinned else ""}>
        <span class="switch-track" aria-hidden="true"></span><span class="switch-copy"><strong>⭐ Luôn ở trên cùng</strong><small>Ưu tiên tại trang chủ và trong danh mục.</small></span></label>
      <label class="switch-row switch-slider field-full"><input type="checkbox" name="show_on_shop_home" value="true"
        {"checked" if product.show_on_shop_home else ""}>
        <span class="switch-track" aria-hidden="true"></span><span class="switch-copy"><strong>Hiện ngoài trang chủ bot</strong><small>Khách thấy sản phẩm ngay khi mở cửa hàng.</small></span></label>
      <label class="switch-row switch-slider field-full"><input type="checkbox" name="show_stock_stats" value="true"
        {"checked" if product.show_stock_stats else ""}>
        <span class="switch-track" aria-hidden="true"></span><span class="switch-copy"><strong>Hiện số còn và đã bán trên bot</strong>
        <small>Đã bán chỉ tính đơn đã giao. Tắt để ẩn dòng thống kê trong chi tiết sản phẩm.</small></span></label>
      {availability_control}
      <div class="form-actions"><button class="btn btn-primary" type="submit">Lưu sản phẩm</button></div>
    </form></section>
    <section class="form-panel section-gap" style="max-width:760px"><h2>Xóa sản phẩm</h2>
      <p>Sản phẩm đã có đơn hoặc dữ liệu kho sẽ được lưu trữ để giữ lịch sử.</p>
      <form method="post" action="/admin/products/{product.id}/delete"
        onsubmit="return confirm('Xóa sản phẩm khỏi cửa hàng?')">
        <button class="btn btn-danger" type="submit">Xóa hoặc lưu trữ sản phẩm</button></form></section>
    <dialog class="modal" id="product-validation-dialog" aria-labelledby="product-validation-title">
      <header class="modal-head"><div><h2 id="product-validation-title">Chưa thể mở bán</h2>
      <p>Kiểm tra thông tin sản phẩm rồi lưu lại.</p></div>
      <button class="modal-close" type="button" aria-label="Đóng thông báo"
        onclick="this.closest('dialog').close()">×</button></header>
      <div class="modal-body"><p id="product-validation-message"></p>
      <div class="form-actions"><button class="btn btn-primary" type="button"
        onclick="this.closest('dialog').close()">Đã hiểu</button></div></div></dialog>
    <script>
      (() => {{
        const form = document.getElementById('edit-product-form');
        const dialog = document.getElementById('product-validation-dialog');
        const message = document.getElementById('product-validation-message');
        const showError = (text) => {{ message.textContent = text; dialog.showModal(); }};
        const serverError = {server_error_json};
        if (serverError) showError(serverError);
        form.addEventListener('submit', (event) => {{
          if (form.dataset.apiAccount !== 'true' || form.elements.product_status.value !== 'ACTIVE') return;
          const price = Number(form.elements.price_vnd.value);
          const duration = Number(form.elements.duration_days.value);
          const sourceSaved = form.dataset.sourceSaved === 'true';
          const sourceUrl = form.elements.external_account_url.value.trim();
          let errorText = '';
          if (!Number.isFinite(price) || price <= 0) errorText = 'Nhập giá bán lớn hơn 0đ trước khi mở bán.';
          else if (!Number.isInteger(duration) || duration <= 0) errorText = 'Nhập thời hạn thuê (số ngày) trước khi mở bán.';
          else if (!sourceSaved && !sourceUrl) errorText = 'Thêm link API tài khoản trước khi mở bán.';
          if (errorText) {{ event.preventDefault(); showError(errorText); }}
        }});
      }})();
    </script>
    """
    return HTMLResponse(render_admin_page("Sửa sản phẩm", body, "products"))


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


@router.post("/products/{product_id}/edit")
async def update_product(
    product_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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
    otp_service_id: Annotated[str, Form(max_length=10)] = "",
    price_vnd: Annotated[int, Form(ge=0)] = 0,
    cost_price_vnd: Annotated[int, Form(ge=0)] = 0,
    product_status: Annotated[ProductStatus, Form()] = ProductStatus.DRAFT,
    warranty_days: Annotated[int, Form(ge=0)] = 0,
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
    product.otp_service_id = otp_service_or_400(otp_service_id, product.product_type)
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


@router.post("/products/{product_id}/delete")
async def delete_product(
    product_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/products/{product_id}/inventory", response_class=HTMLResponse)
async def inventory_form(
    product_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    error: Annotated[str, Query(max_length=200)] = "",
    notice: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    links = list(
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id)
        )
    )
    link_connections = {
        c.id: c
        for c in await session.scalars(
            select(SupplierConnection).where(
                SupplierConnection.id.in_([m.supplier_id for m in links])
            )
        )
    }
    mapping = lead_by_product(links, link_connections).get(product.id)
    connection = link_connections.get(mapping.supplier_id) if mapping else None
    source_mode = bool(
        mapping and mapping.is_enabled and connection and connection.is_enabled
        and connection.api_key_encrypted
    )
    source_panel = ""
    if mapping:
        state = supplier_stock_state(mapping, connection)
        provider = connection.provider_code.lower() if connection else "custom"
        source_panel = (
            "<section class='surface section-gap'><div class='surface-body'>"
            "<h2>Nguồn hàng API</h2>"
            f"<p>Tồn nguồn ghi nhận: <strong>{mapping.supplier_stock}</strong> · "
            f"Có thể bán qua nguồn: <strong>{state.purchasable}</strong> · "
            f"{html.escape(state.reason)}.</p>"
            f"<a class='btn' href='/admin/suppliers?provider={provider}'>Quản lý nguồn API</a>"
            "</div></section>"
        )
    inventory_items = list(
        await session.scalars(
            select(InventoryItem)
            .where(
                InventoryItem.product_id == product.id,
                InventoryItem.status != InventoryStatus.SOLD,
            )
            .order_by(InventoryItem.created_at.desc())
            .limit(200)
        )
    )
    inventory_status_labels = {
        InventoryStatus.AVAILABLE: ("Có thể giao", "badge-success"),
        InventoryStatus.RESERVED: ("Đang giữ", "badge-warning"),
        InventoryStatus.SOLD: ("Đã bán", "badge-neutral"),
        InventoryStatus.DISABLED: ("Đã khóa", "badge-warning"),
    }

    def inventory_preview(item: InventoryItem) -> str:
        try:
            value = decrypt_secret(item.encrypted_payload)
        except Exception:
            return "Không thể giải mã"
        if len(value) <= 8:
            return value[:2] + "••••"
        return value[:4] + "••••" + value[-4:]

    inventory_rows = (
        "".join(
            f"<tr><td><input class='table-check inventory-check' type='checkbox' "
            f"name='inventory_ids' value='{item.id}' aria-label='Chọn mục kho {str(item.id)[:8]}'></td>"
            f"<td><code>{html.escape(inventory_preview(item))}</code>"
            f"<span class='subtle' style='display:block'>Mã {str(item.id)[:8]}</span></td>"
            f"<td>{format_vnd(item.cost_vnd or 0)}</td>"
            f"<td><span class='badge {inventory_status_labels[item.status][1]}'>"
            f"{inventory_status_labels[item.status][0]}</span></td>"
            f"<td>{format_datetime(item.created_at)}</td><td><div class='row-actions'>"
            f"""{"<a class='table-action' href='/admin/inventory/" + str(item.id) + "/edit'>Xem / sửa</a>" if item.status in (InventoryStatus.AVAILABLE, InventoryStatus.DISABLED) else "<span class='subtle'>Đã khóa theo đơn</span>"}"""
            f"""{"<button class='text-danger' type='submit' formaction='/admin/inventory/" + str(item.id) + "/delete' onclick='return confirm(&quot;Xóa mục kho này?&quot;)'>Xóa</button>" if item.status in (InventoryStatus.AVAILABLE, InventoryStatus.DISABLED) else ''}"""
            f"</div></td></tr>"
            for item in inventory_items
        )
        or "<tr><td colspan='6' class='empty'>Chưa có tài khoản hoặc mã giao hàng nào trong kho này.</td></tr>"
    )
    body = f"""
    <section class="page-head"><div><h1>Nhập kho</h1>
      <p>Kho tự nhập của <strong>{html.escape(product.name)}</strong>.</p></div>
      <a class="btn" href="/admin/inventory">Quay lại kho hàng</a></section>
    {source_panel}
    {f'<div class="form-panel" style="max-width:900px"><img class="product-image-preview" src="/admin/products/{product.id}/image" alt="Ảnh sản phẩm"><p>Ảnh này dùng chung cho sản phẩm; mỗi dòng nhập kho là một tài khoản hoặc mã giao hàng riêng.</p></div>' if product.image_data else ""}
    {f'<div class="notice notice-error">{html.escape(error)}</div>' if error else ""}
    {f'<div class="notice">{html.escape(notice)}</div>' if notice else ""}
    <section class="form-panel" style="max-width:900px"><h2>Nhập thêm dữ liệu kho tự nhập</h2>
      <p>{'Nguồn API đang dùng cho sản phẩm này. Dữ liệu nhập tay sẽ không được bot giao; hãy tắt tự mua tại trang Nguồn hàng API trước khi nhập kho.' if source_mode else 'Mỗi dòng là một tài khoản hoặc mã giao hàng. Nội dung được mã hóa trước khi lưu; hàng mới sẽ được thông báo cho khách đang bật nhận tin.'}</p>
      <form class="form-grid" method="post" action="/admin/products/{product.id}/inventory">
        <div class="field"><label for="inventory-cost">Giá nhập của lô này</label>
          <input id="inventory-cost" type="number" name="cost_vnd" min="0"
          value="{product.cost_price_vnd}" required></div>
        <div class="field field-full"><label for="payloads">Tài khoản / mã giao hàng</label>
          <textarea id="payloads" name="payloads" rows="12"
            placeholder="account@example.com | password&#10;license-key-02" required></textarea></div>
        <div class="form-actions"><button class="btn btn-primary" type="submit" {'disabled' if source_mode else ''}>
          {icon("upload", 18)} Mã hóa và nhập kho</button></div>
      </form></section>
    <section class="surface section-gap"><header class="surface-head"><div><h2>Dữ liệu đã nhập</h2>
      <p>{len(inventory_items)} tài khoản chưa bán · hàng đã giao có trong danh sách đã bán</p></div>
      <div class="actions"><a class="btn" href="/admin/inventory/items?product_id={product.id}&status=SOLD">Đã bán</a>
      <a class="btn" href="/admin/inventory/items?product_id={product.id}">Mở trang quản lý đầy đủ</a></div></header>
      <form method="post" action="/admin/inventory/items/bulk-delete" class="inventory-bulk-form">
      <input type="hidden" name="return_product_id" value="{product.id}">
      <div class="bulk-bar"><label><input class="inventory-select-all" type="checkbox"> Chọn tất cả trên trang</label>
      <div class="actions"><span class="subtle inventory-selection-count">Chưa chọn mục nào</span>
      <button class="btn btn-danger inventory-delete-selected" type="submit" disabled
        onclick="return confirm('Xóa các mục kho đã chọn? Mục đang giữ đơn sẽ được bỏ qua.')">Xóa mục đã chọn</button></div></div>
      <div class="table-wrap"><table><thead><tr><th><span class="subtle">Chọn</span></th><th>Dữ liệu</th>
      <th>Giá nhập</th><th>Trạng thái</th><th>Ngày nhập</th><th>Thao tác</th></tr></thead>
      <tbody>{inventory_rows}</tbody></table></div></form></section>
      <script>{inventory_bulk_script()}</script>
    """
    return HTMLResponse(render_admin_page("Nhập kho", body, "inventory"))


@router.post("/products/{product_id}/inventory")
async def add_inventory(
    product_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    payloads: Annotated[str, Form(min_length=1)],
    cost_vnd: Annotated[int, Form(ge=0)] = 0,
) -> RedirectResponse:
    product = await session.get(Product, product_id)
    if product is None or product.product_type != ProductType.AUTO_STOCK:
        raise HTTPException(400, "Chỉ sản phẩm AUTO_STOCK mới có kho")
    from app.services.supplier_orders import active_supplier_product

    if await active_supplier_product(session, product.id) is not None:
        raise HTTPException(
            409, "Sản phẩm đang dùng nguồn API; hãy tắt tự mua trước khi nhập kho tự quản."
        )
    lines = [line.strip() for line in payloads.splitlines() if line.strip()]
    for line in lines:
        session.add(
            InventoryItem(
                product_id=product.id,
                encrypted_payload=encrypt_secret(line),
                cost_vnd=cost_vnd,
                status=InventoryStatus.AVAILABLE,
            )
        )
    await session.flush()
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


@router.get("/inventory/{item_id}/edit", response_class=HTMLResponse)
async def edit_inventory_item_form(
    item_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    item = await session.scalar(
        select(InventoryItem)
        .options(selectinload(InventoryItem.product))
        .where(InventoryItem.id == item_id)
    )
    if item is None:
        raise HTTPException(404, "Không tìm thấy dữ liệu kho")
    if item.status not in (InventoryStatus.AVAILABLE, InventoryStatus.DISABLED):
        raise HTTPException(409, "Dữ liệu đang gắn với đơn hoặc đã bán nên không thể sửa")
    payload = decrypt_secret(item.encrypted_payload)
    body = f"""<section class='page-head'><div><a class='back-link'
      href='/admin/products/{item.product_id}/inventory'>← Kho {html.escape(item.product.name)}</a>
      <h1>Sửa dữ liệu kho</h1><p>Sửa tài khoản cũ hoặc khóa tạm mục này khỏi luồng giao tự động.</p></div></section>
      <section class='form-panel' style='max-width:760px'><form class='form-grid' method='post'
        action='/admin/inventory/{item.id}/edit'>
        <div class='field field-full'><label for='inventory-payload'>Tài khoản / mã giao hàng</label>
          <textarea id='inventory-payload' name='payload' rows='8' required>{html.escape(payload)}</textarea></div>
        <div class='field'><label for='inventory-item-cost'>Giá nhập (VND)</label>
          <input id='inventory-item-cost' type='number' name='cost_vnd' min='0' value='{item.cost_vnd or 0}' required></div>
        <div class='field'><label for='inventory-item-status'>Trạng thái</label><select id='inventory-item-status' name='item_status'>
          <option value='AVAILABLE' {"selected" if item.status == InventoryStatus.AVAILABLE else ""}>Có thể giao</option>
          <option value='DISABLED' {"selected" if item.status == InventoryStatus.DISABLED else ""}>Khóa tạm</option>
        </select></div><div class='form-actions'><button class='btn btn-primary' type='submit'>Lưu dữ liệu kho</button></div>
      </form></section>"""
    return HTMLResponse(render_admin_page("Sửa dữ liệu kho", body, "inventory"))


@router.post("/inventory/{item_id}/edit")
async def update_inventory_item(
    item_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/inventory/{item_id}/delete")
async def delete_inventory_item(
    item_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/inventory/items/bulk-delete")
async def bulk_delete_inventory_items(
    request: Request,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    form = await request.form()
    selected_ids: list[uuid.UUID] = []
    for raw_id in form.getlist("inventory_ids")[:1000]:
        try:
            selected_ids.append(uuid.UUID(str(raw_id)))
        except ValueError:
            continue
    selected_ids = list(dict.fromkeys(selected_ids))
    return_product_id = None
    try:
        if form.get("return_product_id"):
            return_product_id = uuid.UUID(str(form["return_product_id"]))
    except ValueError:
        return_product_id = None
    destination = (
        f"/admin/products/{return_product_id}/inventory"
        if return_product_id is not None
        else "/admin/inventory/items"
    )
    if not selected_ids:
        return RedirectResponse(
            destination + "?error=" + quote("Bạn chưa chọn dữ liệu kho nào."),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    items = list(
        await session.scalars(select(InventoryItem).where(InventoryItem.id.in_(selected_ids)))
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
        days = item.warranty_days_snapshot if item else None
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
        elif days is None:
            warranty_state, warranty_text, warranty_end = "unknown", "Chưa rõ", None
        elif days <= 0:
            warranty_state, warranty_text, warranty_end = "none", "Không bảo hành", None
        elif delivered_at is None:
            warranty_state, warranty_text, warranty_end = "unknown", "Chưa rõ ngày giao", None
        else:
            start = (
                delivered_at.replace(tzinfo=UTC) if delivered_at.tzinfo is None else delivered_at
            )
            warranty_end = start + timedelta(days=days)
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
        if item.warranty_days_snapshot <= 0:
            warranty_state, warranty_text, warranty_end = "none", "Không bảo hành", None
        elif delivered_at is None:
            warranty_state, warranty_text, warranty_end = "unknown", "Chưa rõ ngày giao", None
        else:
            start = delivered_at.replace(tzinfo=UTC) if delivered_at.tzinfo is None else delivered_at
            warranty_end = start + timedelta(days=item.warranty_days_snapshot)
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


@router.get("/inventory/sold", response_class=HTMLResponse)
async def sold_inventory_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=200)] = "",
    product_id: Annotated[str, Query(max_length=36)] = "",
    category_id: Annotated[str, Query(max_length=36)] = "",
    bot_id: Annotated[str, Query(max_length=36)] = "",
    warranty: Annotated[str, Query(max_length=20)] = "",
    date_from: Annotated[str, Query(max_length=10)] = "",
    date_to: Annotated[str, Query(max_length=10)] = "",
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    """Sold credentials are visible only to the owner and never cached."""
    if warranty not in {"", "active", "expired", "none", "unknown", "replaced", "refunded"}:
        raise HTTPException(400, "Bộ lọc bảo hành không hợp lệ")

    def uuid_filter(value: str, label: str) -> uuid.UUID | None:
        if not value:
            return None
        try:
            return uuid.UUID(value)
        except ValueError as exc:
            raise HTTPException(400, f"{label} không hợp lệ") from exc

    selected_product = uuid_filter(product_id, "Sản phẩm")
    selected_category = uuid_filter(category_id, "Danh mục")
    selected_bot = uuid_filter(bot_id, "Bot")

    def date_filter(value: str, end: bool = False) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=VIETNAM_TIMEZONE)
        except ValueError as exc:
            raise HTTPException(400, "Ngày lọc không hợp lệ") from exc
        return (parsed + timedelta(days=1) if end else parsed).astimezone(UTC)

    from_at, to_at = date_filter(date_from), date_filter(date_to, True)
    if from_at and to_at and from_at >= to_at:
        raise HTTPException(400, "Khoảng ngày không hợp lệ")

    products = list(
        await session.scalars(
            select(Product)
            .where(Product.product_type.in_((ProductType.AUTO_STOCK, ProductType.API_ACCOUNT)))
            .order_by(Product.name)
        )
    )
    categories = list(await session.scalars(select(Category).order_by(Category.name)))
    bots = list(await session.scalars(select(BotInstance).order_by(BotInstance.display_name)))
    matched = await sold_matches(
        session, q, selected_product, selected_category, selected_bot, warranty, from_at, to_at
    )

    total, page_size = len(matched), 50
    page_items = matched[(page_number - 1) * page_size : page_number * page_size]
    rows = (
        "".join(
            "<tr>"
            f"<td><code style='white-space:pre-wrap;overflow-wrap:anywhere'>{html.escape(payload)}</code></td>"
            f"<td><strong>{html.escape(product.name)}</strong><span class='subtle' style='display:block'>{html.escape(category.name)}</span></td>"
            f"""<td>{f'<a class="table-action" href="/admin/orders/{order.id}">{html.escape(order.order_code)}</a>' if order else '—'}"""
            f"<span class='subtle' style='display:block'>{html.escape(bot.display_name) if bot else '—'}</span></td>"
            f"<td>{html.escape(user.telegram_username or str(user.telegram_user_id)) if user else '—'}</td>"
            f"<td>{format_datetime(delivered_at) if delivered_at else 'Chưa rõ'}</td>"
            f"<td><span class='badge {'badge-success' if state == 'active' else 'badge-warning' if state == 'expired' else 'badge-neutral'}'>{warranty_text}</span></td>"
            f"<td>{format_datetime(expires) if expires else '—'}</td></tr>"
            for stock, product, category, order, user, bot, delivered_at, payload, state, warranty_text, expires in page_items
        )
        or "<tr><td colspan='7' class='empty'>Không có tài khoản đã bán phù hợp.</td></tr>"
    )

    def options(values, selected, label):
        return "".join(
            f"<option value='{value.id}' {'selected' if value.id == selected else ''}>"
            f"{html.escape(getattr(value, label))}</option>"
            for value in values
        )

    params = (
        f"q={quote(q)}&product_id={product_id}&category_id={category_id}&bot_id={bot_id}"
        f"&warranty={warranty}&date_from={date_from}&date_to={date_to}"
    )
    previous_link = (
        f"<a class='btn' href='/admin/inventory/sold?{params}&page={page_number - 1}'>Trang trước</a>"
        if page_number > 1
        else ""
    )
    next_link = (
        f"<a class='btn' href='/admin/inventory/sold?{params}&page={page_number + 1}'>Trang sau</a>"
        if page_number * page_size < total
        else ""
    )
    body = f"""<section class='page-head'><div><h1>Tài khoản đã bán</h1>
      <p>Mỗi dòng vẫn là tài khoản đã bán. Tình trạng bảo hành được tính từ ngày giao;
      yêu cầu đổi hoặc hoàn sẽ có trạng thái xử lý riêng.</p></div>
      <a class='btn' href='/admin/inventory'>Kho hàng</a></section>
      <section class='surface'><header class='surface-head filter-head'>
      <form class='form-grid' method='get' action='/admin/inventory/sold'>
      <div class='field field-full'><label for='sold-search'>Tìm tài khoản, mã đơn, khách</label>
      <input id='sold-search' name='q' value='{html.escape(q, quote=True)}' placeholder='Email, mã đơn, username...'></div>
      <div class='field'><label for='sold-product'>Sản phẩm</label><select id='sold-product' name='product_id'>
      <option value=''>Tất cả</option>{options(products, selected_product, "name")}</select></div>
      <div class='field'><label for='sold-category'>Danh mục</label><select id='sold-category' name='category_id'>
      <option value=''>Tất cả</option>{options(categories, selected_category, "name")}</select></div>
      <div class='field'><label for='sold-bot'>Bot</label><select id='sold-bot' name='bot_id'>
      <option value=''>Tất cả</option>{options(bots, selected_bot, "display_name")}</select></div>
      <div class='field'><label for='sold-warranty'>Bảo hành</label><select id='sold-warranty' name='warranty'>
      <option value=''>Tất cả</option>
      <option value='active' {"selected" if warranty == "active" else ""}>Còn bảo hành</option>
      <option value='expired' {"selected" if warranty == "expired" else ""}>Hết bảo hành</option>
      <option value='replaced' {"selected" if warranty == "replaced" else ""}>Đã thay thế</option>
      <option value='refunded' {"selected" if warranty == "refunded" else ""}>Đã hoàn tiền</option>
      <option value='none' {"selected" if warranty == "none" else ""}>Không bảo hành</option>
      <option value='unknown' {"selected" if warranty == "unknown" else ""}>Chưa rõ</option></select></div>
      <div class='field'><label for='sold-from'>Giao từ ngày</label><input id='sold-from' type='date' name='date_from' value='{date_from}'></div>
      <div class='field'><label for='sold-to'>Đến ngày</label><input id='sold-to' type='date' name='date_to' value='{date_to}'></div>
      <div class='form-actions'><a class='btn' href='/admin/inventory/sold'>Xóa bộ lọc</a>
      <button class='btn btn-primary' type='submit'>Lọc tài khoản</button></div></form></header>
      <div class='table-wrap'><table style='min-width:1100px'><thead><tr><th>Tài khoản đã giao</th>
      <th>Sản phẩm</th><th>Đơn / Bot</th><th>Khách</th><th>Ngày giao</th>
      <th>Tình trạng bảo hành</th><th>Hạn bảo hành</th>
      </tr></thead><tbody>{rows}</tbody></table></div>
      <footer class='pagination'><span>Hiển thị {len(page_items)} / {total} tài khoản</span>
      <div class='actions'>{previous_link}{next_link}</div></footer></section>"""
    return HTMLResponse(
        render_admin_page("Tài khoản đã bán", body, "inventory-sold"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/inventory/items", response_class=HTMLResponse)
async def inventory_items_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=200)] = "",
    product_id: Annotated[str, Query(max_length=36)] = "",
    item_status: Annotated[str, Query(alias="status", max_length=20)] = "",
    date_from: Annotated[str, Query(max_length=10)] = "",
    date_to: Annotated[str, Query(max_length=10)] = "",
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
    error: Annotated[str, Query(max_length=200)] = "",
    notice: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    page_size = 50
    products = list(
        await session.scalars(
            select(Product)
            .where(Product.product_type == ProductType.AUTO_STOCK)
            .order_by(Product.name)
        )
    )
    filters = []
    selected_product_id = None
    if product_id:
        try:
            selected_product_id = uuid.UUID(product_id)
        except ValueError as exc:
            raise HTTPException(400, "Sản phẩm lọc không hợp lệ") from exc
        filters.append(InventoryItem.product_id == selected_product_id)
    remaining_statuses = (
        InventoryStatus.AVAILABLE,
        InventoryStatus.RESERVED,
        InventoryStatus.DISABLED,
        InventoryStatus.SOLD,
    )
    if item_status != InventoryStatus.SOLD.value:
        filters.append(InventoryItem.status != InventoryStatus.SOLD)
    valid_statuses = {value.value for value in remaining_statuses}
    if item_status in valid_statuses:
        filters.append(InventoryItem.status == InventoryStatus(item_status))

    def parsed_filter_date(value: str, end_of_day: bool = False) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=VIETNAM_TIMEZONE)
        except ValueError as exc:
            raise HTTPException(400, "Ngày lọc không hợp lệ") from exc
        if end_of_day:
            parsed += timedelta(days=1)
        return parsed.astimezone(UTC)

    start_at = parsed_filter_date(date_from)
    end_at = parsed_filter_date(date_to, end_of_day=True)
    if start_at is not None:
        filters.append(InventoryItem.created_at >= start_at)
    if end_at is not None:
        filters.append(InventoryItem.created_at < end_at)
    query = (
        select(InventoryItem)
        .options(selectinload(InventoryItem.product).selectinload(Product.category))
        .order_by(InventoryItem.created_at.desc())
    )
    if filters:
        query = query.where(*filters)
    candidates = list(await session.scalars(query.limit(5000 if q.strip() else 2000)))

    def decoded_payload(item: InventoryItem) -> str:
        try:
            return decrypt_secret(item.encrypted_payload)
        except Exception:
            return "[Không thể giải mã]"

    decoded = [(item, decoded_payload(item)) for item in candidates]
    if q.strip():
        keyword = q.strip().casefold()
        decoded = [
            (item, payload)
            for item, payload in decoded
            if keyword in payload.casefold()
            or keyword in str(item.id).casefold()
            or keyword in item.product.name.casefold()
        ]
    total = len(decoded)
    page_items = decoded[(page_number - 1) * page_size : page_number * page_size]
    sold_order_ids = {item.sold_order_id for item, _payload in page_items if item.sold_order_id}
    sold_order_codes = (
        dict(
            (
                await session.execute(
                    select(Order.id, Order.order_code).where(Order.id.in_(sold_order_ids))
                )
            ).all()
        )
        if sold_order_ids
        else {}
    )
    status_labels = {
        InventoryStatus.AVAILABLE: ("Có thể giao", "badge-success"),
        InventoryStatus.RESERVED: ("Đang giữ", "badge-warning"),
        InventoryStatus.SOLD: ("Đã bán", "badge-neutral"),
        InventoryStatus.DISABLED: ("Đã khóa", "badge-warning"),
    }

    def render_inventory_item_row(item: InventoryItem, payload: str) -> str:
        if item.status in (InventoryStatus.AVAILABLE, InventoryStatus.DISABLED):
            edit_action = f"<a class='table-action' href='/admin/inventory/{item.id}/edit'>Sửa</a>"
            delete_label = "Xóa"
            confirm_text = "Xóa vĩnh viễn tài khoản chưa bán này?"
            delete_action = (
                f"<button class='text-danger' type='submit' "
                f"formaction='/admin/inventory/{item.id}/delete' "
                f"onclick=\"return confirm('{confirm_text}')\">{delete_label}</button>"
            )
        elif item.status == InventoryStatus.SOLD:
            edit_action = ""
            delete_action = ""
        else:
            edit_action = "<span class='subtle'>Chờ đơn hoàn tất</span>"
            delete_action = ""
        return (
            f"<tr><td><input class='table-check inventory-check' type='checkbox' "
            f"{'disabled' if item.status == InventoryStatus.SOLD else ''} "
            f"name='inventory_ids' value='{item.id}' aria-label='Chọn mục kho {str(item.id)[:8]}'></td>"
            f"<td><code style='white-space:pre-wrap;overflow-wrap:anywhere'>"
            f"{html.escape(payload)}</code><span class='subtle' style='display:block'>"
            f"{item.id}</span></td><td><strong>{html.escape(item.product.name)}</strong>"
            f"<span class='subtle' style='display:block'>{html.escape(item.product.category.name)}</span></td>"
            f"<td>{format_vnd(item.cost_vnd or 0)}</td><td><span class='badge "
            f"{status_labels[item.status][1]}'>{status_labels[item.status][0]}</span>"
            f"""{f'<a class="table-action" href="/admin/orders/{item.sold_order_id}">Đơn {html.escape(sold_order_codes.get(item.sold_order_id, str(item.sold_order_id)))}</a>' if item.status == InventoryStatus.SOLD and item.sold_order_id else ''}</td>"""
            f"<td>{format_datetime(item.created_at)}</td><td><div class='row-actions'>"
            f"{edit_action}{delete_action}</div></td></tr>"
        )

    rows = "".join(render_inventory_item_row(item, payload) for item, payload in page_items) or (
        "<tr><td colspan='7' class='empty'>Không tìm thấy dữ liệu kho phù hợp bộ lọc.</td></tr>"
    )
    product_options = "".join(
        f"<option value='{product.id}' {'selected' if product.id == selected_product_id else ''}>"
        f"{html.escape(product.name)}</option>"
        for product in products
    )
    status_options = "".join(
        f"<option value='{value.value}' {'selected' if item_status == value.value else ''}>"
        f"{status_labels[value][0]}</option>"
        for value in remaining_statuses
    )
    query_tail = f"q={quote(q)}&product_id={product_id}&status={item_status}&date_from={date_from}&date_to={date_to}"
    previous_link = (
        f"<a class='btn' href='/admin/inventory/items?{query_tail}&page={page_number - 1}'>Trang trước</a>"
        if page_number > 1
        else ""
    )
    next_link = (
        f"<a class='btn' href='/admin/inventory/items?{query_tail}&page={page_number + 1}'>Trang sau</a>"
        if page_number * page_size < total
        else ""
    )
    body = f"""<section class='page-head'><div><h1>Dữ liệu kho</h1>
      <p>Xem dữ liệu còn trong kho hoặc lọc “Đã bán” để đối chiếu với đơn đã giao.</p></div>
      <div class='actions'><a class='btn' href='/admin/inventory/sold'>Tài khoản đã bán</a>
      <a class='btn' href='/admin/inventory'>Tổng quan kho</a></div></section>
      {f'<div class="notice notice-error">{html.escape(error)}</div>' if error else ""}
      {f'<div class="notice">{html.escape(notice)}</div>' if notice else ""}
      <section class='surface'><header class='surface-head filter-head'><form class='form-grid' method='get'>
      <div class='field field-full'><label for='inventory-search'>Tìm dữ liệu</label>
        <input id='inventory-search' name='q' value='{html.escape(q)}' placeholder='Email, mật khẩu, mã hoặc ID bản ghi'></div>
      <div class='field'><label for='inventory-product'>Sản phẩm</label><select id='inventory-product' name='product_id'>
        <option value=''>Tất cả sản phẩm</option>{product_options}</select></div>
      <div class='field'><label for='inventory-status'>Trạng thái</label><select id='inventory-status' name='status'>
        <option value=''>Tất cả trạng thái</option>{status_options}</select></div>
      <div class='field'><label for='inventory-from'>Từ ngày</label>
        <input id='inventory-from' type='date' name='date_from' value='{html.escape(date_from)}'></div>
      <div class='field'><label for='inventory-to'>Đến ngày</label>
        <input id='inventory-to' type='date' name='date_to' value='{html.escape(date_to)}'></div>
      <div class='form-actions'><a class='btn' href='/admin/inventory/items'>Xóa bộ lọc</a>
        <button class='btn btn-primary' type='submit'>Lọc dữ liệu</button></div></form></header>
      <form class='inventory-bulk-form' method='post' action='/admin/inventory/items/bulk-delete'>
      <div class='bulk-bar'><label><input class='inventory-select-all' type='checkbox'> Chọn tất cả trên trang</label>
      <div class='actions'><span class='subtle inventory-selection-count'>Chưa chọn mục nào</span>
      <button class='btn btn-danger inventory-delete-selected' type='submit' disabled
        onclick="return confirm('Xóa các mục kho đã chọn? Mục đang giữ đơn sẽ được bỏ qua.')">Xóa mục đã chọn</button></div></div>
      <div class='table-wrap'><table style='min-width:1100px'><thead><tr><th><span class='subtle'>Chọn</span></th>
      <th>Tài khoản / mã</th>
      <th>Sản phẩm</th><th>Giá nhập</th><th>Trạng thái</th><th>Ngày nhập</th><th>Thao tác</th>
      </tr></thead><tbody>{rows}</tbody></table></div><footer class='pagination'>
      <span>Hiển thị {len(page_items)} / {total} mục</span><div class='actions'>{previous_link}{next_link}</div>
      </footer></form></section><script>{inventory_bulk_script()}</script>"""
    return HTMLResponse(
        render_admin_page("Dữ liệu kho", body, "inventory-items"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/inventory", response_class=HTMLResponse)
async def inventory_overview(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    products = list(
        await session.scalars(
            select(Product)
            .options(selectinload(Product.category))
            .where(Product.product_type == ProductType.AUTO_STOCK)
            .order_by(Product.name)
        )
    )
    counts = {
        product.id: dict(
            (
                await session.execute(
                    select(InventoryItem.status, func.count(InventoryItem.id))
                    .where(InventoryItem.product_id == product.id)
                    .group_by(InventoryItem.status)
                )
            ).all()
        )
        for product in products
    }
    all_mappings = list(
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id.in_([p.id for p in products]))
        )
    )
    connections = {
        connection.id: connection
        for connection in await session.scalars(
            select(SupplierConnection).where(
                SupplierConnection.id.in_([m.supplier_id for m in all_mappings])
            )
        )
    }
    mappings = lead_by_product(all_mappings, connections)  # nhiều nguồn: hiện nguồn đứng đầu
    processing_by_mapping = dict(
        (
            await session.execute(
                select(SupplierOrder.supplier_product_id, func.count(SupplierOrder.id))
                .where(
                    SupplierOrder.supplier_product_id.in_([m.id for m in mappings.values()]),
                    SupplierOrder.status.in_(
                        (SupplierOrderStatus.PENDING, SupplierOrderStatus.CALLING, SupplierOrderStatus.REVIEW)
                    ),
                )
                .group_by(SupplierOrder.supplier_product_id)
            )
        ).all()
    )
    local_products = [
        product for product in products
        if product.id not in mappings or any(counts[product.id].values())
    ]
    local_rows = (
        "".join(
            f"<tr><td><strong>{html.escape(product.name)}</strong>"
            f"<span class='subtle' style='display:block'>{html.escape(product.category.name)}</span></td>"
            f"<td><strong>{counts[product.id].get(InventoryStatus.AVAILABLE, 0)}</strong></td>"
            f"<td>{counts[product.id].get(InventoryStatus.RESERVED, 0)}</td>"
            f"<td>{counts[product.id].get(InventoryStatus.DISABLED, 0)}</td>"
            f"<td><a class='btn' href='/admin/products/{product.id}/inventory'>Xem kho tự nhập</a></td></tr>"
            for product in local_products
        )
        or "<tr><td colspan='5' class='empty'>Chưa có dữ liệu kho nhập tay.</td></tr>"
    )
    total_local_available = sum(
        product_counts.get(InventoryStatus.AVAILABLE, 0) for product_counts in counts.values()
    )
    api_rows = []
    total_api_sellable = 0
    for product in products:
        mapping = mappings.get(product.id)
        if mapping is None:
            continue
        connection = connections.get(mapping.supplier_id)
        state = supplier_stock_state(mapping, connection)
        reason = state.reason
        sellable = state.purchasable
        if product.status != ProductStatus.ACTIVE or not product.is_available:
            sellable = 0
            reason = "Sản phẩm chưa mở bán" if product.status != ProductStatus.ACTIVE else "Sản phẩm tạm dừng"
        total_api_sellable += sellable
        provider = connection.display_name if connection else "Nguồn không tồn tại"
        provider_slug = connection.provider_code.lower() if connection else "custom"
        api_rows.append(
            f"<tr><td><strong>{html.escape(product.name)}</strong>"
            f"<span class='subtle' style='display:block'>{html.escape(product.category.name)}</span></td>"
            f"<td>{html.escape(provider)}<span class='subtle' style='display:block'>"
            f"Mã {html.escape(mapping.external_product_id)}</span></td>"
            f"<td><strong>{mapping.supplier_stock}</strong><span class='subtle' style='display:block'>"
            f"Kiểm tra {format_datetime(mapping.checked_at) if mapping.checked_at else 'chưa có'}</span></td>"
            f"<td><strong>{sellable}</strong></td>"
            f"<td>{processing_by_mapping.get(mapping.id, 0)}</td>"
            f"<td><span class='badge {'badge-success' if sellable else 'badge-warning'}'>"
            f"{html.escape(reason)}</span></td>"
            f"<td><a class='btn' href='/admin/suppliers?provider={provider_slug}'>Quản lý nguồn</a></td></tr>"
        )
    body = f"""<section class='page-head'><div><h1>Kho hàng</h1>
      <p>Kho nhập tay và nguồn API có cách tính tồn khác nhau. Bot chỉ mở bán hàng API khi kết nối, số dư và dữ liệu nguồn còn hiệu lực.</p></div>
      <div class='actions'><span class='badge badge-neutral'>{total_local_available} mục kho nhập tay sẵn</span>
      <span class='badge {"badge-success" if total_api_sellable else "badge-warning"}'>{total_api_sellable} hàng API có thể bán</span>
      <a class='btn' href='/admin/inventory/items'>Xem dữ liệu trong kho</a>
      <a class='btn' href='/admin/inventory/sold'>Tài khoản đã bán</a></div></section>
      <section class='surface'><header class='surface-head'><div><h2>Nguồn hàng API</h2>
      <p>Tồn nguồn là lần đồng bộ gần nhất; “Có thể bán” còn phụ thuộc vào kết nối, số dư và trạng thái sản phẩm.</p></div>
      <a class='btn' href='/admin/suppliers'>Quản lý nguồn API</a></header><div class='table-wrap'><table>
      <thead><tr><th>Sản phẩm</th><th>Nhà cung cấp</th><th>Tồn nguồn</th><th>Có thể bán</th>
      <th>Đơn nguồn chưa hoàn tất</th><th>Trạng thái</th><th>Thao tác</th></tr></thead><tbody>{''.join(api_rows) or "<tr><td colspan='7' class='empty'>Chưa liên kết sản phẩm nguồn API.</td></tr>"}</tbody></table></div></section>
      <section class='surface section-gap'><header class='surface-head'><div><h2>Kho tự nhập</h2>
      <p>Các trạng thái giữ và khóa chỉ áp dụng cho tài khoản hoặc mã đã nhập vào kho của bạn.</p></div>
      <a class='btn' href='/admin/products'>Quản lý sản phẩm</a></header><div class='table-wrap'><table>
      <thead><tr><th>Sản phẩm</th><th>Có thể giao</th><th>Đang giữ</th>
      <th>Đã khóa</th><th>Thao tác</th></tr></thead><tbody>{local_rows}</tbody></table></div></section>"""
    return HTMLResponse(render_admin_page("Kho hàng", body, "inventory"))
