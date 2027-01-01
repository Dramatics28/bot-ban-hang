"""Tổng quan: doanh thu + lãi hôm nay / tuần này / tháng này, biểu đồ ngày, doanh thu theo tháng.

Số tiền lấy từ revenue_summary (cùng công thức Tổng quan web cũ, app/web/admin.py):
doanh thu thuần = đơn PAID/FULFILLED theo ngày trả tiền − tiền hoàn bảo hành theo ngày chuyển;
lãi = doanh thu thuần − giá nhập (cost snapshot), chưa trừ chi phí vận hành.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import get_session
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order, OrderItem, OrderStatus
from app.models.organization import BotInstance
from app.models.payment import PaymentEvent
from app.models.supplier import SupplierConnection, SupplierOrder, SupplierOrderStatus
from app.models.user import User
from app.models.warranty import WarrantyClaim, WarrantyStatus
from app.services.admin_overview import supplier_balance_state
from app.services.catalog import product_shop_state
from app.services.payments import get_payment_configuration
from app.services.revenue_summary import revenue_summary, shop_scope
from app.web.moi import router
from app.web.moi.core import VN, Owner, bot_rows, dt, render, scope_bot_id, vnd
from app.web.moi.finance import NEED
from app.web.moi.orders import order_state

WEEKDAYS = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]
PAID = (OrderStatus.PAID, OrderStatus.FULFILLED)


def bar(revenue: int, profit: int, height: float) -> dict:
    """Cột doanh thu (viền + nền nhạt), phần lãi tô đậm bên trong — như bar_rl() của bản mẫu."""
    if revenue <= 0:
        return {"zero": True}
    return {"h": f"{max(height, 0):.1f}", "lai": f"{max(profit, 0) * 100 / revenue:.1f}"}


def month_table(days: dict[date, dict], year: int, today: date) -> dict:
    months: dict[int, list[int]] = {}
    for day, row in days.items():
        # ngày chỉ có khách mới (không đơn, không hoàn tiền) không tính là tháng có bán
        if day.year == year and (row["orders"] or row["revenue_vnd"]):
            m = months.setdefault(day.month, [0, 0, 0])
            m[0] += row["revenue_vnd"]
            m[1] += row["revenue_vnd"] - row["cost_vnd"]
            m[2] += row["orders"]
    last = today.month if year == today.year else 12
    if not months:
        return {"months": [], "first": None}
    first = min(months)
    top = max((v[0] for v in months.values()), default=0) or 1
    rows = []
    for m in range(max(1, first - 2), last + 1):
        if m < first:
            rows.append({"m": m, "empty": True})
            continue
        r, lai, n = months.get(m, [0, 0, 0])
        prev = months.get(m - 1)
        pct = round((r - prev[0]) * 100 / prev[0]) if prev and prev[0] else None
        rows.append(
            {
                "m": m,
                "r": r,
                "lai": lai,
                "n": n,
                "pct": pct,
                "first": m == first,
                "now": year == today.year and m == today.month,
                "bar": bar(r, lai, max(r * 100 / top, 3)),
                "pos": " l" if m - max(1, first - 2) < 2 else (" r" if m >= last - 1 else ""),
            }
        )
    total = [sum(v[i] for v in months.values()) for i in range(3)]
    return {"months": rows, "first": first, "total": total, "last": last}


async def tasks_data(session: AsyncSession, shell_bots, now: datetime) -> dict:
    sources = list(await session.scalars(
        select(SupplierConnection).where(SupplierConnection.partner_id.is_(None))
    ))
    low = [c for c in sources if supplier_balance_state(c, now).key == "low"]
    reconcile = int(
        await session.scalar(
            select(func.count(PaymentEvent.id)).where(PaymentEvent.match_status.in_(NEED))
        )
        or 0
    )
    api_review = int(
        await session.scalar(
            select(func.count(SupplierOrder.id))
            .join(SupplierConnection, SupplierConnection.id == SupplierOrder.supplier_id)
            .where(
                SupplierOrder.status == SupplierOrderStatus.REVIEW,
                SupplierConnection.partner_id.is_(None),
            )
        )
        or 0
    )
    warranty = int(
        await session.scalar(
            select(func.count(WarrantyClaim.id)).where(
                WarrantyClaim.status.in_(
                    (
                        WarrantyStatus.OPEN,
                        WarrantyStatus.NEED_INFO,
                        WarrantyStatus.WAITING_STOCK,
                        WarrantyStatus.REPLACEMENT_REVIEW,
                    )
                )
            )
        )
        or 0
    )
    refund = int(
        await session.scalar(
            select(func.count(WarrantyClaim.id)).where(
                WarrantyClaim.status == WarrantyStatus.REFUND_PENDING
            )
        )
        or 0
    )
    return {
        "bot_bad": any(b.tone == "bad" for b in shell_bots),
        "low": [{"name": c.display_name, "bal": c.balance_vnd or 0} for c in low],
        "reconcile": reconcile,
        "api_review": api_review,
        "warranty": warranty,
        "refund": refund,
    }


async def status_strip(session: AsyncSession) -> dict:
    payment = await get_payment_configuration(session)
    products = int(await session.scalar(select(func.count(Product.id))) or 0)
    stock = int(
        await session.scalar(
            select(func.count(InventoryItem.id)).where(
                InventoryItem.status == InventoryStatus.AVAILABLE
            )
        )
        or 0
    )
    customers = int(await session.scalar(select(func.count(User.id))) or 0)
    # Như web cũ: hàng kho đang bán mà hết + dịch vụ đang tạm dừng.
    unavailable = 0
    for product in await session.scalars(
        select(Product).where(
            Product.status == ProductStatus.ACTIVE, Product.product_type == ProductType.AUTO_STOCK
        )
    ):
        unavailable += not (await product_shop_state(session, product)).available
    unavailable += int(
        await session.scalar(
            select(func.count(Product.id)).where(
                Product.status == ProductStatus.ACTIVE,
                Product.product_type == ProductType.MANUAL_SERVICE,
                Product.is_available.is_(False),
            )
        )
        or 0
    )
    callback = payment.last_successful_callback_at if payment else None
    return {
        "callback": dt(callback, "%H:%M %d/%m") if callback else "",
        "payments_on": bool(payment and payment.is_enabled),
        "products": products,
        "stock": stock,
        "customers": customers,
        "unavailable": unavailable,
    }


@router.get("")
async def overview(
    request: Request,
    identity: Owner,
    session: Annotated[AsyncSession, Depends(get_session)],
    nam: Annotated[int | None, Query(ge=2020, le=2100)] = None,
):
    now = datetime.now(UTC)
    today = now.astimezone(VN).date()
    scope = scope_bot_id(request)
    try:
        bot_id = uuid.UUID(scope) if scope else None
    except ValueError:
        bot_id = None
    summary = await revenue_summary(session, now, bot_id)
    days = {date.fromisoformat(r["date"]): r for r in summary["daily"]}
    zero = {"orders": 0, "revenue_vnd": 0, "cost_vnd": 0}

    def since(start: date) -> tuple[int, int]:
        rows = [r for d, r in days.items() if start <= d <= today]
        revenue = sum(r["revenue_vnd"] for r in rows)
        return revenue, revenue - sum(r["cost_vnd"] for r in rows)

    week = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        r = days.get(d, zero)
        week.append(
            {
                "d": d.strftime("%d/%m"),
                "r": r["revenue_vnd"],
                "lai": r["revenue_vnd"] - r["cost_vnd"],
                "now": i == 0,
            }
        )
    top = max((w["r"] for w in week), default=0) or 1
    for w in week:
        w["bar"] = bar(w["r"], w["lai"], w["r"] * 100 / top)

    scoped = (shop_scope(bot_id),)  # đơn của khách CTV không tính vào shop
    day_start = datetime.combine(today, datetime.min.time(), VN).astimezone(UTC)
    counts = dict(
        (
            await session.execute(
                select(Order.status, func.count(Order.id))
                .where(
                    func.coalesce(Order.paid_at, Order.created_at) >= day_start,
                    *scoped,
                )
                .group_by(Order.status)
            )
        ).all()
    )
    recent = list(
        await session.scalars(
            select(Order)
            .where(*scoped)
            .options(selectinload(Order.user), selectinload(Order.items))
            .order_by(Order.created_at.desc())
            .limit(5)
        )
    )
    since30 = datetime.combine(today - timedelta(days=29), datetime.min.time(), VN).astimezone(UTC)
    best = (
        await session.execute(
            select(
                OrderItem.product_name_snapshot,
                func.count(func.distinct(OrderItem.order_id)),
                func.sum(OrderItem.unit_price_vnd * OrderItem.quantity),
                func.max(OrderItem.product_id),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .where(Order.status.in_(PAID), Order.paid_at >= since30, *scoped)
            .group_by(OrderItem.product_name_snapshot)
            .order_by(func.sum(OrderItem.unit_price_vnd * OrderItem.quantity).desc())
            .limit(5)
        )
    ).all()
    best_top = max((b[2] for b in best), default=0) or 1
    best_pics = {
        p.id: (p, c)
        for p, c in await session.execute(
            select(Product, Category)
            .outerjoin(Category, Category.id == Product.category_id)
            .where(Product.id.in_([b[3] for b in best if b[3]]))
        )
    }
    sold = {d for d, r in days.items() if r["orders"] or r["revenue_vnd"]}
    years = sorted({d.year for d in sold} | {today.year})
    year = nam if nam in years else today.year
    bots = bot_rows(list(await session.scalars(select(BotInstance))), now)
    now_vn = now.astimezone(VN)
    return await render(
        request,
        session,
        identity,
        "tong_quan.html",
        title="Tổng quan",
        section="tong-quan",
        head_date=f"{WEEKDAYS[now_vn.weekday()]}, {now_vn:%d/%m/%Y} · cập nhật {now_vn:%H:%M}",
        today=since(today),
        this_week=since(today - timedelta(days=today.weekday())),
        this_month=since(today.replace(day=1)),
        delivered=counts.get(OrderStatus.FULFILLED, 0),
        waiting=counts.get(OrderStatus.PAID, 0),
        cancelled=counts.get(OrderStatus.CANCELLED, 0) + counts.get(OrderStatus.EXPIRED, 0),
        week=week,
        year=year,
        years=years,
        years_with_data={d.year for d in sold},
        mt=month_table(days, year, today),
        tasks=await tasks_data(session, bots, now),
        recent=[(o, order_state(o)) for o in recent],
        best=[
            {
                "name": n,
                "orders": c,
                "r": int(r or 0),
                "w": round(int(r or 0) * 100 / best_top),
                "p": best_pics.get(pid, (None, None))[0],
                "c": best_pics.get(pid, (None, None))[1],
            }
            for n, c, r, pid in best
        ],
        strip=await status_strip(session),
        vnd=vnd,
    )
