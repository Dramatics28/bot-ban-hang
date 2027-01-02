"""API đại lý /api/v1: key (chỉ lưu hash, thu hồi), số dư, sản phẩm, mua bằng ví, client_ref
chống mua trùng, lỗi không trừ ví, trang tài liệu, và khối API key ở trang khách.

Run: pytest tests/test_customer_api.py
"""

import re
import uuid

from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)

from app.core.security import encrypt_secret
from app.models.api_key import CustomerApiKey
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, InventoryItem, Product, ProductStatus, ProductType
from app.models.order import Order, OrderSource, OrderStatus
from app.models.organization import BotInstance, BotSubscriber, Store
from app.models.payment import Wallet, WalletLedger
from app.models.user import User
from app.services.customer_api import create_key, hash_key

PRICE = 120_000


async def seed(maker, *, wallet=300_000, stock=3):  # noqa: F811
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        bot = BotInstance(store_id=store.id, is_default=True, display_name="Shop")
        s.add(bot)
        await s.flush()
        s.add(BotConfiguration(bot_instance_id=bot.id, store_id=store.id))
        user = User(
            telegram_user_id=77, telegram_chat_id=77, telegram_username="daily", store_id=store.id,
            api_enabled=True,
        )
        cat = Category(name="AI", slug="ai", is_active=True)
        s.add_all([user, cat])
        await s.flush()
        s.add(BotSubscriber(bot_instance_id=bot.id, user_id=user.id, telegram_chat_id=77))
        product = Product(
            category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="ChatGPT Plus",
            price_vnd=PRICE, status=ProductStatus.ACTIVE, is_available=True, store_id=store.id,
        )
        manual = Product(
            category_id=cat.id, product_type=ProductType.MANUAL_SERVICE, name="Giao tay",
            price_vnd=1000, status=ProductStatus.ACTIVE, is_available=True, store_id=store.id,
        )
        s.add_all([product, manual, Wallet(user_id=user.id, balance_vnd=wallet)])
        await s.flush()
        for i in range(stock):
            s.add(InventoryItem(product_id=product.id, encrypted_payload=encrypt_secret(f"acc{i}|pw{i}")))
        key, raw = await create_key(s, user=user, bot=bot, name="web A", created_by="chu")
        await s.commit()
        return {"raw": raw, "user": user.id, "bot": bot.id, "product": product.id,
                "manual": manual.id, "key": key.id}


def h(raw):
    return {"X-API-Key": raw}


async def balance_of(maker, user_id):  # noqa: F811
    async with maker() as s:
        return (await s.scalar(select(Wallet).where(Wallet.user_id == user_id))).balance_vnd


async def test_key_is_hashed_and_auth_required(maker):  # noqa: F811
    d = await seed(maker)
    async with maker() as s:
        key = await s.get(CustomerApiKey, d["key"])
        assert key.key_hash == hash_key(d["raw"]) and d["raw"] not in key.key_hash
        assert d["raw"].startswith(key.key_prefix)
    async with client(None) as c:
        assert (await c.get("/api/v1/me")).status_code == 401
        bad = await c.get("/api/v1/me", headers=h("sk_live_sai"))
        assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_key"
        me = await c.get("/api/v1/me", headers=h(d["raw"]))
        assert me.status_code == 200 and me.json()["balance_vnd"] == 300_000
        bearer = await c.get("/api/v1/me", headers={"Authorization": f"Bearer {d['raw']}"})
        assert bearer.status_code == 200


async def test_products_list_auto_and_manual(maker):  # noqa: F811
    d = await seed(maker)
    async with client(None) as c:
        items = (await c.get("/api/v1/products", headers=h(d["raw"]))).json()["products"]
    assert [(p["name"], p["type"]) for p in items] == [("ChatGPT Plus", "auto"), ("Giao tay", "manual")]
    assert items[0]["stock"] == 3 and items[0]["price_vnd"] == PRICE and items[0]["available"]
    assert items[1]["stock"] is None and items[1]["available"] and not items[1]["requires_info"]


async def test_buy_charges_wallet_returns_accounts_and_client_ref_dedupes(maker):  # noqa: F811
    d = await seed(maker)
    body = {"product_id": str(d["product"]), "quantity": 2, "client_ref": "DON-1"}
    async with client(None) as c:
        first = await c.post("/api/v1/orders", headers=h(d["raw"]), json=body)
        assert first.status_code == 201, first.text
        order = first.json()["order"]
        assert order["status"] == "completed" and order["total_vnd"] == 2 * PRICE
        assert sorted(order["accounts"]) == ["acc0|pw0", "acc1|pw1"]
        again = await c.post("/api/v1/orders", headers=h(d["raw"]), json=body)
        assert again.status_code == 200 and again.json()["duplicate"] is True
        assert again.json()["order"]["order_code"] == order["order_code"]
        got = await c.get(f"/api/v1/orders/{order['order_code']}", headers=h(d["raw"]))
        assert got.status_code == 200 and got.json()["order"]["quantity"] == 2
        listed = await c.get("/api/v1/orders", headers=h(d["raw"]))
        assert [o["order_code"] for o in listed.json()["orders"]] == [order["order_code"]]
    assert await balance_of(maker, d["user"]) == 300_000 - 2 * PRICE  # trừ đúng 1 lần
    async with maker() as s:
        orders = list(await s.scalars(select(Order)))
        assert len(orders) == 1 and orders[0].source == OrderSource.API
        assert orders[0].status == OrderStatus.PAID
        assert len(list(await s.scalars(select(WalletLedger)))) == 1


async def test_errors_do_not_charge(maker):  # noqa: F811
    d = await seed(maker, wallet=100_000)
    async with client(None) as c:
        poor = await c.post("/api/v1/orders", headers=h(d["raw"]), json={"product_id": str(d["product"])})
        assert poor.status_code == 402 and poor.json()["error"]["code"] == "insufficient_balance"
        missing = await c.post("/api/v1/orders", headers=h(d["raw"]), json={"product_id": str(uuid.uuid4())})
        assert missing.status_code == 404
        qty = await c.post(
            "/api/v1/orders", headers=h(d["raw"]), json={"product_id": str(d["product"]), "quantity": 0}
        )
        assert qty.status_code == 400
        other = await c.get("/api/v1/orders/DH-KHONG-CO", headers=h(d["raw"]))
        assert other.status_code == 404
    assert await balance_of(maker, d["user"]) == 100_000
    async with maker() as s:
        assert list(await s.scalars(select(Order))) == []


async def test_out_of_stock_rolls_back(maker):  # noqa: F811
    d = await seed(maker, stock=1)
    async with client(None) as c:
        r = await c.post(
            "/api/v1/orders", headers=h(d["raw"]), json={"product_id": str(d["product"]), "quantity": 2}
        )
    assert r.status_code == 409 and r.json()["error"]["code"] == "purchase_failed"
    assert await balance_of(maker, d["user"]) == 300_000


async def test_docs_page_both_languages(maker):  # noqa: F811
    async with client(None) as c:
        vi = await c.get("/api/docs")
        en = await c.get("/api/docs?lang=en")
    assert vi.status_code == 200 and "API đại lý" in vi.text and "https://test/api/v1" in vi.text
    assert en.status_code == 200 and "Reseller API" in en.text
    d = await seed(maker)
    async with client(None) as c:
        item = (await c.get("/api/v1/products", headers=h(d["raw"]))).json()["products"][0]
        bad = await c.post("/api/v1/orders", headers=h(d["raw"]), json={})
    assert bad.status_code == 422 and "detail" in bad.json() and "error" not in bad.json()
    fields = set(item) - {"id", "type", "name", "category", "price_vnd"}
    assert "warranty_hours" in fields
    for page in (vi.text, en.text):  # trường nào API trả thì tài liệu phải giải thích
        assert not [f for f in fields if f"<code>{f}</code>" not in page]
        assert not re.search(r"\{(types|products|examples|quantity|stages|errors|note|BASE)\}", page)


async def test_admin_creates_shows_once_and_revokes(maker):  # noqa: F811
    d = await seed(maker)
    page_url = f"/admin-moi/khach-hang/{d['user']}"
    async with client() as c:
        page = await c.get(page_url)
        assert page.status_code == 200 and "API đại lý" in page.text and "web A" in page.text
        form = {"csrf": csrf_of(page.text), "bot_id": str(d["bot"]), "name": "web B"}
        assert "Tạo API key" not in page.text  # đang có key: mỗi người chỉ 1
        for url in (f"{page_url}/api-key", f"/admin-moi/api/{d['user']}/key"):
            second = await c.post(url, data=form)
            assert second.status_code == 303 and "loi=" in second.headers["location"]
        async with maker() as s:
            assert len(list(await s.scalars(select(CustomerApiKey)))) == 1
        await c.post(f"{page_url}/api-key/{d['key']}/thu-hoi", data=form)
        assert "Tạo API key" in (await c.get(page_url)).text
        made = await c.post(f"{page_url}/api-key", data=form)
        assert made.status_code == 200 and made.headers["cache-control"] == "no-store"
        raw = re.search(r'id="api-new" value="(sk_live_[^"]+)"', made.text).group(1)
        assert "location" not in made.headers
        again = await c.get(page_url)
        assert raw not in again.text  # không xem lại được
        async with maker() as s:
            new = await s.scalar(select(CustomerApiKey).where(CustomerApiKey.name == "web B"))
        assert new.key_hash == hash_key(raw)
        gone = await c.post(f"{page_url}/api-key/{new.id}/thu-hoi", data={"csrf": csrf_of(again.text)})
        assert gone.status_code == 303 and "ok=" in gone.headers["location"]
        # không có csrf -> 403
        assert (await c.post(f"{page_url}/api-key", data={"bot_id": str(d["bot"])})).status_code == 403
    async with client(None) as c:
        assert (await c.get("/api/v1/me", headers=h(raw))).status_code == 401
        assert (await c.get("/api/v1/me", headers=h(d["raw"]))).status_code == 401


class FakeMessage:
    def __init__(self):
        self.sent, self.edited = [], []

    async def answer(self, text, reply_markup=None, **_):
        self.sent.append((text, reply_markup))

    async def edit_text(self, text, reply_markup=None, **_):
        self.edited.append((text, reply_markup))


class FakeCallback:
    def __init__(self, data, telegram_id=77, bot_id=999):
        from types import SimpleNamespace

        self.data = data
        self.from_user = SimpleNamespace(id=telegram_id)
        self.bot = SimpleNamespace(id=bot_id)
        self.message = FakeMessage()
        self.alerts = []

    async def answer(self, text=None, show_alert=False):
        self.alerts.append(text)


async def test_bot_button_creates_lists_and_revokes_own_key(maker, monkeypatch):  # noqa: F811
    from app.bot import handlers

    d = await seed(maker)
    async with maker() as s:
        bot = await s.get(BotInstance, d["bot"])
        bot.telegram_bot_id = 999
        await s.commit()
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    monkeypatch.setattr(handlers, "_docs_url", lambda: "https://shop.test/api/docs")

    menu = FakeCallback("api_info")
    await handlers.api_info(menu)
    text, kb = menu.message.sent[0]
    assert "API đại lý" in text and "sk_live_" in text  # key admin đã tạo cho khách
    buttons = [b for row in kb.inline_keyboard for b in row]
    # mỗi người 1 key: có key rồi thì không còn nút tạo, bấm nút cũ cũng không ra key thứ 2
    assert [b.callback_data for b in buttons[:-1]] == [f"api_del:{d['key']}"]
    assert buttons[-1].url == "https://shop.test/api/docs?lang=vi"
    stale = FakeCallback("api_new")
    await handlers.api_new(stale)
    assert stale.message.sent == [] and "chỉ có 1 API key" in stale.alerts[0]
    async with client(None) as c:  # key cũ vẫn chạy
        assert (await c.get("/api/v1/me", headers=h(d["raw"]))).status_code == 200
    first = FakeCallback(f"api_del:{d['key']}")
    await handlers.api_delete(first)
    assert first.message.edited[-1][1].inline_keyboard[0][0].callback_data == "api_new"

    new = FakeCallback("api_new")
    await handlers.api_new(new)
    sent, markup = new.message.sent[0]
    raw = re.search(r"<code>(sk_live_[^<]+)</code>", sent).group(1)
    assert markup.inline_keyboard[0][0].copy_text.text == raw
    async with client(None) as c:
        assert (await c.get("/api/v1/me", headers=h(raw))).status_code == 200
    async with maker() as s:
        mine = await s.scalar(select(CustomerApiKey).where(CustomerApiKey.key_hash == hash_key(raw)))

    stranger = FakeCallback(f"api_del:{mine.id}", telegram_id=12345)
    await handlers.api_delete(stranger)  # chưa /start -> không đụng key người khác
    async with client(None) as c:
        assert (await c.get("/api/v1/me", headers=h(raw))).status_code == 200

    gone = FakeCallback(f"api_del:{mine.id}")
    await handlers.api_delete(gone)
    async with client(None) as c:
        assert (await c.get("/api/v1/me", headers=h(raw))).status_code == 401
    assert gone.message.edited[-1][1].inline_keyboard[0][0].callback_data == "api_new"


async def test_bot_button_respects_api_access(maker, monkeypatch):  # noqa: F811
    from app.bot import handlers

    d = await seed(maker)
    async with maker() as s:
        bot = await s.get(BotInstance, d["bot"])
        bot.telegram_bot_id = 999
        s.add(User(telegram_user_id=55, telegram_chat_id=55, telegram_username="la"))
        (await s.get(User, d["user"])).api_enabled = False
        await s.commit()
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    stranger = FakeCallback("api_info", telegram_id=55)
    await handlers.api_info(stranger)
    assert "Liên hệ hỗ trợ" in stranger.message.sent[0][0]
    blocked = FakeCallback("api_new", telegram_id=55)
    await handlers.api_new(blocked)
    assert blocked.message.sent == [] and "chưa mở API" in blocked.alerts[0]
    async with maker() as s:  # shop bật "ai cũng tự tạo key"
        (await s.scalar(select(Store))).api_self_serve = True
        await s.commit()
    opened = FakeCallback("api_new", telegram_id=55)
    await handlers.api_new(opened)
    assert "sk_live_" in opened.message.sent[0][0]


async def test_admin_api_page_add_toggle_and_remove(maker):  # noqa: F811
    d = await seed(maker)
    async with maker() as s:
        s.add(User(telegram_user_id=88, telegram_chat_id=88, telegram_username="BanBe", first_name="Nam"))
        await s.commit()
    async with client() as c:
        assert 'href="/admin-moi/api"' in (await c.get("/admin-moi/menu")).text  # menu mobile
        page = await c.get("/admin-moi/api")
        assert page.status_code == 200 and "Quản lý API" in page.text and "/api/docs" in page.text
        assert "daily" in page.text  # người đang có key
        csrf = csrf_of(page.text)
        missing = await c.post("/admin-moi/api/them", data={"csrf": csrf, "who": "@khongco", "bot_id": str(d["bot"])})
        assert "loi=" in missing.headers["location"]
        added = await c.post(
            "/admin-moi/api/them",
            data={"csrf": csrf, "who": "@banbe", "bot_id": str(d["bot"]), "make_key": "true", "name": "web Nam"},
        )
        assert added.status_code == 200 and "location" not in added.headers
        raw = re.search(r'id="api-new" value="(sk_live_[^"]+)"', added.text).group(1)
        assert raw not in (await c.get("/admin-moi/api")).text
        toggled = await c.post("/admin-moi/api/cai-dat", data={"csrf": csrf, "self_serve": "true"})
        assert toggled.status_code == 303
        async with maker() as s:
            nam = await s.scalar(select(User).where(User.telegram_user_id == 88))
            assert nam.api_enabled and (await s.scalar(select(Store))).api_self_serve
        gone = await c.post(f"/admin-moi/api/{nam.id}/bo-quyen", data={"csrf": csrf})
        assert gone.status_code == 303 and "thu%20h%E1%BB%93i%201%20key" in gone.headers["location"]
        assert (await c.post("/admin-moi/api/cai-dat", data={"self_serve": "true"})).status_code == 403
    async with maker() as s:
        assert not (await s.scalar(select(User).where(User.telegram_user_id == 88))).api_enabled
    async with client(None) as c:
        assert (await c.get("/api/v1/me", headers=h(raw))).status_code == 401


async def test_key_accepted_without_bearer_word_in_either_header(maker):  # noqa: F811
    d = await seed(maker)
    async with client(None) as c:
        for headers in (
            {"Authorization": d["raw"]},
            {"X-API-Key": f"Bearer {d['raw']}"},
            {"X-API-Key": f"  {d['raw']}  "},
        ):
            assert (await c.get("/api/v1/me", headers=headers)).status_code == 200, headers


async def test_no_key_for_disabled_bot_and_page_hides_it(maker):  # noqa: F811
    d = await seed(maker)
    async with maker() as s:
        store = await s.scalar(select(Store))
        dead = BotInstance(store_id=store.id, display_name="Bot cũ", is_enabled=False)
        s.add(dead)
        await s.flush()
        user = await s.get(User, d["user"])
        try:
            await create_key(s, user=user, bot=dead, name="x", created_by="chu")
            raise AssertionError("không được tạo key cho bot đang tắt")
        except ValueError as exc:
            assert "đang tắt" in str(exc)
        await s.commit()
        dead_id = dead.id
    async with client() as c:
        page = await c.get("/admin-moi/api")
        assert f'name="bot_id" value="{dead_id}"' not in page.text
        assert f'<option value="{dead_id}"' not in page.text
        assert f'name="bot_id" value="{d["bot"]}"' in page.text


async def test_key_on_another_bot_counts_and_shows(maker, monkeypatch):  # noqa: F811
    """Key ở bot A: sang bot B vẫn thấy key đó, không tạo thêm được."""
    from app.bot import handlers

    d = await seed(maker)
    async with maker() as s:
        store = await s.scalar(select(Store))
        s.add(BotInstance(store_id=store.id, display_name="Bot B", telegram_bot_id=1000))
        await s.commit()
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    menu = FakeCallback("api_info", bot_id=1000)
    await handlers.api_info(menu)
    datas = [b.callback_data for row in menu.message.sent[0][1].inline_keyboard for b in row]
    assert f"api_del:{d['key']}" in datas and "api_new" not in datas
    again = FakeCallback("api_new", bot_id=1000)
    await handlers.api_new(again)
    assert again.message.sent == [] and "chỉ có 1 API key" in again.alerts[0]


async def test_api_table_one_action_per_state(maker):  # noqa: F811
    """Có key: chỉ nút Thu hồi key. Thu hồi rồi: chỉ nút Tạo key, key cũ gom vào mục thu gọn."""
    d = await seed(maker)
    async with client() as c:
        page = (await c.get("/admin-moi/api")).text
        assert "Thu hồi key</button>" in page and "Tạo key</button>" not in page
        assert "key đã thu hồi" not in page
        await c.post(f"/admin-moi/api/key/{d['key']}/thu-hoi", data={"csrf": csrf_of(page)})
        page = (await c.get("/admin-moi/api")).text
        assert "Thu hồi key</button>" not in page and "Tạo key</button>" in page
        assert "1 key đã thu hồi" in page
