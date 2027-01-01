"""Đơn hàng: danh sách (lọc, tìm, xuất CSV) và chi tiết đơn.

Thao tác (giao kết quả dịch vụ, xử lý đơn "cần kiểm tra đã gửi chưa") gọi lại đúng hàm của web cũ
trong app/web/admin.py, không viết lại logic giao hàng hay tiền.
"""

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import ext
from app.core.security import decrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.catalog import Category, InventoryItem, Product
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import BotInstance
from app.models.payment import (
    Delivery,
    DeliveryStatus,
    LedgerEntryType,
    ServiceWorkOrder,
    ServiceWorkStatus,
    WalletLedger,
)
from app.models.supplier import SupplierConnection, SupplierOrder, SupplierOrderStatus
from app.models.user import User
from app.models.warranty import (
    WarrantyClaim,
    WarrantyCoverage,
    WarrantyRefund,
    WarrantyStatus,
)
from app.services import supplier_orders
from app.services.admin_overview import waiting_condition
from app.services.order_info import customer_info_html
from app.services.revenue_summary import recovered_cost
from app.services.warranty import original_sold_items
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import VN, Checked, Owner, P, dt, render, scope_bot_id
from app.web.moi.images import has_picture_sql

Session = Annotated[AsyncSession, Depends(get_session)]
PAGE = 25

STATUS = {
    OrderStatus.PENDING_PAYMENT: ("Chờ thanh toán", "warn"),
    OrderStatus.PAID: ("Đã thanh toán", "warn"),
    OrderStatus.FULFILLED: ("Đã giao", "ok"),
    OrderStatus.EXPIRED: ("Hết hạn", "idle"),
    OrderStatus.CANCELLED: ("Đã huỷ", "idle"),
    OrderStatus.PAID_OUT_OF_STOCK: ("Đã hoàn tiền vào ví", "warn"),
}
# ô lọc Trạng thái: khoá trên URL -> trạng thái đơn
STATUS_FILTER = {
    "cho-thanh-toan": OrderStatus.PENDING_PAYMENT,
    "dang-xu-ly": OrderStatus.PAID,
    "da-giao": OrderStatus.FULFILLED,
    "het-hang": OrderStatus.PAID_OUT_OF_STOCK,
    "da-huy": OrderStatus.CANCELLED,
    "het-han": OrderStatus.EXPIRED,
}
TIME_FILTER = {"30": "30 ngày", "hom-nay": "Hôm nay", "7": "7 ngày", "tat-ca": "Tất cả"}
JOB_LABEL = {
    ServiceWorkStatus.WAITING_PAYMENT: "Chờ thanh toán",
    ServiceWorkStatus.READY: "Đã thanh toán · chờ xử lý",
    ServiceWorkStatus.FETCHING: "Đang lấy tài khoản từ API",
    ServiceWorkStatus.SUBMITTED: "Đang gửi kết quả",
    ServiceWorkStatus.SENDING: "Đang gửi kết quả",
    ServiceWorkStatus.SENT: "Đã gửi kết quả",
    ServiceWorkStatus.FAILED: "Gửi thất bại",
    ServiceWorkStatus.REVIEW: "Cần kiểm tra đã gửi hay chưa",
    ServiceWorkStatus.CANCELLED: "Đã hết hạn",
}
AUDIT_LABEL = {
    "SERVICE_RESULT_SUBMITTED": "Admin gửi kết quả cho khách",
    "DELIVERY_REVIEW_RESOLVED": "Admin xử lý đơn cần kiểm tra",
    "SUPPLIER_REVIEW_RECOVERED": "Admin lấy hàng theo mã đơn nguồn",
}


def order_state(order: Order, job=None, delivery=None, source=None) -> tuple[str, str]:
    """(chữ, màu) trạng thái đơn — cùng thứ tự ưu tiên với cột Trạng thái của web cũ.
    source: SupplierOrder của đơn (nếu có); đơn nguồn chờ kiểm tra không hiện "Đã thanh toán"."""
    if order.status == OrderStatus.PAID and source and source.status == SupplierOrderStatus.REVIEW:
        return "Cần kiểm tra nguồn", "bad"
    if (job and job.status == ServiceWorkStatus.REVIEW) or (
        delivery and delivery.status == DeliveryStatus.REVIEW
    ):
        return "Cần kiểm tra giao hàng", "bad"
    if job and job.status == ServiceWorkStatus.FAILED:
        return "Cần xử lý giao hàng", "bad"
    if job and job.status == ServiceWorkStatus.READY and order.status == OrderStatus.PAID:
        if job.info_requested_at and not job.customer_info:
            return "Chờ khách gửi thông tin", "idle"
        return "Chờ xử lý", "warn"
    if job and job.status == ServiceWorkStatus.FETCHING:
        return "Đang lấy hàng từ API", "warn"
    if (job and job.status == ServiceWorkStatus.SENDING) or (
        delivery and delivery.status == DeliveryStatus.SENDING
    ):
        return "Đang gửi cho khách", "warn"
    return STATUS[order.status]


PROFIT_STATUSES = (OrderStatus.PAID, OrderStatus.FULFILLED)
# đơn hoàn cả tiền vào ví (hết hàng, dịch vụ không làm được): hiện tiền hoàn, không lãi
REFUNDED_STATUSES = (OrderStatus.PAID_OUT_OF_STOCK,)


async def order_profits(session: AsyncSession, orders: list[Order]) -> dict[uuid.UUID, dict]:
    """Lãi, hoàn tiền và bảo hành của từng đơn đã thanh toán.

    lãi = tiền khách trả − giá nhập − tiền đã hoàn (vào ví hoặc chuyển khoản bảo hành)
          + giá nhập nguồn trả lại khi hoàn bảo hành − giá nhập tài khoản đổi bảo hành.
    Giá nhập: đơn mua qua nguồn API lấy số nguồn thực trừ (actual_cost_vnd); còn lại lấy giá nhập
    chụp lúc bán (kho: giá nhập của tài khoản giao; giao tay: giá nhập của sản phẩm). Giá nhập 0,
    nguồn chưa trả hàng, hay tài khoản đổi bảo hành không có giá nhập = "chưa rõ" (lai None).
    Nguồn giao thiếu (supplier-partial) đã trừ sẵn vào total_vnd nên chỉ hiện, không trừ lần nữa.
    Đơn chưa thanh toán / huỷ / hết hạn không có trong kết quả.
    """
    shown = [o for o in orders if o.status in PROFIT_STATUSES + REFUNDED_STATUSES]
    ids = [o.id for o in shown]
    if not ids:
        return {}
    api_cost: dict[uuid.UUID, int | None] = {}
    for order_id, cost in await session.execute(
        select(SupplierOrder.order_id, SupplierOrder.actual_cost_vnd).where(
            SupplierOrder.order_id.in_(ids)
        )
    ):
        api_cost[order_id] = cost
    wallet: dict[uuid.UUID, list[int]] = {}  # [đã hoàn vào ví, phần đã trừ sẵn trong total_vnd]
    for order_id, amount, key in await session.execute(
        select(WalletLedger.order_id, WalletLedger.amount_vnd, WalletLedger.idempotency_key).where(
            WalletLedger.order_id.in_(ids),
            WalletLedger.amount_vnd > 0,
            WalletLedger.entry_type.in_([LedgerEntryType.REFUND, LedgerEntryType.ADJUSTMENT]),
        )
    ):
        if (key or "").startswith("warranty-wallet:"):
            continue  # hoàn bảo hành vào số dư: đã tính qua WarrantyRefund bên dưới
        row = wallet.setdefault(order_id, [0, 0])
        row[0] += int(amount)
        if (key or "").startswith("supplier-partial:"):
            row[1] += int(amount)
    bank: dict[uuid.UUID, list[int]] = {}  # [đã chuyển khoản, chờ chuyển]
    for order_id, amount, done in await session.execute(
        select(WarrantyRefund.order_id, WarrantyRefund.amount_vnd, WarrantyRefund.transferred_at)
        .where(WarrantyRefund.order_id.in_(ids))
    ):
        bank.setdefault(order_id, [0, 0])[0 if done else 1] += int(amount)
    swaps: dict[uuid.UUID, list] = {}  # [số lần đổi, tổng giá nhập, có tài khoản thiếu giá nhập]
    for order_id, cost in await session.execute(
        select(WarrantyClaim.order_id, InventoryItem.cost_vnd)
        .outerjoin(InventoryItem, InventoryItem.id == WarrantyClaim.replacement_inventory_item_id)
        .where(WarrantyClaim.order_id.in_(ids), WarrantyClaim.status == WarrantyStatus.REPLACED)
    ):
        row = swaps.setdefault(order_id, [0, 0, False])
        row[0] += 1
        row[1] += int(cost or 0)
        row[2] = row[2] or not cost
    out = {}
    for o in shown:
        hoan_vi, da_tru = wallet.get(o.id, [0, 0])
        hoan_ck, cho_hoan = bank.get(o.id, [0, 0])
        doi, doi_von, doi_chua_ro = swaps.get(o.id, [0, 0, False])
        info = {
            "hoan_vi": hoan_vi,
            "hoan_ck": hoan_ck,
            "hoan": hoan_vi + hoan_ck,
            "cho_hoan": cho_hoan,
            "doi": doi,
            "doi_von": doi_von,
            "von": None,
            "lai": None,
            "theo": "",
            "hoan_ca": o.status in REFUNDED_STATUSES,
        }
        out[o.id] = info
        if info["hoan_ca"]:
            continue
        if o.id in api_cost:
            cost, info["theo"] = api_cost[o.id] or None, "nguồn API"
        elif o.items and all(i.cost_price_vnd_snapshot > 0 for i in o.items):
            cost = sum(i.cost_price_vnd_snapshot * i.quantity for i in o.items)
            info["theo"] = "giá nhập lúc bán"
        else:
            cost = None
        info["von"] = cost
        if cost is not None and not doi_chua_ro:
            back = recovered_cost(hoan_ck, cost, o.total_vnd)  # nguồn đã hoàn tiền nhập
            info["lai"] = o.total_vnd - cost - (hoan_vi - da_tru) - hoan_ck + back - doi_von
    return out


def hue(text: str) -> int:
    return sum(map(ord, text or "")) * 37 % 360


def go(target: str) -> RedirectResponse:
    return RedirectResponse(target, status_code=303)


def bot_scope(request: Request) -> uuid.UUID | None:
    try:
        return uuid.UUID(scope_bot_id(request)) if scope_bot_id(request) else None
    except ValueError:
        return None


def list_filters(request: Request, q: str, tt: str, tg: str, loc: str, now: datetime) -> list:
    filters = []
    bot_id = bot_scope(request)
    if bot_id:
        filters.append(Order.bot_instance_id == bot_id)
    if loc == "giao-tay":
        filters.append(waiting_condition(now))
    elif loc == "api":
        filters.append(
            Order.id.in_(
                select(SupplierOrder.order_id).where(
                    SupplierOrder.status == SupplierOrderStatus.REVIEW
                )
            )
        )
    if tt in STATUS_FILTER:
        filters.append(Order.status == STATUS_FILTER[tt])
    if tg in ("hom-nay", "7", "30"):
        today = now.astimezone(VN).date()
        days = {"hom-nay": 0, "7": 6, "30": 29}[tg]
        since = datetime.combine(today - timedelta(days=days), datetime.min.time(), VN)
        filters.append(Order.created_at >= since.astimezone(UTC))
    text = q.strip()
    if text:
        like = f"%{text}%"
        code = "%" + "%".join(c for c in text.upper() if c.isalnum()) + "%"
        filters.append(
            or_(
                Order.order_code.ilike(like),
                func.replace(Order.order_code, "-", "").ilike(code),
                User.telegram_username.ilike(f"%{text.lstrip('@')}%"),
                User.first_name.ilike(like),
                cast(User.telegram_user_id, String).like(like),
                Order.items.any(OrderItem.product_name_snapshot.ilike(like)),
            )
        )
    return filters


async def jobs_for(session: AsyncSession, orders: list[Order]):
    ids = [o.id for o in orders]
    if not ids:
        return {}, {}
    jobs = {
        j.order_id: j
        for j in await session.scalars(
            select(ServiceWorkOrder).where(ServiceWorkOrder.order_id.in_(ids))
        )
    }
    deliveries = {
        d.order_id: d
        for d in await session.scalars(select(Delivery).where(Delivery.order_id.in_(ids)))
    }
    return jobs, deliveries


def default_time(loc: str, tg: str) -> str:
    # Tab Giao tay / API cần kiểm tra: đơn chờ có thể đã cũ, mặc định xem hết.
    if tg in TIME_FILTER:
        return tg
    return "tat-ca" if loc in ("giao-tay", "api") else "30"


@router.get("/don-hang")
async def orders_list(
    request: Request,
    identity: Owner,
    session: Session,
    q: Annotated[str, Query(max_length=100)] = "",
    tt: Annotated[str, Query(max_length=30)] = "",
    tg: Annotated[str, Query(max_length=10)] = "",
    loc: Annotated[str, Query(max_length=10)] = "",
    trang: Annotated[int, Query(ge=1, le=200)] = 1,
):
    now = datetime.now(UTC)
    loc = loc if loc in ("giao-tay", "api") else ""
    tg = default_time(loc, tg)
    filters = list_filters(request, q, tt, tg, loc, now)
    total = int(await session.scalar(select(func.count(Order.id)).join(User).where(*filters)) or 0)
    orders = list(
        await session.scalars(
            select(Order)
            .join(User)
            .options(selectinload(Order.user), selectinload(Order.items))
            .where(*filters)
            .order_by(Order.created_at.desc())
            .limit(PAGE * trang)
        )
    )
    jobs, deliveries = await jobs_for(session, orders)
    profits = await order_profits(session, orders)
    product_ids = {o.items[0].product_id for o in orders if o.items}
    with_image = (
        set(
            await session.scalars(
                select(Product.id)
                .outerjoin(Category, Category.id == Product.category_id)
                .where(
                    Product.id.in_(product_ids),
                    has_picture_sql(Product) | has_picture_sql(Category),
                )
            )
        )
        if product_ids
        else set()
    )
    source_jobs = (
        (
            await session.execute(
                select(SupplierOrder, SupplierConnection.display_name)
                .join(SupplierConnection, SupplierConnection.id == SupplierOrder.supplier_id)
                .where(SupplierOrder.order_id.in_([o.id for o in orders]))
            )
        ).all()
        if orders
        else []
    )
    supplier_rows = {so.order_id: name for so, name in source_jobs}
    sources = {so.order_id: so for so, _ in source_jobs}
    bot_id = bot_scope(request)
    scoped = (Order.bot_instance_id == bot_id,) if bot_id else ()
    n_manual = int(
        await session.scalar(select(func.count(Order.id)).where(waiting_condition(now), *scoped))
        or 0
    )
    n_api = int(
        await session.scalar(
            select(func.count(func.distinct(SupplierOrder.order_id)))
            .join(Order, Order.id == SupplierOrder.order_id)
            .where(SupplierOrder.status == SupplierOrderStatus.REVIEW, *scoped)
        )
        or 0
    )
    rows = []
    for o in orders:
        item = o.items[0] if o.items else None
        rows.append(
            {
                "o": o,
                "item": item,
                "img": item.product_id in with_image if item else False,
                "hue": hue(item.product_name_snapshot if item else ""),
                "state": order_state(o, jobs.get(o.id), deliveries.get(o.id), sources.get(o.id)),
                "src": supplier_rows.get(o.id),
                "pf": profits.get(o.id),
            }
        )
    keep = {"q": q, "tt": tt, "tg": tg, "loc": loc}
    more = urlencode({**{k: v for k, v in keep.items() if v}, "trang": trang + 1})
    csv_q = urlencode({k: v for k, v in keep.items() if v})
    return await render(
        request,
        session,
        identity,
        "don_hang.html",
        title="Đơn hàng",
        section="don-hang",
        rows=rows,
        total=total,
        q=q,
        tt=tt,
        tg=tg,
        loc=loc,
        n_manual=n_manual,
        n_api=n_api,
        more=more if PAGE * trang < total else "",
        csv_q=csv_q,
        STATUS_FILTER={k: STATUS[v][0] for k, v in STATUS_FILTER.items()},
        TIME_FILTER=TIME_FILTER,
    )


def csv_money(pf: dict | None, key: str):
    if pf is None or pf["hoan_ca"]:
        return ""
    return "chưa rõ" if pf[key] is None else pf[key]


@router.get("/don-hang.csv")
async def orders_csv(
    request: Request,
    _: Owner,
    session: Session,
    q: Annotated[str, Query(max_length=100)] = "",
    tt: Annotated[str, Query(max_length=30)] = "",
    tg: Annotated[str, Query(max_length=10)] = "",
    loc: Annotated[str, Query(max_length=10)] = "",
) -> Response:
    now = datetime.now(UTC)
    loc = loc if loc in ("giao-tay", "api") else ""
    filters = list_filters(request, q, tt, default_time(loc, tg), loc, now)
    orders = list(
        await session.scalars(
            select(Order)
            .join(User)
            .options(selectinload(Order.user), selectinload(Order.items))
            .where(*filters)
            .order_by(Order.created_at.desc())
            # shortcut: xuất tối đa 20.000 đơn một lần, nhiều hơn thì cần chia theo thời gian
            .limit(20000)
        )
    )
    bots = dict((await session.execute(select(BotInstance.id, BotInstance.display_name))).all())
    jobs, deliveries = await jobs_for(session, orders)
    profits = await order_profits(session, orders)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        [
            "Mã đơn",
            "Tạo lúc",
            "Thanh toán lúc",
            "Khách",
            "Username",
            "ID Telegram",
            "Sản phẩm",
            "Số lượng",
            "Giá trị (đ)",
            "Giá nhập (đ)",
            "Đã hoàn (đ)",
            "Lãi (đ)",
            "Trạng thái",
            "Bot",
        ]
    )
    for o in orders:
        item = o.items[0] if o.items else None
        pf = profits.get(o.id)
        writer.writerow(
            [
                o.order_code,
                dt(o.created_at, "%d/%m/%Y %H:%M"),
                dt(o.paid_at, "%d/%m/%Y %H:%M") if o.paid_at else "",
                o.user.first_name or "",
                o.user.telegram_username or "",
                o.user.telegram_user_id,
                item.product_name_snapshot if item else "",
                item.quantity if item else "",
                o.total_vnd,
                csv_money(pf, "von"),
                pf["hoan"] if pf and pf["hoan"] else "",
                csv_money(pf, "lai"),
                order_state(o, jobs.get(o.id), deliveries.get(o.id))[0],
                bots.get(o.bot_instance_id, ""),
            ]
        )
    name = f"don-hang-{now.astimezone(VN):%Y%m%d-%H%M}.csv"
    return Response(
        "﻿" + out.getvalue(),  # BOM để Excel đọc đúng tiếng Việt
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        },
    )


async def delivered_accounts(session: AsyncSession, order: Order, delivery: Delivery) -> list[dict]:
    """Tài khoản đã giao (kho) — như web cũ: có đổi bảo hành thì hiện tài khoản hiện tại."""
    coverage = {
        c.original_inventory_item_id: c
        for c in await session.scalars(
            select(WarrantyCoverage).where(WarrantyCoverage.order_id == order.id)
        )
    }
    stocks = await original_sold_items(session, order.id)
    if not stocks and delivery.inventory_item is not None:
        stocks = [delivery.inventory_item]
    accounts = []
    for stock in stocks:
        cover = coverage.get(stock.id)
        current = (
            await session.get(InventoryItem, cover.current_inventory_item_id) if cover else stock
        )
        if cover and cover.refunded_at:
            accounts.append({"label": "Đã hoàn tiền", "text": "", "id": current.id})
            continue
        try:
            text = decrypt_secret(current.encrypted_payload)
        except Exception:
            text = "[Không đọc được tài khoản; kiểm tra khoá mã hoá]"
        label = "Đã thay thế" if current.id != stock.id else "Đã giao"
        accounts.append({"label": label, "text": text, "id": current.id})
    return accounts


@router.get("/don-hang/{order_id}")
async def order_detail(request: Request, identity: Owner, session: Session, order_id: uuid.UUID):
    order = await session.scalar(
        select(Order)
        .options(selectinload(Order.user), selectinload(Order.items))
        .where(Order.id == order_id)
    )
    if order is None:
        raise HTTPException(404, "Không tìm thấy đơn hàng")
    job = await session.scalar(
        select(ServiceWorkOrder).where(ServiceWorkOrder.order_id == order.id)
    )
    delivery = await session.scalar(
        select(Delivery)
        .options(selectinload(Delivery.inventory_item))
        .where(Delivery.order_id == order.id)
    )
    supplier = (
        await session.execute(
            select(SupplierOrder, SupplierConnection.display_name)
            .join(SupplierConnection, SupplierConnection.id == SupplierOrder.supplier_id)
            .where(SupplierOrder.order_id == order.id)
            .order_by(SupplierOrder.created_at.desc())
            .limit(1)
        )
    ).first()
    can_recover = can_manual = False
    if supplier and supplier[0].status == SupplierOrderStatus.REVIEW:
        conn = await session.get(SupplierConnection, supplier[0].supplier_id)
        can_recover = bool(conn and supplier_orders.can_lookup(conn.provider_code))
        can_manual = True
    bot = await session.get(BotInstance, order.bot_instance_id) if order.bot_instance_id else None
    item = order.items[0] if order.items else None
    product = await session.get(Product, item.product_id) if item else None
    category = await session.get(Category, product.category_id) if product else None

    result = ""
    if job and job.status == ServiceWorkStatus.SENT and job.result_encrypted:
        try:
            result = decrypt_secret(job.result_encrypted)
            for service in ext.services():
                result, _ = service.split_result(result)
        except Exception:
            result = "[Không đọc được kết quả; kiểm tra khoá mã hoá]"
    accounts = (
        await delivered_accounts(session, order, delivery)
        if delivery and delivery.status == DeliveryStatus.SENT
        else []
    )
    review = (job and job.status == ServiceWorkStatus.REVIEW) or (
        delivery and delivery.status == DeliveryStatus.REVIEW
    )
    timeline = [(order.created_at, "Tạo đơn")]
    if order.paid_at:
        timeline.append((order.paid_at, "Khách thanh toán"))
    logs = list(
        await session.scalars(
            select(AuditLog)
            .where(
                AuditLog.entity_type == "order",
                AuditLog.entity_id == order.id,
                AuditLog.action.in_([*AUDIT_LABEL, "SUPPLIER_SOURCE_SWITCHED"]),
            )
            .order_by(AuditLog.created_at)
        )
    )
    if supplier:
        so, name = supplier
        # nguồn từ chối thì bot chuyển nguồn ngay trên đơn này: dòng đầu là nguồn thử đầu tiên
        first = next(
            (x.details.get("from") for x in logs if x.action == "SUPPLIER_SOURCE_SWITCHED"), name
        )
        timeline.append((so.created_at, f"Mua từ nguồn {first}"))
        if so.completed_at:
            timeline.append((so.completed_at, f"Nguồn {name} trả hàng"))
    for log in logs:
        if log.action == "SUPPLIER_SOURCE_SWITCHED":
            d = log.details or {}
            timeline.append((
                log.created_at,
                f"Nguồn {d.get('from')} {d.get('reason')}: chuyển sang nguồn {d.get('to')}",
            ))
        else:
            timeline.append((log.created_at, AUDIT_LABEL[log.action]))
    if order.delivered_at:
        timeline.append((order.delivered_at, "Đã giao hàng cho khách"))
    if order.status == OrderStatus.EXPIRED:
        timeline.append((order.expires_at, "Hết hạn thanh toán"))
    elif order.status == OrderStatus.CANCELLED:
        timeline.append((order.updated_at, "Khách huỷ đơn"))
    elif order.status == OrderStatus.PAID_OUT_OF_STOCK:
        timeline.append((order.paid_at, "Đã hoàn tiền vào ví khách"))
    timeline.sort(key=lambda x: (x[0] is None, x[0] or datetime.min.replace(tzinfo=UTC)))
    return await render(
        request,
        session,
        identity,
        "don_chi_tiet.html",
        title=order.order_code,
        section="don-hang",
        order=order,
        pf=(await order_profits(session, [order])).get(order.id),
        item=item,
        product=product,
        category=category,
        bot=bot,
        job=job,
        job_label=JOB_LABEL.get(job.status) if job else "",
        can_submit=bool(job and job.status in (ServiceWorkStatus.READY, ServiceWorkStatus.FAILED)),
        job_extra=("".join(s.order_html(job) for s in ext.services()) + customer_info_html(job))
        if job
        else "",
        delivery=delivery,
        result=result,
        accounts=accounts,
        review=review,
        supplier=supplier,
        can_recover=can_recover,
        can_manual=can_manual,
        state=order_state(order, job, delivery, supplier[0] if supplier else None),
        timeline=timeline,
        warranty=order.status == OrderStatus.FULFILLED and item and bool(item.warranty_span),
    )


async def _call_old(order_id: uuid.UUID, ok: str, action) -> RedirectResponse:
    back = f"{P}/don-hang/{order_id}"
    try:
        await action()
    except HTTPException as exc:
        return go(f"{back}?loi={quote(str(exc.detail))}")
    return go(f"{back}?ok={quote(ok)}")


@router.post("/don-hang/{order_id}/giao")
async def submit_result(
    order_id: uuid.UUID,
    identity: Checked,
    session: Session,
    result: Annotated[str, Form(min_length=1, max_length=10000)],
):
    return await _call_old(
        order_id,
        "Đã lưu, bot đang gửi cho khách",
        lambda: old.submit_service_result(order_id, identity.username, session, result),
    )


@router.post("/don-hang/{order_id}/lay-hang-nguon")
async def recover_from_source(
    order_id: uuid.UUID,
    identity: Checked,
    ma: Annotated[str, Form(max_length=64)] = "",
    da_gui: Annotated[bool, Form()] = False,
):
    back = f"{P}/don-hang/{order_id}"
    try:
        await supplier_orders.recover_review_order(order_id, ma, identity.username, da_gui)
    except supplier_orders.RecoverError as exc:
        return go(f"{back}?loi={quote(str(exc))}")
    done = "Đã ghi nhận đơn đã giao" if da_gui else "Đã lấy hàng từ nguồn, bot đang gửi cho khách"
    return go(f"{back}?ok={quote(done)}")


@router.post("/don-hang/{order_id}/tu-gui-khong-ma")
async def mark_sent_without_code(order_id: uuid.UUID, identity: Checked):
    """Đơn nguồn REVIEW, admin đã tự lấy hàng (không có mã đơn nguồn) và tự gửi cho khách."""
    back = f"{P}/don-hang/{order_id}"
    try:
        await supplier_orders.mark_review_sent_manually(order_id, identity.username)
    except supplier_orders.RecoverError as exc:
        return go(f"{back}?loi={quote(str(exc))}")
    return go(f"{back}?ok={quote('Đã ghi nhận đơn đã giao (tự gửi, không có mã)')}")


@router.post("/don-hang/{order_id}/kiem-tra")
async def resolve_review(
    order_id: uuid.UUID,
    identity: Checked,
    session: Session,
    resolution: Annotated[str, Form()],
):
    ok = "Đã đánh dấu đã giao" if resolution == "delivered" else "Đã cho gửi lại"
    return await _call_old(
        order_id,
        ok,
        lambda: old.resolve_delivery_review(order_id, identity.username, session, resolution),
    )
