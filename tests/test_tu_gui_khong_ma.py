"""Đơn nguồn chờ kiểm tra, admin tự lấy hàng (nhắn admin nguồn) và tự gửi, không có mã.

Run: pytest tests/test_tu_gui_khong_ma.py
"""

from datetime import UTC, datetime

from sqlalchemy import func, select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)

from app.models.audit import AuditLog
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import Store
from app.models.payment import Delivery, DeliveryStatus
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierProduct,
)
from app.models.user import User
from app.services import supplier_orders


async def seed(maker, status=SupplierOrderStatus.REVIEW):  # noqa: F811
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        user = User(telegram_user_id=7, telegram_chat_id=7, first_name="An", store_id=store.id)
        cat = Category(name="AI", slug="ai", is_active=True)
        s.add_all([user, cat])
        await s.flush()
        p = Product(category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="Gmail",
                    price_vnd=30_000, status=ProductStatus.ACTIVE, store_id=store.id)
        conn = SupplierConnection(store_id=store.id, provider_code="NGUON_A", display_name="Nguồn A",
                                  balance_vnd=500_000)
        s.add_all([p, conn])
        await s.flush()
        mapping = SupplierProduct(supplier_id=conn.id, product_id=p.id, external_product_id="1")
        o = Order(order_code="DH-1", user_id=user.id, status=OrderStatus.PAID, total_vnd=60_000,
                  paid_at=datetime.now(UTC), store_id=store.id)
        o.items = [OrderItem(product_id=p.id, product_name_snapshot="Gmail", unit_price_vnd=30_000,
                             quantity=2, cost_price_vnd_snapshot=20_000, warranty_days_snapshot=0)]
        s.add_all([mapping, o])
        await s.flush()
        s.add(SupplierOrder(supplier_id=conn.id, supplier_product_id=mapping.id, order_id=o.id,
                            status=status, shop_order_id="S1"))
        await s.commit()
        return o.id


async def test_ghi_nhan_da_giao_khong_ma(maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(supplier_orders, "SessionLocal", maker)
    order_id = await seed(maker)
    url = f"/admin-moi/don-hang/{order_id}"
    async with client() as c:
        page = (await c.get(url)).text
        assert "Đã tự gửi, không có mã" in page and "/tu-gui-khong-ma" in page
        r = await c.post(f"{url}/tu-gui-khong-ma", data={"csrf": csrf_of(page)})
        assert r.status_code == 303 and "ok=" in r.headers["location"]
        after = (await c.get(url)).text
        assert "/tu-gui-khong-ma" not in after  # đã giao: hết nút
        assert "Chưa rõ" not in after and "40.000đ" in after and "20.000đ" in after  # giá nhập, lãi 60k − 40k
    async with maker() as s:
        assert await s.scalar(select(Order.status)) == OrderStatus.FULFILLED
        assert await s.scalar(select(SupplierOrder.status)) == SupplierOrderStatus.COMPLETED
        assert await s.scalar(select(SupplierOrder.actual_cost_vnd)) == 40_000  # 2 × 20.000 lúc đặt
        assert await s.scalar(select(Delivery.status)) == DeliveryStatus.SENT
        items = list(await s.scalars(select(InventoryItem)))
        assert len(items) == 2 and all(i.status == InventoryStatus.SOLD and i.cost_vnd == 20_000 for i in items)
        assert await s.scalar(select(SupplierConnection.balance_vnd)) == 500_000  # không trừ số dư nguồn
        assert await s.scalar(select(AuditLog.action)) == "SUPPLIER_REVIEW_MANUAL_SENT"
    async with client() as c:  # bấm lại lần nữa: báo lỗi, không ghi trùng
        page = (await c.get(url)).text
        r = await c.post(f"{url}/tu-gui-khong-ma", data={"csrf": csrf_of(page)})
        assert "loi=" in r.headers["location"]
    async with maker() as s:
        assert await s.scalar(select(func.count(Delivery.id))) == 1


async def test_khong_hien_khi_khong_cho_kiem_tra(maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(supplier_orders, "SessionLocal", maker)
    order_id = await seed(maker, SupplierOrderStatus.CALLING)
    async with client() as c:
        page = (await c.get(f"/admin-moi/don-hang/{order_id}")).text
        assert "/tu-gui-khong-ma" not in page
        r = await c.post(f"/admin-moi/don-hang/{order_id}/tu-gui-khong-ma", data={"csrf": csrf_of(page)})
        assert "loi=" in r.headers["location"]
    async with maker() as s:
        assert await s.scalar(select(Order.status)) == OrderStatus.PAID
