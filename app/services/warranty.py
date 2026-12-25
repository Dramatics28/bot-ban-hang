"""Owner-approved warranty exchange and manual bank refund workflow."""

import asyncio
import html
import logging
from datetime import UTC, datetime, timedelta

from aiogram.types import BufferedInputFile
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import decrypt_secret, encrypt_blob, encrypt_secret
from app.db.session import SessionLocal
from app.models.catalog import InventoryItem, InventoryStatus
from app.models.order import Order, OrderStatus
from app.models.payment import Delivery, DeliveryStatus
from app.models.warranty import (
    ReplacementWarrantyMode,
    WarrantyAttachment,
    WarrantyAttachmentKind,
    WarrantyClaim,
    WarrantyCoverage,
    WarrantyRefund,
    WarrantyStatus,
)
from app.services.admin_notifications import add_admin_notification
from app.services.telegram_sender import send_for_bot_user
from app.services.run_window import pause, running

logger = logging.getLogger(__name__)


class WarrantyError(ValueError):
    pass


MAX_WARRANTY_ATTACHMENT_BYTES = 5 * 1024 * 1024


def _attachment_mime(content: bytes, allow_pdf: bool) -> tuple[str, str]:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if allow_pdf and content.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    raise WarrantyError("Chỉ nhận ảnh JPG/PNG hoặc PDF cho biên lai")


async def add_warranty_attachment(
    session: AsyncSession,
    claim_id,
    *,
    kind: WarrantyAttachmentKind,
    content: bytes,
    uploaded_by: str,
) -> WarrantyAttachment:
    if not content or len(content) > MAX_WARRANTY_ATTACHMENT_BYTES:
        raise WarrantyError("Tệp phải có nội dung và không quá 5 MB")
    mime_type, extension = _attachment_mime(
        content, allow_pdf=kind == WarrantyAttachmentKind.REFUND_RECEIPT
    )
    claim = await session.scalar(
        select(WarrantyClaim).where(WarrantyClaim.id == claim_id).with_for_update()
    )
    if claim is None:
        raise WarrantyError("Không tìm thấy phiếu bảo hành")
    count = int(
        await session.scalar(
            select(func.count(WarrantyAttachment.id)).where(
                WarrantyAttachment.claim_id == claim_id,
                WarrantyAttachment.kind == kind,
            )
        )
        or 0
    )
    if kind == WarrantyAttachmentKind.CUSTOMER_EVIDENCE:
        if claim.status not in {WarrantyStatus.OPEN, WarrantyStatus.NEED_INFO}:
            raise WarrantyError("Phiếu không còn nhận ảnh bằng chứng")
        if count >= 3:
            raise WarrantyError("Mỗi phiếu nhận tối đa 3 ảnh bằng chứng")
        filename = f"bang-chung-{count + 1}.{extension}"
    else:
        if claim.status not in {WarrantyStatus.REFUND_PENDING, WarrantyStatus.REFUNDED}:
            raise WarrantyError("Phiếu chưa ở bước hoàn tiền")
        if count:
            raise WarrantyError("Phiếu đã có biên lai hoàn tiền")
        filename = f"bien-lai-hoan-tien.{extension}"
    attachment = WarrantyAttachment(
        claim_id=claim_id,
        kind=kind,
        filename=filename,
        mime_type=mime_type,
        content_encrypted=encrypt_blob(content),
        uploaded_by=uploaded_by[:120],
    )
    session.add(attachment)
    await session.flush()
    return attachment


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def original_sold_items(session: AsyncSession, order_id) -> list[InventoryItem]:
    replacement_ids = set(
        await session.scalars(
            select(WarrantyClaim.replacement_inventory_item_id).where(
                WarrantyClaim.order_id == order_id,
                WarrantyClaim.replacement_inventory_item_id.is_not(None),
            )
        )
    )
    sold = list(
        await session.scalars(
            select(InventoryItem)
            .where(
                InventoryItem.sold_order_id == order_id,
                InventoryItem.status == InventoryStatus.SOLD,
            )
            .order_by(InventoryItem.created_at, InventoryItem.id)
        )
    )
    return [stock for stock in sold if stock.id not in replacement_ids]


async def open_claim(
    session: AsyncSession,
    order_id,
    reason: str,
    inventory_item_id=None,
) -> WarrantyClaim:
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.id == order_id)
        .with_for_update()
    )
    if order is None or order.status != OrderStatus.FULFILLED or len(order.items) != 1:
        raise WarrantyError("Đơn này chưa được giao tài khoản")
    item = order.items[0]
    if item.warranty_days_snapshot <= 0:
        raise WarrantyError("Sản phẩm này không có thời hạn bảo hành")
    sold_items = await original_sold_items(session, order.id)
    if inventory_item_id is not None:
        selected = next((stock for stock in sold_items if stock.id == inventory_item_id), None)
        if selected is None:
            raise WarrantyError("Tài khoản không thuộc đơn này")
    elif len(sold_items) == 1:
        selected = sold_items[0]
    elif len(sold_items) > 1:
        raise WarrantyError("Hãy chọn tài khoản cần bảo hành trong đơn")
    else:
        selected = None
    coverage = (
        await session.scalar(
            select(WarrantyCoverage)
            .where(WarrantyCoverage.original_inventory_item_id == selected.id)
            .with_for_update()
        )
        if selected is not None
        else None
    )
    if coverage is None and item.quantity == 1:
        coverage = await session.scalar(
            select(WarrantyCoverage)
            .where(WarrantyCoverage.order_item_id == item.id)
            .with_for_update()
        )
    if coverage is None:
        delivery = await session.scalar(
            select(Delivery)
            .where(Delivery.order_id == order.id, Delivery.status == DeliveryStatus.SENT)
            .order_by(Delivery.sent_at)
            .limit(1)
        )
        if delivery is None or delivery.inventory_item_id is None:
            raise WarrantyError("Chưa tìm thấy tài khoản đã giao")
        selected_id = selected.id if selected is not None else delivery.inventory_item_id
        start = order.delivered_at or delivery.sent_at
        if start is None:
            raise WarrantyError("Chưa rõ thời điểm giao hàng")
        coverage = WarrantyCoverage(
            order_id=order.id,
            order_item_id=item.id,
            current_inventory_item_id=selected_id,
            original_inventory_item_id=selected_id,
            warranty_started_at=start,
            warranty_expires_at=_utc(start) + timedelta(days=item.warranty_days_snapshot),
        )
        session.add(coverage)
        await session.flush()
    if coverage.refunded_at is not None:
        raise WarrantyError("Đơn này đã được hoàn tiền")
    if _utc(coverage.warranty_expires_at) <= datetime.now(UTC):
        raise WarrantyError("Thời hạn bảo hành đã kết thúc")
    open_statuses = [
        WarrantyStatus.OPEN,
        WarrantyStatus.NEED_INFO,
        WarrantyStatus.WAITING_STOCK,
        WarrantyStatus.REPLACEMENT_PENDING,
        WarrantyStatus.REPLACEMENT_SENDING,
        WarrantyStatus.REPLACEMENT_REVIEW,
        WarrantyStatus.REFUND_PENDING,
    ]
    existing = await session.scalar(
        select(WarrantyClaim.id).where(
            WarrantyClaim.coverage_id == coverage.id,
            WarrantyClaim.status.in_(open_statuses),
        )
    )
    if existing is not None:
        raise WarrantyError("Đơn này đang có phiếu bảo hành chưa xử lý xong")
    clean_reason = reason.strip()
    if len(clean_reason) < 5 or len(clean_reason) > 2000:
        raise WarrantyError("Hãy nhập lý do bảo hành từ 5 đến 2.000 ký tự")
    claim = WarrantyClaim(
        coverage_id=coverage.id,
        order_id=order.id,
        status=WarrantyStatus.OPEN,
        reason=clean_reason,
        old_inventory_item_id=coverage.current_inventory_item_id,
    )
    session.add(claim)
    await session.flush()
    await add_admin_notification(
        session,
        store_id=order.store_id,
        bot_instance_id=order.bot_instance_id,
        category="ORDER",
        title=f"Phiếu bảo hành {order.order_code}",
        message=clean_reason[:300],
        entity_type="order",
        entity_id=order.id,
    )
    return claim


async def start_replacement(
    session: AsyncSession, claim_id, mode: ReplacementWarrantyMode
) -> WarrantyClaim:
    claim = await session.scalar(
        select(WarrantyClaim).where(WarrantyClaim.id == claim_id).with_for_update()
    )
    if claim is None or claim.status not in {WarrantyStatus.OPEN, WarrantyStatus.WAITING_STOCK}:
        raise WarrantyError("Phiếu không còn chờ đổi tài khoản")
    coverage = await session.scalar(
        select(WarrantyCoverage).where(WarrantyCoverage.id == claim.coverage_id).with_for_update()
    )
    if coverage is None or coverage.refunded_at is not None:
        raise WarrantyError("Quyền bảo hành không còn hiệu lực")
    old_item = await session.get(InventoryItem, coverage.current_inventory_item_id)
    candidate_id = (
        select(InventoryItem.id)
        .where(
            InventoryItem.product_id == old_item.product_id,
            InventoryItem.status == InventoryStatus.AVAILABLE,
        )
        .order_by(InventoryItem.created_at)
        .limit(1)
        .scalar_subquery()
    )
    claimed_id = await session.scalar(
        update(InventoryItem)
        .where(
            InventoryItem.id == candidate_id,
            InventoryItem.status == InventoryStatus.AVAILABLE,
        )
        .values(status=InventoryStatus.RESERVED, reserved_order_id=claim.order_id)
        .returning(InventoryItem.id)
        .execution_options(synchronize_session="fetch")
    )
    if claimed_id is None:
        claim.status = WarrantyStatus.WAITING_STOCK
        return claim
    claim.replacement_inventory_item_id = claimed_id
    claim.replacement_mode = mode
    claim.status = WarrantyStatus.REPLACEMENT_PENDING
    return claim


async def prepare_refund(
    session: AsyncSession,
    claim_id,
    *,
    amount_vnd: int,
    bank_name: str,
    account_number: str,
    account_holder: str,
) -> WarrantyRefund:
    claim = await session.scalar(
        select(WarrantyClaim).where(WarrantyClaim.id == claim_id).with_for_update()
    )
    if claim is None or claim.status not in {WarrantyStatus.OPEN, WarrantyStatus.WAITING_STOCK}:
        raise WarrantyError("Phiếu không còn chờ hoàn tiền")
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.id == claim.order_id)
        .with_for_update()
    )
    max_refund = order.items[0].unit_price_vnd
    if amount_vnd < 1 or amount_vnd > max_refund:
        raise WarrantyError("Số tiền hoàn phải nằm trong giá khách đã trả cho sản phẩm")
    clean_bank = bank_name.strip()
    clean_account = account_number.strip()
    clean_holder = account_holder.strip()
    if not clean_bank or not clean_holder or not clean_account.isdigit() or len(clean_account) < 6:
        raise WarrantyError("Thông tin tài khoản ngân hàng nhận tiền chưa hợp lệ")
    refund = WarrantyRefund(
        claim_id=claim.id,
        order_id=order.id,
        amount_vnd=amount_vnd,
        bank_details_encrypted=encrypt_secret(f"{clean_bank}\n{clean_account}\n{clean_holder}"),
        bank_account_last4=clean_account[-4:],
    )
    session.add(refund)
    claim.status = WarrantyStatus.REFUND_PENDING
    await session.flush()
    return refund


async def confirm_bank_refund(session: AsyncSession, claim_id, transfer_reference: str):
    claim = await session.scalar(
        select(WarrantyClaim).where(WarrantyClaim.id == claim_id).with_for_update()
    )
    if claim is None or claim.status != WarrantyStatus.REFUND_PENDING:
        raise WarrantyError("Phiếu không còn chờ xác nhận chuyển khoản")
    refund = await session.scalar(
        select(WarrantyRefund).where(WarrantyRefund.claim_id == claim.id).with_for_update()
    )
    reference = transfer_reference.strip()
    if refund is None or refund.transferred_at is not None or len(reference) < 4:
        raise WarrantyError("Cần mã giao dịch chuyển khoản hợp lệ")
    now = datetime.now(UTC)
    refund.transfer_reference = reference[:120]
    refund.transferred_at = now
    claim.status = WarrantyStatus.REFUNDED
    claim.closed_at = now
    coverage = await session.get(WarrantyCoverage, claim.coverage_id)
    coverage.refunded_at = now
    return refund


async def reject_claim(session: AsyncSession, claim_id, reason: str) -> None:
    claim = await session.scalar(
        select(WarrantyClaim).where(WarrantyClaim.id == claim_id).with_for_update()
    )
    if claim is None or claim.status not in {
        WarrantyStatus.OPEN,
        WarrantyStatus.WAITING_STOCK,
        WarrantyStatus.NEED_INFO,
    }:
        raise WarrantyError("Phiếu không còn chờ quyết định")
    if len(reason.strip()) < 5:
        raise WarrantyError("Cần nêu lý do từ chối")
    claim.status = WarrantyStatus.REJECTED
    claim.resolution_note = reason.strip()[:2000]
    claim.closed_at = datetime.now(UTC)


async def _finish_replacement(session: AsyncSession, claim: WarrantyClaim, sent_at: datetime):
    coverage = await session.get(WarrantyCoverage, claim.coverage_id)
    order = await session.scalar(
        select(Order).options(selectinload(Order.items)).where(Order.id == claim.order_id)
    )
    stock = await session.get(InventoryItem, claim.replacement_inventory_item_id)
    if claim.replacement_mode == ReplacementWarrantyMode.RESTART:
        coverage.warranty_started_at = sent_at
        coverage.warranty_expires_at = sent_at + timedelta(
            days=order.items[0].warranty_days_snapshot
        )
    coverage.current_inventory_item_id = stock.id
    stock.status = InventoryStatus.SOLD
    stock.sold_order_id = order.id
    stock.reserved_order_id = None
    claim.status = WarrantyStatus.REPLACED
    claim.replacement_sent_at = sent_at
    claim.closed_at = sent_at


async def resolve_replacement_review(session: AsyncSession, claim_id, delivered: bool):
    claim = await session.scalar(
        select(WarrantyClaim)
        .where(
            WarrantyClaim.id == claim_id,
            WarrantyClaim.status == WarrantyStatus.REPLACEMENT_REVIEW,
        )
        .with_for_update()
    )
    if claim is None:
        raise WarrantyError("Phiếu không còn cần kiểm tra giao tài khoản")
    if delivered:
        await _finish_replacement(session, claim, datetime.now(UTC))
    else:
        claim.status = WarrantyStatus.REPLACEMENT_PENDING
        claim.resolution_note = "Đã xác minh khách chưa nhận; gửi lại"
    return claim


async def process_warranty_replacements() -> int:
    async with SessionLocal() as session:
        stale = list(
            await session.scalars(
                select(WarrantyClaim.id)
                .where(
                    WarrantyClaim.status == WarrantyStatus.REPLACEMENT_SENDING,
                    WarrantyClaim.updated_at <= datetime.now(UTC) - timedelta(minutes=5),
                )
                .limit(20)
            )
        )
        for claim_id in stale:
            await session.execute(
                update(WarrantyClaim)
                .where(
                    WarrantyClaim.id == claim_id,
                    WarrantyClaim.status == WarrantyStatus.REPLACEMENT_SENDING,
                )
                .values(
                    status=WarrantyStatus.REPLACEMENT_REVIEW,
                    resolution_note="Gửi Telegram bị gián đoạn; kiểm tra trước khi xử lý tiếp",
                )
            )
        ids = list(
            await session.scalars(
                select(WarrantyClaim.id)
                .where(WarrantyClaim.status == WarrantyStatus.REPLACEMENT_PENDING)
                .order_by(WarrantyClaim.created_at)
                .limit(10)
            )
        )
        await session.commit()
    count = 0
    for claim_id in ids:
        async with SessionLocal() as session:
            claimed = await session.scalar(
                update(WarrantyClaim)
                .where(
                    WarrantyClaim.id == claim_id,
                    WarrantyClaim.status == WarrantyStatus.REPLACEMENT_PENDING,
                )
                .values(
                    status=WarrantyStatus.REPLACEMENT_SENDING,
                    replacement_attempts=WarrantyClaim.replacement_attempts + 1,
                )
                .returning(WarrantyClaim.id)
            )
            if claimed is None:
                continue
            claim = await session.get(WarrantyClaim, claim_id)
            order = await session.scalar(
                select(Order)
                .options(selectinload(Order.items), selectinload(Order.user))
                .where(Order.id == claim.order_id)
            )
            stock = await session.get(InventoryItem, claim.replacement_inventory_item_id)
            payload = decrypt_secret(stock.encrypted_payload)
            await session.commit()
        term_text = (
            "Bảo hành mới từ ngày giao tài khoản thay thế."
            if claim.replacement_mode == ReplacementWarrantyMode.RESTART
            else "Giữ nguyên hạn bảo hành cũ."
        )
        text = (
            f"🛡 <b>Đổi tài khoản bảo hành · {html.escape(order.order_code)}</b>\n"
            f"📦 {html.escape(order.items[0].product_name_snapshot)}\n"
            f"{term_text}"
        )
        try:
            await send_for_bot_user(
                bot_instance_id=order.bot_instance_id,
                user_id=order.user_id,
                fallback_chat_id=order.user.telegram_chat_id,
                text=text,
                document=BufferedInputFile(
                    payload.encode("utf-8"), filename=f"{order.order_code}-doi-bao-hanh.txt"
                ),
            )
        except Exception:
            async with SessionLocal() as session:
                await session.execute(
                    update(WarrantyClaim)
                    .where(
                        WarrantyClaim.id == claim_id,
                        WarrantyClaim.status == WarrantyStatus.REPLACEMENT_SENDING,
                    )
                    .values(
                        status=WarrantyStatus.REPLACEMENT_REVIEW,
                        resolution_note="Chưa rõ Telegram đã nhận tài khoản; cần kiểm tra",
                    )
                )
                await session.commit()
            logger.warning("Cần kiểm tra việc giao bảo hành %s", claim_id)
            continue
        now = datetime.now(UTC)
        async with SessionLocal() as session:
            claim = await session.scalar(
                select(WarrantyClaim)
                .where(
                    WarrantyClaim.id == claim_id,
                    WarrantyClaim.status == WarrantyStatus.REPLACEMENT_SENDING,
                )
                .with_for_update()
            )
            if claim is None:
                continue
            order = await session.scalar(
                select(Order).options(selectinload(Order.user)).where(Order.id == claim.order_id)
            )
            await _finish_replacement(session, claim, now)
            await session.commit()
        if len(payload) < 3000:
            try:
                await send_for_bot_user(
                    bot_instance_id=order.bot_instance_id,
                    user_id=order.user_id,
                    fallback_chat_id=order.user.telegram_chat_id,
                    text=f"🔐 Tài khoản thay thế: <code>{html.escape(payload)}</code>",
                )
            except Exception:
                logger.warning("Đã giao file bảo hành nhưng thiếu bản sao tin %s", claim_id)
        count += 1
    return count


async def run_warranty_worker() -> None:
    while running():
        try:
            await process_warranty_replacements()
        except Exception:
            logger.exception("Xử lý giao bảo hành thất bại")
        await pause(10)
