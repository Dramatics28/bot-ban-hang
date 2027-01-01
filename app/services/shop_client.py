"""API riêng của CTV (provider_code CUSTOM): mọi shop nói đúng giao thức API đại lý /api/docs.

CTV nhập địa chỉ (vd. https://shop.example/api/v1) và khoá, gửi ở header X-API-Key:
- GET  /me             -> {"balance_vnd": 500000}
- GET  /products       -> {"products": [{"id", "name", "price_vnd", "stock", "description"}]}
- POST /orders         <- {"product_id", "quantity", "client_ref"}, header X-Expected-Price: giá mỗi
                          món đã đồng bộ (giá đã tăng thì API trả 400; API không biết thì bỏ qua)
                       -> {"order": {"order_code", "status", "total_vnd", "accounts": [...]}}
- GET  /orders/{mã}    -> như POST /orders
HTTP 402 = thiếu tiền, 409 = hết hàng, 400/401/403/404/422 = từ chối: đều là CHƯA trừ tiền.
Mọi câu báo ở đây CTV đọc được: chỉ nói về API của chính họ.
"""

import asyncio
import re
import time
from urllib.parse import quote

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.safe_http import SafeTransport, UnsafeAddress, check_url

CUSTOM = "CUSTOM"
ORDER_CODE = re.compile(r"[A-Za-z0-9_-]{1,64}")
POLL_SECONDS = 3
POLL_LIMIT_SECONDS = 80  # cộng lượt đặt hàng (60 giây) phải dưới 3 phút (STALE_CALL_AFTER)
MAX_PRODUCTS = 2000
MAX_PRICE = 1_000_000_000
MAX_STOCK = 1_000_000
MESSAGES = {
    400: "API từ chối: dữ liệu không hợp lệ",
    401: "Khoá API không hợp lệ hoặc đã bị thu hồi",
    402: "Ví ở API này không đủ số dư",
    403: "API không cho phép tài khoản này",
    404: "Không tìm thấy sản phẩm hoặc đơn",
    409: "Hết hàng hoặc tạm ngưng bán",
    422: "API từ chối: sản phẩm hoặc số lượng không hợp lệ",
    429: "Gọi API quá nhanh, thử lại sau",
}


class CustomApiClient:
    def __init__(
        self,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str | None = None,
    ):
        try:
            url = check_url(base_url or "")
        except UnsafeAddress as exc:
            raise SupplierAPIError(str(exc)) from exc
        self._client = httpx.AsyncClient(
            base_url=url + "/",
            headers={"X-API-Key": api_key, "Accept": "application/json"},
            follow_redirects=False,
            trust_env=False,
            transport=transport or SafeTransport(),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self._client.aclose()

    async def _request(self, method: str, path: str, seconds: float = 20, **kwargs) -> dict:
        try:
            # giới hạn cả lượt gọi: máy chủ nhỏ giọt từng byte không giữ được bot
            async with asyncio.timeout(seconds):
                response = await self._client.request(
                    method, path, timeout=httpx.Timeout(seconds, connect=5.0), **kwargs
                )
        except UnsafeAddress as exc:
            raise SupplierAPIError(str(exc)) from exc
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            raise SupplierAPIError("Không kết nối được API") from exc
        if response.status_code >= 400:
            raise SupplierAPIError(
                MESSAGES.get(response.status_code, f"API báo lỗi HTTP {response.status_code}"),
                response.status_code,
                price_changed=response.status_code == 400 and b'"price_changed"' in response.content,
            )
        try:
            data = response.json()
        except (ValueError, RecursionError) as exc:
            raise SupplierAPIError("API trả dữ liệu không đúng dạng") from exc
        if response.status_code >= 300 or not isinstance(data, dict):
            raise SupplierAPIError("API trả dữ liệu không đúng dạng")
        return data

    async def balance(self) -> int:
        value = (await self._request("GET", "me")).get("balance_vnd")
        try:
            return min(max(0, int(value)), 10**12)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SupplierAPIError("Không đọc được số dư (balance_vnd) từ API") from exc

    async def products(self) -> list[RemoteProduct]:
        rows = (await self._request("GET", "products")).get("products")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách hàng (products) từ API")
        result, seen = [], set()
        for row in rows:
            # chỉ hàng giao tự động: loại khác không trả tài khoản ngay trong đơn
            if not isinstance(row, dict) or row.get("type", "auto") != "auto":
                continue
            try:
                remote_id, name = str(row["id"]).strip(), str(row["name"]).strip()
                price, stock = int(row["price_vnd"]), int(row["stock"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if (
                not remote_id or len(remote_id) > 200 or remote_id in seen or not name
                or not 0 < price <= MAX_PRICE or stock < 0
            ):
                continue
            seen.add(remote_id)
            stock = min(stock, MAX_STOCK) if row.get("available", True) else 0
            note = str(row.get("description") or "").strip()[:2000]
            result.append(RemoteProduct(remote_id, name[:255], price, stock, note))
            if len(result) >= MAX_PRODUCTS:
                break
        return result

    async def create_order(
        self, product_id: str, shop_order_id: str, quantity: int = 1,
        expected_price: int | None = None,
    ) -> RemoteOrder:
        data = await self._request(
            "POST", "orders", seconds=60,
            headers={} if expected_price is None else {"X-Expected-Price": str(expected_price)},
            json={
                "product_id": str(product_id), "quantity": quantity, "client_ref": shop_order_id,
            },
        )
        row = data.get("order")
        code = str(row.get("order_code") or "").strip() if isinstance(row, dict) else ""
        # Từ đây đơn đã được tạo ở API kia: lỗi khi hỏi lại không có nghĩa là chưa mua.
        deadline = time.monotonic() + POLL_LIMIT_SECONDS
        while (
            isinstance(row, dict) and row.get("status") == "processing"
            and ORDER_CODE.fullmatch(code) and time.monotonic() < deadline
        ):
            await asyncio.sleep(POLL_SECONDS)
            try:
                row = (await self._request("GET", f"orders/{quote(code)}", seconds=10)).get("order")
            except SupplierAPIError:
                continue
        try:
            return self._parse_order(row)
        except SupplierAPIError as exc:
            exc.order_code = code if ORDER_CODE.fullmatch(code) else None
            raise

    async def order(self, order_code: str) -> RemoteOrder:
        if not ORDER_CODE.fullmatch(order_code or ""):
            raise SupplierAPIError("Mã đơn không hợp lệ")
        return self._parse_order((await self._request("GET", f"orders/{order_code}")).get("order"))

    @staticmethod
    def _parse_order(row) -> RemoteOrder:
        if not isinstance(row, dict):
            raise SupplierAPIError("Không đọc được đơn từ API")
        status = str(row.get("status") or "").lower()
        if status in ("refunded", "cancelled"):
            raise SupplierAPIError("API không giao được và đã hoàn tiền", 409)
        code, accounts = str(row.get("order_code") or "").strip(), row.get("accounts")
        try:
            total = int(row["total_vnd"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise SupplierAPIError("Đơn từ API thiếu tổng tiền (total_vnd)") from exc
        if (
            status != "completed" or not ORDER_CODE.fullmatch(code)
            or not 0 <= total <= MAX_PRICE * 99
            or not isinstance(accounts, list) or not 0 < len(accounts) <= 99
            or not all(isinstance(x, str) and x.strip() and len(x) <= 20_000 for x in accounts)
        ):
            raise SupplierAPIError("Đơn ở API chưa có hàng để giao")
        return RemoteOrder(code, [x.strip() for x in accounts], total, status)
