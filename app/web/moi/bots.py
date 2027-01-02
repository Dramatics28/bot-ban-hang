"""Bot của tôi: danh sách bot, Trang chủ chung, và tùy chỉnh từng bot (mô tả, trang chủ, sản phẩm)."""

import html
import json
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, Form, HTTPException, Request
from markupsafe import Markup
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.i18n import bot_language
from app.bot.keyboards import shop_keyboard
from app.core.security import decrypt_secret, encrypt_secret
from app.db.session import get_session
from app.models.audit import AuditLog
from app.models.bot_config import BotConfiguration
from app.models.catalog import Category, Product, ProductStatus
from app.models.organization import (
    BotApprovalStatus,
    BotHiddenProduct,
    BotInstance,
    BotPaymentAccount,
    NotificationCampaign,
    PaymentAccount,
)
from app.core.config import get_settings
from app.models.order import Order
from app.services.bot_commands import configure_bot_commands, set_bot_commands
from app.services.bot_home import (
    COLOR_KEYS,
    COLORS,
    home_for_bot,
    save_bot_home,
    save_shared_home,
    shared_home,
    use_shared_home,
    welcome_text,
)
from app.services.catalog import list_category_states, list_start_product_states
from app.services.tenancy import get_or_create_default_store
from app.services.usdt_pay import PROVIDER as USDT_PROVIDER
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P, bot_rows, render
from app.web.moi.pages import go

Session = Annotated[AsyncSession, Depends(get_session)]
LANGUAGES = {"vi": "Tiếng Việt", "en": "English", "auto": "Khách tự chọn"}
LANGUAGE_TAGS = {"vi": "VI", "en": "EN", "auto": "Khách chọn"}
COLOR_NAMES = {"primary": "Xanh dương", "success": "Xanh lá", "danger": "Đỏ", "none": "Không màu"}
COLOR_ROWS = {
    "cat_ok": ("Danh mục", "còn hàng"),
    "cat_out": ("Danh mục", "hết hàng"),
    "cat_paused": ("Danh mục", "tạm dừng"),
    "prod_ok": ("Sản phẩm nổi bật", "còn hàng"),
    "prod_out": ("Sản phẩm nổi bật", "hết hàng"),
    "sys": ("Nút hệ thống", "Làm mới, Tài khoản…"),
}
PART_NAMES = {
    "cat": "Nút danh mục",
    "feat": "Sản phẩm nổi bật",
    "refresh": "Nút 🔄 Làm mới",
    "btns": "Nút hệ thống",
}
BUTTON_INFO = {  # tên, việc khi bấm
    "account": ("👤 Tài khoản", "Ví, số dư và đơn đã mua"),
    "topup": ("💵 Nạp tiền", "Luôn có trong Tài khoản; chọn thêm hiện ngoài trang chủ"),
    "support": ("💬 Hỗ trợ", "Mở chat với username hỗ trợ"),
    "api": ("🔑 API", "Khách bấm thấy: liên hệ hỗ trợ để mở API"),
    "language": ("🌐 Ngôn ngữ", "Chỉ hiện ở bot Khách tự chọn"),
    "webapp": ("🛍 Mở cửa hàng", "Mở web app mua hàng; luôn ở hàng trên cùng, chỉ khách tiếng Việt thấy"),
}
HOME_EDITOR = {  # biến _trang_chu.html cần, giống nhau ở trang chung và trang riêng
    "COLORS": COLORS,
    "COLOR_NAMES": COLOR_NAMES,
    "COLOR_ROWS": [(key, *COLOR_ROWS[key]) for key in COLOR_KEYS],
    "PART_NAMES": PART_NAMES,
    "BUTTON_INFO": BUTTON_INFO,
}
_PREMIUM = re.compile(r'<tg-emoji emoji-id="(\d{1,32})">(.*?)</tg-emoji>', re.S)
_BOLD = re.compile(r"<(/?)b>")


def preview_html(text: str) -> Markup:
    """HTML Telegram (in đậm, emoji Premium) → HTML web an toàn: mọi chữ khác đều thoát."""
    out = []
    pos = 0
    for match in re.finditer(rf"{_PREMIUM.pattern}|{_BOLD.pattern}", text, re.S):
        out.append(html.escape(html.unescape(text[pos : match.start()]), quote=False))
        if match[1]:
            fb = html.unescape(re.sub(r"<[^>]*>", "", match[2]))
            src = f"{P}/anh/emoji/{match[1]}?fb={quote(fb)}"
            out.append(f'<img class="tg-pe" src="{src}" alt="{html.escape(fb)}">')
        else:
            out.append(f"<{match[3]}b>")
        pos = match.end()
    out.append(html.escape(html.unescape(text[pos:]), quote=False))
    return Markup("".join(out).replace("\n", "<br>"))


async def home_preview(session: AsyncSession, home: dict, language: str, shop_name: str, fixed, bot_id=None):
    """Tin + nút y như bot gửi (cùng hàm với bot), dùng danh mục/sản phẩm thật của shop."""
    products = await list_start_product_states(session, None, bot_id)
    categories = [
        item
        for item in await list_category_states(session, None, bot_id)
        if item.category.slug != "tai-khoan"
    ]
    token = bot_language.set(fixed)  # bot đặt sẵn ngôn ngữ thì không có nút Ngôn ngữ
    try:
        markup = shop_keyboard(
            products, categories, language, home,
            "https://example.com" if language == "vi" else "",  # chỉ vẽ nút, không mở
        )
    finally:
        bot_language.reset(token)
    rows = [
        [
            {"text": b.text, "style": b.style or "none", "emoji": b.icon_custom_emoji_id}
            for b in row
        ]
        for row in markup.inline_keyboard
    ]
    text = welcome_text(home, language, shop_name, empty=not products and not categories)
    return {"html": preview_html(text), "rows": rows, "name": shop_name}


async def _bots(session: AsyncSession) -> list[BotInstance]:
    return list(
        await session.scalars(
            select(BotInstance)
            .where(BotInstance.partner_id.is_(None))
            .order_by(BotInstance.is_default.desc(), BotInstance.display_name)
        )
    )


def _listed():
    """Sản phẩm của shop hiện trong trang chọn (kể cả tạm ẩn, bản nháp; không kể đã xoá)."""
    return Product.partner_id.is_(None), Product.status != ProductStatus.ARCHIVED


async def product_count(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count(Product.id)).where(*_listed())) or 0)


async def hidden_counts(session: AsyncSession) -> dict[uuid.UUID, int]:
    rows = await session.execute(
        select(BotHiddenProduct.bot_instance_id, func.count())
        .join(Product, Product.id == BotHiddenProduct.product_id)
        .where(*_listed())
        .group_by(BotHiddenProduct.bot_instance_id)
    )
    return {bot_id: count for bot_id, count in rows}


async def _accounts(session: AsyncSession) -> dict[uuid.UUID, list[str]]:
    found: dict[uuid.UUID, list[str]] = {}
    rows = await session.execute(
        select(BotPaymentAccount.bot_instance_id, PaymentAccount.display_name)
        .join(PaymentAccount, PaymentAccount.id == BotPaymentAccount.payment_account_id)
        .where(BotPaymentAccount.is_enabled.is_(True), PaymentAccount.is_enabled.is_(True))
        .order_by(BotPaymentAccount.priority)
    )
    for bot_id, name in rows:
        found.setdefault(bot_id, []).append(name)
    return found


@router.get("/bot")
async def bots_page(request: Request, identity: Owner, session: Session, xem: str = "vi"):
    store = await get_or_create_default_store(session)
    bots = await _bots(session)
    home = await shared_home(session, store.id)
    view = "en" if xem == "en" else "vi"
    main = bots[0] if bots else None
    if main and main.display_name == "Telegram Store" and len(bots) > 1:
        main = bots[1]  # bot mặc định chưa đặt tên: xem trước bằng tên bot thật
    rows = {row.id: row for row in bot_rows(bots, datetime.now(UTC))}
    return await render(
        request,
        session,
        identity,
        "bot.html",
        title="Bot của tôi",
        section="cai-dat",
        bot_list=[(bot, rows[bot.id]) for bot in bots],
        accounts=await _accounts(session),
        home=home,
        view=view,
        preview=await home_preview(
            session, home, view, main.display_name if main else "Cửa hàng", None
        ),
        LANGUAGES=LANGUAGES,
        LANGUAGE_TAGS=LANGUAGE_TAGS,
        n_products=await product_count(session),
        hidden_count=await hidden_counts(session),
        own_home=[bot.display_name for bot in bots if bot.home_config],
        **HOME_EDITOR,
        en_missing=not home["welcome_en"].strip(),
    )


def _home_data(cfg: str) -> dict:
    try:
        data = json.loads(cfg)
    except json.JSONDecodeError as exc:
        raise ValueError("Dữ liệu trang chủ hỏng, hãy tải lại trang") from exc
    if not isinstance(data, dict):
        raise ValueError("Dữ liệu trang chủ không đầy đủ, hãy tải lại trang")
    return data


@router.post("/bot/trang-chu")
async def save_home(identity: Checked, session: Session, cfg: Annotated[str, Form()] = ""):
    store = await get_or_create_default_store(session)
    try:
        await save_shared_home(session, store.id, _home_data(cfg))
    except ValueError as exc:
        return go(f"{P}/bot?loi=" + quote(str(exc)) + "#trang-chu-bot")
    await session.commit()
    return go(f"{P}/bot?ok=" + quote("Đã lưu Trang chủ chung") + "#trang-chu-bot")


@router.get("/bot/them")
async def add_bot_page(request: Request, identity: Owner, session: Session):
    return await render(
        request, session, identity, "bot_them.html", title="Thêm bot", section="cai-dat"
    )


@router.post("/bot/them")
async def add_bot(
    identity: Checked,
    session: Session,
    display_name: Annotated[str, Form(max_length=120)] = "",
    telegram_username: Annotated[str, Form(max_length=64)] = "",
    bot_token: Annotated[str, Form(max_length=255)] = "",
    language: Annotated[str, Form()] = "vi",
):
    """Như web cũ (/admin/bots): token mã hóa, bot của chủ cửa hàng, duyệt sẵn."""
    back = f"{P}/bot/them?loi="
    name = display_name.strip()
    username = telegram_username.strip().removeprefix("@")
    token = bot_token.strip()
    if not name:
        return go(back + quote("Tên bot không được để trống"))
    if not re.fullmatch(r"[A-Za-z0-9_]{5,64}", username):
        return go(back + quote("Username bot không đúng định dạng Telegram"))
    head, _, tail = token.partition(":")
    if not head.isdigit() or len(tail) < 10:
        return go(back + quote("Bot token không đúng định dạng BotFather"))
    if language not in LANGUAGES:
        language = "vi"
    telegram_bot_id = int(head)
    if await session.scalar(
        select(BotInstance.id).where(BotInstance.telegram_bot_id == telegram_bot_id)
    ):
        return go(back + quote("Bot này đã được thêm vào hệ thống"))
    store = await get_or_create_default_store(session)
    bot = BotInstance(
        store_id=store.id,
        display_name=name,
        telegram_bot_id=telegram_bot_id,
        telegram_username=username,
        token_encrypted=encrypt_secret(token),
        webhook_secret_encrypted=encrypt_secret(secrets.token_urlsafe(32)),
        is_default=False,
        is_enabled=True,
        approval_status=BotApprovalStatus.APPROVED,
        language=language,
    )
    session.add(bot)
    await session.flush()
    session.add(
        BotConfiguration(
            store_id=store.id,
            bot_instance_id=bot.id,
            shop_name=name,
            bot_username=username,
            bot_token_encrypted=bot.token_encrypted,
            is_enabled=True,
        )
    )
    session.add(
        AuditLog(
            actor=identity.username,
            action="BOT_INSTANCE_CREATED",
            entity_type="bot_instance",
            entity_id=bot.id,
            details={"telegram_bot_id": telegram_bot_id, "username": username},
        )
    )
    await session.commit()
    note = "" if language == "auto" else await _sync_commands(token, language)
    return go(f"{P}/bot/{bot.id}?ok=" + quote(f"Đã thêm {name}. Token đã được mã hóa{note}"))


async def _own_bot(session: AsyncSession, bot_id: uuid.UUID) -> BotInstance:
    bot = await session.get(BotInstance, bot_id)
    if bot is None or bot.partner_id is not None:
        raise HTTPException(404, "Không tìm thấy bot")
    return bot


@router.get("/bot/{bot_id}")
async def bot_page(
    request: Request, bot_id: uuid.UUID, identity: Owner, session: Session, xem: str = ""
):
    bot = await _own_bot(session, bot_id)
    view = bot.language if bot.language in ("vi", "en") else ("en" if xem == "en" else "vi")
    fixed = bot.language if bot.language in ("vi", "en") else None
    row = bot_rows([bot], datetime.now(UTC))[0]
    return await render(
        request,
        session,
        identity,
        "bot_chi_tiet.html",
        title=bot.display_name,
        section="cai-dat",
        bot=bot,
        row=row,
        view=view,
        accounts=(await _accounts(session)).get(bot.id, []),
        pay=[
            (account, enabled)
            for account, enabled in (
                await session.execute(
                    select(PaymentAccount, BotPaymentAccount.is_enabled)
                    .outerjoin(
                        BotPaymentAccount,
                        (BotPaymentAccount.payment_account_id == PaymentAccount.id)
                        & (BotPaymentAccount.bot_instance_id == bot.id),
                    )
                    .where(
                        PaymentAccount.partner_id.is_(None),
                        # USDT dùng chung cho mọi bot chính, không gắn theo bot
                        PaymentAccount.provider_code != USDT_PROVIDER,
                    )
                    .order_by(PaymentAccount.created_at.desc())
                )
            ).all()
        ],
        preview=await home_preview(
            session, await home_for_bot(session, bot), view, bot.display_name, fixed, bot.id
        ),
        n_products=await product_count(session),
        n_hidden=(await hidden_counts(session)).get(bot.id, 0),
        LANGUAGES=LANGUAGES,
        config=await session.scalar(
            select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id)
        ),
        can_webhook=bool(
            get_settings().public_base_url and bot.token_encrypted and bot.webhook_secret_encrypted
        ),
        delete_blocker=await delete_blocker(session, bot),
    )


@router.post("/bot/{bot_id}")
async def save_bot(
    bot_id: uuid.UUID,
    identity: Checked,
    session: Session,
    display_name: Annotated[str, Form(max_length=120)] = "",
    language: Annotated[str, Form()] = "",
    profile_description: Annotated[str, Form(max_length=512)] = "",
    profile_description_en: Annotated[str, Form(max_length=512)] = "",
    profile_short_description: Annotated[str, Form(max_length=120)] = "",
    profile_short_description_en: Annotated[str, Form(max_length=120)] = "",
):
    bot = await _own_bot(session, bot_id)
    back = f"{P}/bot/{bot.id}"
    if not display_name.strip():
        return go(back + "?loi=" + quote("Tên bot không được để trống"))
    if language not in LANGUAGES:
        return go(back + "?loi=" + quote("Chọn ngôn ngữ của bot"))
    changed = bot.language != language
    bot.display_name = display_name.strip()
    bot.language = language
    configuration = await session.scalar(
        select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id)
    )
    profile = {
        "profile_description": profile_description.strip(),
        "profile_description_en": profile_description_en.strip(),
        "profile_short_description": profile_short_description.strip(),
        "profile_short_description_en": profile_short_description_en.strip(),
    }
    profile_changed = False
    if configuration is not None:  # như web cũ: tên bot = tên shop trong tin chào mặc định
        configuration.shop_name = bot.display_name
        profile_changed = any(getattr(configuration, k) != v for k, v in profile.items())
        for key, value in profile.items():
            setattr(configuration, key, value)
    await session.commit()
    note = ""
    token = bot.token_encrypted or (configuration.bot_token_encrypted if configuration else None)
    if profile_changed and token:
        note = await _sync_profile(decrypt_secret(token), language, profile)
    elif changed and token:
        note = await _sync_commands(decrypt_secret(token), language)
    return go(back + "?ok=" + quote(f"Đã lưu {bot.display_name}: {LANGUAGES[language]}{note}"))


@router.get("/bot/{bot_id}/trang-chu")
async def bot_home_page(
    request: Request, bot_id: uuid.UUID, identity: Owner, session: Session, xem: str = ""
):
    bot = await _own_bot(session, bot_id)
    fixed = bot.language if bot.language in ("vi", "en") else None
    view = xem if xem in ("vi", "en") else (fixed or "vi")
    home = await home_for_bot(session, bot)
    return await render(
        request,
        session,
        identity,
        "bot_trang_chu.html",
        title=f"Trang chủ · {bot.display_name}",
        section="cai-dat",
        bot=bot,
        home=home,
        view=view,
        preview=await home_preview(session, home, view, bot.display_name, fixed, bot.id),
        en_missing=not home["welcome_en"].strip(),
        **HOME_EDITOR,
    )


@router.post("/bot/{bot_id}/trang-chu")
async def save_own_home(
    bot_id: uuid.UUID, identity: Checked, session: Session, cfg: Annotated[str, Form()] = ""
):
    bot = await _own_bot(session, bot_id)
    back = f"{P}/bot/{bot.id}/trang-chu"
    try:
        await save_bot_home(session, bot, _home_data(cfg))
    except ValueError as exc:
        return go(f"{back}?loi=" + quote(str(exc)))
    session.add(_audit(identity.username, "BOT_HOME_UPDATED", bot, own=True))
    await session.commit()
    return go(f"{back}?ok=" + quote(f"Đã lưu trang chủ riêng của {bot.display_name}"))


@router.post("/bot/{bot_id}/trang-chu/dung-chung")
async def drop_own_home(bot_id: uuid.UUID, identity: Checked, session: Session):
    bot = await _own_bot(session, bot_id)
    await use_shared_home(session, bot)
    session.add(_audit(identity.username, "BOT_HOME_UPDATED", bot, own=False))
    await session.commit()
    return go(f"{P}/bot/{bot.id}?ok=" + quote(f"{bot.display_name} dùng lại Trang chủ chung") + "#tc-xem")


@router.get("/bot/{bot_id}/san-pham")
async def bot_products_page(
    request: Request, bot_id: uuid.UUID, identity: Owner, session: Session
):
    bot = await _own_bot(session, bot_id)
    rows = (
        await session.execute(
            select(Product, Category)
            .join(Category, Category.id == Product.category_id)
            .where(*_listed())
            .order_by(
                Category.sort_order, Category.name, Category.id,
                Product.sort_order, Product.name, Product.id,
            )
        )
    ).all()
    sections: list[dict] = []
    for product, category in rows:
        if not sections or sections[-1]["c"].id != category.id:
            sections.append({"c": category, "products": []})
        sections[-1]["products"].append(product)
    hidden = set(
        await session.scalars(
            select(BotHiddenProduct.product_id).where(BotHiddenProduct.bot_instance_id == bot.id)
        )
    )
    return await render(
        request,
        session,
        identity,
        "bot_san_pham.html",
        title=f"Sản phẩm · {bot.display_name}",
        section="cai-dat",
        bot=bot,
        sections=sections,
        hidden=hidden,
        n_total=len(rows),
        n_shown=sum(product.id not in hidden for product, _ in rows),
    )


@router.post("/bot/{bot_id}/san-pham")
async def save_bot_products(
    bot_id: uuid.UUID,
    identity: Checked,
    session: Session,
    co: Annotated[list[uuid.UUID] | None, Form()] = None,  # mọi sản phẩm có trên trang lúc mở
    hien: Annotated[list[uuid.UUID] | None, Form()] = None,  # sản phẩm được chọn hiện
):
    """Chỉ đổi sản phẩm có trên trang: hàng vừa thêm ở nơi khác vẫn hiện như mặc định."""
    bot = await _own_bot(session, bot_id)
    listed = set(
        await session.scalars(select(Product.id).where(*_listed(), Product.id.in_(co or [])))
    )
    hide = listed - set(hien or [])
    await session.execute(
        delete(BotHiddenProduct).where(
            BotHiddenProduct.bot_instance_id == bot.id, BotHiddenProduct.product_id.in_(listed)
        )
    )
    session.add_all(BotHiddenProduct(bot_instance_id=bot.id, product_id=x) for x in hide)
    session.add(_audit(identity.username, "BOT_PRODUCTS_UPDATED", bot, hidden=len(hide)))
    await session.commit()
    note = f"hiện {len(listed) - len(hide)}/{len(listed)} sản phẩm" if hide else "hiện tất cả sản phẩm"
    return go(f"{P}/bot/{bot.id}/san-pham?ok=" + quote(f"Đã lưu: {bot.display_name} {note}"))


async def _sync_commands(token: str, language: str) -> str:
    """Menu lệnh Telegram theo ngôn ngữ bot (bỏ /language ở bot Tiếng Việt/English)."""
    from aiogram import Bot

    telegram_bot = Bot(token=token)
    try:
        await set_bot_commands(telegram_bot, language)
        return ""
    except Exception:
        logging.exception("Không đổi được menu lệnh Telegram")
        return " (chưa đổi được menu lệnh Telegram, lưu lại sau)"
    finally:
        await telegram_bot.session.close()


async def _sync_profile(token: str, language: str, profile: dict) -> str:
    """Menu lệnh + mô tả hồ sơ Telegram (như web cũ khi lưu cấu hình bot)."""
    from aiogram import Bot

    telegram_bot = Bot(token=token)
    try:
        await configure_bot_commands(telegram_bot, language=language, **profile)
        return ""
    except Exception:
        logging.exception("Không đổi được mô tả hồ sơ Telegram")
        return " (chưa gửi được mô tả hồ sơ lên Telegram, lưu lại sau)"
    finally:
        await telegram_bot.session.close()


def _audit(actor: str, action: str, bot: BotInstance, **details) -> AuditLog:
    return AuditLog(
        actor=actor, action=action, entity_type="bot_instance", entity_id=bot.id, details=details
    )


@router.post("/bot/{bot_id}/token")
async def change_token(
    bot_id: uuid.UUID,
    identity: Checked,
    session: Session,
    bot_token: Annotated[str, Form(max_length=255)] = "",
):
    """Thay token BotFather: kiểm bằng getMe rồi mới lưu (mã hóa), như web cũ."""
    from aiogram import Bot

    bot = await _own_bot(session, bot_id)
    back = f"{P}/bot/{bot.id}"
    token = bot_token.strip()
    head, _, tail = token.partition(":")
    if not head.isdigit() or len(tail) < 10:
        return go(back + "?loi=" + quote("Bot token không đúng định dạng BotFather") + "#ket-noi")
    other = await session.scalar(
        select(BotInstance.id).where(
            BotInstance.telegram_bot_id == int(head), BotInstance.id != bot.id
        )
    )
    if other:
        return go(back + "?loi=" + quote("Token này là của một bot khác đã có trong hệ thống"))
    telegram_bot = Bot(token=token)
    try:
        me = await telegram_bot.get_me()
    except Exception as exc:
        return go(back + "?loi=" + quote(f"Telegram không nhận token này: {exc}"[:300]) + "#ket-noi")
    finally:
        await telegram_bot.session.close()
    bot.token_encrypted = encrypt_secret(token)
    bot.telegram_bot_id = me.id
    bot.telegram_username = me.username
    if bot.webhook_secret_encrypted is None:
        bot.webhook_secret_encrypted = encrypt_secret(secrets.token_urlsafe(32))
    configuration = await session.scalar(
        select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id)
    )
    if configuration is not None:
        configuration.bot_token_encrypted = bot.token_encrypted
        configuration.bot_username = me.username
    session.add(_audit(identity.username, "BOT_INSTANCE_CONFIGURATION_UPDATED", bot, token_changed=True))
    await session.commit()
    return go(back + "?ok=" + quote(f"Đã thay token, bot là @{me.username}") + "#ket-noi")


@router.post("/bot/{bot_id}/bat-tat")
async def toggle_bot(bot_id: uuid.UUID, identity: Checked, session: Session):
    bot = await _own_bot(session, bot_id)
    back = f"{P}/bot/{bot.id}"
    if bot.approval_status != BotApprovalStatus.APPROVED:
        return go(back + "?loi=" + quote("Cần duyệt bot trước khi bật"))
    bot.is_enabled = not bot.is_enabled
    configuration = await session.scalar(
        select(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id)
    )
    if configuration is not None:
        configuration.is_enabled = bot.is_enabled
    session.add(_audit(identity.username, "BOT_INSTANCE_STATUS_UPDATED", bot, enabled=bot.is_enabled))
    await session.commit()
    state = "bật" if bot.is_enabled else "tắt"
    return go(back + "?ok=" + quote(f"Đã {state} {bot.display_name}") + "#ket-noi")


@router.post("/bot/{bot_id}/webhook")
async def register_webhook(bot_id: uuid.UUID, identity: Checked, session: Session):
    from aiogram import Bot

    bot = await _own_bot(session, bot_id)
    back = f"{P}/bot/{bot.id}"
    base = get_settings().public_base_url
    if (
        bot.approval_status != BotApprovalStatus.APPROVED
        or not bot.token_encrypted
        or not bot.webhook_secret_encrypted
        or not base
    ):
        return go(back + "?loi=" + quote("Cần token bot và tên miền công khai trước khi đăng ký webhook"))
    url = (
        f"{base.rstrip('/')}/webhooks/telegram/{bot.id}/"
        f"{decrypt_secret(bot.webhook_secret_encrypted)}"
    )
    telegram_bot = Bot(token=decrypt_secret(bot.token_encrypted))
    try:
        await telegram_bot.set_webhook(url, drop_pending_updates=False)
    except Exception as exc:
        return go(back + "?loi=" + quote(f"Telegram từ chối webhook: {exc}"[:300]) + "#ket-noi")
    finally:
        await telegram_bot.session.close()
    session.add(_audit(identity.username, "BOT_WEBHOOK_REGISTERED", bot))
    await session.commit()
    return go(back + "?ok=" + quote("Đã đăng ký webhook với Telegram") + "#ket-noi")


async def delete_blocker(session: AsyncSession, bot: BotInstance) -> str:
    """Lý do không xoá được, rỗng = xoá được. Giữ lịch sử đơn: bot đã có đơn thì chỉ tắt."""
    if bot.is_default:
        return "Bot mặc định giữ cài đặt thông báo admin của cửa hàng nên không xoá được, chỉ tắt được"
    orders = await session.scalar(
        select(func.count(Order.id)).where(Order.bot_instance_id == bot.id)
    )
    if orders:
        return f"Bot đã có {orders} đơn, xoá sẽ mất lịch sử đơn. Hãy tắt bot thay vì xoá"
    if await session.scalar(
        select(NotificationCampaign.id).where(NotificationCampaign.bot_instance_id == bot.id).limit(1)
    ):
        return "Bot đã có lịch sử gửi thông báo nên không xoá được, hãy tắt bot"
    return ""


@router.post("/bot/{bot_id}/xoa")
async def delete_bot(bot_id: uuid.UUID, identity: Checked, session: Session):
    bot = await _own_bot(session, bot_id)
    reason = await delete_blocker(session, bot)
    if reason:
        return go(f"{P}/bot/{bot.id}?loi=" + quote(reason))
    name = bot.display_name
    session.add(
        _audit(identity.username, "BOT_INSTANCE_DELETED", bot, username=bot.telegram_username)
    )
    # bot_configurations là RESTRICT nên xoá trước; khách đã /start, tài khoản nhận tiền, quyền
    # nhân viên tự xoá theo (CASCADE), thông báo nội bộ giữ lại với bot rỗng (SET NULL).
    await session.execute(delete(BotConfiguration).where(BotConfiguration.bot_instance_id == bot.id))
    await session.execute(delete(BotHiddenProduct).where(BotHiddenProduct.bot_instance_id == bot.id))
    await session.delete(bot)
    await session.commit()
    return go(f"{P}/bot?ok=" + quote(f"Đã xoá {name}"))
