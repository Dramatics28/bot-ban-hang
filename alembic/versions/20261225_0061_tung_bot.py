"""Tùy chỉnh riêng từng bot: trang chủ riêng và sản phẩm ẩn ở từng bot.

Mặc định không có dòng nào: mọi bot dùng Trang chủ chung và hiện tất cả sản phẩm.

Revision ID: 20261225_0061_tung_bot
Revises: 0002_mon_dich_vu
"""

import sqlalchemy as sa
from alembic import op

revision = "20261225_0061_tung_bot"
down_revision = "0002_mon_dich_vu"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bot_instances", sa.Column("home_config", sa.JSON(), nullable=True))
    op.create_table(
        "bot_hidden_products",
        sa.Column(
            "bot_instance_id",
            sa.Uuid(),
            sa.ForeignKey("bot_instances.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "product_id",
            sa.Uuid(),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    op.create_index("ix_bot_hidden_products_product_id", "bot_hidden_products", ["product_id"])


def downgrade() -> None:
    op.drop_table("bot_hidden_products")
    op.drop_column("bot_instances", "home_config")
