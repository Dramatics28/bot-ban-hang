import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import select, update

from app.db.session import SessionLocal
from app.models.organization import BotInstance
from app.services.tenancy import get_default_context

logger = logging.getLogger(__name__)


async def run_bot_heartbeat(telegram_bot_id: int, interval_seconds: int = 20) -> None:
    while True:
        try:
            async with SessionLocal() as session:
                instance = await session.scalar(
                    select(BotInstance).where(BotInstance.telegram_bot_id == telegram_bot_id)
                )
                if instance is None:
                    _, instance = await get_default_context(session)
                instance.last_runtime_heartbeat_at = datetime.now(UTC)
                await session.commit()
        except Exception:
            logger.exception("Could not record Telegram bot heartbeat")
        await asyncio.sleep(interval_seconds)


async def record_heartbeat(telegram_bot_id: int) -> None:
    """Một nhịp cho runner cPanel (gọi sau lần nhận tin Telegram thành công). Lỗi chỉ ghi log."""
    try:
        async with SessionLocal() as session:
            await session.execute(
                update(BotInstance)
                .where(BotInstance.telegram_bot_id == telegram_bot_id)
                .values(last_runtime_heartbeat_at=datetime.now(UTC))
            )
            await session.commit()
    except Exception:
        logger.exception("Could not record Telegram bot heartbeat")
