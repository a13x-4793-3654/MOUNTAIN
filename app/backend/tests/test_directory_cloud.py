from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from app.auth import CurrentUser
from app.directory import routes
from app.directory.cloud import (
    CloudRecoveryRequest, CloudRecoveryService, DelegatedRecoveryGateway,
    WriteFailure, operation_location,
)
from app.directory.identity import DirectoryActor
from app.directory.schema import cloud_recovery, metadata
from app.directory.schemas import UserDetail
from app.directory.security import DirectorySecrets
from app.directory.service import DirectoryService
from test_directory import config

TENANT = "11111111-1111-4111-8111-111111111111"
ACTOR = "22222222-2222-4222-8222-222222222222"
TARGET = "33333333-3333-4333-8333-333333333333"
CLOUD = "44444444-4444-4444-8444-444444444444"
GROUP = "55555555-5555-4555-8555-555555555555"
REMOTE = "66666666-6666-4666-8666-666666666666"
SID = "S-1-5-21-1-2-3-1001"
VERSION = "dv1.c3ludGhldGljLXNuYXBzaG90." + "A" * 43
LOCATION = f"https://graph.microsoft.com/v1.0/users/{CLOUD}/authentication/operations/{REMOTE}?aadgdc=TEST"


class CloudRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 19, tzinfo=timezone.utc)
        self.cfg = config(
            entra_api_client_id=ACTOR, entra_api_client_secret="fixture-only-secret",
            directory_cloud_recovery_enabled=True, directory_cloud_writeback_confirmed=True,
            directory_cloud_target_group_id=GROUP,
        )
        self.actor = DirectoryActor(CurrentUser(
            ACTOR, "Operator", "operator@example.test", None, 0, False, ["directory_operator"],
        ), TENANT, ACTOR)
        self.user = UserDetail(
            id=TARGET, dn="CN=Test,DC=example,DC=test", account_name="test",
            display_name="Test", user_principal_name="ad-name@example.test", version=VERSION,
            attributes=[dict(name="objectSid", syntax="sid", single_valued=True,
                             writable=False, values=[SID], value_state="present")],
        )
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                                    poolclass=StaticPool)
        metadata.create_all(self.engine)
        self.events = []
        self.directory = SimpleNamespace(
            engine=self.engine, secrets=DirectorySecrets(self.cfg.directory_secret_key), clock=lambda: self.now,
            enabled=lambda: None, detail=Mock(return_value=self.user),
            _audit=lambda cn, operation, event, *args: self.events.append(event),
        )
        self.service = CloudRecoveryService(self.engine, self.cfg, self.directory)
        self.gateway = Mock()
        self.gateway._request.return_value = {"value": [dict(
            id=CLOUD, accountEnabled=True, userType="Member", onPremisesSyncEnabled=True,
            onPremisesSecurityIdentifier=SID,
        )]}
        self.gateway.member.return_value = True
        self.gateway.reset_password.return_value = (LOCATION, 30)
        self.gateway.create_tap.return_value = ("Fixture-TAP+123", self.now + timedelta(minutes=60))
        self.gateway.poll.return_value = {"id": REMOTE, "status": "succeeded"}
        self.body = CloudRecoveryRequest(operation_id=uuid4(), expected_version=VERSION,
                                         confirmed=True, kind="password")

    def tearDown(self):
        self.engine.dispose()

    def test_password_waits_for_the_bound_graph_operation_and_reveals_once(self):
        result = self.service.start(self.actor, TARGET, self.body, self.gateway)
        password = self.gateway.reset_password.call_args.args[1]
        self.assertEqual(result.state, "pending")
        self.assertFalse(result.reveal_available)
        with self.assertRaises(HTTPException) as error:
            self.service.reveal(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(error.exception.status_code, 409)
        self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.gateway.reset_password.assert_called_once()
        self.service.get(self.actor, self.body.operation_id, self.gateway)
        self.gateway.poll.assert_not_called()
        self.now += timedelta(seconds=31)
        result = self.service.get(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(result.state, "succeeded")
        self.assertTrue(result.reveal_available)
        with self.engine.connect() as cn:
            stored = cn.execute(select(cloud_recovery)).mappings().one()
        self.assertNotIn(password, str(dict(stored)))
        revealed = self.service.reveal(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(revealed.value, password)
        self.assertNotIn(password, repr(revealed))
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, self.body.operation_id, self.gateway)

    def test_ambiguous_write_is_never_reissued_and_cannot_be_revealed(self):
        self.gateway.reset_password.side_effect = WriteFailure()
        result = self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.assertEqual(result.state, "unknown")
        self.assertFalse(result.reveal_available)
        self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.gateway.reset_password.assert_called_once()
        with self.assertRaises(HTTPException) as error:
            self.service.start(self.actor, TARGET, self.body.model_copy(
                update={"operation_id": uuid4()}), self.gateway)
        self.assertEqual(error.exception.status_code, 409)
        self.gateway.reset_password.assert_called_once()
        with self.engine.connect() as cn:
            self.assertIsNone(cn.execute(select(cloud_recovery.c.secret_enc)).scalar())

    def test_tap_does_not_require_writeback_or_reset_the_ad_password(self):
        self.cfg.directory_cloud_writeback_confirmed = False
        self.body.kind = "tap"
        result = self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.assertTrue(result.reveal_available)
        self.gateway.reset_password.assert_not_called()
        self.assertEqual(self.service.reveal(self.actor, self.body.operation_id, self.gateway).value,
                         "Fixture-TAP+123")

    def test_missing_writeback_and_stale_ad_snapshot_fail_before_any_cloud_write(self):
        self.cfg.directory_cloud_writeback_confirmed = False
        with self.assertRaises(HTTPException) as error:
            self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.assertEqual(error.exception.status_code, 503)
        self.cfg.directory_cloud_writeback_confirmed = True
        self.user.version = VERSION.replace("c3ludGhldGljLXNuYXBzaG90", "b3RoZXI")
        with self.assertRaises(HTTPException) as error:
            self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.assertEqual(error.exception.status_code, 409)
        self.gateway.reset_password.assert_not_called()

    def test_self_unlinked_disabled_and_out_of_scope_accounts_are_rejected(self):
        profile = self.gateway._request.return_value["value"][0]
        for change in ({"id": ACTOR}, {"accountEnabled": False},
                       {"onPremisesSecurityIdentifier": "S-1-5-21-1-2-3-1002"}):
            with self.subTest(change=change):
                self.gateway._request.return_value = {"value": [{**profile, **change}]}
                with self.assertRaises(HTTPException) as error:
                    self.service.start(self.actor, TARGET, self.body, self.gateway)
                self.assertEqual(error.exception.status_code, 403)
        self.gateway._request.return_value = {"value": [profile]}
        self.gateway.member.return_value = False
        with self.assertRaises(HTTPException):
            self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.gateway.reset_password.assert_not_called()
        self.gateway.create_tap.assert_not_called()

    def test_another_operator_cannot_read_or_reveal_the_record(self):
        self.body.kind = "tap"
        self.service.start(self.actor, TARGET, self.body, self.gateway)
        other = DirectoryActor(CurrentUser(
            TARGET, "Other", "other@example.test", None, 0, False, ["directory_operator"],
        ), TENANT, TARGET)
        for method in (self.service.get, self.service.reveal):
            with self.subTest(method=method.__name__):
                with self.assertRaises(HTTPException) as error:
                    method(other, self.body.operation_id, self.gateway)
                self.assertEqual(error.exception.status_code, 404)

    def test_active_reset_cannot_be_overlapped_and_wrong_remote_id_is_not_success(self):
        self.service.start(self.actor, TARGET, self.body, self.gateway)
        duplicate = self.body.model_copy(update={"operation_id": uuid4()})
        with self.assertRaises(HTTPException) as error:
            self.service.start(self.actor, TARGET, duplicate, self.gateway)
        self.assertEqual(error.exception.status_code, 409)
        self.gateway.reset_password.assert_called_once()
        self.now += timedelta(seconds=31)
        self.gateway.poll.return_value = {"id": str(uuid4()), "status": "succeeded"}
        result = self.service.get(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(result.state, "unknown")
        self.assertFalse(result.reveal_available)

    def test_failed_or_invalid_remote_states_never_disclose_the_generated_password(self):
        self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.now += timedelta(seconds=31)
        self.gateway.poll.return_value = {"id": REMOTE, "status": {"unexpected": "value"}}
        result = self.service.get(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(result.state, "unknown")
        self.assertFalse(result.reveal_available)
        self.now += timedelta(seconds=6)
        self.gateway.poll.return_value = {"id": REMOTE, "status": "failed"}
        result = self.service.get(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(result.state, "failed")
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, self.body.operation_id, self.gateway)

    def test_pending_expiry_clears_the_secret_without_claiming_success(self):
        self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.now += timedelta(seconds=901)
        DirectoryService.sweep(self.directory)
        with self.engine.connect() as cn:
            row = cn.execute(select(cloud_recovery)).mappings().one()
        self.assertIsNone(row["secret_enc"])
        self.assertEqual(row["state"], "expired")
        with self.assertRaises(HTTPException) as error:
            self.service.start(self.actor, TARGET, self.body.model_copy(
                update={"operation_id": uuid4()}), self.gateway)
        self.assertEqual(error.exception.status_code, 409)
        self.gateway.poll.return_value = {"id": REMOTE, "status": "running"}
        result = self.service.get(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(result.state, "expired")
        self.assertFalse(result.reveal_available)
        self.now += timedelta(seconds=6)
        self.gateway.poll.return_value = {"id": REMOTE, "status": "succeeded"}
        result = self.service.get(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(result.state, "succeeded")
        self.assertFalse(result.reveal_available)

    def test_reveal_rechecks_current_target_protection_and_group_membership(self):
        self.body.kind = "tap"
        self.service.start(self.actor, TARGET, self.body, self.gateway)
        self.cfg.directory_cloud_protected_user_ids = CLOUD
        with self.assertRaises(HTTPException) as error:
            self.service.reveal(self.actor, self.body.operation_id, self.gateway)
        self.assertEqual(error.exception.status_code, 403)
        self.cfg.directory_cloud_protected_user_ids = ""
        self.gateway.member.return_value = False
        with self.assertRaises(HTTPException):
            self.service.reveal(self.actor, self.body.operation_id, self.gateway)
        self.gateway.member.return_value = True
        self.assertEqual(self.service.reveal(self.actor, self.body.operation_id, self.gateway).value,
                         "Fixture-TAP+123")

    def test_routes_require_operator_role_not_merely_mountain_admin(self):
        app = FastAPI()
        app.include_router(routes.router)
        admin = DirectoryActor(CurrentUser(
            ACTOR, "Admin", "admin@example.test", None, 0, True, [],
        ), TENANT, ACTOR)
        app.dependency_overrides[routes.require_directory_actor] = lambda: admin
        app.dependency_overrides[routes.get_cloud_service] = lambda: self.service
        app.dependency_overrides[routes.get_cloud_gateway] = lambda: self.gateway
        response = TestClient(app).post(f"/api/directory/users/{TARGET}/cloud-recovery",
                                       json=self.body.model_dump(mode="json"))
        self.assertEqual(response.status_code, 403)
        self.gateway.reset_password.assert_not_called()

    def test_cloud_mode_rejects_the_legacy_ad_reset_endpoint(self):
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[routes.require_directory_actor] = lambda: self.actor
        app.dependency_overrides[routes.get_service] = lambda: self.directory
        with patch.object(routes.settings, "directory_cloud_recovery_enabled", True):
            response = TestClient(app).post(f"/api/directory/users/{TARGET}/password", json={
                "operation_id": str(self.body.operation_id), "expected_version": VERSION,
                "confirmed": True,
            })
        self.assertEqual(response.status_code, 409)
        self.directory.detail.assert_not_called()

    def test_delegate_exchange_uses_the_api_token_and_reset_preserves_location(self):
        gateway = DelegatedRecoveryGateway(self.cfg, SecretStr("fixture-api-token"))
        response = httpx.Response(200, json={"access_token": "fixture-graph-token"},
                                   request=httpx.Request("POST", "https://login.microsoftonline.com"))
        gateway._http = Mock(return_value=response)
        gateway._access_token()
        data = gateway._http.call_args.kwargs["data"]
        self.assertEqual(data["requested_token_use"], "on_behalf_of")
        self.assertEqual(data["assertion"], "fixture-api-token")
        self.assertNotIn("offline_access", data["scope"])
        gateway._http.return_value = httpx.Response(202, headers={
            "Location": LOCATION, "Retry-After": "60",
        })
        self.assertEqual(gateway.reset_password(CLOUD, "Fixture-Password"), (LOCATION, 60))
        self.assertEqual(gateway.cfg.brew_tap_minutes, 60)
        for location in (LOCATION.replace("https:", "http:"),
                         LOCATION.replace("graph.microsoft.com", "example.test"),
                         LOCATION.replace(CLOUD, TARGET)):
            with self.subTest(location=location), self.assertRaises(ValueError):
                operation_location(location, CLOUD)
