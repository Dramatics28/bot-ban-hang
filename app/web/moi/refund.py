"""Hoàn tiền cho đơn còn bảo hành, một bước:

- Hoàn vào số dư bot: bấm là xong, bot nhắn khách.
- Chuyển khoản: tải ảnh QR khách gửi, chuyển xong bấm "Đã chuyển khoản" (bot nhắn khách).
Mở phiếu bảo hành vẫn gọi create_claim của web cũ; phần tiền ở app/services/warranty_refund.py.
Phiếu chuyển khoản cũ (có ngân hàng / số tài khoản) vẫn hiện và xác nhận được như trước.
"""

import html
import logging
import uuid
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import decrypt_blob, decrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.catalog import Category, Product
from app.models.order import Order, OrderStatus
from app.models.warranty import (
    WarrantyAttachment,
    WarrantyAttachmentKind,
    WarrantyClaim,
    WarrantyRefund,
    WarrantyStatus,
)
from app.services.telegram_sender import send_for_bot_user
from app.services.warranty import (
    MAX_WARRANTY_ATTACHMENT_BYTES,
    WarrantyError,
    confirm_bank_refund,
    original_sold_items,
)
from app.services.warranty_refund import QR_MARK, WALLET_MARK, refund_by_qr, refund_to_wallet
from app.web import warranty as old
from app.web.moi import router
from app.web.moi.catalog import mask
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.orders import go
from app.web.moi.sources import with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
logger = logging.getLogger(__name__)
CAN_PREPARE = {WarrantyStatus.OPEN, WarrantyStatus.WAITING_STOCK}
CLOSED = {WarrantyStatus.REPLACED, WarrantyStatus.REJECTED}


def old_result(response: RedirectResponse, back: str, ok: str) -> tuple[bool, str]:
    """Đọc ?error= trong địa chỉ web cũ trả về; không có lỗi thì coi là xong."""
    error = parse_qs(urlsplit(response.headers.get("location", "")).query).get("error")
    return (False, with_msg(back, "loi", error[0])) if error else (True, with_msg(back, "ok", ok))


async def refund_order(session: AsyncSession, order_id: uuid.UUID) -> Order:
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.user))
        .where(Order.id == order_id)
    )
    if order is None:
        raise HTTPException(404, "Không tìm thấy đơn")
    return order


@router.get("/don-hang/{order_id}/hoan-tien")
async def refund_page(order_id: uuid.UUID, request: Request, identity: Owner, session: Session):
    order = await refund_order(session, order_id)
    item = order.items[0] if len(order.items) == 1 else None
    product = await session.get(Product, item.product_id) if item else None
    category = await session.get(Category, product.category_id) if product else None
    claim = await session.scalar(
        select(WarrantyClaim)
        .where(WarrantyClaim.order_id == order.id)
        .order_by(WarrantyClaim.created_at.desc())
        .limit(1)
    )
    refund = (
        await session.scalar(select(WarrantyRefund).where(WarrantyRefund.claim_id == claim.id))
        if claim
        else None
    )
    if claim and claim.status == WarrantyStatus.REFUNDED:
        step = "xong"
    elif claim and claim.status == WarrantyStatus.REFUND_PENDING:
        step = "cho"
    elif claim and claim.status in CAN_PREPARE:
        step = "lap"
    elif claim and claim.status not in CLOSED:
        step = "khac"  # đang đổi tài khoản / chờ khách bổ sung: xử lý ở web cũ
    elif order.status != OrderStatus.FULFILLED or item is None or item.warranty_days_snapshot <= 0:
        step = "khong"
    else:
        step = "moi"
    bank = None
    if refund and step == "cho" and refund.bank_account_last4 not in (QR_MARK, WALLET_MARK):
        bank = dict(zip(("bank", "account", "holder"), decrypt_secret(
            refund.bank_details_encrypted
        ).split("\n", 2), strict=False))
    sold = await original_sold_items(session, order.id) if step == "moi" else []
    return await render(
        request,
        session,
        identity,
        "hoan_tien.html",
        title=f"Hoàn tiền {order.order_code}",
        section="don-hang",
        order=order,
        item=item,
        product=product,
        category=category,
        u=order.user,
        claim=claim,
        refund=refund,
        step=step,
        bank=bank,
        has_qr=bool(refund and refund.bank_account_last4 == QR_MARK),
        to_wallet=bool(refund and refund.bank_account_last4 == WALLET_MARK),
        sold=[{"id": s.id, "text": mask(s)} for s in sold],
    )


async def _tell_customer(order_id: uuid.UUID, session: AsyncSession, text: str) -> None:
    order = await session.scalar(
        select(Order).options(selectinload(Order.user)).where(Order.id == order_id)
    )
    try:
        await send_for_bot_user(
            bot_instance_id=order.bot_instance_id,
            user_id=order.user_id,
            fallback_chat_id=order.user.telegram_chat_id,
            text=text,
        )
    except Exception:
        logger.warning("Đã ghi hoàn tiền nhưng chưa gửi được tin cho đơn %s", order.order_code)


def _money(value: int) -> str:
    return f"{value:,}đ".replace(",", ".")


@router.post("/don-hang/{order_id}/hoan-tien")
async def start_refund(
    order_id: uuid.UUID,
    identity: Checked,
    session: Session,
    amount_vnd: Annotated[int, Form(ge=1)],
    cach: Annotated[str, Form(max_length=10)] = "vi",
    qr: Annotated[UploadFile | None, File()] = None,
    reason: Annotated[str, Form(max_length=2000)] = "",
    inventory_item_id: Annotated[uuid.UUID | None, Form()] = None,
    claim_id: Annotated[uuid.UUID | None, Form()] = None,
):
    """cach=vi: hoàn ngay vào số dư bot. cach=qr: lập phiếu chờ chuyển khoản theo ảnh QR.
    Chưa có phiếu bảo hành thì mở phiếu trước (lý do bắt buộc)."""
    order = await refund_order(session, order_id)
    back = f"{P}/don-hang/{order.id}/hoan-tien"
    content = b""
    if cach == "qr":
        content = await qr.read(MAX_WARRANTY_ATTACHMENT_BYTES + 1) if qr else b""
        if not content:
            return go(with_msg(back, "loi", "Chọn ảnh QR ngân hàng khách gửi"))
    if claim_id is None:
        opened = await old.create_claim(
            identity.username, session, order_id=order.id, reason=reason,
            inventory_item_id=inventory_item_id,
        )
        done, target = old_result(opened, back, "")
        if not done:
            return go(target)
        claim_id = uuid.UUID(urlsplit(opened.headers["location"]).path.rsplit("/", 1)[-1])
    claim = await session.get(WarrantyClaim, claim_id)
    if claim is None or claim.order_id != order.id:
        raise HTTPException(404, "Không tìm thấy phiếu bảo hành")
    try:
        if cach == "qr":
            await refund_by_qr(session, claim_id, amount_vnd, content, identity.username)
        else:
            await refund_to_wallet(session, claim_id, amount_vnd)
    except WarrantyError as exc:
        await session.rollback()
        return go(with_msg(back, "loi", str(exc)))
    session.add(
        AuditLog(
            actor=identity.username,
            action="WARRANTY_REFUND_CONFIRMED" if cach != "qr" else "WARRANTY_REFUND_PREPARED",
            entity_type="warranty_claim",
            entity_id=claim_id,
            details={"amount_vnd": amount_vnd, "method": "wallet" if cach != "qr" else "qr"},
        )
    )
    await session.commit()
    if cach == "qr":
        return go(with_msg(back, "ok", "Đã lưu QR. Chuyển khoản xong thì bấm Đã chuyển khoản"))
    await _tell_customer(
        order.id, session,
        f"💸 Đã hoàn <b>{_money(amount_vnd)}</b> vào số dư bot cho đơn "
        f"<b>{html.escape(order.order_code)}</b>. Bạn có thể dùng số dư để mua lại.",
    )
    return go(with_msg(back, "ok", f"Đã hoàn {_money(amount_vnd)} vào số dư bot của khách"))


@router.get("/don-hang/{order_id}/hoan-tien/{claim_id}/qr")
async def refund_qr(order_id: uuid.UUID, claim_id: uuid.UUID, _: Owner, session: Session):
    claim = await session.get(WarrantyClaim, claim_id)
    picture = await session.scalar(
        select(WarrantyAttachment).where(
            WarrantyAttachment.claim_id == claim_id,
            WarrantyAttachment.kind == WarrantyAttachmentKind.REFUND_QR,
        )
    )
    if claim is None or claim.order_id != order_id or picture is None:
        raise HTTPException(404, "Không có ảnh QR")
    return Response(
        decrypt_blob(picture.content_encrypted),
        media_type=picture.mime_type,
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/don-hang/{order_id}/hoan-tien/{claim_id}/da-chuyen")
async def confirm_refund(
    order_id: uuid.UUID,
    claim_id: uuid.UUID,
    identity: Checked,
    session: Session,
    transfer_reference: Annotated[str, Form(max_length=120)] = "",
):
    order = await refund_order(session, order_id)
    back = f"{P}/don-hang/{order.id}/hoan-tien"
    claim = await session.get(WarrantyClaim, claim_id)
    if claim is None or claim.order_id != order.id:
        raise HTTPException(404, "Không tìm thấy phiếu bảo hành")
    try:
        refund = await confirm_bank_refund(
            session, claim_id, transfer_reference.strip() or "Chuyển khoản"
        )
    except WarrantyError as exc:
        await session.rollback()
        return go(with_msg(back, "loi", str(exc)))
    session.add(
        AuditLog(
            actor=identity.username,
            action="WARRANTY_REFUND_CONFIRMED",
            entity_type="warranty_claim",
            entity_id=claim_id,
            details={"amount_vnd": refund.amount_vnd},
        )
    )
    await session.commit()
    tail = (
        "" if refund.bank_account_last4 == QR_MARK
        else f" (tài khoản kết thúc bằng {html.escape(refund.bank_account_last4)})"
    )
    await _tell_customer(
        order.id, session,
        f"💸 Đã chuyển hoàn <b>{_money(refund.amount_vnd)}</b> cho đơn "
        f"<b>{html.escape(order.order_code)}</b> qua ngân hàng{tail}. "
        "Nếu chưa nhận được tiền, hãy liên hệ cửa hàng.",
    )
    return go(with_msg(back, "ok", "Đã ghi nhận hoàn tiền và nhắn khách"))
