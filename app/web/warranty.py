import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_blob
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.warranty import (
    ReplacementWarrantyMode,
    WarrantyAttachment,
    WarrantyAttachmentKind,
    WarrantyStatus,
)
from app.services.warranty import (
    MAX_WARRANTY_ATTACHMENT_BYTES,
    WarrantyError,
    add_warranty_attachment,
    open_claim,
    reject_claim,
    resolve_replacement_review,
    start_replacement,
)

LABELS = {
    WarrantyStatus.OPEN: "Mới · chờ kiểm tra",
    WarrantyStatus.NEED_INFO: "Cần bổ sung",
    WarrantyStatus.WAITING_STOCK: "Chờ tài khoản thay thế",
    WarrantyStatus.REPLACEMENT_PENDING: "Chờ bot gửi tài khoản mới",
    WarrantyStatus.REPLACEMENT_SENDING: "Đang gửi tài khoản mới",
    WarrantyStatus.REPLACEMENT_REVIEW: "Cần kiểm tra đã giao hay chưa",
    WarrantyStatus.REPLACED: "Đã đổi tài khoản",
    WarrantyStatus.REFUND_PENDING: "Chờ chuyển khoản hoàn tiền",
    WarrantyStatus.REFUNDED: "Đã hoàn tiền",
    WarrantyStatus.REJECTED: "Đã từ chối",
}


def _redirect(claim_id, notice: str = "", error: str = ""):
    extra = "?notice=" + quote(notice) if notice else "?error=" + quote(error) if error else ""
    return RedirectResponse(f"/admin/warranty/{claim_id}{extra}", status_code=303)


async def create_claim(
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    order_id: Annotated[uuid.UUID, Form()],
    reason: Annotated[str, Form(max_length=2000)],
    inventory_item_id: Annotated[uuid.UUID | None, Form()] = None,
) -> RedirectResponse:
    try:
        claim = await open_claim(session, order_id, reason, inventory_item_id)
    except WarrantyError as exc:
        await session.rollback()
        return RedirectResponse(
            f"/admin/warranty?order_id={order_id}&error=" + quote(str(exc)), status_code=303
        )
    session.add(
        AuditLog(
            actor=admin,
            action="WARRANTY_CLAIM_OPENED",
            entity_type="warranty_claim",
            entity_id=claim.id,
        )
    )
    await session.commit()
    return _redirect(claim.id, "Đã tạo phiếu bảo hành.")


async def warranty_attachment(
    claim_id: uuid.UUID,
    attachment_id: uuid.UUID,
    _: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    attachment = await session.scalar(
        select(WarrantyAttachment).where(
            WarrantyAttachment.id == attachment_id,
            WarrantyAttachment.claim_id == claim_id,
        )
    )
    if attachment is None:
        raise HTTPException(404, "Không tìm thấy tệp của phiếu")
    disposition = "attachment" if attachment.mime_type == "application/pdf" else "inline"
    return Response(
        decrypt_blob(attachment.content_encrypted),
        media_type=attachment.mime_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'{disposition}; filename="{attachment.filename}"',
        },
    )


async def _read_receipt(receipt: UploadFile | None) -> bytes | None:
    if receipt is None or not receipt.filename:
        return None
    content = await receipt.read(MAX_WARRANTY_ATTACHMENT_BYTES + 1)
    if not content or len(content) > MAX_WARRANTY_ATTACHMENT_BYTES:
        raise WarrantyError("Biên lai phải có nội dung và không quá 5 MB")
    return content


async def upload_refund_receipt(
    claim_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    receipt: Annotated[UploadFile, File()],
) -> RedirectResponse:
    try:
        content = await _read_receipt(receipt)
        await add_warranty_attachment(
            session,
            claim_id,
            kind=WarrantyAttachmentKind.REFUND_RECEIPT,
            content=content or b"",
            uploaded_by=admin,
        )
    except WarrantyError as exc:
        await session.rollback()
        return _redirect(claim_id, error=str(exc))
    session.add(
        AuditLog(
            actor=admin,
            action="WARRANTY_REFUND_RECEIPT_UPLOADED",
            entity_type="warranty_claim",
            entity_id=claim_id,
        )
    )
    await session.commit()
    return _redirect(claim_id, "Đã lưu biên lai hoàn tiền.")


async def replace_account(
    claim_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    mode: Annotated[ReplacementWarrantyMode, Form()],
) -> RedirectResponse:
    try:
        claim = await start_replacement(session, claim_id, mode)
    except WarrantyError as exc:
        await session.rollback()
        return _redirect(claim_id, error=str(exc))
    session.add(
        AuditLog(
            actor=admin,
            action="WARRANTY_REPLACEMENT_REQUESTED",
            entity_type="warranty_claim",
            entity_id=claim_id,
            details={"mode": mode.value, "status": claim.status.value},
        )
    )
    await session.commit()
    return _redirect(
        claim_id,
        "Đang chờ kho có hàng."
        if claim.status == WarrantyStatus.WAITING_STOCK
        else "Bot sẽ gửi tài khoản thay thế.",
    )


async def reject(
    claim_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    reason: Annotated[str, Form(min_length=5, max_length=2000)],
) -> RedirectResponse:
    try:
        await reject_claim(session, claim_id, reason)
    except WarrantyError as exc:
        await session.rollback()
        return _redirect(claim_id, error=str(exc))
    session.add(
        AuditLog(
            actor=admin,
            action="WARRANTY_CLAIM_REJECTED",
            entity_type="warranty_claim",
            entity_id=claim_id,
            reason=reason.strip(),
        )
    )
    await session.commit()
    return _redirect(claim_id, "Đã từ chối phiếu.")


async def review_replacement(
    claim_id: uuid.UUID,
    admin: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    resolution: Annotated[str, Form()],
) -> RedirectResponse:
    if resolution not in {"delivered", "retry"}:
        raise HTTPException(400, "Cách xử lý không hợp lệ")
    try:
        await resolve_replacement_review(session, claim_id, resolution == "delivered")
    except WarrantyError as exc:
        await session.rollback()
        return _redirect(claim_id, error=str(exc))
    session.add(
        AuditLog(
            actor=admin,
            action="WARRANTY_DELIVERY_REVIEW_RESOLVED",
            entity_type="warranty_claim",
            entity_id=claim_id,
            details={"resolution": resolution},
        )
    )
    await session.commit()
    return _redirect(claim_id, "Đã cập nhật kết quả kiểm tra giao tài khoản.")
