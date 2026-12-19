from __future__ import annotations

import re
from uuid import UUID

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class MonitorError(Exception):
    """Only fixed operation codes, never provider messages, belong in logs."""

    def __init__(self, code: str, *, retry_after: int | None = None, permanent: bool = False):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.permanent = permanent


class EnabledSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EMERGENCY_MONITOR_", env_file=None, extra="ignore")
    enabled: bool = False


def guid(value: str) -> str:
    try:
        parsed = UUID(value)
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", value) or parsed.int == 0:
            raise ValueError
        return str(parsed)
    except (ValueError, TypeError, AttributeError):
        raise MonitorError("configuration_identity_invalid", permanent=True) from None


def address(value: str) -> str:
    # A single ASCII addr-spec only: no display names, lists, CRLF, or URL paths.
    if not isinstance(value, str) or len(value) > 254 or not re.fullmatch(
        r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value
    ):
        raise MonitorError("configuration_address_invalid", permanent=True)
    local, domain = value.rsplit("@", 1)
    if len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in value or "." not in domain:
        raise MonitorError("configuration_address_invalid", permanent=True)
    if any(not part or part.startswith("-") or part.endswith("-") or len(part) > 63 for part in domain.split(".")):
        raise MonitorError("configuration_address_invalid", permanent=True)
    return value


class MonitorSettings(EnabledSettings):
    environment: str = ""
    database_url: SecretStr = Field(default=SecretStr(""), repr=False)
    tenant_id: str = ""
    target_user_id: str = ""
    target_upn: str = ""
    reader_client_id: str = ""
    reader_certificate_path: str = Field(default="", repr=False)
    reader_private_key_path: str = Field(default="", repr=False)
    notifications_enabled: bool = False
    sender_client_id: str = ""
    sender_certificate_path: str = Field(default="", repr=False)
    sender_private_key_path: str = Field(default="", repr=False)
    mail_from: str = ""
    email_to: str = ""
    teams_email_to: str = ""

    def validate_reader(self) -> None:
        if self.environment != "production":
            raise MonitorError("configuration_production_required", permanent=True)
        self.tenant_id = guid(self.tenant_id)
        self.target_user_id = guid(self.target_user_id)
        self.reader_client_id = guid(self.reader_client_id)
        self.target_upn = address(self.target_upn)
        try:
            if make_url(self.database_url.get_secret_value()).get_backend_name() != "postgresql":
                raise ValueError
        except (ArgumentError, ValueError):
            raise MonitorError("configuration_database_invalid", permanent=True) from None
        if not self.reader_certificate_path or not self.reader_private_key_path:
            raise MonitorError("reader_certificate_configuration", permanent=True)

    def validate_sender(self, *, include_recipients=True) -> None:
        if not self.notifications_enabled:
            return
        self.sender_client_id = guid(self.sender_client_id)
        if self.sender_client_id == self.reader_client_id:
            raise MonitorError("sender_reader_must_differ", permanent=True)
        for value in ((self.mail_from, self.email_to, self.teams_email_to) if include_recipients else (self.mail_from,)):
            address(value)
        if include_recipients and self.email_to.casefold() == self.teams_email_to.casefold():
            raise MonitorError("sender_recipients_must_differ", permanent=True)
        if not self.sender_certificate_path or not self.sender_private_key_path:
            raise MonitorError("sender_certificate_configuration", permanent=True)
        if self.sender_private_key_path == self.reader_private_key_path:
            raise MonitorError("sender_reader_must_differ", permanent=True)
