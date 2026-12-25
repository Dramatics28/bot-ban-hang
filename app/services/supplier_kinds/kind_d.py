"""Kiểu D: khoá ở Authorization: Bearer, các lệnh /products, /balance, /purchase."""

import re

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")


class KindDClient:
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
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise SupplierAPIError("Không kết nối được nguồn") from exc
        messages = {
            400: "Nguồn từ chối: sai sản phẩm, hết hàng hoặc ví không đủ số dư",
            401: "API key nguồn không hợp lệ hoặc đã bị đổi",
            402: "Ví nguồn không đủ số dư",
            404: "Không tìm thấy sản phẩm nguồn",
            409: "Nguồn vừa hết hàng",
            429: "Gọi nguồn quá nhanh",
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
        # shop chỉ dùng VND
        if str(data.get("walletCurrency", "")).upper() != "VND":
            raise SupplierAPIError("Ví nguồn không dùng VND")
        return data

    async def products(self) -> list[RemoteProduct]:
        rows = (await self._request("GET", "/products")).get("products")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách sản phẩm nguồn")
        result = []
        for row in rows:
            if not isinstance(row, dict) or str(row.get("walletCurrency", "VND")).upper() != "VND":
                continue
            try:
                source_id = str(row["_id"]).strip()
                name = str(row["product_name"]).strip()
                price = int(row["pricing"])
                stock = int(row["stats"]["available"])
            except (KeyError, TypeError, ValueError):
                continue
            if ID_PATTERN.fullmatch(source_id) and name and price >= 0 and stock >= 0:
                result.append(RemoteProduct(
                    source_id, name[:255], price, stock, str(row.get("description") or "").strip()[:2000]
                ))
        return result

    async def balance(self) -> int:
        data = await self._request("GET", "/balance")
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
        if not ID_PATTERN.fullmatch(str(product_id)):
            raise SupplierAPIError("Mã sản phẩm nguồn không hợp lệ")
        # gửi lại cùng Idempotency-Key thì nhận lại đơn cũ
        data = await self._request(
            "POST",
            "/purchase",
            headers={"Idempotency-Key": shop_order_id},
            json={"product_id": str(product_id), "quantity": quantity},
        )
        delivered = data.get("deliveredAccounts")
        code = str(data.get("orderCode", "")).strip()
        try:
            total = int(data["amount"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SupplierAPIError("Đơn nguồn thiếu giá vốn") from exc
        accounts = (
            [item.get("raw") for item in delivered if isinstance(item, dict)]
            if isinstance(delivered, list)
            else []
        )
        if (
            not code
            or len(code) > 64
            or total < 0
            or not accounts
            or len(accounts) != len(delivered)
            or not all(isinstance(raw, str) and raw.strip() for raw in accounts)
        ):
            raise SupplierAPIError("Đơn nguồn chưa có hàng để giao")
        return RemoteOrder(code, [raw.strip() for raw in accounts], total, "completed")
