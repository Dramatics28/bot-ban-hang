import functools
import html
import logging
import math
import re
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app import ext
from app.bot.i18n import (
    bot_language,
    can_choose_language,
    local,
    normalize_language,
    t,
    user_language,
)
from app.bot.keyboards import (
    support_keyboard,
    language_keyboard,
    main_menu,
    order_payment_keyboard,
    orders_keyboard,
    product_keyboard,
    products_keyboard,
    shop_keyboard,
    topup_keyboard,
    topup_method_keyboard,
    topup_payment_keyboard,
    wallet_keyboard,
)
from app.core.security import decrypt_secret
from app.db.session import SessionLocal
from app.models.catalog import Category, InventoryItem, Product
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import (
    BotApprovalStatus,
    BotInstance,
    BotSubscriber,
    PaymentAccount,
)
from app.models.payment import (
    Delivery,
    DeliveryStatus,
    ServiceWorkOrder,
    ServiceWorkStatus,
    Wallet,
)
from app.models.user import User
from app.models.warranty import WarrantyCoverage
from app.services.admin_telegram import (
    CANCEL,
    CANCEL_NO,
    CANCEL_OK,
    REPLY_HINT,
    admin_ids_for_bot,
    cancel_failed_order,
    cancel_keyboard,
    cancellable_order,
    confirm_cancel_keyboard,
    deliver_from_admin_reply,
    is_admin_delivery_reply,
    may_act_on_order,
    refund_left,
)
from app.services.bot_config import get_bot_configuration
from app.services.bot_home import home_for_bot, welcome_text
from app.services.catalog import (
    get_active_product,
    is_hidden_on_bot,
    get_sold_count,
    list_category_states,
    list_products,
    list_start_product_states,
    product_shop_state,
    sold_out_last,
)
from app.services.catalog_icons import (
    category_icon,
    custom_icons_used,
    icon_html,
    plain_icons,
    premium_html,
    product_icon,
)
from app.services.customer_api import api_allowed
from app.services.order_info import save_customer_info
from app.services.orders import (
    OrderError,
    build_delivery_caption,
    build_delivery_document,
    build_delivery_message,
    cancel_pending_order,
    create_pending_order,
    delivery_copy_keyboard,
    one_per_order,
)
from app.services.payment_accounts import ready_vnd_account_for_bot
from app.services.payments import (
    WalletPurchaseError,
    create_topup_attempt,
    get_payment_configuration,
    hold_pending_order,
    parse_topup_amount,
    pay_order_with_wallet,
    price_change_notice,
)
from app.services.premium_emoji import could_be_emoji_refusal
from app.services.supplier_orders import save_price
from app.services.supplier_funds import (
    alert_order_waiting,
    buyer_lines,
    ensure_supplier_funds,
    Shortage,
    SupplierFundsError,
    problem_text,
    report_shortage,
    support_markup,
)
from app.services.telegram_sender import send_for_bot_user
from app.services.tenancy import get_default_context
from app.services.usdt_pay import (
    LABELS as USDT_LABELS,
)
from app.services.usdt_pay import (
    UsdtError,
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
from app.services.warranty_time import warranty_label

router = Router()


async def _bot_language_middleware(handler, event, data):
    """Bot Tiếng Việt/English trả lời khách bằng ngôn ngữ của bot (i18n.user_language)."""
    async with SessionLocal() as session:
        bot = await _find_bot_instance(session, event.bot.id)
    token = bot_language.set(bot.language if bot is not None else None)
    try:
        return await handler(event, data)
    finally:
        bot_language.reset(token)


router.message.outer_middleware(_bot_language_middleware)
router.callback_query.outer_middleware(_bot_language_middleware)
VIETNAM_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
logger = logging.getLogger(__name__)

_plain_icon_bots: set[int] = set()


def premium_emoji_fallback(handler):
    """Redo a read-only shop screen with normal emoji if Telegram refuses the Premium ones."""

    @functools.wraps(handler)
    async def wrapper(event, *args, **kwargs):
        plain = plain_icons.set(event.bot.id in _plain_icon_bots)
        used = custom_icons_used.set(False)
        try:
            return await handler(event, *args, **kwargs)
        except TelegramBadRequest as exc:
            if plain_icons.get() or not custom_icons_used.get() or not could_be_emoji_refusal(exc):
                raise
            logger.warning("Telegram từ chối emoji Premium (%s); bot dùng emoji thường.", exc)
            plain_icons.set(True)
            result = await handler(event, *args, **kwargs)
            _plain_icon_bots.add(event.bot.id)  # until restart: the owner may lack Premium
            return result
        finally:
            custom_icons_used.reset(used)
            plain_icons.reset(plain)

    return wrapper


class PurchaseForm(StatesGroup):
    quantity = State()
    payment = State()
    service_input = State()  # dịch vụ hỏi khách trước khi trả tiền (app/ext.py)


# One-tap quantities on the quantity prompt (only those within the current limit are shown);
# any other amount can still be typed.
QUICK_QUANTITIES = (1, 2, 3, 5, 10)



def money(value: int) -> str:
    return f"{value:,}".replace(",", ".") + "đ"


async def _find_user(session, telegram_user_id: int) -> User | None:
    return await session.scalar(select(User).where(User.telegram_user_id == telegram_user_id))


async def _find_bot_instance(session, telegram_bot_id: int) -> BotInstance:
    bot = await session.scalar(
        select(BotInstance).where(
            BotInstance.telegram_bot_id == telegram_bot_id,
            BotInstance.is_enabled.is_(True),
            BotInstance.approval_status == BotApprovalStatus.APPROVED,
        )
    )
    if bot is not None:
        return bot
    _store, default_bot = await get_default_context(session)
    return default_bot


async def _callback_language(session, callback: CallbackQuery) -> str:
    user = await _find_user(session, callback.from_user.id)
    return user_language(user.language_code if user else "vi")


def _web_app_url(bot_instance: BotInstance, language: str, private: bool) -> str:
    """Địa chỉ web app, "" khi không mở được: chat nhóm, khách tiếng Anh, chưa có tên miền https."""
    from app.core.config import get_settings

    base = (get_settings().public_base_url or "").rstrip("/")
    if not private or language != "vi" or not base.startswith("https://"):
        return ""
    return f"{base}/cua-hang/{bot_instance.id}"


async def _home_content(
    session, telegram_bot_id: int, language: str, *, viewer: int = 0
):
    """viewer: ID Telegram của người đang xem trong chat riêng, 0 nếu là chat nhóm."""
    bot_instance = await _find_bot_instance(session, telegram_bot_id)
    configuration = await get_bot_configuration(session, bot_instance.id)
    home = await home_for_bot(session, bot_instance)
    products = await list_start_product_states(session, bot_instance.partner_id, bot_instance.id)
    categories = [
        item
        for item in await list_category_states(session, bot_instance.partner_id, bot_instance.id)
        if item.category.slug != "tai-khoan"
    ]
    welcome = welcome_text(
        home,
        language,
        configuration.shop_name if configuration else "Cửa hàng",
        empty=not products and not categories,
    )
    url = _web_app_url(bot_instance, language, bool(viewer))
    # nút chưa bật: admin của shop vẫn thấy để xem trước, khách thì không
    preview = bool(
        url and bot_instance.partner_id is None
        and viewer in await admin_ids_for_bot(session, bot_instance.id)
    )
    return welcome, shop_keyboard(products, categories, language, home, url, preview)


async def _product_content(session, telegram_bot_id: int, product_id: uuid.UUID, language: str):
    bot_instance = await _find_bot_instance(session, telegram_bot_id)
    product = await get_active_product(session, product_id, bot_instance.partner_id, bot_instance.id)
    if product is None:
        return None
    state = await product_shop_state(session, product)
    stock_line = ""
    if product.show_stock_stats:
        sold = await get_sold_count(session, product.id)
        if state.paused and state.source_stock is not None:
            stock_line = t(language, "source_stock_paused").format(stock=state.source_stock) + "\n"
        elif state.stock is None:
            stock_line = t(language, "manual_order_stats").format(sold=sold) + "\n"
        else:
            stock_line = (
                t(language, "stock_sales_stats").format(stock=state.stock, sold=sold) + "\n"
            )
    icon = icon_html(product_icon(product.icon_emoji), product.custom_emoji_id)
    name = html.escape(local(product, "name", language))
    en = normalize_language(language) == "en"
    duration_line = (
        (f"⏳ Duration: {product.duration_days} days\n" if en
         else f"⏳ Thời hạn thuê: {product.duration_days} ngày\n")
        if product.duration_days else ""
    )
    availability = (
        t(language, "available") if state.available
        else t(language, "paused") if state.paused else t(language, "sold_out")
    )
    detail = (
        f"<blockquote>{'⭐ ' if product.is_pinned else ''}{icon} <b>{name}</b>\n\n"
        f"💰 {t(language, 'price')}: <b>{money(product.price_vnd)}</b>\n"
        f"{duration_line}"
        f"{stock_line}"
        f"{'🟢' if state.available else '🔴'} <b>{availability}</b>\n"
        f"🛡 {t(language, 'warranty')}: "
        f"{warranty_label(product.warranty_days, product.warranty_hours, 'en' if en else 'vi')}</blockquote>\n\n"
        f"📝 <b>{'Product info' if en else 'Thông tin sản phẩm'}</b>\n"
        f"{premium_html(local(product, 'description', language) or t(language, 'updating'))}\n\n"
        + (
            ("👉 <b>Tap Buy now to enter a quantity.</b>" if en
             else "👉 <b>Nhấn Mua ngay để nhập số lượng.</b>")
            if state.available else ""
        )
    )
    # Products of the hidden "tai-khoan" category sit on the home screen itself: no "Quay lại"
    # to that hidden list (it showed a stray "Chọn sản phẩm:" screen); "Trang chính" goes back.
    category_slug = await session.scalar(
        select(Category.slug).where(Category.id == product.category_id)
    )
    return detail, product_keyboard(
        product.id, state.available, language, paused=state.paused,
        category_id=None if category_slug == "tai-khoan" else product.category_id,
    ), product.image_data


def _order_history_content(orders: list[Order], language: str) -> str:
    if not orders:
        return t(language, "no_orders")
    lines = [f"<b>{t(language, 'recent_orders')}</b>"]
    status_labels = {
        "PENDING_PAYMENT": t(language, "pending_payment"),
        "PAID": t(language, "paid"),
        "FULFILLED": t(language, "fulfilled"),
        "EXPIRED": t(language, "expired"),
        "CANCELLED": t(language, "cancelled"),
        "PAID_OUT_OF_STOCK": t(language, "paid_out_of_stock_status"),
    }
    for index, order in enumerate(orders, 1):
        item = order.items[0] if order.items else None
        product_line = (
            f"{html.escape(item.product_name_snapshot)} x{item.quantity}"
            if item
            else order.order_code
        )
        lines.extend(
            [
                "",
                f"{index}. <b>{html.escape(order.order_code)}</b>",
                f"   {product_line}",
                f"   {money(order.total_vnd)} — {_local_date(order.created_at)} — "
                f"{status_labels.get(order.status.value, order.status.value)}",
            ]
        )
    return "\n".join(lines)


def _local_date(value: datetime | None) -> str:
    if value is None:
        return "—"
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return aware.astimezone(VIETNAM_TIMEZONE).strftime("%Y-%m-%d")


async def _wallet_content(session, user: User, bot_instance: BotInstance, language: str) -> str:
    subscriber = await session.scalar(
        select(BotSubscriber).where(
            BotSubscriber.bot_instance_id == bot_instance.id,
            BotSubscriber.user_id == user.id,
        )
    )
    notifications_enabled = bool(
        user.notification_enabled and subscriber and subscriber.notification_enabled
    )
    partner_condition = (
        Wallet.partner_id == bot_instance.partner_id
        if bot_instance.partner_id is not None
        else Wallet.partner_id.is_(None)
    )
    wallet = await session.scalar(
        select(Wallet).where(Wallet.user_id == user.id, partner_condition)
    )
    order_partner_condition = (
        Order.partner_id == bot_instance.partner_id
        if bot_instance.partner_id is not None
        else Order.partner_id.is_(None)
    )
    completed_count, total_spent = (
        await session.execute(
            select(func.count(Order.id), func.coalesce(func.sum(Order.total_vnd), 0)).where(
                Order.user_id == user.id,
                order_partner_condition,
                Order.status == OrderStatus.FULFILLED,
            )
        )
    ).one()
    recent = list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items))
            .where(
                Order.user_id == user.id,
                order_partner_condition,
                Order.status == OrderStatus.FULFILLED,
            )
            .order_by(Order.delivered_at.desc(), Order.created_at.desc())
            .limit(5)
        )
    )
    lines = [
        f"<b>{t(language, 'account_title')}</b>",
        "",
        f"💳 {t(language, 'wallet_balance')}: <b>{money(wallet.balance_vnd if wallet else 0)}</b>",
        f"🔔 {t(language, 'notification_status')}: "
        f"<b>{t(language, 'enabled' if notifications_enabled else 'disabled')}</b>",
        f"📦 {t(language, 'completed_orders_count')}: <b>{completed_count}</b>",
        f"💰 {t(language, 'total_spent')}: <b>{money(int(total_spent or 0))}</b>",
        "",
        f"🕘 <b>{t(language, 'latest_orders')}:</b>",
    ]
    if not recent:
        lines.append(t(language, "no_completed_orders"))
    for index, order in enumerate(recent, 1):
        item = order.items[0] if order.items else None
        product_line = (
            f"{html.escape(item.product_name_snapshot)} x{item.quantity}"
            if item
            else order.order_code
        )
        lines.extend(
            [
                "",
                f"{index}. <b>{html.escape(order.order_code)}</b>",
                f"   {product_line}",
                f"   {money(order.total_vnd)} — "
                f"{_local_date(order.delivered_at or order.created_at)}",
            ]
        )
    return "\n".join(lines)


async def _payment_account_for_bot(session, bot_instance: BotInstance) -> PaymentAccount | None:
    return await ready_vnd_account_for_bot(session, bot_instance)


async def _replace_payment_prompt(callback: CallbackQuery, text: str, keyboard) -> None:
    if callback.message.photo:
        try:
            await callback.message.delete()
        except TelegramAPIError:
            await callback.message.edit_caption("Đơn này đã kết thúc. Không dùng lại mã QR.")
        await callback.message.answer(text, reply_markup=keyboard)
    else:
        await callback.message.edit_text(text, reply_markup=keyboard)


async def _recent_orders(session, user: User, bot_instance: BotInstance) -> list[Order]:
    partner_condition = (
        Order.partner_id == bot_instance.partner_id
        if bot_instance.partner_id is not None
        else Order.partner_id.is_(None)
    )
    return list(
        await session.scalars(
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.user_id == user.id, partner_condition)
            .order_by(Order.created_at.desc())
            .limit(20)
        )
    )


@router.message(CommandStart())
@premium_emoji_fallback
async def start(message: Message, state: FSMContext | None = None) -> None:
    if message.from_user is None:
        return
    if state is not None:
        await state.clear()
    async with SessionLocal() as session:
        async with session.begin():
            bot_instance = await _find_bot_instance(session, message.bot.id)
            user = await upsert_telegram_user(
                session,
                telegram_user_id=message.from_user.id,
                telegram_chat_id=message.chat.id,
                telegram_username=message.from_user.username,
                first_name=message.from_user.first_name,
                last_name=message.from_user.last_name,
                language_code=message.from_user.language_code,
            )
            await upsert_bot_subscriber(
                session,
                user=user,
                bot_instance_id=bot_instance.id,
                telegram_chat_id=message.chat.id,
            )
            if user.language_selected_at is None and can_choose_language():
                welcome_message = t(user.language_code, "choose_language")
                keyboard = language_keyboard()
                opening_message = "🌐 Chọn ngôn ngữ…"
            else:
                language = user_language(user.language_code)
                welcome_message, keyboard = await _home_content(
                    session, message.bot.id, language, viewer=message.chat.id if message.chat.type == "private" else 0
                )
                opening_message = "🛍 Đang mở cửa hàng…"
    # Remove a reply keyboard left by older bot versions, then turn the same
    # message into the language prompt or shop menu.
    sent = await message.answer(opening_message, reply_markup=ReplyKeyboardRemove())
    try:
        await sent.edit_text(welcome_message, reply_markup=keyboard)
    except TelegramAPIError:
        try:
            await sent.delete()
        except TelegramAPIError:
            logger.warning("Không xóa được tin mở cửa hàng tạm thời")
        await message.answer(welcome_message, reply_markup=keyboard)


@router.message(F.text.in_({"🛒 Sản phẩm", "🛒 Products"}))
@router.message(Command("menu", "products"))
@premium_emoji_fallback
async def command_menu(message: Message) -> None:
    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await _find_user(session, message.from_user.id)
        if user is None:
            await start(message)
            return
        language = user_language(user.language_code)
        text, keyboard = await _home_content(
            session, message.bot.id, language, viewer=message.chat.id if message.chat.type == "private" else 0
        )
    await message.answer(text, reply_markup=keyboard)


@router.message(F.text.in_({"👤 Tài khoản", "👤 Account"}))
@router.message(Command("account"))
async def command_account(message: Message) -> None:
    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await _find_user(session, message.from_user.id)
        if user is None:
            await start(message)
            return
        language = user_language(user.language_code)
        bot_instance = await _find_bot_instance(session, message.bot.id)
        text = await _wallet_content(session, user, bot_instance, language)
        subscriber = await session.scalar(
            select(BotSubscriber).where(
                BotSubscriber.bot_instance_id == bot_instance.id,
                BotSubscriber.user_id == user.id,
            )
        )
        notifications_enabled = bool(
            user.notification_enabled and subscriber and subscriber.notification_enabled
        )
    await message.answer(text, reply_markup=wallet_keyboard(language, notifications_enabled))


@router.message(F.text.in_({"📦 Đơn hàng", "📦 Orders"}))
@router.message(Command("orders"))
async def command_orders(message: Message) -> None:
    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await _find_user(session, message.from_user.id)
        if user is None:
            await start(message)
            return
        language = user_language(user.language_code)
        bot_instance = await _find_bot_instance(session, message.bot.id)
        orders = await _recent_orders(session, user, bot_instance)
    await message.answer(
        _order_history_content(orders, language),
        reply_markup=orders_keyboard(orders, language),
    )


@router.message(F.text.in_({"💬 Hỗ trợ", "💬 Support"}))
@router.message(Command("support"))
async def command_support(message: Message) -> None:
    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await _find_user(session, message.from_user.id)
        if user is None:
            await start(message)
            return
        language = user_language(user.language_code)
        bot_instance = await _find_bot_instance(session, message.bot.id)
        configuration = await get_bot_configuration(session, bot_instance.id)
    username = (configuration.support_username or "").removeprefix("@") if configuration else ""
    if username:
        text = (
            f"💬 Liên hệ hỗ trợ: @{html.escape(username)}"
            if language == "vi"
            else f"💬 Contact support: @{html.escape(username)}"
        )
    else:
        text = (
            "Cửa hàng chưa thiết lập tài khoản hỗ trợ. Vui lòng liên hệ quản trị cửa hàng."
            if language == "vi"
            else "The shop has not set up a support account yet. Please contact the shop admin."
        )
    await message.answer(text)


@router.message(Command("language"))
async def command_language(message: Message) -> None:
    if not can_choose_language():  # bot Tiếng Việt / English: không cho đổi
        await command_menu(message)
        return
    async with SessionLocal() as session:
        user = await _find_user(session, message.from_user.id) if message.from_user else None
        language = user_language(user.language_code if user else "vi")
    await message.answer(t(language, "choose_language"), reply_markup=language_keyboard())


@router.callback_query(F.data == "choose_language")
async def choose_language(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
    await callback.message.edit_text(
        t(language, "choose_language"), reply_markup=language_keyboard()
    )
    await callback.answer()


@router.callback_query(F.data == "notifications:off")
async def disable_notifications(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        language = user_language(user.language_code if user else "vi")
        if user is not None:
            bot_instance = await _find_bot_instance(session, callback.bot.id)
            subscriber = await session.scalar(
                select(BotSubscriber).where(
                    BotSubscriber.bot_instance_id == bot_instance.id,
                    BotSubscriber.user_id == user.id,
                )
            )
            if subscriber is not None:
                subscriber.notification_enabled = False
            await session.commit()
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer(t(language, "notifications_disabled"), show_alert=True)


@router.message(Command("notifications_on"))
async def enable_notifications(message: Message) -> None:
    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await _find_user(session, message.from_user.id)
        if user is None:
            await message.answer("Hãy gửi /start trước khi bật thông báo.")
            return
        bot_instance = await _find_bot_instance(session, message.bot.id)
        subscriber = await session.scalar(
            select(BotSubscriber).where(
                BotSubscriber.bot_instance_id == bot_instance.id,
                BotSubscriber.user_id == user.id,
            )
        )
        if subscriber is None:
            await message.answer("Hãy gửi /start trước khi bật thông báo.")
            return
        user.notification_enabled = True
        subscriber.notification_enabled = True
        await session.commit()
    await message.answer("Đã bật nhận thông báo cho bot này.")


@router.callback_query(F.data == "notifications:toggle")
async def toggle_notifications(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        if user is None:
            await callback.answer("Hãy gửi /start trước", show_alert=True)
            return
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        subscriber = await session.scalar(
            select(BotSubscriber).where(
                BotSubscriber.bot_instance_id == bot_instance.id,
                BotSubscriber.user_id == user.id,
            )
        )
        if subscriber is None:
            await callback.answer("Hãy gửi /start trước", show_alert=True)
            return
        language = user_language(user.language_code)
        enabled = not (user.notification_enabled and subscriber.notification_enabled)
        if enabled:
            user.notification_enabled = True
        subscriber.notification_enabled = enabled
        await session.commit()
        text = await _wallet_content(session, user, bot_instance, language)
    await callback.message.edit_text(text, reply_markup=wallet_keyboard(language, enabled))
    await callback.answer(t(language, "enabled" if enabled else "disabled"))


@router.callback_query(F.data == "api_info")
async def api_info(callback: CallbackQuery) -> None:
    """Nút 🔑 API: khách tự xem / tạo / thu hồi API key của mình."""
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        if user is None:
            await callback.answer("Hãy gửi /start trước", show_alert=True)
            return
        language = user_language(user.language_code)
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        if not await api_allowed(session, user, bot_instance):
            home = await home_for_bot(session, bot_instance)
            await callback.message.answer(
                t(language, "api_contact"), reply_markup=support_keyboard(language, home["support"])
            )
            await callback.answer()
            return
        text, keyboard = await _api_screen(session, user, bot_instance, language)
    await callback.message.answer(text, reply_markup=keyboard, disable_web_page_preview=True)
    await callback.answer()


def _docs_url() -> str:
    from app.core.config import get_settings

    base = (get_settings().public_base_url or "").rstrip("/")
    return f"{base}/api/docs" if base.startswith("https://") else ""


async def _api_screen(session, user: User, bot_instance: BotInstance, language: str):
    from app.models.api_key import CustomerApiKey
    from app.services.customer_api import _aware as aware

    keys = list(
        await session.scalars(
            select(CustomerApiKey)
            .where(
                # mọi bot: mỗi người chỉ 1 key nên phải thấy (và thu hồi được) key tạo ở bot khác
                CustomerApiKey.user_id == user.id,
                CustomerApiKey.revoked_at.is_(None),
            )
            .order_by(CustomerApiKey.created_at)
        )
    )
    lines = [t(language, "api_intro"), ""]
    if keys:
        lines.append(t(language, "api_keys_list"))
        for key in keys:
            used = (
                f"{t(language, 'api_last_used')} "
                + aware(key.last_used_at).astimezone(VIETNAM_TIMEZONE).strftime("%d/%m %H:%M")
                if key.last_used_at
                else t(language, "api_never_used")
            )
            lines.append(f"• <code>{html.escape(key.key_prefix)}…</code> · {used}")
    else:
        lines.append(t(language, "api_keys_none"))
    docs = _docs_url()
    rows = (
        []
        if keys
        else [[InlineKeyboardButton(text=t(language, "api_create"), callback_data="api_new")]]
    )
    rows += [
        [
            InlineKeyboardButton(
                text=t(language, "api_revoke").format(prefix=key.key_prefix),
                callback_data=f"api_del:{key.id}",
            )
        ]
        for key in keys
    ]
    if docs:
        lang = "en" if language == "en" else "vi"
        rows.append([InlineKeyboardButton(text=t(language, "api_docs"), url=f"{docs}?lang={lang}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "api_new")
async def api_new(callback: CallbackQuery) -> None:
    from app.models.user import UserStatus
    from app.services.customer_api import KeyLimitError, create_key

    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        if user is None:
            await callback.answer("Hãy gửi /start trước", show_alert=True)
            return
        language = user_language(user.language_code)
        if user.status != UserStatus.ACTIVE:
            await callback.answer(t(language, "api_closed"), show_alert=True)
            return
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        if not await api_allowed(session, user, bot_instance):
            await callback.answer(t(language, "api_closed"), show_alert=True)
            return
        try:
            _key, raw = await create_key(
                session, user=user, bot=bot_instance, name="Tạo trên bot", created_by="bot"
            )
        except KeyLimitError:
            await callback.answer(t(language, "api_limit"), show_alert=True)
            return
        except ValueError as exc:
            await callback.answer(str(exc)[:190], show_alert=True)
            return
        await session.commit()
        text, keyboard = await _api_screen(session, user, bot_instance, language)
    await callback.message.answer(
        t(language, "api_created").format(key=html.escape(raw)),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=t(language, "api_copy"), copy_text=CopyTextButton(text=raw))]
            ]
        ),
    )
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("api_del:"))
async def api_delete(callback: CallbackQuery) -> None:
    from app.models.api_key import CustomerApiKey

    try:
        key_id = uuid.UUID(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer()
        return
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        if user is None:
            await callback.answer("Hãy gửi /start trước", show_alert=True)
            return
        language = user_language(user.language_code)
        key = await session.get(CustomerApiKey, key_id)
        if key is not None and key.user_id == user.id and key.revoked_at is None:
            key.revoked_at = datetime.now(UTC)
            await session.commit()
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        text, keyboard = await _api_screen(session, user, bot_instance, language)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    except TelegramBadRequest:
        pass
    await callback.answer(t(language, "api_revoked"), show_alert=True)


@router.callback_query(F.data.startswith("language:"))
@premium_emoji_fallback
async def set_language(callback: CallbackQuery) -> None:
    chosen = normalize_language(callback.data.split(":", 1)[1])
    language = user_language(chosen)  # bot đặt sẵn ngôn ngữ vẫn hiện ngôn ngữ của bot
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        if user is None:
            await callback.answer("Please send /start first", show_alert=True)
            return
        user.language_code = chosen
        user.language_selected_at = datetime.now(UTC)
        await session.flush()
        text, keyboard = await _home_content(
            session, callback.bot.id, language, viewer=callback.message.chat.id if callback.message.chat.type == "private" else 0
        )
        await session.commit()
    await callback.message.edit_text(text, reply_markup=keyboard)
    await callback.answer(t(language, "language_saved"))


@router.callback_query(F.data.in_({"home", "shop", "refresh:home"}))
@premium_emoji_fallback
async def home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
        text, keyboard = await _home_content(
            session, callback.bot.id, language, viewer=callback.message.chat.id if callback.message.chat.type == "private" else 0
        )
    try:
        if callback.message.photo:
            await callback.message.answer(text, reply_markup=keyboard)
        else:
            await callback.message.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
    await callback.answer(t(language, "refresh_done") if callback.data == "refresh:home" else None)


@router.callback_query(F.data.startswith("category:"))
@premium_emoji_fallback
async def show_products(callback: CallbackQuery) -> None:
    category_id = uuid.UUID(callback.data.split(":", 1)[1])
    try:
        await callback.answer()
    except TelegramBadRequest as exc:
        if "query is too old" not in str(exc).lower():
            raise
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        partner_id = bot_instance.partner_id
        products = await list_products(session, category_id, partner_id, bot_instance.id)
        product_states = sold_out_last(
            [await product_shop_state(session, product) for product in products]
        )
        category = await session.scalar(
            select(Category).where(
                Category.id == category_id,
                Category.partner_id == partner_id
                if partner_id is not None
                else Category.partner_id.is_(None),
                Category.is_active.is_(True),
            )
        )
        image_data = category.image_data if category else None
        category_name = local(category, "name", language) if category else ""
        category_mark = (
            icon_html(category_icon(category.icon_emoji), category.custom_emoji_id)
            if category else "📁"
        )
    text = t(language, "choose_product") if products else t(language, "empty_category")
    if image_data:
        try:
            await callback.message.answer_photo(
                BufferedInputFile(
                    image_data,
                    filename="category.jpg"
                    if image_data.startswith(b"\xff\xd8")
                    else "category.png",
                ),
                caption=f"{category_mark} {html.escape(category_name)}",
            )
            await callback.message.answer(
                text, reply_markup=products_keyboard(product_states, language)
            )
            return
        except TelegramAPIError:
            logger.warning("Không gửi được ảnh danh mục %s", category_id)
    try:
        await callback.message.edit_text(
            text, reply_markup=products_keyboard(product_states, language)
        )
    except TelegramBadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        # e.g. "Quay lại" pressed under a product photo: a photo has no text to edit.
        await callback.message.answer(
            text, reply_markup=products_keyboard(product_states, language)
        )


@router.callback_query(
    F.data.startswith("product:")
    | F.data.startswith("refresh_product:")
    | F.data.startswith("renew:")
)
@premium_emoji_fallback
async def show_product(callback: CallbackQuery) -> None:
    product_id = uuid.UUID(callback.data.split(":", 1)[1])
    try:
        await callback.answer()
    except TelegramBadRequest as exc:
        if "query is too old" not in str(exc).lower():
            raise
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
        content = await _product_content(session, callback.bot.id, product_id, language)
    if content is None:
        await callback.message.answer("Sản phẩm không còn bán. Gửi /start để chọn lại.")
        return
    detail, keyboard, image_data = content
    if image_data and not callback.data.startswith("refresh_product:"):
        try:
            await callback.message.answer_photo(
                BufferedInputFile(
                    image_data,
                    filename="product.jpg" if image_data.startswith(b"\xff\xd8") else "product.png",
                ),
                caption=detail if len(detail) <= 950 else "🖼 Ảnh sản phẩm",
                reply_markup=keyboard if len(detail) <= 950 else None,
            )
            if len(detail) > 950:
                await callback.message.answer(detail, reply_markup=keyboard)
            return
        except TelegramAPIError:
            logger.warning("Không gửi được ảnh sản phẩm %s", product_id)
    if callback.data.startswith("renew:"):
        # Opened from an expiry notice: keep the notice (it has the date), show the product below.
        await callback.message.answer(detail, reply_markup=keyboard)
        return
    try:
        await callback.message.edit_text(detail, reply_markup=keyboard)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@router.callback_query(F.data == "soldout")
async def sold_out(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
    await callback.answer(t(language, "sold_out"), show_alert=True)


@router.callback_query(F.data == "paused")
async def product_paused(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
    await callback.answer(t(language, "paused"), show_alert=True)


def _replied_bot_text(message: Message) -> str:
    replied = message.reply_to_message
    if replied is None or replied.from_user is None or replied.from_user.id != message.bot.id:
        return ""
    return replied.text or replied.caption or ""


async def _is_admin_delivery_reply(message: Message) -> bool:
    replied_text = _replied_bot_text(message)
    if not replied_text or message.from_user is None:
        return False
    async with SessionLocal() as session:
        bot_instance = await _find_bot_instance(session, message.bot.id)
        return await is_admin_delivery_reply(
            session, bot_instance.id, message.from_user.id, replied_text
        )


# Registered after the commands but before every FSM step: an admin who left a purchase or top-up
# half done must still deliver the order they reply to, not be asked for a quantity.
# Anyone else (or a reply to another message) falls through untouched.
@router.message(F.reply_to_message, F.text, _is_admin_delivery_reply)
async def admin_reply_delivery(message: Message) -> None:
    async with SessionLocal() as session:
        bot_instance = await _find_bot_instance(session, message.bot.id)
        answer = await deliver_from_admin_reply(
            session,
            bot_instance_id=bot_instance.id,
            admin_telegram_id=message.from_user.id,
            replied_text=_replied_bot_text(message),
            result=message.text,
        )
    await message.answer(answer)


@router.callback_query(F.data.startswith("buy:"))
async def buy(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None:
        return
    product_id = uuid.UUID(callback.data.split(":", 1)[1])
    async with SessionLocal() as session:
        bot = await _find_bot_instance(session, callback.bot.id)
        product = await get_active_product(session, product_id, bot.partner_id, bot.id)
        if product is None:
            await callback.answer("Sản phẩm không còn bán", show_alert=True)
            return
        stock = await product_shop_state(session, product)
        if not stock.available:
            await callback.answer(
                t(await _callback_language(session, callback), "paused" if stock.paused else "sold_out"),
                show_alert=True,
            )
            return
        found = await ext.service_for(session, product.id)
        if found is not None and found[0].asks_first:
            service, mapping, connection = found
            await state.set_state(PurchaseForm.service_input)
            await state.update_data(purchase_product_id=str(product_id), service_input=None)
            await callback.message.answer(service.prompt(product, mapping, connection))
            await callback.answer()
            return
        # stock None: giao tay chưa nối nguồn (không giới hạn); dịch vụ hỏi trước đã rẽ nhánh ở trên
        limit = min(stock.stock, 99) if stock.stock is not None else 99
        if await one_per_order(session, product):
            limit = 1
    await state.set_state(PurchaseForm.quantity)
    await state.update_data(purchase_product_id=str(product_id), service_input=None)
    quick = [n for n in QUICK_QUANTITIES if n <= limit]
    await callback.message.answer(
        f"🔢 <b>Chọn số lượng muốn mua</b>\n"
        f"📦 {html.escape(product.name)}\n"
        f"💰 {money(product.price_vnd)} / tài khoản\n"
        f"📊 Tối đa lúc này: <b>{limit}</b>\n\n"
        "Bấm số lượng bên dưới, hoặc gửi một số nguyên khác, ví dụ <code>4</code>. "
        "Gửi /start để chọn lại.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=str(n), callback_data=f"qty:{n}") for n in quick]
            ]
        ),
    )
    await callback.answer()


@router.message(PurchaseForm.quantity)
async def receive_purchase_quantity(message: Message, state: FSMContext) -> None:
    if message.from_user is None or message.chat.type != "private":
        return
    raw = (message.text or "").strip()
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 2 or int(raw) < 1:
        await message.answer("❌ Hãy nhập một số nguyên từ 1 trở lên, ví dụ <code>2</code>.")
        return
    await _apply_purchase_quantity(message, message.bot.id, message.from_user.id, int(raw), state)


@router.callback_query(F.data.startswith("qty:"))
async def pick_purchase_quantity(callback: CallbackQuery, state: FSMContext) -> None:
    raw = callback.data.split(":", 1)[1]
    if (
        callback.message is None
        or callback.message.chat.type != "private"
        or not (raw.isascii() and raw.isdecimal() and len(raw) <= 2 and int(raw) >= 1)
        or await state.get_state() != PurchaseForm.quantity.state
    ):
        # An old prompt, or a second tap after a quantity was already chosen.
        await callback.answer(
            "Phiên chọn số lượng đã hết. Gửi /start để chọn lại.", show_alert=True
        )
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)  # stop double taps
    except TelegramAPIError:
        pass
    await _apply_purchase_quantity(
        callback.message, callback.bot.id, callback.from_user.id, int(raw), state
    )


async def _apply_purchase_quantity(
    reply_to: Message, bot_id: int, telegram_user_id: int, quantity: int, state: FSMContext
) -> None:
    """Shared by typed and tapped quantities: check limits, then offer payment methods."""
    data = await state.get_data()
    try:
        product_id = uuid.UUID(data["purchase_product_id"])
    except (KeyError, ValueError):
        await state.clear()
        await reply_to.answer("Phiên chọn hàng đã hết. Gửi /start để chọn lại.")
        return
    async with SessionLocal() as session:
        bot = await _find_bot_instance(session, bot_id)
        product = await get_active_product(session, product_id, bot.partner_id, bot.id)
        if product is None:
            await state.clear()
            await reply_to.answer("Sản phẩm không còn bán. Gửi /start để chọn lại.")
            return
        shop_state = await product_shop_state(session, product)
        one_only = await one_per_order(session, product)
        if (
            quantity > 99
            or (shop_state.stock is not None and quantity > shop_state.stock)
            or (one_only and quantity > 1)
        ):
            available = min(shop_state.stock, 99) if shop_state.stock is not None else 99
            if one_only:
                available = 1
            await reply_to.answer(
                f"❌ Hiện chỉ có thể mua tối đa {available} mỗi đơn. Hãy nhập lại."
            )
            return
        payment_account = await _payment_account_for_bot(session, bot)
        usdt_ready = await ready_usdt_account(session, bot) is not None
        user = await _find_user(session, telegram_user_id)
        wallet_balance = (
            await session.scalar(
                select(Wallet.balance_vnd).where(
                    Wallet.user_id == user.id,
                    Wallet.partner_id == bot.partner_id
                    if bot.partner_id is not None
                    else Wallet.partner_id.is_(None),
                )
            )
            if user
            else 0
        )
    await _offer_payment(
        reply_to, state, quantity, product.price_vnd * quantity,
        f"📦 {html.escape(product.name)} × {quantity}\n", payment_account, wallet_balance,
        product_id=product.id, usdt_ready=usdt_ready,
    )


async def _offer_payment(
    reply_to: Message, state: FSMContext, quantity: int, total_vnd: int, summary: str,
    payment_account, wallet_balance: int | None, *, product_id: uuid.UUID,
    service_input: str | None = None, usdt_ready: bool = False,
) -> None:
    await state.set_state(None)  # chốt số lượng rồi: bấm lại nút số lượng không gửi hai báo giá
    rows = []
    if payment_account is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🏦 Chuyển khoản ngân hàng", callback_data="payment_method:bank"
                )
            ]
        )
    if usdt_ready:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(user_language(None), "usdt_button"), callback_data="payment_method:usdt"
                )
            ]
        )
    if (wallet_balance or 0) >= total_vnd:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👛 Thanh toán bằng số dư ({money(wallet_balance)})",
                    callback_data="payment_method:wallet",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Chọn lại sản phẩm", callback_data="home")])
    sent = await reply_to.answer(
        "🛒 <b>Chọn cách thanh toán</b>\n\n"
        + summary
        + f"💰 Tổng: <b>{money(total_vnd)}</b>\n"
        f"👛 Số dư ví: {money(wallet_balance or 0)}"
        + ("\n\n⚠️ Hiện chưa có cách thanh toán khả dụng." if len(rows) == 1 else ""),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    # Gửi xong mới mở thanh toán: nút ở tin báo giá cũ không được trả tiền theo báo giá mới
    # Ghi lại đủ cả báo giá: khách có thể vừa bấm món khác trong lúc chờ gửi tin này.
    await state.update_data(
        purchase_product_id=str(product_id), service_input=service_input,
        purchase_quantity=quantity, purchase_total=total_vnd,
        purchase_message_id=getattr(sent, "message_id", None),
    )
    await state.set_state(PurchaseForm.payment)


@router.message(PurchaseForm.service_input)
async def receive_service_input(message: Message, state: FSMContext) -> None:
    if message.from_user is None or message.chat.type != "private":
        return
    data = await state.get_data()
    try:
        product_id = uuid.UUID(data["purchase_product_id"])
    except (KeyError, ValueError):
        await state.clear()
        await message.answer("Phiên chọn hàng đã hết. Gửi /start để chọn lại.")
        return
    async with SessionLocal() as session:
        bot = await _find_bot_instance(session, message.bot.id)
        product = await get_active_product(session, product_id, bot.partner_id, bot.id)
        if product is None or not (await product_shop_state(session, product)).available:
            await state.clear()
            await message.answer("Sản phẩm đang tạm ngưng. Gửi /start để chọn lại.")
            return
        found = await ext.service_for(session, product.id)
        if found is None or not found[0].asks_first:
            await state.clear()
            await message.answer("Sản phẩm đang tạm ngưng. Gửi /start để chọn lại.")
            return
        try:
            offer = await found[0].quote(session, product, message.text or "")
        except ext.InputError as exc:
            await message.answer(f"❌ {exc}\nGửi lại, hoặc /start để huỷ.")
            return
        payment_account = await _payment_account_for_bot(session, bot)
        usdt_ready = await ready_usdt_account(session, bot) is not None
        user = await _find_user(session, message.from_user.id)
        wallet_balance = (
            await session.scalar(
                select(Wallet.balance_vnd).where(
                    Wallet.user_id == user.id,
                    Wallet.partner_id == bot.partner_id
                    if bot.partner_id is not None
                    else Wallet.partner_id.is_(None),
                )
            )
            if user
            else 0
        )
    await _offer_payment(
        message, state, offer.quantity, offer.total_vnd,
        f"📦 {html.escape(product.name)}\n{offer.summary}",
        payment_account, wallet_balance, product_id=product.id, service_input=offer.text,
        usdt_ready=usdt_ready,
    )


async def _tell_supplier_problem(
    callback: CallbackQuery, shortage: Shortage, *, order_id: uuid.UUID | None = None,
    product_id: uuid.UUID | None = None, quantity: int = 1, info: str | None = None,
) -> None:
    """Khách bấm trả bằng số dư bot mà ví nguồn thiếu: chưa trừ gì, mời nhắn shop (không nhắc tới
    nguồn). Admin: nguồn nào cần nạp, khách nào muốn mua gì. Món theo order_id hoặc product_id."""
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        name = shortage.product_name
        if order_id is not None:
            row = (await session.execute(
                select(OrderItem.product_name_snapshot, OrderItem.quantity,
                       ServiceWorkOrder.customer_info)
                .outerjoin(ServiceWorkOrder, ServiceWorkOrder.order_id == OrderItem.order_id)
                .where(OrderItem.order_id == order_id).limit(1)
            )).first()
            if row is not None:
                name, quantity, info = row
        elif product_id is not None and (product := await session.get(Product, product_id)):
            name = product.name
        customer = (
            buyer_lines(user, name, quantity, info)
            + "\nKhách trả bằng số dư bot: chưa bị trừ tiền, bot đã mời khách nhắn shop."
        )
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        configuration = await get_bot_configuration(session, bot_instance.id)
        language = user_language(user.language_code if user else None)
        support = configuration.support_username if configuration else None
        await report_shortage(session, shortage, customer)
    await callback.message.answer(
        problem_text(language, support), reply_markup=support_markup(language, support)
    )
    await callback.answer()


_checking_out: set[tuple[int, int]] = set()  # (bot, khách) đang chốt đơn


@router.callback_query(PurchaseForm.payment, F.data.startswith("payment_method:"))
async def checkout(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None:
        return
    who = callback.bot.id, callback.from_user.id
    if who in _checking_out:  # bấm hai lần liền: không tạo và trừ tiền hai đơn
        await callback.answer("Đang xử lý, vui lòng chờ")
        return
    _checking_out.add(who)
    try:
        await _checkout(callback, state)
    finally:
        _checking_out.discard(who)


async def _checkout(callback: CallbackQuery, state: FSMContext) -> None:
    method = callback.data.split(":", 1)[1]
    if method not in {"bank", "wallet", "usdt"}:
        await callback.answer("Cách thanh toán không hợp lệ", show_alert=True)
        return
    data = await state.get_data()
    try:
        product_id = uuid.UUID(data["purchase_product_id"])
        quantity = int(data["purchase_quantity"])
    except (KeyError, ValueError):
        await state.clear()
        await callback.answer("Phiên mua hàng đã hết. Gửi /start để chọn lại.", show_alert=True)
        return
    quoted_in = data.get("purchase_message_id")
    if quoted_in is not None and callback.message.message_id != quoted_in:
        await callback.answer(
            "Đây là báo giá cũ. Hãy bấm ở tin chọn cách thanh toán mới nhất.", show_alert=True
        )
        return
    reused_order_codes: list[str] = []
    async with SessionLocal() as session:
        try:
            async with session.begin():
                user = await _find_user(session, callback.from_user.id)
                if user is None:
                    raise OrderError("Hãy gửi /start trước khi tạo đơn")
                bot_instance = await _find_bot_instance(session, callback.bot.id)
                if await is_hidden_on_bot(session, product_id, bot_instance.id):
                    raise OrderError("Sản phẩm không còn bán")
                if (
                    method == "bank"
                    and await _payment_account_for_bot(session, bot_instance) is None
                ):
                    raise OrderError("Chuyển khoản ngân hàng hiện chưa khả dụng")
                usdt_account = await ready_usdt_account(session, bot_instance)
                if method == "usdt" and usdt_account is None:
                    raise OrderError("Thanh toán USDT hiện chưa khả dụng")
                order = await create_pending_order(
                    session,
                    user_id=user.id,
                    product_id=product_id,
                    quantity=quantity,
                    bot_instance_id=bot_instance.id,
                    reused_order_codes=reused_order_codes,
                    service_input=data.get("service_input"),
                    allow_short=method != "wallet",
                )
                shown_total = data.get("purchase_total")
                if (
                    shown_total is not None
                    # đơn cũ mở lại giữ giá lúc đặt, nhưng không bao giờ cao hơn giá vừa thấy
                    and (order.total_vnd > shown_total
                         or order.total_vnd != shown_total and not reused_order_codes)
                ):
                    raise OrderError(
                        f"Giá vừa thay đổi, tổng mới là {money(order.total_vnd)}. "
                        "Bạn chưa bị trừ tiền, hãy chọn lại sản phẩm để mua theo giá mới."
                    )
                payment_account = await _payment_account_for_bot(session, bot_instance)
                if payment_account is None or payment_account.id != order.payment_account_id:
                    payment_account = None
                payment_configuration = await get_payment_configuration(session)
                language = user_language(user.language_code)
                wallet_condition = (
                    Wallet.partner_id == order.partner_id
                    if order.partner_id is not None
                    else Wallet.partner_id.is_(None)
                )
                wallet_balance = await session.scalar(
                    select(Wallet.balance_vnd).where(Wallet.user_id == user.id, wallet_condition)
                )
                if method == "wallet":
                    if (wallet_balance or 0) < order.total_vnd:
                        raise OrderError("Số dư ví không đủ. Hãy chọn chuyển khoản ngân hàng.")
                    await pay_order_with_wallet(
                        session,
                        order_id=order.id,
                        user_id=user.id,
                        bot_instance_id=bot_instance.id,
                    )
        except SupplierFundsError as exc:
            await _tell_supplier_problem(
                callback, exc.shortage, product_id=product_id, quantity=quantity,
                info=data.get("service_input"),
            )
            return
        except (OrderError, WalletPurchaseError) as exc:
            await callback.answer(str(exc), show_alert=True)
            await save_price(session, product_id, quantity)
            return
    await state.clear()
    if method == "usdt":
        error = await _usdt_payment(
            callback.message, callback.bot.id, callback.from_user.id, "o", str(order.id), None
        )
        await callback.answer(error, show_alert=bool(error))
        return
    if method == "wallet":
        await callback.message.edit_text(
            f"✅ Đã thanh toán bằng số dư ví.\n🧾 Mã đơn: <code>{order.order_code}</code>\n"
            "📦 Bot sẽ gửi tài khoản sau khi giao hàng.",
            reply_markup=main_menu(language),
        )
        await callback.answer()
        return
    existing_notice = "".join(
        t(language, "existing_order_reused").format(order_code=order_code) + "\n\n"
        for order_code in reused_order_codes
    )
    if payment_account and order.payment_attempts:
        attempt = order.payment_attempts[0]
        expiry_minutes = (
            payment_configuration.payment_expiry_minutes if payment_configuration else 10
        )
        expiry_notice = t(language, "pay_exact").format(minutes=expiry_minutes)
        bank_name = payment_account.bank_name
        account_number = payment_account.account_number
        account_name = payment_account.account_name
        instructions = payment_configuration.transfer_instructions if payment_configuration else ""
        payment_text = (
            f"{existing_notice}⏳ {t(language, 'order_created')} <b>{order.order_code}</b>\n\n"
            f"🏦 {t(language, 'bank')}: <b>{html.escape(bank_name)}</b>\n"
            f"🔢 {t(language, 'account_number')}: <code>"
            f"{html.escape(account_number)}</code>\n"
            f"👤 {t(language, 'account_name')}: <b>"
            f"{html.escape(account_name)}</b>\n"
            f"💵 {t(language, 'amount')}: <b>{money(order.total_vnd)}</b>\n"
            f"🧾 {t(language, 'transfer_content')}: <code>{attempt.payment_code}</code>\n\n"
            f"⏰ {expiry_notice}" + ("\n" + html.escape(instructions) if instructions else "")
        )
    else:
        payment_text = (
            f"{existing_notice}{t(language, 'order_created')} <b>{order.order_code}</b> · "
            f"<b>{money(order.total_vnd)}</b>.\n\n{t(language, 'payment_unavailable')}"
        )
    can_pay_with_wallet = (wallet_balance or 0) >= order.total_vnd
    if can_pay_with_wallet:
        payment_text += "\n\n" + t(language, "wallet_payment_available")
    copy_details = {}
    if payment_account and order.payment_attempts:
        copy_details = {
            "bank_name": payment_account.bank_name,
            "account_number": payment_account.account_number,
            "account_name": payment_account.account_name,
            "amount_vnd": order.total_vnd,
            "payment_code": order.payment_attempts[0].payment_code,
        }
    keyboard = order_payment_keyboard(
        order.id, can_pay_with_wallet=can_pay_with_wallet, language=language,
        usdt=usdt_account is not None, **copy_details
    )
    if payment_account and order.payment_attempts:
        qr_url = payment_qr_url(
            bank_name=payment_account.bank_name,
            account_number=payment_account.account_number,
            account_name=payment_account.account_name,
            amount_vnd=order.total_vnd,
            payment_code=order.payment_attempts[0].payment_code,
        )
        if qr_url:
            try:
                await callback.message.answer_photo(
                    photo=qr_url,
                    caption=payment_text,
                    reply_markup=keyboard,
                )
                await callback.answer()
                return
            except TelegramAPIError as exc:
                logger.warning("Không gửi được ảnh QR cho đơn %s: %s", order.order_code, exc)
    await callback.message.edit_text(payment_text, reply_markup=keyboard)
    await callback.answer()


@router.callback_query(F.data.startswith("pay_wallet:"))
async def pay_with_wallet(callback: CallbackQuery) -> None:
    if callback.from_user is None:
        return
    order_id = uuid.UUID(callback.data.split(":", 1)[1])
    try:
        async with SessionLocal() as session:
            async with session.begin():
                user = await _find_user(session, callback.from_user.id)
                if user is None:
                    raise WalletPurchaseError("Hãy gửi /start trước khi thanh toán")
                bot_instance = await _find_bot_instance(session, callback.bot.id)
                order = await pay_order_with_wallet(
                    session,
                    order_id=order_id,
                    user_id=user.id,
                    bot_instance_id=bot_instance.id,
                )
                language = user_language(user.language_code)
    except SupplierFundsError as exc:
        await _tell_supplier_problem(callback, exc.shortage, order_id=order_id)
        return
    except WalletPurchaseError as exc:
        await callback.answer(str(exc), show_alert=True)
        async with SessionLocal() as session:
            item = await session.scalar(
                select(OrderItem).where(OrderItem.order_id == order_id).limit(1)
            )
            if item is not None and item.product_id is not None:
                await save_price(session, item.product_id, item.quantity)
        return
    await _replace_payment_prompt(
        callback,
        t(language, "wallet_paid").format(
            amount=money(order.total_vnd), order_code=order.order_code
        ),
        main_menu(language),
    )
    await callback.answer()


@router.callback_query(F.data.in_({"wallet_history", "my_orders"}))
async def wallet_history(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        if user is None:
            await callback.answer("Hãy gửi /start trước", show_alert=True)
            return
        language = user_language(user.language_code)
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        text = await _wallet_content(session, user, bot_instance, language)
        subscriber = await session.scalar(
            select(BotSubscriber).where(
                BotSubscriber.bot_instance_id == bot_instance.id,
                BotSubscriber.user_id == user.id,
            )
        )
        notifications_enabled = bool(
            user.notification_enabled and subscriber and subscriber.notification_enabled
        )
    # tin QR nạp ví là ảnh, không edit_text được
    await _replace_payment_prompt(
        callback, text, wallet_keyboard(language, notifications_enabled)
    )
    await callback.answer()


@router.callback_query(F.data == "wallet_history_more")
async def wallet_history_more(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        language = user_language(user.language_code if user else "vi")
        if user is not None:
            bot_instance = await _find_bot_instance(session, callback.bot.id)
            orders = await _recent_orders(session, user, bot_instance)
        else:
            orders = []
    text = _order_history_content(orders, language)
    await callback.message.edit_text(text, reply_markup=orders_keyboard(orders, language))
    await callback.answer()


@router.callback_query(F.data.startswith("warranty_request:"))
async def request_warranty(callback: CallbackQuery) -> None:
    if callback.from_user is None:
        return
    try:
        order_id = uuid.UUID(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Đơn không hợp lệ", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        bot = await _find_bot_instance(session, callback.bot.id)
        order = await session.scalar(
            select(Order).where(
                Order.id == order_id,
                Order.user_id == user.id if user else False,
                Order.bot_instance_id == bot.id,
            )
        )
        config = await get_bot_configuration(session, bot.id)
    if order is None:
        await callback.answer("Không tìm thấy đơn", show_alert=True)
        return
    support = (config.support_username or "").lstrip("@") if config else ""
    contact = f" @{html.escape(support)}" if support else " chủ cửa hàng"
    await callback.message.answer(
        f"🛡 Bảo hành đơn <code>{html.escape(order.order_code)}</code>: "
        f"vui lòng liên hệ{contact} và gửi mã đơn này."
    )
    await callback.answer()


@router.callback_query(F.data.startswith("view_order_item:"))
async def view_order_item(callback: CallbackQuery) -> None:
    if callback.from_user is None:
        return
    if callback.message.chat.type != "private":
        await callback.answer("Hãy mở bot trong chat riêng để xem hàng", show_alert=True)
        return
    try:
        order_id = uuid.UUID(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Mã đơn không hợp lệ", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await _find_user(session, callback.from_user.id)
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        order = (
            await session.scalar(
                select(Order)
                .options(selectinload(Order.items))
                .where(
                    Order.id == order_id,
                    Order.user_id == user.id,
                    Order.bot_instance_id == bot_instance.id,
                    Order.status == OrderStatus.FULFILLED,
                )
            )
            if user is not None
            else None
        )
        delivery = (
            await session.scalar(
                select(Delivery)
                .options(selectinload(Delivery.inventory_item))
                .where(Delivery.order_id == order.id, Delivery.status == DeliveryStatus.SENT)
            )
            if order is not None
            else None
        )
        service_work = (
            await session.scalar(
                select(ServiceWorkOrder).where(
                    ServiceWorkOrder.order_id == order.id,
                    ServiceWorkOrder.status == ServiceWorkStatus.SENT,
                )
            )
            if order is not None and delivery is None
            else None
        )
        if order is None or (delivery is None and service_work is None):
            await callback.answer("Đơn này chưa có hàng để xem lại", show_alert=True)
            return
        item = order.items[0]
        coverages = list(
            await session.scalars(
                select(WarrantyCoverage).where(WarrantyCoverage.order_id == order.id)
            )
        )
        coverages_by_stock = {item.original_inventory_item_id: item for item in coverages}
        if delivery is not None:
            sold_items = await original_sold_items(session, order.id)
            payload_lines = []
            for index, stock in enumerate(sold_items, 1):
                coverage = coverages_by_stock.get(stock.id)
                if coverage and coverage.refunded_at is not None:
                    payload_lines.append(f"Tài khoản {index}: đã hoàn tiền")
                else:
                    current = (
                        await session.get(InventoryItem, coverage.current_inventory_item_id)
                        if coverage
                        else stock
                    )
                    credential = decrypt_secret(current.encrypted_payload)
                    payload_lines.append(
                        f"Tài khoản {index}:\n{credential}"
                        if len(sold_items) > 1 else credential
                    )
            payload = "\n\n".join(payload_lines)
        else:
            payload = (
                decrypt_secret(service_work.result_encrypted)
                if service_work and service_work.result_encrypted
                else ""
            )
        if not payload:
            await callback.answer("Đơn này chưa có hàng để xem lại", show_alert=True)
            return
        message = build_delivery_message(
            product_name=item.product_name_snapshot,
            delivery_payload=payload,
            warranty_days=item.warranty_days_snapshot,
            warranty_hours=item.warranty_hours_snapshot,
            post_purchase_note=item.post_purchase_note_snapshot,
            order_code=order.order_code,
            total_vnd=order.total_vnd,
        )
        if coverages:
            dates = []
            for coverage in coverages:
                expires = coverage.warranty_expires_at
                expires = expires.replace(tzinfo=UTC) if expires.tzinfo is None else expires
                dates.append(expires.astimezone(VIETNAM_TIMEZONE).strftime("%d/%m/%Y %H:%M"))
            if len(set(dates)) == 1:
                message += "\n\n🛡 Hạn bảo hành hiện tại: <b>" + dates[0] + "</b>"
        document = BufferedInputFile(
            build_delivery_document(
                order_code=order.order_code,
                product_name=item.product_name_snapshot,
                delivery_payload=payload,
                post_purchase_note=item.post_purchase_note_snapshot,
            ),
            filename=f"{order.order_code}.txt",
        )
        caption = build_delivery_caption(
            order_code=order.order_code,
            product_name=item.product_name_snapshot,
            total_vnd=order.total_vnd,
        )
    async with SessionLocal() as session:
        product = await session.get(Product, item.product_id)
        extra, keyboard = (
            await ext.delivery_extra(session, item.product_id, order, payload)
            if delivery is not None else ("", None)
        )
    await callback.message.answer_document(document, caption=caption)
    if len(message + extra) <= 4096:
        message += extra
    if len(message) <= 4096:
        await callback.message.answer(
            message, reply_markup=keyboard or delivery_copy_keyboard(payload)
        )
    if product is not None and product.post_purchase_image_data:
        await callback.message.answer_photo(
            BufferedInputFile(
                product.post_purchase_image_data,
                filename="huong-dan.png"
                if product.post_purchase_image_mime == "image/png"
                else "huong-dan.jpg",
            ),
            caption="📖 <b>Hướng dẫn sử dụng</b>",
        )
    await callback.answer("Đã gửi lại thông tin đơn hàng")


async def _topup_methods(session, bot_id: int) -> list[str]:
    """Các cách nạp đang dùng được: 'vnd' (có tài khoản ngân hàng) rồi các mạng USDT đã bật."""
    bot_instance = await _find_bot_instance(session, bot_id)
    methods = ["vnd"] if await _payment_account_for_bot(session, bot_instance) else []
    return methods + ready_methods(await ready_usdt_account(session, bot_instance))


async def _show_topup_amounts(
    callback: CallbackQuery, language: str, method: str, *, can_change_method: bool
) -> None:
    text = t(language, "choose_topup_amount_with").format(
        method=t(language, f"topup_method_{method}")
    )
    keyboard = topup_keyboard(language, method, can_change_method=can_change_method)
    if callback.message.photo:  # quay lại từ tin QR (ảnh) thì gửi tin mới
        await callback.message.answer(text, reply_markup=keyboard)
    else:
        await callback.message.edit_text(text, reply_markup=keyboard)


@router.callback_query(F.data == "wallet_topup")
async def wallet_topup(callback: CallbackQuery) -> None:
    """Nạp tiền bước 1: chọn cách nạp; chỉ có một cách thì vào thẳng bước chọn số tiền."""
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
        methods = await _topup_methods(session, callback.bot.id)
    if not methods:
        await callback.answer(t(language, "payment_unavailable"), show_alert=True)
        return
    if len(methods) == 1:
        await _show_topup_amounts(callback, language, methods[0], can_change_method=False)
    elif callback.message.photo:
        await callback.message.answer(
            t(language, "choose_topup_method"),
            reply_markup=topup_method_keyboard(methods, language),
        )
    else:
        await callback.message.edit_text(
            t(language, "choose_topup_method"),
            reply_markup=topup_method_keyboard(methods, language),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("topup_method:"))
async def choose_topup_method(callback: CallbackQuery) -> None:
    method = callback.data.split(":", 1)[1]
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
        methods = await _topup_methods(session, callback.bot.id)
    if method not in methods:
        await callback.answer(t(language, "payment_unavailable"), show_alert=True)
        return
    await _show_topup_amounts(callback, language, method, can_change_method=len(methods) > 1)
    await callback.answer()


class TopupForm(StatesGroup):
    amount = State()


@router.callback_query(F.data.startswith("topup_other"))
async def ask_topup_amount(callback: CallbackQuery, state: FSMContext) -> None:
    async with SessionLocal() as session:
        language = await _callback_language(session, callback)
    _, _, method = callback.data.partition(":")
    await state.set_state(TopupForm.amount)
    await state.update_data(topup_method=method or None)
    await callback.message.edit_text(t(language, "enter_topup_amount"))
    await callback.answer()


@router.message(TopupForm.amount, F.text, ~F.text.startswith("/"))
async def receive_topup_amount(message: Message, state: FSMContext) -> None:
    if message.from_user is None or message.chat.type != "private":
        return
    method = (await state.get_data()).get("topup_method")
    await state.clear()  # one try: never leave the customer stuck in this state
    amount_vnd = parse_topup_amount(message.text)
    if amount_vnd is None:
        async with SessionLocal() as session:
            user = await _find_user(session, message.from_user.id)
        language = user_language(user.language_code if user else "vi")
        await message.answer(
            t(language, "invalid_topup_amount"),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=t(language, "top_up"), callback_data="wallet_topup")]
                ]
            ),
        )
        return
    error = await _show_topup_payment(
        message, message.bot.id, message.from_user.id, amount_vnd, method=method
    )
    if error:
        await message.answer(error)


@router.callback_query(F.data.startswith("topup:"))
async def create_wallet_topup(callback: CallbackQuery, state: FSMContext) -> None:
    """topup:<số VND>[:<cách nạp>] — nút cũ không có cách nạp vẫn chạy như trước (ưu tiên VND)."""
    allowed_amounts = {50_000, 100_000, 200_000, 500_000, 1_000_000}
    parts = callback.data.split(":")
    try:
        amount_vnd = int(parts[1])
    except (IndexError, ValueError):
        amount_vnd = 0
    if amount_vnd not in allowed_amounts or len(parts) > 3:
        await callback.answer("Số tiền không hợp lệ", show_alert=True)
        return
    await state.clear()
    error = await _show_topup_payment(
        callback.message, callback.bot.id, callback.from_user.id, amount_vnd, edit=True,
        method=parts[2] if len(parts) == 3 else None,
    )
    await callback.answer(error, show_alert=bool(error))


async def _show_topup_payment(
    target: Message, bot_id: int, telegram_user_id: int, amount_vnd: int, *, edit: bool = False,
    method: str | None = None,
) -> str | None:
    """Tạo lệnh nạp theo cách đã chọn: VND thì gửi tài khoản + QR ngân hàng, USDT thì gửi số
    USDT + địa chỉ ví của mạng đó. Trả về câu báo lỗi nếu không làm được."""
    async with SessionLocal() as session:
        async with session.begin():
            user = await _find_user(session, telegram_user_id)
            if user is None:
                return "Hãy gửi /start trước"
            language = user_language(user.language_code)
            bot_instance = await _find_bot_instance(session, bot_id)
            payment_account = await _payment_account_for_bot(session, bot_instance)
            usdt_methods = ready_methods(await ready_usdt_account(session, bot_instance))
            if method is None:  # nút cũ: VND nếu có, không thì USDT
                method = "vnd" if payment_account is not None else None
            if method is None and not usdt_methods:
                return t(language, "payment_unavailable")
            if method == "vnd" and payment_account is None:
                return t(language, "payment_unavailable")
            if method not in (None, "vnd") and method not in usdt_methods:
                return t(language, "payment_unavailable")
            if method == "vnd":
                attempt = await create_topup_attempt(
                    session,
                    user_id=user.id,
                    amount_vnd=amount_vnd,
                    partner_id=bot_instance.partner_id,
                )
                attempt.payment_account_id = payment_account.id
            payment_configuration = await get_payment_configuration(session)
            expiry_minutes = (
                payment_configuration.payment_expiry_minutes if payment_configuration else 10
            )
    if method != "vnd":  # USDT: method None nghĩa là để khách chọn mạng
        return await _usdt_payment(
            target, bot_id, telegram_user_id, "t", str(amount_vnd), method, edit=edit
        )
    text = (
        f"💳 <b>{t(language, 'top_up')}</b>\n\n"
        f"🏦 {t(language, 'bank')}: <b>{html.escape(payment_account.bank_name)}</b>\n"
        f"🔢 {t(language, 'account_number')}: "
        f"<code>{html.escape(payment_account.account_number)}</code>\n"
        f"👤 {t(language, 'account_name')}: <b>{html.escape(payment_account.account_name)}</b>\n"
        f"💵 {t(language, 'amount')}: <b>{money(amount_vnd)}</b>\n"
        f"🧾 {t(language, 'transfer_content')}: <code>{attempt.payment_code}</code>\n\n"
        f"⏰ {t(language, 'pay_exact').format(minutes=expiry_minutes)}"
    )
    keyboard = topup_payment_keyboard(
        bank_name=payment_account.bank_name,
        account_number=payment_account.account_number,
        account_name=payment_account.account_name,
        amount_vnd=amount_vnd,
        payment_code=attempt.payment_code,
        language=language,
    )
    qr_url = payment_qr_url(
        bank_name=payment_account.bank_name,
        account_number=payment_account.account_number,
        account_name=payment_account.account_name,
        amount_vnd=amount_vnd,
        payment_code=attempt.payment_code,
    )
    if qr_url:
        try:
            await target.answer_photo(photo=qr_url, caption=text, reply_markup=keyboard)
            return None
        except TelegramAPIError as exc:
            logger.warning("Không gửi được ảnh QR nạp ví %s: %s", attempt.payment_code, exc)
    await (target.edit_text if edit else target.answer)(text, reply_markup=keyboard)
    return None


@router.callback_query(F.data.startswith("usdt:"))
async def usdt_payment(callback: CallbackQuery) -> None:
    """usdt:o:<order_id>[:method] (đơn) hoặc usdt:t:<số VND>[:method] (nạp ví)."""
    if callback.from_user is None:
        return
    parts = callback.data.split(":")
    if len(parts) not in (3, 4) or parts[1] not in ("o", "t"):
        await callback.answer()
        return
    error = await _usdt_payment(
        callback.message, callback.bot.id, callback.from_user.id, parts[1], parts[2],
        parts[3] if len(parts) == 4 else None, edit=True,
    )
    await callback.answer(error, show_alert=bool(error))


async def _usdt_payment(
    target: Message, bot_id: int, telegram_user_id: int, kind: str, ref: str,
    method: str | None, *, edit: bool = False,
) -> str | None:
    """Chọn mạng USDT (nếu có nhiều) rồi gửi số USDT chính xác + QR; trả lỗi nếu không làm được."""
    try:
        async with SessionLocal() as session:
            async with session.begin():
                user = await _find_user(session, telegram_user_id)
                if user is None:
                    return "Hãy gửi /start trước"
                language = user_language(user.language_code)
                bot_instance = await _find_bot_instance(session, bot_id)
                account = await ready_usdt_account(session, bot_instance)
                methods = ready_methods(account)
                if not methods or (method is not None and method not in methods):
                    return t(language, "payment_unavailable")
                back = (
                    [InlineKeyboardButton(text=t(language, "cancel_order"),
                                          callback_data=f"cancel_order:{ref}", style="danger")]
                    if kind == "o"
                    else [InlineKeyboardButton(text=t(language, "back_wallet"),
                                               callback_data="wallet_history")]
                )
                if method is None and len(methods) > 1:
                    rows = [
                        [InlineKeyboardButton(text=USDT_LABELS[m],
                                              callback_data=f"usdt:{kind}:{ref}:{m}")]
                        for m in methods
                    ]
                    chooser = InlineKeyboardMarkup(inline_keyboard=[*rows, back])
                    text = t(language, "usdt_choose_method")
                else:
                    chooser = None
                    method = method or methods[0]
                    if kind == "o":
                        order = await session.scalar(
                            select(Order)
                            .options(
                                selectinload(Order.payment_attempts), selectinload(Order.items)
                            )
                            .where(Order.id == uuid.UUID(ref), Order.user_id == user.id)
                            .with_for_update()
                        )
                        if order is None or order.status != OrderStatus.PENDING_PAYMENT:
                            return t(language, "order_cannot_cancel")
                        product = (
                            await session.get(Product, order.items[0].product_id)
                            if order.items else None
                        )
                        if product is not None:  # đọc lại số dư nguồn; thiếu thì vẫn đưa mã
                            try:
                                await ensure_supplier_funds(
                                    session, product, order.items[0].quantity
                                )
                            except SupplierFundsError as exc:
                                await alert_order_waiting(session, exc.shortage)
                        if notice := await price_change_notice(session, order):
                            return notice
                        if not await hold_pending_order(session, order):
                            return t(language, "order_cannot_cancel")
                        await session.refresh(order, ["payment_attempts"])
                        attempt = await order_attempt(
                            session, order=order, account=account, method=method
                        )
                        head = t(language, "usdt_for_order").format(order_code=order.order_code)
                    else:
                        attempt = await topup_attempt(
                            session, account=account, method=method, user_id=user.id,
                            amount_vnd=int(ref),
                        )
                        head = t(language, "usdt_for_topup").format(
                            amount_vnd=money(attempt.expected_vnd)
                        )
                    amount = format_usdt(attempt.expected_usdt_e4)
                    target_value = (
                        account.account_number
                        if method == "pay"
                        else account.usdt_config[f"{method}_address"]
                    )
                    network = method.upper()
                    expires = attempt.expires_at
                    expires = expires if expires.tzinfo else expires.replace(tzinfo=UTC)
                    minutes = max(1, math.ceil((expires - datetime.now(UTC)).total_seconds() / 60))
                    lines = [
                        t(language, "usdt_title").format(method=USDT_LABELS[method]),
                        "",
                        head,
                        t(language, "usdt_amount").format(amount=amount)
                        + " "
                        + t(language, "usdt_rate").format(
                            amount_vnd=money(attempt.expected_vnd),
                            rate=money(attempt.usdt_rate_vnd),
                        ),
                        t(language, "usdt_binance_id").format(value=html.escape(target_value))
                        if method == "pay"
                        else t(language, "usdt_address").format(
                            network=network, value=html.escape(target_value)
                        ),
                    ]
                    if method == "pay":
                        lines.append(t(language, "usdt_note").format(value=attempt.payment_code))
                    lines += [
                        "",
                        t(language, "usdt_exact"),
                        *([] if method == "pay"
                          else [t(language, "usdt_exact_chain").format(network=network)]),
                        t(language, "usdt_expiry").format(minutes=minutes),
                    ]
                    text = "\n".join(lines)
                    qr = qr_png(qr_text(account, attempt))
                    keyboard = InlineKeyboardMarkup(inline_keyboard=[
                        [
                            InlineKeyboardButton(text=t(language, "usdt_copy_amount"),
                                                 copy_text=CopyTextButton(text=amount)),
                            InlineKeyboardButton(
                                text=t(language, "usdt_copy_id" if method == "pay"
                                       else "usdt_copy_address"),
                                copy_text=CopyTextButton(text=target_value),
                            ),
                        ],
                        back,
                        [InlineKeyboardButton(text=t(language, "back_home"), callback_data="home")],
                    ])
    except (UsdtError, ValueError) as exc:
        return str(exc)
    if chooser is not None:
        if edit and target.text:
            await target.edit_text(text, reply_markup=chooser)
        else:
            await target.answer(text, reply_markup=chooser)
        return None
    try:
        await target.answer_photo(
            photo=BufferedInputFile(qr, filename="usdt.png"), caption=text, reply_markup=keyboard
        )
    except TelegramAPIError as exc:
        logger.warning("Không gửi được ảnh QR USDT: %s", exc)
        await target.answer(text, reply_markup=keyboard)
    return None


@router.callback_query(F.data.startswith("cancel_order:"))
async def cancel_order(callback: CallbackQuery) -> None:
    if callback.from_user is None:
        return
    order_id = uuid.UUID(callback.data.split(":", 1)[1])
    async with SessionLocal() as session:
        async with session.begin():
            user = await _find_user(session, callback.from_user.id)
            language = user_language(user.language_code if user else "vi")
            order = (
                await session.scalar(
                    select(Order)
                    .options(selectinload(Order.payment_attempts))
                    .where(Order.id == order_id, Order.user_id == user.id)
                    .with_for_update()
                )
                if user is not None
                else None
            )
            if order is None or order.status != OrderStatus.PENDING_PAYMENT:
                await callback.answer(t(language, "order_cannot_cancel"), show_alert=True)
                return
            if not await cancel_pending_order(
                session,
                order,
                reason="Khách chủ động hủy đơn trước khi thanh toán.",
            ):
                await callback.answer(t(language, "order_cannot_cancel"), show_alert=True)
                return
            order_code = order.order_code
    await _replace_payment_prompt(
        callback,
        t(language, "order_cancelled").format(order_code=order_code),
        main_menu(language),
    )
    await callback.answer()


def _order_from_callback(callback: CallbackQuery, prefix: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(callback.data.removeprefix(prefix))
    except ValueError:
        return None


async def _tell_buyer(order: Order, text: str, bot) -> None:
    async with SessionLocal() as session:
        user = await session.get(User, order.user_id)
    try:
        await send_for_bot_user(
            bot_instance_id=order.bot_instance_id,
            user_id=order.user_id,
            fallback_chat_id=user.telegram_chat_id if user else None,
            text=text,
            fallback_bot=bot,
        )
    except Exception:
        logger.warning("Không gửi được tin cho người mua của đơn %s", order.order_code)


@router.callback_query(F.data.startswith(CANCEL_OK))
async def admin_cancel_confirmed(callback: CallbackQuery) -> None:
    """Bước 2 nút Huỷ: huỷ đơn lỗi, hoàn số dư bot, nhắn khách. Bấm lại lần nữa không làm gì."""
    order_id = _order_from_callback(callback, CANCEL_OK)
    if order_id is None or callback.from_user is None:
        await callback.answer()
        return
    async with SessionLocal() as session:
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        order, amount, answer = await cancel_failed_order(
            session,
            bot_instance_id=bot_instance.id,
            admin_telegram_id=callback.from_user.id,
            order_id=order_id,
        )
    await callback.answer(re.sub(r"<[^>]+>", "", answer)[:190], show_alert=order is None)
    if callback.message is not None:
        text = (callback.message.html_text or "").replace(REPLY_HINT, "").rstrip()
        try:
            await callback.message.edit_text(f"{text}\n\n{answer}", reply_markup=None)
        except TelegramAPIError:
            logger.warning("Không sửa được tin báo sau khi huỷ đơn %s", order_id)
    if order is not None:
        money = f"{amount:,}đ".replace(",", ".")
        await _tell_buyer(
            order,
            f"↩️ Đơn <code>{html.escape(order.order_code)}</code> đã được huỷ"
            + (f", đã hoàn <b>{money}</b> vào số dư bot." if amount else "."),
            callback.bot,
        )


@router.callback_query(F.data.startswith(CANCEL_NO))
async def admin_cancel_dropped(callback: CallbackQuery) -> None:
    order_id = _order_from_callback(callback, CANCEL_NO)
    if order_id is not None and callback.message is not None:
        try:
            await callback.message.edit_reply_markup(reply_markup=cancel_keyboard(order_id))
        except TelegramAPIError:
            pass
    await callback.answer("Đã giữ nguyên đơn.")


@router.callback_query(F.data.startswith(CANCEL))
async def admin_cancel_ask(callback: CallbackQuery) -> None:
    """Bước 1 nút Huỷ: chỉ hỏi lại, chưa đổi gì."""
    order_id = _order_from_callback(callback, CANCEL)
    if order_id is None or callback.from_user is None:
        await callback.answer()
        return
    async with SessionLocal() as session:
        bot_instance = await _find_bot_instance(session, callback.bot.id)
        order = await cancellable_order(session, bot_instance.id, order_id)
        if order is None:
            answer = "Đơn này đã được giao, huỷ hoặc hoàn tiền rồi."
        elif not await may_act_on_order(session, bot_instance.id, callback.from_user.id, order.id):
            answer = "Bạn không có quyền huỷ đơn này."
        else:
            amount = await refund_left(session, order)
            answer = None
    if answer is not None:
        await callback.answer(answer, show_alert=True)
        if callback.message is not None and order is None:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError:
                pass
        return
    if callback.message is not None:
        await callback.message.edit_reply_markup(reply_markup=confirm_cancel_keyboard(order_id, amount))
    await callback.answer(
        "Bot sẽ hoàn toàn bộ tiền vào số dư khách. Nếu nguồn đã cộng một phần, hãy giao tay thay vì huỷ.",
        show_alert=True,
    )


# Registered last: menu buttons, commands and any active FSM step (e.g. typing a quantity) win.
@router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def receive_customer_info(message: Message) -> None:
    """Free text while a paid manual-service order waits for the customer's info (e.g. email)."""
    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await _find_user(session, message.from_user.id)
        if user is None:
            return
        bot_instance = await _find_bot_instance(session, message.bot.id)
        reply = await save_customer_info(
            session, user_id=user.id, bot_instance_id=bot_instance.id, text=message.text
        )
    if reply:
        await message.answer(reply)


for _router in ext.bot_routers():  # nút của phần riêng (ext.py), dùng chung ngôn ngữ và giới hạn
    router.include_router(_router)
