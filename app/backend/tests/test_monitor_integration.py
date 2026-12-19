"""Offline application wiring checks; never start the real worker or providers."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main
from app.auth import require_admin


class MonitorApplicationTests(unittest.TestCase):
    def setUp(self):
        self.overrides = dict(main.app.dependency_overrides)
        self.client = TestClient(main.app)

    def tearDown(self):
        self.client.close()
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(self.overrides)

    def test_monitor_admin_route_is_protected_in_actual_application(self):
        def reject():
            raise HTTPException(403, "Administrator required")

        main.app.dependency_overrides[require_admin] = reject
        with patch("app.emergency_monitor.routes.get_snapshot") as snapshot:
            response = self.client.get("/api/admin/emergency-monitor")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        snapshot.assert_not_called()

    def test_admin_route_and_minimal_public_health_are_both_mounted(self):
        main.app.dependency_overrides[require_admin] = lambda: None
        with patch("app.emergency_monitor.routes.get_snapshot", return_value={"initialized": False, "enabled": False}):
            response = self.client.get("/api/admin/emergency-monitor?events_offset=25&limit=25")
            health = self.client.get("/api/health/emergency-monitor")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(health.status_code, 503)
        self.assertEqual(health.json(), {"status": "unavailable"})
        self.assertEqual(health.headers["Cache-Control"], "no-store")
        with patch("app.main.engine"):
            existing_health = self.client.get("/api/health")
        self.assertEqual(existing_health.status_code, 200)
        self.assertEqual(existing_health.json(), {"status": "ok", "db": True})

    def startup(self, enabled, auth_mode="entra", mock_reset=False):
        with (
            patch.object(main.settings, "emergency_monitor_enabled", enabled),
            patch.object(main.settings, "auth_mode", auth_mode),
            patch.object(main.settings, "mock_reset_enabled", mock_reset),
            patch("app.main.ensure_monitor_schema") as schema,
            patch("app.main.start_brew", new_callable=AsyncMock) as brew,
            patch("app.bootstrap.ensure_baseline"),
            patch("app.scheduler.start_scheduler"),
        ):
            asyncio.run(main._startup_provision_and_scheduler())
            return schema, brew

    def test_disabled_monitor_does_not_run_migrations_or_worker(self):
        schema, brew = self.startup(False, auth_mode="dev")
        schema.assert_not_called()
        brew.assert_awaited_once()

    def test_enabled_monitor_runs_schema_hook_but_not_worker(self):
        schema, brew = self.startup(True)
        schema.assert_called_once_with(main.engine)
        brew.assert_awaited_once()

    def test_enabled_monitor_rejects_unprotected_or_mock_reset_api(self):
        for auth_mode, mock_reset in (("dev", False), ("entra", True)):
            with self.subTest(auth_mode=auth_mode, mock_reset=mock_reset):
                with self.assertRaisesRegex(RuntimeError, "Entra authentication"):
                    self.startup(True, auth_mode, mock_reset)


if __name__ == "__main__":
    unittest.main()
