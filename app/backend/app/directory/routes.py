from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from functools import lru_cache
import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import SQLAlchemyError
from pydantic import SecretStr

from ..auth import CurrentUser, _resolve_entra_user, _verify_token
from ..config import settings
from ..db import engine
from ..request_safety import SensitiveInputRoute
from ..request_budget import budget_scope
from .client import AgentError, DirectoryClient, configuration_errors
from .identity import DirectoryActor
from .native import REQUIRED_PROTOCOL_VERSION
from .schema import ensure_directory_schema
from .security import workflow_configuration_errors
from .service import DirectoryService
from .cloud import (
    CloudRecoveryRequest, CloudRecoveryResult, CloudRecoveryReveal, CloudRecoveryService,
    DelegatedRecoveryGateway,
)
from ..brew.gateway import ProviderError
from .schemas import (
    ApprovalPage, ApprovalProposal, ApprovalRequest, ApprovalReview, ApprovalState, ApproveRequest,
    ChangeOwnPassword, DirectoryAccess, DirectoryStatus, EmptyBody, Operation, OperationPage,
    OwnUser, PasswordResetResult, RejectRequest, RenameUser, ResetPassword, RevealedPassword,
    RevealPassword, UpdateAttributes, UserDetail, UserPage,
)

logger = logging.getLogger("mountain.directory")
PREFIX = "/api/directory"
MAX_REQUEST_BYTES = 2 * 1024 * 1024
LIMIT = Annotated[int, Query(ge=1, le=100)]
CURSOR = Annotated[str | None, Query(max_length=4096)]


def require_directory_actor(request: Request) -> DirectoryActor:
    if settings.auth_mode != "entra":
        raise HTTPException(503, "AD 管理には Entra ID のユーザーログインが必要です。dev モードでは操作できません。")
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise HTTPException(401, "ログインが必要です。", headers={"WWW-Authenticate": "Bearer"})
    payload = _verify_token(token)
    try:
        UUID(payload["oid"])
        tenant = UUID(payload["tid"])
        configured_tenant = UUID(settings.entra_tenant_id)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(401, "このテナントのユーザー認証が必要です。") from None
    if (tenant != configured_tenant or payload.get("idtyp") == "app"
            or not isinstance(payload.get("scp"), str)
            or "access_as_user" not in payload["scp"].split()):
        raise HTTPException(403, "同一テナントの access_as_user 権限を持つユーザートークンが必要です。")
    user = _resolve_entra_user(token, payload)
    if user.status != 0:
        raise HTTPException(403, "有効な MOUNTAIN ユーザー認証が必要です。")
    return DirectoryActor(user, str(tenant), str(UUID(payload["oid"])))


def require_directory_admin(actor: DirectoryActor = Depends(require_directory_actor)) -> DirectoryActor:
    if not actor.can_approve:
        raise HTTPException(403, "MOUNTAIN の管理者権限が必要です。")
    return actor


def require_directory_operator(actor: DirectoryActor = Depends(require_directory_actor)) -> DirectoryActor:
    if not actor.is_operator:
        raise HTTPException(403, "AD 操作担当ロールが必要です。管理者であることだけでは操作できません。")
    return actor


def require_directory_status(actor: DirectoryActor = Depends(require_directory_actor)) -> DirectoryActor:
    if not actor.is_operator and not actor.can_approve:
        raise HTTPException(403, "AD 操作担当または MOUNTAIN 管理者の権限が必要です。")
    return actor


def get_client() -> DirectoryClient:
    if not settings.directory_admin_enabled:
        raise HTTPException(503, "AD 管理機能は無効です。連携サービスの構成後に有効化してください。")
    try:
        return DirectoryClient(settings)
    except AgentError as error:
        logger.warning("Directory configuration unavailable code=%s", error.code)
        raise HTTPException(503, "AD 連携先・相互 TLS 証明書の設定を確認してください。") from None


@lru_cache(maxsize=1)
def get_history_service() -> DirectoryService:
    service = DirectoryService(engine, settings)
    try:
        service.check_history_storage()
    except SQLAlchemyError as error:
        logger.error("Directory history storage unavailable exception_type=%s", type(error).__name__)
        raise HTTPException(503, "AD 管理の保存済み履歴を利用できません。保存領域の構成を確認してください。") from None
    return service


@lru_cache(maxsize=1)
def get_service() -> DirectoryService:
    if not settings.directory_admin_enabled:
        raise HTTPException(503, "AD 管理機能は無効です。")
    if _startup_failed:
        raise HTTPException(503, "AD 管理の保存領域を初期化できません。管理者に構成の確認を依頼してください。")
    return get_history_service()


def get_cloud_service(service: DirectoryService = Depends(get_service)) -> CloudRecoveryService:
    return CloudRecoveryService(engine, settings, service)


def get_cloud_gateway(request: Request,
                      actor: DirectoryActor = Depends(require_directory_operator)) -> DelegatedRecoveryGateway:
    return DelegatedRecoveryGateway(settings, SecretStr(request.headers["Authorization"].partition(" ")[2]))


def invoke_cloud(method, *args):
    try:
        return invoke_service(method, *args)
    except ProviderError as error:
        logger.warning("Directory cloud request unavailable operation=%s", error.operation)
        raise HTTPException(503, "Entra の委任権限・操作者の管理ロール・対象グループ・接続を確認してください。再発行はせず元の操作 ID で確認してください。") from None


@contextmanager
def agent_errors(method="POST"):
    try:
        yield
    except AgentError as error:
        logger.warning("Directory connector request failed status=%s code=%s", error.status, error.code)
        messages = {
            400: "入力形式を確認してください。",
            403: "対象ユーザーまたは属性に対する AD の操作権限がありません。",
            404: "対象が見つかりません。未記録の操作 ID は、失敗や未実行の確定を意味しません。",
            409: "対象が変更済み、または操作 ID が重複しています。再読み込みして変更内容を確認してください。",
            413: "変更内容が大きすぎます。分割して操作してください。",
            422: "属性の型・値・必須項目を確認してください。",
            502: "連携サービスの応答を確認できません。更新操作は再送せず操作履歴を確認してください。",
            503: "AD 連携サービスを利用できません。更新操作は再送せず操作 ID で状態を確認してください。",
        }
        specific = {
            "unsupported_protocol": "予約の照合に対応した AD 連携サービス v3 が必要です。旧版では操作を実行しません。",
            "write_not_submitted": "この要求は処理期限内に実行を開始できず、AD への更新を送信していません。以前の要求の結果は元の操作 ID で確認してください。自動再送は行いません。",
            "read_budget_exhausted": "取得処理の共通待機期限を超えました。この取得で AD 更新は行いません。既存の更新の成否は元の操作 ID で確認してください。",
            "version_conflict": "表示後に AD ユーザーが変更されました。再読み込みし、変更内容を確認してください。",
            "dc_changed": "接続先 DC が切り替わりました。レコードを再読み込みし、変更内容を再確認してください。検索中の場合は最初から検索し直してください。",
            "dc_identity_changed": "DC の識別情報が変更されました。レコードを再読み込みし、変更内容を再確認してください。",
            "snapshot_expired": "取得したレコードの有効期限が切れました。再読み込みし、変更内容を再確認してください。",
            "snapshot_invalid": "取得時の DC・バージョン情報を確認できません。レコードを再読み込みし、変更内容を再確認してください。",
            "no_healthy_domain_controller": "使用可能な DC を確認できません。更新を再送せず、操作 ID と履歴を確認し、DC の接続・構成を管理者に確認してください。",
            "failover_budget_exceeded": "DC への接続・取得が制限時間内に完了しませんでした。更新は再送せず操作 ID と履歴を確認してください。",
            "service_capacity_exceeded": "Windows 連携サービスの同時処理・接続数が上限に達しています。更新は再送せず操作 ID と履歴を確認してください。",
            "directory_authentication_failed": "Windows 連携サービスから AD への認証に失敗しました。gMSA・Kerberos・時刻同期の構成を管理者に確認してください。",
            "directory_access_denied": "Windows 連携サービスに AD の参照・操作権限がありません。対象範囲への権限委任を管理者に確認してください。",
            "operation_id_conflict": "この操作 ID は別の要求で使用済みです。再送せず操作履歴を確認してください。",
            "unsupported_partial_sd_attribute": "この拡張セキュリティ記述子は部分変更に対応していません。全体置換の設定を確認してください。",
            "directory_result_too_large": "AD からの取得結果がサイズ上限を超えました。管理者に対象・取得範囲の確認を依頼してください。",
            "connector_authentication": "Windows 連携サービスのクライアント証明書・接続認証の構成を確認してください。",
            "cursor_expired": "検索の有効期限が切れました。最初から検索し直してください。",
            "cursor_consumed": "このページの取得位置は使用済みです。最初から検索し直してください。",
            "cursor_in_use": "同じページを取得中です。完了を待ってから操作してください。",
            "search_projection_changed": "検索条件または取得項目が変更されました。最初から検索し直してください。",
            "search_capacity_exceeded": "検索の同時実行数が上限に達しています。時間を置いて検索し直してください。",
            "search_session_lost": "DC の切替・切断または連携サービスの再起動により検索を継続できません。最初から検索し直してください。",
        }
        if method == "GET" and error.code == "invalid_request":
            specific["invalid_request"] = "検索条件または取得位置が無効です。期限切れの場合は最初から検索し直してください。"
        raise HTTPException(error.status, specific.get(error.code, messages[error.status])) from None


def invoke(client: DirectoryClient, *args, **kwargs):
    with agent_errors(args[0]):
        return client.request(*args, **kwargs)


def invoke_service(function, *args, request_method="POST", **kwargs):
    with agent_errors(request_method):
        return function(*args, **kwargs)


router = APIRouter(prefix=PREFIX, tags=["directory"], route_class=SensitiveInputRoute,
                   dependencies=[Depends(require_directory_actor)])


@router.get("/access", response_model=DirectoryAccess)
def access(actor: DirectoryActor = Depends(require_directory_actor)):
    return DirectoryAccess(enabled=settings.directory_admin_enabled,
                           can_self_service=settings.directory_admin_enabled,
                           is_operator=actor.is_operator, can_approve=actor.can_approve)


@router.get("/self", response_model=OwnUser)
def self_user(actor: DirectoryActor = Depends(require_directory_actor),
              service: DirectoryService = Depends(get_service)):
    return invoke_service(service.self_user, actor)


@router.post("/self/password", response_model=Operation)
def self_password(body: ChangeOwnPassword, actor: DirectoryActor = Depends(require_directory_actor),
                  service: DirectoryService = Depends(get_service)):
    return invoke_service(service.change_password, actor, body)


@router.get("/self/operations/{operation_id}", response_model=Operation)
def self_operation(operation_id: UUID, actor: DirectoryActor = Depends(require_directory_actor),
                   service: DirectoryService = Depends(get_service)):
    return invoke_service(service.self_operation, actor, operation_id)


@router.get("/status", response_model=DirectoryStatus)
def status(actor: DirectoryActor = Depends(require_directory_status)):
    if not settings.directory_admin_enabled:
        return DirectoryStatus(enabled=False, available=False, message="AD 管理は未有効化です。連携サービスを構成してください。")
    if _startup_failed or configuration_errors(settings) or workflow_configuration_errors(settings):
        logger.warning("Directory administration enabled but configuration is incomplete")
        raise HTTPException(503, "AD 連携先・相互 TLS 証明書・公開オリジン・専用暗号化キーの設定を確認してください。")
    result = invoke(get_client(), "GET", "/status", actor.id, DirectoryStatus)
    if result.protocol_version != REQUIRED_PROTOCOL_VERSION:
        return result.model_copy(update={"enabled": True, "available": False,
                                         "message": "AD 連携サービス v3 が必要です。旧パッケージでは更新できません。"})
    return result.model_copy(update={"enabled": True, "message": (
        ("DC への接続は縮退状態です。切替前の編集は引き継がず、データを再取得してから変更内容を確認してください。"
         if result.degraded else "AD 連携サービスに接続しています。操作は AD の委任権限・スキーマに従います。")
        if result.available else "AD 連携サービスは操作を受け付けられません。"
    )})


@router.get("/users", response_model=UserPage)
def users(q: Annotated[str, Query(max_length=100)] = "", limit: LIMIT = 50,
          cursor: CURSOR = None, actor: DirectoryActor = Depends(require_directory_operator),
          client: DirectoryClient = Depends(get_client)):
    params = {"q": q, "limit": limit}
    if cursor is not None:
        params["cursor"] = cursor
    result = invoke(client, "GET", "/users", actor.id, UserPage, params=params)
    if len(result.items) > limit:
        raise HTTPException(502, "連携サービスの一覧応答が正しくありません。")
    return result


@router.get("/users/{user_id}", response_model=UserDetail)
def user_detail(user_id: UUID, actor: DirectoryActor = Depends(require_directory_operator),
                client: DirectoryClient = Depends(get_client)):
    result = invoke(client, "GET", f"/users/{user_id}", actor.id, UserDetail)
    if result.id != user_id:
        raise HTTPException(502, "連携サービスの対象ユーザーが一致しません。")
    return result


@router.post("/users/{user_id}/attributes", response_model=Operation)
def update_attributes(user_id: UUID, body: UpdateAttributes,
                      actor: DirectoryActor = Depends(require_directory_operator),
                      service: DirectoryService = Depends(get_service)):
    return invoke_service(service.direct_attributes, actor, user_id, body)


@router.post("/users/{user_id}/password", response_model=PasswordResetResult)
def reset_password(user_id: UUID, body: ResetPassword,
                   actor: DirectoryActor = Depends(require_directory_operator),
                   service: DirectoryService = Depends(get_service)):
    if settings.directory_cloud_recovery_enabled:
        raise HTTPException(409, "Entra 起点の復旧が有効です。Entra / AD のパスワード再設定を使用してください。AD のみの再設定は行いません。")
    return invoke_service(service.reset_password, actor, user_id, body)


@router.get("/cloud-recovery/config")
def cloud_recovery_config(actor: DirectoryActor = Depends(require_directory_operator),
                          service: CloudRecoveryService = Depends(get_cloud_service)):
    return service.configuration()


@router.post("/users/{user_id}/cloud-recovery", response_model=CloudRecoveryResult)
def start_cloud_recovery(user_id: UUID, body: CloudRecoveryRequest,
                         actor: DirectoryActor = Depends(require_directory_operator),
                         service: CloudRecoveryService = Depends(get_cloud_service),
                         gateway: DelegatedRecoveryGateway = Depends(get_cloud_gateway)):
    return invoke_cloud(service.start, actor, user_id, body, gateway)


@router.get("/cloud-recovery/{operation_id}", response_model=CloudRecoveryResult)
def cloud_recovery_status(operation_id: UUID,
                          actor: DirectoryActor = Depends(require_directory_operator),
                          service: CloudRecoveryService = Depends(get_cloud_service),
                          gateway: DelegatedRecoveryGateway = Depends(get_cloud_gateway)):
    return invoke_cloud(service.get, actor, operation_id, gateway)


@router.post("/cloud-recovery/{operation_id}/reveal", response_model=CloudRecoveryReveal)
def reveal_cloud_recovery(operation_id: UUID, body: RevealPassword,
                          actor: DirectoryActor = Depends(require_directory_operator),
                          service: CloudRecoveryService = Depends(get_cloud_service),
                          gateway: DelegatedRecoveryGateway = Depends(get_cloud_gateway)):
    return invoke_cloud(service.reveal, actor, operation_id, gateway)


@router.post("/users/{user_id}/rename", response_model=Operation)
def rename_user(user_id: UUID, body: RenameUser,
                actor: DirectoryActor = Depends(require_directory_operator),
                service: DirectoryService = Depends(get_service)):
    return invoke_service(service.rename, actor, user_id, body)


@router.post("/operations/{operation_id}/password/reveal", response_model=RevealedPassword)
def reveal_password(operation_id: UUID, body: RevealPassword,
                    actor: DirectoryActor = Depends(require_directory_operator),
                    service: DirectoryService = Depends(get_service)):
    return invoke_service(service.reveal, actor, operation_id)


@router.post("/users/{user_id}/approvals", response_model=ApprovalRequest)
def request_approval(user_id: UUID, body: ApprovalProposal,
                     actor: DirectoryActor = Depends(require_directory_operator),
                     service: DirectoryService = Depends(get_service)):
    return invoke_service(service.create_approval, actor, user_id, body)


@router.get("/approvals", response_model=ApprovalPage)
def approval_list(status: ApprovalState | None = None, user_id: UUID | None = None,
                  limit: LIMIT = 50, cursor: CURSOR = None,
                  actor: DirectoryActor = Depends(require_directory_status),
                  service: DirectoryService = Depends(get_history_service)):
    return invoke_service(service.list_approvals, actor, status=status, user_id=user_id, limit=limit, cursor=cursor,
                          request_method="GET")


@router.get("/approvals/{request_id}", response_model=ApprovalRequest)
def approval_detail(request_id: UUID, actor: DirectoryActor = Depends(require_directory_status),
                    service: DirectoryService = Depends(get_history_service)):
    return invoke_service(service.approval, actor, request_id, request_method="GET")


@router.post("/approvals/{request_id}/review", response_model=ApprovalReview)
def review_approval(request_id: UUID, body: EmptyBody,
                    actor: DirectoryActor = Depends(require_directory_admin),
                    service: DirectoryService = Depends(get_service)):
    return invoke_service(service.review, actor, request_id)


@router.post("/approvals/{request_id}/approve", response_model=ApprovalRequest)
def approve_request(request_id: UUID, body: ApproveRequest,
                    actor: DirectoryActor = Depends(require_directory_admin),
                    service: DirectoryService = Depends(get_service)):
    return invoke_service(service.approve, actor, request_id, body.review_token.get_secret_value())


@router.post("/approvals/{request_id}/reject", response_model=ApprovalRequest)
def reject_request(request_id: UUID, body: RejectRequest,
                   actor: DirectoryActor = Depends(require_directory_admin),
                   service: DirectoryService = Depends(get_service)):
    return invoke_service(service.close_approval, actor, request_id, reject=True, reason=body.reason)


@router.post("/approvals/{request_id}/cancel", response_model=ApprovalRequest)
def cancel_request(request_id: UUID, body: EmptyBody,
                   actor: DirectoryActor = Depends(require_directory_actor),
                   service: DirectoryService = Depends(get_service)):
    return invoke_service(service.close_approval, actor, request_id)


@router.get("/operations", response_model=OperationPage)
def operations(user_id: UUID | None = None, limit: LIMIT = 50, cursor: CURSOR = None,
               actor: DirectoryActor = Depends(require_directory_operator),
               service: DirectoryService = Depends(get_history_service)):
    return invoke_service(service.operations, actor, user_id=user_id, limit=limit, cursor=cursor, request_method="GET")


@router.get("/operations/{operation_id}", response_model=Operation)
def operation(operation_id: UUID, actor: DirectoryActor = Depends(require_directory_operator),
              service: DirectoryService = Depends(get_history_service)):
    return invoke_service(service.operation, actor, operation_id, request_method="GET")


_startup_failed = False


async def start_directory():
    global _startup_failed
    _startup_failed = False
    get_service.cache_clear()
    get_history_service.cache_clear()
    if not settings.directory_admin_enabled:
        return None
    errors = configuration_errors(settings) + workflow_configuration_errors(settings)
    if errors:
        _startup_failed = True
        logger.error("Directory unavailable: invalid configuration fields=%s", ",".join(errors))
        return None
    try:
        await asyncio.to_thread(ensure_directory_schema, engine)
        await asyncio.to_thread(get_service().sweep)
    except (SQLAlchemyError, InvalidToken, RuntimeError) as error:
        _startup_failed = True
        get_service.cache_clear()
        logger.error("Directory initialization failed exception_type=%s", type(error).__name__)
        return None

    async def cleanup():
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(get_service().sweep)
            except (SQLAlchemyError, InvalidToken) as error:
                logger.error("Directory expiry cleanup failed exception_type=%s", type(error).__name__)
    return asyncio.create_task(cleanup())


async def stop_directory(task):
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


class DirectorySecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == PREFIX or path.startswith(PREFIX + "/")):
            return await self.app(scope, receive, send)
        started = False

        async def private_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                private_headers = {
                    b"cache-control": b"no-store", b"pragma": b"no-cache",
                    b"x-content-type-options": b"nosniff", b"referrer-policy": b"no-referrer",
                }
                headers = [(key, value) for key, value in message.get("headers", [])
                           if key.lower() not in private_headers]
                message = {**message, "headers": headers + list(private_headers.items())}
            await send(message)

        try:
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            if settings.directory_admin_enabled:
                if ((origin is not None and origin != settings.directory_public_origin)
                        or (scope["method"] == "POST" and not origin)):
                    raise HTTPException(403, "同一オリジンの管理画面から操作してください。")
            lengths = headers.getlist("content-length")
            if lengths:
                if len(lengths) != 1 or not lengths[0].isdigit():
                    raise HTTPException(400, "リクエストの長さが正しくありません。")
                if int(lengths[0]) > MAX_REQUEST_BYTES:
                    raise HTTPException(413, "変更内容が大きすぎます。")
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > MAX_REQUEST_BYTES:
                    raise HTTPException(413, "変更内容が大きすぎます。")
                if not message.get("more_body", False):
                    break
            consumed = False

            async def bounded_receive():
                nonlocal consumed
                if consumed:
                    return await receive()
                consumed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            if not 5 <= settings.directory_agent_timeout_seconds <= 120:
                raise HTTPException(503, "AD 連携の待機期限は 5～120 秒で設定してください。")
            with budget_scope(settings.directory_agent_timeout_seconds):
                await self.app(scope, bounded_receive, private_send)
        except HTTPException as error:
            if started:
                raise
            await JSONResponse({"detail": error.detail}, status_code=error.status_code,
                               headers=error.headers)(scope, receive, private_send)
        except ClientDisconnect:
            return
        except Exception as error:
            # Last-resort boundary: exception messages can contain submitted LDAP credentials.
            logger.error("Unhandled directory request failure type=%s", type(error).__name__)
            if started:
                raise
            await JSONResponse(
                {"detail": "AD 管理処理を完了できませんでした。更新操作は再送せず操作履歴を確認してください。"},
                status_code=500,
            )(scope, receive, private_send)
