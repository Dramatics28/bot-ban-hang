"""API đại lý mở thêm hàng giao tay và thuê tài khoản.

Giao tay: gửi customer_info lúc mua (bot không hỏi lại), nhân viên giao xong thì có `result`.

Run: pytest tests/test_api_dich_vu.py
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from test_admin_moi import client, maker  # noqa: F401  (fixture maker)

from app.core.security import encrypt_secret
from app.models.api_key import CustomerApiKey  # noqa: F401
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order, OrderStatus
from app.models.organization import BotInstance, BotSubscriber, Store
from app.models.payment import ServiceWorkOrder, ServiceWorkStatus, Wallet
from app.models.user import User
from app.services.admin_telegram import submit_service_result
from app.services.customer_api import create_key

WALLET = 1_000_000


async def seed(maker):  # noqa: F811
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        bot = BotInstance(store_id=store.id, is_default=True, display_name="Shop")
        s.add(bot)
        await s.flush()
        s.add(BotConfiguration(bot_instance_id=bot.id, store_id=store.id))
        user = User(telegram_user_id=77, telegram_chat_id=77, telegram_username="daily",
                    store_id=store.id, api_enabled=True)
        cat = Category(name="AI", slug="ai", is_active=True)
        s.add_all([user, cat])
        await s.flush()
        s.add(BotSubscriber(bot_instance_id=bot.id, user_id=user.id, telegram_chat_id=77))

        def make(name, kind=ProductType.MANUAL_SERVICE, **extra):
            return Product(category_id=cat.id, product_type=kind, name=name, price_vnd=50_000,
                           status=ProductStatus.ACTIVE, is_available=True, store_id=store.id,
                           **extra)

        manual = make("Nâng cấp Gemini", customer_info_prompt="Gửi email tài khoản cần nâng cấp",
                      sort_order=1)
        rent = make("Thuê tài khoản", ProductType.API_ACCOUNT, sort_order=4, duration_days=30,
                    external_account_url_encrypted=encrypt_secret("https://x"))
        bare = make("Thuê chưa cấu hình", ProductType.API_ACCOUNT, sort_order=5)
        s.add_all([manual, rent, bare, Wallet(user_id=user.id, balance_vnd=WALLET)])
        await s.flush()
        _, raw = await create_key(s, user=user, bot=bot, name="web", created_by="chu")
        await s.commit()
        return {"raw": raw, "user": user.id, "manual": str(manual.id),
                "rent": str(rent.id), "bare": str(bare.id)}


def h(raw):
    return {"X-API-Key": raw}


async def balance_of(maker, user_id):  # noqa: F811
    async with maker() as s:
        return (await s.scalar(select(Wallet).where(Wallet.user_id == user_id))).balance_vnd


async def job_of(maker, order_code):  # noqa: F811
    async with maker() as s:
        order = await s.scalar(select(Order).where(Order.order_code == order_code))
        return order, await s.scalar(select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id))


async def set_job(maker, order_code, **values):  # noqa: F811
    async with maker() as s:
        order = await s.scalar(select(Order).where(Order.order_code == order_code))
        job = await s.scalar(select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id))
        for key, value in values.items():
            setattr(job, key, value)
        await s.commit()


async def test_products_show_types(maker):  # noqa: F811
    d = await seed(maker)
    async with client(None) as c:
        items = (await c.get("/api/v1/products", headers=h(d["raw"]))).json()["products"]
        bare = await c.post("/api/v1/orders", headers=h(d["raw"]), json={"product_id": d["bare"]})
    by_type = {p["type"]: p for p in items}
    assert [p["type"] for p in items] == ["manual", "rental"]  # chưa cấu hình: ẩn
    assert by_type["rental"]["max_quantity"] == 1 and by_type["rental"]["duration_days"] == 30
    assert by_type["manual"]["requires_info"] and "email" in by_type["manual"]["info_prompt"]
    assert bare.status_code == 400 and bare.json()["error"]["code"] == "not_supported"


async def test_manual_needs_info_then_staff_result(maker):  # noqa: F811
    d = await seed(maker)
    url = "/api/v1/orders"
    async with client(None) as c:
        missing = await c.post(url, headers=h(d["raw"]), json={"product_id": d["manual"]})
        assert missing.status_code == 400 and missing.json()["error"]["code"] == "info_required"
        bad = await c.post(url, headers=h(d["raw"]),
                           json={"product_id": d["manual"], "customer_info": "khong-phai-mail"})
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_info"
        assert await balance_of(maker, d["user"]) == WALLET
        made = await c.post(url, headers=h(d["raw"]), json={
            "product_id": d["manual"], "quantity": 2, "customer_info": " khach@gmail.com ",
            "client_ref": "M-1"})
        assert made.status_code == 201, made.text
        order = made.json()["order"]
        assert (order["type"], order["status"], order["stage"]) == ("manual", "processing", "waiting_staff")
        assert order["customer_info"] == "khach@gmail.com" and order["result"] is None
        assert order["total_vnd"] == 100_000
        stored, job = await job_of(maker, order["order_code"])
        assert job.status == ServiceWorkStatus.READY and job.customer_info == "khach@gmail.com"
        assert job.info_requested_at is not None  # bot không hỏi lại qua Telegram
        async with maker() as s:
            assert await submit_service_result(s, stored.id, "Đã nâng cấp, đăng nhập lại")
            await s.commit()
        got = (await c.get(f"/api/v1/orders/{order['order_code']}", headers=h(d["raw"]))).json()["order"]
        assert got["status"] == "completed" and got["result"] == "Đã nâng cấp, đăng nhập lại"
        assert got["stage"] is None
    assert await balance_of(maker, d["user"]) == WALLET - 100_000


async def test_rental_one_per_order_then_account_and_expiry(maker):  # noqa: F811
    d = await seed(maker)
    async with client(None) as c:
        two = await c.post("/api/v1/orders", headers=h(d["raw"]), json={"product_id": d["rent"], "quantity": 2})
        assert two.status_code == 400 and two.json()["error"]["code"] == "invalid_quantity"
        made = await c.post("/api/v1/orders", headers=h(d["raw"]), json={"product_id": d["rent"]})
        assert made.status_code == 201, made.text
        order = made.json()["order"]
        assert (order["type"], order["status"], order["stage"]) == ("rental", "processing", "preparing")
        assert order["expires_at"] is None and order["duration_days"] == 30
        code = order["order_code"]
        _, job = await job_of(maker, code)
        assert job.status == ServiceWorkStatus.READY  # bot tự lấy tài khoản như mua trên bot
        await set_job(maker, code, status=ServiceWorkStatus.SENT,
                      result_encrypted=encrypt_secret("Tài khoản: a@example.com\nMật khẩu: Pw1"))
        delivered = datetime(2026, 12, 22, 3, 0, tzinfo=UTC)
        async with maker() as s:
            stored = await s.scalar(select(Order).where(Order.order_code == code))
            stored.status, stored.delivered_at = OrderStatus.FULFILLED, delivered
            await s.commit()
        done = (await c.get(f"/api/v1/orders/{code}", headers=h(d["raw"]))).json()["order"]
        assert done["status"] == "completed" and "a@example.com" in done["result"]
        assert done["expires_at"] == (delivered + timedelta(days=30)).isoformat()
    assert await balance_of(maker, d["user"]) == WALLET - 50_000
