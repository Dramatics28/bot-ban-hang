"""Gọi tới địa chỉ do CTV tự nhập mà không mở đường vào máy chủ của shop (SSRF).

Chỉ https cổng 443 tới tên miền công khai. Tên miền được phân giải ngay trước mỗi lượt gọi, mọi IP
phải công khai, rồi nối thẳng tới đúng IP vừa kiểm (không để DNS đổi giữa lúc kiểm và lúc nối).
Không đi theo chuyển hướng, không dùng proxy của máy, câu trả lời có giới hạn dung lượng.
"""

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import httpx

MAX_BYTES = 5_000_000
LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")
PRIVATE_NAMES = ("localhost", "local", "internal", "intranet", "lan", "home", "corp", "arpa", "test",
                 "invalid", "onion")


class UnsafeAddress(ValueError):
    """Địa chỉ không được phép gọi; câu báo hiện thẳng cho CTV."""


def check_url(value: str) -> str:
    """Địa chỉ API đã chuẩn hoá, hoặc UnsafeAddress."""
    value = (value or "").strip().rstrip("/")
    bad = UnsafeAddress("Địa chỉ API phải có dạng https://tên-miền/…")
    if not value or len(value) > 255 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        raise bad
    try:
        parts = urlsplit(value)
        port = parts.port
        host = (parts.hostname or "").rstrip(".").encode("idna").decode().lower()
    except (ValueError, UnicodeError):
        raise bad from None
    if (
        parts.scheme != "https" or not host or "@" in parts.netloc or port not in (None, 443)
        or parts.query or parts.fragment or "?" in value or "#" in value
    ):
        raise bad
    labels = host.split(".")
    if (
        len(labels) < 2
        or not all(LABEL.fullmatch(x) for x in labels)
        or not re.search(r"[a-z]", labels[-1])  # 127.0.0.1, 127.1, 2130706433
        or re.fullmatch(r"0x[0-9a-f]*", labels[-1])
        or labels[-1] in PRIVATE_NAMES
    ):
        raise UnsafeAddress("Địa chỉ API phải là tên miền công khai")
    return f"https://{host}{parts.path}"


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


async def resolve(host: str) -> list[str]:
    rows = await asyncio.get_running_loop().getaddrinfo(
        host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    return list(dict.fromkeys(row[4][0] for row in rows))


async def public_ip(host: str) -> str:
    try:
        addresses = await resolve(host)
    except OSError as exc:
        raise httpx.ConnectError("Không tìm thấy tên miền") from exc
    if not addresses or not all(is_public(a) for a in addresses):
        raise UnsafeAddress("Tên miền này không trỏ tới một máy chủ công khai")
    return addresses[0]


class _Capped(httpx.AsyncByteStream):
    def __init__(self, stream, limit: int):
        self._stream, self._limit = stream, limit

    async def __aiter__(self):
        got = 0
        async for chunk in self._stream:
            got += len(chunk)
            if got > self._limit:
                raise httpx.ReadError("Câu trả lời quá lớn")
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class SafeTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport | None = None, limit: int = MAX_BYTES):
        self._inner = inner or httpx.AsyncHTTPTransport(trust_env=False)
        self._limit = limit

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        check_url(str(request.url.copy_with(query=None)))
        host = request.url.host
        address = await public_ip(host)
        request.headers["Host"] = host
        request.headers["Accept-Encoding"] = "identity"  # nén nhỏ bung ra khổng lồ: không nhận
        response = await self._inner.handle_async_request(
            httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,
                stream=request.stream,
                # chứng chỉ vẫn được kiểm theo tên miền, không theo IP
                extensions={**request.extensions, "sni_hostname": host},
            )
        )
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise httpx.ReadError("Câu trả lời bị nén")
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=_Capped(response.stream, self._limit),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()
