import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum,
    ForeignKey,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class WarrantyStatus(enum.StrEnum):
    OPEN = "OPEN"
    NEED_INFO = "NEED_INFO"
    WAITING_STOCK = "WAITING_STOCK"
    REPLACEMENT_PENDING = "REPLACEMENT_PENDING"
    REPLACEMENT_SENDING = "REPLACEMENT_SENDING"
    REPLACEMENT_REVIEW = "REPLACEMENT_REVIEW"
    REPLACED = "REPLACED"
    REFUND_PENDING = "REFUND_PENDING"
    REFUNDED = "REFUNDED"
    REJECTED = "REJECTED"


class ReplacementWarrantyMode(enum.StrEnum):
    RESTART = "RESTART"
    CONTINUE = "CONTINUE"


class WarrantyCoverage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "warranty_coverages"
    __table_args__ = (
        UniqueConstraint(
            "original_inventory_item_id", name="uq_warranty_coverage_original_inventory"
        ),
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), index=True
    )
    order_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("order_items.id", ondelete="RESTRICT")
    )
    current_inventory_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inventory_items.id", ondelete="RESTRICT")
    )
    original_inventory_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inventory_items.id", ondelete="RESTRICT")
    )
    warranty_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    warranty_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WarrantyClaim(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "warranty_claims"

    coverage_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("warranty_coverages.id", ondelete="RESTRICT"), index=True
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[WarrantyStatus] = mapped_column(
        Enum(WarrantyStatus, native_enum=False), default=WarrantyStatus.OPEN, index=True
    )
    reason: Mapped[str] = mapped_column(Text)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    replacement_mode: Mapped[ReplacementWarrantyMode | None] = mapped_column(
        Enum(ReplacementWarrantyMode, native_enum=False), nullable=True
    )
    old_inventory_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inventory_items.id", ondelete="RESTRICT")
    )
    replacement_inventory_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("inventory_items.id", ondelete="RESTRICT"), nullable=True
    )
    replacement_attempts: Mapped[int] = mapped_column(default=0)
    replacement_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WarrantyRefund(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "warranty_refunds"
    __table_args__ = (UniqueConstraint("claim_id", name="uq_warranty_refund_claim"),)

    claim_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("warranty_claims.id", ondelete="RESTRICT")
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), index=True
    )
    amount_vnd: Mapped[int] = mapped_column(BigInteger)
    bank_details_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    bank_account_last4: Mapped[str] = mapped_column(String(4))
    transfer_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    transferred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WarrantyAttachmentKind(enum.StrEnum):
    CUSTOMER_EVIDENCE = "CUSTOMER_EVIDENCE"
    REFUND_RECEIPT = "REFUND_RECEIPT"
    REFUND_QR = "REFUND_QR"  # ảnh QR ngân hàng khách gửi để chuyển hoàn (không cần migration)


class WarrantyAttachment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "warranty_attachments"

    claim_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("warranty_claims.id", ondelete="RESTRICT"), index=True
    )
    kind: Mapped[WarrantyAttachmentKind] = mapped_column(
        Enum(WarrantyAttachmentKind, native_enum=False), index=True
    )
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(40))
    content_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    uploaded_by: Mapped[str] = mapped_column(String(120))
