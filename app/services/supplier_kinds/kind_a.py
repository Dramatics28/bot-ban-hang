"""Kiểu A: khoá ở X-API-Key, các lệnh /partner/products, /partner/balance, /partner/orders."""

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source


class KindAClient:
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

    async def _request(self, method: str, path: str, **kwargs) -> dict | list:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise SupplierAPIError("Không kết nối được nhà cung cấp") from exc
        messages = {
            400: "Dữ liệu hoặc tồn kho nhà cung cấp không hợp lệ",
            401: "API key không hợp lệ hoặc đã bị đổi",
            402: "Ví nhà cung cấp không đủ số dư",
            404: "Không tìm thấy sản phẩm hoặc đơn nhà cung cấp",
        }
        if response.status_code >= 400:
            raise SupplierAPIError(
                messages.get(response.status_code, "Nhà cung cấp đang gặp lỗi"),
                response.status_code,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise SupplierAPIError("Nhà cung cấp trả dữ liệu không hợp lệ") from exc
        if not isinstance(payload, (dict, list)):
            raise SupplierAPIError("Nhà cung cấp trả dữ liệu không hợp lệ")
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise SupplierAPIError("Nhà cung cấp từ chối yêu cầu")
        return payload

    async def products(self) -> list[RemoteProduct]:
        data = await self._request("GET", "/partner/products")
        rows = data if isinstance(data, list) else data.get("products")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách sản phẩm")
        result = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                product_id = int(row.get("id", row.get("productId")))
                name = str(row.get("name", row.get("productName", ""))).strip()
                price = int(row.get("price", row.get("basePrice", 0)))
                stock = int(row.get("stock", row.get("quantity", 0)))
            except (TypeError, ValueError):
                continue
            if product_id >= 0 and name and price >= 0 and stock >= 0:
                result.append(RemoteProduct(product_id, name[:255], price, stock))
        return result

    async def balance(self) -> int:
        data = await self._request("GET", "/partner/balance")
        if not isinstance(data, dict):
            raise SupplierAPIError("Không đọc được số dư nhà cung cấp")
        value = data.get("balance", data.get("balanceVnd"))
        if value is None and isinstance(data.get("shop"), dict):
            value = data["shop"].get("balance", data["shop"].get("balanceVnd"))
        if isinstance(value, dict):
            value = value.get("balance", value.get("amount"))
        try:
            balance = int(value)
        except (TypeError, ValueError) as exc:
            raise SupplierAPIError("Không đọc được số dư nhà cung cấp") from exc
        if balance < 0:
            raise SupplierAPIError("Số dư nhà cung cấp không hợp lệ")
        return balance

    async def create_order(
        self, product_id: int | str, shop_order_id: str, quantity: int = 1
    ) -> RemoteOrder:
        data = await self._request(
            "POST",
            "/partner/orders",
            json={"productId": int(product_id), "qty": quantity, "shopOrderId": shop_order_id},
        )
        return self._parse_order(data)

    async def order(self, order_code: str) -> RemoteOrder:
        if not order_code or not all(ch.isalnum() or ch in "-_" for ch in order_code):
            raise SupplierAPIError("Mã đơn nhà cung cấp không hợp lệ")
        data = await self._request("GET", f"/partner/orders/{order_code}")
        return self._parse_order(data)

    @staticmethod
    def _parse_order(data: dict | list) -> RemoteOrder:
        row = data.get("order", data) if isinstance(data, dict) else None
        if not isinstance(row, dict):
            raise SupplierAPIError("Không đọc được đơn nhà cung cấp")
        accounts = row.get("accounts")
        if not isinstance(accounts, list) or not all(isinstance(a, str) and a for a in accounts):
            raise SupplierAPIError("Đơn nhà cung cấp chưa có tài khoản để giao")
        try:
            total = int(row.get("total"))
        except (TypeError, ValueError) as exc:
            raise SupplierAPIError("Đơn nhà cung cấp thiếu giá vốn") from exc
        code = str(row.get("orderCode", "")).strip()
        status = str(row.get("status", "")).lower()
        if not code or status != "completed" or total < 0:
            raise SupplierAPIError("Đơn nhà cung cấp chưa hoàn tất")
        return RemoteOrder(code, accounts, total, status)
