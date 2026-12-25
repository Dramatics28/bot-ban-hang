import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.audit import AuditLog
from app.models.organization import AdminAccount, AdminRole, Partner, PartnerStatus

SESSION_SECONDS = 30 * 24 * 60 * 60  # 30 ngày không dùng thì hết phiên; mỗi lần dùng tự gia hạn
# dù dùng liên tục, 90 ngày sau lần đăng nhập phải đăng nhập lại
SESSION_MAX_SECONDS = 90 * 24 * 60 * 60
LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_MAX_PER_IP = 5  # sai 5 lần / 15 phút từ một IP thì khoá IP đó
# sai 20 lần / 15 phút vào một tên đăng nhập (đổi IP liên tục) thì khoá tên đó
LOGIN_MAX_PER_USER = 20


@dataclass(frozen=True)
class SessionIdentity:
    role: AdminRole
    username: str
    account_id: uuid.UUID | None = None
    auth_version: int | None = None
    issued_at: int | None = None  # lúc đăng nhập (giây); giữ nguyên qua các lần gia hạn


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.urlsafe_b64encode(salt).decode() + "$" + derived.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, salt_text, expected = stored.split("$", 2)
        if algorithm != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode())
        actual = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def create_session_token(identity: SessionIdentity) -> str:
    now = int(datetime.now(UTC).timestamp())
    issued_at = identity.issued_at or now
    payload = {
        "role": identity.role.value,
        "username": identity.username,
        "account_id": str(identity.account_id) if identity.account_id else None,
        "auth_version": identity.auth_version,
        "issued_at": issued_at,
        "expires": min(now + SESSION_SECONDS, issued_at + SESSION_MAX_SECONDS),
    }
    encoded = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )
    signature = hmac.new(
        get_settings().app_secret.encode(), encoded.encode(), hashlib.sha256
    ).hexdigest()
    return f"{encoded}.{signature}"


def read_session_token(token: str) -> SessionIdentity | None:
    try:
        encoded, signature = token.split(".", 1)
        expected = hmac.new(
            get_settings().app_secret.encode(), encoded.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        padding = "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded + padding))
        if int(payload["expires"]) < int(datetime.now(UTC).timestamp()):
            return None
        account_id = uuid.UUID(payload["account_id"]) if payload.get("account_id") else None
        return SessionIdentity(
            role=AdminRole(payload["role"]),
            username=str(payload["username"]),
            account_id=account_id,
            auth_version=(
                int(payload["auth_version"]) if payload.get("auth_version") is not None else None
            ),
            issued_at=int(payload["issued_at"]) if payload.get("issued_at") else None,
        )
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


async def authenticate(session, username: str, password: str) -> SessionIdentity | None:
    """Chủ cửa hàng (tài khoản trong .env) hoặc tài khoản CTV/nhân viên đang hoạt động.

    scrypt tốn ~50 ms CPU nên chạy ngoài event loop, không làm đứng các trang khác.
    """
    settings = get_settings()
    normalized_username = username.strip().lower()
    valid_username = secrets.compare_digest(normalized_username, settings.admin_username.lower())
    valid_password = secrets.compare_digest(password, settings.admin_password)
    if valid_username and valid_password:
        return SessionIdentity(role=AdminRole.OWNER, username=settings.admin_username)
    account = await session.scalar(
        select(AdminAccount).where(AdminAccount.username == normalized_username)
    )
    if (
        account is None
        or not account.is_active
        or account.role not in {AdminRole.PARTNER, AdminRole.STAFF}
        or not await asyncio.to_thread(verify_password, password, account.password_hash)
    ):
        return None
    if account.role == AdminRole.PARTNER:
        partner = await session.get(Partner, account.partner_id) if account.partner_id else None
        if partner is None or partner.status != PartnerStatus.ACTIVE:
            return None
    if account.role == AdminRole.STAFF and account.partner_id is not None:
        return None
    account.last_login_at = datetime.now(UTC)
    await session.commit()
    return SessionIdentity(
        role=account.role,
        username=account.username,
        account_id=account.id,
        auth_version=account.auth_version if account.role == AdminRole.STAFF else None,
    )


def client_ip(request) -> str:
    # Web chạy sau Cloudflare: IP thật của người dùng nằm ở CF-Connecting-IP.
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
    return (ip or "?")[:64]


async def login_blocked(session, username: str, ip: str) -> bool:
    since = datetime.now(UTC) - LOGIN_WINDOW
    failed = select(func.count(AuditLog.id)).where(
        AuditLog.action == "LOGIN_FAILED", AuditLog.created_at >= since
    )
    by_ip = int(await session.scalar(failed.where(AuditLog.reason == ip)) or 0)
    by_user = int(
        await session.scalar(failed.where(AuditLog.actor == username.strip().lower()[:255])) or 0
    )
    return by_ip >= LOGIN_MAX_PER_IP or by_user >= LOGIN_MAX_PER_USER


async def record_login_failure(session, username: str, ip: str) -> None:
    session.add(
        AuditLog(
            actor=username.strip().lower()[:255] or "?",
            action="LOGIN_FAILED",
            entity_type="login",
            reason=ip,
            details={},
        )
    )
    await session.commit()
