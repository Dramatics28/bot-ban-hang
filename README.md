# Bot bán hàng Telegram và web quản trị

Bot bán tài khoản, sản phẩm số trên Telegram: danh mục, kho hàng, ví, chuyển khoản VND tự duyệt
(Siêu Thị Code), USDT qua Binance, bảo hành, thông báo, API cho đại lý và nối nguồn hàng qua API.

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

7. Mở `https://ten-mien-cua-ban/admin-moi`, đăng nhập bằng `ADMIN_USERNAME` và `ADMIN_PASSWORD`.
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

## Nối nguồn hàng

Vào trang Nguồn API › Thêm nguồn, chọn kiểu API, điền tên, địa chỉ `https://` và khoá, bấm **Kiểm tra
kết nối** rồi **Lưu nguồn**. Phần mềm không cài sẵn nguồn nào: địa chỉ và khoá do bạn xin từ bên bán hàng cho bạn.

### Nối với một shop chạy cùng phần mềm này

1. Vào bot Telegram của shop đó, bấm nút **🔑 API** để lấy khoá. Không thấy nút thì nhờ chủ shop mở
   quyền API cho tài khoản của bạn.
2. Nạp tiền vào ví của bạn trên bot đó. Mỗi đơn hàng sẽ trừ vào ví này.
3. Ở web của bạn, thêm nguồn với kiểu **Shop cùng phần mềm / API tùy chỉnh**, địa chỉ
   `https://ten-mien-shop-do/api/v1` và khoá vừa lấy.
4. Mở nguồn vừa thêm, chọn hàng muốn bán, đặt giá bán của bạn.

Chỉ lấy được hàng giao tự động. Hàng giao tay, thuê tài khoản và thuê OTP của shop đó không hiện ra.

### Giao thức "API tùy chỉnh"

Tài liệu đầy đủ nằm ở `/api/docs` trên web của mỗi shop.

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

### Các kiểu API khác

Nguồn của bạn không theo giao thức trên thì đối chiếu tài liệu của họ với bảng này. Địa chỉ điền vào
là phần đứng trước các lệnh. Chọn sai kiểu thì nút Kiểm tra kết nối sẽ báo lỗi.

| Kiểu | Khoá gửi ở | Số dư | Danh sách hàng | Mua hàng |
|---|---|---|---|---|
| A | `X-API-Key` | `GET /partner/balance` | `GET /partner/products` | `POST /partner/orders` |
| B | `X-API-Key` | `POST /api/wallet/balance` | `GET /api/products` | `POST /api/orders` |
| C | `X-API-Key` | `GET /api/balance` | `GET /api/products` | `POST /api/buy` |
| D | `Authorization: Bearer` | `GET /balance` | `GET /products` | `POST /purchase` |
| E | `Authorization: Bearer` | `GET /me` | `GET /products?limit=&offset=` | `POST /orders` |
| F | `Authorization: Bearer` | `GET /me` | `GET /catalog` | `POST /orders` |
| G | `X-API-Key` | `GET /balance` | `GET /menu` | `POST /orders` |
| OTP | tham số `api_key` | `GET /balance` | `GET /services` | `GET /rent?serviceId=` |

Kiểu OTP dùng để thuê số nhận mã. Thêm nguồn xong, mở nguồn để xem mã từng dịch vụ, rồi tạo sản phẩm
loại Nhận đơn và điền mã đó vào ô "Mã dịch vụ OTP". Khách trả tiền xong bot tự thuê số, gửi số và mã;
không có mã về thì bot hoàn tiền vào ví của khách. Chỉ thêm được một nguồn OTP.

Nguồn có API kiểu khác thì cần viết thêm một client giống `CustomApiClient` trong
`app/services/supplier_api.py`, rồi khai báo ở `CLIENTS` (`app/services/supplier_orders.py`)
và `PROVIDERS` (`app/web/suppliers.py`).

## Sao lưu

Sao lưu file cơ sở dữ liệu trong `data` cùng với file `.env`. Mất `APP_SECRET` thì không đọc lại
được token và kho hàng đã mã hoá.

## Khi có bản mới

**Nhận thông báo:** mở trang repo trên GitHub, bấm **Watch › Custom**, tích **Releases** rồi **Apply**.
Có bản mới thì GitHub báo cho bạn. Các bản và nội dung thay đổi nằm ở mục Releases.

**Cập nhật trên cPanel:**

1. Sao lưu file cơ sở dữ liệu và `.env` như trên.
2. Tải file zip ở bản mới nhất trong Releases, giải nén rồi chép đè mọi thứ bên trong vào
   `~/botapp/src`. File zip không có `.env`
   và `data` nên hai thứ này giữ nguyên. Cài bằng `git clone` thì chỉ cần `git pull` trong `src`.
3. Chạy:

   ```bash
   cd ~/botapp/src && ../venv/bin/pip install -r requirements.txt && ../venv/bin/python -m alembic upgrade head
   ```

4. Bản mới có đổi `deploy/cpanel/app.cgi` thì chép lại file đó như lúc cài.

**Trên VPS:** làm bước 1 đến 3 rồi khởi động lại hai lệnh chạy nền.

Bản bot cũ có cơ sở dữ liệu không tạo từ bộ mã này thì không cập nhật kiểu này được, phải cài mới.

## Chạy test

```bash
pip install -e ".[dev]" && pytest
```
