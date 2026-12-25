from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization import BotInstance, Store


async def get_or_create_default_store(session: AsyncSession) -> Store:
    store = await session.scalar(select(Store).order_by(Store.created_at).limit(1))
    if store is None:
        store = Store(name="Telegram Store", slug="default", is_active=True)
        session.add(store)
        await session.flush()
    return store


async def get_or_create_default_bot(session: AsyncSession, store: Store) -> BotInstance:
    bot = await session.scalar(
        select(BotInstance)
        .where(BotInstance.store_id == store.id, BotInstance.is_default.is_(True))
        .order_by(BotInstance.created_at)
        .limit(1)
    )
    if bot is None:
        bot = BotInstance(
            store_id=store.id,
            display_name="Telegram Store",
            is_default=True,
            is_enabled=True,
        )
        session.add(bot)
        await session.flush()
    return bot


async def get_default_context(session: AsyncSession) -> tuple[Store, BotInstance]:
    store = await get_or_create_default_store(session)
    bot = await get_or_create_default_bot(session, store)
    return store, bot
