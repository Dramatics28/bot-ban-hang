import re
from types import SimpleNamespace

from app.services.payments import (
    PAYMENT_CODE_ALPHABET,
    _payment_code_from_description,
    new_payment_code,
)


def test_ma_moi_ngan_va_khong_co_ky_tu_de_nham():
    for _ in range(500):
        code = new_payment_code("MOI")
        assert len(code) == 9
        assert code.startswith("MOI")
        assert all(ch in PAYMENT_CODE_ALPHABET for ch in code[3:])
        assert re.fullmatch(r"[A-Z0-9]+", code)


def test_ma_cu_dai_van_khop():
    old = SimpleNamespace(payment_code="MOIA1B2C3D4E5")
    new = SimpleNamespace(payment_code="MOIK7Q2XZ")
    desc = "CK, 100200300400-00987654321-MOIA1B2C3D4E5 FT123"
    assert _payment_code_from_description(desc, [new, old]) is old


def test_ma_moi_khop_khi_vi_chen_chuoi_so_dai():
    new = SimpleNamespace(payment_code="MOIK7Q2XZ")
    desc = (
        "ACB: TK 1234567(VND) + 192,500 luc 13:28 21/12/2026. GD: CONG TY CO PHAN DICH VU "
        "DI DONG TRUC TUYEN CK, 100200300400-00987654321-moik7q2xz"
    )
    assert _payment_code_from_description(desc, [new]) is new
