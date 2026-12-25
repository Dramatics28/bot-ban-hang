import base64
import hashlib

from cryptography.fernet import Fernet

from app.core.config import get_settings


def _fernet() -> Fernet:
    secret = get_settings().app_secret.encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key)


def encrypt_secret(value: str) -> bytes:
    return _fernet().encrypt(value.encode("utf-8"))


def decrypt_secret(value: bytes) -> str:
    return _fernet().decrypt(value).decode("utf-8")


def encrypt_blob(value: bytes) -> bytes:
    return _fernet().encrypt(value)


def decrypt_blob(value: bytes) -> bytes:
    return _fernet().decrypt(value)
