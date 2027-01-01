"""Ô tiền có dấu chấm: tien.js chỉ đổi phần hiện, ô gốc vẫn là ô số có name.

Run: pytest tests/test_o_tien_dau_cham.py
"""

import re

from app.web.moi.core import HERE

MONEY = {"price_vnd", "cost_price_vnd", "cost_vnd", "markup_vnd", "bulk_price_vnd", "amount_vnd", "usdt_rate_vnd", "nguong",
         "lai_nguon"}


def test_moi_o_tien_deu_gan_data_tien():
    seen = set()
    for path in (HERE / "templates").glob("*.html"):
        for tag in re.findall(r"<input\b[^>]*>", path.read_text(encoding="utf-8")):
            name = re.search(r'\bname="(\w+)"', tag)
            name = name and name.group(1)
            if 'name="lai_nguon_{{' in tag:  # lãi riêng từng nguồn: tên ô kèm mã nguồn
                name = "lai_nguon"
            if name in MONEY and 'type="hidden"' not in tag:
                assert "data-tien" in tag, (path.name, name)
                assert name == "nguong" or 'type="number"' in tag  # JS không chạy vẫn gửi số đúng
                seen.add(name)
            else:
                assert "data-tien" not in tag, (path.name, name)
    assert seen == MONEY


def test_trang_nap_tien_js():
    assert "/tep/tien.js?v=" in (HERE / "templates/base.html").read_text(encoding="utf-8")


def test_cong_tru_vi_nhan_so_le():
    html = (HERE / "templates/khach_chi_tiet.html").read_text(encoding="utf-8")
    tag = re.search(r'<input\b[^>]*id="vi-tien"[^>]*>', html).group(0)
    assert "step=" not in tag  # đối soát có số lẻ như 2.140đ
