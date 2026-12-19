from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.fernet import Fernet

from ..config import Settings

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
COOKIE_NAME = "__Secure-brew"
COOKIE_PATH = "/api/brew"


def configuration_errors(cfg: Settings) -> list[str]:
    errors = []
    if cfg.auth_mode != "entra":
        errors.append("AUTH_MODE")
    for field in ("entra_tenant_id", "entra_api_client_id", "brew_graph_client_id",
                  "brew_identity_group_id", "brew_approver_group_id"):
        try:
            UUID(getattr(cfg, field))
        except (ValueError, TypeError, AttributeError):
            errors.append(field.upper())
    if not cfg.brew_graph_client_secret.strip():
        errors.append("BREW_GRAPH_CLIENT_SECRET")
    if (cfg.entra_spa_client_id
            and cfg.brew_graph_client_id.casefold() == cfg.entra_spa_client_id.casefold()):
        if (not cfg.brew_allow_shared_auth_app
                or cfg.brew_graph_client_id.casefold() != cfg.entra_api_client_id.casefold()):
            errors.append(
                "Sharing the login SPA requires BREW_ALLOW_SHARED_AUTH_APP "
                "and matching ENTRA_API_CLIENT_ID"
            )
    forbidden_approver_groups = {
        value.casefold() for value in (cfg.brew_identity_group_id, cfg.entra_group_users, cfg.entra_group_admins)
        if value
    }
    if cfg.brew_approver_group_id.casefold() in forbidden_approver_groups:
        errors.append("BREW_APPROVER_GROUP_ID must be a separate Brew group")
    if not cfg.brew_mail_from.strip():
        errors.append("BREW_MAIL_FROM")
    try:
        key = base64.b64decode(cfg.brew_secret_key, altchars=b"-_", validate=True)
        if len(key) != 32 or len(set(key)) < 16:
            errors.append("BREW_SECRET_KEY")
    except (ValueError, TypeError):
        errors.append("BREW_SECRET_KEY")
    try:
        origin = urlsplit(cfg.brew_public_origin)
        if (origin.scheme != "https" or not origin.hostname or origin.username
                or origin.password or origin.path or origin.query or origin.fragment
                or any(char.isspace() for char in cfg.brew_public_origin)):
            errors.append("BREW_PUBLIC_ORIGIN")
        origin.port
    except ValueError:
        errors.append("BREW_PUBLIC_ORIGIN")
    if not 10 <= cfg.brew_tap_minutes <= 43200:
        errors.append("BREW_TAP_MINUTES")
    if bool(cfg.brew_freepbx_api_url) != bool(cfg.brew_freepbx_api_key):
        errors.append("BREW_FREEPBX_API_URL/BREW_FREEPBX_API_KEY")
    if cfg.brew_freepbx_api_url:
        try:
            pbx = urlsplit(cfg.brew_freepbx_api_url)
            if pbx.scheme != "https" or not pbx.hostname or pbx.username or pbx.password or pbx.fragment:
                errors.append("BREW_FREEPBX_API_URL")
            pbx.port
        except ValueError:
            errors.append("BREW_FREEPBX_API_URL")
    if cfg.brew_freepbx_prefix and not cfg.brew_freepbx_prefix.isascii():
        errors.append("BREW_FREEPBX_PREFIX")
    elif cfg.brew_freepbx_prefix and not cfg.brew_freepbx_prefix.isdigit():
        errors.append("BREW_FREEPBX_PREFIX")
    return errors


class Secrets:
    def __init__(self, key: str):
        root = base64.b64decode(key, altchars=b"-_", validate=True)
        self._mac_key = hmac.digest(root, b"brew-v1-hmac", "sha256")
        self._fernet = Fernet(base64.urlsafe_b64encode(hmac.digest(root, b"brew-v1-encryption", "sha256")))

    def digest(self, purpose: str, value: str) -> str:
        return hmac.new(self._mac_key, (purpose + "\0" + value).encode(), hashlib.sha256).hexdigest()

    def encrypt(self, value) -> bytes:
        return self._fernet.encrypt(json.dumps(value, ensure_ascii=False).encode())

    def decrypt(self, value: bytes):
        return json.loads(self._fernet.decrypt(value))


def session_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_upn(value: str) -> str:
    return value.strip().casefold()
