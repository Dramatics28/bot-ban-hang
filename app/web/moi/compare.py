"""So sánh giá: giá bán của shop với giá của mọi nguồn API, theo từng danh mục.

Chỉ xem và đánh dấu món (Đúng món / Không phải / Ghép thủ công). Đổi nguồn vẫn làm ở trang
Nguồn API; nguồn dự phòng là bước 3.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ext
from app.db.session import get_session
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.supplier import PriceMatchMark, SupplierConnection, SupplierProduct
from app.services.price_compare import best_guess, nz
from app.services.supplier_orders import lead_by_product
from app.services.tenancy import get_or_create_default_store
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.orders import go
from app.web.moi.sources import SLUG, with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
PAGE = f"{P}/so-sanh-gia"  # không đặt dưới /nguon-api/: trùng đường dẫn /nguon-api/{id}
OWN_COST = {ProductType.AUTO_STOCK: "Kho hàng", ProductType.MANUAL_SERVICE: "Giao tay"}


def cell(row: dict, kind: str) -> dict:
    """kind: on = nguồn đang lấy, ok = đúng món (xác nhận / trùng tên), guess = đoán theo tên."""
    return {
        "id": str(row.get("id")),
        "name": str(row.get("name") or ""),
        "price": int(row.get("price") or 0),
        "stock": int(row.get("stock") or 0),
        "kind": kind,
    }


async def sources(session: AsyncSession) -> list[SupplierConnection]:
    store = await get_or_create_default_store(session)
    return [
        c
        for c in await session.scalars(
            select(SupplierConnection)
            .where(
                SupplierConnection.store_id == store.id, SupplierConnection.partner_id.is_(None)
            )
            .order_by(SupplierConnection.created_at)
        )
        if c.provider_code in SLUG and ext.kind(c.provider_code).linkable
    ]


def catalog(conn: SupplierConnection) -> list[dict]:
    return [r for r in conn.catalog_snapshot or [] if isinstance(r, dict) and r.get("name")]


async def build(session: AsyncSession) -> tuple[list[dict], list[SupplierConnection]]:
    conns = await sources(session)
    all_conns = {c.id: c for c in await session.scalars(
        select(SupplierConnection).where(SupplierConnection.partner_id.is_(None))
    )}
    items = {c.id: catalog(c) for c in conns}
    index = {(c.id, str(r.get("id"))): r for c in conns for r in items[c.id]}
    all_maps = list(
        await session.scalars(
            select(SupplierProduct).where(
                SupplierProduct.product_id.is_not(None),
                SupplierProduct.supplier_id.in_(list(all_conns)),
            )
        )
    )
    mappings = lead_by_product(
        all_maps, all_conns, set(
            await session.scalars(select(Product.id).where(Product.manual_source_order.is_(True)))
        )
    )  # nguồn đang đứng đầu của từng sản phẩm
    linked_at = {(m.product_id, m.supplier_id): m for m in all_maps}
    ok, no = {}, set()
    for mark in await session.scalars(select(PriceMatchMark)):
        if mark.verdict == "OK":
            ok[(mark.product_id, mark.supplier_id)] = mark.external_product_id
        else:
            no.add((mark.product_id, mark.supplier_id, mark.external_product_id))
    products = list(
        await session.scalars(
            select(Product)
            .where(
                Product.partner_id.is_(None),
                Product.status.not_in([ProductStatus.ARCHIVED, ProductStatus.DRAFT]),
            )
            .order_by(Product.sort_order, Product.name)
        )
    )
    sections = []
    for cat in await session.scalars(
        select(Category).where(Category.partner_id.is_(None)).order_by(Category.sort_order)
    ):
        rows = []
        for p in (p for p in products if p.category_id == cat.id):
            m = mappings.get(p.id)
            cells = {}
            for c in conns:
                if lm := linked_at.get((p.id, c.id)):
                    linked = index.get((c.id, lm.external_product_id)) or {
                        "id": lm.external_product_id, "name": lm.external_name,
                        "price": lm.supplier_price_vnd, "stock": lm.supplier_stock,
                    }
                    cells[c.id] = cell(linked, "on")
                    continue
                chosen = ok.get((p.id, c.id))
                if chosen and (row := index.get((c.id, chosen))):
                    cells[c.id] = cell(row, "ok")
                    continue
                guess = best_guess(
                    cat.name, p.name,
                    [r for r in items[c.id] if (p.id, c.id, str(r.get("id"))) not in no],
                )
                if guess:
                    same = nz(str(guess["name"])) == nz(p.name)
                    cells[c.id] = cell(guess, "ok" if same else "guess")
            if m:
                linked_cell = cells.get(m.supplier_id)
                conn = all_conns.get(m.supplier_id)
                cost = linked_cell["price"] if linked_cell else m.supplier_price_vnd
                stock = linked_cell["stock"] if linked_cell else m.supplier_stock
                current = {"src": conn.display_name if conn else "Nguồn đã xoá", "price": cost,
                           "stock": stock, "linked": True}
            else:
                cost = p.cost_price_vnd
                current = {"src": OWN_COST.get(p.product_type, "Nhập tay"), "price": cost,
                           "stock": None, "linked": False}
            # rẻ nhất: chỉ tính nguồn còn hàng và có giá
            live = [x["price"] for x in cells.values() if x["stock"] > 0 and x["price"] > 0]
            best = min(live) if live else None
            rows.append({
                "p": p,
                "cells": cells,
                "current": current,
                "best": best,
                "cheaper": bool(best and cost and best < cost),
                "lai": p.price_vnd - cost if cost else None,
                "lai_grey": current["linked"] and current["stock"] <= 0,
            })
        if not any(r["cells"] for r in rows):
            continue
        cols = [c for c in conns if any(c.id in r["cells"] for r in rows)]
        sections.append({
            "c": cat, "rows": rows, "cols": cols,
            "cheaper": sum(r["cheaper"] for r in rows),
        })
    return sections, conns


@router.get("/so-sanh-gia")
async def compare_page(request: Request, identity: Owner, session: Session):
    sections, conns = await build(session)
    checked = [c.balance_checked_at for c in conns if c.balance_checked_at]
    return await render(
        request,
        session,
        identity,
        "so_sanh_gia.html",
        title="So sánh giá",
        section="nguon-api",
        sections=sections,
        conns=conns,
        n_cheaper=sum(s["cheaper"] for s in sections),
        checked_at=min(checked) if checked else None,
        choices=[
            {"v": f"{c.id}:{r.get('id')}", "src": c.display_name, "name": r.get("name"),
             "price": int(r.get("price") or 0), "stock": int(r.get("stock") or 0)}
            for c in conns
            for r in catalog(c)
        ],
        now=datetime.now(UTC),
    )


async def _target(session, product_id, supplier_id, external_id) -> Product:
    product = await session.get(Product, product_id)
    conn = next((c for c in await sources(session) if c.id == supplier_id), None)
    if product is None or product.partner_id is not None or conn is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm hoặc nguồn")
    if not any(str(r.get("id")) == external_id for r in catalog(conn)):
        raise HTTPException(400, "Món này không còn trong danh sách của nguồn")
    return product


async def _mark(session, actor, product_id, supplier_id, external_id, verdict) -> None:
    pair = (PriceMatchMark.product_id == product_id, PriceMatchMark.supplier_id == supplier_id)
    if verdict == "OK":  # mỗi sản phẩm chỉ một món đúng của mỗi nguồn
        await session.execute(delete(PriceMatchMark).where(*pair, PriceMatchMark.verdict == "OK"))
    await session.execute(
        delete(PriceMatchMark).where(*pair, PriceMatchMark.external_product_id == external_id)
    )
    session.add(PriceMatchMark(
        product_id=product_id, supplier_id=supplier_id, external_product_id=external_id,
        verdict=verdict, actor=actor,
    ))
    await session.commit()


@router.post("/so-sanh-gia/danh-dau")
async def mark_cell(
    identity: Checked,
    session: Session,
    product_id: Annotated[uuid.UUID, Form()],
    supplier_id: Annotated[uuid.UUID, Form()],
    external_product_id: Annotated[str, Form(min_length=1, max_length=255)],
    verdict: Annotated[str, Form(pattern="^(ok|no)$")],
):
    product = await _target(session, product_id, supplier_id, external_product_id)
    await _mark(
        session, identity.username, product.id, supplier_id, external_product_id, verdict.upper()
    )
    note = "Đã ghi là đúng món" if verdict == "ok" else "Đã bỏ món này, không đoán lại"
    return go(with_msg(f"{PAGE}#dm-{product.category_id}", "ok", note))


@router.post("/so-sanh-gia/ghep")
async def manual_match(
    identity: Checked,
    session: Session,
    product_id: Annotated[uuid.UUID, Form()],
    source: Annotated[str, Form(min_length=3, max_length=300)],
):
    supplier_text, _, external_id = source.partition(":")
    try:
        supplier_id = uuid.UUID(supplier_text)
    except ValueError:
        raise HTTPException(400, "Món của nguồn không hợp lệ") from None
    product = await _target(session, product_id, supplier_id, external_id)
    await _mark(session, identity.username, product.id, supplier_id, external_id, "OK")
    return go(with_msg(f"{PAGE}#dm-{product.category_id}", "ok", "Đã ghép thủ công"))
