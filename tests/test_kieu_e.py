"""Mocked-HTTP checks for API kind E: paging, error mapping, idempotent retries.

Run: python tests/test_kieu_e.py (no network, no key, no database).
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.supplier_api import SupplierAPIError  # noqa: E402
from app.services.supplier_kinds import kind_e  # noqa: E402
from app.services.supplier_kinds.kind_e import KindEClient  # noqa: E402

KEY = "k" * 40
ORDER = {
    "success": True, "replayed": False,
    "data": {
        "order_id": 456, "product_id": 123, "product_name": "P", "quantity": 1,
        "unit_price": 190000, "total_amount": 190000, "currency": "VND", "status": "completed",
        "balance_after": 810000, "delivery": ["mail@x.com | pw"], "created_at": "2026-12-03T00:00:00Z",
    },
}


def client(handler) -> KindEClient:
    return KindEClient(KEY, httpx.MockTransport(handler), "https://nguon.example/api/v1")


def reply(status, body, headers=None):
    return httpx.Response(status, json=body, headers=headers)


def product(pid, **extra):
    return {"id": pid, "name": f"P{pid}", "description": "d", "price": 1000 * pid, "currency": "VND",
            "delivery_mode": "stock", "stock": 5, "available": True} | extra


async def check_products_and_balance() -> None:
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/me"):
            return reply(200, {"success": True, "data": {"balance": 55000, "telegram_id": 1}})
        offset = int(request.url.params["offset"])
        if offset == 0:
            return reply(200, {"success": True, "data": [
                product(1), product(2, stock=None), product(3, available=False),
                product(4, delivery_mode="manual"), product(8, delivery_mode="unlimited", stock=None), product(5, currency="USD"),
                product(6, price=None), {"id": "bad id!", "name": "x", "price": 1},
            ], "pagination": {"limit": 100, "offset": 0, "next_offset": 100}})
        return reply(200, {"success": True, "data": [product(7)],
                           "pagination": {"limit": 100, "offset": 100, "next_offset": None}})

    async with client(handler) as c:
        assert await c.balance() == 55000
        rows = await c.products()
    assert [(r.product_id, r.price_vnd, r.stock) for r in rows] == [
        ("1", 1000, 5), ("2", 2000, kind_e.OPEN_STOCK), ("3", 3000, 0), ("8", 8000, kind_e.OPEN_STOCK), ("7", 7000, 5)
    ], rows
    assert seen[0].headers["Authorization"] == f"Bearer {KEY}"
    assert [r.url.params.get("offset") for r in seen[1:]] == ["0", "100"]

    # A stuck cursor must fail, not loop; a bad /me shape must fail, not guess.
    stuck = lambda r: reply(200, {"success": True, "data": [], "pagination": {"next_offset": 0}})  # noqa: E731
    async with client(stuck) as c:
        try:
            await c.products()
            raise AssertionError("stuck cursor accepted")
        except SupplierAPIError:
            pass
    async with client(lambda r: reply(200, {"success": True, "data": {"foo": 1}})) as c:
        try:
            await c.balance()
            raise AssertionError("unknown /me shape accepted")
        except SupplierAPIError:
            pass


async def check_order_ok() -> None:
    seen = []

    def handler(request):
        seen.append(request)
        return reply(201, ORDER)

    async with client(handler) as c:
        order = await c.create_order("123", "DH-AAAAA-BBBBB", expected_price=190000)
    assert (order.code, order.accounts, order.total_vnd) == ("456", ["mail@x.com | pw"], 190000)
    request = seen[0]
    assert request.headers["Idempotency-Key"] == "DH-AAAAA-BBBBB"
    assert json.loads(request.content) == {
        "product_id": 123, "quantity": 1, "expected_unit_price": 190000
    }

    # Replay (200 + replayed) is the same order, not a second charge.
    replayed = ORDER | {"replayed": True}
    async with client(lambda r: reply(200, replayed)) as c:
        assert (await c.create_order("123", "DH-AAAAA-BBBBB", 190000)).code == "456"


async def check_errors() -> None:
    def failing(status, code):
        return client(lambda r: reply(status, {"success": False, "error": code}))

    cases = {  # (http, code) -> status the worker sees; None = admin review
        (409, "insufficient_balance"): 402,
        (409, "insufficient_stock"): 409,
        (409, "product_unavailable"): 409,
        (409, "price_changed"): None,
        (409, "idempotency_conflict"): None,
        (409, "something_new"): None,
        (404, "product_not_found"): 404,
        (400, "invalid_order"): 400,
        (401, "invalid_api_key"): 401,
        (403, "account_disabled"): 403,
    }
    for (http, code), expected in cases.items():
        async with failing(http, code) as c:
            try:
                await c.create_order("123", "DH-AAAAA-BBBBB", 190000)
                raise AssertionError(f"{code} accepted")
            except SupplierAPIError as exc:
                assert exc.status_code == expected, (code, exc.status_code)
    # Error body as an object works too.
    obj = client(lambda r: reply(409, {"success": False, "error": {"code": "insufficient_balance"}}))
    async with obj as c:
        try:
            await c.create_order("123", "DH-AAAAA-BBBBB", 190000)
        except SupplierAPIError as exc:
            assert exc.status_code == 402

    # No call is made with a bad key, product, or without the synced price.
    async with client(lambda r: (_ for _ in ()).throw(AssertionError("called"))) as c:
        for args in (("123", "x"), ("12 3", "DH-AAAAA-BBBBB", 1), ("123", "DH-AAAAA-BBBBB", None)):
            try:
                await c.create_order(*args)
                raise AssertionError(f"{args} accepted")
            except SupplierAPIError as exc:
                assert exc.status_code is None

    # Delivery missing or malformed: money may be gone, so it must go to review.
    for bad in ([], [""], "x", None):
        broken = {"success": True, "data": ORDER["data"] | {"delivery": bad}}
        async with client(lambda r, b=broken: reply(201, b)) as c:
            try:
                await c.create_order("123", "DH-AAAAA-BBBBB", 190000)
                raise AssertionError(f"delivery {bad!r} accepted")
            except SupplierAPIError as exc:
                assert exc.status_code is None


async def check_retries() -> None:
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    kind_e._sleep = fake_sleep
    keys, calls = [], []

    # timeout, then 500, then 429 (Retry-After), then success: always the same key.
    def flaky(request):
        keys.append(request.headers["Idempotency-Key"])
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        if len(calls) == 2:
            return reply(500, {"success": False, "error": "server_error"})
        return reply(201, ORDER)

    async with client(flaky) as c:
        order = await c.create_order("123", "DH-AAAAA-BBBBB", 190000)
    assert order.code == "456" and len(calls) == 3
    assert set(keys) == {"DH-AAAAA-BBBBB"}, keys

    calls.clear()
    limited = [reply(429, {"success": False, "error": "rate_limited"}, {"Retry-After": "7"}),
               reply(201, ORDER)]
    async with client(lambda r: limited[len(calls.append(1) or calls) - 1]) as c:
        assert (await c.create_order("123", "DH-AAAAA-BBBBB", 190000)).code == "456"
    assert sleeps[-1] == 7, sleeps

    # Still down after the attempts: no status → review, never a refund.
    def down(request):
        raise httpx.ConnectTimeout("down", request=request)

    async with client(down) as c:
        try:
            await c.create_order("123", "DH-AAAAA-BBBBB", 190000)
            raise AssertionError("down accepted")
        except SupplierAPIError as exc:
            assert exc.status_code is None
    async with client(lambda r: reply(500, {"success": False})) as c:
        try:
            await c.create_order("123", "DH-AAAAA-BBBBB", 190000)
            raise AssertionError("500 accepted")
        except SupplierAPIError as exc:
            assert exc.status_code == 500  # worker: not in the refund set → review


def test_kieu_e() -> None:
    for check in (check_products_and_balance, check_order_ok, check_errors, check_retries):
        asyncio.run(check())
        print(check.__name__, "ok")
    # Format guard.
    try:
        KindEClient("short", base_url="https://nguon.example")
        raise AssertionError("short key accepted")
    except SupplierAPIError:
        pass


if __name__ == "__main__":
    test_kieu_e()
