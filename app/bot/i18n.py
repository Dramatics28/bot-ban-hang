from contextvars import ContextVar

MESSAGES = {
    "vi": {
        "choose_language": "Chào mừng bạn! Vui lòng chọn ngôn ngữ:",
        "home": "Bạn muốn làm gì?",
        "shop": "🛍 Mua hàng",
        "orders": "💳 Ví & lịch sử",
        "language": "🌐 Ngôn ngữ",
        "back_home": "🏠 Trang chính",
        "updating": "Đang cập nhật.",
        "back": "⬅️ Quay lại",
        "back_shop": "⬅️ Mua hàng",
        "refresh": "🔄 Làm mới",
        "refresh_done": "Đã cập nhật danh sách sản phẩm.",
        "stock_refreshed": "Đã cập nhật tồn kho mới nhất.",
        "wallet_history": "💳 Ví & lịch sử",
        "account": "👤 Tài khoản",
        "quick_products": "🛒 Sản phẩm",
        "open_web_app": "🛍 Mở cửa hàng",
        "open_web_app_preview": "🛍 Xem trước cửa hàng (khách chưa thấy)",
        "quick_account": "👤 Tài khoản",
        "quick_orders": "📦 Đơn hàng",
        "quick_support": "💬 Hỗ trợ",
        "api_button": "🔑 API",
        "api_contact": "🔑 Liên hệ hỗ trợ để mở API cho tài khoản của bạn.",
        "api_intro": "🔑 <b>API đại lý</b>\nMua hàng tự động từ web/app của bạn bằng số dư ví trên bot. Mỗi đơn qua API trừ ví như mua trên bot.",
        "api_keys_none": "Bạn chưa có API key.",
        "api_keys_list": "Key đang dùng:",
        "api_never_used": "chưa dùng",
        "api_last_used": "dùng lần cuối",
        "api_docs_text": "📄 Tài liệu: {url}",
        "api_create": "➕ Tạo key mới",
        "api_docs": "📄 Tài liệu API",
        "api_revoke": "🗑 Thu hồi {prefix}…",
        "api_created": "✅ Key mới (chỉ gửi 1 lần, giữ kín như mật khẩu):\n<code>{key}</code>\n\nLộ key thì bấm 🔑 API → Thu hồi rồi tạo key mới.",
        "api_copy": "📋 Sao chép key",
        "api_limit": "Mỗi người chỉ có 1 API key. Bấm 🔑 API, thu hồi key cũ rồi tạo key mới.",
        "api_revoked": "Đã thu hồi key, mọi lệnh dùng key này sẽ bị từ chối.",
        "api_closed": "🔑 Cửa hàng chưa mở API cho tài khoản này. Liên hệ hỗ trợ nhé.",
        "account_profile_title": "Tài khoản Telegram",
        "telegram_id": "Telegram ID",
        "username": "Username",
        "preferred_language": "Ngôn ngữ",
        "notification_status": "Thông báo hàng mới",
        "enable_notifications": "🔔 Bật thông báo hàng mới",
        "disable_notifications_setting": "🔕 Tắt thông báo hàng mới",
        "enabled": "Đang bật",
        "disabled": "Đã tắt",
        "top_up": "💵 Nạp tiền",
        "more_history": "📜 Xem thêm lịch sử",
        "back_wallet": "⬅️ Quay lại Ví & lịch sử",
        "stock_button": "(còn {stock})",
        "available_button": "(còn hàng)",
        "sold_out_button": "(hết hàng)",
        "paused_button": "(tạm chưa bán)",
        "paused_source_button": "(nguồn còn {stock} · tạm chưa bán)",
        "account_title": "Tài khoản của bạn",
        "wallet_balance": "Số dư ví",
        "completed_orders_count": "Tổng đơn hoàn thành",
        "total_spent": "Tổng chi tiêu",
        "latest_orders": "Đơn gần nhất",
        "no_completed_orders": "Bạn chưa có đơn hoàn thành.",
        "choose_topup_amount": "Chọn số tiền muốn nạp:",
        "choose_topup_method": "💵 <b>Nạp tiền</b>\n\nChọn cách nạp:",
        "choose_topup_amount_with": "💵 <b>Nạp tiền · {method}</b>\n\nChọn số tiền muốn nạp:",
        "topup_method_vnd": "🏦 Chuyển khoản VND",
        "topup_method_pay": "💲 USDT · Binance Pay",
        "topup_method_bep20": "💲 USDT · BEP20 (BNB Smart Chain)",
        "topup_method_trc20": "💲 USDT · TRC20 (Tron)",
        "topup_change_method": "🔁 Đổi cách nạp",
        "topup_other": "✏️ Nhập số khác",
        "enter_topup_amount": "Nhập số tiền muốn nạp (từ 10.000đ đến 100.000.000đ):",
        "invalid_topup_amount": "❌ Số tiền không hợp lệ. Nhập từ 10.000đ đến 100.000.000đ, ví dụ 150000 hoặc 150k.",
        "order_history_title": "Lịch sử đơn hàng",
        "choose_shop": "Chọn sản phẩm hoặc danh mục:",
        "empty_shop": "Cửa hàng chưa có sản phẩm.",
        "choose_product": "Chọn sản phẩm:",
        "empty_category": "Danh mục này chưa có sản phẩm đang bán.",
        "available": "Còn hàng",
        "sold_out": "Hết hàng",
        "paused": "Tạm chưa bán",
        "source_stock_paused": "📦 Nguồn còn {stock} · hiện chưa thể đặt mua",
        "manual_service": "Dịch vụ xử lý thủ công",
        "price": "Giá",
        "status": "Trạng thái",
        "stock": "Tồn kho",
        "stock_sales_stats": "📊 KHO: ✅{stock} còn │ 🔴{sold} đã bán",
        "manual_order_stats": "📊 ĐƠN: 🔴{sold} đã bán",
        "warranty": "Bảo hành",
        "create_order": "🧾 Tạo đơn",
        "no_orders": "Bạn chưa có đơn nào.",
        "recent_orders": "20 đơn gần nhất",
        "language_saved": "Đã chuyển sang Tiếng Việt.",
        "order_created": "Đã tạo đơn",
        "pay_with_wallet": "💳 Thanh toán bằng ví",
        "wallet_payment_available": (
            "Số dư ví của bạn đủ trả đơn này. Chọn nút bên dưới nếu muốn dùng ví."
        ),
        "wallet_paid": "Đã thanh toán {amount} bằng ví. Bot đang xử lý đơn {order_code}.",
        "bank": "Ngân hàng",
        "account_number": "Số tài khoản",
        "account_name": "Chủ tài khoản",
        "amount": "Số tiền",
        "transfer_content": "Nội dung",
        "copy_bank": "📋 Sao chép ngân hàng",
        "copy_account_number": "📋 Sao chép STK",
        "copy_account_name": "📋 Sao chép tên chủ TK",
        "copy_amount": "📋 Sao chép số tiền",
        "copy_transfer_content": "📋 Sao chép nội dung CK",
        "pay_exact": "Vui lòng chuyển đúng số tiền và nội dung. Đơn hết hạn sau {minutes} phút.",
        "payment_unavailable": "Cổng thanh toán đang được cấu hình. Vui lòng liên hệ cửa hàng.",
        "pending_payment": "Chờ thanh toán",
        "paid": "Đã thanh toán",
        "fulfilled": "Đã giao",
        "expired": "Hết hạn",
        "cancelled": "Đã hủy",
        # No reason: it also covers refunds when the bot had a problem (never say "hết hàng").
        "paid_out_of_stock_status": "Đã trả tiền · đã hoàn vào số dư",
        "cancel_order": "Hủy đơn",
        "order_cancelled": "Đã hủy đơn {order_code}.",
        "order_cannot_cancel": "Đơn này không còn ở trạng thái chờ thanh toán.",
        "existing_order_reused": (
            "Bạn đã có đơn {order_code} cho sản phẩm này. Bot mở lại đơn cũ thay vì tạo thêm."
        ),
        "paid_out_of_stock": (
            "Thanh toán đã nhận nhưng sản phẩm vừa hết hàng. Toàn bộ tiền đã được cộng "
            "vào số dư của bạn; vui lòng chọn sản phẩm khác hoặc liên hệ hỗ trợ."
        ),
        "supplier_problem": (
            "⚠️ Đơn này cần shop hỗ trợ trực tiếp. Số dư của bạn vẫn còn nguyên, chưa bị trừ. "
            "Bạn nhắn {support} để shop giao hàng cho bạn nhé."
        ),
        "short_credited": (
            "✅ Shop đã nhận <b>{amount}</b> cho đơn <b>{order_code}</b> và cộng vào số dư của bạn. "
            "Bạn nhắn {support} để shop giao hàng cho bạn nhé."
        ),
        "short_returned": (
            "⚠️ Đơn <b>{order_code}</b> cần shop hỗ trợ trực tiếp nên bot đã trả lại đủ "
            "<b>{amount}</b> vào số dư của bạn. Bạn nhắn {support} để shop giao hàng cho bạn nhé."
        ),
        "supplier_problem_refunded": (
            "⚠️ Đơn <b>{order_code}</b> chưa thực hiện được vì bot đang gặp sự cố. "
            "Đã hoàn <b>{amount}</b> vào số dư bot của bạn. "
            "Vui lòng nhắn trực tiếp {support} để được hỗ trợ nhé."
        ),
        "price_changed": (
            "Giá vừa đổi thành {price} mỗi món. Bạn chưa bị trừ tiền, "
            "hãy chọn lại sản phẩm nếu muốn mua theo giá mới."
        ),
        "quantity_changed": (
            "Sản phẩm không còn đủ số lượng này. Bạn chưa bị trừ tiền, hãy chọn lại sản phẩm."
        ),
        "price_changed_refunded": (
            "Đơn <b>{order_code}</b>: giá sản phẩm vừa đổi nên bot chưa mua hàng. "
            "Đã cộng lại <b>{amount}</b> vào số dư bot của bạn. Giá mới là <b>{price}</b> mỗi món, "
            "gửi /start để đặt lại nếu bạn đồng ý."
        ),
        "support_fallback": "admin cửa hàng",
        "disable_notifications": "Tắt thông báo",
        "notifications_disabled": "Đã tắt thông báo từ cửa hàng.",
        "usdt_button": "💲 Trả bằng USDT (Binance)",
        "usdt_choose_method": "💲 <b>Trả bằng USDT</b>\n\nChọn cách chuyển USDT:",
        "usdt_title": "💲 <b>Thanh toán USDT · {method}</b>",
        "usdt_for_order": "🧾 Mã đơn: <code>{order_code}</code>",
        "usdt_for_topup": "👛 Nạp ví: <b>{amount_vnd}</b>",
        "usdt_amount": "💵 Số tiền: <code>{amount}</code> USDT",
        "usdt_rate": "(= {amount_vnd}, tỷ giá {rate}/USDT)",
        "usdt_binance_id": "🆔 Binance ID: <code>{value}</code>",
        "usdt_address": "📮 Địa chỉ {network}: <code>{value}</code>",
        "usdt_note": "📝 Ghi chú: <code>{value}</code>",
        "usdt_exact": (
            "⚠️ Chuyển <b>ĐÚNG</b> số tiền, đủ cả 4 số lẻ: bot nhận ra bạn nhờ phần lẻ này."
        ),
        "usdt_exact_chain": (
            "⚠️ Chỉ gửi USDT qua đúng mạng {network}. Số tiền <b>NHẬN</b> phải đúng như trên: "
            "phí mạng do bạn trả thêm."
        ),
        "usdt_expiry": (
            "⏰ Hết hạn sau {minutes} phút. Bot tự xác nhận khoảng 1–3 phút sau khi tiền về."
        ),
        "usdt_copy_amount": "📋 Chép số tiền",
        "usdt_copy_id": "📋 Chép Binance ID",
        "usdt_copy_address": "📋 Chép địa chỉ",
        "usdt_paid_order": (
            "✅ Đã nhận USDT cho đơn <b>{order_code}</b>. Bot sẽ gửi hàng cho bạn ngay."
        ),
        "usdt_paid_out_of_stock": (
            "✅ Đã nhận USDT cho đơn <b>{order_code}</b> nhưng sản phẩm vừa hết hàng. "
            "Số tiền đã được cộng vào số dư ví của bạn."
        ),
        "usdt_paid_topup": "✅ Đã nhận USDT. Ví của bạn được cộng <b>{amount}</b>.",
    },
    "en": {
        "choose_language": "Welcome! Please choose your language:",
        "home": "What would you like to do?",
        "shop": "🛍 Shop",
        "orders": "💳 Wallet & history",
        "language": "🌐 Language",
        "back_home": "🏠 Home",
        "updating": "Updating.",
        "back": "⬅️ Back",
        "back_shop": "⬅️ Shop",
        "refresh": "🔄 Refresh",
        "refresh_done": "The product list has been refreshed.",
        "stock_refreshed": "The latest stock has been loaded.",
        "wallet_history": "💳 Wallet & history",
        "account": "👤 Account",
        "quick_products": "🛒 Products",
        "quick_account": "👤 Account",
        "quick_orders": "📦 Orders",
        "quick_support": "💬 Support",
        "api_button": "🔑 API",
        "api_contact": "🔑 Contact support to enable API access for your account.",
        "api_intro": "🔑 <b>Reseller API</b>\nBuy automatically from your own site/app using your bot wallet balance. API orders are charged like bot orders.",
        "api_keys_none": "You have no API key yet.",
        "api_keys_list": "Active keys:",
        "api_never_used": "never used",
        "api_last_used": "last used",
        "api_docs_text": "📄 Docs: {url}",
        "api_create": "➕ Create new key",
        "api_docs": "📄 API docs",
        "api_revoke": "🗑 Revoke {prefix}…",
        "api_created": "✅ New key (sent only once, keep it secret like a password):\n<code>{key}</code>\n\nIf it leaks, tap 🔑 API → Revoke and create a new one.",
        "api_copy": "📋 Copy key",
        "api_limit": "Only 1 API key per person. Tap 🔑 API, revoke the old key, then create a new one.",
        "api_revoked": "Key revoked; any call using it will be refused.",
        "api_closed": "🔑 API is not enabled for this account. Please contact support.",
        "account_profile_title": "Telegram account",
        "telegram_id": "Telegram ID",
        "username": "Username",
        "preferred_language": "Language",
        "notification_status": "New stock alerts",
        "enable_notifications": "🔔 Turn on new stock alerts",
        "disable_notifications_setting": "🔕 Turn off new stock alerts",
        "enabled": "Enabled",
        "disabled": "Disabled",
        "top_up": "💵 Top up",
        "more_history": "📜 More history",
        "back_wallet": "⬅️ Back to wallet & history",
        "stock_button": "(in stock: {stock})",
        "available_button": "(available)",
        "sold_out_button": "(out of stock)",
        "paused_button": "(temporarily unavailable)",
        "paused_source_button": "(supplier: {stock} · unavailable)",
        "account_title": "Your account",
        "wallet_balance": "Wallet balance",
        "completed_orders_count": "Completed orders",
        "total_spent": "Total spent",
        "latest_orders": "Latest orders",
        "no_completed_orders": "You have no completed orders yet.",
        "choose_topup_amount": "Choose a top-up amount:",
        "choose_topup_method": "💵 <b>Top up</b>\n\nChoose a top-up method:",
        "choose_topup_amount_with": "💵 <b>Top up · {method}</b>\n\nChoose a top-up amount:",
        "topup_method_vnd": "🏦 VND bank transfer",
        "topup_method_pay": "💲 USDT · Binance Pay",
        "topup_method_bep20": "💲 USDT · BEP20 (BNB Smart Chain)",
        "topup_method_trc20": "💲 USDT · TRC20 (Tron)",
        "topup_change_method": "🔁 Change method",
        "topup_other": "✏️ Other amount",
        "enter_topup_amount": "Enter the amount to top up (from 10,000đ to 100,000,000đ):",
        "invalid_topup_amount": "❌ Invalid amount. Enter 10,000đ to 100,000,000đ, e.g. 150000 or 150k.",
        "order_history_title": "Order history",
        "choose_shop": "Choose a product or category:",
        "empty_shop": "The store has no products yet.",
        "choose_product": "Choose a product:",
        "empty_category": "This category has no active products.",
        "available": "Available",
        "sold_out": "Sold out",
        "paused": "Temporarily unavailable",
        "source_stock_paused": "📦 Supplier stock: {stock} · ordering unavailable",
        "manual_service": "Manual service",
        "price": "Price",
        "status": "Status",
        "stock": "Stock",
        "stock_sales_stats": "📊 STOCK: ✅{stock} left │ 🔴{sold} sold",
        "manual_order_stats": "📊 ORDERS: 🔴{sold} sold",
        "warranty": "Warranty",
        "create_order": "🧾 Create order",
        "no_orders": "You have no orders yet.",
        "recent_orders": "20 recent orders",
        "language_saved": "Language changed to English.",
        "order_created": "Order created",
        "pay_with_wallet": "💳 Pay with wallet",
        "wallet_payment_available": (
            "Your wallet has enough balance for this order. Use the button below to pay with it."
        ),
        "wallet_paid": "Paid {amount} from your wallet. Order {order_code} is being processed.",
        "bank": "Bank",
        "account_number": "Account number",
        "account_name": "Account holder",
        "amount": "Amount",
        "transfer_content": "Transfer note",
        "copy_bank": "📋 Copy bank",
        "copy_account_number": "📋 Copy account number",
        "copy_account_name": "📋 Copy account holder",
        "copy_amount": "📋 Copy amount",
        "copy_transfer_content": "📋 Copy transfer note",
        "pay_exact": (
            "Please transfer the exact amount and note. The order expires in {minutes} minutes."
        ),
        "payment_unavailable": "The payment gateway is being configured. Please contact support.",
        "pending_payment": "Pending payment",
        "paid": "Paid",
        "fulfilled": "Delivered",
        "expired": "Expired",
        "cancelled": "Cancelled",
        "paid_out_of_stock_status": "Paid · refunded to your balance",
        "cancel_order": "Cancel order",
        "order_cancelled": "Order {order_code} was cancelled.",
        "order_cannot_cancel": "This order is no longer awaiting payment.",
        "existing_order_reused": (
            "You already have order {order_code} for this product. The existing order was "
            "reopened instead of creating another one."
        ),
        "paid_out_of_stock": (
            "Payment was received, but the product just sold out. The full amount was credited "
            "to your balance; please choose another product or contact support."
        ),
        "supplier_problem": (
            "⚠️ This order needs direct help from the shop. Your balance is untouched, nothing was "
            "charged. Please message {support} and the shop will deliver it to you."
        ),
        "short_credited": (
            "✅ The shop received <b>{amount}</b> for order <b>{order_code}</b> and added it to your "
            "balance. Please message {support} and the shop will deliver it to you."
        ),
        "short_returned": (
            "⚠️ Order <b>{order_code}</b> needs direct help from the shop, so the full "
            "<b>{amount}</b> was returned to your balance. Please message {support} "
            "and the shop will deliver it to you."
        ),
        "supplier_problem_refunded": (
            "⚠️ Order <b>{order_code}</b> could not be completed because the bot is having a "
            "problem. <b>{amount}</b> was refunded to your bot balance. "
            "Please message {support} directly for help."
        ),
        "price_changed": (
            "The price just changed to {price} each. You have not been charged. "
            "Choose the product again to buy at the new price."
        ),
        "quantity_changed": (
            "This quantity is no longer available. You have not been charged. "
            "Please choose the product again."
        ),
        "price_changed_refunded": (
            "Order <b>{order_code}</b>: the price just changed, so nothing was bought. "
            "<b>{amount}</b> was refunded to your bot balance. The new price is <b>{price}</b> "
            "each; send /start to order again if you agree."
        ),
        "support_fallback": "the shop admin",
        "disable_notifications": "Turn off notifications",
        "notifications_disabled": "Store notifications have been turned off.",
        "usdt_button": "💲 Pay with USDT (Binance)",
        "usdt_choose_method": "💲 <b>Pay with USDT</b>\n\nChoose how to send USDT:",
        "usdt_title": "💲 <b>USDT payment · {method}</b>",
        "usdt_for_order": "🧾 Order: <code>{order_code}</code>",
        "usdt_for_topup": "👛 Wallet top-up: <b>{amount_vnd}</b>",
        "usdt_amount": "💵 Amount: <code>{amount}</code> USDT",
        "usdt_rate": "(= {amount_vnd}, rate {rate}/USDT)",
        "usdt_binance_id": "🆔 Binance ID: <code>{value}</code>",
        "usdt_address": "📮 {network} address: <code>{value}</code>",
        "usdt_note": "📝 Note: <code>{value}</code>",
        "usdt_exact": (
            "⚠️ Send the <b>EXACT</b> amount, all 4 decimals: the bot recognises you by them."
        ),
        "usdt_exact_chain": (
            "⚠️ Send USDT on the {network} network only. The amount <b>RECEIVED</b> must match "
            "exactly: you pay the network fee on top."
        ),
        "usdt_expiry": (
            "⏰ Expires in {minutes} minutes. The bot confirms about 1–3 minutes after the money "
            "arrives."
        ),
        "usdt_copy_amount": "📋 Copy amount",
        "usdt_copy_id": "📋 Copy Binance ID",
        "usdt_copy_address": "📋 Copy address",
        "usdt_paid_order": (
            "✅ USDT received for order <b>{order_code}</b>. The bot will deliver it right away."
        ),
        "usdt_paid_out_of_stock": (
            "✅ USDT received for order <b>{order_code}</b>, but the product just sold out. "
            "The amount was credited to your wallet balance."
        ),
        "usdt_paid_topup": "✅ USDT received. <b>{amount}</b> was added to your wallet.",
    },
}


# Ngôn ngữ của bot đang trả lời: "vi"/"en" = luôn dùng; None = khách tự chọn (đặt cho từng tin).
bot_language: ContextVar[str | None] = ContextVar("bot_language", default=None)


def normalize_language(value: str | None) -> str:
    return "en" if (value or "").lower().startswith("en") else "vi"


def pick_language(bot_setting: str | None, customer_language: str | None) -> str:
    """Bot Tiếng Việt/English luôn dùng ngôn ngữ của bot; chỉ bot "Khách tự chọn" theo khách."""
    return bot_setting if bot_setting in ("vi", "en") else normalize_language(customer_language)


def user_language(customer_language: str | None) -> str:
    return pick_language(bot_language.get(), customer_language)


def can_choose_language() -> bool:
    return bot_language.get() not in ("vi", "en")


def local(obj, field: str, language: str | None) -> str:
    """Tên/mô tả theo ngôn ngữ khách: tiếng Anh dùng cột <field>_en, trống thì bản tiếng Việt."""
    if normalize_language(language) == "en":
        value = getattr(obj, f"{field}_en", "") or ""
        if value.strip():
            return value
    return getattr(obj, field) or ""


def t(language: str | None, key: str) -> str:
    return MESSAGES[normalize_language(language)].get(key, MESSAGES["vi"].get(key, key))
