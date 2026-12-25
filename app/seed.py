import asyncio

from sqlalchemy import select

from app.core.security import encrypt_secret
from app.db.session import SessionLocal
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.services.tenancy import get_or_create_default_store


async def seed() -> None:
    async with SessionLocal() as session:
        existing = await session.scalar(select(Category).where(Category.slug == "tai-khoan"))
        if existing:
            print("Dữ liệu mẫu đã tồn tại, bỏ qua.")
            return
        store = await get_or_create_default_store(session)
        category = Category(store_id=store.id, name="Tài khoản", slug="tai-khoan", sort_order=1)
        product = Product(
            store_id=store.id,
            category=category,
            product_type=ProductType.AUTO_STOCK,
            name="Tài khoản mẫu 30 ngày",
            description="Sản phẩm dùng để kiểm tra luồng bot, không phải hàng thật.",
            post_purchase_note=(
                "Đăng nhập và đổi mật khẩu ngay sau khi nhận. Không thay đổi email khôi phục "
                "trong 24 giờ đầu. Liên hệ hỗ trợ nếu tài khoản báo sai mật khẩu."
            ),
            price_vnd=49000,
            status=ProductStatus.ACTIVE,
            warranty_days=7,
            duration_days=30,
            renewable=True,
        )
        session.add_all([category, product])
        await session.flush()
        session.add_all(
            [
                InventoryItem(
                    product_id=product.id,
                    encrypted_payload=encrypt_secret(f"demo-account-{index}"),
                    status=InventoryStatus.AVAILABLE,
                )
                for index in range(1, 4)
            ]
        )
        await session.commit()
        print("Đã tạo 1 danh mục, 1 sản phẩm và 3 hàng mẫu.")


if __name__ == "__main__":
    asyncio.run(seed())
