"""Bot tự chọn nguồn rẻ nhất; công tắc xếp tay từng sản phẩm; lãi riêng từng nguồn.

Mặc định mọi sản phẩm tự chọn nguồn rẻ nhất và mọi nguồn dùng lãi chung của sản phẩm.

Revision ID: 20261226_0063_chon_nguon
Revises: 20261225_0062_ctv_shop_rieng
"""

import sqlalchemy as sa
from alembic import op

revision = "20261226_0063_chon_nguon"
down_revision = "20261225_0062_ctv_shop_rieng"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column("manual_source_order", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("supplier_products", sa.Column("own_markup_vnd", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("supplier_products", "own_markup_vnd")
    op.drop_column("products", "manual_source_order")
