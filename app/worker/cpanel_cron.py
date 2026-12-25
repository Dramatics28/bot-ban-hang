"""cPanel runner: cron starts this every minute; a run lasts ~RUN_MINUTES and exits.

Shared hosting allows no always-on process and no Python web app, so this replaces both
the Docker `worker` service and the Telegram webhook: it long-polls Telegram for every bot
that had a webhook, feeding updates to the same dispatcher the webhook used, and runs the
same background workers. It also serves the web app on a private unix socket, which
app.cgi forwards to; between runs app.cgi handles the request itself (slower).

Run: flock -n ~/botapp/cron.lock ~/botapp/venv/bin/python -m app.worker.cpanel_cron
"""

import asyncio
import dataclasses
import json
import logging
import os
import time
from pathlib import Path

import uvicorn
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.fsm.storage.base import StorageKey
from sqlalchemy import select

from app.core.security import decrypt_secret
from app.db.session import SessionLocal
from app.models.organization import BotInstance
from app.services.bot_config import get_effective_bot_token
from app.services.bot_heartbeat import record_heartbeat
from app.services.deliveries import run_delivery_worker
from app.services.expiry import run_expiry_worker, stop_worker
from app.services.external_accounts import run_account_worker
from app.services.notifications import run_notification_worker
from app.services.run_window import pause, running, set_run_window
from app.services.supplier_orders import run_supplier_worker
from app.services.usdt_pay import run_usdt_worker
from app.services.warranty import run_warranty_worker
from app.web.main import app as web_app
from app.web.webhooks import telegram_dispatcher

RUN_MINUTES = 10
BEAT_SECONDS = 30  # web coi bot "đang chạy" nếu có nhịp trong 75 giây (HEARTBEAT_FRESH)
# Must match SOCKET in deploy/cpanel/app.cgi.
# Its folder is private (0700) because uvicorn makes the socket itself 0666.
WEB_SOCKET = Path.home() / "botapp" / "run" / "web.sock"
FSM_FILE = WEB_SOCKET.parent / "fsm-state.json"
logger = logging.getLogger("cpanel_cron")


def restore_fsm_state() -> None:
    """Conversation state ("waiting for quantity"…) lives in the dispatcher's MemoryStorage,
    which a new run starts empty: reload what the previous run saved, so a customer in the
    middle of a purchase is not silently reset every RUN_MINUTES."""
    try:
        saved = json.loads(FSM_FILE.read_text())
        records = telegram_dispatcher.storage.storage
        for item in saved:
            record = records[StorageKey(**item["key"])]
            record.state, record.data = item["state"], item["data"]
    except FileNotFoundError:
        pass
    except Exception:  # unreadable file or changed aiogram fields: start fresh, as before
        logger.exception("Không nạp được trạng thái hội thoại đã lưu")


def save_fsm_state() -> None:
    # shortcut: saved only on a normal end of run; a killed run loses in-progress
    # conversations (customers resend /start). Save periodically if that ever matters.
    try:
        saved = [
            {"key": dataclasses.asdict(key), "state": record.state, "data": record.data}
            for key, record in telegram_dispatcher.storage.storage.items()
            if record.state is not None or record.data
        ]
        FSM_FILE.parent.mkdir(mode=0o700, exist_ok=True)
        temporary = FSM_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(saved))
        temporary.replace(FSM_FILE)
    except Exception:
        logger.exception("Không lưu được trạng thái hội thoại")


def window_seconds(now: float | None = None) -> float:
    """End ~3 s before the cron tick RUN_MINUTES from now, so the next run (cron fires every
    minute; flock skips ticks while this one runs) starts right after: ~7 s gap per run."""
    now = time.time() if now is None else now
    return (now // 60 + RUN_MINUTES) * 60 - 3 - now


async def serve_web(deadline_seconds: float) -> None:
    try:
        WEB_SOCKET.parent.mkdir(mode=0o700, exist_ok=True)
        # A killed run leaves its socket behind; flock means no other runner owns it.
        WEB_SOCKET.unlink(missing_ok=True)
        config = uvicorn.Config(
            web_app, uds=str(WEB_SOCKET), lifespan="off", log_level="warning",
            access_log=False, timeout_graceful_shutdown=20,
        )
        server = uvicorn.Server(config)
        # At the deadline stop accepting; in-flight requests finish, then serve() returns.
        asyncio.get_running_loop().call_later(
            deadline_seconds, setattr, server, "should_exit", True
        )
        await server.serve()
    except (Exception, SystemExit):  # uvicorn calls sys.exit when it cannot bind
        # app.cgi falls back to handling requests itself, so the bot keeps working.
        logger.exception("Không mở được web nội bộ; app.cgi sẽ tự xử lý (chậm hơn)")
    finally:
        WEB_SOCKET.unlink(missing_ok=True)


async def poll_bot(bot: Bot, deadline_seconds: float) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + deadline_seconds
    info = await bot.get_webhook_info()
    if info.url:
        # Telegram refuses getUpdates while a webhook is set.
        await bot.delete_webhook(drop_pending_updates=False)
    offset: int | None = None
    handlers: set[asyncio.Task] = set()
    beat = -BEAT_SECONDS
    while running():
        timeout = int(min(10, end - loop.time()))
        if timeout < 1:
            break
        try:
            updates = await bot.get_updates(offset=offset, timeout=timeout)
        except TelegramRetryAfter as exc:
            # Keep polling (same offset, so nothing is lost or handled twice) instead of
            # going deaf until the next run, up to RUN_MINUTES away.
            logger.warning("Telegram yêu cầu chờ %ss khi nhận tin", exc.retry_after)
            await pause(exc.retry_after)
            continue
        except (TelegramNetworkError, TelegramServerError) as exc:
            logger.warning("Lỗi tạm thời khi nhận tin Telegram, thử lại: %s", exc)
            await pause(3)
            continue
        if loop.time() - beat >= BEAT_SECONDS:
            # Nhịp "bot đang chạy" cho trang quản trị (web cũ + web mới đọc cột này).
            beat = loop.time()
            await record_heartbeat(bot.id)
        for update in updates:
            offset = update.update_id + 1
            task = asyncio.create_task(telegram_dispatcher.feed_update(bot, update))
            handlers.add(task)
            task.add_done_callback(handlers.discard)
    if handlers:
        await asyncio.gather(*handlers, return_exceptions=True)
    if offset is not None:
        # Confirm what this run handled, so the next run does not receive it again.
        for attempt in range(3):
            try:
                await bot.get_updates(offset=offset, timeout=0, limit=1)
                break
            except (TelegramRetryAfter, TelegramNetworkError, TelegramServerError):
                if attempt == 2:
                    raise
                await asyncio.sleep(2)


async def poll_safely(bot: Bot, deadline_seconds: float) -> None:
    try:
        await poll_bot(bot, deadline_seconds)
    except Exception:
        logger.exception("Không nhận được tin Telegram cho bot %s", bot.id)


async def main() -> None:
    # Runs 1440 times a day: log only problems so cron.log stays small.
    logging.basicConfig(level=logging.WARNING)
    if os.environ.get("CPANEL_RUNNER", "").lower() != "on":
        # Safety switch: only the live install runs this, never a test copy that would
        # take over production bots or repeat deliveries from a copied database.
        logger.warning("CPANEL_RUNNER chưa bật (=on); không chạy.")
        return
    window = window_seconds()
    set_run_window(window)
    async with SessionLocal() as session:
        fallback_token = await get_effective_bot_token(session)
        instances = list(
            await session.scalars(
                select(BotInstance).where(
                    BotInstance.is_enabled.is_(True),
                    BotInstance.token_encrypted.is_not(None),
                    BotInstance.webhook_secret_encrypted.is_not(None),
                )
            )
        )
    properties = DefaultBotProperties(parse_mode="HTML")
    fallback_bot = Bot(token=fallback_token, default=properties) if fallback_token else None
    bots = []
    for instance in instances:
        bot = Bot(token=decrypt_secret(instance.token_encrypted), default=properties)
        if instance.telegram_bot_id and bot.id != instance.telegram_bot_id:
            logger.error("Token không thuộc bot đã cấu hình: %s", instance.id)
            await bot.session.close()
            continue
        bots.append(bot)
    restore_fsm_state()  # before polling, so the first updates see the customer's state
    workers = [
        asyncio.create_task(run_expiry_worker(fallback_bot)),
        asyncio.create_task(run_delivery_worker(fallback_bot)),
        asyncio.create_task(run_account_worker()),
        asyncio.create_task(run_notification_worker(fallback_bot)),
        asyncio.create_task(run_supplier_worker()),
        asyncio.create_task(run_warranty_worker()),
        asyncio.create_task(run_usdt_worker()),
    ]
    try:
        await asyncio.gather(
            serve_web(window), *(poll_safely(bot, window) for bot in bots), *workers
        )
    finally:
        save_fsm_state()  # polling has finished: no more state changes in this run
        for task in workers:
            await stop_worker(task)
        for bot in bots:
            await bot.session.close()
        if fallback_bot is not None:
            await fallback_bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
