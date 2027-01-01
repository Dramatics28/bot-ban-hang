"""API cho đại lý (app/web/customer_api.py): key, số dư, sản phẩm, mua bằng ví, tra đơn.

Mua qua API dùng lại đúng create_pending_order + pay_order_with_wallet của bot (cùng kiểm tra
tồn, giá, ví nguồn, sổ ví). Loại hàng (`type`):
- auto: giao tự động (AUTO_STOCK, kể cả hàng lấy từ nguồn API), tài khoản trả ngay trong đơn.
- manual: giao tay (MANUAL_SERVICE thường). Thông tin khách (customer_info_prompt) gửi kèm lúc
  mua thay cho bot hỏi qua Telegram; nhân viên giao xong thì kết quả nằm ở `result`.
- otp: thuê OTP (otp_service_id), mỗi đơn 1; số thuê và mã OTP trong `otp` khi worker có.
- loại của dịch vụ cắm thêm (app/ext.py): trường riêng, kiểm tra với nguồn trước khi trừ ví
  (quote_for_customer như bot). Nguồn chỉ cộng một phần mà không báo bao nhiêu thì đơn ở
  stage needs_review chờ admin xử lý tay.
- rental: thuê tài khoản (API_ACCOUNT), mỗi đơn 1; bot tự lấy tài khoản sau khi trả tiền, kết quả
  ở `result`, hạn dùng `expires_at` = lúc giao + duration_days.
"""

import hashlib
import html
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import ext
from app.core.security import decrypt_secret
from app.models.api_key import ApiOrderRequest, CustomerApiKey
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderSource, OrderStatus
from app.models.organization import BotApprovalStatus, BotInstance
from app.models.payment import (
    LedgerEntryType,
    ServiceWorkOrder,
    ServiceWorkStatus,
    Wallet,
    WalletLedger,
)
from app.models.user import User, UserStatus
from app.services.catalog import get_stock_count, product_shop_state
from app.services.supplier_orders import buyable_stock, supplier_choices

KEY_START = "sk_live_"
TOUCH_EVERY = timedelta(minutes=1)
STATUS = {
    OrderStatus.PENDING_PAYMENT: "pending",
    OrderStatus.PAID: "processing",
    OrderStatus.FULFILLED: "completed",
    OrderStatus.PAID_OUT_OF_STOCK: "refunded",
    OrderStatus.EXPIRED: "cancelled",
    OrderStatus.CANCELLED: "cancelled",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class KeyLimitError(ValueError):
    """Khách đã có key đang dùng: mỗi người chỉ 1 key."""


@dataclass
class Caller:
    key: CustomerApiKey
    user: User
    bot: BotInstance


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_key() -> tuple[str, str, str]:
    """(key thật, tiền tố để nhận diện, hash để lưu)."""
    raw = KEY_START + secrets.token_urlsafe(32)
    return raw, raw[: len(KEY_START) + 6], hash_key(raw)


async def create_key(
    session: AsyncSession, *, user: User, bot: BotInstance, name: str, created_by: str
) -> tuple[CustomerApiKey, str]:
    if not bot.is_enabled or bot.approval_status != BotApprovalStatus.APPROVED:
        raise ValueError(f"Bot {bot.display_name} đang tắt, key gắn vào đó sẽ bị từ chối. Chọn bot khác")
    # Ghi vào dòng khách trước khi đếm: bấm 2 lần liền nhau cũng không ra 2 key.
    await session.execute(
        update(User)
        .where(User.id == user.id)
        .values(api_enabled=User.api_enabled)
        .execution_options(synchronize_session=False)
    )
    if await session.scalar(
        select(CustomerApiKey.id)
        .where(CustomerApiKey.user_id == user.id, CustomerApiKey.revoked_at.is_(None))
        .limit(1)
    ):
        raise KeyLimitError(
            "Mỗi người chỉ có 1 API key, người này đã có key đang dùng. Thu hồi key cũ rồi tạo key mới"
        )
    raw, prefix, digest = new_key()
    key = CustomerApiKey(
        user_id=user.id, bot_instance_id=bot.id, name=name.strip()[:80],
        key_prefix=prefix, key_hash=digest, created_by=created_by[:80],
    )
    session.add(key)
    await session.flush()
    return key, raw


def _aware(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


async def authenticate(session: AsyncSession, raw: str) -> Caller:
    raw = (raw or "").strip()
    if not raw.startswith(KEY_START) or len(raw) > 120:
        raise ApiError(401, "invalid_key", "API key không hợp lệ")
    key = await session.scalar(select(CustomerApiKey).where(CustomerApiKey.key_hash == hash_key(raw)))
    if key is None or key.revoked_at is not None:
        raise ApiError(401, "invalid_key", "API key không hợp lệ hoặc đã bị thu hồi")
    user = await session.get(User, key.user_id)
    if user is None or user.status != UserStatus.ACTIVE:
        raise ApiError(403, "account_locked", "Tài khoản đang bị khoá")
    bot = await session.get(BotInstance, key.bot_instance_id)
    if bot is None or not bot.is_enabled or bot.approval_status != BotApprovalStatus.APPROVED:
        raise ApiError(403, "shop_closed", "Cửa hàng tạm ngưng nhận đơn")
    now = datetime.now(UTC)
    if key.last_used_at is None or now - _aware(key.last_used_at) > TOUCH_EVERY:
        key.last_used_at = now
        await session.commit()
    return Caller(key, user, bot)


def _wallet_filter(bot: BotInstance):
    return (
        Wallet.partner_id == bot.partner_id
        if bot.partner_id is not None
        else Wallet.partner_id.is_(None)
    )


async def balance(session: AsyncSession, caller: Caller) -> int:
    wallet = await session.scalar(
        select(Wallet).where(Wallet.user_id == caller.user.id, _wallet_filter(caller.bot))
    )
    return wallet.balance_vnd if wallet else 0


def _partner(column, bot: BotInstance):
    return column == bot.partner_id if bot.partner_id is not None else column.is_(None)


async def kind_of(session: AsyncSession, product: Product) -> str | None:
    """auto / manual / otp / rental hoặc loại của dịch vụ cắm thêm; None = chưa bán qua API
    (dịch vụ chưa mở, thuê tài khoản chưa cấu hình)."""
    if product.product_type == ProductType.AUTO_STOCK:
        # hàng kho riêng cần nút trong bot, API chưa có chỗ tương ứng
        return None if await ext.stock_kind_for(session, product.id) else "auto"
    if product.product_type == ProductType.API_ACCOUNT:
        # như create_pending_order: chưa có giá hoặc link lấy tài khoản thì chưa bán được
        ready = product.price_vnd > 0 and bool(product.external_account_url_encrypted)
        return "rental" if ready else None
    if product.product_type != ProductType.MANUAL_SERVICE:
        return None
    if product.otp_service_id is not None:
        return "otp"
    found = await ext.service_for(session, product.id)
    return "manual" if found is None else found[0].api_type


def _plain(text: str | None) -> str:
    from app.services.catalog_icons import premium_plain

    return premium_plain(text or "").strip()


async def products(session: AsyncSession, caller: Caller) -> list[dict]:
    rows = (
        await session.execute(
            select(Product, Category)
            .join(Category, Category.id == Product.category_id)
            .where(
                Product.status == ProductStatus.ACTIVE,
                Product.product_type.in_(
                    [ProductType.AUTO_STOCK, ProductType.MANUAL_SERVICE, ProductType.API_ACCOUNT]
                ),
                Category.is_active.is_(True),
                _partner(Product.partner_id, caller.bot),
            )
            .order_by(Category.sort_order, Category.name, Product.sort_order, Product.name)
        )
    ).all()
    result = []
    for product, category in rows:
        kind = await kind_of(session, product)
        if kind is None:
            continue
        item = {
            "id": str(product.id),
            "type": kind,
            "name": product.name,
            "category": category.name,
            "price_vnd": product.price_vnd,
        }
        if kind == "auto":
            stock = 0
            if product.is_available:
                choices = await supplier_choices(session, product.id)
                if choices:
                    stock = buyable_stock(choices)
                else:
                    stock = await get_stock_count(session, product.id)
            item.update(stock=stock, available=product.is_available and stock > 0,
                        max_quantity=min(stock, 99))
        else:
            state = await product_shop_state(session, product)
            # stock null: giao tay không giới hạn số lượng
            stock = state.stock if state.stock is None else max(state.stock, 0)
            item.update(stock=stock, available=state.available)
            if kind in ("otp", "rental"):
                item["max_quantity"] = 1
                if kind == "rental":
                    item["duration_days"] = product.duration_days or None
            elif kind == "manual":
                item["max_quantity"] = min(stock, 99) if stock is not None else 99
                prompt = _plain(product.customer_info_prompt)
                item["requires_info"] = bool(prompt)
                item["info_prompt"] = prompt or None
            else:
                service, mapping, connection = await ext.service_for(session, product.id)
                item.update(service.api_item(product, mapping, connection))
            if product.processing_time_text:
                item["processing_time"] = product.processing_time_text
        item.update(
            warranty_days=product.warranty_days,
            warranty_hours=product.warranty_hours,
            description=product.description or "",
        )
        result.append(item)
    return result


async def _accounts(session: AsyncSession, order: Order) -> list[str]:
    if order.status not in (OrderStatus.PAID, OrderStatus.FULFILLED):
        return []
    items = await session.scalars(
        select(InventoryItem)
        .where(
            or_(InventoryItem.reserved_order_id == order.id, InventoryItem.sold_order_id == order.id),
            InventoryItem.status.in_([InventoryStatus.RESERVED, InventoryStatus.SOLD]),
        )
        .order_by(InventoryItem.created_at, InventoryItem.id)
    )
    return [decrypt_secret(item.encrypted_payload) for item in items]


def _iso(value: datetime | None) -> str | None:
    return _aware(value).isoformat() if value else None


OTP_CODE = re.compile(r"^Mã OTP: (.+)$", re.M)
WORK_DONE = (
    ServiceWorkStatus.SUBMITTED,
    ServiceWorkStatus.SENDING,
    ServiceWorkStatus.SENT,
    ServiceWorkStatus.REVIEW,
)


async def _refunded(session: AsyncSession, order: Order) -> int:
    """Tiền đã hoàn về ví cho đơn (hoàn cả đơn, hoặc một phần)."""
    total = await session.scalar(
        select(func.coalesce(func.sum(WalletLedger.amount_vnd), 0)).where(
            WalletLedger.order_id == order.id,
            WalletLedger.amount_vnd > 0,
            WalletLedger.entry_type.in_([LedgerEntryType.REFUND, LedgerEntryType.ADJUSTMENT]),
        )
    )
    return int(total or 0)


async def order_view(session: AsyncSession, order: Order) -> dict:
    item = order.items[0] if order.items else None
    job = await session.scalar(select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id))
    status = STATUS.get(order.status, order.status.value.lower())
    view = {
        "order_code": order.order_code,
        "type": "auto",
        "status": status,
        "product_id": str(item.product_id) if item else None,
        "product_name": item.product_name_snapshot if item else None,
        "quantity": item.quantity if item else 0,
        "unit_price_vnd": item.unit_price_vnd if item else 0,
        "total_vnd": order.total_vnd,
        "refunded_vnd": await _refunded(session, order),
        "created_at": _iso(order.created_at),
        "paid_at": _iso(order.paid_at),
    }
    if job is None:
        accounts = await _accounts(session, order)
        if status == "processing" and item is not None and len(accounts) >= item.quantity:
            view["status"] = "completed"
        view["accounts"] = accounts if view["status"] == "completed" else []
        return view
    product = await session.get(Product, item.product_id) if item else None
    kind = (await kind_of(session, product) if product else None) or "manual"
    service = next((s for s in ext.services() if s.api_type == kind), None)
    result = (
        decrypt_secret(job.result_encrypted)
        if job.result_encrypted and job.status in WORK_DONE and order.status != OrderStatus.PAID_OUT_OF_STOCK
        else None
    )
    if status == "processing" and result is not None:
        status = "completed"
    stage = None
    if status == "processing":
        if job.status in (ServiceWorkStatus.FAILED, ServiceWorkStatus.REVIEW):
            stage = "needs_review"  # admin đang kiểm tra và xử lý tay
        elif kind == "otp":
            stage = "waiting_otp" if job.otp_phone else "renting_number"
        elif service is not None:
            stage = service.api_stage
        elif kind == "rental":
            stage = "preparing"
        else:
            stage = "waiting_staff"
    view.update(type=kind, status=status, stage=stage, result=result, accounts=[])
    if kind == "manual":
        view["customer_info"] = job.customer_info
    elif service is not None:
        view.update(service.api_view(job))
    elif kind == "rental":
        days = product.duration_days if product else None  # như expiry.py: hạn theo giá trị hiện tại
        view["duration_days"] = days or None
        view["expires_at"] = (
            _iso(_aware(order.delivered_at) + timedelta(days=days))
            if days and order.delivered_at and status == "completed"
            else None
        )
    elif kind == "otp":
        code = OTP_CODE.search(result or "")
        view["otp"] = {
            "phone": job.otp_phone,
            "phone_international": _international(job.otp_phone) if job.otp_phone else None,
            "expires_at": _iso(job.otp_expires_at),
            "code": code.group(1).strip() if code else None,
        }
    return view


async def find_order(session: AsyncSession, caller: Caller, order_code: str) -> Order:
    from sqlalchemy.orm import selectinload

    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.order_code == order_code.strip().upper(), Order.user_id == caller.user.id)
    )
    if order is None:
        raise ApiError(404, "order_not_found", "Không tìm thấy đơn")
    return order


async def recent_orders(session: AsyncSession, caller: Caller, limit: int) -> list[Order]:
    from sqlalchemy.orm import selectinload

    return list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.user_id == caller.user.id, Order.status != OrderStatus.PENDING_PAYMENT)
            .order_by(Order.created_at.desc())
            .limit(limit)
        )
    )


TAG = re.compile(r"<[^>]+>")


def _international(phone: str) -> str:
    digits = phone.lstrip("+")
    return "+84" + digits[1:] if digits.startswith("0") else "+" + digits


def _text(message: str) -> str:
    """Lời báo của bot (HTML) thành chữ thường cho API."""
    return html.unescape(TAG.sub("", str(message))).strip()


def _check_info(product: Product, value: str | None) -> str | None:
    """Thông tin khách cho hàng giao tay, kiểm như khi khách trả lời bot (order_info.py)."""
    from app.services.order_info import EMAIL_PATTERN, MAX_INFO_LENGTH, _wants_email

    value = (value or "").strip()
    prompt = _plain(product.customer_info_prompt)
    if not prompt:
        return value[:MAX_INFO_LENGTH] or None
    if not value:
        raise ApiError(400, "info_required", f"Sản phẩm cần customer_info: {prompt}")
    if len(value) > MAX_INFO_LENGTH:
        raise ApiError(400, "invalid_info", f"customer_info tối đa {MAX_INFO_LENGTH} ký tự")
    if _wants_email(prompt) and not EMAIL_PATTERN.fullmatch(value):
        raise ApiError(400, "invalid_info", "customer_info phải là một email hợp lệ")
    return value


def _check_price(price: int, expected: int | None) -> None:
    if expected is not None and price > expected:
        amount = f"{price:,}đ".replace(",", ".")
        raise ApiError(400, "price_changed", f"Giá vừa đổi thành {amount} mỗi món, ví chưa bị trừ")


async def buy(
    session: AsyncSession,
    caller: Caller,
    *,
    product_id: uuid.UUID,
    quantity: int,
    client_ref: str | None,
    customer_info: str | None = None,
    extra: dict | None = None,  # trường riêng của dịch vụ cắm thêm
    expected_price: int | None = None,  # giá mỗi món đại lý đã thấy: giá cao hơn thì không mua
) -> tuple[Order, bool]:
    """Mua và trả tiền bằng ví trong 1 giao dịch. (đơn, True nếu là đơn cũ cùng client_ref).
    Lỗi: ApiError; caller phải rollback."""
    from app.services.orders import OrderError, PriceChangedError, create_pending_order
    from app.services.payments import WalletPurchaseError, pay_order_with_wallet
    from app.services.supplier_funds import SupplierFundsError

    if client_ref:
        previous = await session.scalar(
            select(ApiOrderRequest).where(
                ApiOrderRequest.api_key_id == caller.key.id,
                ApiOrderRequest.client_ref == client_ref,
            )
        )
        if previous is not None:
            return await find_order_by_id(session, previous.order_id), True
    product = await session.get(Product, product_id)
    if (
        product is None
        or product.status != ProductStatus.ACTIVE
        or (product.partner_id != caller.bot.partner_id)
    ):
        raise ApiError(404, "product_not_found", "Không tìm thấy sản phẩm")
    kind = await kind_of(session, product)
    if kind is None:
        raise ApiError(400, "not_supported", "Sản phẩm này chưa bán qua API, hãy mua trên bot")
    service_input = info = None
    total = product.price_vnd * quantity
    service = next((s for s in ext.services() if s.api_type == kind), None)
    if service is not None and service.asks_first:
        if not (await product_shop_state(session, product)).available:
            raise ApiError(409, "purchase_failed", "Sản phẩm đang tạm ngưng")
        try:
            offer = await service.quote(session, product, service.api_input(extra or {}))
        except ext.InputError as exc:
            raise ApiError(400, service.api_input_error, _text(exc)) from exc
        if offer.short_note:
            raise ApiError(400, service.api_input_error, offer.short_note)
        service_input, quantity, total = offer.text, offer.quantity, offer.total_vnd
    else:
        if not 1 <= quantity <= 99:
            raise ApiError(400, "invalid_quantity", "Số lượng phải từ 1 đến 99")
        if kind in ("otp", "rental") and quantity != 1:
            raise ApiError(400, "invalid_quantity", "Sản phẩm này mỗi đơn đúng 1")
        if kind == "manual":
            info = _check_info(product, customer_info)
        _check_price(product.price_vnd, expected_price)
    if await balance(session, caller) < total:
        raise ApiError(402, "insufficient_balance", "Số dư ví không đủ")
    try:
        order = await create_pending_order(
            session,
            user_id=caller.user.id,
            product_id=product.id,
            quantity=quantity,
            bot_instance_id=caller.bot.id,
            service_input=service_input,
        )
        _check_price(order.items[0].unit_price_vnd, expected_price)
        order = await pay_order_with_wallet(
            session, order_id=order.id, user_id=caller.user.id, bot_instance_id=caller.bot.id
        )
    except SupplierFundsError as exc:
        raise ApiError(409, "temporarily_unavailable", "Sản phẩm tạm thời chưa mua được") from exc
    except WalletPurchaseError as exc:
        code = "insufficient_balance" if "Số dư" in str(exc) else "purchase_failed"
        raise ApiError(402 if code == "insufficient_balance" else 409, code, str(exc)) from exc
    except PriceChangedError as exc:
        raise ApiError(400, "price_changed", str(exc)) from exc
    except OrderError as exc:
        raise ApiError(409, "purchase_failed", str(exc)) from exc
    order.source = OrderSource.API
    if kind == "manual" and (info or product.customer_info_prompt):
        await _attach_info(session, order, product, info)
    if client_ref:
        session.add(ApiOrderRequest(api_key_id=caller.key.id, client_ref=client_ref, order_id=order.id))
    await session.flush()
    return order, False


async def _attach_info(session: AsyncSession, order: Order, product: Product, info: str | None) -> None:
    """Thông tin đã gửi qua API: bot không hỏi lại trên Telegram, nhân viên thấy ở trang đơn."""
    from app.services.admin_notifications import add_admin_notification

    job = await session.scalar(select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id))
    if job is None:
        return
    job.customer_info = info
    job.info_requested_at = datetime.now(UTC)
    if info:
        await add_admin_notification(
            session,
            store_id=order.store_id,
            bot_instance_id=order.bot_instance_id,
            category="ORDER",
            title=f"Khách gửi thông tin đơn {order.order_code}",
            message=f"{product.name}: {info} (qua API)",
            entity_type="order",
            entity_id=order.id,
            to_telegram=True,
        )


async def find_order_by_id(session: AsyncSession, order_id: uuid.UUID) -> Order:
    from sqlalchemy.orm import selectinload

    return await session.scalar(
        select(Order).options(selectinload(Order.items)).where(Order.id == order_id)
    )


async def api_allowed(session: AsyncSession, user: User, bot: BotInstance) -> bool:
    """Nút 🔑 API trên bot: người được admin thêm, hoặc mọi khách khi shop bật tự tạo key."""
    if user.api_enabled:
        return True
    from app.models.organization import Store

    store = await session.get(Store, bot.store_id)
    return bool(store and store.api_self_serve)


async def revoke_all(session: AsyncSession, user_id: uuid.UUID) -> int:
    keys = list(
        await session.scalars(
            select(CustomerApiKey).where(
                CustomerApiKey.user_id == user_id, CustomerApiKey.revoked_at.is_(None)
            )
        )
    )
    now = datetime.now(UTC)
    for key in keys:
        key.revoked_at = now
    return len(keys)


async def find_customer(session: AsyncSession, text: str) -> User | None:
    """Telegram ID (số) hoặc @username, như khách đã /start với bot."""
    from sqlalchemy import func

    value = (text or "").strip().lstrip("@")
    if not value:
        return None
    if value.isdigit():
        return await session.scalar(select(User).where(User.telegram_user_id == int(value)))
    return await session.scalar(
        select(User).where(func.lower(User.telegram_username) == value.lower()).limit(1)
    )
