from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization import (
    BotSubscriber,
    NotificationCampaign,
    NotificationDelivery,
    NotificationDeliveryStatus,
)
from app.models.user import User
from app.services.tenancy import get_or_create_default_store


async def upsert_telegram_user(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    telegram_chat_id: int,
    telegram_username: str | None,
    first_name: str | None,
    last_name: str | None,
    language_code: str | None,
) -> User:
    user = await session.scalar(select(User).where(User.telegram_user_id == telegram_user_id))
    if user is None:
        store = await get_or_create_default_store(session)
        user = User(
            store_id=store.id,
            telegram_user_id=telegram_user_id,
            telegram_chat_id=telegram_chat_id,
            telegram_username=telegram_username,
            first_name=first_name,
            last_name=last_name,
            language_code=language_code or "vi",
        )
        session.add(user)
    else:
        if user.store_id is None:
            user.store_id = (await get_or_create_default_store(session)).id
        user.telegram_chat_id = telegram_chat_id
        user.telegram_username = telegram_username
        user.first_name = first_name
        user.last_name = last_name
        if user.language_selected_at is None:
            user.language_code = language_code or user.language_code
        user.last_seen_at = datetime.now(UTC)
    await session.flush()
    return user


async def _muted_by_block(session: AsyncSession, subscriber: BotSubscriber) -> bool:
    """Tin gần nhất thật sự gửi đi bị Telegram từ chối vì khách chặn bot: hệ thống tắt tin,
    không phải khách tự tắt (khách tự tắt thì tin gần nhất đã tới nơi)."""
    last = (
        await session.execute(
            select(NotificationDelivery.status, NotificationDelivery.last_error)
            .join(NotificationCampaign, NotificationCampaign.id == NotificationDelivery.campaign_id)
            .where(
                NotificationDelivery.user_id == subscriber.user_id,
                NotificationCampaign.bot_instance_id == subscriber.bot_instance_id,
                NotificationDelivery.status.in_(
                    (NotificationDeliveryStatus.SENT, NotificationDeliveryStatus.FAILED)
                ),
            )
            .order_by(NotificationDelivery.updated_at.desc())
            .limit(1)
        )
    ).first()
    return (
        last is not None
        and last.status == NotificationDeliveryStatus.FAILED
        and "Forbidden" in (last.last_error or "")
    )


async def upsert_bot_subscriber(
    session: AsyncSession,
    *,
    user: User,
    bot_instance_id,
    telegram_chat_id: int,
) -> BotSubscriber:
    subscriber = await session.scalar(
        select(BotSubscriber).where(
            BotSubscriber.bot_instance_id == bot_instance_id,
            BotSubscriber.user_id == user.id,
        )
    )
    if subscriber is None:
        subscriber = BotSubscriber(
            bot_instance_id=bot_instance_id,
            user_id=user.id,
            telegram_chat_id=telegram_chat_id,
            notification_enabled=True,
        )
        session.add(subscriber)
    else:
        subscriber.telegram_chat_id = telegram_chat_id
        if not subscriber.notification_enabled and await _muted_by_block(session, subscriber):
            subscriber.notification_enabled = True
    await session.flush()
    return subscriber
