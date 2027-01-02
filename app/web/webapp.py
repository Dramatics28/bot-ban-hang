"""Trang web app cho khách: /cua-hang/<bot>. Logic ở app/services/webapp.py, giao diện ở webapp.html.

Mọi lệnh kèm header X-Tg-Init (chuỗi Telegram ký); không dùng cookie nên không cần mã CSRF. Lỗi trả
JSON {"error": {"code", "message"}}, message hiện nguyên cho khách.
"""

import logging
import uuid
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.i18n import bot_language
from app.bot.rate_limit import TelegramRateLimitMiddleware
from app.db.session import get_session
from app.services import webapp as shop
from app.services.bot_config import get_bot_configuration
from app.services.customer_api import ApiError, _text
from app.services.orders import OrderError
from app.services.payments import WalletPurchaseError
from app.services.supplier_funds import (
    SupplierFundsError,
    buyer_lines,
    problem_text,
    report_shortage,
)
from app.services.supplier_orders import save_price
from app.services.usdt_pay import UsdtError

router = APIRouter(prefix="/cua-hang", include_in_schema=False)
logger = logging.getLogger(__name__)
Session = Annotated[AsyncSession, Depends(get_session)]
Init = Annotated[str, Header(alias="X-Tg-Init")]
PAGE = Path(__file__).with_name("webapp.html")
LOGOS = Path(__file__).with_name("webapp-logo")
FONTS = Path(__file__).parent / "moi" / "static"
_limit = TelegramRateLimitMiddleware()
_buying: set[tuple[uuid.UUID, uuid.UUID]] = set()  # (bot, khách) đang chốt đơn
HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Telegram bản web mở trang này trong khung
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self' 'unsafe-inline' https://telegram.org; "
        "style-src 'self' 'unsafe-inline'; font-src 'self'; connect-src 'self'; "
        "img-src 'self' data: https://qr.sepay.vn; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self' https://*.telegram.org"
    ),
}


def ok(data) -> JSONResponse:
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def fail(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status, headers={"Cache-Control": "no-store"},
    )


async def act(session, bot_id, init, work, *, write: bool = False, product=None) -> JSONResponse:
    """Đăng nhập, chạy work(me), lưu. Lỗi thì bỏ hết thay đổi; product = (id, số lượng, nội dung) của
    lượt mua, để sửa giá đang hiện và báo admin như khi khách mua trên bot."""
    bot_language.set(shop.LANG)  # câu báo của các dịch vụ dùng chung theo tiếng của trang
    guard = None
    try:
        me = await shop.login(session, bot_id, init)
        who = {"bot_id": bot_id, "user_id": me.user.id, "window_seconds": 60}
        if not await _limit._allow(**who, bucket="all", limit=90) or (
            write and not await _limit._allow(**who, bucket="write", limit=20)
        ):
            return fail(429, "slow", "Bạn thao tác quá nhanh, đợi một chút rồi thử lại")
        if product is not None:
            if (bot_id, me.user.id) in _buying:
                return fail(409, "busy", "Đang xử lý, bạn chờ một chút")
            guard = (bot_id, me.user.id)
            _buying.add(guard)
        data = await work(me)
        await session.commit()
        return ok(data)
    except ApiError as exc:
        await session.rollback()
        return fail(exc.status, exc.code, exc.message)
    except SupplierFundsError as exc:
        # Chưa trừ gì. Đọc hết trước khi report_shortage bỏ giao dịch.
        configuration = await get_bot_configuration(session, bot_id)
        text = _text(problem_text(shop.LANG, configuration and configuration.support_username))
        _, quantity, info = product or (None, 1, None)
        customer = (
            buyer_lines(me.user, exc.shortage.product_name, quantity, info)
            + "\nKhách trả bằng số dư trên web app: chưa bị trừ tiền, đã mời khách nhắn shop."
        )
        await report_shortage(session, exc.shortage, customer)
        return fail(409, "shop_problem", text)
    except (OrderError, WalletPurchaseError, UsdtError) as exc:
        await session.rollback()
        if product is not None and product[0] is not None:
            await save_price(session, product[0], product[1])
        return fail(409, "order", _text(exc))
    finally:
        _buying.discard(guard)


# ---------- trang và tệp ----------
@router.get("/phong/{name:path}")  # đăng ký trước /{bot_id}
async def font(name: str) -> FileResponse:
    """Phông chữ dùng chung với trang quản trị; không để lộ địa chỉ trang quản trị cho khách."""
    path = (FONTS / name).resolve()
    allowed = name == "fonts.css" or (name.startswith("fonts/") and path.suffix == ".woff2")
    if not allowed or not path.is_relative_to(FONTS.resolve()) or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=2592000"})


@router.get("/logo/{name}")
async def logo(name: str) -> FileResponse:
    """Logo các dịch vụ shop bán (tệp CC0 hoặc của chính hãng), để khách nhận ra món."""
    path = LOGOS / name
    if Path(name).name != name or path.suffix not in (".svg", ".webp") or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, headers={
        "Cache-Control": "public, max-age=2592000", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    })


@router.get("/{bot_id}")
async def page(bot_id: uuid.UUID) -> HTMLResponse:
    return HTMLResponse(PAGE.read_text("utf-8"), headers=HEADERS)


@router.get("/{bot_id}/anh/{kind}/{obj_id}")
async def picture(bot_id: uuid.UUID, kind: str, obj_id: uuid.UUID, session: Session) -> Response:
    """Ảnh món và danh mục đang bán (không cần đăng nhập: thẻ img không gửi được header)."""
    from app.web.moi.images import web_picture

    try:
        bot = await shop.open_bot(session, bot_id)
    except ApiError as exc:
        raise HTTPException(404) from exc
    owner = await shop.picture_owner(session, bot, kind, obj_id)
    found = await web_picture(session, owner) if owner is not None else None
    if found is None:
        raise HTTPException(404)
    return Response(found[0], media_type=found[1], headers={
        "Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'",
    })


# ---------- lệnh ----------
class QuoteIn(BaseModel):
    product: uuid.UUID
    text: str = Field(max_length=2000)


class OrderIn(BaseModel):
    product: uuid.UUID
    qty: int = Field(ge=1, le=10_000)
    method: Literal["bank", "wallet", "usdt"]
    total: int = Field(ge=1)
    text: str | None = Field(default=None, max_length=2000)


class TextIn(BaseModel):
    text: str = Field(max_length=2000)


class NetworkIn(BaseModel):
    network: str = Field(max_length=20)


class TopupIn(BaseModel):
    amount: int
    method: str = Field(max_length=20)


class NewsIn(BaseModel):
    on: bool


@router.get("/{bot_id}/api/mo")
async def start(bot_id: uuid.UUID, session: Session, init: Init = ""):
    return await act(
        session, bot_id, init, lambda me: shop.start(session, me, f"/cua-hang/{bot_id}")
    )


@router.get("/{bot_id}/api/khach")
async def account(bot_id: uuid.UUID, session: Session, init: Init = ""):
    return await act(session, bot_id, init, lambda me: shop.account(session, me))


@router.post("/{bot_id}/api/bao-gia")
async def quote(bot_id: uuid.UUID, body: QuoteIn, session: Session, init: Init = ""):
    return await act(
        session, bot_id, init, lambda me: shop.quote(session, me, body.product, body.text),
        write=True,
    )


@router.post("/{bot_id}/api/don")
async def create(bot_id: uuid.UUID, body: OrderIn, session: Session, init: Init = ""):
    async def work(me):
        code = await shop.create_order(
            session, me, product_id=body.product, quantity=body.qty, method=body.method,
            total=body.total, text=body.text,
        )
        return await shop.order_detail(session, me, code)

    return await act(session, bot_id, init, work, write=True,
                     product=(body.product, body.qty, body.text))


@router.get("/{bot_id}/api/don/{code}")
async def order(bot_id: uuid.UUID, code: str, session: Session, init: Init = ""):
    return await act(session, bot_id, init, lambda me: shop.order_detail(session, me, code))


@router.post("/{bot_id}/api/don/{code}/vi")
async def pay_wallet(bot_id: uuid.UUID, code: str, session: Session, init: Init = ""):
    async def work(me):
        await shop.pay_wallet(session, me, code)
        return await shop.order_detail(session, me, code)

    return await act(session, bot_id, init, work, write=True, product=(None, 1, None))


@router.post("/{bot_id}/api/don/{code}/usdt")
async def pay_usdt(bot_id: uuid.UUID, code: str, body: NetworkIn, session: Session, init: Init = ""):
    return await act(
        session, bot_id, init, lambda me: shop.pay_usdt(session, me, code, body.network), write=True
    )


@router.post("/{bot_id}/api/don/{code}/huy")
async def cancel(bot_id: uuid.UUID, code: str, session: Session, init: Init = ""):
    async def work(me):
        await shop.cancel(session, me, code)
        return await shop.order_detail(session, me, code)

    return await act(session, bot_id, init, work, write=True)


@router.post("/{bot_id}/api/don/{code}/thong-tin")
async def send_info(bot_id: uuid.UUID, code: str, body: TextIn, session: Session, init: Init = ""):
    async def work(me):
        await shop.send_info(session, me, code, body.text)
        return await shop.order_detail(session, me, code)

    return await act(session, bot_id, init, work, write=True)


@router.post("/{bot_id}/api/nap")
async def topup(bot_id: uuid.UUID, body: TopupIn, session: Session, init: Init = ""):
    return await act(
        session, bot_id, init, lambda me: shop.topup(session, me, body.amount, body.method),
        write=True,
    )


@router.get("/{bot_id}/api/nap/{ref}")
async def topup_state(bot_id: uuid.UUID, ref: str, session: Session, init: Init = ""):
    return await act(session, bot_id, init, lambda me: shop.topup_state(session, me, ref))


@router.post("/{bot_id}/api/bao-hang")
async def news(bot_id: uuid.UUID, body: NewsIn, session: Session, init: Init = ""):
    return await act(session, bot_id, init, lambda me: shop.set_news(session, me, body.on), write=True)
