from __future__ import annotations

import asyncio
import base64
import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import ssl
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app import auth
from app.auth import CurrentUser
from app.config import Settings
from app.directory import routes
from app.directory.client import (
    AgentError, DirectoryClient, MAX_RESPONSE_BYTES, configuration_errors, valid_https_origin,
)
from app.directory.schemas import (
    AttributePreview, ChangeOwnPassword, DirectoryStatus, Operation, OperationPage, ResetPassword,
    UpdateAttributes, UserDetail, UserPage,
)
from app.directory.schema import metadata as workflow_metadata
from app.directory.native import NativeOperation, NativeOperationPage
from app.directory.service import DirectoryService

TENANT = "11111111-1111-4111-8111-111111111111"
ACTOR = "22222222-2222-4222-8222-222222222222"
TARGET = "33333333-3333-4333-8333-333333333333"
ORIGIN = "https://mountain.example.test"
SECRET = "Not-a-live-Password-123!"
VERSION = "dv1.c3ludGhldGljLXNuYXBzaG90." + "A" * 43
PRIMARY_DC = "dc01.example.test"
SECONDARY_DC = "dc02.example.test"
CLAIMS = {"tid": TENANT, "oid": ACTOR, "scp": "access_as_user", "idtyp": "user"}
USER = CurrentUser(ACTOR, "Test Admin", "admin@example.test", None, 0, True, ["admin", "directory_operator"])
OWN = "99999999-9999-4999-8999-999999999999"
SID = "S-1-5-21-1-2-3-1001"
SUMMARY = {"id": TARGET, "dn": "CN=Test,OU=Users,DC=example,DC=test",
           "account_name": "test", "display_name": "Test", "user_principal_name": "test@example.test"}
DETAIL = {**SUMMARY, "version": VERSION, "domain_controller": PRIMARY_DC, "attributes": [
    {"name": "department", "syntax": "text", "single_valued": True, "writable": True,
     "values": ["Department"], "value_state": "present"},
    {"name": "extensionCounter", "syntax": "large_integer", "single_valued": True, "writable": True,
     "values": ["133801234567890123"], "value_state": "present"},
]}


def config(**changes):
    values = dict(auth_mode="entra", entra_tenant_id=TENANT,
                  directory_admin_enabled=True, directory_public_origin=ORIGIN,
                  directory_agent_url="https://agent.example.test:7443",
                  directory_secret_key=base64.urlsafe_b64encode(bytes(range(32))).decode())
    values.update(changes)
    return Settings(_env_file=None, **values)


def operation(operation_id=None, action="attributes", status="succeeded", **updates):
    value = dict(operation_id=operation_id or str(uuid4()), user_id=TARGET, actor_id=ACTOR,
                 action=action, status=status, attribute_names=["department"],
                 started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:00:01Z",
                 code=None, message="Safe connector message", domain_controller=PRIMARY_DC)
    value.update(updates)
    return value


def mutation(**updates):
    value = dict(operation_id=str(uuid4()), expected_version=VERSION, confirmed=True,
                 changes=[{"name": "department", "values": ["New department"]}])
    value.update(updates)
    return value


class FakeClient:
    def __init__(self):
        self.calls = []
        self.error = None
        self.override = None

    def request(self, method, path, actor_id, result_type, **kwargs):
        self.calls.append((method, path, actor_id, copy.deepcopy(kwargs)))
        if self.error:
            raise self.error
        if result_type is DirectoryStatus and not (self.override is not None and "enabled" in self.override):
            return DirectoryStatus(enabled=True, available=True, message="ready", protocol_version=3)
        if result_type is UserDetail and path.startswith("/users/by-sid/"):
            own = copy.deepcopy(DETAIL)
            own["id"] = OWN
            own["attributes"].append({"name": "objectSid", "syntax": "sid", "single_valued": True,
                                      "writable": False, "values": [SID], "value_state": "present"})
            return UserDetail.model_validate(own)
        if result_type is AttributePreview and not (self.override is not None and "baseline_hash" in self.override):
            return AttributePreview(user=UserDetail.model_validate(DETAIL), changes=kwargs["body"]["changes"],
                                    baseline_hash="a" * 64, requires_approval=False)
        if self.override is not None:
            value = copy.deepcopy(self.override)
            if result_type is NativeOperation and method == "POST":
                value.setdefault("submission_id", kwargs.get("body", {}).get("submission_id"))
            return result_type.model_validate(value)
        if result_type is UserDetail:
            return UserDetail.model_validate(DETAIL)
        if result_type is UserPage:
            return UserPage.model_validate({"items": [SUMMARY]})
        if result_type is DirectoryStatus:
            return DirectoryStatus(enabled=True, available=True, message="ready")
        if result_type in (OperationPage, NativeOperationPage):
            return result_type(items=[])
        body = kwargs.get("body", {})
        value = operation(body.get("operation_id"), action=path.rsplit("/", 1)[-1])
        if result_type is NativeOperation:
            value["submission_id"] = body.get("submission_id")
        return result_type.model_validate(value)


def workflow_fixture(case, cfg, native):
    engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    workflow_metadata.create_all(engine)
    case.addCleanup(engine.dispose)
    return DirectoryService(engine, cfg, native=native, graph=SimpleNamespace(sid=lambda actor: SID),
                            password_factory=lambda: SECRET)


class AuthSQLResult:
    def __init__(self, rows=()):
        self.rows = copy.deepcopy(list(rows))

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows


class AuthSQLFake:
    """Only the real Entra resolver's SQL is permitted; no database is opened."""

    SELECT_USER = (
        "SELECT id, display_name, user_principal_name, mail, status, cti_ext_num, cti_password "
        "FROM users WHERE entra_object_id = CAST(:oid AS uuid)"
    )
    INSERT_USER = (
        "INSERT INTO users (entra_object_id, display_name, user_principal_name, mail, status) "
        "VALUES (CAST(:oid AS uuid), :name, :upn, :mail, 0) "
        "RETURNING id, display_name, user_principal_name, mail, status, cti_ext_num, cti_password"
    )
    UPDATE_USER = (
        "UPDATE users SET last_signed_in_at = NOW(), display_name = :name, mail = :mail WHERE id = :id"
    )
    SELECT_MAPS = (
        "SELECT DISTINCT role_id FROM entra_group_role_maps WHERE entra_group_id = ANY(CAST(:gids AS uuid[]))"
    )
    DELETE_ROLES = "DELETE FROM user_roles WHERE user_id = :uid"
    INSERT_ROLE = "INSERT INTO user_roles (user_id, role_id) VALUES (:uid, :rid) ON CONFLICT DO NOTHING"
    SELECT_ROLES = (
        "SELECT r.role_key FROM user_roles ur JOIN roles r ON r.id = ur.role_id "
        "WHERE ur.user_id = :uid ORDER BY r.id"
    )
    SELECT_PERMISSIONS = (
        "SELECT DISTINCT rp.perm_key FROM role_permissions rp "
        "JOIN user_roles ur ON ur.role_id = rp.role_id WHERE ur.user_id = :uid"
    )
    PARAMS = {
        SELECT_USER: {"oid"}, INSERT_USER: {"oid", "name", "upn", "mail"},
        UPDATE_USER: {"id", "name", "mail"}, SELECT_MAPS: {"gids"}, DELETE_ROLES: {"uid"},
        INSERT_ROLE: {"uid", "rid"}, SELECT_ROLES: {"uid"}, SELECT_PERMISSIONS: {"uid"},
    }
    LOCAL_ID = "44444444-4444-4444-8444-444444444444"

    def __init__(self):
        self.users = {ACTOR: self.user("Stored Name", "stored@example.test")}
        self.user_roles = {self.LOCAL_ID: set()}
        self.group_role_maps = {}
        self.roles = {1: ("admin", {"*"}), 2: ("billing_viewer", {"*"}),
                      3: ("directory_operator", {"screen.directory", "action.directory.manage"})}
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.in_transaction = False

    def user(self, name, upn, mail=None):
        return SimpleNamespace(id=self.LOCAL_ID, display_name=name, user_principal_name=upn,
                               mail=mail, status=0, cti_ext_num=None, cti_password=None)

    @contextmanager
    def begin(self):
        if self.in_transaction:
            raise AssertionError("Unexpected nested auth transaction")
        saved = copy.deepcopy((self.users, self.user_roles))
        self.in_transaction = True
        committed = False
        try:
            yield self
            self.commits += 1
            committed = True
        finally:
            if not committed:
                self.users, self.user_roles = saved
                self.rollbacks += 1
            self.in_transaction = False

    def execute(self, statement, params):
        query = " ".join(str(statement).split())
        if not self.in_transaction or query not in self.PARAMS or set(params) != self.PARAMS[query]:
            raise AssertionError(f"Unexpected auth SQL or parameters: {query}")
        self.statements.append((query, copy.deepcopy(params)))
        if query == self.SELECT_USER:
            row = self.users.get(params["oid"])
            return AuthSQLResult([row] if row is not None else [])
        if query == self.INSERT_USER:
            if params["oid"] in self.users:
                raise AssertionError("Duplicate auth user insertion")
            row = self.user(params["name"], params["upn"], params["mail"])
            self.users[params["oid"]] = row
            return AuthSQLResult([row])
        if query == self.UPDATE_USER:
            row = next(row for row in self.users.values() if row.id == params["id"])
            row.display_name, row.mail = params["name"], params["mail"]
            return AuthSQLResult()
        if query == self.SELECT_MAPS:
            ids = {rid for group in params["gids"] for rid in self.group_role_maps.get(group, ())}
            return AuthSQLResult(SimpleNamespace(role_id=rid) for rid in sorted(ids))
        if query == self.DELETE_ROLES:
            self.user_roles[params["uid"]] = set()
            return AuthSQLResult()
        if query == self.INSERT_ROLE:
            if params["rid"] not in self.roles:
                raise AssertionError("Unknown auth role")
            self.user_roles.setdefault(params["uid"], set()).add(params["rid"])
            return AuthSQLResult()
        ids = sorted(self.user_roles.get(params["uid"], ()))
        if query == self.SELECT_ROLES:
            return AuthSQLResult(SimpleNamespace(role_key=self.roles[rid][0]) for rid in ids)
        if query == self.SELECT_PERMISSIONS:
            keys = {key for rid in ids for key in self.roles[rid][1]}
            return AuthSQLResult(SimpleNamespace(perm_key=key) for key in sorted(keys))
        raise AssertionError(f"Unhandled auth SQL: {query}")


class DirectoryAuthResolutionTests(unittest.TestCase):
    CLIENT_ID = "55555555-5555-4555-8555-555555555555"
    ADMIN_GROUP = "66666666-6666-4666-8666-666666666666"
    MAPPED_GROUP = "77777777-7777-4777-8777-777777777777"
    USER_GROUP = "88888888-8888-4888-8888-888888888888"

    @classmethod
    def setUpClass(cls):
        cls.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwk = jwt.algorithms.RSAAlgorithm.to_jwk(cls.signing_key.public_key(), as_dict=True)
        cls.jwk["kid"] = "directory-auth-fixture"

    def setUp(self):
        self.cfg = config(entra_api_client_id=self.CLIENT_ID, entra_group_users="",
                          entra_group_admins="", entra_admin_upns="", entra_auto_provision=True)
        self.claims = {**CLAIMS, "groups": [], "preferred_username": "person@example.test",
                       "name": "Fixture User"}
        self.database = AuthSQLFake()
        self.fake = FakeClient()
        self.client_lookups = 0
        self.assertIs(routes._resolve_entra_user, auth._resolve_entra_user)
        self.assertIs(routes._verify_token, auth._verify_token)
        for patcher in (
            patch.object(routes, "settings", self.cfg),
            patch.object(auth, "settings", self.cfg),
            patch.object(auth, "engine", self.database),
            patch.object(auth, "_get_jwks", return_value={"keys": [self.jwk]}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        network = patch.object(auth.httpx, "get", side_effect=AssertionError("Unexpected Graph/JWKS network"))
        self.network = network.start()
        self.addCleanup(network.stop)
        self.addCleanup(self.network.assert_not_called)
        self.app = FastAPI()
        self.app.add_middleware(routes.DirectorySecurityMiddleware)
        self.app.include_router(routes.router)
        self.app.dependency_overrides[routes.get_client] = self.connector
        self.service = workflow_fixture(self, self.cfg, self.fake)
        self.app.dependency_overrides[routes.get_service] = lambda: self.service
        self.app.dependency_overrides[routes.get_history_service] = lambda: self.service
        self.browser = TestClient(self.app, headers={"Origin": ORIGIN})
        self.addCleanup(self.browser.close)

    def connector(self):
        self.client_lookups += 1
        return self.fake

    def token(self):
        now = int(datetime.now(timezone.utc).timestamp())
        payload = {"iat": now, "exp": now + 300, "aud": self.CLIENT_ID,
                   "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", **self.claims}
        return jwt.encode(payload, self.signing_key, algorithm="RS256", headers={"kid": self.jwk["kid"]})

    def request(self, method="GET", path="/users", **kwargs):
        headers = {"Authorization": f"Bearer {self.token()}", **kwargs.pop("headers", {})}
        return self.browser.request(method, "/api/directory" + path, headers=headers, **kwargs)

    def authority(self, kind):
        self.cfg.entra_group_admins = ""
        self.cfg.entra_admin_upns = ""
        self.claims.update(groups=[], preferred_username="person@example.test")
        self.database.group_role_maps.clear()
        if kind == "group":
            self.cfg.entra_group_admins = self.ADMIN_GROUP
            self.claims["groups"] = [self.ADMIN_GROUP]
        elif kind == "upn":
            self.cfg.entra_admin_upns = "other@example.test,  ADMIN@EXAMPLE.TEST  "
            self.claims["preferred_username"] = "Admin@example.test"
        elif kind in ("mapped_role", "operator"):
            self.claims["groups"] = [self.MAPPED_GROUP]
            self.database.group_role_maps[self.MAPPED_GROUP] = [3 if kind == "operator" else 1]
        else:
            raise AssertionError("Unknown administrator predicate")

    def assert_denied(self):
        for method, path, kwargs in (
            ("GET", "/users", {}),
            ("POST", f"/users/{TARGET}/attributes", {"json": mutation()}),
        ):
            with self.subTest(method=method):
                response = self.request(method, path, **kwargs)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)

    def assert_allowed(self):
        response = self.request(path="/access")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["can_approve"])
        self.assertFalse(response.json()["is_operator"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertFalse(self.database.in_transaction)

    def test_admin_group_authorizes_without_a_mapped_role(self):
        self.authority("group")
        self.assert_allowed()
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())
        row = self.database.users[ACTOR]
        self.assertEqual(row.display_name, "Fixture User")
        self.assertEqual(row.mail, "person@example.test")
        self.assertEqual(row.user_principal_name, "stored@example.test")
        self.assertEqual(self.database.commits, 1)
        self.assertIn(AuthSQLFake.UPDATE_USER, [query for query, _ in self.database.statements])

    def test_admin_upn_authorizes_case_insensitively_without_group_membership(self):
        self.authority("upn")
        self.assert_allowed()
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())

    def test_group_mapped_admin_role_authorizes_without_admin_group_or_upn(self):
        self.authority("mapped_role")
        self.assert_allowed()
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], {1})
        self.assertIn(AuthSQLFake.SELECT_PERMISSIONS, [query for query, _ in self.database.statements])

    def test_non_admin_is_denied_reads_and_writes_without_connector_calls(self):
        self.claims["groups"] = [self.MAPPED_GROUP]
        self.database.group_role_maps[self.MAPPED_GROUP] = [2]
        self.assert_denied()
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], {2})

    def test_disabled_user_is_denied_even_with_each_administrator_predicate(self):
        self.database.users[ACTOR].status = 1
        for kind in ("group", "upn", "mapped_role"):
            with self.subTest(authority=kind):
                self.authority(kind)
                self.assert_denied()
                self.assertEqual(self.request(path="/access").status_code, 403)
                self.assertEqual(self.database.users[ACTOR].status, 1)

    def test_removing_group_claim_revokes_mapped_admin_on_next_request(self):
        self.authority("mapped_role")
        self.assert_allowed()
        self.claims["groups"] = []
        self.fake.calls.clear()
        self.client_lookups = 0
        self.assert_denied()
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())
        self.assertEqual(self.database.commits, 3)
        self.assertFalse(self.request(path="/access").json()["can_approve"])

    def test_removing_group_role_mapping_revokes_admin_on_next_request(self):
        self.authority("mapped_role")
        self.assert_allowed()
        self.database.group_role_maps.clear()
        self.fake.calls.clear()
        self.client_lookups = 0
        self.assert_denied()
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())
        self.assertFalse(self.request(path="/access").json()["can_approve"])

    def test_eligible_admins_follow_normal_auto_provisioning_for_every_predicate(self):
        for kind in ("group", "upn", "mapped_role"):
            with self.subTest(authority=kind):
                self.database.users.clear()
                self.database.user_roles.clear()
                self.database.statements.clear()
                self.authority(kind)
                self.assert_allowed()
                row = self.database.users[ACTOR]
                self.assertEqual(row.status, 0)
                self.assertEqual(row.user_principal_name, self.claims["preferred_username"])
                self.assertEqual(row.display_name, "Fixture User")
                queries = [query for query, _ in self.database.statements]
                self.assertEqual(queries.count(AuthSQLFake.INSERT_USER), 1)
                self.assertNotIn(AuthSQLFake.UPDATE_USER, queries)

    def test_group_and_upn_admins_keep_normal_provisioning_exception(self):
        self.cfg.entra_auto_provision = False
        for kind in ("group", "upn"):
            with self.subTest(authority=kind):
                self.database.users.clear()
                self.authority(kind)
                self.assert_allowed()
                self.assertIn(ACTOR, self.database.users)

    def test_provisioning_a_general_user_does_not_grant_directory_authority(self):
        self.database.users.clear()
        self.assert_denied()
        self.assertEqual(self.database.users[ACTOR].status, 0)
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())
        self.assertEqual([query for query, _ in self.database.statements].count(AuthSQLFake.INSERT_USER), 1)

    def test_normal_auto_provision_opt_out_is_not_bypassed_by_a_mapped_role(self):
        self.cfg.entra_auto_provision = False
        self.database.users.clear()
        self.authority("mapped_role")
        self.assert_denied()
        self.assertFalse(self.database.users)
        self.assertEqual(self.database.rollbacks, 2)
        self.assertNotIn(AuthSQLFake.INSERT_USER, [query for query, _ in self.database.statements])

    def test_normal_user_group_requirement_is_preserved_for_admins(self):
        self.authority("group")
        self.cfg.entra_group_users = self.USER_GROUP
        self.assert_denied()
        self.assertFalse(self.database.statements)

    def test_client_supplied_roles_and_actor_cannot_elevate_a_general_user(self):
        self.claims.update(roles=["admin"], is_admin=True, actor_id=TARGET)
        headers = {"X-Mountain-Actor-Id": TARGET, "X-Mountain-Role": "admin"}
        query = {"role": "admin", "is_admin": "true", "actor_id": TARGET}
        self.assertEqual(self.request(headers=headers, params=query).status_code, 403)
        response = self.request("POST", f"/users/{TARGET}/attributes", headers=headers,
                                json=mutation(role="admin", is_admin=True, actor_id=TARGET))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)
        self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())

    def test_authorized_actor_comes_from_resolved_user_not_client_input(self):
        self.authority("operator")
        headers = {"X-Mountain-Actor-Id": TARGET, "X-Mountain-Role": "admin"}
        self.assertEqual(self.request(headers=headers, params={"actor_id": TARGET}).status_code, 200)
        self.assertEqual(self.fake.calls[-1][2], self.database.LOCAL_ID)
        self.assertEqual(self.fake.calls[-1][3]["params"], {"q": "", "limit": 50})
        body = mutation()
        self.fake.override = operation(body["operation_id"], actor_id=self.database.LOCAL_ID)
        response = self.request("POST", f"/users/{TARGET}/attributes", headers=headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fake.calls[-1][2], self.database.LOCAL_ID)
        sent = dict(self.fake.calls[-1][3]["body"])
        submission_id = sent.pop("submission_id")
        self.assertEqual(UUID(submission_id).version, 4)
        self.assertEqual(submission_id, self.service._command(body["operation_id"])["submission_id"])
        self.assertEqual(sent, UpdateAttributes.model_validate(body).model_dump(mode="json"))
        self.assertNotIn("submission_id", response.json())
        for field, value in (("actor_id", TARGET), ("role", "admin"), ("is_admin", True)):
            with self.subTest(field=field):
                self.fake.calls.clear()
                response = self.request("POST", f"/users/{TARGET}/attributes", json=mutation(**{field: value}))
                self.assertEqual(response.status_code, 422, response.text)
                self.assertFalse(self.fake.calls)

    def test_admin_without_operator_has_no_operator_bypass(self):
        for kind in ("group", "upn", "mapped_role"):
            with self.subTest(authority=kind):
                self.authority(kind)
                self.assert_allowed()
                self.assert_denied()

    def test_operator_from_group_role_map_is_not_required_to_be_admin(self):
        self.authority("operator")
        access = self.request(path="/access").json()
        self.assertTrue(access["is_operator"])
        self.assertFalse(access["can_approve"])
        self.assertEqual(self.request().status_code, 200)
        self.assertEqual(self.fake.calls[-1][2], self.database.LOCAL_ID)

    def test_operator_role_removal_revokes_access_even_if_still_admin(self):
        self.authority("operator")
        self.cfg.entra_group_admins = self.ADMIN_GROUP
        self.claims["groups"].append(self.ADMIN_GROUP)
        self.assertEqual(self.request().status_code, 200)
        self.database.group_role_maps.clear()
        self.fake.calls.clear()
        self.client_lookups = 0
        self.assert_denied()
        access = self.request(path="/access").json()
        self.assertTrue(access["can_approve"])
        self.assertFalse(access["is_operator"])

    def test_disabled_history_preserves_real_admin_predicate_without_operator_bypass(self):
        self.cfg.directory_admin_enabled = False
        for kind in ("group", "upn", "mapped_role"):
            with self.subTest(authority=kind):
                self.authority(kind)
                self.assertEqual(self.request(path="/approvals").status_code, 200)
                self.assertEqual(self.request(path="/operations").status_code, 403)
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)

    def test_disabled_history_respects_real_operator_role_removal(self):
        self.cfg.directory_admin_enabled = False
        self.authority("operator")
        self.assertEqual(self.request(path="/operations").status_code, 200)
        self.database.group_role_maps.clear()
        self.assertEqual(self.request(path="/operations").status_code, 403)
        self.assertEqual(self.request(path="/approvals").status_code, 403)
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)

    def disabled_group_overage(self):
        self.cfg.directory_admin_enabled = False
        self.authority("operator")
        self.claims.pop("groups")
        self.claims["_claim_names"] = {"groups": "fixture"}
        return "https://graph.microsoft.com/v1.0/me/transitiveMemberOf/microsoft.graph.group?$select=id&$top=999"

    def test_disabled_history_rechecks_group_overage_operator_membership(self):
        groups_url = self.disabled_group_overage()
        groups = [self.MAPPED_GROUP]

        def memberships(url, **kwargs):
            self.assertEqual(url, groups_url)
            return httpx.Response(200, json={"value": [{"id": group} for group in groups]})

        with patch.object(auth.httpx, "get", side_effect=memberships) as graph, \
                patch.object(self.service._graph, "sid", side_effect=AssertionError("Target SID lookup")):
            self.assertEqual(self.request(path="/operations").status_code, 200)
            self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], {3})
            groups.clear()
            self.assertEqual(self.request(path="/operations").status_code, 403)
            self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())
            self.assertEqual(graph.call_count, 2)
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)

    def test_disabled_history_group_overage_failure_cannot_reuse_prior_operator(self):
        groups_url = self.disabled_group_overage()
        for failure in (httpx.Response(503), httpx.ConnectError("Synthetic membership outage"),
                        httpx.Response(200, content=b"not JSON")):
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(auth.httpx, "get", side_effect=[
                        httpx.Response(200, json={"value": [{"id": self.MAPPED_GROUP}]}), failure,
                    ]) as graph, \
                    patch.object(self.service._graph, "sid", side_effect=AssertionError("Target SID lookup")):
                self.assertEqual(self.request(path="/operations").status_code, 200)
                self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], {3})
                self.assertEqual(self.request(path="/operations").status_code, 403)
                self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], set())
                self.assertEqual([call.args[0] for call in graph.call_args_list], [groups_url, groups_url])
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)

    def test_disabled_history_preserves_group_overage_user_access_gate(self):
        groups_url = self.disabled_group_overage()
        self.cfg.entra_group_users = self.USER_GROUP
        self.cfg.entra_admin_upns = self.claims["preferred_username"]
        member_url = f"https://graph.microsoft.com/v1.0/me/transitiveMemberOf/{self.USER_GROUP}/$ref"
        allowed = True

        def memberships(url, **kwargs):
            if url == member_url:
                return httpx.Response(204 if allowed else 404)
            self.assertEqual(url, groups_url)
            return httpx.Response(200, json={"value": [{"id": self.MAPPED_GROUP}]})

        with patch.object(auth.httpx, "get", side_effect=memberships) as graph, \
                patch.object(self.service._graph, "sid", side_effect=AssertionError("Target SID lookup")):
            self.assertEqual(self.request(path="/operations").status_code, 200)
            allowed = False
            self.assertEqual(self.request(path="/operations").status_code, 403)
            self.assertEqual(self.database.user_roles[self.database.LOCAL_ID], {3})
            self.assertEqual([call.args[0] for call in graph.call_args_list],
                             [member_url, groups_url, member_url])
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)

    def test_active_general_user_gets_self_service_not_directory_privilege(self):
        access = self.request(path="/access").json()
        self.assertTrue(access["can_self_service"])
        self.assertFalse(access["can_approve"])
        self.assertFalse(access["is_operator"])
        self.assert_denied()
        self.assertEqual(self.request(path="/self").status_code, 200)
        self.assertEqual(self.fake.calls[-1][1], "/users/by-sid/" + SID)
        self.assertEqual(self.fake.calls[-1][2], self.database.LOCAL_ID)

    def test_verified_entra_identity_not_browser_identity_reaches_self_binding(self):
        with patch.object(self.service._graph, "sid", return_value=SID) as lookup:
            response = self.request(path="/self", params={"subject_sid": "S-1-5-21-9-9-9-9", "user_id": TARGET},
                                    headers={"X-Mountain-Actor-Id": TARGET, "X-Entra-Oid": TARGET})
        self.assertEqual(response.status_code, 200)
        resolved = lookup.call_args.args[0]
        self.assertEqual(resolved.tenant_id, TENANT)
        self.assertEqual(resolved.object_id, ACTOR)
        self.assertEqual(resolved.id, self.database.LOCAL_ID)
        self.assertNotEqual(resolved.id, resolved.object_id)

    def test_new_endpoints_reject_missing_bearer_before_any_database_or_connector(self):
        for method, path, body in (
            ("GET", "/access", None), ("GET", "/self", None),
            ("POST", "/self/password", {}), ("GET", f"/self/operations/{TARGET}", None),
            ("GET", "/approvals", None), ("POST", f"/approvals/{TARGET}/review", {}),
            ("POST", f"/approvals/{TARGET}/approve", {}),
            ("POST", f"/operations/{TARGET}/password/reveal", {"confirmed": True}),
        ):
            with self.subTest(path=path):
                response = self.request(method, path, headers={"Authorization": ""}, json=body)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertFalse(self.database.statements)
        self.assertFalse(self.fake.calls)

    def test_stricter_token_checks_run_before_real_resolver_or_connector(self):
        for changes, status in (
            ({"tid": str(uuid4())}, 403), ({"idtyp": "app"}, 403), ({"scp": None}, 403),
            ({"scp": "User.Read"}, 403), ({"oid": None}, 401), ({"oid": "invalid"}, 401),
            ({"aud": str(uuid4())}, 401),
        ):
            with self.subTest(changes=changes):
                saved = self.claims.copy()
                self.claims.update(changes)
                self.assertEqual(self.request().status_code, status)
                self.claims = saved
        self.cfg.entra_group_admins = self.ADMIN_GROUP
        token = self.token()
        header, _, signature = token.split(".")
        payload = jwt.decode(token, options={"verify_signature": False})
        forged = jwt.utils.base64url_encode(json.dumps({**payload, "groups": [self.ADMIN_GROUP]}).encode()).decode()
        self.assertEqual(self.request(headers={"Authorization": f"Bearer {header}.{forged}.{signature}"}).status_code, 401)
        self.assertFalse(self.database.statements)
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.client_lookups, 0)


class DirectoryRouteTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config()
        self.fake = FakeClient()
        self.app = FastAPI()
        self.app.add_middleware(routes.DirectorySecurityMiddleware)
        self.app.include_router(routes.router)
        self.app.dependency_overrides[routes.get_client] = lambda: self.fake
        self.service = workflow_fixture(self, self.cfg, self.fake)
        self.app.dependency_overrides[routes.get_service] = lambda: self.service
        self.app.dependency_overrides[routes.get_history_service] = lambda: self.service
        self.settings_patch = patch.object(routes, "settings", self.cfg)
        self.verify_patch = patch.object(routes, "_verify_token", return_value=copy.deepcopy(CLAIMS))
        self.user_patch = patch.object(routes, "_resolve_entra_user", return_value=copy.deepcopy(USER))
        self.settings_patch.start()
        self.verify = self.verify_patch.start()
        self.resolve = self.user_patch.start()
        self.addCleanup(self.settings_patch.stop)
        self.addCleanup(self.verify_patch.stop)
        self.addCleanup(self.user_patch.stop)
        self.browser = TestClient(self.app, headers={"Authorization": "Bearer test-token", "Origin": ORIGIN})
        self.addCleanup(self.browser.close)

    def test_no_login_rejected_for_all_read_routes(self):
        for path in ("/status", "/users", f"/users/{TARGET}", "/operations", f"/operations/{uuid4()}"):
            with self.subTest(path=path):
                response = self.browser.get("/api/directory" + path, headers={"Authorization": ""})
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertFalse(self.fake.calls)
        self.resolve.assert_not_called()

    def test_non_admin_cannot_read_or_write(self):
        self.resolve.return_value.is_admin = False
        self.resolve.return_value.roles = []
        self.assertEqual(self.browser.get("/api/directory/users").status_code, 403)
        self.assertEqual(self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=mutation()).status_code, 403)
        self.assertFalse(self.fake.calls)

    def test_disabled_local_user_is_rejected(self):
        self.resolve.return_value.status = 1
        self.assertEqual(self.browser.get("/api/directory/users").status_code, 403)
        self.assertFalse(self.fake.calls)

    def test_dev_never_receives_directory_privilege(self):
        self.cfg.auth_mode = "dev"
        self.assertEqual(self.browser.get("/api/directory/users").status_code, 503)
        self.verify.assert_not_called()
        self.resolve.assert_not_called()

    def test_app_id_wrong_scope_tenant_and_missing_identity_tokens_fail(self):
        for changes in ({"idtyp": "app"}, {"scp": None}, {"scp": "User.Read"},
                        {"tid": str(uuid4())}, {"oid": "not-uuid"}, {"tid": None}):
            with self.subTest(changes=changes):
                self.verify.return_value = {**CLAIMS, **changes}
                self.assertIn(self.browser.get("/api/directory/users").status_code, (401, 403))
        self.resolve.assert_not_called()
        self.assertFalse(self.fake.calls)

    def test_admin_scope_is_forwarded_without_raw_identity_input(self):
        response = self.browser.get("/api/directory/users?q=Test&limit=25",
                                    headers={"X-Mountain-Actor-Id": str(uuid4())})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.fake.calls[0][2], ACTOR)
        self.assertEqual(self.fake.calls[0][3]["params"], {"q": "Test", "limit": 25})
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_disabled_status_is_explicit_and_writes_never_reach_agent(self):
        self.cfg.directory_admin_enabled = False
        self.app.dependency_overrides.clear()
        response = self.browser.get("/api/directory/status")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["enabled"])
        self.assertFalse(response.json()["available"])
        self.assertEqual(self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=mutation()).status_code, 503)
        self.assertFalse(self.fake.calls)

    def test_enabled_incomplete_status_is_not_success_shaped(self):
        response = self.browser.get("/api/directory/status")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(self.fake.calls)

    def test_status_preserves_failover_metadata_without_provider_message(self):
        self.fake.override = dict(enabled=True, available=True, message=SECRET,
                                  active_domain_controller=SECONDARY_DC, failover_enabled=True, degraded=True,
                                  protocol_version=3)
        with patch.object(routes, "configuration_errors", return_value=[]), \
                patch.object(routes, "get_client", return_value=self.fake):
            response = self.browser.get("/api/directory/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["active_domain_controller"], SECONDARY_DC)
        self.assertTrue(response.json()["degraded"])
        self.assertTrue(response.json()["failover_enabled"])
        self.assertIn("再取得", response.json()["message"])
        self.assertNotIn(SECRET, response.text)

    def test_opaque_dc_proof_is_passed_unchanged_and_not_echoed_in_errors(self):
        response = self.browser.get(f"/api/directory/users/{TARGET}")
        self.assertEqual(response.json()["version"], VERSION)
        self.assertEqual(response.json()["domain_controller"], PRIMARY_DC)
        body = mutation()
        response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.fake.calls[-1][3]["body"]["expected_version"], VERSION)
        self.assertEqual(response.json()["domain_controller"], PRIMARY_DC)
        self.fake.error = AgentError(409, "dc_changed")
        before = len(self.fake.calls)
        response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=mutation())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(self.fake.calls), before + 1)
        self.assertIn("DC が切り替わりました", response.json()["detail"])
        self.assertNotIn(VERSION, response.text)

    def test_numeric_versions_cannot_bypass_new_proofs_for_any_mutation(self):
        for action, fields in (
            ("attributes", {"changes": [{"name": "department", "values": []}]}),
            ("password", {"new_password": SECRET}),
            ("rename", {"new_name": "Test Name"}),
        ):
            with self.subTest(action=action):
                response = self.browser.post(f"/api/directory/users/{TARGET}/{action}", json={
                    "operation_id": str(uuid4()), "expected_version": "123", "confirmed": True, **fields,
                })
                self.assertEqual(response.status_code, 422)
                self.assertNotIn(SECRET, response.text)
        self.assertFalse(self.fake.calls)

    def test_dc_proof_and_availability_failures_never_retry_mutations(self):
        for code, status in (
            ("dc_changed", 409), ("dc_identity_changed", 409),
            ("snapshot_expired", 409), ("snapshot_invalid", 409),
            ("no_healthy_domain_controller", 503), ("failover_budget_exceeded", 503),
            ("service_capacity_exceeded", 503), ("directory_authentication_failed", 503),
            ("directory_access_denied", 403),
        ):
            with self.subTest(code=code):
                self.fake.error = AgentError(status, code)
                before = len(self.fake.calls)
                response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=mutation())
                self.assertEqual(response.status_code, status)
                self.assertEqual(len(self.fake.calls), before + 1)
                self.assertNotIn(code, response.text)
                self.assertNotIn(VERSION, response.text)

    def test_history_is_accessible_after_dc_status_failure(self):
        self.fake.error = AgentError(503, "no_healthy_domain_controller")
        with patch.object(routes, "configuration_errors", return_value=[]), \
                patch.object(routes, "get_client", return_value=self.fake):
            self.assertEqual(self.browser.get("/api/directory/status").status_code, 503)
        self.fake.error = None
        historic = operation(status="unknown", domain_controller=PRIMARY_DC)
        self.fake.override = {"items": [historic]}
        response = self.browser.get("/api/directory/operations")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"][0]["status"], "unknown")
        self.assertEqual(response.json()["items"][0]["domain_controller"], PRIMARY_DC)
        self.assertEqual([call[1] for call in self.fake.calls], ["/status", "/status", "/operations"])

    def test_cross_origin_and_missing_write_origin_rejected(self):
        for path in ("/status", "/users", f"/users/{TARGET}"):
            response = self.browser.get("/api/directory" + path, headers={"Origin": "https://untrusted.example.test"})
            self.assertEqual(response.status_code, 403)
        with TestClient(self.app, headers={"Authorization": "Bearer test-token"}) as direct:
            self.assertEqual(direct.post(f"/api/directory/users/{TARGET}/attributes", json=mutation()).status_code, 403)
        self.assertFalse(self.fake.calls)

    def test_read_without_origin_is_allowed_with_bearer_auth(self):
        with TestClient(self.app, headers={"Authorization": "Bearer test-token"}) as direct:
            self.assertEqual(direct.get("/api/directory/users").status_code, 200)

    def test_query_and_identity_validation_is_redacted(self):
        for path in ("/users?limit=101", "/users?limit=0", "/users?q=" + "x" * 101,
                     "/users?cursor=" + "x" * 4097, "/users/not-a-guid"):
            response = self.browser.get("/api/directory" + path)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("input", response.json()["detail"])
        self.assertFalse(self.fake.calls)

    def test_malformed_json_and_password_validation_never_echo_input(self):
        body = mutation()
        body.pop("changes")
        for changes in ({"new_password": SECRET * 100}, {"new_password": SECRET, "confirmed": False},
                        {"new_password": SECRET, "unexpected": SECRET}):
            response = self.browser.post(f"/api/directory/users/{TARGET}/password", json={**body, **changes})
            self.assertEqual(response.status_code, 422)
            self.assertNotIn(SECRET, response.text)
        response = self.browser.post(f"/api/directory/users/{TARGET}/password",
                                     content='{"new_password":"' + SECRET,
                                     headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(SECRET, response.text)
        self.assertFalse(self.fake.calls)

    def test_password_sent_once_only_to_private_connector(self):
        body = mutation()
        body.pop("changes")
        response = self.browser.post(f"/api/directory/users/{TARGET}/password", json=body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["operation"]["status"], "succeeded")
        self.assertTrue(response.json()["password_reveal_available"])
        writes = [call for call in self.fake.calls if call[0] == "POST"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][3]["body"]["new_password"], SECRET)
        self.assertNotIn(SECRET, response.text)

    def test_attributes_preserve_int64_and_explicit_empty_values(self):
        body = mutation(changes=[{"name": "extensionCounter", "values": ["133801234567890123"]},
                                 {"name": "department", "values": []}])
        response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=body)
        self.assertEqual(response.status_code, 200)
        sent = self.fake.calls[-1][3]["body"]
        self.assertEqual(sent["changes"][0]["values"], ["133801234567890123"])
        self.assertEqual(sent["changes"][1]["values"], [])

    def test_invalid_duplicate_and_injected_attribute_names_rejected(self):
        for changes in ([{"name": "department;range=0-*", "values": []}],
                        [{"name": "department", "values": []}, {"name": "DEPARTMENT", "values": []}],
                        [{"name": "department", "values": [42]}]):
            response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=mutation(changes=changes))
            self.assertEqual(response.status_code, 422)
        self.assertFalse(self.fake.calls)

    def test_rename_requires_destination_and_preserves_guid(self):
        body = mutation()
        body.pop("changes")
        self.assertEqual(self.browser.post(f"/api/directory/users/{TARGET}/rename", json=body).status_code, 422)
        response = self.browser.post(f"/api/directory/users/{TARGET}/rename", json={**body, "new_name": "New Name"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user_id"], TARGET)

    def test_connector_failure_is_sanitized_and_never_retried(self):
        for code, status in (("transport_uncertain", 503), ("connector_rejected", 409),
                             ("invalid_response", 502)):
            self.fake.error = AgentError(status, code)
            before = len(self.fake.calls)
            response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=mutation())
            self.assertEqual(response.status_code, status)
            self.assertEqual(len(self.fake.calls), before + 1)
            self.assertNotIn(code, response.text)

    def test_expired_read_cursor_message_recommends_restarting_search(self):
        self.fake.error = AgentError(422, "invalid_request")
        response = self.browser.get("/api/directory/users?cursor=expired")
        self.assertEqual(response.status_code, 422)
        self.assertIn("最初から検索し直し", response.json()["detail"])

    def test_operation_status_not_replaced_with_success(self):
        for state in ("pending", "failed", "unknown"):
            body = mutation()
            self.fake.override = operation(body["operation_id"], status=state)
            response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=body)
            self.assertEqual(response.json()["status"], state)

    def test_wrong_operation_correlation_is_rejected(self):
        for changes in ({"operation_id": str(uuid4())}, {"user_id": str(uuid4())},
                        {"actor_id": str(uuid4())}, {"action": "password"}):
            body = mutation()
            self.fake.override = operation(body["operation_id"], **changes) if "operation_id" not in changes else operation()
            response = self.browser.post(f"/api/directory/users/{TARGET}/attributes", json=body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "unknown")
            self.assertEqual(response.json()["operation_id"], body["operation_id"])
            self.assertEqual(response.json()["actor_id"], ACTOR)
            self.assertEqual(response.json()["user_id"], TARGET)

    def test_wrong_read_target_and_oversized_page_rejected(self):
        self.fake.override = {**DETAIL, "id": str(uuid4())}
        self.assertEqual(self.browser.get(f"/api/directory/users/{TARGET}").status_code, 502)
        self.fake.override = {"items": [SUMMARY, SUMMARY]}
        self.assertEqual(self.browser.get("/api/directory/users?limit=1").status_code, 502)

    def test_operation_lookup_and_history_correlation(self):
        op = operation()
        self.fake.override = op
        response = self.browser.get(f"/api/directory/operations/{op['operation_id']}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.browser.get(f"/api/directory/operations/{uuid4()}").status_code, 502)
        self.fake.override = {"items": [operation(user_id=str(uuid4()))]}
        self.assertEqual(self.browser.get(f"/api/directory/operations?user_id={TARGET}").status_code, 502)

    def test_body_limit_rejects_before_forwarding(self):
        response = self.browser.post(f"/api/directory/users/{TARGET}/password",
                                     content=b"x" * (routes.MAX_REQUEST_BYTES + 1))
        self.assertEqual(response.status_code, 413)
        self.assertFalse(self.fake.calls)

    def test_boundary_does_not_leak_unexpected_exception(self):
        self.fake.error = RuntimeError(SECRET)
        with self.assertLogs("mountain.directory", level="ERROR") as output:
            response = self.browser.get("/api/directory/users")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn(SECRET, response.text)
        self.assertNotIn(SECRET, "\n".join(output.output))
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_unrelated_route_behavior_preserved(self):
        @self.app.get("/ordinary")
        def ordinary():
            return {"ok": True}
        response = self.browser.get("/ordinary")
        self.assertEqual(response.json(), {"ok": True})
        self.assertNotIn("cache-control", response.headers)

    def test_chunked_request_bound_without_content_length(self):
        messages = [
            {"type": "http.request", "body": b"x" * routes.MAX_REQUEST_BYTES, "more_body": True},
            {"type": "http.request", "body": b"x", "more_body": False},
        ]
        output = []

        async def receive():
            return messages.pop(0)

        async def send(message):
            output.append(message)

        async def unexpected_app(scope, receive, send):
            self.fail("Oversized body reached the application")

        scope = {"type": "http", "path": "/api/directory/users", "method": "POST",
                 "headers": [(b"origin", ORIGIN.encode())]}
        asyncio.run(routes.DirectorySecurityMiddleware(unexpected_app)(scope, receive, send))
        self.assertEqual(output[0]["status"], 413)


class DirectoryClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="mountain-directory-test-")
        folder = Path(cls.directory.name)
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Directory test certificate")])
        now = datetime.now(timezone.utc)
        certificate = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256())
        )
        cls.certificate_file = folder / "client.crt"
        cls.key_file = folder / "client.key"
        cls.certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        cls.key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                 serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        cls.cfg = config(directory_agent_ca_file=str(cls.certificate_file),
                         directory_agent_client_cert_file=str(cls.certificate_file),
                         directory_agent_client_key_file=str(cls.key_file))

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def call_with_response(self, response, result_type=Operation, method="GET", body=None):
        requests = []

        def handler(request):
            requests.append(request)
            if isinstance(response, Exception):
                raise response
            return response

        client = DirectoryClient(self.cfg)
        native_client = httpx.AsyncClient

        def factory(**kwargs):
            self.assertIs(kwargs["verify"], client.context)
            self.assertFalse(kwargs["trust_env"])
            self.assertFalse(kwargs["follow_redirects"])
            return native_client(**kwargs, transport=httpx.MockTransport(handler))

        with patch("app.request_budget.httpx.AsyncClient", side_effect=factory):
            result = client.request(method, "/operations/test", ACTOR, result_type, body=body)
        return result, requests

    def test_tls_and_client_certificate_are_required(self):
        client = DirectoryClient(self.cfg)
        self.assertTrue(client.context.check_hostname)
        self.assertEqual(client.context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(client.context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual(client.timeout_seconds, 60)
        missing = self.cfg.model_copy(update={"directory_agent_client_key_file": ""})
        with self.assertRaises(AgentError):
            DirectoryClient(missing)

    def test_real_mutual_tls_connection_and_hostname_verification(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append({
                    "client_certificate": bool(self.connection.getpeercert()),
                    "actor": self.headers.get("X-Mountain-Actor-Id"),
                    "authorization": self.headers.get("Authorization"),
                    "path": self.path,
                })
                body = json.dumps({"enabled": True, "available": True, "message": "ready"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate_file, self.key_file)
        context.load_verify_locations(self.certificate_file)
        context.verify_mode = ssl.CERT_REQUIRED
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            cfg = self.cfg.model_copy(update={"directory_agent_url": f"https://127.0.0.1:{port}"})
            result = DirectoryClient(cfg).request("GET", "/status", ACTOR, DirectoryStatus)
            self.assertTrue(result.available)
            self.assertEqual(received, [{"client_certificate": True, "actor": ACTOR,
                                         "authorization": None, "path": "/v1/status"}])
            wrong_host = cfg.model_copy(update={"directory_agent_url": f"https://localhost:{port}"})
            with self.assertRaises(AgentError):
                DirectoryClient(wrong_host).request("GET", "/status", ACTOR, DirectoryStatus)
            self.assertEqual(len(received), 1)
            without_client_certificate = ssl.create_default_context(cafile=str(self.certificate_file))
            with httpx.Client(verify=without_client_certificate, trust_env=False, timeout=5.0) as client:
                with self.assertRaises(httpx.TransportError):
                    client.get(f"https://127.0.0.1:{port}/v1/status")
            self.assertEqual(len(received), 1)
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_invalid_configuration_never_constructs_http_client(self):
        for key, value in (("directory_agent_url", "http://agent.example.test"),
                           ("directory_agent_url", "https://user:pass@agent.example.test"),
                           ("directory_agent_url", "https://agent.example.test/v1"),
                           ("directory_agent_url", "https://agent.example.test?target=other"),
                           ("directory_public_origin", "https://mountain.example.test/"),
                           ("directory_agent_timeout_seconds", 0), ("auth_mode", "dev"),
                           ("directory_agent_ca_file", "relative.crt")):
            with self.subTest(key=key, value=value):
                self.assertTrue(configuration_errors(self.cfg.model_copy(update={key: value})))
        for value in ("https://agent:invalid", "https://agent:0", "https://agent/#fragment", "https://agent\n"):
            self.assertFalse(valid_https_origin(value))

    def test_connector_messages_and_codes_never_escape(self):
        result, requests = self.call_with_response(httpx.Response(200, json=operation(
            status="failed", message=SECRET, code=SECRET)))
        self.assertEqual(result.status, "failed")
        self.assertNotIn(SECRET, result.model_dump_json())
        self.assertEqual(requests[0].headers["X-Mountain-Actor-Id"], ACTOR)
        self.assertNotIn("authorization", requests[0].headers)

    def test_password_and_write_only_values_are_stripped_defensively(self):
        detail = copy.deepcopy(DETAIL)
        detail["attributes"].extend([
            {"name": "unicodePwd", "syntax": "binary", "single_valued": True, "writable": True,
             "values": [SECRET], "value_state": "present", "special_action": "password"},
            {"name": "customConfidential", "syntax": "text", "single_valued": True, "writable": True,
             "values": [SECRET], "value_state": "write_only"},
        ])
        result, _ = self.call_with_response(httpx.Response(200, json=detail), UserDetail)
        self.assertNotIn(SECRET, result.model_dump_json())
        self.assertEqual(result.attributes[1].values, ["133801234567890123"])

    def test_operation_history_also_sanitizes_provider_messages(self):
        result, _ = self.call_with_response(httpx.Response(200, json={
            "items": [operation(message=SECRET, code=SECRET, status="unknown")]
        }), OperationPage)
        self.assertNotIn(SECRET, result.model_dump_json())
        self.assertEqual(result.items[0].status, "unknown")

    def test_not_submitted_code_requires_a_definite_failed_status(self):
        for status in ("failed", "pending", "unknown", "succeeded"):
            with self.subTest(status=status):
                result, _ = self.call_with_response(httpx.Response(200, json=operation(
                    message=SECRET, code="write_not_submitted", status=status, domain_controller=SECONDARY_DC)))
                self.assertEqual(result.status, status)
                self.assertEqual(result.domain_controller, SECONDARY_DC)
                self.assertNotIn(SECRET, result.message)
                if status == "failed":
                    self.assertEqual(result.code, "write_not_submitted")
                    self.assertIn("送信していません", result.message)
                else:
                    self.assertNotEqual(result.code, "write_not_submitted")
                    self.assertNotIn("送信していません", result.message)

    def test_legacy_history_rows_remain_readable_without_dc_metadata(self):
        historic = operation()
        historic.pop("domain_controller")
        result, _ = self.call_with_response(httpx.Response(200, json={"items": [historic]}), OperationPage)
        self.assertIsNone(result.items[0].domain_controller)

    def test_legacy_detail_numeric_version_is_rejected_not_upgraded_locally(self):
        with self.assertRaises(AgentError) as raised:
            self.call_with_response(httpx.Response(200, json={**DETAIL, "version": "123"}), UserDetail)
        self.assertEqual(raised.exception.code, "invalid_response")

    def test_redirect_invalid_json_and_oversized_response_are_errors(self):
        for response in (httpx.Response(302, headers={"Location": "https://other.example.test"}),
                         httpx.Response(200, content=b"invalid"),
                         httpx.Response(200, json={"unexpected": SECRET}),
                         httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1))):
            with self.subTest(status=response.status_code):
                with self.assertRaises(AgentError):
                    self.call_with_response(response)

    def test_upstream_errors_do_not_include_provider_body(self):
        for status in (400, 401, 403, 404, 409, 413, 422, 500, 503):
            with self.subTest(status=status):
                with self.assertRaises(AgentError) as raised:
                    self.call_with_response(httpx.Response(status, json={"error": {"message": SECRET}}))
                self.assertNotIn(SECRET, str(raised.exception))

    def test_only_known_matching_error_codes_are_forwarded(self):
        cases = [
            (409, "version_conflict", 409, "version_conflict"),
            (409, "dc_changed", 409, "dc_changed"),
            (409, "dc_identity_changed", 409, "dc_identity_changed"),
            (409, "snapshot_expired", 409, "snapshot_expired"),
            (409, "snapshot_invalid", 409, "snapshot_invalid"),
            (503, "no_healthy_domain_controller", 503, "no_healthy_domain_controller"),
            (503, "failover_budget_exceeded", 503, "failover_budget_exceeded"),
            (503, "service_capacity_exceeded", 503, "service_capacity_exceeded"),
            (503, "directory_authentication_failed", 503, "directory_authentication_failed"),
            (403, "directory_access_denied", 403, "directory_access_denied"),
            (409, "directory_access_denied", 409, "connector_rejected"),
            (403, "service_capacity_exceeded", 403, "connector_rejected"),
            (403, "dc_changed", 403, "connector_rejected"),
            (409, "cursor_expired", 409, "cursor_expired"),
            (409, "cursor_consumed", 409, "cursor_consumed"),
            (503, "search_capacity_exceeded", 503, "search_capacity_exceeded"),
            (503, "search_session_lost", 503, "search_session_lost"),
            (403, "client_certificate_denied", 503, "connector_authentication"),
            (413, "directory_result_too_large", 413, "directory_result_too_large"),
            (422, "unsupported_partial_sd_attribute", 422, "unsupported_partial_sd_attribute"),
            (403, "approval_required", 403, "approval_required"),
            (403, "approval_context_invalid", 403, "approval_context_invalid"),
            (403, "preview_unreadable_attribute", 403, "preview_unreadable_attribute"),
            (403, "subject_mismatch", 403, "subject_mismatch"),
            (403, "password_change_not_permitted", 403, "password_change_not_permitted"),
            (403, "password_change_rights_unavailable", 403, "password_change_rights_unavailable"),
            (403, "password_reset_not_permitted", 403, "password_reset_not_permitted"),
            (409, "ambiguous_subject", 409, "ambiguous_subject"),
            (503, "invalid_directory_sid", 503, "invalid_directory_sid"),
            (409, "preview_unreadable_attribute", 409, "connector_rejected"),
            (403, "invalid_directory_sid", 403, "connector_rejected"),
            (403, "version_conflict", 403, "connector_rejected"),
            (409, SECRET, 409, "connector_rejected"),
        ]
        for status, code, expected_status, expected_code in cases:
            with self.subTest(status=status, code=code):
                with self.assertRaises(AgentError) as raised:
                    self.call_with_response(httpx.Response(status, json={"error": {"code": code, "message": SECRET}}))
                self.assertEqual(raised.exception.status, expected_status)
                self.assertEqual(raised.exception.code, expected_code)
                self.assertNotIn(SECRET, str(raised.exception))

    def test_transport_failure_never_retries_password_write(self):
        count = 0
        native_client = httpx.AsyncClient

        def handler(request):
            nonlocal count
            count += 1
            raise httpx.ReadTimeout(SECRET)

        def factory(**kwargs):
            return native_client(**kwargs, transport=httpx.MockTransport(handler))

        client = DirectoryClient(self.cfg)
        with patch("app.request_budget.httpx.AsyncClient", side_effect=factory):
            with self.assertRaises(AgentError) as raised:
                client.request("POST", f"/users/{TARGET}/password", ACTOR, Operation,
                               body={"new_password": SECRET})
        self.assertEqual(count, 1)
        self.assertEqual(raised.exception.code, "transport_uncertain")
        self.assertNotIn(SECRET, str(raised.exception))

    def test_password_model_masks_representations(self):
        model = ChangeOwnPassword(operation_id=uuid4(), expected_version=VERSION, confirmed=True,
                                  current_password=SECRET, new_password=SECRET, new_password_confirmation=SECRET)
        self.assertNotIn(SECRET, repr(model))
        self.assertNotIn(SECRET, model.model_dump_json())

    def test_readonly_preview_post_timeout_is_not_classified_as_uncertain_write(self):
        native_client = httpx.AsyncClient
        calls = []

        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout(SECRET)

        def factory(**kwargs):
            return native_client(**kwargs, transport=httpx.MockTransport(handler))

        client = DirectoryClient(self.cfg)
        with patch("app.request_budget.httpx.AsyncClient", side_effect=factory), self.assertRaises(AgentError) as error:
            client.request("POST", f"/users/{TARGET}/preview-attributes", ACTOR, AttributePreview,
                           body={"expected_version": VERSION, "changes": [{"name": "department", "values": []}]})
        self.assertEqual(error.exception.code, "transport")
        self.assertEqual(len(calls), 1)

    def test_expected_version_is_an_opaque_bounded_proof_and_attributes_are_bounded(self):
        self.assertEqual(UpdateAttributes.model_validate(mutation()).expected_version, VERSION)
        for value in ("", "123", "NaN", "*", "123 OR true", VERSION + "=", VERSION + "\n",
                      "dv1.payload." + "A" * 42, "dv2.payload." + "A" * 43,
                      "dv1." + "x" * 4050 + "." + "A" * 43):
            with self.assertRaises(ValidationError):
                UpdateAttributes.model_validate(mutation(expected_version=value))
        with self.assertRaises(ValidationError):
            UpdateAttributes.model_validate(mutation(changes=[]))


if __name__ == "__main__":
    unittest.main()
