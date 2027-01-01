"""Phần cắm thêm: dịch vụ hỏi trước khi trả tiền qua bot và API, nguồn lạ, phần riêng lỗi.

Run: pytest tests/test_ext.py
"""

import uuid

import pytest
from conftest import DichVuThu
from sqlalchemy import func, select
from test_admin_moi import client, maker  # noqa: F401  (fixture maker)
from test_customer_api import seed

from app import ext
from app.core.security import encrypt_secret
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order
from app.models.payment import ServiceWorkOrder
from app.models.supplier import SupplierConnection, SupplierProduct
from app.services import admin_overview
from app.services.orders import OrderError, create_pending_order
from app.services.supplier_api import SupplierAPIError
from app.services.supplier_orders import can_lookup, supplier_client
from app.services.tenancy import get_or_create_default_store


async def _service_product(maker):  # noqa: F811
    d = await seed(maker)
    async with maker() as s:
        category = await s.scalar(select(Category))
        product = Product(category_id=category.id, name="Dịch vụ", price_vnd=1000,
                          product_type=ProductType.MANUAL_SERVICE,
                          status=ProductStatus.ACTIVE, is_available=True)
        connection = SupplierConnection(
            store_id=(await get_or_create_default_store(s)).id, provider_code="NGUON_A", display_name="A", is_enabled=True,
            api_key_encrypted=encrypt_secret("k" * 24), balance_vnd=10_000_000)
        s.add_all([product, connection])
        await s.flush()
        s.add(SupplierProduct(
            supplier_id=connection.id, product_id=product.id, external_name="x", is_enabled=True,
            external_product_id=DichVuThu.item_id, supplier_price_vnd=500, supplier_stock=5,
            bulk_min_qty=10, bulk_price_vnd=800))
        await s.commit()
        return d, product.id, connection.id


async def test_service_through_the_api(maker):  # noqa: F811
    d, product_id, _ = await _service_product(maker)
    headers = {"X-API-Key": d["raw"]}
    async with client(None) as c:
        items = (await c.get("/api/v1/products", headers=headers)).json()["products"]
        assert "dich_vu_thu" in [p["type"] for p in items]
        bad = await c.post("/api/v1/orders", headers=headers,
                           json={"product_id": str(product_id), "uses": "abc"})
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_input"
        r = await c.post("/api/v1/orders", headers=headers,
                         json={"product_id": str(product_id), "uses": 12})
        order = r.json()["order"]
    assert (order["type"], order["quantity"], order["total_vnd"], order["uses"]) == (
        "dich_vu_thu", 12, 9600, 12)
    async with maker() as s:
        assert (await s.scalar(select(ServiceWorkOrder))).customer_info == "12"


async def test_service_order_checks_input_again(maker):  # noqa: F811
    d, product_id, connection_id = await _service_product(maker)
    async with maker() as s:
        kwargs = {"user_id": uuid.UUID(str(d["user"])), "product_id": product_id}
        for wrong in ({"quantity": 1}, {"quantity": 2, "service_input": "3"},
                      {"quantity": 1, "service_input": "abc"}):
            with pytest.raises(OrderError):
                await create_pending_order(s, **kwargs, **wrong)
        (await s.get(SupplierConnection, connection_id)).is_enabled = False
        with pytest.raises(OrderError, match="tạm ngưng"):
            await create_pending_order(s, **kwargs, quantity=3, service_input="3")
        assert await s.scalar(select(func.count()).select_from(Order)) == 0


async def test_service_products_are_not_handed_to_staff(maker):  # noqa: F811
    _, product_id, _ = await _service_product(maker)
    async with maker() as s:
        found = await s.scalars(
            select(Product.id).where(*ext.not_service_products(Product.id))
        )
        assert product_id not in set(found)
    assert admin_overview.ext is ext


def test_unknown_kind_is_refused():
    with pytest.raises(SupplierAPIError):
        supplier_client("KHONG_CO", "k" * 24)
    assert not can_lookup("KHONG_CO") and can_lookup("CUSTOM")


def test_broken_private_part_stops_the_app(monkeypatch):
    """Phần riêng lỗi thì phải báo ngay, không lặng lẽ chạy thiếu nguồn; sửa xong nạp lại được."""
    class Broken:
        @staticmethod
        def register(e):
            e.add_kind(ext.SourceKind("NGUON_LOI", "x", None))
            raise RuntimeError("hỏng")

    real, before = ext.importlib.import_module, dict(ext.kinds())
    monkeypatch.setattr(ext, "_loaded", False)
    monkeypatch.setattr(ext, "private_package", lambda: True)
    monkeypatch.setattr(ext.importlib, "import_module",
                        lambda name: Broken if name == "app.rieng" else real(name))
    saved = {k: ext._kinds.pop(k) for k in list(ext._kinds)}
    try:
        for _ in range(2):
            with pytest.raises(RuntimeError, match="hỏng"):
                ext.kinds()
            assert "NGUON_LOI" not in ext._kinds
    finally:
        ext._kinds.update(saved)
    assert ext._kinds == before


def test_shop_that_needs_the_private_part_refuses_to_start_without_it(monkeypatch, tmp_path):
    """Mất app/rieng trên shop đang bán thì dừng hẳn, đừng nhận tiền cho hàng không giao được."""
    flag = tmp_path / ".can-rieng"
    monkeypatch.setattr(ext, "NEED_PRIVATE", flag)
    monkeypatch.setattr(ext, "private_package", lambda: False)
    monkeypatch.setattr(ext, "_loaded", False)
    saved = {k: ext._kinds.pop(k) for k in list(ext._kinds)}
    try:
        flag.touch()
        with pytest.raises(RuntimeError, match="Thiếu app/rieng"):
            ext.kinds()
        assert not ext._kinds
        flag.unlink()
        assert list(ext.kinds()) == ["CUSTOM"]  # bản tải từ GitHub: không cần phần riêng
    finally:
        ext._kinds.clear()
        ext._kinds.update(saved)


def test_service_item_is_a_pair_of_source_and_code():
    assert ext.service_item("NGUON_A", DichVuThu.item_id) is not None
    assert ext.service_item("CUSTOM", DichVuThu.item_id) is None
    assert ext.service_item("NGUON_A", "khac") is None


async def test_otp_product_is_not_sold_without_the_service(maker, monkeypatch):  # noqa: F811
    d, product_id, _ = await _service_product(maker)
    monkeypatch.setattr(ext, "otp_label", lambda: None)
    async with maker() as s:
        (await s.get(Product, product_id)).otp_service_id = 0
        await s.flush()
        with pytest.raises(OrderError, match="tạm ngưng"):
            await create_pending_order(s, user_id=uuid.UUID(str(d["user"])), product_id=product_id,
                                       quantity=3, service_input="3")


async def test_account_link_only_reaches_public_hosts(monkeypatch):
    from app.services import external_accounts, safe_http

    monkeypatch.setattr(ext, "account_hosts", dict)
    for bad in ("http://shop.example/a", "https://10.0.0.5/a", "https://shop.internal/a",
                "https://u:p@shop.example/a", "https://shop.example/a#b"):
        with pytest.raises(ValueError):
            external_accounts.validate_account_url(bad)
    assert external_accounts.validate_account_url("https://shop.example/a?k=1")

    async def inside(host):
        return ["10.0.0.5"]

    monkeypatch.setattr(safe_http, "resolve", inside)
    with pytest.raises(ValueError, match="không trỏ tới một máy chủ công khai"):
        await external_accounts.fetch_account_result("https://shop.example/a?k=1")


def test_first_public_database_gets_the_otp_columns(tmp_path):
    """0001 bản đầu tiên chưa có bốn cột thuê OTP; 0002 phải thêm cho đủ."""
    import importlib.util
    import sqlite3
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).parents[1] / "alembic/versions/0002_mon_dich_vu.py"
    spec = importlib.util.spec_from_file_location("m0002", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for otp in ("", ", otp_service_id INTEGER"):
        db = tmp_path / f"{bool(otp)}.db"
        with sqlite3.connect(db) as raw:
            raw.executescript(f"create table products (id INTEGER{otp});"
                              "create table supplier_products (id INTEGER);"
                              "create table service_work_orders (id INTEGER);")
        engine = sa.create_engine(f"sqlite:///{db}")
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        columns = {t: {c["name"] for c in sa.inspect(engine).get_columns(t)}
                   for t in ("products", "supplier_products", "service_work_orders")}
        assert columns == {
            "products": {"id", "otp_service_id"},
            "supplier_products": {"id", "bulk_min_qty", "bulk_price_vnd"},
            "service_work_orders": {
                "id", "otp_order_id", "otp_phone", "otp_expires_at", "supplier_quote_id"},
        }


def test_custom_source_address_must_be_one_the_client_accepts():
    from app.web.moi.sources import source_url

    assert source_url("CUSTOM", "https://shop.example/api/v1/") == "https://shop.example/api/v1"
    for bad in ("", "https://shop.example:8443/api/v1", "https://10.0.0.5/api"):
        with pytest.raises(ValueError):
            source_url("CUSTOM", bad)
