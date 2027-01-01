"""Ngân hàng chèn khoảng trắng, xuống dòng, dấu vào giữa mã chuyển khoản: vẫn phải nhận đúng tiền.

Đi qua đúng webhook ngân hàng như trên shop. Chạy: pytest tests/test_ma_ck_khoang_trang.py
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.security import encrypt_secret
from app.db.base import Base
from app.db.session import _UTCDateTime, get_session
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import PaymentAccount, PaymentAccountCurrency, Store
from app.models.payment import (
    PaymentAttempt,
    PaymentConfiguration,
    PaymentEvent,
    PaymentKind,
    PaymentMatchStatus,
    PaymentStatus,
    Wallet,
    WalletLedger,
)
from app.models.user import User
from app.web.main import app as web_app

CODE = "MOIK7Q2XZ"
OTHER = "MOIA3B4C5"


@pytest.fixture
async def shop(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _UTCDateTime}
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        account = PaymentAccount(
            store_id=store.id, provider_code="SIEUTHICODE", display_name="ACB",
            currency=PaymentAccountCurrency.VND, is_enabled=True,
        )
        users = [User(telegram_user_id=n, telegram_chat_id=n, first_name=str(n)) for n in (1, 2)]
        s.add_all([
            account, *users,
            PaymentConfiguration(
                store_id=store.id, is_enabled=True, webhook_signature_encrypted=encrypt_secret("k")
            ),
        ])
        await s.commit()

    async def override():
        async with maker() as s:
            yield s

    web_app.dependency_overrides[get_session] = override
    async with AsyncClient(transport=ASGITransport(app=web_app), base_url="http://t") as client:

        async def bank(description, amount=50_000, tx="FT1"):
            response = await client.post(
                "/webhooks/sieuthicode",
                headers={"signature": "k"},
                content=json.dumps({"status": "success", "transactions": [{
                    "type": "IN", "transactionID": tx, "amount": amount,
                    "description": description,
                }]}),
            )
            assert response.status_code == 200, response.text

        yield maker, bank, account, users, store
    web_app.dependency_overrides.clear()
    await engine.dispose()


async def topup(maker, account, user, code=CODE, amount=50_000, minutes=10):
    async with maker() as s:
        attempt = PaymentAttempt(
            payment_account_id=account.id, kind=PaymentKind.WALLET_TOPUP, user_id=user.id,
            payment_code=code, expected_vnd=amount, status=PaymentStatus.PENDING,
            expires_at=datetime.now(UTC) + timedelta(minutes=minutes),
        )
        s.add(attempt)
        await s.commit()
        return attempt.id


async def balance(maker, user):
    async with maker() as s:
        return await s.scalar(select(Wallet.balance_vnd).where(Wallet.user_id == user.id)) or 0


async def events(maker):
    async with maker() as s:
        return list(await s.scalars(select(PaymentEvent.match_status)))


BROKEN = [
    f"GD: {CODE} FT123",
    "GD: MOI K7Q2XZ FT123",
    "GD: MOIK7Q 2XZ FT123",
    "M O I K 7 Q 2 X Z",
    "GD: moik7q\n2xz ft123",
    "GD: MOIK7\r\n  Q2XZ",
    "GD: MOIK7\u00a0Q2\u200bXZ FT123",
    "1234-5678-MOI-K7Q2.XZ",
    "NGUYEN VAN A CHUYEN TIEN MOIK7Q2 XZ-261226-12:22:01",
]


@pytest.mark.parametrize("description", BROKEN)
async def test_nap_vi_van_cong_dung_mot_lan(shop, description):
    maker, bank, account, users, _ = shop
    await topup(maker, account, users[0])
    await topup(maker, account, users[1], OTHER)
    await bank(description)
    await bank(description)  # ngân hàng gửi lại cùng giao dịch
    await bank(description, tx="FT2")  # giao dịch khác nhưng mã đã dùng: không cộng thêm
    assert await balance(maker, users[0]) == 50_000
    assert await balance(maker, users[1]) == 0
    assert await events(maker) == [PaymentMatchStatus.MATCHED, PaymentMatchStatus.UNMATCHED]
    async with maker() as s:
        assert await s.scalar(select(func.count()).select_from(WalletLedger)) == 1


async def test_don_hang_van_duoc_chot(shop):
    maker, bank, account, users, store = shop
    async with maker() as s:
        cat = Category(name="AI", slug="ai", store_id=store.id)
        s.add(cat)
        await s.flush()
        product = Product(
            category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="A",
            status=ProductStatus.ACTIVE, price_vnd=50_000,
        )
        s.add(product)
        await s.flush()
        item = InventoryItem(
            product_id=product.id, encrypted_payload=b"x",
            status=InventoryStatus.AVAILABLE,
        )
        expires = datetime.now(UTC) + timedelta(minutes=10)
        order = Order(
            store_id=store.id, payment_account_id=account.id, order_code="DH-1",
            user_id=users[0].id, total_vnd=50_000, expires_at=expires,
            items=[OrderItem(
                product_id=product.id, product_name_snapshot="A", unit_price_vnd=50_000
            )],
            payment_attempts=[PaymentAttempt(
                payment_account_id=account.id, kind=PaymentKind.ORDER, user_id=users[0].id,
                payment_code=CODE, expected_vnd=50_000, status=PaymentStatus.PENDING,
                expires_at=expires,
            )],
        )
        s.add_all([item, order])
        await s.commit()
    await bank("GD: MOI K7Q2 XZ FT123")
    async with maker() as s:
        assert (await s.get(Order, order.id)).status == OrderStatus.PAID
        assert (await s.get(InventoryItem, item.id)).reserved_order_id == order.id


@pytest.mark.parametrize(
    ("amount", "minutes", "expected"),
    [
        (49_000, 10, PaymentMatchStatus.AMOUNT_MISMATCH),
        (51_000, 10, PaymentMatchStatus.AMOUNT_MISMATCH),
        (50_000, -1, PaymentMatchStatus.EXPIRED),
    ],
)
async def test_van_kiem_so_tien_va_han(shop, amount, minutes, expected):
    maker, bank, account, users, _ = shop
    await topup(maker, account, users[0], minutes=minutes)
    await bank("GD: MOI K7Q2 XZ", amount=amount)
    assert await events(maker) == [expected]
    assert await balance(maker, users[0]) == 0


@pytest.mark.parametrize(
    "description",
    [
        "GD: MOIK7 Q2X FT123",  # mất đuôi: không đoán
        "GD: MOIK8Q 2XZ",  # sai một ký tự
        "MOI K7Q2XZ va MOI A3B4C5",  # hai mã của hai khách: để người xem
        "GD: MOIK7Qớ2XZ",  # chữ khác nằm giữa không bị bỏ đi
    ],
)
async def test_khong_doan_khi_khong_chac(shop, description):
    maker, bank, account, users, _ = shop
    await topup(maker, account, users[0])
    await topup(maker, account, users[1], OTHER)
    await bank(description)
    assert await events(maker) == [PaymentMatchStatus.UNMATCHED]
    assert await balance(maker, users[0]) == await balance(maker, users[1]) == 0


async def test_ma_viet_lien_duoc_uu_tien(shop):
    maker, bank, account, users, _ = shop
    await topup(maker, account, users[0], OTHER)
    await topup(maker, account, users[1])
    await bank(f"MOI A3B4C5 {CODE}")
    assert await balance(maker, users[0]) == 0
    assert await balance(maker, users[1]) == 50_000
