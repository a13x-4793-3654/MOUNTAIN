from __future__ import annotations

import re

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from . import HARD_MAX_MINUTES, MIN_MINUTES
from .common import csv_guids, guid

_CONTEXT = re.compile(r"^c([1-9]|[1-9][0-9])$")


class WorkerError(Exception):
    """Fixed operation codes only; never provider messages or token text."""

    def __init__(self, code: str, *, retry_after: int | None = None, permanent: bool = False):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.permanent = permanent


class WorkerEnabled(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="JIT_WORKER_", env_file=None, extra="ignore")
    enabled: bool = False


class WorkerSettings(WorkerEnabled):
    environment: str = ""
    database_url: SecretStr = Field(default=SecretStr(""), repr=False)
    tenant_id: str = ""
    client_id: str = ""
    certificate_path: str = Field(default="", repr=False)
    private_key_path: str = Field(default="", repr=False)
    attestation_key_path: str = Field(default="", repr=False)
    api_client_id: str = ""
    spa_client_id: str = ""
    auth_context: str = "c1"
    admin_group_id: str = ""
    excluded_group_id: str = ""
    protected_user_ids: str = ""
    max_minutes: int = 480
    approval_timeout_minutes: int = 60
    step_up_max_age_seconds: int = 600
    # Reject evidence from accounts that gained a passkey/WHfB/certificate/TAP within this many hours (0 = off).
    recent_auth_hours: int = 24
    poll_seconds: int = 20

    @property
    def protected(self) -> set[str]:
        return set(csv_guids(self.protected_user_ids))

    def validate_all(self) -> None:
        if self.environment != "production":
            raise WorkerError("configuration_production_required", permanent=True)
        for name in ("tenant_id", "client_id", "api_client_id", "spa_client_id", "admin_group_id"):
            value = guid(getattr(self, name))
            if not value:
                raise WorkerError(f"configuration_{name}_invalid", permanent=True)
            setattr(self, name, value)
        if self.client_id in (self.api_client_id, self.spa_client_id):
            raise WorkerError("configuration_worker_app_must_differ", permanent=True)
        if self.excluded_group_id:
            self.excluded_group_id = guid(self.excluded_group_id) or ""
            if not self.excluded_group_id:
                raise WorkerError("configuration_excluded_group_invalid", permanent=True)
        raw = [p for p in (self.protected_user_ids or "").split(",") if p.strip()]
        if len(csv_guids(self.protected_user_ids)) != len(raw):
            raise WorkerError("configuration_protected_invalid", permanent=True)
        if not _CONTEXT.fullmatch(self.auth_context or ""):
            raise WorkerError("configuration_auth_context_invalid", permanent=True)
        if not MIN_MINUTES <= self.max_minutes <= HARD_MAX_MINUTES:
            raise WorkerError("configuration_max_minutes_invalid", permanent=True)
        if not 5 <= self.approval_timeout_minutes <= 1440 or not 60 <= self.step_up_max_age_seconds <= 3600:
            raise WorkerError("configuration_windows_invalid", permanent=True)
        if not 10 <= self.poll_seconds <= 120:
            raise WorkerError("configuration_poll_invalid", permanent=True)
        if not 0 <= self.recent_auth_hours <= 720:
            raise WorkerError("configuration_recent_auth_invalid", permanent=True)
        try:
            if make_url(self.database_url.get_secret_value()).get_backend_name() != "postgresql":
                raise ValueError
        except (ArgumentError, ValueError):
            raise WorkerError("configuration_database_invalid", permanent=True) from None
        if not (self.certificate_path and self.private_key_path and self.attestation_key_path):
            raise WorkerError("configuration_credentials_missing", permanent=True)
