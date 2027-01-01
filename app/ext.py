"""Phần cắm thêm: kiểu nguồn hàng, dịch vụ và trang quản trị riêng của từng shop.

Code chung không ghi tên nguồn hàng nào. Shop nào có phần riêng thì đặt trong gói `app/rieng`
(không nằm trong repo, xem .gitignore) với một hàm `register(ext)`:

    def register(ext):
        ext.add_kind(SourceKind("SHOP_X", "Shop X", ShopXClient, base_url="https://…"))
        ext.add_service(DichVuX())

và, nếu có trang web riêng, hàm `register_web(app)`. Không có `app/rieng` thì bot vẫn chạy đủ, với
kiểu nguồn có sẵn là API của shop khác chạy cùng phần mềm (shop_client.py, tài liệu ở /api/docs).

Shop đang bán bằng phần riêng thì tạo thêm một file rỗng tên `.can-rieng` cạnh thư mục `app`: khi đó
thiếu `app/rieng` là web và bot dừng hẳn, không nhận tiền cho hàng mà nó không còn biết cách giao.
"""

import importlib
import importlib.util
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SourceKind:
    """Một kiểu API nguồn hàng. client(api_key, base_url=...) có balance, products, create_order
    và, nếu lookup, order(mã đơn bên nguồn)."""

    code: str  # lưu ở SupplierConnection.provider_code; slug trên web = code viết thường
    name: str
    client: Callable
    key_prefix: str = ""
    base_url: str = ""  # địa chỉ viết sẵn; rỗng = người dùng phải nhập
    expected_price: bool = False  # create_order nhận expected_price: từ chối khi nguồn tăng giá
    lookup: bool = False  # tra lại được đơn đã mua theo mã
    integer_ids: bool = False  # mã món gửi đi là số nguyên
    single: bool = False  # mỗi shop chỉ một nguồn kiểu này
    linkable: bool = True  # False: không liên kết, không tạo sản phẩm từ nguồn này
    stock: bool = True  # False: chỉ phục vụ dịch vụ riêng, không phải hàng giao từ kho
    product_name: Callable[[str], str] = staticmethod(lambda name: name)  # tên khi tạo nhanh
    panel: Callable | None = None  # async (connection) -> khối thêm ở trang Kết nối, hoặc None


@dataclass(frozen=True)
class Offer:
    """Báo giá cho dịch vụ hỏi khách trước khi trả tiền."""

    text: str  # nội dung đã kiểm tra, lưu vào ServiceWorkOrder.customer_info
    quantity: int
    unit_price_vnd: int
    total_vnd: int
    summary: str = ""  # HTML cho tin chọn cách thanh toán
    # Có chữ = ví nguồn của dịch vụ đang thiếu tiền. Bot vẫn nhận đơn (dịch vụ tự gọi
    # short_orders.refund_short_service nếu tiền về mà còn thiếu); API đại lý từ chối với câu này.
    short_note: str = ""


class InputError(ValueError):
    """Khách nhập chưa đúng; nội dung hiện nguyên cho khách (HTML)."""


class Service:
    """Dịch vụ bot tự làm cho sản phẩm "Order dịch vụ". Lớp con chỉ viết phần mình cần."""

    api_type: str | None = None  # `type` ở API đại lý; None = chưa bán qua API
    api_stage: str = "preparing"  # `stage` khi đang xử lý
    api_input_error = "invalid_input"  # mã lỗi API khi quote() từ chối nội dung khách gửi
    asks_first = False  # khách gửi nội dung trước khi trả tiền (prompt, quote, check_input)
    one_per_order = False
    otp_label: str | None = None  # tên nút "thuê số nhận OTP" ở trang sửa sản phẩm
    item_id: str | None = None  # mã món đặc biệt ở nguồn: giá tự đặt, không theo giá nguồn
    item_kinds: tuple[str, ...] = ()  # các kiểu nguồn có món đó
    item_name = "Món dịch vụ"
    unit = "đơn vị"  # đơn vị tính số lượng

    def product_ids(self):
        """Truy vấn con: id các sản phẩm của dịch vụ này; None = nhận biết bằng cách khác."""
        return None

    async def link(self, session, product_id):
        """(SupplierProduct, SupplierConnection) nếu sản phẩm thuộc dịch vụ này."""
        return None

    async def process_jobs(self, bot) -> None:
        """Gọi vài giây một lần trong vòng giao hàng."""

    def order_html(self, job) -> str:
        """Dòng thêm ở trang đơn của quản trị."""
        return ""

    def split_result(self, result: str) -> tuple[str, tuple[bytes, str] | None]:
        """(chữ gửi khách, (nội dung tệp, đuôi tệp) hoặc None)."""
        return result, None

    # -- hỏi khách sau khi trả tiền --
    after_paid_prompt: str | None = None  # HTML; None = chỉ hỏi khi sản phẩm có câu hỏi riêng

    def take_info(self, text: str) -> tuple[str | None, str]:
        """(giá trị lưu hoặc None nếu chưa hợp lệ, câu trả lời HTML)."""
        raise NotImplementedError

    # -- hỏi khách trước khi trả tiền (asks_first) --
    def prompt(self, product, mapping, connection) -> str:
        raise NotImplementedError

    async def quote(self, session, product, text: str) -> Offer:
        raise NotImplementedError

    def check_input(self, product, mapping, text: str) -> tuple[int, int]:
        """(số lượng, đơn giá) tính lại từ nội dung đã kiểm tra, ngay trước khi tạo đơn."""
        raise NotImplementedError

    # -- API đại lý --
    def api_item(self, product, mapping, connection) -> dict:
        return {}

    def api_view(self, job) -> dict:
        return {}

    def api_input(self, extra: dict) -> str:
        """Nội dung cho quote() từ các trường riêng của lệnh mua; sai thì ApiError."""
        raise NotImplementedError


class StockKind:
    """Kiểu hàng kho riêng: một lựa chọn thêm ở ô "Cách giao hàng". Sản phẩm vẫn là hàng giao từ kho
    (AUTO_STOCK) nhưng có ô nhập, trang kho và phần thêm trong tin giao hàng của riêng nó. Mỗi đơn
    đúng 1; không lấy từ nguồn API, chưa bán qua API và shop CTV."""

    key = ""  # giá trị của lựa chọn, không trùng ProductType
    label = ""
    duration_hint = ""  # có chữ = bắt buộc nhập thời hạn, chữ này hiện dưới ô

    def product_ids(self):
        """Truy vấn con: id các sản phẩm thuộc kiểu này."""
        raise NotImplementedError

    async def owns(self, session, product_id) -> bool:
        query = self.product_ids()
        column = query.selected_columns[0]
        return await session.scalar(query.where(column == product_id).limit(1)) is not None

    async def form_html(self, session, product_id) -> str:
        """Các ô nhập thêm trên trang thêm / sửa sản phẩm; product_id None = đang thêm mới."""
        return ""

    def check(self, form) -> None:
        """Kiểm tra các ô đó trước khi lưu; sai thì ValueError."""

    async def save(self, session, product, form) -> None:
        """Lưu các ô đó (chưa commit)."""

    async def clear(self, session, product) -> None:
        """Sản phẩm đổi sang cách giao khác (chưa commit)."""

    def stock_path(self, product_id) -> str:
        """Trang kho riêng, sau tiền tố quản trị."""
        raise NotImplementedError

    async def delivery(self, session, product_id, order, payload: str) -> tuple[str, object]:
        """(HTML thêm cuối tin giao hàng, bàn phím thay cho nút sao chép hoặc None)."""
        return "", None


_kinds: dict[str, SourceKind] = {}
_stock_kinds: list[StockKind] = []
_type_labels: dict[str, str] = {}
_bot_routers: list = []
_services: list[Service] = []
_api_docs: dict[tuple[str, str], str] = {}
_nav: list[dict] = []
_account_hosts: dict[str, str] = {}
_account_labels: list[tuple[str, str]] = []
_buy_fields: dict[str, object] = {}
_loaded = _loading = False
NEED_PRIVATE = Path(__file__).resolve().parents[1] / ".can-rieng"
_lock = threading.RLock()


def add_kind(kind: SourceKind) -> None:
    if kind.code in _kinds:
        raise RuntimeError(f"Kiểu nguồn {kind.code} khai báo hai lần")
    _kinds[kind.code] = kind


def add_service(service: Service) -> None:
    _services.append(service)


def add_api_docs(language: str, slot: str, html: str) -> None:
    """Đoạn thêm vào trang /api/docs, ở chỗ đánh dấu {slot}."""
    _api_docs[language, slot] = _api_docs.get((language, slot), "") + html


def add_nav(**item) -> None:
    """Mục menu quản trị: key, title, icon, path, tone, note."""
    _nav.append(item)


def add_account_host(
    host: str, path: str = "/", labels: tuple[tuple[str, str], ...] = ()
) -> None:
    """Loại hàng "Link API tài khoản" (external_accounts.py): chỉ nhận link https://host + path +
    phần đuôi; labels = (trường nguồn trả, chữ khách đọc), thay cho bộ mặc định."""
    _account_hosts[host.lower()] = path
    if labels:
        _account_labels[:] = labels


def account_hosts() -> dict[str, str]:
    _load()
    return _account_hosts


def add_stock_kind(kind: StockKind) -> None:
    _stock_kinds.append(kind)


def stock_kinds() -> list[StockKind]:
    _load()
    return _stock_kinds


async def stock_kind_for(session, product_id) -> StockKind | None:
    for kind in stock_kinds():
        if await kind.owns(session, product_id):
            return kind
    return None


def not_stock_kinds(column) -> list:
    """Điều kiện loại hàng kho riêng khỏi danh sách sản phẩm."""
    return [column.not_in(kind.product_ids()) for kind in stock_kinds()]


async def delivery_extra(session, product_id, order, payload: str) -> tuple[str, object]:
    """Phần thêm của tin giao hàng. Lỗi ở đây không được chặn việc giao hàng đã trả tiền."""
    try:
        kind = await stock_kind_for(session, product_id)
        if kind is not None:
            return await kind.delivery(session, product_id, order, payload)
    except Exception:
        logging.getLogger(__name__).exception("Không dựng được phần thêm của tin giao hàng")
    return "", None


def set_type_label(product_type: str, label: str) -> None:
    """Tên shop muốn thấy ở ô "Cách giao hàng" cho một kiểu có sẵn."""
    _type_labels[product_type] = label


def type_label(product_type: str, default: str) -> str:
    _load()
    return _type_labels.get(product_type, default)


def add_bot_router(router) -> None:
    """Router aiogram cho nút riêng, nằm trong router chính của bot (đã có ngôn ngữ của bot)."""
    _bot_routers.append(router)


def bot_routers() -> list:
    _load()
    return _bot_routers


def create_tables(connection) -> None:
    """Bảng của phần riêng: tạo sau khi migration chung chạy xong (alembic/env.py)."""
    if private_package():
        setup = getattr(importlib.import_module("app.rieng"), "create_tables", None)
        if setup is not None:
            setup(connection)
            connection.commit()


def add_buy_field(name: str, adapter) -> None:
    """Trường thêm của POST /api/v1/orders: adapter (pydantic TypeAdapter) kiểm ngay khi nhận, sai
    thì 422 dù sản phẩm là gì."""
    _buy_fields[name] = adapter


def check_buy_fields(extra: dict | None) -> None:
    _load()
    for name, adapter in _buy_fields.items():
        if name in (extra or {}):
            adapter.validate_python(extra[name])


def account_labels() -> list[tuple[str, str]]:
    _load()
    return _account_labels or [
        ("username", "Tài khoản"), ("password", "Mật khẩu"), ("note", "Lưu ý")
    ]


def otp_label() -> str | None:
    return next((s.otp_label for s in services() if s.otp_label), None)


def private_package() -> bool:
    return importlib.util.find_spec("app.rieng") is not None


def _load() -> None:
    global _loaded, _loading
    if _loaded:
        return
    with _lock:
        if _loaded or _loading:  # _loading: register() hỏi lại danh sách đang dựng dở
            return
        if NEED_PRIVATE.exists() and not private_package():
            raise RuntimeError("Thiếu app/rieng: shop này cần phần riêng mới giao được hàng")
        from app.services.shop_client import CUSTOM, CustomApiClient

        kinds, services, docs, nav = dict(_kinds), list(_services), dict(_api_docs), list(_nav)
        hosts, labels = dict(_account_hosts), list(_account_labels)
        stocks, names, routers = list(_stock_kinds), dict(_type_labels), list(_bot_routers)
        _loading = True
        try:
            add_kind(SourceKind(
                CUSTOM, "Shop cùng phần mềm / API tùy chỉnh", CustomApiClient, lookup=True,
                expected_price=True,
            ))
            if private_package():  # lỗi trong phần riêng phải nổ ra, không lặng lẽ bán thiếu nguồn
                importlib.import_module("app.rieng").register(importlib.import_module("app.ext"))
        except BaseException:
            _kinds.clear(); _kinds.update(kinds)
            _services[:] = services
            _api_docs.clear(); _api_docs.update(docs)
            _nav[:] = nav
            _account_hosts.clear(); _account_hosts.update(hosts)
            _account_labels[:] = labels
            _stock_kinds[:] = stocks
            _type_labels.clear(); _type_labels.update(names)
            _bot_routers[:] = routers
            raise
        finally:
            _loading = False
        _loaded = True


def kinds() -> dict[str, SourceKind]:
    _load()
    return _kinds


def kind(code: str) -> SourceKind | None:
    return kinds().get(code)


def services() -> list[Service]:
    _load()
    return _services


def nav() -> list[dict]:
    _load()
    return _nav


def api_docs(language: str, slot: str) -> str:
    _load()
    return _api_docs.get((language, slot), "")


def register_web(app) -> None:
    _load()
    if private_package():
        setup = getattr(importlib.import_module("app.rieng"), "register_web", None)
        if setup is not None:
            setup(app)


async def service_for(session, product_id) -> tuple[Service, object, object] | None:
    """Dịch vụ riêng của một sản phẩm "Order dịch vụ": (dịch vụ, liên kết, nguồn)."""
    for service in services():
        found = await service.link(session, product_id)
        if found is not None:
            return service, found[0], found[1]
    return None


def not_service_products(column) -> list:
    """Điều kiện loại các sản phẩm bot tự làm ra khỏi danh sách giao tay."""
    ids = (service.product_ids() for service in services())
    return [column.not_in(query) for query in ids if query is not None]


def service_item(provider_code: str | None, external_id) -> Service | None:
    """Dịch vụ của món đặc biệt ở nguồn (giá tự đặt), None nếu là món thường."""
    return next(
        (s for s in services()
         if s.item_id is not None and s.item_id == str(external_id)
         and provider_code in s.item_kinds),
        None,
    )


def service_item_ids() -> list[str]:
    return [s.item_id for s in services() if s.item_id is not None]
