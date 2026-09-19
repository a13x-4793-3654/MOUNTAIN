"""Opt-in local disposable PostgreSQL tests; never contacts Microsoft services."""
import os
import unittest
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from app.emergency_monitor.locking import LockLost, WorkerLock
from app.emergency_monitor.schema import ensure_monitor_schema, events, notifications, sources
from app.emergency_monitor.service import MonitorService
from app.emergency_monitor.settings import MonitorError
from app.emergency_monitor.status import get_snapshot, is_healthy
from test_emergency_monitor import NOW, OTHER, TARGET, UPN, FakeReader, FakeSender, audit, config, sign_in

DATABASE = os.environ.get("EMERGENCY_MONITOR_TEST_DATABASE_URL")


@unittest.skipUnless(DATABASE, "Set EMERGENCY_MONITOR_TEST_DATABASE_URL to a local disposable PostgreSQL database")
class PostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = make_url(DATABASE)
        if url.get_backend_name() != "postgresql" or url.host not in ("localhost", "127.0.0.1", "::1"):
            self.skipTest("Integration database must be explicitly local and disposable")
        if url.drivername == "postgresql":
            url = url.set(drivername="postgresql+psycopg")
        self.schema = "monitor_test_" + uuid4().hex
        self.base = create_engine(url, hide_parameters=True, pool_pre_ping=True)
        with self.base.begin() as cn:
            cn.execute(CreateSchema(self.schema))
        self.engine = self.base.execution_options(schema_translate_map={None: self.schema})
        ensure_monitor_schema(self.engine)
        ensure_monitor_schema(self.engine)
        self.reader = FakeReader()
        self.sender = FakeSender()

    def tearDown(self):
        if hasattr(self, "base"):
            try:
                with self.base.begin() as cn:
                    cn.execute(DropSchema(self.schema, cascade=True))
            finally:
                self.base.dispose()

    def service(self, lock, now=NOW):
        service = MonitorService(self.engine, config(), self.reader, sender=self.sender, lock=lock, clock=lambda: now)
        service.initialize()
        return service

    def count(self, table):
        with self.engine.connect() as cn:
            return cn.execute(select(func.count()).select_from(table)).scalar_one()

    def test_single_worker_lock_and_reacquisition_after_shutdown(self):
        with WorkerLock(self.engine) as first:
            first.assert_owned()
            with self.assertRaises(MonitorError) as caught:
                with WorkerLock(self.engine):
                    pass
            self.assertEqual(caught.exception.code, "worker_already_running")
        with WorkerLock(self.engine) as second:
            second.assert_owned()

    def test_schema_hook_upgrades_coverage_columns_idempotently(self):
        with self.engine.begin() as cn:
            for column in ("coverage_error_code", "coverage_gap_since", "coverage_detected_at"):
                cn.execute(text(f'ALTER TABLE "{self.schema}".monitor_sources DROP COLUMN "{column}"'))
        ensure_monitor_schema(self.engine)
        ensure_monitor_schema(self.engine)
        with WorkerLock(self.engine) as lock:
            self.service(lock)

    def test_explicit_lock_loss_prevents_collection_and_writes(self):
        with WorkerLock(self.engine) as lock:
            service = self.service(lock)
            with lock.connection.begin():
                lock.connection.execute(text("SELECT pg_advisory_unlock(724391, 2)"))
            with self.assertRaises(LockLost):
                service.collect("sign_ins")
        self.assertEqual(self.reader.calls, [])
        self.assertEqual(self.count(events), 0)

    def test_page_checkpoint_resumes_after_new_physical_worker_session(self):
        self.reader.actions["sign_ins"] = [
            ([sign_in()], "$skiptoken=resume"), ([sign_in(), sign_in(id="second")], None)]
        with WorkerLock(self.engine) as first:
            service = self.service(first)
            self.assertFalse(service.collect("sign_ins", max_pages=1))
            self.assertFalse(first.connection.in_transaction())
        self.assertEqual(self.count(events), 1)
        self.assertEqual(self.count(notifications), 2)
        with WorkerLock(self.engine) as second:
            service = self.service(second)
            self.assertTrue(service.collect("sign_ins"))
            self.assertFalse(second.connection.in_transaction())
        self.assertEqual(self.reader.calls[-1][-1], "$skiptoken=resume")
        self.assertEqual(self.count(events), 2)
        self.assertEqual(self.count(notifications), 4)

    def test_no_transaction_wraps_network_and_failure_rolls_back_page(self):
        from unittest.mock import patch
        with WorkerLock(self.engine) as lock:
            service = self.service(lock)
            original = self.reader.page
            def outside_transaction(*args):
                self.assertFalse(lock.connection.in_transaction())
                return original(*args)
            with patch.object(self.reader, "page", side_effect=outside_transaction), \
                    patch.object(service, "_queue_recipients", side_effect=RuntimeError("injected")):
                with self.assertRaises(RuntimeError):
                    service.collect("sign_ins")
            self.assertEqual(self.count(events), 0)
            self.assertEqual(self.count(notifications), 0)
            with self.engine.connect() as cn:
                row = cn.execute(select(sources).where(sources.c.source == "sign_ins")).mappings().one()
                self.assertIsNone(row["completed_until"])
            self.assertTrue(service.collect("sign_ins"))
            self.assertTrue(service.collect("sign_ins"))
            self.assertEqual(self.count(events), 1)
            self.assertEqual(self.count(notifications), 2)

    def test_plaintext_audits_complete_without_persisting_unrelated_properties(self):
        self.reader.records["sign_ins"] = []
        self.reader.records["directory_audits"] = [
            audit(id="unrelated", targetResources=[{"id": OTHER, "modifiedProperties": [
                {"oldValue": "Unrelated plaintext", "newValue": '{"name":"unrelated'},
            ]}]),
            audit(targetResources=[{"id": OTHER, "modifiedProperties": [
                {"oldValue": "Previous display name", "newValue": "Current display name"},
                {"oldValue": TARGET, "newValue": UPN},
            ]}]),
        ]
        with WorkerLock(self.engine) as lock:
            self.service(lock).cycle()
        snapshot = get_snapshot(self.engine, enabled=True, now=NOW)
        self.assertTrue(is_healthy(snapshot))
        self.assertEqual(snapshot["event_total"], 1)
        self.assertEqual(snapshot["events"][0]["source_id"], "audit-1")
        self.assertEqual(snapshot["notification_total"], 2)

    def test_completed_recovery_restores_health_and_retains_historical_gap_after_restart(self):
        with WorkerLock(self.engine) as first:
            self.service(first).cycle()
        recovered_at = NOW + timedelta(days=40)
        self.reader.records = {"sign_ins": [], "directory_audits": []}
        with WorkerLock(self.engine) as second:
            self.service(second, now=recovered_at).cycle()
        snapshot = get_snapshot(self.engine, enabled=True, now=recovered_at)
        self.assertTrue(is_healthy(snapshot))
        self.assertIsNone(snapshot["last_error_code"])
        self.assertEqual(datetime.fromisoformat(snapshot["last_success_at"]), recovered_at)
        self.assertEqual(snapshot["coverage_warning_code"], "multiple_sources_coverage_unverified")
        self.assertEqual(datetime.fromisoformat(snapshot["coverage_gap_since"]), NOW)
        restarted_at = recovered_at + timedelta(minutes=5)
        with WorkerLock(self.engine) as third:
            self.service(third, now=restarted_at).cycle()
        snapshot = get_snapshot(self.engine, enabled=True, now=restarted_at)
        self.assertTrue(is_healthy(snapshot))
        self.assertEqual(datetime.fromisoformat(snapshot["last_success_at"]), restarted_at)
        self.assertEqual(snapshot["coverage_warning_code"], "multiple_sources_coverage_unverified")
        self.assertEqual(datetime.fromisoformat(snapshot["coverage_gap_since"]), NOW)
