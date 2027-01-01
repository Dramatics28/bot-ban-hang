"""Bảo hành tính được theo giờ: thêm số giờ cạnh số ngày, món và đơn cũ giữ nguyên.

Revision ID: 20270101_0064_bao_hanh_gio
Revises: 20261226_0063_chon_nguon
"""

import sqlalchemy as sa
from alembic import op

revision = "20270101_0064_bao_hanh_gio"
down_revision = "20261226_0063_chon_nguon"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "products", sa.Column("warranty_hours", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "order_items",
        sa.Column("warranty_hours_snapshot", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("order_items", "warranty_hours_snapshot")
    op.drop_column("products", "warranty_hours")
