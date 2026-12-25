"""Kiểu B: khoá ở X-API-Key, các lệnh /api/products, /api/wallet/balance, /api/orders."""

import re

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source


class KindBClient:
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
        messages = {
            400: "Dữ liệu gửi nguồn không hợp lệ",
            401: "API key nguồn không hợp lệ hoặc đã bị đổi",
            402: "Ví nguồn không đủ số dư",
            403: "Không có quyền xem đơn nguồn",
            404: "Không tìm thấy sản phẩm hoặc đơn nguồn",
            409: "Nguồn đã hết hàng",
            422: "Sản phẩm hoặc số lượng không hợp lệ",
        }
        if response.status_code >= 400:
            raise SupplierAPIError(messages.get(response.status_code, "Nguồn đang gặp lỗi"), response.status_code)
        try:
            data = response.json()
        except ValueError as exc:
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ") from exc
        if not isinstance(data, dict):
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ")
        if data.get("success") is not True:
            raise SupplierAPIError("Nguồn từ chối yêu cầu")
        return data

    async def products(self) -> list[RemoteProduct]:
        data = await self._request("GET", "/api/products")
        rows = data.get("products")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách sản phẩm nguồn")
        result = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                source_id = str(row["id"]).strip()
                name = str(row["name"]).strip()
                price = int(row["price"])
                stock = int(row["stock"])
            except (KeyError, TypeError, ValueError):
                continue
            if source_id and len(source_id) <= 255 and name and price >= 0 and stock >= 0:
                result.append(RemoteProduct(source_id, name[:255], price, stock))
        return result

    async def balance(self) -> int:
        data = await self._request("POST", "/api/wallet/balance")
        try:
            balance = int(data["balance"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SupplierAPIError("Không đọc được số dư nguồn") from exc
        if balance < 0:
            raise SupplierAPIError("Số dư nguồn không hợp lệ")
        return balance

    async def create_order(
        self, product_id: str, shop_order_id: str, quantity: int = 1
    ) -> RemoteOrder:
        # Kiểu này không có mã chống mua trùng: kết quả không rõ thì chờ admin, không gửi lại.
        data = await self._request(
            "POST",
            "/api/orders",
            json={"product_id": str(product_id), "quantity": quantity},
            timeout=httpx.Timeout(90.0, connect=5.0),  # có nguồn trả lời chậm
        )
        return self._parse_order(data)

    async def order(self, order_code: str) -> RemoteOrder:
        if not order_code or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", order_code):
            raise SupplierAPIError("Mã đơn nguồn không hợp lệ")
        data = await self._request("GET", f"/api/orders/{order_code}")
        return self._parse_order(data.get("order", data))

    @staticmethod
    def _parse_order(data: dict) -> RemoteOrder:
        items = data.get("items")
        code = str(data.get("order_id", "")).strip()
        try:
            total = int(data["total_price"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SupplierAPIError("Đơn nguồn thiếu giá vốn") from exc
        status = str(data.get("status", "completed")).lower()
        if (not code or not isinstance(items, list)
                or not all(isinstance(x, str) and x for x in items)
                or total < 0 or status != "completed"):
            raise SupplierAPIError("Đơn nguồn chưa có hàng để giao")
        return RemoteOrder(code, items, total, status)
