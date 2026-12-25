"""Send queued bot announcements without starting unrelated workers."""

import asyncio
import logging

from app.services.notifications import run_notification_worker


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_notification_worker())
