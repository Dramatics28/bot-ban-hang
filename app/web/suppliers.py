import html
import ipaddress
import asyncio
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import quote

import httpx

from fastapi import APIRouter, Depends, Form, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.catalog import (
    Category,
    InventoryItem,
    InventoryStatus,
    Product,
    ProductStatus,
    ProductType,
)
from app.models.order import Order
from app.models.supplier import (
    SupplierConnection,
    SupplierOrder,
    SupplierPricingMode,
    SupplierProduct,
    SupplierOrderStatus,
)
from app.services.catalog import get_sold_counts, get_stock_count, supplier_stock_state
from app.services.notifications import (
    announce_new_product_if_ready,
    queue_stock_added_notifications,
)
from app.services.supplier_api import SupplierAPIError
from app.services.supplier_orders import (
    apply_supplier_snapshot,
    reprice_from_sources,
    supplier_client,
)
from app.services.tenancy import get_or_create_default_store
from app.web.admin import require_admin
from app.web.admin_ui import icon, render_admin_page

router = APIRouter(prefix="/admin/suppliers", tags=["suppliers"])


def _vnd(amount: int) -> str:
    """1.000đ style (dot thousands)."""
    return f"{int(amount):,}".replace(",", ".") + "đ"

OTP_SLUG = "kieu_otp"
PROVIDERS = {
    # Slug must equal provider_code.lower(): admin pages build ?provider= links that way.
    "custom": ("CUSTOM", "Shop cùng phần mềm / API tùy chỉnh", ""),
    "kieu_a": ("KIEU_A", "Kiểu A", ""),
    "kieu_b": ("KIEU_B", "Kiểu B", ""),
    "kieu_c": ("KIEU_C", "Kiểu C", ""),
    "kieu_d": ("KIEU_D", "Kiểu D", ""),
    "kieu_e": ("KIEU_E", "Kiểu E", ""),
    "kieu_f": ("KIEU_F", "Kiểu F", ""),
    "kieu_g": ("KIEU_G", "Kiểu G", ""),
    # chỉ thuê số cho sản phẩm có mã dịch vụ OTP: không liên kết, không tạo hàng trong kho
    OTP_SLUG: ("KIEU_OTP", "Kiểu OTP (thuê số)", ""),
}
SOURCES_JS = """
(function(){
  var q=document.getElementById('src-search'),mode='all';
  function apply(){
    var t=q.value.trim().toLowerCase();
    document.querySelectorAll('[data-search]').forEach(function(el){
      var ok=(!t||el.dataset.search.indexOf(t)>-1)&&
        (mode==='all'||(mode==='linked'&&el.dataset.linked==='1')||
         (mode==='unlinked'&&el.dataset.linked==='0')||(mode==='instock'&&el.dataset.instock==='1'));
      el.hidden=!ok;
    });
    var show=false,grp=null;
    var rows=Array.prototype.slice.call(document.querySelectorAll('#src-body tr'));
    rows.reverse().forEach(function(r){
      if(r.classList.contains('grp-row')){r.hidden=!show;show=false;}
      else if(!r.hidden&&r.classList.contains('src-row')){show=true;}
    });
  }
  q.addEventListener('input',apply);
  document.querySelectorAll('.chip').forEach(function(b){b.addEventListener('click',function(){
    mode=b.dataset.filter;
    document.querySelectorAll('.chip').forEach(function(c){c.classList.toggle('active',c===b);});
    apply();});});
  var dlg=document.getElementById('link-dialog');
  if(!dlg)return;
  var sel=document.getElementById('link-product'),srch=document.getElementById('link-search');
  var all=Array.prototype.slice.call(sel.querySelectorAll('optgroup')).map(function(g){
    return {g:g,opts:Array.prototype.slice.call(g.children)};});
  function fill(){
    var t=srch.value.trim().toLowerCase();
    all.forEach(function(x){
      x.g.textContent='';
      x.opts.forEach(function(o){if(!t||o.textContent.toLowerCase().indexOf(t)>-1)x.g.appendChild(o);});
      x.g.hidden=!x.g.children.length;
      if(x.g.hidden){if(x.g.parentNode)sel.removeChild(x.g);}
      else if(!x.g.parentNode)sel.appendChild(x.g);
    });
  }
  srch.addEventListener('input',fill);
  document.querySelectorAll('[data-link-id]').forEach(function(b){b.addEventListener('click',function(){
    document.getElementById('link-source-id').value=b.dataset.linkId;
    document.getElementById('link-source-name').textContent=b.dataset.linkName+' · #'+b.dataset.linkId;
    srch.value='';fill();dlg.showModal();});});
})();
"""
RELINK_JS = """
(function(){
  var dlg=document.getElementById('relink-dialog');if(!dlg)return;
  var f=document.getElementById('relink-form'),sel=document.getElementById('relink-source'),cur=null;
  var $=function(i){return document.getElementById(i)},vnd=function(n){return Number(n).toLocaleString('vi-VN')+'đ'};
  function show(){
    var o=sel.selectedOptions[0],box=$('relink-preview');
    if(!cur||!o||!o.value){box.hidden=true;return;}
    var cost=+o.dataset.price,oldCost=+cur.cost,retail=+cur.retail,fixed=cur.fixed==='1';
    var newRetail=fixed?cost+ +cur.markup:retail;
    $('rl-source').textContent=cur.old+'  →  '+o.dataset.name;
    $('rl-cost').textContent=vnd(oldCost)+'  →  '+vnd(cost);
    $('rl-retail').textContent=fixed?vnd(retail)+'  →  '+vnd(newRetail)+' (giá nhập mới + chênh '+vnd(cur.markup)+')'
      :vnd(retail)+' (giữ nguyên)';
    var w=$('rl-warn');w.hidden=!(cost>newRetail);
    if(!w.hidden)w.textContent='Bán lỗ: giá nhập mới '+vnd(cost)+' cao hơn giá bán '+vnd(newRetail)+'. Hãy sửa giá bán sau khi đổi.';
    box.hidden=false;
  }
  sel.addEventListener('change',show);
  document.querySelectorAll('[data-relink-id]').forEach(function(b){b.addEventListener('click',function(){
    var d=b.dataset;cur={old:d.relinkOld,cost:d.relinkCost,retail:d.relinkRetail,fixed:d.relinkFixed,markup:d.relinkMarkup};
    f.action='/admin/suppliers/'+d.relinkId+'/relink';
    $('relink-product').textContent=d.relinkProduct;
    sel.value='';sel.dispatchEvent(new Event('change',{bubbles:true}));
    dlg.showModal();});});
})();
"""
QUICK_JS = """
(function(){
  var sel=document.getElementById('supplier-import-source'),btn=document.getElementById('supplier-import-getdesc');
  if(!sel||!btn)return;
  var ta=document.getElementById('supplier-import-description'),note=document.getElementById('supplier-import-descnote');
  function cur(){var o=sel.selectedOptions[0];return o?o.dataset.desc||'':''}
  function upd(){var has=!!cur();btn.disabled=!has;note.textContent=has?'':' Nguồn này không có mô tả cho sản phẩm.'}
  sel.addEventListener('change',upd);upd();
  btn.addEventListener('click',function(){ta.value=cur()});
})();
(function(){
  var dlg=document.getElementById('quick-dialog');if(!dlg)return;
  var cat=document.getElementById('quick-category'),mk=document.getElementById('quick-markup'),
      wr=document.getElementById('quick-warranty'),more=document.getElementById('quick-more'),
      gb=document.getElementById('quick-getdesc'),gn=document.getElementById('quick-descnote'),
      price=0,desc='',K='quickCreate';
  var $=function(i){return document.getElementById(i)},vnd=function(n){return Number(n).toLocaleString('vi-VN')+'đ'};
  function load(){try{return JSON.parse(localStorage.getItem(K)||'{}')}catch(e){return {}}}
  function num(){return +String(mk.value).replace(/\\D/g,'')||0}
  function setMk(v){mk.value=v;mk.dispatchEvent(new Event('input',{bubbles:true}))}
  function note(){$('qk-cost').textContent=vnd(price);$('qk-retail').textContent=vnd(price+num());}
  mk.addEventListener('input',note);
  $('quick-chips').addEventListener('click',function(e){var a=e.target.dataset.add;if(a)setMk(a);});
  gb.addEventListener('click',function(){$('quick-description').value=desc;more.open=true;});
  dlg.querySelector('form').addEventListener('submit',function(){
    try{localStorage.setItem(K,JSON.stringify({c:cat.value,m:String(mk.value).replace(/\\D/g,''),w:wr.value}))}catch(e){}});
  document.querySelectorAll('[data-quick-id]').forEach(function(b){b.addEventListener('click',function(){
    var d=b.dataset,s=load();price=+d.quickPrice;desc=d.quickDesc||'';
    $('quick-id').value=d.quickId;$('quick-name').textContent=d.quickName+' · #'+d.quickId;
    cat.value=[].some.call(cat.options,function(o){return o.value===s.c})?s.c:'';
    cat.dispatchEvent(new Event('change',{bubbles:true}));
    setMk(s.m||'');wr.value=s.w||'0';
    $('quick-description').value='';$('quick-note').value='';more.open=false;
    gb.disabled=!desc;gn.textContent=desc?'':' Nguồn này không có mô tả cho sản phẩm.';
    note();dlg.showModal();(cat.value?mk:cat.nextElementSibling.querySelector('button')).focus();});});
})();
"""
_egress_cache: tuple[float, str, str, str] | None = None


async def _public_ip_for(local_address: str) -> str:
    try:
        transport = httpx.AsyncHTTPTransport(local_address=local_address)
        async with httpx.AsyncClient(transport=transport, timeout=5, follow_redirects=False) as client:
            response = await client.get("https://www.cloudflare.com/cdn-cgi/trace")
        response.raise_for_status()
        ip_text = next(
            line[3:].strip() for line in response.text.splitlines() if line.startswith("ip=")
        )
        address = ipaddress.ip_address(ip_text)
        if not address.is_global:
            raise ValueError("Địa chỉ không công khai")
        if (local_address == "0.0.0.0" and address.version != 4) or (
            local_address == "::" and address.version != 6
        ):
            raise ValueError("Nguồn trả sai loại IP")
        return str(address)
    except (httpx.HTTPError, StopIteration, ValueError):
        return "Chưa xác định được"


async def public_egress_ip() -> tuple[str, str, str]:
    global _egress_cache
    if _egress_cache and time.monotonic() - _egress_cache[0] < 600:
        return _egress_cache[1], _egress_cache[2], _egress_cache[3]
    checked_at = datetime.now(UTC).strftime("%d/%m/%Y %H:%M UTC")
    ipv4, ipv6 = await asyncio.gather(_public_ip_for("0.0.0.0"), _public_ip_for("::"))
    result = ipv4, ipv6, checked_at
    _egress_cache = (time.monotonic(), *result)
    return result


def provider_details(slug: str) -> tuple[str, str, str]:
    details = PROVIDERS.get(slug)
    if details is None:
        raise HTTPException(404, "Nhà cung cấp chưa được hỗ trợ")
    return details


@router.get("/reviews", response_class=HTMLResponse)
async def supplier_review_orders(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    page_number: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    page_size = 25
    total = int(await session.scalar(
        select(func.count(SupplierOrder.id)).where(
            SupplierOrder.status == SupplierOrderStatus.REVIEW
        )
    ) or 0)
    jobs = list((await session.execute(
        select(SupplierOrder, Order, SupplierConnection)
        .join(Order, Order.id == SupplierOrder.order_id)
        .join(SupplierConnection, SupplierConnection.id == SupplierOrder.supplier_id)
        .where(SupplierOrder.status == SupplierOrderStatus.REVIEW)
        .order_by(SupplierOrder.created_at.desc())
        .offset((page_number - 1) * page_size)
        .limit(page_size)
    )).all())
    rows = "".join(
        f"<tr><td><a class='table-action' href='/admin/orders/{order.id}'>"
        f"{html.escape(order.order_code)}</a></td>"
        f"<td>{html.escape(connection.display_name)}</td>"
        f"<td>{html.escape(job.supplier_order_code or '—')}</td>"
        f"<td>{html.escape(job.last_error or 'Cần kiểm tra kết quả mua hàng')}</td></tr>"
        for job, order, connection in jobs
    ) or "<tr><td colspan='4' class='empty'>Không có đơn nguồn API cần kiểm tra.</td></tr>"
    body = f"""<section class='page-head compact-head'><div><a class='back-link' href='/admin-cu'>← Tổng quan</a>
      <h1>Đơn nguồn API cần kiểm tra</h1><p>Kiểm tra từng đơn trước khi xác nhận giao hàng hoặc hoàn tiền.</p>
      </div></section><section class='surface'><div class='table-wrap'><table>
      <thead><tr><th>Đơn hàng</th><th>Nguồn</th><th>Mã nguồn</th><th>Thông tin</th></tr></thead>
      <tbody>{rows}</tbody></table></div>
      <footer class='pagination'><span>Hiển thị {len(jobs)} / {total} đơn</span><div class='actions'>
      {f'<a class="btn" href="/admin/suppliers/reviews?page={page_number - 1}">Trang trước</a>' if page_number > 1 else ''}
      {f'<a class="btn" href="/admin/suppliers/reviews?page={page_number + 1}">Trang sau</a>' if page_number * page_size < total else ''}
      </div></footer></section>"""
    return HTMLResponse(render_admin_page("Đơn nguồn API cần kiểm tra", body, "suppliers"))


# Web mới (/admin-moi) gọi lại các hàm theo kiểu nguồn ở đây; khi có nhiều nguồn cùng kiểu nó ghim
# đúng nguồn đang mở. Không ghim: lấy nguồn cùng kiểu tạo sớm nhất như trước.
PINNED_CONNECTION: ContextVar[uuid.UUID | None] = ContextVar("pinned_connection", default=None)


async def _connection(session: AsyncSession, provider_slug: str = "custom") -> SupplierConnection | None:
    provider_code, _, _ = provider_details(provider_slug)
    store = await get_or_create_default_store(session)
    query = select(SupplierConnection).where(
        SupplierConnection.store_id == store.id,
        SupplierConnection.provider_code == provider_code,
    )
    if pinned := PINNED_CONNECTION.get():
        query = query.where(SupplierConnection.id == pinned)
    return await session.scalar(query.order_by(SupplierConnection.created_at).limit(1))


async def _mapping_connection(
    session: AsyncSession, mapping: SupplierProduct | None
) -> tuple[SupplierConnection | None, str]:
    supplier = await session.get(SupplierConnection, mapping.supplier_id) if mapping else None
    slug = next(
        (slug for slug, details in PROVIDERS.items() if supplier and details[0] == supplier.provider_code),
        "custom",
    )
    return await _connection(session, slug), slug


async def _free_mapping(
    session: AsyncSession, supplier_id: uuid.UUID, external_product_id: str
) -> SupplierProduct:
    """Row to (re)link this source product: an unlinked-but-kept row is reused, else a new one."""
    mapping = await session.scalar(
        select(SupplierProduct).where(
            SupplierProduct.supplier_id == supplier_id,
            SupplierProduct.external_product_id == external_product_id,
        )
    )
    if mapping is None:
        mapping = SupplierProduct(supplier_id=supplier_id, external_product_id=external_product_id)
        session.add(mapping)
    elif mapping.product_id is not None:
        raise HTTPException(400, "Sản phẩm nguồn này đã được dùng")
    return mapping


async def auto_buy_blocker(
    session: AsyncSession, product: Product, connection: SupplierConnection
) -> str | None:
    """Vì sao chưa bật tự mua được khi vừa liên kết; None = bật được (cùng điều kiện nút bật)."""
    if product.product_type != ProductType.AUTO_STOCK:
        return "sản phẩm giao tay chỉ theo giá nguồn"
    if not connection.is_enabled or not connection.api_key_encrypted:
        return "kết nối nguồn đang tắt"
    if await session.scalar(
        select(InventoryItem.id)
        .where(
            InventoryItem.product_id == product.id,
            InventoryItem.status.in_([InventoryStatus.AVAILABLE, InventoryStatus.RESERVED]),
        )
        .limit(1)
    ):
        return "sản phẩm còn kho tự nhập, dùng hết hoặc chuyển kho rồi bật"
    return None


async def _detach_mapping(session: AsyncSession, mapping: SupplierProduct) -> None:
    """Drop the link: keep the row (product_id NULL) if supplier_orders reference it, else delete it."""
    if await session.scalar(
        select(SupplierOrder.id).where(SupplierOrder.supplier_product_id == mapping.id).limit(1)
    ):
        # supplier_orders point here (FK RESTRICT): keep the row for reconciliation, detach it.
        mapping.product_id = None
        mapping.is_enabled = False
    else:
        await session.delete(mapping)
    await session.flush()


@router.get("", response_class=HTMLResponse)
async def supplier_page(
    _: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    notice: Annotated[str, Query(max_length=200)] = "",
    error: Annotated[str, Query(max_length=200)] = "",
    provider: Annotated[str, Query(max_length=40)] = "custom",
    jobs: Annotated[str, Query(max_length=20)] = "",
) -> HTMLResponse:
    _, provider_name, _ = provider_details(provider)
    egress_ipv4, egress_ipv6, egress_checked = await public_egress_ip()
    connection = await _connection(session, provider)
    base_path = f"/admin/suppliers/{provider}"
    products = list(
        await session.scalars(
            select(Product).where(Product.partner_id.is_(None)).order_by(Product.name)
        )
    )
    store = await get_or_create_default_store(session)
    categories = list(
        await session.scalars(
            select(Category)
            .where(
                Category.store_id == store.id,
                Category.partner_id.is_(None),
                Category.is_active.is_(True),
            )
            .order_by(Category.name)
        )
    )
    mappings = (
        list(
            await session.scalars(
                select(SupplierProduct).where(
                    SupplierProduct.supplier_id == connection.id,
                    SupplierProduct.product_id.is_not(None),
                )
            )
        )
        if connection
        else []
    )
    product_by_id = {product.id: product for product in products}
    mapping_by_remote = {str(mapping.external_product_id): mapping for mapping in mappings}
    sold_counts = await get_sold_counts(session)
    category_by_id = {category.id: category for category in categories}
    # Same rule as before: only unlinked AUTO_STOCK / MANUAL_SERVICE products can be linked.
    linkable: dict[str, list[Product]] = {}
    for product in products:
        if product.product_type in (ProductType.AUTO_STOCK, ProductType.MANUAL_SERVICE) and not any(
            mapping.product_id == product.id for mapping in mappings
        ):
            category = category_by_id.get(product.category_id)
            label = f"{category.icon_emoji or '📁'} {category.name}" if category else "Khác"
            linkable.setdefault(label, []).append(product)
    local_options = "".join(
        f"<optgroup label='{html.escape(label, quote=True)}'>"
        + "".join(
            f"<option value='{product.id}'>{html.escape(product.name)}</option>" for product in group
        )
        + "</optgroup>"
        for label, group in sorted(linkable.items(), key=lambda item: item[0])
    )

    # "Đổi liên kết" offers every connected source, minus source products already linked.
    relink_connections = list(
        await session.scalars(
            select(SupplierConnection)
            .where(
                SupplierConnection.store_id == store.id,
                SupplierConnection.provider_code != "KIEU_OTP",
                SupplierConnection.api_key_encrypted.is_not(None),
            )
            .order_by(SupplierConnection.display_name)
        )
    )
    linked_pairs = {
        (str(row.supplier_id), str(row.external_product_id))
        for row in await session.scalars(
            select(SupplierProduct).where(SupplierProduct.product_id.is_not(None))
        )
    }
    relink_options = "".join(
        f"<option value='{c.id}:{html.escape(str(row['id']), quote=True)}' "
        f"data-name='{html.escape(c.display_name + ' · ' + str(row['name']), quote=True)}' "
        f"data-price='{int(row['price'])}' data-stock='{int(row['stock'])}'>"
        f"{html.escape(c.display_name)} · {html.escape(str(row['name']))} · "
        f"{_vnd(row['price'])} · tồn {int(row['stock'])}</option>"
        for c in relink_connections
        for row in sorted(
            (r for r in (c.catalog_snapshot or []) if isinstance(r, dict) and "id" in r and "price" in r),
            key=lambda r: str(r.get("name", "")).lower(),
        )
        if (str(c.id), str(row["id"])) not in linked_pairs
    )
    provider_label = {c.id: c.display_name for c in relink_connections}

    def render_catalog_row(row: dict) -> str:
        remote_id = str(row.get("id", ""))
        name = str(row.get("name", ""))
        stock = int(row.get("stock", 0))
        mapping = mapping_by_remote.get(remote_id)
        local = product_by_id.get(mapping.product_id) if mapping else None
        if mapping:
            link_cell = (
                f"<a class='table-action' href='#mapping-{mapping.id}'>"
                f"{html.escape(local.name) if local else 'Sản phẩm đã xóa'}</a>"
            )
        elif provider == OTP_SLUG:
            link_cell = "—"
        else:
            link_cell = (
                "<button class='btn btn-primary btn-sm' type='button' data-link-id='"
                + html.escape(remote_id, quote=True) + "' data-link-name='"
                + html.escape(name, quote=True) + "'>Liên kết</button>"
                + (
                    " <button class='btn btn-sm' type='button' data-quick-id='"
                    + html.escape(remote_id, quote=True) + "' data-quick-name='"
                    + html.escape(name, quote=True) + f"' data-quick-price='{int(row.get('price', 0))}' data-quick-desc='"
                    + html.escape(str(row.get('description') or ''), quote=True) + "'>Tạo nhanh</button>"
                    if category_options else ""
                )
            )
        search = html.escape(f"{name} {remote_id}".lower(), quote=True)
        return (
            f"<tr class='src-row{'' if stock > 0 else ' is-out'}' data-search='{search}'"
            f" data-linked='{1 if mapping else 0}' data-instock='{1 if stock > 0 else 0}'>"
            f"<td><strong>{html.escape(name)}</strong><br><span class='subtle'>#{html.escape(remote_id)}</span></td>"
            f"<td>{_vnd(row.get('price', 0))}</td><td>{stock}</td><td>{link_cell}</td></tr>"
        )

    def render_catalog() -> str:
        if not connection:
            return ""
        rows = [row for row in (connection.catalog_snapshot or []) if isinstance(row, dict)]
        # In stock first, out of stock last; sorted() is stable so the source order is kept.
        rows.sort(key=lambda row: int(row.get("stock", 0)) <= 0)
        if not any(row.get("group") for row in rows):
            return "".join(render_catalog_row(row) for row in rows)
        groups: dict[str, list[dict]] = {}
        for row in rows:
            groups.setdefault(str(row.get("group") or "Khác"), []).append(row)
        return "".join(
            f"<tr class='grp-row'><td colspan='4'>{html.escape(group)} · {len(items)}</td></tr>"
            + "".join(render_catalog_row(row) for row in items)
            for group, items in sorted(groups.items(), key=lambda item: (item[0] == "Khác", item[0]))
        )

    category_options = "".join(
        f"<option value='{category.id}'>{html.escape(category.name)}</option>"
        for category in categories
    )
    catalog_rows = render_catalog()

    def render_mapping(m: SupplierProduct) -> str:
        product = product_by_id.get(m.product_id)
        product_name = html.escape(product.name) if product else "Sản phẩm đã xóa"
        retail_price = product.price_vnd if product else 0
        markup = (
            m.markup_value if m.pricing_mode == SupplierPricingMode.FIXED
            else max(0, retail_price - m.supplier_price_vnd)
        )
        source_state = supplier_stock_state(m, connection)
        manual = product is not None and product.product_type == ProductType.MANUAL_SERVICE
        status_label = (
            "Giao tay · chỉ theo giá" if manual
            else "Tự mua đang bật" if m.is_enabled else "Tự mua đang tắt"
        )
        status_class = "badge-success" if m.is_enabled else "badge-neutral"
        sold = sold_counts.get(m.product_id, 0)
        search = html.escape(
            f"{product.name if product else ''} {m.external_name} {m.external_product_id}".lower(), quote=True
        )
        # Python 3.11: no nested same-quote f-strings, so build the auto-buy button here.
        toggle_class = "btn-danger" if m.is_enabled else "btn-primary"
        toggle_text = "Tắt tự mua" if m.is_enabled else "Bật tự mua"
        toggle_form = "" if manual else (
            f"<form id='toggle-{m.id}' method='post' action='/admin/suppliers/{m.id}/toggle'></form>"
        )
        toggle_button = "" if manual else (
            f"<button class='btn btn-sm {toggle_class}' type='submit' form='toggle-{m.id}'>"
            f"{icon('power', 16)} {toggle_text}</button>"
        )
        old_label = f"{provider_label.get(m.supplier_id, provider_name)} · {m.external_name}"
        relink_button = (
            f"<button class='btn' type='button' data-relink-id='{m.id}' "
            f"data-relink-product='{product_name}' data-relink-old='{html.escape(old_label, quote=True)}' "
            f"data-relink-cost='{m.supplier_price_vnd}' data-relink-retail='{retail_price}' "
            f"data-relink-fixed='{1 if m.pricing_mode == SupplierPricingMode.FIXED else 0}' "
            f"data-relink-markup='{markup}'>Đổi liên kết</button>"
            if relink_options and product is not None else ""
        )
        settings_form = f"""
            <form class='supplier-settings-form' method='post' action='/admin/suppliers/{m.id}/settings'>
              <div class='supplier-markup'><label for='markup-{m.id}'>Chênh lệch mỗi sản phẩm</label>
                <div class='supplier-money-input'><input id='markup-{m.id}' name='markup_vnd'
                  type='number' min='0' max='1000000000' value='{markup}' required><span>đ</span></div></div>
              <label class='supplier-option'><input type='checkbox' name='auto_price' value='true'
                {'checked' if m.pricing_mode == SupplierPricingMode.FIXED else ''}>
                <span>Giá bán theo giá nhập</span></label>
              <label class='supplier-option'><input type='checkbox' name='notify_on_restock' value='true'
                {'checked' if m.notify_on_restock else ''}>
                <span>Báo khách khi có hàng mới</span></label>
              <button class='btn' type='submit'>{icon('gear', 16)} Lưu cài đặt</button>
            </form>"""
        return f"""
        {toggle_form}
        <details class='supplier-map-card' id='mapping-{m.id}' data-search='{search}' data-linked='1'
          data-instock='{1 if m.supplier_stock > 0 else 0}'>
          <summary class='map-summary'>
            <strong class='map-name'>{product_name}</strong>
            <span class='map-line'>
              <span>{_vnd(m.supplier_price_vnd)} → {_vnd(retail_price)}</span>
              <span>Tồn nguồn {m.supplier_stock}</span>
              <span class='map-sold'>Đã bán {sold}</span>
            </span>
            <span class='badge {status_class}'>{status_label}</span>
            {toggle_button}
          </summary>
          <p class='map-source'>Ghép với #{html.escape(str(m.external_product_id))} · {html.escape(m.external_name)}
            · Có thể bán {source_state.purchasable} ({html.escape(source_state.reason)})</p>
          <div class='supplier-map-actions'>{settings_form}
            <form method='post' action='/admin/suppliers/{m.id}/unlink'
              onsubmit="return confirm('Hủy liên kết với sản phẩm nguồn? Sản phẩm và lịch sử đơn vẫn giữ nguyên. Muốn đổi nguồn: hủy liên kết rồi bấm Liên kết ở nguồn mới.')">
              <button class='btn btn-danger' type='submit'>Hủy liên kết</button>
            </form>
            {relink_button}
          </div>
        </details>"""

    relink_dialog = f"""
    <dialog class='modal' id='relink-dialog'><form method='post' id='relink-form'>
      <div class='modal-head'><div><h2>Đổi liên kết</h2><p id='relink-product'></p></div>
        <button class='modal-close' type='button' onclick="this.closest('dialog').close()" aria-label='Đóng'>×</button></div>
      <div class='modal-body'>
        <div class='field'><label for='relink-source'>Sản phẩm nguồn mới</label>
          <select id='relink-source' name='source' required data-searchable>
            <option value='' hidden selected>Chọn sản phẩm nguồn mới…</option>{relink_options}</select></div>
        <div class='relink-preview' id='relink-preview' hidden>
          <div><span>Nguồn</span><b id='rl-source'></b></div>
          <div><span>Giá nhập</span><b id='rl-cost'></b></div>
          <div><span>Giá bán sau khi đổi</span><b id='rl-retail'></b></div>
          <p class='relink-warn' id='rl-warn' hidden></p>
        </div>
        <p class='subtle'>Giữ nguyên cách tính giá, mức chênh, báo khách khi có hàng và trạng thái tự mua. Lịch sử đơn cũ giữ nguyên.
          Giá theo lần đồng bộ gần nhất của nguồn mới.</p>
        <div class='form-actions'><button class='btn btn-primary' type='submit'>Xác nhận đổi</button></div>
      </div></form></dialog>""" if relink_options else ""

    quick_dialog = f"""
    <dialog class='modal' id='quick-dialog'><form method='post' action='{base_path}/import' class='qk-form'>
      <div class='modal-head'><div><h2>Tạo sản phẩm nhanh</h2><p id='quick-name'></p></div>
        <button class='modal-close' type='button' onclick="this.closest('dialog').close()" aria-label='Đóng'>×</button></div>
      <div class='modal-body qk-body'>
        <input type='hidden' name='external_product_id' id='quick-id'>
        <div class='form-grid'>
          <div class='field field-full'><label for='quick-category'>Danh mục của bạn</label>
            <select id='quick-category' name='category_id' required data-searchable>
              <option value='' hidden selected>Chọn danh mục…</option>{category_options}</select></div>
          <div class='field'><label for='quick-markup'>Chênh lệch (đ)</label>
            <input id='quick-markup' name='markup_vnd' type='text' inputmode='numeric' pattern='[0-9.]*' data-money required placeholder='20.000'></div>
          <div class='field'><label for='quick-warranty'>Bảo hành (ngày)</label>
            <input id='quick-warranty' name='warranty_days' type='number' min='0' inputmode='numeric' value='0' required></div>
          <div class='qk-chips field-full' id='quick-chips'><span>Chọn nhanh:</span>
            <button type='button' data-add='10000'>+10.000đ</button><button type='button' data-add='20000'>+20.000đ</button>
            <button type='button' data-add='30000'>+30.000đ</button><button type='button' data-add='50000'>+50.000đ</button></div>
        </div>
        <div class='qk-price'><span>Giá nhập <b id='qk-cost'></b></span><span class='qk-arrow'>→</span>
          <span>Giá bán <b id='qk-retail'></b></span></div>
        <details class='qk-more' id='quick-more'><summary>Mô tả &amp; hướng dẫn sau mua <em>(không bắt buộc)</em></summary>
          <div class='field'><label for='quick-description'>Mô tả</label>
            <textarea id='quick-description' name='description' maxlength='5000' rows='4'
              placeholder='💎 Quyền lợi&#10;⏳ Thời hạn&#10;🛡️ Bảo hành và lưu ý'></textarea>
            <div><button class='btn btn-sm' type='button' id='quick-getdesc'>Lấy mô tả từ nguồn</button>
              <small id='quick-descnote'></small></div></div>
          <div class='field'><label for='quick-note'>Hướng dẫn sau khi mua</label>
            <textarea id='quick-note' name='post_purchase_note' maxlength='2000' rows='3'
              placeholder='Ví dụ: Đổi mật khẩu ngay sau khi nhận.'></textarea></div>
        </details>
        <div class='qk-options'>
          <label><input type='checkbox' name='auto_price' value='true' checked> Tự cập nhật giá bán khi giá nhập đổi</label>
          <label><input type='checkbox' name='notify_on_restock' value='true' checked> Báo khách khi có hàng mới</label></div>
        <p class='subtle'>Tạo ở dạng bản nháp; thêm ảnh rồi mới mở bán. Danh mục, mức chênh và bảo hành được nhớ cho lần sau; biểu tượng premium lấy từ danh mục.</p>
      </div>
      <div class='qk-foot'><button class='btn' type='button' onclick="this.closest('dialog').close()">Hủy</button>
        <button class='btn btn-primary' type='submit'>Tạo bản nháp</button></div>
      </form></dialog>""" if category_options and provider != OTP_SLUG else ""

    mapping_rows = "".join(render_mapping(mapping) for mapping in mappings)
    can_link = bool(connection and local_options and provider != OTP_SLUG)
    link_dialog = f"""
    <dialog class='modal' id='link-dialog'><form method='post' action='{base_path}/link'>
      <div class='modal-head'><div><h2>Liên kết sản phẩm</h2>
        <p id='link-source-name'></p></div>
        <button class='modal-close' type='button' onclick="this.closest('dialog').close()" aria-label='Đóng'>×</button></div>
      <div class='modal-body'>
        <input type='hidden' name='external_product_id' id='link-source-id'>
        <div class='field'><label for='link-search'>Sản phẩm của bạn</label>
          <input id='link-search' type='search' placeholder='Tìm theo tên…' autocomplete='off'>
          <select id='link-product' name='product_id' size='8' required>{local_options}</select>
          {'' if local_options else "<span class='field-hint'>Chưa có sản phẩm nào để liên kết. Tạo sản phẩm trong Sản phẩm trước.</span>"}</div>
        <div class='form-actions'><button class='btn btn-primary' type='submit'>Liên kết</button></div>
      </div></form></dialog>""" if can_link else ""
    remote_options = (
        "".join(
            f"<option value='{html.escape(str(row['id']), quote=True)}' data-desc='{html.escape(str(row.get('description') or ''), quote=True)}'>"
            f"{html.escape(str(row['name']))} · #{html.escape(str(row['id']))}</option>"
            for row in (connection.catalog_snapshot or [])
            if str(row["id"]) not in mapping_by_remote
        )
        if connection
        else ""
    )
    key_saved = bool(connection and connection.api_key_encrypted)
    jobs = (
        list(
            (
                await session.execute(
                    select(SupplierOrder, Order)
                    .join(Order, Order.id == SupplierOrder.order_id)
                    .where(
                        SupplierOrder.supplier_id == connection.id,
                        *((SupplierOrder.status == SupplierOrderStatus.REVIEW,) if jobs == "review" else ()),
                    )
                    .order_by(SupplierOrder.created_at.desc())
                    .limit(50)
                )
            ).all()
        )
        if connection
        else []
    )
    job_labels = {
        "PENDING": "Chờ mua",
        "CALLING": "Đang gọi API",
        "COMPLETED": "Đã nhận tài khoản",
        "REVIEW": "Cần đối soát",
        "OUT_OF_STOCK": "Đã hoàn vào ví",
    }
    job_rows = (
        "".join(
            f"<tr><td><a class='table-action' href='/admin/orders/{order.id}'>"
            f"{html.escape(order.order_code)}</a></td>"
            f"<td>{job_labels.get(job.status.value, job.status.value)}</td>"
            f"<td>{html.escape(job.supplier_order_code or '—')}</td>"
            f"<td>{html.escape(job.last_error or '—')}</td></tr>"
            for job, order in jobs
        )
        or "<tr><td colspan='4' class='empty'>Chưa có đơn từ nguồn API.</td></tr>"
    )
    body = f"""
    <section class='page-head'><div><h1>Nguồn hàng API</h1>
      <p>Kết nối {provider_name}. Danh mục, mô tả, ảnh, giá bán và bảo hành vẫn do bạn quản lý trong Sản phẩm.</p>
      <nav class='period-tabs' aria-label='Nhà cung cấp'>
      {"".join(f"<a class='{'active' if provider == slug else ''}' href='/admin/suppliers?provider={slug}'>{name}</a>" for slug, (_, name, _) in PROVIDERS.items())}</nav></div></section>
    {f'<div class="notice">{html.escape(notice)}</div>' if notice else ""}
    {f'<div class="notice notice-error">{html.escape(error)}</div>' if error else ""}
    <div class='src-toolbar'><input id='src-search' type='search' placeholder='Tìm theo tên hoặc mã sản phẩm…' autocomplete='off' aria-label='Tìm kiếm'>
      <div class='src-filters' role='group' aria-label='Lọc nhanh'>
        <button type='button' class='chip active' data-filter='all'>Tất cả</button>
        <button type='button' class='chip' data-filter='linked'>Đã liên kết</button>
        <button type='button' class='chip' data-filter='unlinked'>Chưa liên kết</button>
        <button type='button' class='chip' data-filter='instock'>Còn hàng</button></div></div>
    <details class='conn-fold' {'open' if not key_saved else ''}><summary>Kết nối &amp; IP máy chủ</summary>
    <section class='surface' style='margin-bottom:20px'><header class='surface-head'><div>
      <h2>IP công khai khi máy chủ gọi API</h2>
      <p>Gửi IP này cho nhà cung cấp nếu họ cần cho phép truy cập. Kiểm tra lại khi đổi máy chủ hoặc mạng.</p>
      </div></header><div class='ip-list'><div class='ip-row'>
      <span>IPv4</span><strong id='egress-ipv4'>{html.escape(egress_ipv4)}</strong>
      {f'''<button class="btn" type="button" onclick="navigator.clipboard.writeText(document.getElementById('egress-ipv4').textContent)">Sao chép IPv4</button>''' if egress_ipv4 != 'Chưa xác định được' else ''}
      </div><div class='ip-row'><span>IPv6</span><strong id='egress-ipv6'>{html.escape(egress_ipv6)}</strong>
      {f'''<button class="btn" type="button" onclick="navigator.clipboard.writeText(document.getElementById('egress-ipv6').textContent)">Sao chép IPv6</button>''' if egress_ipv6 != 'Chưa xác định được' else ''}
      </div><span class='subtle'>Kiểm tra {html.escape(egress_checked)}</span></div>
      <p class='ip-note'>Đây là IP đi ra của máy chạy website. Nếu bot hoặc tiến trình giao hàng chạy trên máy khác, hãy kiểm tra IP của máy đó.</p></section>
    <section class='form-panel'><h2>Kết nối {provider_name}</h2>
      <p>API key được mã hóa trên máy chủ và không hiển thị lại. Thêm nguồn và nhập địa chỉ API ở trang Nguồn API của web mới.</p>
      <form method='post' action='{base_path}' class='form-grid'>
        <div class='field field-full'><label for='supplier-key'>API key mới</label>
          <input id='supplier-key' type='password' name='api_key' autocomplete='new-password'
            placeholder="{"Đã lưu key · để trống nếu không đổi" if key_saved else "Dán key mới sau khi đổi"}">
          <span class='field-hint'>Không dán key vào mô tả sản phẩm hoặc tin nhắn bot.</span></div>
        <label class='switch-row field-full'><input type='checkbox' name='is_enabled' value='true' {"checked" if connection and connection.is_enabled else ""}>
          <span><strong>Bật kết nối</strong><small>Chỉ bật khi đã kiểm tra sản phẩm, giá nhập và số dư.</small></span></label>
        <div class='form-actions'><button class='btn btn-primary' type='submit'>Lưu kết nối</button></div>
      </form>
      <p>Sản phẩm mới do nhà cung cấp thêm sẽ được báo trong <a class='table-action' href='/admin/notifications'>Thông báo nội bộ</a> khi tiến trình theo dõi đang chạy. Lần kiểm tra đầu chỉ ghi nhận danh sách hiện có; các lần sau mới báo sản phẩm mới.</p>
      <form method='post' action='{base_path}/sync'>
        <button class='btn' type='submit' {"disabled" if not key_saved else ""}>Kiểm tra số dư và cập nhật sản phẩm</button>
      </form>
      <p>Số dư lần kiểm tra gần nhất: <strong>{_vnd(connection.balance_vnd) if connection and connection.balance_vnd is not None else "Chưa kiểm tra"}</strong>.
      Đây là số dư tại nhà cung cấp, không phải ví khách trong bot.</p>
      <p class='subtle'>Bot bán theo tồn thật của nguồn. Ví nguồn thiếu tiền thì đơn tự hoàn vào ví bot của khách và bạn được báo — nhớ nạp đủ.</p>
    </section>
    </details>
    <section class='surface section-gap'><header class='surface-head'><div><h2>Sản phẩm nhà cung cấp</h2>
      <p>Giá nhập và tồn nguồn được cập nhật khi đồng bộ. Giá bán chỉ tự đổi với sản phẩm đã bật “Giá bán theo giá nhập”.</p></div></header>
      <div class='table-wrap'><table><thead><tr><th>Sản phẩm</th><th>Giá nhập</th><th>{'Phút thuê' if provider == OTP_SLUG else 'Tồn'}</th><th>Liên kết</th></tr></thead>
      <tbody id='src-body'>{catalog_rows or '<tr><td colspan="4" class="empty">Chưa có dữ liệu. Hãy kiểm tra kết nối.</td></tr>'}</tbody></table></div></section>
    <section class='form-panel section-gap' {'hidden' if provider == OTP_SLUG else ''}><h2>Tạo sản phẩm mới từ nguồn</h2>
      <p>Sản phẩm được tạo ở dạng bản nháp. Bạn tự chọn danh mục, số tiền chênh lệch và bảo hành;
      sau đó sửa ảnh, mô tả trong Hàng hóa rồi mới mở bán.</p>
      <form method='post' action='{base_path}/import' class='form-grid'>
        <div class='field'><label for='supplier-import-source'>Sản phẩm nguồn</label><select id='supplier-import-source' name='external_product_id' required data-searchable>{remote_options}</select></div>
        <div class='field'><label for='supplier-import-category'>Danh mục của bạn</label><select id='supplier-import-category' name='category_id' required data-searchable>{category_options}</select></div>
        <div class='field'><label for='supplier-import-markup'>Số tiền chênh lệch trên mỗi sản phẩm (đ)</label><input id='supplier-import-markup' name='markup_vnd' type='text' inputmode='numeric' pattern='[0-9.]*' data-money required placeholder='20.000'>
          <small>Giá bán ban đầu = giá nhập hiện tại của nhà cung cấp + số tiền chênh lệch bạn nhập.</small></div>
        <div class='field'><label for='supplier-import-warranty'>Bảo hành (ngày)</label><input id='supplier-import-warranty' name='warranty_days' type='number' min='0' value='0' required></div>
        <div class='field field-full'><label for='supplier-import-description'>Mô tả (không bắt buộc)</label>
          <textarea id='supplier-import-description' name='description' maxlength='5000'
            placeholder='💎 Quyền lợi&#10;⏳ Thời hạn&#10;🛡️ Bảo hành và lưu ý'></textarea>
          <div><button class='btn btn-sm' type='button' id='supplier-import-getdesc'>Lấy mô tả từ nguồn</button>
            <small id='supplier-import-descnote'></small></div></div>
        <div class='field field-full'><label for='supplier-import-note'>Hướng dẫn sau khi mua (không bắt buộc)</label>
          <textarea id='supplier-import-note' name='post_purchase_note' maxlength='2000'
            placeholder='Ví dụ: Đổi mật khẩu ngay sau khi nhận.'></textarea>
          <small>Chỉ gửi cho khách sau khi bot giao tài khoản. Biểu tượng premium lấy từ danh mục đã chọn.</small></div>
        <label class='switch-row field-full'><input type='checkbox' name='auto_price' value='true' checked>
          <span><strong>Tự cập nhật giá bán khi giá nhập đổi</strong><small>Ví dụ giá nhập 50.000đ, bạn đặt chênh 20.000đ thì bán 70.000đ. Khi giá nhập đổi, giá bán tiếp tục cộng 20.000đ.</small></span></label>
        <label class='switch-row field-full'><input type='checkbox' name='notify_on_restock' value='true' checked>
          <span><strong>Báo khách khi có hàng mới</strong><small>Gửi qua bot mỗi khi sản phẩm đang bán có thêm hàng có thể mua. Đồng bộ lại mà hàng không đổi sẽ không gửi lại.</small></span></label>
        <div class='form-actions'><button class='btn btn-primary' type='submit' {"disabled" if not remote_options or not category_options else ""}>Tạo bản nháp</button></div>
      </form></section>
    <section class='surface section-gap'><header class='surface-head'><div><h2>Đã liên kết</h2>
      <p>Giá bán theo giá nhập = giá nguồn mới + số tiền chênh bạn đặt. Đơn đã tạo giữ giá cũ.</p></div></header>
      <div class='supplier-map-list'>{mapping_rows or '<div class="empty">Chưa liên kết sản phẩm nào.</div>'}</div></section>
    {link_dialog}
    {relink_dialog}
    {quick_dialog}
    <script>{SOURCES_JS}</script>
    <script>{RELINK_JS}</script>
    <script>{QUICK_JS}</script>
    <section class='surface section-gap'><header class='surface-head'><div><h2>Đơn mua từ nhà cung cấp</h2>
      <p>Đơn cần đối soát sẽ dừng tự mua để tránh trừ ví nhà cung cấp hai lần.</p></div></header>
      <div class='table-wrap'><table><thead><tr><th>Đơn của bạn</th><th>Trạng thái</th>
      <th>Mã nhà cung cấp</th><th>Ghi chú</th></tr></thead><tbody>{job_rows}</tbody></table></div></section>
    """
    response = HTMLResponse(render_admin_page("Nguồn hàng API", body, "suppliers"))
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/{provider_slug}")
async def save_connection(
    provider_slug: str,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    api_key: Annotated[str, Form()] = "",
    is_enabled: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    provider_code, provider_name, key_prefix = provider_details(provider_slug)
    connection = await _connection(session, provider_slug)
    if connection is None:
        store = await get_or_create_default_store(session)
        connection = SupplierConnection(
            store_id=store.id,
            provider_code=provider_code,
            display_name=provider_name,
            catalog_snapshot=[],
        )
        session.add(connection)
    key = api_key.strip()
    if key:
        if not key.startswith(key_prefix) or len(key) < 8 or len(key) > 256:
            raise HTTPException(400, "API key không đúng định dạng")
        connection.api_key_encrypted = encrypt_secret(key)
    if is_enabled and not connection.api_key_encrypted:
        raise HTTPException(400, "Cần nhập API key trước khi bật")
    connection.is_enabled = is_enabled
    await session.flush()
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_CONNECTION_UPDATED",
            entity_type="supplier_connection",
            entity_id=connection.id,
            details={"enabled": is_enabled, "key_changed": bool(key)},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice=" + quote("Đã lưu kết nối."),
        status_code=303,
    )


@router.post("/{provider_slug}/sync")
async def sync_supplier(
    provider_slug: str,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    provider_details(provider_slug)
    connection = await _connection(session, provider_slug)
    if connection is None or not connection.api_key_encrypted:
        raise HTTPException(400, "Chưa có API key")
    try:
        async with supplier_client(
            connection.provider_code,
            decrypt_secret(connection.api_key_encrypted),
            connection.base_url,
        ) as client:
            balance = await client.balance()
            remote_products = await client.products()
    except SupplierAPIError as exc:
        return RedirectResponse(
            f"/admin/suppliers?provider={provider_slug}&error=" + quote(str(exc)), status_code=303
        )
    price_changes, announcements = await apply_supplier_snapshot(
        session, connection, remote_products, balance
    )
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_SYNCED",
            entity_type="supplier_connection",
            entity_id=connection.id,
            details={
                "product_count": len(remote_products),
                "price_changes": price_changes,
                "restock_announcements": announcements,
            },
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice="
        + quote("Đã cập nhật số dư và sản phẩm nguồn."),
        status_code=303,
    )


@router.post("/{provider_slug}/link")
async def link_supplier_product(
    provider_slug: str,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    product_id: Annotated[uuid.UUID, Form()],
    external_product_id: Annotated[str, Form(min_length=1, max_length=255)],
    add_source: Annotated[bool, Form()] = False,  # web mới: thêm nguồn cho SP đã có nguồn khác
) -> RedirectResponse:
    provider_details(provider_slug)
    if provider_slug == OTP_SLUG:
        raise HTTPException(400, "Nguồn Kiểu OTP chỉ dùng để thuê số, không liên kết kho")
    connection = await _connection(session, provider_slug)
    if connection is None or not connection.catalog_snapshot:
        raise HTTPException(400, "Chưa có danh sách sản phẩm nguồn")
    product = await session.get(Product, product_id)
    if product is None or product.store_id != connection.store_id or product.partner_id is not None:
        raise HTTPException(400, "Sản phẩm cửa hàng không hợp lệ")
    if product.product_type not in (ProductType.AUTO_STOCK, ProductType.MANUAL_SERVICE):
        raise HTTPException(400, "Chỉ liên kết sản phẩm giao từ kho hoặc Order dịch vụ")
    remote = next(
        (row for row in connection.catalog_snapshot or [] if str(row.get("id")) == external_product_id),
        None,
    )
    if remote is None:
        raise HTTPException(400, "Hãy cập nhật danh sách sản phẩm nguồn trước")
    others = list(
        await session.scalars(select(SupplierProduct).where(SupplierProduct.product_id == product_id))
    )
    if others and not add_source:
        raise HTTPException(400, "Sản phẩm đã được liên kết")
    if others and product.product_type != ProductType.AUTO_STOCK:
        raise HTTPException(400, "Chỉ hàng giao tự động mới lấy được từ nhiều nguồn")
    # cùng một nguồn được nhiều món: bot tự nhảy món kế tiếp
    mapping = await _free_mapping(session, connection.id, external_product_id)
    mapping.product_id = product_id
    mapping.external_name = str(remote["name"])
    mapping.supplier_price_vnd = int(remote["price"])
    mapping.supplier_stock = int(remote["stock"])
    # Giá bán = giá nhập nguồn + lãi: giữ đúng lãi đang có làm tiền lãi mong muốn;
    # chưa có lãi (giá bán <= giá nguồn) thì để tự đặt, trang Sửa sản phẩm báo đỏ.
    mapping.markup_value = max(0, product.price_vnd - int(remote["price"]))
    mapping.pricing_mode = (
        SupplierPricingMode.FIXED
        if mapping.markup_value > 0
        else SupplierPricingMode.MANUAL
    )
    mapping.notify_on_restock = True
    mapping.last_restock_notified_at = None
    mapping.checked_at = datetime.now(UTC)
    # đã liên kết thì bật tự mua luôn
    why_off = await auto_buy_blocker(session, product, connection)
    mapping.is_enabled = why_off is None
    mapping.priority = max((m.priority for m in others), default=0) + 1  # nguồn mới xếp cuối
    if others:  # thêm nguồn: cùng cách tính giá với nguồn đang có
        mapping.pricing_mode = others[0].pricing_mode
        mapping.markup_value = others[0].markup_value
        mapping.notify_on_restock = others[0].notify_on_restock
    await session.flush()
    # giá nhập theo nguồn ngay khi liên kết, kể cả nguồn đầu tiên
    await reprice_from_sources(session, product, mapping)
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_PRODUCT_LINKED",
            entity_type="supplier_product",
            entity_id=mapping.id,
        )
    )
    await session.commit()
    notice = "Đã liên kết nguồn hàng" + (
        ", đã bật tự mua." if mapping.is_enabled
        else f". Chưa bật tự mua: {why_off}."
    )
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice=" + quote(notice), status_code=303,
    )


@router.post("/{provider_slug}/import")
async def import_supplier_product(
    provider_slug: str,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    external_product_id: Annotated[str, Form(min_length=1, max_length=255)],
    category_id: Annotated[uuid.UUID, Form()],
    markup_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)],
    warranty_days: Annotated[int, Form(ge=0)] = 0,
    description: Annotated[str, Form(max_length=5000)] = "",
    post_purchase_note: Annotated[str, Form(max_length=2000)] = "",
    auto_price: Annotated[bool, Form()] = False,
    notify_on_restock: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    provider_details(provider_slug)
    if provider_slug == OTP_SLUG:
        raise HTTPException(400, "Nguồn Kiểu OTP chỉ dùng để thuê số, không liên kết kho")
    connection = await _connection(session, provider_slug)
    if connection is None or not connection.catalog_snapshot:
        raise HTTPException(400, "Chưa có danh sách sản phẩm nguồn")
    category = await session.get(Category, category_id)
    if (
        category is None
        or category.store_id != connection.store_id
        or category.partner_id is not None
        or not category.is_active
    ):
        raise HTTPException(400, "Danh mục không hợp lệ")
    remote = next(
        (row for row in connection.catalog_snapshot or [] if str(row.get("id")) == external_product_id),
        None,
    )
    if remote is None:
        raise HTTPException(400, "Chưa tìm thấy sản phẩm nguồn")
    price_vnd = int(remote["price"]) + markup_vnd
    mapping = await _free_mapping(session, connection.id, external_product_id)
    name = str(remote["name"]).strip()
    product = Product(
        store_id=connection.store_id,
        category_id=category.id,
        product_type=ProductType.AUTO_STOCK,
        name=name,
        description=description.strip(),
        post_purchase_note=post_purchase_note.strip(),
        # Premium emoji and its fallback icon come from the category, like the shop's other products.
        icon_emoji=category.icon_emoji,
        custom_emoji_id=category.custom_emoji_id,
        price_vnd=price_vnd,
        cost_price_vnd=int(remote["price"]),
        warranty_days=warranty_days,
        status=ProductStatus.DRAFT,
        is_available=True,
    )
    session.add(product)
    await session.flush()
    mapping.product_id = product.id
    mapping.external_name = str(remote["name"])
    mapping.supplier_price_vnd = int(remote["price"])
    mapping.supplier_stock = int(remote["stock"])
    mapping.pricing_mode = (
        SupplierPricingMode.FIXED if auto_price else SupplierPricingMode.MANUAL
    )
    mapping.markup_value = markup_vnd
    mapping.notify_on_restock = notify_on_restock
    mapping.last_restock_notified_at = None
    mapping.checked_at = datetime.now(UTC)
    # lets ensure_supplier_funds check the wallet before a sale; hàng tự giao: bật tự mua luôn
    mapping.is_enabled = await auto_buy_blocker(session, product, connection) is None
    mapping.priority = 1
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_PRODUCT_IMPORTED",
            entity_type="product",
            entity_id=product.id,
        )
    )
    await session.commit()
    return RedirectResponse(f"/admin/products/{product.id}/edit", status_code=303)


@router.post("/{mapping_id}/settings")
async def save_supplier_product_settings(
    mapping_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    markup_vnd: Annotated[int, Form(ge=0, le=1_000_000_000)],
    auto_price: Annotated[bool, Form()] = False,
    notify_on_restock: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    mapping = await session.get(SupplierProduct, mapping_id)
    connection, provider_slug = await _mapping_connection(session, mapping)
    if (
        connection is None or mapping is None or mapping.supplier_id != connection.id
        or mapping.product_id is None
    ):
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    product = await session.get(Product, mapping.product_id)
    if product is None or product.store_id != connection.store_id:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    for each in await session.scalars(  # mọi nguồn của sản phẩm dùng chung cách tính giá
        select(SupplierProduct).where(SupplierProduct.product_id == product.id)
    ):
        each.pricing_mode = (
            SupplierPricingMode.FIXED if auto_price else SupplierPricingMode.MANUAL
        )
        each.markup_value = markup_vnd
        each.notify_on_restock = notify_on_restock
    if auto_price:  # giá theo nguồn đứng đầu (ưu tiên nhất còn dùng được)
        await reprice_from_sources(session, product, mapping)
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_PRODUCT_SETTINGS_UPDATED",
            entity_type="supplier_product",
            entity_id=mapping.id,
            details={
                "auto_price": auto_price,
                "markup_vnd": markup_vnd,
                "notify_on_restock": notify_on_restock,
            },
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice="
        + quote("Đã lưu giá bán và thông báo nguồn hàng.")
        + f"#mapping-{mapping.id}",
        status_code=303,
    )


@router.post("/{mapping_id}/toggle")
async def toggle_supplier_product(
    mapping_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    mapping = await session.get(SupplierProduct, mapping_id)
    connection, provider_slug = await _mapping_connection(session, mapping)
    if (
        connection is None or mapping is None or mapping.supplier_id != connection.id
        or mapping.product_id is None
    ):
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    if not mapping.is_enabled:
        linked_product = await session.get(Product, mapping.product_id)
        if linked_product is not None and linked_product.product_type != ProductType.AUTO_STOCK:
            raise HTTPException(400, "Sản phẩm giao tay chỉ theo giá nguồn, không bật tự mua")
        if not connection.is_enabled or not connection.api_key_encrypted:
            raise HTTPException(400, "Bật kết nối nhà cung cấp trước")
        local_stock = await session.scalar(
            select(InventoryItem.id)
            .where(
                InventoryItem.product_id == mapping.product_id,
                InventoryItem.status.in_([InventoryStatus.AVAILABLE, InventoryStatus.RESERVED]),
            )
            .limit(1)
        )
        if local_stock is not None:
            raise HTTPException(
                400, "Sản phẩm vẫn có kho nội bộ; hãy dùng hết hoặc chuyển kho trước"
            )
        if mapping.supplier_stock < 1:
            raise HTTPException(400, "Nhà cung cấp đang hết hàng")
        if mapping.checked_at is None:
            raise HTTPException(400, "Hãy cập nhật sản phẩm nguồn trước")
        checked_at = (
            mapping.checked_at.replace(tzinfo=UTC)
            if mapping.checked_at.tzinfo is None
            else mapping.checked_at
        )
        if checked_at < datetime.now(UTC) - timedelta(minutes=15):
            raise HTTPException(400, "Dữ liệu nguồn hàng đã cũ; hãy cập nhật lại")
    mapping.is_enabled = not mapping.is_enabled
    if mapping.is_enabled:
        product = await session.get(Product, mapping.product_id)
        if product is not None and product.status == ProductStatus.ACTIVE:
            await session.flush()
            available = await get_stock_count(session, product.id)
            if available > 0:
                if await announce_new_product_if_ready(
                    session, product=product, created_by=admin
                ):
                    mapping.last_restock_notified_at = datetime.now(UTC)
                elif mapping.notify_on_restock and mapping.last_restock_notified_at is None:
                    count = await queue_stock_added_notifications(
                        session, product=product, added_count=available, created_by=admin
                    )
                    if count:
                        mapping.last_restock_notified_at = datetime.now(UTC)
    session.add(
        AuditLog(
            actor=admin,
            action="SUPPLIER_PRODUCT_TOGGLED",
            entity_type="supplier_product",
            entity_id=mapping.id,
            details={"enabled": mapping.is_enabled},
        )
    )
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice="
        + quote("Đã cập nhật trạng thái nguồn hàng.")
        + f"#mapping-{mapping.id}",
        status_code=303,
    )


@router.post("/{mapping_id}/unlink")
async def unlink_supplier_product(
    mapping_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RedirectResponse:
    """Drop the link to the supplier product; the shop product itself is kept."""
    mapping = await session.get(SupplierProduct, mapping_id)
    if mapping is None:
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    _, provider_slug = await _mapping_connection(session, mapping)
    if mapping.product_id is None:
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    session.add(AuditLog(
        actor=admin, action="SUPPLIER_PRODUCT_UNLINKED", entity_type="supplier_product",
        entity_id=mapping.id, details={"product_id": str(mapping.product_id)},
    ))
    product_id = mapping.product_id
    await _detach_mapping(session, mapping)
    product = await session.get(Product, product_id)
    rest = await session.scalar(
        select(SupplierProduct).where(SupplierProduct.product_id == product_id).limit(1)
    )
    if product is not None and rest is not None:  # còn nguồn khác: giá theo nguồn đứng đầu mới
        await reprice_from_sources(session, product, rest)
    await session.commit()
    return RedirectResponse(
        f"/admin/suppliers?provider={provider_slug}&notice=" + quote("Đã hủy liên kết sản phẩm nguồn."),
        status_code=303,
    )


@router.post("/{mapping_id}/relink")
async def relink_supplier_product(
    mapping_id: uuid.UUID,
    admin: Annotated[str, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    source: Annotated[str, Form(min_length=3, max_length=300)],
) -> RedirectResponse:
    """Move a shop product to another source product in one step: unlink + link, settings kept."""
    mapping = await session.get(SupplierProduct, mapping_id)
    if mapping is None or mapping.product_id is None:
        raise HTTPException(404, "Không tìm thấy liên kết sản phẩm")
    old_connection = await session.get(SupplierConnection, mapping.supplier_id)
    product = await session.get(Product, mapping.product_id)
    if old_connection is None or product is None:
        raise HTTPException(404, "Không tìm thấy sản phẩm")
    supplier_id_text, _, external_id = source.partition(":")
    try:
        supplier_id = uuid.UUID(supplier_id_text)
    except ValueError:
        raise HTTPException(400, "Sản phẩm nguồn mới không hợp lệ") from None
    new_connection = await session.get(SupplierConnection, supplier_id)
    if (
        new_connection is None or new_connection.store_id != old_connection.store_id
        or new_connection.provider_code == "KIEU_OTP" or not new_connection.api_key_encrypted
    ):
        raise HTTPException(400, "Nguồn mới không hợp lệ")
    remote = next(
        (row for row in new_connection.catalog_snapshot or []
         if isinstance(row, dict) and str(row.get("id")) == external_id),
        None,
    )
    if remote is None:
        raise HTTPException(400, "Hãy cập nhật danh sách sản phẩm nguồn trước")
    if new_connection.id == mapping.supplier_id and external_id == str(mapping.external_product_id):
        raise HTTPException(400, "Sản phẩm đang liên kết với nguồn này rồi")
    if await session.scalar(
        select(SupplierProduct.id).where(
            SupplierProduct.supplier_id == new_connection.id,
            SupplierProduct.external_product_id == external_id,
            SupplierProduct.product_id.is_not(None),
        )
    ):
        raise HTTPException(400, "Sản phẩm nguồn này đã liên kết với sản phẩm khác")
    if await session.scalar(
        select(SupplierOrder.id).where(
            SupplierOrder.supplier_product_id == mapping.id,
            SupplierOrder.status.in_(
                [SupplierOrderStatus.PENDING, SupplierOrderStatus.CALLING, SupplierOrderStatus.REVIEW]
            ),
        ).limit(1)
    ):
        raise HTTPException(400, "Sản phẩm đang có đơn mua từ nhà cung cấp chưa xong; chờ xong hoặc đối soát rồi hãy đổi")
    kept = {
        "priority": mapping.priority,
        "pricing_mode": mapping.pricing_mode,
        "markup_value": mapping.markup_value,
        "notify_on_restock": mapping.notify_on_restock,
        "is_enabled": mapping.is_enabled,
    }
    old = {
        "supplier_product_id": str(mapping.id), "supplier": old_connection.provider_code,
        "external_product_id": mapping.external_product_id, "external_name": mapping.external_name,
        "supplier_price_vnd": mapping.supplier_price_vnd, "retail_price_vnd": product.price_vnd,
    }
    await _detach_mapping(session, mapping)
    new_mapping = await _free_mapping(session, new_connection.id, external_id)
    price = int(remote["price"])
    new_mapping.product_id = product.id
    new_mapping.external_name = str(remote["name"])
    new_mapping.supplier_price_vnd = price
    new_mapping.supplier_stock = int(remote["stock"])
    new_mapping.pricing_mode = kept["pricing_mode"]
    new_mapping.notify_on_restock = kept["notify_on_restock"]
    new_mapping.is_enabled = kept["is_enabled"]
    new_mapping.priority = kept["priority"]  # đổi món giữ nguyên chỗ trong thứ tự ưu tiên
    new_mapping.last_restock_notified_at = None
    new_mapping.checked_at = datetime.now(UTC)
    if kept["pricing_mode"] == SupplierPricingMode.FIXED:
        new_mapping.markup_value = kept["markup_value"]
    else:
        new_mapping.markup_value = max(0, product.price_vnd - price)
    await session.flush()
    await reprice_from_sources(session, product, new_mapping)  # nhiều nguồn: theo nguồn đứng đầu
    session.add(AuditLog(
        actor=admin, action="SUPPLIER_PRODUCT_RELINKED", entity_type="supplier_product",
        entity_id=new_mapping.id,
        details={
            "product_id": str(product.id), "old": old,
            "new": {
                "supplier": new_connection.provider_code, "external_product_id": external_id,
                "external_name": new_mapping.external_name, "supplier_price_vnd": price,
                "retail_price_vnd": product.price_vnd,
            },
        },
    ))
    await session.commit()
    new_slug = next(
        (slug for slug, details in PROVIDERS.items() if details[0] == new_connection.provider_code),
        "custom",
    )
    return RedirectResponse(
        f"/admin/suppliers?provider={new_slug}&notice=" + quote("Đã đổi liên kết sang sản phẩm nguồn mới.")
        + f"#mapping-{new_mapping.id}",
        status_code=303,
    )
