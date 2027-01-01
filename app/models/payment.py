import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    Enum,
    ForeignKey,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.catalog import InventoryItem
    from app.models.order import Order
    from app.models.user import User


class PaymentKind(enum.StrEnum):
    ORDER = "ORDER"
    WALLET_TOPUP = "WALLET_TOPUP"


class PaymentStatus(enum.StrEnum):
    PENDING = "PENDING"
    PAID = "PAID"
    EXPIRED = "EXPIRED"
    REVIEW = "REVIEW"
    CANCELLED = "CANCELLED"


class PaymentMatchStatus(enum.StrEnum):
    MATCHED = "MATCHED"
    UNMATCHED = "UNMATCHED"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    EXPIRED = "EXPIRED"
    IGNORED = "IGNORED"


class LedgerEntryType(enum.StrEnum):
    TOPUP = "TOPUP"
    PURCHASE = "PURCHASE"
    REFUND = "REFUND"
    ADJUSTMENT = "ADJUSTMENT"


class DeliveryStatus(enum.StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    REVIEW = "REVIEW"


class ServiceWorkStatus(enum.StrEnum):
    WAITING_PAYMENT = "WAITING_PAYMENT"
    READY = "READY"
    FETCHING = "FETCHING"
    SUBMITTED = "SUBMITTED"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    REVIEW = "REVIEW"
    CANCELLED = "CANCELLED"


class PaymentProviderCode(enum.StrEnum):
    SIEUTHICODE = "SIEUTHICODE"
    QUYEN_BANK_VND = "QUYEN_BANK_VND"
    QUYEN_BANK_USDT = "QUYEN_BANK_USDT"


class PaymentConfiguration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "payment_configurations"

    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(50), default="SIEUTHICODE")
    bank_name: Mapped[str] = mapped_column(String(120), default="")
    bank_bin: Mapped[str] = mapped_column(String(20), default="")
    account_number: Mapped[str] = mapped_column(String(50), default="")
    account_name: Mapped[str] = mapped_column(String(120), default="")
    webhook_signature_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    last_successful_callback_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_enabled: Mapped[bool] = mapped_column(default=False)
    payment_expiry_minutes: Mapped[int] = mapped_column(default=10)
    payment_code_prefix: Mapped[str] = mapped_column(String(8), default="TT")
    transfer_instructions: Mapped[str] = mapped_column(Text, default="")


class PaymentProviderConfiguration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "payment_provider_configurations"

    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    provider_code: Mapped[PaymentProviderCode] = mapped_column(
        Enum(PaymentProviderCode, native_enum=False), unique=True
    )
    display_name: Mapped[str] = mapped_column(String(80))
    is_enabled: Mapped[bool] = mapped_column(default=False)
    is_implemented: Mapped[bool] = mapped_column(default=False)
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    credentials_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)


class Wallet(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "wallets"
    __table_args__ = (UniqueConstraint("user_id", "partner_id", name="uq_wallets_user_partner"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    balance_vnd: Mapped[int] = mapped_column(BigInteger, default=0)
    version: Mapped[int] = mapped_column(default=0)

    user: Mapped["User"] = relationship(back_populates="wallets")
    entries: Mapped[list["WalletLedger"]] = relationship(back_populates="wallet")


class PaymentAttempt(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "payment_attempts"

    payment_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payment_accounts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    kind: Mapped[PaymentKind] = mapped_column(Enum(PaymentKind, native_enum=False), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    payment_code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    expected_vnd: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus, native_enum=False), default=PaymentStatus.PENDING, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # USDT: số tiền chính xác ×10⁴ (đuôi lẻ riêng để khớp), tỷ giá lúc tạo, mạng pay/bep20/trc20.
    expected_usdt_e4: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    usdt_rate_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    usdt_method: Mapped[str | None] = mapped_column(String(20), nullable=True)

    user: Mapped["User"] = relationship()
    order: Mapped["Order | None"] = relationship(back_populates="payment_attempts")
    events: Mapped[list["PaymentEvent"]] = relationship(back_populates="payment_attempt")


class PaymentEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "payment_events"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "payment_account_id",
            "provider_transaction_id",
            name="uq_payment_event_source_transaction",
        ),
    )

    payment_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payment_accounts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(50), default="SIEUTHICODE")
    provider_transaction_id: Mapped[str] = mapped_column(String(255), index=True)
    direction: Mapped[str] = mapped_column(String(10))
    amount_vnd: Mapped[int] = mapped_column(BigInteger)
    description: Mapped[str] = mapped_column(Text, default="")
    match_status: Mapped[PaymentMatchStatus] = mapped_column(
        Enum(PaymentMatchStatus, native_enum=False), index=True
    )
    payment_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payment_attempts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    raw_payload_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    amount_usdt_e4: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    payment_attempt: Mapped["PaymentAttempt | None"] = relationship(back_populates="events")


class WalletLedger(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "wallet_ledger"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("wallets.id", ondelete="RESTRICT"), index=True
    )
    entry_type: Mapped[LedgerEntryType] = mapped_column(
        Enum(LedgerEntryType, native_enum=False), index=True
    )
    amount_vnd: Mapped[int] = mapped_column(BigInteger)
    balance_after_vnd: Mapped[int] = mapped_column(BigInteger)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    reason: Mapped[str] = mapped_column(String(500), default="")
    payment_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payment_attempts.id", ondelete="SET NULL"), nullable=True
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    wallet: Mapped[Wallet] = relationship(back_populates="entries")


class Delivery(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "deliveries"

    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), unique=True, index=True
    )
    inventory_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inventory_items.id", ondelete="RESTRICT"), unique=True
    )
    status: Mapped[DeliveryStatus] = mapped_column(
        Enum(DeliveryStatus, native_enum=False), default=DeliveryStatus.PENDING, index=True
    )
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    order: Mapped["Order"] = relationship()
    inventory_item: Mapped["InventoryItem"] = relationship()


class ServiceWorkOrder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "service_work_orders"

    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), unique=True, index=True
    )
    status: Mapped[ServiceWorkStatus] = mapped_column(
        Enum(ServiceWorkStatus, native_enum=False),
        default=ServiceWorkStatus.WAITING_PAYMENT,
        index=True,
    )
    # Set once the bot has asked for Product.customer_info_prompt; waiting while info is None.
    info_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    customer_info: Mapped[str | None] = mapped_column(Text, nullable=True)
    admin_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # OTP rental or another service: the source's order, the rented number and its expiry.
    otp_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    otp_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    otp_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Some services put the source's order in otp_order_id; the quote it was bought
    # with is kept so a timed-out POST /orders is resent with the very same body.
    supplier_quote_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    order: Mapped["Order"] = relationship()
