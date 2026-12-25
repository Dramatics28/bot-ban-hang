"""Kiểu OTP: thuê số cho đơn đã trả tiền, giao mã, hết hạn thì hoàn ví, không rõ thì chờ admin."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)
from test_api_dich_vu import WALLET, balance_of, h, job_of

from app.core.security import decrypt_secret, encrypt_secret
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import OrderStatus
from app.models.organization import BotInstance, BotSubscriber, Store
from app.models.payment import ServiceWorkStatus, Wallet
from app.models.supplier import SupplierConnection
from app.models.user import User
from app.services import otp_rental
from app.services.customer_api import create_key
from app.services.supplier_kinds.otp import OtpClient, OtpError

URL = "https://otp.example/api"
KEY = "k" * 32


def ok(data):
    return 200, {"status": "success", "data": data}


def fake(routes, seen):
    def handler(request):
        seen.append(request)
        status, body = routes[request.url.path.removeprefix("/api")]
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


async def seed(maker):  # noqa: F811
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        bot = BotInstance(store_id=store.id, is_default=True, display_name="Shop")
        user = User(telegram_user_id=77, telegram_chat_id=77, store_id=store.id, api_enabled=True)
        cat = Category(name="OTP", slug="otp", is_active=True)
        s.add_all([bot, user, cat])
        await s.flush()
        product = Product(
            category_id=cat.id, product_type=ProductType.MANUAL_SERVICE, name="Thuê số",
            price_vnd=50_000, status=ProductStatus.ACTIVE, is_available=True, store_id=store.id,
            otp_service_id=12,
        )
        s.add_all([
            BotConfiguration(bot_instance_id=bot.id, store_id=store.id),
            BotSubscriber(bot_instance_id=bot.id, user_id=user.id, telegram_chat_id=77),
            Wallet(user_id=user.id, balance_vnd=WALLET),
            product,
            SupplierConnection(
                store_id=store.id, provider_code="KIEU_OTP", display_name="OTP", is_enabled=True,
                api_key_encrypted=encrypt_secret(KEY), base_url=URL,
            ),
        ])
        await s.flush()
        _, raw = await create_key(s, user=user, bot=bot, name="web", created_by="chu")
        await s.commit()
        return raw, user.id, str(product.id)


@pytest.fixture
async def shop(maker, monkeypatch):  # noqa: F811
    raw, user_id, product_id = await seed(maker)
    routes, seen, told = {}, [], []

    async def tell(**kwargs):
        told.append(kwargs["text"])

    monkeypatch.setattr(otp_rental, "SessionLocal", maker)
    monkeypatch.setattr(otp_rental, "send_for_bot_user", tell)
    monkeypatch.setattr(
        otp_rental, "OtpClient",
        lambda key, base_url=None: OtpClient(key, fake(routes, seen), base_url),
    )

    async def turn():
        monkeypatch.setattr(otp_rental, "_last_run", float("-inf"))
        await otp_rental.process_otp_jobs()

    async with client(None) as c:
        made = await c.post("/api/v1/orders", headers=h(raw), json={"product_id": product_id})
        assert made.status_code == 201, made.text
        order = made.json()["order"]
        assert (order["type"], order["stage"]) == ("otp", "renting_number")

    class Box:
        pass

    box = Box()
    box.routes, box.seen, box.told, box.turn = routes, seen, told, turn
    box.code, box.user_id, box.raw = order["order_code"], user_id, raw
    return box


def rented(minutes=10):
    expires = int((datetime.now(UTC) + timedelta(minutes=minutes)).timestamp())
    return ok({"orderId": "T1", "phone": "0912345678", "price": 3000, "expiration": expires})


async def test_thue_so_roi_giao_ma(maker, shop):  # noqa: F811
    shop.routes.update({"/rent": rented(), "/check/T1": ok({"status": "pending"})})
    await shop.turn()
    assert shop.seen[0].url.params["serviceId"] == "12"
    assert str(shop.seen[0].url).startswith(URL)
    _, job = await job_of(maker, shop.code)
    assert (job.status, job.otp_phone) == (ServiceWorkStatus.FETCHING, "0912345678")
    assert "+84912345678" in shop.told[0]
    shop.routes["/check/T1"] = ok({"status": "success", "otp": "482913", "smsContent": "Ma 482913"})
    await shop.turn()
    _, job = await job_of(maker, shop.code)
    assert job.status == ServiceWorkStatus.SUBMITTED
    assert "Mã OTP: 482913" in decrypt_secret(job.result_encrypted)
    async with client(None) as c:
        got = await c.get(f"/api/v1/orders/{shop.code}", headers=h(shop.raw))
    assert got.json()["order"]["otp"]["code"] == "482913"
    assert sum(r.url.path.endswith("/rent") for r in shop.seen) == 1
    assert await balance_of(maker, shop.user_id) == WALLET - 50_000


async def test_het_han_hoac_bi_tu_choi_thi_hoan_vi(maker, shop):  # noqa: F811
    shop.routes.update({"/rent": rented(), "/check/T1": ok({"status": "expired"})})
    await shop.turn()
    await shop.turn()
    await shop.turn()  # chạy lại không hoàn lần hai
    order, job = await job_of(maker, shop.code)
    assert job.status == ServiceWorkStatus.CANCELLED
    assert order.status == OrderStatus.PAID_OUT_OF_STOCK
    assert await balance_of(maker, shop.user_id) == WALLET


@pytest.mark.parametrize(("answer", "status", "back"), [
    ((400, {"status": "error", "code": "INSUFFICIENT_BALANCE"}), ServiceWorkStatus.CANCELLED, 50_000),
    ((400, {"status": "error", "code": "RATE_LIMIT"}), ServiceWorkStatus.READY, 0),
    ((500, {}), ServiceWorkStatus.FAILED, 0),
    ((200, {"status": "success", "data": {}}), ServiceWorkStatus.FAILED, 0),
])
async def test_loi_luc_thue(maker, shop, answer, status, back):  # noqa: F811
    shop.routes["/rent"] = answer
    await shop.turn()
    _, job = await job_of(maker, shop.code)
    assert job.status == status
    assert await balance_of(maker, shop.user_id) == WALLET - 50_000 + back


async def test_danh_sach_dich_vu_va_loi_khong_lo_khoa():
    routes = {"/services": ok([
        {"id": 12, "name": "Dịch vụ A", "price": 3000, "timeoutMinutes": 10, "server": "S1"},
        {"id": "x", "name": "Sai mã", "price": 1},
    ])}
    async with OtpClient(KEY, fake(routes, []), URL) as c:
        rows = [(p.product_id, p.name, p.price_vnd, p.stock) for p in await c.products()]
    assert rows == [("12", "Dịch vụ A · S1", 3000, 10)]

    def down(request):
        raise httpx.ConnectError(str(request.url), request=request)

    async with OtpClient(KEY, httpx.MockTransport(down), URL) as c:
        with pytest.raises(OtpError) as error:
            await c.balance()
    assert KEY not in str(error.value) and error.value.__cause__ is None


async def test_dien_ma_dich_vu_tren_web(maker, shop):  # noqa: F811
    async with maker() as s:
        product = await s.scalar(select(Product))
    async with client() as c:
        page = (await c.get(f"/admin-moi/san-pham/{product.id}")).text
        assert 'name="otp_service_id"' in page and 'value="12"' in page
        source_page = (await c.get("/admin-moi/nguon-api")).text
        form = {"csrf": csrf_of(source_page), "kind": "KIEU_OTP", "display_name": "Thứ hai",
                "api_key": KEY, "base_url": URL}
        again = await c.post("/admin-moi/nguon-api/them", data=form)
        assert "loi=" in again.headers["location"]  # chỉ một nguồn OTP
