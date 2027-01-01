"""A supplier wallet too short to buy for a customer.

Khách trên bot vẫn đặt và chuyển khoản được (create_pending_order allow_short). Tiền về mà ví nguồn
còn thiếu thì tiền vào số dư bot của khách, đơn đóng lại và khách được mời nhắn shop; trả bằng số dư
bot thì dừng trước khi trừ. API đại lý vẫn bị từ chối như trước. Khách không bao giờ thấy tên hay số
dư nguồn. Admin được nhắc nạp (mỗi nguồn một tin mỗi ALERT_EVERY) và một tin cho mỗi đơn đã trả tiền.
"""

import html
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select, true, update

from app.bot.i18n import t
from app.core.security import decrypt_secret
from app.models.catalog import Product, ProductType
from app.models.order import Order, OrderItem, OrderSource
from app.models.organization import AdminNotification
from app.models.payment import ServiceWorkOrder, WalletLedger
from app.models.supplier import SupplierConnection, SupplierProduct
from app.models.user import User
from app.services.admin_notifications import _customer, add_admin_notification

logger = logging.getLogger(__name__)
FRESH_FOR = timedelta(minutes=15)  # same freshness rule as supplier_stock_state
ALERT_EVERY = timedelta(minutes=30)  # one admin alert per supplier per this long
ALERT_ENTITY = "supplier_funds"
LOW_EVERY = timedelta(hours=1)  # số dư nhảy qua lại quanh mức báo: không nhắn dồn
LOW_ENTITY = "supplier_low"
MAX_INFO_SHOWN = 1500  # nội dung khách nhập trong tin admin: Telegram giới hạn 4096 ký tự


@dataclass(frozen=True)
class Shortage:
    supplier_id: uuid.UUID
    supplier_name: str
    store_id: uuid.UUID
    product_name: str
    balance_vnd: int | None  # None = not known (the supplier only said "not enough")
    need_vnd: int | None


class SupplierFundsError(Exception):
    """Raised before an order exists: the supplier wallet cannot cover this purchase."""

    def __init__(self, shortage: Shortage):
        super().__init__("supplier wallet too short")
        self.shortage = shortage


def short_of_funds(
    connection: SupplierConnection | None, unit_cost_vnd: int, quantity: int = 1
) -> bool:
    """True only when the saved balance is known, fresh and below cost × quantity.

    Anything unknown (never synced, sync older than FRESH_FOR, source off, no key, no cost)
    answers False: a failing sync must never turn customers away.
    """
    if connection is None or not connection.is_enabled or not connection.api_key_encrypted:
        return False
    checked = connection.balance_checked_at
    if connection.balance_vnd is None or checked is None or unit_cost_vnd <= 0:
        return False
    checked = checked.replace(tzinfo=UTC) if checked.tzinfo is None else checked
    if datetime.now(UTC) - checked > FRESH_FOR:
        return False
    return connection.balance_vnd < unit_cost_vnd * quantity


async def _live_balance(connection: SupplierConnection) -> int | None:
    from app.services.supplier_orders import supplier_client  # lazy: it imports this module

    try:
        async with supplier_client(
            connection.provider_code,
            decrypt_secret(connection.api_key_encrypted),
            connection.base_url,
        ) as client:
            return await client.balance()
    except Exception:
        logger.warning("Không đọc được số dư nguồn %s", connection.provider_code)
        return None


async def sync_main_shop(session, choices) -> dict:
    """Ví của CTV ở shop chính nằm ngay trong DB này: đọc thẳng và ghi lại vào nguồn, để chọn nguồn
    và tính giá theo số thật. Trả {id kết nối: số dư}."""
    from app.services.supplier_orders import set_balance

    live = {}
    for _, connection in choices:
        if connection is None or connection.provider_code != "MAIN_SHOP" or connection.id in live:
            continue
        live[connection.id] = balance = await _live_balance(connection)
        if balance is not None and balance != connection.balance_vnd:
            await set_balance(session, connection, balance)
    return live


async def ensure_supplier_funds(session, product: Product, quantity: int = 1) -> None:
    """Call before an order or a wallet charge. Raises SupplierFundsError, otherwise returns.

    Several sources: fine as soon as one source with enough stock can pay; only when every such
    source is short does the customer hear about it (the alert names the cheapest of them).
    """
    if product.product_type == ProductType.AUTO_STOCK:
        from app.services.catalog import supplier_stock_state
        from app.services.supplier_orders import supplier_choices  # lazy: it imports this module

        choices = await supplier_choices(session, product.id, quantity)
        choices = [  # the order goes to a source with enough stock; none has: check them all
            (m, c) for m, c in choices if supplier_stock_state(m, c).purchasable >= quantity
        ] or choices
    else:
        mapping = await session.scalar(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id).limit(1)
        )
        # An OTP product's mapping is kept switched off on purpose; it still names the wallet.
        if mapping is None or not (mapping.is_enabled or product.otp_service_id is not None):
            return
        choices = [(mapping, await session.get(SupplierConnection, mapping.supplier_id))]
    if not choices:
        return
    main = {c.id for _, c in choices if c and c.provider_code == "MAIN_SHOP"}
    live = {c.id: await _live_balance(c) for _, c in choices if c and c.id in main}

    def short(m, c) -> bool:
        if c is not None and live.get(c.id) is not None:
            return live[c.id] < m.supplier_price_vnd * quantity
        return short_of_funds(c, m.supplier_price_vnd, quantity)

    if any(not short(m, c) for m, c in choices):
        await sync_main_shop(session, choices)
        return
    from app.services.supplier_orders import set_balance

    # The saved balance can lag a top-up by minutes: ask the supplier before turning anyone away.
    # Hỏi mạng xong hết mới ghi DB, để không giữ khoá ghi trong lúc chờ nguồn trả lời.
    fresh, funded = {}, False
    for mapping, connection in choices:
        if connection.id in live:
            continue
        if connection.id not in fresh:
            fresh[connection.id] = connection, await _live_balance(connection)
        balance = fresh[connection.id][1]
        if balance is not None and balance >= mapping.supplier_price_vnd * quantity:
            funded = True
            break
    for connection, balance in fresh.values():
        if balance is not None:
            connection.balance_checked_at = datetime.now(UTC)
            await set_balance(session, connection, balance)  # giá bán theo nguồn vừa đủ tiền lại
    if funded:
        await sync_main_shop(session, choices)
        return
    mapping, connection = choices[0]
    raise SupplierFundsError(
        Shortage(
            supplier_id=connection.id,
            supplier_name=connection.display_name,
            store_id=connection.store_id,
            product_name=product.name,
            balance_vnd=live.get(connection.id, connection.balance_vnd),
            need_vnd=mapping.supplier_price_vnd * quantity,
        )
    )


def _money(value: int) -> str:
    return f"{value:,}đ".replace(",", ".")


async def alert_low_balance(session, connection: SupplierConnection, before: int | None) -> None:
    """Gọi ngay sau khi ghi số dư mới: vừa tụt qua mức báo thì nhắn admin một lần.

    Đang thấp sẵn thì không nhắc lại; nạp lên rồi tụt lần nữa mới báo. Chỉ nguồn của chủ shop.
    """
    from app.services.admin_overview import low_balance_of  # lazy: nó import vòng lại đây

    limit, now_vnd = low_balance_of(connection), connection.balance_vnd
    if (
        connection.partner_id is not None
        or not connection.is_enabled
        or before is None
        or now_vnd is None
        or not now_vnd < limit <= before
    ):
        return
    recent = await session.scalar(
        select(AdminNotification.id)
        .where(
            AdminNotification.entity_id == connection.id,
            or_(
                and_(
                    AdminNotification.entity_type == LOW_ENTITY,
                    AdminNotification.created_at > datetime.now(UTC) - LOW_EVERY,
                ),
                and_(  # vừa nhắc nạp vì nguồn từ chối: cùng một lần thiếu tiền
                    AdminNotification.entity_type == ALERT_ENTITY,
                    AdminNotification.created_at > datetime.now(UTC) - ALERT_EVERY,
                ),
            ),
        )
        .limit(1)
    )
    if recent is not None:
        return
    await add_admin_notification(
        session,
        store_id=connection.store_id,
        category="PAYMENT",
        severity="WARNING",
        title=f"{connection.display_name} {'hết' if now_vnd <= 0 else 'sắp hết'} số dư API",
        message=f"Còn {_money(now_vnd)}, dưới mức báo {_money(limit)}. Nạp thêm để bot không "
        "ngừng bán. Đổi mức báo: web quản trị, Nguồn API, chọn nguồn, Kết nối.",
        entity_type=LOW_ENTITY,
        entity_id=connection.id,
        to_telegram=True,
        always=True,
    )


async def alert_supplier_short(
    session,
    shortage: Shortage,
    *,
    paid: bool = False,
    switched: bool = False,
    waiting: bool = False,
    customer: str = "",
    order_code: str = "",
) -> None:
    """Queue the admin alert (also sent to the admin's Telegram) unless one went out recently.

    The caller commits. `paid`: a customer had already paid and was refunded.
    `switched`: nguồn từ chối vì thiếu tiền, đơn được chuyển sang nguồn khác nên khách không sao.
    `waiting`: khách vừa đặt và cầm mã thanh toán, tiền chưa về.
    `customer`: các dòng về khách và món. Có order_code (đơn đã trả tiền, chỉ gọi một lần cho mỗi
    đơn) thì luôn gửi; không có thì mỗi khách và món một tin mỗi ALERT_EVERY.
    """
    owner = await session.get(SupplierConnection, shortage.supplier_id)
    if owner is not None and owner.partner_id is not None:
        if switched:
            return
        # Ví của CTV: chỉ báo CTV đó, chủ shop không nạp hộ được
        from app.services.partner_shop import alert_partner

        await alert_partner(
            session, owner.partner_id,
            f"⚠️ <b>{html.escape(shortage.supplier_name)}</b> thiếu số dư nên khách chưa mua được "
            f"{html.escape(shortage.product_name)}. Hãy nạp thêm tiền"
            + (
                " (khách đã được hoàn vào ví)." if paid
                else " (khách đang cầm mã thanh toán, nạp kịp thì bot tự giao)." if waiting
                else "."
            ),
        )
        return
    recent = None if order_code else await session.scalar(
        select(AdminNotification.id)
        .where(
            AdminNotification.message.contains(customer, autoescape=True) if customer else true(),
            # vừa có tin sắp hết số dư thì khỏi nhắn thêm khi khách không bị ảnh hưởng
            AdminNotification.entity_type.in_([ALERT_ENTITY, LOW_ENTITY] if switched else [ALERT_ENTITY]),
            AdminNotification.entity_id == shortage.supplier_id,
            AdminNotification.created_at > datetime.now(UTC) - ALERT_EVERY,
        )
        .limit(1)
    )
    if recent is not None:
        return
    if shortage.balance_vnd is not None and shortage.need_vnd:
        detail = (
            f"còn {_money(shortage.balance_vnd)}, cần {_money(shortage.need_vnd)} "
            f"cho {shortage.product_name}"
        )
        if (lack := shortage.need_vnd - shortage.balance_vnd) > 0:
            detail += f", thiếu {_money(lack)}"
    else:
        detail = f"không đủ tiền mua {shortage.product_name}"
        if shortage.need_vnd:
            detail += f", cần {_money(shortage.need_vnd)}"
    if customer:
        await add_admin_notification(
            session,
            store_id=shortage.store_id,
            category="PAYMENT",
            severity="ERROR",
            title=(
                f"Khách đã trả tiền, {shortage.supplier_name} thiếu số dư · {order_code}"
                if order_code
                else f"{shortage.supplier_name} thiếu số dư, khách chưa mua được"
            ),
            message=f"{customer}\n{shortage.supplier_name} thiếu số dư ({detail}).\n"
            + (PAID_NEXT if order_code else "Nạp tiền ở nhà cung cấp rồi nhắn khách mua lại."),
            entity_type=ALERT_ENTITY,
            entity_id=shortage.supplier_id,
            always=True,
        )
        return
    outcome = (
        "Đơn của khách được chuyển sang nguồn khác."
        if switched
        else "Tiền khách đã hoàn vào ví bot."
        if paid
        else "Khách vừa đặt và đã được đưa mã thanh toán, chưa trả tiền. Nạp kịp thì bot tự mua và "
        "giao; tiền khách về mà vẫn thiếu thì bot cộng vào số dư của khách và báo bạn."
        if waiting
        else "Khách chưa bị trừ tiền."
    )
    # No bot id: the supplier wallet is the owner's, so the alert goes to the default bot's admins
    # (and past each bot's notification switches) whichever bot the customer used.
    await add_admin_notification(
        session,
        store_id=shortage.store_id,
        category="PAYMENT",
        severity="ERROR",
        title=f"{shortage.supplier_name} thiếu số dư, cần nạp tiền",
        message=f"{shortage.supplier_name} thiếu số dư ({detail}). {outcome} "
        "Nạp tiền ở nhà cung cấp; bot tự cập nhật số dư sau vài phút.",
        entity_type=ALERT_ENTITY,
        entity_id=shortage.supplier_id,
        always=True,
    )


PAID_NEXT = (
    "Đơn đã đóng, bot không tự mua lại. Nạp tiền ở nhà cung cấp rồi nhắn khách đặt lại bằng số dư bot."
)


async def _lock(session, shortage: Shortage) -> None:
    """Giữ khoá ghi trước khi xem đã nhắc chưa, để hai khách cùng lúc không thành hai tin."""
    await session.execute(
        update(SupplierConnection)
        .where(SupplierConnection.id == shortage.supplier_id)
        .values(is_enabled=SupplierConnection.is_enabled)
        .execution_options(synchronize_session=False)
    )


async def alert_order_waiting(session, shortage: Shortage) -> None:
    """Khách sắp nhận mã thanh toán trong lúc ví nguồn thiếu: nhắc nạp cho kịp. Lỗi không cản đơn."""
    try:
        async with session.begin_nested():
            await _lock(session, shortage)
            await alert_supplier_short(session, shortage, waiting=True)
    except Exception:
        logger.exception("Không tạo được cảnh báo nguồn thiếu số dư")


def buyer_lines(user: User | None, product_name: str, quantity: int, info: str | None) -> str:
    """Ai mua gì, đã nhập gì; cho tin admin."""
    text = f"Khách: {_customer(user)}\nSản phẩm: {product_name} × {quantity}"
    if info:
        text += f"\nKhách nhập: {info[:MAX_INFO_SHOWN]}"
    return text


async def paid_with_balance(session, order: Order) -> bool:
    return await session.scalar(
        select(WalletLedger.id).where(WalletLedger.idempotency_key == f"wallet-purchase:{order.id}")
    ) is not None


async def alert_paid_short(session, order: Order, shortage: Shortage | None) -> None:
    """Đơn đã trả tiền, ví nguồn thiếu, tiền vừa về số dư khách: đúng một tin cho mỗi đơn.
    Gọi trong giao dịch hoàn tiền, sau khi đã nhận đơn (chỉ một nơi nhận được)."""
    user = await session.get(User, order.user_id)
    item = await session.scalar(select(OrderItem).where(OrderItem.order_id == order.id).limit(1))
    info = await session.scalar(
        select(ServiceWorkOrder.customer_info).where(ServiceWorkOrder.order_id == order.id)
    )
    amount = _money(order.total_vnd)
    name = item.product_name_snapshot if item else order.order_code
    details = (
        f"Mã đơn: {order.order_code}\n"
        f"{buyer_lines(user, name, item.quantity if item else 1, info)}\n"
        + (
            f"Khách trả {amount} bằng số dư bot, bot đã trả lại đủ vào số dư."
            if await paid_with_balance(session, order)
            else f"Khách đã chuyển {amount}, bot đã cộng đủ vào số dư của khách."
        )
    )
    if shortage is not None:
        try:  # never let the alert undo the refund
            async with session.begin_nested():
                await alert_supplier_short(
                    session, shortage, paid=True, customer=details, order_code=order.order_code
                )
            if order.partner_id is None:
                return
        except Exception:
            logger.exception("Không tạo được cảnh báo nguồn thiếu số dư")
    # Đơn của CTV (tin trên chỉ nhắc CTV nạp tiền), hoặc tin trên không tạo được
    await add_admin_notification(
        session,
        store_id=order.store_id,
        bot_instance_id=order.bot_instance_id,
        category="PAYMENT",
        severity="ERROR",
        title=f"Đã cộng vào số dư khách {order.order_code}",
        message=f"{details}\nChưa mua được hàng vì thiếu tiền nhập. Đơn đã đóng, bot không tự mua lại.",
        entity_type="order",
        entity_id=order.id,
    )


async def report_shortage(session, shortage: Shortage, customer: str = "") -> None:
    """Lượt mua vừa bị từ chối vì ví nguồn thiếu tiền (chưa thu gì): bỏ giao dịch đó, nhắc nạp rồi
    commit. customer: xem alert_supplier_short."""
    try:
        await session.rollback()
        await _lock(session, shortage)
        await alert_supplier_short(session, shortage, customer=customer)
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Không tạo được cảnh báo nguồn thiếu số dư")


def _support_name(language: str | None, support_username: str | None) -> str:
    username = (support_username or "").strip().removeprefix("@")
    return f"@{html.escape(username)}" if username else t(language, "support_fallback")


def support_markup(language: str, support_username: str | None):
    """Nút nhắn shop; None khi chưa cấu hình nick hỗ trợ."""
    from app.bot.keyboards import support_keyboard  # lazy: nó import vòng lại các dịch vụ

    return support_keyboard(language, (support_username or "").strip().removeprefix("@"))


async def refunded_message(session, order: Order) -> tuple:
    """(chữ, nút) gửi khách khi tiền của đơn đã về số dư vì ví nguồn thiếu. Đọc trước khi commit."""
    from app.services.bot_config import get_bot_configuration
    from app.services.bot_home import language_for

    user = await session.get(User, order.user_id)
    configuration = await get_bot_configuration(session, order.bot_instance_id)
    username = configuration.support_username if configuration else None
    language = await language_for(session, order.bot_instance_id, user)
    if order.source != OrderSource.TELEGRAM:  # mua qua API: giữ câu cũ
        return problem_text(
            language, username, order_code=order.order_code, amount_vnd=order.total_vnd
        ), None
    key = "short_returned" if await paid_with_balance(session, order) else "short_credited"
    text = t(language, key).format(
        order_code=html.escape(order.order_code), amount=_money(order.total_vnd),
        support=_support_name(language, username),
    )
    return text, support_markup(language, username)


def refund_reason(order: Order) -> str:
    """Dòng khách thấy ở lịch sử ví."""
    if order.source != OrderSource.TELEGRAM:
        return f"Hết hàng, hoàn tiền · {order.order_code}"
    return f"Tiền đơn hàng cộng vào số dư · {order.order_code}"


def problem_text(
    language: str | None,
    support_username: str | None,
    *,
    order_code: str | None = None,
    amount_vnd: int | None = None,
) -> str:
    """What the customer reads. No supplier name, no balance. With an order: money is back."""
    support = _support_name(language, support_username)
    if order_code is None:
        return t(language, "supplier_problem").format(support=support)
    return t(language, "supplier_problem_refunded").format(
        order_code=html.escape(order_code), amount=_money(amount_vnd or 0), support=support
    )
