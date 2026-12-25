import html
import re
from contextvars import ContextVar

# Set per bot screen by the handlers' fallback: plain draws only normal emoji,
# used records that this screen asked Telegram for a Premium emoji.
plain_icons: ContextVar[bool] = ContextVar("plain_icons", default=False)
custom_icons_used: ContextVar[bool] = ContextVar("custom_icons_used", default=False)


def normalize_custom_emoji_id(value: str) -> str | None:
    emoji_id = value.strip()
    if not emoji_id:
        return None
    if not (emoji_id.isascii() and emoji_id.isdigit() and len(emoji_id) <= 32):
        raise ValueError("ID emoji Premium chỉ gồm chữ số (tối đa 32 số)")
    return emoji_id


def _premium(custom_emoji_id: str | None) -> bool:
    if not custom_emoji_id or plain_icons.get():
        return False
    custom_icons_used.set(True)
    return True


def icon_html(emoji: str, custom_emoji_id: str | None) -> str:
    """Escaped icon for HTML text; the normal emoji stays inside as Telegram's fallback."""
    escaped = html.escape(emoji)
    if _premium(custom_emoji_id):
        return f'<tg-emoji emoji-id="{custom_emoji_id}">{escaped}</tg-emoji>'
    return escaped


def button_icon(emoji: str, custom_emoji_id: str | None) -> tuple[str, str | None]:
    """(text prefix, icon_custom_emoji_id): Telegram draws a Premium icon before the text."""
    if _premium(custom_emoji_id):
        return "", custom_emoji_id
    return f"{emoji} ", None


def normalize_catalog_icon(value: str) -> str | None:
    """Keep one short, single-line Unicode icon for Telegram labels."""
    emoji = value.strip()
    if not emoji:
        return None
    if len(emoji) > 16 or any(character.isspace() or ord(character) < 32 for character in emoji):
        raise ValueError("Biểu tượng cần là một emoji ngắn, không có khoảng trắng hoặc xuống dòng")
    return emoji


def category_icon(value: str | None) -> str:
    return value or "📁"


def product_icon(value: str | None) -> str:
    return value or "🛒"


# Chữ admin soạn (mô tả, lời nhắn kèm hàng…) là chữ thường, emoji Premium ghi bằng thẻ này.
PREMIUM_TAG = re.compile(r'<tg-emoji emoji-id="(\d{1,32})">(.*?)</tg-emoji>', re.S)


def premium_html(text: str) -> str:
    """HTML cho Telegram: thoát hết chữ, chỉ giữ thẻ emoji Premium (bị từ chối: emoji thường)."""
    parts, last = [], 0
    for match in PREMIUM_TAG.finditer(text):
        parts.append(html.escape(text[last:match.start()]))
        parts.append(icon_html(match[2], match[1]))
        last = match.end()
    parts.append(html.escape(text[last:]))
    return "".join(parts)


def premium_plain(text: str) -> str:
    """Bỏ thẻ emoji Premium, giữ emoji thường (tệp .txt, chỗ không hiện HTML)."""
    return PREMIUM_TAG.sub(r"\2", text)
