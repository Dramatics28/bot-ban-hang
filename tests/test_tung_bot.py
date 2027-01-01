"""Tùy chỉnh riêng từng bot: sản phẩm hiện ở bot nào, trang chủ riêng (25/12/2026)."""

import json
import uuid

import pytest
from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401

from app.core.security import encrypt_secret
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.organization import BotHiddenProduct, BotInstance
from app.services.bot_home import DEFAULT_HOME, home_for_bot, save_shared_home
from app.services.catalog import (
    get_active_product,
    list_category_states,
    list_products,
    list_start_product_states,
)
from app.services.notifications import queue_stock_added_notifications
from app.services.tenancy import get_default_context


@pytest.fixture
async def shop(maker):  # noqa: F811
    async with maker() as s:
        store, _ = await get_default_context(s)
        bots = [
            BotInstance(
                store_id=store.id, display_name=name, telegram_bot_id=i, telegram_username=name,
                token_encrypted=encrypt_secret(f"{i}:abcdefghijkl"), language="vi",
            )
            for i, name in ((11, "bot_mot"), (22, "bot_hai"))
        ]
        s.add_all(bots)
        await s.flush()
        s.add_all(
            BotConfiguration(store_id=store.id, bot_instance_id=b.id, shop_name=b.display_name)
            for b in bots
        )
        cats = [
            Category(store_id=store.id, name=n, slug=n.lower(), sort_order=i)
            for i, n in enumerate(("Game", "AI"))
        ]
        s.add_all(cats)
        await s.flush()

        def product(name, cat, **kw):
            return Product(
                store_id=store.id, category_id=cat.id, name=name, price_vnd=1000,
                product_type=ProductType.MANUAL_SERVICE, status=ProductStatus.ACTIVE, **kw,
            )

        items = [
            product("Steam", cats[0], show_on_shop_home=True),
            product("Roblox", cats[0]),
            product("GPT", cats[1]),
        ]
        s.add_all(items)
        await s.commit()
        return {
            "maker": maker, "store": store.id, "bots": [b.id for b in bots],
            "cats": [c.id for c in cats], "p": [p.id for p in items],
        }


async def _names(s, bot_id, cat):
    return {p.name for p in await list_products(s, cat, None, bot_id)}


async def test_mac_dinh_hien_tat_ca_va_an_rieng_tung_bot(shop):
    one, two = shop["bots"]
    async with client() as c:
        page = (await c.get(f"/admin-moi/bot/{one}/san-pham")).text
        assert page.count('name="hien"') == page.count(" checked>") == 3
        r = await c.post(
            f"/admin-moi/bot/{one}/san-pham",
            data={"csrf": csrf_of(page), "co": [str(x) for x in shop["p"]],
                  "hien": [str(shop["p"][1])]},
        )
        assert r.status_code == 303 and "ok=" in r.headers["location"]
        assert "1/3" in (await c.get("/admin-moi/bot")).text
        assert "Đang hiện 1/3" in (await c.get(f"/admin-moi/bot/{one}")).text
    async with shop["maker"]() as s:
        game, ai = shop["cats"]
        assert await _names(s, one, game) == {"Roblox"}
        assert await _names(s, two, game) == {"Steam", "Roblox"}
        # mọi sản phẩm của AI bị ẩn: bot một không còn nút danh mục AI
        assert [x.category.name for x in await list_category_states(s, None, one)] == ["Game"]
        assert len(await list_category_states(s, None, two)) == 2
        assert await list_start_product_states(s, None, one) == []
        assert len(await list_start_product_states(s, None, two)) == 1
        # nút cũ trong tin nhắn đã gửi cũng không mở/mua được ở bot đã ẩn
        assert await get_active_product(s, shop["p"][0], None, one) is None
        assert await get_active_product(s, shop["p"][0], None, two) is not None
        # hàng mới tự hiện
        s.add(Product(store_id=shop["store"], category_id=game, name="Mới", price_vnd=1,
                      product_type=ProductType.MANUAL_SERVICE, status=ProductStatus.ACTIVE))
        await s.flush()
        assert "Mới" in await _names(s, one, game)


async def test_trang_mo_tu_truoc_khong_an_hang_vua_them(shop):
    """Form chỉ gửi 2 sản phẩm (trang mở trước khi thêm cái thứ ba): cái thứ ba giữ nguyên."""
    one = shop["bots"][0]
    async with client() as c:
        page = (await c.get(f"/admin-moi/bot/{one}/san-pham")).text
        await c.post(
            f"/admin-moi/bot/{one}/san-pham",
            data={"csrf": csrf_of(page), "co": [str(x) for x in shop["p"][:2]],
                  "hien": [str(shop["p"][0])]},
        )
    async with shop["maker"]() as s:
        assert list(await s.scalars(select(BotHiddenProduct.product_id))) == [shop["p"][1]]


async def test_chon_bot_o_trang_sua_san_pham(shop):
    one, two = shop["bots"]
    pid = shop["p"][1]
    async with client() as c:
        page = (await c.get(f"/admin-moi/san-pham/{pid}")).text
        assert page.count('name="hien_bot"') == 2
        form = {"csrf": csrf_of(page), "category_id": str(shop["cats"][0]), "name": "Roblox",
                "price_vnd": "1000", "product_status": "ACTIVE", "is_available": "true",
                "product_type": "MANUAL_SERVICE"}
        r = await c.post(f"/admin-moi/san-pham/{pid}",
                         data={**form, "co_bot": [str(one), str(two)], "hien_bot": [str(one)]})
        assert "ok=" in r.headers["location"], r.headers["location"]
        async with shop["maker"]() as s:
            assert list(await s.scalars(select(BotHiddenProduct.bot_instance_id))) == [two]
        # form không có ô bot (bản cũ đang mở) không đụng tới lựa chọn
        await c.post(f"/admin-moi/san-pham/{pid}", data=form)
        async with shop["maker"]() as s:
            assert list(await s.scalars(select(BotHiddenProduct.bot_instance_id))) == [two]


async def test_trang_chu_rieng(shop):
    one, two = shop["bots"]
    shared = {**DEFAULT_HOME, "welcome_vi": "Chào chung", "support": "hotro_chung"}
    async with shop["maker"]() as s:
        await save_shared_home(s, shop["store"], shared)
        await s.commit()
    async with client() as c:
        page = (await c.get(f"/admin-moi/bot/{one}/trang-chu")).text
        assert "Chào chung" in page and "Dùng lại Trang chủ chung" not in page
        own = {**shared, "welcome_vi": "Shop game", "support": "hotro_game"}
        r = await c.post(f"/admin-moi/bot/{one}/trang-chu",
                         data={"csrf": csrf_of(page), "cfg": json.dumps(own)})
        assert "ok=" in r.headers["location"]
        bad = await c.post(f"/admin-moi/bot/{one}/trang-chu",
                           data={"csrf": csrf_of(page), "cfg": "{"})
        assert "loi=" in bad.headers["location"]
        assert "bot_mot" in (await c.get("/admin-moi/bot")).text

    async def state():
        async with shop["maker"]() as s:
            homes = [await home_for_bot(s, await s.get(BotInstance, b)) for b in (one, two)]
            supports = [
                await s.scalar(select(BotConfiguration.support_username).where(
                    BotConfiguration.bot_instance_id == b)) for b in (one, two)
            ]
            return [h["welcome_vi"] for h in homes], supports

    assert await state() == (["Shop game", "Chào chung"], ["hotro_game", "hotro_chung"])
    async with shop["maker"]() as s:  # sửa bản chung không đụng bot có trang riêng
        await save_shared_home(s, shop["store"], {**shared, "welcome_vi": "Chung 2",
                                                  "support": "hotro_moi"})
        await s.commit()
    assert await state() == (["Shop game", "Chung 2"], ["hotro_game", "hotro_moi"])
    async with client() as c:
        page = (await c.get(f"/admin-moi/bot/{one}/trang-chu")).text
        await c.post(f"/admin-moi/bot/{one}/trang-chu/dung-chung", data={"csrf": csrf_of(page)})
    assert await state() == (["Chung 2", "Chung 2"], ["hotro_moi", "hotro_moi"])


async def test_bao_hang_moi_bo_qua_bot_dang_an(shop, monkeypatch):
    sent = []

    async def fake(session, **kw):
        sent.append(kw["bot_instance_id"])

    from app.models.organization import BotSubscriber
    from app.models.user import User
    from app.services import notifications

    monkeypatch.setattr(notifications, "queue_campaign", fake)
    one, two = shop["bots"]
    async with shop["maker"]() as s:
        user = User(telegram_user_id=5, telegram_chat_id=5, store_id=shop["store"], id=uuid.uuid4())
        s.add(user)
        await s.flush()
        s.add_all(BotSubscriber(bot_instance_id=b, user_id=user.id, telegram_chat_id=5)
                  for b in (one, two))
        s.add(BotHiddenProduct(bot_instance_id=one, product_id=shop["p"][0]))
        await s.flush()
        await queue_stock_added_notifications(
            s, product=await s.get(Product, shop["p"][0]), added_count=1, created_by="t")
    assert sent == [two]
