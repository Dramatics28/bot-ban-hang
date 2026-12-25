"""Tạo toàn bộ bảng

Revision ID: 0001_khoi_tao
Revises: 
Create Date: 2026-12-22 16:07:52.013018
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0001_khoi_tao'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('admin_ui_prefs',
    sa.Column('username', sa.String(length=64), nullable=False),
    sa.Column('prefs', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.PrimaryKeyConstraint('username', name=op.f('pk_admin_ui_prefs'))
    )
    op.create_table('audit_logs',
    sa.Column('actor', sa.String(length=255), nullable=False),
    sa.Column('action', sa.String(length=100), nullable=False),
    sa.Column('entity_type', sa.String(length=100), nullable=False),
    sa.Column('entity_id', sa.Uuid(), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('details', sa.JSON(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_audit_logs'))
    )
    op.create_index(op.f('ix_audit_logs_action'), 'audit_logs', ['action'], unique=False)
    op.create_table('premium_emoji_images',
    sa.Column('emoji_id', sa.String(length=32), nullable=False),
    sa.Column('image_data', sa.LargeBinary(), nullable=True),
    sa.Column('image_mime', sa.String(length=40), nullable=True),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('emoji_id', name=op.f('pk_premium_emoji_images'))
    )
    op.create_table('stores',
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('slug', sa.String(length=120), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('home_config', sa.JSON(), nullable=True),
    sa.Column('api_self_serve', sa.Boolean(), server_default='0', nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_stores'))
    )
    op.create_index(op.f('ix_stores_slug'), 'stores', ['slug'], unique=True)
    op.create_table('partners',
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('display_name', sa.String(length=120), nullable=False),
    sa.Column('telegram_username', sa.String(length=64), nullable=True),
    sa.Column('status', sa.Enum('ACTIVE', 'PAUSED', 'SUSPENDED', 'ARCHIVED', name='partnerstatus', native_enum=False), nullable=False),
    sa.Column('commission_basis_points', sa.Integer(), nullable=False),
    sa.Column('notes', sa.Text(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_partners_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_partners'))
    )
    op.create_index(op.f('ix_partners_status'), 'partners', ['status'], unique=False)
    op.create_index(op.f('ix_partners_store_id'), 'partners', ['store_id'], unique=False)
    op.create_table('payment_configurations',
    sa.Column('store_id', sa.Uuid(), nullable=True),
    sa.Column('provider', sa.String(length=50), nullable=False),
    sa.Column('bank_name', sa.String(length=120), nullable=False),
    sa.Column('bank_bin', sa.String(length=20), nullable=False),
    sa.Column('account_number', sa.String(length=50), nullable=False),
    sa.Column('account_name', sa.String(length=120), nullable=False),
    sa.Column('webhook_signature_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('last_successful_callback_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('payment_expiry_minutes', sa.Integer(), nullable=False),
    sa.Column('payment_code_prefix', sa.String(length=8), nullable=False),
    sa.Column('transfer_instructions', sa.Text(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_payment_configurations_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_configurations'))
    )
    op.create_index(op.f('ix_payment_configurations_store_id'), 'payment_configurations', ['store_id'], unique=False)
    op.create_table('payment_provider_configurations',
    sa.Column('store_id', sa.Uuid(), nullable=True),
    sa.Column('provider_code', sa.Enum('SIEUTHICODE', 'QUYEN_BANK_VND', 'QUYEN_BANK_USDT', name='paymentprovidercode', native_enum=False), nullable=False),
    sa.Column('display_name', sa.String(length=80), nullable=False),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('is_implemented', sa.Boolean(), nullable=False),
    sa.Column('capabilities', sa.JSON(), nullable=False),
    sa.Column('settings', sa.JSON(), nullable=False),
    sa.Column('credentials_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_payment_provider_configurations_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_provider_configurations')),
    sa.UniqueConstraint('provider_code', name=op.f('uq_payment_provider_configurations_provider_code'))
    )
    op.create_index(op.f('ix_payment_provider_configurations_store_id'), 'payment_provider_configurations', ['store_id'], unique=False)
    op.create_table('supplier_connections',
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('provider_code', sa.String(length=40), nullable=False),
    sa.Column('display_name', sa.String(length=120), nullable=False),
    sa.Column('base_url', sa.String(length=255), nullable=True),
    sa.Column('api_key_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('balance_vnd', sa.BigInteger(), nullable=True),
    sa.Column('balance_checked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('low_balance_vnd', sa.BigInteger(), nullable=True),
    sa.Column('catalog_snapshot', sa.JSON(), nullable=False),
    sa.Column('seen_external_product_ids', sa.JSON(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_supplier_connections_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_connections'))
    )
    op.create_index(op.f('ix_supplier_connections_store_id'), 'supplier_connections', ['store_id'], unique=False)
    op.create_index('ix_supplier_store_code', 'supplier_connections', ['store_id', 'provider_code'], unique=False)
    op.create_table('users',
    sa.Column('telegram_user_id', sa.BigInteger(), nullable=False),
    sa.Column('telegram_chat_id', sa.BigInteger(), nullable=False),
    sa.Column('telegram_username', sa.String(length=255), nullable=True),
    sa.Column('first_name', sa.String(length=255), nullable=True),
    sa.Column('last_name', sa.String(length=255), nullable=True),
    sa.Column('language_code', sa.String(length=10), nullable=False),
    sa.Column('language_selected_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('notification_enabled', sa.Boolean(), nullable=False),
    sa.Column('status', sa.Enum('ACTIVE', 'BLOCKED', 'BOT_BLOCKED', name='userstatus', native_enum=False), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('store_id', sa.Uuid(), nullable=True),
    sa.Column('api_enabled', sa.Boolean(), server_default='0', nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_users_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_users'))
    )
    op.create_index(op.f('ix_users_store_id'), 'users', ['store_id'], unique=False)
    op.create_index(op.f('ix_users_telegram_user_id'), 'users', ['telegram_user_id'], unique=True)
    op.create_table('admin_accounts',
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('username', sa.String(length=64), nullable=False),
    sa.Column('password_hash', sa.String(length=255), nullable=False),
    sa.Column('role', sa.Enum('OWNER', 'PARTNER', 'STAFF', name='adminrole', native_enum=False), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('must_change_password', sa.Boolean(), nullable=False),
    sa.Column('auth_version', sa.Integer(), server_default='0', nullable=False),
    sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('telegram_user_id', sa.BigInteger(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_admin_accounts_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_admin_accounts_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_admin_accounts'))
    )
    op.create_index(op.f('ix_admin_accounts_is_active'), 'admin_accounts', ['is_active'], unique=False)
    op.create_index(op.f('ix_admin_accounts_partner_id'), 'admin_accounts', ['partner_id'], unique=True)
    op.create_index(op.f('ix_admin_accounts_role'), 'admin_accounts', ['role'], unique=False)
    op.create_index(op.f('ix_admin_accounts_store_id'), 'admin_accounts', ['store_id'], unique=False)
    op.create_index(op.f('ix_admin_accounts_username'), 'admin_accounts', ['username'], unique=True)
    op.create_table('bot_instances',
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('display_name', sa.String(length=120), nullable=False),
    sa.Column('language', sa.String(length=8), server_default='auto', nullable=False),
    sa.Column('telegram_bot_id', sa.BigInteger(), nullable=True),
    sa.Column('telegram_username', sa.String(length=64), nullable=True),
    sa.Column('token_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('webhook_secret_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('last_runtime_heartbeat_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('approval_status', sa.Enum('PENDING', 'APPROVED', 'REJECTED', name='botapprovalstatus', native_enum=False), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_bot_instances_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_bot_instances_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bot_instances')),
    sa.UniqueConstraint('telegram_bot_id', name=op.f('uq_bot_instances_telegram_bot_id'))
    )
    op.create_index(op.f('ix_bot_instances_approval_status'), 'bot_instances', ['approval_status'], unique=False)
    op.create_index(op.f('ix_bot_instances_is_default'), 'bot_instances', ['is_default'], unique=False)
    op.create_index(op.f('ix_bot_instances_partner_id'), 'bot_instances', ['partner_id'], unique=False)
    op.create_index(op.f('ix_bot_instances_store_id'), 'bot_instances', ['store_id'], unique=False)
    op.create_table('categories',
    sa.Column('store_id', sa.Uuid(), nullable=True),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('name_en', sa.String(length=255), server_default='', nullable=False),
    sa.Column('icon_emoji', sa.String(length=32), nullable=True),
    sa.Column('custom_emoji_id', sa.String(length=32), nullable=True),
    sa.Column('image_data', sa.LargeBinary(), nullable=True),
    sa.Column('image_mime', sa.String(length=40), nullable=True),
    sa.Column('web_image_data', sa.LargeBinary(), nullable=True),
    sa.Column('web_image_mime', sa.String(length=40), nullable=True),
    sa.Column('slug', sa.String(length=255), nullable=False),
    sa.Column('sort_order', sa.Integer(), nullable=False),
    sa.Column('is_active', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_categories_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_categories_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_categories'))
    )
    op.create_index(op.f('ix_categories_partner_id'), 'categories', ['partner_id'], unique=False)
    op.create_index(op.f('ix_categories_slug'), 'categories', ['slug'], unique=True)
    op.create_index(op.f('ix_categories_store_id'), 'categories', ['store_id'], unique=False)
    op.create_table('payment_accounts',
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('provider_code', sa.String(length=40), nullable=False),
    sa.Column('display_name', sa.String(length=120), nullable=False),
    sa.Column('currency', sa.Enum('VND', 'USDT', name='paymentaccountcurrency', native_enum=False), nullable=False),
    sa.Column('bank_name', sa.String(length=120), nullable=False),
    sa.Column('account_number', sa.String(length=80), nullable=False),
    sa.Column('account_name', sa.String(length=120), nullable=False),
    sa.Column('wallet_address', sa.String(length=255), nullable=False),
    sa.Column('credentials_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('priority', sa.Integer(), nullable=False),
    sa.Column('poll_interval_seconds', sa.Integer(), nullable=False),
    sa.Column('last_cursor', sa.String(length=255), nullable=True),
    sa.Column('last_polled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.String(length=500), nullable=True),
    sa.Column('usdt_rate_vnd', sa.BigInteger(), nullable=True),
    sa.Column('usdt_config', sa.JSON(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_payment_accounts_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_payment_accounts_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_accounts'))
    )
    op.create_index(op.f('ix_payment_accounts_currency'), 'payment_accounts', ['currency'], unique=False)
    op.create_index(op.f('ix_payment_accounts_is_enabled'), 'payment_accounts', ['is_enabled'], unique=False)
    op.create_index(op.f('ix_payment_accounts_partner_id'), 'payment_accounts', ['partner_id'], unique=False)
    op.create_index(op.f('ix_payment_accounts_provider_code'), 'payment_accounts', ['provider_code'], unique=False)
    op.create_index(op.f('ix_payment_accounts_store_id'), 'payment_accounts', ['store_id'], unique=False)
    op.create_table('wallets',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('balance_vnd', sa.BigInteger(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_wallets_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_wallets_user_id_users'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_wallets')),
    sa.UniqueConstraint('user_id', 'partner_id', name='uq_wallets_user_partner')
    )
    op.create_index(op.f('ix_wallets_partner_id'), 'wallets', ['partner_id'], unique=False)
    op.create_index(op.f('ix_wallets_user_id'), 'wallets', ['user_id'], unique=False)
    op.create_table('admin_notifications',
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('bot_instance_id', sa.Uuid(), nullable=True),
    sa.Column('category', sa.String(length=40), nullable=False),
    sa.Column('title', sa.String(length=180), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('severity', sa.String(length=20), nullable=False),
    sa.Column('entity_type', sa.String(length=80), nullable=True),
    sa.Column('entity_id', sa.Uuid(), nullable=True),
    sa.Column('is_read', sa.Boolean(), nullable=False),
    sa.Column('telegram_pending', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_admin_notifications_bot_instance_id_bot_instances'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_admin_notifications_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_admin_notifications'))
    )
    op.create_index(op.f('ix_admin_notifications_bot_instance_id'), 'admin_notifications', ['bot_instance_id'], unique=False)
    op.create_index(op.f('ix_admin_notifications_category'), 'admin_notifications', ['category'], unique=False)
    op.create_index(op.f('ix_admin_notifications_is_read'), 'admin_notifications', ['is_read'], unique=False)
    op.create_index(op.f('ix_admin_notifications_severity'), 'admin_notifications', ['severity'], unique=False)
    op.create_index(op.f('ix_admin_notifications_store_id'), 'admin_notifications', ['store_id'], unique=False)
    op.create_index(op.f('ix_admin_notifications_telegram_pending'), 'admin_notifications', ['telegram_pending'], unique=False)
    op.create_table('bot_configurations',
    sa.Column('shop_name', sa.String(length=120), nullable=False),
    sa.Column('support_username', sa.String(length=64), nullable=True),
    sa.Column('welcome_message', sa.Text(), nullable=False),
    sa.Column('welcome_message_en', sa.Text(), nullable=False),
    sa.Column('profile_description', sa.Text(), nullable=False),
    sa.Column('profile_description_en', sa.Text(), nullable=False),
    sa.Column('profile_short_description', sa.String(length=120), nullable=False),
    sa.Column('profile_short_description_en', sa.String(length=120), nullable=False),
    sa.Column('category_row_layout', sa.String(length=32), server_default='2,3', nullable=False),
    sa.Column('bot_token_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('bot_username', sa.String(length=64), nullable=True),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('customer_notifications_enabled', sa.Boolean(), nullable=False),
    sa.Column('notify_order_expired', sa.Boolean(), nullable=False),
    sa.Column('notify_paid_out_of_stock', sa.Boolean(), nullable=False),
    sa.Column('admin_notify_order', sa.Boolean(), nullable=False),
    sa.Column('admin_notify_payment', sa.Boolean(), nullable=False),
    sa.Column('admin_notify_stock', sa.Boolean(), nullable=False),
    sa.Column('admin_notify_bot', sa.Boolean(), nullable=False),
    sa.Column('admin_notify_system', sa.Boolean(), nullable=False),
    sa.Column('admin_telegram_ids', sa.String(length=500), nullable=False),
    sa.Column('store_id', sa.Uuid(), nullable=True),
    sa.Column('bot_instance_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_bot_configurations_bot_instance_id_bot_instances'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_bot_configurations_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bot_configurations')),
    sa.UniqueConstraint('bot_instance_id', name='uq_bot_configurations_bot_instance_id')
    )
    op.create_index(op.f('ix_bot_configurations_bot_instance_id'), 'bot_configurations', ['bot_instance_id'], unique=False)
    op.create_index(op.f('ix_bot_configurations_store_id'), 'bot_configurations', ['store_id'], unique=False)
    op.create_table('bot_payment_accounts',
    sa.Column('bot_instance_id', sa.Uuid(), nullable=False),
    sa.Column('payment_account_id', sa.Uuid(), nullable=False),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('priority', sa.Integer(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_bot_payment_accounts_bot_instance_id_bot_instances'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['payment_account_id'], ['payment_accounts.id'], name=op.f('fk_bot_payment_accounts_payment_account_id_payment_accounts'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bot_payment_accounts')),
    sa.UniqueConstraint('bot_instance_id', 'payment_account_id', name='uq_bot_payment_account')
    )
    op.create_index(op.f('ix_bot_payment_accounts_bot_instance_id'), 'bot_payment_accounts', ['bot_instance_id'], unique=False)
    op.create_index(op.f('ix_bot_payment_accounts_is_enabled'), 'bot_payment_accounts', ['is_enabled'], unique=False)
    op.create_index(op.f('ix_bot_payment_accounts_payment_account_id'), 'bot_payment_accounts', ['payment_account_id'], unique=False)
    op.create_table('bot_subscribers',
    sa.Column('bot_instance_id', sa.Uuid(), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('telegram_chat_id', sa.BigInteger(), nullable=False),
    sa.Column('notification_enabled', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_bot_subscribers_bot_instance_id_bot_instances'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_bot_subscribers_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bot_subscribers')),
    sa.UniqueConstraint('bot_instance_id', 'user_id', name='uq_bot_subscriber')
    )
    op.create_index(op.f('ix_bot_subscribers_bot_instance_id'), 'bot_subscribers', ['bot_instance_id'], unique=False)
    op.create_index(op.f('ix_bot_subscribers_notification_enabled'), 'bot_subscribers', ['notification_enabled'], unique=False)
    op.create_index(op.f('ix_bot_subscribers_user_id'), 'bot_subscribers', ['user_id'], unique=False)
    op.create_table('customer_api_keys',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('bot_instance_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('key_prefix', sa.String(length=16), nullable=False),
    sa.Column('key_hash', sa.String(length=64), nullable=False),
    sa.Column('created_by', sa.String(length=80), nullable=False),
    sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_customer_api_keys_bot_instance_id_bot_instances'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_customer_api_keys_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_customer_api_keys'))
    )
    op.create_index(op.f('ix_customer_api_keys_bot_instance_id'), 'customer_api_keys', ['bot_instance_id'], unique=False)
    op.create_index(op.f('ix_customer_api_keys_key_hash'), 'customer_api_keys', ['key_hash'], unique=True)
    op.create_index(op.f('ix_customer_api_keys_user_id'), 'customer_api_keys', ['user_id'], unique=False)
    op.create_table('orders',
    sa.Column('store_id', sa.Uuid(), nullable=True),
    sa.Column('bot_instance_id', sa.Uuid(), nullable=True),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('payment_account_id', sa.Uuid(), nullable=True),
    sa.Column('order_code', sa.String(length=32), nullable=False),
    sa.Column('source', sa.Enum('TELEGRAM', 'API', name='ordersource', native_enum=False), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.Enum('PENDING_PAYMENT', 'PAID', 'FULFILLED', 'EXPIRED', 'CANCELLED', 'PAID_OUT_OF_STOCK', name='orderstatus', native_enum=False), nullable=False),
    sa.Column('total_vnd', sa.BigInteger(), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('delivered_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('expiry_notified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_orders_bot_instance_id_bot_instances'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_orders_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['payment_account_id'], ['payment_accounts.id'], name=op.f('fk_orders_payment_account_id_payment_accounts'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_orders_store_id_stores'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_orders_user_id_users'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_orders'))
    )
    op.create_index(op.f('ix_orders_bot_instance_id'), 'orders', ['bot_instance_id'], unique=False)
    op.create_index(op.f('ix_orders_order_code'), 'orders', ['order_code'], unique=True)
    op.create_index(op.f('ix_orders_partner_id'), 'orders', ['partner_id'], unique=False)
    op.create_index(op.f('ix_orders_payment_account_id'), 'orders', ['payment_account_id'], unique=False)
    op.create_index(op.f('ix_orders_store_id'), 'orders', ['store_id'], unique=False)
    op.create_index(op.f('ix_orders_user_id'), 'orders', ['user_id'], unique=False)
    op.create_table('products',
    sa.Column('store_id', sa.Uuid(), nullable=True),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('category_id', sa.Uuid(), nullable=False),
    sa.Column('product_type', sa.Enum('AUTO_STOCK', 'MANUAL_SERVICE', 'API_ACCOUNT', name='producttype', native_enum=False), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('icon_emoji', sa.String(length=32), nullable=True),
    sa.Column('custom_emoji_id', sa.String(length=32), nullable=True),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('name_en', sa.String(length=255), server_default='', nullable=False),
    sa.Column('description_en', sa.Text(), server_default='', nullable=False),
    sa.Column('sort_order', sa.Integer(), nullable=False),
    sa.Column('is_pinned', sa.Boolean(), nullable=False),
    sa.Column('image_data', sa.LargeBinary(), nullable=True),
    sa.Column('image_mime', sa.String(length=40), nullable=True),
    sa.Column('web_image_data', sa.LargeBinary(), nullable=True),
    sa.Column('web_image_mime', sa.String(length=40), nullable=True),
    sa.Column('post_purchase_note', sa.Text(), nullable=False),
    sa.Column('post_purchase_note_en', sa.Text(), server_default='', nullable=False),
    sa.Column('post_purchase_image_data', sa.LargeBinary(), nullable=True),
    sa.Column('post_purchase_image_mime', sa.String(length=40), nullable=True),
    sa.Column('customer_info_prompt', sa.Text(), nullable=True),
    sa.Column('otp_service_id', sa.Integer(), nullable=True),
    sa.Column('assigned_staff_id', sa.Uuid(), nullable=True),
    sa.Column('first_published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('price_vnd', sa.BigInteger(), nullable=False),
    sa.Column('cost_price_vnd', sa.BigInteger(), nullable=False),
    sa.Column('profit_share_basis_points', sa.Integer(), nullable=True),
    sa.Column('status', sa.Enum('DRAFT', 'ACTIVE', 'HIDDEN', 'ARCHIVED', name='productstatus', native_enum=False), nullable=False),
    sa.Column('warranty_days', sa.Integer(), nullable=False),
    sa.Column('duration_days', sa.Integer(), nullable=True),
    sa.Column('renewable', sa.Boolean(), nullable=False),
    sa.Column('processing_time_text', sa.String(length=255), nullable=True),
    sa.Column('is_available', sa.Boolean(), nullable=False),
    sa.Column('show_on_shop_home', sa.Boolean(), nullable=False),
    sa.Column('show_stock_stats', sa.Boolean(), nullable=False),
    sa.Column('external_account_url_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.CheckConstraint('cost_price_vnd >= 0', name=op.f('ck_products_cost_price_vnd_non_negative')),
    sa.CheckConstraint('price_vnd >= 0', name=op.f('ck_products_price_vnd_non_negative')),
    sa.CheckConstraint('warranty_days >= 0', name=op.f('ck_products_warranty_days_non_negative')),
    sa.ForeignKeyConstraint(['assigned_staff_id'], ['admin_accounts.id'], name=op.f('fk_products_assigned_staff_id_admin_accounts'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['category_id'], ['categories.id'], name=op.f('fk_products_category_id_categories'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_products_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_products_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_products'))
    )
    op.create_index(op.f('ix_products_assigned_staff_id'), 'products', ['assigned_staff_id'], unique=False)
    op.create_index(op.f('ix_products_is_available'), 'products', ['is_available'], unique=False)
    op.create_index(op.f('ix_products_partner_id'), 'products', ['partner_id'], unique=False)
    op.create_index(op.f('ix_products_show_on_shop_home'), 'products', ['show_on_shop_home'], unique=False)
    op.create_index(op.f('ix_products_store_id'), 'products', ['store_id'], unique=False)
    op.create_table('staff_bot_access',
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('bot_instance_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['account_id'], ['admin_accounts.id'], name=op.f('fk_staff_bot_access_account_id_admin_accounts'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_staff_bot_access_bot_instance_id_bot_instances'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staff_bot_access')),
    sa.UniqueConstraint('account_id', 'bot_instance_id', name='uq_staff_bot_access')
    )
    op.create_index(op.f('ix_staff_bot_access_account_id'), 'staff_bot_access', ['account_id'], unique=False)
    op.create_index(op.f('ix_staff_bot_access_bot_instance_id'), 'staff_bot_access', ['bot_instance_id'], unique=False)
    op.create_table('api_order_requests',
    sa.Column('api_key_id', sa.Uuid(), nullable=False),
    sa.Column('client_ref', sa.String(length=64), nullable=False),
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['api_key_id'], ['customer_api_keys.id'], name=op.f('fk_api_order_requests_api_key_id_customer_api_keys'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_api_order_requests_order_id_orders'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_api_order_requests')),
    sa.UniqueConstraint('api_key_id', 'client_ref', name='uq_api_order_ref')
    )
    op.create_index(op.f('ix_api_order_requests_api_key_id'), 'api_order_requests', ['api_key_id'], unique=False)
    op.create_index(op.f('ix_api_order_requests_order_id'), 'api_order_requests', ['order_id'], unique=False)
    op.create_table('inventory_items',
    sa.Column('product_id', sa.Uuid(), nullable=False),
    sa.Column('encrypted_payload', sa.LargeBinary(), nullable=False),
    sa.Column('status', sa.Enum('AVAILABLE', 'RESERVED', 'SOLD', 'DISABLED', name='inventorystatus', native_enum=False), nullable=False),
    sa.Column('cost_vnd', sa.BigInteger(), nullable=True),
    sa.Column('reserved_order_id', sa.Uuid(), nullable=True),
    sa.Column('sold_order_id', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], name=op.f('fk_inventory_items_product_id_products'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['reserved_order_id'], ['orders.id'], name=op.f('fk_inventory_items_reserved_order_id_orders'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['sold_order_id'], ['orders.id'], name=op.f('fk_inventory_items_sold_order_id_orders'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_inventory_items'))
    )
    op.create_index(op.f('ix_inventory_items_product_id'), 'inventory_items', ['product_id'], unique=False)
    op.create_index(op.f('ix_inventory_items_reserved_order_id'), 'inventory_items', ['reserved_order_id'], unique=False)
    op.create_index(op.f('ix_inventory_items_sold_order_id'), 'inventory_items', ['sold_order_id'], unique=False)
    op.create_index(op.f('ix_inventory_items_status'), 'inventory_items', ['status'], unique=False)
    op.create_table('notification_campaigns',
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('bot_instance_id', sa.Uuid(), nullable=True),
    sa.Column('product_id', sa.Uuid(), nullable=True),
    sa.Column('audience', sa.Enum('ALL', 'BUYERS', 'USER', name='notificationaudience', native_enum=False), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('created_by', sa.String(length=120), nullable=False),
    sa.Column('status', sa.Enum('QUEUED', 'SENDING', 'COMPLETED', 'PARTIAL', 'FAILED', name='notificationcampaignstatus', native_enum=False), nullable=False),
    sa.Column('target_count', sa.Integer(), nullable=False),
    sa.Column('sent_count', sa.Integer(), nullable=False),
    sa.Column('failed_count', sa.Integer(), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['bot_instance_id'], ['bot_instances.id'], name=op.f('fk_notification_campaigns_bot_instance_id_bot_instances'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], name=op.f('fk_notification_campaigns_product_id_products'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_notification_campaigns_store_id_stores'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_notification_campaigns'))
    )
    op.create_index(op.f('ix_notification_campaigns_audience'), 'notification_campaigns', ['audience'], unique=False)
    op.create_index(op.f('ix_notification_campaigns_bot_instance_id'), 'notification_campaigns', ['bot_instance_id'], unique=False)
    op.create_index(op.f('ix_notification_campaigns_product_id'), 'notification_campaigns', ['product_id'], unique=False)
    op.create_index(op.f('ix_notification_campaigns_status'), 'notification_campaigns', ['status'], unique=False)
    op.create_index(op.f('ix_notification_campaigns_store_id'), 'notification_campaigns', ['store_id'], unique=False)
    op.create_table('order_items',
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('product_id', sa.Uuid(), nullable=False),
    sa.Column('product_name_snapshot', sa.String(length=255), nullable=False),
    sa.Column('unit_price_vnd', sa.BigInteger(), nullable=False),
    sa.Column('cost_price_vnd_snapshot', sa.BigInteger(), nullable=False),
    sa.Column('profit_share_basis_points_snapshot', sa.Integer(), nullable=False),
    sa.Column('quantity', sa.Integer(), nullable=False),
    sa.Column('warranty_days_snapshot', sa.Integer(), nullable=False),
    sa.Column('post_purchase_note_snapshot', sa.Text(), nullable=False),
    sa.Column('expiry_reminder_sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('expiry_notice_sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_order_items_order_id_orders'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], name=op.f('fk_order_items_product_id_products'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_order_items'))
    )
    op.create_index(op.f('ix_order_items_order_id'), 'order_items', ['order_id'], unique=False)
    op.create_table('payment_attempts',
    sa.Column('payment_account_id', sa.Uuid(), nullable=True),
    sa.Column('partner_id', sa.Uuid(), nullable=True),
    sa.Column('kind', sa.Enum('ORDER', 'WALLET_TOPUP', name='paymentkind', native_enum=False), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('order_id', sa.Uuid(), nullable=True),
    sa.Column('payment_code', sa.String(length=32), nullable=False),
    sa.Column('expected_vnd', sa.BigInteger(), nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'PAID', 'EXPIRED', 'REVIEW', 'CANCELLED', name='paymentstatus', native_enum=False), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('expected_usdt_e4', sa.BigInteger(), nullable=True),
    sa.Column('usdt_rate_vnd', sa.BigInteger(), nullable=True),
    sa.Column('usdt_method', sa.String(length=20), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_payment_attempts_order_id_orders'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['partner_id'], ['partners.id'], name=op.f('fk_payment_attempts_partner_id_partners'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['payment_account_id'], ['payment_accounts.id'], name=op.f('fk_payment_attempts_payment_account_id_payment_accounts'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_payment_attempts_user_id_users'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_attempts'))
    )
    op.create_index(op.f('ix_payment_attempts_expires_at'), 'payment_attempts', ['expires_at'], unique=False)
    op.create_index(op.f('ix_payment_attempts_kind'), 'payment_attempts', ['kind'], unique=False)
    op.create_index(op.f('ix_payment_attempts_order_id'), 'payment_attempts', ['order_id'], unique=False)
    op.create_index(op.f('ix_payment_attempts_partner_id'), 'payment_attempts', ['partner_id'], unique=False)
    op.create_index(op.f('ix_payment_attempts_payment_account_id'), 'payment_attempts', ['payment_account_id'], unique=False)
    op.create_index(op.f('ix_payment_attempts_payment_code'), 'payment_attempts', ['payment_code'], unique=True)
    op.create_index(op.f('ix_payment_attempts_status'), 'payment_attempts', ['status'], unique=False)
    op.create_index(op.f('ix_payment_attempts_user_id'), 'payment_attempts', ['user_id'], unique=False)
    op.create_table('price_match_marks',
    sa.Column('product_id', sa.Uuid(), nullable=False),
    sa.Column('supplier_id', sa.Uuid(), nullable=False),
    sa.Column('external_product_id', sa.String(length=255), nullable=False),
    sa.Column('verdict', sa.String(length=8), nullable=False),
    sa.Column('actor', sa.String(length=64), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], name=op.f('fk_price_match_marks_product_id_products'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['supplier_id'], ['supplier_connections.id'], name=op.f('fk_price_match_marks_supplier_id_supplier_connections'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_price_match_marks')),
    sa.UniqueConstraint('product_id', 'supplier_id', 'external_product_id', name='uq_price_match_mark')
    )
    op.create_index(op.f('ix_price_match_marks_product_id'), 'price_match_marks', ['product_id'], unique=False)
    op.create_table('service_work_orders',
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.Enum('WAITING_PAYMENT', 'READY', 'FETCHING', 'SUBMITTED', 'SENDING', 'SENT', 'FAILED', 'REVIEW', 'CANCELLED', name='serviceworkstatus', native_enum=False), nullable=False),
    sa.Column('info_requested_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('customer_info', sa.Text(), nullable=True),
    sa.Column('admin_notified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('otp_order_id', sa.String(length=64), nullable=True),
    sa.Column('otp_phone', sa.String(length=20), nullable=True),
    sa.Column('otp_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('result_encrypted', sa.LargeBinary(), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('last_error', sa.String(length=500), nullable=True),
    sa.Column('telegram_message_id', sa.Integer(), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_service_work_orders_order_id_orders'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_service_work_orders'))
    )
    op.create_index(op.f('ix_service_work_orders_order_id'), 'service_work_orders', ['order_id'], unique=True)
    op.create_index(op.f('ix_service_work_orders_status'), 'service_work_orders', ['status'], unique=False)
    op.create_table('supplier_products',
    sa.Column('supplier_id', sa.Uuid(), nullable=False),
    sa.Column('product_id', sa.Uuid(), nullable=True),
    sa.Column('external_product_id', sa.String(length=255), nullable=False),
    sa.Column('external_name', sa.String(length=255), nullable=False),
    sa.Column('supplier_price_vnd', sa.BigInteger(), nullable=False),
    sa.Column('supplier_stock', sa.Integer(), nullable=False),
    sa.Column('pricing_mode', sa.Enum('MANUAL', 'FIXED', name='supplierpricingmode', native_enum=False), nullable=False),
    sa.Column('markup_value', sa.BigInteger(), nullable=False),
    sa.Column('priority', sa.Integer(), server_default='0', nullable=False),
    sa.Column('notify_on_restock', sa.Boolean(), nullable=False),
    sa.Column('last_restock_notified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('is_enabled', sa.Boolean(), nullable=False),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], name=op.f('fk_supplier_products_product_id_products'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['supplier_id'], ['supplier_connections.id'], name=op.f('fk_supplier_products_supplier_id_supplier_connections'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_products')),
    sa.UniqueConstraint('supplier_id', 'external_product_id', name='uq_supplier_product_external')
    )
    op.create_index('ix_supplier_product_local', 'supplier_products', ['product_id'], unique=False)
    op.create_index(op.f('ix_supplier_products_supplier_id'), 'supplier_products', ['supplier_id'], unique=False)
    op.create_table('deliveries',
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('inventory_item_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'SENDING', 'SENT', 'FAILED', 'REVIEW', name='deliverystatus', native_enum=False), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('last_error', sa.String(length=500), nullable=True),
    sa.Column('telegram_message_id', sa.Integer(), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['inventory_item_id'], ['inventory_items.id'], name=op.f('fk_deliveries_inventory_item_id_inventory_items'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_deliveries_order_id_orders'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_deliveries')),
    sa.UniqueConstraint('inventory_item_id', name=op.f('uq_deliveries_inventory_item_id'))
    )
    op.create_index(op.f('ix_deliveries_order_id'), 'deliveries', ['order_id'], unique=True)
    op.create_index(op.f('ix_deliveries_status'), 'deliveries', ['status'], unique=False)
    op.create_table('notification_deliveries',
    sa.Column('campaign_id', sa.Uuid(), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'SENDING', 'SENT', 'FAILED', 'SKIPPED', name='notificationdeliverystatus', native_enum=False), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('telegram_message_id', sa.BigInteger(), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.String(length=500), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['campaign_id'], ['notification_campaigns.id'], name=op.f('fk_notification_deliveries_campaign_id_notification_campaigns'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_notification_deliveries_user_id_users'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_notification_deliveries')),
    sa.UniqueConstraint('campaign_id', 'user_id', name='uq_notification_delivery_campaign_user')
    )
    op.create_index(op.f('ix_notification_deliveries_campaign_id'), 'notification_deliveries', ['campaign_id'], unique=False)
    op.create_index(op.f('ix_notification_deliveries_status'), 'notification_deliveries', ['status'], unique=False)
    op.create_index(op.f('ix_notification_deliveries_user_id'), 'notification_deliveries', ['user_id'], unique=False)
    op.create_table('payment_events',
    sa.Column('payment_account_id', sa.Uuid(), nullable=True),
    sa.Column('provider', sa.String(length=50), nullable=False),
    sa.Column('provider_transaction_id', sa.String(length=255), nullable=False),
    sa.Column('direction', sa.String(length=10), nullable=False),
    sa.Column('amount_vnd', sa.BigInteger(), nullable=False),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('match_status', sa.Enum('MATCHED', 'UNMATCHED', 'AMOUNT_MISMATCH', 'EXPIRED', 'IGNORED', name='paymentmatchstatus', native_enum=False), nullable=False),
    sa.Column('payment_attempt_id', sa.Uuid(), nullable=True),
    sa.Column('raw_payload_encrypted', sa.LargeBinary(), nullable=False),
    sa.Column('amount_usdt_e4', sa.BigInteger(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['payment_account_id'], ['payment_accounts.id'], name=op.f('fk_payment_events_payment_account_id_payment_accounts'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['payment_attempt_id'], ['payment_attempts.id'], name=op.f('fk_payment_events_payment_attempt_id_payment_attempts'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_events')),
    sa.UniqueConstraint('provider', 'payment_account_id', 'provider_transaction_id', name='uq_payment_event_source_transaction')
    )
    op.create_index(op.f('ix_payment_events_match_status'), 'payment_events', ['match_status'], unique=False)
    op.create_index(op.f('ix_payment_events_payment_account_id'), 'payment_events', ['payment_account_id'], unique=False)
    op.create_index(op.f('ix_payment_events_payment_attempt_id'), 'payment_events', ['payment_attempt_id'], unique=False)
    op.create_index(op.f('ix_payment_events_provider_transaction_id'), 'payment_events', ['provider_transaction_id'], unique=False)
    op.create_table('supplier_orders',
    sa.Column('supplier_id', sa.Uuid(), nullable=False),
    sa.Column('supplier_product_id', sa.Uuid(), nullable=False),
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'CALLING', 'COMPLETED', 'REVIEW', 'OUT_OF_STOCK', name='supplierorderstatus', native_enum=False), nullable=False),
    sa.Column('shop_order_id', sa.String(length=32), nullable=False),
    sa.Column('supplier_order_code', sa.String(length=64), nullable=True),
    sa.Column('actual_cost_vnd', sa.BigInteger(), nullable=True),
    sa.Column('call_started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.String(length=500), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_supplier_orders_order_id_orders'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['supplier_id'], ['supplier_connections.id'], name=op.f('fk_supplier_orders_supplier_id_supplier_connections'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['supplier_product_id'], ['supplier_products.id'], name=op.f('fk_supplier_orders_supplier_product_id_supplier_products'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_orders')),
    sa.UniqueConstraint('order_id', name='uq_supplier_order_local'),
    sa.UniqueConstraint('shop_order_id', name=op.f('uq_supplier_orders_shop_order_id'))
    )
    op.create_index(op.f('ix_supplier_orders_status'), 'supplier_orders', ['status'], unique=False)
    op.create_index(op.f('ix_supplier_orders_supplier_id'), 'supplier_orders', ['supplier_id'], unique=False)
    op.create_index(op.f('ix_supplier_orders_supplier_product_id'), 'supplier_orders', ['supplier_product_id'], unique=False)
    op.create_table('wallet_ledger',
    sa.Column('wallet_id', sa.Uuid(), nullable=False),
    sa.Column('entry_type', sa.Enum('TOPUP', 'PURCHASE', 'REFUND', 'ADJUSTMENT', name='ledgerentrytype', native_enum=False), nullable=False),
    sa.Column('amount_vnd', sa.BigInteger(), nullable=False),
    sa.Column('balance_after_vnd', sa.BigInteger(), nullable=False),
    sa.Column('idempotency_key', sa.String(length=255), nullable=False),
    sa.Column('reason', sa.String(length=500), nullable=False),
    sa.Column('payment_attempt_id', sa.Uuid(), nullable=True),
    sa.Column('order_id', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_wallet_ledger_order_id_orders'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['payment_attempt_id'], ['payment_attempts.id'], name=op.f('fk_wallet_ledger_payment_attempt_id_payment_attempts'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['wallet_id'], ['wallets.id'], name=op.f('fk_wallet_ledger_wallet_id_wallets'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_wallet_ledger'))
    )
    op.create_index(op.f('ix_wallet_ledger_entry_type'), 'wallet_ledger', ['entry_type'], unique=False)
    op.create_index(op.f('ix_wallet_ledger_idempotency_key'), 'wallet_ledger', ['idempotency_key'], unique=True)
    op.create_index(op.f('ix_wallet_ledger_wallet_id'), 'wallet_ledger', ['wallet_id'], unique=False)
    op.create_table('warranty_coverages',
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('order_item_id', sa.Uuid(), nullable=False),
    sa.Column('current_inventory_item_id', sa.Uuid(), nullable=False),
    sa.Column('original_inventory_item_id', sa.Uuid(), nullable=False),
    sa.Column('warranty_started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('warranty_expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('refunded_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['current_inventory_item_id'], ['inventory_items.id'], name=op.f('fk_warranty_coverages_current_inventory_item_id_inventory_items'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_warranty_coverages_order_id_orders'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['order_item_id'], ['order_items.id'], name=op.f('fk_warranty_coverages_order_item_id_order_items'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['original_inventory_item_id'], ['inventory_items.id'], name=op.f('fk_warranty_coverages_original_inventory_item_id_inventory_items'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_warranty_coverages')),
    sa.UniqueConstraint('original_inventory_item_id', name='uq_warranty_coverage_original_inventory')
    )
    op.create_index(op.f('ix_warranty_coverages_order_id'), 'warranty_coverages', ['order_id'], unique=False)
    op.create_table('warranty_claims',
    sa.Column('coverage_id', sa.Uuid(), nullable=False),
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.Enum('OPEN', 'NEED_INFO', 'WAITING_STOCK', 'REPLACEMENT_PENDING', 'REPLACEMENT_SENDING', 'REPLACEMENT_REVIEW', 'REPLACED', 'REFUND_PENDING', 'REFUNDED', 'REJECTED', name='warrantystatus', native_enum=False), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('resolution_note', sa.Text(), nullable=True),
    sa.Column('replacement_mode', sa.Enum('RESTART', 'CONTINUE', name='replacementwarrantymode', native_enum=False), nullable=True),
    sa.Column('old_inventory_item_id', sa.Uuid(), nullable=False),
    sa.Column('replacement_inventory_item_id', sa.Uuid(), nullable=True),
    sa.Column('replacement_attempts', sa.Integer(), nullable=False),
    sa.Column('replacement_sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['coverage_id'], ['warranty_coverages.id'], name=op.f('fk_warranty_claims_coverage_id_warranty_coverages'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['old_inventory_item_id'], ['inventory_items.id'], name=op.f('fk_warranty_claims_old_inventory_item_id_inventory_items'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_warranty_claims_order_id_orders'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['replacement_inventory_item_id'], ['inventory_items.id'], name=op.f('fk_warranty_claims_replacement_inventory_item_id_inventory_items'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_warranty_claims'))
    )
    op.create_index(op.f('ix_warranty_claims_coverage_id'), 'warranty_claims', ['coverage_id'], unique=False)
    op.create_index(op.f('ix_warranty_claims_order_id'), 'warranty_claims', ['order_id'], unique=False)
    op.create_index(op.f('ix_warranty_claims_status'), 'warranty_claims', ['status'], unique=False)
    op.create_table('warranty_attachments',
    sa.Column('claim_id', sa.Uuid(), nullable=False),
    sa.Column('kind', sa.Enum('CUSTOMER_EVIDENCE', 'REFUND_RECEIPT', 'REFUND_QR', name='warrantyattachmentkind', native_enum=False), nullable=False),
    sa.Column('filename', sa.String(length=255), nullable=False),
    sa.Column('mime_type', sa.String(length=40), nullable=False),
    sa.Column('content_encrypted', sa.LargeBinary(), nullable=False),
    sa.Column('uploaded_by', sa.String(length=120), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['claim_id'], ['warranty_claims.id'], name=op.f('fk_warranty_attachments_claim_id_warranty_claims'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_warranty_attachments'))
    )
    op.create_index(op.f('ix_warranty_attachments_claim_id'), 'warranty_attachments', ['claim_id'], unique=False)
    op.create_index(op.f('ix_warranty_attachments_kind'), 'warranty_attachments', ['kind'], unique=False)
    op.create_table('warranty_refunds',
    sa.Column('claim_id', sa.Uuid(), nullable=False),
    sa.Column('order_id', sa.Uuid(), nullable=False),
    sa.Column('amount_vnd', sa.BigInteger(), nullable=False),
    sa.Column('bank_details_encrypted', sa.LargeBinary(), nullable=False),
    sa.Column('bank_account_last4', sa.String(length=4), nullable=False),
    sa.Column('transfer_reference', sa.String(length=120), nullable=True),
    sa.Column('transferred_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['claim_id'], ['warranty_claims.id'], name=op.f('fk_warranty_refunds_claim_id_warranty_claims'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_warranty_refunds_order_id_orders'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_warranty_refunds')),
    sa.UniqueConstraint('claim_id', name='uq_warranty_refund_claim')
    )
    op.create_index(op.f('ix_warranty_refunds_order_id'), 'warranty_refunds', ['order_id'], unique=False)
    seed_defaults()


def seed_defaults() -> None:
    """Dữ liệu tối thiểu: một cửa hàng, bot chính và các cổng thanh toán (đang tắt)."""
    store_id = uuid.uuid4()
    op.bulk_insert(
        sa.table("stores", sa.column("id", sa.Uuid()), sa.column("name"), sa.column("slug"),
                 sa.column("is_active", sa.Boolean()), sa.column("api_self_serve", sa.Boolean())),
        [{"id": store_id, "name": "Telegram Store", "slug": "default", "is_active": True,
          "api_self_serve": False}],
    )
    op.bulk_insert(
        sa.table("bot_instances", sa.column("id", sa.Uuid()), sa.column("store_id", sa.Uuid()),
                 sa.column("display_name"), sa.column("is_default", sa.Boolean()),
                 sa.column("is_enabled", sa.Boolean()), sa.column("approval_status"),
                 sa.column("language")),
        [{"id": uuid.uuid4(), "store_id": store_id, "display_name": "Telegram Store",
          "is_default": True, "is_enabled": True, "approval_status": "APPROVED",
          "language": "auto"}],
    )
    providers = [
        ("SIEUTHICODE", "Siêu Thị Code", True, {"vnd": True, "usdt": False}),
        ("QUYEN_BANK_VND", "Quyến Bank - VND", False, {"vnd": True, "usdt": False}),
        ("QUYEN_BANK_USDT", "Quyến Bank - USDT", False, {"vnd": False, "usdt": True}),
    ]
    op.bulk_insert(
        sa.table("payment_provider_configurations", sa.column("id", sa.Uuid()),
                 sa.column("store_id", sa.Uuid()), sa.column("provider_code"),
                 sa.column("display_name"), sa.column("is_enabled", sa.Boolean()),
                 sa.column("is_implemented", sa.Boolean()), sa.column("capabilities", sa.JSON()),
                 sa.column("settings", sa.JSON())),
        [{"id": uuid.uuid4(), "store_id": store_id, "provider_code": code, "display_name": name,
          "is_enabled": False, "is_implemented": ready, "capabilities": caps, "settings": {}}
         for code, name, ready, caps in providers],
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_warranty_refunds_order_id'), table_name='warranty_refunds')
    op.drop_table('warranty_refunds')
    op.drop_index(op.f('ix_warranty_attachments_kind'), table_name='warranty_attachments')
    op.drop_index(op.f('ix_warranty_attachments_claim_id'), table_name='warranty_attachments')
    op.drop_table('warranty_attachments')
    op.drop_index(op.f('ix_warranty_claims_status'), table_name='warranty_claims')
    op.drop_index(op.f('ix_warranty_claims_order_id'), table_name='warranty_claims')
    op.drop_index(op.f('ix_warranty_claims_coverage_id'), table_name='warranty_claims')
    op.drop_table('warranty_claims')
    op.drop_index(op.f('ix_warranty_coverages_order_id'), table_name='warranty_coverages')
    op.drop_table('warranty_coverages')
    op.drop_index(op.f('ix_wallet_ledger_wallet_id'), table_name='wallet_ledger')
    op.drop_index(op.f('ix_wallet_ledger_idempotency_key'), table_name='wallet_ledger')
    op.drop_index(op.f('ix_wallet_ledger_entry_type'), table_name='wallet_ledger')
    op.drop_table('wallet_ledger')
    op.drop_index(op.f('ix_supplier_orders_supplier_product_id'), table_name='supplier_orders')
    op.drop_index(op.f('ix_supplier_orders_supplier_id'), table_name='supplier_orders')
    op.drop_index(op.f('ix_supplier_orders_status'), table_name='supplier_orders')
    op.drop_table('supplier_orders')
    op.drop_index(op.f('ix_payment_events_provider_transaction_id'), table_name='payment_events')
    op.drop_index(op.f('ix_payment_events_payment_attempt_id'), table_name='payment_events')
    op.drop_index(op.f('ix_payment_events_payment_account_id'), table_name='payment_events')
    op.drop_index(op.f('ix_payment_events_match_status'), table_name='payment_events')
    op.drop_table('payment_events')
    op.drop_index(op.f('ix_notification_deliveries_user_id'), table_name='notification_deliveries')
    op.drop_index(op.f('ix_notification_deliveries_status'), table_name='notification_deliveries')
    op.drop_index(op.f('ix_notification_deliveries_campaign_id'), table_name='notification_deliveries')
    op.drop_table('notification_deliveries')
    op.drop_index(op.f('ix_deliveries_status'), table_name='deliveries')
    op.drop_index(op.f('ix_deliveries_order_id'), table_name='deliveries')
    op.drop_table('deliveries')
    op.drop_index(op.f('ix_supplier_products_supplier_id'), table_name='supplier_products')
    op.drop_index('ix_supplier_product_local', table_name='supplier_products')
    op.drop_table('supplier_products')
    op.drop_index(op.f('ix_service_work_orders_status'), table_name='service_work_orders')
    op.drop_index(op.f('ix_service_work_orders_order_id'), table_name='service_work_orders')
    op.drop_table('service_work_orders')
    op.drop_index(op.f('ix_price_match_marks_product_id'), table_name='price_match_marks')
    op.drop_table('price_match_marks')
    op.drop_index(op.f('ix_payment_attempts_user_id'), table_name='payment_attempts')
    op.drop_index(op.f('ix_payment_attempts_status'), table_name='payment_attempts')
    op.drop_index(op.f('ix_payment_attempts_payment_code'), table_name='payment_attempts')
    op.drop_index(op.f('ix_payment_attempts_payment_account_id'), table_name='payment_attempts')
    op.drop_index(op.f('ix_payment_attempts_partner_id'), table_name='payment_attempts')
    op.drop_index(op.f('ix_payment_attempts_order_id'), table_name='payment_attempts')
    op.drop_index(op.f('ix_payment_attempts_kind'), table_name='payment_attempts')
    op.drop_index(op.f('ix_payment_attempts_expires_at'), table_name='payment_attempts')
    op.drop_table('payment_attempts')
    op.drop_index(op.f('ix_order_items_order_id'), table_name='order_items')
    op.drop_table('order_items')
    op.drop_index(op.f('ix_notification_campaigns_store_id'), table_name='notification_campaigns')
    op.drop_index(op.f('ix_notification_campaigns_status'), table_name='notification_campaigns')
    op.drop_index(op.f('ix_notification_campaigns_product_id'), table_name='notification_campaigns')
    op.drop_index(op.f('ix_notification_campaigns_bot_instance_id'), table_name='notification_campaigns')
    op.drop_index(op.f('ix_notification_campaigns_audience'), table_name='notification_campaigns')
    op.drop_table('notification_campaigns')
    op.drop_index(op.f('ix_inventory_items_status'), table_name='inventory_items')
    op.drop_index(op.f('ix_inventory_items_sold_order_id'), table_name='inventory_items')
    op.drop_index(op.f('ix_inventory_items_reserved_order_id'), table_name='inventory_items')
    op.drop_index(op.f('ix_inventory_items_product_id'), table_name='inventory_items')
    op.drop_table('inventory_items')
    op.drop_index(op.f('ix_api_order_requests_order_id'), table_name='api_order_requests')
    op.drop_index(op.f('ix_api_order_requests_api_key_id'), table_name='api_order_requests')
    op.drop_table('api_order_requests')
    op.drop_index(op.f('ix_staff_bot_access_bot_instance_id'), table_name='staff_bot_access')
    op.drop_index(op.f('ix_staff_bot_access_account_id'), table_name='staff_bot_access')
    op.drop_table('staff_bot_access')
    op.drop_index(op.f('ix_products_store_id'), table_name='products')
    op.drop_index(op.f('ix_products_show_on_shop_home'), table_name='products')
    op.drop_index(op.f('ix_products_partner_id'), table_name='products')
    op.drop_index(op.f('ix_products_is_available'), table_name='products')
    op.drop_index(op.f('ix_products_assigned_staff_id'), table_name='products')
    op.drop_table('products')
    op.drop_index(op.f('ix_orders_user_id'), table_name='orders')
    op.drop_index(op.f('ix_orders_store_id'), table_name='orders')
    op.drop_index(op.f('ix_orders_payment_account_id'), table_name='orders')
    op.drop_index(op.f('ix_orders_partner_id'), table_name='orders')
    op.drop_index(op.f('ix_orders_order_code'), table_name='orders')
    op.drop_index(op.f('ix_orders_bot_instance_id'), table_name='orders')
    op.drop_table('orders')
    op.drop_index(op.f('ix_customer_api_keys_user_id'), table_name='customer_api_keys')
    op.drop_index(op.f('ix_customer_api_keys_key_hash'), table_name='customer_api_keys')
    op.drop_index(op.f('ix_customer_api_keys_bot_instance_id'), table_name='customer_api_keys')
    op.drop_table('customer_api_keys')
    op.drop_index(op.f('ix_bot_subscribers_user_id'), table_name='bot_subscribers')
    op.drop_index(op.f('ix_bot_subscribers_notification_enabled'), table_name='bot_subscribers')
    op.drop_index(op.f('ix_bot_subscribers_bot_instance_id'), table_name='bot_subscribers')
    op.drop_table('bot_subscribers')
    op.drop_index(op.f('ix_bot_payment_accounts_payment_account_id'), table_name='bot_payment_accounts')
    op.drop_index(op.f('ix_bot_payment_accounts_is_enabled'), table_name='bot_payment_accounts')
    op.drop_index(op.f('ix_bot_payment_accounts_bot_instance_id'), table_name='bot_payment_accounts')
    op.drop_table('bot_payment_accounts')
    op.drop_index(op.f('ix_bot_configurations_store_id'), table_name='bot_configurations')
    op.drop_index(op.f('ix_bot_configurations_bot_instance_id'), table_name='bot_configurations')
    op.drop_table('bot_configurations')
    op.drop_index(op.f('ix_admin_notifications_telegram_pending'), table_name='admin_notifications')
    op.drop_index(op.f('ix_admin_notifications_store_id'), table_name='admin_notifications')
    op.drop_index(op.f('ix_admin_notifications_severity'), table_name='admin_notifications')
    op.drop_index(op.f('ix_admin_notifications_is_read'), table_name='admin_notifications')
    op.drop_index(op.f('ix_admin_notifications_category'), table_name='admin_notifications')
    op.drop_index(op.f('ix_admin_notifications_bot_instance_id'), table_name='admin_notifications')
    op.drop_table('admin_notifications')
    op.drop_index(op.f('ix_wallets_user_id'), table_name='wallets')
    op.drop_index(op.f('ix_wallets_partner_id'), table_name='wallets')
    op.drop_table('wallets')
    op.drop_index(op.f('ix_payment_accounts_store_id'), table_name='payment_accounts')
    op.drop_index(op.f('ix_payment_accounts_provider_code'), table_name='payment_accounts')
    op.drop_index(op.f('ix_payment_accounts_partner_id'), table_name='payment_accounts')
    op.drop_index(op.f('ix_payment_accounts_is_enabled'), table_name='payment_accounts')
    op.drop_index(op.f('ix_payment_accounts_currency'), table_name='payment_accounts')
    op.drop_table('payment_accounts')
    op.drop_index(op.f('ix_categories_store_id'), table_name='categories')
    op.drop_index(op.f('ix_categories_slug'), table_name='categories')
    op.drop_index(op.f('ix_categories_partner_id'), table_name='categories')
    op.drop_table('categories')
    op.drop_index(op.f('ix_bot_instances_store_id'), table_name='bot_instances')
    op.drop_index(op.f('ix_bot_instances_partner_id'), table_name='bot_instances')
    op.drop_index(op.f('ix_bot_instances_is_default'), table_name='bot_instances')
    op.drop_index(op.f('ix_bot_instances_approval_status'), table_name='bot_instances')
    op.drop_table('bot_instances')
    op.drop_index(op.f('ix_admin_accounts_username'), table_name='admin_accounts')
    op.drop_index(op.f('ix_admin_accounts_store_id'), table_name='admin_accounts')
    op.drop_index(op.f('ix_admin_accounts_role'), table_name='admin_accounts')
    op.drop_index(op.f('ix_admin_accounts_partner_id'), table_name='admin_accounts')
    op.drop_index(op.f('ix_admin_accounts_is_active'), table_name='admin_accounts')
    op.drop_table('admin_accounts')
    op.drop_index(op.f('ix_users_telegram_user_id'), table_name='users')
    op.drop_index(op.f('ix_users_store_id'), table_name='users')
    op.drop_table('users')
    op.drop_index('ix_supplier_store_code', table_name='supplier_connections')
    op.drop_index(op.f('ix_supplier_connections_store_id'), table_name='supplier_connections')
    op.drop_table('supplier_connections')
    op.drop_index(op.f('ix_payment_provider_configurations_store_id'), table_name='payment_provider_configurations')
    op.drop_table('payment_provider_configurations')
    op.drop_index(op.f('ix_payment_configurations_store_id'), table_name='payment_configurations')
    op.drop_table('payment_configurations')
    op.drop_index(op.f('ix_partners_store_id'), table_name='partners')
    op.drop_index(op.f('ix_partners_status'), table_name='partners')
    op.drop_table('partners')
    op.drop_index(op.f('ix_stores_slug'), table_name='stores')
    op.drop_table('stores')
    op.drop_table('premium_emoji_images')
    op.drop_index(op.f('ix_audit_logs_action'), table_name='audit_logs')
    op.drop_table('audit_logs')
    op.drop_table('admin_ui_prefs')

