import uuid

from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from app.bot.i18n import can_choose_language, local, t
from app.models.order import Order, OrderStatus
from app.services.bot_home import DEFAULT_HOME
from app.services.catalog import CategoryShopState, ProductShopState
from app.services.catalog_icons import button_icon, category_icon, product_icon


def short_price(vnd: int) -> str:
    """Compact button price: 60000 -> 60K, 49500 -> 49.5K, 1500000 -> 1.5M."""
    for unit, size in (("M", 1_000_000), ("K", 1_000)):
        if vnd >= size:
            return f"{vnd / size:.2f}".rstrip("0").rstrip(".") + unit
    return f"{vnd}đ"


def _style(value: str | None) -> str | None:
    return None if value in (None, "none") else value


def _product_button(
    item: ProductShopState, language: str, colors: dict | None = None
) -> InlineKeyboardButton:
    colors = colors or DEFAULT_HOME["colors"]
    if item.available and item.stock is not None:
        availability = t(language, "stock_button").format(stock=item.stock)
    elif item.available:
        availability = t(language, "available_button")
    elif item.paused and item.source_stock:
        availability = t(language, "paused_source_button").format(stock=item.source_stock)
    elif item.paused:
        availability = t(language, "paused_button")
    else:
        availability = t(language, "sold_out_button")
    star = "⭐ " if item.product.is_pinned else ""
    icon, icon_id = button_icon(
        product_icon(item.product.icon_emoji), item.product.custom_emoji_id
    )
    availability = availability.strip("()")
    return InlineKeyboardButton(  # "60K | NAME [Còn 3]", full width like other shops
        text=f"{star}{icon}{short_price(item.product.price_vnd)} | "
        f"{local(item.product, 'name', language)}"
        f" [{availability[:1].upper()}{availability[1:]}]",
        icon_custom_emoji_id=icon_id,
        callback_data=f"product:{item.product.id}",
        style=_style(colors["prod_ok" if item.available else "prod_out"]),
    )


def language_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🇻🇳 Tiếng Việt", callback_data="language:vi", style="primary"
                )
            ],
            [InlineKeyboardButton(text="🇬🇧 English", callback_data="language:en", style="primary")],
        ]
    )


def quick_menu_keyboard(language: str = "vi") -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=t(language, "quick_products")),
                KeyboardButton(text=t(language, "quick_account")),
            ],
            [
                KeyboardButton(text=t(language, "quick_orders")),
                KeyboardButton(text=t(language, "quick_support")),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def main_menu(language: str = "vi") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(language, "back_home"), callback_data="home", style="primary"
                )
            ],
            [
                InlineKeyboardButton(text=t(language, "account"), callback_data="wallet_history"),
                *(
                    [_system_button("language", language, None, "")]
                    if can_choose_language()
                    else []
                ),
            ],
        ]
    )


def orders_keyboard(orders: list[Order], language: str = "vi") -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"✖️ {t(language, 'cancel_order')} {order.order_code}",
                callback_data=f"cancel_order:{order.id}",
                style="danger",
            )
        ]
        for order in orders
        if order.status == OrderStatus.PENDING_PAYMENT
    ]
    # No per-order "Xem hàng" buttons: the long list crowded the screen.
    rows.append([InlineKeyboardButton(text=t(language, "back_home"), callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def notification_keyboard(product_id: uuid.UUID | None = None) -> InlineKeyboardMarkup | None:
    if product_id is None:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🛒 Mua ngay",
                    callback_data=f"product:{product_id}",
                )
            ],
            [InlineKeyboardButton(text="🔔 Tắt tin tự động", callback_data="notifications:off")],
        ]
    )


DEFAULT_CATEGORY_LAYOUT = "2,3"


def parse_category_layout(layout: str | None) -> list[int] | None:
    """"2,3" -> [2, 3]; None if not 1-6 integers in 1..4 separated by commas."""
    parts = [p.strip() for p in (layout or "").split(",")]
    if not 1 <= len(parts) <= 6 or not all(p in {"1", "2", "3", "4"} for p in parts):
        return None
    return [int(p) for p in parts]


def category_row_sizes(count: int, layout: str | None = DEFAULT_CATEGORY_LAYOUT) -> list[int]:
    """Buttons per row: layout[i] for row i, last number repeats; no rebalancing."""
    pattern = parse_category_layout(layout) or [2, 3]
    sizes: list[int] = []
    left = count
    while left > 0:
        size = min(pattern[min(len(sizes), len(pattern) - 1)], left)
        sizes.append(size)
        left -= size
    return sizes


_SYSTEM = {  # nút hệ thống: chữ (i18n) + việc khi bấm
    "account": ("account", "wallet_history"),
    "topup": ("top_up", "wallet_topup"),
    "api": ("api_button", "api_info"),
    "language": ("language", "choose_language"),
}


def _system_button(button_id: str, language: str, style: str | None, support: str):
    if button_id == "support":  # chưa có username hỗ trợ thì không hiện
        return support and InlineKeyboardButton(
            text=t(language, "quick_support"), url=f"https://t.me/{support}", style=style
        )
    if button_id == "language" and not can_choose_language():
        return None  # bot đặt sẵn Tiếng Việt / English
    key, action = _SYSTEM[button_id]
    return InlineKeyboardButton(text=t(language, key), callback_data=action, style=style)


def support_keyboard(language: str, support: str) -> InlineKeyboardMarkup | None:
    button = _system_button("support", language, None, support)
    return InlineKeyboardMarkup(inline_keyboard=[[button]]) if button else None


def shop_keyboard(
    products: list[ProductShopState],
    categories: list[CategoryShopState],
    language: str = "vi",
    home: dict | None = None,
    web_app_url: str = "",
    web_app_preview: bool = False,
) -> InlineKeyboardMarkup:
    """Trang chủ bot theo cấu hình trang chủ chung (app/services/bot_home.py).

    web_app_url rỗng = không có nút web app (chat nhóm: Telegram từ chối cả tin nếu có nút này)."""
    home = home or DEFAULT_HOME
    colors = home["colors"]
    sys = _style(colors["sys"])
    category_buttons = []
    for item in categories:
        icon, icon_id = button_icon(
            category_icon(item.category.icon_emoji), item.category.custom_emoji_id
        )
        label = f"{icon}{local(item.category, 'name', language)}"
        if item.state == "paused":  # sold-out categories show no label
            label += f" · {t(language, 'paused')}"
        key = {"out": "cat_out", "paused": "cat_paused"}.get(item.state, "cat_ok")
        category_buttons.append(
            InlineKeyboardButton(
                text=label,
                icon_custom_emoji_id=icon_id,
                callback_data=f"category:{item.category.id}",
                style=_style(colors[key]),
            )
        )
    parts: dict[str, list] = {"cat": [], "feat": [], "refresh": [], "btns": []}
    start = 0
    for size in category_row_sizes(len(category_buttons), home["layout"]):
        parts["cat"].append(category_buttons[start : start + size])
        start += size
    parts["feat"] = [[_product_button(item, language, colors)] for item in products]
    if home["refresh"]:
        refresh = InlineKeyboardButton(
            text=t(language, "refresh"), callback_data="refresh:home", style=sys
        )
        parts["refresh"] = [[refresh]]
    system = [
        button
        for entry in home["buttons"]
        if entry["on"] and entry["id"] != "webapp" and (button := _system_button(entry["id"], language, sys, home["support"]))
    ]
    cols = home["cols"]
    parts["btns"] = [system[i : i + cols] for i in range(0, len(system), cols)]
    rows = [row for part in home["order"] for row in parts[part]]
    shown = any(b["id"] == "webapp" and b["on"] for b in home["buttons"])
    if web_app_url and (shown or web_app_preview):
        rows.insert(0, [InlineKeyboardButton(
            text=t(language, "open_web_app" if shown else "open_web_app_preview"), web_app=WebAppInfo(url=web_app_url), style="success"
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def wallet_keyboard(
    language: str = "vi", notifications_enabled: bool = True
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(language, "top_up"), callback_data="wallet_topup", style="success"
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(language, "more_history"), callback_data="wallet_history_more"
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        language,
                        "disable_notifications_setting"
                        if notifications_enabled
                        else "enable_notifications",
                    ),
                    callback_data="notifications:toggle",
                )
            ],
            [InlineKeyboardButton(text=t(language, "back_home"), callback_data="home")],
        ]
    )


TOPUP_METHOD_LABELS = {
    "vnd": "topup_method_vnd",
    "pay": "topup_method_pay",
    "bep20": "topup_method_bep20",
    "trc20": "topup_method_trc20",
}


def topup_method_keyboard(methods: list[str], language: str = "vi") -> InlineKeyboardMarkup:
    """Bước 1 của Nạp tiền: chọn cách nạp (VND, Binance Pay, BEP20, TRC20)."""
    rows = [
        [
            InlineKeyboardButton(
                text=t(language, TOPUP_METHOD_LABELS[method]),
                callback_data=f"topup_method:{method}",
            )
        ]
        for method in methods
    ]
    rows.append(
        [InlineKeyboardButton(text=t(language, "back_wallet"), callback_data="wallet_history")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def topup_keyboard(
    language: str = "vi", method: str | None = None, *, can_change_method: bool = False
) -> InlineKeyboardMarkup:
    amounts = (50_000, 100_000, 200_000, 500_000, 1_000_000)
    suffix = f":{method}" if method else ""
    rows = [
        [
            InlineKeyboardButton(
                text=f"{amount:,}đ".replace(",", "."), callback_data=f"topup:{amount}{suffix}"
            )
            for amount in amounts[index : index + 2]
        ]
        for index in range(0, len(amounts), 2)
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text=t(language, "topup_other"), callback_data=f"topup_other{suffix}"
            )
        ]
    )
    if can_change_method:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(language, "topup_change_method"), callback_data="wallet_topup"
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=t(language, "back_wallet"), callback_data="wallet_history")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def wallet_history_keyboard(language: str = "vi") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t(language, "back_wallet"), callback_data="wallet_history")],
            [InlineKeyboardButton(text=t(language, "back_home"), callback_data="home")],
        ]
    )


def _payment_copy_rows(
    *,
    bank_name: str,
    account_number: str,
    account_name: str,
    amount_vnd: int,
    payment_code: str,
    language: str,
) -> list[list[InlineKeyboardButton]]:
    def copy_button(label: str, value: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=label, copy_text=CopyTextButton(text=value))

    return [
        [
            copy_button(t(language, "copy_bank"), bank_name),
            copy_button(t(language, "copy_account_number"), account_number),
        ],
        [
            copy_button(t(language, "copy_account_name"), account_name),
            copy_button(t(language, "copy_amount"), str(amount_vnd)),
        ],
        [copy_button(t(language, "copy_transfer_content"), payment_code)],
    ]


def order_payment_keyboard(
    order_id: uuid.UUID,
    *,
    can_pay_with_wallet: bool,
    language: str = "vi",
    bank_name: str | None = None,
    account_number: str | None = None,
    account_name: str | None = None,
    amount_vnd: int | None = None,
    payment_code: str | None = None,
    usdt: bool = False,
) -> InlineKeyboardMarkup:
    rows = (
        _payment_copy_rows(
            bank_name=bank_name,
            account_number=account_number,
            account_name=account_name,
            amount_vnd=amount_vnd,
            payment_code=payment_code,
            language=language,
        )
        if all(
            value is not None
            for value in (bank_name, account_number, account_name, amount_vnd, payment_code)
        )
        else []
    )
    if usdt:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(language, "usdt_button"), callback_data=f"usdt:o:{order_id}"
                )
            ]
        )
    if can_pay_with_wallet:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(language, "pay_with_wallet"),
                    callback_data=f"pay_wallet:{order_id}",
                    style="success",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=t(language, "cancel_order"),
                callback_data=f"cancel_order:{order_id}",
                style="danger",
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=t(language, "back_home"), callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def topup_payment_keyboard(
    *,
    bank_name: str,
    account_number: str,
    account_name: str,
    amount_vnd: int,
    payment_code: str,
    language: str = "vi",
    usdt_amount_vnd: int | None = None,
) -> InlineKeyboardMarkup:
    rows = _payment_copy_rows(
        bank_name=bank_name,
        account_number=account_number,
        account_name=account_name,
        amount_vnd=amount_vnd,
        payment_code=payment_code,
        language=language,
    )
    if usdt_amount_vnd is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(language, "usdt_button"), callback_data=f"usdt:t:{usdt_amount_vnd}"
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=t(language, "back_wallet"), callback_data="wallet_history")]
    )
    rows.append([InlineKeyboardButton(text=t(language, "back_home"), callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def products_keyboard(
    products: list[ProductShopState], language: str = "vi"
) -> InlineKeyboardMarkup:
    rows = [[_product_button(item, language)] for item in products]
    rows.append([InlineKeyboardButton(text=t(language, "back_home"), callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def product_keyboard(
    product_id: uuid.UUID,
    available: bool,
    language: str = "vi",
    *,
    paused: bool = False,
    category_id: uuid.UUID | None = None,
) -> InlineKeyboardMarkup:
    back = (
        [InlineKeyboardButton(text=t(language, "back"), callback_data=f"category:{category_id}")]
        if category_id
        else []
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🛒 Mua ngay · chọn số lượng"
                    if available
                    else "⏸ " + t(language, "paused") if paused
                    else "❌ " + t(language, "sold_out"),
                    callback_data=f"buy:{product_id}" if available else "paused" if paused else "soldout",
                    style="success" if available else "danger",
                )
            ],
            [
                *back,
                InlineKeyboardButton(
                    text=t(language, "refresh"), callback_data=f"refresh_product:{product_id}"
                ),
                InlineKeyboardButton(text=t(language, "back_home"), callback_data="home"),
            ],
        ]
    )
