"""Điểm cắm "kiểu hàng kho riêng" (ext.StockKind): thử bằng một kiểu giả, không cần app/rieng."""

import pytest
from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)
from test_customer_api import h, seed

from app import ext
from app.models.catalog import Product, ProductType
from app.services.orders import OrderError, create_pending_order, one_per_order


class KhoThu(ext.StockKind):
    key = "KHO_THU"
    label = "Kho thử"
    duration_hint = "Bắt buộc"

    def product_ids(self):
        return select(Product.id).where(Product.name.like("Riêng%"))

    async def form_html(self, session, product_id):
        return '<input id="o-rieng" name="o_rieng">'

    def check(self, form):
        if not form.get("o_rieng"):
            raise ValueError("Thiếu ô riêng")

    async def save(self, session, product, form):
        product.name = "Riêng " + form["o_rieng"]

    def stock_path(self, product_id):
        return f"/kho-thu/{product_id}"

    async def delivery(self, session, product_id, order, payload):
        raise RuntimeError("hỏng")


async def them(maker, **more):  # noqa: F811
    d = await seed(maker)
    async with maker() as s:
        category = (await s.get(Product, d["product"])).category_id
    async with client() as c:
        page = (await c.get("/admin-moi/san-pham-moi")).text
        r = await c.post("/admin-moi/san-pham-moi", data={
            "csrf": csrf_of(page), "category_id": str(category), "name": "Mới",
            "price_vnd": "1000", "product_type": "KHO_THU", "duration_days": "1",
            "o_rieng": "A"} | more)
    async with maker() as s:
        d["moi"] = await s.scalar(select(Product).where(Product.name.in_(["Mới", "Riêng A"])))
    return d, page, r.headers["location"]


async def test_khong_co_kieu_rieng_thi_form_nhu_cu(maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ext, "_stock_kinds", [])
    d, page, to = await them(maker, product_type="AUTO_STOCK")
    assert "KHO_THU" not in page and "ok=" in to
    assert d["moi"].name == "Mới" and d["moi"].product_type == ProductType.AUTO_STOCK
    # ô chỉ dùng cho Nhận đơn và link API đang ẩn
    assert 'data-cho="MANUAL_SERVICE" hidden><label for="f-ask"' in page
    assert 'data-cho="API_ACCOUNT" hidden><label for="f-url"' in page


async def test_kieu_la_thi_bao_loi(maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ext, "_stock_kinds", [])
    d, _, to = await them(maker, product_type="KHO_THU")
    assert "loi=" in to and d["moi"] is None


async def test_kieu_rieng_cam_vao_form_kho_don_va_api(maker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ext, "_stock_kinds", [KhoThu()])
    d, page, to = await them(maker)
    p = d["moi"]
    assert '<option value="KHO_THU">Kho thử</option>' in page and "o-rieng" in page
    assert "ok=" in to and p.name == "Riêng A" and p.product_type == ProductType.AUTO_STOCK
    async with client() as c:
        r = await c.get(f"/admin-moi/kho/{p.id}")
        ds = (await c.get("/api/v1/products", headers=h(d["raw"]))).json()["products"]
    assert r.status_code == 303 and r.headers["location"] == f"/admin-moi/kho-thu/{p.id}"
    assert str(p.id) not in {x["id"] for x in ds}
    async with maker() as s:
        assert await one_per_order(s, p) and not await one_per_order(s, await s.get(Product, d["product"]))
        with pytest.raises(OrderError, match="1 mỗi đơn"):
            await create_pending_order(s, user_id=d["user"], product_id=p.id, quantity=2)
        # phần thêm hỏng thì tin giao hàng vẫn đi như thường
        assert await ext.delivery_extra(s, p.id, None, "a|b") == ("", None)


@pytest.mark.parametrize("sai", [{"o_rieng": ""}, {"duration_days": ""}])
async def test_kieu_rieng_nhap_thieu_thi_khong_tao(maker, monkeypatch, sai):  # noqa: F811
    monkeypatch.setattr(ext, "_stock_kinds", [KhoThu()])
    d, _, to = await them(maker, **sai)
    assert "loi=" in to and d["moi"] is None
