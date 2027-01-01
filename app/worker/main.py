import asyncio
import logging

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties

from app import ext
from app.db.session import SessionLocal
from app.services.bot_config import get_effective_bot_token
from app.services.deliveries import run_delivery_worker
from app.services.external_accounts import run_account_worker
from app.services.expiry import run_expiry_worker, stop_worker
from app.services.notifications import run_notification_worker
from app.services.supplier_orders import run_supplier_worker
from app.services.usdt_pay import run_usdt_worker
from app.services.warranty import run_warranty_worker


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    ext.kinds()  # phần riêng thiếu hoặc lỗi thì dừng ngay, chưa nhận đơn nào
    async with SessionLocal() as session:
        fallback_token = await get_effective_bot_token(session)
    fallback_bot = (
        Bot(
            token=fallback_token,
            default=DefaultBotProperties(parse_mode="HTML"),
        )
        if fallback_token
        else None
    )
    tasks = [
        asyncio.create_task(run_expiry_worker(fallback_bot)),
        asyncio.create_task(run_delivery_worker(fallback_bot)),
        asyncio.create_task(run_account_worker()),
        asyncio.create_task(run_notification_worker(fallback_bot)),
        asyncio.create_task(run_supplier_worker()),
        asyncio.create_task(run_usdt_worker()),
        asyncio.create_task(run_warranty_worker()),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            await stop_worker(task)
        if fallback_bot is not None:
            await fallback_bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
