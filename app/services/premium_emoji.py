"""Animated Telegram Premium emoji for every fixed icon the bot sends.

A bot-session request middleware rewrites each outgoing request in one place: HTML text and
captions get `<tg-emoji>` around known emoji, inline buttons turn a leading emoji into
`icon_custom_emoji_id`. If Telegram refuses, the untouched request is sent instead and that
bot stays on plain emoji until the process restarts.
"""

import functools
import logging
import re

from aiogram import Bot
from aiogram.client.default import Default
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)

# Plain emoji (without U+FE0F) -> animated custom emoji id, chosen by eye to look clearly
# different from the default emoji. Only ⬅ (back) has no animated match yet and stays plain.
ANIMATED = {
    # NewsEmoji (t.me/addemoji/NewsEmoji)
    "⚡": "5456140674028019486", "✖": "5260293700088511294", "⚠": "5420323339723881652",
    "💬": "5443038326535759644", "📊": "5231200819986047254", "✅": "5206607081334906820",
    "❌": "5210952531676504517", "🔔": "5458603043203327669", "🔴": "5411225014148014586",
    "🟢": "5416081784641168838", "📣": "5424818078833715060", "🛡": "5251203410396458957",
    "📄": "5282843764451195532", "⏸": "5359543311897998264", "🆕": "5382357040008021292",
    "➕": "5397916757333654639", "💎": "5427168083074628963", "⭐": "5438496463044752972",
    "🌟": "5325547803936572038", "🔐": "5296369303661067030", "🔄": "5386367538735104399",
    "⬇": "5406745015365943482", "📅": "5413879192267805083", "📝": "5395444784611480792",
    "🏠": "5416041192905265756",
    # FinanceEmoji (t.me/addemoji/FinanceEmoji)
    "💳": "5445353829304387411", "📋": "5197269100878907942", "🧾": "5444856076954520455",
    "📜": "5444856076954520455", "🌐": "5224450179368767019", "👤": "5332724926216428039",
    "🔢": "5303214794336125778", "🕘": "5382194935057372936", "🛒": "5312361253610475399",
    "👛": "5312123810638483121", "🏦": "5332455502917949981", "🔁": "5274055917766202507",
    "💵": "5264713049637409446", "💰": "5287231198098117669", "📦": "5278467510604160626",
    # Telegram "Animated Emoji" (t.me/addemoji/RestrictedEmoji)
    "🛍": "5373052667671093676", "📁": "5433653135799228968", "⏰": "5413704112220949842",
    "🔕": "5244807637157029775", "👉": "5471978009449731768", "🖼": "5375074927252621134",
    "🇻🇳": "5474542319673812606", "🇬🇧": "5202196682497859879", "⌛": "5451646226975955576",
    "⏳": "5451732530048802485",
}
MAX_PER_MESSAGE = 90  # stay under Telegram's per-message custom emoji limit

_EMOJI = re.compile(
    "(" + "|".join(map(re.escape, sorted(ANIMATED, key=len, reverse=True))) + ")️?"
)
_TAG = re.compile(r"(<[^>]*>)")
_TAG_NAME = re.compile(r"<\s*/?\s*([A-Za-z-]+)")
_KEEP_INSIDE = {"code", "pre", "a", "tg-emoji"}  # text inside these tags stays untouched
_ANY_PREMIUM = re.compile(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", re.S)


def rewrite_html(text: str) -> str:
    """Wrap known emoji in <tg-emoji>; never inside tags, code, pre, links or existing tg-emoji."""
    parts, depth, used = [], 0, 0
    for part in _TAG.split(text):
        if part.startswith("<"):
            name = _TAG_NAME.match(part)
            if name and name.group(1).lower() in _KEEP_INSIDE:
                depth = max(0, depth + (-1 if part.lstrip("< ").startswith("/") else 1))
            parts.append(part)
            continue
        if depth:
            parts.append(part)
            continue

        def wrap(match: re.Match) -> str:
            nonlocal used
            if used >= MAX_PER_MESSAGE:
                return match.group(0)
            used += 1
            return f'<tg-emoji emoji-id="{ANIMATED[match.group(1)]}">{match.group(0)}</tg-emoji>'

        parts.append(_EMOJI.sub(wrap, part))
    return "".join(parts)


def _button(button: InlineKeyboardButton) -> InlineKeyboardButton:
    match = None if button.icon_custom_emoji_id else _EMOJI.match(button.text)
    rest = button.text[match.end():].lstrip() if match else ""
    if not rest:  # no leading emoji, already has an icon, or the emoji is the whole label
        return button
    return button.model_copy(
        update={"text": rest, "icon_custom_emoji_id": ANIMATED[match.group(1)]}
    )


def rewrite_method(method, bot: Bot):
    """Return a rewritten copy of an outgoing request, or None when nothing changes."""
    update = {}
    fields = type(method).model_fields
    mode = getattr(method, "parse_mode", None)
    if isinstance(mode, Default):
        mode = bot.default[mode.name]
    if "parse_mode" in fields and str(mode or "").upper() == "HTML":
        for field, entities in (("text", "entities"), ("caption", "caption_entities")):
            value = getattr(method, field, None)
            has_entities = getattr(method, entities, None) is not None
            if field in fields and isinstance(value, str) and not has_entities:
                new = rewrite_html(value)
                if new != value:
                    update[field] = new
    markup = getattr(method, "reply_markup", None)
    if isinstance(markup, InlineKeyboardMarkup):  # reply keyboards: their text is matched later
        rows = [[_button(button) for button in row] for row in markup.inline_keyboard]
        if rows != markup.inline_keyboard:
            update["reply_markup"] = markup.model_copy(update={"inline_keyboard": rows})
    return method.model_copy(update=update) if update else None


# Errors that have nothing to do with Premium emoji: never retry with plain emoji or switch a
# bot to plain emoji because of them (a late button press gives "query is too old", 21/11).
_NOT_EMOJI_ERRORS = (
    "not modified",
    "query is too old",
    "query id is invalid",
    "not found",
    "can't be edited",
    "message to edit",
    "message to delete",
    "bot was blocked",
    "have no rights",
)


def strip_premium(method):
    """Copy without any <tg-emoji> (admin text carries its own), keeping the normal emoji inside."""
    update = {}
    for field in ("text", "caption"):
        value = getattr(method, field, None)
        if isinstance(value, str) and "<tg-emoji" in value:
            update[field] = _ANY_PREMIUM.sub(r"\1", value)
    return method.model_copy(update=update) if update else method


def could_be_emoji_refusal(exc: TelegramBadRequest) -> bool:
    message = str(exc).lower()
    return not any(marker in message for marker in _NOT_EMOJI_ERRORS)


class PremiumEmojiMiddleware(BaseRequestMiddleware):
    refused: set[int] = set()  # bot ids Telegram refused: plain emoji until restart

    async def __call__(self, make_request, bot: Bot, method):
        plain = strip_premium(method)
        if bot.id in self.refused:
            return await make_request(bot, plain)
        rewritten = rewrite_method(method, bot)
        if rewritten is None and plain is method:
            return await make_request(bot, method)
        try:
            return await make_request(bot, rewritten or method)
        except TelegramBadRequest as exc:
            if not could_be_emoji_refusal(exc):
                raise
            result = await make_request(bot, plain)  # unrelated errors raise here again
            self.refused.add(bot.id)
            logger.warning("Telegram từ chối emoji Premium (%s); bot dùng emoji thường.", exc)
            return result


def install() -> None:
    """Attach the middleware to every Bot built from now on.

    shortcut: patches Bot.__init__ because bots are created in ~8 places (workers included);
    move to a shared bot factory if one is ever added.
    """
    if getattr(Bot.__init__, "premium_emoji", False):
        return
    original = Bot.__init__

    @functools.wraps(original)
    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.session.middleware(PremiumEmojiMiddleware())

    init.premium_emoji = True
    Bot.__init__ = init
