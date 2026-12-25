"""Kiểu OTP: thuê số nhận mã. Khoá gửi ở tham số api_key.

Các lệnh GET /balance, /services, /rent?serviceId=, /check/{mã}, /cancel/{mã}; trả về
{"status": "success", "data": …}. Dùng cho sản phẩm "Nhận đơn" có điền mã dịch vụ OTP (otp_rental.py).
"""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.services.supplier_api import RemoteProduct, SupplierAPIError
from app.services.supplier_kinds import clean_source

# khoá nằm trong đường dẫn: không để httpx ghi đường dẫn ra log
logging.getLogger("httpx").setLevel(logging.WARNING)
ORDER_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")


class OtpError(SupplierAPIError):
    def __init__(self, message: str, code: str | None = None, status_code: int | None = None):
        super().__init__(message, status_code)
        self.code = code  # mã lỗi của nguồn, vd INSUFFICIENT_BALANCE; None = không rõ


@dataclass(frozen=True)
class Rental:
    order_id: str
    phone: str
    price_vnd: int
    expires_at: datetime | None


@dataclass(frozen=True)
class RentalStatus:
    status: str  # pending | success | cancelled | expired
    otp: str | None
    sms: str | None


class OtpClient:
    def __init__(
        self,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str | None = None,
    ):
        base_url = clean_source(api_key, base_url)
        self._key = api_key
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(15.0, connect=5.0),
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self._client.aclose()

    async def _get(self, path: str, **params) -> dict | list:
        try:
            response = await self._client.get(path, params={"api_key": self._key, **params})
        except httpx.HTTPError:
            # "from None": the chained httpx error would carry the URL, which holds the key.
            raise OtpError("Không kết nối được nguồn") from None
        try:
            payload = response.json()
        except ValueError:
            raise OtpError("Nguồn trả dữ liệu lỗi", None, response.status_code) from None
        if not isinstance(payload, dict):
            raise OtpError("Nguồn trả dữ liệu không hợp lệ", None, response.status_code)
        if payload.get("status") != "success" or response.status_code >= 400:
            code = payload.get("code") or payload.get("error_code")
            code = code if isinstance(code, str) and code.isupper() else None
            reason = code or "lỗi không rõ"
            raise OtpError(f"Nguồn từ chối: {reason}", code, response.status_code)
        return payload.get("data")

    async def balance(self) -> int:
        data = await self._get("/balance")
        try:
            return int(data["balance"])
        except (KeyError, TypeError, ValueError):
            raise OtpError("Không đọc được số dư nguồn") from None

    async def products(self) -> list[RemoteProduct]:
        """Dịch vụ thuê số; `stock` là số phút thuê."""
        rows = await self._get("/services")
        if not isinstance(rows, list):
            raise OtpError("Không đọc được danh sách dịch vụ nguồn")
        result = []
        for row in rows:
            try:
                service_id = int(row["id"])
                name = str(row["name"]).strip()
                price = int(row["price"])
                minutes = int(row.get("timeoutMinutes") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            label = f"{name} · {str(row.get('server') or '').strip()}".strip(" ·")
            result.append(RemoteProduct(str(service_id), label[:255], price, minutes))
        return result

    async def rent(self, service_id: int) -> Rental:
        data = await self._get("/rent", serviceId=int(service_id))
        try:
            order_id = str(data["orderId"])
            phone = str(data["phone"]).strip()
            price = int(data.get("price") or 0)
            expiration = data.get("expiration")
            expires_at = datetime.fromtimestamp(int(expiration), UTC) if expiration else None
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise OtpError("Nguồn trả đơn thuê không hợp lệ") from None
        if not ORDER_ID_PATTERN.fullmatch(order_id) or not phone:
            raise OtpError("Nguồn trả đơn thuê không hợp lệ")
        return Rental(order_id, phone[:20], price, expires_at)

    async def check(self, order_id: str) -> RentalStatus:
        if not ORDER_ID_PATTERN.fullmatch(order_id):
            raise OtpError("Mã đơn nguồn không hợp lệ")
        data = await self._get(f"/check/{order_id}")
        if not isinstance(data, dict):
            raise OtpError("Nguồn trả trạng thái không hợp lệ")
        otp = data.get("otp")
        sms = data.get("smsContent")
        return RentalStatus(
            str(data.get("status", "")).lower(),
            str(otp).strip()[:64] if otp else None,
            str(sms).strip()[:500] if sms else None,
        )

    async def cancel(self, order_id: str) -> int:
        if not ORDER_ID_PATTERN.fullmatch(order_id):
            raise OtpError("Mã đơn nguồn không hợp lệ")
        data = await self._get(f"/cancel/{order_id}")
        try:
            return int((data or {}).get("refund") or 0)
        except (TypeError, ValueError):
            return 0
