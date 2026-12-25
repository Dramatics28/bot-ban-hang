"""Kiểu E: khoá ở Authorization: Bearer, các lệnh /me, /products (chia trang), /orders.

Mỗi đơn kèm Idempotency-Key và expected_unit_price: gửi lại không mua thêm, nguồn tăng giá thì từ chối.
"""

import asyncio
import re

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
IDEMPOTENCY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{8,100}")
PAGE_LIMIT = 100
MAX_PAGES = 100
ATTEMPTS = 3
# tồn null = không giới hạn, hiện bằng số này
OPEN_STOCK = 999
BALANCE_FIELDS = ("balance", "balance_vnd", "balance_amount", "wallet_balance", "available_balance")
_sleep = asyncio.sleep  # replaced in tests

# Kiểu này gộp mọi lý do từ chối vào HTTP 409, phân loại lại theo mã lỗi
CONFLICT_STATUS = {
    "insufficient_balance": 402,
    "insufficient_stock": 409,
    "product_unavailable": 409,
    # price_changed, idempotency_conflict, mã lạ: None = chờ admin, không tự mua giá mới
}
MESSAGES = {
    "price_changed": "Giá nguồn đã đổi so với lần đồng bộ cuối, cần duyệt tay",
    "idempotency_conflict": "Mã đơn đã dùng với nội dung khác, cần kiểm tra tay",
    "insufficient_balance": "Ví nguồn không đủ số dư",
    "insufficient_stock": "Nguồn vừa hết hàng",
    "product_unavailable": "Sản phẩm nguồn đang không bán",
    "product_not_found": "Không tìm thấy sản phẩm nguồn",
    "invalid_api_key": "API key nguồn không hợp lệ hoặc đã bị đổi",
    "account_disabled": "Tài khoản nguồn đã bị khóa",
    "rate_limited": "Gọi nguồn quá nhanh",
}


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else error
    code = code if isinstance(code, str) and code else body.get("code")
    return code.strip()[:64] if isinstance(code, str) and code.strip() else None


class KindEClient:
    def __init__(
        self,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str | None = None,
    ):
        base_url = clean_source(api_key, base_url)
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=httpx.Timeout(20.0, connect=5.0),
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        """Safe to repeat: GETs, and the POST because it always carries its Idempotency-Key."""
        response = None
        wait = 1.0
        for attempt in range(ATTEMPTS):
            if attempt:
                await _sleep(wait)
            wait = 1.0 * (attempt + 1)
            try:
                response = await self._client.request(method, path, **kwargs)
            except httpx.HTTPError:
                response = None
                continue
            if response.status_code == 429:
                wait = min(_int(response.headers.get("Retry-After")) or 2, 10)
                continue
            if response.status_code >= 500:
                continue
            break
        if response is None:
            raise SupplierAPIError("Không kết nối được nguồn")
        if response.status_code >= 400:
            code = _error_code(response)
            status = response.status_code
            if status == 409:
                status = CONFLICT_STATUS.get(code)
            raise SupplierAPIError(
                MESSAGES.get(code) or f"Nguồn từ chối ({code or response.status_code})", status
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ") from exc
        if not isinstance(body, dict) or body.get("success") is not True:
            raise SupplierAPIError("Nguồn từ chối yêu cầu")
        return body

    async def balance(self) -> int:
        data = (await self._request("GET", "/me")).get("data")
        if not isinstance(data, dict):
            raise SupplierAPIError("Không đọc được số dư nguồn")
        for holder in (data, data.get("wallet"), data.get("account")):
            if isinstance(holder, dict):
                for field in BALANCE_FIELDS:
                    if (balance := _int(holder.get(field))) is not None:
                        return balance
        raise SupplierAPIError("Không đọc được số dư nguồn")

    async def products(self) -> list[RemoteProduct]:
        result: list[RemoteProduct] = []
        offset = 0
        for _ in range(MAX_PAGES):
            body = await self._request(
                "GET", "/products", params={"limit": PAGE_LIMIT, "offset": offset}
            )
            rows = body.get("data")
            if not isinstance(rows, list):
                raise SupplierAPIError("Không đọc được danh sách sản phẩm nguồn")
            result.extend(item for item in map(self._product, rows) if item)
            pagination = body.get("pagination")
            next_offset = _int(pagination.get("next_offset")) if isinstance(pagination, dict) else None
            if next_offset is None:
                return result
            if next_offset <= offset:  # a stuck cursor would loop forever
                raise SupplierAPIError("Nguồn phân trang không hợp lệ")
            offset = next_offset
        raise SupplierAPIError("Danh sách sản phẩm nguồn quá dài")

    @staticmethod
    def _product(row) -> RemoteProduct | None:
        if not isinstance(row, dict) or str(row.get("currency", "VND")).upper() != "VND":
            return None
        if str(row.get("delivery_mode", "stock")).lower() not in ("stock", "unlimited"):
            return None
        source_id = str(row.get("id", "")).strip()
        name = str(row.get("name") or "").strip()
        price = _int(row.get("price"))
        if row.get("stock") is None:
            stock = OPEN_STOCK
        else:
            stock = _int(row["stock"])
        if not ID_PATTERN.fullmatch(source_id) or not name or price is None or stock is None:
            return None
        if row.get("available") is False:
            stock = 0
        return RemoteProduct(
            source_id, name[:255], price, stock, str(row.get("description") or "").strip()[:2000]
        )

    async def create_order(
        self, product_id: str, shop_order_id: str, expected_price: int | None = None,
        quantity: int = 1,
    ) -> RemoteOrder:
        key = str(shop_order_id)
        if not IDEMPOTENCY_PATTERN.fullmatch(key):
            raise SupplierAPIError("Mã đơn không dùng được làm Idempotency-Key của nguồn")
        if not ID_PATTERN.fullmatch(str(product_id)):
            raise SupplierAPIError("Mã sản phẩm nguồn không hợp lệ")
        if _int(expected_price) is None:
            raise SupplierAPIError("Chưa có giá nguồn đã đồng bộ để đối chiếu")
        data = (
            await self._request(
                "POST",
                "/orders",
                headers={"Idempotency-Key": key},
                json={
                    "product_id": int(product_id) if str(product_id).isdigit() else str(product_id),
                    "quantity": quantity,
                    "expected_unit_price": int(expected_price),
                },
            )
        ).get("data")
        if not isinstance(data, dict):
            raise SupplierAPIError("Đơn nguồn không hợp lệ")
        delivery = data.get("delivery")
        code = str(data.get("order_id", "")).strip()
        total = _int(data.get("total_amount"))
        if (
            not ID_PATTERN.fullmatch(code)
            or total is None
            or str(data.get("currency", "VND")).upper() != "VND"
            or not isinstance(delivery, list)
            or not delivery
            or not all(isinstance(item, str) and item.strip() for item in delivery)
        ):
            raise SupplierAPIError("Đơn nguồn chưa có hàng để giao")
        return RemoteOrder(code, [item.strip() for item in delivery], total, "completed")
