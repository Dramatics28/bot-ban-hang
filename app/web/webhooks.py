import json
import logging
import secrets
import uuid
from datetime import UTC, datetime
from typing import Annotated

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.types import Update
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.handlers import router as telegram_handlers
from app.bot.i18n import t
from app.bot.partner_link import router as partner_link_router
from app.bot.rate_limit import TelegramRateLimitMiddleware
from app.core.security import decrypt_secret
from app.db.session import get_session
from app.models.bot_config import BotConfiguration
from app.models.order import OrderStatus
from app.models.organization import BotInstance, PaymentAccount, PaymentAccountCurrency
from app.models.payment import PaymentEvent, PaymentMatchStatus, PaymentProviderCode
from app.models.user import User
from app.services.bot_home import language_for
from app.services.payments import get_payment_configuration, process_provider_transaction
from app.services.telegram_sender import send_for_bot_user

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
MAX_WEBHOOK_BYTES = 256_000
telegram_dispatcher = Dispatcher()
telegram_rate_limiter = TelegramRateLimitMiddleware()
telegram_dispatcher.message.outer_middleware(telegram_rate_limiter)
telegram_dispatcher.callback_query.outer_middleware(telegram_rate_limiter)
telegram_dispatcher.include_router(partner_link_router)  # trước: nhận /start lk_…
telegram_dispatcher.include_router(telegram_handlers)
logger = logging.getLogger(__name__)


class ProviderTransaction(BaseModel):
    type: str = Field(max_length=10)
    transaction_id: str = Field(alias="transactionID", min_length=1, max_length=255)
    amount: int
    description: str = Field(default="", max_length=2000)

    @field_validator("amount", mode="before")
    @classmethod
    def parse_amount(cls, value):
        if isinstance(value, str):
            value = value.replace(",", "").replace(".", "").strip()
        parsed = int(value)
        if parsed <= 0 or parsed > 10_000_000_000:
            raise ValueError("amount out of range")
        return parsed


class ProviderWebhook(BaseModel):
    status: str = Field(max_length=30)
    message: str = Field(default="", max_length=500)
    transactions: list[ProviderTransaction] = Field(max_length=100)


@router.post("/telegram/{bot_instance_id}/{webhook_secret}")
async def telegram_webhook(
    bot_instance_id: uuid.UUID,
    webhook_secret: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, bool]:
    bot_instance = await session.get(BotInstance, bot_instance_id)
    if (
        bot_instance is None
        or not bot_instance.is_enabled
        or not bot_instance.token_encrypted
        or not bot_instance.webhook_secret_encrypted
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Không tìm thấy bot")
    expected_secret = decrypt_secret(bot_instance.webhook_secret_encrypted)
    if not secrets.compare_digest(webhook_secret, expected_secret):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Webhook secret không hợp lệ")
    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Payload quá lớn")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Payload không hợp lệ") from exc
    bot = Bot(
        token=decrypt_secret(bot_instance.token_encrypted),
        default=DefaultBotProperties(parse_mode="HTML"),
    )
    if bot_instance.telegram_bot_id and bot.id != bot_instance.telegram_bot_id:
        await bot.session.close()
        raise HTTPException(status.HTTP_409_CONFLICT, "Token không thuộc bot đã cấu hình")
    try:
        update = Update.model_validate(payload, context={"bot": bot})
        await telegram_dispatcher.feed_update(bot, update)
    finally:
        await bot.session.close()
    return {"ok": True}


async def _receive_sieuthicode_webhook(
    request: Request,
    session: AsyncSession,
    signature: str | None,
    account_id: uuid.UUID | None,
) -> dict[str, str | bool]:
    configuration = await get_payment_configuration(session)
    if (
        configuration is None
        or not configuration.is_enabled
        or not configuration.webhook_signature_encrypted
    ):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Thanh toán chưa được bật")
    expected = decrypt_secret(configuration.webhook_signature_encrypted)
    if signature is None or not secrets.compare_digest(signature, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Signature không hợp lệ")

    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Payload quá lớn")
    try:
        payload_dict = json.loads(raw)
        payload = ProviderWebhook.model_validate(payload_dict)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Payload không hợp lệ") from exc

    out_of_stock_notifications: list[tuple] = []
    active_accounts = list(
        await session.scalars(
            select(PaymentAccount)
            .where(
                PaymentAccount.provider_code == PaymentProviderCode.SIEUTHICODE.value,
                PaymentAccount.currency == PaymentAccountCurrency.VND,
                PaymentAccount.is_enabled.is_(True),
            )
            .limit(2)
        )
    )
    if account_id is None:
        if len(active_accounts) != 1:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "URL webhook chung chỉ dùng khi có đúng một tài khoản đang bật",
            )
        payment_account_id = active_accounts[0].id
    else:
        account = await session.get(PaymentAccount, account_id)
        if (
            account is None
            or not account.is_enabled
            or account.provider_code != PaymentProviderCode.SIEUTHICODE.value
            or account.currency != PaymentAccountCurrency.VND
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Tài khoản nhận tiền chưa sẵn sàng")
        payment_account_id = account.id
    if payload.status.lower() == "success":
        for transaction in payload.transactions:
            try:
                async with session.begin_nested():
                    event = await process_provider_transaction(
                        session,
                        transaction_id=transaction.transaction_id,
                        direction=transaction.type,
                        amount_vnd=transaction.amount,
                        description=transaction.description,
                        raw_payload=payload_dict,
                        payment_account_id=payment_account_id,
                        allow_unscoped_match=False,
                    )
            except IntegrityError:
                duplicate_id = await session.scalar(
                    select(PaymentEvent.id).where(
                        PaymentEvent.provider == PaymentProviderCode.SIEUTHICODE.value,
                        PaymentEvent.provider_transaction_id == transaction.transaction_id,
                        PaymentEvent.payment_account_id == payment_account_id,
                    )
                )
                if duplicate_id is None:
                    raise
                logger.info("Đã nhận lại giao dịch ngân hàng %s", transaction.transaction_id)
                continue
            attempt = event.payment_attempt if event is not None else None
            order = attempt.order if attempt is not None else None
            if (
                order is not None
                and event.match_status == PaymentMatchStatus.MATCHED  # chuyển lần nữa: chưa cộng ví
                and order.status == OrderStatus.PAID_OUT_OF_STOCK
            ):
                user = await session.get(User, order.user_id)
                bot_configuration = await session.scalar(
                    select(BotConfiguration).where(
                        BotConfiguration.bot_instance_id == order.bot_instance_id
                    )
                )
                if user is not None and (
                    bot_configuration is None or bot_configuration.notify_paid_out_of_stock
                ):
                    out_of_stock_notifications.append(
                        (
                            order.bot_instance_id,
                            order.user_id,
                            user.telegram_chat_id,
                            await language_for(session, order.bot_instance_id, user),
                            order.order_code,
                        )
                    )
        configuration.last_successful_callback_at = datetime.now(UTC)
        await session.commit()
    for bot_instance_id, user_id, chat_id, language, order_code in out_of_stock_notifications:
        try:
            await send_for_bot_user(
                bot_instance_id=bot_instance_id,
                user_id=user_id,
                fallback_chat_id=chat_id,
                text=(f"<b>{order_code}</b>\n\n" + t(language, "paid_out_of_stock")),
            )
        except Exception:
            logger.warning("Không thể báo hết hàng sau thanh toán cho đơn %s", order_code)
    return {"status": True, "msg": "OK"}


@router.post("/sieuthicode")
async def sieuthicode_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    signature: Annotated[str | None, Header()] = None,
) -> dict[str, str | bool]:
    return await _receive_sieuthicode_webhook(request, session, signature, None)


@router.post("/sieuthicode/{account_id}")
async def sieuthicode_account_webhook(
    account_id: uuid.UUID,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    signature: Annotated[str | None, Header()] = None,
) -> dict[str, str | bool]:
    return await _receive_sieuthicode_webhook(request, session, signature, account_id)
