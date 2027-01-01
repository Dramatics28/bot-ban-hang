"""Tài chính › Cấu hình thanh toán (thay /admin/settings/payments).

Mọi thao tác lưu/thêm/bật/xoá gọi lại đúng hàm của web cũ (admin.py):
kiểm tra và nhật ký giữ nguyên.
"""

import secrets
import uuid
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import decrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.order import Order
from app.models.organization import BotPaymentAccount, PaymentAccount, PaymentAccountCurrency
from app.models.payment import (
    PaymentAttempt,
    PaymentEvent,
    PaymentProviderCode,
    PaymentProviderConfiguration,
)
from app.services.payments import get_payment_configuration
from app.services.tenancy import get_or_create_default_store
from app.services.usdt_pay import (
    LABELS as USDT_LABELS,
)
from app.services.usdt_pay import (
    PAY_SOURCES,
    check_connection,
    config_of,
    ready_methods,
    secrets_of,
    store_secrets,
    usdt_account,
)
from app.services.usdt_pay import (
    PROVIDER as USDT_PROVIDER,
)
from app.web import admin as old
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, render
from app.web.moi.finance import NEED
from app.web.moi.orders import go
from app.web.moi.sources import run_old, with_msg

Session = Annotated[AsyncSession, Depends(get_session)]
PAY = f"{P}/tai-chinh/thanh-toan"
PROVIDERS = {
    PaymentProviderCode.SIEUTHICODE.value: "Siêu Thị Code · VND",
}
STC = PaymentProviderCode.SIEUTHICODE.value


async def _callback_origin(session: AsyncSession) -> str:
    """Như web cũ: tên miền công khai trong cấu hình, không có thì lấy từ URL callback đã lưu."""
    base = get_settings().public_base_url
    if base:
        return base
    provider = await session.scalar(
        select(PaymentProviderConfiguration).where(
            PaymentProviderConfiguration.provider_code == PaymentProviderCode.SIEUTHICODE
        )
    )
    saved = (provider.settings or {}).get("callback_url", "") if provider else ""
    return f"{urlsplit(saved).scheme}://{urlsplit(saved).netloc}" if saved else ""


async def _egress() -> str:
    """IP máy chủ dùng khi gọi ra ngoài: chủ shop điền vào ô giới hạn IP của API key Binance."""
    from app.web.suppliers import public_egress_ip

    try:
        ipv4, ipv6, _ = await public_egress_ip()
    except Exception:
        return ""
    # hàm này trả chữ "Chưa xác định được" khi không có IP: chỉ giữ địa chỉ thật
    return " · ".join(ip for ip in (ipv4, ipv6) if ip and (":" in ip or ip[:1].isdigit()))


async def _n_need(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            select(func.count(PaymentEvent.id)).where(PaymentEvent.match_status.in_(NEED))
        )
        or 0
    )


@router.get("/tai-chinh/thanh-toan")
async def payment_settings_page(request: Request, identity: Owner, session: Session):
    configuration = await get_payment_configuration(session)
    accounts = list(
        await session.scalars(
            select(PaymentAccount)
            .where(PaymentAccount.provider_code != USDT_PROVIDER)
            .order_by(PaymentAccount.created_at.desc())
        )
    )
    usdt = await usdt_account(session)
    n_bots = dict(
        (
            await session.execute(
                select(BotPaymentAccount.payment_account_id, func.count(BotPaymentAccount.id))
                .where(BotPaymentAccount.is_enabled.is_(True))
                .group_by(BotPaymentAccount.payment_account_id)
            )
        ).all()
    )
    used: set[uuid.UUID] = set()  # có đơn/giao dịch thì web cũ không cho xoá
    for model in (Order, PaymentAttempt, PaymentEvent):
        used |= set(
            await session.scalars(
                select(model.payment_account_id)
                .where(model.payment_account_id.is_not(None))
                .distinct()
            )
        )
    # tài khoản của CTV không bao giờ là tài khoản của shop, nhưng vẫn tính vào số đang bật
    stc = [a for a in accounts if a.provider_code == STC and a.partner_id is None]
    chosen = next(
        (
            a
            for a in stc
            if configuration
            and a.bank_name == configuration.bank_name
            and a.account_number == configuration.account_number
        ),
        next((a for a in stc if a.is_enabled), stc[0] if stc else None),
    )
    configured = bool(configuration and configuration.webhook_signature_encrypted)
    enabled = bool(configuration and configuration.is_enabled)
    active = sum(a.is_enabled for a in accounts if a.provider_code == STC)
    if not configured or not enabled:
        setup = ("warn", "Chưa xác nhận tự động: thêm tài khoản, dán API Signature rồi bật")
    elif active == 0:
        setup = ("warn", "Đã bật xác nhận nhưng chưa bật tài khoản nhận tiền nào")
    elif active > 1:
        setup = ("warn", "Đang bật nhiều tài khoản: mỗi số cần URL webhook riêng ở Siêu Thị Code")
    else:
        setup = ("ok", "Đang nhận chuyển khoản tự động")
    origin = await _callback_origin(session)
    return await render(
        request,
        session,
        identity,
        "thanh_toan.html",
        title="Cấu hình thanh toán",
        section="tai-chinh",
        tab="thanh-toan",
        n_need=await _n_need(session),
        configuration=configuration,
        accounts=accounts,
        n_bots=n_bots,
        used=used,
        stc=stc,
        chosen=chosen,
        configured=configured,
        enabled=enabled,
        setup=setup,
        callback=old.payment_callback_url(origin, chosen.id) if chosen and origin else "",
        providers=PROVIDERS,
        banks=old.VN_BANK_NAMES,
        usdt=usdt,
        usdt_cfg=config_of(usdt) if usdt else config_of(PaymentAccount()),
        usdt_saved={k: bool(v) for k, v in secrets_of(usdt).items()} if usdt else {},
        usdt_ready=[USDT_LABELS[m] for m in ready_methods(usdt)],
        pay_sources=PAY_SOURCES,
        egress=await _egress(),
    )


@router.post("/tai-chinh/thanh-toan")
async def save_payment_settings(
    identity: Checked,
    session: Session,
    payment_account_id: Annotated[str, Form(max_length=36)] = "",
    webhook_signature: Annotated[str, Form(max_length=255)] = "",
    payment_expiry_minutes: Annotated[int, Form(ge=5, le=1440)] = 10,
    payment_code_prefix: Annotated[str, Form(min_length=1, max_length=8)] = "TT",
    transfer_instructions: Annotated[str, Form(max_length=1000)] = "",
    is_enabled: Annotated[bool, Form()] = False,
):
    configuration = await get_payment_configuration(session)
    callback = ""
    if payment_account_id:
        try:
            account_id = uuid.UUID(payment_account_id)
        except ValueError:
            account_id = None  # hàm web cũ báo lỗi "Tài khoản nhận tiền không hợp lệ"
        origin = await _callback_origin(session)
        if account_id and origin:
            callback = old.payment_callback_url(origin, account_id)
    return await run_old(
        PAY,
        lambda: old.update_payment_settings(
            identity.username,
            session,
            payment_account_id=payment_account_id,
            # chưa chọn tài khoản thì web cũ ghi bank/số/tên từ form: giữ nguyên giá trị đang lưu
            bank_name=configuration.bank_name if configuration else "",
            account_number=configuration.account_number if configuration else "",
            account_name=configuration.account_name if configuration else "",
            bank_bin=configuration.bank_bin if configuration else "",  # web cũ ghi đè bằng ""
            webhook_signature=webhook_signature,
            callback_url=callback,
            payment_expiry_minutes=payment_expiry_minutes,
            payment_code_prefix=payment_code_prefix,
            transfer_instructions=transfer_instructions,
            is_enabled=is_enabled,
        ),
        "Đã lưu cấu hình thanh toán",
    )


@router.post("/tai-chinh/thanh-toan/tai-khoan")
async def add_payment_account(
    identity: Checked,
    session: Session,
    display_name: Annotated[str, Form(min_length=1, max_length=120)],
    bank_name: Annotated[str, Form(max_length=120)] = "",
    account_number: Annotated[str, Form(max_length=80)] = "",
    account_name: Annotated[str, Form(max_length=120)] = "",
):
    # shortcut: không có ô "Dùng cho CTV" vì CTV đang beta; tài khoản luôn của shop
    # web mới chỉ thêm tài khoản Siêu Thị Code
    return await run_old(
        PAY,
        lambda: old.create_payment_account(
            identity.username,
            session,
            display_name=display_name,
            provider_code=PaymentProviderCode.SIEUTHICODE,
            partner_id="",
            bank_name=bank_name,
            account_number=account_number,
            account_name=account_name,
            wallet_address="",
            credential="",
        ),
        "Đã thêm tài khoản (đang tắt). Gắn URL webhook ở Siêu Thị Code rồi bật",
    )


@router.post("/tai-chinh/thanh-toan/{account_id}/bat-tat")
async def toggle_payment_account(account_id: uuid.UUID, identity: Checked, session: Session):
    return await run_old(
        PAY,
        lambda: old.toggle_payment_account(account_id, identity.username, session),
        "Đã đổi trạng thái tài khoản",
    )


@router.post("/tai-chinh/thanh-toan/{account_id}/xoa")
async def delete_payment_account(account_id: uuid.UUID, identity: Checked, session: Session):
    return await run_old(
        PAY,
        lambda: old.delete_payment_account(account_id, identity.username, session),
        "Đã xoá tài khoản nhận tiền",
    )


async def _detail(request, identity, session, account_id, revealed="", error=""):
    account = await session.get(PaymentAccount, account_id)
    if account is None:
        raise HTTPException(404, "Không tìm thấy tài khoản nhận tiền")
    configuration = await get_payment_configuration(session)
    origin = await _callback_origin(session)
    response = await render(
        request,
        session,
        identity,
        "thanh_toan_tk.html",
        title=f"Kết nối · {account.display_name}",
        section="tai-chinh",
        a=account,
        is_stc=account.provider_code == STC,
        provider=PROVIDERS.get(account.provider_code, account.provider_code),
        signature_saved=bool(configuration and configuration.webhook_signature_encrypted),
        callback=old.payment_callback_url(origin, account.id) if origin else "",
        revealed=revealed,
        error=error,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/tai-chinh/thanh-toan/{account_id}")
async def payment_account_page(
    account_id: uuid.UUID, request: Request, identity: Owner, session: Session
):
    return await _detail(request, identity, session, account_id)


@router.post("/tai-chinh/thanh-toan/{account_id}/hien-api")
async def reveal_signature(
    account_id: uuid.UUID,
    request: Request,
    identity: Checked,
    session: Session,
    password: Annotated[str, Form(max_length=255)],
):
    """Như web cũ: đúng mật khẩu chủ cửa hàng thì hiện API Signature một lần (không lưu cache)."""
    account = await session.get(PaymentAccount, account_id)
    configuration = await get_payment_configuration(session)
    valid = secrets.compare_digest(password, get_settings().admin_password)
    revealed = (
        decrypt_secret(configuration.webhook_signature_encrypted)
        if valid
        and account is not None
        and account.provider_code == STC
        and configuration
        and configuration.webhook_signature_encrypted
        else ""
    )
    return await _detail(
        request, identity, session, account_id, revealed, "" if valid else "Mật khẩu không đúng"
    )


@router.post("/bot/{bot_id}/tai-khoan/{account_id}")
async def toggle_bot_account(
    bot_id: uuid.UUID, account_id: uuid.UUID, identity: Checked, session: Session
):
    """Chọn/bỏ tài khoản nhận tiền cho một bot; web cũ tự tắt tài khoản khác của bot đó."""
    return await run_old(
        f"{P}/bot/{bot_id}",
        lambda: old.toggle_bot_payment_account(bot_id, account_id, identity.username, session),
        "Đã đổi tài khoản nhận tiền của bot",
    )


@router.post("/tai-chinh/thanh-toan/usdt")
async def save_usdt_settings(
    identity: Checked,
    session: Session,
    usdt_rate_vnd: Annotated[int, Form(ge=1_000, le=1_000_000)],
    binance_id: Annotated[str, Form(max_length=20)] = "",
    pay_source: Annotated[str, Form(max_length=10)] = "off",
    bep20: Annotated[bool, Form()] = False,
    trc20: Annotated[bool, Form()] = False,
    stc_token: Annotated[str, Form(max_length=255)] = "",
    api_key: Annotated[str, Form(max_length=256)] = "",
    api_secret: Annotated[str, Form(max_length=256)] = "",
    is_enabled: Annotated[bool, Form()] = False,
):
    """Lưu cấu hình USDT rồi kiểm kết nối ngay; ô bí mật để trống = giữ giá trị đã lưu."""
    if pay_source not in PAY_SOURCES:
        return go(with_msg(PAY + "#usdt", "loi", "Nguồn Binance Pay không hợp lệ"))
    binance_id = binance_id.strip()
    if binance_id and not binance_id.isdigit():
        return go(with_msg(PAY + "#usdt", "loi", "Binance ID chỉ gồm chữ số"))
    account = await usdt_account(session)
    if account is None:
        store = await get_or_create_default_store(session)
        account = PaymentAccount(
            store_id=store.id,
            provider_code=USDT_PROVIDER,
            display_name="USDT · Binance",
            currency=PaymentAccountCurrency.USDT,
            is_enabled=False,
        )
        session.add(account)
    keys = secrets_of(account)
    for name, value in (("stc_token", stc_token), ("api_key", api_key), ("api_secret", api_secret)):
        if value.strip():
            keys[name] = value.strip()
    store_secrets(account, keys)
    config = config_of(account)
    config.update(pay_source=pay_source, bep20=bep20, trc20=trc20)
    account.usdt_config = config
    account.account_number = binance_id
    account.usdt_rate_vnd = usdt_rate_vnd
    if is_enabled and not account.is_enabled:
        account.last_cursor = None  # mốc nhận tiền mới: vòng đọc đầu tiên đặt lại
    account.is_enabled = is_enabled
    if pay_source != "off" or bep20 or trc20:
        await check_connection(account)  # gọi Binance/Siêu Thị Code; lỗi ghi vào last_error
    else:
        account.last_error = None
    await session.flush()
    session.add(
        AuditLog(
            actor=identity.username,
            action="USDT_SETTINGS_UPDATED",
            entity_type="payment_account",
            entity_id=account.id,
            # chỉ ghi ô nào có giá trị, không ghi giá trị bí mật
            details={
                "rate": usdt_rate_vnd, "pay_source": pay_source, "bep20": bep20, "trc20": trc20,
                "enabled": is_enabled, "secrets": sorted(k for k, v in keys.items() if v),
            },
        )
    )
    await session.commit()
    if account.last_error:
        return go(with_msg(PAY + "#usdt", "loi", "Đã lưu, nhưng: " + account.last_error))
    ready = ready_methods(account)
    note = ("Đang nhận: " + ", ".join(USDT_LABELS[m] for m in ready)) if ready else (
        "Đã lưu (USDT đang tắt)" if not is_enabled else "Đã lưu, chưa có cách trả nào đủ thông tin"
    )
    return go(with_msg(PAY + "#usdt", "ok", note))
