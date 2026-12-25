import uuid

from sqlalchemy import ForeignKey, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class BotConfiguration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "bot_configurations"
    __table_args__ = (
        UniqueConstraint("bot_instance_id", name="uq_bot_configurations_bot_instance_id"),
    )

    shop_name: Mapped[str] = mapped_column(String(120), default="Telegram Store")
    support_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    welcome_message: Mapped[str] = mapped_column(
        Text,
        default="🛍 <b>Danh sách sản phẩm</b>",
    )
    welcome_message_en: Mapped[str] = mapped_column(
        Text,
        default="🛍 <b>Product list</b>",
    )
    profile_description: Mapped[str] = mapped_column(Text, default="")
    profile_description_en: Mapped[str] = mapped_column(Text, default="")
    profile_short_description: Mapped[str] = mapped_column(String(120), default="")
    profile_short_description_en: Mapped[str] = mapped_column(String(120), default="")
    # Buttons per category row on the bot home, e.g. "2,3": first row 2, then 3 (last number repeats).
    category_row_layout: Mapped[str] = mapped_column(String(32), default="2,3", server_default="2,3")
    bot_token_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    bot_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_enabled: Mapped[bool] = mapped_column(default=True)
    customer_notifications_enabled: Mapped[bool] = mapped_column(default=True)
    notify_order_expired: Mapped[bool] = mapped_column(default=True)
    notify_paid_out_of_stock: Mapped[bool] = mapped_column(default=True)
    admin_notify_order: Mapped[bool] = mapped_column(default=True)
    admin_notify_payment: Mapped[bool] = mapped_column(default=True)
    admin_notify_stock: Mapped[bool] = mapped_column(default=True)
    admin_notify_bot: Mapped[bool] = mapped_column(default=True)
    admin_notify_system: Mapped[bool] = mapped_column(default=True)
    # Comma-separated Telegram user ids that receive manual-order alerts and may deliver by reply.
    admin_telegram_ids: Mapped[str] = mapped_column(String(500), default="")
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    bot_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="RESTRICT"), nullable=True, index=True
    )
