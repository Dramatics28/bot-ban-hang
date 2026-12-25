import uuid

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.core.security import decrypt_secret
from app.db.session import SessionLocal
from app.models.organization import BotInstance, BotSubscriber


async def send_for_bot_user(
    *,
    bot_instance_id: uuid.UUID | None,
    user_id: uuid.UUID | None,  # None: send straight to fallback_chat_id (e.g. an admin id)
    fallback_chat_id: int,
    text: str,
    document: BufferedInputFile | None = None,
    fallback_bot: Bot | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    photo: BufferedInputFile | None = None,
) -> Message:
    managed_bot: Bot | None = None
    chat_id = fallback_chat_id
    async with SessionLocal() as session:
        bot_instance = await session.get(BotInstance, bot_instance_id) if bot_instance_id else None
        if bot_instance_id is not None and user_id is not None:
            subscriber = await session.scalar(
                select(BotSubscriber).where(
                    BotSubscriber.bot_instance_id == bot_instance_id,
                    BotSubscriber.user_id == user_id,
                )
            )
            if subscriber is not None:
                chat_id = subscriber.telegram_chat_id
        if bot_instance is not None and bot_instance.token_encrypted:
            managed_bot = Bot(
                token=decrypt_secret(bot_instance.token_encrypted),
                default=DefaultBotProperties(parse_mode="HTML"),
            )
            sender = managed_bot
        elif bot_instance is None or bot_instance.is_default:
            sender = fallback_bot
        else:
            sender = None
    if sender is None:
        raise RuntimeError("Bot gửi tin chưa có token")
    try:
        if photo is not None:
            return await sender.send_photo(chat_id, photo, caption=text, reply_markup=reply_markup)
        if document is not None:
            return await sender.send_document(
                chat_id, document, caption=text, reply_markup=reply_markup
            )
        return await sender.send_message(chat_id, text, reply_markup=reply_markup)
    finally:
        if managed_bot is not None:
            await managed_bot.session.close()
