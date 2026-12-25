"""Thanh toán USDT vào tài khoản Binance của shop: Binance Pay, BEP20, TRC20.

Một tài khoản nhận tiền USDT (provider BINANCE_USDT) dùng chung cho mọi bot chính:
- account_number = Binance ID (Pay ID); usdt_rate_vnd = tỷ giá cố định chủ shop tự nhập;
- usdt_config = nguồn đọc Binance Pay (Siêu Thị Code hoặc API Binance), mạng nào bật, địa chỉ nạp;
- credentials_encrypted = JSON mã hoá {stc_token, api_key, api_secret}, không bao giờ in/log.

Không có ghi chú tin cậy để khớp, nên mỗi lượt có số tiền riêng: VND / tỷ giá làm tròn 2 số lẻ
+ đuôi 0.0001–0.0099 không trùng lượt nào đang sống trên tài khoản. Tiền vào khớp khi đúng mạng,
đúng số tiền tới 4 số lẻ và giờ nhận nằm trong hạn lượt (± GRACE). Mỗi giao dịch chỉ tính 1 lần.
"""

import hashlib
import io
import json
import logging
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import httpx
import segno
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import SessionLocal
from app.models.order import Order, OrderStatus
from app.models.organization import BotInstance, PaymentAccount, PaymentAccountCurrency
from app.models.payment import (
    PaymentAttempt,
    PaymentEvent,
    PaymentKind,
    PaymentMatchStatus,
    PaymentStatus,
)
from app.models.user import User
from app.services.admin_notifications import add_admin_notification
from app.services.binance_reader import (
    NETWORK_CODES,
    BinanceError,
    BinanceReader,
    Receipt,
    check_permissions,
    deposit_receipt,
    normalize_tx,
    parse_amount,
    pay_receipt,
    valid_destination,
)
from app.services.payments import (
    PAYMENT_WINDOW_MINUTES,
    create_topup_attempt,
    get_payment_configuration,
    new_payment_code,
    settle_paid_attempt,
    utc_now,
)
from app.services.run_window import pause, running

PROVIDER = "BINANCE_USDT"
METHODS = ("pay", "bep20", "trc20")
LABELS = {"pay": "Binance Pay", "bep20": "BEP20 (BNB Smart Chain)", "trc20": "TRC20 (Tron)"}
PAY_SOURCES = {"off": "Tắt", "stc": "Siêu Thị Code", "api": "API Binance"}
STC_URL = "https://api.sieuthicode.net/historyapibinance/{token}"
E4 = Decimal(10_000)
TAIL_MAX = 99  # đuôi 0.0001 .. 0.0099 USDT (khách trả nhỉnh tối đa ~260đ)
GRACE = timedelta(minutes=15)  # tiền mạng BEP20/TRC20 về chậm + vòng đọc 30 giây
LOOKBACK = timedelta(
    hours=3
)  # mỗi vòng đọc lại 3 giờ gần nhất; giao dịch đã thấy bỏ qua nhờ PaymentEvent
STALE = timedelta(days=2)  # tiền lạ cũ hơn thì ghi lại, không báo admin
POLL_SECONDS = 30
logger = logging.getLogger(__name__)
# httpx ghi cả URL ở mức INFO, mà token Siêu Thị Code nằm trong URL.
logging.getLogger("httpx").setLevel(logging.WARNING)


class UsdtError(Exception):
    """Thông điệp an toàn để hiện và lưu: không bao giờ chứa token/key."""


# ---- cấu hình ----------------------------------------------------------------------------


def config_of(account: PaymentAccount) -> dict:
    defaults = {
        "pay_source": "off",
        "bep20": False,
        "trc20": False,
        "bep20_address": "",
        "trc20_address": "",
    }
    return {**defaults, **(account.usdt_config or {})}


def secrets_of(account: PaymentAccount) -> dict:
    if not account.credentials_encrypted:
        return {}
    try:
        value = json.loads(decrypt_secret(account.credentials_encrypted))
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def store_secrets(account: PaymentAccount, values: dict) -> None:
    kept = {key: value for key, value in values.items() if value}
    account.credentials_encrypted = encrypt_secret(json.dumps(kept)) if kept else None


def ready_methods(account: PaymentAccount | None) -> list[str]:
    """Các cách trả khách được thấy: tài khoản bật, có tỷ giá, đủ thông tin cho từng mạng."""
    if account is None or not account.is_enabled or not account.usdt_rate_vnd:
        return []
    config, keys = config_of(account), secrets_of(account)
    has_api = bool(keys.get("api_key") and keys.get("api_secret"))
    methods = []
    source = config["pay_source"]
    if valid_destination("pay", account.account_number or "") and (
        (source == "stc" and keys.get("stc_token")) or (source == "api" and has_api)
    ):
        methods.append("pay")
    for method in ("bep20", "trc20"):
        if config[method] and has_api and valid_destination(method, config[f"{method}_address"]):
            methods.append(method)
    return methods


async def usdt_account(session: AsyncSession, store_id=None) -> PaymentAccount | None:
    query = select(PaymentAccount).where(
        PaymentAccount.provider_code == PROVIDER,
        PaymentAccount.currency == PaymentAccountCurrency.USDT,
        PaymentAccount.partner_id.is_(None),
    )
    if store_id is not None:
        query = query.where(PaymentAccount.store_id == store_id)
    return await session.scalar(query.order_by(PaymentAccount.created_at).limit(1))


async def ready_usdt_account(session: AsyncSession, bot: BotInstance) -> PaymentAccount | None:
    # shortcut: chỉ bot chính (CTV tạm dừng);
    # bật cho CTV thì cần tài khoản USDT riêng theo partner.
    if bot.partner_id is not None:
        return None
    account = await usdt_account(session, bot.store_id)
    return account if ready_methods(account) else None


# ---- số tiền + lượt thanh toán -----------------------------------------------------------


def to_e4(amount: Decimal) -> int | None:
    """3.8538 -> 38538; None khi có hơn 4 số lẻ (không thể là số mình đưa)."""
    scaled = amount * E4
    return int(scaled) if scaled == scaled.to_integral_value() else None


def format_usdt(e4: int) -> str:
    return f"{(Decimal(e4) / E4).quantize(Decimal('0.0001'))}"


def base_usdt_e4(amount_vnd: int, rate_vnd: int) -> int:
    """VND / tỷ giá làm tròn 2 số lẻ, đơn vị 1/10000 (không bao giờ 0)."""
    cents = (Decimal(amount_vnd) / Decimal(rate_vnd)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return max(int(cents * 100), 1) * 100


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def pick_unique_usdt_e4(
    session: AsyncSession, account_id, base_e4: int, now: datetime, rng=None
) -> int:
    rows = await session.execute(
        select(PaymentAttempt.expected_usdt_e4, PaymentAttempt.expires_at).where(
            PaymentAttempt.payment_account_id == account_id,
            PaymentAttempt.expected_usdt_e4.between(base_e4 + 1, base_e4 + TAIL_MAX),
            PaymentAttempt.status != PaymentStatus.PAID,
        )
    )
    taken = {e4 for e4, expires_at in rows if _as_utc(expires_at) + GRACE > now}
    free = [base_e4 + tail for tail in range(1, TAIL_MAX + 1) if base_e4 + tail not in taken]
    if not free:
        raise UsdtError("Đang có quá nhiều đơn cùng mức tiền, thử lại sau ít phút")
    return (rng or random).choice(free)


async def _fill(session, attempt: PaymentAttempt, account: PaymentAccount, method: str) -> None:
    attempt.payment_account_id = account.id
    attempt.usdt_method = method
    attempt.usdt_rate_vnd = account.usdt_rate_vnd
    base = base_usdt_e4(attempt.expected_vnd, account.usdt_rate_vnd)
    attempt.expected_usdt_e4 = await pick_unique_usdt_e4(session, account.id, base, utc_now())
    await session.flush()


async def order_attempt(
    session: AsyncSession, *, order: Order, account: PaymentAccount, method: str
) -> PaymentAttempt:
    """Lượt USDT đang sống của đơn cho mạng này (mở lại vẫn đúng số cũ), không có thì tạo."""
    if method not in ready_methods(account):
        raise UsdtError("Cách trả USDT này đang tắt")
    now = utc_now()
    for attempt in order.payment_attempts:
        if (
            attempt.payment_account_id == account.id
            and attempt.usdt_method == method
            and attempt.status == PaymentStatus.PENDING
            and _as_utc(attempt.expires_at) > now
        ):
            return attempt
    configuration = await get_payment_configuration(session)
    attempt = PaymentAttempt(
        partner_id=order.partner_id,
        kind=PaymentKind.ORDER,
        user_id=order.user_id,
        payment_code=new_payment_code(configuration.payment_code_prefix if configuration else "TT"),
        expected_vnd=order.total_vnd,
        status=PaymentStatus.PENDING,
        expires_at=order.expires_at or now + timedelta(minutes=PAYMENT_WINDOW_MINUTES),
    )
    order.payment_attempts.append(attempt)
    session.add(attempt)
    await _fill(session, attempt, account, method)
    return attempt


async def topup_attempt(
    session: AsyncSession, *, account: PaymentAccount, method: str, user_id, amount_vnd: int
) -> PaymentAttempt:
    if method not in ready_methods(account):
        raise UsdtError("Cách trả USDT này đang tắt")
    attempt = await create_topup_attempt(session, user_id=user_id, amount_vnd=amount_vnd)
    await _fill(session, attempt, account, method)
    return attempt


def destination(account: PaymentAccount, method: str) -> str:
    return account.account_number if method == "pay" else config_of(account)[f"{method}_address"]


def qr_text(account: PaymentAccount, attempt: PaymentAttempt) -> str:
    if attempt.usdt_method == "pay":
        # Dạng chữ QR phổ biến.
        return (
            f"Binance ID: {account.account_number}\n"
            f"Amount: {format_usdt(attempt.expected_usdt_e4)} USDT\nNote: {attempt.payment_code}"
        )
    return destination(account, attempt.usdt_method)  # ví quét ra địa chỉ nhận


def qr_png(text: str) -> bytes:
    buffer = io.BytesIO()
    segno.make(text, error="m").save(buffer, kind="png", scale=10, border=3)
    return buffer.getvalue()


# ---- đọc lịch sử -------------------------------------------------------------------------


def stc_receipts(payload: object, pay_id: str) -> list[Receipt]:
    """Bản thô historyapibinance của Siêu Thị Code -> tiền USDT vào.

    shortcut: chiều tiền chưa thấy dữ liệu thật: coi amount > 0 là tiền vào và bỏ giao dịch có
    người trả là chính Binance ID của shop. Kiểm lại sau lần chuyển thử đầu tiên.
    """
    if not isinstance(payload, dict) or str(payload.get("code")) != "000000":
        raise UsdtError("Siêu Thị Code trả lỗi hoặc dữ liệu không đúng dạng")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise UsdtError("Siêu Thị Code không trả danh sách giao dịch")
    result = []
    for row in rows:
        if not isinstance(row, dict) or str(row.get("currency") or "").upper() != "USDT":
            continue
        payer = row.get("payerInfo") if isinstance(row.get("payerInfo"), dict) else {}
        payer_id = str(payer.get("binanceId") or "")
        amount = parse_amount(row.get("amount"))
        when = row.get("transactionTime")
        tx_ref = normalize_tx("pay", row.get("transactionId"))
        if amount is None or tx_ref is None or payer_id == pay_id:
            continue
        try:
            when = int(when)
        except (TypeError, ValueError):
            continue
        result.append(Receipt("pay", amount, tx_ref, when, payer_id, row))
    return result


async def fetch_stc(token: str, pay_id: str) -> list[Receipt]:
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.get(STC_URL.format(token=token))
        response.raise_for_status()
        return stc_receipts(response.json(), pay_id)
    except UsdtError:
        raise
    except httpx.HTTPStatusError as exc:
        raise UsdtError(f"Siêu Thị Code trả HTTP {exc.response.status_code}") from None
    except (httpx.HTTPError, ValueError) as exc:
        raise UsdtError(f"Không gọi được Siêu Thị Code ({type(exc).__name__})") from None


@dataclass
class Sources:
    """Chỗ đọc tiền; test thay bằng hàm giả."""

    stc: object = fetch_stc
    reader: object = BinanceReader


async def read_receipts(account, start_ms: int, end_ms: int, src: Sources) -> list[Receipt]:
    methods, config, keys = ready_methods(account), config_of(account), secrets_of(account)
    receipts: list[Receipt] = []
    reader = None
    if (
        keys.get("api_key")
        and keys.get("api_secret")
        and (
            "bep20" in methods
            or "trc20" in methods
            or ("pay" in methods and config["pay_source"] == "api")
        )
    ):
        reader = src.reader(keys["api_key"], keys["api_secret"])
    try:
        if "pay" in methods and config["pay_source"] == "stc":
            receipts += await src.stc(keys["stc_token"], account.account_number)
        elif "pay" in methods:
            for record in await reader.pay_history(start_ms, end_ms):
                if (receipt := pay_receipt(record, account.account_number)) is not None:
                    receipts.append(receipt)
        chains = {m: config[f"{m}_address"] for m in ("bep20", "trc20") if m in methods}
        if chains:
            for record in await reader.deposit_history(start_ms, end_ms):
                if (receipt := deposit_receipt(record, chains)) is not None:
                    receipts.append(receipt)
    except BinanceError as exc:
        raise UsdtError(str(exc)) from None
    return sorted(receipts, key=lambda r: r.received_ms)


# ---- khớp tiền ---------------------------------------------------------------------------


async def process_receipt(
    session: AsyncSession, account: PaymentAccount, receipt: Receipt, now: datetime
) -> tuple[PaymentEvent | None, PaymentAttempt | None]:
    """Ghi 1 giao dịch đúng 1 lần; khớp thì chốt lượt. (None, None) = đã thấy trước đó."""
    if await session.scalar(
        select(PaymentEvent.id).where(
            PaymentEvent.provider == PROVIDER,
            PaymentEvent.payment_account_id == account.id,
            PaymentEvent.provider_transaction_id == receipt.tx_ref,
        )
    ):
        return None, None
    at = datetime.fromtimestamp(receipt.received_ms / 1000, UTC)
    e4 = to_e4(receipt.amount)
    attempt = None
    if e4 is not None:
        candidates = await session.scalars(
            select(PaymentAttempt)
            .where(
                PaymentAttempt.payment_account_id == account.id,
                PaymentAttempt.usdt_method == receipt.method,
                PaymentAttempt.expected_usdt_e4 == e4,
                PaymentAttempt.status.in_([PaymentStatus.PENDING, PaymentStatus.EXPIRED]),
            )
            .options(selectinload(PaymentAttempt.order).selectinload(Order.items))
            .with_for_update()
        )
        for candidate in candidates:
            if _as_utc(candidate.created_at) - GRACE <= at <= _as_utc(
                candidate.expires_at
            ) + GRACE and (
                candidate.order is None
                or candidate.order.status in (OrderStatus.PENDING_PAYMENT, OrderStatus.EXPIRED)
            ):
                attempt = candidate
                break
    status = PaymentMatchStatus.MATCHED if attempt else PaymentMatchStatus.UNMATCHED
    if attempt is None and now - at > STALE:
        status = PaymentMatchStatus.IGNORED
    label = LABELS[receipt.method]
    if attempt is not None:
        attempt.status = PaymentStatus.PAID
        attempt.paid_at = now
        key = hashlib.sha256(f"{account.id}:{receipt.tx_ref}".encode()).hexdigest()
        await settle_paid_attempt(
            session,
            attempt,
            attempt.expected_vnd,
            key,
            receipt.tx_ref,
            now,
            via=f"USDT {label}",
            ledger_prefix="usdt",
        )
        if attempt.order_id is not None:
            # Lượt khác của đơn (chuyển khoản VND, mạng USDT khác) không còn nhận tiền nữa.
            await session.execute(
                update(PaymentAttempt)
                .where(
                    PaymentAttempt.order_id == attempt.order_id,
                    PaymentAttempt.id != attempt.id,
                    PaymentAttempt.status == PaymentStatus.PENDING,
                )
                .values(status=PaymentStatus.CANCELLED)
            )
    amount_text = f"{receipt.amount.normalize():f} USDT"
    event = PaymentEvent(
        payment_account_id=account.id,
        provider=PROVIDER,
        provider_transaction_id=receipt.tx_ref,
        direction="IN",
        amount_vnd=(
            attempt.expected_vnd
            if attempt
            else int((receipt.amount * (account.usdt_rate_vnd or 0)).to_integral_value())
        ),
        amount_usdt_e4=e4,
        description=f"{label} · {amount_text}",
        match_status=status,
        payment_attempt=attempt,
        raw_payload_encrypted=encrypt_secret(json.dumps(receipt.raw, ensure_ascii=False)),
    )
    session.add(event)
    await session.flush()
    if status == PaymentMatchStatus.UNMATCHED:
        await add_admin_notification(
            session,
            store_id=account.store_id,
            category="PAYMENT",
            severity="ERROR",
            title="Nhận USDT không khớp đơn nào",
            message=(
                f"{amount_text} qua {label}"
                + (f" từ Binance ID {receipt.payer}" if receipt.payer else "")
                + f" lúc {at:%d/%m %H:%M} UTC · {receipt.tx_ref}. Có thể khách chuyển sai số tiền, "
                "sai mạng hoặc quá hạn: tra trên Binance rồi xử lý tay."
            ),
            entity_type="payment_event",
            entity_id=event.id,
        )
    return event, attempt


async def poll_account(session: AsyncSession, account: PaymentAccount, src: Sources) -> list:
    """Một vòng: đọc, xử lý giao dịch mới, commit. Trả các tin cần báo khách."""
    now = utc_now()
    now_ms = int(now.timestamp() * 1000)
    account.last_polled_at = now
    if not account.last_cursor:
        # Mốc bắt đầu nhận: tiền vào trước lúc bật USDT không phải của bot.
        account.last_cursor = str(now_ms)
        await session.commit()
        return []
    started_ms = int(account.last_cursor)
    start_ms = max(started_ms - 60_000, now_ms - int(LOOKBACK.total_seconds() * 1000))
    try:
        receipts = await read_receipts(account, start_ms, now_ms, src)
    except UsdtError as exc:
        account.last_error = str(exc)[:500]
        await session.commit()
        return []
    account.last_error = None
    notices = []
    for receipt in receipts:
        if receipt.received_ms < started_ms - 60_000:
            continue
        try:
            async with session.begin_nested():
                _, attempt = await process_receipt(session, account, receipt, now)
        except Exception:
            logger.exception("Không xử lý được giao dịch USDT %s", receipt.tx_ref)
            continue
        if attempt is not None:
            notices.append(await _paid_notice(session, attempt))
    await session.commit()
    return [notice for notice in notices if notice is not None]


async def _paid_notice(session: AsyncSession, attempt: PaymentAttempt) -> tuple | None:
    from app.bot.i18n import t
    from app.services.bot_home import language_for

    user = await session.get(User, attempt.user_id)
    if user is None:
        return None
    order = attempt.order
    if order is not None:
        bot_instance_id = order.bot_instance_id
        language = await language_for(session, bot_instance_id, user)
        key = (
            "usdt_paid_out_of_stock"
            if order.status == OrderStatus.PAID_OUT_OF_STOCK
            else "usdt_paid_order"
        )
        text = t(language, key).format(order_code=order.order_code)
    else:
        bot_instance_id = await session.scalar(
            select(BotInstance.id)
            .where(BotInstance.partner_id.is_(None), BotInstance.is_enabled.is_(True))
            .order_by(BotInstance.is_default.desc(), BotInstance.created_at)
            .limit(1)
        )
        language = await language_for(session, bot_instance_id, user)
        amount = f"{attempt.expected_vnd:,}đ".replace(",", ".")
        text = t(language, "usdt_paid_topup").format(amount=amount)
    return bot_instance_id, user.id, user.telegram_chat_id, text


async def poll_all(src: Sources | None = None) -> int:
    from app.services.telegram_sender import send_for_bot_user

    src = src or Sources()
    async with SessionLocal() as session:
        accounts = list(
            await session.scalars(
                select(PaymentAccount).where(
                    PaymentAccount.provider_code == PROVIDER,
                    PaymentAccount.is_enabled.is_(True),
                )
            )
        )
        notices = []
        for account in accounts:
            if ready_methods(account):
                notices += await poll_account(session, account, src)
    for bot_instance_id, user_id, chat_id, text in notices:
        try:
            await send_for_bot_user(
                bot_instance_id=bot_instance_id,
                user_id=user_id,
                fallback_chat_id=chat_id,
                text=text,
            )
        except Exception:
            logger.warning("Không báo được khách đã nhận USDT")
    return len(accounts)


async def run_usdt_worker() -> None:
    while running():
        try:
            await poll_all()
        except Exception:
            # Không in chi tiết: thông điệp lỗi có thể chứa URL có token.
            logger.error("Vòng kiểm tra USDT gặp lỗi; xem trạng thái ở trang Cấu hình thanh toán")
        await pause(POLL_SECONDS)


# ---- kiểm tra kết nối (web) --------------------------------------------------------------


async def check_connection(account: PaymentAccount, src: Sources | None = None) -> list[str]:
    """Kiểm key chỉ đọc + giới hạn IP, lấy địa chỉ nạp cho mạng đang bật, thử đọc Siêu Thị Code.

    Ghi địa chỉ vào cấu hình và lỗi vào last_error; trả các dòng kết quả (không chứa key).
    """
    src = src or Sources()
    config, keys = config_of(account), secrets_of(account)
    notes: list[str] = []
    errors: list[str] = []
    need_api = config["bep20"] or config["trc20"] or config["pay_source"] == "api"
    if need_api:
        if not (keys.get("api_key") and keys.get("api_secret")):
            errors.append("Chưa nhập API key/secret Binance")
        else:
            try:
                reader = src.reader(keys["api_key"], keys["api_secret"])
                check_permissions(await reader.permissions(), require_ip_restrict=True)
                notes.append("API Binance: key chỉ đọc, có giới hạn IP")
                for method in ("bep20", "trc20"):
                    if config[method]:
                        config[f"{method}_address"] = await reader.usdt_address(
                            NETWORK_CODES[method]
                        )
                        notes.append(f"Đã lấy địa chỉ nạp {method.upper()}")
            except BinanceError as exc:
                errors.append(str(exc))
    if config["pay_source"] == "stc":
        if not keys.get("stc_token"):
            errors.append("Chưa nhập token Siêu Thị Code")
        else:
            try:
                await src.stc(keys["stc_token"], account.account_number)
                notes.append("Siêu Thị Code: đọc được lịch sử Binance Pay")
            except UsdtError as exc:
                errors.append(str(exc))
    if config["pay_source"] != "off" and not valid_destination("pay", account.account_number or ""):
        errors.append("Binance ID phải là dãy số")
    account.usdt_config = config
    account.last_error = "; ".join(errors)[:500] or None
    return errors or notes
