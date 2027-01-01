"""Giá mua nhiều và mã báo giá cho món dịch vụ (app/ext.py)."""

import sqlalchemy as sa
from alembic import op

revision = "0002_mon_dich_vu"
down_revision = "0001_khoi_tao"
branch_labels = None
depends_on = None


def _add(table: str, *columns: sa.Column) -> None:
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
    for column in columns:
        if column.name not in have:
            op.add_column(table, column)


def upgrade() -> None:
    _add("supplier_products", sa.Column("bulk_min_qty", sa.Integer(), nullable=True),
         sa.Column("bulk_price_vnd", sa.BigInteger(), nullable=True))
    # bốn cột thuê OTP: bản 0001 đầu tiên chưa có
    _add("products", sa.Column("otp_service_id", sa.Integer(), nullable=True))
    _add("service_work_orders", sa.Column("otp_order_id", sa.String(64), nullable=True),
         sa.Column("otp_phone", sa.String(20), nullable=True),
         sa.Column("otp_expires_at", sa.DateTime(timezone=True), nullable=True),
         sa.Column("supplier_quote_id", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("service_work_orders", "supplier_quote_id")
    op.drop_column("supplier_products", "bulk_price_vnd")
    op.drop_column("supplier_products", "bulk_min_qty")
