"""Trang Đơn hàng hiện lãi từng đơn.

Lãi = tiền khách trả − giá nhập − hoàn bảo hành đã chuyển. Đơn nguồn API lấy giá nguồn thực trừ;
đơn chưa có giá nhập ghi "chưa rõ", không coi lãi = giá bán; đơn chưa thanh toán không hiện lãi.

Run: pytest tests/test_lai_don_hang.py
"""

import uuid
from datetime import UTC, datetime

from test_admin_moi import client, maker  # noqa: F401  (fixture maker)

from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import Store
from app.models.payment import LedgerEntryType, Wallet, WalletLedger
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierOrderStatus,
    SupplierProduct,
)
from app.models.user import User
from app.models.warranty import WarrantyClaim, WarrantyRefund, WarrantyStatus


async def seed(maker):  # noqa: F811
    now = datetime.now(UTC)
    async with maker() as s:
        store = Store(name="Shop", slug="shop")
        s.add(store)
        await s.flush()
        user = User(telegram_user_id=7, telegram_chat_id=7, first_name="An", store_id=store.id)
        cat = Category(name="AI", slug="ai", is_active=True)
        s.add_all([user, cat])
        await s.flush()
        product = Product(category_id=cat.id, product_type=ProductType.MANUAL_SERVICE, name="GPT",
                          price_vnd=100_000, status=ProductStatus.ACTIVE, store_id=store.id)
        conn = SupplierConnection(store_id=store.id, provider_code="X", display_name="Nguồn X")
        s.add_all([product, conn])
        await s.flush()
        mapping = SupplierProduct(supplier_id=conn.id, product_id=product.id,
                                  external_product_id="1")
        s.add(mapping)
        await s.flush()

        def order(code, status, total, cost, qty=1):
            o = Order(order_code=code, user_id=user.id, status=status, total_vnd=total,
                      paid_at=None if status == OrderStatus.PENDING_PAYMENT else now,
                      store_id=store.id)
            o.items = [OrderItem(product_id=product.id, product_name_snapshot="GPT",
                                 unit_price_vnd=total // qty, quantity=qty,
                                 cost_price_vnd_snapshot=cost)]
            s.add(o)
            return o

        kho = order("DH-KHO", OrderStatus.FULFILLED, 200_000, 60_000, qty=2)  # lãi 80k
        order("DH-CHUARO", OrderStatus.FULFILLED, 90_000, 0)  # giá nhập 0: chưa rõ
        api = order("DH-API", OrderStatus.FULFILLED, 100_000, 70_000)  # nguồn thực trừ 75k
        lo = order("DH-LO", OrderStatus.FULFILLED, 50_000, 40_000)  # hoàn BH 30k, lãi 4k
        order("DH-CHO", OrderStatus.PENDING_PAYMENT, 100_000, 50_000)  # chưa trả: không lãi
        await s.flush()
        s.add(SupplierOrder(supplier_id=conn.id, supplier_product_id=mapping.id, order_id=api.id,
                            status=SupplierOrderStatus.COMPLETED, shop_order_id="S1",
                            actual_cost_vnd=75_000))
        # SQLite trong test không bắt khoá ngoại: claim_id giả là đủ
        s.add(WarrantyRefund(order_id=lo.id, claim_id=uuid.uuid4(), amount_vnd=30_000,
                             bank_details_encrypted=b"x", bank_account_last4="1234",
                             transferred_at=now))
        hoan1 = order("DH-HOAN1", OrderStatus.FULFILLED, 100_000, 50_000)  # hoàn ví 20k: lãi 30k
        thieu = order("DH-THIEU", OrderStatus.FULFILLED, 60_000, 40_000)  # nguồn giao thiếu
        hoan2 = order("DH-HOAN2", OrderStatus.PAID_OUT_OF_STOCK, 9_500, 0)  # hoàn cả đơn
        doi = order("DH-DOI", OrderStatus.FULFILLED, 100_000, 30_000)  # đổi BH 1 TK giá 30k
        wallet = Wallet(user_id=user.id, balance_vnd=0)
        s.add(wallet)
        await s.flush()
        for o, amount, key in ((hoan1, 20_000, "partial-refund:"),
                               (thieu, 40_000, "supplier-partial:"),  # đã trừ sẵn total_vnd
                               (hoan2, 9_500, "refund:")):
            s.add(WalletLedger(wallet_id=wallet.id, entry_type=LedgerEntryType.REFUND,
                               amount_vnd=amount, balance_after_vnd=amount,
                               idempotency_key=f"{key}{o.id}", order_id=o.id))
        stock = [InventoryItem(product_id=product.id, encrypted_payload=b"x", cost_vnd=c,
                               status=InventoryStatus.SOLD) for c in (30_000, 30_000)]
        s.add_all(stock)
        await s.flush()
        s.add(WarrantyClaim(coverage_id=uuid.uuid4(), order_id=doi.id, reason="hỏng tk",
                            status=WarrantyStatus.REPLACED, old_inventory_item_id=stock[0].id,
                            replacement_inventory_item_id=stock[1].id))
        s.add(WarrantyRefund(order_id=doi.id, claim_id=uuid.uuid4(), amount_vnd=10_000,
                             bank_details_encrypted=b"x", bank_account_last4="1234"))  # chờ hoàn
        await s.commit()
        return {"kho": kho.id, "api": api.id, "doi": doi.id, "hoan2": hoan2.id}


async def test_danh_sach_hien_lai(maker):  # noqa: F811
    await seed(maker)
    async with client() as c:
        page = (await c.get("/admin-moi/don-hang")).text
    row = {code: page.split(code, 2)[1].split("</tr>", 1)[0] for code in
           ("DH-KHO", "DH-CHUARO", "DH-API", "DH-LO", "DH-CHO", "DH-HOAN1", "DH-THIEU",
            "DH-HOAN2", "DH-DOI")}
    assert "Lãi 80.000đ" in row["DH-KHO"]
    assert "Lãi chưa rõ" in row["DH-CHUARO"] and "90.000đ</small>" not in row["DH-CHUARO"]
    assert "Lãi 25.000đ" in row["DH-API"]
    assert "Lãi 4.000đ" in row["DH-LO"] and "Hoàn 30.000đ" in row["DH-LO"]
    assert "ord-lai" not in row["DH-CHO"]
    assert "Lãi 30.000đ" in row["DH-HOAN1"] and "Hoàn 20.000đ" in row["DH-HOAN1"]
    assert "Lãi 20.000đ" in row["DH-THIEU"] and "Hoàn 40.000đ" in row["DH-THIEU"]
    assert "Hoàn 9.500đ" in row["DH-HOAN2"] and "Lãi" not in row["DH-HOAN2"]
    assert "Lãi 40.000đ" in row["DH-DOI"]
    assert "Hoàn" not in row["DH-DOI"]  # phiếu hoàn chưa chuyển khoản: chưa hiện


async def test_chi_tiet_va_csv(maker):  # noqa: F811
    ids = await seed(maker)
    async with client() as c:
        detail = (await c.get(f"/admin-moi/don-hang/{ids['api']}")).text
        csv_text = (await c.get("/admin-moi/don-hang.csv?tg=tat-ca")).text
    assert "Giá nhập" in detail and "75.000đ" in detail and "nguồn API" in detail
    assert "25.000đ" in detail.split("Tiền lãi", 1)[1][:200]
    lines = {line.split(",")[0]: line for line in csv_text.splitlines()[1:]}
    # cột: Giá trị, Giá nhập, Đã hoàn, Lãi
    assert ",100000,75000,,25000," in lines["DH-API"]
    assert ",90000,chưa rõ,,chưa rõ," in lines["DH-CHUARO"]
    assert ",50000,40000,30000,4000," in lines["DH-LO"]
    assert ",100000,,,," in lines["DH-CHO"]
    assert ",9500,,9500,," in lines["DH-HOAN2"]
    assert ",100000,30000,,40000," in lines["DH-DOI"]
    async with client() as c:
        doi = (await c.get(f"/admin-moi/don-hang/{ids['doi']}")).text
        hoan2 = (await c.get(f"/admin-moi/don-hang/{ids['hoan2']}")).text
    assert "Đã hoàn" not in doi
    assert "40.000đ" in doi.split("Tiền lãi")[1][:200]
    assert "Đã hoàn" in hoan2 and "9.500đ" in hoan2 and "Tiền lãi" not in hoan2
