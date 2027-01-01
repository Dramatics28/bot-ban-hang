import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class SupplierOrderStatus(enum.StrEnum):
    PENDING = "PENDING"
    CALLING = "CALLING"
    COMPLETED = "COMPLETED"
    REVIEW = "REVIEW"
    OUT_OF_STOCK = "OUT_OF_STOCK"


class SupplierPricingMode(enum.StrEnum):
    MANUAL = "MANUAL"
    FIXED = "FIXED"


class SupplierConnection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "supplier_connections"
    # nhiều nguồn cùng kiểu API được (khác địa chỉ base_url / khác tài khoản), xem migration 0049
    __table_args__ = (
        Index("ix_supplier_store_code", "store_id", "provider_code"),
        Index(  # mỗi CTV đúng một nguồn Shop chính
            "uq_supplier_main_shop", "partner_id", unique=True,
            sqlite_where=text("provider_code = 'MAIN_SHOP'"),
            postgresql_where=text("provider_code = 'MAIN_SHOP'"),
        ),
    )

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), index=True
    )
    # NULL = nguồn của chủ shop; có giá trị = nguồn riêng của CTV đó (0062). Trang và tiến trình của
    # chủ shop phải lọc is_(None); đơn chỉ mua ở nguồn cùng chủ với sản phẩm (supplier_choices).
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    provider_code: Mapped[str] = mapped_column(String(40))
    display_name: Mapped[str] = mapped_column(String(120))
    # Địa chỉ API riêng của nguồn; NULL = dùng BASE_URL viết sẵn trong client của provider.
    base_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    api_key_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    is_enabled: Mapped[bool] = mapped_column(default=False)
    balance_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    balance_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # ngưỡng báo sắp hết tiền: NULL = mặc định LOW_BALANCE_VND, 0 = tắt báo
    low_balance_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    catalog_snapshot: Mapped[list] = mapped_column(JSON, default=list)
    seen_external_product_ids: Mapped[list] = mapped_column(JSON, default=list)


class SupplierProduct(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "supplier_products"
    __table_args__ = (
        # nhiều nguồn cho một sản phẩm (0054): mua ở nguồn rẻ nhất, hoặc theo `priority` (0063)
        Index("ix_supplier_product_local", "product_id"),
        UniqueConstraint("supplier_id", "external_product_id", name="uq_supplier_product_external"),
    )

    supplier_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("supplier_connections.id", ondelete="RESTRICT"), index=True
    )
    # NULL = unlinked but kept, so supplier_orders that used it stay reconcilable.
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), nullable=True
    )
    external_product_id: Mapped[str] = mapped_column(String(255))
    external_name: Mapped[str] = mapped_column(String(255), default="")
    supplier_price_vnd: Mapped[int] = mapped_column(BigInteger, default=0)
    supplier_stock: Mapped[int] = mapped_column(Integer, default=0)
    pricing_mode: Mapped[SupplierPricingMode] = mapped_column(
        Enum(SupplierPricingMode, native_enum=False), default=SupplierPricingMode.MANUAL
    )
    markup_value: Mapped[int] = mapped_column(BigInteger, default=0)
    # lãi riêng của nguồn này; NULL = dùng lãi chung của sản phẩm (markup_value) (0063)
    own_markup_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # thứ tự admin xếp tay (nhỏ = dùng trước), chỉ dùng khi Product.manual_source_order
    priority: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Món dịch vụ (app/ext.py): from bulk_min_qty units on, sell at bulk_price_vnd each.
    bulk_min_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bulk_price_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    notify_on_restock: Mapped[bool] = mapped_column(default=True)
    last_restock_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_enabled: Mapped[bool] = mapped_column(default=False)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def markup(self) -> int:
        """Tiền lãi khi bán hàng của nguồn này."""
        return self.markup_value if self.own_markup_vnd is None else self.own_markup_vnd


class SupplierOrder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "supplier_orders"
    __table_args__ = (UniqueConstraint("order_id", name="uq_supplier_order_local"),)

    supplier_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("supplier_connections.id", ondelete="RESTRICT"), index=True
    )
    supplier_product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("supplier_products.id", ondelete="RESTRICT"), index=True
    )
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"))
    status: Mapped[SupplierOrderStatus] = mapped_column(
        Enum(SupplierOrderStatus, native_enum=False),
        default=SupplierOrderStatus.PENDING,
        index=True,
    )
    shop_order_id: Mapped[str] = mapped_column(String(32), unique=True)
    supplier_order_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actual_cost_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    call_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class PriceMatchMark(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """So sánh giá: người dùng xác nhận món của nguồn có phải cùng loại với sản phẩm không.

    OK = đúng món (cả ghép thủ công), NO = không phải (trang thôi đoán món đó).
    """

    __tablename__ = "price_match_marks"
    __table_args__ = (
        UniqueConstraint(
            "product_id", "supplier_id", "external_product_id", name="uq_price_match_mark"
        ),
    )

    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True
    )
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("supplier_connections.id", ondelete="CASCADE")
    )
    external_product_id: Mapped[str] = mapped_column(String(255))
    verdict: Mapped[str] = mapped_column(String(8))
    actor: Mapped[str] = mapped_column(String(64))
