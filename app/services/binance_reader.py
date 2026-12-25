"""Lấy nguyên từ usdt-payment-kit. Read-only Binance client: only signed GET requests to a fixed list of endpoints.

It can read deposit history, Binance Pay history, deposit addresses and the key's own permissions. It cannot trade,
transfer or withdraw: those endpoints are not in ALLOWED_PATHS, and setup() refuses a key that has such permissions.
Signed URLs contain a signature, so they are never logged or put in error messages.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx

BASE_URL = "https://api.binance.com"
ALLOWED_PATHS = frozenset(
    {
        "/sapi/v1/account/apiRestrictions",
        "/sapi/v1/pay/transactions",
        "/sapi/v1/capital/deposit/hisrec",
        "/sapi/v1/capital/deposit/address",
    }
)
MAX_ATTEMPTS = 3
RETRY_DELAYS = (0.5, 1.5)
# Momentary problems worth one more try; credential/permission/rate-limit answers are never retried.
TRANSIENT_CODES = frozenset({"unavailable", "500", "502", "503", "504", "-1001", "-1007", "-1021"})
RISKY_PERMISSIONS = (
    "enableWithdrawals",
    "enableInternalTransfer",
    "permitsUniversalTransfer",
    "enableMargin",
    "enableFutures",
    "enableVanillaOptions",
    "enableFixApiTrade",
    "enableSpotAndMarginTrading",
    "enablePortfolioMarginTrading",
)
MESSAGES = {
    "permissions": "API key chỉ được bật quyền Enable Reading; hãy TẮT giao dịch, chuyển tiền, rút tiền.",
    "ip_restrict": "API key chưa giới hạn IP. Vào Binance > API Management > Edit restrictions > "
    "'Restrict access to trusted IPs only' và thêm IP máy chủ.",
    "credentials": "API Key / Secret không hợp lệ.",
    "history_full": "Lịch sử Binance có quá nhiều giao dịch trong một lần đọc.",
    "memo_required": "Địa chỉ nạp USDT của tài khoản cần memo/tag: không dùng được.",
    "unavailable": "Không kết nối được Binance (mạng/timeout). Chưa xác nhận giao dịch nào, sẽ thử lại.",
    "-2015": "Binance từ chối API key hoặc IP: kiểm tra quyền Reading và IP máy chủ có trong danh sách cho phép.",
    "-2014": "API key sai định dạng.",
    "-1022": "Secret không khớp với API key.",
    "-1021": "Đồng hồ máy chủ lệch với Binance.",
    "429": "Binance đang giới hạn tần suất gọi API.",
    "418": "Binance tạm chặn IP vì gọi quá nhiều.",
    "451": "Binance không cho truy cập API từ quốc gia/vị trí của máy chủ này (đổi VPS sang khu vực khác).",
}


class BinanceError(Exception):
    def __init__(self, code: object):
        self.code = str(code)
        super().__init__(MESSAGES.get(self.code, f"Binance trả lỗi (mã {self.code})."))


def check_permissions(permissions: dict, *, require_ip_restrict: bool = True) -> None:
    if not isinstance(permissions, dict) or permissions.get("enableReading") is not True:
        raise BinanceError("permissions")
    if any(permissions.get(name) is True for name in RISKY_PERMISSIONS):
        raise BinanceError("permissions")
    if require_ip_restrict and permissions.get("ipRestrict") is not True:
        raise BinanceError("ip_restrict")


class BinanceReader:
    def __init__(
        self, api_key: str, api_secret: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        if not 16 <= len(api_key or "") <= 256 or not 16 <= len(api_secret or "") <= 256:
            raise BinanceError("credentials")
        self._key, self._secret, self._transport = api_key, api_secret, transport
        # httpx logs full URLs at INFO level; signed URLs must stay out of logs.
        logging.getLogger("httpx").setLevel(logging.WARNING)

    async def get(self, path: str, **params):
        if path not in ALLOWED_PATHS:
            raise BinanceError("unavailable")
        for attempt in range(MAX_ATTEMPTS):
            try:
                return await self._get_once(path, dict(params))
            except BinanceError as exc:
                if exc.code not in TRANSIENT_CODES or attempt == MAX_ATTEMPTS - 1:
                    raise
                await asyncio.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])

    async def _get_once(self, path: str, params: dict):
        try:
            async with httpx.AsyncClient(
                timeout=15, transport=self._transport, follow_redirects=False
            ) as client:
                # Use Binance's clock for the timestamp, so a drifting server clock never breaks signing.
                clock = await client.get(BASE_URL + "/api/v3/time")
                if clock.status_code != 200:
                    raise BinanceError(clock.status_code)
                params.update(timestamp=int(clock.json()["serverTime"]), recvWindow=5000)
                query = urlencode(params)
                signature = hmac.new(
                    self._secret.encode(), query.encode(), hashlib.sha256
                ).hexdigest()
                response = await client.get(
                    f"{BASE_URL}{path}?{query}&signature={signature}",
                    headers={"X-MBX-APIKEY": self._key},
                )
                if response.status_code != 200:
                    try:
                        code = response.json().get("code", response.status_code)
                    except Exception:
                        code = response.status_code
                    raise BinanceError(code)
                result = response.json()
                if isinstance(result, dict) and result.get("code") not in (None, "000000", 0):
                    raise BinanceError(result["code"])
                return result
        except BinanceError:
            raise
        except Exception:
            raise BinanceError("unavailable") from None

    async def permissions(self) -> dict:
        data = await self.get("/sapi/v1/account/apiRestrictions")
        if not isinstance(data, dict):
            raise BinanceError("unavailable")
        return data

    async def usdt_address(self, network: str) -> str:
        """Default USDT deposit address of this account on BSC (BEP20) or TRX (TRC20)."""
        data = await self.get("/sapi/v1/capital/deposit/address", coin="USDT", network=network)
        if (
            not isinstance(data, dict)
            or data.get("coin") != "USDT"
            or not isinstance(data.get("address"), str)
        ):
            raise BinanceError("unavailable")
        if data.get("tag") not in (None, ""):
            raise BinanceError("memo_required")
        return data["address"]

    async def deposit_history(self, start_ms: int, end_ms: int) -> list[dict]:
        """Completed (status=1) USDT deposits inserted between start_ms and end_ms."""
        records: list[dict] = []
        for offset in range(0, 10000, 1000):
            payload = await self.get(
                "/sapi/v1/capital/deposit/hisrec",
                coin="USDT",
                status=1,
                startTime=start_ms,
                endTime=end_ms,
                limit=1000,
                offset=offset,
            )
            if not isinstance(payload, list):
                raise BinanceError("unavailable")
            records.extend(payload)
            if len(payload) < 1000:
                return records
        raise BinanceError("history_full")

    async def pay_history(self, start_ms: int, end_ms: int) -> list[dict]:
        """Binance Pay transactions between start_ms and end_ms. The endpoint has no paging, so a full page splits
        the time range instead of silently dropping receipts."""
        pending, records, calls = [(start_ms, end_ms)], [], 0
        while pending:
            first, last = pending.pop()
            calls += 1
            if calls > 31:
                raise BinanceError("history_full")
            payload = await self.get(
                "/sapi/v1/pay/transactions", startTime=first, endTime=last, limit=100
            )
            if (
                not isinstance(payload, dict)
                or payload.get("success") is not True
                or not isinstance(payload.get("data"), list)
            ):
                raise BinanceError("unavailable")
            if len(payload["data"]) >= 100:
                if first >= last:
                    raise BinanceError("history_full")
                middle = (first + last) // 2
                pending.extend([(middle + 1, last), (first, middle)])
            else:
                records.extend(payload["data"])
        return records


# ---- Phần nhận diện giao dịch, lấy từ matcher.py của kit (bỏ match_key/unique_amount) ----
NETWORK_CODES = {"bep20": "BSC", "trc20": "TRX"}
TRC20_ADDRESS = re.compile(r"T[1-9A-HJ-NP-Za-km-z]{33}")
EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
OFFCHAIN = re.compile(r"(?:offchain:|Off-chain transfer\s+)([0-9A-Za-z]{4,80})", re.IGNORECASE)


@dataclass(frozen=True)
class Receipt:
    """Tiền USDT vào đã kiểm: method pay/bep20/trc20, received_ms theo giờ Binance."""

    method: str
    amount: Decimal
    tx_ref: str
    received_ms: int
    payer: str
    raw: dict


def normalize_destination(method: str, destination: str) -> str:
    destination = str(destination).strip()
    return destination.lower() if method == "bep20" else destination


def valid_destination(method: str, destination: str) -> bool:
    if method == "bep20":
        return bool(EVM_ADDRESS.fullmatch(destination))
    if method == "trc20":
        return bool(TRC20_ADDRESS.fullmatch(destination))
    if method == "pay":
        return destination.isdigit()
    return False


def parse_amount(value) -> Decimal | None:
    try:
        if not isinstance(value, (str, int)):
            return None
        amount = Decimal(str(value))
        exponent = amount.as_tuple().exponent
        if (
            isinstance(exponent, int)
            and exponent >= -8
            and Decimal(0) < amount < Decimal(1_000_000_000)
        ):
            return amount
    except (InvalidOperation, ValueError):
        pass
    return None


def normalize_tx(method: str, value) -> str | None:
    """Stable id of a transaction, used to make sure one transfer is never counted twice."""
    value = str(value or "").strip()
    if method == "pay":
        return "pay:" + value.lower() if re.fullmatch(r"[A-Za-z0-9_-]{6,100}", value) else None
    offchain = OFFCHAIN.fullmatch(value)
    if offchain:
        # A deposit sent from another Binance account to your address is settled inside Binance:
        # its txId is "Off-chain transfer <id>" instead of a blockchain hash.
        return "offchain:" + offchain.group(1).lower()
    value = value.removeprefix("0x").removeprefix("0X")
    return value.lower() if re.fullmatch(r"[0-9a-fA-F]{64}", value) else None


def deposit_receipt(record: dict, destinations: dict[str, str]) -> Receipt | None:
    """Completed on-chain USDT deposit to one of our addresses -> Receipt (else None)."""
    if not isinstance(record, dict) or record.get("coin") != "USDT":
        return None
    if type(record.get("status")) is not int or record["status"] != 1:
        return None
    # A deposit held for the travel rule questionnaire, or one with a memo, is not settled for us yet.
    travel = record.get("travelRuleStatus", 0)
    if type(travel) is not int or travel != 0 or record.get("addressTag") not in (None, ""):
        return None
    method = next((m for m, code in NETWORK_CODES.items() if code == record.get("network")), None)
    if method is None or method not in destinations:
        return None
    address = record.get("address")
    if not isinstance(address, str) or normalize_destination(
        method, address
    ) != normalize_destination(method, destinations[method]):
        return None
    amount, when = parse_amount(record.get("amount")), record.get("insertTime")
    tx_ref = normalize_tx(method, record.get("txId"))
    if amount is None or type(when) is not int or tx_ref is None:
        return None
    return Receipt(method, amount, tx_ref, when, "", record)


def pay_receipt(record: dict, pay_id: str) -> Receipt | None:
    """Incoming Binance Pay USDT transfer to our Pay ID -> Receipt (else None)."""
    if not isinstance(record, dict) or record.get("currency") != "USDT":
        return None
    if record.get("orderType") not in ("C2C", "PAY"):
        return None
    receiver = record.get("receiverInfo") or {}
    if not isinstance(receiver, dict) or pay_id not in {
        str(receiver.get("binanceId", "")),
        str(receiver.get("accountId", "")),
    }:
        return None
    amount, when = parse_amount(record.get("amount")), record.get("transactionTime")
    tx_ref = normalize_tx("pay", record.get("transactionId"))
    if amount is None or type(when) is not int or tx_ref is None:
        return None
    return Receipt(
        "pay",
        amount,
        tx_ref,
        when,
        str((record.get("payerInfo") or {}).get("binanceId", "")),
        record,
    )
