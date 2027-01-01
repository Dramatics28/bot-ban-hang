import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class ProductType(enum.StrEnum):
    AUTO_STOCK = "AUTO_STOCK"
    MANUAL_SERVICE = "MANUAL_SERVICE"
    API_ACCOUNT = "API_ACCOUNT"


class ProductStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    HIDDEN = "HIDDEN"
    ARCHIVED = "ARCHIVED"


class InventoryStatus(enum.StrEnum):
    AVAILABLE = "AVAILABLE"
    RESERVED = "RESERVED"
    SOLD = "SOLD"
    DISABLED = "DISABLED"


class Category(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "categories"

    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    name_en: Mapped[str] = mapped_column(String(255), default="", server_default="")
    icon_emoji: Mapped[str | None] = mapped_column(String(32), nullable=True)
    custom_emoji_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    image_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    image_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Ảnh riêng cho web quản trị (bot không gửi); web ưu tiên ảnh của emoji Premium hơn ảnh này.
    web_image_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    web_image_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    slug: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(default=True)

    products: Mapped[list["Product"]] = relationship(back_populates="category")


class Product(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price_vnd >= 0", name="price_vnd_non_negative"),
        CheckConstraint("cost_price_vnd >= 0", name="cost_price_vnd_non_negative"),
        CheckConstraint("warranty_days >= 0", name="warranty_days_non_negative"),
    )

    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    category_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"))
    product_type: Mapped[ProductType] = mapped_column(Enum(ProductType, native_enum=False))
    name: Mapped[str] = mapped_column(String(255))
    icon_emoji: Mapped[str | None] = mapped_column(String(32), nullable=True)
    custom_emoji_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    description: Mapped[str] = mapped_column(Text, default="")
    # bản tiếng Anh: trống thì khách tiếng Anh thấy bản tiếng Việt
    name_en: Mapped[str] = mapped_column(String(255), default="", server_default="")
    description_en: Mapped[str] = mapped_column(Text, default="", server_default="")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_pinned: Mapped[bool] = mapped_column(default=False)
    image_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    image_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    web_image_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    web_image_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    post_purchase_note: Mapped[str] = mapped_column(Text, default="")
    post_purchase_note_en: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Guide picture sent after delivery (e.g. login steps); never shown before purchase.
    post_purchase_image_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    post_purchase_image_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # MANUAL_SERVICE: asked to the customer after payment (e.g. their email); None = ask nothing.
    customer_info_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # MANUAL_SERVICE: not None = OTP rental product; after payment the bot rents a
    # OTP number (value unused: the service id is looked up at rent time).
    otp_service_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # nhân viên tự giao đơn giao tay của sản phẩm này: bot báo đơn tới Telegram của họ (0057)
    assigned_staff_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("admin_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    first_published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    price_vnd: Mapped[int] = mapped_column(BigInteger)
    cost_price_vnd: Mapped[int] = mapped_column(BigInteger, default=0)
    profit_share_basis_points: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[ProductStatus] = mapped_column(
        Enum(ProductStatus, native_enum=False), default=ProductStatus.DRAFT
    )
    warranty_days: Mapped[int] = mapped_column(Integer, default=0)
    warranty_hours: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # cộng thêm vào ngày
    duration_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    renewable: Mapped[bool] = mapped_column(default=False)
    processing_time_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_available: Mapped[bool] = mapped_column(default=True, index=True)
    show_on_shop_home: Mapped[bool] = mapped_column(default=False, index=True)
    show_stock_stats: Mapped[bool] = mapped_column(default=True)
    external_account_url_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # nhiều nguồn API: False = bot tự dùng nguồn rẻ nhất, True = theo thứ tự admin xếp tay (0063)
    manual_source_order: Mapped[bool] = mapped_column(default=False, server_default=false())

    category: Mapped[Category] = relationship(back_populates="products")
    inventory_items: Mapped[list["InventoryItem"]] = relationship(back_populates="product")


class InventoryItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "inventory_items"

    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), index=True
    )
    encrypted_payload: Mapped[bytes] = mapped_column(LargeBinary)
    status: Mapped[InventoryStatus] = mapped_column(
        Enum(InventoryStatus, native_enum=False), default=InventoryStatus.AVAILABLE, index=True
    )
    cost_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reserved_order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sold_order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True
    )

    product: Mapped[Product] = relationship(back_populates="inventory_items")


class PremiumEmojiImage(Base):
    """Ảnh emoji Premium lấy qua Bot API cho web quản trị; image_data None = không lấy được."""

    __tablename__ = "premium_emoji_images"

    emoji_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    image_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    image_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
