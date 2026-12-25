"""Lets the background loops stop on their own after a time window.

On cPanel there is no always-on process: cron starts the runner every minute and the
loops must finish cleanly before the next run. With no window set (Docker, Raspberry)
the loops run forever exactly as before.
"""

import asyncio
import time

_deadline: float | None = None


def set_run_window(seconds: float) -> None:
    global _deadline
    _deadline = time.monotonic() + seconds


def running() -> bool:
    return _deadline is None or time.monotonic() < _deadline


def windowed() -> bool:
    return _deadline is not None


async def pause(seconds: float) -> None:
    """Sleep between rounds, but never past the end of the window."""
    if _deadline is not None:
        seconds = max(0.0, min(seconds, _deadline - time.monotonic()))
    await asyncio.sleep(seconds)
