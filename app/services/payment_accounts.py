from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization import (
    BotInstance,
    BotPaymentAccount,
    PaymentAccount,
    PaymentAccountCurrency,
)
from app.models.payment import PaymentConfiguration, PaymentProviderCode


async def ready_vnd_account_for_bot(
    session: AsyncSession, bot: BotInstance
) -> PaymentAccount | None:
    """Select a bot's single enabled VND account."""
    configuration = await session.scalar(
        select(PaymentConfiguration).order_by(PaymentConfiguration.created_at).limit(1)
    )
    if (
        configuration is None
        or not configuration.is_enabled
        or not configuration.webhook_signature_encrypted
    ):
        return None
    partner_condition = (
        PaymentAccount.partner_id == bot.partner_id
        if bot.partner_id is not None
        else PaymentAccount.partner_id.is_(None)
    )
    accounts = list(
        await session.scalars(
            select(PaymentAccount)
            .join(BotPaymentAccount, BotPaymentAccount.payment_account_id == PaymentAccount.id)
            .where(
                BotPaymentAccount.bot_instance_id == bot.id,
                BotPaymentAccount.is_enabled.is_(True),
                PaymentAccount.store_id == bot.store_id,
                partner_condition,
                PaymentAccount.provider_code == PaymentProviderCode.SIEUTHICODE.value,
                PaymentAccount.currency == PaymentAccountCurrency.VND,
                PaymentAccount.is_enabled.is_(True),
                PaymentAccount.bank_name != "",
                PaymentAccount.account_number != "",
                PaymentAccount.account_name != "",
            )
            .order_by(
                BotPaymentAccount.priority, PaymentAccount.priority, PaymentAccount.created_at
            )
            .limit(2)
        )
    )
    return accounts[0] if len(accounts) == 1 else None
