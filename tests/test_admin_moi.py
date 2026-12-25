"""Đồ dùng chung cho test web quản trị mới và API đại lý: DB SQLite trong RAM, client HTTP.

`maker` (fixture) tạo DB mới cho mỗi test; `client()` đăng nhập sẵn chủ cửa hàng, `client(None)`
là khách lạ (API đại lý). CSRF vẫn kiểm thật: lấy mã bằng `csrf_of(html)`.
"""

import re
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401  (đăng ký mọi bảng)
from app.db.base import Base
from app.db.session import get_session
from app.models.organization import AdminRole
from app.services.admin_auth import SessionIdentity
from app.web.main import app as web_app
from app.web.moi.core import owner

ME = SessionIdentity(role=AdminRole.OWNER, username="chu")
_current: dict = {}


@pytest.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _current["maker"] = async_sessionmaker(engine, expire_on_commit=False)
    yield _current["maker"]
    _current.clear()
    await engine.dispose()


@asynccontextmanager
async def client(identity: SessionIdentity | None = ME):
    session_maker = _current.get("maker")

    async def session_override():
        async with session_maker() as s:
            yield s

    if session_maker is not None:
        web_app.dependency_overrides[get_session] = session_override
    if identity is not None:
        web_app.dependency_overrides[owner] = lambda: identity
    try:
        async with AsyncClient(transport=ASGITransport(app=web_app), base_url="https://test") as c:
            yield c
    finally:
        web_app.dependency_overrides.clear()


def csrf_of(page: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', page) or re.search(
        r'value="([^"]+)" name="csrf"', page
    )
    assert match, "không thấy mã csrf trong trang"
    return match.group(1)
