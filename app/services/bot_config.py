from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import decrypt_secret
from app.models.bot_config import BotConfiguration


async def get_bot_configuration(
    session: AsyncSession, bot_instance_id=None
) -> BotConfiguration | None:
    query = select(BotConfiguration)
    if bot_instance_id is not None:
        query = query.where(BotConfiguration.bot_instance_id == bot_instance_id)
    return await session.scalar(query.order_by(BotConfiguration.created_at).limit(1))


async def get_effective_bot_token(session: AsyncSession) -> str:
    configuration = await get_bot_configuration(session)
    if configuration and not configuration.is_enabled:
        return ""
    if configuration and configuration.bot_token_encrypted:
        return decrypt_secret(configuration.bot_token_encrypted)
    return get_settings().telegram_bot_token
