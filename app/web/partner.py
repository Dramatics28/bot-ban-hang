import asyncio
import html
import re
import secrets
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import quote

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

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
    AdminRole,
    BotApprovalStatus,
    BotInstance,
    BotPaymentAccount,
    BotSubscriber,
    Partner,
    PartnerStatus,
    PaymentAccount,
)
from app.models.payment import Wallet, WalletLedger
from app.models.user import User
from app.models.warranty import WarrantyRefund
from app.services.admin_auth import hash_password, read_session_token, verify_password
from app.services.admin_notifications import add_admin_notification
from app.services.catalog_icons import normalize_catalog_icon
from app.services.notifications import (
    announce_new_product_if_ready,
    queue_stock_added_notifications,
)
from app.services.order_display import order_status_label
from app.services.payments import adjust_wallet
from app.web.admin_ui import catalog_emoji_field, icon, order_badge, render_partner_page

router = APIRouter(prefix="/partner", tags=["partner"])


def catalog_icon_or_400(value: str) -> str | None:
    try:
        return normalize_catalog_icon(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@dataclass
class PartnerPrincipal:
    account: AdminAccount
    partner: Partner


async def require_partner(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PartnerPrincipal:
    identity = read_session_token(request.cookies.get("admin_session", ""))
    if identity is None or identity.role != AdminRole.PARTNER or identity.account_id is None:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            detail="Cần đăng nhập CTV",
            headers={"Location": "/admin-moi/dang-nhap"},
        )
    account = await session.get(AdminAccount, identity.account_id)
    partner = await session.get(Partner, account.partner_id) if account else None
    if (
        account is None
        or not account.is_active
        or partner is None
        or partner.status != PartnerStatus.ACTIVE
    ):
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            detail="Tài khoản CTV đã bị tạm dừng",
            headers={"Location": "/admin-moi/dang-nhap"},
        )
    return PartnerPrincipal(account=account, partner=partner)


def money(value: int) -> str:
    return f"{value:,}".replace(",", ".") + "đ"


def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.replace("đ", "d").replace("Đ", "D"))
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"(^-|-$)", "", re.sub(r"[^a-z0-9]+", "-", ascii_value)) or "san-pham"


async def partner_customer_bots(
    session: AsyncSession, partner_id: uuid.UUID, user_id: uuid.UUID
) -> list[tuple[BotInstance, BotSubscriber]]:
    return list(
        (
            await session.execute(
                select(BotInstance, BotSubscriber)
                .join(
                    BotSubscriber,
                    BotSubscriber.bot_instance_id == BotInstance.id,
                )
                .where(
                    BotInstance.partner_id == partner_id,
                    BotSubscriber.user_id == user_id,
                )
            )
        ).all()
    )


async def unique_partner_slug(session: AsyncSession, partner_id: uuid.UUID, value: str) -> str:
    base = f"ctv-{str(partner_id)[:8]}-{slugify(value)}"
    candidate = base
    suffix = 2
    while await session.scalar(select(Category.id).where(Category.slug == candidate)):
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


@router.get("", response_class=HTMLResponse)
async def partner_dashboard(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    paid_statuses = (OrderStatus.PAID, OrderStatus.FULFILLED)
    bot_count = int(
        await session.scalar(
            select(func.count(BotInstance.id)).where(BotInstance.partner_id == principal.partner.id)
        )
        or 0
    )
    product_count = int(
        await session.scalar(
            select(func.count(Product.id)).where(Product.partner_id == principal.partner.id)
        )
        or 0
    )
    order_count = int(
        await session.scalar(
            select(func.count(Order.id)).where(Order.partner_id == principal.partner.id)
        )
        or 0
    )
    paid_items = list(
        await session.scalars(
            select(OrderItem)
            .join(Order, Order.id == OrderItem.order_id)
            .where(
                Order.partner_id == principal.partner.id,
                Order.status.in_(paid_statuses),
            )
        )
    )
    revenue = sum(item.unit_price_vnd * item.quantity for item in paid_items)
    refunded_total = int(
        await session.scalar(
            select(func.coalesce(func.sum(WarrantyRefund.amount_vnd), 0))
            .join(Order, Order.id == WarrantyRefund.order_id)
            .where(
                Order.partner_id == principal.partner.id, WarrantyRefund.transferred_at.is_not(None)
            )
        )
        or 0
    )
    revenue -= refunded_total
    cost = sum(item.cost_price_vnd_snapshot * item.quantity for item in paid_items)
    profit = revenue - cost
    partner_share = sum(
        max(0, item.unit_price_vnd - item.cost_price_vnd_snapshot)
        * item.quantity
        * item.profit_share_basis_points_snapshot
        // 10_000
        for item in paid_items
    )
    body = f"""<section class='page-head'><div><h1>Tổng quan CTV</h1>
      <p>Doanh thu đã trừ {money(refunded_total)} hoàn bảo hành đã chuyển; không tự động cộng hoặc trừ tiền.</p></div></section>
      <section class='metric-strip'><article class='metric'><span>Doanh thu</span>
      <strong>{money(revenue)}</strong><small>{order_count} đơn đã tạo</small></article>
      <article class='metric'><span>Giá vốn</span><strong>{money(cost)}</strong>
      <small>Chụp lại theo từng đơn</small></article><article class='metric'><span>Lợi nhuận gộp</span>
      <strong>{money(profit)}</strong><small>Chưa trừ chi phí vận hành</small></article>
      <article class='metric'><span>Phần CTV báo cáo</span><strong>{money(partner_share)}</strong>
      <small>Theo tỷ lệ từng sản phẩm</small></article></section>
      <section class='surface section-gap'><header class='surface-head'><div><h2>Phạm vi của bạn</h2>
      <p>Dữ liệu được tách khỏi các CTV khác</p></div></header><div class='ops-summary'>
      <a href='/partner/bots'><strong>{bot_count}</strong><span>Bot</span></a>
      <a href='/partner/catalog'><strong>{product_count}</strong><span>Sản phẩm</span></a>
      <a href='/partner/orders'><strong>{order_count}</strong><span>Đơn hàng</span></a></div></section>"""
    return HTMLResponse(
        render_partner_page("Tổng quan", body, "dashboard", principal.partner.display_name)
    )


@router.get("/bots", response_class=HTMLResponse)
async def partner_bots(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    created: bool = False,
) -> HTMLResponse:
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.partner_id == principal.partner.id)
            .order_by(BotInstance.created_at.desc())
        )
    )
    mapped_accounts = {
        mapping.bot_instance_id: account
        for mapping, account in (
            await session.execute(
                select(BotPaymentAccount, PaymentAccount)
                .join(
                    PaymentAccount,
                    PaymentAccount.id == BotPaymentAccount.payment_account_id,
                )
                .join(BotInstance, BotInstance.id == BotPaymentAccount.bot_instance_id)
                .where(
                    BotInstance.partner_id == principal.partner.id,
                    BotPaymentAccount.is_enabled.is_(True),
                )
            )
        ).all()
    }
    approval_labels = {
        BotApprovalStatus.PENDING: ("Chờ chủ duyệt", "badge-warning"),
        BotApprovalStatus.APPROVED: ("Đã duyệt", "badge-success"),
        BotApprovalStatus.REJECTED: ("Bị từ chối", "badge-neutral"),
    }
    rows = (
        "".join(
            f"<tr><td><strong>{html.escape(bot.display_name)}</strong>"
            f"<span class='subtle' style='display:block'>@{html.escape(bot.telegram_username or '—')}</span></td>"
            f"<td><span class='badge {approval_labels[bot.approval_status][1]}'>"
            f"{approval_labels[bot.approval_status][0]}</span></td>"
            f"<td>{html.escape(mapped_accounts[bot.id].display_name) if bot.id in mapped_accounts else 'Chủ chưa cấp'}</td>"
            f"<td>{'Đang nhận đơn' if bot.is_enabled and bot.approval_status == BotApprovalStatus.APPROVED else 'Chưa hoạt động'}</td></tr>"
            for bot in bots
        )
        or "<tr><td colspan='4' class='empty'>Chưa có bot. Thêm bot đầu tiên ở biểu mẫu phía trên.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Bot của tôi</h1>
      <p>Bot mới cần chủ cửa hàng duyệt và cấp ngân hàng trước khi nhận đơn.</p></div></section>
      {"<div class='notice'>Đã gửi bot cho chủ cửa hàng duyệt.</div>" if created else ""}
      <section class='form-panel' style='max-width:880px'><h2>Thêm bot</h2>
      <form class='form-grid' method='post' action='/partner/bots'>
      <div class='field'><label for='partner-bot-name'>Tên gợi nhớ</label>
      <input id='partner-bot-name' name='display_name' maxlength='120' required></div>
      <div class='field'><label for='partner-bot-username'>Username Telegram</label>
      <input id='partner-bot-username' name='telegram_username' minlength='5' maxlength='64' required></div>
      <div class='field field-full'><label for='partner-bot-token'>Token BotFather</label>
      <input id='partner-bot-token' type='password' name='bot_token' minlength='20'
      maxlength='255' autocomplete='new-password' required>
      <span class='field-hint'>Token được mã hóa và không hiển thị lại.</span></div>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>Gửi duyệt bot</button></div>
      </form></section><section class='surface section-gap'><div class='table-wrap'><table>
      <thead><tr><th>Bot</th><th>Duyệt</th><th>Ngân hàng</th><th>Hoạt động</th></tr></thead>
      <tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(
        render_partner_page("Bot của tôi", body, "bots", principal.partner.display_name)
    )


@router.post("/bots")
async def create_partner_bot(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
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
        raise HTTPException(400, "Token BotFather không đúng định dạng") from exc
    if await session.scalar(
        select(BotInstance).where(BotInstance.telegram_bot_id == telegram_bot_id)
    ):
        raise HTTPException(400, "Bot này đã tồn tại trong hệ thống")
    bot = BotInstance(
        store_id=principal.partner.store_id,
        partner_id=principal.partner.id,
        display_name=display_name.strip(),
        telegram_bot_id=telegram_bot_id,
        telegram_username=normalized_username,
        token_encrypted=encrypt_secret(bot_token.strip()),
        webhook_secret_encrypted=encrypt_secret(secrets.token_urlsafe(32)),
        is_default=False,
        is_enabled=False,
        approval_status=BotApprovalStatus.PENDING,
    )
    session.add(bot)
    await session.flush()
    session.add(
        BotConfiguration(
            store_id=principal.partner.store_id,
            bot_instance_id=bot.id,
            shop_name=bot.display_name,
            bot_username=bot.telegram_username,
            bot_token_encrypted=bot.token_encrypted,
            is_enabled=False,
        )
    )
    await add_admin_notification(
        session,
        store_id=principal.partner.store_id,
        bot_instance_id=bot.id,
        category="BOT",
        severity="WARNING",
        title=f"CTV gửi bot mới: {bot.display_name}",
        message=f"Tài khoản {principal.account.username} đang chờ chủ cửa hàng duyệt bot.",
        entity_type="bot_instance",
        entity_id=bot.id,
    )
    session.add(
        AuditLog(
            actor=principal.account.username,
            action="PARTNER_BOT_SUBMITTED",
            entity_type="bot_instance",
            entity_id=bot.id,
        )
    )
    await session.commit()
    return RedirectResponse("/partner/bots?created=1", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/catalog", response_class=HTMLResponse)
async def partner_catalog(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: str = "",
) -> HTMLResponse:
    categories = list(
        await session.scalars(
            select(Category)
            .where(Category.partner_id == principal.partner.id)
            .order_by(Category.name)
        )
    )
    products = list(
        await session.scalars(
            select(Product)
            .options(selectinload(Product.category))
            .where(Product.partner_id == principal.partner.id)
            .order_by(Product.created_at.desc())
        )
    )
    stocks = {
        product.id: int(
            await session.scalar(
                select(func.count(InventoryItem.id)).where(
                    InventoryItem.product_id == product.id,
                    InventoryItem.status == InventoryStatus.AVAILABLE,
                )
            )
            or 0
        )
        for product in products
    }
    options = "".join(
        f"<option value='{category.id}'>{html.escape(category.name)}</option>"
        for category in categories
    )
    rows = (
        "".join(
            f"<tr><td><strong>{html.escape(product.icon_emoji or '🛒')} {html.escape(product.name)}</strong><span class='subtle' style='display:block'>"
            f"{html.escape(product.category.icon_emoji or '📁')} {html.escape(product.category.name)}</span></td><td>{money(product.price_vnd)}</td>"
            f"<td>{money(product.cost_price_vnd)}</td><td>{money(product.price_vnd - product.cost_price_vnd)}</td>"
            f"<td>{(product.profit_share_basis_points if product.profit_share_basis_points is not None else principal.partner.commission_basis_points) / 100:g}%</td>"
            f"<td>{stocks[product.id] if product.product_type == ProductType.AUTO_STOCK else 'Dịch vụ'}</td>"
            f"<td><div class='row-actions'><a class='table-action' href='/partner/products/{product.id}/edit'>Sửa</a>"
            f"""{'<a class="table-action" href="/partner/products/' + str(product.id) + '/inventory">Nhập kho</a>' if product.product_type == ProductType.AUTO_STOCK else ''}"""
            f"</div></td></tr>"
            for product in products
        )
        or "<tr><td colspan='7' class='empty'>Chưa có sản phẩm.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Sản phẩm</h1>
      <p>Bạn tự đặt giá bán, giá nhập và tỷ lệ báo cáo. Dữ liệu giao tự động nằm tại menu Kho hàng.</p></div></section>
      {f"<div class='notice'>{html.escape(notice)}</div>" if notice else ""}
      <div class='forms-grid'><section class='form-panel'><h2>Thêm danh mục</h2>
      <form class='form-grid' method='post' action='/partner/categories'>
      <div class='field field-full'><label for='partner-category-name'>Tên danh mục</label>
      <input id='partner-category-name' name='name' maxlength='255' required></div>
      {catalog_emoji_field("partner-category-icon", None, category=True)}
      <div class='form-actions'><button class='btn' type='submit'>Thêm danh mục</button></div></form></section>
      <section class='form-panel'><h2>Thêm sản phẩm</h2>
      {"<p>Hãy tạo danh mục trước khi thêm sản phẩm.</p>" if not categories else ""}
      <form class='form-grid' method='post' action='/partner/products'>
      <div class='field'><label for='partner-product-category'>Danh mục</label>
      <select id='partner-product-category' name='category_id' required>{options}</select></div>
      <div class='field'><label for='partner-product-name'>Tên sản phẩm</label>
      <input id='partner-product-name' name='name' maxlength='255' required></div>
      {catalog_emoji_field("partner-product-icon", None)}
      <div class='field field-full'><label for='partner-product-description'>Mô tả</label>
      <textarea id='partner-product-description' name='description' maxlength='5000'></textarea>
      <span class='field-hint'>Có thể dùng emoji trực tiếp trong từng dòng mô tả.</span></div>
      <div class='field'><label for='partner-product-price'>Giá bán</label>
      <input id='partner-product-price' type='number' name='price_vnd' min='0' required></div>
      <div class='field'><label for='partner-product-cost'>Giá nhập mặc định</label>
      <input id='partner-product-cost' type='number' name='cost_price_vnd' min='0' required></div>
      <div class='field'><label for='partner-product-share'>CTV hưởng trên lợi nhuận (%)</label>
      <input id='partner-product-share' type='number' name='profit_share_percent' min='0' max='100'
      step='0.01' value='{principal.partner.commission_basis_points / 100:g}' required></div>
      <div class='field'><label for='partner-product-type'>Hình thức</label><select id='partner-product-type'
      name='product_type'><option value='AUTO_STOCK'>Giao tự động</option>
      <option value='MANUAL_SERVICE'>Dịch vụ thủ công</option></select></div>
      <label class='switch-row field-full'><input type='checkbox' name='show_on_shop_home' value='true'>
      <span><strong>Hiện ngay ở Mua hàng</strong><small>Nếu tắt, sản phẩm nằm trong danh mục.</small></span></label>
      <label class='switch-row field-full'><input type='checkbox' name='show_stock_stats' value='true' checked>
      <span><strong>Hiện số còn và đã bán trên bot</strong><small>Đã bán chỉ tính đơn đã giao.</small></span></label>
      <div class='field-hint field-full' id='partner-automatic-note'>Giao tự động lấy trạng thái còn hàng từ Kho hàng; không có công tắc nhận đơn thủ công.</div>
      <label class='switch-row field-full' id='partner-manual-setting' hidden>
      <input type='checkbox' name='is_available' value='true' checked><span><strong>Đang nhận đơn dịch vụ</strong>
      <small>Chỉ áp dụng cho sản phẩm cần CTV xử lý thủ công sau thanh toán.</small></span></label>
      <div class='form-actions'><button class='btn btn-primary' type='submit' {"disabled" if not categories else ""}>Thêm sản phẩm</button></div>
      </form></section></div><section class='surface section-gap'><div class='table-wrap'><table>
      <thead><tr><th>Sản phẩm</th><th>Giá bán</th><th>Giá nhập</th><th>Lãi dự kiến</th>
      <th>Chia CTV</th><th>Kho</th><th>Thao tác</th></tr></thead><tbody>{rows}</tbody></table></div></section>
      <script>(()=>{{const type=document.getElementById('partner-product-type');
      const manual=document.getElementById('partner-manual-setting');
      const automatic=document.getElementById('partner-automatic-note');
      const sync=()=>{{const isManual=type.value==='MANUAL_SERVICE';manual.hidden=!isManual;
      automatic.hidden=isManual;}};type.addEventListener('change',sync);sync();}})();</script>"""
    return HTMLResponse(
        render_partner_page("Sản phẩm", body, "catalog", principal.partner.display_name)
    )


@router.post("/categories")
async def create_partner_category(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
) -> RedirectResponse:
    category = Category(
        store_id=principal.partner.store_id,
        partner_id=principal.partner.id,
        name=name.strip(),
        icon_emoji=catalog_icon_or_400(icon_emoji),
        slug=await unique_partner_slug(session, principal.partner.id, name),
        is_active=True,
    )
    session.add(category)
    await session.commit()
    return RedirectResponse("/partner/catalog", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/products")
async def create_partner_product(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    category_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    price_vnd: Annotated[int, Form(ge=0)],
    cost_price_vnd: Annotated[int, Form(ge=0)],
    profit_share_percent: Annotated[float, Form(ge=0, le=100)],
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    product_type: Annotated[ProductType, Form()] = ProductType.AUTO_STOCK,
    description: Annotated[str, Form(max_length=5000)] = "",
    show_on_shop_home: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
    is_available: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    if product_type == ProductType.API_ACCOUNT:
        raise HTTPException(400, "Sản phẩm API tài khoản chỉ cấu hình tại trang quản trị")
    category = await session.get(Category, category_id)
    if category is None or category.partner_id != principal.partner.id:
        raise HTTPException(400, "Danh mục không thuộc tài khoản CTV")
    product = Product(
        store_id=principal.partner.store_id,
        partner_id=principal.partner.id,
        category_id=category.id,
        name=name.strip(),
        icon_emoji=catalog_icon_or_400(icon_emoji),
        description=description.strip(),
        price_vnd=price_vnd,
        cost_price_vnd=cost_price_vnd,
        profit_share_basis_points=round(profit_share_percent * 100),
        product_type=product_type,
        status=ProductStatus.ACTIVE,
        is_available=True if product_type == ProductType.AUTO_STOCK else is_available,
        show_on_shop_home=show_on_shop_home,
        show_stock_stats=show_stock_stats,
    )
    session.add(product)
    await session.flush()
    await announce_new_product_if_ready(
        session, product=product, created_by=principal.account.username
    )
    session.add(
        AuditLog(
            actor=principal.account.username,
            action="PARTNER_PRODUCT_CREATED",
            entity_type="product",
            entity_id=product.id,
        )
    )
    await session.commit()
    return RedirectResponse(
        "/partner/catalog?notice=Sản phẩm đã được thêm.",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/products/{product_id}/edit", response_class=HTMLResponse)
async def edit_partner_product_page(
    product_id: uuid.UUID,
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    product = await session.get(Product, product_id)
    if product is None or product.partner_id != principal.partner.id:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    body = f"""<section class='page-head compact-head'><div><a class='back-link'
      href='/partner/catalog'>← Sản phẩm & kho</a><h1>Sửa sản phẩm</h1>
      <p>Giá mới không làm thay đổi báo cáo của các đơn cũ.</p></div></section>
      <section class='form-panel' style='max-width:820px'><form class='form-grid' method='post'
      action='/partner/products/{product.id}/edit'><div class='field field-full'>
      <label for='edit-partner-name'>Tên sản phẩm</label><input id='edit-partner-name' name='name'
      value='{html.escape(product.name)}' maxlength='255' required></div>
      {catalog_emoji_field("edit-partner-icon", product.icon_emoji)}
      <div class='field'><label for='edit-partner-price'>Giá bán</label><input id='edit-partner-price'
      type='number' name='price_vnd' min='0' value='{product.price_vnd}' required></div>
      <div class='field'><label for='edit-partner-cost'>Giá nhập mặc định</label><input id='edit-partner-cost'
      type='number' name='cost_price_vnd' min='0' value='{product.cost_price_vnd}' required></div>
      <div class='field'><label for='edit-partner-share'>CTV hưởng trên lợi nhuận (%)</label>
      <input id='edit-partner-share' type='number' name='profit_share_percent' min='0' max='100'
      step='0.01' value='{(product.profit_share_basis_points or 0) / 100:g}' required></div>
      <div class='field'><label for='edit-partner-status'>Trạng thái</label><select
      id='edit-partner-status' name='product_status'><option value='ACTIVE'{" selected" if product.status == ProductStatus.ACTIVE else ""}>Đang bán</option>
      <option value='HIDDEN'{" selected" if product.status == ProductStatus.HIDDEN else ""}>Tạm ẩn</option></select></div>
      {"<div class='field-hint field-full'>Tồn kho quyết định trạng thái còn hàng; sản phẩm giao tự động không có công tắc nhận đơn thủ công.</div>" if product.product_type == ProductType.AUTO_STOCK else f"<label class='switch-row field-full'><input type='checkbox' name='is_available' value='true' {'checked' if product.is_available else ''}><span><strong>Đang nhận đơn dịch vụ</strong><small>Tắt khi tạm ngừng xử lý thủ công.</small></span></label>"}
      <label class='switch-row field-full'><input type='checkbox' name='show_stock_stats' value='true'
      {"checked" if product.show_stock_stats else ""}><span><strong>Hiện số còn và đã bán trên bot</strong>
      <small>Đã bán chỉ tính đơn đã giao.</small></span></label>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>Lưu sản phẩm</button></div>
      </form></section>"""
    return HTMLResponse(
        render_partner_page("Sửa sản phẩm", body, "catalog", principal.partner.display_name)
    )


@router.post("/products/{product_id}/edit")
async def update_partner_product(
    product_id: uuid.UUID,
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    price_vnd: Annotated[int, Form(ge=0)],
    cost_price_vnd: Annotated[int, Form(ge=0)],
    profit_share_percent: Annotated[float, Form(ge=0, le=100)],
    product_status: Annotated[ProductStatus, Form()],
    icon_emoji: Annotated[str | None, Form(max_length=16)] = None,
    is_available: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    product = await session.get(Product, product_id)
    if product is None or product.partner_id != principal.partner.id:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    product.name = name.strip()
    if icon_emoji is not None:
        product.icon_emoji = catalog_icon_or_400(icon_emoji)
    product.price_vnd = price_vnd
    product.cost_price_vnd = cost_price_vnd
    product.profit_share_basis_points = round(profit_share_percent * 100)
    product.status = product_status
    product.is_available = True if product.product_type == ProductType.AUTO_STOCK else is_available
    product.show_stock_stats = show_stock_stats
    await session.flush()
    await announce_new_product_if_ready(
        session, product=product, created_by=principal.account.username
    )
    await session.commit()
    return RedirectResponse(
        "/partner/catalog?notice=Đã cập nhật sản phẩm.",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/products/{product_id}/inventory", response_class=HTMLResponse)
async def partner_inventory_page(
    product_id: uuid.UUID,
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    product = await session.get(Product, product_id)
    if (
        product is None
        or product.partner_id != principal.partner.id
        or product.product_type != ProductType.AUTO_STOCK
    ):
        raise HTTPException(404, "Không tìm thấy kho sản phẩm")
    available = int(
        await session.scalar(
            select(func.count(InventoryItem.id)).where(
                InventoryItem.product_id == product.id,
                InventoryItem.status == InventoryStatus.AVAILABLE,
            )
        )
        or 0
    )
    body = f"""<section class='page-head'><div><a class='back-link' href='/partner/inventory'>
      ← Kho hàng</a><h1>Nhập kho</h1><p>{html.escape(product.name)} · còn {available}</p></div></section>
      <section class='form-panel' style='max-width:760px'><form class='form-grid' method='post'
      action='/partner/products/{product.id}/inventory'><div class='field'>
      <label for='inventory-cost'>Giá nhập của lô này</label><input id='inventory-cost' type='number'
      name='cost_vnd' min='0' value='{product.cost_price_vnd}' required></div>
      <div class='field field-full'><label for='inventory-lines'>Dữ liệu giao hàng</label>
      <textarea id='inventory-lines' name='payloads' rows='12' required></textarea>
      <span class='field-hint'>Mỗi dòng là một tài khoản hoặc mã; dữ liệu được mã hóa trước khi lưu.
      Bot tự thông báo có hàng mới cho khách đang bật nhận tin.</span></div>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>{icon("upload", 18)} Nhập kho</button></div>
      </form></section>"""
    return HTMLResponse(
        render_partner_page("Nhập kho", body, "inventory", principal.partner.display_name)
    )


@router.post("/products/{product_id}/inventory")
async def import_partner_inventory(
    product_id: uuid.UUID,
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    payloads: Annotated[str, Form(min_length=1)],
    cost_vnd: Annotated[int, Form(ge=0)],
) -> RedirectResponse:
    product = await session.get(Product, product_id)
    if (
        product is None
        or product.partner_id != principal.partner.id
        or product.product_type != ProductType.AUTO_STOCK
    ):
        raise HTTPException(404, "Không tìm thấy kho sản phẩm")
    lines = [line.strip() for line in payloads.splitlines() if line.strip()]
    session.add_all(
        [
            InventoryItem(
                product_id=product.id,
                encrypted_payload=encrypt_secret(line),
                cost_vnd=cost_vnd,
                status=InventoryStatus.AVAILABLE,
            )
            for line in lines
        ]
    )
    await session.flush()
    if not await announce_new_product_if_ready(
        session, product=product, created_by=principal.account.username
    ):
        await queue_stock_added_notifications(
            session, product=product, added_count=len(lines), created_by=principal.account.username
        )
    await session.commit()
    return RedirectResponse(
        "/partner/inventory",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/inventory", response_class=HTMLResponse)
async def partner_inventory_overview(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    products = list(
        await session.scalars(
            select(Product)
            .options(selectinload(Product.category))
            .where(
                Product.partner_id == principal.partner.id,
                Product.product_type == ProductType.AUTO_STOCK,
            )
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
    rows = (
        "".join(
            f"<tr><td><strong>{html.escape(product.name)}</strong>"
            f"<span class='subtle' style='display:block'>{html.escape(product.category.name)}</span></td>"
            f"<td><strong>{counts[product.id].get(InventoryStatus.AVAILABLE, 0)}</strong></td>"
            f"<td>{counts[product.id].get(InventoryStatus.RESERVED, 0)}</td>"
            f"<td>{counts[product.id].get(InventoryStatus.SOLD, 0)}</td>"
            f"<td><a class='btn' href='/partner/products/{product.id}/inventory'>Nhập thêm</a></td></tr>"
            for product in products
        )
        or "<tr><td colspan='5' class='empty'>Chưa có sản phẩm giao tự động.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Kho hàng</h1>
      <p>Kho chỉ chứa dữ liệu cho sản phẩm giao tự động và được tách riêng theo tài khoản CTV.</p></div></section>
      <section class='surface'><header class='surface-head'><div><h2>Tồn kho của bạn</h2>
      <p>Sản phẩm hết dữ liệu tự chuyển sang trạng thái hết hàng.</p></div>
      <a class='btn' href='/partner/catalog'>Quản lý sản phẩm</a></header><div class='table-wrap'><table>
      <thead><tr><th>Sản phẩm</th><th>Có thể giao</th><th>Đang giữ</th><th>Đã bán</th>
      <th>Thao tác</th></tr></thead><tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(
        render_partner_page("Kho hàng", body, "inventory", principal.partner.display_name)
    )


@router.get("/orders", response_class=HTMLResponse)
async def partner_orders(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    orders = list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items), selectinload(Order.user))
            .where(Order.partner_id == principal.partner.id)
            .order_by(Order.created_at.desc())
            .limit(200)
        )
    )
    refunds_by_order = (
        dict(
            (
                await session.execute(
                    select(WarrantyRefund.order_id, func.sum(WarrantyRefund.amount_vnd))
                    .where(
                        WarrantyRefund.transferred_at.is_not(None),
                        WarrantyRefund.order_id.in_([order.id for order in orders]),
                    )
                    .group_by(WarrantyRefund.order_id)
                )
            ).all()
        )
        if orders
        else {}
    )
    rows = (
        "".join(
            f"<tr><td><strong>{order.order_code}</strong></td><td>"
            f"{html.escape(order.items[0].product_name_snapshot if order.items else '—')}</td>"
            f"<td>{html.escape(order.user.telegram_username or str(order.user.telegram_user_id))}</td>"
            f"<td>{money(order.total_vnd - int(refunds_by_order.get(order.id, 0)))}</td><td>{money(sum(item.cost_price_vnd_snapshot * item.quantity for item in order.items))}</td>"
            f"<td><span class='badge {'badge-success' if order.status in (OrderStatus.PAID, OrderStatus.FULFILLED) else 'badge-neutral'}'>{order_status_label(order.status)}</span></td></tr>"
            for order in orders
        )
        or "<tr><td colspan='6' class='empty'>Chưa có đơn hàng.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Đơn hàng</h1>
      <p>Chỉ hiển thị đơn phát sinh từ sản phẩm và bot thuộc tài khoản của bạn.</p></div></section>
      <section class='surface'><div class='table-wrap'><table><thead><tr><th>Mã đơn</th>
      <th>Sản phẩm</th><th>Khách</th><th>Doanh thu</th><th>Giá vốn</th><th>Trạng thái</th>
      </tr></thead><tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(
        render_partner_page("Đơn hàng", body, "orders", principal.partner.display_name)
    )


@router.get("/customers", response_class=HTMLResponse)
async def partner_customers(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> HTMLResponse:
    customers = list(
        await session.scalars(
            select(User)
            .join(BotSubscriber, BotSubscriber.user_id == User.id)
            .join(BotInstance, BotInstance.id == BotSubscriber.bot_instance_id)
            .where(BotInstance.partner_id == principal.partner.id)
            .distinct()
            .order_by(User.last_seen_at.desc())
        )
    )
    wallets = {
        wallet.user_id: wallet
        for wallet in await session.scalars(
            select(Wallet).where(Wallet.partner_id == principal.partner.id)
        )
    }
    order_stats = {
        user_id: (count, revenue or 0)
        for user_id, count, revenue in (
            await session.execute(
                select(
                    Order.user_id,
                    func.count(Order.id),
                    func.sum(Order.total_vnd),
                )
                .where(Order.partner_id == principal.partner.id)
                .group_by(Order.user_id)
            )
        ).all()
    }
    rows = (
        "".join(
            f"<tr><td><a class='table-action' href='/partner/customers/{user.id}'><strong>"
            f"{html.escape(' '.join(filter(None, [user.first_name, user.last_name])) or 'Khách Telegram')}</strong></a>"
            f"<span class='subtle' style='display:block'>@{html.escape(user.telegram_username or 'không_username')}</span></td>"
            f"<td>{user.telegram_user_id}</td><td>{order_stats.get(user.id, (0, 0))[0]}</td>"
            f"<td>{money(order_stats.get(user.id, (0, 0))[1])}</td>"
            f"<td><strong>{money(wallets[user.id].balance_vnd if user.id in wallets else 0)}</strong></td>"
            f"<td><a class='table-action' href='/partner/customers/{user.id}'>Quản lý</a></td></tr>"
            for user in customers
        )
        or "<tr><td colspan='6' class='empty'>Chưa có khách nào bấm /start trên bot của bạn.</td></tr>"
    )
    body = f"""<section class='page-head'><div><h1>Khách hàng</h1>
      <p>Chỉ hiển thị người đã tương tác với bot của bạn. Số dư được tách riêng theo CTV.</p></div></section>
      <section class='surface'><div class='table-wrap'><table><thead><tr><th>Khách</th>
      <th>Telegram User ID</th><th>Đơn</th><th>Giá trị đơn</th><th>Số dư CTV</th><th></th>
      </tr></thead><tbody>{rows}</tbody></table></div></section>"""
    return HTMLResponse(
        render_partner_page("Khách hàng", body, "customers", principal.partner.display_name)
    )


@router.get("/customers/{user_id}", response_class=HTMLResponse)
async def partner_customer_detail(
    user_id: uuid.UUID,
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    saved: bool = False,
    sent: bool = False,
    error: str = "",
) -> HTMLResponse:
    user = await session.get(User, user_id)
    customer_bots = await partner_customer_bots(session, principal.partner.id, user_id)
    if user is None or not customer_bots:
        raise HTTPException(404, "Khách không thuộc tài khoản CTV")
    wallet = await session.scalar(
        select(Wallet).where(
            Wallet.user_id == user.id,
            Wallet.partner_id == principal.partner.id,
        )
    )
    entries = (
        list(
            await session.scalars(
                select(WalletLedger)
                .where(WalletLedger.wallet_id == wallet.id)
                .order_by(WalletLedger.created_at.desc())
                .limit(30)
            )
        )
        if wallet
        else []
    )
    orders = list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items))
            .where(
                Order.user_id == user.id,
                Order.partner_id == principal.partner.id,
            )
            .order_by(Order.created_at.desc())
            .limit(30)
        )
    )
    order_rows = (
        "".join(
            f"<tr><td><strong>{order.order_code}</strong></td><td>"
            f"{html.escape(order.items[0].product_name_snapshot if order.items else '—')}</td>"
            f"<td>{money(order.total_vnd)}</td>"
            f"<td>{order_badge(order.status, order_status_label(order.status))}</td></tr>"
            for order in orders
        )
        or "<tr><td colspan='4' class='empty'>Khách chưa có đơn tại CTV này.</td></tr>"
    )
    ledger_rows = (
        "".join(
            f"<tr><td>{entry.created_at.strftime('%d/%m/%Y %H:%M')}</td>"
            f"<td><strong>{'+' if entry.amount_vnd > 0 else ''}{money(entry.amount_vnd)}</strong></td>"
            f"<td>{money(entry.balance_after_vnd)}</td><td>{html.escape(entry.reason)}</td></tr>"
            for entry in entries
        )
        or "<tr><td colspan='4' class='empty'>Chưa có biến động số dư.</td></tr>"
    )
    bot_options = "".join(
        f"<option value='{bot.id}'>{html.escape(bot.display_name)}</option>"
        for bot, _subscriber in customer_bots
        if bot.is_enabled and bot.approval_status == BotApprovalStatus.APPROVED
    )
    display_name = html.escape(
        " ".join(filter(None, [user.first_name, user.last_name])) or "Khách Telegram"
    )
    body = f"""<section class='page-head compact-head'><div>
      <a class='back-link' href='/partner/customers'>← Khách hàng</a><h1>{display_name}</h1>
      <p>@{html.escape(user.telegram_username or "không_username")} · ID {user.telegram_user_id}</p></div>
      <div><span class='subtle'>Số dư tại CTV</span><strong style='display:block;font-size:26px'>
      {money(wallet.balance_vnd if wallet else 0)}</strong></div></section>
      {"<div class='notice'>Đã ghi biến động số dư.</div>" if saved else ""}
      {"<div class='notice'>Đã gửi tin nhắn riêng.</div>" if sent else ""}
      {f"<div class='notice notice-error'>{html.escape(error)}</div>" if error else ""}
      <div class='detail-grid'><section class='form-panel'><h2>Cộng hoặc trừ số dư</h2>
      <p>Dùng cho bảo hành, hoàn tiền nội bộ hoặc điều chỉnh có căn cứ.</p>
      <form class='form-grid' method='post' action='/partner/customers/{user.id}/wallet'>
      <div class='field field-full'><label for='partner-wallet-amount'>Số tiền</label>
      <input id='partner-wallet-amount' type='number' name='amount_vnd' step='1000'
      min='-100000000' max='100000000' placeholder='100000 hoặc -50000' required></div>
      <div class='field field-full'><label for='partner-wallet-reason'>Lý do</label>
      <input id='partner-wallet-reason' name='reason' minlength='3' maxlength='500'
      placeholder='Bảo hành đơn DH…' required></div>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>Ghi biến động</button></div>
      </form></section><section class='form-panel'><h2>Nhắn riêng cho khách</h2>
      <p>Tin được gửi ngay bằng bot mà khách đã từng sử dụng.</p>
      <form class='form-grid' method='post' action='/partner/customers/{user.id}/message'>
      <div class='field field-full'><label for='partner-message-bot'>Bot gửi</label>
      <select id='partner-message-bot' name='bot_instance_id' required>{bot_options}</select></div>
      <div class='field field-full'><label for='partner-private-message'>Nội dung</label>
      <textarea id='partner-private-message' name='message' minlength='2' maxlength='4000'
      placeholder='Thông tin bảo hành hoặc hỗ trợ riêng…' required></textarea></div>
      <div class='form-actions'><button class='btn btn-primary' type='submit' {"disabled" if not bot_options else ""}>Gửi tin riêng</button></div>
      </form></section></div><section class='surface section-gap'><header class='surface-head'>
      <div><h2>Biến động số dư</h2><p>30 thay đổi gần nhất</p></div></header><div class='table-wrap'><table>
      <thead><tr><th>Thời gian</th><th>Biến động</th><th>Số dư sau</th><th>Lý do</th></tr></thead>
      <tbody>{ledger_rows}</tbody></table></div></section><section class='surface section-gap'>
      <header class='surface-head'><div><h2>Đơn hàng</h2><p>Chỉ đơn thuộc CTV này</p></div></header>
      <div class='table-wrap'><table><thead><tr><th>Mã đơn</th><th>Sản phẩm</th><th>Giá trị</th>
      <th>Trạng thái</th></tr></thead><tbody>{order_rows}</tbody></table></div></section>"""
    return HTMLResponse(
        render_partner_page("Chi tiết khách", body, "customers", principal.partner.display_name)
    )


@router.post("/customers/{user_id}/wallet")
async def adjust_partner_customer_wallet(
    user_id: uuid.UUID,
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    amount_vnd: Annotated[int, Form(ge=-100_000_000, le=100_000_000)],
    reason: Annotated[str, Form(min_length=3, max_length=500)],
) -> RedirectResponse:
    if not await partner_customer_bots(session, principal.partner.id, user_id):
        raise HTTPException(404, "Khách không thuộc tài khoản CTV")
    try:
        wallet = await adjust_wallet(
            session,
            user_id=user_id,
            partner_id=principal.partner.id,
            amount_vnd=amount_vnd,
            reason=f"CTV {principal.account.username}: {reason.strip()}",
            idempotency_key=f"partner:{principal.partner.id}:{uuid.uuid4()}",
        )
    except ValueError as exc:
        await session.rollback()
        return RedirectResponse(
            f"/partner/customers/{user_id}?error=" + quote(str(exc)),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    session.add(
        AuditLog(
            actor=principal.account.username,
            action="PARTNER_WALLET_ADJUSTED",
            entity_type="user",
            entity_id=user_id,
            reason=reason.strip(),
            details={
                "partner_id": str(principal.partner.id),
                "amount_vnd": amount_vnd,
                "balance_after_vnd": wallet.balance_vnd,
            },
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/partner/customers/{user_id}?saved=1",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/customers/{user_id}/message")
async def message_partner_customer(
    user_id: uuid.UUID,
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    bot_instance_id: Annotated[uuid.UUID, Form()],
    message: Annotated[str, Form(min_length=2, max_length=4000)],
) -> RedirectResponse:
    customer_bots = await partner_customer_bots(session, principal.partner.id, user_id)
    pair = next(
        (
            (bot, subscriber)
            for bot, subscriber in customer_bots
            if bot.id == bot_instance_id
            and bot.is_enabled
            and bot.approval_status == BotApprovalStatus.APPROVED
        ),
        None,
    )
    if pair is None or pair[0].token_encrypted is None:
        raise HTTPException(400, "Bot gửi tin không hợp lệ")
    bot_instance, subscriber = pair
    telegram_bot = Bot(
        token=decrypt_secret(bot_instance.token_encrypted),
        default=DefaultBotProperties(parse_mode="HTML"),
    )
    try:
        sent_message = await telegram_bot.send_message(
            subscriber.telegram_chat_id, html.escape(message.strip())
        )
    except Exception as exc:
        return RedirectResponse(
            f"/partner/customers/{user_id}?error="
            + quote(f"Telegram chưa gửi được tin: {str(exc)[:180]}"),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    finally:
        await telegram_bot.session.close()
    session.add(
        AuditLog(
            actor=principal.account.username,
            action="PARTNER_PRIVATE_MESSAGE_SENT",
            entity_type="user",
            entity_id=user_id,
            details={
                "partner_id": str(principal.partner.id),
                "bot_id": str(bot_instance.id),
                "telegram_message_id": sent_message.message_id,
                "message_preview": message.strip()[:120],
            },
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/partner/customers/{user_id}?sent=1",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/notifications")
async def legacy_partner_notifications(
    _: Annotated[PartnerPrincipal, Depends(require_partner)],
) -> RedirectResponse:
    return RedirectResponse("/partner/customers", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/account", response_class=HTMLResponse)
async def partner_account(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    saved: bool = False,
    error: bool = False,
) -> HTMLResponse:
    body = f"""<section class='page-head'><div><h1>Tài khoản</h1>
      <p>Đổi mật khẩu đăng nhập CTV. Chủ cửa hàng vẫn có thể tạm dừng tài khoản này.</p></div></section>
      {"<div class='notice'>Đã đổi mật khẩu.</div>" if saved else ""}
      {"<div class='notice notice-error'>Mật khẩu hiện tại không đúng.</div>" if error else ""}
      <section class='form-panel' style='max-width:680px'><h2>Bảo mật đăng nhập</h2>
      <form class='form-grid' method='post' action='/partner/account/password'>
      <div class='field field-full'><label>Tài khoản</label>
      <input value='{html.escape(principal.account.username)}' disabled></div>
      <div class='field field-full'><label for='current-password'>Mật khẩu hiện tại</label>
      <input id='current-password' type='password' name='current_password' autocomplete='current-password' required></div>
      <div class='field field-full'><label for='new-password'>Mật khẩu mới</label>
      <input id='new-password' type='password' name='new_password' minlength='10' maxlength='128' autocomplete='new-password' required></div>
      <div class='form-actions'><button class='btn btn-primary' type='submit'>Đổi mật khẩu</button></div>
      </form></section>"""
    return HTMLResponse(
        render_partner_page("Tài khoản", body, "account", principal.partner.display_name)
    )


@router.post("/account/password")
async def update_partner_password(
    principal: Annotated[PartnerPrincipal, Depends(require_partner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    current_password: Annotated[str, Form(min_length=1, max_length=128)],
    new_password: Annotated[str, Form(min_length=10, max_length=128)],
) -> RedirectResponse:
    if not await asyncio.to_thread(
        verify_password, current_password, principal.account.password_hash
    ):
        return RedirectResponse("/partner/account?error=1", status_code=status.HTTP_303_SEE_OTHER)
    principal.account.password_hash = await asyncio.to_thread(hash_password, new_password)
    principal.account.must_change_password = False
    session.add(
        AuditLog(
            actor=principal.account.username,
            action="PARTNER_PASSWORD_CHANGED",
            entity_type="admin_account",
            entity_id=principal.account.id,
        )
    )
    await session.commit()
    return RedirectResponse("/partner/account?saved=1", status_code=status.HTTP_303_SEE_OTHER)
