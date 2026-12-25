"""Ảnh của emoji Premium cho web quản trị: Bot API getCustomEmojiStickers → getFile.

Ảnh lưu đệm trong bảng premium_emoji_images; emoji không lấy được ảnh thì thử lại sau RETRY.
Chỉ web dùng, bot không gửi ảnh này.
"""

import asyncio
import io
import logging
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Category, PremiumEmojiImage, Product
from app.services.bot_config import get_effective_bot_token

logger = logging.getLogger(__name__)
RETRY = timedelta(hours=1)
MAX_BYTES = 512 * 1024
MIME = {"webp": "image/webp", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}
_lock = asyncio.Lock()


async def _stickers(bot: Bot, ids: list[str]) -> list:
    try:
        return await bot.get_custom_emoji_stickers(custom_emoji_ids=ids)
    except TelegramBadRequest:
        if len(ids) == 1:
            return []
        # một ID sai làm hỏng cả lượt: hỏi từng cái
        return [s for i in ids for s in await _stickers(bot, [i])]


async def download(token: str, ids: list[str]) -> dict[str, tuple[bytes, str]]:
    """Ảnh tĩnh của từng emoji: emoji động/video lấy ảnh nhỏ (thumbnail), emoji tĩnh lấy file."""
    found = {}
    bot = Bot(token)
    gate = asyncio.Semaphore(8)  # tải song song vừa phải

    async def one(emoji_id: str, file_id: str) -> None:
        async with gate:
            file = await bot.get_file(file_id)
            mime = MIME.get((file.file_path or "").rsplit(".", 1)[-1].lower())
            if not mime or (file.file_size or 0) > MAX_BYTES:
                return
            buffer = io.BytesIO()
            await bot.download_file(file.file_path, buffer)
            found[emoji_id] = (buffer.getvalue(), mime)

    try:
        jobs = []
        for start in range(0, len(ids), 200):
            for sticker in await _stickers(bot, ids[start:start + 200]):
                if sticker.is_animated or sticker.is_video:
                    file_id = sticker.thumbnail.file_id if sticker.thumbnail else None
                else:
                    file_id = sticker.file_id
                if file_id and sticker.custom_emoji_id:
                    jobs.append(one(sticker.custom_emoji_id, file_id))
        await asyncio.gather(*jobs, return_exceptions=True)  # một ảnh lỗi không làm mất ảnh khác
    finally:
        await bot.session.close()
    return found


def _stale(row: PremiumEmojiImage, now: datetime) -> bool:
    checked = row.checked_at if row.checked_at.tzinfo else row.checked_at.replace(tzinfo=UTC)
    return row.image_data is None and checked < now - RETRY


async def fill(session: AsyncSession, extra: tuple[str, ...] = ()) -> None:
    """Lấy ảnh một lượt cho mọi emoji Premium của danh mục/sản phẩm (và extra) chưa có trong đệm."""
    async with _lock:  # nhiều ảnh trên một trang cùng hỏi: chỉ một lượt gọi Telegram
        wanted = set(extra)
        for model in (Category, Product):
            wanted |= set(
                await session.scalars(
                    select(model.custom_emoji_id).where(model.custom_emoji_id.is_not(None))
                )
            )
        cached = {r.emoji_id: r for r in await session.scalars(select(PremiumEmojiImage))}
        now = datetime.now(UTC)
        todo = sorted(i for i in wanted if i not in cached or _stale(cached[i], now))
        if not todo:
            return
        found = {}
        token = await get_effective_bot_token(session)
        if token:
            try:
                found = await download(token, todo)
            except Exception as exc:  # mạng, token sai…: thử lại sau RETRY; không ghi token ra log
                logger.warning("Không lấy được ảnh emoji Premium (%s)", type(exc).__name__)
        for emoji_id in todo:
            row = cached.get(emoji_id) or PremiumEmojiImage(emoji_id=emoji_id)
            row.image_data, row.image_mime = found.get(emoji_id, (None, None))
            row.checked_at = now
            session.add(row)
        await session.commit()


async def emoji_image(session: AsyncSession, emoji_id: str) -> tuple[bytes, str] | None:
    row = await session.get(PremiumEmojiImage, emoji_id)
    if row is None or _stale(row, datetime.now(UTC)):
        await fill(session, (emoji_id,))  # cả emoji ngoài danh mục (tin chào)
        row = await session.get(PremiumEmojiImage, emoji_id, populate_existing=True)
    if row is None or row.image_data is None:
        return None
    return row.image_data, row.image_mime
