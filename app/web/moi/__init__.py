"""Web quản trị (/admin-moi)."""

from fastapi import APIRouter

router = APIRouter(prefix="/admin-moi", include_in_schema=False)

from app.web.moi import (  # noqa: E402,F401  (đăng ký route)
    api_admin,
    avatar,
    bots,
    catalog,
    compare,
    ctv,
    customers,
    dang_ky,
    finance,
    images,
    notices,
    orders,
    overview,
    pages,
    payment_settings,
    products,
    refund,
    sources,
    staff,
    warranty,
)
