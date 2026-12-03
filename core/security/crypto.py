"""AES-256-GCM 敏感密钥加解密、掩码与 HMAC-SHA256 请求验签。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class SecretBox:
    """基于 AES-256-GCM 的敏感凭证加解密器（用于 BYOK Key 与渠道 OAuth Token）。"""

    def __init__(self, master_key_b64: str) -> None:
        raw = base64.urlsafe_b64decode(master_key_b64.encode("ascii"))
        if len(raw) != 32:
            raise ValueError("MASTER_ENCRYPTION_KEY 解码后必须为 32 字节（AES-256）")
        self._aes = AESGCM(raw)

    def encrypt(self, plaintext: str, aad: bytes | None = None) -> tuple[bytes, bytes]:
        """加密明文并返回 (ciphertext, nonce)。"""
        nonce = os.urandom(12)
        ciphertext = self._aes.encrypt(nonce, plaintext.encode("utf-8"), aad)
        return ciphertext, nonce

    def decrypt(self, ciphertext: bytes, nonce: bytes, aad: bytes | None = None) -> str:
        """解密密文并返回明文字符串。"""
        plain = self._aes.decrypt(nonce, ciphertext, aad)
        return plain.decode("utf-8")


def mask_secret(secret: str) -> str:
    """生成不可逆的密钥展示掩码，如 sk-****a9f2。"""
    s = secret.strip()
    if len(s) <= 8:
        return "****"
    return f"{s[:3]}****{s[-4:]}"


def sha256_hex(value: str) -> str:
    """计算字符串 SHA-256 十六进制摘要。"""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sign_hmac_sha256(secret: str, timestamp: str, body: bytes, extra: str = "") -> str:
    """生成带时间戳的 HMAC-SHA256 签名。"""
    msg = f"{timestamp}.{extra}.".encode() + body
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_hmac_sha256(
    secret: str,
    timestamp: str,
    signature: str,
    body: bytes,
    *,
    extra: str = "",
    tolerance_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """校验时间戳窗口与常量时间 HMAC-SHA256 签名，防重放与篡改。"""
    if not secret or not timestamp or not signature:
        return False
    try:
        ts_int = int(timestamp)
    except ValueError:
        return False
    current = int(time.time()) if now_ts is None else now_ts
    if abs(current - ts_int) > tolerance_seconds:
        return False
    expected = sign_hmac_sha256(secret, timestamp, body, extra=extra)
    return hmac.compare_digest(expected, signature.strip().lower())
