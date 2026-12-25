"""Nguồn kiểu G: đọc hàng/số dư, mua, chờ đơn đang xử lý, và mỗi kiểu từ chối dẫn tới đâu.

Run: pytest tests/test_kieu_g.py (HTTP giả, SQLite tạm, không cần khoá thật)
"""

import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select
from test_admin_moi import client as web
from test_admin_moi import csrf_of, maker  # noqa: F401  (fixture maker)

from app.models.catalog import Category, InventoryItem, Product, ProductStatus, ProductType
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import Store
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierProduct,
)
from app.models.user import User
from app.services import supplier_orders
from app.services.supplier_api import SupplierAPIError
from app.services.supplier_kinds import kind_g
from app.services.supplier_kinds.kind_g import KindGClient

URL = "https://nguon.example/api/v1"
KEY = "k" * 32
PID = "11111111-2222-4333-8444-555555555555"
PRICE = 50_000


def reply(status="completed", accounts=("a|b",), quantity=1, code="DH-N1"):
    return {"order": {
        "order_code": code, "client_ref": "DH-1", "product_id": PID, "quantity": quantity,
        "total_vnd": PRICE * quantity, "status": status, "accounts": list(accounts),
    }}


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    seen = []

    async def sleep(seconds):
        seen.append(seconds)

    monkeypatch.setattr(kind_g, "_sleep", sleep)
    return seen


def source(*answers):
    """Client trả lần lượt từng câu trả lời (câu cuối lặp lại) + danh sách request đã nhận."""
    requests, queue = [], list(answers)

    def handler(request):
        requests.append(request)
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    return KindGClient(KEY, httpx.MockTransport(handler), URL), requests


async def test_so_du_va_danh_sach_hang():
    client, requests = source((200, {"balance_vnd": 200000, "discount_percent": 0}))
    assert await client.balance() == 200_000
    assert str(requests[0].url) == URL + "/balance"
    assert requests[0].headers["X-API-Key"] == KEY
    base = {
        "id": PID, "name": "Gói", "price_vnd": PRICE, "stock": 8, "available": True, "type": "auto",
    }
    client, requests = source((200, {"products": [
        base,
        base | {"id": "tat", "available": False},
        base | {"id": "nhieu", "stock": 500},
        base | {"id": "tay", "type": "manual"},
        base | {"id": "loi", "price_vnd": None},
    ]}))
    rows = [(p.product_id, p.price_vnd, p.stock) for p in await client.products()]
    assert rows == [(PID, PRICE, 8), ("tat", PRICE, 0), ("nhieu", PRICE, 99)]


async def test_khoa_sai_dinh_dang():
    with pytest.raises(SupplierAPIError):
        KindGClient("co dau cach", base_url=URL)
    with pytest.raises(SupplierAPIError):
        KindGClient(KEY)  # chưa nhập địa chỉ


async def test_mua_gui_dung_noi_dung():
    client, requests = source((200, reply(accounts=["a|b", " c|d "], quantity=2)))
    order = await client.create_order(PID, "DH-1", expected_price=PRICE, quantity=2)
    assert (order.code, order.accounts, order.total_vnd) == ("DH-N1", ["a|b", "c|d"], 100_000)
    assert json.loads(requests[0].content) == {
        "product_id": PID, "quantity": 2, "client_ref": "DH-1", "max_unit_price_vnd": PRICE
    }


async def test_mat_ket_noi_gui_lai_cung_client_ref():
    client, requests = source(httpx.ReadTimeout("x"), (502, {}), (200, reply()))
    assert (await client.create_order(PID, "DH-1", expected_price=PRICE)).code == "DH-N1"
    assert len(requests) == 3 and len({r.content for r in requests}) == 1


async def test_cho_don_dang_xu_ly(waits):
    client, requests = source(
        (200, reply("processing", [])), (404, {"detail": "x"}), (200, reply("processing", [])),
        (200, reply()),
    )
    assert (await client.create_order(PID, "DH-1", expected_price=PRICE)).accounts == ["a|b"]
    assert [r.method for r in requests] == ["POST", "GET", "GET", "GET"]
    assert requests[-1].url.path == "/api/v1/orders/DH-N1" and waits == [10, 10, 10]


@pytest.mark.parametrize("answer", [
    reply("processing", []), reply("failed", []), reply("completed", []),
    reply("completed", ["a"], quantity=2),
])
async def test_da_tao_don_ma_chua_co_hang_thi_admin_kiem(answer):
    client, _ = source((200, answer))
    with pytest.raises(SupplierAPIError) as error:
        await client.create_order(PID, "DH-1", expected_price=PRICE, quantity=2)
    assert error.value.status_code is None and "DH-N1" in str(error.value)


@pytest.mark.parametrize(("detail", "status"), [
    ("Số dư ví không đủ", 402), ("Insufficient balance", 402),
    ("Sản phẩm đã hết hàng", 409), ("Tồn kho không đủ", 409),
    ("Giá vượt giá trần", None), ("client_ref đã dùng", None), ("Lỗi lạ", None),
    ("Kiểm tra số dư, tồn kho", None),
])
async def test_loi_409(detail, status):
    client, _ = source((409, {"detail": detail}))
    with pytest.raises(SupplierAPIError) as error:
        await client.create_order(PID, "DH-1", expected_price=PRICE)
    assert error.value.status_code == status and detail in str(error.value)


async def test_tu_choi_sau_lan_gui_khong_ro_thi_khong_hoan_tien():
    client, _ = source(httpx.ReadTimeout("x"), (409, {"detail": "Hết hàng"}))
    with pytest.raises(SupplierAPIError) as error:
        await client.create_order(PID, "DH-1", expected_price=PRICE)
    assert error.value.status_code is None


async def run_worker(maker, monkeypatch, *answers):  # noqa: F811
    """Đơn khách đã trả tiền chạy qua đúng worker thật."""
    client, requests = source(*answers)
    monkeypatch.setattr(supplier_orders, "SessionLocal", maker)
    monkeypatch.setattr(supplier_orders, "decrypt_secret", lambda blob: KEY)
    monkeypatch.setattr(supplier_orders, "supplier_client", lambda code, key, url=None: client)

    async def no_send(**kwargs):
        return None

    monkeypatch.setattr(supplier_orders, "send_for_bot_user", no_send)
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        cat = Category(name="AI", slug="ai", is_active=True)
        s.add_all([store, cat])
        await s.flush()
        user = User(telegram_user_id=7, telegram_chat_id=7, first_name="An", store_id=store.id)
        product = Product(
            category_id=cat.id, product_type=ProductType.AUTO_STOCK, name="Gói", price_vnd=60_000,
            status=ProductStatus.ACTIVE, store_id=store.id,
        )
        conn = SupplierConnection(
            store_id=store.id, provider_code="KIEU_G", display_name="Nguồn G", is_enabled=True,
            api_key_encrypted=b"x", balance_vnd=500_000, balance_checked_at=datetime.now(UTC),
        )
        s.add_all([user, product, conn])
        await s.flush()
        mapping = SupplierProduct(
            supplier_id=conn.id, product_id=product.id, external_product_id=PID,
            supplier_price_vnd=PRICE, supplier_stock=5, is_enabled=True,
            checked_at=datetime.now(UTC),
        )
        order = Order(
            order_code="DH-1", user_id=user.id, status=OrderStatus.PAID, total_vnd=60_000,
            paid_at=datetime.now(UTC), store_id=store.id,
        )
        order.items = [OrderItem(
            product_id=product.id, product_name_snapshot="Gói", unit_price_vnd=60_000, quantity=1,
            cost_price_vnd_snapshot=PRICE, warranty_days_snapshot=0,
        )]
        s.add_all([mapping, order])
        await s.flush()
        await supplier_orders.queue_supplier_order(s, order, mapping)
        await s.commit()
    assert await supplier_orders.process_supplier_orders() == 1
    async with maker() as s:
        return (
            await s.scalar(select(SupplierOrder)), await s.scalar(select(Order)),
            await s.scalar(select(SupplierConnection)),
            list(await s.scalars(select(InventoryItem))),
            requests,
        )


async def test_worker_mua_xong(maker, monkeypatch):  # noqa: F811
    job, order, conn, stock, requests = await run_worker(maker, monkeypatch, (200, reply()))
    assert (job.status, job.supplier_order_code) == (SupplierOrderStatus.COMPLETED, "DH-N1")
    assert job.actual_cost_vnd == PRICE and conn.balance_vnd == 450_000 and len(stock) == 1
    assert json.loads(requests[0].content)["max_unit_price_vnd"] == PRICE


async def test_worker_het_hang_thi_hoan(maker, monkeypatch):  # noqa: F811
    job, order, *_ = await run_worker(maker, monkeypatch, (409, {"detail": "Hết hàng"}))
    assert job.status == SupplierOrderStatus.OUT_OF_STOCK
    assert order.status == OrderStatus.PAID_OUT_OF_STOCK


async def test_worker_khong_ro_thi_cho_admin(maker, monkeypatch):  # noqa: F811
    job, order, *_ = await run_worker(maker, monkeypatch, (200, reply("failed", [])))
    assert job.status == SupplierOrderStatus.REVIEW and "DH-N1" in job.last_error
    assert order.status == OrderStatus.PAID


async def test_trang_nguon_api_co_cac_kieu(maker):  # noqa: F811
    async with web() as c:
        page = (await c.get("/admin-moi/nguon-api")).text
    for code in ("CUSTOM", *(f"KIEU_{x}" for x in "ABCDEFG"), "KIEU_OTP"):
        assert f'<option value="{code}">' in page


async def test_them_nguon_tren_web_lay_duoc_hang(maker, monkeypatch):  # noqa: F811
    from app.web import suppliers as old
    from app.web.moi import sources

    def handler(request):
        if request.url.path.endswith("/balance"):
            return httpx.Response(200, json={"balance_vnd": 200000, "discount_percent": 0})
        return httpx.Response(200, json={"products": [
            {"id": PID, "name": "Gói mẫu", "price_vnd": PRICE, "stock": 8, "available": True,
             "type": "auto"},
        ]})

    def fake(code, key, url=None):
        assert (code, key, url) == ("KIEU_G", KEY, URL)
        return KindGClient(key, httpx.MockTransport(handler), url)

    monkeypatch.setattr(sources, "supplier_client", fake)
    monkeypatch.setattr(old, "supplier_client", fake)
    async with web() as c:
        csrf = csrf_of((await c.get("/admin-moi/nguon-api")).text)
        form = {"csrf": csrf, "kind": "KIEU_G", "display_name": "Nguồn G", "api_key": KEY,
                "base_url": URL}
        assert (await c.post("/admin-moi/nguon-api/kiem-tra", data=form)).json()["ok"] is True
        added = await c.post("/admin-moi/nguon-api/them", data=form)
        assert added.status_code == 303 and "loi=" not in added.headers["location"]
        page = (await c.get(added.headers["location"])).text
    assert "Gói mẫu" in page and "50.000đ" in page
    async with maker() as s:
        conn = await s.scalar(select(SupplierConnection))
        assert conn.provider_code == "KIEU_G" and conn.balance_vnd == 200_000
        assert KEY.encode() not in conn.api_key_encrypted
