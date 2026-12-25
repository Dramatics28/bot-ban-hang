import asyncio
import logging

import httpx

logger = logging.getLogger(__name__)


async def run_external_heartbeat(ping_url: str, interval_seconds: int) -> None:
    """Tell an external monitor that the home server is still reachable."""
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            try:
                response = await client.get(ping_url)
                response.raise_for_status()
            except asyncio.CancelledError:
                raise
            except httpx.HTTPError:
                logger.exception("Could not send the external availability heartbeat")
            await asyncio.sleep(interval_seconds)
