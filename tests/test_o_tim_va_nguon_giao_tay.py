"""Hai lỗi trên iPhone: ô tìm bị hiểu là ô đăng nhập (bật bảng Face ID) và trang sửa món giao tay
không nói vì sao thiếu nút Thêm nguồn.

Run: pytest tests/test_o_tim_va_nguon_giao_tay.py
"""

import re

import pytest
from sqlalchemy import select
from test_admin_moi import client, csrf_of, maker  # noqa: F401  (fixture maker)
from test_customer_api import seed
from test_gia_nguon_thieu_tien import link

from app.models.catalog import Product, ProductType
from app.models.supplier import SupplierProduct


@pytest.mark.parametrize("trang", ["don-hang", "khach-hang", "kho", "kho/da-ban", "san-pham"])
async def test_o_tim_khong_giong_o_dang_nhap(maker, trang):  # noqa: F811
    await seed(maker)
    async with client() as c:
        page = (await c.get(f"/admin-moi/{trang}")).text
    inputs = re.findall(r'<label class="input">.*?(<input[^>]*>)', page, re.S)
    assert inputs
    for tag in inputs:
        assert 'type="search"' in tag and 'autocomplete="off"' in tag
        assert not re.search("username|tài khoản|autofocus", tag, re.I)


async def trang_sua(maker, provider=None):  # noqa: F811
    d = await seed(maker)
    if provider:
        await link(maker, d["product"], [(provider, 700, 5, 5_000_000)])
    async with maker() as s:
        (await s.get(Product, d["product"])).product_type = ProductType.MANUAL_SERVICE
        await s.commit()
    async with client() as c:
        r = await c.get(f"/admin-moi/san-pham/{d['product']}")
    assert r.status_code == 200
    assert 'form="ns-add"' not in r.text
    return r.text


async def test_mon_giao_tay_chi_cach_them_nguon(maker):  # noqa: F811
    assert "sang Giao tự động rồi lưu" in await trang_sua(maker)


async def test_mon_giao_tay_co_nguon_chi_cach_them_nguon(maker):  # noqa: F811
    """Trang sửa chỉ sang trang nguồn; ở đó tắt được Tự mua, rồi trang sửa thôi nhắc tắt."""
    page = await trang_sua(maker, "NGUON_B")
    link_nguon = re.search(r'tắt Tự mua ở <a[^>]*href="([^"#]+)#', page).group(1)
    async with client() as c:
        nguon = (await c.get(link_nguon)).text
        nut = re.search(r'action="([^"]+/tu-mua/[^"]+)"', nguon).group(1)
        r = await c.post(nut, data={"csrf": csrf_of(nguon)})
        assert "ok=" in r.headers["location"]
        assert "/tu-mua/" not in (await c.get(link_nguon)).text  # đã tắt: món giao tay không bật lại
    async with maker() as s:
        product_id = await s.scalar(select(SupplierProduct.product_id))
    async with client() as c:
        page = (await c.get(f"/admin-moi/san-pham/{product_id}")).text
    assert "tắt Tự mua" not in page and "sang Giao tự động rồi lưu" in page
