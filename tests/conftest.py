"""Vài kiểu nguồn và một dịch vụ giả để thử code chung mà không cần phần riêng của shop."""

import dataclasses

from sqlalchemy import select

from app import ext
from app.models.supplier import SupplierConnection, SupplierProduct
from app.services.shop_client import CustomApiClient


class DichVuThu(ext.Service):
    """Hỏi trước khi trả tiền: khách gửi một số, đó là số lượng."""

    api_type = "dich_vu_thu"
    asks_first = True
    item_id = "MON_DICH_VU"
    item_kinds = ("NGUON_A",)
    otp_label = "Thuê số nhận OTP"
    item_name = "Món thử"
    unit = "lượt"
    ran = 0

    def product_ids(self):
        return select(SupplierProduct.product_id).where(
            SupplierProduct.external_product_id == self.item_id,
            SupplierProduct.product_id.is_not(None),
        )

    async def link(self, session, product_id):
        row = (await session.execute(
            select(SupplierProduct, SupplierConnection)
            .join(SupplierConnection, SupplierConnection.id == SupplierProduct.supplier_id)
            .where(SupplierProduct.product_id == product_id,
                   SupplierProduct.external_product_id == self.item_id)
        )).first()
        return (row[0], row[1]) if row else None

    async def process_jobs(self, bot) -> None:
        self.ran += 1

    def prompt(self, product, mapping, connection) -> str:
        return "Gửi số lượt"

    def check_input(self, product, mapping, text):
        if not text.isdigit() or int(text) < 1:
            raise ext.InputError("Chưa đúng số lượt")
        quantity = int(text)
        bulk = mapping.bulk_min_qty and quantity >= mapping.bulk_min_qty
        return quantity, mapping.bulk_price_vnd if bulk else product.price_vnd

    async def quote(self, session, product, text):
        mapping, _ = await self.link(session, product.id)
        quantity, unit = self.check_input(product, mapping, text)
        return ext.Offer(text, quantity, unit, quantity * unit)

    def api_view(self, job) -> dict:
        return {"uses": int(job.customer_info)}

    def api_input(self, extra: dict) -> str:
        return str(extra.get("uses", ""))


ext.kinds()  # nạp kiểu có sẵn (và phần riêng, nếu đang có) trước khi thêm kiểu thử
for _code, _extra in {
    "NGUON_A": {"lookup": True},
    "NGUON_B": {},
    "NGUON_C": {"single": True},
    "NGUON_D": {"expected_price": True},
}.items():
    ext.add_kind(ext.SourceKind(
        _code, "Nguồn " + _code[-1], CustomApiClient, base_url="https://nguon.example/api/v1",
        **_extra,
    ))
ext.add_service(DichVuThu())


def fake_client(monkeypatch, client, code="CUSTOM"):
    monkeypatch.setitem(ext.kinds(), code, dataclasses.replace(ext.kind(code), client=client))
