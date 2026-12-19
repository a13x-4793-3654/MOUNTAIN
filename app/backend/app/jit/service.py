from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import HEARTBEAT_FRESH_SECONDS, MIN_MINUTES
from .common import (
    JitError, append_audit, approval_digest, aware, clean_text, csv_guids, definition_content,
    definition_digest, guid, jst, notify, request_digest, stamp, utcnow, verify_audit_chain,
)
from .schema import (
    OPEN_STATUSES, alerts, assignments, audit, definition_versions, definitions, evidence, outbox,
    requests, role_catalog, standing, worker_state,
)
from .tokens import StepUpError, check_fresh, token_identity

logger = logging.getLogger("mountain.jit")
_ADDRESS = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")
MAX_OUTBOX_ATTEMPTS = 8


def address_list(value: str) -> list[str]:
    result = []
    for part in (value or "").split(","):
        part = part.strip()
        if part and len(part) <= 254 and _ADDRESS.fullmatch(part) and part.lower() not in (r.lower() for r in result):
            result.append(part)
    return result


def _iso(value):
    return stamp(value) if value else None


class JitService:
    def __init__(self, engine, cfg, directory, verifier, *, clock=utcnow):
        self.engine = engine
        self.cfg = cfg
        self.directory = directory
        self.verifier = verifier
        self.clock = clock

    # ---------- identity and step-up ----------
    @property
    def protected_ids(self) -> set[str]:
        return set(csv_guids(self.cfg.jit_protected_user_ids))

    @staticmethod
    def actor(claims: dict) -> dict:
        oid = guid(claims.get("oid"))
        if not oid:
            raise JitError("identity_invalid", 401)
        upn = claims.get("preferred_username") or claims.get("upn") or claims.get("unique_name") or ""
        name = claims.get("name") or upn or oid
        return {"oid": oid, "name": str(name)[:256], "upn": str(upn)[:320] or None}

    def memberships(self, actor: dict, group_ids, claims: dict) -> set[str]:
        wanted = {g for g in group_ids if g}
        if not wanted:
            return set()
        if self.directory is not None and self.directory.configured:
            return self.directory.member_groups(actor["oid"], sorted(wanted))
        groups = claims.get("groups")
        if not isinstance(groups, list):
            raise JitError("membership_unavailable", 503)
        return {g for g in (guid(v) for v in groups) if g in wanted}

    def is_admin(self, actor: dict, claims: dict) -> bool:
        admin_group = guid(self.cfg.jit_admin_group_id)
        return bool(admin_group) and admin_group in self.memberships(actor, [admin_group], claims)

    def step_up(self, token: str) -> tuple[dict, dict]:
        try:
            claims = self.verifier.verify(token)
            check_fresh(claims, max_age=self.cfg.jit_step_up_max_age_seconds, now=self.clock())
        except StepUpError as error:
            raise JitError(error.code, 401) from None
        with self.engine.connect() as cn:
            row = cn.execute(select(worker_state.c.policy_ok).where(worker_state.c.id == 1)).first()
        if not row or row.policy_ok is not True:
            # The worker would reject this evidence anyway; fail early with a clear reason.
            raise JitError("step_up_policy_unverified", 409)
        return claims, token_identity(token, claims)

    def _record_evidence(self, cn, purpose: str, subject: str, actor: dict, digest: str, token: str,
                         identity: dict, now) -> str:
        if cn.execute(select(evidence.c.id).where(evidence.c.uti == identity["uti"])).first():
            raise JitError("step_up_reused", 409)
        evidence_id = str(uuid4())
        cn.execute(insert(evidence).values(
            id=evidence_id, purpose=purpose, subject=subject, actor_oid=actor["oid"], content_sha256=digest,
            token=token, token_sha256=identity["token_sha256"], uti=identity["uti"],
            issued_at=datetime.fromtimestamp(identity["iat"], timezone.utc), acrs=identity["acrs"],
            amr=identity["amr"], recorded_at=now,
        ))
        return evidence_id

    # ---------- reads ----------
    def _catalog(self, cn) -> dict[str, dict]:
        return {r.role_id: {"id": r.role_id, "name": r.display_name, "privileged": r.is_privileged}
                for r in cn.execute(select(role_catalog))}

    def _versions(self, cn, only_enabled: bool) -> list[dict]:
        query = select(definitions, definition_versions.c.content, definition_versions.c.attestation,
                       definition_versions.c.attest_error, definition_versions.c.created_by_name).join(
            definition_versions, and_(definition_versions.c.definition_id == definitions.c.id,
                                      definition_versions.c.version == definitions.c.current_version))
        if only_enabled:
            query = query.where(definitions.c.enabled.is_(True))
        result = []
        for row in cn.execute(query.order_by(definitions.c.name)):
            content = json.loads(row.content)
            result.append({"id": row.id, "version": row.current_version, "enabled": row.enabled,
                           "attested": bool(row.attestation), "attest_error": row.attest_error,
                           "updated_at": _iso(row.updated_at), "updated_by_name": row.created_by_name,
                           "content": content})
        return result

    def _version_content(self, cn, definition_id: str, version: int) -> dict | None:
        row = cn.execute(select(definition_versions.c.content).where(and_(
            definition_versions.c.definition_id == definition_id,
            definition_versions.c.version == version))).first()
        return json.loads(row.content) if row else None

    def worker_status(self, cn) -> dict:
        row = cn.execute(select(worker_state).where(worker_state.c.id == 1)).first()
        now = self.clock()
        heartbeat = aware(row.heartbeat_at) if row else None
        return {
            "healthy": bool(heartbeat and (now - heartbeat).total_seconds() <= HEARTBEAT_FRESH_SECONDS),
            "heartbeat_at": _iso(heartbeat),
            "last_success_at": _iso(row.last_success_at) if row else None,
            "last_reconcile_at": _iso(row.last_reconcile_at) if row else None,
            "last_catalog_at": _iso(row.last_catalog_at) if row else None,
            "policy_ok": row.policy_ok if row else None,
            "policy_checked_at": _iso(row.policy_checked_at) if row else None,
            "policy_error": row.policy_error if row else None,
            "last_error_code": row.last_error_code if row else None,
        }

    def _request_view(self, row, names: dict, catalog: dict, content: dict | None) -> dict:
        roles = (content or {}).get("role_ids", [])
        now = self.clock()
        return {
            "id": row.id, "definition_id": row.definition_id, "definition_name": names.get(row.definition_id),
            "definition_version": row.definition_version,
            "roles": [catalog.get(r, {"id": r, "name": r, "privileged": None}) for r in roles],
            "requester_oid": row.requester_oid, "requester_upn": row.requester_upn,
            "requester_name": row.requester_name, "justification": row.justification,
            "minutes": row.minutes, "status": row.status, "created_at": _iso(row.created_at),
            "approval_deadline": _iso(row.approval_deadline),
            "approval_overdue": row.status == "pending" and aware(row.approval_deadline) <= now,
            "decided_at": _iso(row.decided_at), "approver_name": row.approver_name,
            "approver_upn": row.approver_upn, "decision_comment": row.decision_comment,
            "self_approved": bool(row.approver_oid and row.approver_oid == row.requester_oid),
            "activated_at": _iso(row.activated_at), "expires_at": _iso(row.expires_at),
            "end_requested_at": _iso(row.end_requested_at), "end_requested_by_name": row.end_requested_by_name,
            "end_reason": row.end_reason, "ended_at": _iso(row.ended_at), "failure_code": row.failure_code,
        }

    def _request_views(self, cn, rows) -> list[dict]:
        catalog = self._catalog(cn)
        names = {r.id: r.name for r in cn.execute(select(definitions.c.id, definitions.c.name))}
        cache: dict = {}
        views = []
        for row in rows:
            key = (row.definition_id, row.definition_version)
            if key not in cache:
                cache[key] = self._version_content(cn, *key)
            views.append(self._request_view(row, names, catalog, cache[key]))
        return views

    def overview(self, actor: dict, claims: dict) -> dict:
        with self.engine.connect() as cn:
            defs = self._versions(cn, only_enabled=True)
            catalog = self._catalog(cn)
            global_excluded = guid(self.cfg.jit_excluded_group_id)
            admin_group = guid(self.cfg.jit_admin_group_id)
            wanted = {global_excluded, admin_group}
            for d in defs:
                c = d["content"]
                wanted.update([c["eligible_group_id"], c["approver_group_id"], *c["exclude_group_ids"]])
            member = self.memberships(actor, wanted, claims)
            protected = actor["oid"] in self.protected_ids
            available, approver_of = [], {}
            for d in defs:
                c = d["content"]
                if c["approver_group_id"] in member:
                    approver_of[d["id"]] = c
                blocked = protected or global_excluded in member or bool(set(c["exclude_group_ids"]) & member)
                if c["eligible_group_id"] in member and not blocked:
                    available.append({
                        "id": d["id"], "version": d["version"], "name": c["name"],
                        "description": c["description"], "attested": d["attested"],
                        "roles": [catalog.get(r, {"id": r, "name": r, "privileged": None}) for r in c["role_ids"]],
                        "default_minutes": c["default_minutes"], "max_minutes": c["max_minutes"],
                        "allow_self_approval": c["allow_self_approval"],
                        "can_self_approve": c["allow_self_approval"] and c["approver_group_id"] in member,
                        "revoke_sessions": c["revoke_sessions"],
                    })
            mine = cn.execute(select(requests).where(requests.c.requester_oid == actor["oid"])
                              .order_by(requests.c.created_at.desc()).limit(30)).all()
            pending = []
            if approver_of:
                rows = cn.execute(select(requests).where(and_(
                    requests.c.status == "pending", requests.c.definition_id.in_(list(approver_of))))
                    .order_by(requests.c.created_at)).all()
                pending = [r for r in rows if r.requester_oid != actor["oid"]
                           or approver_of[r.definition_id]["allow_self_approval"]]
            return {
                "me": {"oid": actor["oid"], "name": actor["name"], "upn": actor["upn"],
                       "is_admin": bool(admin_group) and admin_group in member, "is_approver": bool(approver_of),
                       "protected": protected},
                "limits": {"max_minutes": self.cfg.jit_max_minutes, "min_minutes": MIN_MINUTES,
                           "approval_timeout_minutes": self.cfg.jit_approval_timeout_minutes,
                           "step_up_max_age_seconds": self.cfg.jit_step_up_max_age_seconds},
                "definitions": available,
                "my_requests": self._request_views(cn, mine),
                "approvals": self._request_views(cn, pending),
                "worker": self.worker_status(cn),
            }

    # ---------- definitions ----------
    def admin_definitions(self) -> dict:
        with self.engine.connect() as cn:
            defs = self._versions(cn, only_enabled=False)
            catalog = self._catalog(cn)
        groups = set()
        for d in defs:
            c = d["content"]
            groups.update([c["eligible_group_id"], c["approver_group_id"], *c["exclude_group_ids"]])
        names = {}
        if groups and self.directory is not None and self.directory.configured:
            try:
                names = self.directory.group_names(sorted(groups))
            except JitError:
                names = {}
        return {"definitions": defs, "group_names": names,
                "roles": sorted(catalog.values(), key=lambda r: (not r["privileged"], r["name"]))}

    def save_definition(self, actor: dict, token: str, body: dict, definition_id: str | None = None) -> dict:
        claims, identity = self.step_up(token)
        if guid(claims.get("oid")) != actor["oid"]:
            raise JitError("identity_mismatch", 401)
        content = definition_content(body, max_minutes=self.cfg.jit_max_minutes)
        now = self.clock()
        if self.directory is not None and self.directory.configured:
            groups = [content["eligible_group_id"], content["approver_group_id"], *content["exclude_group_ids"]]
            if any(v is None for v in self.directory.group_names(groups).values()):
                raise JitError("definition_group_not_found")
        try:
            with self.engine.begin() as cn:
                catalog = self._catalog(cn)
                if catalog and any(r not in catalog for r in content["role_ids"]):
                    raise JitError("definition_role_unknown")
                if definition_id is None:
                    definition_id, version, action = str(uuid4()), 1, "definition.create"
                    cn.execute(insert(definitions).values(
                        id=definition_id, name=content["name"], enabled=content["enabled"], current_version=1,
                        created_at=now, created_by=actor["oid"], updated_at=now, updated_by=actor["oid"]))
                else:
                    definition_id = guid(definition_id)
                    row = cn.execute(select(definitions).where(definitions.c.id == definition_id)
                                     .with_for_update()).first() if definition_id else None
                    if row is None:
                        raise JitError("definition_not_found", 404)
                    if body.get("version") != row.current_version:
                        raise JitError("definition_conflict", 409)
                    version, action = row.current_version + 1, "definition.update"
                    changed = cn.execute(update(definitions).where(and_(
                        definitions.c.id == definition_id, definitions.c.current_version == row.current_version))
                        .values(name=content["name"], enabled=content["enabled"], current_version=version,
                                updated_at=now, updated_by=actor["oid"])).rowcount
                    if changed != 1:
                        raise JitError("definition_conflict", 409)
                digest = definition_digest(definition_id, version, content)
                evidence_id = self._record_evidence(cn, "definition", f"definition:{definition_id}:{version}",
                                                    actor, digest, token, identity, now)
                cn.execute(insert(definition_versions).values(
                    definition_id=definition_id, version=version, content=json.dumps(content, ensure_ascii=False),
                    content_sha256=digest, created_at=now, created_by=actor["oid"],
                    created_by_name=actor["name"], evidence_id=evidence_id))
                append_audit(cn, action, actor_oid=actor["oid"], actor_name=actor["name"],
                             definition_id=definition_id, detail={"version": version, "content": content}, at=now)
                if version > 1:
                    self._cancel_for_definition(cn, definition_id, now, actor)
                notify(cn, f"[MOUNTAIN JIT] 定義を{'作成' if version == 1 else '更新'}: {content['name']}", [
                    f"定義: {content['name']} (版 {version})", f"操作者: {actor['name']} ({actor['upn'] or actor['oid']})",
                    f"ロール: {', '.join(content['role_ids'])}", f"最大時間: {content['max_minutes']} 分",
                    f"自己承認: {'許可' if content['allow_self_approval'] else '不可'}",
                    f"有効: {'はい' if content['enabled'] else 'いいえ'}",
                ], at=now)
        except IntegrityError:
            raise JitError("definition_conflict", 409) from None
        return {"id": definition_id, "version": version}

    def _cancel_for_definition(self, cn, definition_id: str, now, actor: dict) -> None:
        rows = cn.execute(select(requests.c.id, requests.c.requester_upn).where(and_(
            requests.c.definition_id == definition_id, requests.c.status.in_(("pending", "approved")),
            requests.c.end_requested_at.is_(None)))).all()
        for row in rows:
            changed = cn.execute(update(requests).where(and_(
                requests.c.id == row.id, requests.c.status.in_(("pending", "approved"))))
                .values(status="cancelled", failure_code="definition_changed", ended_at=now, updated_at=now)).rowcount
            if changed:
                self._clear_tokens(cn, row.id)
                append_audit(cn, "request.cancelled", actor_oid=actor["oid"], actor_name=actor["name"],
                             request_id=row.id, definition_id=definition_id,
                             detail={"reason": "definition_changed"}, at=now)
                notify(cn, "[MOUNTAIN JIT] 申請を取り消しました（定義の変更）",
                       [f"申請ID: {row.id}", "定義が変更されたため、未処理の申請を取り消しました。再度申請してください。"],
                       requester=row.requester_upn, channel=False, at=now)

    @staticmethod
    def _clear_tokens(cn, request_id: str) -> None:
        row = cn.execute(select(requests.c.request_evidence_id, requests.c.approval_evidence_id)
                         .where(requests.c.id == request_id)).first()
        ids = [i for i in (row.request_evidence_id, row.approval_evidence_id) if i] if row else []
        if ids:
            cn.execute(update(evidence).where(evidence.c.id.in_(ids)).values(token=None))

    # ---------- requests ----------
    def _eligible(self, actor: dict, content: dict, claims: dict) -> set[str]:
        global_excluded = guid(self.cfg.jit_excluded_group_id)
        groups = {content["eligible_group_id"], content["approver_group_id"], global_excluded,
                  *content["exclude_group_ids"]}
        member = self.memberships(actor, groups, claims)
        if actor["oid"] in self.protected_ids:
            raise JitError("requester_protected", 403)
        if content["eligible_group_id"] not in member:
            raise JitError("requester_not_eligible", 403)
        if global_excluded in member or set(content["exclude_group_ids"]) & member:
            raise JitError("requester_excluded", 403)
        return member

    def create_request(self, actor: dict, token: str, body: dict, claims_for_groups: dict) -> dict:
        claims, identity = self.step_up(token)
        if guid(claims.get("oid")) != actor["oid"]:
            raise JitError("identity_mismatch", 401)
        definition_id = guid(body.get("definition_id")) if isinstance(body, dict) else None
        minutes = body.get("minutes") if isinstance(body, dict) else None
        justification = clean_text(body.get("justification"), minimum=10, maximum=1000, multiline=True) \
            if isinstance(body, dict) else None
        self_approve = body.get("self_approve", False) if isinstance(body, dict) else False
        if not definition_id or justification is None or not isinstance(self_approve, bool):
            raise JitError("request_invalid")
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            raise JitError("request_minutes_invalid")
        now = self.clock()
        with self.engine.connect() as cn:
            row = cn.execute(select(definitions, definition_versions.c.content, definition_versions.c.attestation)
                             .join(definition_versions, and_(
                                 definition_versions.c.definition_id == definitions.c.id,
                                 definition_versions.c.version == definitions.c.current_version))
                             .where(definitions.c.id == definition_id)).first()
        if row is None:
            raise JitError("definition_not_found", 404)
        content = json.loads(row.content)
        if not row.enabled or not content["enabled"]:
            raise JitError("definition_disabled", 409)
        if not row.attestation:
            raise JitError("definition_not_attested", 409)
        if not MIN_MINUTES <= minutes <= min(content["max_minutes"], self.cfg.jit_max_minutes):
            raise JitError("request_minutes_invalid")
        member = self._eligible(actor, content, claims_for_groups)
        if self_approve and not (content["allow_self_approval"] and content["approver_group_id"] in member):
            raise JitError("self_approval_forbidden", 403)
        request_id = str(uuid4())
        roles = set(content["role_ids"])
        with self.engine.begin() as cn:
            open_rows = cn.execute(select(requests.c.definition_id, requests.c.definition_version).where(and_(
                requests.c.requester_oid == actor["oid"], requests.c.status.in_(OPEN_STATUSES)))).all()
            for other in open_rows:
                other_content = self._version_content(cn, other.definition_id, other.definition_version) or {}
                if other.definition_id == definition_id or roles & set(other_content.get("role_ids", [])):
                    raise JitError("request_overlaps", 409)
            digest = request_digest(request_id, definition_id, row.current_version, actor["oid"], minutes,
                                    justification, self_approve)
            evidence_id = self._record_evidence(cn, "request", f"request:{request_id}", actor, digest, token,
                                                identity, now)
            values = dict(
                id=request_id, definition_id=definition_id, definition_version=row.current_version,
                requester_oid=actor["oid"], requester_upn=actor["upn"], requester_name=actor["name"],
                justification=justification, minutes=minutes, self_approve=self_approve, status="pending",
                created_at=now, approval_deadline=now + timedelta(minutes=self.cfg.jit_approval_timeout_minutes),
                request_evidence_id=evidence_id, updated_at=now)
            if self_approve:
                # One fresh step-up of the requester, who is also an approver of a definition
                # that allows self-approval, authorises both steps. The worker re-checks this.
                values.update(status="approved", decided_at=now, approver_oid=actor["oid"],
                              approver_upn=actor["upn"], approver_name=actor["name"],
                              decision_comment="自己承認", approval_evidence_id=evidence_id)
            cn.execute(insert(requests).values(**values))
            append_audit(cn, "request.create", actor_oid=actor["oid"], actor_name=actor["name"],
                         request_id=request_id, definition_id=definition_id,
                         detail={"minutes": minutes, "justification": justification,
                                 "definition_version": row.current_version, "roles": sorted(roles),
                                 "self_approved": self_approve, "amr": identity["amr"]}, at=now)
            if self_approve:
                append_audit(cn, "request.approve", actor_oid=actor["oid"], actor_name=actor["name"],
                             request_id=request_id, definition_id=definition_id,
                             detail={"self_approval": True}, at=now)
            notify(cn, f"[MOUNTAIN JIT] {'自己承認済み' if self_approve else '承認待ち'}: {content['name']}", [
                f"申請者: {actor['name']} ({actor['upn'] or actor['oid']})", f"定義: {content['name']}",
                f"ロール: {', '.join(sorted(roles))}", f"時間: {minutes} 分", f"理由: {justification}",
                f"申請ID: {request_id}",
                "自己承認のため、まもなく付与されます。" if self_approve
                else f"承認期限: {jst(values['approval_deadline'])}",
            ], requester=actor["upn"], at=now)
        return {"id": request_id, "status": values["status"]}

    def _load_pending(self, cn, request_id: str):
        request_id = guid(request_id)
        row = cn.execute(select(requests).where(requests.c.id == request_id).with_for_update()).first() \
            if request_id else None
        if row is None:
            raise JitError("request_not_found", 404)
        return row

    def approve(self, actor: dict, token: str, request_id: str, body: dict, claims_for_groups: dict) -> dict:
        claims, identity = self.step_up(token)
        if guid(claims.get("oid")) != actor["oid"]:
            raise JitError("identity_mismatch", 401)
        comment = clean_text((body or {}).get("comment", ""), maximum=500, multiline=True)
        if comment is None:
            raise JitError("comment_invalid")
        now = self.clock()
        with self.engine.begin() as cn:
            row = self._load_pending(cn, request_id)
            if row.status != "pending":
                raise JitError("request_not_pending", 409)
            if aware(row.approval_deadline) <= now:
                self._expire(cn, row, now)
                return {"id": row.id, "status": "expired"}
            current = cn.execute(select(definitions.c.current_version, definitions.c.enabled)
                                 .where(definitions.c.id == row.definition_id)).first()
            content = self._version_content(cn, row.definition_id, row.definition_version)
            if current is None or content is None or current.current_version != row.definition_version \
                    or not current.enabled:
                raise JitError("definition_changed", 409)
            if content["approver_group_id"] not in self.memberships(actor, [content["approver_group_id"]],
                                                                     claims_for_groups):
                raise JitError("approver_not_allowed", 403)
            if actor["oid"] == row.requester_oid and not content["allow_self_approval"]:
                raise JitError("self_approval_forbidden", 403)
            evidence_id = self._record_evidence(cn, "approval", f"approval:{row.id}", actor,
                                                approval_digest(row.id, actor["oid"]), token, identity, now)
            cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "pending"))
                       .values(status="approved", decided_at=now, approver_oid=actor["oid"],
                               approver_upn=actor["upn"], approver_name=actor["name"],
                               decision_comment=comment or None, approval_evidence_id=evidence_id,
                               updated_at=now))
            append_audit(cn, "request.approve", actor_oid=actor["oid"], actor_name=actor["name"],
                         request_id=row.id, definition_id=row.definition_id,
                         detail={"comment": comment, "self_approval": actor["oid"] == row.requester_oid,
                                 "amr": identity["amr"]}, at=now)
            notify(cn, f"[MOUNTAIN JIT] 承認: {content['name']}", [
                f"申請者: {row.requester_name} ({row.requester_upn or row.requester_oid})",
                f"承認者: {actor['name']} ({actor['upn'] or actor['oid']})", f"申請ID: {row.id}",
                "まもなく付与されます。付与・終了時にも通知します。",
            ], requester=row.requester_upn, at=now)
        return {"id": row.id, "status": "approved"}

    def _expire(self, cn, row, now) -> None:
        cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "pending"))
                   .values(status="expired", ended_at=now, updated_at=now))
        self._clear_tokens(cn, row.id)
        append_audit(cn, "request.expired", actor_type="system", request_id=row.id,
                     definition_id=row.definition_id, detail={}, at=now)

    def reject(self, actor: dict, request_id: str, body: dict, claims_for_groups: dict) -> dict:
        comment = clean_text((body or {}).get("comment", ""), minimum=1, maximum=500, multiline=True)
        if comment is None:
            raise JitError("comment_required")
        now = self.clock()
        with self.engine.begin() as cn:
            row = self._load_pending(cn, request_id)
            if row.status != "pending":
                raise JitError("request_not_pending", 409)
            content = self._version_content(cn, row.definition_id, row.definition_version) or {}
            group = content.get("approver_group_id")
            if not group or group not in self.memberships(actor, [group], claims_for_groups):
                raise JitError("approver_not_allowed", 403)
            cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "pending"))
                       .values(status="rejected", decided_at=now, approver_oid=actor["oid"],
                               approver_upn=actor["upn"], approver_name=actor["name"],
                               decision_comment=comment, ended_at=now, updated_at=now))
            self._clear_tokens(cn, row.id)
            append_audit(cn, "request.reject", actor_oid=actor["oid"], actor_name=actor["name"],
                         request_id=row.id, definition_id=row.definition_id, detail={"comment": comment}, at=now)
            notify(cn, "[MOUNTAIN JIT] 却下されました", [
                f"申請ID: {row.id}", f"承認者: {actor['name']}", f"コメント: {comment}",
            ], requester=row.requester_upn, at=now)
        return {"id": row.id, "status": "rejected"}

    def cancel(self, actor: dict, request_id: str) -> dict:
        now = self.clock()
        with self.engine.begin() as cn:
            row = self._load_pending(cn, request_id)
            if row.requester_oid != actor["oid"]:
                raise JitError("request_not_owner", 403)
            if row.status != "pending":
                raise JitError("request_not_pending", 409)
            cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "pending"))
                       .values(status="cancelled", ended_at=now, updated_at=now))
            self._clear_tokens(cn, row.id)
            append_audit(cn, "request.cancel", actor_oid=actor["oid"], actor_name=actor["name"],
                         request_id=row.id, definition_id=row.definition_id, detail={}, at=now)
        return {"id": row.id, "status": "cancelled"}

    def end(self, actor: dict, request_id: str, body: dict, claims_for_groups: dict) -> dict:
        now = self.clock()
        with self.engine.begin() as cn:
            row = self._load_pending(cn, request_id)
            if row.requester_oid == actor["oid"]:
                reason = "returned"
            elif self.is_admin(actor, claims_for_groups):
                reason = "revoked"
            else:
                raise JitError("request_not_owner", 403)
            comment = clean_text((body or {}).get("comment", ""), maximum=500, multiline=True)
            if comment is None or (reason == "revoked" and not comment):
                raise JitError("comment_required")
            if row.status not in ("approved", "activating", "active") or row.end_requested_at is not None:
                raise JitError("request_not_active", 409)
            cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.end_requested_at.is_(None)))
                       .values(end_requested_at=now, end_requested_by=actor["oid"],
                               end_requested_by_name=actor["name"], end_reason=reason, updated_at=now))
            append_audit(cn, "request.end_requested", actor_oid=actor["oid"], actor_name=actor["name"],
                         request_id=row.id, definition_id=row.definition_id,
                         detail={"reason": reason, "comment": comment}, at=now)
            if reason == "revoked":
                notify(cn, "[MOUNTAIN JIT] 管理者が権限を取り消しました", [
                    f"申請ID: {row.id}", f"対象: {row.requester_name}", f"操作者: {actor['name']}",
                    f"理由: {comment}",
                ], requester=row.requester_upn, at=now)
        return {"id": row.id, "end_reason": reason}

    # ---------- administration ----------
    def admin_requests(self, status: str | None, offset: int, limit: int) -> dict:
        with self.engine.connect() as cn:
            query = select(requests)
            count = select(func.count()).select_from(requests)
            if status == "open":
                query = query.where(requests.c.status.in_(OPEN_STATUSES))
                count = count.where(requests.c.status.in_(OPEN_STATUSES))
            elif status:
                query = query.where(requests.c.status == status)
                count = count.where(requests.c.status == status)
            rows = cn.execute(query.order_by(requests.c.created_at.desc()).offset(offset).limit(limit)).all()
            views = self._request_views(cn, rows)
            ids = [v["id"] for v in views]
            by_request: dict = {}
            if ids:
                for a in cn.execute(select(assignments).where(assignments.c.request_id.in_(ids))):
                    by_request.setdefault(a.request_id, []).append({
                        "role_id": a.role_id, "status": a.status, "assignment_id": a.assignment_id,
                        "created_at": _iso(a.created_at), "removed_at": _iso(a.removed_at),
                        "checked_at": _iso(a.checked_at), "error_code": a.error_code})
            for view in views:
                view["assignments"] = by_request.get(view["id"], [])
            return {"total": cn.execute(count).scalar_one(), "offset": offset, "items": views}

    def admin_audit(self, offset: int, limit: int) -> dict:
        with self.engine.connect() as cn:
            total = cn.execute(select(func.count()).select_from(audit)).scalar_one()
            rows = cn.execute(select(audit).order_by(audit.c.seq.desc()).offset(offset).limit(limit)).all()
            chain = verify_audit_chain(cn)
        return {"total": total, "offset": offset, "chain": chain, "items": [{
            "seq": r.seq, "at": _iso(r.at), "actor_type": r.actor_type, "actor_name": r.actor_name,
            "action": r.action, "request_id": r.request_id, "definition_id": r.definition_id,
            "detail": json.loads(r.detail),
        } for r in rows]}

    def admin_monitor(self) -> dict:
        with self.engine.connect() as cn:
            catalog = self._catalog(cn)
            alert_rows = cn.execute(select(alerts).order_by(
                alerts.c.acknowledged_at.is_(None).desc(), alerts.c.at.desc()).limit(100)).all()
            standing_rows = cn.execute(select(standing).where(standing.c.status != "gone")
                                       .order_by(standing.c.role_id, standing.c.principal_name)).all()
            active = cn.execute(select(requests).where(requests.c.status.in_(("approved", "activating", "active")))
                                .order_by(requests.c.expires_at)).all()
            queue = cn.execute(select(outbox.c.status, func.count()).group_by(outbox.c.status)).all()
            return {
                "worker": self.worker_status(cn),
                "alerts": [{
                    "id": a.id, "at": _iso(a.at), "kind": a.kind, "severity": a.severity, "message": a.message,
                    "request_id": a.request_id, "acknowledged_at": _iso(a.acknowledged_at),
                    "acknowledged_by_name": a.acknowledged_by_name} for a in alert_rows],
                "standing": [{
                    "assignment_id": s.assignment_id, "role_id": s.role_id,
                    "role_name": catalog.get(s.role_id, {}).get("name", s.role_id),
                    "principal_id": s.principal_id, "principal_type": s.principal_type,
                    "principal_name": s.principal_name, "principal_upn": s.principal_upn,
                    "protected": s.principal_id in self.protected_ids, "status": s.status,
                    "first_seen": _iso(s.first_seen), "last_seen": _iso(s.last_seen)} for s in standing_rows],
                "active": self._request_views(cn, active),
                "outbox": {r[0]: r[1] for r in queue},
            }

    def acknowledge_alert(self, actor: dict, alert_id: str) -> dict:
        alert_id = guid(alert_id)
        now = self.clock()
        with self.engine.begin() as cn:
            changed = cn.execute(update(alerts).where(and_(alerts.c.id == alert_id, alerts.c.acknowledged_at.is_(None)))
                                 .values(acknowledged_at=now, acknowledged_by=actor["oid"],
                                         acknowledged_by_name=actor["name"])).rowcount if alert_id else 0
            if not changed:
                raise JitError("alert_not_found", 404)
            append_audit(cn, "alert.acknowledged", actor_oid=actor["oid"], actor_name=actor["name"],
                         detail={"alert_id": alert_id}, at=now)
        return {"id": alert_id}

    # ---------- outbox ----------
    def process_outbox(self, limit: int = 20) -> int:
        """Delivers queued mail and session revocations with the API's own credential."""
        now = self.clock()
        with self.engine.connect() as cn:
            due = cn.execute(select(outbox).where(and_(outbox.c.status == "pending", outbox.c.next_attempt_at <= now))
                             .order_by(outbox.c.created_at).limit(limit)).all()
        handled = 0
        for item in due:
            with self.engine.begin() as cn:
                claimed = cn.execute(update(outbox).where(and_(
                    outbox.c.id == item.id, outbox.c.status == "pending", outbox.c.next_attempt_at <= now))
                    .values(next_attempt_at=now + timedelta(minutes=5))).rowcount
            if not claimed:
                continue
            handled += 1
            error = None
            try:
                self._deliver(item.kind, json.loads(item.payload))
            except JitError as exc:
                error = exc.code
            except Exception:  # noqa: BLE001 - never log provider text
                error = "delivery_fault"
            attempts = item.attempts + 1
            with self.engine.begin() as cn:
                if error is None or error in ("no_recipients", "mail_disabled"):
                    cn.execute(update(outbox).where(outbox.c.id == item.id).values(
                        status="done", done_at=self.clock(), attempts=attempts, last_error=error))
                elif attempts >= MAX_OUTBOX_ATTEMPTS:
                    cn.execute(update(outbox).where(outbox.c.id == item.id).values(
                        status="failed", attempts=attempts, last_error=error))
                    logger.error("jit operation=outbox_failed kind=%s code=%s", item.kind, error)
                else:
                    cn.execute(update(outbox).where(outbox.c.id == item.id).values(
                        attempts=attempts, last_error=error,
                        next_attempt_at=self.clock() + timedelta(minutes=min(60, 2 ** attempts))))
        return handled

    def _deliver(self, kind: str, payload: dict) -> None:
        if kind == "revoke_sessions":
            oid = guid(payload.get("user_id"))
            if not oid or self.directory is None or not self.directory.configured:
                raise JitError("revoke_unavailable", 503)
            self.directory.revoke_sessions(oid)
            return
        sender = self.cfg.jit_mail_from or self.cfg.brew_mail_from
        if not sender or self.directory is None or not self.directory.configured:
            raise JitError("mail_disabled")
        recipients = []
        if "channel" in payload.get("audience", []):
            recipients += address_list(self.cfg.jit_notify_email_to) + address_list(self.cfg.jit_notify_teams_email_to)
        if "requester" in payload.get("audience", []):
            recipients += address_list(payload.get("requester") or "")
        unique = []
        for r in recipients:
            if r.lower() not in (u.lower() for u in unique):
                unique.append(r)
        if not unique:
            raise JitError("no_recipients")
        self.directory.send_mail(sender, unique, str(payload.get("subject", "")), str(payload.get("body", "")))
