"""Bảo hành: danh sách phiếu (tab của Đơn hàng), tạo phiếu cho đơn, phiếu chi tiết.

Mọi thao tác gọi lại đúng hàm của web cũ (app/web/warranty.py): mở phiếu, đổi tài khoản, từ chối,
kiểm tra giao, biên lai. Lập phiếu hoàn / ghi đã chuyển tiền: trang Hoàn tiền có sẵn (refund.py).
"""

import uuid
from typing import Annotated
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import get_session
from app.models.order import Order
from app.models.warranty import (
    ReplacementWarrantyMode,
    WarrantyAttachment,
    WarrantyAttachmentKind,
    WarrantyClaim,
    WarrantyCoverage,
    WarrantyRefund,
    WarrantyStatus,
)
from app.services.warranty import original_sold_items
from app.web import warranty as old
from app.web.moi import router
from app.web.moi.catalog import mask
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.orders import go
from app.web.moi.sources import with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
PAGE = 25
NEED_ACTION = (
    WarrantyStatus.OPEN,
    WarrantyStatus.NEED_INFO,
    WarrantyStatus.WAITING_STOCK,
    WarrantyStatus.REPLACEMENT_REVIEW,
)  # như ô "Bảo hành đang chờ" ở Tổng quan
TONE = {
    WarrantyStatus.OPEN: "warn",
    WarrantyStatus.NEED_INFO: "idle",
    WarrantyStatus.WAITING_STOCK: "warn",
    WarrantyStatus.REPLACEMENT_PENDING: "warn",
    WarrantyStatus.REPLACEMENT_SENDING: "warn",
    WarrantyStatus.REPLACEMENT_REVIEW: "bad",
    WarrantyStatus.REPLACED: "ok",
    WarrantyStatus.REFUND_PENDING: "warn",
    WarrantyStatus.REFUNDED: "ok",
    WarrantyStatus.REJECTED: "idle",
}
CLOSED = {WarrantyStatus.REPLACED, WarrantyStatus.REJECTED, WarrantyStatus.REFUNDED}
TABS = {"": "Tất cả", "can-phan-hoi": "Cần phản hồi", "cho-chuyen-khoan": "Chờ chuyển khoản"}


def state(claim: WarrantyClaim) -> tuple[str, str]:
    return old.LABELS[claim.status], TONE[claim.status]


def relocate(response: RedirectResponse, fallback: str) -> RedirectResponse:
    """Địa chỉ web cũ trả về (/admin/warranty/{id}?notice|error=…) → trang tương ứng của web mới."""
    parts = urlsplit(response.headers.get("location", ""))
    query = parse_qs(parts.query)
    path = parts.path.replace("/admin/warranty", f"{P}/bao-hanh", 1) or fallback
    if "error" in query:
        target = fallback if "order_id" in query else path
        return go(with_msg(target, "loi", query["error"][0]))
    return go(with_msg(path, "ok", query.get("notice", ["Đã lưu"])[0]))


@router.get("/bao-hanh")
async def claims_page(
    request: Request,
    identity: Owner,
    session: Session,
    loc: Annotated[str, Query(max_length=20)] = "",
    don: Annotated[uuid.UUID | None, Query()] = None,
    trang: Annotated[int, Query(ge=1, le=200)] = 1,
):
    loc = loc if loc in TABS else ""
    order = None
    if don:
        order = await session.scalar(
            select(Order)
            .options(selectinload(Order.items), selectinload(Order.user))
            .where(Order.id == don)
        )
        if order is None:
            raise HTTPException(404, "Không tìm thấy đơn")
    filters = []
    if order:
        filters.append(WarrantyClaim.order_id == order.id)
    if loc == "can-phan-hoi":
        filters.append(WarrantyClaim.status.in_(NEED_ACTION))
    elif loc == "cho-chuyen-khoan":
        filters.append(WarrantyClaim.status == WarrantyStatus.REFUND_PENDING)
    total = int(await session.scalar(select(func.count(WarrantyClaim.id)).where(*filters)) or 0)
    rows = (
        await session.execute(
            select(WarrantyClaim, Order)
            .join(Order, Order.id == WarrantyClaim.order_id)
            .options(selectinload(Order.items), selectinload(Order.user))
            .where(*filters)
            .order_by(WarrantyClaim.created_at.desc())
            .limit(PAGE * trang)
        )
    ).all()
    counts = dict(
        (
            await session.execute(
                select(WarrantyClaim.status, func.count(WarrantyClaim.id)).group_by(
                    WarrantyClaim.status
                )
            )
        ).all()
    )
    open_claim = next((c for c, _ in rows if c.status not in CLOSED), None) if order else None
    sold = await original_sold_items(session, order.id) if order and not open_claim else []
    keep = {k: v for k, v in {"loc": loc, "don": str(don) if don else ""}.items() if v}
    return await render(
        request,
        session,
        identity,
        "bao_hanh.html",
        title="Bảo hành",
        section="don-hang",
        rows=[{"c": c, "o": o, "state": state(c)} for c, o in rows],
        total=total,
        loc=loc,
        TABS=TABS,
        n_need=sum(counts.get(s, 0) for s in NEED_ACTION),
        n_wait=counts.get(WarrantyStatus.REFUND_PENDING, 0),
        n_all=sum(counts.values()),
        order=order,
        open_claim=open_claim,
        open_state=state(open_claim) if open_claim else None,
        sold=[{"id": s.id, "text": mask(s)} for s in sold],
        more=urlencode({**keep, "trang": trang + 1}) if PAGE * trang < total else "",
    )


@router.post("/bao-hanh")
async def create_claim(
    identity: Checked,
    session: Session,
    order_id: Annotated[uuid.UUID, Form()],
    reason: Annotated[str, Form(min_length=5, max_length=2000)],
    inventory_item_id: Annotated[uuid.UUID | None, Form()] = None,
):
    response = await old.create_claim(
        identity.username,
        session,
        order_id=order_id,
        reason=reason,
        inventory_item_id=inventory_item_id,
    )
    return relocate(response, f"{P}/bao-hanh?don={order_id}")


async def get_claim(session: AsyncSession, claim_id: uuid.UUID) -> WarrantyClaim:
    claim = await session.get(WarrantyClaim, claim_id)
    if claim is None:
        raise HTTPException(404, "Không tìm thấy phiếu")
    return claim


@router.get("/bao-hanh/{claim_id}")
async def claim_page(request: Request, identity: Owner, session: Session, claim_id: uuid.UUID):
    claim = await get_claim(session, claim_id)
    coverage = await session.get(WarrantyCoverage, claim.coverage_id)
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.user))
        .where(Order.id == claim.order_id)
    )
    refund = await session.scalar(select(WarrantyRefund).where(WarrantyRefund.claim_id == claim.id))
    files = list(
        await session.scalars(
            select(WarrantyAttachment)
            .where(WarrantyAttachment.claim_id == claim.id)
            .order_by(WarrantyAttachment.created_at, WarrantyAttachment.id)
        )
    )
    item = order.items[0] if order.items else None
    return await render(
        request,
        session,
        identity,
        "bao_hanh_phieu.html",
        title=f"Bảo hành {order.order_code}",
        section="don-hang",
        claim=claim,
        coverage=coverage,
        order=order,
        item=item,
        u=order.user,
        refund=refund,
        evidence=[f for f in files if f.kind == WarrantyAttachmentKind.CUSTOMER_EVIDENCE],
        receipt=next((f for f in files if f.kind == WarrantyAttachmentKind.REFUND_RECEIPT), None),
        state=state(claim),
    )


@router.get("/bao-hanh/{claim_id}/tep/{attachment_id}")
async def claim_file(
    identity: Owner, session: Session, claim_id: uuid.UUID, attachment_id: uuid.UUID
):
    return await old.warranty_attachment(claim_id, attachment_id, identity.username, session)


def back(claim_id: uuid.UUID) -> str:
    return f"{P}/bao-hanh/{claim_id}"


@router.post("/bao-hanh/{claim_id}/doi")
async def replace(
    claim_id: uuid.UUID,
    identity: Checked,
    session: Session,
    mode: Annotated[ReplacementWarrantyMode, Form()],
):
    response = await old.replace_account(claim_id, identity.username, session, mode=mode)
    return relocate(response, back(claim_id))


@router.post("/bao-hanh/{claim_id}/tu-choi")
async def reject(
    claim_id: uuid.UUID,
    identity: Checked,
    session: Session,
    reason: Annotated[str, Form(min_length=5, max_length=2000)],
):
    response = await old.reject(claim_id, identity.username, session, reason=reason)
    return relocate(response, back(claim_id))


@router.post("/bao-hanh/{claim_id}/kiem-tra")
async def review(
    claim_id: uuid.UUID,
    identity: Checked,
    session: Session,
    resolution: Annotated[str, Form(pattern="^(delivered|retry)$")],
):
    response = await old.review_replacement(
        claim_id, identity.username, session, resolution=resolution
    )
    return relocate(response, back(claim_id))


@router.post("/bao-hanh/{claim_id}/bien-lai")
async def receipt(
    claim_id: uuid.UUID,
    identity: Checked,
    session: Session,
    receipt: Annotated[UploadFile, File()],
):
    response = await old.upload_refund_receipt(
        claim_id, identity.username, session, receipt=receipt
    )
    return relocate(response, back(claim_id))
