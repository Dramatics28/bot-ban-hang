"""Kéo thả thứ tự danh mục và sản phẩm ở web quản trị mới; bot theo thứ tự đó, hàng hết xuống cuối.


Run: pytest tests/test_keo_tha_thu_tu.py
"""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401  (đăng ký mọi bảng)
from app.db.base import Base
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.catalog import (
    Category,
    InventoryItem,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.organization import AdminRole, Store
from app.services.admin_auth import SessionIdentity
from app.services.catalog import list_products, product_shop_state, sold_out_last
from app.web.main import app as web_app
from app.web.moi.core import checked, owner

ME = SessionIdentity(role=AdminRole.OWNER, username="chu")


@pytest.fixture
async def maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def web(maker):
    async def session_override():
        async with maker() as s:
            yield s

    web_app.dependency_overrides[get_session] = session_override
    web_app.dependency_overrides[owner] = lambda: ME
    web_app.dependency_overrides[checked] = lambda: ME
    async with AsyncClient(transport=ASGITransport(app=web_app), base_url="http://t") as c:
        yield c
    web_app.dependency_overrides.clear()


async def seed(maker):
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        cats = [
            Category(name=n, slug=n.lower(), sort_order=i, store_id=store.id)
            for i, n in enumerate(["AI", "Game", "Phim"])
        ]
        s.add_all(cats)
        await s.flush()
        names = ["A", "B", "C", "D"]
        prods = [
            Product(
                category_id=cats[0].id, product_type=ProductType.AUTO_STOCK, name=n,
                price_vnd=1000, status=ProductStatus.ACTIVE, is_available=True,
                store_id=store.id, sort_order=i,
            )
            for i, n in enumerate(names)
        ]
        old = Product(
            category_id=cats[0].id, product_type=ProductType.AUTO_STOCK, name="Cũ",
            price_vnd=1000, status=ProductStatus.ARCHIVED, store_id=store.id, sort_order=0,
        )
        s.add_all([*prods, old])
        await s.flush()
        for p in prods:
            if p.name != "C":  # C hết hàng
                s.add(InventoryItem(product_id=p.id, encrypted_payload=b"x"))
        await s.commit()
        return [c.id for c in cats], {p.name: p.id for p in [*prods, old]}


async def test_page_shows_drag_handles_and_product_dialog(web, maker):
    cats, prods = await seed(maker)
    page = await web.get("/admin-moi/san-pham")
    assert page.status_code == 200
    html = page.text
    assert 'class="sx-gr"' in html  # nút kéo
    assert f'id="sxp-{cats[0]}"' in html  # hộp xếp sản phẩm của danh mục AI
    assert f'action="/admin-moi/san-pham/danh-muc/{cats[0]}/sap-xep"' in html
    assert f'data-dlg="sxp-{cats[0]}"' in html
    assert f'id="sxp-{cats[1]}"' not in html  # danh mục ít hơn 2 sản phẩm: không cần xếp
    dialog = html.split(f'id="sxp-{cats[0]}"', 1)[1].split("</dialog>", 1)[0]
    assert str(prods["Cũ"]) not in dialog  # đã xoá thì không có trong danh sách xếp


async def test_save_product_order_and_bot_puts_sold_out_last(web, maker):
    cats, prods = await seed(maker)
    order = [prods[n] for n in ["D", "C", "A", "B"]]
    r = await web.post(
        f"/admin-moi/san-pham/danh-muc/{cats[0]}/sap-xep",
        data={"csrf": "x", "thu_tu": [str(x) for x in order]},
    )
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert r.headers["location"].endswith(f"#c-{cats[0]}")
    async with maker() as s:
        got = {p.name: p.sort_order for p in await s.scalars(select(Product))}
        assert [got[n] for n in ["D", "C", "A", "B"]] == [0, 1, 2, 3]
        assert got["Cũ"] == 4  # đã xoá đứng sau cùng
        assert await s.scalar(select(AuditLog).where(AuditLog.action == "PRODUCT_REORDERED"))
        bot = sold_out_last(
            [await product_shop_state(s, p) for p in await list_products(s, cats[0])]
        )
        assert [x.product.name for x in bot] == ["D", "A", "B", "C"]  # C hết hàng xuống cuối


async def test_stale_product_list_is_rejected(web, maker):
    cats, prods = await seed(maker)
    r = await web.post(
        f"/admin-moi/san-pham/danh-muc/{cats[0]}/sap-xep",
        data={"csrf": "x", "thu_tu": [str(prods["A"]), str(prods["B"])]},
    )
    assert "loi=" in r.headers["location"]
    async with maker() as s:
        assert (await s.get(Product, prods["B"])).sort_order == 1  # không đổi gì


async def test_save_category_order(web, maker):
    cats, _ = await seed(maker)
    new = [cats[2], cats[0], cats[1]]
    r = await web.post(
        "/admin-moi/san-pham/sap-xep", data={"csrf": "x", "thu_tu": [str(x) for x in new]}
    )
    assert "ok=" in r.headers["location"]
    async with maker() as s:
        rows = list(await s.scalars(select(Category).order_by(Category.sort_order)))
        assert [c.id for c in rows] == new


async def test_inline_drag_on_list_saves_with_json(web, maker):
    cats, prods = await seed(maker)
    page = (await web.get("/admin-moi/san-pham")).text
    assert f'data-sort="/admin-moi/san-pham/danh-muc/{cats[0]}/sap-xep"' in page
    assert 'class="row-gr"' in page
    assert "data-sort=" not in (await web.get("/admin-moi/san-pham?q=A")).text  # đang lọc: tắt kéo
    order = [prods[n] for n in ["B", "A", "D", "C"]]
    r = await web.post(
        f"/admin-moi/san-pham/danh-muc/{cats[0]}/sap-xep",
        data={"csrf": "x", "thu_tu": [str(x) for x in order]},
        headers={"X-Sap-Xep": "1"},
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    bad = await web.post(
        f"/admin-moi/san-pham/danh-muc/{cats[0]}/sap-xep",
        data={"csrf": "x", "thu_tu": [str(prods["A"])]},
        headers={"X-Sap-Xep": "1"},
    )
    assert bad.status_code == 409 and bad.json()["ok"] is False
    async with maker() as s:
        assert (await s.get(Product, prods["B"])).sort_order == 0


async def test_grip_does_not_break_first_cell_layout(web, maker):
    """CSS ảnh sản phẩm dựa vào .pr>div:first-child: nút kéo không được đứng đầu hàng."""
    await seed(maker)
    html = (await web.get("/admin-moi/san-pham")).text
    for row in html.split('data-id="')[1:]:
        assert not row.split(">", 1)[1].lstrip().startswith("<button")
