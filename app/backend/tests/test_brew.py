"""Run: python -m unittest discover -s tests -p test_brew.py -v

Optional BREW_TEST_DATABASE_URL enables PostgreSQL concurrency tests in a uniquely
named disposable schema. All Microsoft and PBX interactions remain mocked.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import httpx
from cryptography.fernet import InvalidToken
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert, select, text, update
from sqlalchemy.pool import StaticPool

from app.brew import routes
from app.brew.gateway import Gateway, ProviderError
from app.brew.schema import HISTORY_COLUMNS, audit, ensure_brew_schema, metadata, rates, workflows
from app.brew.security import (
    COOKIE_NAME, SECURITY_HEADERS, Secrets, configuration_errors, idv_partner, linked_configuration_errors,
)
from app.brew.service import BrewService, aware, identity_names_match, registered_contacts, utcnow
from app.config import Settings

TENANT = "11111111-1111-4111-8111-111111111111"
APPLICANT = "22222222-2222-4222-8222-222222222222"
APPROVER = "33333333-3333-4333-8333-333333333333"
IDENTITY_GROUP = "44444444-4444-4444-8444-444444444444"
APPROVER_GROUP = "55555555-5555-4555-8555-555555555555"
CLIENT_ID = "66666666-6666-4666-8666-666666666666"
ORIGIN = "https://recovery.example.test"
ACTOR = {"oid": APPROVER, "name": "Recovery Approver", "upn": "approver@example.test"}
PROFILE = {"id": APPLICANT, "displayName": "Test Applicant", "givenName": "Test", "surname": "Applicant",
           "userPrincipalName": "applicant@example.test", "mail": "registered@example.test",
           "otherMails": ["backup@example.test"], "mobilePhone": "+81 90 1234 5678",
           "businessPhones": [], "accountEnabled": True}
TAP = "aB9-+Zx!pass"
IDENTITY = "77777777-7777-4777-8777-777777777777"
LINKED_GROUP = "88888888-8888-4888-8888-888888888888"
LINKED_IDENTITY_GROUP = "99999999-9999-4999-8999-999999999999"
IDENTITY_PROFILE = {"id": IDENTITY, "displayName": "本人確認用", "givenName": "太郎", "surname": "山田",
                    "userPrincipalName": "identity@example.test", "mail": None, "otherMails": [],
                    "mobilePhone": None, "businessPhones": [], "accountEnabled": True}
CALLBACK_KEY = "k" * 43
LINKED_SETTINGS = dict(
    brew_linked_enabled=True, brew_linked_group_id=LINKED_GROUP,
    brew_linked_identity_group_id=LINKED_IDENTITY_GROUP,
    brew_vid_authority="did:web:verifier.example.test",
    brew_vid_callback_url="https://callback.example.test/api/brew/vid/callback",
    brew_vid_callback_key=CALLBACK_KEY,
)


def config(**changes):
    values = dict(brew_enabled=True, auth_mode="entra", entra_tenant_id=TENANT,
                  entra_api_client_id=CLIENT_ID, brew_graph_client_id=CLIENT_ID,
                  brew_graph_client_secret="test-graph-credential-not-live",
                  brew_secret_key=base64.urlsafe_b64encode(bytes(range(32))).decode(),
                  brew_identity_group_id=IDENTITY_GROUP, brew_approver_group_id=APPROVER_GROUP,
                  brew_mail_from="sender@example.test", brew_public_origin=ORIGIN,
                  database_url="sqlite+pysqlite:///:memory:")
    values.update(changes)
    return Settings(_env_file=None, **values)


class FakeGateway:
    def __init__(self):
        self.person = copy.deepcopy(PROFILE)
        self.identity_person = copy.deepcopy(IDENTITY_PROFILE)
        self.member_allowed = True
        self.linked_members = set()
        self.identity_members = {IDENTITY}
        self.linked_target = IDENTITY
        self.otp_calls = []
        self.mail_calls = []
        self.tap_calls = 0
        self.tap_targets = []
        self.member_calls = []
        self.presentation_calls = []
        self.fail_otp = False
        self.fail_mail = False
        self.fail_tap = False
        self.fail_presentation = False
        self.fail_linked_lookup = False

    def profile(self, identity):
        if identity == IDENTITY:
            return copy.deepcopy(self.identity_person)
        return copy.deepcopy(self.person)

    def member(self, oid, group):
        self.member_calls.append((oid, group))
        if group == LINKED_GROUP:
            return oid in self.linked_members
        if group == LINKED_IDENTITY_GROUP:
            return oid in self.identity_members
        return self.member_allowed

    def linked_identity(self, oid):
        if self.fail_linked_lookup:
            raise ProviderError("graph_linked_identity")
        return self.linked_target

    def create_presentation(self, state):
        self.presentation_calls.append(state)
        if self.fail_presentation:
            raise ProviderError("verified_id_request")
        return {"request_id": f"request-{len(self.presentation_calls)}-0000",
                "url": "openid-vc://?request_uri=https://verifiedid.example.test/request",
                "qr_code": "data:image/png;base64,iVBORw0KGgo=",
                "expires_at": utcnow() + timedelta(minutes=5)}

    def otp(self, contact, code, expiry):
        self.otp_calls.append((copy.deepcopy(contact), code, expiry))
        if self.fail_otp:
            raise ProviderError("mock_delivery")

    def mail(self, recipients, subject, body):
        self.mail_calls.append((recipients, subject, body))
        if self.fail_mail:
            raise ProviderError("mock_mail")

    def create_tap(self, oid):
        self.tap_calls += 1
        self.tap_targets.append(oid)
        if self.fail_tap:
            raise ProviderError("graph_tap")
        return TAP, utcnow() + timedelta(minutes=10)


class FlowFixture:
    def setUp(self):
        self.cfg = config()
        self.engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool,
                                    connect_args={"check_same_thread": False})
        metadata.create_all(self.engine)
        self.gateway = FakeGateway()
        self.service = BrewService(self.engine, self.cfg, self.gateway)
        self.ip = "192.0.2.10"

    def tearDown(self):
        self.engine.dispose()

    def start(self):
        result, token = self.service.start(None, self.ip, "applicant@example.test", "Test", "Applicant")
        return result, token

    def pending(self):
        result, token = self.start()
        self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        result = self.service.verify(token, self.ip, self.gateway.otp_calls[-1][1])
        self.assertEqual(result["stage"], "pending")
        return result["request_id"], token

    def row(self, request_id=None):
        with self.engine.begin() as cn:
            stmt = select(workflows)
            if request_id:
                stmt = stmt.where(workflows.c.id == request_id)
            return dict(cn.execute(stmt).mappings().one())

    def change(self, **values):
        with self.engine.begin() as cn:
            cn.execute(update(workflows).values(**values))

    def elapse_send_cooldown(self):
        past = utcnow() - timedelta(seconds=61)
        with self.engine.begin() as cn:
            cn.execute(update(workflows).values(last_sent_at=past))
            cn.execute(update(rates).where(rates.c.key.like("cooldown:send:%")).values(window_start=past))


class FlowTests(FlowFixture, unittest.TestCase):
    def test_approval_queue_prioritizes_oldest_pending_over_recent_history(self):
        request_id, _ = self.pending()
        template = self.row(request_id)
        oldest = utcnow() - timedelta(minutes=10)
        with self.engine.begin() as cn:
            cn.execute(update(workflows).where(workflows.c.id == request_id).values(verified_at=oldest))
            for index in range(105):
                entry = {
                    **template, "id": str(uuid4()), "session_hash": None,
                    "active_account_key": None, "active_target_key": None,
                    "verified_at": oldest + timedelta(seconds=index + 1),
                    "stage": "rejected", "decision_outcome": "rejected",
                }
                cn.execute(insert(workflows).values(**entry))
        items = self.service.approvals()["items"]
        self.assertEqual(len(items), 100)
        self.assertEqual(items[0]["request_id"], request_id)
        self.assertEqual(items[0]["stage"], "pending")
        with self.engine.begin() as cn:
            cn.execute(update(workflows).values(stage="pending", decision_outcome=None))
        self.assertEqual(self.service.approvals()["items"][0]["request_id"], request_id)

    def test_complete_session_bound_flow_and_encrypted_storage(self):
        request_id, token = self.pending()
        before = self.row()
        self.assertNotEqual(before["session_hash"], token)
        self.assertIsNone(before["otp_hash"])
        self.assertNotIn(b"registered@example.test", before["profile_enc"])
        approval = self.service.decision(request_id, "approve", "", ACTOR)
        self.assertEqual(approval["stage"], "approved")
        self.assertNotIn("tap", approval)
        result = self.service.session(token)
        self.assertEqual(result["tap"], TAP)
        self.assertNotIn(TAP.encode(), self.row()["tap_enc"])
        self.assertEqual(self.service.session(request_id), {"stage": "start"})
        self.assertEqual(self.service.session("other-browser-" * 3), {"stage": "start"})
        self.assertNotIn(TAP, json.dumps(self.service.approvals(), default=str))
        self.assertEqual(self.gateway.tap_calls, 1)
        with self.engine.begin() as cn:
            events = [dict(row) for row in cn.execute(select(audit)).mappings()]
        self.assertNotIn(TAP, json.dumps(events, default=str))
        self.assertTrue(any(row["actor_oid"] == APPROVER for row in events))
        for recipients, subject, body in self.gateway.mail_calls:
            self.assertEqual(recipients, ["registered@example.test", "backup@example.test"])
            self.assertEqual(subject, "Brew アカウント復旧の申請状況")
            self.assertIn("アカウント復旧申請", body)
            self.assertNotIn(TAP, body)
            self.assertNotIn(self.gateway.otp_calls[0][1], body)

    def test_mismatch_and_ineligible_do_not_reveal_profile(self):
        for changes, names in (({}, ("Wrong", "Applicant")), ({"accountEnabled": False}, ("Test", "Applicant")),
                               ({"userPrincipalName": "different@example.test"}, ("Test", "Applicant")),
                               ({}, ("", "Applicant")), ({}, ("Test", "")),
                               ({"givenName": None}, ("Test", "Applicant")),
                               ({"givenName": None, "surname": None}, ("", ""))):
            with self.subTest(changes=changes, names=names):
                self.clear_rates()
                self.gateway.person = {**PROFILE, **changes}
                with self.assertRaises(HTTPException) as caught:
                    self.service.start(None, self.ip, "applicant@example.test", *names)
                self.assertEqual(caught.exception.status_code, 400)
                self.assertNotIn("registered", caught.exception.detail)
        self.gateway.person = copy.deepcopy(PROFILE)
        self.gateway.member_allowed = False
        with self.assertRaises(HTTPException):
            self.start()
        with self.engine.begin() as cn:
            self.assertEqual(cn.execute(select(workflows)).all(), [])

    def clear_rates(self):
        with self.engine.begin() as cn:
            cn.execute(rates.delete())

    def test_unregistered_name_part_can_be_left_blank(self):
        # AD keeps a space for an unused name part; Entra returns null or whitespace.
        for registered in (None, "", " ", "\u3000"):
            for entered in ("", " ", "\u3000"):
                with self.subTest(registered=registered, entered=entered):
                    self.clear_rates()
                    self.gateway.person = {**PROFILE, "givenName": registered}
                    result, token = self.service.start(None, self.ip, "applicant@example.test", entered, " Applicant ")
                    self.assertEqual(result["stage"], "contact")
                    self.service.reset(token, self.ip)
        self.gateway.person = copy.deepcopy(PROFILE)

    def test_contacts_come_only_from_registered_registry(self):
        result, token = self.start()
        self.assertTrue(all(item["kind"] == "email" for item in result["contacts"]))
        self.assertNotIn("registered@example.test", json.dumps(result, default=str))
        with self.assertRaises(HTTPException) as caught:
            self.service.send_code(token, self.ip, "attacker@example.test")
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(self.gateway.otp_calls, [])
        self.service.send_code(token, self.ip, result["contacts"][1]["id"])
        self.assertEqual(self.gateway.otp_calls[0][0]["value"], "backup@example.test")
        self.assertIsNotNone(self.row()["otp_hash"])
        self.assertNotIn(self.gateway.otp_calls[0][1], self.row()["otp_hash"])

    def test_start_excludes_upn_email_from_both_mail_fields(self):
        self.gateway.person["mail"] = " Applicant@Example.Test "
        self.gateway.person["otherMails"] = ["APPLICANT@EXAMPLE.TEST", "backup@example.test"]
        result, token = self.start()
        self.assertEqual([item["label"] for item in result["contacts"]], ["b***@example.test"])
        self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        self.assertEqual(self.gateway.otp_calls[0][0]["value"], "backup@example.test")

    def test_upn_email_only_does_not_create_recovery_session(self):
        self.gateway.person.update(mail=PROFILE["userPrincipalName"],
                                   otherMails=[" APPLICANT@EXAMPLE.TEST "])
        with self.assertRaises(HTTPException) as caught:
            self.start()
        self.assertEqual(caught.exception.status_code, 400)
        with self.engine.begin() as cn:
            self.assertEqual(cn.execute(select(workflows)).all(), [])

    def test_legacy_upn_email_and_issued_code_are_invalidated_without_resetting_limits(self):
        result, token = self.start()
        profile = self.service.secrets.decrypt(self.row()["profile_enc"])
        hidden = {"id": "legacy-upn-contact", "kind": "email", "label": "a***@example.test",
                  "value": " APPLICANT@EXAMPLE.TEST "}
        profile["contacts"].insert(0, hidden)
        self.change(profile_enc=self.service.secrets.encrypt(profile), stage="verify",
                    contact_id=hidden["id"], otp_attempts=2, send_count=1,
                    last_sent_at=utcnow() - timedelta(seconds=61),
                    otp_hash=self.service.secrets.digest("otp", self.row()["id"] + ":123456"),
                    otp_expires_at=utcnow() + timedelta(minutes=5))
        restarted = BrewService(self.engine, self.cfg, self.gateway)
        refreshed = restarted.session(token)
        self.assertEqual(refreshed["stage"], "contact")
        self.assertEqual(refreshed["contacts"], result["contacts"])
        self.assertIn("UPN", refreshed["reason"])
        self.assertNotIn("contact_label", refreshed)
        self.assertNotIn("otp_expires_at", refreshed)
        self.assertIsNone(self.row()["otp_hash"])
        self.assertEqual(self.row()["send_count"], 1)
        self.assertEqual(self.row()["otp_attempts"], 2)
        self.assertEqual(restarted.verify(token, self.ip, "123456")["stage"], "contact")
        with self.assertRaises(HTTPException) as caught:
            restarted.send_code(token, self.ip, hidden["id"])
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(self.gateway.otp_calls, [])
        restarted.send_code(token, self.ip, result["contacts"][0]["id"])
        self.assertEqual(self.row()["send_count"], 2)
        self.assertEqual(self.gateway.otp_calls[0][0]["value"], "registered@example.test")
        with self.engine.begin() as cn:
            events = cn.execute(select(audit).where(audit.c.event == "contact_policy_updated")).all()
        self.assertEqual(len(events), 1)

    def test_legacy_policy_update_preserves_allowed_contact_code_and_ids(self):
        result, token = self.start()
        self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        before = self.row()
        profile = self.service.secrets.decrypt(before["profile_enc"])
        profile["contacts"].append({"id": "legacy-upn-contact", "kind": "email",
                                    "label": "a***@example.test", "value": PROFILE["userPrincipalName"]})
        self.change(profile_enc=self.service.secrets.encrypt(profile))
        refreshed = self.service.session(token)
        self.assertEqual(refreshed["stage"], "verify")
        self.assertEqual(refreshed["contacts"], result["contacts"])
        self.assertEqual(self.row()["otp_hash"], before["otp_hash"])
        self.assertEqual(self.service.verify(token, self.ip, self.gateway.otp_calls[0][1])["stage"], "pending")

    def test_five_incorrect_attempts_lock_only_workflow(self):
        result, token = self.start()
        self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        correct = self.gateway.otp_calls[0][1]
        wrong = "000000" if correct != "000000" else "000001"
        for _ in range(4):
            with self.assertRaises(HTTPException):
                self.service.verify(token, self.ip, wrong)
        result = self.service.verify(token, self.ip, wrong)
        self.assertEqual(result["stage"], "locked")
        self.assertIn("この復旧申請をロックしました", result["reason"])
        self.assertNotIn("request_id", result)
        self.assertEqual(self.row()["otp_attempts"], 5)
        self.assertIsNone(self.row()["profile_enc"])
        self.assertIsNone(self.row()["otp_hash"])
        self.assertEqual(self.service.verify(token, self.ip, correct)["stage"], "locked")
        self.assertEqual(self.gateway.tap_calls, 0)
        self.assertTrue(self.gateway.person["accountEnabled"])

    def test_resend_wait_limit_and_attempts_never_reset(self):
        result, token = self.start()
        contact = result["contacts"][0]["id"]
        self.service.send_code(token, self.ip, contact)
        code = self.gateway.otp_calls[0][1]
        with self.assertRaises(HTTPException):
            self.service.verify(token, self.ip, "000000" if code != "000000" else "000001")
        with self.assertRaises(HTTPException) as caught:
            self.service.send_code(token, self.ip, contact)
        self.assertEqual(caught.exception.status_code, 429)
        for _ in range(2):
            self.elapse_send_cooldown()
            self.service.send_code(token, self.ip, contact)
        self.assertEqual(self.row()["send_count"], 3)
        self.assertEqual(self.row()["otp_attempts"], 1)
        self.elapse_send_cooldown()
        with self.assertRaises(HTTPException):
            self.service.send_code(token, self.ip, contact)
        self.assertEqual(len(self.gateway.otp_calls), 3)

    def test_resend_invalidates_previous_code(self):
        result, token = self.start()
        with patch("app.brew.service.secrets.randbelow", side_effect=[123456, 654321]):
            self.service.send_code(token, self.ip, result["contacts"][0]["id"])
            self.elapse_send_cooldown()
            self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        with self.assertRaises(HTTPException):
            self.service.verify(token, self.ip, "123456")
        self.assertEqual(self.service.verify(token, self.ip, "654321")["stage"], "pending")

    def test_delivery_failure_is_counted_and_invalidates_code(self):
        result, token = self.start()
        self.gateway.fail_otp = True
        with self.assertLogs("mountain.brew", level="WARNING") as logged:
            with self.assertRaises(HTTPException) as caught:
                self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(self.row()["send_count"], 1)
        self.assertIsNone(self.row()["otp_hash"])
        self.assertNotIn(self.gateway.otp_calls[0][1], str(logged.output))
        self.assertNotIn("registered@example.test", str(logged.output))

    def test_send_reservation_survives_unexpected_delivery_interruption(self):
        result, token = self.start()
        with patch.object(self.gateway, "otp", side_effect=RuntimeError("simulated process interruption")):
            with self.assertRaises(RuntimeError):
                self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        self.assertEqual(self.row()["send_count"], 1)
        self.service.reset(token, self.ip)
        result, token = self.start()
        with self.assertRaises(HTTPException) as caught:
            self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(self.gateway.otp_calls, [])

    def test_expired_otp_cannot_verify(self):
        result, token = self.start()
        self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        self.change(otp_expires_at=utcnow() - timedelta(seconds=1))
        with self.assertRaises(HTTPException):
            self.service.verify(token, self.ip, self.gateway.otp_calls[0][1])
        self.service.sweep()
        self.assertIsNone(self.row()["otp_hash"])

    def test_session_expiry_scrubs_without_client_polling(self):
        self.start()
        self.change(expires_at=utcnow() - timedelta(seconds=1))
        self.service.sweep()
        self.assertEqual(self.row()["stage"], "expired")
        self.assertIsNone(self.row()["profile_enc"])
        self.assertIsNone(self.row()["subject_enc"])
        self.assertIsNone(self.row()["active_target_key"])

    def test_tap_expiry_and_hard_workflow_expiry_scrub(self):
        request_id, token = self.pending()
        self.service.decision(request_id, "approve", "", ACTOR)
        self.change(tap_expires_at=utcnow() - timedelta(seconds=1), guard_until=utcnow() - timedelta(seconds=1))
        result = self.service.session(token)
        self.assertEqual(result["stage"], "expired")
        self.assertNotIn("tap", result)
        self.assertIsNone(self.row()["tap_enc"])
        self.assertIsNone(self.row()["profile_enc"])
        self.assertIsNone(self.row()["active_account_key"])

    def test_approved_history_survives_tap_expiry_without_retaining_registry_or_tap(self):
        request_id, token = self.pending()
        reason = "本人からの復旧依頼を確認済みです。"
        approved = self.service.decision(request_id, "approve", reason, ACTOR)
        self.change(tap_expires_at=utcnow() - timedelta(seconds=1),
                    guard_until=utcnow() - timedelta(seconds=1))
        self.service.sweep()
        row = self.row()
        self.assertEqual(row["stage"], "expired")
        self.assertEqual(row["decision_outcome"], "approved")
        self.assertEqual(row["decision_reason"], reason)
        self.assertIsNone(row["profile_enc"])
        self.assertIsNone(row["tap_enc"])
        self.assertIsNone(row["otp_hash"])
        self.assertIsNone(row["contact_id"])
        subject = self.service.secrets.decrypt(row["subject_enc"])
        self.assertEqual(subject, {key: PROFILE[key] for key in ("id", "userPrincipalName", "displayName")})
        self.assertNotIn(PROFILE["userPrincipalName"].encode(), row["subject_enc"])
        public = self.service.session(token)
        self.assertEqual(public["stage"], "expired")
        self.assertNotIn("tap", public)
        self.assertNotIn("contacts", public)
        self.assertNotEqual(public["reason"], reason)
        history = self.service.approvals()["items"][0]
        self.assertEqual(history["stage"], "approved")
        self.assertEqual(history["upn"], PROFILE["userPrincipalName"])
        self.assertEqual(history["display_name"], PROFILE["displayName"])
        self.assertEqual(history["reason"], reason)
        self.assertEqual(history["approver_name"], ACTOR["name"])
        self.assertEqual(history["decided_at"], approved["decided_at"])
        self.assertEqual(history["contact_label"], "r***@example.test")
        self.assertNotIn(TAP, json.dumps(history, default=str))
        self.service.decision(request_id, "approve", "再試行", ACTOR)
        self.assertEqual(self.gateway.tap_calls, 1)

    def test_rejected_history_survives_session_expiry(self):
        request_id, token = self.pending()
        reason = "対面での本人確認を先に行ってください。"
        rejected = self.service.decision(request_id, "reject", reason, ACTOR)
        self.change(expires_at=utcnow() - timedelta(seconds=1))
        self.service.sweep()
        self.assertEqual(self.service.session(token)["stage"], "expired")
        row = self.row()
        self.assertIsNone(row["profile_enc"])
        self.assertIsNone(row["tap_enc"])
        self.assertEqual(row["decision_outcome"], "rejected")
        self.assertEqual(row["decision_reason"], reason)
        history = self.service.approvals()["items"][0]
        self.assertEqual(history["stage"], "rejected")
        self.assertEqual(history["upn"], PROFILE["userPrincipalName"])
        self.assertEqual(history["display_name"], PROFILE["displayName"])
        self.assertEqual(history["reason"], reason)
        self.assertEqual(history["decided_at"], rejected["decided_at"])
        self.assertEqual(self.gateway.tap_calls, 0)

    def test_expired_pending_history_preserves_only_verified_subject(self):
        _, token = self.pending()
        self.change(expires_at=utcnow() - timedelta(seconds=1))
        self.service.sweep()
        history = self.service.approvals()["items"][0]
        self.assertEqual(history["stage"], "expired")
        self.assertEqual(history["upn"], PROFILE["userPrincipalName"])
        self.assertNotIn("decided_at", history)
        self.assertIsNone(self.row()["profile_enc"])
        self.assertIsNone(self.row()["decision_outcome"])
        self.assertEqual(self.service.session(token)["stage"], "expired")

    def test_legacy_verified_history_is_backfilled_before_expiry_scrub(self):
        request_id, _ = self.pending()
        reason = "管理窓口にて確認済みです。"
        self.service.decision(request_id, "approve", reason, ACTOR)
        self.change(subject_enc=None, verified_contact_label=None, decision_outcome=None,
                    decision_reason=None, decided_at=None,
                    tap_expires_at=utcnow() - timedelta(seconds=1),
                    guard_until=utcnow() - timedelta(seconds=1))
        self.service.sweep()
        self.assertIsNone(self.row()["profile_enc"])
        self.assertIsNone(self.row()["tap_enc"])
        history = self.service.approvals()["items"][0]
        self.assertEqual(history["stage"], "approved")
        self.assertEqual(history["upn"], PROFILE["userPrincipalName"])
        self.assertEqual(history["reason"], reason)
        self.assertEqual(history["contact_label"], "r***@example.test")
        self.assertIsNotNone(history["decided_at"])

    def test_pending_expiry_prevents_approval(self):
        request_id, token = self.pending()
        self.change(expires_at=utcnow() - timedelta(seconds=1))
        self.assertEqual(self.service.decision(request_id, "approve", "", ACTOR)["stage"], "expired")
        self.assertEqual(self.gateway.tap_calls, 0)
        self.assertIsNone(self.row()["profile_enc"])

    def test_account_rate_limit_survives_reset_new_service_and_normalization(self):
        for _ in range(5):
            _, token = self.start()
            self.service.reset(token, self.ip)
        other_service = BrewService(self.engine, self.cfg, self.gateway)
        with self.assertRaises(HTTPException) as caught:
            other_service.start(None, "192.0.2.50", "APPLICANT@EXAMPLE.TEST", "Test", "Applicant")
        self.assertEqual(caught.exception.status_code, 429)

    def test_send_cooldown_survives_reset_and_new_session(self):
        result, token = self.start()
        self.service.send_code(token, self.ip, result["contacts"][0]["id"])
        self.service.reset(token, self.ip)
        result, token = self.start()
        restarted = BrewService(self.engine, self.cfg, self.gateway)
        with self.assertRaises(HTTPException) as caught:
            restarted.send_code(token, "192.0.2.55", result["contacts"][0]["id"])
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.headers["Retry-After"], "60")
        self.assertEqual(len(self.gateway.otp_calls), 1)
        self.elapse_send_cooldown()
        restarted.send_code(token, "192.0.2.55", result["contacts"][0]["id"])
        self.assertEqual(len(self.gateway.otp_calls), 2)

    def test_verify_reload_retains_registered_contact_ids_and_masks(self):
        result, token = self.start()
        contacts = result["contacts"]
        self.service.send_code(token, self.ip, contacts[0]["id"])
        restarted = BrewService(self.engine, self.cfg, self.gateway)
        result = restarted.session(token)
        self.assertEqual(result["stage"], "verify")
        self.assertEqual(result["contacts"], contacts)
        self.assertEqual(result["contact_label"], contacts[0]["label"])
        self.assertNotIn(PROFILE["mail"], json.dumps(result, default=str))
        self.assertEqual(len(self.gateway.otp_calls[0][1]), 6)

    def test_ip_rate_limit_covers_different_accounts(self):
        for index in range(20):
            self.service.charge("start", self.ip, str(index))
        with self.assertRaises(HTTPException) as caught:
            self.service.charge("start", self.ip, "new-account")
        self.assertEqual(caught.exception.status_code, 429)

    def test_failed_identity_attempts_are_account_throttled(self):
        self.gateway.person = None
        for index in range(5):
            with self.assertRaises(HTTPException) as caught:
                self.service.start(None, str(index), "applicant@example.test", "Test", "Applicant")
            self.assertEqual(caught.exception.status_code, 400)
        with self.assertRaises(HTTPException) as caught:
            self.service.start(None, "new-ip", "APPLICANT@EXAMPLE.TEST", "Test", "Applicant")
        self.assertEqual(caught.exception.status_code, 429)

    def test_account_verify_limit_spans_sessions_and_ips(self):
        key = self.service.secrets.digest("account", "applicant@example.test")
        for index in range(10):
            self.service.charge("verify", str(index), key)
        with self.assertRaises(HTTPException):
            self.service.charge("verify", "fresh-ip", key)

    def test_reset_does_not_revoke_pending_or_bypass_active_recovery(self):
        request_id, token = self.pending()
        self.service.reset(token, self.ip)
        self.assertEqual(self.service.session(token)["stage"], "start")
        self.assertEqual(self.row()["stage"], "pending")
        with self.assertRaises(HTTPException):
            self.start()
        self.service.decision(request_id, "approve", "", ACTOR)
        self.assertEqual(self.row()["stage"], "approved")
        self.assertEqual(self.service.session(token)["stage"], "start")

    def test_same_object_new_upn_cannot_bypass_active_request(self):
        self.pending()
        self.gateway.person["userPrincipalName"] = "renamed@example.test"
        with self.assertRaises(HTTPException):
            self.service.start(None, self.ip, "renamed@example.test", "Test", "Applicant")

    def test_self_decision_oid_and_upn_are_denied_and_audited(self):
        request_id, _ = self.pending()
        for actor in ({**ACTOR, "oid": APPLICANT},
                      {**ACTOR, "upn": "APPLICANT@EXAMPLE.TEST"}):
            with self.assertRaises(HTTPException) as caught:
                self.service.decision(request_id, "approve", "", actor)
            self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(self.gateway.tap_calls, 0)
        with self.engine.begin() as cn:
            self.assertEqual(len(cn.execute(select(audit).where(audit.c.event == "self_decision_denied")).all()), 2)

    def test_reject_and_repeat_approval_never_issue_again(self):
        request_id, token = self.pending()
        result = self.service.decision(request_id, "reject", "Contact the help desk", ACTOR)
        self.assertEqual(result["stage"], "rejected")
        self.assertEqual(self.service.session(token)["reason"], "Contact the help desk")
        self.assertEqual(self.service.decision(request_id, "approve", "", ACTOR)["stage"], "rejected")
        self.assertEqual(self.gateway.tap_calls, 0)

    def test_double_approve_returns_existing_without_graph_replay(self):
        request_id, _ = self.pending()
        for _ in range(2):
            self.assertEqual(self.service.decision(request_id, "approve", "", ACTOR)["stage"], "approved")
        self.assertEqual(self.gateway.tap_calls, 1)

    def test_eligibility_is_rechecked_before_graph_write(self):
        request_id, _ = self.pending()
        self.gateway.person["accountEnabled"] = False
        with self.assertLogs("mountain.brew", level="ERROR"):
            self.assertEqual(self.service.decision(request_id, "approve", "", ACTOR)["stage"], "failed")
        self.assertEqual(self.gateway.tap_calls, 0)
        self.assertIsNone(self.row()["active_account_key"])

    def test_identity_group_is_rechecked_before_graph_write(self):
        request_id, _ = self.pending()
        self.gateway.member_allowed = False
        with self.assertLogs("mountain.brew", level="ERROR"):
            self.assertEqual(self.service.decision(request_id, "approve", "", ACTOR)["stage"], "failed")
        self.assertEqual(self.gateway.tap_calls, 0)

    def test_ambiguous_graph_outcome_cannot_retry_or_start_another_workflow(self):
        request_id, token = self.pending()
        self.gateway.fail_tap = True
        with self.assertLogs("mountain.brew", level="ERROR"):
            result = self.service.decision(request_id, "approve", "", ACTOR)
        self.assertEqual(result["stage"], "failed")
        self.assertIn("発行結果を確認できません", result["reason"])
        self.assertIsNotNone(self.row()["active_account_key"])
        self.assertEqual(self.service.decision(request_id, "approve", "", ACTOR)["stage"], "failed")
        self.service.reset(token, self.ip)
        with self.assertRaises(HTTPException):
            self.start()
        self.assertEqual(self.gateway.tap_calls, 1)

    def test_crashed_issuance_becomes_failed_without_retry(self):
        request_id, _ = self.pending()
        self.change(stage="issuing", issuing_at=utcnow() - timedelta(minutes=3),
                    guard_until=utcnow() + timedelta(hours=24))
        with self.assertLogs("mountain.brew", level="ERROR"):
            self.service.sweep()
        self.assertEqual(self.row()["stage"], "failed")
        self.assertEqual(self.service.decision(request_id, "approve", "", ACTOR)["stage"], "failed")
        self.assertEqual(self.gateway.tap_calls, 0)

    def test_unknown_outcome_guard_outlives_browser_expiry_then_releases(self):
        request_id, _ = self.pending()
        self.change(stage="failed", expires_at=utcnow() - timedelta(seconds=1),
                    guard_until=utcnow() + timedelta(days=20))
        self.service.sweep()
        self.assertEqual(self.row()["stage"], "expired")
        self.assertIsNotNone(self.row()["active_target_key"])
        self.assertIsNone(self.row()["profile_enc"])
        self.change(guard_until=utcnow() - timedelta(seconds=1))
        self.service.sweep()
        self.assertIsNone(self.row()["active_target_key"])

    def test_notifications_fail_explicitly_but_recovery_continues(self):
        self.gateway.fail_mail = True
        with self.assertLogs("mountain.brew", level="WARNING"):
            request_id, token = self.pending()
        self.assertIn("notification_warning", self.service.session(token))
        self.assertIn("登録メールアドレスへ通知できませんでした",
                      self.service.session(token)["notification_warning"])
        with self.assertLogs("mountain.brew", level="WARNING"):
            result = self.service.decision(request_id, "approve", "", ACTOR)
        self.assertEqual(result["stage"], "approved")
        self.assertIn("notification_warning", result)
        self.assertEqual(self.service.session(token)["tap"], TAP)

    def test_pending_lifetime_is_24_hours_from_original_start(self):
        self.pending()
        row = self.row()
        self.assertEqual(row["expires_at"] - row["created_at"], timedelta(hours=24))

    def test_unverified_request_is_not_an_approval(self):
        self.start()
        self.assertEqual(self.service.approvals(), {"items": []})
        with self.assertRaises(HTTPException) as caught:
            self.service.decision(self.row()["id"], "approve", "", ACTOR)
        self.assertEqual(caught.exception.status_code, 404)


class RouteFixture(FlowFixture):
    def setUp(self):
        super().setUp()
        self.settings_patch = patch.object(routes, "settings", self.cfg)
        self.settings_patch.start()
        self.app = FastAPI()
        self.app.add_middleware(routes.BrewSecurityMiddleware)
        self.app.add_exception_handler(routes.StarletteHTTPException, routes.brew_http_exception_handler)
        self.app.include_router(routes.router)
        self.app.dependency_overrides[routes.get_service] = lambda: self.service
        self.client = TestClient(self.app, base_url=ORIGIN)
        self.headers = {"Origin": ORIGIN, "X-Brew-Request": "1"}
        self.payload = {"oid": APPROVER, "tid": TENANT, "scp": "access_as_user", "name": ACTOR["name"],
                        "preferred_username": ACTOR["upn"]}

    def tearDown(self):
        self.client.close()
        self.settings_patch.stop()
        super().tearDown()


class RouteTests(RouteFixture, unittest.TestCase):
    def test_cookie_flags_and_no_store_all_responses(self):
        response = self.client.post("/api/brew/start", headers=self.headers,
                                    json={"upn": PROFILE["userPrincipalName"], "given_name": "Test", "surname": "Applicant"})
        self.assertEqual(response.status_code, 200)
        cookie_header = response.headers["set-cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/api/brew", "Max-Age=86400"):
            self.assertIn(flag, cookie_header)
        for method, path, kwargs in (
            ("GET", "/api/brew/session", {}),
            ("POST", "/api/brew/verify", {"headers": self.headers, "json": {"code": "secret-invalid"}}),
            ("POST", "/api/brew/reset", {"json": {}}),
            ("GET", "/api/brew/not-a-route", {}),
            ("GET", "/api/brew/approvals", {}),
        ):
            response = self.client.request(method, path, **kwargs)
            for key, value in SECURITY_HEADERS.items():
                self.assertEqual(response.headers[key], value)
            self.assertNotIn("secret-invalid", response.text)

    def test_start_accepts_one_blank_name_part_but_not_both(self):
        self.gateway.person = {**PROFILE, "givenName": None}
        blank = self.client.post("/api/brew/start", headers=self.headers,
                                 json={"upn": PROFILE["userPrincipalName"], "given_name": " ", "surname": "\u3000"})
        self.assertEqual(blank.status_code, 422)
        self.assertNotIn(PROFILE["userPrincipalName"], blank.text)
        self.assertEqual(self.gateway.member_calls, [])
        response = self.client.post("/api/brew/start", headers=self.headers,
                                    json={"upn": PROFILE["userPrincipalName"], "given_name": "", "surname": "Applicant"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["stage"], "contact")

    def test_absent_session_and_no_id_only_public_endpoint(self):
        self.assertEqual(self.client.get("/api/brew/session").json(), {"stage": "start"})
        request_id, _ = self.pending()
        self.assertEqual(self.client.get(f"/api/brew/{request_id}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/brew/requests/{request_id}/tap").status_code, 404)
        self.assertEqual(self.client.get("/api/brew/session", params={"request_id": request_id}).json(), {"stage": "start"})

    def test_csrf_requires_both_headers_even_with_cookie_or_bearer(self):
        for headers in ({}, {"Origin": ORIGIN}, {"X-Brew-Request": "1"},
                        {"Origin": "https://evil.example.test", "X-Brew-Request": "1"},
                        {"Origin": "null", "X-Brew-Request": "1"}):
            response = self.client.post("/api/brew/reset", json={}, headers=headers)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.post("/api/brew/reset", json={}, headers=self.headers).status_code, 200)

    def test_credential_reads_do_not_inherit_permissive_global_cors(self):
        request_id, token = self.pending()
        self.service.decision(request_id, "approve", "", ACTOR)
        self.client.cookies.set(COOKIE_NAME, token)
        response = self.client.get("/api/brew/session", headers={"Origin": "https://other.example.test"})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(TAP, response.text)
        self.assertEqual(self.client.get("/api/brew/session").json()["tap"], TAP)

    def test_disabled_unconfigured_and_dev_auth_fail_closed(self):
        for change in ({"brew_enabled": False}, {"brew_secret_key": ""}, {"auth_mode": "dev"}):
            with patch.object(routes, "settings", config(**change)):
                for path in ("/api/brew/session", "/api/brew/approvals"):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.headers["cache-control"], "no-store")

    def test_non_mountain_approver_uses_entra_and_fresh_group_membership(self):
        # There is intentionally no users/users_roles table in this database.
        with patch.object(routes, "_verify_token", return_value=self.payload):
            for _ in range(2):
                response = self.client.get("/api/brew/approvals", headers={"Authorization": "Bearer test-token"})
                self.assertEqual(response.status_code, 200)
        self.assertEqual(self.gateway.member_calls, [(APPROVER, APPROVER_GROUP)] * 2)

    def test_real_jwt_signature_audience_and_issuer_validation(self):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa
        from app import auth
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        jwk["kid"] = "brew-unit-test"
        now = utcnow()
        self.cfg.brew_enrollment_enabled = True
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with patch.object(auth, "settings", self.cfg), patch.object(auth, "_get_jwks", return_value={"keys": [jwk]}):
            for path, oid in (("/api/brew/approvals", APPROVER), ("/api/brew/enrollment", APPLICANT)):
                claims = {**self.payload, "oid": oid, "aud": CLIENT_ID,
                          "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                          "iat": now, "exp": now + timedelta(minutes=5)}
                good = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "brew-unit-test"})
                response = self.client.get(path, headers={"Authorization": "Bearer " + good})
                self.assertEqual(response.status_code, 200)
                for changed in ({"aud": "wrong-audience"}, {"iss": "https://evil.example.test"},
                                {"exp": now - timedelta(minutes=1)}):
                    token = jwt.encode({**claims, **changed}, key, algorithm="RS256", headers={"kid": "brew-unit-test"})
                    response = self.client.get(path, headers={"Authorization": "Bearer " + token})
                    self.assertEqual(response.status_code, 401)
                token = jwt.encode(claims, wrong_key, algorithm="RS256", headers={"kid": "brew-unit-test"})
                response = self.client.get(path, headers={"Authorization": "Bearer " + token})
                self.assertEqual(response.status_code, 401)
        self.assertEqual(self.gateway.member_calls, [(APPROVER, APPROVER_GROUP), (APPLICANT, IDENTITY_GROUP)])

    def test_approver_membership_has_no_admin_or_group_claim_bypass(self):
        self.gateway.member_allowed = False
        payload = {**self.payload, "roles": ["admin"], "groups": [APPROVER_GROUP]}
        with patch.object(routes, "_verify_token", return_value=payload):
            response = self.client.get("/api/brew/approvals", headers={"Authorization": "Bearer test-token"})
        self.assertEqual(response.status_code, 403)

    def test_approver_claims_require_same_tenant_oid_and_delegated_scope(self):
        for change in ({"tid": str(uuid4())}, {"oid": "not-an-object-id"}, {"tid": None},
                       {"scp": "other"}, {"scp": None}, {"scp": ["access_as_user"]}, {"idtyp": "app"}):
            with patch.object(routes, "_verify_token", return_value={**self.payload, **change}):
                response = self.client.get("/api/brew/approvals", headers={"Authorization": "Bearer test-token"})
                self.assertIn(response.status_code, (401, 403), change)
        self.assertEqual(self.gateway.member_calls, [])

    def test_approval_decision_auth_reason_and_self_guard(self):
        request_id, _ = self.pending()
        url = f"/api/brew/approvals/{request_id}/decision"
        self.assertEqual(self.client.post(url, headers=self.headers,
                                        json={"decision": "approve", "reason": ""}).status_code, 401)
        with patch.object(routes, "_verify_token", return_value=self.payload):
            headers = {**self.headers, "Authorization": "Bearer token"}
            self.assertEqual(self.client.post(url, headers=headers,
                                            json={"decision": "reject", "reason": "   "}).status_code, 422)
            self.assertEqual(self.client.post(url, headers=headers,
                                            json={"decision": "reject", "reason": "Help desk review"}).json()["stage"], "rejected")

    def test_no_store_and_sanitization_on_unexpected_errors(self):
        with patch.object(self.service, "session", side_effect=RuntimeError("secret contact or token")):
            with self.assertLogs("mountain.brew", level="ERROR") as logged:
                response = self.client.get("/api/brew/session")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("secret contact", response.text + str(logged.output))

    def test_generated_http_errors_are_japanese_without_changing_other_routes(self):
        for method, path, kwargs in (
            ("GET", "/api/brew/not-a-route", {}),
            ("POST", "/api/brew/session", {"headers": self.headers, "json": {}}),
            ("POST", "/api/brew/start", {"headers": self.headers, "json": {}}),
            ("POST", "/api/brew/reset", {"json": {}}),
            ("GET", "/api/brew/approvals", {}),
        ):
            response = self.client.request(method, path, **kwargs)
            self.assertGreaterEqual(response.status_code, 400)
            self.assertRegex(response.json()["detail"], r"[ぁ-んァ-ヶ一-龯]")
        with patch.object(routes, "settings", config(brew_enabled=False)):
            response = self.client.get("/api/brew/session")
            self.assertRegex(response.json()["detail"], r"[ぁ-んァ-ヶ一-龯]")
        self.assertEqual(self.client.get("/unrelated").json()["detail"], "Not Found")

    def test_reset_deletes_cookie(self):
        self.client.post("/api/brew/start", headers=self.headers,
                         json={"upn": PROFILE["userPrincipalName"], "given_name": "Test", "surname": "Applicant"})
        response = self.client.post("/api/brew/reset", json={}, headers=self.headers)
        self.assertEqual(response.json(), {"stage": "start"})
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        self.assertIn("Path=/api/brew", response.headers["set-cookie"])

    def test_client_ip_never_reads_forwarding_headers_directly(self):
        from fastapi import Request
        request = Request({"type": "http", "client": ("192.0.2.45", 1234),
                           "headers": [(b"x-forwarded-for", b"203.0.113.99"),
                                       (b"x-real-ip", b"203.0.113.99")]})
        self.assertEqual(routes.client_ip(request), "192.0.2.45")

    def test_uvicorn_trusts_only_explicit_proxy_and_ignores_spoofed_chain_prefix(self):
        from fastapi import Request
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
        observed = []

        async def capture(scope, receive, send):
            observed.append(routes.client_ip(Request(scope)))

        async def exercise():
            for peer, trust in (("192.0.2.45", "10.23.1.5"),
                                ("10.23.1.5", "10.23.1.5"),
                                ("10.23.1.5", "127.0.0.1")):
                scope = {"type": "http", "client": (peer, 1234), "scheme": "http",
                         "headers": [(b"x-forwarded-for", b"203.0.113.99, 198.51.100.25")]}
                await ProxyHeadersMiddleware(capture, trusted_hosts=trust)(scope, None, None)
        asyncio.run(exercise())
        self.assertEqual(observed, ["192.0.2.45", "198.51.100.25", "10.23.1.5"])


class EnrollmentRouteTests(RouteFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg.brew_enrollment_enabled = True
        self.payload = {**self.payload, "oid": APPLICANT}

    def enrollment(self, **kwargs):
        with patch.object(routes, "_verify_token", return_value=self.payload):
            return self.client.get("/api/brew/enrollment",
                                   headers={"Authorization": "Bearer enrollment-test-token"}, **kwargs)

    def test_preparation_status_is_read_only_and_never_asserts_credential_registration(self):
        with patch.object(self.engine, "connect", side_effect=AssertionError("No portal persistence")), \
                patch.object(self.gateway, "profile", wraps=self.gateway.profile) as profile:
            response = self.enrollment(params={
                "oid": APPROVER, "upn": ACTOR["upn"], "credential_status": "verified", "provider": "1Kosmos",
            })
        self.assertEqual(response.status_code, 200)
        profile.assert_called_once_with(APPLICANT)
        self.assertEqual(response.json(), {
            "stage": "preparation", "provider": "AU10TIX",
            "account": {"oid": APPLICANT, "upn": PROFILE["userPrincipalName"], "name": PROFILE["displayName"]},
            "credential_status": "unknown",
            "capabilities": {"kyc_start": False, "face_check": False, "automatic_tap": False},
            "requirements": [
                {"code": "credential_specification", "status": "unconfirmed"},
                {"code": "integration_contract", "status": "unconfirmed"},
                {"code": "pricing", "status": "unconfirmed"},
            ],
        })
        for key, value in SECURITY_HEADERS.items():
            self.assertEqual(response.headers[key], value)
        for value in (PROFILE["mail"], PROFILE["mobilePhone"], TAP):
            self.assertNotIn(value, response.text)
        self.assertNotIn("set-cookie", response.headers)
        self.assertEqual(self.gateway.member_calls, [(APPLICANT, IDENTITY_GROUP)])
        self.assert_no_portal_writes()

    def test_preparation_status_names_the_configured_identity_verification_partner(self):
        self.cfg.brew_vid_accepted_issuer = "did:web:identity.1kosmos.net"
        response = self.enrollment(params={"provider": "AU10TIX"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["provider"], "1Kosmos")

    def assert_no_portal_writes(self):
        self.assertEqual(self.gateway.otp_calls, [])
        self.assertEqual(self.gateway.mail_calls, [])
        self.assertEqual(self.gateway.tap_calls, 0)
        with self.engine.connect() as cn:
            for table in (workflows, audit, rates):
                self.assertEqual(cn.execute(select(table)).all(), [])

    def test_flag_and_existing_brew_configuration_fail_closed_before_graph_reads(self):
        for change in ({"brew_enrollment_enabled": False}, {"brew_enabled": False},
                       {"auth_mode": "dev"}, {"brew_secret_key": ""}, {"brew_identity_group_id": ""}):
            with self.subTest(change=change), patch.object(
                    routes, "settings", self.cfg.model_copy(update=change)), \
                    patch.object(self.gateway, "profile") as profile:
                response = self.enrollment()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["cache-control"], "no-store")
                profile.assert_not_called()
        self.assertEqual(self.gateway.member_calls, [])
        self.assert_no_portal_writes()

    def test_bearer_authentication_cannot_be_replaced_by_recovery_cookie(self):
        self.client.cookies.set(COOKIE_NAME, "not-a-user-identity")
        for authorization in ("", "Basic enrollment-test-token", "Bearer"):
            response = self.client.get("/api/brew/enrollment", headers={"Authorization": authorization})
            self.assertEqual(response.status_code, 401)
        with patch.object(routes, "_verify_token", side_effect=HTTPException(401, "認証の有効期限が切れています。")):
            response = self.client.get("/api/brew/enrollment", headers={"Authorization": "Bearer expired"})
            self.assertEqual(response.status_code, 401)
        self.assertEqual(self.gateway.member_calls, [])

    def test_same_tenant_delegated_user_claims_are_required(self):
        for change in ({"tid": str(uuid4())}, {"oid": "not-an-object-id"}, {"oid": None},
                       {"tid": None}, {"scp": "other"}, {"scp": None},
                       {"scp": ["access_as_user"]}, {"idtyp": "app"}, {"name": {"invalid": "claim"}}):
            with self.subTest(change=change), patch.object(
                    routes, "_verify_token", return_value={**self.payload, **change}):
                response = self.client.get("/api/brew/enrollment", headers={"Authorization": "Bearer invalid"})
                self.assertIn(response.status_code, (401, 403))
                self.assertNotIn("account", response.json())
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.gateway.member_calls, [])

    def test_recovery_group_is_fresh_and_does_not_grant_approval_or_business_access(self):
        self.payload.update(roles=["admin"], groups=[IDENTITY_GROUP, APPROVER_GROUP])
        with patch.object(self.gateway, "member", side_effect=lambda oid, group: group == IDENTITY_GROUP):
            self.assertEqual(self.enrollment().status_code, 200)
            with patch.object(routes, "_verify_token", return_value=self.payload):
                response = self.client.get("/api/brew/approvals", headers={"Authorization": "Bearer applicant"})
            self.assertEqual(response.status_code, 403)
        self.gateway.member_allowed = False
        with patch.object(self.gateway, "profile") as profile:
            response = self.enrollment()
            self.assertEqual(response.status_code, 403)
            profile.assert_not_called()
        self.assert_no_portal_writes()

    def test_disabled_deleted_and_mismatched_graph_accounts_are_not_shown(self):
        for person in (None, {**PROFILE, "accountEnabled": False},
                       {**PROFILE, "accountEnabled": None}, {**PROFILE, "id": APPROVER}):
            with self.subTest(person=person):
                self.gateway.person = person
                response = self.enrollment()
                self.assertEqual(response.status_code, 403)
                self.assertNotIn(PROFILE["userPrincipalName"], response.text)
        self.assert_no_portal_writes()

    def test_membership_and_profile_failures_are_explicit_sanitized_and_not_cached(self):
        for method in ("member", "profile"):
            with self.subTest(method=method), patch.object(
                    self.gateway, method, side_effect=ProviderError("graph_" + method)):
                with self.assertLogs("mountain.brew", level="WARNING"):
                    response = self.enrollment()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertNotIn("graph_", response.text)
        self.assert_no_portal_writes()

    def test_no_write_or_callback_can_enable_paid_operations(self):
        for path in ("/api/brew/enrollment", "/api/brew/enrollment/start",
                     "/api/brew/enrollment/verify", "/api/brew/enrollment/callback"):
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                with self.subTest(path=path, method=method):
                    response = self.client.request(method, path, headers={
                        **self.headers, "Authorization": "Bearer enrollment-test-token",
                    }, json={"credential_status": "verified", "kyc_start": True,
                             "face_check": True, "automatic_tap": True})
                    self.assertIn(response.status_code, (404, 405))
                    self.assertEqual(response.headers["cache-control"], "no-store")
        self.assert_no_portal_writes()

    def test_cross_origin_reads_are_denied(self):
        response = self.client.get("/api/brew/enrollment", headers={
            "Authorization": "Bearer enrollment-test-token", "Origin": "https://evil.example.test",
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.gateway.member_calls, [])

    def test_portal_does_not_change_existing_contact_verification_or_issue_tap(self):
        request_id, token = self.pending()
        before = self.row(request_id)
        self.client.cookies.set(COOKIE_NAME, token)
        self.assertEqual(self.enrollment().status_code, 200)
        self.assertEqual(self.row(request_id), before)
        self.assertEqual(self.service.session(token)["stage"], "pending")
        self.assertEqual(self.gateway.tap_calls, 0)


class ConfigAndGatewayTests(unittest.TestCase):
    def test_default_disabled_and_required_configuration(self):
        self.assertFalse(Settings(_env_file=None).brew_enabled)
        self.assertFalse(Settings(_env_file=None).brew_enrollment_enabled)
        self.assertFalse(Settings(_env_file=None).brew_allow_shared_auth_app)
        self.assertEqual(configuration_errors(config()), [])
        for field, value in (("brew_secret_key", ""), ("brew_secret_key", "x" * 32),
                             ("brew_secret_key", base64.urlsafe_b64encode(b"x" * 32).decode()),
                             ("brew_public_origin", "http://example.test"),
                             ("brew_public_origin", ORIGIN + "/path"),
                             ("brew_public_origin", "https://user:password@example.test"),
                             ("brew_tap_minutes", 9), ("brew_tap_minutes", 43201),
                             ("brew_graph_client_secret", ""), ("brew_mail_from", ""),
                             ("brew_identity_group_id", ""), ("brew_approver_group_id", ""),
                             ("entra_api_client_id", ""), ("auth_mode", "dev"),
                             ("brew_freepbx_api_url", "https://pbx.example.test/api.php")):
            with self.subTest(field=field, value=value):
                self.assertTrue(configuration_errors(config(**{field: value})))
        self.assertEqual(configuration_errors(config(brew_tap_minutes=43200)), [])
        self.assertTrue(configuration_errors(config(brew_approver_group_id=IDENTITY_GROUP)))
        self.assertTrue(configuration_errors(config(entra_group_admins=APPROVER_GROUP)))
        self.assertTrue(configuration_errors(config(entra_spa_client_id=CLIENT_ID)))

    def test_public_config_exposes_only_the_portal_flag_not_provider_capabilities_or_secrets(self):
        from app import main
        for enabled, brew_enabled, auth_mode in (
                (True, True, "entra"), (False, True, "entra"), (True, False, "entra"),
                (True, True, "dev")):
            cfg = config(brew_enrollment_enabled=enabled, brew_enabled=brew_enabled, auth_mode=auth_mode)
            with self.subTest(enabled=enabled, brew_enabled=brew_enabled, auth_mode=auth_mode), \
                    patch.object(main, "settings", cfg):
                result = main.public_config()
                self.assertEqual(result["brew"], {
                    "enrollment_enabled": enabled and brew_enabled and auth_mode == "entra",
                })
                self.assertNotIn(cfg.brew_graph_client_secret, json.dumps(result))
                self.assertNotIn(cfg.brew_secret_key, json.dumps(result))

    def test_shared_auth_app_requires_explicit_opt_in_and_matching_api(self):
        self.assertEqual(configuration_errors(config(
            entra_spa_client_id=CLIENT_ID, brew_allow_shared_auth_app=True,
        )), [])
        self.assertTrue(configuration_errors(config(
            entra_spa_client_id=CLIENT_ID, brew_allow_shared_auth_app=True,
            entra_api_client_id="77777777-7777-4777-8777-777777777777",
        )))

    def test_shared_auth_app_does_not_bypass_other_requirements(self):
        for changes in (
            {"brew_graph_client_secret": ""},
            {"brew_secret_key": ""},
            {"auth_mode": "dev"},
            {"brew_approver_group_id": IDENTITY_GROUP},
            {"entra_group_admins": APPROVER_GROUP},
        ):
            with self.subTest(changes=changes):
                self.assertTrue(configuration_errors(config(
                    entra_spa_client_id=CLIENT_ID, brew_allow_shared_auth_app=True, **changes,
                )))

    def test_encryption_authenticates_ciphertext_and_separates_hmac_domains(self):
        secret = Secrets(config().brew_secret_key)
        ciphertext = secret.encrypt({"contact": "private@example.test", "tap": TAP})
        self.assertEqual(secret.decrypt(ciphertext)["tap"], TAP)
        with self.assertRaises(InvalidToken):
            secret.decrypt(ciphertext[:-1] + b"0")
        self.assertNotEqual(secret.digest("otp", "same"), secret.digest("account", "same"))

    def test_phone_choices_are_optional_and_masked(self):
        contacts = registered_contacts(PROFILE, True)
        phone = next(item for item in contacts if item["kind"] == "phone")
        self.assertEqual(phone["label"], "***5678")
        self.assertFalse(any(item["kind"] == "phone" for item in registered_contacts(PROFILE, False)))

    def test_upn_email_filter_preserves_distinct_addresses_and_registered_phones(self):
        profile = {**PROFILE, "userPrincipalName": " Applicant@Example.Test ",
                   "mail": "applicant@example.test",
                   "otherMails": ["APPLICANT@EXAMPLE.TEST", "backup@example.test",
                                  " BACKUP@example.test ", "applicant+backup@example.test"],
                   "businessPhones": ["03-1234-5678"],
                   "otherTelephone": ["03-1111-2222"], "otherMobile": ["090-1111-2222"]}
        contacts = registered_contacts(profile, True)
        self.assertEqual([item["value"] for item in contacts], [
            "backup@example.test", "applicant+backup@example.test",
            PROFILE["mobilePhone"], "03-1234-5678",
        ])
        self.assertEqual([item["kind"] for item in contacts], ["email", "email", "phone", "phone"])
        self.assertEqual(len({item["id"] for item in contacts}), len(contacts))

    def test_graph_and_pbx_wire_contracts_without_network(self):
        cfg = config(brew_freepbx_api_url="https://pbx.example.test/api.php",
                     brew_freepbx_api_key="test-pbx-key", brew_freepbx_prefix="9101")
        requests, client_options = [], []
        real_client = httpx.Client

        def respond(request):
            requests.append(request)
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(200, json={"access_token": "test-app-token", "expires_in": 3600})
            if request.url.host == "pbx.example.test":
                return httpx.Response(200, json={"status": "success"})
            if "checkMemberGroups" in request.url.path:
                return httpx.Response(200, json={"value": [IDENTITY_GROUP]})
            if request.url.path.endswith("/sendMail"):
                return httpx.Response(202)
            if request.url.path.endswith("/temporaryAccessPassMethods"):
                return httpx.Response(201, json={"temporaryAccessPass": TAP, "isUsableOnce": True,
                                                "startDateTime": utcnow().isoformat(), "lifetimeInMinutes": 10})
            return httpx.Response(200, json=PROFILE)

        def make_client(**kwargs):
            client_options.append(kwargs)
            return real_client(transport=httpx.MockTransport(respond), **kwargs)

        with patch("app.brew.gateway.httpx.Client", side_effect=make_client):
            gateway = Gateway(cfg)
            gateway.profile("applicant+tag@example.test")
            self.assertTrue(gateway.member(APPLICANT, IDENTITY_GROUP))
            gateway.otp({"kind": "phone", "value": "+81 90 1234 5678"}, "123456", utcnow())
            gateway.otp({"kind": "email", "value": "registered@example.test"}, "123456", utcnow())
            tap, expiry = gateway.create_tap(APPLICANT)
        self.assertEqual(tap, TAP)
        token = requests[0]
        self.assertEqual(token.url.path, f"/{TENANT}/oauth2/v2.0/token")
        self.assertIn(b"scope=https%3A%2F%2Fgraph.microsoft.com%2F.default", token.content)
        profile = requests[1]
        self.assertIn(b"applicant%2Btag%40example.test", profile.url.raw_path)
        self.assertIn("accountEnabled", profile.url.params["$select"])
        group = next(request for request in requests if request.url.path.endswith("checkMemberGroups"))
        self.assertEqual(json.loads(group.content), {"groupIds": [IDENTITY_GROUP]})
        pbx = next(request for request in requests if request.url.host == "pbx.example.test")
        self.assertEqual(json.loads(pbx.content)["action"], "tap_otp_call")
        self.assertEqual(json.loads(pbx.content)["exten"], "9101819012345678")
        self.assertEqual(pbx.headers["X-API-KEY"], "test-pbx-key")
        self.assertNotIn(TAP, pbx.content.decode())
        mail = next(request for request in requests if request.url.path.endswith("/sendMail"))
        message = json.loads(mail.content)["message"]
        self.assertEqual(message["subject"], "Brew 本人確認コード")
        self.assertIn("本人確認コード：123456", message["body"]["content"])
        self.assertIn("日本時間", message["body"]["content"])
        issuance = next(request for request in requests if request.url.path.endswith("/temporaryAccessPassMethods"))
        self.assertEqual(json.loads(issuance.content), {"lifetimeInMinutes": 10, "isUsableOnce": True})
        self.assertTrue(all(options["verify"] is True and options["follow_redirects"] is False
                            and options["timeout"].read == 15 for options in client_options))
        self.assertEqual(sum(request.url.host == "login.microsoftonline.com" for request in requests), 1)

    def test_provider_errors_are_sanitized_and_tap_post_is_not_retried(self):
        gateway = Gateway(config())
        gateway._token, gateway._token_until = "fake", float("inf")
        calls = []
        real_client = httpx.Client

        def respond(request):
            calls.append(request)
            raise httpx.ReadTimeout("DO NOT LEAK OTP OR TAP", request=request)

        with patch("app.brew.gateway.httpx.Client",
                   side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs)):
            with self.assertRaises(ProviderError) as caught:
                gateway.create_tap(APPLICANT)
        self.assertEqual(str(caught.exception), "graph_tap")
        self.assertEqual(len(calls), 1)

    def test_invalid_successful_tap_response_is_ambiguous(self):
        gateway = Gateway(config())
        with patch.object(gateway, "_request", return_value={"temporaryAccessPass": TAP}):
            with self.assertRaises(ProviderError) as caught:
                gateway.create_tap(APPLICANT)
        self.assertEqual(caught.exception.operation, "graph_tap_ambiguous")

    def test_schema_initialization_is_advisory_locked_and_not_a_seed(self):
        from unittest.mock import MagicMock
        from sqlalchemy.dialects.postgresql import dialect
        db = MagicMock()
        db.dialect = dialect()
        connection = db.begin.return_value.__enter__.return_value
        connection.dialect = db.dialect
        connection.get_execution_options.return_value = {}
        with patch("app.brew.schema.metadata.create_all") as create:
            ensure_brew_schema(db)
            create.assert_called_once_with(connection)
        statements = [str(call.args[0]) for call in connection.execute.call_args_list]
        self.assertIn("pg_advisory_xact_lock", statements[0])
        for column in HISTORY_COLUMNS:
            self.assertTrue(any(f"ADD COLUMN IF NOT EXISTS {column} " in sql for sql in statements))
        self.assertEqual({foreign.target_fullname for table in metadata.tables.values()
                          for foreign in table.foreign_keys}, set())

    def test_disabled_startup_never_initializes_schema(self):
        with patch.object(routes, "settings", config(brew_enabled=False)):
            with patch.object(routes, "ensure_brew_schema") as ensure:
                self.assertIsNone(asyncio.run(routes.start_brew()))
                ensure.assert_not_called()

    def test_enabled_schema_startup_ignores_baseline_provisioning_flag(self):
        from unittest.mock import MagicMock
        service = MagicMock()

        async def startup_and_shutdown():
            task = await routes.start_brew()
            self.assertIsNotNone(task)
            await routes.stop_brew(task)

        with patch.object(routes, "settings", config(auto_provision_enabled=False)):
            with patch.object(routes, "ensure_brew_schema") as ensure:
                with patch.object(routes, "get_service", return_value=service):
                    asyncio.run(startup_and_shutdown())
                    ensure.assert_called_once_with(routes.engine)
                    service.sweep.assert_called_once_with()


@unittest.skipUnless(os.environ.get("BREW_TEST_DATABASE_URL"),
                     "No isolated PostgreSQL URL; set BREW_TEST_DATABASE_URL for real concurrency tests")
class PostgreSQLConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.base = create_engine(os.environ["BREW_TEST_DATABASE_URL"])
        if self.base.dialect.name != "postgresql":
            self.skipTest("BREW_TEST_DATABASE_URL must be PostgreSQL")
        self.schema = "brew_test_" + uuid4().hex
        with self.base.begin() as cn:
            cn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.engine = self.base.execution_options(schema_translate_map={None: self.schema})
        ensure_brew_schema(self.engine)
        ensure_brew_schema(self.engine)
        self.gateway = FakeGateway()
        self.service = BrewService(self.engine, config(), self.gateway)

    def tearDown(self):
        if hasattr(self, "schema"):
            with self.base.begin() as cn:
                cn.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        self.base.dispose()

    def pending(self):
        result, token = self.service.start(None, "192.0.2.1", PROFILE["userPrincipalName"], "Test", "Applicant")
        self.service.send_code(token, "192.0.2.1", result["contacts"][0]["id"])
        return self.service.verify(token, "192.0.2.1", self.gateway.otp_calls[0][1])["request_id"], token

    def test_concurrent_approval_issues_exactly_once(self):
        request_id, _ = self.pending()
        entered, release = threading.Event(), threading.Event()
        original = self.gateway.create_tap

        def blocked(oid):
            entered.set()
            self.assertTrue(release.wait(10))
            return original(oid)

        with patch.object(self.gateway, "create_tap", side_effect=blocked):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.service.decision, request_id, "approve", "", ACTOR)
                self.assertTrue(entered.wait(10))
                second = pool.submit(self.service.decision, request_id, "approve", "", ACTOR)
                self.assertEqual(second.result(timeout=10)["stage"], "issuing")
                release.set()
                self.assertEqual(first.result(timeout=10)["stage"], "approved")
        self.assertEqual(self.gateway.tap_calls, 1)

    def test_existing_brew_tables_upgrade_history_columns_idempotently(self):
        from sqlalchemy import inspect
        with self.engine.begin() as cn:
            for name in HISTORY_COLUMNS:
                cn.execute(text(f'ALTER TABLE "{self.schema}".brew_workflows DROP COLUMN {name}'))
        ensure_brew_schema(self.engine)
        ensure_brew_schema(self.engine)
        columns = {column["name"] for column in inspect(self.base).get_columns("brew_workflows", schema=self.schema)}
        self.assertTrue(set(HISTORY_COLUMNS) <= columns)

    def test_concurrent_ip_rate_is_not_lost(self):
        def attempt(index):
            try:
                self.service.charge("start", "192.0.2.1", str(index))
                return True
            except HTTPException as exc:
                self.assertEqual(exc.status_code, 429)
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            allowed = list(pool.map(attempt, range(25)))
        self.assertEqual(sum(allowed), 20)

    def test_concurrent_start_retains_one_active_workflow(self):
        def attempt(index):
            try:
                self.service.start(None, str(index), PROFILE["userPrincipalName"], "Test", "Applicant")
                return True
            except HTTPException as exc:
                self.assertEqual(exc.status_code, 409)
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(attempt, range(2))), 1)

    def test_concurrent_fifth_attempt_locks_once(self):
        result, token = self.service.start(None, "192.0.2.1", PROFILE["userPrincipalName"], "Test", "Applicant")
        self.service.send_code(token, "192.0.2.1", result["contacts"][0]["id"])
        with self.engine.begin() as cn:
            cn.execute(update(workflows).values(otp_attempts=4))
        wrong = "000000" if self.gateway.otp_calls[0][1] != "000000" else "000001"
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda ip: self.service.verify(token, ip, wrong), ["192.0.2.2", "192.0.2.3"]))
        self.assertEqual([result["stage"] for result in results], ["locked", "locked"])
        with self.engine.begin() as cn:
            self.assertEqual(cn.execute(select(workflows.c.otp_attempts)).scalar_one(), 5)


def verified_callback(state, request_id, **changes):
    item = {"issuer": "did:web:www.au10tix-vid.com", "type": ["VerifiableCredential", "VerifiedIdentity"],
            "claims": {"firstName": "太郎", "lastName": "山田", "fullName": "山田 太郎", "photo": "iVBORw0KGgo"},
            "credentialState": {"revocationStatus": "VALID"},
            "faceCheck": {"matchConfidenceScore": 91.5, "sourcePhotoQuality": "HIGH"},
            "expirationDate": (utcnow() + timedelta(days=30)).isoformat().replace("+00:00", "Z")}
    item.update(changes)
    return {"requestId": request_id, "requestStatus": "presentation_verified", "state": state,
            "subject": "did:ion:holder", "verifiedCredentialsData": [item]}


class LinkedFixture(FlowFixture):
    def setUp(self):
        super().setUp()
        self.reset_state()

    def reset_state(self):
        self.gateway = FakeGateway()
        self.gateway.linked_members = {APPLICANT}
        self.cfg = config(**LINKED_SETTINGS)
        self.service = BrewService(self.engine, self.cfg, self.gateway)
        self.actor = {"oid": IDENTITY, "upn": IDENTITY_PROFILE["userPrincipalName"], "name": "本人確認用",
                      "iat": int(time.time())}
        with self.engine.begin() as cn:
            for table in (workflows, audit, rates):
                cn.execute(table.delete())

    def presenting(self):
        _, token = self.start()
        result = self.service.linked_sign_in(token, self.ip, self.actor)
        self.assertEqual(result["linked"]["status"], "presenting")
        return token, self.gateway.presentation_calls[-1], f"request-{len(self.gateway.presentation_calls)}-0000"

    def events(self):
        with self.engine.begin() as cn:
            return [row.event for row in cn.execute(select(audit.c.event).order_by(audit.c.created_at))]


class LinkedFlowTests(LinkedFixture, unittest.TestCase):
    def test_linked_account_offers_identity_verification_alongside_route_b(self):
        result, _ = self.start()
        self.assertEqual(result["linked"], {"status": "available", "attempts_left": 3, "provider": "AU10TIX"})
        self.assertTrue(result["contacts"])
        self.assertNotIn(IDENTITY, json.dumps(result, default=str))
        self.assertNotIn(IDENTITY_PROFILE["userPrincipalName"], json.dumps(result, default=str))

    def test_route_c_is_offered_only_for_a_valid_group_link_and_settings(self):
        cases = (
            ("outside linked group", lambda: setattr(self.gateway, "linked_members", set()), {}),
            ("no attribute", lambda: setattr(self.gateway, "linked_target", None), {}),
            ("self link", lambda: setattr(self.gateway, "linked_target", APPLICANT), {}),
            ("lookup failure", lambda: setattr(self.gateway, "fail_linked_lookup", True), {}),
            ("disabled", lambda: None, {"brew_linked_enabled": False}),
            ("callback path", lambda: None, {"brew_vid_callback_url": "https://callback.example.test/other"}),
            ("reused group", lambda: None, {"brew_linked_group_id": IDENTITY_GROUP}),
        )
        for label, arrange, changes in cases:
            with self.subTest(label):
                self.reset_state()
                self.service = BrewService(self.engine, config(**{**LINKED_SETTINGS, **changes}), self.gateway)
                arrange()
                result, _ = self.start()
                self.assertEqual(result["stage"], "contact")
                self.assertNotIn("linked", result)
                self.assertTrue(result["contacts"])

    def test_linked_account_without_contacts_can_use_only_route_c(self):
        unreachable = {**PROFILE, "mail": None, "otherMails": [], "mobilePhone": None, "businessPhones": []}
        self.gateway.person = unreachable
        result, _ = self.start()
        self.assertEqual(result["contacts"], [])
        self.assertEqual(result["linked"]["status"], "available")
        self.reset_state()
        self.gateway.person = unreachable
        self.gateway.linked_members = set()
        with self.assertRaises(HTTPException) as caught:
            self.start()
        self.assertEqual(caught.exception.status_code, 400)

    def test_sign_in_starts_one_bounded_presentation(self):
        token, state, request_id = self.presenting()
        linked = self.service.session(token)["linked"]
        self.assertEqual(linked["status"], "presenting")
        self.assertEqual(linked["attempts_left"], 2)
        self.assertTrue(linked["qr_code"].startswith("data:image/png;base64,"))
        self.assertTrue(linked["url"].startswith("openid-vc://"))
        row = self.row()
        self.assertEqual(row["presentation_state"], self.service.secrets.digest("vid-state", state))
        self.assertEqual(row["presentation_request_id"], request_id)
        self.assertNotIn(b"openid-vc", row["presentation_enc"])
        self.assertNotIn(IDENTITY_PROFILE["userPrincipalName"].encode(), row["profile_enc"])
        self.assertGreater(aware(row["expires_at"]), utcnow() + timedelta(minutes=14))
        # A repeated sign-in while presenting never creates another chargeable request.
        self.assertEqual(self.service.linked_sign_in(token, self.ip, self.actor)["linked"]["status"], "presenting")
        self.assertEqual(len(self.gateway.presentation_calls), 1)
        self.assertEqual(self.events()[-2:], ["linked_signed_in", "presentation_requested"])

    def test_sign_in_rejects_other_stale_or_ineligible_identity_accounts(self):
        cases = (
            ("other account", {"oid": APPROVER}, lambda: None, 403),
            ("stale sign-in", {"iat": int(time.time()) - 3600}, lambda: None, 401),
            ("missing sign-in time", {"iat": None}, lambda: None, 401),
            ("identity disabled", {}, lambda: self.gateway.identity_person.update(accountEnabled=False), 403),
            ("identity outside its group", {}, lambda: setattr(self.gateway, "identity_members", set()), 403),
            ("identity without surname", {}, lambda: self.gateway.identity_person.update(surname=" "), 403),
            ("business account unlinked", {}, lambda: setattr(self.gateway, "linked_members", set()), 403),
            ("link changed", {}, lambda: setattr(self.gateway, "linked_target", APPROVER), 403),
        )
        for label, change, arrange, status in cases:
            with self.subTest(label):
                self.reset_state()
                _, token = self.start()
                arrange()
                with self.assertRaises(HTTPException) as caught:
                    self.service.linked_sign_in(token, self.ip, {**self.actor, **change})
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(self.gateway.presentation_calls, [])
                self.assertEqual(self.service.session(token)["linked"]["status"], "available")

    def test_presentation_request_failures_are_bounded(self):
        self.gateway.fail_presentation = True
        _, token = self.start()
        for _ in range(3):
            with self.assertRaises(HTTPException) as caught:
                self.service.linked_sign_in(token, self.ip, self.actor)
            self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(self.service.session(token)["linked"], {"status": "exhausted", "attempts_left": 0, "provider": "AU10TIX"})
        with self.assertRaises(HTTPException) as caught:
            self.service.linked_sign_in(token, self.ip, self.actor)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(len(self.gateway.presentation_calls), 3)

    def test_verified_presentation_issues_tap_for_the_business_account_without_approval(self):
        token, state, request_id = self.presenting()
        retrieved = {"requestId": request_id, "requestStatus": "request_retrieved", "state": state}
        self.assertIsNone(self.service.presentation_callback(retrieved))
        self.assertEqual(self.service.session(token)["linked"]["status"], "retrieved")
        workflow = self.service.presentation_callback(verified_callback(state, request_id))
        self.assertEqual(self.row()["stage"], "issuing")
        self.assertIsNone(self.service.presentation_callback(verified_callback(state, request_id)))
        self.service.issue_linked(workflow)
        self.service.issue_linked(workflow)
        session = self.service.session(token)
        self.assertEqual(session["stage"], "approved")
        self.assertEqual(session["tap"], TAP)
        self.assertEqual(self.gateway.tap_targets, [APPLICANT])
        item = self.service.approvals()["items"][0]
        self.assertEqual((item["stage"], item["approver_name"], item["contact_label"]),
                         ("approved", "自動発行（本人確認用アカウント）", "本人確認用アカウント（Verified ID・Face Check）"))
        bodies = [body for _, _, body in self.gateway.mail_calls]
        self.assertTrue(any("Verified ID による本人確認が完了" in body for body in bodies))
        self.assertTrue(all(TAP not in body for body in bodies))
        for event in ("presentation_retrieved", "linked_verified", "approved", "linked_issued_notification_sent"):
            self.assertIn(event, self.events())
        row = self.row()
        self.assertIsNone(row["presentation_state"])
        self.assertIsNone(row["presentation_enc"])
        self.assertEqual(row["approver_oid"], IDENTITY)

    def test_unacceptable_presentations_are_rejected_and_can_be_retried(self):
        cases = {
            "issuer": {"issuer": "did:web:other.example.test"},
            "type": {"type": ["VerifiableCredential", "VerifiedEmployee"]},
            "revoked": {"credentialState": {"revocationStatus": "REVOKED"}},
            "low face score": {"faceCheck": {"matchConfidenceScore": 50}},
            "missing face check": {"faceCheck": None},
            "expired credential": {"expirationDate": "2020-01-01T00:00:00Z"},
            "other person": {"claims": {"firstName": "花子", "lastName": "佐藤"}},
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.reset_state()
                token, state, request_id = self.presenting()
                self.assertIsNone(self.service.presentation_callback(verified_callback(state, request_id, **change)))
                session = self.service.session(token)
                self.assertEqual(session["stage"], "contact")
                self.assertEqual(session["linked"], {"status": "failed", "attempts_left": 2, "provider": "AU10TIX"})
                self.assertIn("Verified ID の確認に失敗しました", session["reason"])
                self.assertIn("AU10TIX の Verified ID", session["reason"])
                self.assertEqual(self.gateway.tap_calls, 0)
        self.reset_state()
        token, state, request_id = self.presenting()
        body = verified_callback(state, request_id)
        body["verifiedCredentialsData"] *= 2
        self.assertIsNone(self.service.presentation_callback(body))
        self.assertEqual(self.service.session(token)["linked"]["status"], "failed")
        result = self.service.linked_sign_in(token, self.ip, self.actor)
        self.assertEqual(result["linked"]["status"], "presenting")
        self.assertEqual(len(set(self.gateway.presentation_calls)), 2)
        error = {"requestId": "request-2-0000", "requestStatus": "presentation_error",
                 "state": self.gateway.presentation_calls[-1], "error": {"code": "claimValidationError"}}
        self.assertIsNone(self.service.presentation_callback(error))
        self.assertEqual(self.service.session(token)["linked"], {"status": "failed", "attempts_left": 1, "provider": "AU10TIX"})

    def test_callbacks_for_unknown_state_or_request_are_ignored(self):
        token, state, request_id = self.presenting()
        for body in (verified_callback("unknown-state-" * 3, request_id), verified_callback(state, "request-9-0000"),
                     {"requestStatus": "presentation_verified"},
                     {"state": state, "requestId": request_id, "requestStatus": "unexpected"}):
            self.assertIsNone(self.service.presentation_callback(body))
        self.assertEqual(self.service.session(token)["linked"]["status"], "presenting")
        self.assertEqual(self.row()["stage"], "contact")

    def test_expired_presentation_can_be_restarted_and_late_results_are_ignored(self):
        token, state, request_id = self.presenting()
        self.change(presentation_expires_at=utcnow() - timedelta(seconds=1))
        self.assertEqual(self.service.session(token)["linked"], {"status": "expired", "attempts_left": 2, "provider": "AU10TIX"})
        self.assertIsNone(self.service.presentation_callback(verified_callback(state, request_id)))
        self.assertEqual(self.service.linked_sign_in(token, self.ip, self.actor)["linked"]["status"], "presenting")

    def test_issuance_revalidates_the_link_and_identity_account(self):
        for label, arrange in (("identity outside its group", lambda: setattr(self.gateway, "identity_members", set())),
                               ("link changed", lambda: setattr(self.gateway, "linked_target", APPROVER)),
                               ("business account unlinked", lambda: setattr(self.gateway, "linked_members", set()))):
            with self.subTest(label):
                self.reset_state()
                token, state, request_id = self.presenting()
                workflow = self.service.presentation_callback(verified_callback(state, request_id))
                arrange()
                self.service.issue_linked(workflow)
                self.assertEqual(self.service.session(token)["stage"], "failed")
                self.assertEqual(self.gateway.tap_calls, 0)

    def test_route_b_still_works_for_a_linked_account(self):
        request_id, token = self.pending()
        approval = self.service.decision(request_id, "approve", "", ACTOR)
        self.assertEqual(approval["stage"], "approved")
        self.assertEqual(self.service.session(token)["tap"], TAP)

    def test_leaving_route_c_closes_its_request_and_ignores_late_results(self):
        token, state, request_id = self.presenting()
        result = self.service.send_code(token, self.ip, self.service.session(token)["contacts"][0]["id"])
        self.assertEqual(result["stage"], "verify")
        self.service.verify(token, self.ip, self.gateway.otp_calls[-1][1])
        row = self.row()
        self.assertEqual((row["stage"], row["linked_status"], row["presentation_state"]), ("pending", "closed", None))
        self.assertIsNone(self.service.presentation_callback(verified_callback(state, request_id)))
        self.assertEqual(self.gateway.tap_calls, 0)
        self.reset_state()
        token, state, request_id = self.presenting()
        self.service.reset(token, self.ip)
        row = self.row()
        self.assertEqual((row["stage"], row["linked_status"], row["presentation_state"]), ("expired", "closed", None))
        self.assertIsNone(self.service.presentation_callback(verified_callback(state, request_id)))
        # An abandoned presentation never keeps matching the periodic cleanup.
        self.change(expires_at=utcnow() - timedelta(minutes=1), presentation_expires_at=utcnow() - timedelta(minutes=1))
        for _ in range(3):
            self.service.sweep()
        self.assertEqual(self.events().count("presentation_expired"), 0)
        self.assertEqual(self.row()["linked_status"], "closed")


class IdentityNameMatchTests(unittest.TestCase):
    def test_accepts_order_width_and_full_name_variants(self):
        for given, surname, claims in (
            ("太郎", "山田", {"firstName": "太郎", "lastName": "山田"}),
            ("太郎", "山田", {"firstName": "山田", "lastName": "太郎"}),
            ("TARO", "YAMADA", {"firstName": "Taro", "lastName": "Yamada"}),
            ("Taro", "Yamada", {"firstName": "ＴＡＲＯ", "lastName": "ＹＡＭＡＤＡ"}),
            ("Maria", "Garcia", {"firstName": "Maria Elena", "lastName": "Garcia Lopez"}),
            ("太郎", "山田", {"fullName": "山田　太郎"}),
            ("太郎", "山田", {"firstName": "山田太郎", "lastName": ""}),
        ):
            with self.subTest(claims=claims):
                self.assertTrue(identity_names_match(given, surname, claims))

    def test_rejects_other_or_incomplete_names(self):
        for given, surname, claims in (
            ("太郎", "山田", {"firstName": "花子", "lastName": "山田"}),
            ("太郎", "山田", {"firstName": "太郎"}),
            ("", "山田", {"firstName": "", "lastName": "山田"}),
            ("太郎", "山田", {}),
            ("Taro", "Yamada", {"firstName": "Taro", "lastName": "Yamadas"}),
            ("太郎", "山田", {"firstName": 1, "lastName": ["山田"]}),
        ):
            with self.subTest(claims=claims):
                self.assertFalse(identity_names_match(given, surname, claims))


class LinkedConfigurationTests(unittest.TestCase):
    def test_route_c_settings_are_validated_without_affecting_other_routes(self):
        self.assertEqual(linked_configuration_errors(config(**LINKED_SETTINGS)), [])
        for change, error in (
            ({"brew_linked_group_id": "not-a-group"}, "BREW_LINKED_GROUP_ID"),
            ({"brew_linked_identity_group_id": LINKED_GROUP},
             "BREW_LINKED_GROUP_ID and BREW_LINKED_IDENTITY_GROUP_ID must be separate groups"),
            ({"brew_linked_attribute_set": "Brew Recovery"}, "BREW_LINKED_ATTRIBUTE_SET"),
            ({"brew_linked_attribute_name": ""}, "BREW_LINKED_ATTRIBUTE_NAME"),
            ({"brew_vid_authority": "https://verifier.example.test"}, "BREW_VID_AUTHORITY"),
            ({"brew_vid_accepted_issuer": ""}, "BREW_VID_ACCEPTED_ISSUER"),
            ({"brew_vid_credential_type": "Verified Identity"}, "BREW_VID_CREDENTIAL_TYPE"),
            ({"brew_vid_callback_url": "http://callback.example.test/api/brew/vid/callback"}, "BREW_VID_CALLBACK_URL"),
            ({"brew_vid_callback_url": "https://callback.example.test/api/brew/vid/callback?x=1"},
             "BREW_VID_CALLBACK_URL"),
            ({"brew_vid_callback_key": "short"}, "BREW_VID_CALLBACK_KEY"),
            ({"brew_vid_face_check_threshold": 49}, "BREW_VID_FACE_CHECK_THRESHOLD"),
        ):
            with self.subTest(change=change):
                self.assertIn(error, linked_configuration_errors(config(**{**LINKED_SETTINGS, **change})))
        self.assertEqual(configuration_errors(config(**{**LINKED_SETTINGS, "brew_vid_callback_key": ""})), [])

    def test_verified_id_wire_contract_without_network(self):
        cfg = config(**LINKED_SETTINGS)
        requests = []
        real_client = httpx.Client

        def respond(request):
            requests.append(request)
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(200, json={"access_token": "test-vid-token", "expires_in": 3600})
            if request.url.host == "verifiedid.did.msidentity.com":
                return httpx.Response(201, json={"requestId": "0a1b2c3d-0000-4000-8000-000000000000",
                                                 "url": "openid-vc://?request_uri=https://verifiedid.example.test/x",
                                                 "expiry": int(time.time()) + 300,
                                                 "qrCode": "data:image/png;base64,iVBORw0KGgo="})
            return httpx.Response(200, json={"id": APPLICANT, "customSecurityAttributes": {
                "BrewRecovery": {"@odata.type": "#microsoft.graph.customSecurityAttributeValue",
                                 "LinkedIdentityObjectId": IDENTITY.upper()}}})

        with patch("app.brew.gateway.httpx.Client",
                   side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs)):
            gateway = Gateway(cfg)
            self.assertEqual(gateway.linked_identity(APPLICANT), IDENTITY)
            presentation = gateway.create_presentation("state-value")
            gateway.create_presentation("state-value-2")
        self.assertEqual(presentation["request_id"], "0a1b2c3d-0000-4000-8000-000000000000")
        lookup = next(request for request in requests if request.url.host == "graph.microsoft.com")
        self.assertEqual(lookup.url.params["$select"], "id,customSecurityAttributes")
        tokens = [request for request in requests if request.url.host == "login.microsoftonline.com"]
        self.assertTrue(any(b"3db474b9-6a0c-4840-96ac-1fceb342124f%2F.default" in request.content for request in tokens))
        self.assertEqual(sum(b"3db474b9" in request.content for request in tokens), 1)
        issued = [request for request in requests if request.url.host == "verifiedid.did.msidentity.com"]
        body = json.loads(issued[0].content)
        self.assertEqual(body["authority"], "did:web:verifier.example.test")
        self.assertEqual(body["callback"], {"url": LINKED_SETTINGS["brew_vid_callback_url"], "state": "state-value",
                                            "headers": {"api-key": CALLBACK_KEY}})
        credential = body["requestedCredentials"][0]
        self.assertEqual((credential["type"], credential["acceptedIssuers"]),
                         ("VerifiedIdentity", ["did:web:www.au10tix-vid.com"]))
        self.assertEqual(credential["configuration"]["validation"]["faceCheck"],
                         {"sourcePhotoClaimName": "photo", "matchConfidenceThreshold": 70})
        self.assertFalse(credential["configuration"]["validation"]["allowRevoked"])
        self.assertTrue(body["includeQRCode"])

    def test_partner_name_and_photo_claim_follow_the_accepted_issuer(self):
        for issuer, name, photo in (("did:web:www.au10tix-vid.com", "AU10TIX", "photo"),
                                    ("did:web:identity.1kosmos.net", "1Kosmos", "photo"),
                                    ("did:web:entra-global-payasyougo.us.did.idemia.io", "IDEMIA", "portrait"),
                                    ("did:web:custom.example.test", "Verified ID", "photo")):
            with self.subTest(issuer=issuer):
                cfg = config(**{**LINKED_SETTINGS, "brew_vid_accepted_issuer": issuer})
                self.assertEqual(idv_partner(cfg), (name, photo))
                gateway = Gateway(cfg)
                gateway._verified_id_cache = ("token", float("inf"))
                sent = []
                real_client = httpx.Client

                def respond(request):
                    sent.append(json.loads(request.content))
                    return httpx.Response(201, json={"requestId": "0a1b2c3d-0000-4000-8000-000000000000",
                                                     "url": "openid-vc://?request_uri=https://x.example.test/r",
                                                     "expiry": int(time.time()) + 300})

                with patch("app.brew.gateway.httpx.Client",
                           side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs)):
                    gateway.create_presentation("state")
                credential = sent[0]["requestedCredentials"][0]
                self.assertEqual(credential["acceptedIssuers"], [issuer])
                self.assertEqual(credential["configuration"]["validation"]["faceCheck"]["sourcePhotoClaimName"], photo)

    def test_invalid_verified_id_responses_are_provider_errors(self):
        gateway = Gateway(config(**LINKED_SETTINGS))
        gateway._verified_id_cache = ("token", float("inf"))
        real_client = httpx.Client
        for response in ({"requestId": "x", "url": "openid-vc://a", "expiry": 1},
                         {"requestId": "0a1b2c3d-0000", "url": "https://evil.example.test", "expiry": 1},
                         {"requestId": "0a1b2c3d-0000", "url": "openid-vc://a", "expiry": 1, "qrCode": "javascript:x"}):
            with self.subTest(response=response), patch(
                    "app.brew.gateway.httpx.Client",
                    side_effect=lambda **kwargs: real_client(
                        transport=httpx.MockTransport(lambda request: httpx.Response(201, json=response)), **kwargs)):
                with self.assertRaises(ProviderError) as caught:
                    gateway.create_presentation("state")
                self.assertEqual(caught.exception.operation, "verified_id_request")
        with patch.object(gateway, "_request", return_value={"customSecurityAttributes": {
                "BrewRecovery": {"LinkedIdentityObjectId": "not-a-guid"}}}):
            with self.assertRaises(ProviderError):
                gateway.linked_identity(APPLICANT)
        with patch.object(gateway, "_request", return_value={"customSecurityAttributes": None}):
            self.assertIsNone(gateway.linked_identity(APPLICANT))


class LinkedRouteTests(RouteFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.settings_patch.stop()
        self.cfg = config(**LINKED_SETTINGS)
        self.settings_patch = patch.object(routes, "settings", self.cfg)
        self.settings_patch.start()
        self.service = BrewService(self.engine, self.cfg, self.gateway)
        self.gateway.linked_members = {APPLICANT}
        self.payload = {**self.payload, "oid": IDENTITY, "iat": int(time.time())}

    def start_session(self):
        response = self.client.post("/api/brew/start", headers=self.headers,
                                    json={"upn": PROFILE["userPrincipalName"], "given_name": "Test", "surname": "Applicant"})
        self.assertEqual(response.json()["linked"]["status"], "available")

    def sign_in(self):
        with patch.object(routes, "_verify_token", return_value=self.payload):
            return self.client.post("/api/brew/linked", json={},
                                    headers={**self.headers, "Authorization": "Bearer identity-token"})

    def callback(self, body, key=CALLBACK_KEY):
        return self.client.post("/api/brew/vid/callback", json=body, headers={"api-key": key})

    def test_linked_sign_in_then_callback_issues_the_tap(self):
        self.start_session()
        response = self.sign_in()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["linked"]["status"], "presenting")
        state = self.gateway.presentation_calls[-1]
        retrieved = {"requestId": "request-1-0000", "requestStatus": "request_retrieved", "state": state}
        self.assertEqual(self.callback(retrieved, key="x" * 43).status_code, 401)
        self.assertEqual(self.callback(retrieved).status_code, 200)
        response = self.callback(verified_callback(state, "request-1-0000"))
        self.assertEqual(response.status_code, 200)
        for key, value in SECURITY_HEADERS.items():
            self.assertEqual(response.headers[key], value)
        session = self.client.get("/api/brew/session").json()
        self.assertEqual(session["stage"], "approved")
        self.assertEqual(session["tap"], TAP)
        self.assertEqual(self.gateway.tap_targets, [APPLICANT])

    def test_linked_sign_in_requires_browser_headers_session_and_bearer(self):
        self.assertEqual(self.client.post("/api/brew/linked", json={}).status_code, 403)
        self.assertEqual(self.sign_in().status_code, 401)
        self.start_session()
        self.assertEqual(self.client.post("/api/brew/linked", headers=self.headers, json={}).status_code, 401)
        self.assertEqual(self.gateway.presentation_calls, [])

    def test_callback_rejects_bad_bodies_and_is_absent_when_route_c_is_off(self):
        headers = {"api-key": CALLBACK_KEY, "Content-Type": "application/json"}
        oversized = self.client.post("/api/brew/vid/callback", content=b"x" * (routes.CALLBACK_MAX_BYTES + 1),
                                     headers=headers)
        self.assertEqual(oversized.status_code, 413)
        for content in (b"[1]", b"{", "{\"state\": \"\u00e9\"".encode()):
            self.assertEqual(self.client.post("/api/brew/vid/callback", content=content, headers=headers).status_code, 400)
        self.assertEqual(self.callback({}).status_code, 200)
        self.cfg.brew_linked_enabled = False
        self.assertEqual(self.callback({}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
