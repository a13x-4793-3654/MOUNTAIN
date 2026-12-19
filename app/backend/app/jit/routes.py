from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from .. import auth
from ..auth import CurrentUser, get_current_user
from ..config import settings
from ..db import engine
from . import HARD_MAX_MINUTES, MIN_MINUTES
from .common import JitError, csv_guids, guid
from .directory import Directory
from .schema import REQUEST_STATUSES, ensure_jit_schema
from .service import JitService
from .tokens import TokenVerifier

logger = logging.getLogger("mountain.jit")
router = APIRouter(prefix="/api/jit", tags=["jit"])
health_router = APIRouter()

_CONTEXT = re.compile(r"^c([1-9]|[1-9][0-9])$")

MESSAGES = {
    "jit_disabled": "特権ロールの一時付与 (JIT) は無効です。",
    "jit_misconfigured": "JIT の設定が不完全なため利用できません。管理者に連絡してください。",
    "admin_required": "JIT 管理者グループのメンバーのみ操作できます。",
    "step_up_required": "パスキーでの再認証が必要です。もう一度操作し、パスキーで確認してください。",
    "step_up_stale": "再認証から時間が経過しています。もう一度パスキーで確認してください。",
    "step_up_reused": "同じ再認証は再利用できません。もう一度パスキーで確認してください。",
    "step_up_policy_unverified": "パスキー再認証の条件付きアクセスがまだ確認されていないため操作できません。JIT 管理者に連絡してください。",
    "token_expired": "再認証の有効期限が切れています。もう一度パスキーで確認してください。",
    "identity_mismatch": "サインイン中のユーザーと再認証したユーザーが一致しません。",
    "definition_text_invalid": "名称または説明が正しくありません。",
    "definition_roles_invalid": "ロールを 1〜10 件選択してください。",
    "definition_exclusions_invalid": "除外グループの指定が正しくありません（最大 10 件）。",
    "definition_groups_invalid": "対象・承認者グループを正しく指定してください（除外グループと重複不可）。",
    "definition_flags_invalid": "設定値が正しくありません。",
    "definition_minutes_invalid": "時間の指定が正しくありません（既定 ≤ 最大 ≤ 上限）。",
    "definition_invalid": "定義の内容が正しくありません。",
    "definition_group_not_found": "指定したグループが見つかりません。",
    "definition_role_unknown": "ロールがロール一覧にありません。",
    "definition_not_found": "定義が見つかりません。",
    "definition_conflict": "同名の定義があるか、ほかの管理者が先に更新しました。再読み込みしてください。",
    "definition_disabled": "この定義は無効です。",
    "definition_not_attested": "定義の検証待ちです。数十秒後にもう一度お試しください。",
    "definition_changed": "定義が変更されたため、この申請は処理できません。",
    "request_invalid": "申請内容が正しくありません（理由は 10 文字以上）。",
    "request_minutes_invalid": "時間の指定が正しくありません。",
    "requester_protected": "このアカウントは JIT の対象外です。",
    "requester_not_eligible": "この定義を申請できるグループに所属していません。",
    "requester_excluded": "除外グループに所属しているため申請できません。",
    "self_approval_forbidden": "この定義では自己承認できません。",
    "request_overlaps": "同じ定義または重複するロールの申請・付与が進行中です。",
    "request_not_found": "申請が見つかりません。",
    "request_not_pending": "この申請は承認待ちではありません。",
    "request_not_owner": "この申請を操作する権限がありません。",
    "request_not_active": "この申請は付与中ではないか、既に終了処理中です。",
    "approver_not_allowed": "この定義の承認者グループに所属していません。",
    "comment_invalid": "コメントが正しくありません。",
    "comment_required": "コメント（理由）を入力してください。",
    "alert_not_found": "警告が見つからないか、既に確認済みです。",
}


def message(code: str) -> str:
    if code.startswith(("token_", "jwks_")):
        return "再認証の確認に失敗しました。もう一度パスキーで確認してください。"
    if code.startswith(("membership", "directory", "group_")):
        return "ディレクトリの確認に失敗しました。時間をおいて再試行してください。"
    return MESSAGES.get(code, "処理できませんでした。")


def http_error(error: JitError) -> HTTPException:
    return HTTPException(status_code=error.status, detail={"code": error.code, "message": message(error.code)})


def configuration_errors(cfg=None) -> list[str]:
    cfg = cfg or settings
    errors = []
    if cfg.auth_mode != "entra":
        errors.append("AUTH_MODE")
    if cfg.mock_reset_enabled:
        # The nightly mock reset truncates every table, which would orphan live role assignments.
        errors.append("MOCK_RESET_ENABLED")
    for name in ("entra_tenant_id", "entra_api_client_id", "entra_spa_client_id", "jit_admin_group_id"):
        if not guid(getattr(cfg, name)):
            errors.append(name.upper())
    if not _CONTEXT.fullmatch(cfg.jit_auth_context or ""):
        errors.append("JIT_AUTH_CONTEXT")
    if cfg.jit_excluded_group_id and not guid(cfg.jit_excluded_group_id):
        errors.append("JIT_EXCLUDED_GROUP_ID")
    raw = [p for p in (cfg.jit_protected_user_ids or "").split(",") if p.strip()]
    if len(csv_guids(cfg.jit_protected_user_ids)) != len(raw):
        errors.append("JIT_PROTECTED_USER_IDS")
    if not MIN_MINUTES <= cfg.jit_max_minutes <= HARD_MAX_MINUTES:
        errors.append("JIT_MAX_MINUTES")
    if not 5 <= cfg.jit_approval_timeout_minutes <= 1440:
        errors.append("JIT_APPROVAL_TIMEOUT_MINUTES")
    if not 60 <= cfg.jit_step_up_max_age_seconds <= 3600:
        errors.append("JIT_STEP_UP_MAX_AGE_SECONDS")
    return errors


def jit_available(cfg=None) -> bool:
    cfg = cfg or settings
    return bool(cfg.jit_enabled) and not configuration_errors(cfg)


_service: JitService | None = None


def get_service() -> JitService:
    global _service
    if _service is None:
        directory = Directory(settings.entra_tenant_id,
                              settings.jit_graph_client_id or settings.brew_graph_client_id,
                              settings.jit_graph_client_secret or settings.brew_graph_client_secret)
        verifier = TokenVerifier(settings.entra_tenant_id, settings.entra_api_client_id,
                                 settings.entra_spa_client_id, settings.jit_auth_context)
        _service = JitService(engine, settings, directory, verifier)
    return _service


def require_jit() -> None:
    if not settings.jit_enabled:
        raise HTTPException(status_code=404, detail={"code": "jit_disabled", "message": message("jit_disabled")})
    if configuration_errors():
        raise HTTPException(status_code=503,
                            detail={"code": "jit_misconfigured", "message": message("jit_misconfigured")})


@dataclass
class Context:
    user: CurrentUser
    token: str
    claims: dict
    actor: dict


def context(request: Request, _=Depends(require_jit), user: CurrentUser = Depends(get_current_user)) -> Context:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="ログインが必要です。")
    token = header[len("Bearer "):]
    claims = auth._verify_token(token)
    try:
        actor = JitService.actor(claims)
    except JitError as error:
        raise http_error(error) from None
    return Context(user=user, token=token, claims=claims, actor=actor)


def admin_context(ctx: Context = Depends(context)) -> Context:
    try:
        allowed = get_service().is_admin(ctx.actor, ctx.claims)
    except JitError as error:
        raise http_error(error) from None
    if not allowed:
        raise HTTPException(status_code=403, detail={"code": "admin_required", "message": message("admin_required")})
    return ctx


def run(fn, *args):
    try:
        return fn(*args)
    except JitError as error:
        raise http_error(error) from None


@router.get("/overview")
def overview(ctx: Context = Depends(context)):
    return run(get_service().overview, ctx.actor, ctx.claims)


@router.post("/requests", status_code=201)
def create_request(body: dict = Body(...), ctx: Context = Depends(context)):
    return run(get_service().create_request, ctx.actor, ctx.token, body, ctx.claims)


@router.post("/requests/{request_id}/approve")
def approve(request_id: str, body: dict = Body(default={}), ctx: Context = Depends(context)):
    return run(get_service().approve, ctx.actor, ctx.token, request_id, body, ctx.claims)


@router.post("/requests/{request_id}/reject")
def reject(request_id: str, body: dict = Body(...), ctx: Context = Depends(context)):
    return run(get_service().reject, ctx.actor, request_id, body, ctx.claims)


@router.post("/requests/{request_id}/cancel")
def cancel(request_id: str, ctx: Context = Depends(context)):
    return run(get_service().cancel, ctx.actor, request_id)


@router.post("/requests/{request_id}/end")
def end(request_id: str, body: dict = Body(default={}), ctx: Context = Depends(context)):
    return run(get_service().end, ctx.actor, request_id, body, ctx.claims)


@router.get("/admin/definitions")
def admin_definitions(ctx: Context = Depends(admin_context)):
    return run(get_service().admin_definitions)


@router.post("/admin/definitions", status_code=201)
def create_definition(body: dict = Body(...), ctx: Context = Depends(admin_context)):
    return run(get_service().save_definition, ctx.actor, ctx.token, body)


@router.put("/admin/definitions/{definition_id}")
def update_definition(definition_id: str, body: dict = Body(...), ctx: Context = Depends(admin_context)):
    return run(get_service().save_definition, ctx.actor, ctx.token, body, definition_id)


@router.get("/admin/requests")
def admin_requests(status: str | None = Query(default=None), offset: int = Query(default=0, ge=0, le=100000),
                   limit: int = Query(default=50, ge=1, le=200), ctx: Context = Depends(admin_context)):
    if status is not None and status != "open" and status not in REQUEST_STATUSES:
        raise HTTPException(status_code=400, detail={"code": "status_invalid", "message": "状態の指定が正しくありません。"})
    return run(get_service().admin_requests, status, offset, limit)


@router.get("/admin/audit")
def admin_audit(offset: int = Query(default=0, ge=0, le=1000000), limit: int = Query(default=50, ge=1, le=200),
                ctx: Context = Depends(admin_context)):
    return run(get_service().admin_audit, offset, limit)


@router.get("/admin/monitor")
def admin_monitor(ctx: Context = Depends(admin_context)):
    return run(get_service().admin_monitor)


@router.post("/admin/alerts/{alert_id}/ack")
def acknowledge_alert(alert_id: str, ctx: Context = Depends(admin_context)):
    return run(get_service().acknowledge_alert, ctx.actor, alert_id)


@health_router.get("/api/health/jit")
def jit_health():
    if not jit_available():
        return JSONResponse({"status": "disabled"}, status_code=404)
    try:
        with engine.connect() as cn:
            healthy = get_service().worker_status(cn)["healthy"]
    except SQLAlchemyError:
        healthy = False
    return JSONResponse({"status": "ok" if healthy else "degraded"}, status_code=200 if healthy else 503)


async def start_jit():
    if not settings.jit_enabled:
        return None
    errors = configuration_errors()
    if errors:
        logger.error("JIT is unavailable: invalid configuration fields=%s", ",".join(errors))
        return None
    await asyncio.to_thread(ensure_jit_schema, engine)

    async def deliver():
        while True:
            await asyncio.sleep(30)
            try:
                await asyncio.to_thread(get_service().process_outbox)
            except SQLAlchemyError as exc:
                logger.error("JIT outbox failed exception_type=%s", type(exc).__name__)
    return asyncio.create_task(deliver())


async def stop_jit(task):
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
