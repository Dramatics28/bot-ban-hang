"""Món còn hàng nhưng ví nguồn thiếu tiền: vẫn cho khách trả tiền, tiền về thì cộng vào số dư của
khách rồi mời nhắn shop (chủ shop yêu cầu 29/12/2026).

Run: pytest tests/test_vi_thieu_van_thanh_toan.py
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update
from test_admin_moi import client, maker  # noqa: F401  (fixture maker)
from test_customer_api import FakeCallback, balance_of, h, seed
from test_gia_nguon_thieu_tien import State, link
from test_tu_chon_nguon import DU, A, B, C, ba_nguon, gia_lap_nguon, tra_vi

from app.core.security import encrypt_secret
from app.models.bot_config import BotConfiguration
from app.models.catalog import Product, ProductType
from app.models.order import Order, OrderSource, OrderStatus
from app.models.organization import (
    AdminNotification,
    BotInstance,
    BotPaymentAccount,
    PaymentAccount,
    PaymentAccountCurrency,
)
from app.models.payment import (
    PaymentAttempt,
    PaymentConfiguration,
    ServiceWorkOrder,
    ServiceWorkStatus,
    WalletLedger,
)
from app.models.supplier import SupplierConnection, SupplierOrder, SupplierOrderStatus
from app.models.user import User
from app.services import admin_telegram, order_info, short_orders
from app.services import supplier_orders as jobs
from app.services.orders import OrderError, create_pending_order
from app.services.revenue_summary import revenue_summary
from app.services.supplier_funds import SupplierFundsError

CAN = {"a": (5, 0), "b": (5, 0), "c": (5, 0)}
CAM = ("nguồn", "nhà cung cấp", "nhập hàng", "lấy hàng", "lấy được hàng", "supplier", "nguon_")


@pytest.fixture
async def shop(maker, monkeypatch):  # noqa: F811
    """Shop có tài khoản ngân hàng, nick hỗ trợ và khách ví 300.000đ; chưa có nguồn nào."""
    from app.bot import handlers

    d = await seed(maker)
    async with maker() as s:
        bot = await s.get(BotInstance, d["bot"])
        bot.telegram_bot_id = 999
        account = PaymentAccount(
            store_id=bot.store_id, provider_code="SIEUTHICODE", display_name="ACB",
            currency=PaymentAccountCurrency.VND, is_enabled=True, bank_name="ACB",
            account_number="123", account_name="SHOP",
        )
        s.add_all([account, PaymentConfiguration(
            store_id=bot.store_id, is_enabled=True, webhook_signature_encrypted=encrypt_secret("k"),
        )])
        await s.flush()
        s.add(BotPaymentAccount(bot_instance_id=bot.id, payment_account_id=account.id))
        await s.execute(update(BotConfiguration).values(support_username="@example"))
        await s.commit()
        d["account"] = account.id
    d["gui"] = []

    async def gui(**kw):
        d["gui"].append(kw)

    d["can_vi"] = lambda **vi: _nguon_gia(monkeypatch, maker, gui, **vi)
    for module in (handlers, short_orders, order_info, admin_telegram):
        monkeypatch.setattr(module, "SessionLocal", maker)
    for module in (short_orders, order_info):
        monkeypatch.setattr(module, "send_for_bot_user", gui)
    monkeypatch.setattr(handlers, "payment_qr_url", lambda **_: None)
    d["maker"] = maker
    return d


def _nguon_gia(monkeypatch, maker, gui, **vi):  # noqa: F811
    state, _ = gia_lap_nguon(monkeypatch, maker, **vi)
    monkeypatch.setattr(jobs, "send_for_bot_user", gui)
    return state


async def het_vi(d):
    """Ba nguồn còn hàng, ví nào cũng 0đ."""
    await ba_nguon(d["maker"], d["product"], **CAN)
    return d["can_vi"](**{A: 0, B: 0, C: 0})


async def bam(d, method, quantity=1, **data):
    from app.bot import handlers

    pay = FakeCallback(f"payment_method:{method}")
    await handlers.checkout(pay, State({
        "purchase_product_id": str(d["product"]), "purchase_quantity": quantity, **data,
    }))
    return pay


async def don(d) -> Order | None:
    async with d["maker"]() as s:
        cho = Order.status == OrderStatus.PENDING_PAYMENT  # created_at chỉ chính xác tới giây
        return await s.scalar(select(Order).order_by(cho.desc(), Order.created_at.desc()).limit(1))


async def chuyen_khoan(d, tx="FT1"):
    """Webhook ngân hàng báo có tiền cho đơn mới nhất."""
    order = await don(d)
    async with d["maker"]() as s:
        code = await s.scalar(
            select(PaymentAttempt.payment_code).where(PaymentAttempt.order_id == order.id)
        )
    async with client(None) as c:
        r = await c.post(
            f"/webhooks/sieuthicode/{d['account']}", headers={"signature": "k"},
            content=json.dumps({"status": "success", "transactions": [{
                "type": "IN", "transactionID": tx, "amount": order.total_vnd, "description": code,
            }]}),
        )
    assert r.status_code == 200, r.text
    return order


async def so_cai(d, order_id):
    async with d["maker"]() as s:
        return list(await s.scalars(
            select(WalletLedger).where(WalletLedger.order_id == order_id)
            .order_by(WalletLedger.created_at)
        ))


async def tin(d, *types):
    async with d["maker"]() as s:
        return list(await s.scalars(
            select(AdminNotification).where(
                AdminNotification.entity_type.in_(types or ["supplier_funds"]),
                AdminNotification.telegram_pending.is_(True),
            ).order_by(AdminNotification.created_at)
        ))


def nut(kw):
    keyboard = kw["reply_markup"]
    return [b.url for row in keyboard.inline_keyboard for b in row]


# --- đặt hàng ---------------------------------------------------------------------------------


async def test_het_vi_van_dua_ma_chuyen_khoan(shop):
    await het_vi(shop)
    pay = await bam(shop, "bank")
    order = await don(shop)
    assert order.status == OrderStatus.PENDING_PAYMENT and order.total_vnd == 60_000  # giá không tụt
    text = pay.message.edited[0][0]
    assert order.order_code in text and "60.000đ" in text and "123" in text
    assert not any(cam in text.lower() for cam in CAM)
    (nhac,) = await tin(shop)
    assert "chưa trả tiền" in nhac.message and "Khách chưa bị trừ tiền" not in nhac.message


async def test_het_vi_van_dua_ma_usdt(shop, monkeypatch):
    from app.bot import handlers

    await het_vi(shop)
    da_tao = []

    async def tai_khoan(*_):
        return SimpleNamespace(account_number="1", usdt_config={})

    async def tao(_session, *, order, **_):
        da_tao.append(order.id)
        return SimpleNamespace(
            expected_usdt_e4=25_000, expected_vnd=order.total_vnd, usdt_rate_vnd=26_000,
            payment_code="X", expires_at=datetime.now(UTC),
        )

    monkeypatch.setattr(handlers, "ready_usdt_account", tai_khoan)
    monkeypatch.setattr(handlers, "ready_methods", lambda _: ["pay"])
    monkeypatch.setattr(handlers, "order_attempt", tao)
    monkeypatch.setattr(handlers, "qr_text", lambda *_: "x")
    target = FakeCallback("x").message

    async def answer_photo(photo, caption, reply_markup=None):
        target.sent.append((caption, reply_markup))

    target.answer_photo = answer_photo
    pay = FakeCallback("payment_method:usdt")
    pay.message = target
    await handlers.checkout(pay, State({
        "purchase_product_id": str(shop["product"]), "purchase_quantity": 1,
    }))
    order = await don(shop)
    assert da_tao == [order.id] and pay.alerts == [None]
    assert "60.000đ" in target.sent[0][0]
    assert len(await tin(shop)) == 1  # tạo đơn rồi mở mã USDT: một tin


async def test_vi_bot_khong_bi_tru_va_moi_lien_he(shop):
    await het_vi(shop)
    pay = await bam(shop, "wallet")
    assert await balance_of(shop["maker"], shop["user"]) == 300_000
    assert await don(shop) is None
    text, keyboard = pay.message.sent[0]
    assert "vẫn còn nguyên" in text and "@example" in text
    assert not any(cam in text.lower() for cam in CAM)
    assert nut({"reply_markup": keyboard}) == ["https://t.me/example"]
    (nhac,) = await tin(shop)
    for phan in ("số dư bot", "chưa bị trừ", "@daily", "ID 77", "ChatGPT Plus × 1", "50.000đ"):
        assert phan in nhac.message
    await bam(shop, "wallet")
    assert len(await tin(shop)) == 1  # cùng khách, cùng món: không nhắn lại


async def test_het_hang_that_van_chan(shop):
    await ba_nguon(shop["maker"], shop["product"], a=(0, 0), b=(0, 0), c=(0, 0))
    shop["can_vi"](**{A: 0, B: 0, C: 0})
    pay = await bam(shop, "bank")
    assert "hết hàng" in pay.alerts[0] and await don(shop) is None


async def test_mac_dinh_van_chan_nhu_cu(shop):
    """API đại lý và CTV mua ở shop chính không bật allow_short."""
    await het_vi(shop)
    async with shop["maker"]() as s:
        with pytest.raises(SupplierFundsError):
            await create_pending_order(s, user_id=shop["user"], product_id=shop["product"])


# --- tiền về ----------------------------------------------------------------------------------


async def test_tien_ve_van_thieu_thi_cong_so_du_dung_mot_lan(shop):
    state = await het_vi(shop)
    await bam(shop, "bank")
    order = await chuyen_khoan(shop)
    await jobs.process_supplier_orders()
    await chuyen_khoan(shop)  # ngân hàng gửi lại đúng giao dịch đó
    await jobs.process_supplier_orders()
    async with shop["maker"]() as s:
        job = await s.scalar(select(SupplierOrder))
        assert (await s.get(Order, order.id)).status == OrderStatus.PAID_OUT_OF_STOCK
        assert job.status == SupplierOrderStatus.OUT_OF_STOCK
        assert (await revenue_summary(s))["daily"][0]["revenue_vnd"] == 0
    await jobs.process_job(job.id)
    assert state["mua"] == []
    assert await balance_of(shop["maker"], shop["user"]) == 360_000
    (dong,) = await so_cai(shop, order.id)
    assert dong.amount_vnd == 60_000 and dong.balance_after_vnd == 360_000
    assert not any(cam in dong.reason.lower() for cam in (*CAM, "hết hàng")) and order.order_code in dong.reason

    (gui,) = shop["gui"]
    assert gui["text"] == (
        f"✅ Shop đã nhận <b>60.000đ</b> cho đơn <b>{order.order_code}</b> và cộng vào số dư của "
        "bạn. Bạn nhắn @example để shop giao hàng cho bạn nhé."
    )
    assert nut(gui) == ["https://t.me/example"]

    bao = [n for n in await tin(shop, "supplier_funds", "order") if order.order_code in n.message]
    assert len(bao) == 1 and bao[0].severity == "ERROR"
    for phan in ("60.000đ", "đã cộng đủ vào số dư", "@daily", "ID 77", "ChatGPT Plus × 1",
                 "còn 0đ", "cần 50.000đ", "thiếu 50.000đ"):
        assert phan in bao[0].message, phan
    assert "chưa bị trừ tiền" not in bao[0].message


async def test_nap_kip_thi_mua_va_giao_nhu_thuong(shop):
    state = await het_vi(shop)
    await bam(shop, "bank")
    state["vi"][A] = DU  # chủ shop nạp trước khi tiền khách về; số đã lưu vẫn là 0
    order = await chuyen_khoan(shop)
    await jobs.process_supplier_orders()
    assert state["mua"] == [A] and await so_cai(shop, order.id) == []
    assert await balance_of(shop["maker"], shop["user"]) == 300_000


async def test_nguon_khac_du_tien_thi_tu_chuyen(shop):
    """Lúc đặt ví nào cũng cạn; lúc tiền về chỉ B đủ, giá không cao hơn khách đã trả."""
    state = await het_vi(shop)
    await bam(shop, "bank")
    async with shop["maker"]() as s:
        await s.execute(update(Order).values(total_vnd=65_000))
        from app.models.order import OrderItem
        await s.execute(update(OrderItem).values(unit_price_vnd=65_000))
        await s.commit()
    state["vi"][B] = DU
    async with shop["maker"]() as s:
        await s.execute(update(PaymentAttempt).values(expected_vnd=65_000))
        await s.commit()
    await chuyen_khoan(shop)
    await jobs.process_supplier_orders()
    assert state["mua"] == [B]


@pytest.mark.parametrize("ma", [402, 400])
async def test_so_da_luu_cu_nguon_tu_choi_luc_mua(shop, monkeypatch, ma):
    """Số đã lưu tưởng đủ, tới lúc mua nguồn mới từ chối (402, hoặc 400 không rõ lý do)."""
    from app.services.supplier_api import SupplierAPIError

    await link(shop["maker"], shop["product"], [(A, 50_000, 5, DU)])
    async with shop["maker"]() as s:
        await s.execute(update(SupplierConnection).values(api_key_encrypted=encrypt_secret("k")))
        await s.commit()
    shop["can_vi"](**{A: 20_000})
    goc = jobs.supplier_client

    def tu_choi(code, *a):
        nguon = goc(code, *a)

        async def create_order(*_, **__):
            raise SupplierAPIError("từ chối", ma)

        nguon.create_order = create_order
        return nguon

    monkeypatch.setattr(jobs, "supplier_client", tu_choi)
    await bam(shop, "bank")
    order = await chuyen_khoan(shop)
    await jobs.process_supplier_orders()
    assert await balance_of(shop["maker"], shop["user"]) == 360_000
    assert len(await so_cai(shop, order.id)) == 1
    assert "cộng vào số dư của bạn" in shop["gui"][0]["text"]
    (bao,) = await tin(shop)
    assert "còn 20.000đ" in bao.message and "thiếu 30.000đ" in bao.message


async def test_loi_400_ma_vi_du(shop, monkeypatch):
    from app.services.supplier_api import SupplierAPIError

    await ba_nguon(shop["maker"], shop["product"], b=(0, DU), c=(0, DU))
    shop["can_vi"]()
    goc = jobs.supplier_client

    def tu_choi(code, *a):
        nguon = goc(code, *a)

        async def create_order(*_, **__):
            raise SupplierAPIError("từ chối", 400)

        nguon.create_order = create_order
        return nguon

    monkeypatch.setattr(jobs, "supplier_client", tu_choi)
    await bam(shop, "bank")
    await chuyen_khoan(shop)
    await jobs.process_supplier_orders()
    assert "sự cố" in shop["gui"][0]["text"] and await tin(shop) == []


async def test_tra_bang_so_du_ma_vi_nguon_can_ngay_sau_do(shop):
    """Kiểm lúc bấm còn đủ, tới lúc mua thì cạn: trả lại đủ, tổng số dư như chưa mua."""
    await ba_nguon(shop["maker"], shop["product"])
    shop["can_vi"](**{A: 0, B: 0, C: 0})
    await bam(shop, "wallet")
    assert await balance_of(shop["maker"], shop["user"]) == 240_000
    async with shop["maker"]() as s:
        await s.execute(update(SupplierConnection).values(balance_vnd=0))
        await s.commit()
    await jobs.process_supplier_orders()
    assert await balance_of(shop["maker"], shop["user"]) == 300_000
    order = await don(shop)
    assert [x.amount_vnd for x in await so_cai(shop, order.id)] == [-60_000, 60_000]
    text = shop["gui"][0]["text"]
    assert text == (
        f"⚠️ Đơn <b>{order.order_code}</b> cần shop hỗ trợ trực tiếp nên bot đã trả lại đủ "
        "<b>60.000đ</b> vào số dư của bạn. Bạn nhắn @example để shop giao hàng cho bạn nhé."
    )
    (bao,) = await tin(shop)
    assert "số dư bot" in bao.message and "trả lại đủ" in bao.message


async def test_khach_tieng_anh_va_chua_co_nick_ho_tro(shop):
    await het_vi(shop)
    async with shop["maker"]() as s:
        await s.execute(update(User).values(language_code="en"))
        await s.execute(update(BotConfiguration).values(support_username=""))
        await s.commit()
    await bam(shop, "bank")
    await chuyen_khoan(shop)
    await jobs.process_supplier_orders()
    (gui,) = shop["gui"]
    assert "added it to your balance" in gui["text"] and "the shop admin" in gui["text"]
    assert gui["reply_markup"] is None


async def test_hai_don_hai_tin_admin(shop):
    await het_vi(shop)
    for i in (1, 2):
        await bam(shop, "bank", quantity=i)
        await chuyen_khoan(shop, tx=f"FT{i}")
    await jobs.process_supplier_orders()
    assert len([n for n in await tin(shop) if "đã cộng đủ" in n.message]) == 2


async def test_bao_admin_loi_thi_tien_van_ve_khach(shop, monkeypatch):
    from app.services import supplier_funds

    await het_vi(shop)
    await bam(shop, "bank")

    async def hong(*_, **__):
        raise RuntimeError("lỗi")

    monkeypatch.setattr(supplier_funds, "alert_supplier_short", hong)
    order = await chuyen_khoan(shop)
    await jobs.process_supplier_orders()
    assert await balance_of(shop["maker"], shop["user"]) == 360_000
    (bao,) = await tin(shop, "order")
    assert order.order_code in bao.title and "đã cộng đủ vào số dư" in bao.message


async def test_don_api_da_tra_khong_doi_cach_xu_ly(shop):
    """Đơn API đã trừ ví mà ví nguồn cạn: vẫn gọi nguồn như cũ, tin cho khách như cũ."""
    await ba_nguon(shop["maker"], shop["product"])
    shop["can_vi"](**{A: 0, B: 0, C: 0})
    async with shop["maker"]() as s:
        order = await create_pending_order(s, user_id=shop["user"], product_id=shop["product"])
        order.source = OrderSource.API
        await s.commit()
    job = await tra_vi(shop["maker"], shop, order.id, order.bot_instance_id)
    async with shop["maker"]() as s:
        await s.execute(update(SupplierConnection).values(balance_vnd=0))
        await s.commit()
    await jobs.process_job(job)
    assert await balance_of(shop["maker"], shop["user"]) == 300_000
    assert "sự cố" in shop["gui"][0]["text"]


async def test_api_dai_ly_bi_tu_choi_nhu_cu(shop):
    await het_vi(shop)
    async with client(None) as c:
        r = await c.post("/api/v1/orders", headers=h(shop["raw"]),
                         json={"product_id": str(shop["product"]), "quantity": 1})
    assert r.status_code == 409 and r.json()["error"]["code"] == "temporarily_unavailable"
    assert await balance_of(shop["maker"], shop["user"]) == 300_000


# --- món giao tay có liên kết nguồn -------------------------------------------------------------


async def giao_tay(d, *, hoi=None):
    await link(d["maker"], d["product"], [(A, 50_000, 5, 0)])
    async with d["maker"]() as s:
        product = await s.get(Product, d["product"])
        product.product_type = ProductType.MANUAL_SERVICE
        product.customer_info_prompt = hoi
        await s.execute(update(SupplierConnection).values(api_key_encrypted=encrypt_secret("k")))
        await s.commit()
    return d["can_vi"](**{A: 0})


@pytest.mark.parametrize("hoi", [None, "Gửi email của bạn"])
async def test_mon_giao_tay(shop, hoi):
    await giao_tay(shop, hoi=hoi)
    await bam(shop, "bank")
    async with shop["maker"]() as s:  # nội dung khách đã nhập trước khi trả tiền
        await s.execute(update(ServiceWorkOrder).values(customer_info="ten@gmail.com MOI123"))
        await s.commit()
    order = await chuyen_khoan(shop)
    for _ in range(2):
        await order_info.request_customer_info()
        await admin_telegram.notify_paid_manual_orders()
    assert await balance_of(shop["maker"], shop["user"]) == 360_000
    assert len(await so_cai(shop, order.id)) == 1
    async with shop["maker"]() as s:
        assert (await s.get(Order, order.id)).status == OrderStatus.PAID_OUT_OF_STOCK
        assert (await s.scalar(select(ServiceWorkOrder))).status == ServiceWorkStatus.CANCELLED
    (gui,) = shop["gui"]  # không hỏi thông tin nữa
    assert "cộng vào số dư của bạn" in gui["text"] and nut(gui)
    bao = [n for n in await tin(shop, "supplier_funds", "order") if order.order_code in n.message]
    assert len(bao) == 1 and "ten@gmail.com MOI123" in bao[0].message
    assert not [n for n in await tin(shop, "order") if "Đơn giao tay" in n.title]


async def test_mon_giao_tay_nap_kip_thi_nhu_thuong(shop):
    state = await giao_tay(shop)
    await bam(shop, "bank")
    state["vi"][A] = DU
    order = await chuyen_khoan(shop)
    await order_info.request_customer_info()
    await admin_telegram.notify_paid_manual_orders()
    assert await so_cai(shop, order.id) == []
    assert [n for n in await tin(shop, "order") if "Đơn giao tay" in n.title]


async def test_da_hoi_thong_tin_thi_khong_hoan_nua(shop):
    """Khách đã được hỏi email: admin đang làm đơn đó, bot không tự trả tiền."""
    state = await giao_tay(shop, hoi="Gửi email của bạn")
    await bam(shop, "bank")
    state["vi"][A] = DU
    order = await chuyen_khoan(shop)
    await order_info.request_customer_info()
    state["vi"][A] = 0
    async with shop["maker"]() as s:
        await s.execute(update(SupplierConnection).values(balance_vnd=0))
        await s.commit()
    await admin_telegram.notify_paid_manual_orders()
    assert await so_cai(shop, order.id) == []


async def test_gia_doi_hoac_khoa_van_bao_nhu_cu(shop):
    """allow_short chỉ bỏ qua đúng lỗi ví nguồn, không bỏ qua các lỗi khác."""
    await het_vi(shop)
    async with shop["maker"]() as s:
        with pytest.raises(OrderError, match="tối đa 5"):
            await create_pending_order(
                s, user_id=shop["user"], product_id=shop["product"], quantity=6, allow_short=True
            )
        assert await s.scalar(select(func.count(Order.id))) == 0
