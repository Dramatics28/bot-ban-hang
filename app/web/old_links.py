"""Link của web quản trị cũ (/admin, gỡ 25/12/2026): dấu trang đã lưu mở thẳng trang tương ứng ở web mới."""

import re

from fastapi import APIRouter, Request, status
from fastapi.responses import RedirectResponse

from app.models.organization import AdminRole
from app.services.admin_auth import read_session_token

router = APIRouter(include_in_schema=False)
P = "/admin-moi"
UID = r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
# Thử từ trên xuống, khớp phần đầu đường dẫn (sau /admin/).
RULES = [
    (re.compile(pattern), target)
    for pattern, target in (
        (rf"orders/{UID}", "/don-hang/{}"),
        (r"(orders|manual-orders|sales)\b", "/don-hang"),
        (rf"customers/{UID}", "/khach-hang/{}"),
        (r"customers\b", "/khach-hang"),
        (r"customer-notifications\b", "/thong-bao/gui-khach"),
        (r"settings/notifications\b", "/thong-bao/cai-dat"),
        (r"notification(s|-center)\b", "/thong-bao"),
        (rf"products/{UID}/inventory", "/kho/{}"),
        (rf"products/{UID}", "/san-pham/{}"),
        (rf"categories/{UID}", "/danh-muc/{}"),
        (r"(products|catalog|categories)\b", "/san-pham"),
        (r"inventory/sold\b", "/kho/da-ban"),
        (r"inventory\b", "/kho"),
        (r"suppliers\b", "/nguon-api"),
        (rf"warranty/{UID}", "/bao-hanh/{}"),
        (r"warranty\b", "/bao-hanh"),
        (r"wallet-ledger\b", "/tai-chinh/vi"),
        (rf"payment-accounts/{UID}", "/tai-chinh/thanh-toan/{}"),
        (r"(settings/payments|payment-accounts)\b", "/tai-chinh/thanh-toan"),
        (r"(finance|transactions)\b", "/tai-chinh"),
        (rf"bots/{UID}", "/bot/{}"),
        (r"(bots|settings/bot|system)\b", "/bot"),
        (r"staff\b", "/nhan-vien"),
        (r"partners\b", "/ctv"),
        (r"maintenance\b", "/don-du-lieu"),
        (r"login\b", "/dang-nhap"),
    )
]


def new_path(old: str) -> str:
    for pattern, target in RULES:
        if match := pattern.match(old):
            return P + target.format(*match.groups())
    return P


@router.post("/admin/logout")
async def logout() -> RedirectResponse:
    """Nút Đăng xuất của trang nhân viên (/staff) và CTV (/partner)."""
    response = RedirectResponse(f"{P}/dang-nhap", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie("admin_session")
    return response


@router.get("/")
@router.get("/admin")
@router.get("/admin-cu")
@router.get("/admin/{path:path}")
async def old_page(request: Request, path: str = "") -> RedirectResponse:
    identity = read_session_token(request.cookies.get("admin_session", ""))
    home = {AdminRole.PARTNER: "/partner", AdminRole.STAFF: "/staff"}.get(
        identity.role if identity else None
    )
    return RedirectResponse(home or new_path(path), status_code=status.HTTP_303_SEE_OTHER)
