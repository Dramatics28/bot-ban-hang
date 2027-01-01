"""Shop chính là nguồn có sẵn của mọi CTV (provider_code MAIN_SHOP), không cần khoá.

Hàng và giá CTV thấy = danh mục đang bán của shop chính với giá BÁN. CTV mua bằng ví Telegram của
mình ở bot chính (đã liên kết một lần), qua đúng create_pending_order + pay_order_with_wallet như
mọi khách. Chạy ngay trong tiến trình này, không gọi HTTP về chính mình; mỗi bước mở và đóng phiên
DB riêng để không giữ khoá ghi SQLite trong lúc chờ hàng.

Mọi câu báo ở đây CTV đọc được: chỉ nói về shop chính và ví của họ.
"""

import asyncio
import hashlib
import logging
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app import ext
from app.core.security import encrypt_secret
from app.db.session import SessionLocal
from app.models.audit import AuditLog
from app.models.catalog import Category, Product, ProductStatus, ProductType
from app.models.order import Order, OrderSource
from app.models.organization import Partner, PartnerStatus
from app.models.partner_shop import PartnerShopLink, PartnerShopOrder
from app.models.payment import Wallet
from app.models.supplier import SupplierConnection, SupplierOrder, SupplierOrderStatus
from app.models.user import User, UserStatus
from app.services.supplier_api import RemoteOrder, RemoteProduct, SupplierAPIError
from app.services.tenancy import get_default_context

logger = logging.getLogger(__name__)
MAIN_SHOP = "MAIN_SHOP"
MAIN_SHOP_NAME = "Shop chính"
CODE_LIFE = timedelta(minutes=15)
CATALOG_SECONDS = 60
BUY_SECONDS = 60  # quá hạn thì bỏ, chưa trừ ví; phải ngắn hơn hẳn RECONCILE_AFTER
RECONCILE_AFTER = timedelta(minutes=3)
WAIT_SECONDS = 80
POLL_SECONDS = 2
ALERT_EVERY = timedelta(minutes=30)
_catalog: tuple[float, list[RemoteProduct]] | None = None
_catalog_version = 0  # tăng mỗi lần giá đổi: danh mục đang đọc dở theo giá cũ phải đọc lại


# ---------- nguồn có sẵn ----------
async def ensure_main_shop(session, partner: Partner) -> SupplierConnection:
    """Dòng "Shop chính" của CTV, tạo nếu chưa có. Người gọi commit."""
    query = select(SupplierConnection).where(
        SupplierConnection.partner_id == partner.id,
        SupplierConnection.provider_code == MAIN_SHOP,
    )
    found = await session.scalar(query)
    if found is not None:
        return found
    connection = SupplierConnection(
        store_id=partner.store_id, partner_id=partner.id, provider_code=MAIN_SHOP,
        display_name=MAIN_SHOP_NAME,
        # không phải khoá thật: chỉ để biết CTV nào đang mua, không dùng được ở /api/v1
        api_key_encrypted=encrypt_secret(str(partner.id)),
        is_enabled=True, catalog_snapshot=[],
    )
    try:
        async with session.begin_nested():
            session.add(connection)
            await session.flush()
    except IntegrityError:  # hai trang mở cùng lúc: dòng kia đã tạo
        return await session.scalar(query)
    return connection


async def _linked_user(session, partner_id) -> User | None:
    user = await session.scalar(
        select(User)
        .join(PartnerShopLink, PartnerShopLink.user_id == User.id)
        .where(PartnerShopLink.partner_id == partner_id)
    )
    return user if user is not None and user.status == UserStatus.ACTIVE else None


async def wallet_balance(session, user_id) -> int:
    """Số dư ví ở shop chính (ví của khách ở các bot CTV là ví khác)."""
    return int(
        await session.scalar(
            select(Wallet.balance_vnd).where(
                Wallet.user_id == user_id, Wallet.partner_id.is_(None)
            )
        ) or 0
    )


def _forget_catalog() -> None:
    """Giá vừa tăng: CTV đồng bộ lại phải thấy giá mới, không lấy bản nhớ tạm."""
    global _catalog, _catalog_version
    _catalog, _catalog_version = None, _catalog_version + 1


async def _main_catalog() -> list[RemoteProduct]:
    global _catalog
    if _catalog and time.monotonic() - _catalog[0] < CATALOG_SECONDS:
        return _catalog[1]
    version = _catalog_version
    from app.services.catalog import get_stock_count, shown_on_bot
    from app.services.customer_api import _plain

    async with SessionLocal() as session:
        store, bot = await get_default_context(session)
        rows = list(
            await session.scalars(
                select(Product)
                .join(Category, Category.id == Product.category_id)
                .where(
                    Product.store_id == store.id,
                    Product.partner_id.is_(None),
                    Product.status == ProductStatus.ACTIVE,
                    Product.product_type == ProductType.AUTO_STOCK,
                    *ext.not_stock_kinds(Product.id),
                    Product.price_vnd > 0,
                    shown_on_bot(bot.id),  # ẩn ở bot chính thì CTV cũng không thấy
                    Category.is_active.is_(True),
                )
                .order_by(Category.sort_order, Category.name, Product.sort_order, Product.name)
            )
        )
        result = [
            RemoteProduct(
                str(p.id), p.name, p.price_vnd,
                await get_stock_count(session, p.id) if p.is_available else 0,
                _plain(p.description)[:2000],
            )
            for p in rows
        ]
    if version != _catalog_version:
        return await _main_catalog()
    _catalog = (time.monotonic(), result)
    return result


@dataclass(frozen=True)
class _State:
    code: str
    status: str  # processing / completed / refunded / cancelled
    accounts: list[str]
    total_vnd: int
    job_id: uuid.UUID | None  # việc giao hàng của đơn ở shop chính, nếu còn chờ


async def _state(order_id) -> _State:
    from app.services.customer_api import order_view

    async with SessionLocal() as session:
        order = await session.scalar(
            select(Order).options(selectinload(Order.items)).where(Order.id == order_id)
        )
        view = await order_view(session, order)
        job_id = await session.scalar(
            select(SupplierOrder.id).where(
                SupplierOrder.order_id == order_id,
                SupplierOrder.status == SupplierOrderStatus.PENDING,
            )
        )
        return _State(view["order_code"], view["status"], view["accounts"], order.total_vnd, job_id)


class MainShopClient:
    """Cùng các hàm với client của nguồn API khác, nhưng mua thẳng ở shop chính."""

    def __init__(self, key: str, base_url: str | None = None):
        try:
            self.partner_id = uuid.UUID(key)
        except ValueError as exc:
            raise SupplierAPIError("Kết nối Shop chính bị hỏng") from exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def balance(self) -> int:
        async with SessionLocal() as session:
            user = await _linked_user(session, self.partner_id)
            return await wallet_balance(session, user.id) if user else 0

    async def products(self) -> list[RemoteProduct]:
        return await _main_catalog()

    async def create_order(
        self, product_id: str, shop_order_id: str, quantity: int = 1,
        expected_price: int | None = None,
    ) -> RemoteOrder:
        try:
            async with asyncio.timeout(BUY_SECONDS):
                order_id = await self._buy(product_id, shop_order_id, quantity, expected_price)
        except TimeoutError as exc:  # có thể đã trừ ví: để đối soát theo mã đơn quyết
            raise SupplierAPIError("Shop chính đang bận, đơn đang được kiểm tra") from exc
        return await self._wait(order_id)

    async def _buy(self, product_id, client_ref, quantity, expected_price) -> uuid.UUID:
        from app.services.catalog import is_hidden_on_bot
        from app.services.orders import OrderError, PriceChangedError, create_pending_order
        from app.services.payments import WalletPurchaseError, pay_order_with_wallet
        from app.services.supplier_orders import save_price
        from app.services.supplier_funds import (
            SupplierFundsError,
            ensure_supplier_funds,
            report_shortage,
        )

        try:
            wanted = uuid.UUID(str(product_id))
        except ValueError as exc:
            raise SupplierAPIError("Sản phẩm không còn bán", 404) from exc
        record = select(PartnerShopOrder.order_id).where(
            PartnerShopOrder.partner_id == self.partner_id,
            PartnerShopOrder.client_ref == client_ref,
        )
        # Lượt kiểm trước ở phiên riêng: phần có thể gọi mạng không nằm trong giao dịch ghi.
        async with SessionLocal() as session:
            if previous := await session.scalar(record):
                return previous
            product = await session.get(Product, wanted)
            _, bot = await get_default_context(session)
            if (
                product is None or product.partner_id is not None
                or product.status != ProductStatus.ACTIVE
                or product.product_type != ProductType.AUTO_STOCK
                or await ext.stock_kind_for(session, product.id)
                or await is_hidden_on_bot(session, product.id, bot.id)
            ):
                raise SupplierAPIError("Sản phẩm không còn bán", 404)
            try:
                await ensure_supplier_funds(session, product, quantity)
                await session.commit()
            except SupplierFundsError as exc:
                await report_shortage(session, exc.shortage)  # báo chủ shop như khách thường
                await save_price(session, wanted, quantity)
                raise SupplierAPIError("Sản phẩm tạm thời chưa mua được", 400) from exc
        async with SessionLocal() as session:
            user = await _linked_user(session, self.partner_id)
            if user is None:
                raise SupplierAPIError("Chưa liên kết Telegram với Shop chính", 402)
            user_id = user.id
            await session.rollback()
            # Ghi trước khi đọc: hai lượt mua cùng lúc xếp hàng, lượt sau thấy đơn của lượt trước.
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(api_enabled=User.api_enabled)
                .execution_options(synchronize_session=False)
            )
            if previous := await session.scalar(record):
                return previous
            partner = await session.get(Partner, self.partner_id, populate_existing=True)
            user = await _linked_user(session, self.partner_id)
            if partner is None or partner.status != PartnerStatus.ACTIVE or user is None:
                raise SupplierAPIError("Tài khoản CTV hoặc ví đang bị khoá", 400)
            product = await session.get(Product, wanted, populate_existing=True)
            _, bot = await get_default_context(session)
            if await is_hidden_on_bot(session, product.id, bot.id):  # vừa ẩn trong lúc chờ
                raise SupplierAPIError("Sản phẩm không còn bán", 404)
            if expected_price is not None and product.price_vnd > expected_price:
                _forget_catalog()
                raise SupplierAPIError("Giá ở Shop chính vừa tăng", 400, price_changed=True)
            if await wallet_balance(session, user.id) < product.price_vnd * quantity:
                raise SupplierAPIError("Ví ở Shop chính không đủ số dư", 402)
            try:
                order = await create_pending_order(
                    session, user_id=user.id, product_id=product.id, quantity=quantity,
                    bot_instance_id=bot.id,
                )
                if expected_price is not None and order.total_vnd > expected_price * quantity:
                    _forget_catalog()
                    raise SupplierAPIError("Giá ở Shop chính vừa tăng", 400, price_changed=True)
                order = await pay_order_with_wallet(
                    session, order_id=order.id, user_id=user.id, bot_instance_id=bot.id
                )
            except SupplierFundsError as exc:
                await report_shortage(session, exc.shortage)
                raise SupplierAPIError("Sản phẩm tạm thời chưa mua được", 400) from exc
            except WalletPurchaseError as exc:
                if "Số dư" in str(exc):
                    raise SupplierAPIError("Ví ở Shop chính không đủ số dư", 402) from exc
                raise SupplierAPIError("Sản phẩm vừa hết hàng", 409) from exc
            except PriceChangedError as exc:
                await session.rollback()
                await save_price(session, wanted, quantity)  # lần đồng bộ tới của CTV đọc đúng giá mới
                _forget_catalog()
                raise SupplierAPIError(
                    "Giá ở Shop chính vừa tăng", 400, price_changed=True
                ) from exc
            except OrderError as exc:
                out = "hết hàng" in str(exc) or "không đủ hàng" in str(exc)
                raise SupplierAPIError(
                    "Sản phẩm vừa hết hàng" if out else "Shop chính chưa nhận được đơn này",
                    409 if out else 400,
                ) from exc
            order.source = OrderSource.API
            session.add(PartnerShopOrder(
                partner_id=self.partner_id, client_ref=client_ref, order_id=order.id
            ))
            order_id = order.id
            await session.commit()
            return order_id

    async def _wait(self, order_id) -> RemoteOrder:
        """Đơn đã trả tiền: chờ hàng. Lỗi từ đây trở đi (trừ hoàn tiền) nghĩa là chưa rõ kết quả."""
        from app.services.supplier_orders import process_job

        deadline = time.monotonic() + WAIT_SECONDS
        state = await _state(order_id)
        if state.job_id is not None:  # giao luôn, khỏi chờ vòng quét kế tiếp
            await process_job(state.job_id)
            state = await _state(order_id)
        while state.status == "processing" and time.monotonic() < deadline:
            await asyncio.sleep(POLL_SECONDS)
            state = await _state(order_id)
        return self._result(state)

    @staticmethod
    def _result(state: _State) -> RemoteOrder:
        if state.status in ("refunded", "cancelled"):
            raise SupplierAPIError("Sản phẩm vừa hết hàng, ví đã được hoàn", 409)
        if state.status != "completed" or not state.accounts:
            exc = SupplierAPIError("Shop chính đang chuẩn bị hàng")
            exc.order_code = state.code
            raise exc
        return RemoteOrder(state.code, state.accounts, state.total_vnd, "completed")


async def reconcile_main_shop_orders() -> int:
    """Đơn khách CTV đang chờ kiểm tra mà hàng lấy ở Shop chính: shop chính biết chắc kết quả nên
    tự chốt. Chưa từng ghi đơn = chưa trừ ví → hoàn khách; đã giao → giao khách; đã hoàn → hoàn."""
    from app.services import supplier_orders as jobs

    cutoff = datetime.now(UTC) - RECONCILE_AFTER
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(SupplierOrder.id, SupplierOrder.order_id, PartnerShopOrder.order_id)
                .join(SupplierConnection, SupplierConnection.id == SupplierOrder.supplier_id)
                .outerjoin(
                    PartnerShopOrder,
                    (PartnerShopOrder.partner_id == SupplierConnection.partner_id)
                    & (PartnerShopOrder.client_ref == SupplierOrder.shop_order_id),
                )
                .where(
                    SupplierConnection.provider_code == MAIN_SHOP,
                    SupplierOrder.status == SupplierOrderStatus.REVIEW,
                    SupplierOrder.call_started_at <= cutoff,
                )
                .order_by(SupplierOrder.created_at)
                .limit(20)
            )
        ).all()
    done = 0
    for job_id, order_id, main_order_id in rows:
        remote, refund = None, main_order_id is None
        if main_order_id is not None:
            state = await _state(main_order_id)
            if state.status in ("refunded", "cancelled"):
                refund = True
            elif state.status == "completed" and state.accounts:
                if any(jobs.MANUAL_NOTE in account for account in state.accounts):
                    continue  # hàng đã gửi tay cho CTV: CTV tự gửi khách rồi bấm "Đã tự gửi"
                remote = RemoteOrder(state.code, state.accounts, state.total_vnd, "completed")
            else:
                continue
        quantity = await jobs.reopen_review(job_id, order_id)
        if quantity is None:
            continue
        if refund:
            await jobs._refund_definite_failure(job_id, "Shop chính không giao được", "unclear")
        elif remote is not None:
            await jobs._finish(job_id, remote, quantity)
        done += 1
    return done


# ---------- liên kết Telegram ----------
def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class LinkError(ValueError):
    pass


async def link_of(session, partner_id) -> PartnerShopLink:
    link = await session.scalar(
        select(PartnerShopLink).where(PartnerShopLink.partner_id == partner_id)
    )
    if link is None:
        link = PartnerShopLink(partner_id=partner_id)
        session.add(link)
        await session.flush()
    return link


async def new_link_code(session, partner_id) -> str:
    """Mã dùng một lần cho link t.me; mã cũ hết tác dụng. Người gọi commit."""
    link = await link_of(session, partner_id)
    if link.user_id is not None:
        raise LinkError("Đã liên kết Telegram rồi. Huỷ liên kết trước khi đổi tài khoản khác")
    code = secrets.token_urlsafe(18)
    link.code_hash = _hash(code)
    link.code_expires_at = datetime.now(UTC) + CODE_LIFE
    return code


async def pending_link(session, code: str) -> tuple[PartnerShopLink, Partner]:
    link = await session.scalar(
        select(PartnerShopLink).where(PartnerShopLink.code_hash == _hash(code or ""))
    )
    partner = await session.get(Partner, link.partner_id) if link else None
    if (
        link is None or link.user_id is not None or link.code_expires_at is None
        or link.code_expires_at.replace(tzinfo=link.code_expires_at.tzinfo or UTC)
        <= datetime.now(UTC)
        or partner is None or partner.status != PartnerStatus.ACTIVE
    ):
        raise LinkError("Link đã hết hạn hoặc đã dùng. Mở trang CTV để lấy link mới")
    return link, partner


async def confirm_link(session, code: str, user: User) -> Partner:
    """Người mở link bấm Đồng ý. Người gọi commit."""
    link, partner = await pending_link(session, code)
    if user.status != UserStatus.ACTIVE:
        raise LinkError("Tài khoản Telegram này đang bị khoá ở shop")
    if await session.scalar(select(PartnerShopLink.id).where(PartnerShopLink.user_id == user.id)):
        raise LinkError("Telegram này đã liên kết với một tài khoản CTV khác")
    try:
        async with session.begin_nested():
            taken = await session.scalar(  # điều kiện nằm trong UPDATE: bấm 2 lần chỉ 1 lần được
                update(PartnerShopLink)
                .where(
                    PartnerShopLink.id == link.id,
                    PartnerShopLink.user_id.is_(None),
                    PartnerShopLink.code_hash == _hash(code),
                )
                .values(user_id=user.id, code_hash=None, code_expires_at=None)
                .returning(PartnerShopLink.id)
                .execution_options(synchronize_session=False)
            )
    except IntegrityError as exc:
        raise LinkError("Telegram này đã liên kết với một tài khoản CTV khác") from exc
    if taken is None:
        raise LinkError("Link đã hết hạn hoặc đã dùng. Mở trang CTV để lấy link mới")
    _log(session, partner.id, "PARTNER_TELEGRAM_LINKED", f"telegram:{user.telegram_user_id}")
    await _forget_balance(session, partner.id)
    return partner


async def unlink(session, partner_id, actor: str) -> bool:
    """Bỏ liên kết (từ web hoặc từ bot). Người gọi commit."""
    link = await link_of(session, partner_id)
    had = link.user_id is not None
    link.user_id = link.code_hash = link.code_expires_at = link.alert_text = None
    if had:
        _log(session, partner_id, "PARTNER_TELEGRAM_UNLINKED", actor)
    await _forget_balance(session, partner_id)
    return had


async def _forget_balance(session, partner_id) -> None:
    """Số dư đã lưu là của ví cũ: xoá, lượt mua kế tiếp và trang CTV đều đọc thẳng ví."""
    await session.execute(
        update(SupplierConnection)
        .where(
            SupplierConnection.partner_id == partner_id,
            SupplierConnection.provider_code == MAIN_SHOP,
        )
        .values(balance_vnd=None)
        .execution_options(synchronize_session="fetch")
    )


def _log(session, partner_id, action: str, actor: str) -> None:
    session.add(AuditLog(
        actor=actor[:255], action=action, entity_type="partner", entity_id=partner_id, details={}
    ))


# ---------- báo CTV ----------
async def alert_partner(session, partner_id, text: str) -> None:
    """Hẹn một tin Telegram cho CTV qua bot chính, tối đa một tin mỗi ALERT_EVERY."""
    link = await link_of(session, partner_id)
    last = link.alerted_at
    if last is not None:
        last = last.replace(tzinfo=last.tzinfo or UTC)
        if datetime.now(UTC) - last < ALERT_EVERY:
            return
    link.alert_text = text[:500]
    link.alerted_at = datetime.now(UTC)


async def send_partner_alerts() -> None:
    from app.services.telegram_sender import send_for_bot_user

    async with SessionLocal() as session:
        rows = list((
            await session.execute(
                select(PartnerShopLink, User)
                .join(User, User.id == PartnerShopLink.user_id)
                .where(PartnerShopLink.alert_text.is_not(None))
                .limit(20)
            )
        ).all())
        if not rows:
            return
        _, bot = await get_default_context(session)
        bot_id = bot.id
        texts = [(link.alert_text, user.id, user.telegram_chat_id) for link, user in rows]
        for link, _ in rows:
            link.alert_text = None  # xoá trước khi gửi: thà sót một tin còn hơn gửi lặp
        await session.commit()
    for text, user_id, chat_id in texts:
        try:
            await send_for_bot_user(
                bot_instance_id=bot_id, user_id=user_id, fallback_chat_id=chat_id, text=text
            )
        except Exception:
            logger.warning("Không gửi được tin báo cho CTV")
