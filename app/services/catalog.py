import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.organization import BotHiddenProduct
from app.models.supplier import SupplierConnection, SupplierProduct
from app.models.order import Order, OrderItem, OrderStatus


@dataclass
class ProductShopState:
    product: Product
    available: bool
    stock: int | None
    paused: bool = False
    source_stock: int | None = None


@dataclass
class CategoryShopState:
    category: Category
    state: str


@dataclass(frozen=True)
class SupplierStockState:
    purchasable: int
    reason: str


def supplier_stock_state(
    mapping: SupplierProduct, connection: SupplierConnection | None
) -> SupplierStockState:
    """Explain how much of a supplier snapshot can currently be sold."""
    if connection is None or not connection.is_enabled:
        return SupplierStockState(0, "Kết nối nguồn đang tắt")
    if not mapping.is_enabled:
        return SupplierStockState(0, "Tự mua đang tắt")
    if not connection.api_key_encrypted:
        return SupplierStockState(0, "Chưa có API key")

    cutoff = datetime.now(UTC) - timedelta(minutes=15)

    def fresh(value: datetime | None) -> bool:
        if value is None:
            return False
        aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        return aware > cutoff

    # balance_checked_at is the time of the last successful catalog sync.
    if not fresh(mapping.checked_at) or not fresh(connection.balance_checked_at):
        return SupplierStockState(0, "Cần cập nhật tồn nguồn")
    if mapping.supplier_stock <= 0:
        return SupplierStockState(0, "Nguồn đã hết hàng")
    if mapping.supplier_price_vnd <= 0:
        return SupplierStockState(0, "Giá nhập chưa hợp lệ")
    # Sell the real supplier stock; a short supplier wallet fails the buy and refunds the customer.
    return SupplierStockState(mapping.supplier_stock, "Sẵn sàng")


def _partner_filter(column, partner_id: uuid.UUID | None):
    return column == partner_id if partner_id is not None else column.is_(None)


def shown_on_bot(bot_id: uuid.UUID | None):
    """Điều kiện: sản phẩm không bị ẩn ở bot này (None = không lọc theo bot)."""
    if bot_id is None:
        return true()
    return Product.id.not_in(
        select(BotHiddenProduct.product_id).where(BotHiddenProduct.bot_instance_id == bot_id)
    )


async def is_hidden_on_bot(
    session: AsyncSession, product_id: uuid.UUID, bot_id: uuid.UUID | None
) -> bool:
    return bot_id is not None and (
        await session.get(BotHiddenProduct, (bot_id, product_id)) is not None
    )


async def list_categories(
    session: AsyncSession, partner_id: uuid.UUID | None = None
) -> list[Category]:
    result = await session.scalars(
        select(Category)
        .where(
            Category.is_active.is_(True),
            _partner_filter(Category.partner_id, partner_id),
        )
        .order_by(Category.sort_order, Category.name, Category.id)
    )
    return list(result)


async def list_products(
    session: AsyncSession,
    category_id: uuid.UUID,
    partner_id: uuid.UUID | None = None,
    bot_id: uuid.UUID | None = None,
) -> list[Product]:
    result = await session.scalars(
        select(Product)
        .join(Category, Category.id == Product.category_id)
        .where(
            Product.category_id == category_id,
            _partner_filter(Product.partner_id, partner_id),
            shown_on_bot(bot_id),
            Product.status == ProductStatus.ACTIVE,
            Category.is_active.is_(True),
        )
        .order_by(Product.is_pinned.desc(), Product.sort_order, Product.name, Product.id)
    )
    return list(result)


async def get_active_product(
    session: AsyncSession,
    product_id: uuid.UUID,
    partner_id: uuid.UUID | None = None,
    bot_id: uuid.UUID | None = None,
) -> Product | None:
    return await session.scalar(
        select(Product)
        .options(selectinload(Product.category))
        .join(Category, Category.id == Product.category_id)
        .where(
            Product.id == product_id,
            Product.status == ProductStatus.ACTIVE,
            _partner_filter(Product.partner_id, partner_id),
            shown_on_bot(bot_id),
            Category.is_active.is_(True),
        )
    )


def stock_count_query(product_id: uuid.UUID) -> Select[tuple[int]]:
    return select(func.count(InventoryItem.id)).where(
        InventoryItem.product_id == product_id,
        InventoryItem.status == InventoryStatus.AVAILABLE,
    )


async def get_stock_count(session: AsyncSession, product_id: uuid.UUID) -> int:
    from app.services.supplier_orders import offer_stock, supplier_choices

    choices = await supplier_choices(session, product_id)
    if choices:
        return offer_stock(choices)
    return int(await session.scalar(stock_count_query(product_id)) or 0)


async def get_sold_count(session: AsyncSession, product_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.coalesce(func.sum(OrderItem.quantity), 0))
            .join(Order, Order.id == OrderItem.order_id)
            .where(OrderItem.product_id == product_id, Order.status == OrderStatus.FULFILLED)
        )
        or 0
    )


async def get_sold_counts(session: AsyncSession) -> dict[uuid.UUID, int]:
    """Sold quantity per product (FULFILLED orders) in one GROUP BY, same rule as get_sold_count."""
    rows = await session.execute(
        select(OrderItem.product_id, func.coalesce(func.sum(OrderItem.quantity), 0))
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.status == OrderStatus.FULFILLED)
        .group_by(OrderItem.product_id)
    )
    return {product_id: int(total) for product_id, total in rows}


async def product_shop_state(session: AsyncSession, product: Product) -> ProductShopState:
    if product.product_type == ProductType.MANUAL_SERVICE:
        # A manual product linked to a source (price-only link) shows and sells by source stock.
        source_stock = await session.scalar(
            select(func.max(SupplierProduct.supplier_stock)).where(
                SupplierProduct.product_id == product.id
            )
        )
        return ProductShopState(
            product, product.is_available and (source_stock is None or source_stock > 0),
            source_stock, paused=not product.is_available, source_stock=source_stock,
        )
    if product.product_type == ProductType.API_ACCOUNT:
        return ProductShopState(product, product.is_available, None, paused=not product.is_available)
    stock = await get_stock_count(session, product.id)
    mappings = list(
        await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id == product.id)
        )
    )
    paused = not product.is_available
    source_stock = max((m.supplier_stock for m in mappings), default=None)
    if mappings and stock == 0:  # "hết hàng" only when a source really sold out, else "tạm ngưng"
        reasons = [
            supplier_stock_state(m, await session.get(SupplierConnection, m.supplier_id)).reason
            for m in mappings
        ]
        paused = paused or "Nguồn đã hết hàng" not in reasons
    return ProductShopState(
        product, product.is_available and stock > 0, stock,
        paused=paused, source_stock=source_stock,
    )


def sold_out_last(states):
    """Stable sort: sold-out items sink to the bottom, relative order stays (sort_order in DB is untouched)."""
    return sorted(states, key=lambda item: (
        item.state in ("out", "paused") if hasattr(item, "state") else not item.available
    ))


async def list_home_product_states(
    session: AsyncSession, partner_id: uuid.UUID | None = None
) -> list[ProductShopState]:
    products = list(
        await session.scalars(
            select(Product)
            .join(Category, Category.id == Product.category_id)
            .where(
                Product.status == ProductStatus.ACTIVE,
                Product.show_on_shop_home.is_(True),
                _partner_filter(Product.partner_id, partner_id),
                Category.is_active.is_(True),
            )
            .order_by(Product.is_pinned.desc(), Product.sort_order, Product.name, Product.id)
        )
    )
    return [await product_shop_state(session, product) for product in products]


async def list_start_product_states(
    session: AsyncSession, partner_id: uuid.UUID | None = None, bot_id: uuid.UUID | None = None
) -> list[ProductShopState]:
    """List every product in the account category used as the bot landing catalog."""
    category_id = await session.scalar(
        select(Category.id)
        .where(
            Category.is_active.is_(True),
            Category.slug == "tai-khoan",
            _partner_filter(Category.partner_id, partner_id),
        )
        .limit(1)
    )
    conditions = [
        Product.status == ProductStatus.ACTIVE,
        _partner_filter(Product.partner_id, partner_id),
        shown_on_bot(bot_id),
    ]
    # Flagged products ("Hiện ngoài trang chủ bot") show even when the tai-khoan category is off/missing.
    home_clauses = [Product.show_on_shop_home.is_(True)]
    if category_id is not None:
        home_clauses.append(Product.category_id == category_id)
    conditions.append(or_(*home_clauses))
    products = list(
        await session.scalars(
            select(Product)
            .join(Category, Category.id == Product.category_id)
            .where(*conditions, Category.is_active.is_(True))
            .order_by(Product.is_pinned.desc(), Product.sort_order, Product.name, Product.id)
        )
    )
    states = [await product_shop_state(session, product) for product in products]
    states.sort(key=lambda item: (
        not item.product.is_pinned, item.product.sort_order,
        item.product.name, str(item.product.id)
    ))
    return sold_out_last(states)


async def list_category_states(
    session: AsyncSession, partner_id: uuid.UUID | None = None, bot_id: uuid.UUID | None = None
) -> list[CategoryShopState]:
    states = []
    for category in await list_categories(session, partner_id):
        products = await list_products(session, category.id, partner_id, bot_id)
        if not products:
            if bot_id is not None and await list_products(session, category.id, partner_id):
                continue  # mọi sản phẩm của danh mục đều ẩn ở bot này: bỏ luôn nút danh mục
            states.append(CategoryShopState(category, "out"))
            continue
        product_states = [await product_shop_state(session, product) for product in products]
        availability = [item.available for item in product_states]
        state = (
            "available" if all(availability)
            else "partial" if any(availability)
            else "paused" if any(item.paused for item in product_states)
            else "out"
        )
        states.append(CategoryShopState(category, state))
    return sold_out_last(states)
