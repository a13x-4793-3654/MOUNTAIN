from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import string

from cryptography.fernet import Fernet, InvalidToken

from ..config import Settings


def key_bytes(value: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}=", value):
        raise ValueError("DIRECTORY_SECRET_KEY")
    raw = base64.b64decode(value, altchars=b"-_", validate=True)
    if len(raw) != 32 or len(set(raw)) < 16:
        raise ValueError("DIRECTORY_SECRET_KEY")
    return raw


def workflow_configuration_errors(cfg: Settings) -> list[str]:
    errors = []
    try:
        root = key_bytes(cfg.directory_secret_key)
        if cfg.brew_secret_key:
            try:
                brew = base64.b64decode(cfg.brew_secret_key, altchars=b"-_", validate=True)
            except ValueError:
                brew = b""
            if hmac.compare_digest(root, brew):
                errors.append("DIRECTORY_SECRET_KEY must be independent of BREW_SECRET_KEY")
    except (ValueError, TypeError):
        errors.append("DIRECTORY_SECRET_KEY")
    for name, lower, upper in (
        ("directory_approval_ttl_seconds", 300, 604800),
        ("directory_review_ttl_seconds", 30, 300),
        ("directory_password_reveal_ttl_seconds", 60, 900),
    ):
        if not lower <= getattr(cfg, name) <= upper:
            errors.append(name.upper())
    return errors


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class DirectorySecrets:
    def __init__(self, value: str):
        root = key_bytes(value)
        self._mac = hmac.digest(root, b"mountain-directory-v2-mac", "sha256")
        encryption = hmac.digest(root, b"mountain-directory-v2-encryption", "sha256")
        self._fernet = Fernet(base64.urlsafe_b64encode(encryption))

    def digest(self, purpose: str, value) -> str:
        return hmac.new(self._mac, (purpose + "\0" + canonical_json(value)).encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def encrypt(self, purpose: str, record_id: str, value) -> bytes:
        return self._fernet.encrypt(canonical_json(
            {"purpose": purpose, "record": record_id, "value": value}).encode("utf-8"))

    def decrypt(self, purpose: str, record_id: str, value: bytes):
        try:
            body = json.loads(self._fernet.decrypt(value))
            if body["purpose"] != purpose or body["record"] != record_id:
                raise InvalidToken()
            return body["value"]
        except (ValueError, KeyError, TypeError):
            raise InvalidToken() from None


def generate_password() -> str:
    classes = (string.ascii_uppercase, string.ascii_lowercase, string.digits, "!@#$%*-_+?")
    characters = [secrets.choice(group) for group in classes]
    characters.extend(secrets.choice("".join(classes)) for _ in range(28))
    secrets.SystemRandom().shuffle(characters)
    return "".join(characters)
