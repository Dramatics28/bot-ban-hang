import enum
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.services.warranty_time import warranty_label, warranty_span

if TYPE_CHECKING:
    from app.models.payment import PaymentAttempt
    from app.models.user import User


class OrderSource(enum.StrEnum):
    TELEGRAM = "TELEGRAM"
    API = "API"  # đại lý mua qua /api/v1 (app/web/customer_api.py)


class OrderStatus(enum.StrEnum):
    PENDING_PAYMENT = "PENDING_PAYMENT"
    PAID = "PAID"
    FULFILLED = "FULFILLED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    PAID_OUT_OF_STOCK = "PAID_OUT_OF_STOCK"


class Order(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "orders"

    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    bot_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    payment_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payment_accounts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    order_code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    source: Mapped[OrderSource] = mapped_column(
        Enum(OrderSource, native_enum=False), default=OrderSource.TELEGRAM
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[OrderStatus] = mapped_column(
        Enum(OrderStatus, native_enum=False), default=OrderStatus.PENDING_PAYMENT
    )
    total_vnd: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expiry_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped["User"] = relationship(back_populates="orders")
    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    payment_attempts: Mapped[list["PaymentAttempt"]] = relationship(back_populates="order")


class OrderItem(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "order_items"

    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    product_name_snapshot: Mapped[str] = mapped_column(String(255))
    unit_price_vnd: Mapped[int] = mapped_column(BigInteger)
    cost_price_vnd_snapshot: Mapped[int] = mapped_column(BigInteger, default=0)
    profit_share_basis_points_snapshot: Mapped[int] = mapped_column(Integer, default=0)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    warranty_days_snapshot: Mapped[int] = mapped_column(Integer, default=0)
    warranty_hours_snapshot: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    post_purchase_note_snapshot: Mapped[str] = mapped_column(Text, default="")
    # Usage-period messages (product.duration_days after delivery): "3 days left", "expired".
    expiry_reminder_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expiry_notice_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    order: Mapped[Order] = relationship(back_populates="items")

    @property
    def warranty_span(self) -> timedelta:
        return warranty_span(self.warranty_days_snapshot, self.warranty_hours_snapshot)

    @property
    def warranty_text(self) -> str:
        return warranty_label(self.warranty_days_snapshot, self.warranty_hours_snapshot)
