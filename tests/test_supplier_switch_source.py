"""Unlink keeps supplier-order history; the product can then be linked to another source.

Run: pytest tests/test_supplier_switch_source.py (in-memory SQLite, no network)
"""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401  (registers every table)
from app.db.base import Base
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order
from app.models.organization import Store
from app.models.supplier import SupplierConnection, SupplierOrder, SupplierProduct
from app.models.user import User
from app.web.suppliers import PINNED_CONNECTION, link_supplier_product, unlink_supplier_product


def test_unlink_with_history_then_switch_source():
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            store = Store(name="Shop", slug="shop")
            category = Category(name="Canva", slug="canva")
            session.add_all([store, category])
            await session.flush()
            product = Product(
                store_id=store.id, category_id=category.id, product_type=ProductType.AUTO_STOCK,
                name="Canva slot", price_vnd=101000, status=ProductStatus.ACTIVE, is_available=True,
            )
            other = Product(
                store_id=store.id, category_id=category.id, product_type=ProductType.AUTO_STOCK,
                name="Canva 2", price_vnd=120000, status=ProductStatus.ACTIVE, is_available=True,
            )
            snapshot = [{"id": "9", "name": "Canva", "price": 99000, "stock": 6}]
            old = SupplierConnection(
                store_id=store.id, provider_code="CUSTOM", display_name="Nguồn A",
                api_key_encrypted=b"key", catalog_snapshot=snapshot,
            )
            new = SupplierConnection(
                store_id=store.id, provider_code="CUSTOM", display_name="Nguồn B",
                api_key_encrypted=b"key", catalog_snapshot=snapshot,
            )
            user = User(telegram_user_id=1, telegram_chat_id=1)
            session.add_all([product, other, old, new, user])
            await session.flush()
            mapping = SupplierProduct(
                supplier_id=old.id, product_id=product.id, external_product_id="9",
                supplier_price_vnd=99000, supplier_stock=6, is_enabled=True,
            )
            order = Order(store_id=store.id, order_code="DH1", user_id=user.id, total_vnd=101000)
            session.add_all([mapping, order])
            await session.flush()
            job = SupplierOrder(
                supplier_id=old.id, supplier_product_id=mapping.id, order_id=order.id,
                shop_order_id="S1",
            )
            session.add(job)
            await session.commit()

            await unlink_supplier_product(mapping.id, "admin", session)
            await session.refresh(mapping)
            assert (mapping.product_id, mapping.is_enabled) == (None, False)
            assert (await session.get(SupplierOrder, job.id)).supplier_product_id == mapping.id

            # Switch: same product, new source.
            PINNED_CONNECTION.set(new.id)
            await link_supplier_product("custom", "admin", session, product.id, "9")
            # Old source's product can be linked again; the kept row is reused.
            PINNED_CONNECTION.set(old.id)
            await link_supplier_product("custom", "admin", session, other.id, "9")
            await session.refresh(mapping)
            mappings = await session.scalars(select(SupplierProduct))
            rows = {(m.supplier_id, m.product_id) for m in mappings}
        await engine.dispose()
        return rows, mapping.product_id, other.id, product.id, old.id, new.id

    rows, reused_product, other_id, product_id, old_id, new_id = asyncio.run(run())
    assert reused_product == other_id
    assert rows == {(old_id, other_id), (new_id, product_id)}
