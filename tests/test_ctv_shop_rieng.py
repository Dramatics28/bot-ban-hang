"""CTV tự đăng ký, shop riêng, nguồn API riêng, Shop chính, tài khoản nhận tiền của CTV.

Dùng SQLite trên đĩa với PRAGMA như bản chạy thật (khoá ngoại, WAL) để lỗi khoá ghi lộ ra.
Run: pytest tests/test_ctv_shop_rieng.py
"""

import asyncio
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import test_admin_moi
from conftest import fake_client
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_admin_moi import client, csrf_of

from app.core.config import get_settings
from app.core.security import decrypt_secret, encrypt_secret
from app.db.base import Base
from app.models.api_key import CustomerApiKey
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, InventoryItem, Product, ProductStatus, ProductType
from app.models.order import Order, OrderStatus
from app.models.organization import (
    AdminAccount,
    AdminRole,
    BotApprovalStatus,
    BotInstance,
    BotPaymentAccount,
    BotSubscriber,
    Partner,
    PartnerStatus,
    PaymentAccount,
    Store,
)
from app.models.partner_shop import PartnerShopLink, PartnerShopOrder
from app.models.payment import PaymentConfiguration, Wallet
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierPricingMode,
    SupplierProduct,
)
from app.models.user import User
from app.services import partner_shop, safe_http
from app.services import supplier_orders as jobs
from app.services.admin_auth import SessionIdentity, create_session_token, hash_password
from app.services.customer_api import create_key
from app.services.orders import create_pending_order
from app.services.partner_shop import MainShopClient, ensure_main_shop
from app.services.payments import pay_order_with_wallet
from app.services.safe_http import UnsafeAddress, check_url
from app.services.shop_client import CustomApiClient
from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.web import partner_sources

PRICE = 100_000
SECRETS = ("NGUON-MAT", "khoa-cua-shop", "61.234", "61234", "nhà cung cấp", "nguồn hàng")


@pytest.fixture
async def db(tmp_path, monkeypatch):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/t.db", connect_args={"timeout": 5}
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _pragmas(conn, _):
        for line in ("journal_mode=WAL", "busy_timeout=5000", "foreign_keys=ON"):
            conn.execute(f"PRAGMA {line}")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    for name, module in list(sys.modules.items()):
        if name.startswith("app.") and hasattr(module, "SessionLocal"):
            monkeypatch.setattr(module, "SessionLocal", maker)
    test_admin_moi._current["maker"] = maker
    partner_shop._catalog = None
    partner_sources._calls.clear()
    monkeypatch.setattr(partner_shop, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(partner_shop, "WAIT_SECONDS", 0.05)
    yield maker
    test_admin_moi._current.clear()
    partner_shop._catalog = None
    await engine.dispose()


async def seed(maker, *, wallet=300_000, stock=3, linked=True):
    """Shop chính (kèm một nguồn bí mật của chủ shop), hai CTV a và b, CTV a có một khách."""
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        main = BotInstance(
            store_id=store.id, is_default=True, display_name="Shop", is_enabled=True,
            telegram_username="shopchinh_bot", approval_status=BotApprovalStatus.APPROVED,
        )
        cat = Category(name="AI", slug="ai", is_active=True, store_id=store.id)
        s.add_all([main, cat])
        await s.flush()
        s.add(BotConfiguration(bot_instance_id=main.id, store_id=store.id))
        product = Product(
            category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="ChatGPT Plus",
            price_vnd=PRICE, cost_price_vnd=61_234, status=ProductStatus.ACTIVE, is_available=True,
            store_id=store.id,
        )
        hidden = Product(
            category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="Hàng đang ẩn",
            price_vnd=PRICE, status=ProductStatus.HIDDEN, is_available=True, store_id=store.id,
        )
        secret = SupplierConnection(
            store_id=store.id, provider_code="NGUON_A", display_name="NGUON-MAT",
            api_key_encrypted=encrypt_secret("khoa-cua-shop"), is_enabled=True, balance_vnd=61_234,
            catalog_snapshot=[{"id": "9", "name": "NGUON-MAT món", "price": 61_234, "stock": 5}],
        )
        s.add_all([product, hidden, secret])
        await s.flush()
        for i in range(stock):
            s.add(InventoryItem(
                product_id=product.id, encrypted_payload=encrypt_secret(f"acc{i}|pw{i}")
            ))
        ids = {"store": store.id, "main_bot": main.id, "product": product.id, "secret": secret.id}
        for n, key in enumerate("ab"):
            partner = Partner(
                store_id=store.id, display_name=f"CTV {key}", status=PartnerStatus.ACTIVE,
                commission_basis_points=0, notes="",
            )
            s.add(partner)
            await s.flush()
            account = AdminAccount(
                store_id=store.id, partner_id=partner.id, username=f"ctv-{key}",
                password_hash=hash_password("matkhau123"), role=AdminRole.PARTNER, is_active=True,
                must_change_password=False,
            )
            bot = BotInstance(
                store_id=store.id, partner_id=partner.id, display_name=f"Bot {key}",
                telegram_username=f"bot_{key}", telegram_bot_id=1000 + n, is_enabled=True,
                approval_status=BotApprovalStatus.APPROVED,
            )
            user = User(
                telegram_user_id=70 + n, telegram_chat_id=70 + n, telegram_username=f"tele_{key}",
                store_id=store.id,
            )
            s.add_all([account, bot, user])
            await s.flush()
            s.add(BotConfiguration(bot_instance_id=bot.id, store_id=store.id))
            s.add(Wallet(user_id=user.id, balance_vnd=wallet))
            if linked:
                s.add(PartnerShopLink(partner_id=partner.id, user_id=user.id))
            conn = await ensure_main_shop(s, partner)
            ids[key] = SimpleNamespace(
                partner=partner.id, account=account.id, bot=bot.id, user=user.id, main=conn.id
            )
        buyer = User(telegram_user_id=99, telegram_chat_id=99, store_id=store.id)
        s.add(buyer)
        await s.flush()
        s.add_all([
            Wallet(user_id=buyer.id, partner_id=ids["a"].partner, balance_vnd=1_000_000),
            BotSubscriber(bot_instance_id=ids["a"].bot, user_id=buyer.id, telegram_chat_id=99),
        ])
        ids["buyer"] = buyer.id
        await s.commit()
    return SimpleNamespace(**ids)


async def login(c, d, key="a"):
    account = getattr(d, key).account
    c.cookies.set("admin_session", create_session_token(
        SessionIdentity(role=AdminRole.PARTNER, username=f"ctv-{key}", account_id=account)
    ))
    return csrf_of((await c.get("/partner/nguon-api")).text)


def said(response) -> str:
    from urllib.parse import unquote

    return unquote(response.headers.get("location", ""))


async def balance(maker, user_id, partner_id=None):
    async with maker() as s:
        return await s.scalar(select(Wallet.balance_vnd).where(
            Wallet.user_id == user_id,
            Wallet.partner_id == partner_id if partner_id else Wallet.partner_id.is_(None),
        ))


async def sell(c, token, d, conn, ids, markup=20_000):
    return await c.post(f"/partner/nguon-api/{conn}/ban", data={
        "csrf": token, "ids": ids, "markup_vnd": markup, "new_category": "Tài khoản",
    })


async def buy_from_partner(maker, d, product_id):
    async with maker() as s:
        order = await create_pending_order(
            s, user_id=d.buyer, product_id=product_id, quantity=1, bot_instance_id=d.a.bot
        )
        order = await pay_order_with_wallet(
            s, order_id=order.id, user_id=d.buyer, bot_instance_id=d.a.bot
        )
        await s.commit()
        job = await s.scalar(select(SupplierOrder).where(SupplierOrder.order_id == order.id))
        return order.id, job.id


# ---------- đăng ký ----------
FORM = {"display_name": "Shop Lan", "username": "lan.shop", "password": "matkhau123",
        "password2": "matkhau123"}


async def test_signup_off_by_default_and_toggle(db):
    d = await seed(db)
    async with client(None) as c:
        page = await c.get("/admin-moi/dang-ky")
        assert page.status_code == 403 and "<input id=" not in page.text
        assert "/dang-ky" not in (await c.get("/admin-moi/dang-nhap")).text
        assert (await c.post("/admin-moi/dang-ky", data=FORM)).status_code == 403
        async with db() as s:
            assert await s.scalar(select(func.count(Partner.id))) == 2
    async with client() as c:
        token = csrf_of((await c.get("/admin-moi/ctv")).text)
        await c.post("/admin-moi/ctv/dang-ky", data={"csrf": token, "mo": "true"})
    async with client(None) as c:
        assert "/dang-ky" in (await c.get("/admin-moi/dang-nhap")).text
        token = csrf_of((await c.get("/admin-moi/dang-ky")).text)
        done = await c.post("/admin-moi/dang-ky", data={**FORM, "csrf": token, "role": "OWNER"})
        assert done.status_code == 303 and done.headers["location"] == "/partner"
        home = await c.get("/partner")
        assert home.status_code == 200 and "Shop Lan" in home.text
        assert "Bắt đầu bán trong 3 bước" in home.text
    async with db() as s:
        account = await s.scalar(select(AdminAccount).where(AdminAccount.username == "lan.shop"))
        assert account.role == AdminRole.PARTNER and "matkhau123" not in account.password_hash
        store = await s.get(Store, d.store)
        store.partner_signup = False
        await s.commit()
    async with client(None) as c:  # tắt rồi: tài khoản đã có vẫn vào được
        token = csrf_of((await c.get("/admin-moi/dang-nhap")).text)
        back = await c.post("/admin-moi/dang-nhap", data={
            "csrf": token, "username": "lan.shop", "password": "matkhau123"
        })
        assert back.headers["location"] == "/partner"


async def test_signup_rejects_duplicates_bad_input_csrf_and_floods(db):
    d = await seed(db)
    async with db() as s:
        (await s.get(Store, d.store)).partner_signup = True
        await s.commit()
    async with client(None) as c:
        assert (await c.post("/admin-moi/dang-ky", data=FORM)).status_code == 403  # thiếu CSRF
        token = csrf_of((await c.get("/admin-moi/dang-ky")).text)

        async def post(**change):
            return await c.post("/admin-moi/dang-ky", data={**FORM, "csrf": token, **change})

        for name in ("ctv-a", "CTV-A", get_settings().admin_username.upper()):
            r = await post(username=name)
            assert r.status_code == 400
            assert "đã có người dùng" in r.text or "Tên đăng nhập từ 4" in r.text
        assert "chưa giống nhau" in (await post(password2="khac12345")).text
        assert "từ 8 đến" in (await post(password="ngan", password2="ngan")).text
        assert "Tên đăng nhập từ 4" in (await post(username="có dấu")).text
        for _ in range(4):
            await post(username="x")
        assert (await post()).status_code == 429
    async with db() as s:
        assert await s.scalar(select(func.count(AdminAccount.id))) == 2


async def test_paused_partner_loses_access_at_once(db):
    d = await seed(db)
    async with client(None) as c:
        token = await login(c, d)
        async with db() as s:
            (await s.get(Partner, d.a.partner)).status = PartnerStatus.PAUSED
            await s.commit()
        for r in (await c.get("/partner"), await c.get(f"/partner/nguon-api/{d.a.main}"),
                  await sell(c, token, d, d.a.main, [str(d.product)])):
            assert r.status_code in (303, 401, 403), r.status_code
    async with db() as s:
        assert await s.scalar(select(func.count(Product.id))
                              .where(Product.partner_id.is_not(None))) == 0


# ---------- riêng tư ----------
async def test_partner_pages_never_show_owner_data(db):
    d = await seed(db)
    async with client(None) as c:
        await login(c, d)
        for path in ("", "/bots", "/catalog", "/inventory", "/orders", "/customers", "/account",
                     "/menu", "/nguon-api", f"/nguon-api/{d.a.main}"):
            r = await c.get("/partner" + path)
            assert r.status_code == 200, path
            for word in SECRETS:
                assert word not in r.text, (path, word)
        goods = (await c.get(f"/partner/nguon-api/{d.a.main}")).text
        assert "ChatGPT Plus" in goods and "100.000" in goods and "Hàng đang ẩn" not in goods


async def test_changing_ids_never_reaches_other_owners(db):
    d = await seed(db)
    async with client(None) as c:
        token = await login(c, d, "b")
        await c.get(f"/partner/nguon-api/{d.b.main}")
        assert "Đã đưa 1" in said(await sell(c, token, d, d.b.main, [str(d.product)]))
    async with db() as s:
        theirs = await s.scalar(select(Product).where(Product.partner_id == d.b.partner))
        mapping = await s.scalar(
            select(SupplierProduct).where(SupplierProduct.product_id == theirs.id)
        )
    async with client(None) as c:
        token = await login(c, d)
        form = {"csrf": token, "ids": "9", "markup_vnd": 1, "external_id": "9",
                "product_id": str(theirs.id), "name": "Đổi", "product_status": "HIDDEN",
                "payloads": "x", "cost_vnd": 1}
        for conn in (d.secret, d.b.main, uuid.uuid4()):
            assert (await c.get(f"/partner/nguon-api/{conn}")).status_code == 404
            for act in ("kiem-tra", "bat-tat", "xoa", "ban", "lien-ket", f"huy/{mapping.id}"):
                r = await c.post(f"/partner/nguon-api/{conn}/{act}", data=form)
                assert r.status_code == 404, (act, r.status_code)
        for pid in (theirs.id, d.product):
            assert (await c.get(f"/partner/products/{pid}/edit")).status_code == 404
            for act in ("edit", "inventory"):
                r = await c.post(f"/partner/products/{pid}/{act}", data=form)
                assert r.status_code == 404
            r = await c.post(f"/partner/nguon-api/{d.a.main}/lien-ket",
                             data={**form, "product_id": str(pid)})
            assert r.status_code == 404
        assert (await c.post(f"/partner/nguon-api/{d.a.main}/huy/{mapping.id}",
                             data=form)).status_code == 404
        assert (await c.get(f"/partner/customers/{d.b.user}")).status_code == 404
        assert (await c.post(f"/partner/nguon-api/{d.a.main}/bat-tat")).status_code == 403  # CSRF
    async with client() as c:  # trang nguồn của chủ shop cũng không đụng vào kết nối của CTV
        assert "Shop chính" not in (await c.get("/admin-moi/nguon-api")).text
        assert (await c.get(f"/admin-moi/nguon-api/{d.a.main}")).status_code == 404


async def test_orders_never_use_the_other_sides_connection(db):
    d = await seed(db, stock=0)
    async with db() as s:
        cat = Category(name="C", slug="c", partner_id=d.a.partner, store_id=d.store)
        s.add(cat)
        await s.flush()
        theirs = Product(
            category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="Của CTV", price_vnd=1,
            partner_id=d.a.partner, store_id=d.store, status=ProductStatus.ACTIVE,
            is_available=True,
        )
        s.add(theirs)
        await s.flush()

        def link(conn, product, ext):
            return SupplierProduct(
                supplier_id=conn, product_id=product, external_product_id=ext, external_name="x",
                supplier_price_vnd=1, supplier_stock=5, is_enabled=True, checked_at=datetime.now(UTC),
                pricing_mode=SupplierPricingMode.FIXED, markup_value=0,
            )

        # dữ liệu bị nối chéo (lỗi hoặc cố ý): vẫn không được chọn
        s.add_all([link(d.secret, theirs.id, "9"), link(d.a.main, d.product, str(d.product))])
        await s.commit()
        assert await jobs.supplier_choices(s, theirs.id) == []
        assert await jobs.supplier_choices(s, d.product) == []


# ---------- Shop chính ----------
async def test_buying_from_main_shop_end_to_end(db, monkeypatch):
    d = await seed(db)
    async with client(None) as c:
        token = await login(c, d)
        await c.get(f"/partner/nguon-api/{d.a.main}")
        assert "Đã đưa 1" in said(await sell(c, token, d, d.a.main, [str(d.product)]))
        assert "đang bán rồi" in said(await sell(c, token, d, d.a.main, [str(d.product)]))
        async with db() as s:
            product = await s.scalar(select(Product).where(Product.partner_id == d.a.partner))
        assert (product.price_vnd, product.cost_price_vnd) == (120_000, 100_000)
        order_id, job_id = await buy_from_partner(db, d, product.id)
        await jobs.process_job(job_id)
        async with db() as s:
            # PAID + có hàng: bot CTV gửi khách ở vòng quét giao hàng rồi mới thành FULFILLED
            assert (await s.get(Order, order_id)).status == OrderStatus.PAID
            assert (await s.get(SupplierOrder, job_id)).status == SupplierOrderStatus.COMPLETED
            item = await s.scalar(select(InventoryItem).where(
                InventoryItem.product_id == product.id))
            assert decrypt_secret(item.encrypted_payload).startswith("acc")
        assert await balance(db, d.a.user) == 200_000  # giá bán của shop chính
        assert await balance(db, d.buyer, d.a.partner) == 880_000
        page = (await c.get("/partner/orders")).text
        assert "120.000" in page and "61.234" not in page
        # đổi tiền lãi thì giá bán tính lại từ giá lấy hàng
        await c.post(f"/partner/products/{product.id}/edit", data={
            "csrf": token, "name": "ChatGPT", "product_status": "ACTIVE", "markup_vnd": 5_000,
        })
    async with db() as s:
        assert (await s.get(Product, product.id)).price_vnd == 105_000


async def make_order(maker, partner, product, ref, quantity=1, price=None):
    return await MainShopClient(str(partner)).create_order(str(product), ref, quantity, price)


async def test_main_shop_short_wallet_out_of_stock_and_not_linked(db):
    d = await seed(db, wallet=150_000, stock=2)
    for quantity, code in ((2, 402),):
        with pytest.raises(SupplierAPIError) as e:
            await make_order(db, d.a.partner, d.product, "R1", quantity)
        assert e.value.status_code == code
    with pytest.raises(SupplierAPIError) as e:
        await make_order(db, d.a.partner, d.product, "R2", 1, PRICE - 1)  # giá vừa tăng
    assert e.value.status_code == 400
    assert await balance(db, d.a.user) == 150_000
    async with db() as s:
        for item in await s.scalars(select(InventoryItem)):
            await s.delete(item)
        await s.commit()
    with pytest.raises(SupplierAPIError) as e:
        await make_order(db, d.a.partner, d.product, "R3")
    assert e.value.status_code in (400, 409)
    async with db() as s:
        await partner_shop.unlink(s, d.a.partner, "test")
        await s.commit()
    with pytest.raises(SupplierAPIError) as e:
        await make_order(db, d.a.partner, d.product, "R4")
    assert e.value.status_code == 402
    assert await balance(db, d.a.user) == 150_000
    async with db() as s:
        assert await s.scalar(select(func.count(PartnerShopOrder.id))) == 0


async def test_main_shop_retry_and_parallel_calls_buy_once(db):
    d = await seed(db)
    first = await make_order(db, d.a.partner, d.product, "CUNG-MA")
    again = await make_order(db, d.a.partner, d.product, "CUNG-MA")
    assert again.accounts == first.accounts and await balance(db, d.a.user) == 200_000
    both = await asyncio.gather(*(
        make_order(db, d.a.partner, d.product, "SONG-SONG") for _ in range(4)
    ))
    assert len({tuple(r.accounts) for r in both}) == 1
    assert await balance(db, d.a.user) == 100_000
    # CTV khác dùng trùng mã không nhận được hàng của CTV này
    other = await make_order(db, d.b.partner, d.product, "CUNG-MA")
    assert other.accounts != first.accounts and await balance(db, d.b.user) == 200_000


async def test_failed_main_shop_buy_refunds_the_partners_customer(db):
    d = await seed(db)
    async with client(None) as c:
        token = await login(c, d)
        await c.get(f"/partner/nguon-api/{d.a.main}")
        await sell(c, token, d, d.a.main, [str(d.product)])
    async with db() as s:
        product = await s.scalar(select(Product).where(Product.partner_id == d.a.partner))
    order_id, job_id = await buy_from_partner(db, d, product.id)
    async with db() as s:  # ví CTV vừa cạn, ngay trước lúc lấy hàng
        (await s.scalar(select(Wallet).where(
            Wallet.user_id == d.a.user, Wallet.partner_id.is_(None)))).balance_vnd = 0
        await s.commit()
    await jobs.process_job(job_id)
    assert await balance(db, d.buyer, d.a.partner) == 1_000_000
    assert await balance(db, d.a.user) == 0


async def test_unclear_main_shop_order_is_settled_by_reconcile(db, monkeypatch):
    d = await seed(db)
    async with client(None) as c:
        token = await login(c, d)
        await c.get(f"/partner/nguon-api/{d.a.main}")
        await sell(c, token, d, d.a.main, [str(d.product)])
        async with db() as s:
            product = await s.scalar(select(Product).where(Product.partner_id == d.a.partner))
        old = datetime.now(UTC) - timedelta(minutes=10)
        done = []
        for bought in (True, False):  # đã mua xong nhưng mất câu trả lời / chưa hề mua
            order_id, job_id = await buy_from_partner(db, d, product.id)
            async with db() as s:
                job = await s.get(SupplierOrder, job_id)
                job.status, job.call_started_at = SupplierOrderStatus.REVIEW, old
                ref = job.shop_order_id
                await s.commit()
            if bought:
                await make_order(db, d.a.partner, d.product, ref)
            done.append(order_id)
        page = await c.get("/partner/orders")
        assert "Cần kiểm tra" in page.text and "Shop chính đang xử lý" in page.text
        r = await c.post(f"/partner/orders/{done[0]}/hoan-tien", data={"csrf": token})
        assert "tự chốt" in said(r)  # không cho hoàn tay khi hàng có thể đã mua
    assert await partner_shop.reconcile_main_shop_orders() == 2
    async with db() as s:
        states = [await s.scalar(select(SupplierOrder.status).where(SupplierOrder.order_id == x))
                  for x in done]
        assert states[0] == SupplierOrderStatus.COMPLETED
        assert states[1] not in (SupplierOrderStatus.COMPLETED, SupplierOrderStatus.REVIEW)
    assert await balance(db, d.a.user) == 200_000
    assert await balance(db, d.buyer, d.a.partner) == 880_000


async def test_existing_single_api_key_is_left_alone(db):
    """Khách đã dùng hết 1 key: Shop chính vẫn mua được, không tạo hay thu hồi key nào."""
    d = await seed(db)
    async with db() as s:
        user = await s.get(User, d.a.user)
        user.api_enabled = True
        bot = await s.get(BotInstance, d.main_bot)
        key, raw = await create_key(s, user=user, bot=bot, name="web", created_by="chu")
        await s.commit()
    got = await make_order(db, d.a.partner, d.product, "CO-KEY")
    assert got.accounts and await balance(db, d.a.user) == 200_000
    async with db() as s:
        keys = list(await s.scalars(select(CustomerApiKey)))
        assert [k.id for k in keys] == [key.id] and keys[0].revoked_at is None
    async with client(None) as c:
        me = await c.get("/api/v1/me", headers={"X-API-Key": raw})
        assert me.status_code == 200 and me.json()["balance_vnd"] == 200_000
        internal = await c.get("/api/v1/me", headers={"X-API-Key": str(d.a.partner)})
        assert internal.status_code == 401


# ---------- liên kết Telegram ----------
async def test_telegram_link_expires_and_works_once(db):
    d = await seed(db, linked=False)
    async with client(None) as c:
        token = await login(c, d)
        page = await c.post("/partner/telegram/lien-ket", data={"csrf": token})
        code = re.search(r"https://t\.me/shopchinh_bot\?start=lk_([\w-]+)", page.text).group(1)
    assert len("lk_" + code) <= 64  # giới hạn của Telegram
    async with db() as s:
        link = await s.scalar(select(PartnerShopLink))
        assert code not in (link.code_hash or "")
        link.code_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()
    async with db() as s:
        user, other = await s.get(User, d.a.user), await s.get(User, d.b.user)
        with pytest.raises(partner_shop.LinkError):
            await partner_shop.confirm_link(s, code, user)
        old = await partner_shop.new_link_code(s, d.a.partner)
        fresh = await partner_shop.new_link_code(s, d.a.partner)
        with pytest.raises(partner_shop.LinkError):  # mã cũ hết tác dụng khi có mã mới
            await partner_shop.confirm_link(s, old, user)
        await partner_shop.confirm_link(s, fresh, user)
        await s.commit()
        with pytest.raises(partner_shop.LinkError):
            await partner_shop.confirm_link(s, fresh, other)
        second = await partner_shop.new_link_code(s, d.b.partner)
        with pytest.raises(partner_shop.LinkError):  # một Telegram chỉ gắn một CTV
            await partner_shop.confirm_link(s, second, user)


# ---------- API riêng, SSRF ----------
@pytest.mark.parametrize("url", [
    "http://shop.vn/api", "https://127.0.0.1/a", "https://localhost/a", "https://[::1]/a",
    "https://10.0.0.5", "https://169.254.169.254/latest", "https://2130706433/", "https://127.1/",
    "https://0x7f.1/", "https://shop.vn:8443/a", "https://u:p@shop.vn/", "https://shop.internal/",
    "https://shop.vn/a?x=1", "https://shop.vn\\@127.0.0.1/", "file:///etc/passwd", "",
])
def test_unsafe_addresses_are_refused(url):
    with pytest.raises(UnsafeAddress):
        check_url(url)


async def test_domain_pointing_inside_and_redirects_are_refused(monkeypatch):
    calls = []

    def answer(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://127.0.0.1/x"}, json={})

    def shop():
        return CustomApiClient(
            "k" * 10, safe_http.SafeTransport(httpx.MockTransport(answer)), "https://shop.vn/api"
        )

    for address in (["127.0.0.1"], ["10.1.2.3"], ["169.254.169.254"], ["8.8.8.8", "192.168.1.1"]):
        monkeypatch.setattr(safe_http, "resolve", lambda host, a=address: asyncio.sleep(0, a))
        async with shop() as c:
            with pytest.raises(SupplierAPIError):
                await c.balance()
    assert calls == []
    monkeypatch.setattr(safe_http, "resolve", lambda host: asyncio.sleep(0, ["8.8.8.8"]))
    async with shop() as c:
        with pytest.raises(SupplierAPIError):
            await c.balance()
    assert [str(r.url.host) for r in calls] == ["8.8.8.8"]  # nối đúng IP đã kiểm, không đi theo 302
    assert calls[0].headers["host"] == "shop.vn"
    assert calls[0].extensions["sni_hostname"] == "shop.vn"


class FakeApi:
    fail: SupplierAPIError | None = None

    def __init__(self, *_, **__):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def balance(self):
        if self.fail:
            raise self.fail
        return 500_000

    async def products(self):
        return [RemoteProduct("p1", "Món riêng", 30_000, 4, "")]

    async def create_order(self, product_id, ref, quantity=1, expected_price=None):
        return RemoteOrder("NGOAI-1", ["rieng|1"], 30_000, "completed")


async def test_own_api_add_sell_buy_and_delete(db, monkeypatch):
    d = await seed(db)
    fake_client(monkeypatch, FakeApi)
    add = {"display_name": "API của tôi", "base_url": "https://shop.vn/api/v1",
           "api_key": "sk_live_bimat123"}
    async with client(None) as c:
        token = await login(c, d)
        bad = await c.post("/partner/nguon-api/them",
                           data={**add, "csrf": token, "base_url": "https://127.0.0.1/a"})
        assert "loi=" in bad.headers["location"]
        monkeypatch.setattr(FakeApi, "fail", SupplierAPIError("Khoá API không hợp lệ", 401))
        assert "Chưa thêm được" in said(
            await c.post("/partner/nguon-api/them", data={**add, "csrf": token}))
        monkeypatch.setattr(FakeApi, "fail", None)
        ok = await c.post("/partner/nguon-api/them", data={**add, "csrf": token})
        assert "Kết nối được" in said(ok), said(ok)
        async with db() as s:
            conn = await s.scalar(
                select(SupplierConnection).where(SupplierConnection.provider_code == "CUSTOM"))
            assert conn.partner_id == d.a.partner and b"bimat" not in conn.api_key_encrypted
        for path in ("/partner/nguon-api", f"/partner/nguon-api/{conn.id}"):
            assert "bimat" not in (await c.get(path)).text
        assert "Đã đưa 1" in said(await sell(c, token, d, conn.id, ["p1"], 10_000))
        async with db() as s:
            product = await s.scalar(select(Product).where(Product.partner_id == d.a.partner))
        order_id, job_id = await buy_from_partner(db, d, product.id)
        await jobs.process_job(job_id)
        async with db() as s:
            assert (await s.get(SupplierOrder, job_id)).status == SupplierOrderStatus.COMPLETED
        assert await balance(db, d.a.user) == 300_000  # không đụng ví ở Shop chính
        assert "không xoá được" in said(
            await c.post(f"/partner/nguon-api/{d.a.main}/xoa", data={"csrf": token}))
        assert "Đã xoá" in said(
            await c.post(f"/partner/nguon-api/{conn.id}/xoa", data={"csrf": token}))
        assert (await c.get(f"/partner/nguon-api/{conn.id}")).status_code == 404
    async with db() as s:
        gone = await s.get(SupplierConnection, conn.id)
        assert gone.api_key_encrypted is None and not gone.is_enabled


async def test_unclear_own_api_order_can_be_refunded_once(db, monkeypatch):
    d = await seed(db)
    fake_client(monkeypatch, FakeApi)

    async def lost(self, *_, **__):
        raise SupplierAPIError("Không kết nối được API")

    monkeypatch.setattr(FakeApi, "create_order", lost)
    async with client(None) as c:
        token = await login(c, d)
        await c.post("/partner/nguon-api/them", data={
            "csrf": token, "display_name": "A", "base_url": "https://shop.vn", "api_key": "k" * 12})
        async with db() as s:
            conn = await s.scalar(
                select(SupplierConnection).where(SupplierConnection.provider_code == "CUSTOM"))
        await sell(c, token, d, conn.id, ["p1"])
        async with db() as s:
            product = await s.scalar(select(Product).where(Product.partner_id == d.a.partner))
        order_id, job_id = await buy_from_partner(db, d, product.id)
        await jobs.process_job(job_id)
        assert await balance(db, d.buyer, d.a.partner) == 950_000  # chưa rõ: không tự hoàn
        assert "Cần kiểm tra" in (await c.get("/partner/orders")).text
        assert "Còn đơn" in said(
            await c.post(f"/partner/nguon-api/{conn.id}/xoa", data={"csrf": token}))
        url = f"/partner/orders/{order_id}/hoan-tien"
        assert "Đã hoàn" in said(await c.post(url, data={"csrf": token}))
        assert (await c.post(url, data={"csrf": token})).status_code == 404
    assert await balance(db, d.buyer, d.a.partner) == 1_000_000


# ---------- tài khoản nhận tiền riêng của CTV ----------
async def test_partner_payment_account_only_for_own_bot(db):
    d = await seed(db)
    async with db() as s:
        s.add(PaymentConfiguration(
            is_enabled=True, webhook_signature_encrypted=encrypt_secret("chu-ky-mat"),
        ))
        shop = PaymentAccount(
            store_id=d.store, provider_code="SIEUTHICODE", display_name="Của shop",
            currency="VND", bank_name="MB Bank", account_number="111", account_name="NGUYEN VAN A", is_enabled=True,
        )
        s.add(shop)
        await s.commit()
    async with client() as c:
        page = (await c.get("/admin-moi/ctv")).text
        token = csrf_of(page)
        bank = re.search(r'id="t-nh".*?<option>([^<]+)', page, re.S).group(1)
        await c.post("/admin-moi/ctv/tai-khoan", data={
            "csrf": token, "partner_id": str(d.a.partner), "bank_name": bank,
            "account_number": "2222", "account_name": "lan"})
        async with db() as s:
            account = await s.scalar(
                select(PaymentAccount).where(PaymentAccount.partner_id == d.a.partner))
            assert account.account_number == "2222" and not account.is_enabled

        async def assign(bot, account_id):
            return await c.post(f"/admin-moi/ctv/bot/{bot}/nhan-tien",
                                data={"csrf": token, "account_id": str(account_id)})

        assert (await assign(d.b.bot, account.id)).status_code == 400  # bot của CTV khác
        assert (await assign(d.a.bot, shop.id)).status_code == 404  # tài khoản của shop
        assert (await assign(d.main_bot, account.id)).status_code == 404  # bot của shop
        r = await c.post(f"/admin-moi/bot/{d.main_bot}/tai-khoan/{account.id}",
                         data={"csrf": token})
        assert "loi=" in r.headers["location"]
        assert "Đã đổi" in said(await assign(d.a.bot, account.id))
        assert "Không có gì" in said(await assign(d.a.bot, account.id))  # bấm lại không tắt mất
        assert (await c.post(f"/admin-moi/ctv/tai-khoan/{shop.id}/bat-tat",
                             data={"csrf": token})).status_code == 404
        await c.post(f"/admin-moi/ctv/tai-khoan/{account.id}/bat-tat", data={"csrf": token})
        assert "chu-ky-mat" not in (await c.get("/admin-moi/ctv")).text
    from app.services.payment_accounts import ready_vnd_account_for_bot

    async with db() as s:
        links = list(await s.scalars(select(BotPaymentAccount)))
        assert [(x.bot_instance_id, x.is_enabled) for x in links] == [(d.a.bot, True)]
        assert (await ready_vnd_account_for_bot(s, await s.get(BotInstance, d.a.bot))).id \
            == account.id
        assert await ready_vnd_account_for_bot(s, await s.get(BotInstance, d.b.bot)) is None
    async with client(None) as c:
        await login(c, d, "b")
        assert "2222" not in (await c.get("/partner/bots")).text



async def test_bot_asks_before_linking_and_goes_through_the_real_dispatcher(db):
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.types import Update

    from app.web.webhooks import telegram_dispatcher

    sent = []

    class FakeBot(Bot):
        async def __call__(self, method, request_timeout=None):
            sent.append(method)
            return True

    d = await seed(db, linked=False)
    async with db() as s:
        code = await partner_shop.new_link_code(s, d.a.partner)
        await s.commit()
    bot = FakeBot("123:" + "a" * 35, default=DefaultBotProperties(parse_mode="HTML"))
    who = {"id": 70, "is_bot": False, "first_name": "Lan"}
    chat = {"id": 70, "type": "private"}

    async def feed(number, **body):
        await telegram_dispatcher.feed_update(
            bot, Update.model_validate({"update_id": number, **body}, context={"bot": bot}))

    def press(data):
        return {"callback_query": {"id": "1", "from": who, "chat_instance": "1", "data": data,
                                   "message": {"message_id": 5, "date": 1, "chat": chat,
                                               "text": "x"}}}

    await feed(1, message={
        "message_id": 1, "date": 1, "chat": chat, "from": who, "text": f"/start lk_{code}",
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}]})
    asked = next(m for m in sent if hasattr(m, "text") and "Liên kết tài khoản CTV" in m.text)
    data = asked.reply_markup.inline_keyboard[0][0].callback_data
    assert "ctv-a" in asked.text and len(data) <= 64

    async def linked():
        async with db() as s:
            return await s.scalar(
                select(PartnerShopLink.user_id).where(PartnerShopLink.partner_id == d.a.partner))

    assert await linked() is None  # mở link chưa đủ, phải bấm Đồng ý
    await feed(2, **press(data))
    assert await linked() == d.a.user
    await feed(3, **press("lk:go"))
    assert await linked() is None


async def test_shop_revenue_counts_a_resold_main_shop_item_once(db):
    """Khách CTV mua một món Shop chính: shop ghi nhận một đơn, đúng giá CTV trả."""
    from app.models.order import OrderItem
    from app.services.revenue_summary import revenue_summary

    d = await seed(db)
    async with client(None) as c:
        token = await login(c, d)
        await c.get(f"/partner/nguon-api/{d.a.main}")
        await sell(c, token, d, d.a.main, [str(d.product)])
    async with db() as s:
        product = await s.scalar(select(Product).where(Product.partner_id == d.a.partner))
        product.name = "Tên riêng của CTV"
        await s.commit()
    order_id, job_id = await buy_from_partner(db, d, product.id)
    await jobs.process_job(job_id)

    def total(summary):
        return tuple(sum(x[k] for x in summary["daily"])
                     for k in ("orders", "revenue_vnd", "cost_vnd"))

    async with db() as s:
        assert await s.scalar(select(func.count(Order.id))) == 2  # khách CTV + CTV mua Shop chính
        cost = await s.scalar(select(OrderItem.cost_price_vnd_snapshot).join(Order).where(
            Order.partner_id.is_(None)))
        assert total(await revenue_summary(s)) == (1, PRICE, cost)
        assert total(await revenue_summary(s, bot_id=d.a.bot)) == (1, 120_000, PRICE)
        assert total(await revenue_summary(s, bot_id=d.main_bot)) == (1, PRICE, cost)
        theirs = await s.get(Order, order_id)
    async with client() as c:
        # chuông ở đầu trang vẫn báo đơn của CTV, nên chỉ xem phần nội dung
        home = (await c.get("/admin-moi")).text.split("<main", 1)[1].split("</main>", 1)[0]
        assert "100.000" in home and "120.000" not in home and "220.000" not in home
        assert theirs.order_code not in home and "Tên riêng của CTV" not in home


async def test_product_hidden_on_main_bot_is_gone_for_partners(db):
    """Ẩn ở bot chính: CTV không thấy, không mua được, hàng CTV đang bán thành hết hàng.
    Ẩn ở bot khác của shop thì không ảnh hưởng."""
    from app.models.organization import BotHiddenProduct
    from app.services.catalog import get_stock_count

    d = await seed(db)
    async with db() as s:
        second = BotInstance(store_id=d.store, display_name="Bot phụ", is_default=False)
        s.add(second)
        await s.flush()
        s.add(BotHiddenProduct(bot_instance_id=second.id, product_id=d.product))
        await s.commit()
    url = f"/partner/nguon-api/{d.a.main}"
    async with client(None) as c:
        token = await login(c, d)
        assert "ChatGPT Plus" in (await c.get(url)).text
        await sell(c, token, d, d.a.main, [str(d.product)])
        async with db() as s:
            product = await s.scalar(select(Product).where(Product.partner_id == d.a.partner))
            assert await get_stock_count(s, product.id) == 3
        order_id, job_id = await buy_from_partner(db, d, product.id)  # khách trả tiền rồi mới ẩn
        async with db() as s:
            s.add(BotHiddenProduct(bot_instance_id=d.main_bot, product_id=d.product))
            await s.commit()
        await jobs.process_job(job_id)
        assert await balance(db, d.a.user) == 300_000  # ví CTV không bị trừ
        assert await balance(db, d.buyer, d.a.partner) == 1_000_000  # khách được hoàn
        with pytest.raises(SupplierAPIError) as e:
            await make_order(db, d.a.partner, d.product, "AN-1")
        assert e.value.status_code == 404
        partner_shop._catalog = None  # hết 60 giây nhớ tạm
        await c.post(f"{url}/kiem-tra", data={"csrf": token})
        assert "Chưa có hàng" in (await c.get(url)).text
    async with db() as s:
        assert await get_stock_count(s, product.id) == 0
        assert await s.scalar(select(func.count(PartnerShopOrder.id))) == 0


async def test_retry_after_hiding_returns_the_order_already_bought(db):
    from app.models.organization import BotHiddenProduct

    d = await seed(db)
    first = await make_order(db, d.a.partner, d.product, "TRUOC-KHI-AN")
    async with db() as s:
        s.add(BotHiddenProduct(bot_instance_id=d.main_bot, product_id=d.product))
        await s.commit()
    again = await make_order(db, d.a.partner, d.product, "TRUOC-KHI-AN")
    assert again.accounts == first.accounts and await balance(db, d.a.user) == 200_000


async def test_shop_chinh_doi_gia_thi_ctv_thay_gia_moi(db):
    """Nguồn rẻ của shop chính quá hạn đồng bộ: từ chối giá cũ, danh mục của CTV có giá mới ngay."""
    from test_gia_nguon_thieu_tien import link

    d = await seed(db)
    await link(db, d.product, [("NGUON_X", 50_000, 5, 5_000_000), ("NGUON_Y", 55_000, 5, 5_000_000)])
    async with db() as s:
        product = await s.get(Product, d.product)
        a, b = [
            await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == code))
            for code in ("NGUON_X", "NGUON_Y")
        ]
        a.api_key_encrypted = b.api_key_encrypted = encrypt_secret("khoa")
        await s.flush()
        await jobs.reprice_from_sources(s, product, None)
        old = product.price_vnd
        a.balance_checked_at -= timedelta(hours=1)
        await s.commit()
    api = MainShopClient(str(d.a.partner))
    before = await balance(db, d.a.user)
    assert next(p for p in await api.products() if p.product_id == str(d.product)).price_vnd == old
    with pytest.raises(SupplierAPIError) as e:
        await make_order(db, d.a.partner, d.product, "GIA-1", 1, old)
    assert e.value.status_code == 400 and e.value.price_changed
    assert await balance(db, d.a.user) == before
    now = next(p for p in await api.products() if p.product_id == str(d.product)).price_vnd
    assert now == old + 5_000
    # shop chính đã đổi giá nhưng danh mục còn bản nhớ tạm: từ chối cũng phải xoá bản đó
    async with db() as s:
        (await s.get(Product, d.product)).price_vnd = now + 1_000
        await s.commit()
    with pytest.raises(SupplierAPIError):
        await make_order(db, d.a.partner, d.product, "GIA-2", 1, now)
    assert partner_shop._catalog is None


async def test_danh_muc_dang_doc_do_thi_doc_lai_khi_gia_doi(db, monkeypatch):
    from app.services import catalog

    d = await seed(db)
    that, lan = catalog.get_stock_count, []

    async def cham(session, product_id):
        if not lan:  # giá đổi đúng lúc đang đọc dở
            async with db() as s:
                (await s.get(Product, d.product)).price_vnd = PRICE + 5_000
                await s.commit()
            partner_shop._forget_catalog()
        lan.append(1)
        return await that(session, product_id)

    monkeypatch.setattr(catalog, "get_stock_count", cham)
    items = await MainShopClient(str(d.a.partner)).products()
    assert next(p for p in items if p.product_id == str(d.product)).price_vnd == PRICE + 5_000
