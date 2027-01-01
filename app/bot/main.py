import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

from app import ext
from app.bot.handlers import router
from app.bot.partner_link import router as partner_link_router
from app.bot.rate_limit import TelegramRateLimitMiddleware
from app.db.session import SessionLocal
from app.models.organization import BotInstance
from app.services.bot_commands import configure_bot_commands
from app.services.bot_config import get_bot_configuration, get_effective_bot_token
from app.services.bot_heartbeat import run_bot_heartbeat
from app.services.deliveries import run_delivery_worker
from app.services.expiry import run_expiry_worker, stop_worker
from app.services.external_accounts import run_account_worker
from app.services.notifications import run_notification_worker
from app.services.supplier_orders import run_supplier_worker
from app.services.warranty import run_warranty_worker


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    ext.kinds()  # phần riêng thiếu hoặc lỗi thì dừng ngay, chưa nhận đơn nào
    bot_token = ""
    configuration = None
    while not bot_token:
        async with SessionLocal() as session:
            bot_token = await get_effective_bot_token(session)
            configuration = await get_bot_configuration(session)
            instance = (
                await session.get(BotInstance, configuration.bot_instance_id)
                if configuration and configuration.bot_instance_id
                else None
            )
        if not bot_token:
            logging.info("Bot chưa có token; sẽ kiểm tra lại sau 3 giây.")
            await asyncio.sleep(3)
    bot = Bot(
        token=bot_token,
        default=DefaultBotProperties(parse_mode="HTML"),
    )
    try:
        await configure_bot_commands(
            bot,
            language=instance.language if instance else "auto",
            profile_description=configuration.profile_description if configuration else "",
            profile_description_en=(configuration.profile_description_en if configuration else ""),
            profile_short_description=(
                configuration.profile_short_description if configuration else ""
            ),
            profile_short_description_en=(
                configuration.profile_short_description_en if configuration else ""
            ),
        )
    except Exception:
        logging.exception("Không thể đồng bộ menu hoặc mô tả bot; vẫn tiếp tục chạy bot.")
    dispatcher = Dispatcher()
    rate_limiter = TelegramRateLimitMiddleware()
    dispatcher.message.outer_middleware(rate_limiter)
    dispatcher.callback_query.outer_middleware(rate_limiter)
    dispatcher.include_router(partner_link_router)  # trước router chính: nhận /start lk_…
    dispatcher.include_router(router)
    expiry_task = asyncio.create_task(run_expiry_worker(bot))
    delivery_task = asyncio.create_task(run_delivery_worker(bot))
    account_task = asyncio.create_task(run_account_worker())
    notification_task = asyncio.create_task(run_notification_worker(bot))
    supplier_task = asyncio.create_task(run_supplier_worker())
    warranty_task = asyncio.create_task(run_warranty_worker())
    heartbeat_task = asyncio.create_task(run_bot_heartbeat(bot.id))
    try:
        await dispatcher.start_polling(bot)
    finally:
        await stop_worker(expiry_task)
        await stop_worker(delivery_task)
        await stop_worker(account_task)
        await stop_worker(notification_task)
        await stop_worker(supplier_task)
        await stop_worker(warranty_task)
        await stop_worker(heartbeat_task)


if __name__ == "__main__":
    asyncio.run(main())
