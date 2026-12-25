import html
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.bot.i18n import local, user_language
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
    BotApprovalStatus,
    BotInstance,
    Partner,
)
from app.models.payment import PaymentStatus, ServiceWorkOrder, ServiceWorkStatus, Wallet
from app.models.user import User, UserStatus
from app.services.admin_notifications import add_admin_notification, order_notification_text
from app.services.catalog_icons import premium_html, premium_plain
from app.services.payment_accounts import ready_vnd_account_for_bot
from app.services.supplier_funds import ensure_supplier_funds
from app.services.tenancy import get_default_context


class OrderError(ValueError):
    pass


MAX_PENDING_ORDERS_PER_USER = 3


def _new_order_code() -> str:
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    suffix = "".join(secrets.choice(alphabet) for _ in range(10))
    return f"DH-{suffix[:5]}-{suffix[5:]}"


def build_delivery_message(
    *,
    product_name: str,
    delivery_payload: str,
    warranty_days: int,
    post_purchase_note: str = "",
    order_code: str = "",
    total_vnd: int = 0,
) -> str:
    """Build the Telegram message used after a paid order is fulfilled.

    Compact header, account in a quote, the guide in a quote (always open).
    """
    head = "✅ <b>Đã giao hàng</b>"
    if order_code:
        head += f" · <code>{html.escape(order_code)}</code>"
    product_line = f"📦 <b>{html.escape(product_name)}</b>"
    if total_vnd:
        product_line += f" · {total_vnd:,}đ".replace(",", ".")
    sections = [
        f"{head}\n{product_line}",
        f"🔐 <b>Thông tin tài khoản</b>\n<blockquote>{account_html(delivery_payload)}</blockquote>",
    ]
    if post_purchase_note.strip():
        sections.append(
            "📖 <b>Hướng dẫn sử dụng</b>\n"
            f"<blockquote>{premium_html(post_purchase_note.strip())}</blockquote>"
        )
    footer = "👆 Chạm vào thông tin để sao chép. Lưu tin này, khi cần bảo hành gửi mã đơn cho shop."
    if warranty_days > 0:
        footer = f"🛡 Bảo hành <b>{warranty_days} ngày</b>\n" + footer
    sections.append(f"<i>{footer}</i>")
    return "\n\n".join(sections)


_FIELD = re.compile(r"^([^:\n]{1,40}?)\s*:\s*(\S.*)$")
_ACCOUNT_LABEL = re.compile(
    r"\b(id|tài khoản|tai khoan|email|mail|user|username|login|acc)\b", re.I
)
_PASSWORD_LABEL = re.compile(r"(mật khẩu|mat khau|\bpass|\bmk\b)", re.I)
_NOT_LOGIN = re.compile(r"khôi phục|khoi phuc|recovery|backup", re.I)


def split_account(payload: str) -> list[tuple[str, str]]:
    """Delivered data as (label, value) rows so each value copies on its own.

    "Label: value" lines keep their label; "user|pass|…" lines are split, the first two parts
    labelled Tài khoản / Mật khẩu. ("", value) is an unlabelled value, (label, "") a heading such
    as "Tài khoản 2:", ("", "") a blank line.
    """
    rows: list[tuple[str, str]] = []
    for raw in payload.strip().splitlines():
        line = raw.strip()
        match = _FIELD.match(line)
        if not line:
            rows.append(("", ""))
        elif line.endswith(":") and line.count(":") == 1:
            rows.append((line[:-1].strip(), ""))
        elif match and not match.group(2).startswith("//"):  # "https://…" is a value, not a label
            label, value = match.group(1).strip(), match.group(2).strip()
            if " " not in label and " " not in value and re.search(r"[@\d]", label):
                # "user@mail.com:Pass123" is a login pair, not "Label: value"
                rows.extend([("Tài khoản", label), ("Mật khẩu", value)])
            else:
                rows.append((label, value))
        elif "|" in line:
            parts = [part.strip() for part in line.split("|") if part.strip()]
            labels = ["Tài khoản", "Mật khẩu"]
            rows.extend((labels[i] if i < 2 else "", part) for i, part in enumerate(parts))
        else:
            rows.append(("", line))
    return rows


def account_html(payload: str) -> str:
    lines = []
    for label, value in split_account(payload):
        if label and value:
            lines.append(f"{html.escape(label)}: <code>{html.escape(value)}</code>")
        elif value:
            lines.append(f"<code>{html.escape(value)}</code>")
        elif label:
            lines.append(f"<b>{html.escape(label)}</b>")
        else:
            lines.append("")
    return "\n".join(lines)


def delivery_copy_keyboard(payload: str) -> InlineKeyboardMarkup | None:
    """One-tap copy of the login and password, only when the order has exactly one of each
    (several accounts: the buyer taps each value in the message instead)."""
    rows = [(label, value) for label, value in split_account(payload) if label and value]
    logins = [
        value for label, value in rows
        if _ACCOUNT_LABEL.search(label) and not _PASSWORD_LABEL.search(label)
        and not _NOT_LOGIN.search(label)
    ]
    passwords = [value for label, value in rows if _PASSWORD_LABEL.search(label)]
    if len(logins) != 1 or len(passwords) != 1 or max(map(len, logins + passwords)) > 256:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📋 Sao chép tài khoản", copy_text=CopyTextButton(text=logins[0])
                ),
                InlineKeyboardButton(
                    text="🔑 Sao chép mật khẩu", copy_text=CopyTextButton(text=passwords[0])
                ),
            ]
        ]
    )


def build_delivery_document(
    *,
    order_code: str,
    product_name: str,
    delivery_payload: str,
    post_purchase_note: str = "",
) -> bytes:
    """Keep the paid item in a UTF-8 text file the buyer can save."""
    lines = [
        f"Mã đơn: {order_code}",
        f"Sản phẩm: {product_name}",
        "",
        "Nội dung sản phẩm:",
        delivery_payload,
    ]
    if post_purchase_note.strip():
        lines.extend(["", "Hướng dẫn sau mua:", premium_plain(post_purchase_note.strip())])
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_delivery_caption(*, order_code: str, product_name: str, total_vnd: int) -> str:
    """Short enough for a Telegram document caption."""
    amount = f"{total_vnd:,}".replace(",", ".")
    return (
        "✅ <b>Thanh toán thành công · Đã giao hàng</b>\n"
        f"📦 {html.escape(product_name[:160])}\n"
        f"🧾 Mã đơn: <code>{html.escape(order_code)}</code>\n"
        f"💰 Đã thanh toán: <b>{amount}đ</b>\n"
        "📄 Tải file để lưu thông tin sản phẩm."
    )


async def cancel_pending_order(
    session: AsyncSession,
    order: Order,
    *,
    reason: str,
) -> bool:
    """Cancel an unpaid order and release every resource reserved for it."""
    if order.status != OrderStatus.PENDING_PAYMENT:
        return False
    order.status = OrderStatus.CANCELLED
    for attempt in order.payment_attempts:
        if attempt.status == PaymentStatus.PENDING:
            attempt.status = PaymentStatus.CANCELLED
    await session.execute(
        update(InventoryItem)
        .where(
            InventoryItem.reserved_order_id == order.id,
            InventoryItem.status == InventoryStatus.RESERVED,
        )
        .values(status=InventoryStatus.AVAILABLE, reserved_order_id=None)
    )
    service_work = await session.scalar(
        select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id)
    )
    if service_work is not None and service_work.status == ServiceWorkStatus.WAITING_PAYMENT:
        service_work.status = ServiceWorkStatus.CANCELLED
    # No admin notice: an unpaid order cancelled costs nothing.
    return True


async def one_per_order(session: AsyncSession, product: Product) -> bool:
    """Bot tự xử lý từng tài khoản: Link API, thuê OTP → mỗi đơn đúng 1.
    Hàng giao tay (admin gửi kết quả) mua được nhiều."""
    return product.product_type == ProductType.API_ACCOUNT or (
        product.product_type == ProductType.MANUAL_SERVICE and product.otp_service_id is not None
    )


async def create_pending_order(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    product_id: uuid.UUID,
    quantity: int = 1,
    bot_instance_id: uuid.UUID | None = None,
    reused_order_codes: list[str] | None = None,
) -> Order:
    if not 1 <= quantity <= 99:
        raise OrderError("Số lượng phải từ 1 đến 99")
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None or user.status != UserStatus.ACTIVE:
        raise OrderError("Tài khoản không thể tạo đơn")

    product = await session.scalar(
        select(Product)
        .join(Category, Category.id == Product.category_id)
        .where(
            Product.id == product_id,
            Product.status == ProductStatus.ACTIVE,
            Category.is_active.is_(True),
        )
    )
    if product is None:
        raise OrderError("Sản phẩm không còn bán")
    if product.product_type == ProductType.API_ACCOUNT and (
        product.price_vnd <= 0 or not product.external_account_url_encrypted
    ):
        raise OrderError("Sản phẩm chưa được cấu hình để bán")
    if not product.is_available:
        raise OrderError("Sản phẩm hiện đang hết hàng")
    if product.product_type == ProductType.AUTO_STOCK:
        from app.services.catalog import get_stock_count

        if await get_stock_count(session, product.id) < quantity:
            raise OrderError("Sản phẩm tạm hết hàng")
    elif quantity > 1 and await one_per_order(session, product):
        raise OrderError("Sản phẩm này chỉ nhận 1 mỗi đơn")
    if product.product_type == ProductType.MANUAL_SERVICE:
        from app.models.supplier import SupplierProduct

        source_stock = await session.scalar(
            select(func.max(SupplierProduct.supplier_stock)).where(
                SupplierProduct.product_id == product.id
            )
        )
        if source_stock is not None and source_stock < quantity:
            raise OrderError(
                "Sản phẩm hiện đang hết hàng" if source_stock < 1 else "Sản phẩm không đủ hàng"
            )

    store, default_bot = await get_default_context(session)
    selected_bot_id = bot_instance_id or default_bot.id
    selected_bot = await session.get(BotInstance, selected_bot_id)
    if (
        selected_bot is None
        or not selected_bot.is_enabled
        or selected_bot.approval_status != BotApprovalStatus.APPROVED
    ):
        raise OrderError("Bot hiện chưa được phép nhận đơn")
    if selected_bot.partner_id != product.partner_id:
        raise OrderError("Sản phẩm không thuộc cửa hàng của bot này")
    unit_price_vnd = product.price_vnd
    # Before any order or QR exists: a source wallet known to be short stops the sale here.
    await ensure_supplier_funds(session, product, quantity)
    partner = (
        await session.get(Partner, product.partner_id) if product.partner_id is not None else None
    )
    profit_share_basis_points = (
        product.profit_share_basis_points
        if product.profit_share_basis_points is not None
        else partner.commission_basis_points
        if partner is not None
        else 0
    )
    payment_account = await ready_vnd_account_for_bot(session, selected_bot)
    wallet = await session.scalar(
        select(Wallet).where(
            Wallet.user_id == user.id,
            Wallet.partner_id == selected_bot.partner_id
            if selected_bot.partner_id is not None
            else Wallet.partner_id.is_(None),
        )
    )
    total_vnd = unit_price_vnd * quantity
    from app.services.usdt_pay import ready_usdt_account  # usdt_pay -> payments -> orders

    if (
        payment_account is None
        and (wallet is None or wallet.balance_vnd < total_vnd)
        and await ready_usdt_account(session, selected_bot) is None
    ):
        raise OrderError("Cổng thanh toán chưa sẵn sàng; vui lòng liên hệ cửa hàng")
    pending_orders = list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.payment_attempts), selectinload(Order.items))
            .where(
                Order.user_id == user.id,
                Order.status == OrderStatus.PENDING_PAYMENT,
            )
            .order_by(Order.created_at)
            .with_for_update()
        )
    )
    for pending_order in pending_orders:
        if pending_order.bot_instance_id == selected_bot_id and any(
            item.product_id == product.id and item.quantity == quantity
            for item in pending_order.items
        ):
            if reused_order_codes is not None:
                reused_order_codes.append(pending_order.order_code)
            return pending_order
    if len(pending_orders) >= MAX_PENDING_ORDERS_PER_USER:
        raise OrderError(
            f"Bạn đang có {MAX_PENDING_ORDERS_PER_USER} đơn chờ thanh toán. "
            "Hãy thanh toán, hủy hoặc đợi đơn hết hạn trước khi tạo thêm."
        )
    order_code = _new_order_code()
    while await session.scalar(select(Order.id).where(Order.order_code == order_code)):
        order_code = _new_order_code()
    order = Order(
        store_id=user.store_id or product.store_id or store.id,
        bot_instance_id=selected_bot_id,
        partner_id=product.partner_id,
        payment_account_id=payment_account.id if payment_account else None,
        order_code=order_code,
        user_id=user.id,
        status=OrderStatus.PENDING_PAYMENT,
        total_vnd=total_vnd,
        payment_attempts=[],
    )
    order_item = OrderItem(
        product_id=product.id,
        product_name_snapshot=product.name,
        unit_price_vnd=unit_price_vnd,
        cost_price_vnd_snapshot=product.cost_price_vnd,
        profit_share_basis_points_snapshot=profit_share_basis_points,
        quantity=quantity,
        warranty_days_snapshot=product.warranty_days,
        # khách tiếng Anh nhận lời nhắn tiếng Anh (nếu có); chốt theo ngôn ngữ lúc đặt
        post_purchase_note_snapshot=local(
            product, "post_purchase_note", user_language(user.language_code)
        ),
    )
    order.items.append(order_item)
    session.add(order)
    await session.flush()
    if product.product_type in (ProductType.MANUAL_SERVICE, ProductType.API_ACCOUNT):
        session.add(
            ServiceWorkOrder(
                order_id=order.id,
                status=ServiceWorkStatus.WAITING_PAYMENT,
            )
        )
    from app.services.payments import create_order_payment_attempt, get_payment_configuration

    if payment_account is not None:
        await create_order_payment_attempt(session, order=order, user_id=user.id)
    else:
        configuration = await get_payment_configuration(session)
        order.expires_at = datetime.now(UTC) + timedelta(
            minutes=configuration.payment_expiry_minutes if configuration else 10
        )
    await add_admin_notification(
        session,
        store_id=order.store_id,
        bot_instance_id=selected_bot.id,
        category="ORDER",
        title=f"Đơn mới {order.order_code}",
        message=order_notification_text(order, user, "Đang chờ thanh toán"),
        entity_type="order",
        entity_id=order.id,
    )
    return order


async def list_user_orders(session: AsyncSession, user_id: uuid.UUID) -> list[Order]:
    result = await session.scalars(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.user_id == user_id)
        .order_by(Order.created_at.desc())
        .limit(20)
    )
    return list(result)
