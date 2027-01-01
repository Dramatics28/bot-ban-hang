"""Fetch account data only for paid orders, then hand it to normal delivery."""

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app import ext
from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import SessionLocal
from app.models.catalog import Product, ProductType
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import AdminNotification
from app.models.payment import ServiceWorkOrder, ServiceWorkStatus
from app.services.run_window import pause, running
from app.services.safe_http import SafeTransport, UnsafeAddress, check_url

logger = logging.getLogger(__name__)


def validate_account_url(value: str) -> str:
    """Link API tài khoản: https tới tên miền công khai; phần riêng khai báo nguồn thì chỉ nhận đúng
    nguồn đó."""
    url = value.strip()
    parsed = urlsplit(url)
    hosts = ext.account_hosts()
    if hosts:
        path = hosts.get(parsed.hostname or "")
        if (
            parsed.scheme != "https"
            or path is None
            or parsed.port not in (None, 443)
            or not parsed.path.startswith(path)
            or not parsed.path[len(path):]
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError("Link tài khoản không đúng nguồn đã khai báo")
        return url
    try:
        check_url(url.partition("?")[0])
    except UnsafeAddress:
        raise ValueError("Link tài khoản phải có dạng https://tên-miền/…") from None
    if parsed.fragment:
        raise ValueError("Link tài khoản phải có dạng https://tên-miền/…")
    return url


def format_account_response(payload: object) -> str:
    """Nguồn trả {"accounts": [{"username", "password", "note"}]}; note không bắt buộc."""
    if not isinstance(payload, dict):
        raise ValueError("Nguồn trả dữ liệu không hợp lệ")
    if payload.get("status") in (False, "error", "failed"):
        raise ValueError("Nguồn báo chưa thể cấp tài khoản")
    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        raise ValueError("Nguồn chưa trả tài khoản; cần kiểm tra đơn")
    labels = ext.account_labels()
    result = []
    for index, account in enumerate(accounts, 1):
        if not isinstance(account, dict):
            raise ValueError("Nguồn trả tài khoản không hợp lệ")
        if not str(account.get("username") or "").strip() or not str(account.get("password") or "").strip():
            raise ValueError("Nguồn trả tài khoản thiếu ID hoặc mật khẩu")
        lines = [f"Tài khoản {index}"] if len(accounts) > 1 else []
        for key, label in labels:
            value = account.get(key)
            if value is not None and str(value).strip():
                lines.append(f"{label}: {str(value).strip()}")
        result.append("\n".join(lines))
    return "\n\n".join(result)


async def fetch_account_result(url: str) -> str:
    validate_account_url(url)
    try:
        # link tự nhập: kiểm IP thật của tên miền trước khi gọi; nguồn khai báo sẵn thì gọi thẳng
        transport = None if ext.account_hosts() else SafeTransport()
        async with httpx.AsyncClient(
            timeout=12, follow_redirects=False, transport=transport
        ) as client:
            response = await client.get(url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise ValueError(f"Nguồn trả HTTP {response.status_code}")
        if len(response.content) > 100_000:
            raise ValueError("Nguồn trả dữ liệu quá lớn")
        return format_account_response(response.json())
    except (httpx.RequestError, ValueError) as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError("Không kết nối được nguồn tài khoản") from None


async def process_account_jobs() -> int:
    cutoff = datetime.now(UTC) - timedelta(minutes=3)
    async with SessionLocal() as session:
        stale = list(await session.scalars(
            select(ServiceWorkOrder)
            .join(Order, Order.id == ServiceWorkOrder.order_id)
            .join(OrderItem, OrderItem.order_id == Order.id)
            .join(Product, Product.id == OrderItem.product_id)
            .where(Product.product_type == ProductType.API_ACCOUNT,
                   ServiceWorkOrder.status == ServiceWorkStatus.FETCHING,
                   ServiceWorkOrder.updated_at <= cutoff)
            .limit(20)
        ))
        for job in stale:
            job.status = ServiceWorkStatus.REVIEW
            job.last_error = "Nguồn trả kết quả không rõ sau khi tiến trình bị gián đoạn"
            order = await session.get(Order, job.order_id)
            if order is not None:
                session.add(AdminNotification(
                    store_id=order.store_id, bot_instance_id=order.bot_instance_id,
                    category="SYSTEM", severity="ERROR",
                    title=f"Cần kiểm tra giao tài khoản {order.order_code}",
                    message="Tiến trình lấy tài khoản bị gián đoạn. Kiểm tra nguồn và khách trước khi xử lý tiếp.",
                    entity_type="order", entity_id=order.id, is_read=False, telegram_pending=True,
                ))
        candidates = list(await session.scalars(
            select(ServiceWorkOrder.id)
            .join(Order, Order.id == ServiceWorkOrder.order_id)
            .join(OrderItem, OrderItem.order_id == Order.id)
            .join(Product, Product.id == OrderItem.product_id)
            .where(Product.product_type == ProductType.API_ACCOUNT,
                   Order.status == OrderStatus.PAID,
                   ServiceWorkOrder.status == ServiceWorkStatus.READY)
            .order_by(ServiceWorkOrder.updated_at).limit(10)
        ))
        ids = []
        for job_id in candidates:
            claimed = await session.scalar(
                update(ServiceWorkOrder)
                .where(ServiceWorkOrder.id == job_id,
                       ServiceWorkOrder.status == ServiceWorkStatus.READY)
                .values(status=ServiceWorkStatus.FETCHING,
                        attempts=ServiceWorkOrder.attempts + 1,
                        last_error=None)
                .returning(ServiceWorkOrder.id)
            )
            if claimed is not None:
                ids.append(claimed)
        await session.commit()
        jobs = list(await session.scalars(
            select(ServiceWorkOrder)
            .options(selectinload(ServiceWorkOrder.order).selectinload(Order.items))
            .where(ServiceWorkOrder.id.in_(ids))
        ))
    for job in jobs:
        async with SessionLocal() as session:
            product = await session.get(Product, job.order.items[0].product_id)
            encrypted_url = product.external_account_url_encrypted if product else None
        try:
            if not encrypted_url:
                raise ValueError("Sản phẩm chưa có link nguồn tài khoản")
            result = await fetch_account_result(decrypt_secret(encrypted_url))
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "Không đọc được kết quả từ nguồn"
            async with SessionLocal() as session:
                changed = await session.scalar(
                    update(ServiceWorkOrder)
                    .where(ServiceWorkOrder.id == job.id,
                           ServiceWorkOrder.status == ServiceWorkStatus.FETCHING,
                           ServiceWorkOrder.attempts == job.attempts)
                    .values(status=ServiceWorkStatus.FAILED, last_error=reason[:500])
                    .returning(ServiceWorkOrder.id)
                )
                if changed is not None:
                    session.add(AdminNotification(
                        store_id=job.order.store_id,
                        bot_instance_id=job.order.bot_instance_id,
                        category="SYSTEM", severity="ERROR",
                        title=f"Cần giao tài khoản {job.order.order_code}",
                        message=f"Đã nhận tiền nhưng chưa lấy được tài khoản: {reason}",
                        entity_type="order", entity_id=job.order.id, is_read=False,
                        telegram_pending=True,
                    ))
                await session.commit()
            continue
        async with SessionLocal() as session:
            await session.execute(
                update(ServiceWorkOrder)
                .where(ServiceWorkOrder.id == job.id,
                       ServiceWorkOrder.status == ServiceWorkStatus.FETCHING,
                       ServiceWorkOrder.attempts == job.attempts)
                .values(status=ServiceWorkStatus.SUBMITTED,
                        result_encrypted=encrypt_secret(result))
            )
            await session.commit()
    return len(jobs)


async def run_account_worker() -> None:
    while running():
        try:
            await process_account_jobs()
        except Exception:
            # Do not log the URL or response, which may contain account credentials.
            logger.error("Tác vụ lấy tài khoản API gặp lỗi; kiểm tra trạng thái đơn trong quản trị")
        await pause(3)
