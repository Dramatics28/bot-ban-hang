"""Tự chọn nguồn rẻ nhất, công tắc xếp tay, lãi riêng từng nguồn, đổi giá ngay khi ví cạn
(26/12/2026).

Run: pytest tests/test_tu_chon_nguon.py
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)
from test_customer_api import balance_of, h, seed
from test_gia_nguon_thieu_tien import link, sync

from app.core.security import encrypt_secret
from app.models.catalog import Product
from app.models.order import Order, OrderStatus
from app.models.organization import BotInstance
from app.models.supplier import SupplierConnection, SupplierOrder, SupplierProduct
from app.services import supplier_orders as jobs
from app.services.orders import create_pending_order
from app.services.payments import WalletPurchaseError, pay_order_with_wallet
from app.services.supplier_api import SupplierAPIError

DU = 5_000_000
A, B, C = "NGUON_A", "NGUON_B", "NGUON_C"


async def ba_nguon(maker, product_id, a=(5, DU), b=(5, DU), c=(5, DU), rieng_c=5_000):  # noqa: F811
    """Ví dụ của chủ shop: A nhập 50 bán 60, B nhập 55 bán 65, C nhập 60 bán 65. Xếp tay: C, B, A."""
    await link(maker, product_id, [(C, 60_000, *c), (B, 55_000, *b), (A, 50_000, *a)])
    async with maker() as s:
        for conn in await s.scalars(select(SupplierConnection)):
            conn.api_key_encrypted = encrypt_secret("khoa")
            if conn.provider_code == C:
                m = await s.scalar(
                    select(SupplierProduct).where(SupplierProduct.supplier_id == conn.id)
                )
                m.own_markup_vnd = rieng_c
        await s.flush()
        await jobs.reprice_from_sources(s, await s.get(Product, product_id), m)
        await s.commit()


async def dang_dung(maker, d):  # noqa: F811
    """(giá, giá nhập, nguồn sẽ mua hoặc None, tồn trên bot)."""
    async with maker() as s:
        product = await s.get(Product, d["product"])
        choices = await jobs.supplier_choices(s, product.id)
        m, c = choices[0]
        buy = c.provider_code if jobs.skip_reason(m, c) is None else None
        return product.price_vnd, product.cost_price_vnd, buy, jobs.offer_stock(choices)


async def thay(maker, d):  # noqa: F811
    """Như dang_dung, thêm tồn API trả cho đại lý."""
    now = await dang_dung(maker, d)
    async with client(None) as c:
        items = (await c.get("/api/v1/products", headers=h(d["raw"]))).json()["products"]
    item = next(p for p in items if p["id"] == str(d["product"]))
    assert item["price_vnd"] == now[0]
    return *now, item["stock"]


@pytest.mark.parametrize("nguon,mong", [
    ({}, (60_000, 50_000, A, 5, 5)),
    ({"a": (0, DU)}, (65_000, 55_000, B, 5, 5)),  # A hết hàng
    ({"a": (5, 10_000)}, (65_000, 55_000, B, 5, 5)),  # A thiếu tiền
    ({"a": (0, DU), "b": (5, 10_000)}, (65_000, 60_000, C, 5, 5)),  # A hết, B thiếu tiền
    ({"a": (5, 0), "b": (5, 0), "c": (5, 0)}, (60_000, 50_000, None, 5, 0)),  # ví nào cũng thiếu
    ({"a": (2, DU), "c": (90, DU)}, (60_000, 50_000, A, 2, 2)),  # tồn theo nguồn đang dùng
])
async def test_vi_du_a_b_c(maker, nguon, mong):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"], **nguon)
    assert await thay(maker, d) == mong


async def test_a_co_hang_lai_thi_quay_ve_a(maker):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(0, DU))
    assert (await sync(maker, d["product"], {A: (50_000, 3)})) == (60_000, 50_000)
    # nguồn đổi giá thành rẻ nhất: tự chuyển sang, không cần xếp lại
    assert (await sync(maker, d["product"], {C: (40_000, 5)})) == (45_000, 40_000)


async def test_het_ca_ba_giu_gia_va_lai_rieng(maker):  # noqa: F811
    """Đang bán hàng của C (lãi riêng 5.000đ) thì hết sạch: giữ 65.000đ, không cộng lãi của A."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(0, DU), b=(0, DU))
    het = {A: (50_000, 0), C: (60_000, 0)}
    for _ in range(2):
        assert (await sync(maker, d["product"], het)) == (65_000, 60_000)
    assert (await sync(maker, d["product"], {C: (61_000, 0)})) == (65_000, 60_000)
    assert (await sync(maker, d["product"], {B: (55_000, 1)})) == (65_000, 55_000)


async def test_cong_tac_xep_tay_va_lai_rieng_tren_trang(maker):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"], rieng_c=None)
    url = f"/admin-moi/san-pham/{d['product']}"
    async with client() as c:
        page = (await c.get(url)).text
        assert "Tự chọn rẻ nhất" in page and "/thu-tu/len" not in page
        assert page.index(A) < page.index(B) < page.index(C)
        csrf = csrf_of(page)
        r = await c.post(f"{url}/nguon/che-do/xep-tay", data={"csrf": csrf})
        assert r.status_code == 303
        assert (await dang_dung(maker, d))[2] == A  # xếp tay bắt đầu từ đúng thứ tự đang thấy
        page = (await c.get(url)).text
        assert "/thu-tu/len" in page
        async with maker() as s:
            ids = {
                conn.provider_code: m.id
                for m, conn in await s.execute(
                    select(SupplierProduct, SupplierConnection).join(
                        SupplierConnection, SupplierConnection.id == SupplierProduct.supplier_id
                    )
                )
            }
            cat = (await s.get(Product, d["product"])).category_id
        await c.post(f"{url}/nguon/{ids[B]}/thu-tu/len", data={"csrf": csrf})
        assert (await dang_dung(maker, d))[:3] == (65_000, 55_000, B)

        form = {
            "csrf": csrf, "category_id": str(cat), "name": "ChatGPT Plus", "price_vnd": "1",
            "product_status": "ACTIVE", "is_available": "true", "auto_price": "true",
            "markup_vnd": "10000", f"lai_nguon_{ids[B]}": "7.000", f"lai_nguon_{ids[C]}": "",
        }
        bad = await c.post(url, data=form | {f"lai_nguon_{ids[A]}": "-5"})
        assert "loi=" in bad.headers["location"]
        saved = await c.post(url, data=form | {f"lai_nguon_{ids[A]}": ""})
        assert "ok=" in saved.headers["location"], saved.headers["location"]
        assert (await dang_dung(maker, d))[:3] == (62_000, 55_000, B)

        for trang in ("so-sanh-gia", "san-pham"):  # các trang danh sách dùng cùng thứ tự nguồn
            assert (await c.get(f"/admin-moi/{trang}")).status_code == 200
        await c.post(f"{url}/nguon/che-do/tu-dong", data={"csrf": csrf})
        assert (await dang_dung(maker, d))[:3] == (60_000, 50_000, A)


class FakeSource:
    """Nguồn giả: ví và giá thật nằm ở đây, bot chỉ biết số đã đồng bộ."""

    def __init__(self, code, state):
        self.code, self.state = code, state

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def balance(self):
        return self.state["vi"][self.code]

    async def create_order(self, external_id, ref, quantity=1, **_):
        cost = self.state["gia"][self.code] * quantity
        if self.state["vi"][self.code] < cost:
            raise SupplierAPIError("không đủ số dư", 402)
        self.state["vi"][self.code] -= cost
        self.state["mua"].append(self.code)
        return SimpleNamespace(
            code="N1", total_vnd=cost, accounts=[f"tk{i}|mk" for i in range(quantity)]
        )


async def mua(maker, monkeypatch, d, state, quantity=1):  # noqa: F811
    monkeypatch.setattr(jobs, "SessionLocal", maker)
    monkeypatch.setattr(jobs, "supplier_client", lambda code, *_: FakeSource(code, state))
    async with client(None) as c:
        r = await c.post("/api/v1/orders", headers=h(d["raw"]),
                         json={"product_id": str(d["product"]), "quantity": quantity})
    if r.status_code == 201:
        async with maker() as s:
            job = await s.scalar(select(SupplierOrder).order_by(SupplierOrder.created_at.desc()))
        await jobs.process_job(job.id)
    return r


async def test_vi_can_thi_doi_nguon_va_gia_ngay(maker, monkeypatch):  # noqa: F811
    """Mua xong ví A còn thiếu: giá nhảy sang B luôn, không chờ đồng bộ. Món khác lấy chung ví A
    cũng đổi theo."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(5, 70_000))
    async with maker() as s:
        first = await s.get(Product, d["product"])
        other = Product(
            category_id=first.category_id, product_type=first.product_type, name="Món khác",
            price_vnd=1, status=first.status, is_available=True, store_id=first.store_id,
        )
        s.add(other)
        await s.flush()
        for conn in list(await s.scalars(select(SupplierConnection))):
            if conn.provider_code in (A, B):
                m = await s.scalar(
                    select(SupplierProduct).where(SupplierProduct.supplier_id == conn.id)
                )
                s.add(SupplierProduct(
                    supplier_id=conn.id, product_id=other.id, external_product_id="2",
                    supplier_price_vnd=30_000 if conn.provider_code == A else 45_000,
                    supplier_stock=9, is_enabled=True, checked_at=m.checked_at,
                    pricing_mode=m.pricing_mode, markup_value=10_000, priority=1,
                ))
        await s.flush()
        await jobs.reprice_from_sources(s, other, m)
        assert other.price_vnd == 40_000
        await s.commit()
    state = {"vi": {A: 70_000, B: DU, C: DU}, "gia": {A: 50_000, B: 55_000, C: 60_000}, "mua": []}
    assert (await mua(maker, monkeypatch, d, state)).status_code == 201
    assert state["mua"] == [A]
    assert await thay(maker, d) == (65_000, 55_000, B, 5, 5)
    async with maker() as s:
        assert (await s.get(Product, other.id)).price_vnd == 55_000


async def test_nguon_bao_thieu_tien_luc_mua(maker, monkeypatch):  # noqa: F811
    """Số dư đã lưu còn đủ nhưng ví thật đã cạn: hoàn tiền thay vì mua B lỗ, đơn sau theo giá B."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state = {"vi": {A: 1_000, B: DU, C: DU}, "gia": {A: 50_000, B: 55_000, C: 60_000}, "mua": []}
    assert (await mua(maker, monkeypatch, d, state)).status_code == 201
    assert state["mua"] == []
    assert await balance_of(maker, d["user"]) == 300_000
    assert await thay(maker, d) == (65_000, 55_000, B, 5, 5)


@pytest.mark.parametrize("a", [(2, DU), (90, 110_000)])
async def test_khong_ban_gia_re_roi_mua_nguon_dat(maker, monkeypatch, a):  # noqa: F811
    """A chỉ bán được 2 món (hết hàng hoặc ví chỉ đủ 2): đơn 3 món không được mua ở B với giá A."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=a)
    state = {"vi": {A: a[1], B: DU, C: DU}, "gia": {A: 50_000, B: 55_000, C: 60_000}, "mua": []}
    r = await mua(maker, monkeypatch, d, state, quantity=3)
    assert r.status_code == 409 and "tối đa 2" in r.json()["error"]["message"]
    assert await balance_of(maker, d["user"]) == 300_000
    async with maker() as s:
        assert await s.scalar(select(func.count(Order.id))) == 0
    assert (await mua(maker, monkeypatch, d, state, quantity=2)).status_code == 201
    assert state["mua"] == [A]


async def test_nguon_go_mon_khoi_danh_muc_thi_doi_gia(maker):  # noqa: F811
    """A gỡ hẳn món khỏi API: bot mua ở B thì giá bán cũng phải theo B."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        await jobs.apply_supplier_snapshot(s, conn, [], DU)
        await s.commit()
    assert (await dang_dung(maker, d))[:3] == (65_000, 55_000, B)


async def test_vi_nguon_dat_vua_nap_khong_ban_gia_cu(maker, monkeypatch):  # noqa: F811
    """Mọi ví cạn, B vừa được nạp: không nhận đơn theo giá của A rồi mua ở B."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(5, 0), b=(5, 0), c=(5, 0))
    state = {"vi": {A: 0, B: DU, C: 0}, "gia": {A: 50_000, B: 55_000, C: 60_000}, "mua": []}
    monkeypatch.setattr(jobs, "supplier_client", lambda code, *_: FakeSource(code, state))
    r = await mua(maker, monkeypatch, d, state)
    assert r.status_code == 400 and "Giá" in r.json()["error"]["message"]
    assert state["mua"] == [] and await balance_of(maker, d["user"]) == 300_000
    # giá mới đã được ghi: đặt lại ngay thì mua được ở B
    assert (await mua(maker, monkeypatch, d, state)).status_code == 201
    assert state["mua"] == [B] and await balance_of(maker, d["user"]) == 235_000


async def test_con_mot_nguon_van_sua_duoc_lai_rieng(maker):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    async with maker() as s:
        for m in await s.scalars(select(SupplierProduct)):
            if m.own_markup_vnd is None:
                await s.delete(m)
        await s.commit()
    async with client() as c:
        assert 'name="lai_nguon_' in (await c.get(f"/admin-moi/san-pham/{d['product']}")).text


async def test_nguon_dat_vua_nap_van_chan_so_luong(maker, monkeypatch):  # noqa: F811
    """A chỉ đủ tiền 1 món, B đắt hơn vừa được nạp: đơn 2 món không được mua ở B với giá A."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(5, 60_000), b=(5, 0), c=(5, 0))
    state = {"vi": {A: 60_000, B: DU, C: 0}, "gia": {A: 50_000, B: 55_000, C: 60_000}, "mua": []}
    monkeypatch.setattr(jobs, "supplier_client", lambda code, *_: FakeSource(code, state))
    r = await mua(maker, monkeypatch, d, state, quantity=2)
    assert r.status_code == 409 and "tối đa 1" in r.json()["error"]["message"]
    assert state["mua"] == [] and await balance_of(maker, d["user"]) == 300_000


# --- nguồn rẻ hết sau khi khách đặt: giá tăng theo nguồn kế tiếp, shop không chịu phần chênh ---


async def dat(maker, d, quantity=1):  # noqa: F811
    """Đơn chờ thanh toán, như khách vừa mở mã QR."""
    async with maker() as s:
        order = await create_pending_order(
            s, user_id=d["user"], product_id=d["product"], quantity=quantity
        )
        await s.commit()
        return order.id, order.bot_instance_id, order.total_vnd


async def tra_vi(maker, d, order_id, bot_id):  # noqa: F811
    async with maker() as s:
        await pay_order_with_wallet(s, order_id=order_id, user_id=d["user"], bot_instance_id=bot_id)
        await s.commit()
        return await s.scalar(select(SupplierOrder.id).where(SupplierOrder.order_id == order_id))


def gia_lap_nguon(monkeypatch, maker, **vi):  # noqa: F811
    state = {"vi": {A: DU, B: DU, C: DU} | vi, "gia": {A: 50_000, B: 55_000, C: 60_000}, "mua": []}
    tin = []

    async def gui(**kw):
        tin.append(kw["text"])

    monkeypatch.setattr(jobs, "SessionLocal", maker)
    monkeypatch.setattr(jobs, "supplier_client", lambda code, *_: FakeSource(code, state))
    monkeypatch.setattr(jobs, "send_for_bot_user", gui)
    return state, tin


async def test_chua_tra_tien_thi_bao_gia_moi(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, _ = gia_lap_nguon(monkeypatch, maker)
    cu, bot, tong = await dat(maker, d)
    assert tong == 60_000
    await sync(maker, d["product"], {A: (50_000, 0)})
    with pytest.raises(WalletPurchaseError, match=r"65\.000đ"):
        await tra_vi(maker, d, cu, bot)
    assert await balance_of(maker, d["user"]) == 300_000
    # đặt lại: không mở lại đơn giá cũ; đơn cũ không bị huỷ vì khách có thể vừa chuyển khoản
    moi, bot, tong = await dat(maker, d)
    assert moi != cu and tong == 65_000
    assert (await dat(maker, d))[0] == moi
    async with maker() as s:
        assert (await s.get(Order, cu)).status == OrderStatus.PENDING_PAYMENT
    await jobs.process_job(await tra_vi(maker, d, moi, bot))
    assert state["mua"] == [B]
    assert await balance_of(maker, d["user"]) == 300_000 - 65_000


async def test_da_tra_gia_cu_thi_hoan_vi(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, tin = gia_lap_nguon(monkeypatch, maker)
    order_id, bot, _ = await dat(maker, d)
    job = await tra_vi(maker, d, order_id, bot)
    assert await balance_of(maker, d["user"]) == 240_000
    await sync(maker, d["product"], {A: (50_000, 0)})
    for _ in range(2):  # chạy lại không hoàn hai lần
        await jobs.process_job(job)
    assert state["mua"] == [] and await balance_of(maker, d["user"]) == 300_000
    async with maker() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.PAID_OUT_OF_STOCK
    assert len(tin) == 1 and "65.000đ" in tin[0] and "60.000đ" in tin[0]


@pytest.mark.parametrize("ma", [400, 402, 409])
async def test_nguon_re_tu_choi_luc_mua(maker, monkeypatch, ma):  # noqa: F811
    """A từ chối lúc mua: hoàn ví, không mua B; giá sang B ngay nên khách đặt lại mua được."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, tin = gia_lap_nguon(monkeypatch, maker)

    async def tu_choi(self, *_, **__):
        raise SupplierAPIError("từ chối", ma)

    that = FakeSource.create_order
    monkeypatch.setattr(
        FakeSource, "create_order",
        lambda self, *a, **k: (tu_choi if self.code == A else that)(self, *a, **k),
    )
    order_id, bot, _ = await dat(maker, d)
    await jobs.process_job(await tra_vi(maker, d, order_id, bot))
    assert state["mua"] == [] and await balance_of(maker, d["user"]) == 300_000
    assert "65.000đ" in tin[0]
    assert (await dang_dung(maker, d))[:3] == (65_000, 55_000, B)
    order_id, bot, _ = await dat(maker, d)
    await jobs.process_job(await tra_vi(maker, d, order_id, bot))
    assert state["mua"] == [B]


async def test_nguon_ke_khong_dat_hon_thi_van_mua(maker, monkeypatch):  # noqa: F811
    """C nhập 60 lãi riêng 0đ = 60.000đ, bằng giá khách đã trả: mua luôn, khỏi hoàn tiền."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], b=(0, DU), rieng_c=0)
    state, _ = gia_lap_nguon(monkeypatch, maker)
    order_id, bot, tong = await dat(maker, d)
    job = await tra_vi(maker, d, order_id, bot)
    await sync(maker, d["product"], {A: (50_000, 0)})
    await jobs.process_job(job)
    assert state["mua"] == [C]


async def test_admin_tang_lai_khong_anh_huong_don_da_dat(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, _ = gia_lap_nguon(monkeypatch, maker)
    order_id, bot, _ = await dat(maker, d)
    async with maker() as s:
        for m in await s.scalars(select(SupplierProduct)):
            m.markup_value = 20_000
        await jobs.reprice_from_sources(s, await s.get(Product, d["product"]), m)
        await s.commit()
    await jobs.process_job(await tra_vi(maker, d, order_id, bot))
    assert state["mua"] == [A] and await balance_of(maker, d["user"]) == 240_000


async def test_api_dai_ly_gui_gia_da_thay(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(0, DU))
    gia_lap_nguon(monkeypatch, maker)
    body = {"product_id": str(d["product"])}
    async with client(None) as c:
        r = await c.post(
            "/api/v1/orders", json=body, headers=h(d["raw"]) | {"X-Expected-Price": "60000"}
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "price_changed"
        assert "65.000đ" in r.json()["error"]["message"]
        assert await balance_of(maker, d["user"]) == 300_000
        async with maker() as s:
            assert await s.scalar(select(func.count(Order.id))) == 0
        r = await c.post(
            "/api/v1/orders", json=body, headers=h(d["raw"]) | {"X-Expected-Price": "65000"}
        )
        assert r.status_code == 201


async def test_nguon_qua_han_dong_bo_thi_dat_lai_duoc(maker, monkeypatch):  # noqa: F811
    """A lâu không đồng bộ được: giá lưu vẫn là 60 nhưng bot chỉ mua ở B. Đặt lại phải ra 65."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, tin = gia_lap_nguon(monkeypatch, maker)
    cu, bot, _ = await dat(maker, d)
    da_tra = await tra_vi(maker, d, cu, bot)
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        conn.balance_checked_at -= timedelta(hours=1)
        await s.commit()
    await jobs.process_job(da_tra)
    assert "65.000đ" in tin[0] and await balance_of(maker, d["user"]) == 300_000
    moi, bot, tong = await dat(maker, d)
    assert tong == 65_000
    await jobs.process_job(await tra_vi(maker, d, moi, bot))
    assert state["mua"] == [B]


async def test_dong_bo_loi_thi_gia_van_doi(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    gia_lap_nguon(monkeypatch, maker)
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        conn.balance_checked_at -= timedelta(hours=1)
        await s.commit()
    await jobs.refresh_active_suppliers()  # FakeSource không có products(): đồng bộ lỗi
    assert (await dang_dung(maker, d))[:3] == (65_000, 55_000, B)


async def test_gia_giam_khong_mo_lai_don_dat_hon(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(0, DU))
    gia_lap_nguon(monkeypatch, maker)
    cu, _, tong = await dat(maker, d)
    assert tong == 65_000
    await sync(maker, d["product"], {A: (50_000, 5)})
    moi, _, tong = await dat(maker, d)
    assert moi != cu and tong == 60_000


async def test_don_gia_cu_khong_chiem_gioi_han(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    gia_lap_nguon(monkeypatch, maker)
    for q in (1, 2, 3):
        await dat(maker, d, q)
    await sync(maker, d["product"], {A: (50_000, 0)})
    assert [(await dat(maker, d, q))[2] for q in (4, 1)] == [260_000, 65_000]


async def test_thieu_tien_cho_don_nhieu_mon_van_ban_don_le(maker, monkeypatch):  # noqa: F811
    """Ví A thật chỉ đủ 2 món: đơn 3 món được hoàn, đơn 1 món vẫn mua ở A giá 60."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, tin = gia_lap_nguon(monkeypatch, maker, **{A: 110_000})
    order_id, bot, _ = await dat(maker, d, 3)
    await jobs.process_job(await tra_vi(maker, d, order_id, bot))
    assert state["mua"] == [] and await balance_of(maker, d["user"]) == 300_000
    assert "Giá mới" not in tin[0]
    order_id, bot, tong = await dat(maker, d)
    assert tong == 60_000
    await jobs.process_job(await tra_vi(maker, d, order_id, bot))
    assert state["mua"] == [A]


async def test_hai_luot_hoan_cung_luc_khong_de_so_du(maker, monkeypatch):  # noqa: F811
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    gia_lap_nguon(monkeypatch, maker)
    viec = []
    for q in (1, 2):
        order_id, bot, _ = await dat(maker, d, q)
        viec.append(await tra_vi(maker, d, order_id, bot))
    await sync(maker, d["product"], {A: (50_000, 0)})
    await asyncio.gather(*(jobs.process_job(x) for x in viec * 2))
    assert await balance_of(maker, d["user"]) == 300_000


async def test_api_qua_han_dong_bo_bao_gia_moi_roi_mua_duoc(maker, monkeypatch):  # noqa: F811
    """Lượt đầu bị từ chối kèm giá mới; danh sách hàng đổi giá ngay nên lượt sau mua được."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, _ = gia_lap_nguon(monkeypatch, maker)
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        conn.balance_checked_at -= timedelta(hours=1)
        await s.commit()
    r = await mua(maker, monkeypatch, d, state)
    assert r.status_code == 400 and r.json()["error"]["code"] == "price_changed"
    assert await balance_of(maker, d["user"]) == 300_000
    assert (await thay(maker, d))[:3] == (65_000, 55_000, B)
    assert (await mua(maker, monkeypatch, d, state)).status_code == 201
    assert state["mua"] == [B]


async def test_nguon_duy_nhat_tang_gia_thi_tam_ngung_ban(maker, monkeypatch):  # noqa: F811
    """Nguồn báo giá đã tăng: hoàn tiền và không bán giá cũ nữa cho tới khi đồng bộ giá mới."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], b=(0, DU), c=(0, DU))
    state, _ = gia_lap_nguon(monkeypatch, maker)

    async def tang_gia(self, *_, **__):
        raise SupplierAPIError("giá đã tăng", 400, price_changed=True)

    goi = []

    async def dem(self, *_, **__):
        goi.append(self.code)
        return await tang_gia(self)

    monkeypatch.setattr(FakeSource, "create_order", dem)
    cho, bot, _ = await dat(maker, d, 2)
    da_tra, bot, _ = await dat(maker, d, 3)
    await tra_vi(maker, d, da_tra, bot)
    assert (await mua(maker, monkeypatch, d, state)).status_code == 201
    await jobs.process_supplier_orders()  # đơn đã trả còn xếp hàng: hoàn luôn, không gọi lại nguồn
    with pytest.raises(WalletPurchaseError):  # đơn chờ cũ: không thu tiền
        await tra_vi(maker, d, cho, bot)
    assert goi == [A] and await balance_of(maker, d["user"]) == 300_000
    assert (await mua(maker, monkeypatch, d, state)).status_code == 409
    assert (await sync(maker, d["product"], {A: (52_000, 5)})) == (62_000, 52_000)


async def test_nhieu_mon_o_nguon_ke_ban_bang_gia(maker, monkeypatch):  # noqa: F811
    """Ví A chỉ đủ 1 món; C nhập cao hơn nhưng bán cùng giá: đơn 2 món mua ở C."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(5, 60_000), b=(0, DU), rieng_c=0)
    state, _ = gia_lap_nguon(monkeypatch, maker)
    assert (await mua(maker, monkeypatch, d, state, quantity=2)).status_code == 201
    assert state["mua"] == [C] and await balance_of(maker, d["user"]) == 180_000


async def test_tang_lai_khong_hoan_don_nhieu_mon(maker, monkeypatch):  # noqa: F811
    """Đơn 2 món mua ở C ngay từ đầu; admin chỉ tăng lãi C thì đơn đã trả vẫn được giao."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(5, 60_000), b=(0, DU), rieng_c=0)
    state, _ = gia_lap_nguon(monkeypatch, maker)
    order_id, bot, tong = await dat(maker, d, 2)
    assert tong == 120_000
    job = await tra_vi(maker, d, order_id, bot)
    async with maker() as s:
        for m in await s.scalars(select(SupplierProduct)):
            if m.own_markup_vnd is not None:
                m.own_markup_vnd = 9_000
        await s.commit()
    await jobs.process_job(job)
    assert state["mua"] == [C]


async def test_nguon_tang_gia_ma_nguon_ke_re_hon_thi_doi_gia(maker, monkeypatch):  # noqa: F811
    """A báo tăng giá, C bán rẻ hơn giá đã trả: mua ở C và giá trên bot theo C ngay."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], b=(0, DU), rieng_c=-2_000)
    state, _ = gia_lap_nguon(monkeypatch, maker)
    that = FakeSource.create_order

    async def nguon(self, *a, **k):
        if self.code == A:
            raise SupplierAPIError("giá đã tăng", 400, price_changed=True)
        return await that(self, *a, **k)

    monkeypatch.setattr(FakeSource, "create_order", nguon)
    assert (await mua(maker, monkeypatch, d, state)).status_code == 201
    assert state["mua"] == [C]
    assert (await dang_dung(maker, d))[:3] == (58_000, 60_000, C)


async def test_dat_nhieu_mon_khong_lap_bao_doi_gia(maker, monkeypatch):  # noqa: F811
    """Ví A ghi đủ 1 món nhưng thật ra đã cạn, B vừa nạp: đơn 2 món báo giá mới một lần rồi mua được."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(5, 60_000), b=(5, 0), c=(5, 0))
    state, _ = gia_lap_nguon(monkeypatch, maker, **{A: 0, C: 0})
    assert (await mua(maker, monkeypatch, d, state, quantity=2)).status_code == 400
    assert (await thay(maker, d))[:3] == (65_000, 55_000, B)
    assert (await mua(maker, monkeypatch, d, state, quantity=2)).status_code == 201
    assert state["mua"] == [B]


class DaTaoLuot(Exception):
    pass


@pytest.mark.parametrize("vi_b,mong", [(DU, "65.000đ"), (0, None)])
async def test_usdt_khong_thu_gia_cu(maker, monkeypatch, vi_b, mong):  # noqa: F811
    """Đơn chờ giá 60, A hết hàng: nút USDT báo giá mới; B còn hàng mà chỉ thiếu tiền thì vẫn đưa
    mã (tiền về mà còn thiếu thì cộng vào số dư khách)."""
    from app.bot import handlers

    d = await seed(maker)
    await ba_nguon(maker, d["product"], c=(0, DU))
    gia_lap_nguon(monkeypatch, maker, **{B: vi_b})
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    async with maker() as s:
        (await s.get(BotInstance, d["bot"])).telegram_bot_id = 999
        await s.commit()
    order_id, _, _ = await dat(maker, d)
    await sync(maker, d["product"], {A: (50_000, 0)})
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == B))
        conn.balance_vnd = vi_b
        await s.commit()

    async def tai_khoan(*_):
        return SimpleNamespace()

    async def khong_tao(*_, **__):
        assert mong is None, "không được tạo lượt USDT"
        raise DaTaoLuot

    monkeypatch.setattr(handlers, "ready_usdt_account", tai_khoan)
    monkeypatch.setattr(handlers, "ready_methods", lambda _: ["pay"])
    monkeypatch.setattr(handlers, "order_attempt", khong_tao)
    if mong is None:
        with pytest.raises(DaTaoLuot):
            await handlers._usdt_payment(None, 999, 77, "o", str(order_id), "pay")
        return
    assert mong in await handlers._usdt_payment(None, 999, 77, "o", str(order_id), "pay")
    assert await tin_vi(maker) == []


@pytest.mark.parametrize("cach", ["usdt", "vi"])
async def test_huy_don_trong_luc_hoi_so_du(maker, monkeypatch, cach):  # noqa: F811
    """Đơn bị huỷ đúng lúc bot chờ nguồn trả lời: không gửi mã USDT, không trừ ví."""
    from app.bot import handlers
    from app.services import payments

    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    gia_lap_nguon(monkeypatch, maker)
    monkeypatch.setattr(handlers, "SessionLocal", maker)
    async with maker() as s:
        (await s.get(BotInstance, d["bot"])).telegram_bot_id = 999
        await s.commit()
    order_id, bot, _ = await dat(maker, d)

    async def hoi(*_):
        async with maker() as s:
            (await s.get(Order, order_id)).status = OrderStatus.CANCELLED
            await s.commit()

    async def khong_tao(*_, **__):
        raise AssertionError("không được tạo lượt USDT")

    async def tai_khoan(*_):
        return SimpleNamespace()

    monkeypatch.setattr(handlers, "ensure_supplier_funds", hoi)
    monkeypatch.setattr(payments, "ensure_supplier_funds", hoi)
    monkeypatch.setattr(handlers, "ready_usdt_account", tai_khoan)
    monkeypatch.setattr(handlers, "ready_methods", lambda _: ["pay"])
    monkeypatch.setattr(handlers, "order_attempt", khong_tao)
    if cach == "usdt":
        assert "không còn" in await handlers._usdt_payment(None, 999, 77, "o", str(order_id), "pay")
    else:
        with pytest.raises(WalletPurchaseError, match="không còn chờ"):
            await tra_vi(maker, d, order_id, bot)
    async with maker() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.CANCELLED
    assert await balance_of(maker, d["user"]) == 300_000


async def test_so_du_shop_chinh_that_quyet_dinh_gia(maker, monkeypatch):  # noqa: F811
    """Nguồn A là Shop chính: số đã lưu còn đủ nhưng ví thật đã cạn thì báo giá mới trước khi thu."""
    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, _ = gia_lap_nguon(monkeypatch, maker)
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        conn.provider_code = "MAIN_SHOP"
        await s.commit()
    state["vi"]["MAIN_SHOP"], state["gia"]["MAIN_SHOP"] = DU, 50_000
    order_id, bot, tong = await dat(maker, d)
    qr, bot, _ = await dat(maker, d, 2)
    assert tong == 60_000
    state["vi"]["MAIN_SHOP"] = 0
    with pytest.raises(WalletPurchaseError, match=r"65\.000đ"):
        await tra_vi(maker, d, order_id, bot)
    # vừa nạp lại, số đã lưu còn cũ: đơn đã trả vẫn mua ở Shop chính, không hoàn vô lý
    state["vi"]["MAIN_SHOP"] = DU
    job = await tra_vi(maker, d, qr, bot)
    async with maker() as s:
        conn = await s.scalar(
            select(SupplierConnection).where(SupplierConnection.provider_code == "MAIN_SHOP")
        )
        conn.balance_vnd = 0
        await s.commit()
    await jobs.process_job(job)
    assert state["mua"] == ["MAIN_SHOP"]


@pytest.mark.parametrize("cach", ["huy", "het_han"])
async def test_vua_tra_vi_thi_khong_bi_huy_de_len(maker, monkeypatch, cach):  # noqa: F811
    """Luồng huỷ/hết hạn đã đọc đơn còn chờ, khách trả ví xong trước khi nó ghi: đơn phải còn PAID."""
    from sqlalchemy.orm import selectinload

    from app.services import expiry
    from app.services.orders import cancel_pending_order

    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    gia_lap_nguon(monkeypatch, maker)
    order_id, bot, _ = await dat(maker, d)
    if cach == "huy":
        async with maker() as s:
            order = await s.scalar(
                select(Order).options(selectinload(Order.payment_attempts))
                .where(Order.id == order_id)
            )
            await tra_vi(maker, d, order_id, bot)
            assert order.status == OrderStatus.PENDING_PAYMENT
            assert not await cancel_pending_order(s, order, reason="")
            await s.commit()
    else:
        that = expiry.close_pending_order

        async def tra_truoc(session, order, status):
            await tra_vi(maker, d, order_id, bot)
            return await that(session, order, status)

        class SauNay(expiry.datetime):
            @classmethod
            def now(cls, tz=None):
                return super().now(tz) + timedelta(hours=2)

        monkeypatch.setattr(expiry, "SessionLocal", maker)
        monkeypatch.setattr(expiry, "close_pending_order", tra_truoc)
        monkeypatch.setattr(expiry, "datetime", SauNay)
        assert await expiry.expire_due_orders() == 0
    async with maker() as s:
        assert (await s.get(Order, order_id)).status == OrderStatus.PAID
    assert await balance_of(maker, d["user"]) == 240_000


async def test_doi_nguon_khong_nhan_admin_chi_bao_vi_sap_het(maker, monkeypatch):  # noqa: F811
    """Đổi nguồn là việc bot tự làm: không nhắn. Ví nguồn tụt dưới mức báo thì vẫn nhắn Telegram."""
    from app.models.organization import AdminNotification

    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, _ = gia_lap_nguon(monkeypatch, maker)
    for _ in range(2):
        order_id, bot, _ = await dat(maker, d)
        await jobs.process_job(await tra_vi(maker, d, order_id, bot))
        await sync(maker, d["product"], {A: (50_000, 0)})  # A hết: lần sau mua ở B
    assert state["mua"] == [A, B]
    async with maker() as s:
        assert not list(await s.scalars(
            select(AdminNotification).where(AdminNotification.entity_type == "product_source")
        ))
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == B))
        await jobs.set_balance(s, conn, 1_000)
        await s.commit()
        tin = await s.scalar(
            select(AdminNotification).where(AdminNotification.entity_type == "supplier_low")
        )
    assert tin.telegram_pending and "sắp hết số dư" in tin.title


@pytest.mark.parametrize("vi_a,loai", [(60_000, "supplier_funds"), (1_000, "supplier_low")])
async def test_nguon_thieu_tien_da_doi_nguon_van_nhac_nap(maker, monkeypatch, vi_a, loai):  # noqa: F811
    """A từ chối vì thiếu tiền, B mua được: khách nhận hàng, chủ shop vẫn được nhắc nạp A một lần."""
    from app.models.organization import AdminNotification

    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    state, _ = gia_lap_nguon(monkeypatch, maker, **{A: vi_a})
    order_id, bot, _ = await dat(maker, d, 2)
    job = await tra_vi(maker, d, order_id, bot)
    async with maker() as s:  # B giờ nhập bằng giá A lúc đặt nên đơn đã trả vẫn mua được ở B
        for code, gia in ((A, 49_000), (B, 50_000)):
            state["gia"][code] = gia
            m = await s.scalar(
                select(SupplierProduct).join(SupplierConnection)
                .where(SupplierConnection.provider_code == code)
            )
            m.supplier_price_vnd = gia
        await s.commit()
    await jobs.process_job(job)
    assert state["mua"] == [B]
    async with maker() as s:  # đồng bộ sau đó thấy ví A cạn: cùng một lần thiếu, không nhắn thêm
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        await jobs.set_balance(s, conn, 500)
        await s.commit()
    async with maker() as s:
        tin = list(await s.scalars(
            select(AdminNotification).where(AdminNotification.category == "PAYMENT",
                                            AdminNotification.entity_type != "order")
        ))
    assert [n.entity_type for n in tin] == [loai] and tin[0].telegram_pending
    assert "hoàn" not in tin[0].message


async def tin_vi(maker):  # noqa: F811
    """Tin ví nguồn đang chờ gửi Telegram cho chủ shop."""
    from app.models.organization import AdminNotification

    async with maker() as s:
        return list(await s.scalars(
            select(AdminNotification.entity_type).where(
                AdminNotification.entity_type.in_(["supplier_funds", "supplier_low"]),
                AdminNotification.telegram_pending.is_(True),
            )
        ))


async def test_mua_qua_api_moi_nguon_thieu_tien_van_nhac_nap(maker, monkeypatch):  # noqa: F811
    """API đại lý bị từ chối vì mọi ví nguồn cạn: nhắc nạp một lần, kể cả khi tắt tin thanh toán."""
    from sqlalchemy import update

    from app.models.bot_config import BotConfiguration

    d = await seed(maker)
    await ba_nguon(maker, d["product"], a=(5, 0), b=(5, 0), c=(5, 0))
    async with maker() as s:
        if await s.scalar(select(BotConfiguration)) is None:
            s.add(BotConfiguration(bot_instance_id=d["bot"]))
            await s.flush()
        (await s.get(BotInstance, d["bot"])).is_default = True
        await s.execute(update(BotConfiguration).values(admin_notify_payment=False))
        await s.commit()
    state, _ = gia_lap_nguon(monkeypatch, maker, **{A: 0, B: 0, C: 0})
    for _ in range(2):
        r = await mua(maker, monkeypatch, d, state)
        assert r.status_code == 409 and r.json()["error"]["code"] == "temporarily_unavailable"
    assert state["mua"] == [] and await balance_of(maker, d["user"]) == 300_000
    assert await tin_vi(maker) == ["supplier_funds"]


async def test_tat_tin_thanh_toan_van_nhan_tin_vi_sap_het(maker, monkeypatch):  # noqa: F811
    from sqlalchemy import update

    from app.models.bot_config import BotConfiguration

    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    async with maker() as s:
        if await s.scalar(select(BotConfiguration)) is None:
            s.add(BotConfiguration(bot_instance_id=d["bot"]))
            await s.flush()
        (await s.get(BotInstance, d["bot"])).is_default = True
        await s.execute(update(BotConfiguration).values(admin_notify_payment=False))
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        await jobs.set_balance(s, conn, 1_000)
        await s.commit()
    assert await tin_vi(maker) == ["supplier_low"]


async def test_hai_khach_cung_bi_tu_choi_chi_mot_tin(maker, monkeypatch):  # noqa: F811
    import asyncio

    from app.services.supplier_funds import Shortage, report_shortage

    d = await seed(maker)
    await ba_nguon(maker, d["product"])
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection).where(SupplierConnection.provider_code == A))
        thieu = Shortage(conn.id, "Nguồn A", conn.store_id, "Món", 0, 50_000)

    async def bao():
        async with maker() as s:
            await s.scalar(select(SupplierConnection.id))  # giao dịch đọc cũ, như lượt mua vừa hỏng
            await report_shortage(s, thieu)

    await asyncio.gather(*(bao() for _ in range(5)))
    assert await tin_vi(maker) == ["supplier_funds"]


async def test_mon_giao_tay_bi_tu_choi_van_ghi_so_du_that(maker, monkeypatch):  # noqa: F811
    from app.models.catalog import ProductType

    d = await seed(maker)
    await link(maker, d["product"], [(A, 50_000, 5, 40_000)])
    async with maker() as s:
        (await s.get(Product, d["product"])).product_type = ProductType.MANUAL_SERVICE
        (await s.scalar(select(SupplierConnection))).api_key_encrypted = encrypt_secret("khoa")
        await s.commit()
    gia_lap_nguon(monkeypatch, maker, **{A: 5_000})
    async with maker() as s:
        await jobs.save_price(s, d["product"])
    async with maker() as s:
        assert (await s.scalar(select(SupplierConnection))).balance_vnd == 5_000
