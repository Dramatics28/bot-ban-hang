"""Bot chính: CTV liên kết Telegram với tài khoản CTV qua link t.me/<bot>?start=lk_<mã>.

Người mở link phải bấm Đồng ý mới gắn: từ lúc đó đơn của shop CTV trừ vào ví của họ, nên lời hỏi
nói rõ tên tài khoản CTV và tiền sẽ bị trừ từ đâu (link lừa gửi cho người khác không tự ăn tiền).
Router này gắn TRƯỚC router chính vì router chính nhận mọi lệnh /start.
"""

import html

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.organization import AdminAccount, BotInstance
from app.models.partner_shop import PartnerShopLink
from app.models.user import User
from app.services import partner_shop as shop
from app.services.users import upsert_bot_subscriber, upsert_telegram_user

router = Router(name="partner_link")


async def _main_bot(session, telegram_bot_id: int) -> BotInstance | None:
    """Chỉ bot chính của shop (không phải bot CTV) nhận liên kết."""
    bot = await session.scalar(select(BotInstance).where(BotInstance.is_default.is_(True)).limit(1))
    if bot is None or bot.partner_id is not None:
        return None
    return bot if bot.telegram_bot_id in (None, telegram_bot_id) else None


def _keyboard(*buttons: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=data)]
                         for text, data in buttons]
    )


@router.message(
    CommandStart(deep_link=True, magic=F.args.startswith("lk_")), F.chat.type == ChatType.PRIVATE
)
async def ask_link(message: Message, command: CommandObject, state: FSMContext | None = None) -> None:
    if message.from_user is None:
        return
    if state is not None:
        await state.clear()
    code = (command.args or "")[3:]
    async with SessionLocal() as session:
        bot = await _main_bot(session, message.bot.id)
        if bot is None:
            await message.answer("Link này chỉ dùng với bot của Shop chính.")
            return
        user = await upsert_telegram_user(
            session,
            telegram_user_id=message.from_user.id,
            telegram_chat_id=message.chat.id,
            telegram_username=message.from_user.username,
            first_name=message.from_user.first_name,
            last_name=message.from_user.last_name,
            language_code=message.from_user.language_code,
        )
        await upsert_bot_subscriber(
            session, user=user, bot_instance_id=bot.id, telegram_chat_id=message.chat.id
        )
        try:
            _, partner = await shop.pending_link(session, code)
        except shop.LinkError as exc:
            await session.commit()
            await message.answer(str(exc))
            return
        login = await session.scalar(
            select(AdminAccount.username).where(AdminAccount.partner_id == partner.id)
        )
        name = partner.display_name
        await session.commit()
    await message.answer(
        "🔗 <b>Liên kết tài khoản CTV</b>\n\n"
        f"Tài khoản: <b>{html.escape(name)}</b> (đăng nhập: <code>{html.escape(login or '')}</code>)"
        "\n\nSau khi đồng ý, mỗi đơn hàng của shop CTV này sẽ <b>trừ tiền trong ví của bạn</b> ở "
        "bot này.\n\n⚠️ Chỉ bấm Đồng ý nếu đây là tài khoản CTV <b>của chính bạn</b> và bạn vừa "
        "lấy link. Người khác gửi link này cho bạn thì bấm Huỷ.",
        reply_markup=_keyboard(("✅ Đồng ý, đây là tài khoản của tôi", f"lk:ok:{code}"),
                               ("Huỷ", "lk:no")),
    )


async def _edit(callback: CallbackQuery, text: str, keyboard=None) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_text(text, reply_markup=keyboard)


async def _user(session, callback: CallbackQuery) -> User | None:
    return await session.scalar(
        select(User).where(User.telegram_user_id == callback.from_user.id)
    )


@router.callback_query(F.data.startswith("lk:ok:"))
async def accept_link(callback: CallbackQuery) -> None:
    code = (callback.data or "")[6:]
    async with SessionLocal() as session:
        user = await _user(session, callback)
        if user is None or await _main_bot(session, callback.bot.id) is None:
            await _edit(callback, "Link này chỉ dùng với bot của Shop chính.")
            return
        try:
            partner = await shop.confirm_link(session, code, user)
        except shop.LinkError as exc:
            await session.rollback()
            await _edit(callback, str(exc))
            return
        name = partner.display_name
        await session.commit()
    await _edit(
        callback,
        f"✅ Đã liên kết với tài khoản CTV <b>{html.escape(name)}</b>.\n\nĐơn hàng của shop CTV "
        "sẽ trừ ví của bạn ở bot này. Nạp tiền vào ví như bình thường, rồi mở lại trang CTV.",
        _keyboard(("Huỷ liên kết", "lk:go")),
    )


@router.callback_query(F.data == "lk:no")
async def refuse_link(callback: CallbackQuery) -> None:
    await _edit(callback, "Đã huỷ. Không có gì được liên kết.")


@router.callback_query(F.data == "lk:go")
async def remove_link(callback: CallbackQuery) -> None:
    async with SessionLocal() as session:
        user = await _user(session, callback)
        link = await session.scalar(
            select(PartnerShopLink).where(PartnerShopLink.user_id == user.id)
        ) if user else None
        if link is not None:
            await shop.unlink(session, link.partner_id, f"telegram:{callback.from_user.id}")
        await session.commit()
    await _edit(callback, "Đã huỷ liên kết. Shop CTV không còn dùng ví của bạn nữa.")
