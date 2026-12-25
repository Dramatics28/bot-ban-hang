"""Biểu tượng trang (favicon, icon iPhone) cho cả web cũ và web mới.

Ảnh nằm ở app/web/moi/static (vẽ theo ô logo đầu trang web mới: nền xanh ngọc, máy bay giấy trắng).
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

router = APIRouter()
STATIC = Path(__file__).parent / "moi" / "static"
CACHE = {"Cache-Control": "public, max-age=86400"}


@router.get("/apple-touch-icon.png", include_in_schema=False)
async def apple_touch_icon() -> FileResponse:
    return FileResponse(STATIC / "apple-touch-icon.png", media_type="image/png", headers=CACHE)


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon", headers=CACHE)
