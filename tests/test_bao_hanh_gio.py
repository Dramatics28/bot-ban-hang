"""Bảo hành theo giờ: món bảo hành 2 giờ thì khách thấy "2 giờ", và hết hạn đúng sau 2 giờ.

Run: pytest tests/test_bao_hanh_gio.py
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)
from test_bo_web_cu import _product

from app.bot.handlers import _product_content
from app.core.security import encrypt_secret
from app.models.catalog import InventoryItem, InventoryStatus, Product
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import BotInstance
from app.models.payment import Delivery, DeliveryStatus, Wallet
from app.models.user import User
from app.models.warranty import WarrantyCoverage
from app.services.orders import build_delivery_message, create_pending_order
from app.services.warranty import WarrantyError, open_claim
from app.services.warranty_time import warranty_label


def test_chu_bao_hanh():
    assert warranty_label(0, 2) == "2 giờ"
    assert warranty_label(3, 0) == "3 ngày"
    assert warranty_label(1, 12) == "1 ngày 12 giờ"
    assert warranty_label(0, 0) == "0 ngày"
    assert warranty_label(0, 2, "en") == "2 hours"
    message = build_delivery_message(
        product_name="A", delivery_payload="a|b", warranty_days=0, warranty_hours=2
    )
    assert "Bảo hành <b>2 giờ</b>" in message


async def test_nhap_gio_roi_khach_thay_gio(maker):  # noqa: F811
    async with maker() as s:
        store, cat, p = await _product(s, warranty_days=2)
        s.add(BotInstance(store_id=store.id, display_name="A", telegram_bot_id=99))
        user = User(telegram_user_id=7, telegram_chat_id=7, first_name="An", store_id=store.id)
        s.add_all([user, InventoryItem(product_id=p.id, encrypted_payload=encrypt_secret("tk"),
                                       status=InventoryStatus.AVAILABLE)])
        await s.flush()
        s.add(Wallet(user_id=user.id, balance_vnd=10_000))
        await s.commit()
        pid, cid, uid = p.id, cat.id, user.id
    async with client() as c:
        page = (await c.get(f"/admin-moi/san-pham/{pid}")).text
        assert 'name="warranty_hours"' in page
        r = await c.post(f"/admin-moi/san-pham/{pid}", data={
            "csrf": csrf_of(page), "category_id": str(cid), "name": "Gói", "price_vnd": "2000",
            "product_status": "ACTIVE", "is_available": "true",
            "warranty_days": "0", "warranty_hours": "2"})
        assert "ok=" in r.headers["location"], r.headers["location"]
    async with maker() as s:
        p = await s.get(Product, pid)
        assert (p.warranty_days, p.warranty_hours) == (0, 2)
        text = (await _product_content(s, 99, pid, "vi"))[0]
        assert "Bảo hành: 2 giờ<" in text
        order = await create_pending_order(s, user_id=uid, product_id=pid)
        assert order.items[0].warranty_text == "2 giờ"


@pytest.mark.parametrize("hours_ago, ok", [(1, True), (3, False)])
async def test_het_han_sau_hai_gio(maker, hours_ago, ok):  # noqa: F811
    at = datetime.now(UTC) - timedelta(hours=hours_ago)
    async with maker() as s:
        store, _, p = await _product(s)
        user = User(telegram_user_id=7, telegram_chat_id=7, first_name="An", store_id=store.id)
        s.add(user)
        await s.flush()
        order = Order(order_code="DH-1", user_id=user.id, status=OrderStatus.FULFILLED,
                      total_vnd=1000, paid_at=at, delivered_at=at, store_id=store.id)
        order.items = [OrderItem(product_id=p.id, product_name_snapshot="Gói", unit_price_vnd=1000,
                                 quantity=1, warranty_days_snapshot=0, warranty_hours_snapshot=2)]
        s.add(order)
        await s.flush()
        stock = InventoryItem(product_id=p.id, encrypted_payload=encrypt_secret("tk"),
                              status=InventoryStatus.SOLD, sold_order_id=order.id)
        s.add(stock)
        await s.flush()
        s.add(Delivery(order_id=order.id, inventory_item_id=stock.id, status=DeliveryStatus.SENT,
                       sent_at=at))
        await s.commit()
        if not ok:
            with pytest.raises(WarrantyError, match="đã kết thúc"):
                await open_claim(s, order.id, "Tài khoản lỗi")
            return
        await open_claim(s, order.id, "Tài khoản lỗi")
        cover = await s.scalar(select(WarrantyCoverage))
        assert cover.warranty_expires_at.replace(tzinfo=UTC) == at + timedelta(hours=2)
    async with client() as c:
        assert "2 giờ" in (await c.get(f"/admin-moi/don-hang/{order.id}")).text
