from __future__ import annotations

import hmac
import json
import logging
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, func, insert, or_, select, update

from . import (
    ACTIVATION_GRACE_SECONDS, ALWAYS_MONITORED_ROLES, CATALOG_SECONDS, CLOCK_SKEW_SECONDS, MIN_MINUTES,
    POLICY_CHECK_SECONDS, RECONCILE_SECONDS, REMOVAL_ALERT_SECONDS, REMOVAL_GRACE_SECONDS,
)
from .common import (
    JitError, append_audit, approval_digest, attestation, aware, definition_content, definition_digest, enqueue,
    guid, jst, notify, raise_alert, request_digest, sha256_hex, utcnow,
)
from .schema import (
    assignments, definition_versions, definitions, evidence, requests, role_catalog, standing, worker_state,
)
from .tokens import StepUpError
from .worker_settings import WorkerError

logger = logging.getLogger("mountain.jit.worker")
PHISHING_RESISTANT = frozenset({"windowsHelloForBusiness", "fido2", "x509CertificateMultiFactor"})
BUILTIN_PHISHING_RESISTANT = "00000000-0000-0000-0000-000000000004"
SWEEP_TOKENS_AFTER = timedelta(hours=3)
POLICY_GRACE_SECONDS = 1800
TAP_METHOD = "#microsoft.graph.temporaryAccessPassAuthenticationMethod"
# Methods that can satisfy the step-up (or bootstrap one). A newly added one may mean takeover,
# for example through a Temporary Access Pass issued with another application's credential.
RECENT_METHOD_TYPES = frozenset({
    TAP_METHOD, "#microsoft.graph.fido2AuthenticationMethod",
    "#microsoft.graph.windowsHelloForBusinessAuthenticationMethod",
    "#microsoft.graph.platformCredentialAuthenticationMethod",
    "#microsoft.graph.x509CertificateAuthenticationMethod",
})


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


class Rejected(Exception):
    """A single request or definition cannot proceed. Critical ones suggest tampering."""

    def __init__(self, code: str, *, critical: bool = False):
        super().__init__(code)
        self.code = code
        self.critical = critical


def evaluate_policies(policies: list[dict], context: str, protected: set[str], combinations) -> tuple[bool, str | None]:
    """At least one enabled policy must require phishing-resistant authentication with
    sign-in frequency 'every time' for the context, for all users except emergency accounts."""
    candidates = [p for p in policies if p.get("state") == "enabled" and context in (
        ((p.get("conditions") or {}).get("applications") or {}).get("includeAuthenticationContextClassReferences")
        or [])]
    if not candidates:
        return False, "policy_missing"
    code = "policy_invalid"
    for policy in candidates:
        conditions = policy.get("conditions") or {}
        users = conditions.get("users") or {}
        if users.get("includeUsers") != ["All"]:
            code = "policy_scope"
            continue
        excluded = {str(u).lower() for u in users.get("excludeUsers") or []}
        if (excluded - protected or users.get("excludeGroups") or users.get("excludeRoles")
                or users.get("excludeGuestsOrExternalUsers")):
            code = "policy_exclusions"
            continue
        if any(conditions.get(k) for k in ("platforms", "locations", "devices", "clientApplications",
                                            "userRiskLevels", "signInRiskLevels", "insiderRiskLevels",
                                            "servicePrincipalRiskLevels", "authenticationFlows")) \
                or (conditions.get("clientAppTypes") or ["all"]) != ["all"]:
            code = "policy_conditions"
            continue
        grant = policy.get("grantControls") or {}
        strength = grant.get("authenticationStrength") or {}
        others = (grant.get("builtInControls") or []) + (grant.get("termsOfUse") or []) \
            + (grant.get("customAuthenticationFactors") or [])
        # Any other control combined with "require one of" would let users skip the passkey.
        if not strength.get("id") or (others and grant.get("operator") != "AND"):
            code = "policy_strength"
            continue
        allowed = strength.get("allowedCombinations") or combinations(strength["id"])
        if not allowed or set(allowed) - PHISHING_RESISTANT:
            code = "policy_strength"
            continue
        frequency = (policy.get("sessionControls") or {}).get("signInFrequency") or {}
        if not frequency.get("isEnabled") or frequency.get("frequencyInterval") != "everyTime":
            code = "policy_frequency"
            continue
        return True, None
    return False, code


class WorkerService:
    def __init__(self, engine, cfg, graph, verifier, attest_key: bytes, *, clock=utcnow):
        self.engine = engine
        self.cfg = cfg
        self.graph = graph
        self.verifier = verifier
        self.key = attest_key
        self.clock = clock
        self.policy_ok: bool | None = None
        self.policy_ok_since = None
        self._policy_checked = None
        self._last_reconcile = None
        self._last_catalog = None

    # ---------- cycle ----------
    def cycle(self) -> list[str]:
        errors: list[str] = []
        with self.engine.begin() as cn:
            self._state(cn, heartbeat_at=self.clock())
        for step in (self.recover_interrupted, self.end_due, self.expire_approvals, self.check_policy,
                     self.sync_catalog, self.attest_definitions, self.activate_approved, self.reconcile,
                     self.sweep_tokens):
            try:
                step()
            except WorkerError as error:
                errors.append(error.code)
                logger.warning("jit_worker step=%s code=%s", step.__name__, error.code)
            except Exception as error:  # noqa: BLE001 - one failing step must not stop removals
                errors.append(f"{step.__name__}_failed")
                logger.error("jit_worker step=%s unexpected=%s", step.__name__, type(error).__name__)
        now = self.clock()
        with self.engine.begin() as cn:
            if errors:
                self._state(cn, heartbeat_at=now, last_error_code=errors[0][:64])
            else:
                self._state(cn, heartbeat_at=now, last_success_at=now, last_error_code=None)
        return errors

    def _each(self, label: str, rows, handler) -> None:
        """Isolates items so one failing row cannot block other grants or removals."""
        deferred: WorkerError | None = None
        for row in rows:
            try:
                handler(row)
            except WorkerError as error:
                deferred = deferred or error
            except Exception as error:  # noqa: BLE001
                logger.error("jit_worker step=%s item_failed=%s", label, type(error).__name__)
                try:
                    with self.engine.begin() as cn:
                        raise_alert(cn, "worker_item_failed", "critical",
                                    f"JIT ワーカーの処理（{label}）で予期しないエラーが発生しました",
                                    request_id=getattr(row, "id", None),
                                    dedupe_key=f"item:{label}:{getattr(row, 'id', '')}")
                except Exception:  # noqa: BLE001
                    logger.error("jit_worker step=%s alert_failed", label)
        if deferred:
            raise deferred

    @staticmethod
    def _state(cn, **values) -> None:
        if cn.execute(update(worker_state).where(worker_state.c.id == 1).values(**values)).rowcount == 0:
            cn.execute(insert(worker_state).values(id=1, **values))

    # ---------- step-up policy ----------
    def _combinations(self, strength_id: str) -> list[str]:
        if strength_id == BUILTIN_PHISHING_RESISTANT:
            return sorted(PHISHING_RESISTANT)
        return self.graph.strength_combinations(strength_id)

    def _saved_policy(self):
        with self.engine.connect() as cn:
            return cn.execute(select(worker_state.c.policy_ok, worker_state.c.policy_checked_at,
                                     worker_state.c.policy_ok_since).where(worker_state.c.id == 1)).first()

    def check_policy(self) -> None:
        now = self.clock()
        if self._policy_checked and (now - self._policy_checked).total_seconds() < POLICY_CHECK_SECONDS:
            return
        try:
            ok, code = evaluate_policies(self.graph.conditional_access_policies(), self.cfg.auth_context,
                                         self.cfg.protected, self._combinations)
        except WorkerError as error:
            # A read failure is not a verdict: keep a recent confirmation (also across restarts)
            # and retry next cycle; only a long outage fails closed.
            saved = self._saved_policy()
            checked = aware(saved.policy_checked_at) if saved and saved.policy_checked_at else None
            if saved and saved.policy_ok and checked and (now - checked).total_seconds() < POLICY_GRACE_SECONDS:
                self.policy_ok = True
                self.policy_ok_since = aware(saved.policy_ok_since) if saved.policy_ok_since else checked
                raise
            ok, code = False, error.code
        since = None
        if ok:
            since = self.policy_ok_since
            if since is None:
                # Survive worker restarts without failing requests made while the policy was confirmed.
                saved = self._saved_policy()
                since = aware(saved.policy_ok_since) if saved and saved.policy_ok and saved.policy_ok_since else now
        self.policy_ok, self.policy_ok_since, self._policy_checked = ok, since, now
        with self.engine.begin() as cn:
            self._state(cn, policy_ok=ok, policy_checked_at=now, policy_error=code, policy_ok_since=since)
            if not ok:
                raise_alert(cn, "step_up_policy_invalid", "critical",
                            f"再認証用の条件付きアクセス ({self.cfg.auth_context}) を確認できないため付与を停止しています: {code}",
                            dedupe_key="step_up_policy", at=now)

    # ---------- catalog ----------
    def sync_catalog(self) -> None:
        now = self.clock()
        with self.engine.connect() as cn:
            count = cn.execute(select(func.count()).select_from(role_catalog)).scalar_one()
        if count and self._last_catalog and (now - self._last_catalog).total_seconds() < CATALOG_SECONDS:
            return
        roles = self.graph.role_definitions()
        with self.engine.begin() as cn:
            existing = {r.role_id for r in cn.execute(select(role_catalog.c.role_id))}
            for role in roles:
                role_id = guid(role.get("id"))
                if not role_id:
                    continue
                privileged = role.get("isPrivileged")
                values = dict(display_name=str(role.get("displayName") or role_id)[:256],
                              description=str(role.get("description") or "")[:2000],
                              is_builtin=bool(role.get("isBuiltIn")),
                              is_privileged=privileged if isinstance(privileged, bool) else None, synced_at=now)
                if role_id in existing:
                    cn.execute(update(role_catalog).where(role_catalog.c.role_id == role_id).values(**values))
                else:
                    cn.execute(insert(role_catalog).values(role_id=role_id, **values))
            self._state(cn, last_catalog_at=now)
        self._last_catalog = now

    # ---------- evidence ----------
    def _evidence(self, evidence_id):
        if not evidence_id:
            return None
        with self.engine.connect() as cn:
            return cn.execute(select(evidence).where(evidence.c.id == evidence_id)).first()

    def _verify(self, ev, *, max_age: int) -> dict:
        if not ev.token:
            # Cleared after its windows passed (or by the API when a request closed): not tampering.
            raise Rejected("evidence_token_missing")
        try:
            claims = self.verifier.verify(ev.token, verify_exp=False)
        except StepUpError as error:
            if error.code == "jwks_unavailable":
                raise WorkerError("jwks_unavailable") from None
            raise Rejected("evidence_" + error.code, critical=True) from None
        uti = claims.get("uti")
        if (guid(claims.get("oid")) != ev.actor_oid or sha256_hex(ev.token) != ev.token_sha256
                or (ev.uti != uti if isinstance(uti, str) else ev.uti != "sha256:" + ev.token_sha256[:64])
                or int(claims["iat"]) != int(aware(ev.issued_at).timestamp())):
            raise Rejected("evidence_identity_mismatch", critical=True)
        now = self.clock().timestamp()
        if claims["iat"] - now > CLOCK_SKEW_SECONDS:
            raise Rejected("evidence_from_future", critical=True)
        if now - claims["iat"] > max_age:
            raise Rejected("evidence_expired")
        if self.policy_ok_since is None or claims["iat"] + CLOCK_SKEW_SECONDS < self.policy_ok_since.timestamp():
            # Issued before the phishing-resistant step-up policy was confirmed in force.
            raise Rejected("evidence_before_policy")
        return claims

    # ---------- definitions ----------
    def attest_definitions(self) -> None:
        if not self.policy_ok:
            return
        with self.engine.connect() as cn:
            rows = cn.execute(select(definition_versions).join(definitions, and_(
                definitions.c.id == definition_versions.c.definition_id,
                definitions.c.current_version == definition_versions.c.version)).where(and_(
                    definition_versions.c.attestation.is_(None), definition_versions.c.attest_error.is_(None)))).all()
        self._each("attest", rows, self._attest_or_reject)

    def _attest_or_reject(self, row) -> None:
        try:
            self._attest(row)
        except Rejected as rejected:
            now = self.clock()
            with self.engine.begin() as cn:
                cn.execute(update(definition_versions).where(and_(
                    definition_versions.c.definition_id == row.definition_id,
                    definition_versions.c.version == row.version)).values(attest_error=rejected.code))
                cn.execute(update(evidence).where(evidence.c.id == row.evidence_id)
                           .values(token=None, verify_error=rejected.code))
                append_audit(cn, "definition.attestation_failed", actor_type="worker",
                             definition_id=row.definition_id,
                             detail={"version": row.version, "code": rejected.code}, at=now)
                raise_alert(cn, "definition_attestation_failed", "critical",
                            f"JIT 定義 (版 {row.version}) を検証できなかったため使用できません: {rejected.code}",
                            dedupe_key=f"attest:{row.definition_id}:{row.version}", at=now)

    def _attest(self, row) -> None:
        try:
            content = json.loads(row.content)
            if definition_content(content, max_minutes=self.cfg.max_minutes) != content:
                raise ValueError
        except (ValueError, TypeError, JitError):
            raise Rejected("definition_content_invalid", critical=True) from None
        digest = definition_digest(row.definition_id, row.version, content)
        ev = self._evidence(row.evidence_id)
        if (digest != row.content_sha256 or ev is None or ev.purpose != "definition"
                or ev.subject != f"definition:{row.definition_id}:{row.version}"
                or ev.actor_oid != row.created_by or ev.content_sha256 != digest):
            raise Rejected("definition_evidence_mismatch", critical=True)
        self._verify(ev, max_age=self.cfg.step_up_max_age_seconds + ACTIVATION_GRACE_SECONDS)
        if self.cfg.admin_group_id not in self.graph.member_of(ev.actor_oid, [self.cfg.admin_group_id]):
            raise Rejected("definition_author_not_admin", critical=True)
        self._check_recent_methods(ev.actor_oid)
        now = self.clock()
        with self.engine.begin() as cn:
            cn.execute(update(definition_versions).where(and_(
                definition_versions.c.definition_id == row.definition_id,
                definition_versions.c.version == row.version, definition_versions.c.attestation.is_(None)))
                .values(attestation=attestation(self.key, row.definition_id, row.version, digest), attested_at=now))
            cn.execute(update(evidence).where(evidence.c.id == ev.id).values(token=None, verified_at=now))
            append_audit(cn, "definition.attested", actor_type="worker", definition_id=row.definition_id,
                         detail={"version": row.version, "author": ev.actor_oid, "amr": ev.amr}, at=now)

    def _content(self, row) -> dict:
        with self.engine.connect() as cn:
            current = cn.execute(select(definitions).where(definitions.c.id == row.definition_id)).first()
            version = cn.execute(select(definition_versions).where(and_(
                definition_versions.c.definition_id == row.definition_id,
                definition_versions.c.version == row.definition_version))).first()
        if current is None or version is None:
            raise Rejected("definition_missing", critical=True)
        if current.current_version != row.definition_version:
            raise Rejected("definition_changed")
        if not version.attestation:
            raise Rejected("definition_not_attested", critical=True)
        try:
            content = json.loads(version.content)
            digest = definition_digest(row.definition_id, row.definition_version, content)
        except (ValueError, TypeError):
            raise Rejected("definition_attestation_invalid", critical=True) from None
        expected = attestation(self.key, row.definition_id, row.definition_version, digest)
        if digest != version.content_sha256 or not hmac.compare_digest(version.attestation, expected):
            raise Rejected("definition_attestation_invalid", critical=True)
        if not content.get("enabled") or not current.enabled:
            raise Rejected("definition_disabled")
        return content

    # ---------- requests ----------
    def _clear_tokens(self, cn, row, now, *, verified: bool) -> None:
        ids = [i for i in (row.request_evidence_id, row.approval_evidence_id) if i]
        if ids:
            values = {"token": None}
            if verified:
                values["verified_at"] = now
            cn.execute(update(evidence).where(evidence.c.id.in_(ids)).values(**values))

    def expire_approvals(self) -> None:
        now = self.clock()
        with self.engine.begin() as cn:
            rows = cn.execute(select(requests).where(and_(
                requests.c.status == "pending", requests.c.approval_deadline <= now))).all()
            for row in rows:
                if cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "pending"))
                              .values(status="expired", ended_at=now, updated_at=now)).rowcount:
                    self._clear_tokens(cn, row, now, verified=False)
                    append_audit(cn, "request.expired", actor_type="worker", request_id=row.id,
                                 definition_id=row.definition_id, detail={}, at=now)
                    notify(cn, "[MOUNTAIN JIT] 承認期限が切れました", [
                        f"申請ID: {row.id}", "承認期限内に承認されなかったため、申請を終了しました。必要なら再申請してください。",
                    ], requester=row.requester_upn, channel=False, at=now)

    def activate_approved(self) -> None:
        if not self.policy_ok:
            return
        with self.engine.connect() as cn:
            rows = cn.execute(select(requests).where(and_(
                requests.c.status == "approved", requests.c.end_requested_at.is_(None)))
                .order_by(requests.c.decided_at)).all()
        self._each("activate", rows, self._activate)

    def _check(self, row) -> dict:
        content = self._content(row)
        if not MIN_MINUTES <= row.minutes <= min(content["max_minutes"], self.cfg.max_minutes):
            raise Rejected("minutes_invalid", critical=True)
        request_ev = self._evidence(row.request_evidence_id)
        digest = request_digest(row.id, row.definition_id, row.definition_version, row.requester_oid,
                                row.minutes, row.justification, bool(row.self_approve))
        if (request_ev is None or request_ev.purpose != "request" or request_ev.subject != f"request:{row.id}"
                or request_ev.actor_oid != row.requester_oid or request_ev.content_sha256 != digest):
            raise Rejected("request_evidence_mismatch", critical=True)
        request_claims = self._verify(request_ev, max_age=self.cfg.approval_timeout_minutes * 60
                                      + self.cfg.step_up_max_age_seconds + ACTIVATION_GRACE_SECONDS)
        if not row.approver_oid or not row.approval_evidence_id:
            raise Rejected("approval_missing", critical=True)
        self_approved = row.approver_oid == row.requester_oid
        if self_approved and not content["allow_self_approval"]:
            raise Rejected("self_approval_forbidden", critical=True)
        if row.approval_evidence_id == row.request_evidence_id:
            # Only a request whose signed digest carries the requester's own self-approval choice.
            if not self_approved or not row.self_approve:
                raise Rejected("approval_evidence_mismatch", critical=True)
        else:
            approval_ev = self._evidence(row.approval_evidence_id)
            if (approval_ev is None or approval_ev.purpose != "approval"
                    or approval_ev.subject != f"approval:{row.id}" or approval_ev.actor_oid != row.approver_oid
                    or approval_ev.content_sha256 != approval_digest(row.id, row.approver_oid)):
                raise Rejected("approval_evidence_mismatch", critical=True)
            approval_claims = self._verify(approval_ev, max_age=self.cfg.step_up_max_age_seconds
                                           + ACTIVATION_GRACE_SECONDS)
            if approval_claims["iat"] + CLOCK_SKEW_SECONDS < request_claims["iat"]:
                raise Rejected("approval_before_request", critical=True)
        if row.requester_oid in self.cfg.protected:
            raise Rejected("requester_protected", critical=True)
        user = self.graph.user(row.requester_oid)
        if not user or user.get("accountEnabled") is not True or user.get("userType") != "Member":
            raise Rejected("requester_invalid")
        excluded = set(content["exclude_group_ids"]) | ({self.cfg.excluded_group_id} if self.cfg.excluded_group_id
                                                         else set())
        member = self.graph.member_of(row.requester_oid, {content["eligible_group_id"], *excluded})
        if content["eligible_group_id"] not in member:
            raise Rejected("requester_not_eligible")
        if member & excluded:
            raise Rejected("requester_excluded")
        if content["approver_group_id"] not in self.graph.member_of(row.approver_oid, [content["approver_group_id"]]):
            raise Rejected("approver_not_allowed")
        for oid in dict.fromkeys((row.requester_oid, row.approver_oid)):
            self._check_recent_methods(oid)
        return content

    def _check_recent_methods(self, oid: str) -> None:
        """Rejects evidence from an account that recently gained a sign-in method able to pass
        (or bootstrap) the step-up, so a TAP issued elsewhere cannot mint approvals."""
        hours = self.cfg.recent_auth_hours
        if hours <= 0:
            return
        limit = self.clock() - timedelta(hours=hours)
        for method in self.graph.authentication_methods(oid):
            kind = method.get("@odata.type")
            if kind not in RECENT_METHOD_TYPES:
                continue
            created = _timestamp(method.get("createdDateTime"))
            if (created is None and kind == TAP_METHOD) or (created is not None and created >= limit):
                raise Rejected("recent_authentication_change", critical=True)

    def _activate(self, row) -> None:
        try:
            content = self._check(row)
        except Rejected as rejected:
            self._fail(row, rejected, "approved")
            return
        now = self.clock()
        with self.engine.begin() as cn:
            if cn.execute(update(requests).where(and_(
                    requests.c.id == row.id, requests.c.status == "approved", requests.c.end_requested_at.is_(None)))
                    .values(status="activating", updated_at=now)).rowcount != 1:
                return
        created: list[dict] = []
        try:
            for role in content["role_ids"]:
                created.append(self._assign(row, role))
        except (Rejected, WorkerError) as problem:
            self._rollback(created)
            rejected = problem if isinstance(problem, Rejected) else Rejected("activation_interrupted", critical=True)
            self._fail(row, rejected, "activating")
            return
        activated = self.clock()
        expires = activated + timedelta(minutes=row.minutes)
        with self.engine.begin() as cn:
            cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "activating"))
                       .values(status="active", activated_at=activated, expires_at=expires, updated_at=activated))
            self._clear_tokens(cn, row, activated, verified=True)
            append_audit(cn, "request.activated", actor_type="worker", request_id=row.id,
                         definition_id=row.definition_id,
                         detail={"roles": content["role_ids"], "assignments": [c["assignment_id"] for c in created],
                                 "expires_at": expires.isoformat()}, at=activated)
            notify(cn, f"[MOUNTAIN JIT] 付与しました: {content['name']}", [
                f"対象: {row.requester_name} ({row.requester_upn or row.requester_oid})",
                f"ロール: {', '.join(content['role_ids'])}", f"終了予定: {jst(expires)}",
                f"承認者: {row.approver_name}{'（自己承認）' if row.approver_oid == row.requester_oid else ''}",
                f"申請ID: {row.id}",
                "反映には数分かかることがあります。作業が終わったら MOUNTAIN から早期終了してください。",
            ], requester=row.requester_upn, at=activated)

    def _assign(self, row, role: str) -> dict:
        now = self.clock()
        record = str(uuid4())
        principal = row.requester_oid

        def matching():
            return [a for a in self.graph.principal_assignments(principal)
                    if str(a.get("roleDefinitionId", "")).lower() == role and a.get("directoryScopeId") == "/"]

        if matching():
            with self.engine.begin() as cn:
                cn.execute(insert(assignments).values(id=record, request_id=row.id, role_id=role,
                                                      principal_id=principal, status="conflict", created_at=now,
                                                      error_code="already_assigned"))
            raise Rejected("already_assigned")
        with self.engine.begin() as cn:
            cn.execute(insert(assignments).values(id=record, request_id=row.id, role_id=role,
                                                  principal_id=principal, status="creating", created_at=now))
        try:
            assignment_id = self.graph.create_assignment(principal, role)
        except WorkerError as error:
            status, code, critical = "failed", error.code, True
            assignment_id = None
            if error.code == "assignment_conflict":
                status, code, critical = "conflict", "already_assigned", False
            elif not error.permanent:
                try:
                    found = matching()
                except WorkerError:
                    found = None
                if found:
                    assignment_id = str(found[0].get("id"))
                elif found is None:
                    code = "outcome_unknown"
            if assignment_id is None:
                with self.engine.begin() as cn:
                    cn.execute(update(assignments).where(assignments.c.id == record)
                               .values(status=status, error_code=code))
                raise Rejected(code if code in ("already_assigned", "outcome_unknown") else "assignment_failed",
                               critical=critical) from None
        with self.engine.begin() as cn:
            cn.execute(update(assignments).where(assignments.c.id == record)
                       .values(assignment_id=assignment_id, status="active", checked_at=self.clock()))
        return {"record": record, "assignment_id": assignment_id, "role": role}

    def _rollback(self, created: list[dict]) -> None:
        for item in created:
            try:
                self.graph.delete_assignment(item["assignment_id"])
            except WorkerError:
                continue  # reconcile removes assignments whose request is no longer active
            with self.engine.begin() as cn:
                cn.execute(update(assignments).where(assignments.c.id == item["record"])
                           .values(status="removed", removed_at=self.clock()))

    def _fail(self, row, rejected: Rejected, from_status: str) -> None:
        now = self.clock()
        with self.engine.begin() as cn:
            if not cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == from_status))
                              .values(status="failed", failure_code=rejected.code, ended_at=now,
                                      updated_at=now)).rowcount:
                return
            self._clear_tokens(cn, row, now, verified=False)
            append_audit(cn, "request.failed", actor_type="worker", request_id=row.id,
                         definition_id=row.definition_id, detail={"code": rejected.code}, at=now)
            notify(cn, "[MOUNTAIN JIT] 付与できませんでした", [
                f"申請ID: {row.id}", f"対象: {row.requester_name}", f"理由コード: {rejected.code}",
                "条件を確認し、必要に応じて再申請してください。",
            ], requester=row.requester_upn, at=now)
            if rejected.critical:
                raise_alert(cn, "activation_rejected", "critical",
                            f"JIT 申請の検証に失敗したため付与しませんでした: {rejected.code}",
                            request_id=row.id, dedupe_key=f"fail:{row.id}", at=now)

    def recover_interrupted(self) -> None:
        """A previous process stopped mid-activation. Only recorded assignments are removed."""
        with self.engine.connect() as cn:
            rows = cn.execute(select(requests).where(requests.c.status == "activating")).all()
        self._each("recover", rows, self._recover)

    def _recover(self, row) -> None:
        with self.engine.connect() as cn:
            items = cn.execute(select(assignments).where(and_(
                assignments.c.request_id == row.id, assignments.c.status.in_(("creating", "active"))))).all()
        unknown = False
        for item in items:
            if item.assignment_id:
                self.graph.delete_assignment(item.assignment_id)
                status, code = "removed", None
            else:
                status, code, unknown = "failed", "outcome_unknown", True
            with self.engine.begin() as cn:
                cn.execute(update(assignments).where(assignments.c.id == item.id)
                           .values(status=status, error_code=code, removed_at=self.clock()))
        self._fail(row, Rejected("activation_interrupted" if not unknown else "outcome_unknown", critical=True),
                   "activating")

    def _cancel_approved(self, row) -> None:
        now = self.clock()
        with self.engine.begin() as cn:
            if cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "approved"))
                          .values(status="cancelled", ended_at=now, updated_at=now)).rowcount:
                self._clear_tokens(cn, row, now, verified=False)
                append_audit(cn, "request.cancelled", actor_type="worker", request_id=row.id,
                             definition_id=row.definition_id, detail={"reason": row.end_reason}, at=now)

    def end_due(self) -> None:
        now = self.clock()
        with self.engine.connect() as cn:
            rows = cn.execute(select(requests).where(or_(
                and_(requests.c.status == "active",
                     or_(requests.c.expires_at <= now, requests.c.end_requested_at.is_not(None))),
                and_(requests.c.status == "approved", requests.c.end_requested_at.is_not(None))))).all()
        self._each("end", rows, lambda row: self._cancel_approved(row) if row.status == "approved" else self._end(row))

    def _end(self, row) -> None:
        with self.engine.connect() as cn:
            items = cn.execute(select(assignments).where(and_(
                assignments.c.request_id == row.id, assignments.c.status.in_(("active", "creating"))))).all()
        remaining = 0
        for item in items:
            if not item.assignment_id:
                with self.engine.begin() as cn:
                    cn.execute(update(assignments).where(assignments.c.id == item.id)
                               .values(status="failed", error_code="outcome_unknown"))
                continue
            try:
                existed = self.graph.delete_assignment(item.assignment_id)
            except WorkerError:
                remaining += 1
                continue
            with self.engine.begin() as cn:
                cn.execute(update(assignments).where(assignments.c.id == item.id).values(
                    status="removed", removed_at=self.clock(), error_code=None if existed else "already_absent"))
        now = self.clock()
        if remaining:
            due = aware(row.end_requested_at) if row.end_requested_at else aware(row.expires_at)
            if due and (now - due).total_seconds() > REMOVAL_ALERT_SECONDS:
                with self.engine.begin() as cn:
                    raise_alert(cn, "removal_delayed", "critical",
                                f"JIT で付与したロールを期限後も削除できていません（{row.requester_name}）",
                                request_id=row.id, dedupe_key=f"removal:{row.id}", at=now)
            return
        reason = row.end_reason or "expired"
        with self.engine.begin() as cn:
            if not cn.execute(update(requests).where(and_(requests.c.id == row.id, requests.c.status == "active"))
                              .values(status="ended", ended_at=now, end_reason=reason, updated_at=now)).rowcount:
                return
            append_audit(cn, "request.ended", actor_type="worker", request_id=row.id,
                         definition_id=row.definition_id, detail={"reason": reason}, at=now)
            version = cn.execute(select(definition_versions.c.content).where(and_(
                definition_versions.c.definition_id == row.definition_id,
                definition_versions.c.version == row.definition_version))).first()
            try:
                content = json.loads(version.content) if version else {}
            except ValueError:
                content = {}
            label = {"expired": "期限到来", "returned": "早期終了", "revoked": "管理者による取り消し",
                     "removed_externally": "JIT 以外での削除"}.get(reason, reason)
            notify(cn, f"[MOUNTAIN JIT] 終了しました: {content.get('name', row.definition_id)}", [
                f"対象: {row.requester_name} ({row.requester_upn or row.requester_oid})", f"理由: {label}",
                f"申請ID: {row.id}",
                "トークンの有効期限内（最大 1 時間程度）は、一部のサービスで権限が残る場合があります。",
            ], requester=row.requester_upn, at=now)
            if content.get("revoke_sessions"):
                enqueue(cn, "revoke_sessions", {"user_id": row.requester_oid}, at=now)

    # ---------- reconciliation ----------
    def reconcile(self) -> None:
        now = self.clock()
        if self._last_reconcile and (now - self._last_reconcile).total_seconds() < RECONCILE_SECONDS:
            return
        self._check_active(now)
        self._check_standing(now)
        with self.engine.begin() as cn:
            self._state(cn, last_reconcile_at=now)
        self._last_reconcile = now

    def _held_ids(self, cn) -> set[str]:
        """Entra derives tenant-scope assignment IDs from role and principal, so an ID is only
        'ours' while a JIT record for an active request currently holds it."""
        return {r.assignment_id for r in cn.execute(select(assignments.c.assignment_id).join(
            requests, requests.c.id == assignments.c.request_id).where(and_(
                assignments.c.status.in_(("creating", "active")), assignments.c.assignment_id.is_not(None),
                requests.c.status.in_(("activating", "active")))))}

    def _check_active(self, now) -> None:
        with self.engine.connect() as cn:
            rows = cn.execute(select(assignments, requests.c.status.label("request_status"),
                                     requests.c.requester_name).join(
                requests, requests.c.id == assignments.c.request_id).where(and_(
                    assignments.c.status == "active", assignments.c.assignment_id.is_not(None)))).all()
            held = self._held_ids(cn)
        touched: set[str] = set()
        for item in rows:
            if item.request_status not in ("active", "activating"):
                # Never delete an ID that an active request currently holds (same role and user).
                existed = False if item.assignment_id in held else self.graph.delete_assignment(item.assignment_id)
                with self.engine.begin() as cn:
                    cn.execute(update(assignments).where(assignments.c.id == item.id).values(
                        status="removed", removed_at=now, checked_at=now,
                        error_code=None if existed else "already_absent"))
                    if existed:
                        raise_alert(cn, "orphan_removed", "warning",
                                    f"終了済みの JIT 申請に残っていたロールを削除しました（{item.requester_name}）",
                                    request_id=item.request_id, dedupe_key=f"orphan:{item.id}", at=now)
                continue
            if item.request_status != "active":
                continue
            if self.graph.get_assignment(item.assignment_id) is None:
                touched.add(item.request_id)
                with self.engine.begin() as cn:
                    cn.execute(update(assignments).where(assignments.c.id == item.id)
                               .values(status="missing", checked_at=now))
                    raise_alert(cn, "assignment_missing", "warning",
                                f"JIT で付与したロールが JIT 以外で削除されました（{item.requester_name}）",
                                request_id=item.request_id, dedupe_key=f"missing:{item.id}", at=now)
            else:
                with self.engine.begin() as cn:
                    cn.execute(update(assignments).where(assignments.c.id == item.id).values(checked_at=now))
        for request_id in touched:
            with self.engine.begin() as cn:
                still = cn.execute(select(func.count()).select_from(assignments).where(and_(
                    assignments.c.request_id == request_id, assignments.c.status == "active"))).scalar_one()
                if not still and cn.execute(update(requests).where(and_(
                        requests.c.id == request_id, requests.c.status == "active")).values(
                        status="ended", ended_at=now, end_reason="removed_externally", updated_at=now)).rowcount:
                    append_audit(cn, "request.ended", actor_type="worker", request_id=request_id,
                                 detail={"reason": "removed_externally"}, at=now)

    def _check_standing(self, now) -> None:
        with self.engine.connect() as cn:
            roles = set(ALWAYS_MONITORED_ROLES)
            for version in cn.execute(select(definition_versions.c.content).join(definitions, and_(
                    definitions.c.id == definition_versions.c.definition_id,
                    definitions.c.current_version == definition_versions.c.version))):
                roles.update(json.loads(version.content).get("role_ids", []))
            known = self._held_ids(cn)
            removed = {r.assignment_id: aware(r.removed_at) for r in cn.execute(
                select(assignments.c.assignment_id, func.max(assignments.c.removed_at).label("removed_at"))
                .where(and_(assignments.c.assignment_id.is_not(None),
                            assignments.c.status.in_(("removed", "missing"))))
                .group_by(assignments.c.assignment_id))}
            catalog = {r.role_id: r for r in cn.execute(select(role_catalog))}
        for role in sorted(roles):
            listed = self.graph.role_assignments(role)
            entry = catalog.get(role)
            baseline = entry is None or entry.baseline_at is None
            role_name = entry.display_name if entry else role
            seen: set[str] = set()
            with self.engine.begin() as cn:
                for item in listed:
                    assignment_id = item.get("id")
                    if not isinstance(assignment_id, str) or assignment_id in known or len(assignment_id) > 160:
                        continue
                    removed_at = removed.get(assignment_id)
                    if removed_at and (now - removed_at).total_seconds() < REMOVAL_GRACE_SECONDS:
                        continue  # directory replication after our own delete
                    seen.add(assignment_id)
                    principal = item.get("principal") or {}
                    principal_id = guid(item.get("principalId")) or str(item.get("principalId", ""))[:36]
                    name = str(principal.get("displayName") or principal_id)[:256]
                    kind = str(principal.get("@odata.type") or "").rsplit(".", 1)[-1][:32] or None
                    upn = principal.get("userPrincipalName")
                    existing = cn.execute(select(standing).where(standing.c.assignment_id == assignment_id)).first()
                    if existing is not None and existing.status != "gone":
                        cn.execute(update(standing).where(standing.c.assignment_id == assignment_id)
                                   .values(last_seen=now))
                        continue
                    status = "baseline" if baseline else "new"
                    values = dict(role_id=role, principal_id=principal_id, principal_type=kind, principal_name=name,
                                  principal_upn=str(upn)[:320] if isinstance(upn, str) else None, last_seen=now,
                                  status=status)
                    if existing is None:
                        cn.execute(insert(standing).values(assignment_id=assignment_id, first_seen=now, **values))
                    else:
                        cn.execute(update(standing).where(standing.c.assignment_id == assignment_id).values(**values))
                    if status == "new":
                        message = (f"JIT で削除した「{role_name}」が {name} に再び割り当てられています"
                                   "（削除の失敗、または JIT 以外での再割り当て）" if removed_at
                                   else f"JIT 以外で「{role_name}」が {name} に割り当てられています")
                        raise_alert(cn, "out_of_band_assignment",
                                    "critical" if role in ALWAYS_MONITORED_ROLES or removed_at else "warning",
                                    message, dedupe_key=f"standing:{assignment_id}", at=now)
                for gone in cn.execute(select(standing).where(and_(
                        standing.c.role_id == role, standing.c.status != "gone"))).all():
                    if gone.assignment_id not in seen:
                        cn.execute(update(standing).where(standing.c.assignment_id == gone.assignment_id)
                                   .values(status="gone"))
                        append_audit(cn, "standing.removed", actor_type="worker",
                                     detail={"role_id": role, "principal_id": gone.principal_id,
                                             "principal_name": gone.principal_name}, at=now)
                if baseline:
                    if entry is None:
                        cn.execute(insert(role_catalog).values(role_id=role, display_name=role, is_builtin=False,
                                                               synced_at=now, baseline_at=now))
                    else:
                        cn.execute(update(role_catalog).where(role_catalog.c.role_id == role).values(baseline_at=now))

    def sweep_tokens(self) -> None:
        # Keep evidence that an open request may still need within its configured windows.
        horizon = (self.cfg.approval_timeout_minutes * 60 + self.cfg.step_up_max_age_seconds
                   + ACTIVATION_GRACE_SECONDS + 3600)
        cutoff = self.clock() - max(SWEEP_TOKENS_AFTER, timedelta(seconds=horizon))
        with self.engine.begin() as cn:
            open_ids = set()
            for row in cn.execute(select(requests.c.request_evidence_id, requests.c.approval_evidence_id).where(
                    requests.c.status.in_(("pending", "approved", "activating")))):
                open_ids.update(i for i in (row.request_evidence_id, row.approval_evidence_id) if i)
            stale = [r.id for r in cn.execute(select(evidence.c.id).where(and_(
                evidence.c.token.is_not(None), evidence.c.recorded_at < cutoff))) if r.id not in open_ids]
            if stale:
                cn.execute(update(evidence).where(evidence.c.id.in_(stale)).values(token=None))
