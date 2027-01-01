"""So sánh giá: đoán món cùng loại giữa sản phẩm của shop và hàng của các nguồn API theo tên.

Theo mockup-2026-12-05/ghep_gia.py: cùng thương hiệu + cùng thời hạn + cùng dung lượng (2b, 5b…)
+ ít nhất 1/3 số từ giống nhau. Đây chỉ là đoán: trang So sánh giá ghi "ghép theo tên" để người
dùng bấm Đúng món / Không phải.
"""

import re
import unicodedata

STOP = set("bh bhf kbh fw nw full acc cap tai khoan va 1 the la cho mail new khong can add".split())
# chữ phân biệt loại gói: chỉ một bên có thì không phải cùng món ("Capcut Team" ≠ "Capcut 1 tháng")
KIND = set(
    "team family canhan personal slot pro plus premium business edu student basic standard ultra"
    " max".split()
)
MIN_SCORE = 0.34


def nz(text: str) -> str:
    text = text.lower().replace("đ", "d")
    text = unicodedata.normalize("NFD", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = re.sub(r"(\d+)\s*ty\b", r"\1b", text)
    return text.replace("chat gpt", "chatgpt").replace("microsft", "microsoft")


def duration_days(text: str) -> int | None:
    text = nz(text)
    if m := re.search(r"(\d+)\s*(nam|year|y)\b", text):
        return int(m[1]) * 365
    if m := re.search(r"(\d+)\s*(thang|m)\b", text) or re.search(r"\b(\d+)m\(", text):
        return int(m[1]) * 30
    if m := re.search(r"(\d+)\s*(ngay|d|day)\b", text) or re.search(r"(\d+)d\(", text):
        n = int(m[1])
        return 30 if 25 <= n <= 31 else n
    return None


def capacity(text: str) -> set[str]:
    return set(re.findall(r"\b\d+b\b", nz(text)))


def words(text: str) -> list[str]:
    plain = re.sub(r"\b\d+\s*(thang|nam|ngay|m|d)\b", " ", nz(text))
    plain = re.sub(r"\bca nhan\b", "canhan", re.sub(r"\bgia dinh\b", "family", plain))
    return [
        t
        for t in re.findall(r"[a-z0-9]+", plain)
        if t not in STOP and not re.fullmatch(r"bh\d+[dh]?|w\d+d|\d+", t)
    ]


def brand(category_name: str, product_name: str) -> str | None:
    """Thương hiệu = từ đầu tên danh mục (Capcut, Chat GPT…) nếu tên sản phẩm có từ đó,
    không thì từ có nghĩa đầu tiên của tên sản phẩm (danh mục chung như "Ngoài trang chủ")."""
    head = nz(category_name).split()
    if head and len(head[0]) >= 3 and head[0] in nz(product_name):
        return head[0]
    return next((t for t in words(product_name) if len(t) >= 3 and not t.isdigit()), None)


def score(product_name: str, item_name: str, mark: str | None) -> float:
    """0 = không cùng loại. mark: thương hiệu bắt buộc có trong tên món."""
    if not mark or mark not in nz(item_name):
        return 0
    if duration_days(item_name) != duration_days(product_name):
        return 0
    if capacity(item_name) != capacity(product_name):
        return 0
    a, b = set(words(product_name)), set(words(item_name))
    if (a ^ b) & KIND:
        return 0
    return len(a & b) / max(1, len(a | b))


def best_guess(category_name: str, product_name: str, items: list[dict]) -> dict | None:
    """items: hàng của một nguồn ({id, name, price, stock}). Trả món giống nhất đạt ngưỡng."""
    mark = brand(category_name, product_name)
    best, best_score = None, MIN_SCORE
    for item in items:
        s = score(product_name, str(item.get("name") or ""), mark)
        if s >= best_score and (best is None or s > best_score):
            best, best_score = item, s
    return best
