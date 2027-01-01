"""Trang làm việc của CTV (/partner), giao diện chung với /admin-moi (templates/ctv/).

Mỗi truy vấn lọc theo principal.partner: CTV chỉ thấy bot, hàng, đơn, khách của chính mình. Nguồn
API riêng, Shop chính và liên kết Telegram ở app/web/partner_sources.py.
"""

import asyncio
import hashlib
import hmac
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
    AdminRole,
    BotApprovalStatus,
    BotInstance,
    BotPaymentAccount,
    BotSubscriber,
    Partner,
    PartnerStatus,
    PaymentAccount,
)
from app.models.partner_shop import PartnerShopLink
from app.models.payment import Wallet, WalletLedger
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierPricingMode,
    SupplierProduct,
)
from app.models.user import User
from app.models.warranty import WarrantyRefund
from app.services.admin_auth import hash_password, read_session_token, verify_password
from app.services.admin_notifications import add_admin_notification
from app.services.catalog import get_stock_count
from app.services.catalog_icons import normalize_catalog_icon
from app.services.notifications import (
    announce_new_product_if_ready,
    queue_stock_added_notifications,
)
from app.services.order_display import order_status_label
from app.services.partner_shop import wallet_balance
from app.services.payments import adjust_wallet
from app.services.shop_client import CUSTOM
from app.services.supplier_orders import reprice_from_sources
from app.web.moi.core import DEFAULT_PREFS, ENV, vnd

router = APIRouter(prefix="/partner", tags=["partner"])
LOGIN = "/admin-moi/dang-nhap"
CSRF_COOKIE = "ctv_csrf"
PAID = (OrderStatus.PAID, OrderStatus.FULFILLED)
ORDER_TONE = {
    OrderStatus.PENDING_PAYMENT: "warn",
    OrderStatus.PAID: "warn",
    OrderStatus.FULFILLED: "ok",
    OrderStatus.PAID_OUT_OF_STOCK: "bad",
}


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
            headers={"Location": LOGIN},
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
            headers={"Location": LOGIN},
        )
    return PartnerPrincipal(account=account, partner=partner)


Principal = Annotated[PartnerPrincipal, Depends(require_partner)]
Session = Annotated[AsyncSession, Depends(get_session)]


def _token(nonce: str, principal: PartnerPrincipal) -> str:
    message = f"ctv-csrf|{nonce}|{principal.account.id}".encode()
    return hmac.new(get_settings().app_secret.encode(), message, hashlib.sha256).hexdigest()[:40]


async def checked_partner(
    request: Request, principal: Principal, csrf: Annotated[str, Form()] = ""
) -> PartnerPrincipal:
    """Mọi form POST của CTV: đang đăng nhập, còn hoạt động và mã CSRF đúng."""
    nonce = request.cookies.get(CSRF_COOKIE, "")
    if not nonce or not hmac.compare_digest(csrf.encode(), _token(nonce, principal).encode()):
        raise HTTPException(403, "Phiên làm việc đã đổi, hãy tải lại trang rồi thử lại")
    return principal


Checked = Annotated[PartnerPrincipal, Depends(checked_partner)]


def page(
    request: Request, principal: PartnerPrincipal, template: str, title: str, section: str, **context
) -> HTMLResponse:
    nonce = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(24)
    response = HTMLResponse(
        ENV.get_template(f"ctv/{template}").render(
            title=title, section=section, partner=principal.partner, account=principal.account,
            csrf=_token(nonce, principal), prefs=DEFAULT_PREFS, **context,
        ),
        headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin"},
    )
    if not request.cookies.get(CSRF_COOKIE):
        response.set_cookie(
            CSRF_COOKIE, nonce, httponly=True, secure=get_settings().is_production,
            samesite="strict", path="/partner",
        )
    return response


def go(target: str, ok: str = "", loi: str = "") -> RedirectResponse:
    """Về trang `target` kèm một dòng báo (moi.js hiện rồi tự bỏ khỏi địa chỉ)."""
    path, _, frag = target.partition("#")
    if ok or loi:
        path += ("&" if "?" in path else "?") + ("ok=" + quote(ok) if ok else "loi=" + quote(loi))
    return RedirectResponse(path + (f"#{frag}" if frag else ""), status_code=303)


async def own_product(session: AsyncSession, principal: PartnerPrincipal, product_id) -> Product:
    product = await session.get(Product, product_id)
    if product is None or product.partner_id != principal.partner.id:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    return product


async def own_categories(session: AsyncSession, principal: PartnerPrincipal) -> list[Category]:
    return list(
        await session.scalars(
            select(Category)
            .where(Category.partner_id == principal.partner.id)
            .order_by(Category.sort_order, Category.name)
        )
    )


async def links_of(session: AsyncSession, product_ids) -> dict[uuid.UUID, list[tuple]]:
    """sản phẩm → [(liên kết, nguồn)] theo thứ tự ưu tiên; chỉ nguồn của chính CTV có hàng này."""
    found: dict[uuid.UUID, list[tuple]] = {}
    for mapping, connection in await session.execute(
        select(SupplierProduct, SupplierConnection)
        .join(SupplierConnection, SupplierConnection.id == SupplierProduct.supplier_id)
        .join(Product, Product.id == SupplierProduct.product_id)
        .where(
            SupplierProduct.product_id.in_(product_ids),
            SupplierConnection.partner_id == Product.partner_id,
        )
        .order_by(SupplierProduct.priority)
    ):
        found.setdefault(mapping.product_id, []).append((mapping, connection))
    return found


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


@router.get("")
async def partner_dashboard(request: Request, principal: Principal, session: Session):
    pid = principal.partner.id

    async def count(model, *where) -> int:
        return int(
            await session.scalar(select(func.count(model.id)).where(model.partner_id == pid, *where))
            or 0
        )

    revenue, cost = (
        await session.execute(
            select(
                func.coalesce(func.sum(OrderItem.unit_price_vnd * OrderItem.quantity), 0),
                func.coalesce(func.sum(OrderItem.cost_price_vnd_snapshot * OrderItem.quantity), 0),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .where(Order.partner_id == pid, Order.status.in_(PAID))
        )
    ).one()
    refunded = int(
        await session.scalar(
            select(func.coalesce(func.sum(WarrantyRefund.amount_vnd), 0))
            .join(Order, Order.id == WarrantyRefund.order_id)
            .where(Order.partner_id == pid, WarrantyRefund.transferred_at.is_not(None))
        )
        or 0
    )
    link = await session.scalar(select(PartnerShopLink).where(PartnerShopLink.partner_id == pid))
    user = await session.get(User, link.user_id) if link and link.user_id else None
    bots = list(await session.scalars(select(BotInstance).where(BotInstance.partner_id == pid)))
    return page(
        request, principal, "tong_quan.html", "Tổng quan", "tong-quan",
        revenue=int(revenue) - refunded, cost=int(cost), profit=int(revenue) - refunded - int(cost),
        refunded=refunded, n_orders=await count(Order), n_products=await count(Product),
        n_review=len(await review_jobs(session, principal)),
        tele=user, wallet=await wallet_balance(session, user.id) if user else 0, bots=bots,
        bot_waiting=bool(bots) and all(b.approval_status == BotApprovalStatus.PENDING for b in bots),
    )


@router.get("/menu")
async def partner_menu(request: Request, principal: Principal):
    return page(request, principal, "menu.html", "Menu", "menu")


@router.get("/bots")
async def partner_bots(request: Request, principal: Principal, session: Session):
    bots = list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.partner_id == principal.partner.id)
            .order_by(BotInstance.created_at.desc())
        )
    )
    accounts = {
        bot_id: account
        for bot_id, account in await session.execute(
            select(BotPaymentAccount.bot_instance_id, PaymentAccount)
            .join(PaymentAccount, PaymentAccount.id == BotPaymentAccount.payment_account_id)
            .join(BotInstance, BotInstance.id == BotPaymentAccount.bot_instance_id)
            .where(
                BotInstance.partner_id == principal.partner.id,
                PaymentAccount.partner_id == principal.partner.id,  # không lộ tài khoản của shop
                BotPaymentAccount.is_enabled.is_(True),
            )
        )
    }
    states = {
        BotApprovalStatus.PENDING: ("warn", "Chờ duyệt"),
        BotApprovalStatus.REJECTED: ("bad", "Bị từ chối"),
    }
    return page(
        request, principal, "bot.html", "Bot của tôi", "bot",
        rows=[
            {
                "b": b,
                "st": states.get(b.approval_status)
                or (("ok", "Đang bán") if b.is_enabled else ("idle", "Đang tắt")),
                "bank": accounts.get(b.id),
            }
            for b in bots
        ],
    )


@router.post("/bots")
async def create_partner_bot(
    principal: Checked,
    session: Session,
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    telegram_username: Annotated[str, Form(min_length=5, max_length=64)],
    bot_token: Annotated[str, Form(min_length=20, max_length=255)],
) -> RedirectResponse:
    normalized_username = telegram_username.strip().removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,64}", normalized_username):
        return go("/partner/bots", loi="Username bot không đúng định dạng Telegram")
    try:
        telegram_bot_id = int(bot_token.strip().split(":", 1)[0])
    except (ValueError, IndexError):
        return go("/partner/bots", loi="Token BotFather không đúng định dạng")
    if await session.scalar(
        select(BotInstance).where(BotInstance.telegram_bot_id == telegram_bot_id)
    ):
        return go("/partner/bots", loi="Bot này đã có trong hệ thống")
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
    return go("/partner/bots", ok="Đã gửi bot, chờ duyệt")


@router.get("/catalog")
async def partner_catalog(request: Request, principal: Principal, session: Session):
    products = list(
        await session.scalars(
            select(Product)
            .options(selectinload(Product.category))
            .where(Product.partner_id == principal.partner.id)
            .order_by(Product.created_at.desc())
        )
    )
    links = await links_of(session, [p.id for p in products])
    return page(
        request, principal, "san_pham.html", "Sản phẩm", "san-pham",
        categories=await own_categories(session, principal),
        rows=[
            {
                "p": p,
                "auto": p.product_type == ProductType.AUTO_STOCK,
                "stock": await get_stock_count(session, p.id)
                if p.product_type == ProductType.AUTO_STOCK else None,
                "sources": [c.display_name for _, c in links.get(p.id, [])],
                "active": p.status == ProductStatus.ACTIVE,
            }
            for p in products
        ],
    )


@router.post("/categories")
async def create_partner_category(
    principal: Checked,
    session: Session,
    name: Annotated[str, Form(min_length=1, max_length=255)],
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
) -> RedirectResponse:
    if not name.strip():
        return go("/partner/catalog", loi="Nhập tên danh mục")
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
    return go("/partner/catalog", ok="Đã thêm danh mục")


@router.post("/products")
async def create_partner_product(
    principal: Checked,
    session: Session,
    category_id: Annotated[uuid.UUID, Form()],
    name: Annotated[str, Form(min_length=1, max_length=255)],
    price_vnd: Annotated[int, Form(ge=0)],
    cost_price_vnd: Annotated[int, Form(ge=0)],
    icon_emoji: Annotated[str, Form(max_length=16)] = "",
    product_type: Annotated[ProductType, Form()] = ProductType.AUTO_STOCK,
    description: Annotated[str, Form(max_length=5000)] = "",
    show_on_shop_home: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
    is_available: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    if product_type == ProductType.API_ACCOUNT:
        raise HTTPException(400, "Loại sản phẩm không hợp lệ")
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
    return go("/partner/catalog", ok="Đã thêm sản phẩm")


@router.get("/products/{product_id}/edit")
async def edit_partner_product_page(
    product_id: uuid.UUID, request: Request, principal: Principal, session: Session
):
    product = await own_product(session, principal, product_id)
    links = (await links_of(session, [product.id])).get(product.id, [])
    return page(
        request, principal, "san_pham_sua.html", product.name, "san-pham",
        p=product, auto=product.product_type == ProductType.AUTO_STOCK, links=links,
        markup=links[0][0].markup_value if links else 0,
    )


@router.post("/products/{product_id}/edit")
async def update_partner_product(
    product_id: uuid.UUID,
    principal: Checked,
    session: Session,
    name: Annotated[str, Form(min_length=1, max_length=255)],
    product_status: Annotated[ProductStatus, Form()],
    price_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)] = 0,
    cost_price_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)] = 0,
    markup_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)] = 0,
    description: Annotated[str | None, Form(max_length=5000)] = None,
    show_on_shop_home: Annotated[bool, Form()] = False,
    icon_emoji: Annotated[str | None, Form(max_length=16)] = None,
    is_available: Annotated[bool, Form()] = False,
    show_stock_stats: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    product = await own_product(session, principal, product_id)
    if product_status not in (ProductStatus.ACTIVE, ProductStatus.HIDDEN):
        raise HTTPException(400, "Trạng thái không hợp lệ")
    product.name = name.strip() or product.name
    if icon_emoji is not None:
        product.icon_emoji = catalog_icon_or_400(icon_emoji)
    links = (await links_of(session, [product.id])).get(product.id, [])
    if links:  # giá bán = giá lấy hàng + tiền lãi, tự đổi theo nguồn
        for mapping, _ in links:
            mapping.pricing_mode = SupplierPricingMode.FIXED
            mapping.markup_value = markup_vnd
        await session.flush()
        await reprice_from_sources(session, product, links[0][0])
    else:
        product.price_vnd, product.cost_price_vnd = price_vnd, cost_price_vnd
    if description is not None:
        product.description = description.strip()
    product.show_on_shop_home = show_on_shop_home
    product.status = product_status
    product.is_available = True if product.product_type == ProductType.AUTO_STOCK else is_available
    product.show_stock_stats = show_stock_stats
    await session.flush()
    await announce_new_product_if_ready(
        session, product=product, created_by=principal.account.username
    )
    await session.commit()
    return go("/partner/catalog", ok="Đã lưu sản phẩm")


@router.get("/products/{product_id}/inventory")
async def partner_inventory_page(
    product_id: uuid.UUID, request: Request, principal: Principal, session: Session
):
    product = await own_product(session, principal, product_id)
    if product.product_type != ProductType.AUTO_STOCK:
        raise HTTPException(404, "Không tìm thấy kho sản phẩm")
    return page(
        request, principal, "nhap_kho.html", "Nhập kho", "kho", p=product,
        linked=bool((await links_of(session, [product.id])).get(product.id)),
        available=int(
            await session.scalar(
                select(func.count(InventoryItem.id)).where(
                    InventoryItem.product_id == product.id,
                    InventoryItem.status == InventoryStatus.AVAILABLE,
                )
            ) or 0
        ),
    )


@router.post("/products/{product_id}/inventory")
async def import_partner_inventory(
    product_id: uuid.UUID,
    principal: Checked,
    session: Session,
    payloads: Annotated[str, Form(min_length=1, max_length=1_000_000)],
    cost_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)],
) -> RedirectResponse:
    product = await session.get(Product, product_id)
    if (
        product is None
        or product.partner_id != principal.partner.id
        or product.product_type != ProductType.AUTO_STOCK
    ):
        raise HTTPException(404, "Không tìm thấy kho sản phẩm")
    back = f"/partner/products/{product.id}/inventory"
    if (await links_of(session, [product.id])).get(product.id):
        return go(back, loi="Sản phẩm này đang tự lấy hàng từ API, không cần nhập kho")
    lines = [line.strip() for line in payloads.splitlines() if line.strip()]
    if not 0 < len(lines) <= 5000:
        return go(back, loi="Mỗi lần nhập từ 1 đến 5.000 dòng")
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
    return go("/partner/inventory", ok=f"Đã nhập {len(lines)} dòng vào kho")


@router.get("/inventory")
async def partner_inventory_overview(request: Request, principal: Principal, session: Session):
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
    counts: dict = {}
    for product_id, state, n in await session.execute(
        select(InventoryItem.product_id, InventoryItem.status, func.count(InventoryItem.id))
        .join(Product, Product.id == InventoryItem.product_id)
        .where(Product.partner_id == principal.partner.id)
        .group_by(InventoryItem.product_id, InventoryItem.status)
    ):
        counts.setdefault(product_id, {})[state.value] = n
    links = await links_of(session, [p.id for p in products])
    return page(
        request, principal, "kho.html", "Kho hàng", "kho",
        rows=[{"p": p, "n": counts.get(p.id, {}), "linked": p.id in links} for p in products],
    )


async def review_jobs(session: AsyncSession, principal: PartnerPrincipal) -> dict:
    """Đơn đã trả tiền mà chưa rõ kết quả lấy hàng: đơn → (việc lấy hàng, nguồn của CTV)."""
    return {
        job.order_id: (job, connection)
        for job, connection in await session.execute(
            select(SupplierOrder, SupplierConnection)
            .join(Order, Order.id == SupplierOrder.order_id)
            .join(SupplierConnection, SupplierConnection.id == SupplierOrder.supplier_id)
            .where(
                Order.partner_id == principal.partner.id,
                SupplierConnection.partner_id == principal.partner.id,
                SupplierOrder.status == SupplierOrderStatus.REVIEW,
            )
        )
    }


@router.get("/orders")
async def partner_orders(request: Request, principal: Principal, session: Session):
    waiting = await review_jobs(session, principal)
    base = (
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.user))
        .where(Order.partner_id == principal.partner.id)
        .order_by(Order.created_at.desc())
    )
    orders = list(await session.scalars(base.limit(200)))
    shown = {o.id for o in orders}
    if older := [x for x in waiting if x not in shown]:
        orders += list(await session.scalars(base.where(Order.id.in_(older))))
    refunds = dict(
        (
            await session.execute(
                select(WarrantyRefund.order_id, func.sum(WarrantyRefund.amount_vnd))
                .where(
                    WarrantyRefund.transferred_at.is_not(None),
                    WarrantyRefund.order_id.in_([o.id for o in orders]),
                )
                .group_by(WarrantyRefund.order_id)
            )
        ).all()
    )
    rows = [
        {
            "o": o,
            "name": o.items[0].product_name_snapshot if o.items else "—",
            "qty": o.items[0].quantity if o.items else 1,
            "who": "@" + o.user.telegram_username if o.user.telegram_username
            else o.user.telegram_user_id,
            "total": o.total_vnd - int(refunds.get(o.id, 0)),
            "cost": sum(i.cost_price_vnd_snapshot * i.quantity for i in o.items),
            "st": (ORDER_TONE.get(o.status, "idle"), order_status_label(o.status)),
            "job": waiting.get(o.id),
        }
        for o in orders
    ]
    return page(
        request, principal, "don_hang.html", "Đơn hàng", "don-hang", CUSTOM=CUSTOM,
        rows=[x for x in rows if not x["job"]], review=[x for x in rows if x["job"]],
    )


@router.get("/customers")
async def partner_customers(
    request: Request,
    principal: Principal,
    session: Session,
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
                .where(Order.partner_id == principal.partner.id, Order.status.in_(PAID))
                .group_by(Order.user_id)
            )
        ).all()
    }
    return page(
        request, principal, "khach.html", "Khách hàng", "khach",
        rows=[
            {
                "u": u,
                "name": " ".join(filter(None, [u.first_name, u.last_name])) or "Khách Telegram",
                "orders": order_stats.get(u.id, (0, 0))[0],
                "spent": order_stats.get(u.id, (0, 0))[1],
                "wallet": wallets[u.id].balance_vnd if u.id in wallets else 0,
            }
            for u in customers
        ],
    )


@router.get("/customers/{user_id}")
async def partner_customer_detail(
    user_id: uuid.UUID,
    request: Request,
    principal: Principal,
    session: Session,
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
    return page(
        request, principal, "khach_chi_tiet.html", "Chi tiết khách", "khach",
        u=user, name=" ".join(filter(None, [user.first_name, user.last_name])) or "Khách Telegram",
        balance=wallet.balance_vnd if wallet else 0, entries=entries,
        orders=[
            {"o": o, "name": o.items[0].product_name_snapshot if o.items else "—",
             "st": (ORDER_TONE.get(o.status, "idle"), order_status_label(o.status))}
            for o in orders
        ],
        bots=[
            b for b, _ in customer_bots
            if b.is_enabled and b.approval_status == BotApprovalStatus.APPROVED
        ],
    )


@router.post("/customers/{user_id}/wallet")
async def adjust_partner_customer_wallet(
    user_id: uuid.UUID,
    principal: Checked,
    session: Session,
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
        return go(f"/partner/customers/{user_id}", loi=str(exc))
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
    return go(f"/partner/customers/{user_id}", ok=f"Đã ghi, số dư mới {vnd(wallet.balance_vnd)}")


@router.post("/customers/{user_id}/message")
async def message_partner_customer(
    user_id: uuid.UUID,
    principal: Checked,
    session: Session,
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
        return go(
            f"/partner/customers/{user_id}", loi=f"Telegram chưa gửi được tin: {str(exc)[:180]}"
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
    return go(f"/partner/customers/{user_id}", ok="Đã gửi tin")


@router.get("/notifications")
async def legacy_partner_notifications(
    _: Annotated[PartnerPrincipal, Depends(require_partner)],
) -> RedirectResponse:
    return RedirectResponse("/partner/customers", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/dang-xuat")
async def partner_logout(_: Checked):
    response = go(LOGIN)
    response.delete_cookie("admin_session")
    return response


@router.get("/account")
async def partner_account(request: Request, principal: Principal):
    return page(request, principal, "tai_khoan.html", "Tài khoản", "tai-khoan")


@router.post("/account/password")
async def update_partner_password(
    principal: Checked,
    session: Session,
    current_password: Annotated[str, Form(min_length=1, max_length=128)],
    new_password: Annotated[str, Form(min_length=8, max_length=128)],
) -> RedirectResponse:
    if not await asyncio.to_thread(
        verify_password, current_password, principal.account.password_hash
    ):
        return go("/partner/account", loi="Mật khẩu hiện tại không đúng")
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
    return go("/partner/account", ok="Đã đổi mật khẩu")
