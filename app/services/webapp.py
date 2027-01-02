"""Web app mua hàng mở trong Telegram (app/web/webapp.py): cùng tài khoản, ví, đơn hàng với bot.

Khách không đăng nhập: Telegram ký sẵn ai đang mở (initData), ở đây kiểm chữ ký bằng token của đúng
bot đó. Chủ token nào cũng ký được tên của bất kỳ ai, nên mọi truy vấn đơn, ví và lượt thanh toán
PHẢI lọc theo partner của bot (`_mine`): bot của CTV không bao giờ chạm tới ví hay đơn của shop chính.

Mua bằng ví đi hai bước như bot: create_order (chưa trừ gì) rồi pay_wallet (mỗi đơn trừ đúng một
lần), nên mất mạng giữa chừng mà bấm lại cũng không trả hai lần.
"""

import base64
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aiogram.utils.web_app import safe_parse_webapp_init_data
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import ext
from app.bot.i18n import t
from app.core.security import decrypt_secret
from app.models.catalog import Category, InventoryItem, Product, ProductType
from app.models.order import Order, OrderStatus
from app.models.organization import (
    BotApprovalStatus,
    BotInstance,
    BotSubscriber,
    PaymentAccount,
)
from app.models.payment import (
    Delivery,
    DeliveryStatus,
    LedgerEntryType,
    PaymentAttempt,
    PaymentKind,
    PaymentStatus,
    ServiceWorkOrder,
    ServiceWorkStatus,
    Wallet,
    WalletLedger,
)
from app.models.user import User, UserStatus
from app.models.warranty import WarrantyCoverage
from app.services.bot_config import get_bot_configuration, get_effective_bot_token
from app.services.catalog import (
    get_active_product,
    get_sold_counts,
    list_category_states,
    list_products,
    list_start_product_states,
    product_shop_state,
)
from app.services.catalog_icons import category_icon, premium_plain, product_icon
from app.services.customer_api import ApiError, _international, _refunded, _text
from app.services.order_info import _wants_email, save_customer_info
from app.services.orders import (
    OrderError,
    cancel_pending_order,
    create_pending_order,
    one_per_order,
    split_account,
)
from app.services.payment_accounts import ready_vnd_account_for_bot
from app.services.payments import (
    MAX_TOPUP_VND,
    MIN_TOPUP_VND,
    create_topup_attempt,
    get_payment_configuration,
    hold_pending_order,
    pay_order_with_wallet,
    price_change_notice,
)
from app.services.supplier_funds import (
    SupplierFundsError,
    alert_order_waiting,
    ensure_supplier_funds,
)
from app.services.usdt_pay import (
    LABELS,
    destination,
    format_usdt,
    order_attempt,
    qr_png,
    qr_text,
    ready_methods,
    ready_usdt_account,
    topup_attempt,
)
from app.services.users import upsert_bot_subscriber, upsert_telegram_user
from app.services.vietqr import payment_qr_url
from app.services.warranty import original_sold_items

LOGIN_LIFE = timedelta(hours=24)  # mở lâu hơn thì mở lại từ bot
HISTORY = 30
LANG = "vi"  # giao diện web app mới có tiếng Việt; bot chỉ hiện nút cho khách đọc tiếng Việt
STATE = {
    OrderStatus.PENDING_PAYMENT: "wait",
    OrderStatus.PAID: "work",
    OrderStatus.FULFILLED: "done",
    OrderStatus.PAID_OUT_OF_STOCK: "back",
    OrderStatus.CANCELLED: "cancel",
    OrderStatus.EXPIRED: "expired",
}


@dataclass
class Me:
    user: User
    bot: BotInstance


def _utc(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


def _ms(value: datetime | None) -> int | None:
    return int(_utc(value).timestamp() * 1000) if value else None


def _mine(column, bot: BotInstance):
    return column == bot.partner_id if bot.partner_id is not None else column.is_(None)


# ---------- đăng nhập ----------
async def open_bot(session: AsyncSession, bot_id: uuid.UUID) -> BotInstance:
    bot = await session.get(BotInstance, bot_id)
    if bot is None or not bot.is_enabled or bot.approval_status != BotApprovalStatus.APPROVED:
        raise ApiError(404, "shop_closed", "Cửa hàng đang tạm đóng")
    return bot


async def _token(session: AsyncSession, bot: BotInstance) -> str:
    if bot.token_encrypted:
        return decrypt_secret(bot.token_encrypted)
    return await get_effective_bot_token(session) if bot.is_default else ""


async def login(session: AsyncSession, bot_id: uuid.UUID, init_data: str) -> Me:
    bot = await open_bot(session, bot_id)
    token = await _token(session, bot)
    again = "Bạn đóng lại rồi mở cửa hàng từ nút trong bot nhé"
    try:
        if not token or not init_data or len(init_data) > 6000:
            raise ValueError
        data = safe_parse_webapp_init_data(token, init_data)
    except ValueError as exc:
        raise ApiError(401, "login", again) from exc
    if data.user is None or datetime.now(UTC) - _utc(data.auth_date) > LOGIN_LIFE:
        raise ApiError(401, "login", again)
    who = data.user
    user = await session.scalar(select(User).where(User.telegram_user_id == who.id))
    known = user is not None and await _subscriber(session, user, bot) is not None
    if not known:  # chưa /start ở bot này: ghi nhận như /start (chat riêng có id trùng id khách)
        if user is None:
            user = await upsert_telegram_user(
                session, telegram_user_id=who.id, telegram_chat_id=who.id,
                telegram_username=who.username, first_name=who.first_name,
                last_name=who.last_name, language_code=who.language_code,
            )
        await upsert_bot_subscriber(
            session, user=user, bot_instance_id=bot.id, telegram_chat_id=who.id
        )
        await session.commit()
    if user.status == UserStatus.BLOCKED:
        raise ApiError(403, "locked", "Tài khoản của bạn đang bị khoá, hãy nhắn shop")
    return Me(user, bot)


async def _subscriber(session, user: User, bot: BotInstance) -> BotSubscriber | None:
    return await session.scalar(
        select(BotSubscriber).where(
            BotSubscriber.bot_instance_id == bot.id, BotSubscriber.user_id == user.id
        )
    )


# ---------- cửa hàng ----------
def _picture(base: str, obj, kind: str) -> str | None:
    if not (obj.custom_emoji_id or obj.web_image_mime or obj.image_mime):
        return None
    stamp = int(obj.updated_at.timestamp()) if obj.updated_at else 0
    return f"{base}/anh/{kind}/{obj.id}?v={stamp}"


async def _product(session, product: Product, sold: dict, base: str) -> dict:
    state = await product_shop_state(session, product)
    found = await ext.service_for(session, product.id)
    service = found[0] if found else None
    first = bool(service and service.asks_first)
    limit = min(state.stock, 99) if state.stock is not None else 99
    if await one_per_order(session, product):
        limit = 1
    fast = product.product_type == ProductType.AUTO_STOCK
    prompt = ""
    if first:
        # câu hỏi viết cho khung chat: bỏ chỗ nhắc gửi cho bot và lệnh /start
        prompt = re.sub(r"[^.\n]*/start[^.\n]*\.?", "", _text(service.prompt(product, *found[1:])))
        prompt = prompt.replace("Gửi cho bot", "Nhập").strip()
    return {
        "id": str(product.id),
        "cat": str(product.category_id),
        "name": product.name,
        "price": product.price_vnd,
        "unit": service.unit if first else None,
        "desc": premium_plain(product.description or "").strip(),
        "img": _picture(base, product, "sp"),
        # ảnh shop tự tải lên; không có thì trang ưu tiên logo nét theo tên món
        "own": not product.custom_emoji_id and bool(product.web_image_mime or product.image_mime),
        "icon": product_icon(product.icon_emoji),
        "ok": state.available,
        "paused": state.paused,
        # như bot: shop tắt số liệu thì không hiện; món chưa bán được thì không nhắc số lượng
        "stock": state.stock if product.show_stock_stats and state.available else None,
        "sold": sold.get(product.id, 0) if product.show_stock_stats else None,
        "max": max(limit, 1),
        "days": product.duration_days,
        "wd": product.warranty_days,
        "wh": product.warranty_hours,
        "fast": fast,
        "time": product.processing_time_text or ("Giao ngay" if fast else "Shop xử lý"),
        "ask": prompt or None,
        "asks": first,
        "pin": product.is_pinned,
    }


async def shop(session: AsyncSession, me: Me, base: str) -> dict:
    """Danh mục và sản phẩm, cùng danh sách, thứ tự và điều kiện ẩn hiện với bot."""
    bot = me.bot
    sold = await get_sold_counts(session)
    cats, items = [], {}
    for entry in await list_category_states(session, bot.partner_id, bot.id):
        category: Category = entry.category
        rows = await list_products(session, category.id, bot.partner_id, bot.id)
        for product in rows:
            items[product.id] = await _product(session, product, sold, base)
        if rows and category.slug != "tai-khoan":  # danh mục của trang chủ bot, không có nút riêng
            cats.append({
                "id": str(category.id), "name": category.name,
                "img": _picture(base, category, "dm"), "icon": category_icon(category.icon_emoji),
                "own": not category.custom_emoji_id
                and bool(category.web_image_mime or category.image_mime),
            })
    featured = [
        str(s.product.id)
        for s in await list_start_product_states(session, bot.partner_id, bot.id)
    ]
    return {"cats": cats, "items": list(items.values()), "featured": featured}


async def picture_owner(session: AsyncSession, bot: BotInstance, kind: str, obj_id: uuid.UUID):
    """Món hoặc danh mục mà khách của bot này được thấy, None nếu không."""
    if kind == "sp":
        return await get_active_product(session, obj_id, bot.partner_id, bot.id)
    category = await session.get(Category, obj_id) if kind == "dm" else None
    if category is None or not category.is_active or category.partner_id != bot.partner_id:
        return None
    return category


# ---------- khách ----------
async def balance(session: AsyncSession, me: Me) -> int:
    return await session.scalar(
        select(Wallet.balance_vnd).where(
            Wallet.user_id == me.user.id, _mine(Wallet.partner_id, me.bot)
        )
    ) or 0


def _line(order: Order) -> dict:
    item = order.items[0] if order.items else None
    return {
        "code": order.order_code,
        "state": STATE[order.status],
        "product": str(item.product_id) if item else None,
        "name": item.product_name_snapshot if item else order.order_code,
        "qty": item.quantity if item else 1,
        "total": order.total_vnd,
        "at": _ms(order.created_at),
    }


LEDGER = {
    LedgerEntryType.TOPUP: "Nạp tiền",
    LedgerEntryType.PURCHASE: "Mua hàng",
    LedgerEntryType.REFUND: "Hoàn tiền",
    LedgerEntryType.ADJUSTMENT: "Shop điều chỉnh số dư",
}


async def account(session: AsyncSession, me: Me) -> dict:
    user, bot = me.user, me.bot
    mine = Order.user_id == user.id, _mine(Order.partner_id, bot)
    orders = list(await session.scalars(
        select(Order).options(selectinload(Order.items)).where(*mine)
        .order_by(Order.created_at.desc()).limit(HISTORY)
    ))
    done, spent = (await session.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.total_vnd), 0))
        .where(*mine, Order.status == OrderStatus.FULFILLED)
    )).one()
    ledger = (await session.execute(
        select(WalletLedger, Order.order_code)
        .join(Wallet, Wallet.id == WalletLedger.wallet_id)
        .outerjoin(Order, Order.id == WalletLedger.order_id)
        .where(Wallet.user_id == user.id, _mine(Wallet.partner_id, bot))
        .order_by(WalletLedger.created_at.desc()).limit(HISTORY)
    )).all()
    subscriber = await _subscriber(session, user, bot)
    return {
        "balance": await balance(session, me),
        "orders": [_line(order) for order in orders],
        "done": done,
        "spent": int(spent or 0),
        # không đưa `reason` ra: admin có thể ghi chú nội bộ ở đó
        "ledger": [
            {
                "title": "Hoàn tiền" if code and entry.entry_type == LedgerEntryType.ADJUSTMENT
                else LEDGER[entry.entry_type],
                "code": code, "amount": entry.amount_vnd, "at": _ms(entry.created_at),
            }
            for entry, code in ledger
        ],
        "news": bool(
            user.notification_enabled and subscriber and subscriber.notification_enabled
        ),
    }


async def start(session: AsyncSession, me: Me, base: str) -> dict:
    configuration = await get_bot_configuration(session, me.bot.id)
    usdt = await ready_usdt_account(session, me.bot)
    user = me.user
    return {
        "title": configuration.shop_name if configuration else me.bot.display_name,
        "support": (configuration.support_username or "").strip().lstrip("@")
        if configuration else "",
        "bot": me.bot.telegram_username or "",
        "user": " ".join(filter(None, (user.first_name, user.last_name)))
        or user.telegram_username or "Khách",
        "bank": await ready_vnd_account_for_bot(session, me.bot) is not None,
        "usdt": [{"id": m, "label": LABELS[m]} for m in ready_methods(usdt)],
        "rate": usdt.usdt_rate_vnd if usdt else None,
        "min": MIN_TOPUP_VND,
        "max": MAX_TOPUP_VND,
        **await shop(session, me, base),
        "me": await account(session, me),
    }


async def set_news(session: AsyncSession, me: Me, on: bool) -> dict:
    subscriber = await _subscriber(session, me.user, me.bot)
    if on:
        me.user.notification_enabled = True
    subscriber.notification_enabled = on
    return {"news": on}


# ---------- thanh toán ----------
def _usdt_box(pay_to: PaymentAccount, attempt: PaymentAttempt) -> dict:
    method = attempt.usdt_method
    png = base64.b64encode(qr_png(qr_text(pay_to, attempt))).decode()
    return {
        "kind": "usdt", "network": method, "label": LABELS[method],
        "amount": format_usdt(attempt.expected_usdt_e4), "vnd": attempt.expected_vnd,
        "to": destination(pay_to, method),
        "code": attempt.payment_code if method == "pay" else None,
        "qr": f"data:image/png;base64,{png}", "until": _ms(attempt.expires_at),
    }


async def _bank_box(session, attempt: PaymentAttempt) -> dict | None:
    pay_to = await session.get(PaymentAccount, attempt.payment_account_id)
    if pay_to is None or not pay_to.is_enabled:
        return None
    configuration = await get_payment_configuration(session)
    return {
        "kind": "bank", "bank": pay_to.bank_name, "number": pay_to.account_number,
        "holder": pay_to.account_name, "vnd": attempt.expected_vnd, "code": attempt.payment_code,
        "qr": payment_qr_url(
            bank_name=pay_to.bank_name, account_number=pay_to.account_number,
            account_name=pay_to.account_name, amount_vnd=attempt.expected_vnd,
            payment_code=attempt.payment_code,
        ),
        "note": configuration.transfer_instructions if configuration else "",
        "until": _ms(attempt.expires_at),
    }


async def _box(session, attempt: PaymentAttempt) -> dict | None:
    if attempt.status != PaymentStatus.PENDING or attempt.payment_account_id is None:
        return None
    if attempt.usdt_method:
        pay_to = await session.get(PaymentAccount, attempt.payment_account_id)
        return _usdt_box(pay_to, attempt) if attempt.usdt_method in ready_methods(pay_to) else None
    return await _bank_box(session, attempt)


async def find_order(session: AsyncSession, me: Me, code: str, *, lock: bool = False) -> Order:
    query = (
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.payment_attempts))
        .where(
            Order.order_code == code.strip().upper(), Order.user_id == me.user.id,
            _mine(Order.partner_id, me.bot),
        )
        .execution_options(populate_existing=True)
    )
    order = await session.scalar(query.with_for_update() if lock else query)
    if order is None:
        raise ApiError(404, "order_not_found", "Không tìm thấy đơn này")
    return order


async def _buyable(session, me: Me, product_id: uuid.UUID) -> Product:
    product = await get_active_product(session, product_id, me.bot.partner_id, me.bot.id)
    if product is None:
        raise ApiError(404, "gone", "Món này không còn bán")
    state = await product_shop_state(session, product)
    if not state.available:
        raise ApiError(
            409, "gone", "Món này đang tạm chưa bán" if state.paused else "Món này vừa hết hàng"
        )
    return product


async def quote(session: AsyncSession, me: Me, product_id: uuid.UUID, text: str) -> dict:
    """Dịch vụ cần khách nhập nội dung trước khi trả tiền: kiểm rồi báo số lượng và tổng tiền."""
    product = await _buyable(session, me, product_id)
    offer = await _offer(session, product, text)
    return {"text": offer.text, "qty": offer.quantity, "price": offer.unit_price_vnd,
            "total": offer.total_vnd}


async def _offer(session, product: Product, text: str) -> ext.Offer:
    found = await ext.service_for(session, product.id)
    if found is None or not found[0].asks_first:
        raise ApiError(400, "bad_request", "Món này không cần nhập nội dung")
    try:
        return await found[0].quote(session, product, text)
    except ext.InputError as exc:
        raise ApiError(400, "input", _text(exc)) from exc


async def create_order(
    session: AsyncSession, me: Me, *, product_id: uuid.UUID, quantity: int, method: str,
    total: int, text: str | None,
) -> str:
    """Tạo đơn chờ trả tiền, kiểm tra như bot (_checkout). Trả mã đơn; chưa trừ tiền."""
    product = await _buyable(session, me, product_id)
    service_input = None
    if text is not None:  # hỏi lại: chữ gửi lên có thể đã bị sửa sau khi báo giá
        offer = await _offer(session, product, text)
        service_input, quantity = offer.text, offer.quantity
    if method == "bank" and await ready_vnd_account_for_bot(session, me.bot) is None:
        raise OrderError("Chuyển khoản ngân hàng hiện chưa khả dụng")
    if method == "usdt" and await ready_usdt_account(session, me.bot) is None:
        raise OrderError("Thanh toán USDT hiện chưa khả dụng")
    if method == "wallet" and await balance(session, me) < total:
        raise ApiError(402, "balance", "Số dư ví không đủ, bạn nạp thêm hoặc chọn cách trả khác")
    reused: list[str] = []
    order = await create_pending_order(
        session, user_id=me.user.id, product_id=product.id, quantity=quantity,
        bot_instance_id=me.bot.id, reused_order_codes=reused, service_input=service_input,
        allow_short=method != "wallet",
    )
    # đơn cũ mở lại giữ giá lúc đặt, nhưng không bao giờ cao hơn giá khách vừa thấy
    if order.total_vnd > total or (order.total_vnd != total and not reused):
        money = f"{order.total_vnd:,}đ".replace(",", ".")
        raise OrderError(f"Giá vừa thay đổi, tổng mới là {money}. Bạn chưa bị trừ tiền.")
    return order.order_code


async def pay_wallet(session: AsyncSession, me: Me, code: str) -> None:
    order = await find_order(session, me, code)
    await pay_order_with_wallet(
        session, order_id=order.id, user_id=me.user.id, bot_instance_id=order.bot_instance_id
    )


async def pay_usdt(session: AsyncSession, me: Me, code: str, network: str) -> dict:
    """Số USDT riêng cho đơn, kiểm tra như bot (_usdt_payment)."""
    pay_to = await ready_usdt_account(session, me.bot)
    if network not in ready_methods(pay_to):
        raise OrderError("Thanh toán USDT hiện chưa khả dụng")
    order = await find_order(session, me, code, lock=True)
    closed = OrderError(t(LANG, "order_cannot_cancel"))
    if order.status != OrderStatus.PENDING_PAYMENT:
        raise closed
    product = await session.get(Product, order.items[0].product_id) if order.items else None
    if product is not None:  # thiếu thì vẫn đưa mã, như khi khách chuyển khoản
        try:
            await ensure_supplier_funds(session, product, order.items[0].quantity)
        except SupplierFundsError as exc:
            await alert_order_waiting(session, exc.shortage)
    if notice := await price_change_notice(session, order):
        raise OrderError(_text(notice))
    if not await hold_pending_order(session, order):
        raise closed
    await session.refresh(order, ["payment_attempts"])
    attempt = await order_attempt(session, order=order, account=pay_to, method=network)
    return _usdt_box(pay_to, attempt)


async def cancel(session: AsyncSession, me: Me, code: str) -> None:
    order = await find_order(session, me, code, lock=True)
    if not await cancel_pending_order(
        session, order, reason="Khách chủ động hủy đơn trước khi thanh toán."
    ):
        raise OrderError(t(LANG, "order_cannot_cancel"))


async def topup(session: AsyncSession, me: Me, amount: int, method: str) -> dict:
    if not MIN_TOPUP_VND <= amount <= MAX_TOPUP_VND:
        raise OrderError("Số tiền nạp phải từ 10.000đ đến 100.000.000đ")
    if method == "bank":
        pay_to = await ready_vnd_account_for_bot(session, me.bot)
        if pay_to is None:
            raise OrderError("Chuyển khoản ngân hàng hiện chưa khả dụng")
        attempt = await create_topup_attempt(
            session, user_id=me.user.id, amount_vnd=amount, partner_id=me.bot.partner_id
        )
        attempt.payment_account_id = pay_to.id
    else:
        pay_to = await ready_usdt_account(session, me.bot)
        if method not in ready_methods(pay_to):
            raise OrderError("Thanh toán USDT hiện chưa khả dụng")
        attempt = await topup_attempt(
            session, account=pay_to, method=method, user_id=me.user.id, amount_vnd=amount
        )
    return {"ref": attempt.payment_code, "state": "wait", "box": await _box(session, attempt)}


async def topup_state(session: AsyncSession, me: Me, ref: str) -> dict:
    attempt = await session.scalar(
        select(PaymentAttempt).where(
            PaymentAttempt.payment_code == ref, PaymentAttempt.user_id == me.user.id,
            PaymentAttempt.kind == PaymentKind.WALLET_TOPUP,
            _mine(PaymentAttempt.partner_id, me.bot),
        )
    )
    if attempt is None:
        raise ApiError(404, "not_found", "Không tìm thấy lượt nạp này")
    state = {PaymentStatus.PENDING: "wait", PaymentStatus.PAID: "done",
             PaymentStatus.REVIEW: "check"}.get(attempt.status, "expired")
    return {"ref": ref, "state": state, "box": await _box(session, attempt)}


# ---------- xem đơn ----------
def _rows(payload: str) -> list[list[str]]:
    return [[label, value] for label, value in split_account(payload) if label or value]


async def _goods(session, order: Order, job: ServiceWorkOrder | None) -> tuple[list[dict], bool]:
    """(hàng đã giao, có tệp kèm trong chat hay không): đúng điều kiện nút "xem lại hàng" của bot."""
    if order.status != OrderStatus.FULFILLED:
        return [], False
    delivered = await session.scalar(
        select(Delivery.id).where(
            Delivery.order_id == order.id, Delivery.status == DeliveryStatus.SENT
        )
    )
    if delivered is None:
        if job is None or job.status != ServiceWorkStatus.SENT or not job.result_encrypted:
            return [], False
        text, file = decrypt_secret(job.result_encrypted), None
        if order.items and (found := await ext.service_for(session, order.items[0].product_id)):
            text, file = found[0].split_result(text)
        return [{"rows": _rows(text), "refunded": False}], file is not None
    coverages = {
        c.original_inventory_item_id: c
        for c in await session.scalars(
            select(WarrantyCoverage).where(WarrantyCoverage.order_id == order.id)
        )
    }
    goods = []
    for stock in await original_sold_items(session, order.id):
        coverage = coverages.get(stock.id)
        if coverage and coverage.refunded_at is not None:
            goods.append({"rows": [], "refunded": True})
            continue
        if coverage:  # đã bảo hành đổi món khác thì đưa món đang dùng
            stock = await session.get(InventoryItem, coverage.current_inventory_item_id)
        goods.append({"rows": _rows(decrypt_secret(stock.encrypted_payload)), "refunded": False})
    return goods, False


async def order_detail(session: AsyncSession, me: Me, code: str) -> dict:
    order = await find_order(session, me, code)
    view = _line(order)
    item = order.items[0] if order.items else None
    product = await session.get(Product, item.product_id) if item else None
    job = await session.scalar(select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id))
    if view["state"] == "wait":
        now = datetime.now(UTC)
        boxes = [
            await _box(session, attempt)
            for attempt in sorted(order.payment_attempts, key=lambda a: bool(a.usdt_method))
            if _utc(attempt.expires_at) > now
        ]
        view.update(until=_ms(order.expires_at), boxes=[box for box in boxes if box])
        return view
    goods, has_file = await _goods(session, order, job)
    view.update(goods=goods, file=has_file, refunded=await _refunded(session, order))
    if view["state"] == "done" and item is not None:
        given = _utc(order.delivered_at) or _utc(order.updated_at)
        ends = list(await session.scalars(
            select(WarrantyCoverage.warranty_expires_at).where(
                WarrantyCoverage.order_id == order.id, WarrantyCoverage.refunded_at.is_(None)
            )
        ))
        covered = item.warranty_span
        view.update(
            guide=premium_plain(item.post_purchase_note_snapshot or "").strip(),
            warranty=_ms(max(map(_utc, ends)) if ends else given + covered) if covered else None,
            use=_ms(given + timedelta(days=product.duration_days))
            if product and product.duration_days else None,
            # kho riêng có nút bấm trong tin giao hàng (ví dụ lấy mã đăng nhập)
            in_chat=product is not None
            and await ext.stock_kind_for(session, product.id) is not None,
        )
    if view["state"] == "work" and job is not None and product is not None:
        found = await ext.service_for(session, product.id)
        prompt = premium_plain(product.customer_info_prompt or "").strip()
        if not prompt and found and found[0].after_paid_prompt:
            prompt = _text(found[0].after_paid_prompt)
        view.update(
            time=product.processing_time_text or "",
            given=job.customer_info,
            phone=_international(job.otp_phone) if job.otp_phone else None,
            # bot hỏi trước (kèm kiểm tra của nó) rồi web mới nhận câu trả lời
            ask=prompt or None
            if prompt and not job.customer_info and job.info_requested_at is not None
            and job.status == ServiceWorkStatus.READY else None,
            email=_wants_email(prompt),
        )
    return view


async def send_info(session: AsyncSession, me: Me, code: str, text: str) -> None:
    order = await find_order(session, me, code)
    answer = await save_customer_info(
        session, user_id=me.user.id, bot_instance_id=order.bot_instance_id, text=text,
        order_id=order.id,
    )
    if answer is None:
        raise OrderError("Đơn này không còn chờ thông tin")
    saved = await session.scalar(
        select(ServiceWorkOrder.customer_info).where(ServiceWorkOrder.order_id == order.id)
    )
    if not saved:
        raise ApiError(400, "input", _text(answer.split("\n")[0]).removeprefix("⚠️").strip())
