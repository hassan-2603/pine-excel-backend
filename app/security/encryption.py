import base64
import hashlib
import os
from cryptography.fernet import Fernet, InvalidToken


class CredentialCipher:
    """Encrypts and decrypts broker credentials at rest using Fernet (AES-128-CBC + HMAC-SHA256)."""

    def __init__(self, key: str | None = None) -> None:
        raw_key = (key or os.getenv("CREDENTIAL_ENCRYPTION_KEY", "")).strip()
        if raw_key:
            key_bytes = raw_key.encode("utf-8")
            # Allow either a valid 44-char Fernet key or derive one deterministically via SHA-256
            try:
                self._fernet = Fernet(key_bytes)
            except Exception:
                derived = base64.urlsafe_b64encode(hashlib.sha256(key_bytes).digest())
                self._fernet = Fernet(derived)
        else:
            # Ephemeral key for local dev/test when env key is absent; production should set CREDENTIAL_ENCRYPTION_KEY
            self._fernet = Fernet(Fernet.generate_key())

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt credential; check CREDENTIAL_ENCRYPTION_KEY") from exc

    @staticmethod
    def mask(value: str, visible_tail: int = 4) -> str:
        if not value:
            return ""
        if len(value) <= visible_tail:
            return "*" * len(value)
        return ("*" * (len(value) - visible_tail)) + value[-visible_tail:]
