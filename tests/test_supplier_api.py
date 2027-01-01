"""Nguồn "API tùy chỉnh": bot này mua hàng của một shop khác chạy cùng phần mềm qua /api/v1.

Run: pytest tests/test_supplier_api.py
"""

import httpx
import pytest
from test_admin_moi import client as shop_client
from test_admin_moi import maker  # noqa: F401  (fixture maker)

from app.services import shop_client as supplier_api
from app.services.shop_client import CustomApiClient
from app.services.supplier_api import SupplierAPIError
from app.services.supplier_orders import supplier_client

URL = "https://nguon.example/api/v1"


def fake(handler):
    return CustomApiClient("khoa-thu-1234", httpx.MockTransport(handler), URL)


async def test_buys_from_another_shop_running_this_app(maker):  # noqa: F811
    from test_customer_api import seed

    data = await seed(maker)
    async with shop_client(None) as shop:
        async with CustomApiClient(data["raw"], shop._transport, URL) as source:
            before = await source.balance()
            goods = await source.products()
            item = next(p for p in goods if p.stock > 0)
            order = await source.create_order(item.product_id, "don-1")
            assert len(order.accounts) == 1 and order.total_vnd == item.price_vnd
            assert await source.balance() == before - order.total_vnd
            # gọi lại cùng mã đơn của shop: không mua thêm
            again = await source.create_order(item.product_id, "don-1")
            assert again.code == order.code and again.accounts == order.accounts
            assert await source.balance() == before - order.total_vnd
            assert (await source.order(order.code)).accounts == order.accounts


async def test_waits_while_source_is_processing(monkeypatch):
    monkeypatch.setattr(supplier_api, "POLL_SECONDS", 0)
    calls = []

    def handler(request):
        calls.append(request.method)
        assert request.headers["X-API-Key"] == "khoa-thu-1234"
        done = calls.count("GET") >= 2
        return httpx.Response(200, json={"order": {
            "order_code": "A1", "status": "completed" if done else "processing",
            "total_vnd": 9000, "accounts": ["u|p"] if done else []}})

    async with fake(handler) as source:
        order = await source.create_order("7", "don-2")
    assert order.accounts == ["u|p"] and calls == ["POST", "GET", "GET"]


@pytest.mark.parametrize("status", [401, 402, 409, 500])
async def test_http_errors_keep_status(status):
    async with fake(lambda request: httpx.Response(status, json={})) as source:
        with pytest.raises(SupplierAPIError) as error:
            await source.create_order("7", "don-3")
    assert error.value.status_code == status


async def test_unreadable_order_keeps_code_for_manual_check():
    reply = {"order": {"order_code": "A9", "status": "completed", "total_vnd": 1, "accounts": []}}
    async with fake(lambda request: httpx.Response(200, json=reply)) as source:
        with pytest.raises(SupplierAPIError) as error:
            await source.create_order("7", "don-4")
    assert error.value.order_code == "A9" and error.value.status_code is None


def test_address_is_required():
    with pytest.raises(SupplierAPIError):
        supplier_client("CUSTOM", "khoa-thu-1234", None)
