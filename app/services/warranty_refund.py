"""Hoàn tiền bảo hành kiểu gọn: hoàn vào số dư bot, hoặc chuyển khoản theo
ảnh QR khách gửi (không bắt nhập ngân hàng / số tài khoản / chủ tài khoản).

Vẫn ghi WarrantyRefund như hoàn chuyển khoản cũ để doanh thu thuần và lãi đơn trừ đúng một lần:
- số dư bot: bank_account_last4 = "VI", ghi luôn transferred_at; ví khách được cộng với khoá
  `warranty-wallet:<claim>` (lãi đơn bỏ qua khoá này vì đã tính qua WarrantyRefund).
- QR: bank_account_last4 = "QR", ảnh QR lưu mã hoá ở WarrantyAttachment kind REFUND_QR, chờ admin
  chuyển rồi bấm "Đã chuyển khoản" (confirm_bank_refund như cũ).
"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import encrypt_blob, encrypt_secret
from app.models.order import Order
from app.models.warranty import (
    WarrantyAttachment,
    WarrantyAttachmentKind,
    WarrantyClaim,
    WarrantyCoverage,
    WarrantyRefund,
    WarrantyStatus,
)
from app.services.supplier_orders import _credit_wallet
from app.services.warranty import MAX_WARRANTY_ATTACHMENT_BYTES, WarrantyError

WALLET_MARK = "VI"
QR_MARK = "QR"
WALLET_KEY = "warranty-wallet:"


def qr_mime(content: bytes) -> str:
    if not content or len(content) > MAX_WARRANTY_ATTACHMENT_BYTES:
        raise WarrantyError("Ảnh QR phải có nội dung và không quá 5 MB")
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    raise WarrantyError("Ảnh QR phải là JPG, PNG hoặc WEBP")


async def _open_claim_and_order(session: AsyncSession, claim_id, amount_vnd: int):
    claim = await session.scalar(
        select(WarrantyClaim).where(WarrantyClaim.id == claim_id).with_for_update()
    )
    if claim is None or claim.status not in {WarrantyStatus.OPEN, WarrantyStatus.WAITING_STOCK}:
        raise WarrantyError("Phiếu không còn chờ hoàn tiền")
    order = await session.scalar(
        select(Order).options(selectinload(Order.items)).where(Order.id == claim.order_id)
    )
    if amount_vnd < 1 or amount_vnd > order.items[0].unit_price_vnd:
        raise WarrantyError("Số tiền hoàn phải nằm trong giá khách đã trả cho sản phẩm")
    return claim, order


async def refund_to_wallet(session: AsyncSession, claim_id, amount_vnd: int) -> Order:
    """Hoàn ngay vào số dư bot của khách; phiếu đóng luôn. Không commit."""
    claim, order = await _open_claim_and_order(session, claim_id, amount_vnd)
    now = datetime.now(UTC)
    session.add(
        WarrantyRefund(
            claim_id=claim.id,
            order_id=order.id,
            amount_vnd=amount_vnd,
            bank_details_encrypted=encrypt_secret("Số dư bot"),
            bank_account_last4=WALLET_MARK,
            transfer_reference="Số dư bot",
            transferred_at=now,
        )
    )
    await _credit_wallet(
        session, order, amount_vnd, f"{WALLET_KEY}{claim.id}",
        f"Hoàn tiền bảo hành · {order.order_code}",
    )
    claim.status = WarrantyStatus.REFUNDED
    claim.closed_at = now
    coverage = await session.get(WarrantyCoverage, claim.coverage_id)
    coverage.refunded_at = now
    await session.flush()
    return order


async def refund_by_qr(
    session: AsyncSession, claim_id, amount_vnd: int, qr: bytes, uploaded_by: str
) -> None:
    """Lập phiếu chờ chuyển khoản theo ảnh QR khách gửi. Không commit."""
    mime = qr_mime(qr)
    claim, order = await _open_claim_and_order(session, claim_id, amount_vnd)
    session.add(
        WarrantyRefund(
            claim_id=claim.id,
            order_id=order.id,
            amount_vnd=amount_vnd,
            bank_details_encrypted=encrypt_secret("QR"),
            bank_account_last4=QR_MARK,
        )
    )
    session.add(
        WarrantyAttachment(
            claim_id=claim.id,
            kind=WarrantyAttachmentKind.REFUND_QR,
            filename="qr-hoan-tien." + mime.split("/")[1],
            mime_type=mime,
            content_encrypted=encrypt_blob(qr),
            uploaded_by=uploaded_by[:120],
        )
    )
    claim.status = WarrantyStatus.REFUND_PENDING
    await session.flush()
