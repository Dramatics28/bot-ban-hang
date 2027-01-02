"""Trang chủ bot: bản chung cho mọi bot (stores.home_config), hoặc bản riêng của một bot.

Bot cửa hàng dùng bản chung tới khi chủ shop lưu bản riêng (bot_instances.home_config, 25/12). Bot của đối tác/CTV vẫn dùng tin chào và bố cục riêng của bot đó.
"""

import copy
import html
import re
from html import unescape

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.i18n import pick_language, t
from app.models.bot_config import BotConfiguration
from app.models.organization import BotInstance, Store

COLORS = ("primary", "success", "danger", "none")
COLOR_KEYS = ("cat_ok", "cat_out", "cat_paused", "prod_ok", "prod_out", "sys")
PARTS = ("cat", "feat", "refresh", "btns")
BUTTONS = ("account", "topup", "support", "api", "language", "webapp")
MAX_WELCOME = 3900  # Telegram cắt tin ở 4096 ký tự; chừa chỗ cho dòng "Chọn sản phẩm…"
DEFAULT_HOME = {  # đúng như bot đang hiện trước khi có trang chủ chung
    "welcome_vi": "",
    "welcome_en": "",
    "layout": "2,3",
    "colors": {
        "cat_ok": "primary",
        "cat_out": "none",
        "cat_paused": "none",
        "prod_ok": "success",
        "prod_out": "danger",
        "sys": "none",
    },
    "order": list(PARTS),
    "refresh": True,
    "cols": 2,
    "buttons": [
        {"id": "account", "on": True},
        {"id": "topup", "on": False},  # tắt = chỉ trong Tài khoản
        {"id": "support", "on": False},
        {"id": "api", "on": False},
        {"id": "language", "on": True},  # chỉ hiện ở bot "Khách tự chọn"
        {"id": "webapp", "on": False},  # web app mua hàng; luôn nằm riêng một hàng trên cùng
    ],
    "support": "",
}
_TAG = re.compile(r'<(/?)(b|tg-emoji)(?: emoji-id="(\d{1,32})")?>')
_LAYOUT = re.compile(r"[1-4](,[1-4]){0,5}")
_USERNAME = re.compile(r"[A-Za-z0-9_]{5,32}")


def check_welcome(text: str, *, required: bool) -> str | None:
    """Lỗi làm Telegram từ chối tin chào (thẻ sai, < > lẻ, quá dài); None nếu ổn."""
    if not text.strip():
        return "Tin chào tiếng Việt đang trống" if required else None
    stack: list[str] = []
    for closing, tag, emoji_id in _TAG.findall(text):
        if closing:
            if emoji_id or not stack or stack.pop() != tag:
                return f"Thẻ </{tag}> đóng sai chỗ"
        elif (tag == "tg-emoji") != bool(emoji_id):
            return "Emoji Premium thiếu ID"
        else:
            stack.append(tag)
    if stack:
        return f"Thẻ <{stack[-1]}> chưa đóng"
    rest = _TAG.sub("", text)
    if "<" in rest or ">" in rest:
        return "Có dấu < > lẻ hoặc thẻ không dùng được (chỉ dùng In đậm và emoji Premium)"
    if re.search(r"&(?!(?:lt|gt|amp|quot|#\d+);)", rest):
        return "Dấu & phải viết là &amp;"
    if len(unescape(rest)) > MAX_WELCOME:
        return f"Tin chào dài quá {MAX_WELCOME:,} ký tự".replace(",", ".")
    return None


def clean_home(data: dict) -> dict:
    """Kiểm từng ô trước khi lưu; sai thì ValueError kèm lời nhắn cho chủ shop."""
    try:
        home = {
            "welcome_vi": str(data["welcome_vi"]).strip(),
            "welcome_en": str(data.get("welcome_en") or "").strip(),
            "layout": str(data["layout"]).replace(" ", ""),
            "colors": {key: data["colors"][key] for key in COLOR_KEYS},
            "order": list(data["order"]),
            "refresh": data["refresh"] is True,
            "cols": data["cols"],
            "buttons": [{"id": b["id"], "on": b["on"] is True} for b in data["buttons"]],
            "support": str(data.get("support") or "").strip().removeprefix("@"),
        }
    except (KeyError, TypeError) as exc:
        raise ValueError("Dữ liệu trang chủ không đầy đủ, hãy tải lại trang") from exc
    for key, required in (("welcome_vi", True), ("welcome_en", False)):
        error = check_welcome(home[key], required=required)
        if error:
            raise ValueError(f"{'Tin tiếng Anh' if key == 'welcome_en' else 'Tin chào'}: {error}")
    if not _LAYOUT.fullmatch(home["layout"]):
        raise ValueError("Bố cục nút danh mục: mỗi hàng 1–4 nút, tối đa 6 kiểu hàng")
    if any(value not in COLORS for value in home["colors"].values()):
        raise ValueError("Màu nút không hợp lệ")
    if sorted(home["order"]) != sorted(PARTS):
        raise ValueError("Thứ tự trên trang chủ không hợp lệ")
    if home["cols"] not in (1, 2):
        raise ValueError("Số nút mỗi hàng chỉ được 1 hoặc 2")
    if sorted(b["id"] for b in home["buttons"]) != sorted(BUTTONS):
        raise ValueError("Danh sách nút hệ thống không hợp lệ")
    if home["support"] and not _USERNAME.fullmatch(home["support"]):
        raise ValueError("Username hỗ trợ chỉ gồm chữ, số, dấu _ (5–32 ký tự)")
    return home


def welcome_text(home: dict, language: str, shop_name: str, *, empty: bool) -> str:
    """Tin trang chủ bot gửi khách (HTML Telegram); web xem trước dùng đúng hàm này."""
    welcome = home["welcome_vi"]
    if language == "en" and home["welcome_en"].strip():  # bản Anh còn trống thì hiện bản Việt
        welcome = home["welcome_en"]
    if not welcome or welcome.strip() == "🛍 <b>Danh sách sản phẩm</b>":
        name = html.escape(shop_name.upper())
        welcome = (
            (
                f"🌟 <b>{name}</b> 🌟\n\n"
                "⚡ Mua hàng nhanh, thanh toán tiện lợi\n"
                "💳 Chuyển khoản VND hoặc số dư ví\n"
                "📦 Nhận sản phẩm và mã đơn trong bot\n\n"
                "🛡 Bảo hành theo thời hạn từng sản phẩm\n"
                "💬 Cần hỗ trợ? Gửi mã đơn cho cửa hàng"
            )
            if language == "vi"
            else (
                f"🌟 <b>{name}</b> 🌟\n\n"
                "⚡ Easy shopping and payment\n"
                "💳 VND bank transfer or wallet balance\n"
                "📦 Receive your product and order code here\n\n"
                "🛡 Warranty follows each product's terms\n"
                "💬 Need help? Share your order code with the store"
            )
        )
        if home["support"]:
            welcome += f"\n💬 Hỗ trợ: @{html.escape(home['support'])}"
    welcome += "\n\n" + (
        "⬇️ <b>Chọn sản phẩm hoặc danh mục bên dưới:</b>"
        if language == "vi"
        else "⬇️ <b>Choose a product or category below:</b>"
    )
    if empty:
        welcome += "\n\n" + t(language, "empty_shop")
    return welcome


def _merged(saved: dict | None) -> dict:
    home = copy.deepcopy(DEFAULT_HOME)
    home.update({key: copy.deepcopy(value) for key, value in (saved or {}).items() if key in home})
    # bản lưu từ trước khi có nút mới: thêm nút đó theo mặc định, không thì trang sửa không lưu được
    have = {entry["id"] for entry in home["buttons"]}
    home["buttons"] += [dict(b) for b in DEFAULT_HOME["buttons"] if b["id"] not in have]
    return home


def _from_bot_config(configuration: BotConfiguration | None) -> dict:
    if configuration is None:
        return {}
    return {
        "welcome_vi": configuration.welcome_message or "",
        "welcome_en": configuration.welcome_message_en or "",
        "layout": configuration.category_row_layout or "2,3",
        "support": (configuration.support_username or "").removeprefix("@"),
    }


async def shared_home(session: AsyncSession, store_id) -> dict:
    store = await session.get(Store, store_id)
    if store is not None and store.home_config:
        return _merged(store.home_config)
    # Chưa lưu lần nào: lấy tin chào + bố cục của bot cửa hàng tạo sớm nhất (như bot đang hiện).
    configuration = await session.scalar(
        select(BotConfiguration)
        .join(BotInstance, BotInstance.id == BotConfiguration.bot_instance_id)
        .where(BotInstance.store_id == store_id, BotInstance.partner_id.is_(None))
        .order_by(BotConfiguration.created_at)
        .limit(1)
    )
    return _merged(_from_bot_config(configuration))


async def home_for_bot(session: AsyncSession, bot: BotInstance) -> dict:
    if bot.partner_id is not None:
        configuration = await session.scalar(
            select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id)
        )
        return _merged(_from_bot_config(configuration))
    if bot.home_config:
        return _merged(bot.home_config)
    return await shared_home(session, bot.store_id)


async def _set_support(session: AsyncSession, bot_ids, support: str) -> None:
    """Tin báo lỗi, bảo hành, /support đọc username hỗ trợ ở cấu hình từng bot."""
    await session.execute(
        update(BotConfiguration)
        .where(BotConfiguration.bot_instance_id.in_(bot_ids))
        .values(support_username=support or None)
    )


async def save_bot_home(session: AsyncSession, bot: BotInstance, data: dict) -> dict:
    """Lưu trang chủ riêng: từ đây sửa Trang chủ chung không đổi bot này."""
    bot.home_config = clean_home(data)
    await _set_support(session, [bot.id], bot.home_config["support"])
    return bot.home_config


async def use_shared_home(session: AsyncSession, bot: BotInstance) -> None:
    bot.home_config = None
    home = await shared_home(session, bot.store_id)
    await _set_support(session, [bot.id], home["support"])


async def save_shared_home(session: AsyncSession, store_id, data: dict) -> dict:
    store = await session.get(Store, store_id)
    if store is None:
        raise ValueError("Không tìm thấy cửa hàng")
    store.home_config = clean_home(data)
    await _set_support(
        session,
        select(BotInstance.id).where(
            BotInstance.store_id == store_id,
            BotInstance.partner_id.is_(None),
            BotInstance.home_config.is_(None),  # bot có trang chủ riêng giữ username của nó
        ),
        store.home_config["support"],
    )
    return store.home_config


async def language_for(session: AsyncSession, bot_instance_id, user) -> str:
    """Ngôn ngữ của tin gửi ngoài lúc khách bấm (giao hàng, báo lỗi đơn): theo bot của đơn."""
    bot = await session.get(BotInstance, bot_instance_id) if bot_instance_id else None
    return pick_language(bot.language if bot else None, user.language_code if user else None)
