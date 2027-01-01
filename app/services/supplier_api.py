"""Kiểu dữ liệu chung cho mọi client nguồn hàng."""

from dataclasses import dataclass


class SupplierAPIError(ValueError):
    def __init__(
        self, message: str, status_code: int | None = None, price_changed: bool = False
    ):
        super().__init__(message)
        self.status_code = status_code
        self.price_changed = price_changed  # từ chối vì giá đã tăng: giá đã đồng bộ không còn đúng


@dataclass(frozen=True)
class RemoteProduct:
    product_id: int | str
    name: str
    price_vnd: int
    stock: int
    description: str = ""  # chỉ vài nguồn có gửi


@dataclass(frozen=True)
class RemoteOrder:
    code: str
    accounts: list[str]
    total_vnd: int
    status: str
