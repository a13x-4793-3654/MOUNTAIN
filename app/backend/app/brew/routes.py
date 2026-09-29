from __future__ import annotations

import asyncio
import hmac
import json
import logging
from contextlib import suppress
from functools import lru_cache
from typing import Literal
from uuid import UUID

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..auth import _verify_token
from ..config import settings
from ..db import engine
from .gateway import ProviderError
from .schema import ensure_brew_schema
from .security import (
    CALLBACK_PATH, COOKIE_NAME, COOKIE_PATH, SECURITY_HEADERS, configuration_errors, idv_partner,
    linked_configuration_errors,
)
from .service import BrewService, WORKFLOW_TTL

logger = logging.getLogger("mountain.brew")
# A presentation callback carries the credential claims, including its photo.
CALLBACK_MAX_BYTES = 2_000_000


def require_enabled() -> None:
    if not settings.brew_enabled:
        raise HTTPException(503, "Brew のアカウント復旧機能は無効になっています。")
    if configuration_errors(settings):
        raise HTTPException(503, "Brew のアカウント復旧機能が設定されていません。管理窓口へお問い合わせください。")


@lru_cache(maxsize=1)
def get_service() -> BrewService:
    require_enabled()
    return BrewService(engine, settings)


def authenticated_brew_user(request: Request, missing_detail: str) -> dict:
    require_enabled()
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise HTTPException(401, missing_detail)
    payload = _verify_token(token)
    try:
        oid = str(UUID(payload["oid"]))
        tenant = str(UUID(payload["tid"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        raise HTTPException(401, "このテナントのユーザーを識別できる認証情報が必要です。") from None
    if (tenant != str(UUID(settings.entra_tenant_id))
            or not isinstance(payload.get("scp"), str)
            or "access_as_user" not in payload["scp"].split()
            or payload.get("idtyp") == "app"):
        raise HTTPException(403, "同一テナントの access_as_user 権限を持つユーザートークンが必要です。")
    upn = payload.get("preferred_username") or payload.get("upn") or payload.get("unique_name") or ""
    name = payload.get("name") or upn or oid
    if not isinstance(upn, str) or not isinstance(name, str):
        raise HTTPException(401, "ユーザーの認証情報が正しくありません。")
    return {"oid": oid, "upn": upn[:320], "name": name[:256], "iat": payload.get("iat")}


def require_approver(request: Request, service: BrewService = Depends(get_service)) -> dict:
    actor = authenticated_brew_user(request, "承認操作には Entra ID のユーザー認証が必要です。")
    try:
        allowed = service.gateway.member(actor["oid"], settings.brew_approver_group_id)
    except ProviderError as exc:
        logger.warning("Brew approver membership unavailable operation=%s", exc.operation)
        raise HTTPException(503, "現在、承認者グループへの所属を確認できません。時間を置いて再度お試しください。") from None
    if not allowed:
        raise HTTPException(403, "Brew 承認者グループへの所属が必要です。")
    # No users query, auto-provisioning, roles, administrator override or development bypass.
    return actor


def require_enrollee(request: Request, service: BrewService = Depends(get_service)) -> dict:
    if not settings.brew_enrollment_enabled:
        raise HTTPException(503, "本人確認の事前登録ポータルは無効になっています。")
    actor = authenticated_brew_user(request, "事前登録ポータルには Entra ID のサインインが必要です。")
    try:
        allowed = service.gateway.member(actor["oid"], settings.brew_identity_group_id)
        if not allowed:
            raise HTTPException(403, "Brew の復旧対象グループへの所属が必要です。")
        profile = service.gateway.profile(actor["oid"])
    except ProviderError as exc:
        logger.warning("Brew enrollment identity unavailable operation=%s", exc.operation)
        raise HTTPException(503, "現在、事前登録の対象アカウントを確認できません。時間を置いて再度お試しください。") from None
    if not profile or profile["id"] != actor["oid"] or profile.get("accountEnabled") is not True:
        raise HTTPException(403, "このアカウントでは事前登録ポータルを利用できません。")
    return {"oid": profile["id"], "upn": profile["userPrincipalName"],
            "name": profile.get("displayName") or profile["userPrincipalName"]}


class BrewRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except RequestValidationError:
                # FastAPI's default error echoes input; never reflect a submitted verification code.
                raise HTTPException(422, "入力内容が正しくありません。内容を確認してください。") from None
        return handle


router = APIRouter(prefix="/api/brew", tags=["brew"], route_class=BrewRoute,
                   dependencies=[Depends(require_enabled)])


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartBody(Body):
    upn: str = Field(min_length=3, max_length=320, pattern=r"^[^\s@]+@[^\s@]+$")
    # One part may be empty only when that part is not registered for the account.
    given_name: str = Field(default="", max_length=128)
    surname: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def names_not_blank(self):
        if not self.given_name.strip() and not self.surname.strip():
            raise ValueError("名または姓を入力してください。")
        return self


class ContactBody(Body):
    contact_id: str = Field(min_length=1, max_length=40)


class VerifyBody(Body):
    code: str = Field(pattern=r"^[0-9]{6}$")


class DecisionBody(Body):
    decision: Literal["approve", "reject"]
    reason: str = Field(max_length=500)

    @model_validator(mode="after")
    def reject_reason(self):
        self.reason = self.reason.strip()
        if self.decision == "reject" and not self.reason:
            raise ValueError("却下理由を入力してください。")
        return self


class EnrollmentAccount(BaseModel):
    oid: UUID
    upn: str
    name: str


class EnrollmentCapabilities(BaseModel):
    kyc_start: Literal[False] = False
    face_check: Literal[False] = False
    automatic_tap: Literal[False] = False


class EnrollmentRequirement(BaseModel):
    code: Literal["credential_specification", "integration_contract", "pricing"]
    status: Literal["unconfirmed"] = "unconfirmed"


class EnrollmentStatus(BaseModel):
    stage: Literal["preparation"] = "preparation"
    # Display name of the configured identity verification partner (BREW_VID_ACCEPTED_ISSUER).
    provider: str
    account: EnrollmentAccount
    credential_status: Literal["unknown"] = "unknown"
    capabilities: EnrollmentCapabilities = Field(default_factory=EnrollmentCapabilities)
    requirements: list[EnrollmentRequirement]


def cookie(request: Request) -> str | None:
    return request.cookies.get(COOKIE_NAME)


def client_ip(request: Request) -> str:
    # Trust only ASGI's peer, never arbitrary X-Forwarded-For/X-Real-IP input.
    # Configure uvicorn trusted proxy IPs explicitly at the deployment boundary.
    return request.client.host if request.client else "unknown"


@router.get("/session")
def session(request: Request, service: BrewService = Depends(get_service)):
    return service.session(cookie(request))


@router.get("/enrollment", response_model=EnrollmentStatus)
def enrollment(account: dict = Depends(require_enrollee)):
    # No issuance, credential lookup or callback is available in this preparation phase.
    return EnrollmentStatus(provider=idv_partner(settings)[0], account=EnrollmentAccount(**account), requirements=[
        EnrollmentRequirement(code="credential_specification"),
        EnrollmentRequirement(code="integration_contract"),
        EnrollmentRequirement(code="pricing"),
    ])


@router.post("/start")
def start(body: StartBody, request: Request, response: Response, service: BrewService = Depends(get_service)):
    result, token = service.start(cookie(request), client_ip(request), body.upn, body.given_name, body.surname)
    response.set_cookie(COOKIE_NAME, token, max_age=int(WORKFLOW_TTL.total_seconds()),
                        path=COOKIE_PATH, secure=True, httponly=True, samesite="strict")
    return result


@router.post("/send-code")
def send_code(body: ContactBody, request: Request, service: BrewService = Depends(get_service)):
    return service.send_code(cookie(request), client_ip(request), body.contact_id)


@router.post("/verify")
def verify(body: VerifyBody, request: Request, service: BrewService = Depends(get_service)):
    return service.verify(cookie(request), client_ip(request), body.code)


@router.post("/reset")
def reset(body: Body, request: Request, response: Response, service: BrewService = Depends(get_service)):
    result = service.reset(cookie(request), client_ip(request))
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH, secure=True, httponly=True, samesite="strict")
    return result


@router.get("/approvals")
def approvals(actor: dict = Depends(require_approver), service: BrewService = Depends(get_service)):
    return service.approvals()


@router.post("/approvals/{request_id}/decision")
def decision(request_id: UUID, body: DecisionBody, actor: dict = Depends(require_approver),
             service: BrewService = Depends(get_service)):
    return service.decision(str(request_id), body.decision, body.reason, actor)


@router.post("/linked")
def linked(body: Body, request: Request, service: BrewService = Depends(get_service)):
    # The bearer token belongs to the identity account; the cookie to the business account.
    actor = authenticated_brew_user(request, "本人確認用アカウントでのサインインが必要です。")
    return service.linked_sign_in(cookie(request), client_ip(request), actor)


async def read_limited_json(request: Request, limit: int) -> dict:
    declared = request.headers.get("content-length", "")
    if declared and (not declared.isdigit() or int(declared) > limit):
        raise HTTPException(413, "要求が大きすぎます。")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, "要求が大きすぎます。")
        chunks.append(chunk)
    try:
        value = json.loads(b"".join(chunks))
    except ValueError:
        raise HTTPException(400, "要求の形式が正しくありません。") from None
    if not isinstance(value, dict):
        raise HTTPException(400, "要求の形式が正しくありません。")
    return value


@router.post("/vid/callback", include_in_schema=False)
async def presentation_callback(request: Request, background: BackgroundTasks,
                                service: BrewService = Depends(get_service)):
    # Server-to-server callback from Microsoft Entra Verified ID; no browser cookie or origin.
    if not service.linked_available():
        raise HTTPException(404, "Not Found")
    key = request.headers.get("api-key", "")
    if not hmac.compare_digest(key.encode(), settings.brew_vid_callback_key.encode()):
        raise HTTPException(401, "認証に失敗しました。")
    body = await read_limited_json(request, CALLBACK_MAX_BYTES)
    workflow_id = await asyncio.to_thread(service.presentation_callback, body)
    if workflow_id:
        # Respond first; issuance is reserved already and is never retried after a lost result.
        background.add_task(service.issue_linked, workflow_id)
    return {"status": "accepted"}


class BrewSecurityMiddleware:
    """Prefix-wide headers, same-origin writes and sanitized last-resort errors."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == COOKIE_PATH or path.startswith(COOKIE_PATH + "/")):
            return await self.app(scope, receive, send)
        started = False

        async def secure_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.lower() not in {key.lower().encode() for key in SECURITY_HEADERS}]
                headers.extend((key.lower().encode(), value.encode()) for key, value in SECURITY_HEADERS.items())
                message = {**message, "headers": headers}
            await send(message)

        try:
            require_enabled()
            headers = dict(scope.get("headers", []))
            origin = headers.get(b"origin", b"").decode("latin-1")
            # The Verified ID callback authenticates with its own key instead of browser checks.
            callback = scope["method"] == "POST" and path == CALLBACK_PATH
            # Override the application's potentially permissive CORS configuration for reads,
            # too: SameSite cookies can accompany requests from another same-site subdomain.
            if origin and origin != settings.brew_public_origin and not callback:
                raise HTTPException(403, "別のサイトから Brew の操作を行うことはできません。")
            if scope["method"] not in {"GET", "HEAD", "OPTIONS"} and not callback:
                if (headers.get(b"x-brew-request") != b"1"
                        or origin != settings.brew_public_origin):
                    raise HTTPException(403, "正規の Brew 画面から操作してください。")
            await self.app(scope, receive, secure_send)
        except HTTPException as exc:
            if started:
                raise
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                               headers=exc.headers)(scope, receive, secure_send)
        except Exception as exc:
            # This is the ASGI error boundary, not a workflow retry/recovery handler. Its sole
            # purpose is to preserve no-store and keep provider/SQL/contact details out of errors.
            logger.error("Brew request failed exception_type=%s", type(exc).__name__)
            if started:
                raise
            await JSONResponse({"detail": "現在、Brew のアカウント復旧を利用できません。時間を置いて再度お試しください。"},
                               status_code=503)(scope, receive, secure_send)


async def brew_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if request.url.path == COOKIE_PATH or request.url.path.startswith(COOKIE_PATH + "/"):
        defaults = {"Not Found": "指定された操作が見つかりません。",
                    "Method Not Allowed": "この操作方法は利用できません。"}
        if isinstance(exc.detail, str) and exc.detail in defaults:
            exc = StarletteHTTPException(exc.status_code, defaults[exc.detail], exc.headers)
    return await http_exception_handler(request, exc)


async def start_brew():
    if not settings.brew_enabled:
        return None
    errors = configuration_errors(settings)
    if errors:
        logger.error("Brew is unavailable: invalid configuration fields=%s", ",".join(errors))
        return None
    if settings.brew_linked_enabled and (linked_errors := linked_configuration_errors(settings)):
        # Only route C stays off; the existing recovery routes keep running.
        logger.error("Brew route C is unavailable: invalid configuration fields=%s", ",".join(linked_errors))
    # Schema errors are fatal when enabled: never serve a partially initialized recovery service.
    await asyncio.to_thread(ensure_brew_schema, engine)
    await asyncio.to_thread(get_service().sweep)

    async def cleanup():
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(get_service().sweep)
            except (SQLAlchemyError, InvalidToken) as exc:
                logger.error("Brew expiry cleanup failed exception_type=%s", type(exc).__name__)
    return asyncio.create_task(cleanup())


async def stop_brew(task):
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
