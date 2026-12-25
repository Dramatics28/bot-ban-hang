import html
import logging
import uuid
from datetime import UTC
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import decrypt_blob, decrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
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
from app.services.telegram_sender import send_for_bot_user
from app.services.warranty import (
    MAX_WARRANTY_ATTACHMENT_BYTES,
    WarrantyError,
    add_warranty_attachment,
    confirm_bank_refund,
    open_claim,
    original_sold_items,
    prepare_refund,
    reject_claim,
    resolve_replacement_review,
    start_replacement,
)
from app.web.admin import require_admin
from app.web.admin_ui import render_admin_page

router = APIRouter(prefix="/admin/warranty", tags=["warranty"])
VN = ZoneInfo("Asia/Ho_Chi_Minh")
logger = logging.getLogger(__name__)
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


def _date(value):
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(VN).strftime("%d/%m/%Y %H:%M")


def _redirect(claim_id, notice: str = "", error: str = ""):
    extra = "?notice=" + quote(notice) if notice else "?error=" + quote(error) if error else ""
    return RedirectResponse(f"/admin/warranty/{claim_id}{extra}", status_code=303)


@router.get("", response_class=HTMLResponse)
async def claims_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    order_id: Annotated[uuid.UUID | None, Query()] = None,
    claim_status: Annotated[str, Query(alias="status", max_length=30)] = "",
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
    error: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    if order_id:
        order = await session.get(Order, order_id)
        if order is None:
            raise HTTPException(404, "Không tìm thấy đơn")
        sold_items = await original_sold_items(session, order_id)
    else:
        sold_items = []
    query = select(WarrantyClaim, Order).join(Order, Order.id == WarrantyClaim.order_id)
    if order_id:
        query = query.where(WarrantyClaim.order_id == order_id)
    if claim_status == "needs_action":
        query = query.where(
            WarrantyClaim.status.in_(
                (
                    WarrantyStatus.OPEN,
                    WarrantyStatus.NEED_INFO,
                    WarrantyStatus.WAITING_STOCK,
                    WarrantyStatus.REPLACEMENT_REVIEW,
                )
            )
        )
    elif claim_status in {status.value for status in WarrantyStatus}:
        query = query.where(WarrantyClaim.status == WarrantyStatus(claim_status))
    page_size = 25
    total = int(await session.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = list(
        (
            await session.execute(
                query.order_by(WarrantyClaim.created_at.desc())
                .offset((page_number - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    )
    table = (
        "".join(
            f"<tr><td><a class='table-action' href='/admin/warranty/{claim.id}'>{html.escape(order.order_code)}</a></td>"
            f"<td>{html.escape(LABELS[claim.status])}</td><td>{_date(claim.created_at)}</td>"
            f"<td>{html.escape(claim.reason[:90])}</td></tr>"
            for claim, order in rows
        )
        or "<tr><td colspan='4' class='empty'>Chưa có phiếu bảo hành.</td></tr>"
    )
    item_picker = ""
    if len(sold_items) > 1:
        options = "".join(
            f"<option value='{stock.id}'>{html.escape(decrypt_secret(stock.encrypted_payload).splitlines()[0][:90])}</option>"
            for stock in sold_items
        )
        item_picker = (
            "<div class='field field-full'><label>Tài khoản cần bảo hành</label>"
            f"<select name='inventory_item_id' required>{options}</select></div>"
        )
    new_form = (
        f"""<section class='form-panel section-gap'><h2>Tạo phiếu cho đơn này</h2>
      <form method='post' action='/admin/warranty' class='form-grid'>
      <input type='hidden' name='order_id' value='{order_id}'>
      {item_picker}
      <div class='field field-full'><label>Lý do khách báo</label>
      <textarea name='reason' minlength='5' maxlength='2000' required></textarea></div>
      <div class='form-actions'><button class='btn btn-primary'>Tạo phiếu</button></div>
      </form></section>"""
        if order_id
        else ""
    )
    page_query = f"status={quote(claim_status)}" + (f"&order_id={order_id}" if order_id else "")
    body = f"""<section class='page-head'><div><h1>Đổi trả & bảo hành</h1>
      <p>Mỗi phiếu theo dõi riêng việc đổi tài khoản, gia hạn bảo hành hoặc hoàn tiền thủ công.</p>
      <nav class='period-tabs' aria-label='Lọc phiếu'>
      <a class='{'active' if not claim_status else ''}' href='/admin/warranty'>Tất cả</a>
      <a class='{'active' if claim_status == 'needs_action' else ''}' href='/admin/warranty?status=needs_action'>Cần phản hồi</a>
      <a class='{'active' if claim_status == 'REFUND_PENDING' else ''}' href='/admin/warranty?status=REFUND_PENDING'>Chờ chuyển khoản</a></nav>
      </div></section>
      {f'<div class="notice notice-error">{html.escape(error)}</div>' if error else ""}
      <section class='surface'><div class='table-wrap'><table><thead><tr><th>Đơn</th><th>Trạng thái</th>
      <th>Tạo lúc</th><th>Lý do</th></tr></thead><tbody>{table}</tbody></table></div>
      <footer class='pagination'><span>Hiển thị {len(rows)} / {total} phiếu</span><div class='actions'>
      {f'<a class="btn" href="/admin/warranty?{page_query}&page={page_number - 1}">Trang trước</a>' if page_number > 1 else ""}
      {f'<a class="btn" href="/admin/warranty?{page_query}&page={page_number + 1}">Trang sau</a>' if page_number * page_size < total else ""}
      </div></footer></section>
      {new_form}"""
    return HTMLResponse(
        render_admin_page("Đổi trả & bảo hành", body, "warranty"),
        headers={"Cache-Control": "no-store"},
    )


@router.post("")
async def create_claim(
    admin: Annotated[str, Depends(require_admin)],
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


@router.get("/{claim_id}", response_class=HTMLResponse)
async def claim_detail(
    claim_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: Annotated[str, Query(max_length=200)] = "",
    error: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    claim = await session.get(WarrantyClaim, claim_id)
    if claim is None:
        raise HTTPException(404, "Không tìm thấy phiếu")
    coverage = await session.get(WarrantyCoverage, claim.coverage_id)
    order = await session.scalar(
        select(Order).options(selectinload(Order.items)).where(Order.id == claim.order_id)
    )
    refund = await session.scalar(select(WarrantyRefund).where(WarrantyRefund.claim_id == claim.id))
    attachments = list(
        await session.scalars(
            select(WarrantyAttachment)
            .where(WarrantyAttachment.claim_id == claim.id)
            .order_by(WarrantyAttachment.created_at, WarrantyAttachment.id)
        )
    )
    evidence = [
        item for item in attachments if item.kind == WarrantyAttachmentKind.CUSTOMER_EVIDENCE
    ]
    receipt = next(
        (item for item in attachments if item.kind == WarrantyAttachmentKind.REFUND_RECEIPT), None
    )
    evidence_panel = (
        "<section class='surface section-gap'><header class='surface-head'>"
        "<h2>Ảnh bằng chứng từ khách</h2></header><div class='surface-body'>"
        + (
            "".join(
                f"<a href='/admin/warranty/{claim.id}/attachments/{item.id}' target='_blank' "
                f"rel='noopener'><img src='/admin/warranty/{claim.id}/attachments/{item.id}' "
                f"alt='Ảnh bằng chứng {index}' style='max-width:260px;max-height:260px;"
                f"margin:0 12px 12px 0;border-radius:10px'></a>"
                for index, item in enumerate(evidence, 1)
            )
            if evidence
            else "<p>Khách chưa gửi ảnh bằng chứng.</p>"
        )
        + "</div></section>"
    )
    receipt_panel = (
        "<section class='surface section-gap'><header class='surface-head'>"
        "<h2>Biên lai hoàn tiền</h2></header><div class='surface-body'>"
        + (
            f"<a class='btn' href='/admin/warranty/{claim.id}/attachments/{receipt.id}'>"
            "Xem / tải biên lai</a>"
            if receipt
            else f"<form method='post' enctype='multipart/form-data' "
            f"action='/admin/warranty/{claim.id}/receipt' class='form-grid'>"
            "<div class='field'><label>Ảnh JPG/PNG hoặc PDF, tối đa 5 MB</label>"
            "<input type='file' name='receipt' accept='image/jpeg,image/png,application/pdf' "
            "required></div><button class='btn btn-primary' type='submit'>Lưu biên lai</button></form>"
        )
        + "</div></section>"
        if refund
        else ""
    )
    receipt_field = (
        "<div class='field field-full'><label>Biên lai chuyển khoản (nếu có)</label>"
        "<input type='file' name='receipt' accept='image/jpeg,image/png,application/pdf'>"
        "<span class='field-hint'>Có thể bổ sung sau; chỉ chủ cửa hàng xem được.</span></div>"
        if receipt is None
        else ""
    )
    actions = ""
    if claim.status in {WarrantyStatus.OPEN, WarrantyStatus.WAITING_STOCK}:
        actions = f"""<section class='form-panel section-gap'><h2>Đổi tài khoản</h2>
          <p>Chọn cách tính hạn bảo hành trước khi giao. Bot gửi file tài khoản mới; tài khoản cũ giữ lịch sử đã bán.</p>
          <form method='post' action='/admin/warranty/{claim.id}/replace' class='form-grid'
            onsubmit="return confirm('Giao tài khoản thay thế cho khách qua bot?')">
          <div class='field field-full'><label>Thời hạn sau khi đổi</label><select name='mode'>
            <option value='CONTINUE'>Tiếp tục hạn cũ · không cộng thêm ngày</option>
            <option value='RESTART'>Bảo hành lại từ đầu · tính từ lúc giao mã mới</option>
          </select></div><button class='btn btn-primary' type='submit'>Đổi tài khoản</button></form></section>
          <section class='form-panel section-gap'><h2>Hoàn tiền về ngân hàng</h2>
          <p>Nhập thông tin nhận tiền. Bước này chỉ lập phiếu chờ; doanh thu chỉ giảm khi bạn xác nhận đã chuyển khoản thật.</p>
          <form method='post' action='/admin/warranty/{claim.id}/refund' class='form-grid'>
            <div class='field'><label>Số tiền hoàn (đ)</label><input name='amount_vnd' type='number' min='1'
              max='{order.items[0].unit_price_vnd * order.items[0].quantity}'
              value='{order.items[0].unit_price_vnd * order.items[0].quantity}' required></div>
            <div class='field'><label>Ngân hàng nhận</label><input name='bank_name' required></div>
            <div class='field'><label>Số tài khoản nhận</label><input name='account_number' required></div>
            <div class='field'><label>Tên chủ tài khoản</label><input name='account_holder' required></div>
            <button class='btn btn-primary' type='submit'>Lập phiếu hoàn</button></form></section>
          <section class='form-panel section-gap'><h2>Từ chối bảo hành</h2>
          <form method='post' action='/admin/warranty/{claim.id}/reject' class='form-grid'>
            <div class='field field-full'><label>Lý do</label><textarea name='reason' minlength='5' required></textarea></div>
            <button class='btn' type='submit'>Từ chối</button></form></section>"""
    elif claim.status == WarrantyStatus.REFUND_PENDING and refund is not None:
        bank, account, holder = decrypt_secret(refund.bank_details_encrypted).split("\n", 2)
        actions = f"""<section class='form-panel section-gap'><h2>Chuyển khoản hoàn tiền</h2>
          <p>Chuyển <strong>{refund.amount_vnd:,}đ</strong> đến {html.escape(bank)} ·
          <strong>{html.escape(account)}</strong> · {html.escape(holder)}.</p>
          <form method='post' action='/admin/warranty/{claim.id}/confirm-refund' class='form-grid'
            enctype='multipart/form-data'
            onsubmit="return confirm('Bạn đã chuyển khoản thật và đối chiếu đúng người nhận?')">
            <div class='field field-full'><label>Mã giao dịch chuyển khoản</label>
              <input name='transfer_reference' minlength='4' maxlength='120' required></div>
            {receipt_field}
            <button class='btn btn-primary'>Xác nhận đã chuyển tiền</button></form></section>"""
    elif claim.status == WarrantyStatus.REPLACEMENT_REVIEW:
        actions = f"""<section class='form-panel section-gap'><h2>Kiểm tra việc giao tài khoản</h2>
          <p>Kết quả gửi Telegram chưa rõ. Xem cuộc trò chuyện của khách trước khi chọn.
          Gửi lại khi chưa kiểm tra có thể làm khách nhận hai tin.</p>
          <form method='post' action='/admin/warranty/{claim.id}/review' class='form-grid'
            onsubmit="return confirm('Bạn đã xác minh khách ĐÃ nhận tài khoản mới?')">
            <input type='hidden' name='resolution' value='delivered'>
            <button class='btn btn-primary'>Khách đã nhận · xác nhận đổi</button></form>
          <form method='post' action='/admin/warranty/{claim.id}/review' class='form-grid'
            onsubmit="return confirm('Bạn đã xác minh khách CHƯA nhận tài khoản mới?')">
            <input type='hidden' name='resolution' value='retry'>
            <button class='btn btn-danger'>Khách chưa nhận · gửi lại</button></form>
          </section>"""
    body = f"""<section class='page-head compact-head'><div><a class='back-link' href='/admin/warranty'>← Đổi trả & bảo hành</a>
      <h1>Phiếu bảo hành</h1><p><a class='table-action' href='/admin/orders/{order.id}'>{html.escape(order.order_code)}</a>
      · {html.escape(order.items[0].product_name_snapshot)}</p></div></section>
      {f'<div class="notice">{html.escape(notice)}</div>' if notice else ""}
      {f'<div class="notice notice-error">{html.escape(error)}</div>' if error else ""}
      <section class='surface'><header class='surface-head'><h2>{html.escape(LABELS[claim.status])}</h2></header>
      <dl class='detail-list'><div><dt>Lý do</dt><dd>{html.escape(claim.reason)}</dd></div>
      <div><dt>Hạn bảo hành hiện tại</dt><dd>{_date(coverage.warranty_expires_at)}</dd></div>
      <div><dt>Tài khoản đang có hiệu lực</dt><dd><a class='table-action' href='/admin/inventory/sold?q={coverage.current_inventory_item_id}'>Xem trong kho đã bán</a></dd></div>
      <div><dt>Cách tính sau đổi</dt><dd>{"Bảo hành lại từ đầu" if claim.replacement_mode == ReplacementWarrantyMode.RESTART else "Giữ hạn cũ" if claim.replacement_mode == ReplacementWarrantyMode.CONTINUE else "Chưa chọn"}</dd></div>
      <div><dt>Kết quả</dt><dd>{html.escape(claim.resolution_note or "—")}</dd></div>
      {f"<div><dt>Đã hoàn</dt><dd>{refund.amount_vnd:,}đ · {_date(refund.transferred_at)}</dd></div>" if refund and refund.transferred_at else ""}
      </dl></section>{evidence_panel}{receipt_panel}{actions}"""
    return HTMLResponse(
        render_admin_page("Phiếu bảo hành", body, "warranty"), headers={"Cache-Control": "no-store"}
    )


@router.get("/{claim_id}/attachments/{attachment_id}")
async def warranty_attachment(
    claim_id: uuid.UUID,
    attachment_id: uuid.UUID,
    _: Annotated[str, Depends(require_admin)],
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


@router.post("/{claim_id}/receipt")
async def upload_refund_receipt(
    claim_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/{claim_id}/replace")
async def replace_account(
    claim_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/{claim_id}/refund")
async def create_refund(
    claim_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    amount_vnd: Annotated[int, Form(ge=1)],
    bank_name: Annotated[str, Form(max_length=120)],
    account_number: Annotated[str, Form(max_length=50)],
    account_holder: Annotated[str, Form(max_length=120)],
) -> RedirectResponse:
    try:
        await prepare_refund(
            session,
            claim_id,
            amount_vnd=amount_vnd,
            bank_name=bank_name,
            account_number=account_number,
            account_holder=account_holder,
        )
    except WarrantyError as exc:
        await session.rollback()
        return _redirect(claim_id, error=str(exc))
    session.add(
        AuditLog(
            actor=admin,
            action="WARRANTY_REFUND_PREPARED",
            entity_type="warranty_claim",
            entity_id=claim_id,
            details={"amount_vnd": amount_vnd},
        )
    )
    await session.commit()
    return _redirect(claim_id, "Đã lập phiếu chờ chuyển khoản.")


@router.post("/{claim_id}/confirm-refund")
async def confirm_refund(
    claim_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    transfer_reference: Annotated[str, Form(min_length=4, max_length=120)],
    receipt: Annotated[UploadFile | None, File()] = None,
) -> RedirectResponse:
    try:
        content = await _read_receipt(receipt)
        refund = await confirm_bank_refund(session, claim_id, transfer_reference)
        if content:
            await add_warranty_attachment(
                session,
                claim_id,
                kind=WarrantyAttachmentKind.REFUND_RECEIPT,
                content=content,
                uploaded_by=admin,
            )
    except WarrantyError as exc:
        await session.rollback()
        return _redirect(claim_id, error=str(exc))
    session.add(
        AuditLog(
            actor=admin,
            action="WARRANTY_REFUND_CONFIRMED",
            entity_type="warranty_claim",
            entity_id=claim_id,
            details={"amount_vnd": refund.amount_vnd},
        )
    )
    await session.commit()
    order = await session.scalar(
        select(Order).options(selectinload(Order.user)).where(Order.id == refund.order_id)
    )
    try:
        await send_for_bot_user(
            bot_instance_id=order.bot_instance_id,
            user_id=order.user_id,
            fallback_chat_id=order.user.telegram_chat_id,
            text=(
                f"💸 Đã chuyển hoàn <b>{refund.amount_vnd:,}đ</b> cho đơn "
                f"<b>{html.escape(order.order_code)}</b> qua ngân hàng "
                f"(tài khoản kết thúc bằng {refund.bank_account_last4}). "
                "Nếu chưa nhận được tiền, hãy liên hệ cửa hàng."
            ).replace(",", "."),
        )
    except Exception:
        logger.warning("Đã ghi hoàn tiền nhưng chưa gửi được tin cho đơn %s", order.order_code)
    return _redirect(claim_id, "Đã ghi nhận chuyển khoản và trừ doanh thu thuần.")


@router.post("/{claim_id}/reject")
async def reject(
    claim_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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


@router.post("/{claim_id}/review")
async def review_replacement(
    claim_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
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
