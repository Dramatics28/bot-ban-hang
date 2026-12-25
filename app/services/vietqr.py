import re
from urllib.parse import urlencode


def payment_qr_url(
    *, bank_name: str, account_number: str, account_name: str, amount_vnd: int, payment_code: str
) -> str | None:
    """Build a VietQR image with the same details used to match the webhook."""
    bank_id = bank_name.strip().replace(" ", "")
    account = account_number.strip()
    if (
        not re.fullmatch(r"[A-Za-z0-9]+", bank_id)
        or not re.fullmatch(r"[A-Za-z0-9]{1,19}", account)
        or not re.fullmatch(r"[A-Za-z0-9]{1,50}", payment_code)
        or not 0 < amount_vnd <= 9_999_999_999_999
    ):
        return None
    # img.vietqr.io now redirects every .png/.jpg to SVG, which Telegram rejects as a photo;
    # SePay serves the same NAPAS VietQR payload as PNG (verified by decoding, 21/11/2026).
    query = urlencode(
        {
            "acc": account,
            "bank": bank_id,
            "amount": amount_vnd,
            "des": payment_code,
            "template": "compact",
        }
    )
    return f"https://qr.sepay.vn/img?{query}"
