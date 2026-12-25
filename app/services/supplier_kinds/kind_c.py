"""Kiểu C: khoá ở X-API-Key, các lệnh /api/products, /api/balance, /api/buy."""

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source


class KindCClient:
    def __init__(
        self,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str | None = None,
    ):
        base_url = clean_source(api_key, base_url)
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"X-API-Key": api_key, "Accept": "application/json"},
            timeout=httpx.Timeout(12.0, connect=5.0),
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
        # 400 dùng chung cho sai dữ liệu, hết hàng và ví thiếu tiền
        messages = {
            400: "Nguồn từ chối: hết hàng, sai sản phẩm hoặc ví không đủ số dư",
            401: "API key nguồn không hợp lệ hoặc đã bị đổi",
            403: "Nguồn đang tạm khóa mua hàng của tài khoản này",
            404: "Không tìm thấy sản phẩm nguồn",
            409: "Nguồn vừa hết hàng",
            429: "Gọi nguồn quá nhanh hoặc bị chặn tạm thời",
        }
        if response.status_code >= 400:
            raise SupplierAPIError(
                messages.get(response.status_code, "Nguồn đang gặp lỗi"), response.status_code
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ") from exc
        if not isinstance(data, dict) or data.get("success") is not True:
            raise SupplierAPIError("Nguồn từ chối yêu cầu")
        return data

    async def products(self) -> list[RemoteProduct]:
        rows = (await self._request("GET", "/api/products")).get("products")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách sản phẩm nguồn")
        result = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                source_id = str(int(row["id"]))
                name = str(row["name"]).strip()
                price = int(row["price_vnd"])
                stock = int(row["stock"])
            except (KeyError, TypeError, ValueError):
                continue
            if name and price >= 0 and stock >= 0:
                result.append(RemoteProduct(
                    source_id, name[:255], price, stock, str(row.get("description") or "").strip()[:2000]
                ))
        return result

    async def balance(self) -> int:
        data = await self._request("GET", "/api/balance")
        try:
            balance = int(data["balance_vnd"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SupplierAPIError("Không đọc được số dư nguồn") from exc
        if balance < 0:
            raise SupplierAPIError("Số dư nguồn không hợp lệ")
        return balance

    async def create_order(
        self, product_id: str, shop_order_id: str, quantity: int = 1
    ) -> RemoteOrder:
        # Kiểu này không có mã chống mua trùng: kết quả không rõ thì chờ admin kiểm tra.
        data = await self._request(
            "POST",
            "/api/buy",
            json={"product_id": int(product_id), "quantity": quantity, "currency": "vnd"},
        )
        order = data.get("order")
        items = data.get("items")
        if not isinstance(order, dict):
            raise SupplierAPIError("Đơn nguồn thiếu thông tin")
        code = str(order.get("order_group", "")).strip()
        try:
            total = int(order["total_price"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SupplierAPIError("Đơn nguồn thiếu giá vốn") from exc
        if (
            not code
            or len(code) > 64
            or str(order.get("currency", "")).upper() != "VND"
            or total < 0
            or not isinstance(items, list)
            or not items
            or not all(isinstance(item, str) and item.strip() for item in items)
        ):
            raise SupplierAPIError("Đơn nguồn chưa có hàng để giao")
        return RemoteOrder(code, [item.strip() for item in items], total, "completed")
