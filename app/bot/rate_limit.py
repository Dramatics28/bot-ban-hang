import asyncio
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject


class TelegramRateLimitMiddleware(BaseMiddleware):
    """Small in-process limiter that rejects abusive Telegram button traffic early."""

    def __init__(self) -> None:
        self._events: dict[tuple[int, int, str], deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def _allow(
        self,
        *,
        bot_id: int,
        user_id: int,
        bucket: str,
        limit: int,
        window_seconds: int,
    ) -> bool:
        now = time.monotonic()
        key = (bot_id, user_id, bucket)
        async with self._lock:
            events = self._events[key]
            cutoff = now - window_seconds
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= limit:
                return False
            events.append(now)
            if len(self._events) > 10_000:
                stale_keys = [
                    stored_key
                    for stored_key, stored_events in self._events.items()
                    if not stored_events or stored_events[-1] < now - 3600
                ]
                for stale_key in stale_keys:
                    self._events.pop(stale_key, None)
            return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        telegram_user = getattr(event, "from_user", None)
        bot = data.get("bot")
        if telegram_user is None or bot is None:
            return await handler(event, data)

        rules: list[tuple[str, int, int]] = [("all", 30, 60)]
        if isinstance(event, Message) and (event.text or "").startswith("/start"):
            rules.append(("start", 3, 10))
        if isinstance(event, CallbackQuery) and (event.data or "").startswith("buy:"):
            rules.extend((("create_order_burst", 1, 5), ("create_order_hour", 10, 3600)))

        allowed = True
        for bucket, limit, window in rules:
            if not await self._allow(
                bot_id=bot.id,
                user_id=telegram_user.id,
                bucket=bucket,
                limit=limit,
                window_seconds=window,
            ):
                allowed = False
                break
        if allowed:
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer("Bạn thao tác quá nhanh. Vui lòng thử lại sau.", show_alert=True)
        return None
