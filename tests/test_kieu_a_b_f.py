"""Kiểu A, B, F: đọc hàng, số dư, mua hàng và lỗi mua hàng (HTTP giả, không cần khoá thật)."""

import json

import httpx
import pytest

from app.services.supplier_api import SupplierAPIError
from app.services.supplier_kinds import kind_f
from app.services.supplier_kinds.kind_a import KindAClient
from app.services.supplier_kinds.kind_b import KindBClient
from app.services.supplier_kinds.kind_f import KindFClient
from app.services.supplier_orders import CLIENTS, supplier_client

URL = "https://nguon.example"
KEY = "k" * 32


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    async def sleep(seconds):
        return None

    monkeypatch.setattr(kind_f, "_sleep", sleep)


def source(cls, routes):
    """routes: (method, path) -> (status, body), hoặc danh sách câu trả lời lần lượt."""
    seen = []

    def handler(request):
        seen.append(request)
        answer = routes[(request.method, request.url.path)]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        return httpx.Response(answer[0], json=answer[1])

    return cls(KEY, httpx.MockTransport(handler), URL + "/"), seen


@pytest.mark.parametrize("code", CLIENTS)
def test_kieu_nao_cung_bat_buoc_co_dia_chi(code):
    with pytest.raises(SupplierAPIError):
        supplier_client(code, KEY)
    assert isinstance(supplier_client(code, KEY, URL), CLIENTS[code])


def test_kieu_la_thi_bao_loi():
    with pytest.raises(SupplierAPIError):
        supplier_client("KHONG_CO", KEY, URL)


async def test_kieu_a():
    order = {"orderCode": "N1", "accounts": ["a|b", "c|d"], "total": 200, "status": "completed"}
    routes = {
        ("GET", "/partner/products"): (200, {"products": [
            {"id": 5, "name": "Gói", "price": 100, "stock": 3}, {"id": "x", "name": "Sai mã"}]}),
        ("GET", "/partner/balance"): (200, {"balance": 900}),
        ("POST", "/partner/orders"): (200, {"order": order}),
        ("GET", "/partner/orders/N1"): (200, {"order": order}),
    }
    client, seen = source(KindAClient, routes)
    assert [(p.product_id, p.price_vnd, p.stock) for p in await client.products()] == [(5, 100, 3)]
    assert await client.balance() == 900
    # mã sản phẩm lưu trong database là chữ
    bought = await client.create_order("5", "DH-1", quantity=2)
    assert (bought.code, bought.accounts, bought.total_vnd) == ("N1", ["a|b", "c|d"], 200)
    assert seen[-1].headers["X-API-Key"] == KEY
    assert json.loads(seen[-1].content) == {"productId": 5, "qty": 2, "shopOrderId": "DH-1"}
    assert (await client.order("N1")).accounts == ["a|b", "c|d"]
    routes[("POST", "/partner/orders")] = (402, {})
    with pytest.raises(SupplierAPIError) as error:
        await client.create_order("5", "DH-2")
    assert error.value.status_code == 402


async def test_kieu_b():
    order = {"success": True, "order_id": "N2", "items": ["a|b"], "total_price": 100}
    routes = {
        ("GET", "/api/products"): (200, {"success": True, "products": [
            {"id": "g1", "name": "Gói", "price": 100, "stock": 3}, {"id": "g2"}]}),
        ("POST", "/api/wallet/balance"): (200, {"success": True, "balance": 900}),
        ("POST", "/api/orders"): (200, order),
        ("GET", "/api/orders/N2"): (200, order),
    }
    client, seen = source(KindBClient, routes)
    assert [(p.product_id, p.stock) for p in await client.products()] == [("g1", 3)]
    assert await client.balance() == 900
    bought = await client.create_order("g1", "DH-1")
    assert (bought.code, bought.accounts, bought.total_vnd) == ("N2", ["a|b"], 100)
    assert json.loads(seen[-1].content) == {"product_id": "g1", "quantity": 1}
    assert (await client.order("N2")).code == "N2"
    for answer, status in (((409, {}), 409), ((200, order | {"items": None}), None)):
        routes[("POST", "/api/orders")] = answer
        with pytest.raises(SupplierAPIError) as error:
            await client.create_order("g1", "DH-2")
        assert error.value.status_code == status


async def test_kieu_f():
    routes = {
        ("GET", "/me"): (200, {"balance": 900}),
        ("GET", "/catalog"): (200, {"items": [
            {"kind": "account", "product_id": 7, "name": "Gói", "unit_price": 100, "available": 50,
             "max_quantity": 10},
            {"kind": "khac", "product_id": 8, "name": "Loại khác", "unit_price": 1, "available": 1},
        ]}),
        ("POST", "/orders"): [(500, {}), (200, {"order_id": "N3", "status": "pending"})],
        ("GET", "/orders/N3"): (200, {"order_id": "N3", "status": "completed", "accounts": ["a|b"]}),
    }
    client, seen = source(KindFClient, routes)
    assert await client.balance() == 900
    assert [(p.product_id, p.stock) for p in await client.products()] == [("7", 10)]
    bought = await client.create_order("7", "DH-1", expected_price=100)
    assert (bought.code, bought.accounts, bought.total_vnd) == ("N3", ["a|b"], 100)
    posts = [r for r in seen if r.method == "POST"]
    assert [r.headers["Idempotency-Key"] for r in posts] == ["shop-DH-1"] * 2
    assert posts[0].headers["Authorization"] == f"Bearer {KEY}"
    # đã trừ tiền thì không được coi là từ chối sạch
    for charged, status in ((False, 409), (True, None)):
        routes[("POST", "/orders")] = (409, {"error_code": "x", "charged": charged})
        with pytest.raises(SupplierAPIError) as error:
            await client.create_order("7", "DH-2", expected_price=100)
        assert error.value.status_code == status
