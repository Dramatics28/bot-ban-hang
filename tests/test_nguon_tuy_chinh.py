"""Trọn luồng nguồn "API tùy chỉnh": thêm nguồn trên web, tạo sản phẩm, khách mua thì bot tự nhập.

Run: pytest tests/test_nguon_tuy_chinh.py
"""

import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)

from app.core.security import decrypt_secret
from app.models.catalog import Category, InventoryItem, Product
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import Store
from app.models.payment import Wallet
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierProduct,
)
from app.models.user import User
from app.services import supplier_orders
from app.services.shop_client import CustomApiClient
from app.web import suppliers
from app.web.moi import sources

URL = "https://nguon.example/api/v1"


@pytest.mark.parametrize("in_stock", [True, False])
async def test_add_source_import_product_and_buy(maker, monkeypatch, in_stock):  # noqa: F811
    bought = []

    def handler(request):
        path = request.url.path.removeprefix("/api/v1")
        if path == "/me":
            return httpx.Response(200, json={"balance_vnd": 500_000})
        if path == "/products":
            return httpx.Response(200, json={"products": [
                {"id": "m1", "name": "Gói A 1 tháng", "price_vnd": 20_000, "stock": 5}]})
        assert request.headers["x-expected-price"] == "20000"
        bought.append(json.loads(request.content))
        if not in_stock:
            return httpx.Response(409, json={"error": {"code": "out_of_stock"}})
        return httpx.Response(201, json={"order": {
            "order_code": "N-1", "status": "completed", "total_vnd": 40_000,
            "accounts": ["a|1", "b|2"]}})

    def fake_client(code, key, base_url=None):
        assert (code, base_url) == ("CUSTOM", URL)
        return CustomApiClient(key, httpx.MockTransport(handler), base_url)

    for module in (sources, suppliers, supplier_orders):
        monkeypatch.setattr(module, "supplier_client", fake_client)
    monkeypatch.setattr(supplier_orders, "SessionLocal", maker)

    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        user = User(telegram_user_id=7, telegram_chat_id=7, store_id=store.id)
        category = Category(name="AI", slug="ai", is_active=True, store_id=store.id)
        s.add_all([user, category])
        await s.flush()
        s.add(Wallet(user_id=user.id, balance_vnd=0))
        await s.commit()

    async with client() as c:
        csrf = csrf_of((await c.get("/admin-moi/nguon-api")).text)
        added = await c.post("/admin-moi/nguon-api/them", data={
            "csrf": csrf, "display_name": "Nguồn A", "kind": "CUSTOM", "api_key": "khoa-thu-1234567890abcd",
            "base_url": URL})
        assert added.status_code == 303 and "ok=" in added.headers["location"], added.headers
        async with maker() as s:
            conn = await s.scalar(select(SupplierConnection))
            assert conn.balance_vnd == 500_000 and conn.catalog_snapshot[0]["id"] == "m1"
        base = f"/admin-moi/nguon-api/{conn.id}"
        made = await c.post(f"{base}/tao-nhanh", data={
            "csrf": csrf, "external_product_id": "m1", "category_id": str(category.id),
            "markup_vnd": "10000", "auto_price": "true"})
        assert "ok=" in made.headers["location"], made.headers
        async with maker() as s:
            product = await s.scalar(select(Product))
            mapping = await s.scalar(select(SupplierProduct))
            assert product.price_vnd == 30_000 and mapping.supplier_price_vnd == 20_000
            mapping.is_enabled = True
            order = Order(order_code="DH-1", user_id=user.id, status=OrderStatus.PAID,
                          total_vnd=60_000, paid_at=datetime.now(UTC), store_id=store.id)
            order.items = [OrderItem(
                product_id=product.id, product_name_snapshot=product.name, unit_price_vnd=30_000,
                quantity=2, cost_price_vnd_snapshot=20_000, warranty_days_snapshot=0)]
            s.add(order)
            await s.flush()
            s.add(SupplierOrder(supplier_id=conn.id, supplier_product_id=mapping.id,
                                order_id=order.id, shop_order_id="S1",
                                status=SupplierOrderStatus.PENDING))
            await s.commit()
        assert await supplier_orders.process_supplier_orders() == 1
        assert bought == [{"product_id": "m1", "quantity": 2, "client_ref": "S1"}]
        for page in (base, f"{base}/hang", f"{base}/don", f"{base}/ket-noi", "/admin-moi/so-sanh-gia",
                     f"/admin-moi/san-pham/{product.id}", f"/admin-moi/don-hang/{order.id}",
                     f"/admin-moi/khach-hang/{user.id}", "/admin-moi"):
            assert (await c.get(page)).status_code == 200, page

    async with maker() as s:
        job = await s.scalar(select(SupplierOrder))
        items = [decrypt_secret(i.encrypted_payload) for i in await s.scalars(select(InventoryItem))]
        wallet = await s.scalar(select(Wallet.balance_vnd))
        if in_stock:
            assert (job.status, job.actual_cost_vnd) == (SupplierOrderStatus.COMPLETED, 40_000)
            assert sorted(items) == ["a|1", "b|2"] and wallet == 0
        else:  # nguồn hết hàng: chưa mua gì, tiền về ví khách
            assert job.status == SupplierOrderStatus.OUT_OF_STOCK
            assert items == [] and wallet == 60_000
