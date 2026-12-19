from __future__ import annotations

import base64
import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import UUID, uuid4
from urllib.parse import parse_qs

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from cryptography.fernet import InvalidToken
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.schema import CreateTable

from app.auth import CurrentUser
from app.config import Settings
from app.directory import routes
from app.directory.client import AgentError, sanitize_result
from app.directory.identity import DirectoryActor, GraphIdentity, canonical_sid
from app.directory.native import NativeOperation, NativeOperationPage
from app.directory.schema import (
    approvals, audit, commands, metadata, reset_secrets, ensure_directory_role, ensure_directory_schema,
)
from app.directory.schemas import (
    ApprovalProposal, AttributePreview, ChangeOwnPassword, DirectoryStatus, Mutation,
    Operation, RenameUser, ResetPassword, UpdateAttributes, UserDetail,
)
from app.directory.security import DirectorySecrets, canonical_json, generate_password, workflow_configuration_errors
from app.directory.service import DirectoryService

TENANT = "11111111-1111-4111-8111-111111111111"
OID = "22222222-2222-4222-8222-222222222222"
LOCAL = "33333333-3333-4333-8333-333333333333"
TARGET = "44444444-4444-4444-8444-444444444444"
OWN = "55555555-5555-4555-8555-555555555555"
OTHER = "66666666-6666-4666-8666-666666666666"
ORIGIN = "https://mountain.example.test"
SID = "S-1-5-21-100-200-300-1234"
VERSION = "dv1.c3ludGhldGljLW9sZA." + "A" * 43
FRESH = "dv1.c3ludGhldGljLW5ldw." + "B" * 43
TEMPORARY = "Mock-only-Temporary-7!NotLive-Test"
OLD_PASSWORD = "  合成された現在のPwd-1!  "
NEW_PASSWORD = "  次の合成Password-2!é  "


def config(**changes):
    values = dict(auth_mode="entra", entra_tenant_id=TENANT, entra_api_client_id=OTHER,
                  entra_api_client_secret="not-live-fixture", directory_admin_enabled=True,
                  directory_public_origin=ORIGIN, directory_agent_url="https://agent.example.test:7443",
                  directory_secret_key=base64.urlsafe_b64encode(bytes(range(32))).decode())
    values.update(changes)
    return Settings(_env_file=None, **values)


def actor(*, operator=True, admin=True, oid=OID, local=LOCAL, tenant=TENANT):
    user = CurrentUser(local, "Fixture", "fixture@example.test", None, 0, admin,
                       ["directory_operator"] if operator else [])
    return DirectoryActor(user, tenant, oid)


def detail(target=TARGET):
    return {
        "id": target, "dn": f"CN={target},OU=People,DC=example,DC=test",
        "account_name": "fixture", "display_name": "Fixture", "user_principal_name": "mutable@example.test",
        "version": VERSION, "domain_controller": "dc01.example.test",
        "attributes": [
            {"name": "department", "syntax": "text", "single_valued": True, "writable": True,
             "values": ["Before"], "value_state": "present"},
            {"name": "customSecurity", "syntax": "security_descriptor", "single_valued": True,
             "writable": True, "values": ["AA=="], "value_state": "present", "security_descriptor_flags": 7},
            {"name": "objectSid", "syntax": "sid", "single_valued": True, "writable": False,
             "values": [SID], "value_state": "present"},
        ],
    }


def mutation(**values):
    return {"operation_id": str(uuid4()), "expected_version": VERSION, "confirmed": True, **values}


def proposal(**values):
    return ApprovalProposal(**mutation(changes=[
        {"name": "customSecurity", "values": ["AQ=="], "security_descriptor_flags": 4},
        {"name": "department", "values": ["After"]},
    ], reason="Fixture reason", **values))


class SimulatedCrash(BaseException):
    pass


class Native:
    def __init__(self):
        self.requests = []
        self.journal = {}
        self.users = {TARGET: detail(), OWN: detail(OWN)}
        self.protocol = 3
        self.available = True
        self.offline = False
        self.failure = None
        self.after_write = None
        self.before_write = None
        self.result_status = "succeeded"
        self.result_code = None
        self.require_approval_override = None
        self.baseline_override = None
        self.lock = threading.Lock()

    @property
    def writes(self):
        return [row for row in self.requests if row[0] == "POST" and not row[1].endswith("/preview-attributes")]

    def request(self, method, path, actor_id, result_type, *, body=None, params=None):
        self.requests.append((method, path, actor_id, copy.deepcopy(body)))
        if self.offline:
            raise AgentError(503, "transport")
        if path == "/status":
            return DirectoryStatus(enabled=True, available=self.available, message="Fixture",
                                   protocol_version=self.protocol)
        if path.startswith("/users/by-sid/"):
            if path.removeprefix("/users/by-sid/") != SID:
                raise AgentError(404, "not_found")
            return UserDetail.model_validate(self.users[OWN])
        if path.startswith("/operations/"):
            value = self.journal.get(path.rsplit("/", 1)[-1])
            if value is None:
                raise AgentError(404, "not_found")
            return result_type.model_validate(copy.deepcopy(value))
        if path == "/users":
            return result_type.model_validate({"items": [
                {key: value for key, value in self.users[TARGET].items()
                 if key not in {"attributes", "version", "domain_controller"}}
            ]})
        if path == "/operations":
            return result_type.model_validate({"items": list(self.journal.values())})
        target = path.split("/")[2]
        if method == "GET":
            return UserDetail.model_validate(self.users[target])
        if path.endswith("/preview-attributes"):
            if self.failure:
                raise self.failure
            user = self.users[target]
            if body["expected_version"] != user["version"]:
                raise AgentError(409, "snapshot_expired")
            fields = {value["name"].casefold(): value for value in user["attributes"]}
            changes = []
            affected = []
            for change in body["changes"]:
                attribute = fields.get(change["name"].casefold())
                if attribute is None or not attribute["writable"] or attribute.get("special_action"):
                    raise AgentError(403, "unknown_or_inapplicable_attribute")
                changes.append({**change, "name": attribute["name"]})
                affected.append({**attribute, "requested_flags": change.get("security_descriptor_flags")})
            baseline = hashlib.sha256(canonical_json({
                "target": target, "dn": user["dn"], "domain": "pinned-fixture-domain", "affected": affected,
            }).encode()).hexdigest()
            required = any(fields[change["name"].casefold()]["syntax"] == "security_descriptor" for change in changes)
            return AttributePreview.model_validate({
                "user": user, "changes": changes, "baseline_hash": self.baseline_override or baseline,
                "requires_approval": required if self.require_approval_override is None else self.require_approval_override,
            })
        if self.before_write:
            self.before_write()
        if self.failure:
            raise self.failure
        with self.lock:
            operation_id = body["operation_id"]
            if operation_id in self.journal:
                raise AssertionError("Backend resubmitted a mutation")
            action = "password_change" if path.endswith("/password/change") else path.rsplit("/", 1)[-1]
            approval = body.get("approval_context")
            operation = NativeOperation(
                operation_id=operation_id, user_id=target, actor_id=actor_id, action=action,
                submission_id=body["submission_id"],
                status=self.result_status, attribute_names=[change["name"] for change in body.get("changes", [])],
                started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:00:01Z",
                message="provider must never be displayed " + TEMPORARY, code=self.result_code,
                domain_controller=self.users[target]["domain_controller"],
                approval_request_id=approval["request_id"] if approval else None,
                requester_id=approval["requester_id"] if approval else None,
                approver_id=approval["approver_id"] if approval else None,
            )
            self.journal[operation_id] = operation.model_dump(mode="json")
        if self.after_write:
            self.after_write()
        return operation


class WorkflowFixture(unittest.TestCase):
    def database_engine(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        path = Path(self.folder.name) / "directory.sqlite"
        return create_engine("sqlite:///" + str(path), connect_args={"timeout": 30})

    def setUp(self):
        self.engine = self.database_engine()
        self.addCleanup(self.engine.dispose)
        metadata.create_all(self.engine)
        self.cfg = config()
        self.actor = actor()
        self.native = Native()
        self.graph = Mock()
        self.graph.sid.return_value = SID
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.password_factory = Mock(return_value=TEMPORARY)
        self.service = DirectoryService(self.engine, self.cfg, native=self.native, graph=self.graph,
                                        clock=lambda: self.now, password_factory=self.password_factory)

    def create(self):
        body = proposal()
        result = self.service.create_approval(self.actor, TARGET, body)
        return result, body

    def review(self, request, reviewer=None):
        return self.service.review(reviewer or self.actor, request.id)

    def reset(self, caller=None, target=TARGET, body=None):
        body = body or Mutation(**mutation())
        return self.service.reset_password(caller or self.actor, target, body), body

    def rows(self, table):
        with self.engine.connect() as cn:
            return [dict(row) for row in cn.execute(select(table)).mappings()]


class ApprovalWorkflowTests(WorkflowFixture):
    def test_creation_is_encrypted_read_only_canonical_and_idempotent(self):
        request, body = self.create()
        self.assertEqual(str(request.id), str(body.operation_id))
        self.assertEqual(request.status, "pending")
        self.assertFalse(self.native.writes)
        row = self.rows(approvals)[0]
        self.assertNotIn(b"After", row["proposal_enc"])
        self.assertNotIn("Fixture reason", repr(row))
        count = len(self.native.requests)
        self.assertEqual(self.service.create_approval(self.actor, TARGET, body).id, request.id)
        self.assertEqual(len(self.native.requests), count)
        with self.assertRaises(HTTPException) as error:
            self.service.create_approval(self.actor, TARGET, body.model_copy(update={"reason": "changed"}))
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(len(self.rows(approvals)), 1)

    def test_direct_sd_and_mixed_batch_cannot_bypass_approval(self):
        for changes in (
            [{"name": "customSecurity", "values": ["AQ=="]}],
            [{"name": "department", "values": ["After"]}, {"name": "customSecurity", "values": ["AQ=="]}],
        ):
            with self.subTest(changes=changes), self.assertRaises(HTTPException) as error:
                self.service.direct_attributes(self.actor, TARGET, UpdateAttributes(**mutation(changes=changes)))
            self.assertEqual(error.exception.status_code, 403)
        self.assertFalse(self.native.writes)
        self.assertFalse(self.rows(commands))

    def test_native_approval_flag_cannot_override_actual_schema(self):
        self.native.require_approval_override = False
        with self.assertRaises(AgentError):
            self.service.direct_attributes(self.actor, TARGET, UpdateAttributes(**proposal().model_dump(exclude={"reason"})))
        self.assertFalse(self.native.writes)
        self.assertFalse(self.rows(commands))

    def test_preview_rejects_missing_duplicate_or_inconsistent_schema_metadata(self):
        original = self.native.request
        for anomaly in ("missing", "duplicate", "writable", "syntax", "changes"):
            with self.subTest(anomaly=anomaly):
                def response(method, path, *args, **kwargs):
                    result = original(method, path, *args, **kwargs)
                    if path.endswith("/preview-attributes"):
                        attributes = result.user.attributes
                        descriptor = next(value for value in attributes if value.name == "customSecurity")
                        if anomaly == "missing":
                            attributes.remove(descriptor)
                        elif anomaly == "duplicate":
                            attributes.append(descriptor.model_copy(update={"name": "CUSTOMSECURITY"}))
                        elif anomaly == "writable":
                            descriptor.writable = False
                        elif anomaly == "syntax":
                            descriptor.syntax = "binary"
                        else:
                            result.changes.append(result.changes[0].model_copy(update={"name": "CUSTOMSECURITY"}))
                    return result
                with patch.object(self.native, "request", side_effect=response), \
                        self.assertRaises((HTTPException, AgentError)):
                    self.create()
                self.assertFalse(self.rows(commands))
                self.assertFalse(self.rows(approvals))
                self.assertFalse(self.native.writes)

    def test_non_sd_direct_edit_submits_once_and_cannot_be_approval(self):
        body = UpdateAttributes(**mutation(changes=[{"name": "department", "values": ["After"]}]))
        with self.assertRaises(HTTPException):
            self.service.create_approval(self.actor, TARGET, ApprovalProposal(**body.model_dump()))
        operation = self.service.direct_attributes(self.actor, TARGET, body)
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(self.service.direct_attributes(self.actor, TARGET, body).operation_id, operation.operation_id)
        self.assertEqual(len(self.native.writes), 1)
        self.assertNotIn("approval_context", self.native.writes[0][3])

    def test_self_approval_is_allowed_and_claim_commits_before_external_write(self):
        request, _ = self.create()
        review = self.review(request)
        self.assertTrue(review.can_approve)

        def verify_claim():
            self.assertEqual(self.rows(approvals)[0]["status"], "processing")
            self.assertEqual(self.rows(commands)[0]["state"], "processing")
            self.assertIsNone(self.rows(approvals)[0]["review_token_hash"])
        self.native.before_write = verify_claim
        result = self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.approved_by, UUID(LOCAL))
        context = self.native.writes[0][3]["approval_context"]
        self.assertEqual(context, {"request_id": str(request.id), "requester_id": LOCAL, "approver_id": LOCAL})
        events = self.rows(audit)
        self.assertTrue(next(row for row in events if row["event"] == "approved_and_claimed")["self_approval"])
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(len(self.native.writes), 1)

    def test_admin_without_operator_can_review_approve_but_not_request_or_edit(self):
        admin = actor(operator=False, oid=OTHER, local=OTHER)
        with self.assertRaises(HTTPException):
            self.service.create_approval(admin, TARGET, proposal())
        with self.assertRaises(HTTPException):
            self.service.direct_attributes(admin, TARGET, UpdateAttributes(**mutation(
                changes=[{"name": "department", "values": ["After"]}])))
        request, _ = self.create()
        review = self.review(request, admin)
        self.assertEqual(self.service.approve(admin, request.id, review.review_token).status, "succeeded")
        self.assertEqual(self.native.writes[-1][2], OTHER)
        self.assertEqual(self.native.writes[-1][3]["approval_context"]["requester_id"], LOCAL)

    def test_review_token_is_actor_bound_latest_only_expiring_and_not_tamperable(self):
        request, _ = self.create()
        first = self.review(request)
        second = self.review(request)
        for caller, token in ((self.actor, first.review_token), (actor(oid=OTHER, local=OTHER), second.review_token),
                              (self.actor, "x" * 43)):
            with self.subTest(caller=caller.identity), self.assertRaises(HTTPException):
                self.service.approve(caller, request.id, token)
        self.now += timedelta(seconds=301)
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, second.review_token)
        self.assertFalse(self.native.writes)

    def test_changed_affected_data_or_schema_marks_stale_without_rebasing(self):
        for field, value in (("values", ["Changed"]), ("syntax", "binary"), ("security_descriptor_flags", 1)):
            with self.subTest(field=field):
                self.native.users[TARGET] = detail()
                request, _ = self.create()
                self.native.users[TARGET]["attributes"][1][field] = value
                if field == "syntax":
                    with self.assertRaises(HTTPException) as error:
                        self.review(request)
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertEqual(self.service.approval(self.actor, request.id).status, "stale")
                    continue
                review = self.review(request)
                self.assertFalse(review.can_approve)
                self.assertEqual(review.request.status, "stale")
                self.assertIsNone(review.review_token)
                with self.assertRaises(HTTPException):
                    self.service.approve(self.actor, request.id, "x" * 43)
        self.assertFalse(self.native.writes)

    def test_dc_and_proof_change_with_same_affected_baseline_requires_fresh_review(self):
        request, _ = self.create()
        old = self.review(request)
        self.native.users[TARGET]["version"] = FRESH
        self.native.users[TARGET]["domain_controller"] = "dc02.example.test"
        fresh = self.review(request)
        self.assertTrue(fresh.can_approve)
        self.assertEqual(fresh.preview.user.domain_controller, "dc02.example.test")
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, old.review_token)
        self.service.approve(self.actor, request.id, fresh.review_token)
        self.assertEqual(self.native.writes[-1][3]["expected_version"], FRESH)

    def test_cancel_reject_expiry_never_submit_and_preserve_history_offline(self):
        for state in ("cancelled", "rejected", "expired"):
            with self.subTest(state=state):
                request, _ = self.create()
                review = self.review(request)
                if state == "expired":
                    self.now += timedelta(seconds=self.cfg.directory_approval_ttl_seconds + 1)
                    self.service.sweep()
                else:
                    self.service.close_approval(self.actor, request.id, reject=state == "rejected", reason="Decision")
                with self.assertRaises(HTTPException):
                    self.service.approve(self.actor, request.id, review.review_token)
                self.native.offline = True
                saved = self.service.approval(self.actor, request.id)
                self.assertEqual(saved.status, state)
                if state == "rejected":
                    self.assertEqual(saved.reason, "Decision")
                    self.assertNotIn("Decision", repr(self.rows(approvals)))
                self.native.offline = False
        self.assertFalse(self.native.writes)

    def test_unknown_crash_and_not_found_never_resubmit(self):
        request, _ = self.create()
        review = self.review(request)
        self.native.before_write = lambda: (_ for _ in ()).throw(SimulatedCrash())
        with self.assertRaises(SimulatedCrash):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(self.rows(approvals)[0]["status"], "processing")
        self.native.before_write = None
        self.assertEqual(self.service.approval(self.actor, request.id).status, "unknown")
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(len(self.native.writes), 1)

    def test_unknown_result_reconciles_only_original_operation(self):
        request, _ = self.create()
        review = self.review(request)
        self.native.after_write = lambda: (_ for _ in ()).throw(AgentError(503, "transport_uncertain"))
        result = self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(result.status, "unknown")
        self.native.after_write = None
        self.assertEqual(self.service.approval(self.actor, request.id).status, "succeeded")
        self.assertEqual(len(self.native.writes), 1)
        self.assertIn(("GET", "/operations/" + str(request.id)), [(row[0], row[1]) for row in self.native.requests])

    def test_concurrent_approvals_submit_exactly_once(self):
        request, _ = self.create()
        review = self.review(request)
        barrier = threading.Barrier(2)

        def submit():
            barrier.wait()
            try:
                return self.service.approve(self.actor, request.id, review.review_token).status
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertCountEqual(results, ["succeeded", 409])
        self.assertEqual(len(self.native.writes), 1)

    def test_authorized_history_filter_cursor_and_foreign_actor_denial(self):
        request, _ = self.create()
        other = actor(operator=True, admin=False, oid=OTHER, local=OTHER)
        with self.assertRaises(HTTPException):
            self.service.approval(other, request.id)
        self.assertEqual(self.service.list_approvals(other).items, [])
        with self.assertRaises(HTTPException):
            self.service.close_approval(other, request.id)
        self.create()
        page = self.service.list_approvals(self.actor, limit=1)
        self.assertEqual(len(page.items), 1)
        self.assertIsNotNone(page.next_cursor)
        self.assertEqual(len(self.service.list_approvals(self.actor, limit=1, cursor=page.next_cursor).items), 1)
        with self.assertRaises(HTTPException):
            self.service.list_approvals(other, limit=1, cursor=page.next_cursor)

    def test_special_password_unknown_and_write_only_attributes_never_persist(self):
        for name in ("unicodePwd", "pwdLastSet", "unknown"):
            with self.subTest(name=name), self.assertRaises((HTTPException, AgentError)):
                self.service.create_approval(self.actor, TARGET, ApprovalProposal(**mutation(
                    changes=[{"name": name, "values": [TEMPORARY]}])))
        self.native.users[TARGET]["attributes"][0]["value_state"] = "write_only"
        with self.assertRaises(HTTPException):
            self.service.create_approval(self.actor, TARGET, proposal())
        self.assertFalse(self.rows(approvals))
        self.assertFalse(self.native.writes)

    def test_creation_validates_original_proof_and_old_protocol_before_persistence(self):
        body = proposal(expected_version=FRESH)
        with self.assertRaises(AgentError):
            self.service.create_approval(self.actor, TARGET, body)
        self.assertEqual(self.native.requests[-1][3]["expected_version"], FRESH)
        self.native.protocol = 1
        with self.assertRaises(AgentError) as unsupported:
            self.create()
        self.assertEqual((unsupported.exception.status, unsupported.exception.code), (503, "unsupported_protocol"))
        self.assertFalse(self.rows(commands))
        self.assertFalse(self.rows(approvals))
        self.assertFalse(self.native.writes)

    def test_failed_fresh_review_invalidates_older_review_token(self):
        request, _ = self.create()
        review = self.review(request)
        self.native.offline = True
        with self.assertRaises(AgentError):
            self.review(request)
        self.native.offline = False
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertFalse(self.native.writes)

    def test_deleted_or_out_of_scope_target_marks_review_stale(self):
        for code, status in (("not_found", 404), ("user_out_of_scope", 403)):
            request, _ = self.create()
            original = self.native.request

            def request_native(method, path, *args, **kwargs):
                if method == "GET" and path == f"/users/{TARGET}":
                    raise AgentError(status, code)
                return original(method, path, *args, **kwargs)
            with patch.object(self.native, "request", side_effect=request_native), self.assertRaises(HTTPException):
                self.review(request)
            self.assertEqual(self.service.approval(self.actor, request.id).status, "stale")
        self.assertFalse(self.native.writes)

    def test_native_not_submitted_marks_request_stale_and_never_replays(self):
        request, _ = self.create()
        review = self.review(request)
        self.native.result_status, self.native.result_code = "failed", "write_not_submitted"
        result = self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(result.status, "stale")
        self.assertEqual(result.operation.code, "write_not_submitted")
        with self.assertRaises(HTTPException):
            self.review(request)
        self.assertEqual(len(self.native.writes), 1)

    def test_unreadable_preview_marks_review_stale_and_clears_approval_authority(self):
        request, _ = self.create()
        review = self.review(request)
        self.native.failure = AgentError(403, "preview_unreadable_attribute")
        with self.assertRaises(HTTPException) as unreadable:
            self.review(request)
        self.assertEqual(unreadable.exception.status_code, 409)
        self.assertEqual(self.service.approval(self.actor, request.id).status, "stale")
        self.assertIsNone(self.rows(approvals)[0]["review_token_hash"])
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertFalse(self.native.writes)

    def test_post_submission_cannot_be_cancelled_rejected_or_approved_again(self):
        request, _ = self.create()
        review = self.review(request)
        self.native.result_status = "unknown"
        self.service.approve(self.actor, request.id, review.review_token)
        for reject in (True, False):
            with self.subTest(reject=reject), self.assertRaises(HTTPException):
                self.service.close_approval(self.actor, request.id, reject=reject)
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(len(self.native.writes), 1)

    def test_non_admin_cannot_review_or_approve_even_as_author(self):
        operator = actor(admin=False)
        request = self.service.create_approval(operator, TARGET, proposal())
        for function, args in ((self.service.review, (operator, request.id)),
                               (self.service.approve, (operator, request.id, "x" * 43))):
            with self.assertRaises(HTTPException) as error:
                function(*args)
            self.assertEqual(error.exception.status_code, 403)
        self.assertFalse(self.native.writes)

    def test_corrupt_cross_record_proposal_ciphertext_fails_closed(self):
        first, _ = self.create()
        second, _ = self.create()
        first_cipher = next(row["proposal_enc"] for row in self.rows(approvals) if row["id"] == str(first.id))
        with self.engine.begin() as cn:
            cn.execute(update(approvals).where(approvals.c.id == str(second.id)).values(proposal_enc=first_cipher))
        with self.assertRaises(InvalidToken):
            self.review(second)
        self.assertFalse(self.native.writes)


class PasswordWorkflowTests(WorkflowFixture):
    def test_self_change_is_old_password_change_exact_and_never_persisted(self):
        body = ChangeOwnPassword(**mutation(current_password=OLD_PASSWORD, new_password=NEW_PASSWORD,
                                            new_password_confirmation=NEW_PASSWORD))
        general = actor(operator=False, admin=False)
        result = self.service.change_password(general, body)
        self.assertEqual(result.action, "password_change")
        self.assertEqual(result.user_id, UUID(OWN))
        write = self.native.writes[-1]
        self.assertEqual(write[1], f"/users/{OWN}/password/change")
        self.assertEqual(write[3]["subject_sid"], SID)
        self.assertEqual(write[3]["current_password"], OLD_PASSWORD)
        self.assertEqual(write[3]["new_password"], NEW_PASSWORD)
        self.assertNotIn("new_password_confirmation", write[3])
        all_rows = repr([self.rows(table) for table in (commands, approvals, reset_secrets, audit)])
        for secret in (OLD_PASSWORD, NEW_PASSWORD, TEMPORARY):
            self.assertNotIn(secret, all_rows)
            self.assertNotIn(secret, result.model_dump_json())
        with self.assertRaises(HTTPException):
            self.service.change_password(general, body)
        self.assertEqual(len(self.native.writes), 1)
        self.assertEqual(self.service.self_operation(general, body.operation_id).operation_id, body.operation_id)
        with self.assertRaises(HTTPException):
            self.service.self_operation(actor(oid=OTHER, local=OTHER), body.operation_id)

    def test_self_confirmation_requires_exact_untrimmed_non_ascii_and_no_target_input(self):
        values = mutation(current_password=OLD_PASSWORD, new_password=NEW_PASSWORD,
                          new_password_confirmation=NEW_PASSWORD.strip())
        with self.assertRaises(ValidationError):
            ChangeOwnPassword(**values)
        values["new_password_confirmation"] = NEW_PASSWORD
        for changes in ({"subject_sid": SID}, {"user_id": TARGET}, {"actor_id": OTHER},
                        {"current_password": ""}, {"confirmed": 1}):
            with self.subTest(changes=list(changes)), self.assertRaises(ValidationError):
                ChangeOwnPassword(**{**values, **changes})

    def test_assisted_reset_cannot_target_self_or_unresolved_identity(self):
        with self.assertRaises(HTTPException):
            self.reset(target=OWN)
        self.graph.sid.side_effect = HTTPException(403, "Unbound")
        with self.assertRaises(HTTPException):
            self.reset()
        self.assertFalse(self.native.writes)
        self.password_factory.assert_not_called()
        self.assertFalse(self.rows(commands))

    def test_binding_rejects_exact_sid_mismatch_and_has_no_upn_fallback(self):
        self.native.users[OWN]["attributes"][2]["values"] = ["S-1-5-21-9-9-9-999"]
        with self.assertRaises(HTTPException):
            self.service.self_user(actor(operator=False, admin=False))
        self.assertFalse(self.native.writes)
        self.assertTrue(any("/users/by-sid/" in row[1] for row in self.native.requests))
        self.assertFalse(any("mutable@example.test" in row[1] for row in self.native.requests))

    def test_binding_requires_unambiguous_read_only_present_sid_metadata(self):
        for anomaly in ("missing", "duplicate", "syntax", "writable", "absent", "write_only", "empty", "multiple"):
            with self.subTest(anomaly=anomaly):
                user = detail(OWN)
                field = user["attributes"][2]
                if anomaly == "missing":
                    user["attributes"].pop()
                elif anomaly == "duplicate":
                    user["attributes"].append({**field, "name": "OBJECTSID"})
                elif anomaly == "syntax":
                    field["syntax"] = "text"
                elif anomaly == "writable":
                    field["writable"] = True
                elif anomaly in {"absent", "write_only"}:
                    field["value_state"] = anomaly
                elif anomaly == "empty":
                    field["values"] = []
                else:
                    field["values"] = [SID, SID]
                self.native.users[OWN] = user
                with self.assertRaises(HTTPException) as denied:
                    self.service.self_user(actor(operator=False, admin=False))
                self.assertEqual(denied.exception.status_code, 403)
                self.assertFalse(self.native.writes)
                self.assertFalse(self.rows(commands))
        self.native.users[OWN] = detail(OWN)
        self.native.users[OWN]["attributes"][2]["name"] = "ObJeCtSiD"
        self.assertEqual(self.service.self_user(actor(operator=False, admin=False)).id, UUID(OWN))

    def test_generated_secret_is_encrypted_before_submission_and_never_in_operation(self):
        def persisted():
            row = self.rows(reset_secrets)[0]
            self.assertNotIn(TEMPORARY.encode(), row["secret_enc"])
            self.assertEqual(self.service.secrets.decrypt("reset", row["operation_id"], row["secret_enc"]), TEMPORARY)
        self.native.before_write = persisted
        result, body = self.reset()
        self.assertEqual(self.native.writes[-1][3]["new_password"], TEMPORARY)
        self.assertTrue(result.password_reveal_available)
        self.assertNotIn(TEMPORARY, result.model_dump_json())
        repeated, _ = self.reset(body=body)
        self.assertTrue(repeated.password_reveal_available)
        self.password_factory.assert_called_once()
        self.assertEqual(len(self.native.writes), 1)
        self.assertNotIn(TEMPORARY, repr(self.rows(commands)))

    def test_reveal_is_one_shot_current_operator_same_entra_identity(self):
        result, body = self.reset()
        for caller in (actor(oid=OTHER, local=OTHER), actor(operator=False),
                       actor(tenant=OTHER)):
            with self.subTest(identity=caller.identity), self.assertRaises(HTTPException):
                self.service.reveal(caller, body.operation_id)
        revealed = self.service.reveal(self.actor, body.operation_id)
        self.assertEqual(revealed.temporary_password, TEMPORARY)
        self.assertNotIn(TEMPORARY, repr(revealed))
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)
        self.assertFalse(self.reset(body=body)[0].password_reveal_available)
        self.assertEqual(len(self.native.writes), 1)
        self.password_factory.assert_called_once()

    def test_concurrent_reveals_only_one_receives_secret(self):
        result, body = self.reset()
        barrier = threading.Barrier(2)

        def reveal():
            barrier.wait()
            try:
                return self.service.reveal(self.actor, body.operation_id).temporary_password
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reveal(), range(2)))
        self.assertCountEqual(results, [TEMPORARY, 409])

    def test_concurrent_duplicate_reset_never_generates_or_submits_twice(self):
        body = Mutation(**mutation())
        barrier = threading.Barrier(2)

        def reset():
            barrier.wait()
            return self.reset(body=body)[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reset(), range(2)))
        self.assertEqual(len(results), 2)
        self.password_factory.assert_called_once()
        self.assertEqual(len(self.native.writes), 1)

    def test_unknown_crash_failure_expiry_and_lost_response_never_reveal_or_replay(self):
        self.native.before_write = lambda: (_ for _ in ()).throw(SimulatedCrash())
        body = Mutation(**mutation())
        with self.assertRaises(SimulatedCrash):
            self.reset(body=body)
        self.native.before_write = None
        self.assertEqual(self.reset(body=body)[0].operation.status, "unknown")
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)
        self.now += timedelta(seconds=901)
        self.service.sweep()
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        self.assertEqual(len(self.native.writes), 1)
        self.password_factory.assert_called_once()

    def test_definitive_failure_wipes_generated_ciphertext(self):
        self.native.result_status = "failed"
        result, body = self.reset()
        self.assertFalse(result.password_reveal_available)
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)

    def test_no_operator_entered_password_and_no_old_protocol_mutation(self):
        for fields in ({"new_password": TEMPORARY}, {"current_password": OLD_PASSWORD},
                       {"approval_context": {"approver_id": LOCAL}}):
            with self.subTest(fields=list(fields)), self.assertRaises(ValidationError):
                ResetPassword(**mutation(**fields))
        self.native.protocol = 1
        with self.assertRaises(AgentError) as unsupported:
            self.reset()
        self.assertEqual((unsupported.exception.status, unsupported.exception.code), (503, "unsupported_protocol"))
        self.password_factory.assert_not_called()
        self.assertFalse(self.native.writes)

    def test_uncertain_reset_requires_definitive_original_id_success_before_reveal(self):
        self.native.after_write = lambda: (_ for _ in ()).throw(AgentError(503, "transport_uncertain"))
        result, body = self.reset()
        self.assertEqual(result.operation.status, "unknown")
        self.assertFalse(result.password_reveal_available)
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)
        self.native.after_write = None
        result, _ = self.reset(body=body)
        self.assertEqual(result.operation.status, "succeeded")
        self.assertTrue(result.password_reveal_available)
        self.assertEqual(self.service.reveal(self.actor, body.operation_id).temporary_password, TEMPORARY)
        self.assertEqual(len(self.native.writes), 1)
        self.password_factory.assert_called_once()

    def test_successful_secret_expires_and_loss_of_reveal_response_is_not_replayable(self):
        result, body = self.reset()
        self.now += timedelta(seconds=901)
        self.assertFalse(self.reset(body=body)[0].password_reveal_available)
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        self.assertEqual(len(self.native.writes), 1)

    def test_generated_and_self_passwords_never_enter_sql_parameters(self):
        parameters = []

        def capture(connection, cursor, statement, values, context, many):
            parameters.append(repr(values))
        event.listen(self.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", capture)
        self.reset()
        self.service.change_password(actor(operator=False, admin=False), ChangeOwnPassword(**mutation(
            current_password=OLD_PASSWORD, new_password=NEW_PASSWORD, new_password_confirmation=NEW_PASSWORD)))
        rendered = "\n".join(parameters)
        for password in (TEMPORARY, OLD_PASSWORD, NEW_PASSWORD):
            self.assertNotIn(password, rendered)

    def test_self_operation_rejects_other_action_and_changed_binding(self):
        result, body = self.reset()
        with self.assertRaises(HTTPException):
            self.service.self_operation(self.actor, body.operation_id)
        change = ChangeOwnPassword(**mutation(current_password=OLD_PASSWORD, new_password=NEW_PASSWORD,
                                              new_password_confirmation=NEW_PASSWORD))
        self.service.change_password(self.actor, change)
        self.native.users[OWN]["id"] = TARGET
        with self.assertRaises(HTTPException):
            self.service.self_operation(self.actor, change.operation_id)

    def test_native_rejected_own_binding_never_falls_back_to_target_or_generates_password(self):
        for code, status in (("not_found", 404), ("user_out_of_scope", 403), ("self_binding_mismatch", 403)):
            original = self.native.request

            def request_native(method, path, *args, **kwargs):
                if path.startswith("/users/by-sid/"):
                    raise AgentError(status, code)
                return original(method, path, *args, **kwargs)
            with patch.object(self.native, "request", side_effect=request_native), self.assertRaises(AgentError):
                self.reset()
        self.password_factory.assert_not_called()
        self.assertFalse(self.rows(commands))
        self.assertFalse(self.native.writes)


class DisabledHistoryTests(WorkflowFixture):
    @contextmanager
    def read_only(self):
        self.cfg.directory_admin_enabled = False

        def check_statement(connection, cursor, statement, parameters, context, executemany):
            self.assertTrue(statement.lstrip().upper().startswith("SELECT "), statement)

        event.listen(self.engine, "before_cursor_execute", check_statement)
        try:
            with patch.object(self.native, "request", side_effect=AssertionError("Disabled native call")), \
                    patch.object(self.graph, "sid", side_effect=AssertionError("Disabled Graph call")), \
                    patch.object(self.service, "sweep", side_effect=AssertionError("Disabled cleanup")):
                yield
        finally:
            event.remove(self.engine, "before_cursor_execute", check_statement)

    def test_saved_and_expired_approval_history_is_select_only_without_cleanup(self):
        request, _ = self.create()
        reset, _ = self.reset()
        self.now += timedelta(days=2)
        before = [self.rows(table) for table in (commands, approvals, reset_secrets, audit)]
        with self.read_only():
            self.service.check_history_storage()
            page = self.service.list_approvals(self.actor)
            self.assertEqual([value.id for value in page.items], [request.id])
            self.assertEqual(page.items[0].status, "pending")
            self.assertEqual(page.items[0].expires_at, request.expires_at)
            self.assertEqual(self.service.operation(self.actor, reset.operation.operation_id).status, "succeeded")
            self.assertEqual(len(self.service.operations(self.actor).items), 1)
            self.assertEqual(before, [self.rows(table) for table in (commands, approvals, reset_secrets, audit)])

    def test_crashed_approval_keeps_original_id_and_unknown_without_reconciliation(self):
        request, _ = self.create()
        review = self.review(request)

        def crash():
            raise SimulatedCrash()
        self.native.after_write = crash
        with self.assertRaises(SimulatedCrash):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(self.native.journal[str(request.id)]["status"], "succeeded")
        with self.read_only():
            saved = self.service.approval(self.actor, request.id)
            self.assertEqual(saved.status, "processing")
            self.assertIsNone(saved.operation)
            operation = self.service.operation(self.actor, request.id)
            self.assertEqual(operation.operation_id, request.id)
            self.assertEqual(operation.status, "unknown")
            self.assertEqual(operation.approval_request_id, request.id)
            self.assertEqual(str(operation.requester_id), LOCAL)
            self.assertEqual(str(operation.approver_id), LOCAL)
            self.assertEqual(self.service._command(request.id)["state"], "processing")
            self.assertIsNone(self.service._command(request.id)["operation_json"])

    def test_unknown_reset_is_not_reconciled_or_revealed(self):
        self.native.failure = AgentError(503, "transport")
        result, _ = self.reset()
        with self.read_only():
            operation = self.service.operation(self.actor, result.operation.operation_id)
            self.assertEqual(operation.status, "unknown")
            self.assertNotIn(TEMPORARY, operation.model_dump_json())
            with self.assertRaises(HTTPException) as denied:
                self.service.reveal(self.actor, operation.operation_id)
            self.assertEqual(denied.exception.status_code, 503)
            self.assertIsNotNone(self.rows(reset_secrets)[0]["secret_enc"])

    def test_disabled_history_keeps_current_role_and_requester_scope(self):
        request, _ = self.create()
        self.reset()
        with self.read_only():
            admin_only = actor(operator=False, oid=OTHER, local=OTHER)
            self.assertEqual(self.service.approval(admin_only, request.id).id, request.id)
            self.assertEqual(len(self.service.list_approvals(admin_only).items), 1)
            self.assertEqual(len(self.service.list_approvals(actor(admin=False)).items), 1)
            stranger = actor(admin=False, oid=OTHER, local=OTHER)
            self.assertEqual(self.service.list_approvals(stranger).items, [])
            for call in (lambda: self.service.approval(stranger, request.id),
                         lambda: self.service.operations(admin_only),
                         lambda: self.service.list_approvals(actor(operator=False, admin=False)),
                         lambda: self.service.operation(actor(operator=False), uuid4())):
                with self.assertRaises(HTTPException) as denied:
                    call()
                self.assertEqual(denied.exception.status_code, 403)

    def test_disabled_operation_pages_are_bound_filtered_and_exclude_unexecuted_requests(self):
        request, _ = self.create()
        first, _ = self.reset()
        second, _ = self.reset()
        self.service.change_password(self.actor, ChangeOwnPassword(**mutation(
            current_password=OLD_PASSWORD, new_password=NEW_PASSWORD, new_password_confirmation=NEW_PASSWORD)))
        expected = {first.operation.operation_id, second.operation.operation_id}
        with self.read_only():
            page = self.service.operations(self.actor, user_id=UUID(TARGET), limit=1)
            self.assertIsNotNone(page.next_cursor)
            last = self.service.operations(self.actor, user_id=UUID(TARGET), limit=1, cursor=page.next_cursor)
            self.assertIsNone(last.next_cursor)
            self.assertEqual({value.operation_id for value in page.items + last.items}, expected)
            for caller, target, cursor in (
                (actor(oid=OTHER), UUID(TARGET), page.next_cursor),
                (self.actor, UUID(OWN), page.next_cursor),
                (self.actor, UUID(TARGET), page.next_cursor[:-5] + "AAAAA"),
                (self.actor, UUID(TARGET), "connector-only-cursor"),
            ):
                with self.assertRaises(HTTPException) as invalid:
                    self.service.operations(caller, user_id=target, cursor=cursor)
                self.assertEqual(invalid.exception.status_code, 422)
            for operation_id in (request.id, uuid4()):
                with self.assertRaises(HTTPException) as missing:
                    self.service.operation(self.actor, operation_id)
                self.assertEqual(missing.exception.status_code, 404)
            self.now += timedelta(minutes=16)
            with self.assertRaises(HTTPException) as expired:
                self.service.operations(self.actor, user_id=UUID(TARGET), cursor=page.next_cursor)
            self.assertEqual(expired.exception.status_code, 422)

    def test_disabled_reject_cancel_and_approve_make_no_state_transitions(self):
        request, _ = self.create()
        review = self.review(request)
        before = [self.rows(table) for table in (commands, approvals, audit)]
        with self.read_only():
            for call in (
                lambda: self.service.close_approval(self.actor, request.id),
                lambda: self.service.close_approval(self.actor, request.id, reject=True),
                lambda: self.service.approve(self.actor, request.id, review.review_token),
            ):
                with self.assertRaises(HTTPException) as disabled:
                    call()
                self.assertEqual(disabled.exception.status_code, 503)
            self.assertEqual(before, [self.rows(table) for table in (commands, approvals, audit)])


class SubmissionProvenanceTests(WorkflowFixture):
    KINDS = ("attributes", "approval", "rename", "password", "password_change")

    def provenance_restart(self):
        return DirectoryService(
            self.engine, self.cfg, native=self.native, graph=self.graph, clock=lambda: self.now,
            password_factory=Mock(side_effect=AssertionError("Secret regeneration")),
        )

    def submission(self, kind):
        if kind == "approval":
            request, _ = self.create()
            review = self.review(request)
            return request.id, lambda: self.service.approve(self.actor, request.id, review.review_token)
        if kind == "attributes":
            body = UpdateAttributes(**mutation(changes=[{"name": "department", "values": ["After"]}]))
            return body.operation_id, lambda: self.service.direct_attributes(self.actor, TARGET, body)
        if kind == "rename":
            body = RenameUser(**mutation(new_name="New fixture name"))
            return body.operation_id, lambda: self.service.rename(self.actor, TARGET, body)
        if kind == "password":
            body = Mutation(**mutation())
            return body.operation_id, lambda: self.service.reset_password(self.actor, TARGET, body)
        body = ChangeOwnPassword(**mutation(
            current_password=OLD_PASSWORD, new_password=NEW_PASSWORD, new_password_confirmation=NEW_PASSWORD,
        ))
        return body.operation_id, lambda: self.service.change_password(self.actor, body)

    def operation_result(self, result):
        return result if isinstance(result, Operation) else result.operation

    def old_receipt(self, kind, operation_id, submission_id=None):
        approved = kind == "approval"
        return NativeOperation(
            operation_id=operation_id, user_id=OWN if kind == "password_change" else TARGET,
            actor_id=LOCAL, action="attributes" if approved else kind, status="succeeded",
            submission_id=submission_id, attribute_names=[], started_at="2025-01-01T00:00:00Z",
            completed_at="2025-01-01T00:00:01Z", message="Historical native result",
            approval_request_id=operation_id if approved else None,
            requester_id=LOCAL if approved else None, approver_id=LOCAL if approved else None,
        ).model_dump(mode="json")

    def test_bound_reservation_is_durable_before_every_mutation_and_never_public(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                operation_id, submit = self.submission(kind)
                observer = self.provenance_restart()

                def before_write():
                    row = observer._command(operation_id)
                    payload = self.native.writes[-1][3]
                    self.assertEqual(UUID(row["submission_id"]).version, 4)
                    self.assertEqual(payload["submission_id"], row["submission_id"])
                    self.assertIsNotNone(row["submission_started_at"])
                    self.assertEqual(row["state"], "processing")
                    if kind == "password":
                        with observer.engine.connect() as cn:
                            secret = cn.execute(select(reset_secrets).where(
                                reset_secrets.c.operation_id == str(operation_id)
                            )).mappings().one()
                        self.assertEqual(
                            self.service.secrets.decrypt("reset", str(operation_id), secret["secret_enc"]),
                            payload["new_password"],
                        )

                self.native.before_write = before_write
                result = submit()
                self.native.before_write = None
                row = self.service._command(operation_id)
                self.assertEqual(row["result_origin"], "native_bound")
                self.assertEqual(row["result_submission_id"], row["submission_id"])
                self.assertEqual(self.operation_result(result).status, "succeeded")
                self.assertNotIn("submission_id", result.model_dump_json())
                self.assertNotIn(row["submission_id"], result.model_dump_json())
                self.assertNotIn("submission_id", self.service.operations(self.actor).model_dump_json())

    def test_old_native_success_never_authorizes_a_new_reservation(self):
        for kind in self.KINDS:
            for lost_response in (False, True):
                for old_binding in (None, uuid4()):
                    with self.subTest(kind=kind, lost=lost_response, legacy=old_binding is None):
                        operation_id, submit = self.submission(kind)
                        old = self.old_receipt(kind, operation_id, old_binding)
                        self.native.journal[str(operation_id)] = copy.deepcopy(old)
                        writes = len(self.native.writes)
                        error = (AgentError(503, "transport_uncertain") if lost_response
                                 else AgentError(409, "operation_id_conflict"))
                        self.native.before_write = lambda: setattr(self.native, "failure", error)
                        result = self.operation_result(submit())
                        self.native.before_write = None
                        self.native.failure = None
                        expected = "unknown" if lost_response else "failed"
                        self.assertEqual(result.status, expected)
                        stored = self.service._command(operation_id)
                        self.assertNotEqual(stored["submission_id"], old_binding)
                        reconciled = self.service.reconcile(operation_id, self.actor)
                        self.assertEqual(reconciled.status, expected)
                        self.assertEqual(self.native.journal[str(operation_id)], old)
                        self.assertEqual(len(self.native.writes), writes + 1)
                        listed = {item.operation_id: item for item in self.service.operations(self.actor).items}
                        self.assertEqual(listed[operation_id].status, expected)
                        if kind == "password":
                            self.assertEqual(self.native.writes[-1][3]["new_password"], TEMPORARY)
                            self.assertNotEqual(TEMPORARY, "A-different-historical-reset-value")
                            self.assertFalse(self.service.reset_result(self.actor, reconciled).password_reveal_available)
                            with self.assertRaises(HTTPException):
                                self.service.reveal(self.actor, operation_id)

    def test_missing_or_mismatched_immediate_receipt_stays_unknown_for_all_families(self):
        for kind in self.KINDS:
            for returned in (None, uuid4()):
                with self.subTest(kind=kind, missing=returned is None):
                    operation_id, submit = self.submission(kind)
                    original = self.native.request

                    def response(method, path, *args, **kwargs):
                        value = original(method, path, *args, **kwargs)
                        if method == "POST" and not path.endswith("/preview-attributes"):
                            return value.model_copy(update={"submission_id": returned})
                        return value

                    with patch.object(self.native, "request", side_effect=response):
                        result = self.operation_result(submit())
                    self.assertEqual(result.status, "unknown")
                    self.assertEqual(self.service._command(operation_id)["result_origin"], "unresolved")
                    if kind == "password":
                        with self.assertRaises(HTTPException):
                            self.service.reveal(self.actor, operation_id)
                    writes = len(self.native.writes)
                    self.native.available = False
                    recovered = self.service.reconcile(operation_id, self.actor)
                    self.native.available = True
                    self.assertEqual(recovered.status, "succeeded")
                    self.assertEqual(len(self.native.writes), writes)

    def test_get_receipt_and_protocol_must_match_without_erasing_uncertainty(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                self.native.result_status = "unknown"
                operation_id, submit = self.submission(kind)
                self.assertEqual(self.operation_result(submit()).status, "unknown")
                self.native.result_status = "succeeded"
                correct = self.service._command(operation_id)["submission_id"]
                stored = self.native.journal[str(operation_id)]
                stored["status"] = "succeeded"
                writes = len(self.native.writes)
                for received in (None, str(uuid4())):
                    stored["submission_id"] = received
                    self.assertEqual(self.service.reconcile(operation_id, self.actor).status, "unknown")
                stored["submission_id"] = correct
                for protocol in (1, 2, 4):
                    self.native.protocol = protocol
                    start = len(self.native.requests)
                    result = self.service.reconcile(operation_id, self.actor)
                    self.assertEqual(result.status, "unknown")
                    self.assertNotEqual(result.code, "write_not_submitted")
                    self.assertEqual([item[1] for item in self.native.requests[start:]], ["/status"])
                self.native.protocol = 3
                old = self.native.journal.pop(str(operation_id))
                self.assertEqual(self.service.reconcile(operation_id, self.actor).status, "unknown")
                self.native.journal[str(operation_id)] = old
                self.assertEqual(self.service.reconcile(operation_id, self.actor).status, "succeeded")
                self.assertEqual(len(self.native.writes), writes)

    def test_protocol_gate_blocks_every_family_before_dispatch(self):
        for kind in self.KINDS:
            for protocol in (1, 2, 4):
                with self.subTest(kind=kind, protocol=protocol):
                    operation_id, submit = self.submission(kind)
                    before = self.service._command(operation_id)
                    writes = len(self.native.writes)
                    self.native.protocol = protocol
                    with self.assertRaises(AgentError) as denied:
                        submit()
                    self.assertEqual(denied.exception.code, "unsupported_protocol")
                    self.assertEqual(self.service._command(operation_id), before)
                    self.assertEqual(len(self.native.writes), writes)
                    self.native.protocol = 3

    def test_dispatch_is_claimed_once_and_restart_never_replays(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                operation_id, submit = self.submission(kind)

                def crash():
                    raise SimulatedCrash()

                self.native.after_write = crash
                writes = len(self.native.writes)
                with self.assertRaises(SimulatedCrash):
                    submit()
                self.native.after_write = None
                row = self.service._command(operation_id)
                self.assertIsNotNone(row["submission_started_at"])
                restarted = self.provenance_restart()
                if kind == "password":
                    with self.assertRaises(HTTPException):
                        restarted.reveal(self.actor, operation_id)
                result = restarted._submit(self.actor, operation_id, "/must-not-be-called", {})
                self.assertEqual(result.status, "succeeded")
                self.assertEqual(restarted._command(operation_id)["submission_id"], row["submission_id"])
                self.assertEqual(len(self.native.writes), writes + 1)
                if kind == "password":
                    self.assertEqual(restarted.reveal(self.actor, operation_id).temporary_password, TEMPORARY)

    def test_unbound_failure_cannot_destroy_the_reserved_reset_secret(self):
        self.native.result_status = "failed"
        original = self.native.request

        def unbound(method, path, *args, **kwargs):
            value = original(method, path, *args, **kwargs)
            return value.model_copy(update={"submission_id": None}) if isinstance(value, NativeOperation) else value

        with patch.object(self.native, "request", side_effect=unbound):
            result, body = self.reset()
        self.assertEqual(result.operation.status, "unknown")
        self.assertIsNotNone(self.rows(reset_secrets)[0]["secret_enc"])
        self.assertEqual(self.service.reconcile(body.operation_id, self.actor).status, "failed")
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])

    def test_mismatched_not_submitted_receipts_preserve_uncertainty_for_every_family(self):
        self.native.result_status = "failed"
        self.native.result_code = "write_not_submitted"
        for kind in self.KINDS:
            for received in (None, uuid4()):
                with self.subTest(kind=kind, missing=received is None):
                    operation_id, submit = self.submission(kind)
                    original = self.native.request

                    def mismatch(method, path, *args, **kwargs):
                        value = original(method, path, *args, **kwargs)
                        if isinstance(value, NativeOperation):
                            return value.model_copy(update={"submission_id": received})
                        return value

                    writes = len(self.native.writes)
                    with patch.object(self.native, "request", side_effect=mismatch):
                        immediate = self.operation_result(submit())
                        reconciled = self.service.reconcile(operation_id, self.actor)
                    for result in (immediate, reconciled):
                        self.assertEqual(result.status, "unknown")
                        self.assertNotEqual(result.code, "write_not_submitted")
                    row = self.service._command(operation_id)
                    self.assertEqual(row["result_origin"], "unresolved")
                    self.assertIsNone(row["result_submission_id"])
                    if kind == "password":
                        self.assertFalse(self.service.reset_result(self.actor, reconciled).password_reveal_available)
                        with self.engine.connect() as cn:
                            secret = cn.execute(select(reset_secrets.c.secret_enc).where(
                                reset_secrets.c.operation_id == str(operation_id)
                            )).scalar_one()
                        self.assertIsNotNone(secret)
                        with self.assertRaises(HTTPException):
                            self.service.reveal(self.actor, operation_id)
                    confirmed = self.service.reconcile(operation_id, self.actor)
                    self.assertEqual((confirmed.status, confirmed.code), ("failed", "write_not_submitted"))
                    self.assertEqual(len(self.native.writes), writes + 1)

    def test_result_commit_cannot_overwrite_a_different_reservation(self):
        self.native.result_status = "unknown"
        _, body = self.reset()
        old = self.service._command(body.operation_id)
        operation = NativeOperation.model_validate(self.native.journal[str(body.operation_id)])
        operation.status = "succeeded"
        replacement = str(uuid4())
        with self.engine.begin() as cn:
            cn.execute(update(commands).where(commands.c.id == str(body.operation_id)).values(
                submission_id=replacement, result_origin=None, result_submission_id=None,
            ))
        result = self.service._finish(old, self.actor, operation)
        self.assertEqual(result.status, "unknown")
        current = self.service._command(body.operation_id)
        self.assertEqual(current["submission_id"], replacement)
        self.assertIsNone(current["result_submission_id"])
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)

    def test_private_native_model_rejects_malformed_receipts_and_strips_valid_ones(self):
        result, body = self.reset()
        data = self.native.journal[str(body.operation_id)]
        for invalid in ("not-a-uuid", str(UUID(int=0)), "00000000-0000-1000-8000-000000000000", 42):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                NativeOperation.model_validate({**data, "submission_id": invalid})
        private = NativeOperation.model_validate(data)
        self.assertEqual(sanitize_result(private).public(), result.operation)
        self.assertNotIn("submission_id", NativeOperationPage(items=[private]).public().model_dump_json())
        legacy = {key: value for key, value in data.items() if key != "submission_id"}
        self.assertIsNone(NativeOperation.model_validate(legacy).submission_id)

    def test_colliding_native_history_cannot_cross_the_requested_target_filter(self):
        body = Mutation(**mutation())
        old = self.old_receipt("password", body.operation_id)
        old["user_id"] = OTHER
        self.native.journal[str(body.operation_id)] = old

        def lose_response():
            raise AgentError(503, "transport_uncertain")

        self.native.before_write = lose_response
        result, _ = self.reset(body=body)
        self.native.before_write = None
        self.assertEqual(result.operation.status, "unknown")
        self.assertEqual(self.service.operations(self.actor, user_id=UUID(OTHER)).items, [])
        listed = self.service.operations(self.actor).items
        self.assertEqual([(str(item.user_id), item.status) for item in listed], [(TARGET, "unknown")])

    def test_legacy_rows_cannot_execute_reconcile_or_reveal_as_bound_results(self):
        self.native.result_status = "unknown"
        result, body = self.reset()
        old_id = body.operation_id
        with self.engine.begin() as cn:
            cn.execute(update(commands).where(commands.c.id == str(old_id)).values(
                submission_id=None, result_submission_id=None, result_origin=None,
            ))
        self.native.journal[str(old_id)]["status"] = "succeeded"
        with patch.object(self.native, "request", side_effect=AssertionError("Legacy reconciliation")):
            self.assertEqual(self.service.reconcile(old_id, self.actor).status, "unknown")
        with self.assertRaises(HTTPException):
            self.reset(body=body)
        with self.engine.begin() as cn:
            old = self.old_receipt("password", old_id)
            old.pop("submission_id")
            cn.execute(update(commands).where(commands.c.id == str(old_id)).values(
                state="succeeded", operation_json=canonical_json(old),
            ))
        self.assertEqual(self.service.operation(self.actor, old_id).status, "succeeded")
        self.assertFalse(self.service.reset_result(self.actor, result.operation).password_reveal_available)
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, old_id)
        self.native.result_status = "succeeded"
        request, _ = self.create()
        with self.engine.begin() as cn:
            cn.execute(update(commands).where(commands.c.id == str(request.id)).values(submission_id=None))
        with self.assertRaises(HTTPException) as legacy_review:
            self.review(request)
        self.assertEqual(legacy_review.exception.status_code, 409)
        self.assertEqual(self.service.approval(self.actor, request.id).status, "stale")
        reviewed, _ = self.create()
        token = self.review(reviewed).review_token
        writes = len(self.native.writes)
        with self.engine.begin() as cn:
            cn.execute(update(commands).where(commands.c.id == str(reviewed.id)).values(submission_id=None))
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, reviewed.id, token)
        self.assertEqual(len(self.native.writes), writes)
        self.assertEqual(self.service.approval(self.actor, reviewed.id).status, "stale")

    def test_result_proof_is_required_even_for_a_persisted_success_string(self):
        for missing in ("result_submission_id", "result_origin", "operation_json"):
            with self.subTest(missing=missing):
                result, body = self.reset()
                with self.engine.begin() as cn:
                    cn.execute(update(commands).where(commands.c.id == str(body.operation_id)).values({missing: None}))
                self.assertEqual(self.service.reconcile(body.operation_id, self.actor).status, "unknown")
                self.assertFalse(self.service.reset_result(self.actor, result.operation).password_reveal_available)
                with self.assertRaises(HTTPException):
                    self.service.reveal(self.actor, body.operation_id)

    def test_submission_ids_are_unique_across_reservations(self):
        one = RenameUser(**mutation(new_name="One"))
        two = RenameUser(**mutation(new_name="Two"))
        reset = Mutation(**mutation())
        approval = proposal()
        nonce = uuid4()
        with patch("app.directory.service.uuid4", return_value=nonce):
            self.service._claim(self.actor, TARGET, "rename", one, "a" * 64)
            with self.assertRaises(IntegrityError):
                self.service._claim(self.actor, TARGET, "rename", two, "b" * 64)
            with self.assertRaises(IntegrityError):
                self.service._claim(self.actor, TARGET, "password", reset, "c" * 64, reset=True)
            with self.assertRaises(IntegrityError):
                self.service.create_approval(self.actor, TARGET, approval)
        self.assertEqual(len(self.rows(commands)), 1)
        self.assertEqual(self.rows(commands)[0]["submission_id"], str(nonce))
        self.assertFalse(self.rows(approvals))
        self.assertFalse(self.rows(reset_secrets))
        self.password_factory.assert_not_called()
        self.assertFalse(self.native.writes)

    def test_pending_approval_id_never_reads_an_unrelated_native_success(self):
        request, _ = self.create()
        self.native.journal[str(request.id)] = self.old_receipt("approval", request.id)
        with patch.object(self.native, "request", side_effect=AssertionError("Unexecuted reservation lookup")):
            with self.assertRaises(HTTPException) as denied:
                self.service.operation(self.actor, request.id)
        self.assertEqual(denied.exception.status_code, 409)
        self.assertEqual(self.service.operations(self.actor).items[0].status, "unknown")
        self.assertEqual(self.service.approval(self.actor, request.id).status, "pending")

    def test_lost_approval_receipt_never_reopens_consumed_review(self):
        request, _ = self.create()
        review = self.review(request)
        original = self.native.request

        def missing_receipt(method, path, *args, **kwargs):
            value = original(method, path, *args, **kwargs)
            if method == "POST" and not path.endswith("/preview-attributes"):
                return value.model_copy(update={"submission_id": None})
            return value

        with patch.object(self.native, "request", side_effect=missing_receipt):
            result = self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(result.status, "unknown")
        self.assertIsNone(self.service._approval_row(request.id)["review_token_hash"])
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(len(self.native.writes), 1)
        self.assertEqual(self.service.approval(self.actor, request.id).status, "succeeded")
        self.assertEqual(len(self.native.writes), 1)

    def test_protocol_change_after_reservation_is_definitely_not_submitted(self):
        original = self.native.request
        status_calls = 0

        def changed_protocol(method, path, *args, **kwargs):
            nonlocal status_calls
            if path == "/status":
                status_calls += 1
                if status_calls == 2:
                    self.native.protocol = 2
            return original(method, path, *args, **kwargs)

        with patch.object(self.native, "request", side_effect=changed_protocol):
            result, body = self.reset()
        self.assertEqual((result.operation.status, result.operation.code), ("failed", "write_not_submitted"))
        self.assertFalse(result.password_reveal_available)
        self.assertFalse(self.native.writes)
        self.assertIsNone(self.service._command(body.operation_id)["submission_started_at"])
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])

    def test_native_submission_id_conflict_cannot_reveal_a_new_secret(self):
        def conflict():
            raise AgentError(409, "submission_id_conflict")

        self.native.before_write = conflict
        result, body = self.reset()
        self.assertEqual((result.operation.status, result.operation.code), ("failed", "write_not_submitted"))
        self.assertEqual(self.service._command(body.operation_id)["result_origin"], "not_submitted")
        self.assertFalse(result.password_reveal_available)
        self.assertFalse(self.native.journal)
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)


@unittest.skipUnless(os.environ.get("DIRECTORY_TEST_DATABASE_URL"),
                     "No isolated local PostgreSQL URL; set DIRECTORY_TEST_DATABASE_URL")
class PostgreSQLWorkflowTests(ApprovalWorkflowTests, PasswordWorkflowTests, DisabledHistoryTests, SubmissionProvenanceTests):
    def database_engine(self):
        url = make_url(os.environ["DIRECTORY_TEST_DATABASE_URL"])
        if (url.get_backend_name() != "postgresql" or url.host not in {"127.0.0.1", "::1", "localhost"}
                or not url.database or ("_test" not in url.database and not url.database.startswith("test_"))):
            raise RuntimeError("Directory tests require an explicitly isolated, loopback PostgreSQL test database")
        base = create_engine(url, hide_parameters=True)
        self.addCleanup(base.dispose)
        namespace = "directory_test_" + uuid4().hex
        self.pg_namespace = namespace
        with base.begin() as cn:
            cn.execute(text(f'CREATE SCHEMA "{namespace}"'))

        def cleanup():
            with base.begin() as cn:
                cn.execute(text(f'DROP SCHEMA "{namespace}" CASCADE'))
        self.addCleanup(cleanup)
        return create_engine(url, hide_parameters=True, connect_args={"options": f"-csearch_path={namespace}"})

    def fresh_service(self, *, application_name=None, cfg=None):
        options = {"options": f"-csearch_path={self.pg_namespace}"}
        if application_name is not None:
            options["application_name"] = application_name
        engine = create_engine(self.engine.url, hide_parameters=True, connect_args=options)
        self.addCleanup(engine.dispose)
        return DirectoryService(
            engine, cfg or self.cfg, native=self.native, graph=self.graph, clock=lambda: self.now,
            password_factory=Mock(side_effect=AssertionError("A durable reservation must not regenerate its secret")),
        )

    def provenance_restart(self):
        return self.fresh_service()

    @contextmanager
    def fail_audit_transaction(self):
        original = self.service._audit

        def fail(connection, *args, **kwargs):
            original(connection, *args, **kwargs)
            connection.execute(text("SELECT 1 / 0"))

        with patch.object(self.service, "_audit", side_effect=fail):
            yield

    def test_postgresql_error_rolls_back_proposal_and_encrypted_reset_reservations(self):
        for create in (self.create, self.reset):
            with self.subTest(workflow=create.__name__), self.fail_audit_transaction():
                with self.assertRaises(SQLAlchemyError):
                    create()
            for table in (commands, approvals, reset_secrets, audit):
                self.assertEqual(self.rows(table), [])
            self.assertFalse(self.native.writes)

    def test_postgresql_error_rolls_back_approval_claim_and_review_consumption(self):
        request, _ = self.create()
        review = self.review(request)
        before = [self.rows(table) for table in (commands, approvals, audit)]
        with self.fail_audit_transaction(), self.assertRaises(SQLAlchemyError):
            self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(before, [self.rows(table) for table in (commands, approvals, audit)])
        self.assertFalse(self.native.writes)
        restored = self.fresh_service().approve(self.actor, request.id, review.review_token)
        self.assertEqual(restored.status, "succeeded")
        self.assertEqual(len(self.native.writes), 1)

    def test_postgresql_error_or_invalid_key_rolls_back_secret_consumption(self):
        _, body = self.reset()
        before = self.rows(reset_secrets)
        with self.fail_audit_transaction(), self.assertRaises(SQLAlchemyError):
            self.service.reveal(self.actor, body.operation_id)
        self.assertEqual(self.rows(reset_secrets), before)
        wrong = self.cfg.model_copy(update={
            "directory_secret_key": base64.urlsafe_b64encode(bytes(reversed(range(32)))).decode(),
        })
        with self.assertRaises(InvalidToken):
            self.fresh_service(cfg=wrong).reveal(self.actor, body.operation_id)
        self.assertEqual(self.rows(reset_secrets), before)
        revealed = self.fresh_service().reveal(self.actor, body.operation_id)
        self.assertEqual(revealed.temporary_password, TEMPORARY)
        self.assertEqual(sum(row["event"] == "password_consumed" for row in self.rows(audit)), 1)

    def test_reveal_holds_bound_result_until_secret_consumption(self):
        _, body = self.reset()
        checked, release, replaced = threading.Event(), threading.Event(), threading.Event()
        original = self.service._has_bound_result
        application = "directory_reveal_proof_" + uuid4().hex
        second = self.fresh_service(application_name=application)

        def hold_proof(row):
            valid = original(row)
            self.assertTrue(valid)
            checked.set()
            if not release.wait(15):
                raise AssertionError("Timed out waiting for the competing result-proof update")
            return valid

        def replace_proof():
            with second.engine.begin() as cn:
                cn.execute(update(commands).where(commands.c.id == str(body.operation_id)).values(
                    result_submission_id=str(uuid4()),
                ))
            replaced.set()

        with patch.object(self.service, "_has_bound_result", side_effect=hold_proof), \
                ThreadPoolExecutor(max_workers=2) as pool:
            consuming = pool.submit(self.service.reveal, self.actor, body.operation_id)
            try:
                self.assertTrue(checked.wait(10), "Reveal did not inspect its accepted native receipt")
                competing = pool.submit(replace_proof)
                deadline = time.monotonic() + 10
                waiting = False
                while not waiting and not competing.done() and time.monotonic() < deadline:
                    with self.engine.connect() as cn:
                        waiting = cn.execute(text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE datname=current_database() AND application_name=:application "
                            "AND wait_event_type='Lock' AND cardinality(pg_blocking_pids(pid)) > 0)"
                        ), {"application": application}).scalar_one()
                    if not waiting:
                        time.sleep(0.01)
                self.assertTrue(waiting, "Result proof changed between authorization and secret consumption")
                self.assertFalse(replaced.is_set())
            finally:
                release.set()
            revealed = consuming.result(timeout=10)
            competing.result(timeout=10)
        self.assertEqual(revealed.temporary_password, TEMPORARY)
        self.assertTrue(replaced.is_set())
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        self.assertEqual(sum(row["event"] == "password_consumed" for row in self.rows(audit)), 1)
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, body.operation_id)

    def test_duplicate_submission_waits_on_actual_postgresql_claim_lock(self):
        body = Mutation(**mutation())
        held, release = threading.Event(), threading.Event()
        blocker = []
        original = self.service._audit
        application = "directory_claim_" + uuid4().hex
        second = self.fresh_service(application_name=application)

        def hold(connection, operation_id, event_name, *args, **kwargs):
            original(connection, operation_id, event_name, *args, **kwargs)
            if event_name == "submission_claimed":
                blocker.append(connection.execute(text("SELECT pg_backend_pid()")).scalar_one())
                held.set()
                if not release.wait(15):
                    raise AssertionError("Timed out waiting for the competing PostgreSQL transaction")

        with patch.object(self.service, "_audit", side_effect=hold), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.service.reset_password, self.actor, TARGET, body)
            try:
                self.assertTrue(held.wait(10), "The first reservation did not reach its open transaction")
                competing = pool.submit(second.reset_password, self.actor, TARGET, body)
                deadline = time.monotonic() + 10
                waiting = False
                while not waiting and time.monotonic() < deadline:
                    with self.engine.connect() as cn:
                        waiting = cn.execute(text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE datname=current_database() AND application_name=:application "
                            "AND wait_event_type='Lock' AND :blocker=ANY(pg_blocking_pids(pid)))"
                        ), {"application": application, "blocker": blocker[0]}).scalar_one()
                    if not waiting:
                        time.sleep(0.01)
                self.assertTrue(waiting, "The second connection never contended on the real reservation lock")
                self.assertEqual(self.rows(commands), [])
                self.assertEqual(self.rows(reset_secrets), [])
                self.assertFalse(self.native.writes)
            finally:
                release.set()
            results = [first.result(timeout=10), competing.result(timeout=10)]
        self.assertTrue(all(value.operation.operation_id == body.operation_id for value in results))
        self.assertEqual(self.rows(commands)[0]["state"], "succeeded")
        self.assertEqual(len(self.rows(commands)), 1)
        self.assertEqual(len(self.rows(reset_secrets)), 1)
        self.assertEqual(len(self.native.writes), 1)
        self.password_factory.assert_called_once()
        second.password_factory.assert_not_called()
        self.assertEqual(sum(row["event"] == "submission_claimed" for row in self.rows(audit)), 1)

    def test_encrypted_secret_and_consumption_persist_across_fresh_connections(self):
        _, body = self.reset()
        restarted = self.fresh_service()
        with restarted.engine.connect() as cn:
            row = cn.execute(select(reset_secrets)).mappings().one()
        self.assertNotIn(TEMPORARY.encode(), row["secret_enc"])
        self.assertEqual(restarted.secrets.decrypt("reset", row["operation_id"], row["secret_enc"]), TEMPORARY)
        with patch.object(self.native, "request", side_effect=AssertionError("Revealing must not contact native")):
            self.assertEqual(restarted.reveal(self.actor, body.operation_id).temporary_password, TEMPORARY)
            with self.assertRaises(HTTPException) as consumed:
                self.fresh_service().reveal(self.actor, body.operation_id)
        self.assertEqual(consumed.exception.status_code, 409)
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        self.assertIsNotNone(self.rows(reset_secrets)[0]["consumed_at"])
        self.assertEqual(len(self.native.writes), 1)

    def test_crash_after_remote_success_keeps_cipher_and_reconciles_original_id_after_restart(self):
        body = Mutation(**mutation())

        def crash():
            raise SimulatedCrash()
        self.native.after_write = crash
        with self.assertRaises(SimulatedCrash):
            self.reset(body=body)
        restarted = self.fresh_service()
        self.assertEqual(restarted._command(body.operation_id)["state"], "processing")
        self.assertIsNotNone(self.rows(reset_secrets)[0]["secret_enc"])
        with self.assertRaises(HTTPException):
            restarted.reveal(self.actor, body.operation_id)
        self.native.offline = True
        self.assertEqual(restarted.reconcile(body.operation_id, self.actor).status, "unknown")
        with self.assertRaises(HTTPException):
            restarted.reveal(self.actor, body.operation_id)
        self.native.offline = False
        self.native.after_write = None
        operation = restarted.reconcile(body.operation_id, self.actor)
        self.assertEqual(operation.status, "succeeded")
        self.assertEqual(operation.operation_id, body.operation_id)
        self.assertEqual(restarted.reveal(self.actor, body.operation_id).temporary_password, TEMPORARY)
        self.assertEqual(len(self.native.writes), 1)
        self.password_factory.assert_called_once()
        restarted.password_factory.assert_not_called()

    def test_schema_initialization_is_additive_idempotent_and_has_no_role_assignment(self):
        request, _ = self.create()
        _, reset = self.reset()
        before_commands = self.rows(commands)
        before_secrets = self.rows(reset_secrets)
        before_approvals = self.rows(approvals)
        before_audit = self.rows(audit)
        added = ("submission_id", "submission_started_at", "result_submission_id", "result_origin")
        with self.engine.begin() as cn:
            for column in added:
                cn.execute(text(f"ALTER TABLE directory_commands DROP COLUMN {column}"))
            for statement in (
                "CREATE TABLE roles (id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, "
                "role_key TEXT UNIQUE NOT NULL, role_name TEXT, description TEXT, is_builtin BOOLEAN)",
                "CREATE TABLE permissions (perm_key TEXT PRIMARY KEY, perm_name TEXT, category TEXT, sort_order INTEGER)",
                "CREATE TABLE role_permissions (role_id INTEGER REFERENCES roles(id), "
                "perm_key TEXT REFERENCES permissions(perm_key), PRIMARY KEY(role_id,perm_key))",
                "CREATE TABLE user_roles (user_id TEXT, role_id INTEGER REFERENCES roles(id))",
                "CREATE TABLE entra_group_role_maps (entra_group_id TEXT, role_id INTEGER REFERENCES roles(id))",
                "INSERT INTO roles(role_key,role_name,is_builtin) VALUES ('admin','Existing admin',TRUE)",
                "INSERT INTO user_roles VALUES ('existing-user',1)",
                "INSERT INTO entra_group_role_maps VALUES ('existing-group',1)",
            ):
                cn.execute(text(statement))
        ensure_directory_schema(self.engine)
        ensure_directory_schema(self.engine)
        self.assertEqual(
            [{key: value for key, value in row.items() if key not in added} for row in self.rows(commands)],
            [{key: value for key, value in row.items() if key not in added} for row in before_commands],
        )
        self.assertTrue(all(row[column] is None for row in self.rows(commands) for column in added))
        self.assertEqual(self.rows(reset_secrets), before_secrets)
        self.assertEqual(self.rows(approvals), before_approvals)
        self.assertEqual(self.rows(audit), before_audit)
        self.assertEqual(self.service.operation(self.actor, reset.operation_id).status, "succeeded")
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, reset.operation_id)
        with self.assertRaises(HTTPException):
            self.reset(body=reset)
        current, current_body = self.reset()
        self.assertEqual(current.operation.status, "succeeded")
        self.assertIsNotNone(self.service._command(current_body.operation_id)["submission_id"])
        self.assertEqual(self.service.approval(self.actor, request.id).status, "pending")
        with self.engine.connect() as cn:
            self.assertEqual(cn.execute(text("SELECT COUNT(*) FROM roles WHERE role_key='directory_operator'")).scalar(), 1)
            self.assertEqual(cn.execute(text("SELECT COUNT(*) FROM role_permissions WHERE role_id=1")).scalar(), 0)
            self.assertEqual(cn.execute(text("SELECT COUNT(*) FROM user_roles")).scalar(), 1)
            self.assertEqual(cn.execute(text("SELECT COUNT(*) FROM entra_group_role_maps")).scalar(), 1)


class DirectoryV2RouteTests(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.app = FastAPI()
        self.app.add_middleware(routes.DirectorySecurityMiddleware)
        self.app.include_router(routes.router)
        self.app.dependency_overrides[routes.require_directory_actor] = lambda: self.actor
        self.app.dependency_overrides[routes.get_service] = lambda: self.service
        self.app.dependency_overrides[routes.get_history_service] = lambda: self.service
        self.app.dependency_overrides[routes.get_client] = lambda: self.native
        for replacement in (patch.object(routes, "settings", self.cfg),
                            patch.object(routes, "configuration_errors", return_value=[]),
                            patch.object(routes, "get_client", return_value=self.native)):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.browser = TestClient(self.app, headers={"Origin": ORIGIN})
        self.addCleanup(self.browser.close)

    def test_public_access_and_self_shapes_have_no_private_configuration_or_attributes(self):
        self.actor = actor(operator=False, admin=False)
        response = self.browser.get("/api/directory/access")
        self.assertEqual(response.json(), {"enabled": True, "can_self_service": True,
                                          "is_operator": False, "can_approve": False})
        response = self.browser.get("/api/directory/self")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"id", "dn", "account_name", "display_name",
                                               "user_principal_name", "version", "domain_controller"})
        self.assertNotIn(SID, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        for path in ("/users", f"/users/{TARGET}", "/operations"):
            self.assertEqual(self.browser.get("/api/directory" + path).status_code, 403)

    def test_public_self_password_never_forwards_confirmation_or_browser_target(self):
        self.actor = actor(operator=False, admin=False)
        body = mutation(current_password=OLD_PASSWORD, new_password=NEW_PASSWORD,
                        new_password_confirmation=NEW_PASSWORD)
        response = self.browser.post("/api/directory/self/password", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["action"], "password_change")
        self.assertNotIn(OLD_PASSWORD, response.text)
        self.assertNotIn(NEW_PASSWORD, response.text)
        self.assertNotIn("new_password_confirmation", self.native.writes[-1][3])
        self.assertEqual(self.native.writes[-1][1], f"/users/{OWN}/password/change")
        for field in ("subject_sid", "user_id", "actor_id", "submission_id", "result_submission_id", "result_origin"):
            invalid = self.browser.post("/api/directory/self/password", json={**body, field: TARGET})
            self.assertEqual(invalid.status_code, 422)
            self.assertNotIn(NEW_PASSWORD, invalid.text)

    def test_private_receipts_are_absent_from_public_schema_and_nested_http_results(self):
        private = ("submission_id", "result_submission_id", "result_origin", "submission_started_at")
        public_schema = canonical_json(self.app.openapi())
        for field in private:
            self.assertNotIn(field, public_schema)
        reset = mutation()
        response = self.browser.post(f"/api/directory/users/{TARGET}/password", json=reset)
        self.assertEqual(response.status_code, 200, response.text)
        request, _ = self.create()
        review = self.review(request)
        self.service.approve(self.actor, request.id, review.review_token)
        responses = [
            response,
            self.browser.get(f"/api/directory/operations/{reset['operation_id']}"),
            self.browser.get("/api/directory/operations"),
            self.browser.get(f"/api/directory/approvals/{request.id}"),
            self.browser.get("/api/directory/approvals"),
        ]
        for item in responses:
            self.assertEqual(item.status_code, 200, item.text)
            for field in private:
                self.assertNotIn(field, item.text)
            for row in self.rows(commands):
                self.assertNotIn(row["submission_id"], item.text)

    def test_all_new_mutations_require_same_origin_and_explicit_validated_bodies(self):
        for path, body in (
            ("/self/password", mutation(current_password=OLD_PASSWORD, new_password=NEW_PASSWORD,
                                        new_password_confirmation=NEW_PASSWORD)),
            (f"/users/{TARGET}/approvals", proposal().model_dump(mode="json")),
            (f"/approvals/{TARGET}/review", {}),
            (f"/approvals/{TARGET}/approve", {"review_token": "x" * 43, "confirmed": True}),
            (f"/operations/{TARGET}/password/reveal", {"confirmed": True}),
        ):
            with self.subTest(path=path):
                response = self.browser.post("/api/directory" + path, json=body,
                                             headers={"Origin": "https://untrusted.example.test"})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertFalse(self.native.requests)
        self.assertFalse(self.rows(commands))

    def test_public_generated_reset_wrapper_and_one_time_reveal_shape(self):
        body = mutation()
        response = self.browser.post(f"/api/directory/users/{TARGET}/password", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(response.json()), {"operation", "password_reveal_available", "reveal_expires_at"})
        self.assertNotIn(TEMPORARY, response.text)
        path = f"/api/directory/operations/{body['operation_id']}/password/reveal"
        response = self.browser.post(path, json={"confirmed": True})
        self.assertEqual(response.json(), {"operation_id": body["operation_id"], "temporary_password": TEMPORARY})
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["pragma"], "no-cache")
        again = self.browser.post(path, json={"confirmed": True})
        self.assertEqual(again.status_code, 409)
        self.assertNotIn(TEMPORARY, again.text)

    def test_public_approval_flow_self_approval_and_forbidden_context_injection(self):
        body = proposal().model_dump(mode="json")
        path = f"/api/directory/users/{TARGET}/approvals"
        invalid = self.browser.post(path, json={**body, "approval_context": {"approver_id": LOCAL}})
        self.assertEqual(invalid.status_code, 422)
        request = self.browser.post(path, json=body)
        self.assertEqual(request.status_code, 200, request.text)
        request_id = request.json()["id"]
        review = self.browser.post(f"/api/directory/approvals/{request_id}/review", json={})
        self.assertEqual(set(review.json()), {"request", "preview", "can_approve", "review_token", "review_expires_at"})
        approve = f"/api/directory/approvals/{request_id}/approve"
        value = {"review_token": review.json()["review_token"], "confirmed": True}
        for field in ("changes", "expected_version", "approval_context", "actor_id"):
            response = self.browser.post(approve, json={**value, field: TEMPORARY})
            self.assertEqual(response.status_code, 422)
            self.assertNotIn(TEMPORARY, response.text)
        response = self.browser.post(approve, json=value)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "succeeded")
        self.assertEqual(response.json()["approved_by"], LOCAL)
        self.assertEqual(len(self.native.writes), 1)

    def test_admin_without_operator_can_only_use_approval_scoped_user_access(self):
        request, _ = self.create()
        self.actor = actor(operator=False, oid=OTHER, local=OTHER)
        self.assertEqual(self.browser.get(f"/api/directory/users/{TARGET}").status_code, 403)
        self.assertEqual(self.browser.get("/api/directory/status").status_code, 200)
        response = self.browser.post(f"/api/directory/approvals/{request.id}/review", json={})
        self.assertEqual(response.status_code, 200)

    def test_disabled_and_missing_independent_key_fail_closed(self):
        self.cfg.directory_admin_enabled = False
        self.assertFalse(self.browser.get("/api/directory/access").json()["enabled"])
        self.assertEqual(self.browser.post(f"/api/directory/users/{TARGET}/password", json=mutation()).status_code, 503)
        self.assertFalse(self.native.writes)
        with self.assertRaises(HTTPException):
            DirectoryService(self.engine, config(directory_secret_key=""), native=self.native, graph=self.graph)

    def test_disabled_real_history_factory_preserves_reads_and_blocks_all_posts(self):
        request, _ = self.create()
        reset, _ = self.reset()
        self.cfg.directory_admin_enabled = False
        self.app.dependency_overrides = {routes.require_directory_actor: lambda: self.actor}
        routes.get_service.cache_clear()
        routes.get_history_service.cache_clear()
        self.addCleanup(routes.get_service.cache_clear)
        self.addCleanup(routes.get_history_service.cache_clear)
        before = [self.rows(table) for table in (commands, approvals, reset_secrets, audit)]
        with patch.object(routes, "engine", self.engine), patch.object(routes, "_startup_failed", True), \
                patch("app.directory.service.DirectoryClient", side_effect=AssertionError("Native constructor")), \
                patch("app.directory.service.GraphIdentity", side_effect=AssertionError("Graph constructor")):
            for path in ("/approvals", f"/approvals/{request.id}", "/operations",
                         f"/operations/{reset.operation.operation_id}"):
                response = self.browser.get("/api/directory" + path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertNotIn(TEMPORARY, response.text)
            for path, body in (
                (f"/approvals/{request.id}/review", {}),
                (f"/approvals/{request.id}/reject", {}),
                (f"/approvals/{request.id}/cancel", {}),
                (f"/approvals/{request.id}/approve", {"review_token": "A" * 43, "confirmed": True}),
                (f"/operations/{reset.operation.operation_id}/password/reveal", {"confirmed": True}),
                (f"/users/{TARGET}/password", mutation()),
                (f"/users/{TARGET}/attributes", proposal().model_dump(mode="json", exclude={"reason"})),
                (f"/users/{TARGET}/approvals", proposal().model_dump(mode="json")),
                (f"/users/{TARGET}/rename", mutation(new_name="Fixture")),
                ("/self/password", mutation(current_password=OLD_PASSWORD, new_password=NEW_PASSWORD,
                                            new_password_confirmation=NEW_PASSWORD)),
            ):
                response = self.browser.post("/api/directory" + path, json=body)
                self.assertEqual(response.status_code, 503, path + ": " + response.text)
                self.assertEqual(response.headers["cache-control"], "no-store")
            for path in ("/self", "/users", f"/users/{TARGET}", f"/self/operations/{uuid4()}"):
                self.assertEqual(self.browser.get("/api/directory" + path).status_code, 503)
        self.assertEqual(before, [self.rows(table) for table in (commands, approvals, reset_secrets, audit)])

    def test_disabled_history_router_still_enforces_operator_and_approval_scope(self):
        request, _ = self.create()
        self.cfg.directory_admin_enabled = False
        self.actor = actor(operator=False, oid=OTHER, local=OTHER)
        self.assertEqual(self.browser.get(f"/api/directory/approvals/{request.id}").status_code, 200)
        self.assertEqual(self.browser.get("/api/directory/operations").status_code, 403)
        self.actor = actor(admin=False, oid=OTHER, local=OTHER)
        self.assertEqual(self.browser.get("/api/directory/approvals").json()["items"], [])
        self.assertEqual(self.browser.get(f"/api/directory/approvals/{request.id}").status_code, 403)
        self.actor = actor(operator=False, admin=False)
        self.assertEqual(self.browser.get("/api/directory/approvals").status_code, 403)

    def test_status_does_not_advertise_old_native_as_ready(self):
        self.native.protocol = 1
        with patch.object(routes, "configuration_errors", return_value=[]), \
                patch.object(routes, "get_client", return_value=self.native):
            response = self.browser.get("/api/directory/status")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["available"])
        self.assertEqual(response.json()["protocol_version"], 1)


class DirectoryLifecycleTests(unittest.TestCase):
    def tearDown(self):
        routes.get_service.cache_clear()
        routes.get_history_service.cache_clear()

    def test_disabled_startup_never_creates_schema_or_reads_native(self):
        with patch.object(routes, "settings", config(directory_admin_enabled=False)), \
                patch.object(routes, "_startup_failed", False), \
                patch.object(routes, "ensure_directory_schema") as initialize:
            self.assertIsNone(asyncio.run(routes.start_directory()))
            initialize.assert_not_called()

    def test_disabled_history_without_schema_fails_explicitly_without_initialization(self):
        isolated = create_engine("sqlite+pysqlite:///:memory:")
        self.addCleanup(isolated.dispose)
        with patch.object(routes, "engine", isolated), \
                patch.object(routes, "settings", config(directory_admin_enabled=False)), \
                patch.object(routes, "ensure_directory_schema") as initialize, \
                self.assertLogs("mountain.directory", level="ERROR") as logs:
            with self.assertRaises(HTTPException) as missing:
                routes.get_history_service()
            self.assertEqual(missing.exception.status_code, 503)
            initialize.assert_not_called()
            with isolated.connect() as cn:
                self.assertEqual(cn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).all(), [])
        self.assertNotIn(TEMPORARY, " ".join(logs.output))

    def test_disabled_history_requires_independent_key_even_without_native_configuration(self):
        with patch.object(routes, "settings", config(directory_admin_enabled=False, directory_secret_key="")), \
                patch.object(routes, "engine") as database:
            with self.assertRaises(HTTPException) as missing:
                routes.get_history_service()
            self.assertEqual(missing.exception.status_code, 503)
            database.connect.assert_not_called()

    def test_missing_key_is_logged_by_field_only_and_fails_closed(self):
        with patch.object(routes, "settings", config(directory_secret_key="")), \
                patch.object(routes, "_startup_failed", False), \
                patch.object(routes, "configuration_errors", return_value=[]), \
                patch.object(routes, "ensure_directory_schema") as initialize, \
                self.assertLogs("mountain.directory", level="ERROR") as logs:
            self.assertIsNone(asyncio.run(routes.start_directory()))
            self.assertTrue(routes._startup_failed)
            initialize.assert_not_called()
            with self.assertRaises(HTTPException):
                routes.get_service()
        self.assertIn("DIRECTORY_SECRET_KEY", " ".join(logs.output))

    def test_directory_schema_failure_does_not_fail_entire_application_startup(self):
        with patch.object(routes, "settings", config()), patch.object(routes, "_startup_failed", False), \
                patch.object(routes, "configuration_errors", return_value=[]), \
                patch.object(routes, "ensure_directory_schema", side_effect=SQLAlchemyError(TEMPORARY)), \
                self.assertLogs("mountain.directory", level="ERROR") as logs:
            self.assertIsNone(asyncio.run(routes.start_directory()))
            self.assertTrue(routes._startup_failed)
            with self.assertRaises(HTTPException) as error:
                routes.get_service()
            self.assertEqual(error.exception.status_code, 503)
        self.assertNotIn(TEMPORARY, " ".join(logs.output))

    def test_additive_postgresql_ddl_has_durable_constraints_and_encrypted_binary_fields(self):
        ddl = "\n".join(str(CreateTable(table).compile(dialect=postgresql.dialect()))
                        for table in metadata.sorted_tables)
        self.assertEqual(len(metadata.tables), 5)
        self.assertIn("proposal_enc BYTEA NOT NULL", ddl)
        self.assertIn("secret_enc BYTEA", ddl)
        self.assertIn("TIMESTAMP WITH TIME ZONE", ddl)
        self.assertIn("directory_command_state", ddl)
        self.assertIn("directory_approval_status", ddl)
        self.assertNotIn("DROP ", ddl)
        self.assertNotIn("current_password", ddl)
        self.assertNotIn("new_password", ddl)


class KeyAndIdentityTests(unittest.TestCase):
    def test_keys_are_independent_and_ciphertext_is_record_purpose_bound(self):
        cfg = config()
        self.assertEqual(workflow_configuration_errors(cfg), [])
        cfg.brew_secret_key = cfg.directory_secret_key
        self.assertTrue(workflow_configuration_errors(cfg))
        secrets = DirectorySecrets(cfg.directory_secret_key)
        value = secrets.encrypt("proposal", TARGET, {"value": "fixture"})
        for purpose, record in (("reset", TARGET), ("proposal", OWN)):
            with self.subTest(purpose=purpose), self.assertRaises(InvalidToken):
                secrets.decrypt(purpose, record, value)
        self.assertEqual(secrets.decrypt("proposal", TARGET, value), {"value": "fixture"})
        for key in ("", "invalid", base64.urlsafe_b64encode(bytes(32)).decode()):
            with self.subTest(key=bool(key)), self.assertRaises(ValueError):
                DirectorySecrets(key)

    def test_bounds_and_generated_password_strength(self):
        for field, value in (("directory_approval_ttl_seconds", 0), ("directory_review_ttl_seconds", 301),
                             ("directory_password_reveal_ttl_seconds", 901)):
            self.assertTrue(workflow_configuration_errors(config(**{field: value})))
        passwords = {generate_password() for _ in range(100)}
        self.assertEqual(len(passwords), 100)
        for password in passwords:
            self.assertEqual(len(password), 32)
            self.assertTrue(any(char.isupper() for char in password))
            self.assertTrue(any(char.islower() for char in password))
            self.assertTrue(any(char.isdigit() for char in password))
            self.assertTrue(any(not char.isalnum() for char in password))

    def test_graph_binding_uses_only_verified_oid_and_existing_app_credentials(self):
        cfg = config()
        profile = {"id": OID, "accountEnabled": True, "onPremisesSyncEnabled": True,
                   "onPremisesSecurityIdentifier": SID}
        identity = GraphIdentity(cfg)
        with patch.object(identity._gateway, "_request", return_value=profile) as request:
            self.assertEqual(identity.sid(actor()), SID)
            self.assertEqual(request.call_args.args[:2], ("GET", "users/" + OID))
        self.assertEqual(identity._gateway.cfg.brew_graph_client_id, cfg.entra_api_client_id)
        self.assertEqual(identity._gateway.cfg.brew_graph_client_secret, cfg.entra_api_client_secret.get_secret_value())
        self.assertFalse(identity._gateway._trust_env)
        for invalid in (None, {**profile, "id": OTHER}, {**profile, "accountEnabled": False},
                        {**profile, "onPremisesSyncEnabled": False},
                        {**profile, "onPremisesSecurityIdentifier": None},
                        {**profile, "onPremisesSecurityIdentifier": "person@example.test"}):
            with self.subTest(invalid=invalid is None), patch.object(identity._gateway, "_request", return_value=invalid):
                with self.assertRaises(HTTPException):
                    identity.sid(actor())
        with patch.object(identity._gateway, "_request") as request, self.assertRaises(HTTPException):
            identity.sid(actor(tenant=OTHER))
        request.assert_not_called()

    def test_server_secretstr_is_unwrapped_only_for_the_server_token_exchange(self):
        cfg = config()
        secret = cfg.entra_api_client_secret.get_secret_value()
        self.assertNotIn(secret, repr(cfg))
        native_client = httpx.Client
        paths = []

        def handler(request):
            paths.append(request.url.path)
            if request.url.path.endswith("/token"):
                self.assertEqual(parse_qs(request.content.decode())["client_secret"], [secret])
                return httpx.Response(200, json={"access_token": "synthetic-token", "expires_in": 3600})
            return httpx.Response(200, json={"id": OID, "accountEnabled": True, "onPremisesSyncEnabled": True,
                                             "onPremisesSecurityIdentifier": SID})

        def factory(**kwargs):
            self.assertFalse(kwargs["trust_env"])
            return native_client(**kwargs, transport=httpx.MockTransport(handler))

        with patch("app.brew.gateway.httpx.Client", side_effect=factory):
            self.assertEqual(GraphIdentity(cfg).sid(actor()), SID)
        self.assertEqual(paths, [f"/{TENANT}/oauth2/v2.0/token", f"/v1.0/users/{OID}"])

    def test_sid_is_canonical_bounded_domain_account_sid(self):
        self.assertEqual(canonical_sid(SID), SID)
        for value in (" " + SID, SID.lower(), "S-1-5-32-544", "S-1-5-21-1-2-3-4294967296",
                      "S-1-5-21-01-2-3-4", SID + "/anything"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                canonical_sid(value)

    def test_role_metadata_is_additive_unassigned_and_idempotent(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with engine.begin() as cn:
            cn.execute(text("CREATE TABLE roles(id INTEGER PRIMARY KEY,role_key TEXT UNIQUE,role_name TEXT,description TEXT,is_builtin BOOLEAN)"))
            cn.execute(text("CREATE TABLE permissions(perm_key TEXT PRIMARY KEY,perm_name TEXT,category TEXT,sort_order INTEGER)"))
            cn.execute(text("CREATE TABLE role_permissions(role_id INTEGER,perm_key TEXT,PRIMARY KEY(role_id,perm_key))"))
            cn.execute(text("INSERT INTO roles VALUES (1,'admin','Admin','Existing',TRUE)"))
            ensure_directory_role(cn)
            ensure_directory_role(cn)
            self.assertEqual(cn.execute(text("SELECT count(*) FROM roles WHERE role_key='directory_operator'")).scalar(), 1)
            self.assertEqual(cn.execute(text("SELECT count(*) FROM role_permissions WHERE role_id=1")).scalar(), 0)
            self.assertEqual(cn.execute(text("SELECT count(*) FROM role_permissions")).scalar(), 2)
