import asyncio
import html
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.security import encrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.catalog import InventoryItem, InventoryStatus, Product
from app.models.order import Order, OrderStatus
from app.models.organization import AdminAccount, AdminRole, BotInstance, StaffBotAccess, Store
from app.models.payment import Delivery, DeliveryStatus, ServiceWorkOrder, ServiceWorkStatus
from app.models.user import User
from app.models.warranty import WarrantyClaim, WarrantyCoverage, WarrantyStatus
from app.services.admin_auth import (
    SessionIdentity,
    create_session_token,
    hash_password,
    read_session_token,
    SESSION_SECONDS,
    verify_password,
)
from app.services.order_display import order_status_label
from app.services.order_info import customer_info_html
from app.web.admin_ui import order_badge, render_staff_page

router = APIRouter(prefix="/staff", tags=["staff"])


@dataclass
class StaffPrincipal:
    account: AdminAccount
    bot_ids: set[uuid.UUID]


async def require_staff(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> StaffPrincipal:
    identity = read_session_token(request.cookies.get("admin_session", ""))
    if identity is None or identity.role != AdminRole.STAFF or identity.account_id is None:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/admin-moi/dang-nhap"},
        )
    account = await session.get(AdminAccount, identity.account_id)
    store = await session.get(Store, account.store_id) if account else None
    if (
        account is None
        or account.role != AdminRole.STAFF
        or not account.is_active
        or account.partner_id is not None
        or store is None
        or not store.is_active
    ):
        raise HTTPException(status_code=403, detail="Tài khoản nhân viên không còn hiệu lực")
    if identity.auth_version != account.auth_version:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/admin-moi/dang-nhap"},
        )
    if account.must_change_password and not request.url.path.startswith("/staff/account"):
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/staff/account"},
        )
    bot_ids = set(
        await session.scalars(
            select(StaffBotAccess.bot_instance_id)
            .join(BotInstance, BotInstance.id == StaffBotAccess.bot_instance_id)
            .where(
                StaffBotAccess.account_id == account.id,
                BotInstance.store_id == account.store_id,
            )
        )
    )
    return StaffPrincipal(account=account, bot_ids=bot_ids)


def _money(amount: int) -> str:
    return f"{amount:,}".replace(",", ".") + "đ"


def _date(value: datetime | None) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%d/%m/%Y %H:%M")


@router.get("", response_class=HTMLResponse)
async def staff_orders(
    principal: Annotated[StaffPrincipal, Depends(require_staff)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=100)] = "",
    order_status: Annotated[str, Query(alias="status", max_length=30)] = "",
    view: Annotated[str, Query(max_length=20)] = "",
    bot_id: Annotated[uuid.UUID | None, Query()] = None,
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    if bot_id is not None and bot_id not in principal.bot_ids:
        raise HTTPException(400, "Bot không thuộc phạm vi được giao")
    if order_status and order_status not in {item.value for item in OrderStatus}:
        raise HTTPException(400, "Trạng thái không hợp lệ")
    if view not in {"", "action", "review"}:
        raise HTTPException(400, "Bộ lọc không hợp lệ")
    bot_ids = sorted(principal.bot_ids)
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.id.in_(bot_ids))
            .order_by(BotInstance.display_name, BotInstance.id)
        )
    )
    filters = [
        Order.store_id == principal.account.store_id,
        Order.bot_instance_id.in_(bot_ids),
    ]
    if bot_id is not None:
        filters.append(Order.bot_instance_id == bot_id)
    if order_status:
        filters.append(Order.status == OrderStatus(order_status))
    if q.strip():
        keyword = f"%{q.strip()}%"
        filters.append(
            or_(
                Order.order_code.ilike(keyword),
                User.telegram_username.ilike(keyword),
                User.first_name.ilike(keyword),
            )
        )
    if view == "action":
        filters.append(Order.status == OrderStatus.PAID)
        filters.append(
            select(ServiceWorkOrder.id)
            .where(
                ServiceWorkOrder.order_id == Order.id,
                ServiceWorkOrder.status.in_((ServiceWorkStatus.READY, ServiceWorkStatus.FAILED)),
            )
            .exists()
        )
    elif view == "review":
        filters.append(
            or_(
                Order.status == OrderStatus.PAID_OUT_OF_STOCK,
                select(ServiceWorkOrder.id)
                .where(
                    ServiceWorkOrder.order_id == Order.id,
                    ServiceWorkOrder.status == ServiceWorkStatus.REVIEW,
                )
                .exists(),
                select(Delivery.id)
                .where(
                    Delivery.order_id == Order.id,
                    Delivery.status == DeliveryStatus.REVIEW,
                )
                .exists(),
            )
        )
    page_size = 25
    total = int(await session.scalar(select(func.count(Order.id)).join(User).where(*filters)) or 0)
    orders = list(
        await session.scalars(
            select(Order)
            .join(User)
            .options(selectinload(Order.items), selectinload(Order.user))
            .where(*filters)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .offset((page_number - 1) * page_size)
            .limit(page_size)
        )
    )
    order_ids = [order.id for order in orders]
    jobs = (
        {
            job.order_id: job
            for job in await session.scalars(
                select(ServiceWorkOrder).where(ServiceWorkOrder.order_id.in_(order_ids))
            )
        }
        if order_ids
        else {}
    )
    deliveries = (
        {
            delivery.order_id: delivery
            for delivery in await session.scalars(
                select(Delivery).where(Delivery.order_id.in_(order_ids))
            )
        }
        if order_ids
        else {}
    )

    def order_label(order: Order) -> str:
        job = jobs.get(order.id)
        delivery = deliveries.get(order.id)
        if (job and job.status == ServiceWorkStatus.REVIEW) or (
            delivery and delivery.status == DeliveryStatus.REVIEW
        ):
            return "Cần chủ cửa hàng kiểm tra giao hàng"
        if job and job.status in {ServiceWorkStatus.READY, ServiceWorkStatus.FAILED}:
            return "Chờ xử lý dịch vụ"
        if (job and job.status == ServiceWorkStatus.SENDING) or (
            delivery and delivery.status == DeliveryStatus.SENDING
        ):
            return "Đang gửi cho khách"
        return order_status_label(order.status)

    def status_cell(order: Order) -> str:
        label = order_label(order)
        if label != order_status_label(order.status):
            return f"<span class='badge badge-warning'>{html.escape(label)}</span>"
        return order_badge(order.status, label)

    bot_names = {bot.id: bot.display_name for bot in bots}

    def customer_name(order: Order) -> str:
        return (
            order.user.telegram_username
            or order.user.first_name
            or str(order.user.telegram_user_id)
        )

    rows = (
        "".join(
            f"<tr><td><a class='table-action' href='/staff/orders/{order.id}'>"
            f"{html.escape(order.order_code)}</a><span class='subtle' style='display:block'>"
            f"{_date(order.created_at)}</span></td>"
            f"<td>{html.escape(bot_names.get(order.bot_instance_id, '—'))}</td>"
            f"<td>{html.escape(customer_name(order))}</td>"
            f"<td>{html.escape(order.items[0].product_name_snapshot if order.items else '—')}</td>"
            f"<td>{_money(order.total_vnd)}</td><td>{status_cell(order)}</td></tr>"
            for order in orders
        )
        or "<tr><td colspan='6' class='empty'>Không có đơn phù hợp bộ lọc.</td></tr>"
    )
    params = {"q": q, "status": order_status, "view": view, "bot_id": str(bot_id or "")}
    previous_url = "/staff?" + urlencode({**params, "page": page_number - 1})
    next_url = "/staff?" + urlencode({**params, "page": page_number + 1})
    previous_link = (
        f"<a class='btn' href='{previous_url}'>Trang trước</a>" if page_number > 1 else ""
    )
    next_link = (
        f"<a class='btn' href='{next_url}'>Trang sau</a>" if page_number * page_size < total else ""
    )
    bot_options = "".join(
        f"<option value='{bot.id}'{' selected' if bot.id == bot_id else ''}>"
        f"{html.escape(bot.display_name)}</option>"
        for bot in bots
    )
    status_options = "".join(
        f"<option value='{item.value}'{' selected' if item.value == order_status else ''}>"
        f"{html.escape(order_status_label(item))}</option>"
        for item in OrderStatus
    )
    body = f"""<section class='page-head'><div><h1>Đơn được giao</h1>
      <p>Chỉ hiển thị đơn thuộc bot chủ cửa hàng đã phân cho bạn.</p></div></section>
      <section class='surface'><header class='surface-head filter-head'>
      <form class='filters order-filters' method='get' action='/staff'>
      <div class='field'><label for='staff-search'>Tìm đơn hoặc khách</label>
      <input id='staff-search' name='q' value='{html.escape(q, quote=True)}'
      placeholder='Mã đơn, tên, username'></div>
      <div class='field'><label for='staff-bot'>Bot</label><select id='staff-bot' name='bot_id'>
      <option value=''>Tất cả bot được giao</option>{bot_options}</select></div>
      <div class='field'><label for='staff-status'>Trạng thái đơn</label>
      <select id='staff-status' name='status'>
      <option value=''>Tất cả</option>{status_options}</select></div>
      <div class='field'><label for='staff-view'>Việc cần làm</label>
      <select id='staff-view' name='view'>
      <option value=''>Tất cả</option>
      <option value='action'{" selected" if view == "action" else ""}>
      Dịch vụ chờ tôi xử lý</option>
      <option value='review'{" selected" if view == "review" else ""}>
      Cần báo chủ kiểm tra</option></select></div>
      <button class='btn btn-primary' type='submit'>Lọc đơn</button>
      <a class='btn' href='/staff'>Xóa bộ lọc</a></form></header>
      <div class='table-wrap'><table><thead><tr>
      <th>Mã đơn</th><th>Bot</th><th>Khách</th><th>Sản phẩm</th><th>Số tiền</th><th>Trạng thái</th>
      </tr></thead><tbody>{rows}</tbody></table></div>
      <footer class='pagination'><span>Hiển thị {len(orders)} / {total} đơn</span>
      <div class='actions'>{previous_link}{next_link}</div></footer></section>"""
    return HTMLResponse(
        render_staff_page("Đơn hàng", body, principal.account.username),
        headers={"Cache-Control": "no-store"},
    )


_WARRANTY_LABELS = {
    WarrantyStatus.OPEN: "Mới · chờ kiểm tra",
    WarrantyStatus.NEED_INFO: "Cần bổ sung",
    WarrantyStatus.WAITING_STOCK: "Chờ tài khoản thay thế",
    WarrantyStatus.REPLACEMENT_PENDING: "Chờ gửi tài khoản mới",
    WarrantyStatus.REPLACEMENT_SENDING: "Đang gửi tài khoản mới",
    WarrantyStatus.REPLACEMENT_REVIEW: "Cần chủ kiểm tra giao hàng",
    WarrantyStatus.REPLACED: "Đã đổi tài khoản",
    WarrantyStatus.REFUND_PENDING: "Chờ chủ chuyển khoản hoàn tiền",
    WarrantyStatus.REFUNDED: "Đã hoàn tiền",
    WarrantyStatus.REJECTED: "Đã từ chối",
}


@router.get("/warranty", response_class=HTMLResponse)
async def staff_warranty(
    principal: Annotated[StaffPrincipal, Depends(require_staff)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=100)] = "",
    claim_status: Annotated[str, Query(alias="status", max_length=30)] = "",
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    if claim_status not in {"", "needs_action", *(item.value for item in WarrantyStatus)}:
        raise HTTPException(400, "Trạng thái bảo hành không hợp lệ")
    filters = [
        Order.store_id == principal.account.store_id,
        Order.bot_instance_id.in_(principal.bot_ids),
    ]
    if q.strip():
        filters.append(Order.order_code.ilike(f"%{q.strip()}%"))
    if claim_status == "needs_action":
        filters.append(
            WarrantyClaim.status.in_(
                (
                    WarrantyStatus.OPEN,
                    WarrantyStatus.NEED_INFO,
                    WarrantyStatus.WAITING_STOCK,
                    WarrantyStatus.REPLACEMENT_REVIEW,
                    WarrantyStatus.REFUND_PENDING,
                )
            )
        )
    elif claim_status:
        filters.append(WarrantyClaim.status == WarrantyStatus(claim_status))
    query = (
        select(WarrantyClaim, Order, WarrantyCoverage)
        .join(Order, Order.id == WarrantyClaim.order_id)
        .join(WarrantyCoverage, WarrantyCoverage.id == WarrantyClaim.coverage_id)
        .where(*filters)
    )
    page_size = 25
    total = int(await session.scalar(select(func.count()).select_from(query.subquery())) or 0)
    claims = list(
        (
            await session.execute(
                query.order_by(WarrantyClaim.created_at.desc(), WarrantyClaim.id.desc())
                .offset((page_number - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    )
    rows = (
        "".join(
            f"<tr><td><a class='table-action' href='/staff/orders/{order.id}#warranty'>"
            f"{html.escape(order.order_code)}</a></td>"
            f"<td>{html.escape(_WARRANTY_LABELS[claim.status])}</td>"
            f"<td>{_date(coverage.warranty_expires_at)}</td>"
            f"<td>{html.escape(claim.reason[:90])}</td></tr>"
            for claim, order, coverage in claims
        )
        or "<tr><td colspan='4' class='empty'>Không có phiếu bảo hành phù hợp.</td></tr>"
    )
    status_options = "".join(
        f"<option value='{item.value}'{' selected' if claim_status == item.value else ''}>"
        f"{html.escape(_WARRANTY_LABELS[item])}</option>"
        for item in WarrantyStatus
    )
    params = {"q": q, "status": claim_status}
    previous_url = "/staff/warranty?" + urlencode({**params, "page": page_number - 1})
    next_url = "/staff/warranty?" + urlencode({**params, "page": page_number + 1})
    previous_link = (
        f"<a class='btn' href='{previous_url}'>Trang trước</a>" if page_number > 1 else ""
    )
    next_link = (
        f"<a class='btn' href='{next_url}'>Trang sau</a>" if page_number * page_size < total else ""
    )
    body = f"""<section class='page-head'><div><h1>Bảo hành theo bot được giao</h1>
      <p>Xem tình trạng và báo chủ cửa hàng xử lý việc đổi tài khoản hoặc hoàn tiền.</p>
      </div></section>
      <section class='surface'><header class='surface-head filter-head'>
      <form class='filters order-filters' method='get' action='/staff/warranty'>
      <div class='field'><label for='staff-warranty-search'>Mã đơn</label>
      <input id='staff-warranty-search' name='q' value='{html.escape(q, quote=True)}'></div>
      <div class='field'><label for='staff-warranty-status'>Trạng thái</label>
      <select id='staff-warranty-status' name='status'><option value=''>Tất cả</option>
      <option value='needs_action'{" selected" if claim_status == "needs_action" else ""}>
      Cần theo dõi</option>
      {status_options}</select></div>
      <button class='btn btn-primary' type='submit'>Lọc phiếu</button>
      <a class='btn' href='/staff/warranty'>Xóa bộ lọc</a></form></header>
      <div class='table-wrap'><table><thead><tr><th>Đơn</th><th>Trạng thái</th>
      <th>Hạn bảo hành</th><th>Lý do</th></tr></thead><tbody>{rows}</tbody></table></div>
      <footer class='pagination'><span>Hiển thị {len(claims)} / {total} phiếu</span>
      <div class='actions'>{previous_link}{next_link}</div></footer></section>"""
    return HTMLResponse(
        render_staff_page("Bảo hành", body, principal.account.username, "warranty"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/sold", response_class=HTMLResponse)
async def staff_sold_inventory(
    principal: Annotated[StaffPrincipal, Depends(require_staff)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(max_length=100)] = "",
    bot_id: Annotated[uuid.UUID | None, Query()] = None,
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    if bot_id is not None and bot_id not in principal.bot_ids:
        raise HTTPException(400, "Bot không thuộc phạm vi được giao")
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.id.in_(principal.bot_ids))
            .order_by(BotInstance.display_name, BotInstance.id)
        )
    )
    filters = [
        InventoryItem.status == InventoryStatus.SOLD,
        Order.store_id == principal.account.store_id,
        Order.bot_instance_id.in_(principal.bot_ids),
    ]
    if bot_id:
        filters.append(Order.bot_instance_id == bot_id)
    if q.strip():
        keyword = f"%{q.strip()}%"
        filters.append(
            or_(
                Order.order_code.ilike(keyword),
                Product.name.ilike(keyword),
                User.telegram_username.ilike(keyword),
            )
        )
    query = (
        select(InventoryItem, Product, Order, BotInstance)
        .join(Product, Product.id == InventoryItem.product_id)
        .join(Order, Order.id == InventoryItem.sold_order_id)
        .join(User, User.id == Order.user_id)
        .join(BotInstance, BotInstance.id == Order.bot_instance_id)
        .where(*filters)
    )
    page_size = 25
    total = int(await session.scalar(select(func.count()).select_from(query.subquery())) or 0)
    sold = list(
        (
            await session.execute(
                query.order_by(Order.delivered_at.desc(), InventoryItem.created_at.desc())
                .offset((page_number - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    )
    order_ids = {order.id for _stock, _product, order, _bot in sold}
    stock_ids = {stock.id for stock, _product, _order, _bot in sold}
    coverages = (
        list(
            await session.scalars(
                select(WarrantyCoverage).where(WarrantyCoverage.order_id.in_(order_ids))
            )
        )
        if order_ids
        else []
    )
    coverage_by_stock = {coverage.current_inventory_item_id: coverage for coverage in coverages}
    replaced_stock_ids = (
        set(
            await session.scalars(
                select(WarrantyClaim.old_inventory_item_id).where(
                    WarrantyClaim.old_inventory_item_id.in_(stock_ids),
                    WarrantyClaim.status == WarrantyStatus.REPLACED,
                )
            )
        )
        if stock_ids
        else set()
    )
    now = datetime.now(UTC)

    def warranty_text(stock: InventoryItem) -> str:
        coverage = coverage_by_stock.get(stock.id)
        if stock.id in replaced_stock_ids:
            return "Đã thay thế"
        if coverage is None:
            return "Chưa rõ bảo hành"
        if coverage.refunded_at is not None:
            return "Đã hoàn tiền"
        expires_at = coverage.warranty_expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return "Còn bảo hành" if expires_at > now else "Hết bảo hành"

    rows = (
        "".join(
            f"<tr><td><code>#{str(stock.id)[:8]}</code></td>"
            f"<td>{html.escape(product.name)}</td>"
            f"<td><a class='table-action' href='/staff/orders/{order.id}'>"
            f"{html.escape(order.order_code)}</a></td>"
            f"<td>{html.escape(bot.display_name)}</td><td>{_date(order.delivered_at)}</td>"
            f"<td>{warranty_text(stock)}</td></tr>"
            for stock, product, order, bot in sold
        )
        or "<tr><td colspan='6' class='empty'>Không có tài khoản đã bán phù hợp.</td></tr>"
    )
    bot_options = "".join(
        f"<option value='{bot.id}'{' selected' if bot.id == bot_id else ''}>"
        f"{html.escape(bot.display_name)}</option>"
        for bot in bots
    )
    params = {"q": q, "bot_id": str(bot_id or "")}
    previous_url = "/staff/sold?" + urlencode({**params, "page": page_number - 1})
    next_url = "/staff/sold?" + urlencode({**params, "page": page_number + 1})
    previous_link = (
        f"<a class='btn' href='{previous_url}'>Trang trước</a>" if page_number > 1 else ""
    )
    next_link = (
        f"<a class='btn' href='{next_url}'>Trang sau</a>" if page_number * page_size < total else ""
    )
    body = f"""<section class='page-head'><div><h1>Tài khoản đã bán</h1>
      <p>Tra cứu đơn, ngày giao và bảo hành. Nội dung tài khoản chỉ chủ cửa hàng được xem.</p>
      </div></section><section class='surface'><header class='surface-head filter-head'>
      <form class='filters order-filters' method='get' action='/staff/sold'>
      <div class='field'><label for='staff-sold-search'>Tìm mã đơn hoặc sản phẩm</label>
      <input id='staff-sold-search' name='q' value='{html.escape(q, quote=True)}'></div>
      <div class='field'><label for='staff-sold-bot'>Bot</label>
      <select id='staff-sold-bot' name='bot_id'><option value=''>Tất cả bot được giao</option>
      {bot_options}</select></div><button class='btn btn-primary' type='submit'>Lọc</button>
      <a class='btn' href='/staff/sold'>Xóa bộ lọc</a></form></header>
      <div class='table-wrap'><table><thead><tr><th>Mã kho</th><th>Sản phẩm</th>
      <th>Đơn hàng</th><th>Bot</th><th>Ngày giao</th><th>Bảo hành</th></tr></thead>
      <tbody>{rows}</tbody></table></div><footer class='pagination'>
      <span>Hiển thị {len(sold)} / {total} tài khoản</span>
      <div class='actions'>{previous_link}{next_link}</div></footer></section>"""
    return HTMLResponse(
        render_staff_page("Tài khoản đã bán", body, principal.account.username, "sold"),
        headers={"Cache-Control": "no-store"},
    )


async def _scoped_order(
    session: AsyncSession, principal: StaffPrincipal, order_id: uuid.UUID
) -> Order:
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.user))
        .where(
            Order.id == order_id,
            Order.store_id == principal.account.store_id,
            Order.bot_instance_id.in_(principal.bot_ids),
        )
    )
    if order is None:
        raise HTTPException(404, "Không tìm thấy đơn trong phạm vi được giao")
    return order


@router.get("/orders/{order_id}", response_class=HTMLResponse)
async def staff_order_detail(
    order_id: uuid.UUID,
    principal: Annotated[StaffPrincipal, Depends(require_staff)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    order = await _scoped_order(session, principal, order_id)
    job = await session.scalar(
        select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id)
    )
    delivery = await session.scalar(select(Delivery).where(Delivery.order_id == order.id))
    needs_review = (job and job.status == ServiceWorkStatus.REVIEW) or (
        delivery and delivery.status == DeliveryStatus.REVIEW
    )
    form = ""
    if (
        job
        and order.status == OrderStatus.PAID
        and job.status in {ServiceWorkStatus.READY, ServiceWorkStatus.FAILED}
    ):
        form = f"""<section class='surface section-gap'><div class='surface-body'>
        <h2>Trả kết quả dịch vụ</h2>{customer_info_html(job)}<form class='form-grid' method='post'
        action='/staff/orders/{order.id}/service-result'>
        <div class='field'><label for='result'>Nội dung giao cho khách</label>
        <textarea id='result' name='result' maxlength='10000' required></textarea></div>
        <button class='btn btn-primary' type='submit'>Lưu và gửi cho khách</button>
        </form></div></section>"""
    product_name = html.escape(order.items[0].product_name_snapshot if order.items else "—")
    customer_name = html.escape(order.user.telegram_username or str(order.user.telegram_user_id))
    review_notice = (
        "<p class='notice notice-error'>Chưa rõ khách đã nhận tin. "
        "Báo chủ cửa hàng kiểm tra Telegram trước khi gửi lại.</p>"
        if needs_review
        else ""
    )
    product_rows = (
        "".join(
            f"<tr><td>{html.escape(item.product_name_snapshot)}"
            f"<span class='subtle' style='display:block'>"
            f"{item.warranty_days_snapshot} ngày bảo hành</span></td>"
            f"<td>{item.quantity}</td><td>{_money(item.unit_price_vnd)}</td></tr>"
            for item in order.items
        )
        or "<tr><td colspan='3'>Không có sản phẩm trong đơn.</td></tr>"
    )
    coverages = list(
        await session.scalars(
            select(WarrantyCoverage)
            .where(WarrantyCoverage.order_id == order.id)
            .order_by(WarrantyCoverage.created_at, WarrantyCoverage.id)
        )
    )
    claims = list(
        await session.scalars(
            select(WarrantyClaim)
            .where(WarrantyClaim.order_id == order.id)
            .order_by(WarrantyClaim.created_at.desc())
        )
    )
    warranty_panel = (
        "<section class='surface section-gap' id='warranty'><header class='surface-head'>"
        "<h2>Bảo hành</h2></header><div class='surface-body'>"
        + "".join(
            f"<p>Tài khoản {index} · Hạn bảo hành: "
            f"<strong>{_date(coverage.warranty_expires_at)}</strong>"
            f"{' · Đã hoàn tiền' if coverage.refunded_at else ''}</p>"
            for index, coverage in enumerate(coverages, 1)
        )
        + (
            "".join(
                f"<p><strong>{html.escape(_WARRANTY_LABELS[claim.status])}</strong>"
                f" · {html.escape(claim.reason)}</p>"
                for claim in claims
            )
            if claims
            else "<p>Chưa có phiếu bảo hành.</p>"
        )
        + "<p class='subtle'>Chủ cửa hàng xử lý đổi tài khoản và hoàn tiền.</p></div></section>"
        if coverages or claims
        else ""
    )
    status_badge = order_badge(order.status, order_status_label(order.status))
    body = f"""<section class='page-head'><div><a href='/staff'>← Đơn hàng</a>
      <h1>{html.escape(order.order_code)}</h1></div></section>
      <section class='surface'><div class='surface-body'><dl class='detail-list'>
      <div><dt>Sản phẩm</dt><dd>{product_name}</dd></div>
      <div><dt>Khách Telegram</dt><dd>@{customer_name}</dd></div>
      <div><dt>Số tiền</dt><dd>{_money(order.total_vnd)}</dd></div>
      <div><dt>Trạng thái</dt><dd>{status_badge}</dd></div>
      <div><dt>Tạo lúc</dt><dd>{_date(order.created_at)}</dd></div>
      </dl></div></section>
      <section class='surface section-gap'><header class='surface-head'>
      <h2>Sản phẩm trong đơn</h2></header>
      <div class='table-wrap'><table><thead><tr><th>Sản phẩm</th><th>Số lượng</th><th>Đơn giá</th>
      </tr></thead><tbody>{product_rows}</tbody></table></div></section>
      {review_notice}
      {form}{warranty_panel}"""
    return HTMLResponse(
        render_staff_page("Chi tiết đơn", body, principal.account.username),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/orders/{order_id}/service-result")
async def staff_submit_service_result(
    order_id: uuid.UUID,
    principal: Annotated[StaffPrincipal, Depends(require_staff)],
    session: Annotated[AsyncSession, Depends(get_session)],
    result: Annotated[str, Form(min_length=1, max_length=10000)],
) -> RedirectResponse:
    order = await _scoped_order(session, principal, order_id)
    if order.status != OrderStatus.PAID:
        raise HTTPException(409, "Đơn chưa sẵn sàng để trả kết quả")
    claimed_job_id = await session.scalar(
        update(ServiceWorkOrder)
        .where(
            ServiceWorkOrder.order_id == order_id,
            ServiceWorkOrder.status.in_((ServiceWorkStatus.READY, ServiceWorkStatus.FAILED)),
        )
        .values(
            result_encrypted=encrypt_secret(result.strip()),
            status=ServiceWorkStatus.SUBMITTED,
            last_error=None,
        )
        .returning(ServiceWorkOrder.id)
    )
    if claimed_job_id is None:
        raise HTTPException(409, "Đơn chưa sẵn sàng để trả kết quả")
    session.add(
        AuditLog(
            actor=principal.account.username,
            action="STAFF_SERVICE_RESULT_SUBMITTED",
            entity_type="order",
            entity_id=order_id,
            details={"account_id": str(principal.account.id)},
        )
    )
    await session.commit()
    return RedirectResponse(f"/staff/orders/{order_id}", status_code=303)


@router.get("/account", response_class=HTMLResponse)
async def staff_account(
    principal: Annotated[StaffPrincipal, Depends(require_staff)],
) -> HTMLResponse:
    username = html.escape(principal.account.username)
    body = f"""<section class='page-head'><div><h1>Tài khoản nhân viên</h1>
    <p>{username} · Chỉ xem bot được chủ cửa hàng giao.</p></div></section>
    <section class='surface'><div class='surface-body'><h2>Đổi mật khẩu</h2>
    <form class='form-grid' method='post' action='/staff/account/password'>
    <div class='field'><label>Mật khẩu hiện tại</label>
    <input type='password' name='current_password' required></div>
    <div class='field'><label>Mật khẩu mới</label>
    <input type='password' name='new_password' minlength='10' required></div>
    <button class='btn btn-primary' type='submit'>Đổi mật khẩu</button></form></div></section>"""
    return HTMLResponse(render_staff_page("Tài khoản", body, principal.account.username, "account"))


@router.post("/account/password")
async def staff_change_password(
    principal: Annotated[StaffPrincipal, Depends(require_staff)],
    session: Annotated[AsyncSession, Depends(get_session)],
    current_password: Annotated[str, Form()],
    new_password: Annotated[str, Form(min_length=10, max_length=200)],
) -> RedirectResponse:
    if not await asyncio.to_thread(
        verify_password, current_password, principal.account.password_hash
    ):
        raise HTTPException(400, "Mật khẩu hiện tại không đúng")
    principal.account.password_hash = await asyncio.to_thread(hash_password, new_password)
    principal.account.must_change_password = False
    principal.account.auth_version += 1
    session.add(
        AuditLog(
            actor=principal.account.username,
            action="STAFF_PASSWORD_CHANGED",
            entity_type="admin_account",
            entity_id=principal.account.id,
        )
    )
    await session.commit()
    response = RedirectResponse("/staff/account", status_code=303)
    settings = get_settings()
    response.set_cookie(
        "admin_session",
        create_session_token(
            SessionIdentity(
                role=AdminRole.STAFF,
                username=principal.account.username,
                account_id=principal.account.id,
                auth_version=principal.account.auth_version,
            )
        ),
        httponly=True,
        secure=settings.is_production,
        samesite="strict",
        max_age=SESSION_SECONDS,
    )
    return response
