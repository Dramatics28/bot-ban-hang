"""Trang Hôm nay: "Tuần này" tính từ thứ Hai, "Tháng này" từ ngày 1, theo giờ Việt Nam."""

import re
from datetime import UTC, datetime

import pytest
from test_admin_moi import client, maker  # noqa: F401

from app.models.catalog import Category, Product, ProductType
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import Store
from app.models.user import User
from app.web.moi import overview

# (giờ UTC trả tiền, doanh thu); giá nhập luôn 1.000đ. Giờ VN = UTC + 7.
PAID = [
    (datetime(2026, 11, 30, 16, 59, tzinfo=UTC), 100_000),  # 23:59 30/11 VN: tháng trước
    (datetime(2026, 11, 30, 17, 0, tzinfo=UTC), 200_000),  # 00:00 01/12 VN: tháng này
    (datetime(2026, 12, 20, 16, 59, tzinfo=UTC), 400_000),  # 23:59 Chủ Nhật 20/12
    (datetime(2026, 12, 20, 17, 0, tzinfo=UTC), 800_000),  # 00:00 thứ Hai 21/12
    (datetime(2026, 12, 24, 3, 0, tzinfo=UTC), 1_600_000),  # thứ Năm 24/12
]


@pytest.mark.parametrize(
    "now, week, month",
    [
        (datetime(2026, 12, 24, 6, 0, tzinfo=UTC), (2_400_000, 2), (3_000_000, 4)),
        # thứ Hai đầu tuần: chỉ có đơn của ngày hôm đó
        (datetime(2026, 12, 20, 18, 0, tzinfo=UTC), (800_000, 1), (1_400_000, 3)),
        # ngày 1 (thứ Ba): tuần vẫn gồm thứ Hai 30/11, tháng bắt đầu lại
        (datetime(2026, 12, 1, 6, 0, tzinfo=UTC), (300_000, 2), (200_000, 1)),
    ],
)
async def test_tuan_nay_thang_nay(maker, monkeypatch, now, week, month):  # noqa: F811
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(overview, "datetime", Clock)
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        category = Category(store_id=store.id, name="A", slug="a")
        user = User(telegram_user_id=1, telegram_chat_id=1)
        s.add_all([category, user])
        await s.flush()
        product = Product(
            store_id=store.id, category_id=category.id, name="P", price_vnd=1,
            product_type=ProductType.AUTO_STOCK,
        )  # fmt: skip
        s.add(product)
        await s.flush()
        for i, (at, total) in enumerate(PAID):
            if at > now:
                continue
            item = OrderItem(
                product_id=product.id, product_name_snapshot="P", unit_price_vnd=total,
                cost_price_vnd_snapshot=1_000, quantity=1,
            )  # fmt: skip
            s.add(
                Order(
                    order_code=f"T{i}", user_id=user.id, status=OrderStatus.FULFILLED,
                    total_vnd=total, paid_at=at, items=[item],
                )  # fmt: skip
            )
        await s.commit()
    async with client() as c:
        page = (await c.get("/admin-moi")).text
    money = lambda v: f"{v:,}đ".replace(",", ".")  # noqa: E731
    for label, (revenue, orders) in (("Tuần này", week), ("Tháng này", month)):
        pattern = rf'<span>{label}(?:</span>| )<b class="num">([^<]+)</b>(.*?)</span>'
        found = re.findall(pattern, page)
        assert found, label
        for shown, profit in found:
            assert shown == money(revenue)
            assert money(revenue - orders * 1_000) in profit
    assert "<span>7 ngày" not in page and "<span>30 ngày" not in page
