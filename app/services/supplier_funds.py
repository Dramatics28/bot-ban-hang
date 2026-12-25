"""A supplier wallet too short to buy for a customer.

Customers only ever hear "the bot has a problem, contact support": never the supplier's name or
balance. The admin is told which source needs money, once per supplier every ALERT_EVERY.
"""

import html
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.bot.i18n import t
from app.core.security import decrypt_secret
from app.models.catalog import Product, ProductType
from app.models.organization import AdminNotification
from app.models.supplier import SupplierConnection, SupplierProduct
from app.services.admin_notifications import add_admin_notification

logger = logging.getLogger(__name__)
FRESH_FOR = timedelta(minutes=15)  # same freshness rule as supplier_stock_state
ALERT_EVERY = timedelta(minutes=30)  # one admin alert per supplier per this long
ALERT_ENTITY = "supplier_funds"


@dataclass(frozen=True)
class Shortage:
    supplier_id: uuid.UUID
    supplier_name: str
    store_id: uuid.UUID
    product_name: str
    balance_vnd: int | None  # None = not known (the supplier only said "not enough")
    need_vnd: int | None


class SupplierFundsError(Exception):
    """Raised before an order exists: the supplier wallet cannot cover this purchase."""

    def __init__(self, shortage: Shortage):
        super().__init__("supplier wallet too short")
        self.shortage = shortage


def short_of_funds(
    connection: SupplierConnection | None, unit_cost_vnd: int, quantity: int = 1
) -> bool:
    """True only when the saved balance is known, fresh and below cost × quantity.

    Anything unknown (never synced, sync older than FRESH_FOR, source off, no key, no cost)
    answers False: a failing sync must never turn customers away.
    """
    if connection is None or not connection.is_enabled or not connection.api_key_encrypted:
        return False
    checked = connection.balance_checked_at
    if connection.balance_vnd is None or checked is None or unit_cost_vnd <= 0:
        return False
    checked = checked.replace(tzinfo=UTC) if checked.tzinfo is None else checked
    if datetime.now(UTC) - checked > FRESH_FOR:
        return False
    return connection.balance_vnd < unit_cost_vnd * quantity


async def _live_balance(connection: SupplierConnection) -> int | None:
    from app.services.supplier_orders import supplier_client  # lazy: it imports this module

    try:
        async with supplier_client(
            connection.provider_code,
            decrypt_secret(connection.api_key_encrypted),
            connection.base_url,
        ) as client:
            return await client.balance()
    except Exception:
        logger.warning("Không đọc được số dư nguồn %s", connection.provider_code)
        return None


async def ensure_supplier_funds(session, product: Product, quantity: int = 1) -> None:
    """Call before an order or a wallet charge. Raises SupplierFundsError, otherwise returns.

    Several sources: fine as soon as one source with enough stock can pay; only when every such
    source is short does the customer hear about it (the alert names the cheapest of them).
    """
    if product.product_type == ProductType.AUTO_STOCK:
        from app.services.catalog import supplier_stock_state
        from app.services.supplier_orders import supplier_choices  # lazy: it imports this module

        choices = await supplier_choices(session, product.id, quantity)
        choices = [  # the order goes to a source with enough stock; none has: check them all
            (m, c) for m, c in choices if supplier_stock_state(m, c).purchasable >= quantity
        ] or choices
    else:
        mapping = await session.scalar(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id).limit(1)
        )
        if mapping is None or not mapping.is_enabled:
            return
        choices = [(mapping, await session.get(SupplierConnection, mapping.supplier_id))]
    if not choices or any(
        not short_of_funds(c, m.supplier_price_vnd, quantity) for m, c in choices
    ):
        return
    # The saved balance can lag a top-up by minutes: ask the supplier before turning anyone away.
    for mapping, connection in choices:
        live = await _live_balance(connection)
        if live is not None:
            connection.balance_vnd = live
            connection.balance_checked_at = datetime.now(UTC)
            if not short_of_funds(connection, mapping.supplier_price_vnd, quantity):
                return
    mapping, connection = choices[0]
    raise SupplierFundsError(
        Shortage(
            supplier_id=connection.id,
            supplier_name=connection.display_name,
            store_id=connection.store_id,
            product_name=product.name,
            balance_vnd=connection.balance_vnd,
            need_vnd=mapping.supplier_price_vnd * quantity,
        )
    )


def _money(value: int) -> str:
    return f"{value:,}đ".replace(",", ".")


async def alert_supplier_short(session, shortage: Shortage, *, paid: bool = False) -> None:
    """Queue the admin alert (also sent to the admin's Telegram) unless one went out recently.

    The caller commits. `paid`: a customer had already paid and was refunded.
    """
    recent = await session.scalar(
        select(AdminNotification.id)
        .where(
            AdminNotification.entity_type == ALERT_ENTITY,
            AdminNotification.entity_id == shortage.supplier_id,
            AdminNotification.created_at > datetime.now(UTC) - ALERT_EVERY,
        )
        .limit(1)
    )
    if recent is not None:
        return
    if shortage.balance_vnd is not None and shortage.need_vnd:
        detail = (
            f"còn {_money(shortage.balance_vnd)}, cần {_money(shortage.need_vnd)} "
            f"cho {shortage.product_name}"
        )
    else:
        detail = f"không đủ tiền mua {shortage.product_name}"
    outcome = (
        "Tiền khách đã hoàn vào ví bot."
        if paid
        else "Khách chưa bị trừ tiền; bot đã báo khách bot gặp sự cố và nhắn admin."
    )
    # No bot id: the supplier wallet is the owner's, so the alert goes to the default bot's admins
    # (and past each bot's notification switches) whichever bot the customer used.
    await add_admin_notification(
        session,
        store_id=shortage.store_id,
        category="PAYMENT",
        severity="ERROR",
        title=f"{shortage.supplier_name} thiếu số dư, cần nạp tiền",
        message=f"{shortage.supplier_name} thiếu số dư ({detail}). {outcome} "
        "Nạp tiền ở nhà cung cấp; bot tự cập nhật số dư sau vài phút.",
        entity_type=ALERT_ENTITY,
        entity_id=shortage.supplier_id,
    )


def problem_text(
    language: str | None,
    support_username: str | None,
    *,
    order_code: str | None = None,
    amount_vnd: int | None = None,
) -> str:
    """What the customer reads. No supplier name, no balance. With an order: money is back."""
    username = (support_username or "").strip().removeprefix("@")
    support = f"@{html.escape(username)}" if username else t(language, "support_fallback")
    if order_code is None:
        return t(language, "supplier_problem").format(support=support)
    return t(language, "supplier_problem_refunded").format(
        order_code=html.escape(order_code), amount=_money(amount_vnd or 0), support=support
    )
