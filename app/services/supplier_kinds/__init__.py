"""Các kiểu API nguồn hàng, mỗi file một kiểu. Không có địa chỉ mặc định: người dùng tự nhập.

Mọi client có cùng các hàm: balance, products, create_order. Lỗi mua hàng đi kèm status_code:
402 = ví thiếu tiền, 409 = hết hàng, 400/404/422 = từ chối (đều là chưa trừ tiền); None = không rõ,
đơn dừng lại chờ admin kiểm tra, bot không tự mua lần hai.
"""

import re

from app.services.supplier_api import SupplierAPIError

KEY = re.compile(r"[\x21-\x7e]{8,256}")


def clean_source(api_key: str, base_url: str | None) -> str:
    """Kiểm tra khoá, trả địa chỉ nguồn không có dấu / ở cuối."""
    if not KEY.fullmatch(api_key):
        raise SupplierAPIError("Khoá API không đúng định dạng")
    if not base_url:
        raise SupplierAPIError("Nguồn chưa có địa chỉ API, hãy nhập ở trang Nguồn API")
    return base_url.rstrip("/")
