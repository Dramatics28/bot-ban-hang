"""API cho đại lý /api/v1 + trang tài liệu /api/docs. Logic ở app/services/customer_api.py.

Xác thực: header `Authorization: Bearer <key>` hoặc `X-API-Key: <key>`. Lỗi luôn trả JSON
{"error": {"code", "message"}}.
"""

import html
import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app import ext
from app.db.session import get_session
from app.services import customer_api as api
from app.services.supplier_funds import SupplierFundsError, report_shortage
from app.services.supplier_orders import save_price

router = APIRouter(include_in_schema=False)
Session = Annotated[AsyncSession, Depends(get_session)]
REF = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def fail(exc: api.ApiError) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": exc.code, "message": exc.message}},
        status_code=exc.status,
        headers={"Cache-Control": "no-store"},
    )


def ok(data, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


async def caller_of(session: AsyncSession, authorization: str, x_api_key: str) -> api.Caller:
    raw = (x_api_key or authorization).strip()
    if raw[:7].lower() == "bearer ":  # nhận cả "Bearer sk_…", "sk_…" ở cả hai header
        raw = raw[7:]
    return await api.authenticate(session, raw)


Auth = Annotated[str, Header()]


@router.get("/api/v1/me")
async def me(session: Session, authorization: Auth = "", x_api_key: Auth = ""):
    try:
        caller = await caller_of(session, authorization, x_api_key)
        return ok(
            {
                "balance_vnd": await api.balance(session, caller),
                "currency": "VND",
                "telegram_username": caller.user.telegram_username,
                "shop": caller.bot.display_name,
            }
        )
    except api.ApiError as exc:
        return fail(exc)


@router.get("/api/v1/products")
async def products(session: Session, authorization: Auth = "", x_api_key: Auth = ""):
    try:
        caller = await caller_of(session, authorization, x_api_key)
        return ok({"products": await api.products(session, caller)})
    except api.ApiError as exc:
        return fail(exc)


class BuyIn(BaseModel):
    model_config = ConfigDict(extra="allow")  # trường riêng của dịch vụ cắm thêm (app/ext.py)

    product_id: uuid.UUID
    quantity: int = Field(default=1)
    client_ref: str | None = Field(default=None, max_length=64)
    customer_info: str | None = Field(default=None, max_length=2000)  # giao tay: email, ghi chú…

    @model_validator(mode="after")
    def _extra_fields(self):
        ext.check_buy_fields(self.model_extra)
        return self


@router.post("/api/v1/orders")
async def create_order(
    body: BuyIn, session: Session, authorization: Auth = "", x_api_key: Auth = "",
    x_expected_price: Annotated[int | None, Header(ge=0)] = None,
):
    try:
        caller = await caller_of(session, authorization, x_api_key)
        if body.client_ref is not None and not REF.fullmatch(body.client_ref):
            raise api.ApiError(400, "invalid_client_ref", "client_ref chỉ gồm chữ, số, _ . : - (≤64)")
        try:
            order, again = await api.buy(
                session, caller, product_id=body.product_id, quantity=body.quantity,
                client_ref=body.client_ref, customer_info=body.customer_info,
                extra=body.model_extra, expected_price=x_expected_price,
            )
            view = await api.order_view(session, order)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            if isinstance(exc.__cause__, SupplierFundsError):
                await report_shortage(session, exc.__cause__.shortage)
            if isinstance(exc, api.ApiError):
                await save_price(session, body.product_id, body.quantity)
            raise
        return ok({"order": view, "duplicate": again}, 200 if again else 201)
    except api.ApiError as exc:
        return fail(exc)


@router.get("/api/v1/orders")
async def list_orders(
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    authorization: Auth = "",
    x_api_key: Auth = "",
):
    try:
        caller = await caller_of(session, authorization, x_api_key)
        orders = await api.recent_orders(session, caller, limit)
        return ok({"orders": [await api.order_view(session, o) for o in orders]})
    except api.ApiError as exc:
        return fail(exc)


@router.get("/api/v1/orders/{order_code}")
async def get_order(order_code: str, session: Session, authorization: Auth = "", x_api_key: Auth = ""):
    try:
        caller = await caller_of(session, authorization, x_api_key)
        order = await api.find_order(session, caller, order_code[:32])
        return ok({"order": await api.order_view(session, order)})
    except api.ApiError as exc:
        return fail(exc)


@router.get("/api/docs", response_class=HTMLResponse)
async def docs(request: Request, lang: str = "vi"):
    base = html.escape(str(request.base_url).rstrip("/"))
    en = lang == "en"
    page = DOCS_EN if en else DOCS_VI
    for slot in DOCS_SLOTS:  # đoạn thêm của các dịch vụ cắm thêm
        page = page.replace("{%s}" % slot, ext.api_docs("en" if en else "vi", slot))
    return HTMLResponse(
        DOCS_SHELL.format(lang="en" if en else "vi", body=page.replace("{BASE}", base)),
        headers={"Cache-Control": "public, max-age=300"},
    )


DOCS_SHELL = """<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>API</title>
<style>
body{{font:15px/1.6 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;color:#1f2430;background:#f6f7fb}}
main{{max-width:860px;margin:0 auto;padding:28px 18px 60px}}
h1{{font-size:26px;margin:0 0 6px}}h2{{font-size:19px;margin:34px 0 10px;border-top:1px solid #e3e6ee;padding-top:22px}}
code,pre{{font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}}
pre{{background:#111827;color:#e5e7eb;padding:14px 16px;border-radius:10px;overflow:auto}}
code{{background:#eceff5;padding:1px 5px;border-radius:5px}}pre code{{background:none;padding:0}}
table{{border-collapse:collapse;width:100%;background:#fff;border-radius:10px;overflow:hidden}}
td,th{{border-bottom:1px solid #eceff5;padding:8px 10px;text-align:left;vertical-align:top}}
th{{background:#f0f2f8;font-weight:600}}.m{{display:inline-block;min-width:46px;font-weight:700;color:#2563eb}}
.top{{display:flex;justify-content:space-between;align-items:center;gap:12px}}a{{color:#2563eb}}
.note{{background:#fff7e6;border:1px solid #f5d48a;padding:10px 14px;border-radius:10px}}
</style></head><body><main>{body}</main></body></html>"""

DOCS_SLOTS = ("types", "products", "examples", "quantity", "stages", "errors", "note")
DOCS_VI = """<div class="top"><h1>API đại lý</h1><a href="?lang=en">English</a></div>
<p>Mua hàng tự động từ hệ thống của bạn bằng số dư ví trên bot. Mọi đơn mua qua API trừ tiền
ví giống như mua trên bot, và kết quả cũng được gửi vào Telegram của bạn.</p>
<h2>1. Lấy API key</h2>
<p>Bấm <b>🔑 API</b> trên bot hoặc nhắn admin shop để được cấp key. Key bắt đầu bằng <code>sk_live_</code>, chỉ hiện <b>một lần</b>.
Giữ kín như mật khẩu; lộ key thì thu hồi và tạo key mới. Mỗi người chỉ có 1 key đang dùng.</p>
<h2>2. Xác thực</h2>
<p>Gửi key trong header của mọi yêu cầu:</p>
<pre><code>X-API-Key: sk_live_xxxxxxxx</code></pre>
<p>Cũng nhận <code>Authorization: Bearer sk_live_…</code>. Địa chỉ gốc: <code>{BASE}/api/v1</code>. Dữ liệu trả về là JSON, tiền tính bằng VND (số nguyên).</p>
<h2>3. Các lệnh</h2>
<table><tr><th>Lệnh</th><th>Mô tả</th></tr>
<tr><td><span class="m">GET</span><code>/me</code></td><td>Số dư ví</td></tr>
<tr><td><span class="m">GET</span><code>/products</code></td><td>Sản phẩm bán qua API: id, loại, tên, danh mục, giá, tồn kho</td></tr>
<tr><td><span class="m">POST</span><code>/orders</code></td><td>Mua và trả tiền bằng ví</td></tr>
<tr><td><span class="m">GET</span><code>/orders/{mã đơn}</code></td><td>Trạng thái đơn và kết quả</td></tr>
<tr><td><span class="m">GET</span><code>/orders?limit=20</code></td><td>Các đơn gần nhất (tối đa 100)</td></tr></table>
<h2>4. Loại sản phẩm</h2>
<p>Mỗi sản phẩm trong <code>/products</code> có <code>type</code>. Cách mua và chỗ lấy kết quả khác nhau theo loại:</p>
<table><tr><th>type</th><th>Gửi khi mua</th><th>Kết quả</th></tr>
<tr><td><code>auto</code><br>Giao tự động</td><td><code>product_id</code>, <code>quantity</code> (1–<code>max_quantity</code>)</td><td>Thường có ngay trong <code>accounts</code></td></tr>
<tr><td><code>manual</code><br>Giao tay</td><td><code>product_id</code>, <code>quantity</code>; nếu <code>requires_info</code> là true thì gửi thêm <code>customer_info</code> theo <code>info_prompt</code> (ví dụ email)</td><td>Nhân viên xử lý rồi giao. Gọi lại <code>GET /orders/{mã đơn}</code> tới khi <code>completed</code>, xem <code>result</code></td></tr>
<tr><td><code>otp</code><br>Thuê OTP</td><td><code>product_id</code> (mỗi đơn 1)</td><td>Vài giây sau có số trong <code>otp.phone</code>. Dùng số đó để nhận mã, mã về trong <code>otp.code</code>. Không có mã trước <code>otp.expires_at</code> thì tự hoàn ví (<code>refunded</code>)</td></tr>
{types}<tr><td><code>rental</code><br>Thuê tài khoản</td><td><code>product_id</code> (mỗi đơn 1)</td><td>Bot tự chuẩn bị tài khoản, thường trong vài chục giây. Xong thì <code>completed</code>, thông tin đăng nhập trong <code>result</code>, hạn dùng trong <code>expires_at</code> (thời gian thuê: <code>duration_days</code> ngày)</td></tr></table>
<p>Các trường khác trong <code>/products</code>:</p>
<table><tr><th>Trường</th><th>Ý nghĩa</th></tr>
<tr><td><code>stock</code></td><td>Số còn bán được. <code>null</code> là không giới hạn</td></tr>
<tr><td><code>available</code></td><td>false là đang hết hàng hoặc tạm ngưng, chưa mua được</td></tr>
<tr><td><code>max_quantity</code></td><td>Số lượng nhiều nhất cho một đơn</td></tr>
<tr><td><code>warranty_days</code>, <code>warranty_hours</code></td><td>Thời gian bảo hành, <b>cộng cả hai</b>. Ví dụ 1 và 12 là 1 ngày 12 giờ; 0 và 2 là 2 giờ; cả hai bằng 0 là không bảo hành</td></tr>
<tr><td><code>duration_days</code></td><td>Chỉ có ở <code>rental</code>: số ngày thuê</td></tr>
<tr><td><code>processing_time</code></td><td>Thời gian xử lý dự kiến (chữ). Chỉ có khi shop đã ghi, không có ở <code>auto</code></td></tr>
<tr><td><code>description</code></td><td>Mô tả sản phẩm, có thể rỗng</td></tr></table>
<h2>5. Ví dụ</h2>
<p>Xem số dư:</p>
<pre><code>curl {BASE}/api/v1/me -H "X-API-Key: $KEY"

{"balance_vnd": 250000, "currency": "VND", "telegram_username": "ban", "shop": "Shop"}</code></pre>
<p>Danh sách sản phẩm:</p>
<pre><code>curl {BASE}/api/v1/products -H "X-API-Key: $KEY"

{"products": [
  {"id": "6f1c…", "type": "auto", "name": "ChatGPT Plus 1 tháng", "category": "AI",
   "price_vnd": 120000, "stock": 14, "available": true, "max_quantity": 14,
   "warranty_days": 1, "warranty_hours": 12, "description": "…"},
  {"id": "8a2d…", "type": "manual", "name": "Nâng cấp Gemini", "price_vnd": 90000,
   "stock": null, "available": true, "max_quantity": 99,
   "requires_info": true, "info_prompt": "Gửi email tài khoản cần nâng cấp", …},
  {"id": "1b7e…", "type": "otp", "name": "OTP ChatGPT", "price_vnd": 15000, "max_quantity": 1, …}{products}]}</code></pre>
<p>Mua hàng giao tự động (nên gửi <code>client_ref</code> là mã đơn bên bạn, để gửi lại khi mất mạng không bị mua 2 lần):</p>
<pre><code>curl -X POST {BASE}/api/v1/orders -H "X-API-Key: $KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"product_id": "6f1c…", "quantity": 2, "client_ref": "DON-1001"}'

{"order": {"order_code": "DH-ABCDE-FGHIJ", "type": "auto", "status": "completed",
  "product_name": "ChatGPT Plus 1 tháng", "quantity": 2, "unit_price_vnd": 120000, "total_vnd": 240000,
  "accounts": ["mail1|pass1", "mail2|pass2"], …}, "duplicate": false}</code></pre>
<p>Giá có thể đổi giữa lúc bạn xem và lúc bạn mua. Gửi thêm header <code>X-Expected-Price: 120000</code> (giá mỗi món
bạn đã thấy) thì khi giá cao hơn mức đó, API trả lỗi <code>price_changed</code> kèm giá mới và không trừ tiền.
Không gửi thì đơn tính theo giá hiện tại.</p>
<p>Một số sản phẩm có thể trả <code>"status": "processing"</code>: gọi
<code>GET /orders/{mã đơn}</code> sau vài giây tới khi thành <code>completed</code>.</p>
<p>Mua hàng giao tay kèm thông tin:</p>
<pre><code>curl -X POST {BASE}/api/v1/orders -H "X-API-Key: $KEY" -H "Content-Type: application/json" \\
  -d '{"product_id": "8a2d…", "customer_info": "khach@gmail.com", "client_ref": "DON-1002"}'

{"order": {"order_code": "DH-KLMNP-QRSTU", "type": "manual", "status": "processing",
  "stage": "waiting_staff", "customer_info": "khach@gmail.com", "result": null, …}}

# vài phút sau: GET /orders/DH-KLMNP-QRSTU
{"order": {…, "status": "completed", "result": "Đã nâng cấp xong, đăng nhập lại để dùng", …}}</code></pre>
<p>Thuê OTP:</p>
<pre><code>curl -X POST {BASE}/api/v1/orders -H "X-API-Key: $KEY" -H "Content-Type: application/json" \\
  -d '{"product_id": "1b7e…", "client_ref": "DON-1003"}'

# GET /orders/{mã đơn} mỗi 3–5 giây
{"order": {…, "type": "otp", "status": "processing", "stage": "waiting_otp",
  "otp": {"phone": "0912345678", "phone_international": "+84912345678",
          "expires_at": "2026-12-21T10:15:00+00:00", "code": null}}}
{"order": {…, "status": "completed", "otp": {…, "code": "482913"},
  "result": "Số điện thoại: 0912345678\\nMã OTP: 482913"}}</code></pre>
{examples}<h2>6. Trạng thái đơn</h2>
<table><tr><th>status</th><th>Ý nghĩa</th></tr>
<tr><td><code>processing</code></td><td>Đã trừ tiền, đang xử lý. Xem <code>stage</code></td></tr>
<tr><td><code>completed</code></td><td>Xong: xem <code>accounts</code> (auto) hoặc <code>result</code> (manual, otp, rental…)</td></tr>
<tr><td><code>refunded</code></td><td>Không làm được, tiền đã hoàn về ví</td></tr>
<tr><td><code>cancelled</code></td><td>Đơn đã huỷ</td></tr></table>
<p>Khi <code>processing</code>, <code>stage</code> cho biết đơn đang ở đâu:</p>
<table><tr><th>stage</th><th>Ý nghĩa</th></tr>
<tr><td><code>waiting_staff</code></td><td>Giao tay: chờ nhân viên giao</td></tr>
<tr><td><code>renting_number</code></td><td>OTP: đang thuê số</td></tr>
<tr><td><code>waiting_otp</code></td><td>OTP: đã có số, đang chờ mã</td></tr>
{stages}<tr><td><code>preparing</code></td><td>Thuê tài khoản: đang chuẩn bị tài khoản</td></tr>
<tr><td><code>needs_review</code></td><td>Có sự cố, admin đang kiểm tra và xử lý tay (giao hoặc hoàn tiền)</td></tr></table>
<p><code>refunded_vnd</code> là số tiền đã hoàn về ví cho đơn (cả đơn hoặc một phần).</p>
<h2>7. Lỗi</h2>
<pre><code>{"error": {"code": "insufficient_balance", "message": "Số dư ví không đủ"}}</code></pre>
<table><tr><th>HTTP</th><th>code</th><th>Ý nghĩa</th></tr>
<tr><td>401</td><td><code>invalid_key</code></td><td>Sai key hoặc key đã bị thu hồi</td></tr>
<tr><td>403</td><td><code>account_locked</code>, <code>shop_closed</code></td><td>Tài khoản bị khoá / shop tạm ngưng</td></tr>
<tr><td>400</td><td><code>invalid_quantity</code>, <code>not_supported</code>, <code>invalid_client_ref</code></td><td>Dữ liệu gửi lên chưa đúng</td></tr>
<tr><td>400</td><td><code>info_required</code>, <code>invalid_info</code></td><td>Giao tay: thiếu hoặc sai <code>customer_info</code></td></tr>
<tr><td>400</td><td><code>price_changed</code></td><td>Giá vừa tăng (cao hơn <code>X-Expected-Price</code> nếu bạn có gửi), ví không bị trừ</td></tr>
{errors}<tr><td>422</td><td>(không có)</td><td>Yêu cầu sai định dạng, ví dụ thiếu <code>product_id</code>. Nội dung trả về nằm trong <code>detail</code>, không có <code>error</code></td></tr>
<tr><td>402</td><td><code>insufficient_balance</code></td><td>Số dư ví không đủ, hãy nạp thêm trên bot</td></tr>
<tr><td>404</td><td><code>product_not_found</code>, <code>order_not_found</code></td><td>Không tìm thấy</td></tr>
<tr><td>409</td><td><code>purchase_failed</code>, <code>temporarily_unavailable</code></td><td>Hết hàng hoặc tạm chưa mua được, ví không bị trừ</td></tr></table>
<p class="note">Khi gặp lỗi, ví không bị trừ tiền.{note}</p>"""

DOCS_EN = """<div class="top"><h1>Reseller API</h1><a href="?lang=vi">Tiếng Việt</a></div>
<p>Buy automatically from your own system using your bot wallet balance. API orders are charged
to the wallet exactly like bot orders, and results are also sent to your Telegram.</p>
<h2>1. Get an API key</h2>
<p>Tap <b>🔑 API</b> in the bot or ask the shop admin for a key. Keys start with <code>sk_live_</code> and are shown <b>once</b>.
Keep it secret like a password; if it leaks, revoke it and create a new one. Each person has one active key.</p>
<h2>2. Authentication</h2>
<pre><code>X-API-Key: sk_live_xxxxxxxx</code></pre>
<p><code>Authorization: Bearer sk_live_…</code> also works. Base URL: <code>{BASE}/api/v1</code>. Responses are JSON; amounts are integer VND.</p>
<h2>3. Endpoints</h2>
<table><tr><th>Endpoint</th><th>Description</th></tr>
<tr><td><span class="m">GET</span><code>/me</code></td><td>Wallet balance</td></tr>
<tr><td><span class="m">GET</span><code>/products</code></td><td>Products sold via API: id, type, name, category, price, stock</td></tr>
<tr><td><span class="m">POST</span><code>/orders</code></td><td>Buy and pay from the wallet</td></tr>
<tr><td><span class="m">GET</span><code>/orders/{order_code}</code></td><td>Order status and result</td></tr>
<tr><td><span class="m">GET</span><code>/orders?limit=20</code></td><td>Latest orders (max 100)</td></tr></table>
<h2>4. Product types</h2>
<table><tr><th>type</th><th>Send when buying</th><th>Result</th></tr>
<tr><td><code>auto</code></td><td><code>product_id</code>, <code>quantity</code> (1–<code>max_quantity</code>)</td><td>Usually right away in <code>accounts</code></td></tr>
<tr><td><code>manual</code></td><td><code>product_id</code>, <code>quantity</code>; if <code>requires_info</code> is true also <code>customer_info</code> as <code>info_prompt</code> asks (e.g. an email)</td><td>Staff deliver it. Poll <code>GET /orders/{order_code}</code> until <code>completed</code>, read <code>result</code></td></tr>
<tr><td><code>otp</code></td><td><code>product_id</code> (one per order)</td><td>The rented number appears in <code>otp.phone</code>, the code in <code>otp.code</code>. No code before <code>otp.expires_at</code>: refunded automatically</td></tr>
{types}<tr><td><code>rental</code></td><td><code>product_id</code> (one per order)</td><td>The account is prepared automatically, usually within seconds. <code>completed</code> with login details in <code>result</code> and the end of the rental in <code>expires_at</code> (<code>duration_days</code> days)</td></tr></table>
<p>Other fields in <code>/products</code>:</p>
<table><tr><th>Field</th><th>Meaning</th></tr>
<tr><td><code>stock</code></td><td>How many can be bought. <code>null</code> means unlimited</td></tr>
<tr><td><code>available</code></td><td>false: out of stock or paused, cannot be bought now</td></tr>
<tr><td><code>max_quantity</code></td><td>Largest quantity for one order</td></tr>
<tr><td><code>warranty_days</code>, <code>warranty_hours</code></td><td>Warranty length, <b>added together</b>. 1 and 12 is 1 day 12 hours; 0 and 2 is 2 hours; both 0 is no warranty</td></tr>
<tr><td><code>duration_days</code></td><td><code>rental</code> only: length of the rental in days</td></tr>
<tr><td><code>processing_time</code></td><td>Expected processing time (text). Only when the shop has set it, never for <code>auto</code></td></tr>
<tr><td><code>description</code></td><td>Product description, may be empty</td></tr></table>
<h2>5. Examples</h2>
<pre><code>curl {BASE}/api/v1/products -H "X-API-Key: $KEY"

curl -X POST {BASE}/api/v1/orders -H "X-API-Key: $KEY" -H "Content-Type: application/json" \\
  -d '{"product_id": "6f1c…", "quantity": 2, "client_ref": "ORDER-1001"}'

curl -X POST {BASE}/api/v1/orders -H "X-API-Key: $KEY" -H "Content-Type: application/json" \\
  -d '{"product_id": "8a2d…", "customer_info": "buyer@gmail.com", "client_ref": "ORDER-1002"}'

curl -X POST {BASE}/api/v1/orders -H "X-API-Key: $KEY" -H "Content-Type: application/json" \\
  -d '{"product_id": "1b7e…", "client_ref": "ORDER-1003"}'

{examples}{"order": {"order_code": "DH-ABCDE-FGHIJ", "type": "otp", "status": "processing", "stage": "waiting_otp",
  "otp": {"phone": "0912345678", "phone_international": "+84912345678",
          "expires_at": "2026-12-21T10:15:00+00:00", "code": null}, …}, "duplicate": false}</code></pre>
<p>Send <code>client_ref</code> (your own order id): retrying with the same value returns the
first order instead of buying again. Send the header <code>X-Expected-Price: 120000</code> (the unit price you saw)
to get a <code>price_changed</code> error, without being charged, if the price went up; without it the current price applies. For <code>processing</code> orders poll
<code>GET /orders/{order_code}</code> every few seconds until <code>completed</code> or <code>refunded</code>.{quantity}</p>
<h2>6. Order status</h2>
<table><tr><th>status</th><th>Meaning</th></tr>
<tr><td><code>processing</code></td><td>Paid, in progress; see <code>stage</code></td></tr>
<tr><td><code>completed</code></td><td>Done: see <code>accounts</code> (auto) or <code>result</code> (manual, otp, rental…)</td></tr>
<tr><td><code>refunded</code></td><td>Could not deliver, refunded to the wallet</td></tr>
<tr><td><code>cancelled</code></td><td>Cancelled</td></tr></table>
<table><tr><th>stage</th><th>Meaning</th></tr>
<tr><td><code>waiting_staff</code></td><td>Manual: waiting for staff</td></tr>
<tr><td><code>renting_number</code></td><td>OTP: renting a number</td></tr>
<tr><td><code>waiting_otp</code></td><td>OTP: number ready, waiting for the code</td></tr>
{stages}<tr><td><code>preparing</code></td><td>Rental: preparing the account</td></tr>
<tr><td><code>needs_review</code></td><td>A problem: an admin is checking it by hand (delivers or refunds)</td></tr></table>
<h2>7. Errors</h2>
<pre><code>{"error": {"code": "insufficient_balance", "message": "…"}}</code></pre>
<table><tr><th>HTTP</th><th>code</th></tr>
<tr><td>401</td><td><code>invalid_key</code></td></tr>
<tr><td>403</td><td><code>account_locked</code>, <code>shop_closed</code></td></tr>
<tr><td>400</td><td><code>invalid_quantity</code>, <code>not_supported</code>, <code>invalid_client_ref</code>, <code>info_required</code>, <code>invalid_info</code>, <code>price_changed</code>{errors}</td></tr>
<tr><td>402</td><td><code>insufficient_balance</code></td></tr>
<tr><td>422</td><td>Malformed request, e.g. no <code>product_id</code>. The body has <code>detail</code> instead of <code>error</code></td></tr>
<tr><td>404</td><td><code>product_not_found</code>, <code>order_not_found</code></td></tr>
<tr><td>409</td><td><code>purchase_failed</code>, <code>temporarily_unavailable</code></td></tr></table>
<p class="note">On any error the wallet is not charged.{note}</p>"""
