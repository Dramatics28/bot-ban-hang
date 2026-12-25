"""Ảnh danh mục/sản phẩm trên web quản trị (bot không gửi ảnh này).

Thứ tự: ảnh của emoji Premium → ảnh riêng cho web → ảnh bot đang dùng → (sản phẩm) ảnh của danh mục
→ emoji thường → ô chữ cái. Mọi trang lấy ảnh qua thumb_url/has_picture_sql/picture_for ở đây.
"""

import html
import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.catalog import Category, Product
from app.services.catalog_icons import category_icon, product_icon
from app.services.emoji_images import emoji_image
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import ENV, Owner, P

Session = Annotated[AsyncSession, Depends(get_session)]
KINDS = {"dm": (Category, category_icon), "sp": (Product, product_icon)}
SOURCE_TEXT = {
    "emoji": "Ảnh lấy tự động từ emoji Premium",
    "web": "Ảnh riêng cho web",
    "bot": "Ảnh bot đang gửi cho khách",
    "dm": "Chưa có ảnh riêng: dùng logo của danh mục",
    None: "Chưa có ảnh: web hiện emoji thường",
}


def has_web_image(obj) -> bool:
    return bool(obj.custom_emoji_id or obj.web_image_mime or obj.image_mime)


def has_picture_sql(model):
    """has_web_image viết cho câu truy vấn."""
    return or_(
        model.custom_emoji_id.is_not(None),
        model.web_image_mime.is_not(None),
        model.image_mime.is_not(None),
    )


def thumb_url(obj, kind: str, category=None) -> str:
    """Địa chỉ ảnh nhỏ; "" khi cả sản phẩm lẫn danh mục chưa có ảnh (trang hiện emoji/chữ cái)."""
    owner = obj if has_web_image(obj) else category
    if owner is None or not has_web_image(owner):
        return ""
    stamp = int(owner.updated_at.timestamp()) if owner.updated_at else 0
    return f"{P}/anh/{kind}/{obj.id}?v={owner.custom_emoji_id or ''}-{stamp}"


ENV.globals["thumb_url"] = thumb_url


async def web_picture(session: AsyncSession, obj) -> tuple[bytes, str, str] | None:
    """(dữ liệu, kiểu, nguồn) theo thứ tự ưu tiên, None khi chỉ còn emoji thường."""
    if obj.custom_emoji_id and (found := await emoji_image(session, obj.custom_emoji_id)):
        return found[0], found[1], "emoji"
    if obj.web_image_mime:
        model = type(obj)
        data = await session.scalar(select(model.web_image_data).where(model.id == obj.id))
        if data:
            return data, obj.web_image_mime, "web"
    if obj.image_data and obj.image_mime:
        return obj.image_data, obj.image_mime, "bot"
    return None


async def picture_for(session: AsyncSession, obj) -> tuple[bytes, str, str] | None:
    """web_picture, sản phẩm chưa có ảnh thì lấy ảnh của danh mục."""
    found = await web_picture(session, obj)
    if found is None and isinstance(obj, Product) and obj.category_id:
        category = await session.get(Category, obj.category_id)
        if category and (cat := await web_picture(session, category)):
            found = (cat[0], cat[1], "dm")
    return found


async def read_web_image(upload: UploadFile | None) -> tuple[bytes, str] | None:
    try:
        return await old.read_product_image(upload)
    except HTTPException as exc:
        raise HTTPException(400, str(exc.detail).replace("Ảnh sản phẩm", "Ảnh cho web")) from None


async def save_web_image(session, obj, picture: tuple[bytes, str] | None, remove: bool) -> None:
    if picture:
        obj.web_image_data, obj.web_image_mime = picture
    elif remove:
        obj.web_image_data, obj.web_image_mime = None, None
    else:
        return
    await session.commit()


@router.get("/anh/emoji/{emoji_id}")  # phải đăng ký trước /anh/{kind}/{obj_id}
async def premium_emoji_picture(
    emoji_id: str, identity: Owner, session: Session, fb: str = "⭐"
):
    """Ảnh emoji Premium trong tin chào (xem trước); chưa có ảnh thì vẽ emoji thường fb."""
    if not emoji_id.isdigit() or len(emoji_id) > 32:
        raise HTTPException(404, "Không tìm thấy ảnh")
    found = await emoji_image(session, emoji_id)
    if found:
        return Response(
            found[0],
            media_type=found[1],
            headers={
                "Cache-Control": "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return emoji_svg(fb[:8])


@router.get("/anh/{kind}/{obj_id}")
async def picture(kind: str, obj_id: uuid.UUID, identity: Owner, session: Session):
    model, default_icon = KINDS.get(kind, (None, None))
    obj = await session.get(model, obj_id) if model else None
    if obj is None or obj.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy ảnh")
    found = await picture_for(session, obj)
    if found:
        return Response(
            found[0],
            media_type=found[1],
            headers={
                "Cache-Control": "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return emoji_svg(default_icon(obj.icon_emoji))


BOT_IMAGES = {
    "dm": (Category, "image"),
    "sp": (Product, "image"),
    "huong-dan": (Product, "post_purchase_image"),
}


@router.get("/anh-bot/{kind}/{obj_id}")
async def bot_picture(kind: str, obj_id: uuid.UUID, identity: Owner, session: Session):
    """Đúng ảnh bot đang gửi khách (trang Sửa sản phẩm, Sửa danh mục)."""
    model, field = BOT_IMAGES.get(kind, (None, ""))
    obj = await session.get(model, obj_id) if model else None
    data = getattr(obj, f"{field}_data", None)
    mime = getattr(obj, f"{field}_mime", None)
    if not data or not mime:
        raise HTTPException(404, "Không tìm thấy ảnh")
    return Response(
        data,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


def emoji_svg(icon: str) -> Response:
    icon = html.escape(icon)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40"><text x="20" y="21" '
        f'font-size="26" text-anchor="middle" dominant-baseline="middle">{icon}</text></svg>'
    )
    # chưa lấy được ảnh emoji: không giữ lâu để lần sau thử lại
    headers = {
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'",
    }
    return Response(svg, media_type="image/svg+xml", headers=headers)

