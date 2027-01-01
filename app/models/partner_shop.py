"""CTV có shop riêng: liên kết Telegram với Shop chính và các đơn CTV đã mua ở Shop chính (0062)."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class PartnerShopLink(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Mỗi CTV một dòng. user_id = khách Telegram có ví ở Shop chính mà CTV dùng để mua hàng."""

    __tablename__ = "partner_shop_links"

    partner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("partners.id", ondelete="CASCADE"), unique=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, unique=True
    )
    # chỉ lưu SHA-256 của mã trong link t.me; dùng xong thì xoá
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    code_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # tin báo CTV đang chờ gửi (vd. ví thiếu tiền) và lần báo gần nhất
    alert_text: Mapped[str | None] = mapped_column(String(500), nullable=True)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PartnerShopOrder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Đơn CTV mua ở Shop chính. client_ref = mã đơn của khách CTV: gọi lại không mua hai lần."""

    __tablename__ = "partner_shop_orders"
    __table_args__ = (UniqueConstraint("partner_id", "client_ref", name="uq_partner_shop_ref"),)

    partner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("partners.id", ondelete="RESTRICT"))
    client_ref: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), unique=True
    )
