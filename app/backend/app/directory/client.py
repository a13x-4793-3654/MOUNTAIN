from __future__ import annotations

import json
from pathlib import Path
import ssl
from typing import TypeVar
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ValidationError

from ..config import Settings
from ..request_budget import BudgetExceeded, ResponseTooLarge, budget_scope
from .native import NativeOperationPage
from .schemas import AttributePreview, Operation, OperationPage, UserDetail

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
Result = TypeVar("Result", bound=BaseModel)
PASSWORD_ATTRIBUTES = {
    "unicodepwd", "userpassword", "dbcspwd", "ntpwdhistory", "lmpwdhistory",
    "supplementalcredentials", "msds-managedpassword",
}
OPERATION_MESSAGES = {
    "pending": "処理中です。同じ更新を再送せず、操作履歴で状態を確認してください。",
    "succeeded": "接続先 DC が変更を受け付けました。他の DC への複製・Entra ID への同期の完了を意味しません。",
    "failed": "変更は完了しませんでした。AD の権限・入力制約と操作履歴を確認してください。",
    "unknown": "処理結果が未確定です。再送せず、操作 ID と AD の状態を確認してください。",
}
SAFE_ERROR_CODES = {
    "version_conflict": 409,
    "dc_changed": 409,
    "dc_identity_changed": 409,
    "snapshot_expired": 409,
    "snapshot_invalid": 409,
    "operation_id_conflict": 409,
    "submission_id_conflict": 409,
    "cursor_expired": 409,
    "cursor_consumed": 409,
    "cursor_in_use": 409,
    "search_projection_changed": 409,
    "attribute_not_writable": 403,
    "unknown_or_inapplicable_attribute": 403,
    "security_descriptor_rights": 403,
    "destination_out_of_scope": 403,
    "user_out_of_scope": 403,
    "unknown_rdn_schema": 403,
    "invalid_request": 422,
    "unsupported_partial_sd_attribute": 422,
    "request_too_large": 413,
    "directory_result_too_large": 413,
    "not_found": 404,
    "search_capacity_exceeded": 503,
    "search_session_lost": 503,
    "no_healthy_domain_controller": 503,
    "failover_budget_exceeded": 503,
    "service_capacity_exceeded": 503,
    "directory_authentication_failed": 503,
    "directory_access_denied": 403,
    "approval_required": 403,
    "approval_context_invalid": 403,
    "preview_unreadable_attribute": 403,
    "subject_mismatch": 403,
    "password_change_not_permitted": 403,
    "password_change_rights_unavailable": 403,
    "password_reset_not_permitted": 403,
    "ambiguous_subject": 409,
    "invalid_directory_sid": 503,
    "self_binding_mismatch": 403,
    "invalid_subject_sid": 422,
    "password_change_denied": 403,
    "password_policy": 422,
    "password_change_failed": 403,
}


class AgentError(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)


def read_only_request(method: str, path: str) -> bool:
    return method == "GET" or (method == "POST" and path.endswith("/preview-attributes"))


def connector_error(response: httpx.Response) -> AgentError:
    status = response.status_code
    if status not in (400, 403, 404, 409, 413, 422):
        status = 503
    data = bytearray()
    for chunk in response.iter_bytes():
        if len(data) + len(chunk) > 8192:
            return AgentError(status, "connector_rejected")
        data.extend(chunk)
    try:
        envelope = json.loads(data)
        error = envelope.get("error") if isinstance(envelope, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
    except ValueError:
        code = None
    if isinstance(code, str):
        if code in ("client_certificate_required", "client_certificate_denied", "actor_id_required"):
            return AgentError(503, "connector_authentication")
        if SAFE_ERROR_CODES.get(code) == response.status_code:
            return AgentError(status, code)
    return AgentError(status, "connector_rejected")


def valid_https_origin(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(
            url.scheme == "https" and url.hostname and url.port != 0
            and not url.username and not url.password and not url.query and not url.fragment
            and not url.path and value == f"https://{url.netloc}"
            and not any(character.isspace() for character in value)
        )
    except ValueError:
        return False


def configuration_errors(cfg: Settings) -> list[str]:
    errors = []
    if cfg.auth_mode != "entra":
        errors.append("AUTH_MODE")
    if not valid_https_origin(cfg.directory_public_origin):
        errors.append("DIRECTORY_PUBLIC_ORIGIN")
    if not valid_https_origin(cfg.directory_agent_url.rstrip("/")):
        errors.append("DIRECTORY_AGENT_URL")
    if not 5 <= cfg.directory_agent_timeout_seconds <= 120:
        errors.append("DIRECTORY_AGENT_TIMEOUT_SECONDS")
    for field in ("directory_agent_ca_file", "directory_agent_client_cert_file", "directory_agent_client_key_file"):
        value = getattr(cfg, field)
        if not value or not Path(value).is_absolute() or not Path(value).is_file():
            errors.append(field.upper())
    return errors


def sanitize_result(result: Result) -> Result:
    operations = ([result] if isinstance(result, Operation) else
                  result.items if isinstance(result, (OperationPage, NativeOperationPage)) else [])
    for operation in operations:
        if operation.status == "failed" and operation.code == "write_not_submitted":
            operation.message = "接続先 DC の変更などにより、AD への更新要求は送信していません。再読み込みし、変更内容を再確認してください。"
            continue
        operation.message = OPERATION_MESSAGES[operation.status]
        # A connector diagnostic is not suitable for display or application logging.
        if operation.code is not None:
            operation.code = "directory_operation_" + operation.status
    detail = result.user if isinstance(result, AttributePreview) else result if isinstance(result, UserDetail) else None
    if detail is not None:
        for attribute in detail.attributes:
            if attribute.value_state == "write_only" or attribute.name.casefold() in PASSWORD_ATTRIBUTES:
                attribute.values = []
                attribute.value_state = "write_only"
    return result


class DirectoryClient:
    def __init__(self, cfg: Settings):
        if configuration_errors(cfg):
            raise AgentError(503, "configuration")
        try:
            context = ssl.create_default_context(cafile=cfg.directory_agent_ca_file)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cfg.directory_agent_client_cert_file, cfg.directory_agent_client_key_file)
        except (OSError, ssl.SSLError, ValueError):
            raise AgentError(503, "certificate_configuration") from None
        self.context = context
        self.base_url = cfg.directory_agent_url.rstrip("/") + "/v1"
        self.timeout_seconds = cfg.directory_agent_timeout_seconds

    def request(self, method: str, path: str, actor_id: str, result_type: type[Result],
                *, params: dict | None = None, body: dict | None = None) -> Result:
        actor = str(UUID(actor_id))
        read_only = read_only_request(method, path)
        with budget_scope(self.timeout_seconds) as budget:
            attempted = False
            try:
                response = budget.request(
                    method, self.base_url + path,
                    verify=self.context, trust_env=False, max_bytes=MAX_RESPONSE_BYTES,
                    headers={"X-Mountain-Actor-Id": actor, "Accept": "application/json"},
                    params=params, json=body,
                )
                attempted = True
                if response.status_code not in (200, 201):
                    raise connector_error(response)
                result = result_type.model_validate(response.json())
                budget.remaining()
            except BudgetExceeded as error:
                code = "read_budget_exhausted" if read_only else (
                    "transport_uncertain" if attempted or error.attempted else "write_not_submitted")
                raise AgentError(503, code) from None
            except httpx.TransportError:
                if read_only:
                    try:
                        budget.remaining()
                    except BudgetExceeded:
                        raise AgentError(503, "read_budget_exhausted") from None
                raise AgentError(503, "transport" if read_only else "transport_uncertain") from None
            except ResponseTooLarge:
                raise AgentError(502, "response_too_large") from None
            except (ValueError, ValidationError, httpx.DecodingError):
                raise AgentError(502, "invalid_response") from None
        return sanitize_result(result)
