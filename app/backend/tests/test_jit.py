"""Run: python -m pytest tests/test_jit.py -q

All Microsoft interactions are faked. Tokens are signed with a throwaway RSA key and
verified by the real TokenVerifier against a fake JWKS. Optional JIT_TEST_DATABASE_URL
runs the same tests against a disposable PostgreSQL database in a unique schema.
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import timedelta
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.pool import StaticPool

PG_URL = os.environ.get("JIT_TEST_DATABASE_URL")

from app.config import Settings
from app.jit import routes as jit_routes
from app.jit.common import JitError, append_audit, utcnow, verify_audit_chain
from app.jit.schema import (
    alerts, assignments, audit, definition_versions, definitions, ensure_jit_schema, evidence, outbox, requests,
    role_catalog, standing, worker_state,
)
from app.jit.service import JitService
from app.jit.tokens import TokenVerifier
from app.jit.worker_service import WorkerService, evaluate_policies
from app.jit.worker_settings import WorkerError, WorkerSettings

TENANT = "11111111-1111-4111-8111-111111111111"
API = "22222222-2222-4222-8222-222222222222"
WORKER_APP = "33333333-3333-4333-8333-333333333333"
ADMIN_GROUP = "44444444-4444-4444-8444-444444444444"
ELIGIBLE = "55555555-5555-4555-8555-555555555555"
APPROVERS = "66666666-6666-4666-8666-666666666666"
EXCLUDED = "77777777-7777-4777-8777-777777777777"
DEF_EXCLUDED = "88888888-8888-4888-8888-888888888888"
ADMIN = "a0000000-0000-4000-8000-000000000001"
REQUESTER = "a0000000-0000-4000-8000-000000000002"
APPROVER = "a0000000-0000-4000-8000-000000000003"
OUTSIDER = "a0000000-0000-4000-8000-000000000004"
BREAK_GLASS = "a0000000-0000-4000-8000-000000000005"
GA = "62e90394-69f5-4237-9190-012177145e10"
PP_ADMIN = "11648597-926c-4cf3-9c36-bcebb0ba8dcc"
GLOBAL_READER = "f2ef992c-3afb-46b9-b7cf-a126ee74c451"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
_JWK.update(kid="test-kid", use="sig", alg="RS256")
JWKS = {"keys": [_JWK]}


class Clock:
    def __init__(self):
        self.now = utcnow()

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now = self.now + timedelta(**delta)


def token(oid, clock, *, acrs=("c1",), age=0, azp=API, name=None, groups=None, uti=None):
    issued = int(clock.now.timestamp()) - age
    claims = {"aud": API, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "tid": TENANT, "oid": oid,
              "iat": issued, "nbf": issued, "exp": issued + 3600, "azp": azp, "uti": uti or uuid4().hex[:22],
              "name": name or f"user-{oid[-1]}", "preferred_username": f"user{oid[-1]}@example.test",
              "acrs": list(acrs), "amr": ["fido", "mfa"]}
    if groups is not None:
        claims["groups"] = groups
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "test-kid"})


def claims_of(tok):
    return jwt.decode(tok, options={"verify_signature": False})


class FakeDirectory:
    configured = True

    def __init__(self, memberships):
        self.memberships = memberships
        self.mail = []
        self.revoked = []
        self.unknown_groups = set()

    def member_groups(self, oid, group_ids):
        return set(group_ids) & self.memberships.get(oid, set())

    def group_names(self, group_ids):
        return {g: (None if g in self.unknown_groups else f"group-{g[:4]}") for g in group_ids}

    def send_mail(self, sender, recipients, subject, body):
        self.mail.append((sender, tuple(recipients), subject, body))

    def revoke_sessions(self, oid):
        self.revoked.append(oid)


class FakeGraph:
    def __init__(self, memberships):
        self.memberships = memberships
        self.users = {oid: {"id": oid, "accountEnabled": True, "userType": "Member"} for oid in
                      (ADMIN, REQUESTER, APPROVER, OUTSIDER, BREAK_GLASS)}
        self.assignments: dict[str, dict] = {}
        self.policies = [valid_policy()]
        self.roles = [{"id": GA, "displayName": "Global Administrator", "isBuiltIn": True, "isPrivileged": True},
                      {"id": PP_ADMIN, "displayName": "Power Platform Administrator", "isBuiltIn": True,
                       "isPrivileged": True},
                      {"id": GLOBAL_READER, "displayName": "Global Reader", "isBuiltIn": True,
                       "isPrivileged": True}]
        self.fail_create: dict[str, WorkerError] = {}
        self.create_then_fail: set[str] = set()
        self.fail_delete = False
        self.created = []
        self.deleted = []
        self.methods: dict[str, list[dict]] = {}

    def authentication_methods(self, oid):
        return list(self.methods.get(oid, []))

    def user(self, oid):
        return self.users.get(oid)

    def member_of(self, oid, group_ids):
        return set(group_ids) & self.memberships.get(oid, set())

    def role_definitions(self):
        return list(self.roles)

    def principal_assignments(self, principal):
        return [dict(a, id=i) for i, a in self.assignments.items() if a["principalId"] == principal]

    def role_assignments(self, role):
        return [dict(a, id=i, principal={"@odata.type": "#microsoft.graph.user", "displayName": f"p-{a['principalId'][-1]}",
                                         "userPrincipalName": "p@example.test"})
                for i, a in self.assignments.items() if a["roleDefinitionId"] == role]

    def _put(self, principal, role):
        # Like Entra: tenant-scope assignment IDs derive from role and principal, so they repeat.
        assignment_id = f"ra-{role}-{principal}-1"
        self.assignments[assignment_id] = {"principalId": principal, "roleDefinitionId": role, "directoryScopeId": "/"}
        return assignment_id

    def create_assignment(self, principal, role):
        if role in self.fail_create:
            raise self.fail_create[role]
        if any(a["principalId"] == principal and a["roleDefinitionId"] == role for a in self.assignments.values()):
            raise WorkerError("assignment_conflict", permanent=True)
        assignment_id = self._put(principal, role)
        self.created.append(assignment_id)
        if role in self.create_then_fail:
            raise WorkerError("assignment_create_transport")
        return assignment_id

    def get_assignment(self, assignment_id):
        return self.assignments.get(assignment_id)

    def delete_assignment(self, assignment_id):
        if self.fail_delete:
            raise WorkerError("assignment_delete_transport")
        self.deleted.append(assignment_id)
        return self.assignments.pop(assignment_id, None) is not None

    def conditional_access_policies(self):
        return list(self.policies)

    def strength_combinations(self, strength_id):
        return ["fido2", "password,microsoftAuthenticatorPush"]


def valid_policy(**changes):
    policy = {
        "state": "enabled",
        "conditions": {"users": {"includeUsers": ["All"], "excludeUsers": [BREAK_GLASS], "excludeGroups": [],
                                 "excludeRoles": []},
                       "applications": {"includeApplications": [], "includeAuthenticationContextClassReferences": ["c1"]},
                       "clientAppTypes": ["all"], "userRiskLevels": [], "signInRiskLevels": []},
        "grantControls": {"operator": "OR", "builtInControls": [],
                          "authenticationStrength": {"id": "00000000-0000-0000-0000-000000000004"}},
        "sessionControls": {"signInFrequency": {"isEnabled": True, "frequencyInterval": "everyTime"}},
    }
    policy.update(changes)
    return policy


def settings(**changes):
    values = dict(auth_mode="entra", jit_enabled=True, entra_tenant_id=TENANT, entra_api_client_id=API,
                  entra_spa_client_id=API, jit_admin_group_id=ADMIN_GROUP, jit_excluded_group_id=EXCLUDED,
                  jit_protected_user_ids=BREAK_GLASS, jit_mail_from="sender@example.test",
                  jit_notify_email_to="ops@example.test", jit_notify_teams_email_to="channel@example.test",
                  database_url="sqlite+pysqlite:///:memory:")
    values.update(changes)
    return Settings(_env_file=None, **values)


def worker_settings(**changes):
    values = dict(enabled=True, environment="production", tenant_id=TENANT, client_id=WORKER_APP,
                  api_client_id=API, spa_client_id=API, auth_context="c1", admin_group_id=ADMIN_GROUP,
                  excluded_group_id=EXCLUDED, protected_user_ids=BREAK_GLASS, max_minutes=480,
                  approval_timeout_minutes=60, step_up_max_age_seconds=600,
                  database_url="postgresql+psycopg://jit:pw@db:5432/mountain", certificate_path="c",
                  private_key_path="k", attestation_key_path="a")
    values.update(changes)
    return WorkerSettings(**values)


def definition_body(**changes):
    body = {"name": "PP 管理者", "description": "Power Platform 管理", "role_ids": [PP_ADMIN],
            "eligible_group_id": ELIGIBLE, "approver_group_id": APPROVERS, "exclude_group_ids": [DEF_EXCLUDED],
            "allow_self_approval": False, "revoke_sessions": True, "enabled": True,
            "default_minutes": 60, "max_minutes": 480}
    body.update(changes)
    return body


class Base(unittest.TestCase):
    def setUp(self):
        if PG_URL:
            self.schema = "jit_test_" + uuid4().hex[:12]
            self._base = create_engine(PG_URL, pool_pre_ping=True)
            with self._base.begin() as cn:
                cn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            self.engine = self._base.execution_options(schema_translate_map={None: self.schema})
        else:
            self.engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool,
                                        connect_args={"check_same_thread": False})
        ensure_jit_schema(self.engine)
        self.clock = Clock()
        self.memberships = {
            ADMIN: {ADMIN_GROUP, ELIGIBLE, APPROVERS},
            REQUESTER: {ELIGIBLE},
            APPROVER: {APPROVERS},
            OUTSIDER: set(),
            BREAK_GLASS: {ELIGIBLE, ADMIN_GROUP, APPROVERS},
        }
        self.cfg = settings()
        self.directory = FakeDirectory(self.memberships)
        self.verifier = TokenVerifier(TENANT, API, API, "c1", fetch=lambda: JWKS, clock=self.clock)
        self.api = JitService(self.engine, self.cfg, self.directory, self.verifier, clock=self.clock)
        self.graph = FakeGraph(self.memberships)
        self.worker = WorkerService(self.engine, worker_settings(), self.graph,
                                    TokenVerifier(TENANT, API, API, "c1", fetch=lambda: JWKS, clock=self.clock),
                                    b"k" * 32, clock=self.clock)
        self.worker.check_policy()

    def tearDown(self):
        if PG_URL:
            with self._base.begin() as cn:
                cn.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
            self._base.dispose()

    def actor(self, oid):
        return JitService.actor(claims_of(token(oid, self.clock)))

    def tok(self, oid, **kw):
        return token(oid, self.clock, **kw)

    def define(self, **changes):
        result = self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body(**changes))
        self.worker.sync_catalog()
        self.worker.attest_definitions()
        return result["id"]

    def request(self, definition_id, oid=REQUESTER, minutes=60, **extra):
        body = {"definition_id": definition_id, "minutes": minutes, "justification": "障害対応のため設定を確認します", **extra}
        tok = self.tok(oid)
        return self.api.create_request(self.actor(oid), tok, body, claims_of(tok))["id"]

    def approve(self, request_id, oid=APPROVER):
        tok = self.tok(oid)
        return self.api.approve(self.actor(oid), tok, request_id, {"comment": "OK"}, claims_of(tok))

    def row(self, request_id):
        with self.engine.connect() as cn:
            return cn.execute(select(requests).where(requests.c.id == request_id)).first()

    def alert_kinds(self):
        with self.engine.connect() as cn:
            return [a.kind for a in cn.execute(select(alerts))]

    def run_worker(self):
        self.worker.check_policy()
        return self.worker.cycle()


class TokenTests(Base):
    def test_verifier_requires_context_client_and_tenant(self):
        self.assertEqual(self.verifier.verify(self.tok(ADMIN))["oid"], ADMIN)
        for kwargs, code in (({"acrs": ()}, "step_up_required"), ({"acrs": ("c2",)}, "step_up_required"),
                             ({"azp": WORKER_APP}, "token_client_invalid")):
            with self.assertRaises(Exception) as caught:
                self.verifier.verify(self.tok(ADMIN, **kwargs))
            self.assertEqual(caught.exception.code, code)
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = jwt.encode(claims_of(self.tok(ADMIN)), other, algorithm="RS256", headers={"kid": "test-kid"})
        with self.assertRaises(Exception) as caught:
            self.verifier.verify(forged)
        self.assertEqual(caught.exception.code, "token_invalid")

    def test_step_up_must_be_fresh(self):
        with self.assertRaises(JitError) as caught:
            self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN, age=601), definition_body())
        self.assertEqual(caught.exception.code, "step_up_stale")
        with self.assertRaises(JitError) as caught:
            self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN, acrs=()), definition_body())
        self.assertEqual(caught.exception.code, "step_up_required")

    def test_step_up_cannot_be_reused(self):
        tok = self.tok(ADMIN)
        self.api.save_definition(self.actor(ADMIN), tok, definition_body())
        with self.assertRaises(JitError) as caught:
            self.api.save_definition(self.actor(ADMIN), tok, definition_body(name="other"))
        self.assertEqual(caught.exception.code, "step_up_reused")

    def test_step_up_must_belong_to_the_signed_in_user(self):
        with self.assertRaises(JitError) as caught:
            self.api.save_definition(self.actor(ADMIN), self.tok(APPROVER), definition_body())
        self.assertEqual(caught.exception.code, "identity_mismatch")


class DefinitionTests(Base):
    def test_validation(self):
        for changes, code in (({"role_ids": []}, "definition_roles_invalid"),
                              ({"max_minutes": 481}, "definition_minutes_invalid"),
                              ({"default_minutes": 600, "max_minutes": 480}, "definition_minutes_invalid"),
                              ({"eligible_group_id": DEF_EXCLUDED}, "definition_groups_invalid"),
                              ({"allow_self_approval": "yes"}, "definition_flags_invalid"),
                              ({"name": "a\x00b"}, "definition_text_invalid")):
            with self.assertRaises(JitError) as caught:
                self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body(**changes))
            self.assertEqual(caught.exception.code, code, changes)

    def test_unknown_group_is_rejected(self):
        self.directory.unknown_groups.add(APPROVERS)
        with self.assertRaises(JitError) as caught:
            self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body())
        self.assertEqual(caught.exception.code, "definition_group_not_found")

    def test_worker_attests_and_clears_token(self):
        definition_id = self.define()
        with self.engine.connect() as cn:
            version = cn.execute(select(definition_versions)).first()
            ev = cn.execute(select(evidence)).first()
        self.assertTrue(version.attestation)
        self.assertIsNone(ev.token)
        self.assertIsNotNone(ev.verified_at)
        self.assertEqual(self.api.admin_definitions()["definitions"][0]["id"], definition_id)

    def test_non_admin_author_is_not_attested(self):
        self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body())
        self.memberships[ADMIN].discard(ADMIN_GROUP)
        self.worker.attest_definitions()
        with self.engine.connect() as cn:
            version = cn.execute(select(definition_versions)).first()
        self.assertIsNone(version.attestation)
        self.assertEqual(version.attest_error, "definition_author_not_admin")
        self.assertIn("definition_attestation_failed", self.alert_kinds())

    def test_tampered_content_is_not_attested(self):
        self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body())
        with self.engine.begin() as cn:
            content = json.loads(cn.execute(select(definition_versions.c.content)).scalar_one())
            content["eligible_group_id"] = EXCLUDED
            cn.execute(update(definition_versions).values(content=json.dumps(content)))
        self.worker.attest_definitions()
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(definition_versions.c.attest_error)).scalar_one(),
                             "definition_evidence_mismatch")

    def test_late_attestation_fails_closed(self):
        self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body())
        self.clock.advance(minutes=41)
        self.worker.attest_definitions()
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(definition_versions.c.attest_error)).scalar_one(), "evidence_expired")

    def test_update_requires_current_version_and_cancels_open_requests(self):
        definition_id = self.define()
        request_id = self.request(definition_id)
        with self.assertRaises(JitError) as caught:
            self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body(version=5), definition_id)
        self.assertEqual(caught.exception.code, "definition_conflict")
        self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body(version=1, max_minutes=120),
                                 definition_id)
        row = self.row(request_id)
        self.assertEqual((row.status, row.failure_code), ("cancelled", "definition_changed"))


class RequestTests(Base):
    def test_request_requires_attested_definition(self):
        result = self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body())
        with self.assertRaises(JitError) as caught:
            self.request(result["id"])
        self.assertEqual(caught.exception.code, "definition_not_attested")

    def test_eligibility(self):
        definition_id = self.define()
        cases = ((OUTSIDER, "requester_not_eligible"), (BREAK_GLASS, "requester_protected"))
        for oid, code in cases:
            with self.assertRaises(JitError) as caught:
                self.request(definition_id, oid=oid)
            self.assertEqual(caught.exception.code, code)
        self.memberships[REQUESTER].add(EXCLUDED)
        with self.assertRaises(JitError) as caught:
            self.request(definition_id)
        self.assertEqual(caught.exception.code, "requester_excluded")
        self.memberships[REQUESTER] = {ELIGIBLE, DEF_EXCLUDED}
        with self.assertRaises(JitError) as caught:
            self.request(definition_id)
        self.assertEqual(caught.exception.code, "requester_excluded")

    def test_minutes_justification_and_overlap(self):
        definition_id = self.define(max_minutes=120)
        for minutes in (10, 121, True):
            with self.assertRaises(JitError):
                self.request(definition_id, minutes=minutes)
        with self.assertRaises(JitError) as caught:
            self.api.create_request(self.actor(REQUESTER), self.tok(REQUESTER),
                                    {"definition_id": definition_id, "minutes": 60, "justification": "short"}, {})
        self.assertEqual(caught.exception.code, "request_invalid")
        self.request(definition_id)
        with self.assertRaises(JitError) as caught:
            self.request(definition_id)
        self.assertEqual(caught.exception.code, "request_overlaps")
        other = self.define(name="重複ロール", role_ids=[PP_ADMIN, GLOBAL_READER])
        with self.assertRaises(JitError) as caught:
            self.request(other)
        self.assertEqual(caught.exception.code, "request_overlaps")

    def test_approval_rules(self):
        definition_id = self.define()
        request_id = self.request(definition_id)
        with self.assertRaises(JitError) as caught:
            self.approve(request_id, oid=OUTSIDER)
        self.assertEqual(caught.exception.code, "approver_not_allowed")
        own = self.request(self.define(name="自分用", role_ids=[GLOBAL_READER]), oid=ADMIN)
        with self.assertRaises(JitError) as caught:
            self.approve(own, oid=ADMIN)
        self.assertEqual(caught.exception.code, "self_approval_forbidden")
        self.assertEqual(self.approve(request_id)["status"], "approved")
        with self.assertRaises(JitError):
            self.approve(request_id)

    def test_expired_approval_window(self):
        definition_id = self.define()
        request_id = self.request(definition_id)
        with self.engine.begin() as cn:
            cn.execute(update(requests).where(requests.c.id == request_id).values(
                approval_deadline=self.clock() - timedelta(seconds=1)))
        self.assertEqual(self.approve(request_id)["status"], "expired")
        self.assertEqual(self.row(request_id).status, "expired")

    def test_self_approval_when_allowed(self):
        definition_id = self.define(allow_self_approval=True)
        request_id = self.request(definition_id, oid=ADMIN, self_approve=True)
        row = self.row(request_id)
        self.assertEqual((row.status, row.approver_oid, row.approval_evidence_id),
                         ("approved", ADMIN, row.request_evidence_id))
        with self.assertRaises(JitError) as caught:
            self.request(self.define(name="他人承認", role_ids=[GLOBAL_READER]), oid=REQUESTER, self_approve=True)
        self.assertEqual(caught.exception.code, "self_approval_forbidden")

    def test_reject_cancel_and_end(self):
        definition_id = self.define()
        first = self.request(definition_id)
        self.api.reject(self.actor(APPROVER), first, {"comment": "不要"}, {})
        self.assertEqual(self.row(first).status, "rejected")
        second = self.request(definition_id)
        with self.assertRaises(JitError):
            self.api.cancel(self.actor(APPROVER), second)
        self.api.cancel(self.actor(REQUESTER), second)
        self.assertEqual(self.row(second).status, "cancelled")
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(func.count()).select_from(evidence)
                                        .where(evidence.c.token.is_not(None))).scalar_one(), 0)
        third = self.request(definition_id)
        self.approve(third)
        with self.assertRaises(JitError) as caught:
            self.api.end(self.actor(APPROVER), third, {}, {})
        self.assertEqual(caught.exception.code, "request_not_owner")
        with self.assertRaises(JitError) as caught:
            self.api.end(self.actor(ADMIN), third, {}, {})
        self.assertEqual(caught.exception.code, "comment_required")
        self.assertEqual(self.api.end(self.actor(ADMIN), third, {"comment": "不審"}, {})["end_reason"], "revoked")

    def test_overview(self):
        definition_id = self.define()
        self.request(definition_id)
        view = self.api.overview(self.actor(APPROVER), {})
        self.assertEqual(len(view["approvals"]), 1)
        self.assertEqual(view["definitions"], [])
        mine = self.api.overview(self.actor(REQUESTER), {})
        self.assertEqual([d["id"] for d in mine["definitions"]], [definition_id])
        self.assertEqual(mine["definitions"][0]["roles"][0]["name"], "Power Platform Administrator")
        self.assertEqual(mine["my_requests"][0]["status"], "pending")
        self.assertFalse(mine["me"]["is_admin"])
        self.assertTrue(self.api.overview(self.actor(ADMIN), {})["me"]["is_admin"])


class WorkerTests(Base):
    def approved(self, **definition):
        definition_id = self.define(**definition)
        request_id = self.request(definition_id)
        self.approve(request_id)
        return request_id

    def test_policy_evaluation(self):
        protected = {BREAK_GLASS}
        combos = lambda _id: ["fido2"]  # noqa: E731
        self.assertEqual(evaluate_policies([valid_policy()], "c1", protected, combos), (True, None))
        self.assertEqual(evaluate_policies([], "c1", protected, combos), (False, "policy_missing"))
        self.assertEqual(evaluate_policies([valid_policy(state="enabledForReportingButNotEnforced")], "c1",
                                           protected, combos), (False, "policy_missing"))
        weak = valid_policy(grantControls={"builtInControls": [], "authenticationStrength": {"id": "x"}})
        self.assertEqual(evaluate_policies([weak], "c1", protected, lambda _id: ["fido2", "password"]),
                         (False, "policy_strength"))
        either = valid_policy(grantControls={"operator": "OR", "builtInControls": ["mfa"],
                                             "authenticationStrength": {"id": "00000000-0000-0000-0000-000000000004"}})
        self.assertEqual(evaluate_policies([either], "c1", protected, combos), (False, "policy_strength"))
        for extra in ({"termsOfUse": ["tou-id"]}, {"customAuthenticationFactors": ["factor"]}):
            loose = valid_policy(grantControls={"operator": "OR", "builtInControls": [], **extra,
                                                "authenticationStrength": {"id": "00000000-0000-0000-0000-000000000004"}})
            self.assertEqual(evaluate_policies([loose], "c1", protected, combos), (False, "policy_strength"), extra)
            strict = valid_policy(grantControls={"operator": "AND", "builtInControls": [], **extra,
                                                 "authenticationStrength": {"id": "00000000-0000-0000-0000-000000000004"}})
            self.assertEqual(evaluate_policies([strict], "c1", protected, combos), (True, None), extra)
        self.assertEqual(evaluate_policies([valid_policy(sessionControls={})], "c1", protected, combos),
                         (False, "policy_frequency"))
        bad_users = valid_policy()
        bad_users["conditions"] = json.loads(json.dumps(bad_users["conditions"]))
        bad_users["conditions"]["users"]["excludeGroups"] = [EXCLUDED]
        self.assertEqual(evaluate_policies([bad_users], "c1", protected, combos), (False, "policy_exclusions"))

    def test_invalid_policy_blocks_activation(self):
        request_id = self.approved()
        self.graph.policies = []
        self.worker._policy_checked = None
        self.run_worker()
        self.assertEqual(self.row(request_id).status, "approved")
        self.assertIn("step_up_policy_invalid", self.alert_kinds())
        with self.engine.connect() as cn:
            self.assertFalse(cn.execute(select(worker_state.c.policy_ok)).scalar_one())
        with self.assertRaises(JitError) as caught:
            self.request(self.api.admin_definitions()["definitions"][0]["id"])
        self.assertEqual(caught.exception.code, "step_up_policy_unverified")

    def test_evidence_before_policy_confirmation_is_rejected(self):
        request_id = self.approved()
        self.graph.policies = []
        self.worker._policy_checked = None
        self.worker.check_policy()
        self.clock.advance(minutes=6)
        self.graph.policies = [valid_policy()]
        self.worker._policy_checked = None
        self.run_worker()
        self.assertEqual(self.row(request_id).failure_code, "evidence_before_policy")
        self.assertEqual(self.graph.assignments, {})

    def test_policy_confirmation_survives_restart(self):
        request_id = self.approved()
        restarted = WorkerService(self.engine, worker_settings(), self.graph, self.worker.verifier, b"k" * 32,
                                  clock=self.clock)
        self.clock.advance(minutes=6)
        restarted.check_policy()
        restarted.cycle()
        self.assertEqual(self.row(request_id).status, "active")

    def test_policy_read_failure_right_after_restart_keeps_confirmation(self):
        request_id = self.approved()
        restarted = WorkerService(self.engine, worker_settings(), self.graph, self.worker.verifier, b"k" * 32,
                                  clock=self.clock)

        def unavailable():
            raise WorkerError("policies_throttled")

        self.graph.conditional_access_policies = unavailable
        self.clock.advance(minutes=6)
        self.assertIn("policies_throttled", restarted.cycle())
        self.assertEqual(self.row(request_id).status, "active")
        self.assertNotIn("step_up_policy_invalid", self.alert_kinds())
        self.clock.advance(minutes=31)
        restarted._policy_checked = None
        restarted.cycle()
        self.assertIn("step_up_policy_invalid", self.alert_kinds())

    def test_activation_and_expiry(self):
        request_id = self.approved()
        self.run_worker()
        row = self.row(request_id)
        self.assertEqual(row.status, "active")
        self.assertEqual(len(self.graph.assignments), 1)
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(func.count()).select_from(evidence)
                                        .where(evidence.c.token.is_not(None))).scalar_one(), 0)
            record = cn.execute(select(assignments)).first()
        self.assertEqual((record.status, record.role_id), ("active", PP_ADMIN))
        self.clock.advance(minutes=61)
        self.worker.cycle()
        row = self.row(request_id)
        self.assertEqual((row.status, row.end_reason), ("ended", "expired"))
        self.assertEqual(self.graph.assignments, {})
        with self.engine.connect() as cn:
            kinds = [json.loads(o.payload).get("user_id") for o in cn.execute(
                select(outbox).where(outbox.c.kind == "revoke_sessions"))]
            self.assertTrue(verify_audit_chain(cn)["ok"])
        self.assertEqual(kinds, [REQUESTER])

    def test_self_approved_request_activates(self):
        definition_id = self.define(allow_self_approval=True)
        request_id = self.request(definition_id, oid=ADMIN, self_approve=True)
        self.run_worker()
        self.assertEqual(self.row(request_id).status, "active")

    def test_early_return(self):
        request_id = self.approved()
        self.run_worker()
        self.api.end(self.actor(REQUESTER), request_id, {}, {})
        self.worker.cycle()
        row = self.row(request_id)
        self.assertEqual((row.status, row.end_reason), ("ended", "returned"))
        self.assertEqual(self.graph.assignments, {})

    def test_tampered_request_is_rejected(self):
        request_id = self.approved()
        with self.engine.begin() as cn:
            cn.execute(update(requests).where(requests.c.id == request_id).values(minutes=480))
        self.run_worker()
        row = self.row(request_id)
        self.assertEqual((row.status, row.failure_code), ("failed", "request_evidence_mismatch"))
        self.assertEqual(self.graph.assignments, {})
        self.assertIn("activation_rejected", self.alert_kinds())

    def test_forged_approval_is_rejected(self):
        definition_id = self.define()
        request_id = self.request(definition_id)
        with self.engine.begin() as cn:
            cn.execute(update(requests).where(requests.c.id == request_id).values(
                status="approved", approver_oid=APPROVER))
        self.run_worker()
        self.assertEqual(self.row(request_id).failure_code, "approval_missing")
        self.assertEqual(self.graph.assignments, {})

    def test_forged_definition_is_rejected(self):
        request_id = self.approved()
        with self.engine.begin() as cn:
            content = json.loads(cn.execute(select(definition_versions.c.content)).scalar_one())
            content["role_ids"] = [GA]
            cn.execute(update(definition_versions).values(content=json.dumps(content)))
        self.run_worker()
        self.assertEqual(self.row(request_id).failure_code, "definition_attestation_invalid")
        self.assertEqual(self.graph.assignments, {})

    def test_eligibility_is_rechecked(self):
        request_id = self.approved()
        self.memberships[REQUESTER].discard(ELIGIBLE)
        self.run_worker()
        self.assertEqual(self.row(request_id).failure_code, "requester_not_eligible")
        self.memberships[REQUESTER].add(ELIGIBLE)
        request_id = self.approved(name="二つ目", role_ids=[GLOBAL_READER])
        self.memberships[APPROVER].discard(APPROVERS)
        self.worker.cycle()
        self.assertEqual(self.row(request_id).failure_code, "approver_not_allowed")

    def test_stale_approval_evidence(self):
        request_id = self.approved()
        self.clock.advance(minutes=41)
        self.run_worker()
        self.assertEqual(self.row(request_id).failure_code, "evidence_expired")

    def test_standing_assignment_is_never_touched(self):
        request_id = self.approved()
        standing_id = self.graph._put(REQUESTER, PP_ADMIN)
        self.run_worker()
        self.assertEqual(self.row(request_id).failure_code, "already_assigned")
        self.assertIn(standing_id, self.graph.assignments)
        self.assertEqual(self.graph.deleted, [])

    def test_ambiguous_create_is_recorded(self):
        request_id = self.approved()
        self.graph.create_then_fail.add(PP_ADMIN)
        self.run_worker()
        self.assertEqual(self.row(request_id).status, "active")
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(assignments.c.assignment_id)).scalar_one(), self.graph.created[0])

    def test_partial_failure_rolls_back(self):
        request_id = self.approved(role_ids=[PP_ADMIN, GLOBAL_READER])
        self.graph.fail_create[GLOBAL_READER] = WorkerError("assignment_create_rejected", permanent=True)
        self.run_worker()
        self.assertEqual(self.row(request_id).status, "failed")
        self.assertEqual(self.graph.assignments, {})

    def test_removal_failure_alerts(self):
        request_id = self.approved()
        self.run_worker()
        self.graph.fail_delete = True
        self.clock.advance(minutes=61)
        self.worker.cycle()
        self.assertEqual(self.row(request_id).status, "active")
        self.clock.advance(minutes=6)
        self.worker.cycle()
        self.assertIn("removal_delayed", self.alert_kinds())
        self.graph.fail_delete = False
        self.worker.cycle()
        self.assertEqual(self.row(request_id).status, "ended")

    def test_reconcile_missing_and_out_of_band(self):
        standing_ga = self.graph._put(ADMIN, GA)
        request_id = self.approved()
        self.run_worker()
        with self.engine.connect() as cn:
            baseline = {s.assignment_id: s.status for s in cn.execute(select(standing))}
        self.assertEqual(baseline, {standing_ga: "baseline"})
        self.assertNotIn("out_of_band_assignment", self.alert_kinds())
        jit_assignment = next(iter(a for a in self.graph.assignments if a != standing_ga))
        self.graph.assignments.pop(jit_assignment)
        rogue = self.graph._put(OUTSIDER, GA)
        self.clock.advance(minutes=6)
        self.worker.cycle()
        self.assertEqual((self.row(request_id).status, self.row(request_id).end_reason), ("ended", "removed_externally"))
        kinds = self.alert_kinds()
        self.assertIn("assignment_missing", kinds)
        self.assertIn("out_of_band_assignment", kinds)
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(standing.c.status).where(standing.c.assignment_id == rogue)).scalar_one(),
                             "new")

    def test_repeat_activation_reuses_the_same_assignment_id_safely(self):
        definition_id = self.define()
        first = self.request(definition_id)
        self.approve(first)
        self.run_worker()
        assignment_id = f"ra-{PP_ADMIN}-{REQUESTER}-1"
        self.assertIn(assignment_id, self.graph.assignments)
        self.api.end(self.actor(REQUESTER), first, {}, {})
        self.worker.cycle()
        self.assertEqual(self.row(first).status, "ended")
        # The same user activates the same role again: Entra hands out the same ID.
        self.clock.advance(minutes=6)
        second = self.request(definition_id)
        self.approve(second)
        self.worker.cycle()
        self.assertEqual(self.row(second).status, "active")
        self.clock.advance(minutes=6)
        self.worker.cycle()
        self.assertEqual(self.row(second).status, "active")
        self.assertIn(assignment_id, self.graph.assignments)
        self.assertNotIn("out_of_band_assignment", self.alert_kinds())
        self.assertNotIn("orphan_removed", self.alert_kinds())
        self.clock.advance(minutes=60)
        self.worker.cycle()
        self.assertEqual(self.row(second).status, "ended")
        # An administrator later grants the role outside JIT: detected, never deleted.
        self.clock.advance(minutes=30)
        self.graph._put(REQUESTER, PP_ADMIN)
        deleted_before = list(self.graph.deleted)
        self.clock.advance(minutes=6)
        self.worker.cycle()
        self.assertIn(assignment_id, self.graph.assignments)
        self.assertEqual(self.graph.deleted, deleted_before)
        with self.engine.connect() as cn:
            alert = cn.execute(select(alerts).where(alerts.c.kind == "out_of_band_assignment")).first()
        self.assertEqual(alert.severity, "critical")
        self.assertIn("再び割り当て", alert.message)

    def test_long_approval_window_keeps_evidence(self):
        self.cfg = settings(jit_approval_timeout_minutes=1440)
        self.api = JitService(self.engine, self.cfg, self.directory, self.verifier, clock=self.clock)
        self.worker.cfg = worker_settings(approval_timeout_minutes=1440)
        request_id = self.request(self.define())
        for _ in range(40):
            self.clock.advance(minutes=5)
            self.worker.cycle()
        self.approve(request_id)
        self.worker.cycle()
        self.assertEqual(self.row(request_id).status, "active")

    def test_recent_authentication_change_blocks_activation(self):
        recent = (self.clock() - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        request_id = self.approved()
        self.graph.methods[REQUESTER] = [{"@odata.type": "#microsoft.graph.fido2AuthenticationMethod",
                                          "createdDateTime": recent}]
        self.run_worker()
        self.assertEqual(self.row(request_id).failure_code, "recent_authentication_change")
        self.assertIn("activation_rejected", self.alert_kinds())
        self.assertEqual(self.graph.assignments, {})
        second = self.approved(name="二つ目", role_ids=[GLOBAL_READER])
        self.graph.methods[REQUESTER] = [
            {"@odata.type": "#microsoft.graph.fido2AuthenticationMethod",
             "createdDateTime": (self.clock() - timedelta(hours=30)).isoformat()},
            {"@odata.type": "#microsoft.graph.passwordAuthenticationMethod", "createdDateTime": recent}]
        self.worker.cycle()
        self.assertEqual(self.row(second).status, "active")

    def test_recent_tap_of_approver_or_author_is_rejected(self):
        self.graph.methods[ADMIN] = [{"@odata.type": "#microsoft.graph.temporaryAccessPassAuthenticationMethod"}]
        self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN), definition_body())
        self.worker.attest_definitions()
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(definition_versions.c.attest_error)).scalar_one(),
                             "recent_authentication_change")
        self.graph.methods.clear()
        self.worker.cfg = worker_settings(recent_auth_hours=0)
        definition_id = self.api.save_definition(self.actor(ADMIN), self.tok(ADMIN),
                                                 definition_body(name="二つ目", role_ids=[GLOBAL_READER]))["id"]
        self.worker.attest_definitions()
        self.worker.cfg = worker_settings()
        request_id = self.request(definition_id)
        self.approve(request_id)
        self.graph.methods[APPROVER] = [{"@odata.type": "#microsoft.graph.temporaryAccessPassAuthenticationMethod",
                                         "createdDateTime": self.clock().isoformat()}]
        self.worker.cycle()
        self.assertEqual(self.row(request_id).failure_code, "recent_authentication_change")

    def test_one_failing_item_does_not_block_other_removals(self):
        first = self.approved()
        second = self.approved(name="二つ目", role_ids=[GLOBAL_READER])
        self.run_worker()
        self.assertEqual({self.row(first).status, self.row(second).status}, {"active"})
        with self.engine.connect() as cn:
            poison = cn.execute(select(assignments.c.assignment_id).where(
                assignments.c.request_id == first)).scalar_one()
        original = self.graph.delete_assignment

        def delete(assignment_id):
            if assignment_id == poison:
                raise RuntimeError("unexpected")
            return original(assignment_id)

        self.graph.delete_assignment = delete
        self.clock.advance(minutes=61)
        errors = self.worker.cycle()
        self.assertEqual(self.row(second).status, "ended")
        self.assertEqual(self.row(first).status, "active")
        self.assertIn("worker_item_failed", self.alert_kinds())
        self.assertEqual(errors, [])
        self.graph.delete_assignment = original
        self.worker.cycle()
        self.assertEqual(self.row(first).status, "ended")

    def test_interrupted_activation_is_rolled_back(self):
        request_id = self.approved()
        assignment_id = self.graph._put(REQUESTER, PP_ADMIN)
        now = self.clock()
        with self.engine.begin() as cn:
            cn.execute(update(requests).where(requests.c.id == request_id).values(status="activating"))
            cn.execute(assignments.insert().values(id=str(uuid4()), request_id=request_id, role_id=PP_ADMIN,
                                                   principal_id=REQUESTER, assignment_id=assignment_id,
                                                   status="active", created_at=now))
        self.worker.recover_interrupted()
        self.assertEqual(self.row(request_id).failure_code, "activation_interrupted")
        self.assertEqual(self.graph.assignments, {})

    def test_catalog_sync_and_protected_requester(self):
        self.worker.sync_catalog()
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(select(func.count()).select_from(role_catalog)).scalar_one(), 3)
        definition_id = self.define()
        request_id = self.request(definition_id)
        self.approve(request_id)
        with self.engine.begin() as cn:
            cn.execute(update(requests).where(requests.c.id == request_id).values(requester_oid=BREAK_GLASS))
        self.run_worker()
        self.assertEqual(self.row(request_id).status, "failed")
        self.assertEqual(self.graph.assignments, {})


class AuditAndOutboxTests(Base):
    def test_audit_chain_detects_edits(self):
        self.define()
        with self.engine.connect() as cn:
            self.assertTrue(verify_audit_chain(cn)["ok"])
        with self.engine.begin() as cn:
            cn.execute(update(audit).where(audit.c.seq == 1).values(detail="{}"))
        with self.engine.connect() as cn:
            self.assertEqual(verify_audit_chain(cn), {"ok": False, "entries": 1, "first_invalid_seq": 1})

    def test_outbox_delivery(self):
        definition_id = self.define()
        request_id = self.request(definition_id)
        self.approve(request_id)
        self.run_worker()
        self.clock.advance(minutes=61)
        self.worker.cycle()
        self.api.process_outbox(limit=100)
        recipients = {r for _, rs, _, _ in self.directory.mail for r in rs}
        self.assertEqual(recipients, {"ops@example.test", "channel@example.test", "user2@example.test"})
        self.assertEqual(self.directory.revoked, [REQUESTER])
        with self.engine.connect() as cn:
            self.assertEqual({o.status for o in cn.execute(select(outbox))}, {"done"})

    def test_outbox_retries_then_fails(self):
        with self.engine.begin() as cn:
            append_audit(cn, "test", detail={})
            from app.jit.common import enqueue
            enqueue(cn, "revoke_sessions", {"user_id": "not-a-guid"}, at=self.clock())
        for _ in range(8):
            self.api.process_outbox()
            self.clock.advance(hours=2)
        with self.engine.connect() as cn:
            row = cn.execute(select(outbox)).first()
        self.assertEqual((row.status, row.attempts, row.last_error), ("failed", 8, "revoke_unavailable"))


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        self.app = FastAPI()
        self.app.include_router(jit_routes.router)
        self.app.include_router(jit_routes.health_router)
        self.patches = []

        def fake_user():
            return object()

        from app.auth import get_current_user
        self.app.dependency_overrides[get_current_user] = fake_user
        original_verify = jit_routes.auth._verify_token
        jit_routes.auth._verify_token = lambda tok: claims_of(tok)
        self.addCleanup(setattr, jit_routes.auth, "_verify_token", original_verify)
        original_service, original_settings = jit_routes._service, jit_routes.settings
        jit_routes._service = self.api
        self.addCleanup(setattr, jit_routes, "_service", original_service)
        jit_routes.settings = self.cfg
        self.addCleanup(setattr, jit_routes, "settings", original_settings)
        original_engine = jit_routes.engine
        jit_routes.engine = self.engine
        self.addCleanup(setattr, jit_routes, "engine", original_engine)
        self.client = TestClient(self.app)

    def auth(self, oid, **kw):
        return {"Authorization": "Bearer " + self.tok(oid, **kw)}

    def test_disabled_and_misconfigured(self):
        jit_routes.settings = settings(jit_enabled=False)
        self.assertEqual(self.client.get("/api/jit/overview", headers=self.auth(ADMIN)).status_code, 404)
        jit_routes.settings = settings(jit_auth_context="context")
        self.assertEqual(self.client.get("/api/jit/overview", headers=self.auth(ADMIN)).status_code, 503)

    def test_flow_over_http(self):
        response = self.client.post("/api/jit/admin/definitions", json=definition_body(),
                                    headers=self.auth(REQUESTER))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "admin_required")
        response = self.client.post("/api/jit/admin/definitions", json=definition_body(),
                                    headers=self.auth(ADMIN, acrs=()))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "step_up_required")
        response = self.client.post("/api/jit/admin/definitions", json=definition_body(), headers=self.auth(ADMIN))
        self.assertEqual(response.status_code, 201)
        self.worker.sync_catalog()
        self.worker.attest_definitions()
        definition_id = response.json()["id"]
        overview = self.client.get("/api/jit/overview", headers=self.auth(REQUESTER, acrs=())).json()
        self.assertEqual(overview["definitions"][0]["id"], definition_id)
        response = self.client.post("/api/jit/requests", headers=self.auth(REQUESTER), json={
            "definition_id": definition_id, "minutes": 30, "justification": "月次の設定確認を行います"})
        self.assertEqual(response.status_code, 201)
        request_id = response.json()["id"]
        response = self.client.post(f"/api/jit/requests/{request_id}/approve", headers=self.auth(APPROVER), json={})
        self.assertEqual(response.json()["status"], "approved")
        for path in ("/api/jit/admin/monitor", "/api/jit/admin/audit", "/api/jit/admin/requests?status=open",
                     "/api/jit/admin/definitions"):
            self.assertEqual(self.client.get(path, headers=self.auth(ADMIN, acrs=())).status_code, 200, path)
        self.assertEqual(self.client.get("/api/jit/admin/requests?status=bogus",
                                         headers=self.auth(ADMIN, acrs=())).status_code, 400)
        self.assertEqual(self.client.get("/api/health/jit").status_code, 503)
        self.run_worker()
        self.assertEqual(self.client.get("/api/health/jit").status_code, 200)
        items = self.client.get("/api/jit/admin/requests", headers=self.auth(ADMIN, acrs=())).json()["items"]
        self.assertEqual(items[0]["assignments"][0]["status"], "active")


class _Tokens:
    def token(self):
        return "graph-test-token"

    def invalidate(self):
        pass

    def close(self):
        pass


class WorkerGraphTests(unittest.TestCase):
    def graph(self, handler):
        import httpx
        from app.jit.worker_graph import WorkerGraph
        self.requests = []

        def record(request):
            self.requests.append(request)
            return handler(request)

        return WorkerGraph(_Tokens(), client=httpx.Client(transport=httpx.MockTransport(record)))

    def test_role_definitions_merge_beta_flags_and_tolerate_beta_failure(self):
        import httpx

        def handler(request):
            if request.url.path.startswith("/beta/"):
                return httpx.Response(200, json={"value": [{"id": GA, "isPrivileged": True}]})
            return httpx.Response(200, json={"value": [{"id": GA, "displayName": "Global Administrator"},
                                                       {"id": GLOBAL_READER, "displayName": "Global Reader"}]})

        roles = {r["id"]: r for r in self.graph(handler).role_definitions()}
        self.assertTrue(roles[GA]["isPrivileged"])
        self.assertNotIn("isPrivileged", roles[GLOBAL_READER])
        self.assertTrue(all("isPrivileged" not in str(r.url) or r.url.path.startswith("/beta/")
                            for r in self.requests))

        def failing_beta(request):
            if request.url.path.startswith("/beta/"):
                return httpx.Response(403, json={})
            return httpx.Response(200, json={"value": [{"id": GA, "displayName": "Global Administrator"}]})

        self.assertEqual(len(self.graph(failing_beta).role_definitions()), 1)

    def test_assignment_create_and_delete_outcomes(self):
        import httpx
        outcomes = {
            "created": httpx.Response(201, json={"id": "ra-1"}),
            "conflict": httpx.Response(400, text='{"error":{"message":"A conflicting object with one or more of '
                                                  'the specified property values is present in the directory."}}'),
            "denied": httpx.Response(403, json={}),
            "busy": httpx.Response(503, json={}),
        }
        for name, response in outcomes.items():
            graph = self.graph(lambda request, r=response: r)
            if name == "created":
                self.assertEqual(graph.create_assignment(REQUESTER, PP_ADMIN), "ra-1")
                body = json.loads(self.requests[0].content)
                self.assertEqual(body["directoryScopeId"], "/")
                continue
            with self.assertRaises(WorkerError) as caught:
                graph.create_assignment(REQUESTER, PP_ADMIN)
            expected = {"conflict": ("assignment_conflict", True), "denied": ("assignment_create_rejected", True),
                        "busy": ("assignment_create_throttled", False)}[name]
            self.assertEqual((caught.exception.code, caught.exception.permanent), expected)
        for status, result in ((204, True), (404, False)):
            self.assertEqual(self.graph(lambda request, s=status: httpx.Response(s)).delete_assignment("ra-1"), result)
        with self.assertRaises(WorkerError):
            self.graph(lambda request: httpx.Response(500)).delete_assignment("ra-1")

    def test_paging_rejects_foreign_links_and_filters_are_encoded(self):
        import httpx

        def handler(request):
            return httpx.Response(200, json={"value": [], "@odata.nextLink": "https://evil.example.test/v1.0/x"})

        with self.assertRaises(WorkerError) as caught:
            self.graph(handler).principal_assignments(REQUESTER)
        self.assertEqual(caught.exception.code, "graph_next_link_invalid")
        self.assertIn("principalId%20eq%20%27" + REQUESTER, str(self.requests[0].url))

    def test_membership_checks_are_chunked(self):
        import httpx
        groups = [str(uuid4()) for _ in range(25)]

        def handler(request):
            sent = json.loads(request.content)["groupIds"]
            return httpx.Response(200, json={"value": [g for g in sent if g == groups[21]]})

        self.assertEqual(self.graph(handler).member_of(REQUESTER, groups), {groups[21]})
        self.assertEqual([len(json.loads(r.content)["groupIds"]) for r in self.requests], [20, 5])


class SettingsTests(unittest.TestCase):
    def test_worker_settings_validation(self):
        worker_settings().validate_all()
        for changes, code in (({"environment": "dev"}, "configuration_production_required"),
                              ({"client_id": API}, "configuration_worker_app_must_differ"),
                              ({"protected_user_ids": "x"}, "configuration_protected_invalid"),
                              ({"auth_context": "c100"}, "configuration_auth_context_invalid"),
                              ({"database_url": "sqlite://"}, "configuration_database_invalid")):
            with self.assertRaises(WorkerError) as caught:
                worker_settings(**changes).validate_all()
            self.assertEqual(caught.exception.code, code)

    def test_api_configuration_errors(self):
        self.assertEqual(jit_routes.configuration_errors(settings()), [])
        self.assertIn("JIT_ADMIN_GROUP_ID", jit_routes.configuration_errors(settings(jit_admin_group_id="")))
        self.assertIn("AUTH_MODE", jit_routes.configuration_errors(settings(auth_mode="dev")))
        self.assertIn("MOCK_RESET_ENABLED", jit_routes.configuration_errors(settings(mock_reset_enabled=True)))


if __name__ == "__main__":
    unittest.main()
