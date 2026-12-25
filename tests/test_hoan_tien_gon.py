"""Hoàn tiền gọn: hoàn vào số dư bot một bước, hoặc chuyển khoản theo ảnh QR.

Run: pytest tests/test_hoan_tien_gon.py
"""

from datetime import UTC, datetime

from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)

from app.core.security import encrypt_secret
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
from app.models.payment import Delivery, DeliveryStatus, Wallet, WalletLedger
from app.models.user import User
from app.models.warranty import WarrantyClaim, WarrantyRefund, WarrantyStatus
from app.services.revenue_summary import revenue_summary
from app.web.moi import refund as refund_page

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


async def seed(maker, n=1):  # noqa: F811
    now = datetime.now(UTC)
    ids = []
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        user = User(telegram_user_id=7, telegram_chat_id=7, first_name="An", store_id=store.id)
        cat = Category(name="AI", slug="ai", is_active=True)
        s.add_all([user, cat])
        await s.flush()
        p = Product(category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="GPT",
                    price_vnd=100_000, status=ProductStatus.ACTIVE, store_id=store.id)
        s.add(p)
        await s.flush()
        for i in range(n):
            o = Order(order_code=f"DH-{i}", user_id=user.id, status=OrderStatus.FULFILLED,
                      total_vnd=100_000, paid_at=now, delivered_at=now, store_id=store.id)
            o.items = [OrderItem(product_id=p.id, product_name_snapshot="GPT",
                                 unit_price_vnd=100_000, quantity=1,
                                 cost_price_vnd_snapshot=60_000, warranty_days_snapshot=30)]
            s.add(o)
            await s.flush()
            inv = InventoryItem(product_id=p.id, encrypted_payload=encrypt_secret("tk"),
                                status=InventoryStatus.SOLD, sold_order_id=o.id, cost_vnd=60_000)
            s.add(inv)
            await s.flush()
            s.add(Delivery(order_id=o.id, inventory_item_id=inv.id, status=DeliveryStatus.SENT,
                           sent_at=now))
            ids.append(o.id)
        await s.commit()
    return ids


async def test_hoan_vao_so_du_bot(maker, monkeypatch):  # noqa: F811
    sent = []

    async def fake_send(**kw):
        sent.append(kw["text"])

    monkeypatch.setattr(refund_page, "send_for_bot_user", fake_send)
    (order_id,) = await seed(maker)
    url = f"/admin-moi/don-hang/{order_id}/hoan-tien"
    async with client() as c:
        csrf = csrf_of((await c.get(url)).text)
        r = await c.post(url, data={"csrf": csrf, "reason": "Tài khoản lỗi", "amount_vnd": "70000",
                                    "cach": "vi"})
        assert r.status_code == 303 and "ok=" in r.headers["location"]
        done = (await c.get(url)).text
        listing = (await c.get("/admin-moi/don-hang")).text
    assert "Số dư trong bot" in done and "70.000đ" in done
    assert sent and "số dư bot" in sent[0]
    async with maker() as s:
        assert (await s.scalar(select(Wallet.balance_vnd))) == 70_000
        assert (await s.scalar(select(WalletLedger.idempotency_key))).startswith("warranty-wallet:")
        assert (await s.scalar(select(WarrantyClaim.status))) == WarrantyStatus.REFUNDED
        assert (await s.scalar(select(WarrantyRefund.transferred_at))) is not None
    # nguồn đã hoàn tiền nhập theo tỷ lệ (60k × 70/100 = 42k): lãi = 100 − 60 − 70 + 42 = 12k;
    # tiền hoàn chỉ trừ một lần dù vừa có WarrantyRefund vừa có tiền vào ví
    assert "Lãi 12.000đ" in listing and "Hoàn 70.000đ" in listing
    async with maker() as s:
        (today,) = (await revenue_summary(s))["daily"]
    got = (today["revenue_vnd"], today["cost_vnd"], today["refunds_vnd"])
    assert got == (30_000, 18_000, 70_000)


async def test_hoan_qua_qr(maker, monkeypatch):  # noqa: F811
    async def fake_send(**kw):
        pass

    monkeypatch.setattr(refund_page, "send_for_bot_user", fake_send)
    (order_id,) = await seed(maker)
    url = f"/admin-moi/don-hang/{order_id}/hoan-tien"
    async with client() as c:
        csrf = csrf_of((await c.get(url)).text)
        missing = await c.post(url, data={"csrf": csrf, "reason": "Hết hàng đổi",
                                          "amount_vnd": "100000", "cach": "qr"})
        assert "loi=" in missing.headers["location"]  # thiếu ảnh QR: báo lỗi, chưa mở phiếu
        r = await c.post(url, data={"csrf": csrf, "reason": "Hết hàng đổi",
                                    "amount_vnd": "100000", "cach": "qr"},
                         files={"qr": ("qr.png", PNG, "image/png")})
        assert "ok=" in r.headers["location"]
        waiting = (await c.get(url)).text
        assert "/qr\"" in waiting and "Đã chuyển khoản" in waiting
        async with maker() as s:
            claim_id = await s.scalar(select(WarrantyClaim.id))
        qr = await c.get(f"{url}/{claim_id}/qr")
        assert qr.content == PNG and qr.headers["content-type"] == "image/png"
        ok = await c.post(f"{url}/{claim_id}/da-chuyen", data={"csrf": csrf})  # không cần mã GD
        assert "ok=" in ok.headers["location"]
    async with maker() as s:
        assert (await s.scalar(select(WarrantyClaim.status))) == WarrantyStatus.REFUNDED
        assert (await s.scalar(select(Wallet.id))) is None  # không đụng ví
