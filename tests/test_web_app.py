"""Web app mua hàng trong Telegram: đăng nhập bằng chữ ký, mua, trả tiền, xem đơn, nạp ví, nút bot.

Run: pytest tests/test_web_app.py
"""

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from sqlalchemy import func, select
from test_admin_moi import client, maker  # noqa: F401  (fixture maker)
from test_customer_api import PRICE, balance_of
from test_vi_thieu_van_thanh_toan import CAM, don, het_vi, shop  # noqa: F401  (fixture shop)

from app.bot.keyboards import shop_keyboard
from app.core.security import encrypt_secret
from app.models.catalog import InventoryItem, InventoryStatus, Product
from app.models.order import Order, OrderStatus
from app.models.organization import (
    AdminNotification,
    BotHiddenProduct,
    BotInstance,
    BotSubscriber,
    Partner,
    PaymentAccount,
    PaymentAccountCurrency,
)
from app.models.payment import (
    Delivery,
    DeliveryStatus,
    PaymentAttempt,
    ServiceWorkOrder,
    ServiceWorkStatus,
)
from app.models.user import User, UserStatus
from app.services.bot_home import DEFAULT_HOME, _merged

TOKEN = "1:thu"


def sign(user_id=77, token=TOKEN, at=None, **user):
    data = {
        "auth_date": str(int(at or time.time())),
        "user": json.dumps({"id": user_id, "first_name": "An", **user}),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


@pytest.fixture
async def web(maker, shop):  # noqa: F811
    async with maker() as s:
        bot = await s.get(BotInstance, shop["bot"])
        bot.token_encrypted = encrypt_secret(TOKEN)
        await s.commit()

    async def call(path, body=None, init=None, bot=None):
        async with client(None) as c:
            url = f"/cua-hang/{bot or shop['bot']}/api/{path}"
            head = {"X-Tg-Init": sign() if init is None else init}
            r = await (c.get(url, headers=head) if body is None else c.post(url, json=body, headers=head))
        return r.status_code, r.json()

    shop["call"] = call
    shop["buy"] = lambda method, **kw: call("don", {
        "product": str(shop["product"]), "qty": 1, "method": method, "total": PRICE, **kw,
    })
    return shop


async def test_login(web, maker):  # noqa: F811
    call = web["call"]
    for bad in ("", "x=1", sign(token="2:khac"), sign(at=time.time() - 90_000), sign() + "0"):
        status, data = await call("mo", init=bad)
        assert (status, data["error"]["code"]) == (401, "login"), bad
    status, data = await call("mo")
    assert status == 200 and data["me"]["balance"] == 300_000
    assert {a["name"] for a in data["items"]} == {"ChatGPT Plus", "Giao tay"}
    # khách mới mở thẳng web app: được ghi nhận như /start, ví 0đ
    status, data = await call("mo", init=sign(88))
    assert status == 200 and data["me"]["balance"] == 0
    async with maker() as s:
        user = await s.scalar(select(User).where(User.telegram_user_id == 88))
        assert await s.scalar(select(BotSubscriber.id).where(BotSubscriber.user_id == user.id))
        user.status = UserStatus.BLOCKED
        bot = await s.get(BotInstance, web["bot"])
        await s.commit()
        assert (await call("mo", init=sign(88)))[0] == 403
        bot.is_enabled = False
        await s.commit()
    assert (await call("mo"))[0] == 404


async def test_buy_with_wallet_then_see_goods(web, maker):  # noqa: F811
    status, order = await web["buy"]("wallet")
    assert status == 200 and order["state"] == "wait"
    assert await balance_of(maker, web["user"]) == 300_000  # mới tạo đơn, chưa trừ
    path = f"don/{order['code']}"
    status, order = await web["call"](f"{path}/vi", {})
    assert status == 200 and order["state"] == "work" and order["goods"] == []
    assert await balance_of(maker, web["user"]) == 300_000 - PRICE
    assert (await web["call"](f"{path}/vi", {}))[1]["state"] == "work"  # bấm lại không trừ hai lần
    assert await balance_of(maker, web["user"]) == 300_000 - PRICE
    async with maker() as s:
        row = await s.scalar(select(Order))
        row.status = OrderStatus.FULFILLED
        for stock in await s.scalars(select(InventoryItem).where(InventoryItem.reserved_order_id == row.id)):
            stock.status = InventoryStatus.SOLD  # như khi bot giao xong
            stock.sold_order_id = row.id
        delivery = await s.scalar(select(Delivery))
        await s.commit()
        assert (await web["call"](path))[1]["goods"] == []  # bot chưa gửi xong thì chưa hiện
        delivery.status = DeliveryStatus.SENT
        await s.commit()
    goods = (await web["call"](path))[1]["goods"]
    assert any("acc" in value for _, value in goods[0]["rows"])
    assert (await web["call"](path, init=sign(88)))[0] == 404  # người khác không xem được


async def test_bank_usdt_cancel(web, maker):  # noqa: F811
    status, order = await web["buy"]("bank")
    box = order["boxes"][0]
    assert status == 200 and box["number"] == "123" and box["vnd"] == PRICE and box["code"]
    status, again = await web["buy"]("bank")
    assert again["code"] == order["code"]  # bấm lại dùng đơn cũ
    assert (await web["call"](f"don/{order['code']}/huy", {}))[1]["state"] == "cancel"
    assert (await web["call"](f"don/{order['code']}/huy", {}))[0] == 409
    assert (await web["buy"]("usdt"))[0] == 409  # shop chưa bật USDT


async def test_usdt_order_and_topup(web, maker, monkeypatch):  # noqa: F811
    from app.services import webapp

    async with maker() as s:
        bot = await s.get(BotInstance, web["bot"])
        pay_to = PaymentAccount(
            store_id=bot.store_id, provider_code="BINANCE", display_name="USDT",
            currency=PaymentAccountCurrency.USDT, is_enabled=True, account_number="12345678",
            account_name="", bank_name="", usdt_rate_vnd=26_000,
            usdt_config={"pay_source": "stc"},
            credentials_encrypted=encrypt_secret(json.dumps({"stc_token": "x"})),
        )
        s.add(pay_to)
        await s.commit()

    async def ready(session, _bot):
        return await session.get(PaymentAccount, pay_to.id)

    monkeypatch.setattr(webapp, "ready_usdt_account", ready)
    _, order = await web["buy"]("usdt")
    status, box = await web["call"](f"don/{order['code']}/usdt", {"network": "pay"})
    assert status == 200, box
    assert box["to"] == "12345678" and box["qr"].startswith("data:image/png")
    assert float(box["amount"]) >= PRICE / 26_000
    boxes = (await web["call"](f"don/{order['code']}"))[1]["boxes"]
    assert [b["network"] for b in boxes if b["kind"] == "usdt"] == ["pay"]
    assert (await web["call"](f"don/{order['code']}/usdt", {"network": "trc20"}))[0] == 409
    status, data = await web["call"]("nap", {"amount": 52_000, "method": "pay"})
    assert status == 200 and float(data["box"]["amount"]) >= 2


async def test_price_stock_hidden(web, maker):  # noqa: F811
    status, data = await web["buy"]("wallet", total=PRICE - 1)
    assert status == 409 and "Giá vừa thay đổi" in data["error"]["message"]
    async with maker() as s:
        assert await s.scalar(select(func.count(Order.id))) == 0
        s.add(BotHiddenProduct(bot_instance_id=web["bot"], product_id=web["product"]))
        await s.commit()
    assert (await web["buy"]("wallet"))[0] == 404
    _, data = await web["call"]("mo")
    assert "ChatGPT Plus" not in {a["name"] for a in data["items"]}


async def test_sold_out_is_not_shown_as_in_stock(web, maker):  # noqa: F811
    async with maker() as s:
        for item in await s.scalars(select(InventoryItem)):
            await s.delete(item)
        await s.commit()
    _, data = await web["call"]("mo")
    item = next(a for a in data["items"] if a["name"] == "ChatGPT Plus")
    assert item["ok"] is False and item["stock"] is None
    assert (await web["buy"]("bank"))[0] == 409


async def test_shop_short_of_funds(web, maker):  # noqa: F811
    await het_vi(web)
    status, data = await web["buy"]("wallet")
    if status == 200:
        status, data = await web["call"](f"don/{data['code']}/vi", {})
    assert status == 409 and "@example" in data["error"]["message"]
    assert not any(word in data["error"]["message"].lower() for word in CAM)
    assert await balance_of(maker, web["user"]) == 300_000
    async with maker() as s:
        assert await s.scalar(select(func.count(AdminNotification.id)))


async def test_partner_bot_never_reaches_shop_wallet(web, maker):  # noqa: F811
    """Chủ bot CTV ký được tên bất kỳ ai bằng token của mình: chỉ được thấy ví, đơn bên CTV."""
    _, order = await web["buy"]("bank")
    async with maker() as s:
        main = await s.get(BotInstance, web["bot"])
        partner = Partner(store_id=main.store_id, display_name="CTV")
        s.add(partner)
        await s.flush()
        bot = BotInstance(
            store_id=main.store_id, partner_id=partner.id, display_name="CTV",
            token_encrypted=encrypt_secret("9:ctv"),
        )
        s.add(bot)
        await s.commit()
        other = bot.id
    init = sign(token="9:ctv")
    _, data = await web["call"]("mo", init=init, bot=other)
    assert data["me"]["balance"] == 0 and data["me"]["orders"] == [] and data["items"] == []
    for path in (f"don/{order['code']}/vi", f"don/{order['code']}/huy"):
        assert (await web["call"](path, {}, init=init, bot=other))[0] == 404
    assert (await web["call"]("mo", init=init))[0] == 401  # chữ ký bot này không dùng cho bot kia


async def test_topup(web, maker):  # noqa: F811
    assert (await web["call"]("nap", {"amount": 5000, "method": "bank"}))[0] == 409
    status, data = await web["call"]("nap", {"amount": 50_000, "method": "bank"})
    assert status == 200 and data["box"]["vnd"] == 50_000
    async with maker() as s:
        attempt = await s.scalar(select(PaymentAttempt))
        assert attempt.payment_account_id == web["account"]
    assert (await web["call"](f"nap/{data['ref']}"))[1]["state"] == "wait"
    assert (await web["call"](f"nap/{data['ref']}", init=sign(88)))[0] == 404


async def test_info_goes_to_the_chosen_order(web, maker):  # noqa: F811
    async with maker() as s:
        product = await s.get(Product, web["manual"])
        product.customer_info_prompt = "Gửi email của bạn"
        await s.commit()
    codes = []
    for _ in range(2):
        _, order = await web["buy"]("wallet", product=str(web["manual"]), total=1000)
        codes.append(order["code"])
        await web["call"](f"don/{order['code']}/vi", {})
    async with maker() as s:
        for job in await s.scalars(select(ServiceWorkOrder)):
            assert job.status == ServiceWorkStatus.READY
            job.info_requested_at = func.now()
        await s.commit()
    path = f"don/{codes[1]}"
    _, order = await web["call"](path)
    assert order["ask"] == "Gửi email của bạn" and order["email"]
    status, data = await web["call"](f"{path}/thong-tin", {"text": "sai"})
    assert status == 400 and "email" in data["error"]["message"]
    status, order = await web["call"](f"{path}/thong-tin", {"text": "a@example.com"})
    assert status == 200 and order["given"] == "a@example.com" and order["ask"] is None
    assert (await web["call"](f"don/{codes[0]}"))[1]["given"] is None


async def test_news_switch(web):
    assert (await web["call"]("bao-hang", {"on": False}))[1] == {"news": False}
    assert (await web["call"]("khach"))[1]["news"] is False


async def test_page_and_files(web, maker):  # noqa: F811
    async with client(None) as c:
        r = await c.get(f"/cua-hang/{web['bot']}")
        assert r.status_code == 200 and "frame-ancestors" in r.headers["content-security-policy"]
        assert "admin" not in r.text and 'class="ad-' not in r.text
        assert not any(word in r.text.lower() for word in CAM)
        assert (await c.get("/cua-hang/phong/fonts.css")).status_code == 200
        for name in ("moi.css", "fonts/../moi.css", "../../main.py"):
            assert (await c.get(f"/cua-hang/phong/{name}")).status_code == 404
        import re  # mọi logo trang nhắc tới đều có tệp

        names = re.findall(r"\[/.+?/,'([a-z.-]+)','#", r.text)
        assert len(names) > 30
        for name in names:
            found = await c.get(f"/cua-hang/logo/{name if '.' in name else name + '.svg'}")
            assert found.status_code == 200, name
        assert (await c.get("/cua-hang/logo/webapp.py")).status_code == 404
        assert (await c.get(f"/cua-hang/{web['bot']}/anh/sp/{web['product']}")).status_code == 404


def test_bot_button():
    def buttons(home, url):
        return [b for row in shop_keyboard([], [], "vi", home, url).inline_keyboard for b in row]

    assert not any(b.web_app for b in buttons(_merged(None), "https://example.com/a"))  # mặc định tắt
    old = {"buttons": [b for b in DEFAULT_HOME["buttons"] if b["id"] != "webapp"]}
    assert [b["id"] for b in _merged(old)["buttons"]][-1] == "webapp"
    on = _merged({"buttons": [{**b, "on": True} for b in DEFAULT_HOME["buttons"]]})
    assert buttons(on, "https://example.com/a")[0].web_app.url == "https://example.com/a"
    assert not any(b.web_app for b in buttons(on, ""))


@pytest.mark.parametrize("viewer,partner,seen", [(77, False, True), (78, False, False), (0, False, False), (77, True, False)])
async def test_preview_button_only_for_shop_admin(monkeypatch, viewer, partner, seen):
    """Nút còn tắt: chỉ ID admin của bot shop, trong chat riêng, thấy nút xem trước."""
    from app.bot import handlers

    bot = SimpleNamespace(id="b", partner_id="p" if partner else None)

    async def give(value):
        return value

    for name, value in (
        ("_find_bot_instance", bot), ("get_bot_configuration", None), ("home_for_bot", _merged(None)),
        ("list_start_product_states", []), ("list_category_states", []), ("admin_ids_for_bot", [77]),
    ):
        monkeypatch.setattr(handlers, name, lambda *a, _v=value, **k: give(_v))
    monkeypatch.setattr(handlers, "_web_app_url", lambda b, lang, private: "https://example.com/a" if private else "")
    _, keyboard = await handlers._home_content(None, 1, "vi", viewer=viewer)
    found = [b for row in keyboard.inline_keyboard for b in row if b.web_app]
    assert bool(found) is seen
    assert all("khách chưa thấy" in b.text for b in found)


def test_url_only_private_vietnamese_https(monkeypatch):
    from app.bot import handlers
    from app.core import config

    bot = SimpleNamespace(id="b")
    for base, private, language, want in (
        ("https://example.com/", True, "vi", "https://example.com/cua-hang/b"),
        ("https://example.com", False, "vi", ""),
        ("https://example.com", True, "en", ""),
        ("http://example.com", True, "vi", ""),
    ):
        monkeypatch.setattr(config, "get_settings", lambda b=base: SimpleNamespace(public_base_url=b))
        assert handlers._web_app_url(bot, language, private) == want
