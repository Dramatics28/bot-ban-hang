import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class PartnerStatus(enum.StrEnum):
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    SUSPENDED = "SUSPENDED"
    ARCHIVED = "ARCHIVED"


class AdminRole(enum.StrEnum):
    OWNER = "OWNER"
    PARTNER = "PARTNER"
    STAFF = "STAFF"


class BotApprovalStatus(enum.StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class PaymentAccountCurrency(enum.StrEnum):
    VND = "VND"
    USDT = "USDT"


class Store(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "stores"

    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(default=True)
    # Trang chủ chung cho mọi bot của cửa hàng (app/services/bot_home.py); None = chưa lưu lần nào.
    home_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Quản lý API: True = khách nào cũng tự tạo key ở nút 🔑 API; False = chỉ người admin thêm.
    api_self_serve: Mapped[bool] = mapped_column(default=False, server_default="0")
    # True = ai cũng tạo được tài khoản CTV ở /admin-moi/dang-ky (0062)
    partner_signup: Mapped[bool] = mapped_column(default=False, server_default="0")


class BotInstance(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "bot_instances"

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    display_name: Mapped[str] = mapped_column(String(120), default="Telegram Store")
    # "vi" / "en": khách luôn thấy ngôn ngữ này; "auto": khách tự chọn lúc /start.
    language: Mapped[str] = mapped_column(String(8), default="auto", server_default="auto")
    telegram_bot_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, unique=True)
    telegram_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    webhook_secret_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    is_default: Mapped[bool] = mapped_column(default=False, index=True)
    is_enabled: Mapped[bool] = mapped_column(default=True)
    last_runtime_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approval_status: Mapped[BotApprovalStatus] = mapped_column(
        Enum(BotApprovalStatus, native_enum=False),
        default=BotApprovalStatus.APPROVED,
        index=True,
    )
    # Trang chủ riêng của bot (cùng dạng stores.home_config); None = dùng Trang chủ chung.
    home_config: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class BotHiddenProduct(Base):
    """Sản phẩm KHÔNG hiện ở một bot. Không có dòng = hiện, nên hàng mới tự hiện ở mọi bot."""

    __tablename__ = "bot_hidden_products"

    bot_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="CASCADE"), primary_key=True
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class BotPaymentAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "bot_payment_accounts"
    __table_args__ = (
        UniqueConstraint("bot_instance_id", "payment_account_id", name="uq_bot_payment_account"),
    )

    bot_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="CASCADE"), index=True
    )
    payment_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payment_accounts.id", ondelete="CASCADE"), index=True
    )
    is_enabled: Mapped[bool] = mapped_column(default=True, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)


class BotSubscriber(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "bot_subscribers"
    __table_args__ = (UniqueConstraint("bot_instance_id", "user_id", name="uq_bot_subscriber"),)

    bot_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger)
    notification_enabled: Mapped[bool] = mapped_column(default=True, index=True)


class Partner(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "partners"

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), index=True
    )
    display_name: Mapped[str] = mapped_column(String(120))
    telegram_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[PartnerStatus] = mapped_column(
        Enum(PartnerStatus, native_enum=False), default=PartnerStatus.ACTIVE, index=True
    )
    commission_basis_points: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str] = mapped_column(Text, default="")


class AdminAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "admin_accounts"

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, unique=True, index=True
    )
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[AdminRole] = mapped_column(
        Enum(AdminRole, native_enum=False), default=AdminRole.PARTNER, index=True
    )
    is_active: Mapped[bool] = mapped_column(default=True, index=True)
    must_change_password: Mapped[bool] = mapped_column(default=True)
    auth_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # nhân viên: ID Telegram nhận báo đơn của sản phẩm được gán và trả lời tin để giao (0057)
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class StaffBotAccess(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "staff_bot_access"
    __table_args__ = (
        UniqueConstraint("account_id", "bot_instance_id", name="uq_staff_bot_access"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("admin_accounts.id", ondelete="CASCADE"), index=True
    )
    bot_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="CASCADE"), index=True
    )


class PaymentAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "payment_accounts"

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), index=True
    )
    partner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    provider_code: Mapped[str] = mapped_column(String(40), index=True)
    display_name: Mapped[str] = mapped_column(String(120))
    currency: Mapped[PaymentAccountCurrency] = mapped_column(
        Enum(PaymentAccountCurrency, native_enum=False), index=True
    )
    bank_name: Mapped[str] = mapped_column(String(120), default="")
    account_number: Mapped[str] = mapped_column(String(80), default="")
    account_name: Mapped[str] = mapped_column(String(120), default="")
    wallet_address: Mapped[str] = mapped_column(String(255), default="")
    credentials_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    is_enabled: Mapped[bool] = mapped_column(default=False, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    poll_interval_seconds: Mapped[int] = mapped_column(Integer, default=30)
    last_cursor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # USDT (app/services/usdt_pay.py): tỷ giá VND cho 1 USDT và nguồn/mạng đang bật.
    usdt_rate_vnd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    usdt_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class NotificationAudience(enum.StrEnum):
    ALL = "ALL"
    BUYERS = "BUYERS"
    USER = "USER"


class NotificationCampaignStatus(enum.StrEnum):
    QUEUED = "QUEUED"
    SENDING = "SENDING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


class NotificationDeliveryStatus(enum.StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class AdminNotification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "admin_notifications"

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), index=True
    )
    bot_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="SET NULL"), nullable=True, index=True
    )
    category: Mapped[str] = mapped_column(String(40), default="SYSTEM", index=True)
    title: Mapped[str] = mapped_column(String(180))
    message: Mapped[str] = mapped_column(Text, default="")
    severity: Mapped[str] = mapped_column(String(20), default="INFO", index=True)
    entity_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    is_read: Mapped[bool] = mapped_column(default=False, index=True)
    # Waiting to be forwarded to the bot's admin Telegram ids (admin_telegram.py).
    telegram_pending: Mapped[bool] = mapped_column(default=False, index=True)


class NotificationCampaign(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "notification_campaigns"

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), index=True
    )
    bot_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True
    )
    audience: Mapped[NotificationAudience] = mapped_column(
        Enum(NotificationAudience, native_enum=False), index=True
    )
    message: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(120))
    status: Mapped[NotificationCampaignStatus] = mapped_column(
        Enum(NotificationCampaignStatus, native_enum=False),
        default=NotificationCampaignStatus.QUEUED,
        index=True,
    )
    target_count: Mapped[int] = mapped_column(Integer, default=0)
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class NotificationDelivery(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint("campaign_id", "user_id", name="uq_notification_delivery_campaign_user"),
    )

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("notification_campaigns.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[NotificationDeliveryStatus] = mapped_column(
        Enum(NotificationDeliveryStatus, native_enum=False),
        default=NotificationDeliveryStatus.PENDING,
        index=True,
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class AdminUiPref(TimestampMixin, Base):
    """Giao diện web quản trị mới (/admin-moi) của từng admin: kiểu B/D, bộ màu, bo góc, cỡ chữ."""

    __tablename__ = "admin_ui_prefs"

    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    prefs: Mapped[dict] = mapped_column(JSON, default=dict)
