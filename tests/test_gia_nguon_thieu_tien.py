"""Nguồn còn hàng nhưng thiếu tiền: giá bán phải theo nguồn còn hàng đó, không
nhảy sang giá của nguồn đã hết hàng; giá đổi giữa lúc khách chọn cách trả thì báo giá mới.

Run: pytest tests/test_gia_nguon_thieu_tien.py
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_admin_moi import client, maker  # noqa: F401  (fixture maker)
from test_customer_api import FakeCallback, balance_of, h, seed

from app.models.catalog import Product
from app.models.order import Order
from app.models.organization import BotInstance
from app.models.supplier import SupplierConnection, SupplierPricingMode, SupplierProduct
from app.services import supplier_orders as jobs


async def link(maker, product_id, sources):  # noqa: F811
    """sources: (mã nguồn, giá nhập, tồn, số dư) theo thứ tự ưu tiên; lãi 10.000đ."""
    now = datetime.now(UTC)
    async with maker() as s:
        product = await s.get(Product, product_id)
        for i, (code, cost, stock, balance) in enumerate(sources, 1):
            c = SupplierConnection(
                store_id=product.store_id, provider_code=code, display_name=code,
                api_key_encrypted=b"x", is_enabled=True, balance_vnd=balance,
                balance_checked_at=now,
            )
            s.add(c)
            await s.flush()
            m = SupplierProduct(
                supplier_id=c.id, product_id=product.id, external_product_id="1",
                supplier_price_vnd=cost, supplier_stock=stock, is_enabled=True, checked_at=now,
                pricing_mode=SupplierPricingMode.FIXED, markup_value=10_000, priority=i,
            )
            s.add(m)
        await s.flush()
        await jobs.reprice_from_sources(s, product, m)
        maps = list(await s.scalars(select(SupplierProduct)))
        conns = {c.id: c for c in await s.scalars(select(SupplierConnection))}
        lead = conns[jobs.lead_by_product(maps, conns, set())[product.id].supplier_id].provider_code
        stock = jobs.offer_stock(await jobs.supplier_choices(s, product.id))
        await s.commit()
        return product.price_vnd, product.cost_price_vnd, stock, lead


@pytest.mark.parametrize("sources,expected", [
    # đêm 25/12: hai nguồn đầu hết hàng, nguồn cuối còn 185 món nhưng ví chỉ còn 26.222đ
    ([("NGUON_C", 39_000, 0, 379_981), ("NGUON_D", 28_310, 0, 255_125),
      ("NGUON_A", 95_000, 185, 26_222)], (105_000, 95_000, 185, "NGUON_A")),
    # có nguồn mua được thì vẫn dùng nguồn đó dù xếp sau
    ([("NGUON_A", 95_000, 185, 26_222), ("NGUON_C", 39_000, 5, 379_981)],
     (49_000, 39_000, 5, "NGUON_C")),
    # hai nguồn cùng thiếu tiền: theo nguồn rẻ hơn (tự chọn rẻ nhất)
    ([("NGUON_A", 95_000, 4, 0), ("NGUON_C", 39_000, 5, 0)], (49_000, 39_000, 5, "NGUON_C")),
])
async def test_gia_theo_nguon_con_hang(maker, sources, expected):  # noqa: F811
    d = await seed(maker)
    assert await link(maker, d["product"], sources) == expected


class State:
    def __init__(self, data):
        self.data = data

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kw):
        self.data.update(kw)

    async def set_state(self, _):
        pass

    async def clear(self):
        self.data = {}


@pytest.mark.parametrize("wallet", [300_000, 125_000])
async def test_gia_doi_truoc_khi_tra_tien(maker, monkeypatch, wallet):  # noqa: F811
    from app.bot import handlers

    d = await seed(maker, wallet=wallet)
    async with maker() as s:
        (await s.get(BotInstance, d["bot"])).telegram_bot_id = 999
        await s.commit()
    monkeypatch.setattr(handlers, "SessionLocal", maker)

    async def co_cong(*_):  # shop thật có cổng khác ngoài ví, ví thiếu vẫn tạo được đơn
        return object()

    monkeypatch.setattr("app.services.usdt_pay.ready_usdt_account", co_cong)
    state = State({"purchase_product_id": str(d["product"])})
    reply = FakeCallback("x").message
    await handlers._apply_purchase_quantity(reply, 999, 77, 1, state)
    async with maker() as s:
        (await s.get(Product, d["product"])).price_vnd = 130_000
        await s.commit()
    pay = FakeCallback("payment_method:wallet")
    await handlers.checkout(pay, state)
    assert "130.000đ" in pay.alerts[0] and "Giá" in pay.alerts[0]
    assert await balance_of(maker, d["user"]) == wallet  # không trừ tiền theo giá khách chưa thấy
    async with maker() as s:
        assert await s.scalar(select(func.count(Order.id))) == 0


async def sync(maker, product_id, stocks):  # noqa: F811
    """Đồng bộ lần lượt từng nguồn như lịch chạy nền; stocks: mã nguồn -> (giá nhập, tồn)."""
    async with maker() as s:
        for code, (cost, stock) in stocks.items():
            c = await s.scalar(
                select(SupplierConnection).where(SupplierConnection.provider_code == code)
            )
            item = SimpleNamespace(
                product_id="1", name=code, price_vnd=cost, stock=stock, description=""
            )
            await jobs.apply_supplier_snapshot(s, c, [item], c.balance_vnd)
        await s.commit()
        product = await s.get(Product, product_id)
        return product.price_vnd, product.cost_price_vnd


async def test_moi_nguon_het_hang_giu_gia_gan_nhat(maker):  # noqa: F811
    d = await seed(maker)
    await link(maker, d["product"],
               [("NGUON_C", 39_000, 0, 379_981), ("NGUON_A", 95_000, 3, 326_222)])
    out = {"NGUON_C": (39_000, 0), "NGUON_A": (95_000, 0)}
    assert await sync(maker, d["product"], out) == (105_000, 95_000)
    assert await sync(maker, d["product"], out) == (105_000, 95_000)  # lần đồng bộ sau vẫn giữ
    async with maker() as s:  # đổi tiền lãi lúc đang hết hàng: tính trên giá nhập đang giữ
        maps = list(await s.scalars(select(SupplierProduct)))
        for m in maps:
            m.markup_value = 15_000
        product = await s.get(Product, d["product"])
        await jobs.reprice_from_sources(s, product, maps[0])
        assert product.price_vnd == 110_000
        await s.rollback()
    back = {"NGUON_C": (40_000, 5), "NGUON_A": (95_000, 0)}  # có hàng lại: theo nguồn có hàng
    assert await sync(maker, d["product"], back) == (50_000, 40_000)


async def test_mot_nguon_het_hang_van_theo_gia_nguon(maker):  # noqa: F811
    d = await seed(maker)
    await link(maker, d["product"], [("NGUON_A", 95_000, 3, 326_222)])
    assert await sync(maker, d["product"], {"NGUON_A": (97_000, 0)}) == (107_000, 97_000)


async def test_api_dai_ly_het_moi_nguon(maker):  # noqa: F811
    """Hết ở mọi nguồn: API báo tồn 0; đơn vẫn gửi vào thì từ chối, không trừ tiền."""
    d = await seed(maker)
    await link(maker, d["product"],
               [("NGUON_C", 39_000, 0, 379_981), ("NGUON_A", 95_000, 0, 326_222)])
    async with client(None) as c:
        items = (await c.get("/api/v1/products", headers=h(d["raw"]))).json()["products"]
        item = next(p for p in items if p["id"] == str(d["product"]))
        assert (item["stock"], item["available"], item["max_quantity"]) == (0, False, 0)
        r = await c.post("/api/v1/orders", headers=h(d["raw"]), json={"product_id": item["id"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "purchase_failed"
    assert await balance_of(maker, d["user"]) == 300_000
    async with maker() as s:
        assert await s.scalar(select(func.count(Order.id))) == 0


@pytest.mark.parametrize("balance,shown", [(26_222, 0), (200_000, 2), (30_000_000, 185)])
async def test_api_dai_ly_chi_bao_so_mua_duoc(maker, balance, shown):  # noqa: F811
    """Nguồn còn 185 món nhưng ví nguồn chỉ đủ mua vài món: API chỉ báo số mua được."""
    d = await seed(maker)
    await link(maker, d["product"], [("NGUON_A", 95_000, 185, balance)])
    async with client(None) as c:
        items = (await c.get("/api/v1/products", headers=h(d["raw"]))).json()["products"]
        item = next(p for p in items if p["id"] == str(d["product"]))
        assert (item["stock"], item["available"]) == (shown, shown > 0)
        if not shown:
            r = await c.post("/api/v1/orders", headers=h(d["raw"]), json={"product_id": item["id"]})
            assert r.status_code == 409 and r.json()["error"]["code"] == "temporarily_unavailable"
    assert await balance_of(maker, d["user"]) == 300_000


async def test_nut_bao_gia_cu_va_bam_vi_hai_lan(maker, monkeypatch):  # noqa: F811
    from app.bot import handlers

    d = await seed(maker)
    async with maker() as s:
        (await s.get(BotInstance, d["bot"])).telegram_bot_id = 999
        price = (await s.get(Product, d["product"])).price_vnd
        await s.commit()
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    state = State({
        "purchase_product_id": str(d["product"]), "purchase_quantity": 1,
        "purchase_total": price, "purchase_message_id": 8,
    })

    def nut(message_id):
        callback = FakeCallback("payment_method:wallet")
        callback.message.message_id = message_id
        return callback

    cu = nut(7)
    await handlers.checkout(cu, state)
    assert "báo giá cũ" in cu.alerts[0]
    assert await balance_of(maker, d["user"]) == 300_000
    await asyncio.gather(handlers.checkout(nut(8), state), handlers.checkout(nut(8), state))
    assert await balance_of(maker, d["user"]) == 300_000 - price
    async with maker() as s:
        assert await s.scalar(select(func.count(Order.id))) == 1


async def test_bam_mon_khac_trong_luc_gui_bao_gia(maker, monkeypatch):  # noqa: F811
    """Khách bấm món khác khi tin báo giá đang gửi: nút ở tin đó vẫn phải mua đúng món đã báo."""
    from app.bot import handlers

    d = await seed(maker)
    async with maker() as s:
        (await s.get(BotInstance, d["bot"])).telegram_bot_id = 999
        await s.commit()
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    state = State({"purchase_product_id": str(d["product"])})
    reply = FakeCallback("x").message

    async def answer(*_, **__):
        state.data["purchase_product_id"] = "mon-khac"
        return SimpleNamespace(message_id=5)

    reply.answer = answer
    await handlers._apply_purchase_quantity(reply, 999, 77, 1, state)
    assert state.data["purchase_product_id"] == str(d["product"])
    assert state.data["purchase_message_id"] == 5
