"""API cho đại lý: mỗi key gắn 1 khách (ví) + 1 bot (danh mục, giá, ví theo CTV của bot đó).

Chỉ lưu SHA-256 của key; key thật chỉ hiện 1 lần lúc tạo. ApiOrderRequest giữ client_ref để
gọi lại POST /orders với cùng client_ref không mua 2 lần.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class CustomerApiKey(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "customer_api_keys"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    bot_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bot_instances.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(80), default="")
    key_prefix: Mapped[str] = mapped_column(String(16))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiOrderRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "api_order_requests"
    __table_args__ = (UniqueConstraint("api_key_id", "client_ref", name="uq_api_order_ref"),)

    api_key_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customer_api_keys.id", ondelete="CASCADE"), index=True
    )
    client_ref: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
