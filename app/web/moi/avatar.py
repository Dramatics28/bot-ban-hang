"""Ảnh đại diện của từng tài khoản trên web mới (ô tròn góc trên bên phải).

Server không có thư viện xử lý ảnh (không thêm phụ thuộc mới): trình duyệt cắt vuông giữa ảnh và
thu về 256px trước khi gửi (moi.js), server chỉ nhận JPG/PNG/WebP thật (đọc phần đầu file lấy kích
thước, không tin đuôi file), tối đa 2 MB.
Ảnh nằm trong bảng admin_ui_prefs, ở một dòng riêng khoá "@anh:<băm tên>" (không cần migration,
sao lưu cùng file dữ liệu, trang thường không phải đọc ảnh). prefs của tài khoản chỉ giữ "anh" =
mốc thời gian, để biết có ảnh và làm mới bộ đệm trình duyệt.
"""

import base64
import hashlib
import struct
import time
from typing import Annotated

from fastapi import File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from app.models.organization import AdminUiPref
from app.web.moi import router
from app.web.moi.core import Checked, Owner, P
from app.web.moi.pages import Session, go, safe_next
from app.web.moi.sources import with_msg

MAX_BYTES = 2 * 1024 * 1024
MAX_SIDE = 8192
# mã SOF của JPEG (khung chứa kích thước ảnh); C4/C8/CC là mã khác
JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def image_size(data: bytes) -> tuple[str, int, int] | None:
    """(kiểu, rộng, cao) đọc từ phần đầu file; None khi không phải JPG/PNG/WebP hợp lệ."""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
            width, height = struct.unpack(">II", data[16:24])
            return "image/png", width, height
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
                width, height = struct.unpack("<HH", data[26:30])
                return "image/webp", width & 0x3FFF, height & 0x3FFF
            if kind == b"VP8L" and data[20] == 0x2F:
                bits = int.from_bytes(data[21:25], "little")
                return "image/webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if kind == b"VP8X":
                width = int.from_bytes(data[24:27], "little") + 1
                return "image/webp", width, int.from_bytes(data[27:30], "little") + 1
            return None
        if data.startswith(b"\xff\xd8\xff"):
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    return None
                marker = data[i + 1]
                if marker == 0xFF:  # byte đệm
                    i += 1
                elif marker == 0x01 or 0xD0 <= marker <= 0xD8:  # mã không có độ dài
                    i += 2
                elif marker in JPEG_SOF:
                    height, width = struct.unpack(">HH", data[i + 5 : i + 9])
                    return "image/jpeg", width, height
                else:
                    i += 2 + int.from_bytes(data[i + 2 : i + 4], "big")
    except (struct.error, IndexError):
        return None
    return None


def blob_key(username: str) -> str:
    return "@anh:" + hashlib.sha256(username.encode()).hexdigest()[:40]


async def read_avatar(upload: UploadFile | None) -> tuple[bytes, str]:
    data = await upload.read(MAX_BYTES + 1) if upload is not None and upload.filename else b""
    if not data:
        raise HTTPException(400, "Chưa chọn ảnh")
    if len(data) > MAX_BYTES:
        raise HTTPException(400, "Ảnh đại diện tối đa 2 MB")
    found = image_size(data)
    if found is None or not (0 < found[1] <= MAX_SIDE and 0 < found[2] <= MAX_SIDE):
        raise HTTPException(400, "Chỉ nhận ảnh JPG, PNG hoặc WebP")
    return data, found[0]


@router.post("/anh-dai-dien")
async def save_avatar(
    identity: Checked,
    session: Session,
    anh: Annotated[UploadFile | None, File()] = None,
    xoa: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = P,
):
    back = safe_next(next)
    try:
        picture = None if xoa else await read_avatar(anh)
    except HTTPException as exc:
        return go(with_msg(back, "loi", exc.detail))
    row = await session.get(AdminUiPref, identity.username)
    blob = await session.get(AdminUiPref, blob_key(identity.username))
    prefs = {k: v for k, v in (row.prefs if row else {}).items() if k != "anh"}
    if picture:
        data, mime = picture
        stored = {"mime": mime, "data": base64.b64encode(data).decode()}
        if blob is None:
            session.add(AdminUiPref(username=blob_key(identity.username), prefs=stored))
        else:
            blob.prefs = stored
        prefs["anh"] = int(time.time())
    elif blob is not None:
        await session.delete(blob)
    if row is None:
        session.add(AdminUiPref(username=identity.username, prefs=prefs))
    else:
        row.prefs = prefs  # gán dict mới: cột JSON không tự theo dõi sửa tại chỗ
    await session.commit()
    return go(with_msg(back, "ok", "Đã đổi ảnh đại diện" if picture else "Đã xoá ảnh đại diện"))


@router.get("/anh-dai-dien")
async def avatar(identity: Owner, session: Session):
    blob = await session.get(AdminUiPref, blob_key(identity.username))
    if blob is None or not blob.prefs.get("data"):
        raise HTTPException(404, "Chưa có ảnh đại diện")
    return Response(
        base64.b64decode(blob.prefs["data"]),
        media_type=blob.prefs.get("mime", "image/jpeg"),
        headers={
            "Cache-Control": "private, max-age=31536000",  # địa chỉ đổi theo ?v= mỗi lần đổi ảnh
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'",
        },
    )
