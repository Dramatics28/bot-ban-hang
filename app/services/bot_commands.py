from aiogram import Bot
from aiogram.types import BotCommand, MenuButtonCommands

COMMANDS = {
    "vi": [
        ("start", "Bắt đầu và xem sản phẩm"),
        ("menu", "Mở menu chính"),
        ("products", "Xem sản phẩm"),
        ("account", "Ví và lịch sử mua hàng"),
        ("language", "Đổi ngôn ngữ"),
        ("notifications_on", "Bật lại thông báo"),
    ],
    "en": [
        ("start", "Start and view products"),
        ("menu", "Open the main menu"),
        ("products", "View products"),
        ("account", "Wallet and purchase history"),
        ("language", "Change language"),
        ("notifications_on", "Enable notifications"),
    ],
}


def bot_command_list(language: str, *, with_language: bool) -> list[BotCommand]:
    return [
        BotCommand(command=command, description=description)
        for command, description in COMMANDS[language]
        if with_language or command != "language"
    ]


async def set_bot_commands(bot: Bot, language: str = "auto") -> None:
    """Bot Tiếng Việt/English: menu lệnh một thứ tiếng, không có /language."""
    if language in ("vi", "en"):
        commands = bot_command_list(language, with_language=False)
        await bot.set_my_commands(commands)
        await bot.set_my_commands(commands, language_code="en")
    else:
        await bot.set_my_commands(bot_command_list("vi", with_language=True))
        await bot.set_my_commands(bot_command_list("en", with_language=True), language_code="en")


async def configure_bot_commands(
    bot: Bot,
    *,
    language: str = "auto",
    profile_description: str = "",
    profile_description_en: str = "",
    profile_short_description: str = "",
    profile_short_description_en: str = "",
) -> None:
    await set_bot_commands(bot, language)
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    await bot.set_my_description(description=profile_description or "")
    await bot.set_my_short_description(short_description=profile_short_description or "")
    await bot.set_my_description(description=profile_description_en or "", language_code="en")
    await bot.set_my_short_description(
        short_description=profile_short_description_en or "", language_code="en"
    )
