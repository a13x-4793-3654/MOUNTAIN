from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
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


CALLBACK_PATH = COOKIE_PATH + "/vid/callback"
# Microsoft Security Store identity verification partners, keyed by credential issuer DID:
# display name and the claim holding the photo used for Face Check (read from each manifest).
IDV_PARTNERS = {
    "did:web:www.au10tix-vid.com": ("AU10TIX", "photo"),
    "did:web:identity.1kosmos.net": ("1Kosmos", "photo"),
    "did:web:entra-global-payasyougo.us.did.idemia.io": ("IDEMIA", "portrait"),
}


def idv_partner(cfg: Settings) -> tuple[str, str]:
    """Display name and photo claim of the configured issuer; unknown issuers get generic values."""
    return IDV_PARTNERS.get(cfg.brew_vid_accepted_issuer, ("Verified ID", "photo"))


def linked_configuration_errors(cfg: Settings) -> list[str]:
    """Route C settings. Errors disable only route C, never the existing recovery routes."""
    errors = []
    groups = []
    for field in ("brew_linked_group_id", "brew_linked_identity_group_id"):
        try:
            groups.append(str(UUID(getattr(cfg, field))).casefold())
        except (ValueError, TypeError, AttributeError):
            errors.append(field.upper())
    existing = {value.casefold() for value in (cfg.brew_identity_group_id, cfg.brew_approver_group_id,
                                               cfg.entra_group_users, cfg.entra_group_admins) if value}
    if len(set(groups)) != len(groups) or existing.intersection(groups):
        errors.append("BREW_LINKED_GROUP_ID and BREW_LINKED_IDENTITY_GROUP_ID must be separate groups")
    for field in ("brew_linked_attribute_set", "brew_linked_attribute_name"):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,31}", getattr(cfg, field) or ""):
            errors.append(field.upper())
    for field in ("brew_vid_authority", "brew_vid_accepted_issuer"):
        if not re.fullmatch(r"did:(web|ion):[\x21-\x7e]{3,500}", getattr(cfg, field) or ""):
            errors.append(field.upper())
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", cfg.brew_vid_credential_type or ""):
        errors.append("BREW_VID_CREDENTIAL_TYPE")
    try:
        url = urlsplit(cfg.brew_vid_callback_url)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.path != CALLBACK_PATH or url.query or url.fragment):
            errors.append("BREW_VID_CALLBACK_URL")
        url.port
    except ValueError:
        errors.append("BREW_VID_CALLBACK_URL")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", cfg.brew_vid_callback_key or ""):
        errors.append("BREW_VID_CALLBACK_KEY")
    if not 50 <= cfg.brew_vid_face_check_threshold <= 100:
        errors.append("BREW_VID_FACE_CHECK_THRESHOLD")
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
