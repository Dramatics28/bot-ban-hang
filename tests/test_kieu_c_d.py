"""Mocked-HTTP checks for API kinds C and D.

Run: python tests/test_kieu_c_d.py (no network, no keys, no database).
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.supplier_api import SupplierAPIError  # noqa: E402
from app.services.supplier_kinds.kind_c import KindCClient  # noqa: E402
from app.services.supplier_kinds.kind_d import KindDClient  # noqa: E402

KEY_A = "a" * 64
KEY_B = "b" * 48
URL = "https://nguon.example"


def transport(routes: dict, seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = routes[(request.method, request.url.path)]
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


async def check_kieu_c() -> None:
    seen: list[httpx.Request] = []
    routes = {
        ("GET", "/api/products"): (200, {"success": True, "products": [
            {"id": 60, "name": " API TEST ", "price_vnd": 100, "stock": 145},
            {"id": 86, "name": "Hết hàng", "price_vnd": 5000, "stock": 0},
            {"id": "x", "name": "Sai mã", "price_vnd": 1, "stock": 1},
            {"id": 9, "name": "Thiếu giá", "stock": 3},
        ]}),
        ("GET", "/api/balance"): (200, {"success": True, "balance_vnd": 7900, "balance_usdt": 0}),
        ("POST", "/api/buy"): (200, {"success": True, "order": {
            "order_group": "ORD1", "quantity": 1, "total_items": 1,
            "total_price": 100, "currency": "VND"}, "items": ["user@example.com | pw"]}),
    }
    async with KindCClient(KEY_A, transport(routes, seen), URL) as client:
        products = await client.products()
        assert [(p.product_id, p.name, p.price_vnd, p.stock) for p in products] == [
            ("60", "API TEST", 100, 145), ("86", "Hết hàng", 5000, 0),
        ], products
        assert await client.balance() == 7900
        order = await client.create_order("60", "DH-TEST-1")
    assert (order.code, order.accounts, order.total_vnd) == (
        "ORD1", ["user@example.com | pw"], 100
    ), order
    buy = seen[-1]
    assert buy.headers["X-API-Key"] == KEY_A
    assert json.loads(buy.content) == {"product_id": 60, "quantity": 1, "currency": "vnd"}

    # Documented: insufficient balance / no stock -> HTTP 400 -> the worker refunds.
    routes[("POST", "/api/buy")] = (400, {"success": False, "error": "Insufficient balance"})
    async with KindCClient(KEY_A, transport(routes, seen), URL) as client:
        try:
            await client.create_order("60", "DH-TEST-2")
            raise AssertionError("expected failure")
        except SupplierAPIError as exc:
            assert exc.status_code == 400, exc.status_code

    # HTTP 200 without items: money may be spent -> no status code -> the worker sends to review.
    routes[("POST", "/api/buy")] = (200, {"success": True, "order": {
        "order_group": "ORD1", "total_price": 100, "currency": "VND"}, "items": []})
    async with KindCClient(KEY_A, transport(routes, seen), URL) as client:
        try:
            await client.create_order("60", "DH-TEST-3")
            raise AssertionError("expected failure")
        except SupplierAPIError as exc:
            assert exc.status_code is None, exc.status_code

    try:
        KindCClient("bad key\n", base_url=URL)
        raise AssertionError("bad key accepted")
    except SupplierAPIError:
        pass
    print("kieu_c ok")


async def check_kieu_d() -> None:
    seen: list[httpx.Request] = []
    base = "/shop/api"
    routes = {
        ("GET", base + "/products"): (200, {"success": True, "walletCurrency": "VND", "products": [
            {"_id": "aaaa1111", "product_name": " SLOT 25k ", "pricing": 1200000,
             "walletCurrency": "VND", "stats": {"available": 3}},
            {"_id": "bbbb2222", "product_name": "Hết", "pricing": 3000,
             "walletCurrency": "VND", "stats": {"available": 0}},
            {"_id": "usd00001", "product_name": "USDT", "pricing": 2,
             "walletCurrency": "USDT", "stats": {"available": 9}},
            {"_id": "bad id!", "product_name": "Sai mã", "pricing": 1, "stats": {"available": 1}},
            {"_id": "nostats1", "product_name": "Thiếu tồn", "pricing": 1},
        ]}),
        ("GET", base + "/balance"): (200, {"success": True, "walletCurrency": "VND",
                                          "balance": 250000}),
        ("POST", base + "/purchase"): (200, {
            "success": True, "walletCurrency": "VND", "orderCode": "1029", "quantity": 1,
            "finalQuantity": 1, "amount": 50000, "balance": 200000,
            "deliveredAccounts": [{"productItemId": "55012", "raw": "mail@x.com|s3cr3t"}]}),
    }
    async with KindDClient(KEY_B, transport(routes, seen), URL + base) as client:
        products = await client.products()
        assert [(p.product_id, p.name, p.price_vnd, p.stock) for p in products] == [
            ("aaaa1111", "SLOT 25k", 1200000, 3), ("bbbb2222", "Hết", 3000, 0)
        ], products
        assert await client.balance() == 250000
        order = await client.create_order("aaaa1111", "DH-TEST-1")
    assert (order.code, order.accounts, order.total_vnd) == (
        "1029", ["mail@x.com|s3cr3t"], 50000
    ), order
    purchase = seen[-1]
    assert purchase.url.host == "nguon.example" and purchase.url.scheme == "https"
    assert purchase.headers["Authorization"] == "Bearer " + KEY_B
    assert purchase.headers["Idempotency-Key"] == "DH-TEST-1"
    assert json.loads(purchase.content) == {"product_id": "aaaa1111", "quantity": 1}

    routes[("POST", base + "/purchase")] = (400, {"success": False,
                                                  "message": "insufficient balance"})
    async with KindDClient(KEY_B, transport(routes, seen), URL + base) as client:
        try:
            await client.create_order("aaaa1111", "DH-TEST-2")
            raise AssertionError("expected failure")
        except SupplierAPIError as exc:
            assert exc.status_code == 400, exc.status_code

    routes[("POST", base + "/purchase")] = (200, {
        "success": True, "walletCurrency": "VND", "orderCode": "1030", "amount": 50000,
        "deliveredAccounts": [{"user": "a", "password": "b"}]})
    async with KindDClient(KEY_B, transport(routes, seen), URL + base) as client:
        try:
            await client.create_order("aaaa1111", "DH-TEST-3")
            raise AssertionError("expected failure")
        except SupplierAPIError as exc:
            assert exc.status_code is None, exc.status_code

    routes[("GET", base + "/balance")] = (200, {"success": True, "walletCurrency": "USDT",
                                               "balance": 10})
    async with KindDClient(KEY_B, transport(routes, seen), URL + base) as client:
        try:
            await client.balance()
            raise AssertionError("USDT wallet accepted")
        except SupplierAPIError:
            pass
    print("kieu_d ok")


def test_kieu_c_d() -> None:
    asyncio.run(check_kieu_c())
    asyncio.run(check_kieu_d())


if __name__ == "__main__":
    test_kieu_c_d()
