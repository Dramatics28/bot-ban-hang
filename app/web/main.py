import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.web.touch_icon import router as touch_icon_router
from app.services.admin_auth import SESSION_SECONDS, create_session_token, read_session_token
from app.db.session import get_session
from app.services.admin_overview import load_admin_badges
from app.services.heartbeat import run_external_heartbeat
from app.web.admin import router as admin_router
from app.web.moi import router as moi_router
from app.web.partner import router as partner_router
from app.web.staff import router as staff_router
from app.web.suppliers import router as supplier_router
from app.web.warranty import router as warranty_router
from app.web.webhooks import router as webhook_router
from app.web.customer_api import router as customer_api_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    settings.validate_production_secrets()
    heartbeat_task: asyncio.Task[None] | None = None
    if settings.healthchecks_ping_url:
        heartbeat_task = asyncio.create_task(
            run_external_heartbeat(
                settings.healthchecks_ping_url,
                settings.healthchecks_interval_seconds,
            )
        )
    try:
        yield
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Telegram Sales Bot",
    version="0.1.0",
    lifespan=lifespan,
    # Không công khai sơ đồ API: /docs, /redoc, /openapi.json tắt hẳn.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(load_admin_badges)],  # sidebar numbers for admin pages
)


@app.middleware("http")
async def renew_admin_session(request: Request, call_next):
    """Gia hạn trượt: mỗi lần dùng có phiên hợp lệ thì cấp lại token + cookie (tối đa 90 ngày từ lúc đăng nhập)."""
    response = await call_next(request)
    identity = read_session_token(request.cookies.get("admin_session", ""))
    if identity is not None and "admin_session" not in response.headers.get("set-cookie", ""):
        response.set_cookie(
            "admin_session",
            create_session_token(identity),
            httponly=True,
            secure=get_settings().is_production,
            samesite="strict",
            max_age=SESSION_SECONDS,
        )
    return response


app.include_router(touch_icon_router)
app.include_router(admin_router)
app.include_router(moi_router)
app.include_router(supplier_router)
app.include_router(warranty_router)
app.include_router(partner_router)
app.include_router(staff_router)
app.include_router(webhook_router)
app.include_router(customer_api_router)


@app.get("/", include_in_schema=False)
async def home() -> RedirectResponse:
    return RedirectResponse("/admin", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/health")
async def health(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, str]:
    await session.execute(text("SELECT 1"))
    return {"status": "ok", "payments": "webhook"}
