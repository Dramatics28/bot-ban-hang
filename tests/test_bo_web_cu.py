"""Gỡ web quản trị cũ: link cũ chuyển sang web mới, chức năng chuyển sang vẫn chạy."""

import uuid

import pytest
from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401

from app.core.security import encrypt_secret
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.organization import AdminAccount, BotApprovalStatus, BotInstance, Partner
from app.models.supplier import SupplierConnection, SupplierProduct
from app.services.tenancy import get_or_create_default_store
from app.web.main import app as web_app

U = "11111111-2222-4333-8444-555555555555"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("/", ""), ("/admin", ""), ("/admin-cu", ""), ("/admin/", ""), ("/admin/la-lung", ""),
        ("/admin/login", "/dang-nhap"), (f"/admin/orders/{U}", f"/don-hang/{U}"),
        ("/admin/orders?status=PAID", "/don-hang"), (f"/admin/products/{U}/edit", f"/san-pham/{U}"),
        (f"/admin/products/{U}/inventory", f"/kho/{U}"), (f"/admin/bots/{U}", f"/bot/{U}"),
        ("/admin/customer-notifications", "/thong-bao/gui-khach"), ("/admin/customers", "/khach-hang"),
        ("/admin/notification-center", "/thong-bao"), ("/admin/inventory/sold", "/kho/da-ban"),
        ("/admin/settings/payments", "/tai-chinh/thanh-toan"), ("/admin/partners", "/ctv"),
    ],
)
async def test_link_cu(old, new):
    async with client(None) as c:
        r = await c.get(old)
    assert r.status_code == 303 and r.headers["location"] == "/admin-moi" + new


async def test_dang_xuat_nhan_vien():
    async with client(None) as c:
        r = await c.post("/admin/logout")
        assert (await c.post("/admin/products")).status_code == 405
    assert r.headers["location"] == "/admin-moi/dang-nhap" and "admin_session" in r.headers["set-cookie"]


def _paths():
    out = set()

    def walk(routes, prefix=""):
        for r in routes:
            if hasattr(r, "path"):
                out.add(r.path)
            inner = getattr(r, "original_router", None) or getattr(r, "router", None)
            if inner is not None:
                walk(inner.routes)

    walk(web_app.routes)
    return out


def test_chi_con_link_chuyen_huong():
    paths = _paths()
    assert any(p.startswith("/admin-moi/") for p in paths)
    assert {p for p in paths if p.startswith("/admin") and not p.startswith("/admin-moi")} == {
        "/admin", "/admin-cu", "/admin/logout", "/admin/{path:path}",
    }


async def test_ctv(maker):  # noqa: F811
    async with client() as c:
        page = (await c.get("/admin-moi/ctv")).text
        form = {"csrf": csrf_of(page), "display_name": "Ban A", "login_username": "ban.a",
                "login_password": "matkhau-thu"}
        r = await c.post("/admin-moi/ctv", data=form)
        assert "ok=" in r.headers["location"]
        assert "loi=" in (await c.post("/admin-moi/ctv", data=form)).headers["location"]  # trùng tên
        async with maker() as s:
            partner = await s.scalar(select(Partner))
            bot = BotInstance(store_id=partner.store_id, partner_id=partner.id, display_name="Bot A",
                              approval_status=BotApprovalStatus.PENDING, is_enabled=False)
            s.add(bot)
            await s.commit()
            pid, bid = partner.id, bot.id
        assert "Duyệt và bật" in (await c.get("/admin-moi/ctv")).text
        await c.post(f"/admin-moi/ctv/bot/{bid}/duyet", data=form)
        async with maker() as s:
            assert (await s.get(BotInstance, bid)).is_enabled
        await c.post(f"/admin-moi/ctv/{pid}/trang-thai", data={**form, "new_status": "PAUSED"})
        async with maker() as s:
            assert not (await s.get(BotInstance, bid)).is_enabled
            assert not (await s.scalar(select(AdminAccount))).is_active


async def _product(s, **kw):
    store = await get_or_create_default_store(s)
    cat = Category(store_id=store.id, name="AI", slug=f"ai-{uuid.uuid4().hex[:6]}")
    s.add(cat)
    await s.flush()
    p = Product(store_id=store.id, category_id=cat.id, name="Gói", price_vnd=1000,
                status=ProductStatus.ACTIVE,
                product_type=ProductType.AUTO_STOCK, **kw)
    s.add(p)
    await s.flush()
    return store, cat, p


async def test_xoa_nhieu_va_anh(maker):  # noqa: F811
    async with maker() as s:
        _, _, p = await _product(s, image_data=b"anh", image_mime="image/png")
        items = [InventoryItem(product_id=p.id, encrypted_payload=encrypt_secret(f"tk{i}"),
                               status=InventoryStatus.AVAILABLE) for i in range(3)]
        s.add_all(items)
        await s.commit()
        pid, ids = p.id, [str(i.id) for i in items]
    async with client() as c:
        page = (await c.get(f"/admin-moi/kho/{pid}")).text
        assert page.count('name="dong"') == 3
        url = f"/admin-moi/kho/{pid}/xoa-nhieu"
        assert "loi=" in (await c.post(url, data={"csrf": csrf_of(page)})).headers["location"]
        r = await c.post(url, data={"csrf": csrf_of(page), "dong": ids[:2]})
        assert "ok=" in r.headers["location"]
        edit = (await c.get(f"/admin-moi/san-pham/{pid}")).text
        assert f"/admin-moi/anh-bot/sp/{pid}" in edit and "/admin/" not in edit
        assert (await c.get(f"/admin-moi/anh-bot/sp/{pid}")).content == b"anh"
        assert (await c.get(f"/admin-moi/anh-bot/huong-dan/{pid}")).status_code == 404
    async with maker() as s:
        assert [str(i.id) for i in await s.scalars(select(InventoryItem))] == ids[2:]


async def test_o_nguon_khi_sua_san_pham(maker):  # noqa: F811
    async with maker() as s:
        store, cat, p = await _product(s)
        conn = SupplierConnection(store_id=store.id, provider_code="CUSTOM", display_name="Nguồn",
                                  base_url="https://x.test")
        s.add(conn)
        await s.flush()
        m = SupplierProduct(supplier_id=conn.id, product_id=p.id, external_name="x",
                            external_product_id="7", supplier_price_vnd=500,
                            notify_on_restock=True)
        s.add(m)
        await s.commit()
        pid, cid, mid = p.id, cat.id, m.id
    async with client() as c:
        page = (await c.get(f"/admin-moi/san-pham/{pid}")).text
        assert 'name="notify_on_restock"' in page
        form = {"csrf": csrf_of(page), "category_id": str(cid), "name": "Gói", "price_vnd": "2000",
                "product_status": "ACTIVE", "is_available": "true"}
        form |= {"markup_vnd": "300", "co_bao_hang": "1", "notify_on_restock": "false"}
        r = await c.post(f"/admin-moi/san-pham/{pid}", data=form)
        assert "ok=" in r.headers["location"], r.headers["location"]
    async with maker() as s:
        m = await s.get(SupplierProduct, mid)
        assert m.notify_on_restock is False and m.markup_value == 300
