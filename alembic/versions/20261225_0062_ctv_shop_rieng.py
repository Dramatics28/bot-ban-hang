"""CTV tự đăng ký, nguồn API riêng của CTV, liên kết Telegram với Shop chính.

Revision ID: 20261225_0062_ctv_shop_rieng
Revises: 20261225_0061_tung_bot
"""

import sqlalchemy as sa
from alembic import op

revision = "20261225_0062_ctv_shop_rieng"
down_revision = "20261225_0061_tung_bot"
branch_labels = None
depends_on = None


def _stamps() -> list[sa.Column]:
    return [
        sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
        for name in ("created_at", "updated_at")
    ]


def upgrade() -> None:
    # ADD COLUMN thẳng (không batch): không dựng lại bảng đang có dữ liệu và khoá ngoại trỏ tới
    op.add_column(
        "stores",
        sa.Column("partner_signup", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "ALTER TABLE supplier_connections ADD COLUMN partner_id CHAR(32) "
            "REFERENCES partners(id) ON DELETE RESTRICT"
        )
    else:
        op.add_column("supplier_connections", sa.Column("partner_id", sa.Uuid(), nullable=True))
        op.create_foreign_key(
            "fk_supplier_connections_partner", "supplier_connections", "partners",
            ["partner_id"], ["id"], ondelete="RESTRICT",
        )
    op.create_index("ix_supplier_connections_partner_id", "supplier_connections", ["partner_id"])
    only_main = sa.text("provider_code = 'MAIN_SHOP'")
    op.create_index(
        "uq_supplier_main_shop", "supplier_connections", ["partner_id"], unique=True,
        sqlite_where=only_main, postgresql_where=only_main,
    )
    op.create_table(
        "partner_shop_links",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("partner_id", sa.Uuid(), sa.ForeignKey("partners.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"),
                  nullable=True, unique=True),
        sa.Column("code_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("code_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("alert_text", sa.String(500), nullable=True),
        sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True),
        *_stamps(),
    )
    op.create_table(
        "partner_shop_orders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("partner_id", sa.Uuid(), sa.ForeignKey("partners.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("client_ref", sa.String(64), nullable=False),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("orders.id", ondelete="RESTRICT"),
                  nullable=False, unique=True),
        *_stamps(),
        sa.UniqueConstraint("partner_id", "client_ref", name="uq_partner_shop_ref"),
    )


def downgrade() -> None:
    """Nguồn của CTV không có chỗ ở bản cũ (bản cũ sẽ coi là nguồn của chủ shop): nguồn chưa có đơn
    thì xoá, nguồn đã có đơn thì giữ dòng để tra đơn nhưng xoá khoá, địa chỉ và tắt."""
    op.drop_table("partner_shop_orders")
    op.drop_table("partner_shop_links")
    theirs = "SELECT id FROM supplier_connections WHERE partner_id IS NOT NULL"
    used = "SELECT supplier_id FROM supplier_orders"
    false = "0" if op.get_bind().dialect.name == "sqlite" else "FALSE"
    op.execute(f"UPDATE supplier_products SET is_enabled = {false} WHERE supplier_id IN ({theirs})")
    op.execute(
        f"DELETE FROM supplier_products WHERE supplier_id IN ({theirs}) "
        f"AND supplier_id NOT IN ({used})"
    )
    op.execute(
        "DELETE FROM supplier_connections WHERE partner_id IS NOT NULL "
        f"AND id NOT IN ({used})"
    )
    op.execute(
        f"UPDATE supplier_connections SET is_enabled = {false}, api_key_encrypted = NULL, "
        "base_url = NULL WHERE partner_id IS NOT NULL"
    )
    op.drop_index("uq_supplier_main_shop", table_name="supplier_connections")
    op.drop_index("ix_supplier_connections_partner_id", table_name="supplier_connections")
    if op.get_bind().dialect.name == "sqlite":
        # SQLite không DROP COLUMN được cột có REFERENCES: dựng lại bảng
        with op.batch_alter_table("supplier_connections") as batch:
            batch.drop_column("partner_id")
    else:
        op.drop_constraint(
            "fk_supplier_connections_partner", "supplier_connections", type_="foreignkey"
        )
        op.drop_column("supplier_connections", "partner_id")
    op.drop_column("stores", "partner_signup")
