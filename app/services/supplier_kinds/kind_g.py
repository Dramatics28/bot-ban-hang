"""Kiểu G: khoá ở X-API-Key, các lệnh /balance, /menu, /orders.

Mỗi đơn kèm client_ref và max_unit_price_vnd: gửi lại không mua thêm, nguồn tăng giá thì từ chối.
Đơn đang xử lý thì hỏi lại GET /orders/{mã}.
"""

import asyncio
import re
import unicodedata

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")  # product_id, client_ref, order_code
MAX_QUANTITY = 99
ATTEMPTS = 3
POLL_EVERY = 10  # giây
POLL_TIMES = 9  # dưới mốc "gọi quá lâu" 3 phút của worker
MESSAGES = {
    401: "API key nguồn không hợp lệ hoặc đã bị đổi",
    403: "Tài khoản nguồn bị hạn chế",
    404: "Không tìm thấy sản phẩm hoặc đơn nguồn",
    422: "Nguồn báo dữ liệu gửi lên không hợp lệ",
    429: "Gọi nguồn quá nhanh",
}
_sleep = asyncio.sleep  # replaced in tests


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail.strip()[:200] if isinstance(detail, str) else ""


def _conflict_status(detail: str) -> int | None:
    """409 → 402 (ví nguồn thiếu tiền) / 409 (hết hàng) / None (giá đổi, trùng mã, không rõ)."""
    text = unicodedata.normalize("NFD", detail.lower()).replace("đ", "d")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    if any(word in text for word in ("client_ref", "ma don", "gia tran", "don gia", "price")):
        return None
    funds = any(word in text for word in ("so du", "balance", "nap them"))
    stock = any(word in text for word in ("ton kho", "het hang", "khong du hang", "stock"))
    if funds == stock:  # không nhận ra, hoặc câu chung nhắc cả hai
        return None
    return 402 if funds else 409


class KindGClient:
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
            timeout=httpx.Timeout(20.0, connect=5.0),
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        """Gửi lại được: GET, và POST vì luôn kèm client_ref."""
        response, unclear, wait = None, False, 1
        for attempt in range(ATTEMPTS):
            if attempt:
                await _sleep(wait)
            try:
                response = await self._client.request(method, path, **kwargs)
            except httpx.HTTPError:
                response, unclear = None, True
                continue
            if response.status_code == 429 and method == "POST":
                wait = 10  # gọi quá nhanh: nguồn chưa nhận đơn
                continue
            if response.status_code < 500:
                break
            unclear = True
        if response is None:
            raise SupplierAPIError("Không kết nối được nguồn")
        status = response.status_code
        if status >= 400:
            detail = _detail(response)
            message = MESSAGES.get(status, f"Nguồn từ chối ({status})")
            if status == 409:
                status = _conflict_status(detail)
            if unclear and method == "POST":
                status = None  # lần gửi trước không rõ kết quả: có thể đã mua, để admin kiểm
            raise SupplierAPIError(f"{message}: {detail}" if detail else message, status)
        try:
            body = response.json()
        except ValueError as exc:
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ") from exc
        if not isinstance(body, dict):
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ")
        return body

    async def balance(self) -> int:
        balance = _int((await self._request("GET", "/balance")).get("balance_vnd"))
        if balance is None:
            raise SupplierAPIError("Không đọc được số dư nguồn")
        return balance

    async def products(self) -> list[RemoteProduct]:
        rows = (await self._request("GET", "/menu")).get("products")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách sản phẩm nguồn")
        result = []
        for row in rows:
            if not isinstance(row, dict) or row.get("type", "auto") != "auto":
                continue
            source_id = str(row.get("id") or "").strip()
            name = str(row.get("name") or "").strip()
            price, stock = _int(row.get("price_vnd")), _int(row.get("stock"))
            if not ID_PATTERN.fullmatch(source_id) or not name or not price or stock is None:
                continue
            # bot đọc "tồn" làm giới hạn số lượng một đơn, nên không vượt mức nguồn cho mua
            stock = min(stock, MAX_QUANTITY) if row.get("available") is True else 0
            description = str(row.get("description") or "").strip()[:2000]
            result.append(RemoteProduct(source_id, name[:255], price, stock, description))
        return result

    @staticmethod
    def _order(body: dict) -> tuple[str, str, list[str], int | None]:
        """(mã đơn, trạng thái, hàng, tổng tiền)."""
        row = body.get("order")
        row = row if isinstance(row, dict) else {}
        code = str(row.get("order_code") or "").strip()
        if not ID_PATTERN.fullmatch(code):
            raise SupplierAPIError("Đơn nguồn không có mã đơn")
        accounts = row.get("accounts") or []
        if not isinstance(accounts, list) or not all(
            isinstance(item, str) and item.strip() for item in accounts
        ):
            raise SupplierAPIError(f"Đơn nguồn {code} trả hàng không đọc được")
        status = str(row.get("status") or "").strip().lower()
        return code, status, [item.strip() for item in accounts], _int(row.get("total_vnd"))

    @staticmethod
    def _delivered(code: str, status: str, accounts: list[str], total: int | None) -> RemoteOrder:
        if status != "completed":
            raise SupplierAPIError(f"Đơn nguồn {code} chưa giao (trạng thái {status or 'trống'})")
        if not accounts:
            raise SupplierAPIError(f"Đơn nguồn {code} báo xong nhưng thiếu hàng")
        if total is None:
            raise SupplierAPIError(f"Đơn nguồn {code} thiếu giá vốn")
        return RemoteOrder(code, accounts, total, status)

    async def create_order(
        self,
        product_id: str,
        shop_order_id: str,
        expected_price: int | None = None,
        quantity: int = 1,
    ) -> RemoteOrder:
        if not ID_PATTERN.fullmatch(str(product_id)):
            raise SupplierAPIError("Mã sản phẩm nguồn không hợp lệ")
        if not ID_PATTERN.fullmatch(str(shop_order_id)):
            raise SupplierAPIError("Mã đơn không dùng được làm client_ref của nguồn")
        if not _int(expected_price):
            raise SupplierAPIError("Chưa có giá nguồn đã đồng bộ để đối chiếu")
        view = self._order(
            await self._request(
                "POST",
                "/orders",
                json={
                    "product_id": str(product_id),
                    "quantity": quantity,
                    "client_ref": str(shop_order_id),
                    "max_unit_price_vnd": int(expected_price),
                },
            )
        )
        code = view[0]
        for _ in range(POLL_TIMES):
            if view[1] != "processing":
                break
            await _sleep(POLL_EVERY)
            try:
                view = self._order(await self._request("GET", f"/orders/{code}"))
            except SupplierAPIError:
                continue  # đơn đã tạo: lỗi tra tạm thời thì tra lại, không bao giờ tự hoàn tiền
        order = self._delivered(*view)
        if len(order.accounts) != quantity:
            raise SupplierAPIError(
                f"Đơn nguồn {code} trả {len(order.accounts)}/{quantity} tài khoản"
            )
        return order

    async def order(self, order_code: str) -> RemoteOrder:
        if not ID_PATTERN.fullmatch(order_code or ""):
            raise SupplierAPIError("Mã đơn nguồn không hợp lệ")
        return self._delivered(*self._order(await self._request("GET", f"/orders/{order_code}")))
