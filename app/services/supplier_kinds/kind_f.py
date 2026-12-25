"""Kiểu F: khoá ở Authorization: Bearer, các lệnh /me, /catalog, /orders.

Mỗi đơn kèm Idempotency-Key: gửi lại không mua thêm. Đơn giao chậm thì hỏi lại GET /orders/{mã}.
"""

import asyncio
import re

import httpx

from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
ATTEMPTS = 3
POLL_SECONDS = 100  # below the worker's 3-minute "stale call" limit
POLL_EVERY = 4
DONE = {"completed", "done", "delivered", "success", "succeeded", "fulfilled"}
FAILED = {"failed", "cancelled", "canceled", "refunded", "error", "rejected"}
ACCOUNT_FIELDS = ("accounts", "items", "delivery", "deliveries", "credentials", "data")
TEXT_FIELDS = ("content", "account", "data", "text", "value", "credential")
_sleep = asyncio.sleep  # replaced in tests


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _body(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


class KindFClient:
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
        response, wait = None, 1.0
        for attempt in range(ATTEMPTS):
            if attempt:
                await _sleep(wait)
            wait = 1.0 * (attempt + 1)
            try:
                response = await self._client.request(method, path, **kwargs)
            except httpx.HTTPError:
                response = None
                continue
            error = _body(response)
            if response.status_code == 429:
                wait = min(_int(response.headers.get("Retry-After")) or 2, 10)
                continue
            if response.status_code >= 500 or (
                response.status_code >= 400 and error.get("retryable") is True
            ):
                wait = min(_int(error.get("retry_after")) or wait, 10)
                continue
            break
        if response is None:
            raise SupplierAPIError("Không kết nối được nguồn")
        body = _body(response)
        if response.status_code >= 400:
            code = str(body.get("error_code") or response.status_code)[:64]
            status = response.status_code
            if (
                status >= 500
                or status == 429
                or body.get("charged") is True
                or body.get("order_placed") is True
            ):
                status = None  # may have been charged: never refund or re-buy on our own
            message = str(body.get("message") or "").strip()[:200]
            raise SupplierAPIError(
                f"Nguồn từ chối ({code}){': ' + message if message else ''}", status
            )
        if not body or body.get("ok") is False:
            raise SupplierAPIError("Nguồn trả dữ liệu không hợp lệ")
        return body

    async def balance(self) -> int:
        balance = _int((await self._request("GET", "/me")).get("balance"))
        if balance is None:
            raise SupplierAPIError("Không đọc được số dư nguồn")
        return balance

    async def products(self) -> list[RemoteProduct]:
        rows = (await self._request("GET", "/catalog")).get("items")
        if not isinstance(rows, list):
            raise SupplierAPIError("Không đọc được danh sách sản phẩm nguồn")
        result = []
        for row in rows:
            if not isinstance(row, dict) or row.get("kind") != "account":
                continue
            source_id = str(row.get("product_id", "")).strip()
            name = str(row.get("name") or "").strip()
            price, stock = _int(row.get("unit_price")), _int(row.get("available"))
            if (
                not ID_PATTERN.fullmatch(source_id)
                or not name
                or price is None
                or stock is None
                or str(row.get("currency", "VND")).upper() != "VND"
            ):
                continue
            cap = _int(row.get("max_quantity"))
            # "tồn" = số mua được một đơn (bot lấy số này làm giới hạn số lượng)
            if cap:
                stock = min(stock, cap)
            description = str(row.get("description") or "").strip()[:2000]
            result.append(RemoteProduct(source_id, name[:255], price, stock, description))
        return result

    @staticmethod
    def _view(body: dict) -> tuple[str, str, list[str], int | None]:
        """(order id, status, accounts, total) from whichever of body / order / data holds it."""
        holder = next(
            (
                d
                for d in (body, body.get("order"), body.get("data"))
                if isinstance(d, dict) and any(k in d for k in ("order_id", "id", "order_code"))
            ),
            {},
        )
        code = str(
            next((holder[k] for k in ("order_id", "id", "order_code") if holder.get(k)), "")
        ).strip()
        status = str(holder.get("status") or holder.get("state") or "").strip().lower()
        accounts = []
        for field in ACCOUNT_FIELDS:
            rows = holder.get(field)
            if isinstance(rows, list) and rows:
                for row in rows:
                    if isinstance(row, dict):
                        row = next(
                            (row[k] for k in TEXT_FIELDS if isinstance(row.get(k), str)), None
                        )
                    if isinstance(row, str) and row.strip():
                        accounts.append(row.strip())
                break
        total = next(
            (
                _int(holder.get(k))
                for k in ("total", "total_price", "total_amount", "amount", "price")
                if _int(holder.get(k)) is not None
            ),
            None,
        )
        return code, status, accounts, total

    async def create_order(
        self,
        product_id: str,
        shop_order_id: str,
        expected_price: int | None = None,
        quantity: int = 1,
    ) -> RemoteOrder:
        if not ID_PATTERN.fullmatch(str(product_id)):
            raise SupplierAPIError("Mã sản phẩm nguồn không hợp lệ")
        key = f"shop-{shop_order_id}"
        if not re.fullmatch(r"[A-Za-z0-9._:-]{8,100}", key):
            raise SupplierAPIError("Mã đơn không dùng được làm Idempotency-Key của nguồn")
        pid = int(product_id) if str(product_id).isdigit() else str(product_id)
        body = await self._request(
            "POST",
            "/orders",
            headers={"Idempotency-Key": key},
            json={"product_id": pid, "quantity": quantity},
        )
        code, status, accounts, total = self._view(body)
        if not ID_PATTERN.fullmatch(code):
            raise SupplierAPIError("Đơn nguồn không có mã đơn")
        for _ in range(POLL_SECONDS // POLL_EVERY):
            if status in FAILED:
                # no status code: review, never refund
                raise SupplierAPIError(f"Đơn nguồn {code} báo trạng thái {status}")
            if accounts and (status in DONE or not status):
                unit = _int(expected_price)
                if total is not None:
                    cost = total
                else:
                    cost = unit * len(accounts) if unit is not None else None
                if cost is None:
                    raise SupplierAPIError(f"Đơn nguồn {code} thiếu giá vốn")
                return RemoteOrder(code, accounts, cost, "completed")
            await _sleep(POLL_EVERY)
            try:
                polled = await self._request("GET", f"/orders/{code}")
            except SupplierAPIError as exc:
                raise SupplierAPIError(str(exc)) from exc  # drops the status: charged, never refund
            _, status, accounts, polled_total = self._view(polled)
            total = polled_total if polled_total is not None else total
        raise SupplierAPIError(f"Đơn nguồn {code} chưa giao sau {POLL_SECONDS}s, cần kiểm tra tay")
