"""Dịch tiếng Việt sang tiếng Anh cho nút "Dịch tự động" ở web quản trị."""

import httpx

from app.services.catalog_icons import PREMIUM_TAG

# shortcut: endpoint miễn phí không chính thức của Google Dịch (không cần khoá, có thể bị giới
# hạn hoặc đổi); nếu hay lỗi thì chuyển sang Google Cloud Translation hoặc DeepL có khoá API.
URL = "https://translate.googleapis.com/translate_a/single"


class TranslateError(Exception):
    pass


async def _part(client: httpx.AsyncClient, text: str, source: str, target: str) -> str:
    if not text.strip():
        return text
    response = await client.post(
        URL, params={"client": "gtx", "sl": source, "tl": target, "dt": "t"}, data={"q": text}
    )
    response.raise_for_status()
    out = "".join(row[0] for row in response.json()[0] if row and row[0])
    # Google bỏ khoảng trắng đầu/cuối: giữ lại để emoji Premium kề chữ không dính nhau
    lead, tail = text[: len(text) - len(text.lstrip())], text[len(text.rstrip()):]
    return lead + out.strip() + tail


async def translate(text: str, source: str = "vi", target: str = "en") -> str:
    """Dịch phần chữ, giữ nguyên thẻ emoji Premium <tg-emoji …>…</tg-emoji>."""
    pieces, last = [], 0
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            for match in PREMIUM_TAG.finditer(text):
                pieces.append(await _part(client, text[last:match.start()], source, target))
                pieces.append(match[0])
                last = match.end()
            pieces.append(await _part(client, text[last:], source, target))
    except (httpx.HTTPError, ValueError, LookupError, TypeError) as exc:
        raise TranslateError("Chưa dịch được lúc này, thử lại hoặc tự gõ bản tiếng Anh") from exc
    return "".join(pieces)
