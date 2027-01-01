"""Ba lỗi trên shop: tiền vào mà không ai được báo, "Khách đã nhận" bỏ sót tài khoản, danh sách xử
lý tay thiếu đơn. Chạy: pytest tests/test_ba_loi_don_hang.py
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import AdminNotification, BotInstance
from app.models.payment import (
    Delivery,
    DeliveryStatus,
    PaymentAttempt,
    PaymentEvent,
    PaymentKind,
    PaymentMatchStatus,
    PaymentStatus,
    WalletLedger,
)
from app.services.admin_overview import count_manual_waiting
from app.services.payments import process_provider_transaction
from app.web.admin import resolve_delivery_review
from app.web.moi.finance import NEED
from tests.test_ma_ck_khoang_trang import CODE, OTHER, shop, topup  # noqa: F401


async def new_order(s, account, user, store, *, status, attempt, minutes=10, quantity=1):
    cat = Category(name="AI", slug="ai", store_id=store.id)
    s.add(cat)
    await s.flush()
    product = Product(
        category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="A",
        status=ProductStatus.ACTIVE, price_vnd=50_000,
    )
    s.add(product)
    await s.flush()
    expires = datetime.now(UTC) + timedelta(minutes=minutes)
    order = Order(
        store_id=store.id, payment_account_id=account.id, order_code="DH-1", user_id=user.id,
        total_vnd=50_000, expires_at=expires, status=status,
        items=[OrderItem(
            product_id=product.id, product_name_snapshot="A", unit_price_vnd=50_000,
            quantity=quantity,
        )],
        payment_attempts=[PaymentAttempt(
            payment_account_id=account.id, kind=PaymentKind.ORDER, user_id=user.id,
            payment_code=CODE, expected_vnd=50_000, status=attempt, expires_at=expires,
        )],
    )
    s.add(order)
    await s.flush()
    return order, product


async def notices(maker):
    async with maker() as s:
        return list(await s.scalars(
            select(AdminNotification).where(AdminNotification.telegram_pending.is_(True))
        ))


@pytest.mark.parametrize(
    ("status", "attempt", "minutes", "amount", "match", "words"),
    [
        (OrderStatus.PENDING_PAYMENT, PaymentStatus.PENDING, 10, 49_000,
         PaymentMatchStatus.AMOUNT_MISMATCH, "đang chờ thanh toán"),
        (OrderStatus.EXPIRED, PaymentStatus.EXPIRED, -5, 50_000,
         PaymentMatchStatus.EXPIRED, "đã hết hạn"),
        (OrderStatus.CANCELLED, PaymentStatus.CANCELLED, 10, 50_000,
         PaymentMatchStatus.UNMATCHED, "đã huỷ"),
        (OrderStatus.FULFILLED, PaymentStatus.PAID, 10, 50_000,
         PaymentMatchStatus.UNMATCHED, "đã nhận tiền từ trước"),
    ],
)
async def test_tien_vao_khong_xu_ly_duoc_thi_nhan_admin(
    shop, status, attempt, minutes, amount, match, words  # noqa: F811
):
    maker, bank, account, users, store = shop
    async with maker() as s:
        order, _ = await new_order(
            s, account, users[0], store, status=status, attempt=attempt, minutes=minutes
        )
        await s.commit()
    await bank(f"GD {CODE}", amount=amount)
    await bank(f"GD {CODE}", amount=amount)  # ngân hàng gửi lại: không báo lần hai
    (note,) = await notices(maker)
    assert "DH-1" in note.title and words in note.message
    async with maker() as s:
        event = await s.scalar(select(PaymentEvent))
        assert event.match_status == match and match in NEED
        assert event.payment_attempt_id is not None
        assert (await s.get(Order, order.id)).status == status
        assert not await s.scalar(select(func.count()).select_from(WalletLedger))


async def test_nap_vi_da_huy_cung_bao(shop):  # noqa: F811
    maker, bank, account, users, store = shop
    attempt_id = await topup(maker, account, users[0])
    async with maker() as s:
        s.add(BotInstance(store_id=store.id, display_name="Bot", is_default=True))
        (await s.get(PaymentAttempt, attempt_id)).status = PaymentStatus.CANCELLED
        await s.commit()
    await bank(f"GD {CODE}")
    (note,) = await notices(maker)
    assert "chưa cộng ví" in note.title


async def test_tien_la_hoac_kenh_khong_ghep_thi_khong_bao(shop):  # noqa: F811
    maker, bank, account, users, _ = shop
    await topup(maker, account, users[0])
    await bank("tien an trua")
    async with maker() as s:  # webhook chung khi shop có nhiều tài khoản: không được ghép đơn
        await process_provider_transaction(
            s, transaction_id="FT9", direction="IN", amount_vnd=50_000, description=CODE,
            raw_payload={}, allow_unscoped_match=False,
        )
        await s.commit()
    assert await notices(maker) == []


async def test_khach_da_nhan_don_nhieu_tai_khoan(shop):  # noqa: F811
    maker, _, account, users, store = shop
    async with maker() as s:
        order, product = await new_order(
            s, account, users[0], store, status=OrderStatus.PAID, attempt=PaymentStatus.PAID,
            quantity=3,
        )
        mine = [
            InventoryItem(
                product_id=product.id, encrypted_payload=b"x", status=InventoryStatus.RESERVED,
                reserved_order_id=order.id,
            )
            for _ in range(3)
        ]
        other = InventoryItem(
            product_id=product.id, encrypted_payload=b"y", status=InventoryStatus.AVAILABLE
        )
        s.add_all([*mine, other])
        await s.flush()
        s.add(Delivery(
            order_id=order.id, inventory_item_id=mine[0].id, status=DeliveryStatus.REVIEW
        ))
        await s.commit()
        assert await count_manual_waiting(s) == 1
        await resolve_delivery_review(order.id, "admin", s, "delivered")
    async with maker() as s:
        assert await count_manual_waiting(s) == 0
        for item in mine:
            row = await s.get(InventoryItem, item.id)
            assert (row.status, row.sold_order_id, row.reserved_order_id) == (
                InventoryStatus.SOLD, order.id, None,
            )
        assert (await s.get(InventoryItem, other.id)).status == InventoryStatus.AVAILABLE


async def test_chuyen_lan_hai_vao_don_da_hoan_khong_bao_khach_la_da_cong(  # noqa: F811
    shop, monkeypatch  # noqa: F811
):
    maker, bank, account, users, store = shop
    sent = []

    async def fake_send(**kwargs):
        sent.append(kwargs["text"])

    monkeypatch.setattr("app.web.webhooks.send_for_bot_user", fake_send)
    async with maker() as s:
        await new_order(  # kho trống: tiền tới lần đầu được hoàn vào ví
            s, account, users[0], store, status=OrderStatus.PENDING_PAYMENT,
            attempt=PaymentStatus.PENDING,
        )
        await s.commit()
    await bank(CODE)
    assert len(sent) == 1
    await bank(CODE, tx="FT2")
    assert len(sent) == 1
    async with maker() as s:
        assert await s.scalar(select(func.sum(WalletLedger.amount_vnd))) == 50_000
        note = await s.scalar(
            select(AdminNotification).where(AdminNotification.title.contains("chưa xử lý"))
        )
        assert note.entity_type == "payment_attempt"  # chỉ admin, không gửi nhân viên giao đơn


@pytest.mark.parametrize(
    ("description", "count"), [(f"GD {CODE}", 1), (f"GD {CODE} {OTHER}", 0)]
)
async def test_ma_da_dong_lau_van_bao_con_hai_ma_thi_khong_doan(  # noqa: F811
    shop, description, count  # noqa: F811
):
    maker, bank, account, users, store = shop
    async with maker() as s:
        order, _ = await new_order(
            s, account, users[0], store, status=OrderStatus.FULFILLED, attempt=PaymentStatus.PAID
        )
        order.payment_attempts[0].created_at = datetime.now(UTC) - timedelta(days=90)
        await s.commit()
    other_id = await topup(maker, account, users[1], OTHER)
    async with maker() as s:
        (await s.get(PaymentAttempt, other_id)).status = PaymentStatus.CANCELLED
        await s.commit()
    await bank(description)
    assert len(await notices(maker)) == count
