# Bot bán hàng Telegram và web quản trị

Bot bán tài khoản, sản phẩm số trên Telegram: danh mục, kho hàng, ví, chuyển khoản VND tự duyệt
(Siêu Thị Code), USDT qua Binance, bảo hành, thông báo, API cho đại lý và nguồn hàng "API tùy chỉnh".

Cần có: Python 3.11 trở lên, một tên miền có HTTPS, token bot lấy từ @BotFather.

## Cách 1: hosting cPanel (có Terminal hoặc SSH, cho chạy CGI)

Thay `TEN_CPANEL` bằng tên tài khoản cPanel của bạn ở mọi chỗ.

1. Giải nén vào `/home/TEN_CPANEL/botapp/src`, sao cho có `/home/TEN_CPANEL/botapp/src/app`.
2. Mở Terminal và cài thư viện:

   ```bash
   cd ~/botapp
   mkdir -p data run && chmod 700 data run
   python3.11 -m venv venv
   venv/bin/pip install -r src/requirements.txt
   cp src/.env.example src/.env && chmod 600 src/.env
   ```

3. Sửa `~/botapp/src/.env`: điền `APP_SECRET`, `ADMIN_PASSWORD`, `PUBLIC_BASE_URL`, `DATABASE_URL`.
4. Tạo cơ sở dữ liệu:

   ```bash
   cd ~/botapp/src && ../venv/bin/python -m alembic upgrade head
   ```

5. Chép `deploy/cpanel/app.cgi` và `deploy/cpanel/.htaccess` vào thư mục gốc của tên miền
   (nên dùng tên miền hoặc tên miền phụ riêng). Đổi `TEN_CPANEL` trong `app.cgi`, rồi chạy
   `chmod 755 app.cgi`.
6. Thêm Cron Job chạy mỗi phút:

   ```
   * * * * * cd ~/botapp/src && CPANEL_RUNNER=on flock -n ~/botapp/cron.lock ~/botapp/venv/bin/python -m app.worker.cpanel_cron >> ~/botapp/cron.log 2>&1
   ```

7. Mở `https://ten-mien-cua-ban/admin`, đăng nhập bằng `ADMIN_USERNAME` và `ADMIN_PASSWORD`.
8. Vào mục Bot, mở bot có sẵn, dán token BotFather. Bot trả lời sau tối đa khoảng 10 phút
   (lượt chạy kế tiếp). Không cần bấm "Đăng ký webhook".

## Cách 2: VPS

Cài thư viện, `.env` và cơ sở dữ liệu như bước 2 đến 4, rồi cho hai lệnh này chạy nền
(ví dụ bằng systemd), đặt Nginx hoặc Caddy có HTTPS phía trước cổng 8000:

```bash
venv/bin/python -m uvicorn app.web.main:app --host 127.0.0.1 --port 8000
```

```bash
venv/bin/python -m app.worker.main
```

Chạy cả hai trong thư mục `src`. Đăng nhập, dán token bot, rồi bấm "Đăng ký webhook" ở trang bot.
Không chạy cron của Cách 1 cùng lúc.

## Sau khi vào được web

1. Tài chính › Thanh toán: thêm tài khoản nhận tiền và gắn vào bot.
2. Thêm danh mục, sản phẩm, nhập hàng vào kho.
3. Ở trang Thông báo, điền ID Telegram của bạn để nhận thông báo (lấy ID ở @userinfobot).
4. Mua thử một đơn giá nhỏ trước khi mở bán.

## Nguồn hàng "API tùy chỉnh"

Trang Nguồn API › Thêm nguồn cần tên, địa chỉ `https://` và khoá API. Nguồn phải nói đúng giao
thức dưới đây. Đây cũng là giao thức API đại lý của chính phần mềm này (`/api/docs`), nên shop
khác chạy cùng phần mềm nối được ngay với địa chỉ `https://ten-mien-shop-do/api/v1`.

Khoá gửi ở header `X-API-Key`.

| Lệnh | Trả về |
|---|---|
| `GET /me` | `{"balance_vnd": 500000}` |
| `GET /products` | `{"products": [{"id", "name", "price_vnd", "stock", "description"}]}` |
| `POST /orders` với `{"product_id", "quantity", "client_ref"}` | `{"order": {"order_code", "status", "total_vnd", "accounts": ["..."]}}` |
| `GET /orders/{order_code}` | như `POST /orders` |

- `status` là `completed` (đã có hàng), `processing` (đang giao), `refunded` hoặc `cancelled`.
- Gửi lại cùng `client_ref` thì nguồn phải trả đơn cũ, không trừ tiền lần nữa.
- Lỗi 402 là thiếu tiền, 409 là hết hàng, 400/404/422 là từ chối. Các lỗi này nghĩa là chưa trừ tiền.

Nguồn có API kiểu khác thì cần viết thêm một client giống `CustomApiClient` trong
`app/services/supplier_api.py`, rồi khai báo ở `supplier_client()` (`app/services/supplier_orders.py`)
và `PROVIDERS` (`app/web/suppliers.py`).

## Sao lưu và cập nhật

Sao lưu file cơ sở dữ liệu trong `data` cùng với file `.env`. Mất `APP_SECRET` thì không đọc lại
được token và kho hàng đã mã hoá. Bộ mã này dành cho bản cài mới; không chép đè lên một bản cũ
đang chạy vì cấu trúc cơ sở dữ liệu được đánh số lại từ đầu.

## Chạy test

```bash
pip install -e ".[dev]" && pytest
```
