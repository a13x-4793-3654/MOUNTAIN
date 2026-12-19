from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from functools import wraps
import hmac
import json
import logging
import secrets
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from sqlalchemy import and_, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from ..config import Settings
from ..request_budget import BudgetExceeded, budget_scope, current_budget
from .client import AgentError, DirectoryClient, PASSWORD_ATTRIBUTES, read_only_request, sanitize_result
from .identity import DirectoryActor, GraphIdentity, canonical_sid
from .native import NativeOperation, NativeOperationPage, REQUIRED_PROTOCOL_VERSION
from .schema import approvals, audit, commands, expire_cloud_recovery, reset_secrets
from .schemas import (
    ApprovalPage, ApprovalProposal, ApprovalRequest, ApprovalReview, AttributePreview,
    ChangeOwnPassword, DirectoryStatus, Mutation, Operation, OperationPage, OwnUser, PasswordResetResult,
    RenameUser, RevealedPassword, UpdateAttributes, UserDetail, UserSummary,
)
from .security import DirectorySecrets, canonical_json, generate_password, workflow_configuration_errors

logger = logging.getLogger("mountain.directory")
FINAL = {"succeeded", "failed", "rejected", "cancelled", "stale", "expired"}
EXECUTION_STATES = ("processing", "pending", "succeeded", "failed", "unknown")
REVIEW_CLEAR = dict(review_token_hash=None, review_identity=None, review_actor_id=None,
                    review_expires_at=None, review_enc=None, review_attempt=None)
MESSAGES = {
    "pending": "申請を保存しました。最新データを確認し、承認して実行してください。",
    "processing": "処理結果を確認しています。同じ操作を再送しないでください。",
    "succeeded": "接続先 DC が操作を受け付けました。複製・同期の完了を意味しません。",
    "failed": "操作は完了しませんでした。操作履歴と対象の状態を確認してください。",
    "unknown": "結果が未確定です。元の操作 ID で確認し、更新を再送しないでください。",
    "rejected": "申請は却下されました。",
    "cancelled": "申請は取り消されました。",
    "stale": "対象の値・構成・取得元が変わりました。内容を再確認して新しい申請を作成してください。",
    "expired": "申請の有効期限が切れました。最新の内容で新しい申請を作成してください。",
}


def utcnow():
    return datetime.now(timezone.utc)


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def iso(value):
    return aware(value).isoformat() if value is not None else None


def require_operator(actor: DirectoryActor):
    if not actor.is_operator:
        raise HTTPException(403, "AD 操作担当ロールが必要です。管理者であることだけでは操作できません。")


def require_admin(actor: DirectoryActor):
    if not actor.can_approve:
        raise HTTPException(403, "MOUNTAIN の管理者権限が必要です。")


def unavailable():
    return HTTPException(503, "AD 連携または保存領域を利用できません。設定と操作履歴を確認してください。")


def workflow(*, write_intent=False):
    def decorate(function):
        @wraps(function)
        def run(self, *args, **kwargs):
            with budget_scope(self.cfg.directory_agent_timeout_seconds):
                try:
                    return function(self, *args, **kwargs)
                except AgentError as error:
                    if write_intent and error.code == "read_budget_exhausted":
                        raise AgentError(409, "write_not_submitted") from None
                    raise
        return run
    return decorate


@dataclass(frozen=True)
class SubmissionClaim:
    created: bool
    password: SecretStr | None = field(default=None, repr=False)


class DirectoryService:
    def __init__(self, engine, cfg: Settings, *, native=None, graph=None, clock=utcnow,
                 password_factory=generate_password):
        if workflow_configuration_errors(cfg) or not 5 <= cfg.directory_agent_timeout_seconds <= 120:
            raise unavailable()
        self.engine, self.cfg = engine, cfg
        self.secrets = DirectorySecrets(cfg.directory_secret_key)
        self._native, self._graph = native, graph
        self.clock, self.password_factory = clock, password_factory

    @property
    def native(self):
        if self._native is None:
            self._native = DirectoryClient(self.cfg)
        return self._native

    @property
    def graph(self):
        if self._graph is None:
            self._graph = GraphIdentity(self.cfg)
        return self._graph

    def enabled(self):
        if not self.cfg.directory_admin_enabled:
            raise HTTPException(503, "AD 管理機能は無効です。")

    def check_history_storage(self):
        with self.engine.connect() as cn:
            for table in (commands, approvals, reset_secrets, audit):
                cn.execute(select(table).limit(0))

    def call(self, actor, method, path, result_type, *, body=None, params=None):
        budget = current_budget()
        if budget is not None:
            try:
                budget.remaining()
            except BudgetExceeded:
                raise AgentError(503, "read_budget_exhausted" if read_only_request(method, path)
                                 else "write_not_submitted") from None
        options = {"body": body}
        if params is not None:
            options["params"] = params
        return self.native.request(method, path, actor.id, result_type, **options)

    def require_protocol(self, actor, *, require_available=True):
        self.enabled()
        status = self.call(actor, "GET", "/status", DirectoryStatus)
        if status.protocol_version != REQUIRED_PROTOCOL_VERSION:
            raise AgentError(503, "unsupported_protocol")
        if require_available and not status.available:
            raise AgentError(503, "native_unavailable")

    def bind_self(self, actor):
        sid = canonical_sid(self.graph.sid(actor))
        user = self.call(actor, "GET", "/users/by-sid/" + sid, UserDetail)
        matches = [attribute for attribute in user.attributes if attribute.name.casefold() == "objectsid"]
        if (len(matches) != 1 or matches[0].syntax != "sid" or matches[0].writable
                or matches[0].values != [sid] or matches[0].value_state != "present"):
            raise HTTPException(403, "本人の AD アカウントとの対応を確認できません。")
        return user, sid

    @workflow()
    def self_user(self, actor):
        self.require_protocol(actor)
        user, _ = self.bind_self(actor)
        return OwnUser.model_validate(user.model_dump(exclude={"attributes"}))

    def preview(self, actor, target, version, changes):
        proposed = [change.model_dump(mode="json") for change in changes]
        if any(change.name.casefold() in PASSWORD_ATTRIBUTES or change.name.casefold() == "pwdlastset"
               for change in changes):
            raise HTTPException(422, "パスワード等の専用操作を属性変更として申請できません。")
        result = self.call(actor, "POST", f"/users/{target}/preview-attributes", AttributePreview,
                           body={"expected_version": version, "changes": proposed})
        attributes = {attribute.name.casefold(): attribute for attribute in result.user.attributes}
        original_names = {change.name.casefold() for change in changes}
        names = [change.name.casefold() for change in result.changes]
        if (str(result.user.id) != str(target) or len(names) != len(set(names))
                or set(names) != original_names
                or len(attributes) != len(result.user.attributes)):
            raise AgentError(502, "invalid_response")
        descriptors = False
        for change in result.changes:
            name = change.name.casefold()
            attribute = attributes.get(name)
            if (attribute is None or not attribute.writable or attribute.special_action is not None
                    or attribute.value_state == "write_only" or name in PASSWORD_ATTRIBUTES
                    or name == "pwdlastset"):
                raise HTTPException(422, "指定された属性は通常の属性変更として申請できません。")
            descriptors |= attribute.syntax == "security_descriptor"
            if attribute.syntax != "security_descriptor" and change.security_descriptor_flags is not None:
                raise AgentError(502, "invalid_response")
        if result.requires_approval != descriptors:
            raise AgentError(502, "invalid_response")
        return result

    def _audit(self, cn, operation_id, event, actor, target, action, names=(), *, dc=None,
               self_approval=False, executor_id=None):
        cn.execute(insert(audit).values(
            id=str(uuid4()), operation_id=operation_id, event=event,
            actor_id=actor.id, actor_identity=actor.identity, created_at=self.clock(),
            target_id=str(target), action=action, attribute_names=canonical_json(list(names)),
            domain_controller=dc, self_approval=self_approval, executor_id=executor_id,
        ))

    def _command(self, operation_id):
        with self.engine.connect() as cn:
            row = cn.execute(select(commands).where(commands.c.id == str(operation_id))).mappings().first()
            return dict(row) if row else None

    def _fingerprint(self, actor, target, action, value):
        return self.secrets.digest("command", [actor.identity, str(target), action, value])

    def _match_command(self, row, actor, target, action, fingerprint):
        if (row["actor_identity"] != actor.identity or row["target_id"] != str(target)
                or row["action"] != action or row["approval_id"] is not None
                or not hmac.compare_digest(row["fingerprint"], fingerprint)):
            raise HTTPException(409, "この操作 ID は別の要求に使用されています。元の操作履歴を確認してください。")
        if self._submission_id(row) is None:
            raise HTTPException(409, "旧形式の操作 ID は再利用できません。履歴を確認し、新しい操作として確認してください。")

    @staticmethod
    def _submission_id(row):
        if row is None:
            return None
        value = row["submission_id"]
        try:
            identifier = UUID(value) if isinstance(value, str) else None
        except ValueError:
            return None
        return value if identifier is not None and identifier.version == 4 and str(identifier) == value else None

    def _has_bound_result(self, row):
        expected = self._submission_id(row)
        received = row["result_submission_id"]
        if not (expected and row["result_origin"] == "native_bound" and isinstance(received, str)
                and hmac.compare_digest(expected, received) and row["operation_json"]):
            return False
        try:
            operation = Operation.model_validate_json(row["operation_json"])
            self._correlate_identity(row, operation)
        except (ValidationError, AgentError):
            logger.warning("Directory stored result proof invalid operation_id=%s", row["id"])
            return False
        return operation.status == row["state"]

    def _claim(self, actor, target, action, body, fingerprint, *, reset=False):
        now, operation_id = self.clock(), str(body.operation_id)
        names = [change.name for change in body.changes] if isinstance(body, UpdateAttributes) else []
        password = None
        try:
            with self.engine.begin() as cn:
                cn.execute(insert(commands).values(
                    id=operation_id, action=action, target_id=str(target), actor_id=actor.id,
                    actor_identity=actor.identity, fingerprint=fingerprint, state="processing",
                    submission_id=str(uuid4()),
                    created_at=now, attribute_names=canonical_json(names),
                ))
                if reset:
                    password = self.password_factory()
                    cn.execute(insert(reset_secrets).values(
                        operation_id=operation_id,
                        secret_enc=self.secrets.encrypt("reset", operation_id, password),
                        expires_at=now + timedelta(seconds=self.cfg.directory_password_reveal_ttl_seconds),
                    ))
                self._audit(cn, operation_id, "submission_claimed", actor, target, action, names,
                            executor_id=actor.id)
        except IntegrityError:
            row = self._command(operation_id)
            if row is None:
                raise
            self._match_command(row, actor, target, action, fingerprint)
            return SubmissionClaim(False)
        return SubmissionClaim(True, SecretStr(password) if password is not None else None)

    def _synthetic(self, row):
        state = row["state"] if row["state"] in {"succeeded", "failed"} else "unknown"
        return Operation(
            operation_id=row["id"], user_id=row["target_id"], actor_id=row["actor_id"],
            action=row["action"], status=state, attribute_names=json.loads(row["attribute_names"]),
            started_at=iso(row["created_at"]), completed_at=iso(row["completed_at"]),
            message=MESSAGES[state], approval_request_id=row["approval_id"],
        )

    def _correlate_identity(self, row, operation):
        if (str(operation.operation_id) != row["id"] or str(operation.user_id) != row["target_id"]
                or str(operation.actor_id) != row["actor_id"] or operation.action != row["action"]):
            raise AgentError(502, "operation_correlation")
        if row["approval_id"]:
            request = self._approval_row(row["approval_id"])
            if (str(operation.approval_request_id) != row["approval_id"]
                    or str(operation.requester_id) != request["requester_id"]
                    or str(operation.approver_id) != row["actor_id"]):
                raise AgentError(502, "operation_correlation")

    def _correlate(self, row, operation: NativeOperation):
        self._correlate_identity(row, operation)
        expected = self._submission_id(row)
        if (expected is None or operation.submission_id is None
                or not hmac.compare_digest(expected, str(operation.submission_id))):
            raise AgentError(502, "operation_provenance")

    def _finish(self, row, actor, operation: NativeOperation):
        self._correlate(row, operation)
        return self._store_result(row, actor, operation.public(), origin="native_bound",
                                  result_submission_id=str(operation.submission_id))

    def _store_result(self, row, actor, operation, *, origin, result_submission_id=None,
                      require_not_started=False):
        self._correlate_identity(row, operation)
        if origin == "native_bound":
            if (self._submission_id(row) is None or result_submission_id != row["submission_id"]):
                raise AgentError(502, "operation_provenance")
        elif not (origin == "unresolved" and operation.status == "unknown"
                  or origin == "not_submitted" and operation.status == "failed"
                  and operation.code == "write_not_submitted"):
            raise RuntimeError("Invalid local operation disposition")
        operation = sanitize_result(operation)
        now = self.clock()
        state = operation.status
        with self.engine.begin() as cn:
            condition = and_(
                commands.c.id == row["id"], commands.c.submission_id == row["submission_id"],
                commands.c.state.in_(["processing", "pending", "unknown"])
            )
            if require_not_started:
                condition = and_(condition, commands.c.submission_started_at.is_(None))
            changed = cn.execute(update(commands).where(condition).values(
                     state=state, operation_json=operation.model_dump_json(),
                     result_origin=origin, result_submission_id=result_submission_id,
                     completed_at=now if state in {"succeeded", "failed"} else None)).rowcount
            if changed:
                self._audit(cn, row["id"], "result_" + state, actor, row["target_id"],
                            row["action"], json.loads(row["attribute_names"]), dc=operation.domain_controller,
                            executor_id=row["actor_id"])
                if row["approval_id"]:
                    approval_state = "stale" if state == "failed" and operation.code == "write_not_submitted" else (
                        "processing" if state == "pending" else state)
                    cn.execute(update(approvals).where(approvals.c.id == row["approval_id"]).values(
                        status=approval_state, completed_at=now if approval_state in FINAL else None,
                        **REVIEW_CLEAR,
                    ))
                if state == "failed":
                    cn.execute(update(reset_secrets).where(reset_secrets.c.operation_id == row["id"])
                               .values(secret_enc=None))
        current = self._command(row["id"])
        return self._stored_operation(current)

    def _unknown(self, row, actor):
        return self._store_result(row, actor, self._local_operation(row, "unknown"), origin="unresolved")

    def _local_operation(self, row, state, *, code=None):
        operation = self._synthetic(row).model_copy(update={
            "status": state, "code": code, "message": MESSAGES[state],
            "completed_at": None if state == "unknown" else iso(self.clock()),
        })
        if row["approval_id"]:
            request = self._approval_row(row["approval_id"])
            operation.requester_id = UUID(request["requester_id"])
            operation.approver_id = UUID(row["actor_id"])
        return operation

    def _stored_operation(self, row):
        if row["operation_json"]:
            operation = Operation.model_validate_json(row["operation_json"])
            if row["submission_id"] is not None and operation.status in {"succeeded", "failed"}:
                local_refusal = (operation.status == "failed" and operation.code == "write_not_submitted"
                                 and row["result_origin"] == "not_submitted")
                if not self._has_bound_result(row) and not local_refusal:
                    return self._local_operation(row, "unknown")
            return operation
        if row["submission_id"] is not None and row["state"] in {"succeeded", "failed"}:
            return self._local_operation(row, "unknown")
        operation = self._synthetic(row)
        if row["approval_id"]:
            request = self._approval_row(row["approval_id"])
            operation.requester_id = UUID(request["requester_id"])
            operation.approver_id = UUID(row["actor_id"])
        return operation

    @workflow()
    def operation(self, actor, operation_id):
        require_operator(actor)
        row = self._command(operation_id)
        if row is not None and (self.cfg.directory_admin_enabled or row["state"] in EXECUTION_STATES):
            return self.reconcile(operation_id, actor)
        if not self.cfg.directory_admin_enabled:
            raise HTTPException(404, "API に保存された実行履歴が見つかりません。未実行を意味しません。")
        self.require_protocol(actor, require_available=False)
        result = self.call(actor, "GET", f"/operations/{operation_id}", NativeOperation)
        if result.operation_id != operation_id:
            raise AgentError(502, "operation_correlation")
        return result.public()

    @workflow()
    def operations(self, actor, *, user_id=None, limit=50, cursor=None):
        require_operator(actor)
        if self.cfg.directory_admin_enabled:
            self.require_protocol(actor, require_available=False)
            params = {"limit": limit}
            if user_id is not None:
                params["user_id"] = str(user_id)
            if cursor is not None:
                params["cursor"] = cursor
            result = self.call(actor, "GET", "/operations", NativeOperationPage, params=params)
            if len(result.items) > limit or (user_id is not None and any(row.user_id != user_id for row in result.items)):
                raise AgentError(502, "invalid_response")
            items = []
            for operation in result.items:
                row = self._command(operation.operation_id)
                if row is not None:
                    try:
                        self._correlate(row, operation)
                    except AgentError as error:
                        logger.warning("Directory history receipt rejected code=%s operation_id=%s",
                                       error.code, row["id"])
                        if user_id is None or row["target_id"] == str(user_id):
                            items.append(self._stored_operation(row))
                        continue
                items.append(operation.public())
            return OperationPage(items=items, next_cursor=result.next_cursor)
        query = select(commands).where(commands.c.state.in_(EXECUTION_STATES))
        target = str(user_id) if user_id is not None else None
        if target is not None:
            query = query.where(commands.c.target_id == target)
        if cursor:
            try:
                data = self.secrets.decrypt("operation_cursor", actor.identity, cursor.encode("ascii"))
                if data["target"] != target or datetime.fromisoformat(data["expires"]) <= self.clock():
                    raise ValueError()
                created = datetime.fromisoformat(data["created_at"])
                last_id = str(UUID(data["id"]))
            except (InvalidToken, ValueError, KeyError, TypeError, UnicodeError):
                raise HTTPException(422, "取得位置が無効または期限切れです。先頭から再取得してください。") from None
            query = query.where(or_(commands.c.created_at < created,
                                   and_(commands.c.created_at == created, commands.c.id < last_id)))
        with self.engine.connect() as cn:
            rows = cn.execute(query.order_by(commands.c.created_at.desc(), commands.c.id.desc())
                              .limit(limit + 1)).mappings().all()
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = self.secrets.encrypt("operation_cursor", actor.identity, {
                "target": target, "id": last["id"], "created_at": iso(last["created_at"]),
                "expires": (self.clock() + timedelta(minutes=15)).isoformat(),
            }).decode("ascii")
        return OperationPage(items=[self._stored_operation(row) for row in rows[:limit]], next_cursor=next_cursor)

    @workflow()
    def reconcile(self, operation_id, actor):
        row = self._command(operation_id)
        if row is None:
            raise HTTPException(404, "操作履歴が見つかりません。")
        if row["operation_json"] and row["state"] in {"succeeded", "failed"}:
            return self._stored_operation(row)
        if row["state"] == "pending_approval" or row["state"] in {"rejected", "cancelled", "stale", "expired"}:
            raise HTTPException(409, "この申請は AD への実行を開始していません。")
        if not self.cfg.directory_admin_enabled:
            return self._stored_operation(row)
        if self._submission_id(row) is None:
            return self._stored_operation(row)
        try:
            self.require_protocol(actor, require_available=False)
            operation = self.call(actor, "GET", "/operations/" + row["id"], NativeOperation)
            return self._finish(row, actor, operation)
        except AgentError as error:
            logger.warning("Directory reconciliation unavailable code=%s operation_id=%s", error.code, row["id"])
            return self._unknown(row, actor)

    def _submit(self, actor, operation_id, path, payload):
        row = self._command(operation_id)
        if self._submission_id(row) is None:
            raise HTTPException(409, "旧形式の予約は実行できません。新しい操作として確認してください。")
        if row["submission_started_at"] is not None or row["state"] != "processing":
            return self.reconcile(operation_id, actor)
        try:
            self.require_protocol(actor)
        except AgentError:
            logger.warning("Directory submission refused before dispatch operation_id=%s", row["id"])
            return self._store_result(
                row, actor, self._local_operation(row, "failed", code="write_not_submitted"),
                origin="not_submitted", require_not_started=True,
            )
        with self.engine.begin() as cn:
            claimed = cn.execute(update(commands).where(
                commands.c.id == row["id"], commands.c.submission_id == row["submission_id"],
                commands.c.state == "processing", commands.c.submission_started_at.is_(None),
            ).values(submission_started_at=self.clock())).rowcount
        if claimed != 1:
            return self.reconcile(operation_id, actor)
        payload["submission_id"] = row["submission_id"]
        try:
            operation = self.call(actor, "POST", path, NativeOperation, body=payload)
            return self._finish(row, actor, operation)
        except AgentError as error:
            definite = (error.code == "write_not_submitted"
                        or error.status == 409 and error.code in {"operation_id_conflict", "submission_id_conflict"}
                        or error.status == 422 and error.code == "invalid_request")
            if definite:
                logger.warning("Directory submission not started operation_id=%s", row["id"])
                return self._store_result(
                    row, actor, self._local_operation(row, "failed", code="write_not_submitted"),
                    origin="not_submitted",
                )
            logger.warning("Directory submission unresolved code=%s operation_id=%s", error.code, row["id"])
            return self._unknown(row, actor)

    @workflow(write_intent=True)
    def direct_attributes(self, actor, target, body: UpdateAttributes):
        require_operator(actor)
        self.enabled()
        operation_id = str(body.operation_id)
        fingerprint = self._fingerprint(actor, target, "attributes", body.model_dump(mode="json"))
        existing = self._command(operation_id)
        if existing:
            self._match_command(existing, actor, target, "attributes", fingerprint)
            return self.reconcile(operation_id, actor)
        self.require_protocol(actor)
        preview = self.preview(actor, target, body.expected_version, body.changes)
        if preview.requires_approval:
            raise HTTPException(403, "セキュリティ記述子を含む変更は、申請・最新データの確認・承認して実行が必要です。")
        if not self._claim(actor, target, "attributes", body, fingerprint).created:
            return self.reconcile(operation_id, actor)
        payload = body.model_dump(mode="json")
        payload["changes"] = [change.model_dump(mode="json") for change in preview.changes]
        return self._submit(actor, operation_id, f"/users/{target}/attributes", payload)

    @workflow(write_intent=True)
    def rename(self, actor, target, body: RenameUser):
        require_operator(actor)
        self.enabled()
        fingerprint = self._fingerprint(actor, target, "rename", body.model_dump(mode="json"))
        row = self._command(body.operation_id)
        if row:
            self._match_command(row, actor, target, "rename", fingerprint)
            return self.reconcile(body.operation_id, actor)
        self.require_protocol(actor)
        if not self._claim(actor, target, "rename", body, fingerprint).created:
            return self.reconcile(body.operation_id, actor)
        return self._submit(actor, str(body.operation_id), f"/users/{target}/rename", body.model_dump(mode="json"))

    @workflow(write_intent=True)
    def change_password(self, actor, body: ChangeOwnPassword):
        self.require_protocol(actor)
        user, sid = self.bind_self(actor)
        fingerprint = self._fingerprint(actor, user.id, "password_change",
                                        body.model_dump(mode="json", exclude={
                                            "current_password", "new_password", "new_password_confirmation"}))
        row = self._command(body.operation_id)
        if row:
            self._match_command(row, actor, user.id, "password_change", fingerprint)
            raise HTTPException(409, "この操作 ID は使用済みです。本人の元の操作履歴を確認し、パスワード変更を再送しないでください。")
        if not self._claim(actor, user.id, "password_change", body, fingerprint).created:
            raise HTTPException(409, "この操作 ID は使用済みです。本人の元の操作履歴を確認してください。")
        payload = body.model_dump(mode="json", exclude={
            "current_password", "new_password", "new_password_confirmation"})
        payload.update(subject_sid=sid, current_password=body.current_password.get_secret_value(),
                       new_password=body.new_password.get_secret_value())
        try:
            return self._submit(actor, str(body.operation_id), f"/users/{user.id}/password/change", payload)
        finally:
            payload.pop("current_password", None)
            payload.pop("new_password", None)

    @workflow()
    def self_operation(self, actor, operation_id):
        self.require_protocol(actor)
        user, _ = self.bind_self(actor)
        row = self._command(operation_id)
        if (row is None or row["actor_identity"] != actor.identity or row["action"] != "password_change"
                or row["target_id"] != str(user.id) or row["actor_id"] != actor.id):
            raise HTTPException(404, "本人のパスワード変更履歴が見つかりません。")
        return self.reconcile(operation_id, actor)

    @workflow(write_intent=True)
    def reset_password(self, actor, target, body: Mutation):
        require_operator(actor)
        self.enabled()
        fingerprint = self._fingerprint(actor, target, "password", body.model_dump(mode="json"))
        existing = self._command(body.operation_id)
        if existing:
            self._match_command(existing, actor, target, "password", fingerprint)
            operation = self.reconcile(body.operation_id, actor)
            return self.reset_result(actor, operation)
        self.require_protocol(actor)
        user, _ = self.bind_self(actor)
        if str(user.id) == str(target):
            raise HTTPException(403, "自分のパスワードは、現在のパスワードを入力する本人用画面で変更してください。")
        claim = self._claim(actor, target, "password", body, fingerprint, reset=True)
        if not claim.created:
            return self.reset_result(actor, self.reconcile(body.operation_id, actor))
        if claim.password is None:
            raise RuntimeError("Reset claim is missing its secret")
        payload = {**body.model_dump(mode="json"), "new_password": claim.password.get_secret_value()}
        try:
            operation = self._submit(actor, str(body.operation_id), f"/users/{target}/password", payload)
        finally:
            payload.pop("new_password", None)
            claim = None
        return self.reset_result(actor, operation)

    def reset_result(self, actor, operation):
        self.sweep()
        with self.engine.connect() as cn:
            row = cn.execute(select(reset_secrets, commands).join(
                commands, reset_secrets.c.operation_id == commands.c.id
            ).where(reset_secrets.c.operation_id == str(operation.operation_id))).mappings().first()
        available = bool(row and actor.is_operator and row["actor_identity"] == actor.identity
                         and self._has_bound_result(row)
                         and row["state"] == "succeeded" and row["secret_enc"] is not None
                         and row["consumed_at"] is None and aware(row["expires_at"]) > self.clock())
        return PasswordResetResult(operation=operation, password_reveal_available=available,
                                   reveal_expires_at=iso(row["expires_at"]) if available else None)

    @workflow()
    def reveal(self, actor, operation_id):
        require_operator(actor)
        self.enabled()
        self.sweep()
        operation_id = str(operation_id)
        with self.engine.begin() as cn:
            row = cn.execute(select(reset_secrets, commands).join(
                commands, commands.c.id == reset_secrets.c.operation_id
            ).where(reset_secrets.c.operation_id == operation_id)
                .with_for_update(of=commands)).mappings().first()
            if row is None or row["actor_identity"] != actor.identity:
                raise HTTPException(404, "本人が実施したパスワード再設定の開示情報が見つかりません。")
            if (row["action"] != "password" or not self._has_bound_result(row)
                    or row["state"] != "succeeded" or row["secret_enc"] is None
                    or row["consumed_at"] is not None or aware(row["expires_at"]) <= self.clock()):
                raise HTTPException(409, "開示可能な確定結果がないか、開示済み・期限切れです。再表示はできません。")
            changed = cn.execute(update(reset_secrets).where(
                reset_secrets.c.operation_id == operation_id,
                reset_secrets.c.secret_enc == row["secret_enc"],
                reset_secrets.c.consumed_at.is_(None), reset_secrets.c.expires_at > self.clock(),
            ).values(secret_enc=None, consumed_at=self.clock())).rowcount
            if changed != 1:
                raise HTTPException(409, "既に開示済み、または期限切れです。再表示はできません。")
            password = self.secrets.decrypt("reset", operation_id, row["secret_enc"])
            if not isinstance(password, str):
                raise InvalidToken()
            self._audit(cn, operation_id, "password_consumed", actor, row["target_id"], "password")
        return RevealedPassword(operation_id=operation_id, temporary_password=password)

    def _approval_row(self, request_id):
        with self.engine.connect() as cn:
            row = cn.execute(select(approvals).where(approvals.c.id == str(request_id))).mappings().first()
        if row is None:
            raise HTTPException(404, "申請が見つかりません。")
        return dict(row)

    def _proposal(self, row):
        return self.secrets.decrypt("proposal", row["id"], row["proposal_enc"])

    def _can_view(self, row, actor):
        if not actor.can_approve and not (actor.is_operator and row["requester_identity"] == actor.identity):
            raise HTTPException(403, "この申請を参照する権限がありません。")

    def _present(self, row):
        data = self._proposal(row)
        decision = self.secrets.decrypt("decision", row["id"], row["decision_enc"]) if row["decision_enc"] else {}
        command = self._command(row["id"])
        operation = self._stored_operation(command) if command["operation_json"] else None
        state = row["status"]
        if (state in {"succeeded", "failed"} and command["submission_id"] is not None
                and not self._has_bound_result(command)):
            state = "unknown"
            operation = self._local_operation(command, "unknown")
        return ApprovalRequest(
            id=row["id"], user=UserSummary.model_validate(data["user"]),
            requested_by=row["requester_id"], requested_by_name=row["requester_name"],
            approved_by=row["approved_by"], approved_by_name=row["approved_by_name"],
            requested_at=iso(row["requested_at"]), expires_at=iso(row["expires_at"]),
            approved_at=iso(row["approved_at"]), completed_at=iso(row["completed_at"]) if state in FINAL else None,
            status=state, changes=data["changes"], reason=decision.get("reason", data.get("reason")),
            message=MESSAGES[state], domain_controller=row["domain_controller"], operation=operation,
        )

    def _require_bound_approval(self, actor, row):
        command = self._command(row["id"])
        submission_id = self._submission_id(command)
        if submission_id is not None:
            return submission_id
        with self.engine.begin() as cn:
            changed = cn.execute(update(approvals).where(
                approvals.c.id == row["id"], approvals.c.status == "pending",
            ).values(status="stale", completed_at=self.clock(), **REVIEW_CLEAR)).rowcount
            if changed:
                cn.execute(update(commands).where(
                    commands.c.id == row["id"], commands.c.state == "pending_approval",
                ).values(state="stale", completed_at=self.clock()))
                self._audit(cn, row["id"], "legacy_binding_stale", actor, row["target_id"], "attributes")
        raise HTTPException(409, "旧形式の申請は実行できません。内容を確認して新しい申請を作成してください。")

    @workflow()
    def create_approval(self, actor, target, body: ApprovalProposal):
        require_operator(actor)
        self.enabled()
        request_id = str(body.operation_id)
        fingerprint = self._fingerprint(actor, target, "approval", body.model_dump(mode="json"))
        existing = self._command(request_id)
        if existing:
            if self._submission_id(existing) is None:
                raise HTTPException(409, "旧形式の申請 ID は再利用できません。新しい申請を作成してください。")
            if existing["approval_id"] != request_id:
                raise HTTPException(409, "この操作 ID は別の要求に使用されています。")
            row = self._approval_row(request_id)
            if row["requester_identity"] != actor.identity or not hmac.compare_digest(row["fingerprint"], fingerprint):
                raise HTTPException(409, "この申請 ID は別の内容に使用されています。")
            return self.approval(actor, request_id)
        self.require_protocol(actor)
        preview = self.preview(actor, target, body.expected_version, body.changes)
        if not preview.requires_approval:
            raise HTTPException(422, "セキュリティ記述子を含まない変更は通常の確認付き操作を使用してください。")
        now = self.clock()
        proposal = {
            "user": UserSummary.model_validate(preview.user.model_dump(
                exclude={"version", "attributes", "domain_controller"})).model_dump(mode="json"),
            "changes": [change.model_dump(mode="json") for change in preview.changes],
            "baseline_hash": preview.baseline_hash, "reason": body.reason,
        }
        try:
            with self.engine.begin() as cn:
                cn.execute(insert(commands).values(
                    id=request_id, action="attributes", target_id=str(target), actor_id=actor.id,
                    actor_identity=actor.identity, fingerprint=fingerprint, approval_id=request_id,
                    submission_id=str(uuid4()),
                    state="pending_approval", created_at=now,
                    attribute_names=canonical_json([change.name for change in preview.changes]),
                ))
                cn.execute(insert(approvals).values(
                    id=request_id, target_id=str(target), requester_id=actor.id,
                    requester_identity=actor.identity, requester_name=actor.name,
                    proposal_enc=self.secrets.encrypt("proposal", request_id, proposal),
                    fingerprint=fingerprint, status="pending", requested_at=now,
                    expires_at=now + timedelta(seconds=self.cfg.directory_approval_ttl_seconds),
                    domain_controller=preview.user.domain_controller,
                ))
                self._audit(cn, request_id, "requested", actor, target, "attributes",
                            [change.name for change in preview.changes], dc=preview.user.domain_controller)
        except IntegrityError:
            existing = self._command(request_id)
            if existing is None:
                raise
            if existing["approval_id"] != request_id or self._submission_id(existing) is None:
                raise HTTPException(409, "この操作 ID は別の要求に使用されています。") from None
            row = self._approval_row(request_id)
            if row["requester_identity"] != actor.identity or not hmac.compare_digest(row["fingerprint"], fingerprint):
                raise HTTPException(409, "この申請 ID は別の内容に使用されています。") from None
        return self.approval(actor, request_id)

    @workflow()
    def approval(self, actor, request_id):
        if self.cfg.directory_admin_enabled:
            self.sweep()
        row = self._approval_row(request_id)
        self._can_view(row, actor)
        if self.cfg.directory_admin_enabled and row["status"] in {"processing", "unknown"}:
            self.reconcile(row["id"], actor)
            row = self._approval_row(request_id)
        return self._present(row)

    @workflow()
    def list_approvals(self, actor, *, status=None, user_id=None, limit=50, cursor=None):
        if not actor.can_approve and not actor.is_operator:
            raise HTTPException(403, "申請を参照する権限がありません。")
        if self.cfg.directory_admin_enabled:
            self.sweep()
        query = select(approvals)
        filters = [status, str(user_id) if user_id else None, bool(actor.can_approve)]
        if not actor.can_approve:
            query = query.where(approvals.c.requester_identity == actor.identity)
        if status:
            query = query.where(approvals.c.status == status)
        if user_id:
            query = query.where(approvals.c.target_id == str(user_id))
        if cursor:
            try:
                data = self.secrets.decrypt("approval_cursor", actor.identity, cursor.encode("ascii"))
                if data["filters"] != filters or datetime.fromisoformat(data["expires"]) <= self.clock():
                    raise ValueError()
                created = datetime.fromisoformat(data["requested_at"])
                last_id = str(UUID(data["id"]))
            except (InvalidToken, ValueError, KeyError, TypeError, UnicodeError):
                raise HTTPException(422, "取得位置が無効または期限切れです。先頭から再取得してください。") from None
            query = query.where(or_(approvals.c.requested_at < created,
                                   and_(approvals.c.requested_at == created, approvals.c.id < last_id)))
        with self.engine.connect() as cn:
            rows = cn.execute(query.order_by(approvals.c.requested_at.desc(), approvals.c.id.desc())
                              .limit(limit + 1)).mappings().all()
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = self.secrets.encrypt("approval_cursor", actor.identity, {
                "filters": filters, "id": last["id"], "requested_at": iso(last["requested_at"]),
                "expires": (self.clock() + timedelta(minutes=15)).isoformat(),
            }).decode("ascii")
        return ApprovalPage(items=[self.approval(actor, row["id"]) for row in rows[:limit]], next_cursor=next_cursor)

    @workflow()
    def review(self, actor, request_id):
        require_admin(actor)
        self.enabled()
        self.sweep()
        row = self._approval_row(request_id)
        if row["status"] != "pending":
            raise HTTPException(409, "この申請はレビュー可能な状態ではありません。")
        self._require_bound_approval(actor, row)
        attempt = str(uuid4())
        with self.engine.begin() as cn:
            values = {**REVIEW_CLEAR, "review_attempt": attempt}
            if cn.execute(update(approvals).where(
                approvals.c.id == row["id"], approvals.c.status == "pending",
                approvals.c.expires_at > self.clock(),
            ).values(**values)).rowcount != 1:
                raise HTTPException(409, "申請の状態が変わりました。再取得してください。")
        self.require_protocol(actor)
        proposal = self._proposal(row)
        try:
            current = self.call(actor, "GET", "/users/" + row["target_id"], UserDetail)
        except AgentError as error:
            if error.code in {"user_out_of_scope", "not_found", "directory_access_denied"}:
                self._stale_review(actor, row, attempt)
            raise
        if str(current.id) != row["target_id"]:
            raise AgentError(502, "invalid_response")
        changes = UpdateAttributes(
            operation_id=row["id"], expected_version=current.version, confirmed=True, changes=proposal["changes"]
        ).changes
        fields = {attribute.name.casefold(): attribute for attribute in current.attributes}
        unsupported = any(
            (attribute := fields.get(change.name.casefold())) is None
            or not attribute.writable or attribute.special_action is not None
            or attribute.value_state == "write_only"
            or (change.security_descriptor_flags is not None and attribute.syntax != "security_descriptor")
            for change in changes
        )
        if unsupported:
            self._stale_review(actor, row, attempt)
        try:
            preview = self.preview(actor, row["target_id"], current.version, changes)
        except AgentError as error:
            if error.code in {"unknown_or_inapplicable_attribute", "attribute_not_writable",
                              "unsupported_partial_sd_attribute", "security_descriptor_rights",
                              "user_out_of_scope", "not_found", "directory_access_denied",
                              "preview_unreadable_attribute"}:
                self._stale_review(actor, row, attempt)
            raise
        except HTTPException as error:
            if error.status_code == 422:
                self._stale_review(actor, row, attempt)
            raise
        same = (preview.requires_approval and preview.baseline_hash == proposal["baseline_hash"]
                and preview.user.dn == proposal["user"]["dn"]
                and canonical_json([change.model_dump(mode="json") for change in preview.changes])
                == canonical_json(proposal["changes"]))
        now = self.clock()
        token = secrets.token_urlsafe(32) if same else None
        expires = min(aware(row["expires_at"]), now + timedelta(seconds=self.cfg.directory_review_ttl_seconds))
        with self.engine.begin() as cn:
            query = update(approvals).where(approvals.c.id == row["id"], approvals.c.status == "pending",
                                           approvals.c.expires_at > now, approvals.c.review_attempt == attempt)
            values = dict(
                review_token_hash=self.secrets.digest("review:" + row["id"], token),
                review_identity=actor.identity, review_actor_id=actor.id, review_expires_at=expires,
                review_enc=self.secrets.encrypt("review", row["id"], {
                    "version": preview.user.version, "changes": proposal["changes"], "baseline_hash": proposal["baseline_hash"],
                }),
            ) if same else dict(status="stale", completed_at=now, **REVIEW_CLEAR)
            if cn.execute(query.values(**values)).rowcount != 1:
                raise HTTPException(409, "申請の状態が変わりました。再取得してください。")
            if not same:
                cn.execute(update(commands).where(commands.c.id == row["id"], commands.c.state == "pending_approval")
                           .values(state="stale", completed_at=now))
            self._audit(cn, row["id"], "reviewed" if same else "stale", actor, row["target_id"],
                        "attributes", [change.name for change in changes], dc=preview.user.domain_controller,
                        self_approval=row["requester_identity"] == actor.identity)
        return ApprovalReview(request=self._present(self._approval_row(row["id"])), preview=preview,
                              can_approve=same, review_token=token, review_expires_at=iso(expires) if same else None)

    def _stale_review(self, actor, row, attempt):
        with self.engine.begin() as cn:
            if cn.execute(update(approvals).where(
                approvals.c.id == row["id"], approvals.c.status == "pending", approvals.c.review_attempt == attempt,
            ).values(status="stale", completed_at=self.clock(), **REVIEW_CLEAR)).rowcount != 1:
                raise HTTPException(409, "申請の状態が変わりました。再取得してください。")
            cn.execute(update(commands).where(commands.c.id == row["id"], commands.c.state == "pending_approval")
                       .values(state="stale", completed_at=self.clock()))
            self._audit(cn, row["id"], "stale", actor, row["target_id"], "attributes")
        raise HTTPException(409, "対象の属性・権限・構成が変わりました。内容を再確認して新しい申請を作成してください。")

    @workflow(write_intent=True)
    def approve(self, actor, request_id, token):
        require_admin(actor)
        self.enabled()
        self.sweep()
        row = self._approval_row(request_id)
        submission_id = self._require_bound_approval(actor, row)
        now = self.clock()
        digest = self.secrets.digest("review:" + row["id"], token)
        if (row["status"] != "pending" or row["review_identity"] != actor.identity
                or row["review_actor_id"] != actor.id or row["review_expires_at"] is None
                or aware(row["review_expires_at"]) <= now or row["review_token_hash"] is None
                or not hmac.compare_digest(row["review_token_hash"], digest)):
            raise HTTPException(409, "本人の有効な最新レビューが必要です。実行済みの操作は再送できません。")
        reviewed = self.secrets.decrypt("review", row["id"], row["review_enc"])
        self.require_protocol(actor)
        with self.engine.begin() as cn:
            changed = cn.execute(update(approvals).where(
                approvals.c.id == row["id"], approvals.c.status == "pending", approvals.c.expires_at > self.clock(),
                approvals.c.review_token_hash == digest, approvals.c.review_identity == actor.identity,
                approvals.c.review_actor_id == actor.id, approvals.c.review_expires_at > self.clock(),
            ).values(status="processing", approved_by=actor.id, approved_identity=actor.identity,
                     approved_by_name=actor.name, approved_at=self.clock(), **REVIEW_CLEAR)).rowcount
            if changed != 1:
                raise HTTPException(409, "レビューが更新・消費されたか、申請の状態が変わりました。")
            if cn.execute(update(commands).where(
                commands.c.id == row["id"], commands.c.state == "pending_approval",
                commands.c.submission_id == submission_id, commands.c.submission_started_at.is_(None),
            ).values(state="processing", actor_id=actor.id, actor_identity=actor.identity)).rowcount != 1:
                raise HTTPException(409, "この操作は既に処理されています。")
            self._audit(cn, row["id"], "approved_and_claimed", actor, row["target_id"], "attributes",
                        [change["name"] for change in reviewed["changes"]],
                        self_approval=row["requester_identity"] == actor.identity, executor_id=actor.id)
        payload = {
            "operation_id": row["id"], "expected_version": reviewed["version"], "confirmed": True,
            "changes": reviewed["changes"], "approval_context": {
                "request_id": row["id"], "requester_id": row["requester_id"], "approver_id": actor.id,
            },
        }
        self._submit(actor, row["id"], "/users/" + row["target_id"] + "/attributes", payload)
        return self._present(self._approval_row(row["id"]))

    @workflow()
    def close_approval(self, actor, request_id, *, reject=False, reason=None):
        if reject:
            require_admin(actor)
        self.enabled()
        self.sweep()
        row = self._approval_row(request_id)
        if not reject and row["requester_identity"] != actor.identity:
            raise HTTPException(403, "申請者だけが取り消せます。")
        status = "rejected" if reject else "cancelled"
        with self.engine.begin() as cn:
            if cn.execute(update(approvals).where(
                approvals.c.id == row["id"], approvals.c.status == "pending", approvals.c.expires_at > self.clock()
            ).values(status=status, completed_at=self.clock(),
                     decision_enc=self.secrets.encrypt("decision", row["id"], {"reason": reason}) if reject else None,
                     **REVIEW_CLEAR)).rowcount != 1:
                raise HTTPException(409, "実行開始済み、または終了した申請は変更できません。")
            cn.execute(update(commands).where(commands.c.id == row["id"], commands.c.state == "pending_approval")
                       .values(state=status, completed_at=self.clock()))
            self._audit(cn, row["id"], status, actor, row["target_id"], "attributes")
        return self._present(self._approval_row(row["id"]))

    def sweep(self):
        now = self.clock()
        with self.engine.begin() as cn:
            expired_ids = select(approvals.c.id).where(approvals.c.status == "pending", approvals.c.expires_at <= now)
            cn.execute(update(commands).where(commands.c.id.in_(expired_ids), commands.c.state == "pending_approval")
                       .values(state="expired", completed_at=now))
            cn.execute(update(approvals).where(approvals.c.status == "pending", approvals.c.expires_at <= now)
                       .values(status="expired", completed_at=now, **REVIEW_CLEAR))
            cn.execute(update(approvals).where(approvals.c.review_expires_at <= now).values(**REVIEW_CLEAR))
            cn.execute(update(reset_secrets).where(reset_secrets.c.expires_at <= now).values(secret_enc=None))
            expire_cloud_recovery(cn, now)
