import asyncio
import html
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import FSInputFile
from sqlalchemy.engine import make_url
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.keyboards import notification_keyboard
from app.core.config import get_settings
from app.core.security import decrypt_secret
from app.db.session import SessionLocal
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order, OrderStatus
from app.models.organization import (
    BotApprovalStatus,
    BotInstance,
    BotSubscriber,
    NotificationAudience,
    NotificationCampaign,
    NotificationCampaignStatus,
    NotificationDelivery,
    NotificationDeliveryStatus,
)
from app.models.user import User, UserStatus
from app.services.catalog import get_stock_count, is_hidden_on_bot
from app.services.run_window import pause, running

logger = logging.getLogger(__name__)
FILE_IDS: dict[uuid.UUID, str] = {}  # campaign id -> Telegram file_id of its photo/video


def format_notification_message(message: str) -> str:
    """Render customer announcements as a native Telegram quote."""
    title, separator, body = message.strip().partition("\n")
    quoted_title = f"<i>{html.escape(title)}</i>"
    quoted_body = html.escape(body.strip()) if separator and body.strip() else ""
    content = quoted_title + (f"\n\n{quoted_body}" if quoted_body else "")
    return f"<blockquote>{content}</blockquote>"


# Bot API upload limits: sendPhoto 10 MB, sendVideo 50 MB.
MEDIA_LIMIT = {"photo": 10 * 1024 * 1024, "video": 50 * 1024 * 1024}
CAPTION_LIMIT = 1024  # Telegram caption; longer messages go as a separate text after the media


def media_kind(data: bytes) -> str | None:
    """'photo' (JPG/PNG/WebP) or 'video' (MP4/MOV) from the file's first bytes, else None."""
    if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
        return "photo"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "photo"
    if data[4:8] == b"ftyp":  # ISO media: .mp4 and iPhone .mov
        return "video"
    return None


def check_campaign_media(data: bytes) -> str:
    """Kind of an uploaded attachment. Raises ValueError with an admin-facing reason."""
    kind = media_kind(data)
    if kind is None:
        raise ValueError("Chỉ đính kèm được ảnh JPG, PNG, WebP hoặc video MP4, MOV.")
    if len(data) > MEDIA_LIMIT[kind]:
        raise ValueError("Ảnh tối đa 10 MB." if kind == "photo" else "Video tối đa 50 MB.")
    return kind


def media_dir() -> Path:
    """Beside the SQLite file (server: ~/botapp/data/campaign_media), else ./data/campaign_media."""
    url = make_url(get_settings().database_url)
    base = Path(url.database).parent if url.get_backend_name() == "sqlite" and url.database else Path("data")
    return base / "campaign_media"


def save_campaign_media(campaign_id: uuid.UUID, kind: str, data: bytes) -> None:
    folder = media_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{campaign_id}.{kind}").write_bytes(data)


def campaign_media(campaign_id: uuid.UUID) -> tuple[str, Path] | None:
    for kind in MEDIA_LIMIT:
        path = media_dir() / f"{campaign_id}.{kind}"
        if path.exists():
            return kind, path
    return None


async def send_campaign_message(campaign_bot: Bot, chat_id: int, campaign, file_ids: dict):
    """Text, or photo/video with the text as caption. file_ids caches Telegram's id per campaign."""
    text = format_notification_message(campaign.message)
    keyboard = notification_keyboard(campaign.product_id)
    media = campaign_media(campaign.id)
    if media is None:
        return await campaign_bot.send_message(chat_id, text, reply_markup=keyboard)
    kind, path = media
    send = campaign_bot.send_photo if kind == "photo" else campaign_bot.send_video
    file = file_ids.get(campaign.id) or FSInputFile(path)
    if len(text) <= CAPTION_LIMIT:
        sent = await send(chat_id, file, caption=text, reply_markup=keyboard)
        file_message = sent
    else:
        file_message = await send(chat_id, file)
        sent = await campaign_bot.send_message(chat_id, text, reply_markup=keyboard)
    uploaded = file_message.photo[-1] if kind == "photo" else file_message.video
    if uploaded is not None:
        file_ids[campaign.id] = uploaded.file_id  # later customers: no re-upload
    return sent


async def queue_campaign(
    session: AsyncSession,
    *,
    store_id: uuid.UUID,
    bot_instance_id: uuid.UUID | None,
    audience: NotificationAudience,
    message: str,
    created_by: str,
    telegram_user_id: int | None = None,
    product_id: uuid.UUID | None = None,
) -> NotificationCampaign:
    if product_id is not None:
        bot_instance = await session.get(BotInstance, bot_instance_id)
        product = await session.get(Product, product_id)
        category = await session.get(Category, product.category_id) if product else None
        if (
            bot_instance is None
            or product is None
            or category is None
            or not category.is_active
            or bot_instance.store_id != store_id
            or product.store_id != store_id
            or product.partner_id != bot_instance.partner_id
            or product.status != ProductStatus.ACTIVE
            or not product.is_available
            or await is_hidden_on_bot(session, product.id, bot_instance_id)
        ):
            raise ValueError("Sản phẩm không còn bán trên bot đã chọn")
    configuration = await session.scalar(
        select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot_instance_id)
    )
    if configuration is not None and not configuration.customer_notifications_enabled:
        raise ValueError("Bot này đang tắt chức năng gửi thông báo tới khách")
    user_query = (
        select(User)
        .where(
            User.store_id == store_id,
            User.status == UserStatus.ACTIVE,
            User.notification_enabled.is_(True),
        )
        .join(BotSubscriber, BotSubscriber.user_id == User.id)
        .where(
            BotSubscriber.bot_instance_id == bot_instance_id,
            BotSubscriber.notification_enabled.is_(True),
        )
    )
    if audience == NotificationAudience.BUYERS:
        user_query = user_query.where(
            select(Order.id)
            .where(
                Order.user_id == User.id,
                Order.status.in_((OrderStatus.PAID, OrderStatus.FULFILLED)),
            )
            .exists()
        )
    elif audience == NotificationAudience.USER:
        if telegram_user_id is None:
            raise ValueError("Cần nhập Telegram User ID của khách nhận thông báo")
        user_query = user_query.where(User.telegram_user_id == telegram_user_id)

    users = list(await session.scalars(user_query.order_by(User.created_at)))
    if not users:
        raise ValueError("Không có khách phù hợp hoặc khách đã tắt nhận thông báo")

    campaign = NotificationCampaign(
        store_id=store_id,
        bot_instance_id=bot_instance_id,
        product_id=product_id,
        audience=audience,
        message=message.strip(),
        created_by=created_by,
        status=NotificationCampaignStatus.QUEUED,
        target_count=len(users),
    )
    session.add(campaign)
    await session.flush()
    session.add_all(
        [
            NotificationDelivery(
                campaign_id=campaign.id,
                user_id=user.id,
                status=NotificationDeliveryStatus.PENDING,
            )
            for user in users
        ]
    )
    await session.flush()
    return campaign


async def queue_stock_added_notifications(
    session: AsyncSession,
    *,
    product: Product,
    added_count: int,
    created_by: str,
    is_new_product: bool = False,
) -> int:
    """Queue one announcement per eligible bot for new stock or a new sellable product."""
    if (
        added_count <= 0
        or product.store_id is None
        or product.status != ProductStatus.ACTIVE
        or not product.is_available
    ):
        return 0
    category = await session.get(Category, product.category_id)
    if category is None or not category.is_active:
        return 0
    total_stock = await get_stock_count(session, product.id)
    icon = product.icon_emoji or "💎"
    price = f"{product.price_vnd:,}".replace(",", ".")
    message = (
        ("🆕 Sản phẩm mới đã lên kệ!\n" if is_new_product else "📣 Thông báo lên hàng mới!\n")
        + f"{icon} {product.name}\n"
        + f"💰 Giá: {price}đ\n"
        + (f"➕ Mới thêm kho: {added_count}\n"
           if product.product_type == ProductType.AUTO_STOCK else "")
        + ("✅ Có thể đặt hàng" if product.product_type in (ProductType.MANUAL_SERVICE, ProductType.API_ACCOUNT)
           else f"✅ Tồn kho: {total_stock}")
    )
    bots = list(
        await session.scalars(
            select(BotInstance).where(
                BotInstance.store_id == product.store_id,
                BotInstance.partner_id == product.partner_id
                if product.partner_id is not None
                else BotInstance.partner_id.is_(None),
                BotInstance.is_enabled.is_(True),
                BotInstance.approval_status == BotApprovalStatus.APPROVED,
            )
        )
    )
    queued = 0
    for bot in bots:
        if await is_hidden_on_bot(session, product.id, bot.id):
            continue
        configuration = await session.scalar(
            select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id)
        )
        if configuration is not None and not configuration.customer_notifications_enabled:
            continue
        has_recipient = await session.scalar(
            select(BotSubscriber.id)
            .join(User, User.id == BotSubscriber.user_id)
            .where(
                BotSubscriber.bot_instance_id == bot.id,
                BotSubscriber.notification_enabled.is_(True),
                User.store_id == product.store_id,
                User.status == UserStatus.ACTIVE,
                User.notification_enabled.is_(True),
            )
            .limit(1)
        )
        if has_recipient is None:
            continue
        await queue_campaign(
            session,
            store_id=product.store_id,
            bot_instance_id=bot.id,
            audience=NotificationAudience.ALL,
            product_id=product.id,
            message=message,
            created_by=created_by,
        )
        queued += 1
    return queued


async def announce_new_product_if_ready(
    session: AsyncSession, *, product: Product, created_by: str
) -> bool:
    """Announce a new product once, when a customer can actually place an order."""
    if (
        product.first_published_at is not None
        or product.status != ProductStatus.ACTIVE
        or not product.is_available
    ):
        return False
    category = await session.get(Category, product.category_id)
    if category is None or not category.is_active:
        return False
    available = (
        await get_stock_count(session, product.id)
        if product.product_type == ProductType.AUTO_STOCK else 1
    )
    if available < 1:
        return False
    await queue_stock_added_notifications(
        session, product=product, added_count=available,
        created_by=created_by, is_new_product=True,
    )
    product.first_published_at = datetime.now(UTC)
    return True


async def deliver_notification_batch(bot: Bot | None = None, batch_size: int = 20) -> int:
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(
                    NotificationDelivery,
                    NotificationCampaign,
                    User,
                    BotSubscriber,
                    BotInstance,
                )
                .join(
                    NotificationCampaign,
                    NotificationCampaign.id == NotificationDelivery.campaign_id,
                )
                .join(User, User.id == NotificationDelivery.user_id)
                .join(
                    BotSubscriber,
                    (BotSubscriber.user_id == User.id)
                    & (BotSubscriber.bot_instance_id == NotificationCampaign.bot_instance_id),
                )
                .join(
                    BotInstance,
                    BotInstance.id == NotificationCampaign.bot_instance_id,
                )
                .where(NotificationDelivery.status == NotificationDeliveryStatus.PENDING)
                .order_by(NotificationDelivery.created_at)
                .limit(batch_size)
            )
        ).all()
        for delivery, campaign, _user, _subscriber, _bot_instance in rows:
            delivery.status = NotificationDeliveryStatus.SENDING
            delivery.attempts += 1
            campaign.status = NotificationCampaignStatus.SENDING
        await session.commit()

    touched_campaigns: set[uuid.UUID] = set()
    bot_cache: dict[uuid.UUID, Bot] = {}
    for delivery, campaign, user, subscriber, bot_instance in rows:
        blocked = False
        touched_campaigns.add(campaign.id)
        if (
            not user.notification_enabled
            or not subscriber.notification_enabled
            or user.status != UserStatus.ACTIVE
            or not bot_instance.is_enabled
        ):
            final_status = NotificationDeliveryStatus.SKIPPED
            sent_message_id = None
            last_error = "Khách đã tắt thông báo hoặc tài khoản không hoạt động"
        else:
            try:
                campaign_bot = bot_cache.get(bot_instance.id)
                if campaign_bot is None:
                    if bot_instance.token_encrypted:
                        campaign_bot = Bot(
                            token=decrypt_secret(bot_instance.token_encrypted),
                            default=DefaultBotProperties(parse_mode="HTML"),
                        )
                        bot_cache[bot_instance.id] = campaign_bot
                    elif bot_instance.is_default:
                        campaign_bot = bot
                    else:
                        raise RuntimeError("Bot gửi thông báo chưa có token")
                if campaign_bot is None:
                    raise RuntimeError("Bot gửi thông báo chưa có token")
                sent = await send_campaign_message(
                    campaign_bot, subscriber.telegram_chat_id, campaign, FILE_IDS
                )
                final_status = NotificationDeliveryStatus.SENT
                sent_message_id = sent.message_id
                last_error = None
            except TelegramForbiddenError as exc:
                # Khách chặn bot hoặc xoá tài khoản: thử lại cũng vô ích, ngừng gửi hẳn.
                # Khách quay lại dùng bot thì upsert_bot_subscriber bật lại.
                blocked = True
                final_status = NotificationDeliveryStatus.FAILED
                sent_message_id = None
                last_error = str(exc)[:500]
            except Exception as exc:
                final_status = (
                    NotificationDeliveryStatus.FAILED
                    if delivery.attempts >= 3
                    else NotificationDeliveryStatus.PENDING
                )
                sent_message_id = None
                last_error = str(exc)[:500]
                logger.warning("Gửi thông báo cho user %s thất bại", user.telegram_user_id)

        async with SessionLocal() as session:
            stored = await session.get(NotificationDelivery, delivery.id)
            if stored is not None:
                stored.status = final_status
                stored.telegram_message_id = sent_message_id
                stored.last_error = last_error
                if final_status == NotificationDeliveryStatus.SENT:
                    stored.sent_at = datetime.now(UTC)
                if blocked:
                    stored_subscriber = await session.get(BotSubscriber, subscriber.id)
                    if stored_subscriber is not None:
                        stored_subscriber.notification_enabled = False
                await session.commit()

    for managed_bot in bot_cache.values():
        await managed_bot.session.close()

    for campaign_id in touched_campaigns:
        async with SessionLocal() as session:
            campaign = await session.get(NotificationCampaign, campaign_id)
            if campaign is None:
                continue
            counts = dict(
                (
                    await session.execute(
                        select(NotificationDelivery.status, func.count(NotificationDelivery.id))
                        .where(NotificationDelivery.campaign_id == campaign_id)
                        .group_by(NotificationDelivery.status)
                    )
                ).all()
            )
            campaign.sent_count = counts.get(NotificationDeliveryStatus.SENT, 0)
            campaign.failed_count = counts.get(NotificationDeliveryStatus.FAILED, 0)
            unfinished = counts.get(NotificationDeliveryStatus.PENDING, 0) + counts.get(
                NotificationDeliveryStatus.SENDING, 0
            )
            if unfinished == 0:
                campaign.status = (
                    NotificationCampaignStatus.COMPLETED
                    if campaign.failed_count == 0
                    else NotificationCampaignStatus.PARTIAL
                    if campaign.sent_count > 0
                    else NotificationCampaignStatus.FAILED
                )
                campaign.completed_at = datetime.now(UTC)
                media = campaign_media(campaign_id)
                if media is not None:  # sent to everyone: the upload is no longer needed
                    media[1].unlink(missing_ok=True)
                FILE_IDS.pop(campaign_id, None)
            await session.commit()
    return len(rows)


async def run_notification_worker(bot: Bot | None = None) -> None:
    while running():
        try:
            await deliver_notification_batch(bot)
        except Exception:
            logger.exception("Tác vụ gửi thông báo khách hàng gặp lỗi")
        await pause(5)
