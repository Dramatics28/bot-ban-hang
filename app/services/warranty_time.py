"""Thời hạn bảo hành = số ngày + số giờ (có món chỉ bảo hành vài giờ)."""

from datetime import timedelta


def warranty_span(days: int | None, hours: int | None) -> timedelta:
    return timedelta(days=days or 0, hours=hours or 0)


def warranty_label(days: int | None, hours: int | None, language: str = "vi") -> str:
    """"2 giờ", "3 ngày", "1 ngày 12 giờ"; không bảo hành thì "0 ngày"."""
    en = language == "en"
    parts = []
    if days or not hours:
        parts.append(f"{days or 0} {'days' if en else 'ngày'}")
    if hours:
        parts.append(f"{hours} {'hours' if en else 'giờ'}")
    return " ".join(parts)
