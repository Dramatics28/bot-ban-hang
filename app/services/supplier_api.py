"""Nguồn hàng "API tùy chỉnh": client chung cho mọi nguồn nói đúng giao thức dưới đây.

Giao thức trùng với API đại lý của chính bot này (/api/docs), nên nối được ngay với một shop khác
chạy cùng phần mềm. Nguồn có API kiểu khác: viết thêm một client có cùng các hàm (balance,
products, create_order, order) rồi khai báo trong supplier_client() và PROVIDERS.

Địa chỉ nguồn (base_url) ví dụ https://shop-nguon.example/api/v1, khoá gửi ở header X-API-Key:
- GET  /me             -> {"balance_vnd": 500000}
- GET  /products       -> {"products": [{"id", "name", "price_vnd", "stock", "description"}]}
- POST /orders         <- {"product_id", "quantity", "client_ref"}
                       -> {"order": {"order_code", "status", "total_vnd", "accounts": [...]}}
- GET  /orders/{mã}    -> như POST /orders
status: "completed" (đã có accounts), "processing" (đang giao, bot hỏi lại), "refunded" /
"cancelled" (không mua được, đã trả tiền). client_ref trùng thì nguồn phải trả lại đơn cũ.
Lỗi: HTTP 402 = ví thiếu tiền, 409 = hết hàng, 400/404/422 = từ chối; cả ba nghĩa là CHƯA trừ tiền.
"""

import asyncio
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

NAME = "API tùy chỉnh"
ORDER_CODE = re.compile(r"[A-Za-z0-9_-]{1,64}")
POLL_SECONDS = 3
POLL_LIMIT_SECONDS = 80  # cộng lượt đặt hàng (60 giây) phải dưới 3 phút (STALE_CALL_AFTER)


class SupplierAPIError(ValueError):
    def __init__(
        self, message: str, status_code: int | None = None, order_code: str | None = None
    ):
        super().__init__(message)
        self.status_code = status_code
        self.order_code = order_code  # đơn đã tạo bên nguồn nhưng chưa rõ kết quả


@dataclass(frozen=True)
class RemoteProduct:
    product_id: int | str
    name: str
    price_vnd: int
    stock: int
    description: str = ""


@dataclass(frozen=True)
class RemoteOrder:
    code: str
    accounts: list[str]
    total_vnd: int
    status: str


class CustomApiClient:
    def __init__(
        self,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str | None = None,
    ):
        if not base_url:
            raise SupplierAPIError("Nguồn chưa có địa chỉ API, hãy nhập ở trang Nguồn API")
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"X-API-Key": api_key, "Accept": "application/json"},
            timeout=httpx.Timeout(20.0, connect=5.0),
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise SupplierAPIError("Không kết nối được nguồn") from exc
        messages = {
            400: "Nguồn từ chối: dữ liệu không hợp lệ",
            401: "Khoá API không hợp lệ hoặc đã bị thu hồi",
            402: "Ví ở nguồn không đủ số dư",
            403: "Nguồn không cho phép tài khoản này",
            404: "Không tìm thấy sản phẩm hoặc đơn ở nguồn",
            409: "Nguồn hết hàng hoặc tạm ngưng bán",
            422: "Nguồn từ chối: sản phẩm hoặc số lượng không hợp lệ",
            429: "Gọi nguồn quá nhanh",
        }
        if response.status_code >= 400:
            raise SupplierAPIError(
                messages.get(response.status_code, f"Nguồn báo lỗi HTTP {response.status_code}"),
                response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ") from exc
        if response.status_code >= 300 or not isinstance(data, dict):
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ")
        return data

    async def balance(self) -> int:
        try:
            balance = int((await self._request("GET", "me"))["balance_vnd"])
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, SupplierAPIError):
                raise
            raise SupplierAPIError("Không đọc được số dư ở nguồn") from exc
        return max(0, balance)

    async def products(self) -> list[RemoteProduct]:
        rows = (await self._request("GET", "products")).get("products")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách hàng của nguồn")
        result = []
        for row in rows:
            # chỉ hàng giao tự động: loại khác không trả tài khoản ngay trong đơn
            if not isinstance(row, dict) or row.get("type", "auto") != "auto":
                continue
            try:
                source_id = str(row["id"]).strip()
                name = str(row["name"]).strip()
                price, stock = int(row["price_vnd"]), int(row["stock"])
            except (KeyError, TypeError, ValueError):
                continue
            if source_id and len(source_id) <= 255 and name and price >= 0 and stock >= 0:
                stock = stock if row.get("available", True) else 0
                description = str(row.get("description") or "").strip()[:2000]
                result.append(RemoteProduct(source_id, name[:255], price, stock, description))
        return result

    async def create_order(
        self, product_id: str, shop_order_id: str, quantity: int = 1
    ) -> RemoteOrder:
        data = await self._request(
            "POST",
            "orders",
            json={
                "product_id": str(product_id), "quantity": quantity, "client_ref": shop_order_id,
            },
            timeout=httpx.Timeout(60.0, connect=5.0),
        )
        row = data.get("order")
        code = str(row.get("order_code") or "").strip() if isinstance(row, dict) else ""
        # Từ đây đơn đã được tạo bên nguồn: lỗi khi hỏi lại không có nghĩa là chưa mua.
        deadline = time.monotonic() + POLL_LIMIT_SECONDS
        while (
            isinstance(row, dict)
            and row.get("status") == "processing"
            and ORDER_CODE.fullmatch(code)
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(POLL_SECONDS)
            try:
                row = (await self._request("GET", f"orders/{quote(code)}")).get("order")
            except SupplierAPIError:
                continue
        try:
            return self._parse_order(row)
        except SupplierAPIError as exc:
            exc.order_code = code[:64] or None
            raise

    async def order(self, order_code: str) -> RemoteOrder:
        if not ORDER_CODE.fullmatch(order_code or ""):
            raise SupplierAPIError("Mã đơn bên nguồn không hợp lệ")
        return self._parse_order((await self._request("GET", f"orders/{order_code}")).get("order"))

    @staticmethod
    def _parse_order(row) -> RemoteOrder:
        if not isinstance(row, dict):
            raise SupplierAPIError("Không đọc được đơn bên nguồn")
        status = str(row.get("status") or "").lower()
        if status in ("refunded", "cancelled"):
            raise SupplierAPIError("Nguồn không giao được và đã hoàn tiền", 409)
        code = str(row.get("order_code") or "").strip()
        accounts = row.get("accounts")
        try:
            total = int(row["total_vnd"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SupplierAPIError("Đơn bên nguồn thiếu giá vốn") from exc
        if (
            status != "completed"
            or not ORDER_CODE.fullmatch(code)
            or total < 0
            or not isinstance(accounts, list)
            or not accounts
            or not all(isinstance(item, str) and item.strip() for item in accounts)
        ):
            raise SupplierAPIError("Đơn bên nguồn chưa có hàng để giao")
        return RemoteOrder(code, [item.strip() for item in accounts], total, status)
