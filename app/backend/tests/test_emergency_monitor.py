"""Offline tests: python -m unittest discover -s tests -p "test_emergency_monitor*.py" -v.

Optional EMERGENCY_MONITOR_TEST_DATABASE_URL runs the PostgreSQL tests in a
uniquely named disposable schema. All Graph/token/email operations remain fake.
"""
from __future__ import annotations

import copy
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import httpx
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, insert, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

from app.emergency_monitor import graph, routes, worker
from app.emergency_monitor.graph import Certificate, GraphReader, GraphSender, TokenClient, continuation_query
from app.emergency_monitor.locking import LockLost
from app.emergency_monitor.normalize import directory_related, normalize
from app.emergency_monitor.schema import attempts, events, metadata, notifications, sources, state
from app.emergency_monitor.service import MAX_ATTEMPTS, MonitorService, backoff, year_ago
from app.emergency_monitor.settings import MonitorError, MonitorSettings, address, guid
from app.emergency_monitor.status import get_snapshot, is_healthy

TENANT = "11111111-1111-4111-8111-111111111111"
TARGET = "22222222-2222-4222-8222-222222222222"
READER = "33333333-3333-4333-8333-333333333333"
SENDER = "44444444-4444-4444-8444-444444444444"
OTHER = "55555555-5555-4555-8555-555555555555"
UPN = "emergency@example.test"
NOW = datetime(2026, 9, 19, 12, tzinfo=timezone.utc)


def config(**changes):
    values = dict(
        enabled=True, environment="production", database_url="postgresql+psycopg://test:test@localhost/test",
        tenant_id=TENANT, target_user_id=TARGET, target_upn=UPN, reader_client_id=READER,
        reader_certificate_path="reader.crt", reader_private_key_path="reader.key",
        notifications_enabled=True, sender_client_id=SENDER, sender_certificate_path="sender.crt",
        sender_private_key_path="sender.key", mail_from="sender@example.test",
        email_to="operator@example.test", teams_email_to="channel@example.test",
    )
    values.update(changes)
    return MonitorSettings(_env_file=None, **values)


def sign_in(**changes):
    values = dict(id="signin-1", userId=TARGET, userPrincipalName=UPN,
                  createdDateTime=(NOW - timedelta(minutes=5)).isoformat(),
                  ipAddress="192.0.2.10", appDisplayName="Example application",
                  isInteractive=True, status={"errorCode": 0})
    values.update(changes)
    return values


def audit(**changes):
    values = dict(id="audit-1", activityDateTime=(NOW - timedelta(minutes=4)).isoformat(),
                  activityDisplayName="Update user", result="success",
                  initiatedBy={"user": {"id": OTHER, "userPrincipalName": "admin@example.test"}},
                  targetResources=[{"id": TARGET, "type": "User", "modifiedProperties": []}])
    values.update(changes)
    return values


class FakeReader:
    def __init__(self):
        self.calls = []
        self.records = {"sign_ins": [sign_in()], "directory_audits": []}
        self.actions = {"sign_ins": [], "directory_audits": []}

    def page(self, source, target, start, end, continuation):
        self.calls.append((source, target, start, end, continuation))
        action = self.actions[source].pop(0) if self.actions[source] else (self.records[source], None)
        if isinstance(action, Exception):
            raise action
        return copy.deepcopy(action)


class FakeSender:
    def __init__(self):
        self.calls = []
        self.errors = {}

    def send(self, recipient, event):
        self.calls.append((recipient, event))
        if recipient in self.errors:
            raise self.errors[recipient]


class Fixture:
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool,
                                    connect_args={"check_same_thread": False})
        metadata.create_all(self.engine)
        self.cfg = config()
        self.now = NOW
        self.reader = FakeReader()
        self.sender = FakeSender()
        self.service = MonitorService(self.engine, self.cfg, self.reader, sender=self.sender, clock=lambda: self.now)
        self.service.initialize()

    def tearDown(self):
        self.engine.dispose()

    def rows(self, table):
        with self.engine.connect() as cn:
            return [dict(row) for row in cn.execute(select(table)).mappings()]

    def snapshot(self, **kwargs):
        return get_snapshot(self.engine, enabled=True, now=self.now, **kwargs)

    def restart(self, **kwargs):
        self.service = MonitorService(self.engine, self.cfg, self.reader, sender=self.sender,
                                      clock=lambda: self.now, **kwargs)
        self.service.initialize()


class SettingsTests(unittest.TestCase):
    def test_isolated_settings_and_safe_repr(self):
        self.assertIsNone(MonitorSettings.model_config["env_file"])
        self.assertEqual(MonitorSettings.model_config["env_prefix"], "EMERGENCY_MONITOR_")
        cfg = config(database_url="postgresql://test:credential-marker@localhost/db")
        self.assertNotIn("credential-marker", repr(cfg))
        self.assertNotIn("reader.key", repr(cfg))
        cfg.validate_reader()
        cfg.validate_sender()

    def test_active_worker_requires_production_and_postgresql(self):
        for changes in ({"environment": "staging"}, {"environment": "Production"},
                        {"database_url": "sqlite://"}, {"database_url": "credential-invalid-url"},
                        {"tenant_id": "bad"}, {"target_user_id": ""}, {"reader_client_id": "bad"},
                        {"target_upn": "target@example.test\n"}):
            with self.subTest(changes=changes), self.assertRaises(MonitorError):
                config(**changes).validate_reader()

    def test_sender_identity_and_credentials_must_differ(self):
        for changes in ({"sender_client_id": READER}, {"sender_private_key_path": "reader.key"},
                        {"sender_certificate_path": ""}, {"mail_from": "a@example.test,b@example.test"},
                        {"teams_email_to": "operator@example.test"}):
            with self.subTest(changes=changes), self.assertRaises(MonitorError):
                config(**changes).validate_sender()

    def test_guid_and_single_address_validation(self):
        self.assertEqual(guid(TARGET.upper()), TARGET)
        for value in ("{"+TARGET+"}", TARGET.replace("-", ""), "00000000-0000-0000-0000-000000000000"):
            with self.subTest(value=value), self.assertRaises(MonitorError):
                guid(value)
        for value in ("X <a@example.test>", "a@example.test;b@example.test", "a@-example.test",
                      "a@example.test\r\nBcc: b@example.test", ".a@example.test", "a..b@example.test"):
            with self.subTest(value=value), self.assertRaises(MonitorError):
                address(value)

    def test_disabled_worker_ignores_other_configuration_and_does_no_io(self):
        with patch.dict(os.environ, {"EMERGENCY_MONITOR_ENABLED": "false",
                                    "EMERGENCY_MONITOR_DATABASE_URL": "not-a-url",
                                    "EMERGENCY_MONITOR_NOTIFICATIONS_ENABLED": "invalid"}), \
                patch.object(worker, "MonitorSettings") as settings, \
                patch.object(worker, "create_engine") as engine, \
                patch.object(worker, "Certificate") as certificate:
            self.assertEqual(worker.main(["--once"]), 0)
            settings.assert_not_called()
            engine.assert_not_called()
            certificate.assert_not_called()

    def test_configuration_error_logs_never_echo_values(self):
        with patch.dict(os.environ, {"EMERGENCY_MONITOR_ENABLED": "true",
                                    "EMERGENCY_MONITOR_NOTIFICATIONS_ENABLED": "credential-marker"}), \
                self.assertLogs("mountain.emergency_monitor", level="ERROR") as logged:
            self.assertEqual(worker.main(["--once"]), 1)
        self.assertNotIn("credential-marker", str(logged.output))
        self.assertIn("configuration_invalid", str(logged.output))

    def test_unexpected_fault_exits_nonzero_sanitized(self):
        with patch.dict(os.environ, {"EMERGENCY_MONITOR_ENABLED": "true"}), \
                patch.object(worker, "MonitorSettings", return_value=config()), \
                patch.object(worker, "run", side_effect=RuntimeError("credential-marker")), \
                self.assertLogs("mountain.emergency_monitor", level="ERROR") as logged:
            self.assertEqual(worker.main(["--once"]), 1)
        self.assertNotIn("credential-marker", str(logged.output))
        self.assertIn("unexpected_fault", str(logged.output))


class NormalizationTests(unittest.TestCase):
    def test_confirmed_interactive_signin_scope_only(self):
        self.assertIsNone(normalize(sign_in(userId=OTHER), "sign_ins", TARGET, UPN, NOW))
        self.assertIsNone(normalize(sign_in(isInteractive=False), "sign_ins", TARGET, UPN, NOW))
        self.assertEqual(normalize(sign_in(), "sign_ins", TARGET, UPN, NOW)["activity"], "Interactive sign-in")
        without_property = sign_in()
        del without_property["isInteractive"]
        self.assertIsNotNone(normalize(without_property, "sign_ins", TARGET, UPN, NOW))

    def test_directory_actor_target_and_nested_structured_references(self):
        for record in (
            audit(),
            audit(targetResources=[], initiatedBy={"user": {"id": TARGET}}),
            audit(targetResources=[{"id": OTHER, "type": "Group", "modifiedProperties": [
                {"oldValue": json.dumps({"members": [{"id": TARGET.upper()}]}), "newValue": "[]"}]}]),
            audit(targetResources=[{"id": OTHER, "modifiedProperties": [
                {"oldValue": "null", "newValue": json.dumps({"userPrincipalName": UPN.upper()})}]}]),
        ):
            with self.subTest(record=record):
                self.assertTrue(directory_related(record, TARGET, UPN))
                self.assertIsNotNone(normalize(record, "directory_audits", TARGET, UPN, NOW))

    def test_plaintext_properties_do_not_block_confirmed_actor_or_target(self):
        properties = [
            {"displayName": "DisplayName", "oldValue": "Emergency administrator", "newValue": "Emergency account"},
            {"displayName": "UserPrincipalName", "oldValue": UPN, "newValue": UPN.upper()},
            {"displayName": "Description", "oldValue": "[ordinary display text", "newValue": "not-json"},
            {"displayName": "Members", "oldValue": '{"id":"' + TARGET, "newValue": None},
        ]
        for actor_id, resource_id in ((TARGET, OTHER), (OTHER, TARGET)):
            record = audit(initiatedBy={"user": {"id": actor_id}},
                           targetResources=[{"id": resource_id, "type": "User", "modifiedProperties": properties}])
            with self.subTest(actor_id=actor_id, resource_id=resource_id):
                self.assertTrue(directory_related(record, TARGET, UPN))
                self.assertIsNotNone(normalize(record, "directory_audits", TARGET, UPN, NOW))

    def test_exact_unquoted_guid_and_upn_are_references(self):
        for field in ("oldValue", "newValue"):
            for value in (TARGET, TARGET.upper(), UPN, UPN.upper()):
                record = audit(targetResources=[{"id": OTHER, "type": "Group", "modifiedProperties": [
                    {"oldValue": "Ordinary plaintext", "newValue": "Previous display name"},
                    {field: value},
                ]}])
                with self.subTest(field=field, value=value):
                    self.assertTrue(directory_related(record, TARGET, UPN))

    def test_unrelated_plaintext_and_damaged_non_target_json_are_discarded(self):
        for value in ("A normal display name", "prefix-"+TARGET, UPN+".invalid",
                      '{"name": "unrelated"', "[ordinary text]", "old@example.test"):
            record = audit(targetResources=[{"id": OTHER, "modifiedProperties": [{"newValue": value}]}])
            with self.subTest(value=value):
                self.assertFalse(directory_related(record, TARGET, UPN))
                self.assertIsNone(normalize(record, "directory_audits", TARGET, UPN, NOW))

    def test_only_ambiguous_structured_target_link_is_explicit_uncertainty(self):
        for value in ('{"id":"' + TARGET, '["' + UPN, '"' + TARGET):
            record = audit(targetResources=[{"id": OTHER, "modifiedProperties": [{"newValue": value}]}])
            with self.subTest(value=value), self.assertRaises(MonitorError) as caught:
                directory_related(record, TARGET, UPN)
            self.assertEqual(caught.exception.code, "collection_reference_uncertain")

    def test_valid_reference_elsewhere_resolves_malformed_structured_potential_link(self):
        record = audit(targetResources=[
            {"id": OTHER, "modifiedProperties": [{"newValue": '{"id":"' + TARGET}]},
            {"id": OTHER, "modifiedProperties": [{"newValue": json.dumps({"member": TARGET})}]},
        ])
        self.assertTrue(directory_related(record, TARGET, UPN))

    def test_unrelated_global_policy_and_substrings_are_excluded(self):
        record = audit(targetResources=[{"id": OTHER, "modifiedProperties": [
            {"oldValue": "null", "newValue": json.dumps(["prefix-"+TARGET, UPN+".invalid"])}]}])
        self.assertFalse(directory_related(record, TARGET, UPN))
        self.assertIsNone(normalize(record, "directory_audits", TARGET, UPN, NOW))
        self.assertIsNone(normalize({"targetResources": [], "activityDisplayName": "Global policy change"},
                                    "directory_audits", TARGET, UPN, NOW))

    def test_related_malformed_record_is_failure(self):
        cases = [("sign_ins", sign_in(id="")), ("sign_ins", sign_in(status=None)),
                 ("sign_ins", sign_in(createdDateTime="2026-09-19")),
                 ("directory_audits", audit(activityDateTime="broken")),
                 ("directory_audits", audit(targetResources=[{"id": TARGET, "modifiedProperties": [
                     {"newValue": {"not": "a Graph string"}}]}])),
                 ("directory_audits", audit(targetResources=[{"id": TARGET, "modifiedProperties": [
                     {"oldValue": 42, "newValue": "plaintext"}]}])),
                 ("directory_audits", audit(targetResources=[{"id": OTHER, "modifiedProperties": [
                     {"newValue": '{"id":"' + TARGET}]}]))]
        for source, record in cases:
            with self.subTest(source=source, record=record), self.assertRaises(MonitorError):
                normalize(record, source, TARGET, UPN, NOW)

    def test_only_short_normalized_fields_survive(self):
        record = sign_in(appDisplayName="x"*1000, providerSecret="credential-marker",
                         status={"errorCode": 53003, "failureReason": "raw error https://example.test/token"})
        normalized = normalize(record, "sign_ins", TARGET, UPN, NOW)
        self.assertEqual(len(normalized["app_display_name"]), 256)
        self.assertNotIn("credential-marker", json.dumps(normalized, default=str))
        self.assertNotIn("raw error", json.dumps(normalized, default=str))
        self.assertEqual(normalized["outcome"], "failure")


class GraphTests(unittest.TestCase):
    def reader(self, handler):
        tokens = MagicMock()
        tokens.token.return_value = "opaque-token"
        return GraphReader(tokens, client=httpx.Client(transport=httpx.MockTransport(handler)))

    def test_nextlink_origin_and_collection_are_exact(self):
        good = "https://graph.microsoft.com/v1.0/auditLogs/signIns?$skiptoken=opaque"
        self.assertEqual(continuation_query(good, "sign_ins"), "$skiptoken=opaque")
        for bad in (
            good.replace("https:", "http:"), good.replace("graph.microsoft.com", "graph.microsoft.com.evil.test"),
            good.replace("graph.microsoft.com", "user@graph.microsoft.com"),
            good.replace("graph.microsoft.com", "graph.microsoft.com:443"),
            good.replace("/signIns", "/directoryAudits"), good + "#fragment",
            good.replace("/v1.0", "/beta"), "\n"+good, good.replace("graph.microsoft.com", "GRAPH.MICROSOFT.COM"),
            good.replace("/signIns", "/%73ignIns"), good.replace("/signIns", "/signIns/"),
        ):
            with self.subTest(bad=bad), self.assertRaises(MonitorError):
                continuation_query(bad, "sign_ins")

    def test_directory_query_is_time_bounded_tenant_wide(self):
        requests = []
        reader = self.reader(lambda request: requests.append(request) or httpx.Response(200, json={"value": []}))
        reader.page("directory_audits", TARGET, NOW-timedelta(hours=24), NOW)
        params = requests[0].url.params
        self.assertNotIn("targetResources", params["$filter"])
        self.assertIn("activityDateTime ge", params["$filter"])
        self.assertIn("activityDateTime le", params["$filter"])
        self.assertEqual(params["$top"], "100")
        reader.close()

    def test_reader_does_not_follow_redirects(self):
        requests = []
        reader = self.reader(lambda request: requests.append(request) or httpx.Response(
            302, headers={"Location": "https://other.example.test/stolen"}))
        with self.assertRaises(MonitorError):
            reader.page("sign_ins", TARGET, NOW, NOW)
        self.assertEqual(len(requests), 1)
        reader.close()

    def test_reader_rejects_malformed_nextlink_and_payload(self):
        for payload in ({"value": None}, {"value": [], "@odata.nextLink": []},
                        {"value": [], "@odata.nextLink": ""},
                        {"value": [], "@odata.nextLink": "https://evil.example.test/"}):
            reader = self.reader(lambda request: httpx.Response(200, json=payload))
            with self.subTest(payload=payload), self.assertRaises(MonitorError):
                reader.page("sign_ins", TARGET, NOW, NOW)
            reader.close()

    def test_reader_retry_after_and_cursor_expiry(self):
        reader = self.reader(lambda request: httpx.Response(429, headers={"Retry-After": "900"}, text="secret error"))
        with self.assertRaises(MonitorError) as caught:
            reader.page("sign_ins", TARGET, NOW, NOW)
        self.assertEqual(caught.exception.retry_after, 900)
        self.assertNotIn("secret", str(caught.exception))
        reader.close()
        reader = self.reader(lambda request: httpx.Response(410))
        with self.assertRaises(MonitorError) as caught:
            reader.page("sign_ins", TARGET, NOW, NOW, "$skiptoken=expired")
        self.assertEqual(caught.exception.code, "collection_cursor_expired")
        reader.close()

    def test_sender_accepts_only_202_and_uses_single_recipient(self):
        event = normalize(sign_in(), "sign_ins", TARGET, UPN, NOW)
        for status in (200, 201, 202, 204, 302, 403, 429, 500):
            requests = []
            tokens = MagicMock()
            tokens.token.return_value = "opaque"
            sender = GraphSender(tokens, "sender@example.test", client=httpx.Client(
                transport=httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(status))))
            with self.subTest(status=status):
                if status == 202:
                    sender.send("recipient@example.test", event)
                else:
                    with self.assertRaises(MonitorError):
                        sender.send("recipient@example.test", event)
                payload = json.loads(requests[0].content)
                self.assertEqual(payload["message"]["toRecipients"],
                                 [{"emailAddress": {"address": "recipient@example.test"}}])
                self.assertEqual(requests[0].url.path, "/v1.0/users/sender@example.test/sendMail")
                body = payload["message"]["body"]["content"]
                self.assertIn("Actor: " + UPN, body)
                self.assertIn("IP address: 192.0.2.10", body)
                self.assertIn("Application: Example application", body)
            sender.close()

    def test_send_timeout_is_uncertain_not_a_false_failure_delivery_claim(self):
        def timeout(request):
            raise httpx.ReadTimeout("secret-url", request=request)
        tokens = MagicMock()
        tokens.token.return_value = "opaque"
        sender = GraphSender(tokens, "sender@example.test", client=httpx.Client(transport=httpx.MockTransport(timeout)))
        with self.assertRaises(MonitorError) as caught:
            sender.send("recipient@example.test", normalize(sign_in(), "sign_ins", TARGET, UPN, NOW))
        self.assertEqual(caught.exception.code, "send_uncertain")
        sender.close()

    def test_opaque_token_cache_and_separate_reader_sender_clients(self):
        certificate = MagicMock(spec=Certificate)
        certificate.assertion.return_value = "assertion"
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"access_token": "opaque-not-a-jwt", "expires_in": 3600,
                                            "token_type": "Bearer"})
        reader = TokenClient(TENANT, READER, certificate, client=httpx.Client(transport=httpx.MockTransport(handler)))
        sender = TokenClient(TENANT, SENDER, certificate, client=httpx.Client(transport=httpx.MockTransport(handler)))
        self.assertEqual(reader.token(), "opaque-not-a-jwt")
        self.assertEqual(reader.token(), "opaque-not-a-jwt")
        sender.token()
        self.assertIsNot(reader.client, sender.client)
        self.assertEqual(len(requests), 2)
        self.assertIn(b"scope=https%3A%2F%2Fgraph.microsoft.com%2F.default", requests[0].content)
        reader.close()
        sender.close()

    def test_token_error_does_not_expose_body_or_assertion(self):
        certificate = MagicMock(spec=Certificate)
        certificate.assertion.return_value = "assertion-marker"
        tokens = TokenClient(TENANT, READER, certificate, client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(400, text="credential-marker"))))
        with self.assertRaises(MonitorError) as caught:
            tokens.token()
        self.assertEqual(str(caught.exception), "token_rejected")
        tokens.close()


class CertificateTests(unittest.TestCase):
    def certificate_fixture(self, *, ca=None, signature=True, key_cert_sign=False, bits=3072, matching=True):
        certificate = MagicMock(spec=x509.Certificate)
        key = MagicMock(spec=rsa.RSAPrivateKey)
        public = MagicMock(spec=rsa.RSAPublicKey)
        key.key_size = bits
        public.public_numbers.return_value = "public"
        key.public_key.return_value.public_numbers.return_value = "public" if matching else "different"
        certificate.public_key.return_value = public
        certificate.not_valid_before_utc = datetime.now(timezone.utc)-timedelta(days=1)
        certificate.not_valid_after_utc = datetime.now(timezone.utc)+timedelta(days=1)
        certificate.fingerprint.return_value = bytes(range(32))
        def extension(kind):
            if kind == x509.BasicConstraints:
                if ca is None:
                    raise x509.ExtensionNotFound("no basic constraints", x509.ExtensionOID.BASIC_CONSTRAINTS)
                return SimpleNamespace(value=SimpleNamespace(ca=ca))
            return SimpleNamespace(value=SimpleNamespace(digital_signature=signature,
                                                        key_cert_sign=key_cert_sign, crl_sign=False))
        certificate.extensions.get_extension_for_class.side_effect = extension
        return certificate, key

    def load(self, certificate, key):
        with patch.object(graph, "Path") as path, \
                patch.object(graph.x509, "load_pem_x509_certificate", return_value=certificate), \
                patch.object(graph.serialization, "load_pem_private_key", return_value=key):
            path.return_value.stat.return_value.st_mode = 0o100640
            path.return_value.read_bytes.return_value = b"fixture-not-a-key"
            return Certificate("read-only.crt", "read-only.key")

    def test_approved_leaf_may_omit_basic_constraints_and_assertion_is_ps256(self):
        loaded = self.load(*self.certificate_fixture())
        with patch.object(graph.jwt, "encode", return_value="signed") as encode:
            self.assertEqual(loaded.assertion(READER, "audience"), "signed")
        claims = encode.call_args.args[0]
        self.assertEqual(claims["exp"] - claims["iat"], 300)
        self.assertEqual(claims["iss"], READER)
        self.assertEqual(claims["sub"], READER)
        self.assertEqual(encode.call_args.kwargs["algorithm"], "PS256")
        self.assertIn("x5t#S256", encode.call_args.kwargs["headers"])
        self.assertNotIn("x5t", encode.call_args.kwargs["headers"])

    def test_ca_signing_weak_and_mismatched_keys_are_rejected(self):
        for kwargs in ({"ca": True}, {"signature": False}, {"key_cert_sign": True},
                       {"bits": 2048}, {"matching": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(MonitorError):
                self.load(*self.certificate_fixture(**kwargs))

    def test_expired_and_not_yet_valid_certificates_are_rejected(self):
        for field in ("not_valid_before_utc", "not_valid_after_utc"):
            cert, key = self.certificate_fixture()
            setattr(cert, field, datetime.now(timezone.utc)+timedelta(
                days=1 if field == "not_valid_before_utc" else -1))
            with self.subTest(field=field), self.assertRaises(MonitorError):
                self.load(cert, key)

    def test_posix_key_rejects_world_readable_permissions(self):
        cert, key = self.certificate_fixture()
        with patch.object(graph, "Path") as path, patch.object(graph.os, "name", "posix"):
            path.return_value.stat.return_value.st_mode = 0o100644
            with self.assertRaises(MonitorError) as caught:
                Certificate("reader.crt", "reader.key")
        self.assertEqual(caught.exception.code, "certificate_permissions_invalid")


class CollectionTests(Fixture, unittest.TestCase):
    def test_initial_backfill_dedupe_and_two_independent_outboxes(self):
        self.assertTrue(self.service.collect("sign_ins"))
        self.assertTrue(self.service.collect("sign_ins"))
        self.assertEqual(self.reader.calls[0][2], NOW-timedelta(hours=24))
        self.assertEqual(len(self.rows(events)), 1)
        self.assertEqual(len(self.rows(notifications)), 2)
        self.assertEqual({row["channel"] for row in self.rows(notifications)}, {"email", "teams_email"})
        self.assertFalse(self.rows(state)[0]["last_success_at"])

    def test_disabled_notifications_never_retroactively_enqueue(self):
        self.cfg.notifications_enabled = False
        self.restart()
        self.service.cycle()
        self.assertEqual(self.rows(notifications), [])
        self.cfg.notifications_enabled = True
        self.restart()
        self.service.cycle()
        self.assertEqual(len(self.rows(events)), 1)
        self.assertEqual(self.rows(notifications), [])
        self.assertEqual(self.sender.calls, [])

    def test_page_budget_is_durable_and_resume_after_restart(self):
        self.reader.actions["sign_ins"] = [
            ([sign_in()], "$skiptoken=page2"), ([sign_in(id="signin-2")], None)]
        self.assertFalse(self.service.collect("sign_ins", max_pages=1))
        partial = self.rows(sources)[0]
        self.assertIsNone(partial["completed_until"])
        self.assertIsNone(partial["last_success_at"])
        self.assertEqual(partial["continuation"], "$skiptoken=page2")
        self.restart()
        self.now += timedelta(minutes=5)
        self.assertTrue(self.service.collect("sign_ins"))
        self.assertEqual(self.reader.calls[-1][-1], "$skiptoken=page2")
        self.assertEqual(self.reader.calls[-1][3], NOW)
        self.assertEqual(len(self.rows(events)), 2)
        self.assertEqual(len(self.rows(notifications)), 4)

    def test_page_events_outboxes_checkpoint_commit_atomically(self):
        with patch.object(self.service, "_queue_recipients", side_effect=RuntimeError("injected transaction fault")):
            with self.assertRaises(RuntimeError):
                self.service.collect("sign_ins")
        self.assertEqual(self.rows(events), [])
        self.assertEqual(self.rows(notifications), [])
        self.assertIsNone(self.rows(sources)[0]["completed_until"])
        self.assertTrue(self.service.collect("sign_ins"))
        self.assertEqual(len(self.rows(events)), 1)

    def test_malformed_related_record_rolls_back_entire_page_and_remains_failure(self):
        self.reader.records["sign_ins"].append(sign_in(id="bad", status=None))
        self.service.cycle()
        self.assertEqual(self.rows(events), [])
        self.assertIsNone(self.rows(state)[0]["last_success_at"])
        self.assertEqual(self.snapshot()["collection_status"], "error")
        self.assertEqual(self.rows(sources)[1]["last_error_code"], None)

    def test_realistic_plaintext_directory_page_completes_and_discards_unrelated_data(self):
        self.reader.records["directory_audits"] = [
            audit(id="unrelated", targetResources=[{"id": OTHER, "modifiedProperties": [
                {"oldValue": '{"name":"incomplete', "newValue": "ordinary plaintext"},
            ]}]),
            audit(targetResources=[{"id": TARGET, "modifiedProperties": [
                {"oldValue": "Old display name", "newValue": "New display name"},
                {"oldValue": "old@example.test", "newValue": UPN},
            ]}]),
        ]
        self.assertTrue(self.service.collect("directory_audits"))
        self.assertEqual([row["source_id"] for row in self.rows(events)], ["audit-1"])
        self.assertEqual(len(self.rows(notifications)), 2)
        self.assertNotIn("Old display name", json.dumps(self.rows(events), default=str))

    def test_ambiguous_directory_reference_prevents_false_page_success(self):
        self.reader.records["directory_audits"] = [
            audit(targetResources=[{"id": OTHER, "modifiedProperties": [{"newValue": '{"id":"' + TARGET}]}])]
        self.service.cycle()
        source = next(row for row in self.rows(sources) if row["source"] == "directory_audits")
        self.assertIsNone(source["completed_until"])
        self.assertEqual(source["last_error_code"], "collection_reference_uncertain")
        self.assertEqual(self.snapshot()["collection_status"], "error")
        self.assertIsNone(self.snapshot()["last_success_at"])

    def test_sources_fail_independently_and_last_success_waits_for_both(self):
        self.reader.actions["sign_ins"] = [MonitorError("collection_http", retry_after=600)]
        self.reader.records["directory_audits"] = [audit()]
        self.service.cycle()
        self.assertEqual([row["source"] for row in self.rows(events)], ["directory_audits"])
        self.assertEqual(len(self.sender.calls), 2)
        self.assertIsNone(self.rows(state)[0]["last_success_at"])
        self.restart()
        self.now += timedelta(seconds=300)
        self.service.cycle()
        sign_calls = [call for call in self.reader.calls if call[0] == "sign_ins"]
        self.assertEqual(len(sign_calls), 1)
        self.now += timedelta(seconds=300)
        self.service.cycle()
        self.assertIsNotNone(self.rows(state)[0]["last_success_at"])

    def test_unrelated_directory_records_are_not_persisted(self):
        self.reader.records["directory_audits"] = [
            audit(targetResources=[{"id": OTHER}], secretPayload="unrelated-marker"), audit()]
        self.service.collect("directory_audits")
        self.assertEqual(len(self.rows(events)), 1)
        self.assertNotIn("unrelated-marker", json.dumps(self.rows(events), default=str))

    def test_overlap_includes_late_arrivals_with_finite_24h_window(self):
        self.service.collect("sign_ins")
        self.now += timedelta(minutes=5)
        self.reader.records["sign_ins"] = [sign_in(), sign_in(id="late", createdDateTime=(NOW-timedelta(hours=23)).isoformat())]
        self.service.collect("sign_ins")
        self.assertEqual(self.reader.calls[-1][2], NOW-timedelta(hours=24))
        self.assertEqual(len(self.rows(events)), 2)

    def test_invalid_next_page_and_out_of_window_events_do_not_advance(self):
        self.reader.actions["sign_ins"] = [([sign_in()], "bad query\n")]
        self.assertFalse(self.service.collect("sign_ins"))
        self.assertEqual(self.rows(events), [])
        self.now += timedelta(minutes=5)
        self.reader.records["sign_ins"] = [sign_in(createdDateTime=(NOW+timedelta(hours=1)).isoformat())]
        self.assertFalse(self.service.collect("sign_ins"))
        self.assertEqual(self.rows(events), [])

    def test_cursor_expiry_replays_same_window_without_skipping(self):
        self.reader.actions["sign_ins"] = [([sign_in()], "$skiptoken=old")]
        self.service.collect("sign_ins", max_pages=1)
        self.reader.actions["sign_ins"] = [MonitorError("collection_cursor_expired")]
        self.assertFalse(self.service.collect("sign_ins"))
        self.assertIsNone(self.rows(sources)[0]["continuation"])
        self.now += timedelta(minutes=5)
        self.service.collect("sign_ins")
        self.assertIsNone(self.reader.calls[-1][-1])
        self.assertEqual(self.reader.calls[-1][3], NOW)
        self.assertEqual(len(self.rows(events)), 1)
        self.service.cycle()
        snapshot = self.snapshot()
        self.assertEqual(snapshot["collection_status"], "healthy")
        self.assertIsNone(snapshot["last_error_code"])
        self.assertEqual(snapshot["coverage_warning_code"], "sign_ins_cursor_coverage_unverified")
        self.assertEqual(snapshot["coverage_gap_since"], (NOW-timedelta(hours=24)).isoformat())
        self.assertEqual(snapshot["last_success_at"], self.now.isoformat())
        self.assertTrue(is_healthy(snapshot))

    def test_long_outage_recovery_restores_current_health_without_erasing_coverage_warning(self):
        self.service.cycle()
        original_success = self.snapshot()["last_success_at"]
        self.now += timedelta(days=40)
        self.reader.records = {"sign_ins": [], "directory_audits": []}
        self.restart()
        self.service.cycle()
        snapshot = self.snapshot()
        self.assertEqual(snapshot["collection_status"], "healthy")
        self.assertIsNone(snapshot["last_error_code"])
        self.assertEqual(snapshot["coverage_warning_code"], "multiple_sources_coverage_unverified")
        self.assertEqual(snapshot["coverage_gap_since"], NOW.isoformat())
        self.assertNotEqual(snapshot["last_success_at"], original_success)
        self.assertEqual(snapshot["last_success_at"], self.now.isoformat())
        self.assertTrue(is_healthy(snapshot))
        self.restart()
        self.now += timedelta(minutes=5)
        self.service.cycle()
        self.assertEqual(self.snapshot()["collection_status"], "healthy")
        self.assertEqual(self.snapshot()["last_success_at"], self.now.isoformat())
        self.assertEqual(self.snapshot()["coverage_warning_code"], "multiple_sources_coverage_unverified")
        self.assertEqual(self.snapshot()["coverage_gap_since"], NOW.isoformat())
        self.assertTrue(all(row["coverage_error_code"] for row in self.rows(sources)))

    def test_old_incomplete_initial_scan_is_marked_unverified_after_restart(self):
        self.reader.actions["directory_audits"] = [([], "$skiptoken=pending")]
        self.assertFalse(self.service.collect("directory_audits", max_pages=1))
        self.now += timedelta(days=40)
        self.restart()
        self.assertTrue(self.service.collect("directory_audits"))
        self.assertEqual(self.snapshot()["coverage_warning_code"], "directory_audits_coverage_unverified")
        self.assertIsNone(self.snapshot()["last_error_code"])
        self.assertFalse(is_healthy(self.snapshot()))
        self.reader.records = {"sign_ins": [], "directory_audits": []}
        self.service.cycle()
        self.assertTrue(is_healthy(self.snapshot()))
        self.assertEqual(self.snapshot()["coverage_warning_code"], "directory_audits_coverage_unverified")

    def test_short_interruption_does_not_create_coverage_warning(self):
        self.service.cycle()
        self.now += timedelta(hours=2)
        self.restart()
        self.service.cycle()
        self.assertEqual(self.snapshot()["collection_status"], "healthy")
        self.assertIsNone(self.snapshot()["coverage_warning_code"])
        self.assertIsNone(self.snapshot()["coverage_gap_since"])
        self.assertTrue(all(row["coverage_error_code"] is None for row in self.rows(sources)))

    def test_coverage_warning_retention_is_one_year(self):
        self.service.cycle()
        with self.engine.begin() as cn:
            cn.execute(update(sources).where(sources.c.source == "sign_ins").values(
                coverage_error_code="sign_ins_coverage_unverified",
                coverage_gap_since=NOW-timedelta(days=367), coverage_detected_at=NOW-timedelta(days=366),
            ))
        self.service.retain()
        self.service.cycle()
        self.assertEqual(self.snapshot()["collection_status"], "healthy")
        self.assertIsNone(self.snapshot()["coverage_warning_code"])
        self.assertIsNone(self.snapshot()["coverage_gap_since"])

    def test_subsequent_gap_renews_warning_retention_without_erasing_original_gap_start(self):
        self.service.cycle()
        self.reader.records = {"sign_ins": [], "directory_audits": []}
        self.now = NOW+timedelta(days=2)
        self.service.cycle()
        self.assertEqual(self.snapshot()["coverage_gap_since"], NOW.isoformat())
        self.now = NOW+timedelta(days=302)
        self.service.cycle()
        self.assertTrue(is_healthy(self.snapshot()))
        self.now = NOW+timedelta(days=370)
        self.service.retain()
        self.assertEqual(self.snapshot()["coverage_warning_code"], "multiple_sources_coverage_unverified")
        self.assertEqual(self.snapshot()["coverage_gap_since"], NOW.isoformat())

    def test_identity_binding_rejects_other_tenant_or_immutable_target(self):
        for field in ("tenant_id", "target_user_id"):
            cfg = config(**{field: OTHER})
            with self.subTest(field=field), self.assertRaises(MonitorError) as caught:
                MonitorService(self.engine, cfg, self.reader).initialize()
            self.assertEqual(caught.exception.code, "monitor_identity_mismatch")

    def test_worker_initialization_does_not_create_schema(self):
        bare = create_engine("sqlite+pysqlite:///:memory:")
        try:
            with self.assertRaises(MonitorError) as caught:
                MonitorService(bare, self.cfg, self.reader).initialize()
            self.assertEqual(caught.exception.code, "monitor_schema_missing")
        finally:
            bare.dispose()

    def test_lock_loss_after_network_prevents_persisting_and_sending(self):
        with patch.object(self.service, "guard", side_effect=[None, LockLost("worker_lock_lost")]):
            with self.assertRaises(LockLost):
                self.service.collect("sign_ins")
        self.assertEqual(self.rows(events), [])
        self.assertEqual(self.sender.calls, [])

    def test_retention_floor_prevents_recreation_even_on_checkpoint_replay(self):
        self.service.cycle()
        self.now = NOW.replace(year=NOW.year+1) + timedelta(days=1)
        self.service.retain()
        self.assertEqual(self.rows(events), [])
        self.assertEqual(self.rows(notifications), [])
        self.assertEqual(self.rows(attempts), [])
        with self.engine.begin() as cn:
            cn.execute(update(sources).where(sources.c.source == "sign_ins").values(
                window_start=NOW-timedelta(hours=24), window_end=NOW, continuation="$skiptoken=old",
            ))
        self.assertTrue(self.service.collect("sign_ins"))
        self.assertEqual(self.rows(events), [])
        self.assertEqual(self.rows(notifications), [])
        self.assertFalse(is_healthy(self.snapshot()))

    def test_retention_preserves_recent_notification_attempt_history(self):
        self.service.cycle()
        future = NOW.replace(year=NOW.year+1) + timedelta(hours=1)
        with self.engine.begin() as cn:
            cn.execute(update(attempts).values(started_at=future-timedelta(days=1)))
        self.now = future
        self.service.retain()
        self.assertEqual(len(self.rows(attempts)), 2)
        self.assertEqual(len(self.rows(notifications)), 2)
        self.assertEqual(len(self.rows(events)), 1)

    def test_leap_year_retention_and_bounded_backoff(self):
        self.assertEqual(year_ago(datetime(2024, 2, 29, tzinfo=timezone.utc)).day, 28)
        self.assertEqual(backoff(100000), 3600)
        self.assertEqual(backoff(1, 7200), 7200)


class DeliveryTests(Fixture, unittest.TestCase):
    def test_acceptance_is_not_named_delivery_and_history_is_retained(self):
        self.service.cycle()
        snapshot = self.snapshot()
        self.assertEqual(snapshot["collection_status"], "healthy")
        self.assertEqual(snapshot["notification_status"], "healthy")
        self.assertEqual({item["status"] for item in snapshot["notifications"]}, {"accepted"})
        self.assertEqual(len(self.rows(attempts)), 2)
        self.assertTrue(is_healthy(snapshot))
        self.service.cycle()
        self.assertEqual(len(self.sender.calls), 2)

    def test_one_destination_failure_does_not_block_other_or_collection(self):
        self.sender.errors[self.cfg.email_to] = MonitorError("send_uncertain", retry_after=600)
        self.service.cycle()
        statuses = {item["channel"]: item["status"] for item in self.rows(notifications)}
        self.assertEqual(statuses, {"email": "retrying", "teams_email": "accepted"})
        self.assertEqual(self.snapshot()["notification_status"], "degraded")
        self.assertEqual(self.snapshot()["collection_status"], "healthy")
        self.restart()
        self.now += timedelta(minutes=5)
        self.service.cycle()
        self.assertEqual(len(self.sender.calls), 2)
        self.sender.errors.clear()
        self.now += timedelta(minutes=5)
        self.service.cycle()
        self.assertEqual(len(self.sender.calls), 3)
        self.assertEqual(len(self.rows(attempts)), 3)

    def test_crash_after_send_boundary_exposes_uncertainty_and_retries_after_restart(self):
        self.sender.errors[self.cfg.email_to] = RuntimeError("simulated crash")
        self.service.collect("sign_ins")
        with self.assertRaises(RuntimeError):
            self.service.deliver()
        item = next(item for item in self.rows(notifications) if item["channel"] == "email")
        self.assertEqual(item["last_error_code"], "send_uncertain")
        self.assertEqual(item["status"], "retrying")
        self.assertEqual(self.rows(attempts)[0]["outcome"], "uncertain")
        self.sender.errors.clear()
        self.restart()
        self.now += timedelta(seconds=121)
        self.service.deliver()
        self.assertEqual(len(self.sender.calls), 3)
        self.assertEqual(len(self.rows(attempts)), 3)
        self.assertEqual({item["status"] for item in self.rows(notifications)}, {"accepted"})

    def test_retry_limit_and_permanent_rejection_are_visible(self):
        self.service.collect("sign_ins")
        with self.engine.begin() as cn:
            cn.execute(update(notifications).where(notifications.c.channel == "email").values(attempts=MAX_ATTEMPTS-1))
        self.sender.errors[self.cfg.email_to] = MonitorError("send_uncertain")
        self.sender.errors[self.cfg.teams_email_to] = MonitorError("send_rejected", permanent=True)
        self.service.deliver()
        self.assertEqual({item["status"] for item in self.rows(notifications)}, {"failed"})
        self.assertEqual(self.snapshot()["failed_notifications"], 2)

    def test_broken_sender_credentials_do_not_block_collection(self):
        self.service.sender = None
        self.service.sender_factory = MagicMock(side_effect=MonitorError("certificate_read_invalid"))
        self.service.cycle()
        self.assertEqual(len(self.rows(events)), 1)
        self.assertEqual(self.snapshot()["collection_status"], "healthy")
        self.assertEqual(self.snapshot()["notification_status"], "degraded")
        self.assertEqual(self.snapshot()["pending_notifications"], 2)

    def test_missing_sender_address_does_not_block_collection(self):
        self.cfg.mail_from = ""
        self.restart()
        self.service.cycle()
        self.assertEqual(len(self.rows(events)), 1)
        self.assertEqual(len(self.sender.calls), 0)
        self.assertEqual(self.snapshot()["notification_status"], "degraded")
        self.assertEqual(self.snapshot()["last_error_code"], "configuration_address_invalid")

    def test_invalid_one_recipient_does_not_block_valid_other_recipient(self):
        self.cfg.email_to = "not-an-address"
        self.restart()
        self.service.cycle()
        self.assertEqual(len(self.rows(events)), 1)
        self.assertEqual([recipient for recipient, _ in self.sender.calls], [self.cfg.teams_email_to])
        self.assertEqual(self.snapshot()["collection_status"], "healthy")
        self.assertEqual(self.snapshot()["notification_status"], "degraded")
        self.assertEqual(self.snapshot()["last_error_code"], "recipient_configuration_invalid")

    def test_delivery_budget_bounds_network_work_without_discarding_backlog(self):
        self.service.collect("sign_ins")
        with patch("app.emergency_monitor.service.time.monotonic", side_effect=[0, 0, 61]):
            self.service.deliver()
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(self.snapshot()["pending_notifications"], 1)
        self.assertEqual(self.snapshot()["notification_status"], "degraded")

    def test_disabled_delivery_pauses_intentionally_queued_items(self):
        self.service.collect("sign_ins")
        self.cfg.notifications_enabled = False
        self.restart()
        self.service.deliver()
        self.assertEqual(self.sender.calls, [])
        self.assertEqual(self.snapshot()["notification_status"], "disabled")
        self.cfg.notifications_enabled = True
        self.restart()
        self.service.deliver()
        self.assertEqual(len(self.sender.calls), 2)


class SnapshotTests(Fixture, unittest.TestCase):
    def test_exact_contract_and_independent_pagination(self):
        self.service.cycle()
        snapshot = self.snapshot(limit=1, events_offset=1, notifications_offset=1)
        expected = {"initialized", "enabled", "collection_status", "last_cycle_at", "last_success_at",
                    "last_error_code", "target_user_id", "target_upn", "poll_interval_seconds",
                    "retention_years", "coverage", "notifications_enabled", "sender", "recipients",
                    "notification_status", "pending_notifications", "failed_notifications", "oldest_pending_at",
                    "event_total", "notification_total", "events_offset", "notifications_offset",
                    "page_size", "events", "notifications", "coverage_warning_code", "coverage_gap_since"}
        self.assertEqual(set(snapshot), expected)
        self.assertEqual(snapshot["events"], [])
        self.assertEqual(len(snapshot["notifications"]), 1)
        self.assertEqual(snapshot["notification_total"], 2)
        self.assertEqual(snapshot["event_total"], 1)
        self.assertNotIn("continuation", json.dumps(snapshot))
        self.assertNotIn("certificate", json.dumps(snapshot))
        self.assertNotIn("database", json.dumps(snapshot))

    def test_disabled_no_schema_and_uninitialized_are_never_healthy(self):
        bare = create_engine("sqlite+pysqlite:///:memory:")
        try:
            for enabled in (False, True):
                snapshot = get_snapshot(bare, enabled=enabled)
                self.assertFalse(snapshot["initialized"])
                self.assertFalse(is_healthy(snapshot))
                self.assertIsNone(snapshot["coverage_warning_code"])
                self.assertIsNone(snapshot["coverage_gap_since"])
                self.assertEqual(snapshot["collection_status"], "not_started" if enabled else "disabled")
        finally:
            bare.dispose()

    def test_heartbeat_cannot_mask_stale_collection_or_delivery(self):
        self.service.cycle()
        self.now += timedelta(seconds=901)
        with self.engine.begin() as cn:
            cn.execute(update(state).values(last_cycle_at=self.now))
        self.assertEqual(self.snapshot()["collection_status"], "stale")
        self.assertEqual(self.snapshot()["notification_status"], "degraded")
        self.assertFalse(is_healthy(self.snapshot()))

    def test_old_frozen_window_completion_is_not_healthy(self):
        self.service.cycle()
        with self.engine.begin() as cn:
            cn.execute(update(sources).values(completed_until=NOW-timedelta(days=1)))
        self.assertEqual(self.snapshot()["collection_status"], "stale")

    def test_notification_disabled_health_depends_only_on_collection(self):
        self.cfg.notifications_enabled = False
        self.restart()
        self.service.cycle()
        self.assertTrue(is_healthy(self.snapshot()))
        self.assertEqual(self.snapshot()["notification_status"], "disabled")

    def test_legacy_cached_warning_is_not_a_current_collection_error(self):
        self.service.cycle()
        with self.engine.begin() as cn:
            cn.execute(update(state).values(last_error_code="sign_ins_coverage_unverified"))
            cn.execute(update(sources).where(sources.c.source == "sign_ins").values(
                coverage_error_code="sign_ins_coverage_unverified",
                coverage_gap_since=NOW-timedelta(days=3), coverage_detected_at=NOW,
            ))
        snapshot = self.snapshot()
        self.assertTrue(is_healthy(snapshot))
        self.assertIsNone(snapshot["last_error_code"])
        self.assertEqual(snapshot["coverage_warning_code"], "sign_ins_coverage_unverified")
        self.assertEqual(snapshot["coverage_gap_since"], (NOW-timedelta(days=3)).isoformat())


class RouteTests(Fixture, unittest.TestCase):
    def client(self, *, admin=True):
        app = FastAPI()
        app.include_router(routes.router)
        app.include_router(routes.health_router)
        def authorize():
            if not admin:
                raise HTTPException(403, "Admin required")
            return SimpleNamespace(is_admin=True)
        app.dependency_overrides[routes.require_admin] = authorize
        return TestClient(app)

    def test_router_enforces_admin_even_without_parent_dependency(self):
        with patch.object(routes, "engine", self.engine), self.client(admin=False) as client:
            response = client.get("/api/admin/emergency-monitor")
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_admin_pagination_and_no_store(self):
        with patch.object(routes, "engine", self.engine), \
                patch.object(routes, "settings", SimpleNamespace(emergency_monitor_enabled=True)), \
                self.client() as client:
            response = client.get("/api/admin/emergency-monitor?limit=1")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            for query in ("limit=0", "limit=101", "events_offset=-1", "notifications_offset=-1"):
                invalid = client.get("/api/admin/emergency-monitor?"+query)
                self.assertEqual(invalid.status_code, 422)
                self.assertEqual(invalid.headers["Cache-Control"], "no-store")

    def test_public_health_minimal_and_uninitialized_unavailable(self):
        with patch.object(routes, "engine", self.engine), \
                patch.object(routes, "settings", SimpleNamespace(emergency_monitor_enabled=True)), \
                self.client(admin=False) as client:
            response = client.get("/api/health/emergency-monitor")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json(), {"status": "unavailable"})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.now = datetime.now(timezone.utc)
            self.reader.records["sign_ins"] = [sign_in(
                createdDateTime=(self.now-timedelta(minutes=5)).isoformat())]
            self.service.cycle()
            response = client.get("/api/health/emergency-monitor")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"status": "healthy"})
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_health_is_minimal_uncacheable_for_disabled_missing_stale_and_error(self):
        bare = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool,
                             connect_args={"check_same_thread": False})
        try:
            with self.client(admin=False) as client:
                for selected_engine, enabled in ((self.engine, False), (bare, True)):
                    with patch.object(routes, "engine", selected_engine), \
                            patch.object(routes, "settings", SimpleNamespace(emergency_monitor_enabled=enabled)):
                        response = client.get("/api/health/emergency-monitor")
                        self.assertEqual(response.status_code, 503)
                        self.assertEqual(response.json(), {"status": "unavailable"})
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.service.cycle()
                with patch.object(routes, "engine", self.engine), \
                        patch.object(routes, "settings", SimpleNamespace(emergency_monitor_enabled=True)), \
                        patch("app.emergency_monitor.status.utcnow", return_value=NOW+timedelta(seconds=901)):
                    response = client.get("/api/health/emergency-monitor")
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json(), {"status": "unavailable"})
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.now += timedelta(days=40)
                self.reader.records = {"sign_ins": [], "directory_audits": []}
                self.reader.actions["sign_ins"] = [MonitorError("collection_http")]
                self.service.cycle()
                with patch.object(routes, "engine", self.engine), \
                        patch.object(routes, "settings", SimpleNamespace(emergency_monitor_enabled=True)), \
                        patch("app.emergency_monitor.status.utcnow", return_value=self.now):
                    response = client.get("/api/health/emergency-monitor")
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json(), {"status": "unavailable"})
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
        finally:
            bare.dispose()

    def test_current_health_recovers_while_admin_keeps_historical_warning(self):
        self.service.cycle()
        self.now += timedelta(days=40)
        self.reader.records = {"sign_ins": [], "directory_audits": []}
        self.service.cycle()
        with patch.object(routes, "engine", self.engine), \
                patch.object(routes, "settings", SimpleNamespace(emergency_monitor_enabled=True)), \
                patch("app.emergency_monitor.status.utcnow", return_value=self.now), self.client() as client:
            health = client.get("/api/health/emergency-monitor")
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json(), {"status": "healthy"})
            self.assertEqual(health.headers["Cache-Control"], "no-store")
            admin = client.get("/api/admin/emergency-monitor")
            self.assertEqual(admin.json()["collection_status"], "healthy")
            self.assertEqual(admin.json()["coverage_warning_code"], "multiple_sources_coverage_unverified")
            self.assertEqual(admin.json()["coverage_gap_since"], NOW.isoformat())
            self.assertEqual(admin.json()["last_success_at"], self.now.isoformat())
            self.assertEqual(admin.headers["Cache-Control"], "no-store")

    def test_database_errors_are_sanitized_503(self):
        error = OperationalError("credential-marker", {}, Exception("secret-error"))
        with patch.object(routes, "get_snapshot", side_effect=error), self.client() as client, \
                self.assertLogs("mountain.emergency_monitor", level="ERROR") as logged:
            health = client.get("/api/health/emergency-monitor")
            admin = client.get("/api/admin/emergency-monitor")
        self.assertEqual(health.status_code, 503)
        self.assertEqual(admin.status_code, 503)
        self.assertNotIn("credential-marker", str(logged.output)+health.text+admin.text)
        self.assertNotIn("secret-error", str(logged.output)+health.text+admin.text)


if __name__ == "__main__":
    unittest.main()
