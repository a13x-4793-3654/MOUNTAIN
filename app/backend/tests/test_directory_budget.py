from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import ssl
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.directory.client import AgentError, DirectoryClient
from app.directory.identity import GraphIdentity
from app.directory.native import NativeOperation
from app.directory.schema import commands, reset_secrets
from app.directory.schemas import AttributePreview, DirectoryStatus, Operation, UpdateAttributes, UserDetail
from app.directory import routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.request_budget import BudgetExceeded, RequestBudget, budget_scope, current_budget
import test_directory_v2 as fixtures


class RequestBudgetTests(unittest.TestCase):
    def test_nested_scopes_share_remaining_time_and_reset_afterward(self):
        now = [0.0]
        self.assertIsNone(current_budget())
        with budget_scope(5, clock=lambda: now[0]) as original:
            now[0] = 3
            with budget_scope(120) as nested:
                self.assertIs(original, nested)
                self.assertEqual(nested.remaining(), 2)
            now[0] = 5
            with self.assertRaises(BudgetExceeded):
                original.remaining()
        self.assertIsNone(current_budget())

    def test_concurrent_workflows_do_not_share_or_renew_each_others_deadlines(self):
        barrier = threading.Barrier(2)

        def worker(seconds):
            with budget_scope(seconds, clock=lambda: 0):
                barrier.wait(timeout=5)
                with budget_scope(120):
                    return current_budget().remaining()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(worker, 5), pool.submit(worker, 120)
            self.assertEqual((first.result(timeout=5), second.result(timeout=5)), (5, 120))
        self.assertIsNone(current_budget())

    def test_expired_budget_does_not_construct_or_dispatch_an_http_client(self):
        now = [0.0]
        budget = RequestBudget(5, clock=lambda: now[0])
        now[0] = 5
        with patch("app.request_budget.httpx.AsyncClient") as client, self.assertRaises(BudgetExceeded) as error:
            budget.request("POST", "https://agent.example.test/v1/users/test/password")
        client.assert_not_called()
        self.assertFalse(error.exception.attempted)

    def test_absolute_deadline_stops_a_trickling_response_and_closes_transport(self):
        state = {"closed": False, "chunks": 0, "calls": 0}

        class Trickle(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(100):
                    await asyncio.sleep(0.02)
                    state["chunks"] += 1
                    yield b"x"

            async def aclose(self):
                state["closed"] = True

        def handler(request):
            state["calls"] += 1
            return httpx.Response(200, stream=Trickle())
        native_client = httpx.AsyncClient

        def factory(**kwargs):
            return native_client(**kwargs, transport=httpx.MockTransport(handler))
        context = ssl.create_default_context()
        start = time.monotonic()
        with patch("app.request_budget.httpx.AsyncClient", side_effect=factory), self.assertRaises(BudgetExceeded) as error:
            RequestBudget(0.08).request("GET", "https://agent.example.test/v1/status", verify=context)
        self.assertTrue(error.exception.attempted)
        self.assertLess(time.monotonic() - start, 1)
        self.assertLess(state["chunks"], 100)
        self.assertEqual(state["calls"], 1)
        self.assertTrue(state["closed"])

    def test_token_cache_lock_wait_consumes_the_same_deadline(self):
        identity = GraphIdentity(fixtures.config())
        identity._gateway._lock.acquire()
        try:
            with budget_scope(0.03), patch("app.request_budget.httpx.AsyncClient") as client:
                with self.assertRaises(AgentError) as error:
                    identity.sid(fixtures.actor())
            self.assertEqual(error.exception.code, "read_budget_exhausted")
            client.assert_not_called()
        finally:
            identity._gateway._lock.release()


class WorkflowBudgetTests(fixtures.WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.cfg.directory_agent_timeout_seconds = 5
        self.elapsed = 0.0

    def scope(self):
        return budget_scope(5, clock=lambda: self.elapsed)

    def test_preflight_expiry_is_definitely_not_submitted_without_a_reservation(self):
        original = self.native.request

        def request(*args, **kwargs):
            result = original(*args, **kwargs)
            self.elapsed = 5
            return result
        with self.scope(), patch.object(self.native, "request", side_effect=request), self.assertRaises(AgentError) as error:
            self.service.direct_attributes(self.actor, fixtures.TARGET, UpdateAttributes(**fixtures.mutation(
                changes=[{"name": "department", "values": ["After"]}])))
        self.assertEqual((error.exception.status, error.exception.code), (409, "write_not_submitted"))
        self.assertFalse(self.native.writes)
        self.assertFalse(self.rows(commands))

    def test_expiry_after_encrypted_reservation_wipes_secret_and_never_dispatches(self):
        audit = self.service._audit

        def expire(*args, **kwargs):
            audit(*args, **kwargs)
            if args[2] == "submission_claimed":
                self.elapsed = 5
        with self.scope(), patch.object(self.service, "_audit", side_effect=expire):
            result, body = self.reset()
        self.assertEqual((result.operation.status, result.operation.code), ("failed", "write_not_submitted"))
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])
        self.assertFalse(result.password_reveal_available)
        self.assertFalse(self.native.writes)
        again, _ = self.reset(body=body)
        self.assertEqual(again.operation.status, "failed")
        self.password_factory.assert_called_once()

    def test_approval_claim_deadline_failure_preserves_original_id_and_consumes_review(self):
        request, _ = self.create()
        review = self.review(request)
        audit = self.service._audit

        def expire(*args, **kwargs):
            audit(*args, **kwargs)
            if args[2] == "approved_and_claimed":
                self.elapsed = 5
        with self.scope(), patch.object(self.service, "_audit", side_effect=expire):
            result = self.service.approve(self.actor, request.id, review.review_token)
        self.assertEqual(result.status, "stale")
        self.assertEqual(result.operation.operation_id, request.id)
        self.assertEqual(result.operation.code, "write_not_submitted")
        self.assertFalse(self.native.writes)
        with self.assertRaises(HTTPException):
            self.service.approve(self.actor, request.id, review.review_token)

    def test_expired_reconciliation_does_not_claim_previous_write_was_not_submitted(self):
        self.native.result_status = "unknown"
        _, body = self.reset()
        before = len(self.native.requests)
        with self.scope():
            self.elapsed = 5
            result = self.service.reconcile(body.operation_id, self.actor)
        self.assertEqual(result.status, "unknown")
        self.assertNotEqual(result.code, "write_not_submitted")
        self.assertEqual(len(self.native.requests), before)
        self.assertEqual(len(self.native.writes), 1)

    def configure_transport(self, *, costs=None):
        native = self.native
        client = DirectoryClient.__new__(DirectoryClient)
        client.context = ssl.create_default_context()
        client.base_url = "https://agent.example.test/v1"
        client.timeout_seconds = self.cfg.directory_agent_timeout_seconds
        self.service._native = client
        self.service._graph = GraphIdentity(self.cfg)
        seen = []
        costs = costs or {}

        def handler(request):
            path = request.url.path
            seen.append((path, request.extensions["timeout"]["read"], id(current_budget())))
            self.elapsed += costs.get(path, 1)
            if path.endswith("/oauth2/v2.0/token"):
                return httpx.Response(200, json={"access_token": "synthetic", "expires_in": 3600})
            if request.url.host == "graph.microsoft.com":
                return httpx.Response(200, json={"id": fixtures.OID, "accountEnabled": True,
                                                "onPremisesSyncEnabled": True,
                                                "onPremisesSecurityIdentifier": fixtures.SID})
            path = path.removeprefix("/v1")
            model = (DirectoryStatus if path == "/status" else UserDetail if "/by-sid/" in path
                     else AttributePreview if path.endswith("/preview-attributes") else NativeOperation)
            body = json.loads(request.content) if request.content else None
            result = native.request(request.method, path, request.headers["X-Mountain-Actor-Id"], model, body=body)
            return httpx.Response(200, json=result.model_dump(mode="json"))
        native_client = httpx.AsyncClient

        def factory(**kwargs):
            self.assertFalse(kwargs["trust_env"])
            self.assertFalse(kwargs["follow_redirects"])
            return native_client(**kwargs, transport=httpx.MockTransport(handler))
        return patch("app.request_budget.httpx.AsyncClient", side_effect=factory), seen

    def test_graph_token_sid_and_write_share_one_decreasing_budget(self):
        write = f"/v1/users/{fixtures.TARGET}/password"
        transport, seen = self.configure_transport(costs={"/v1/status": 0.25, write: 0.25})
        with self.scope(), transport:
            result, _ = self.reset()
        self.assertEqual(result.operation.status, "succeeded")
        self.assertEqual([row[1] for row in seen], [5, 4.75, 3.75, 2.75, 1.75, 1.5])
        self.assertEqual(len({row[2] for row in seen}), 1)
        self.assertEqual(len(self.native.writes), 1)
        self.assertEqual(self.native.writes[0][3]["new_password"], fixtures.TEMPORARY)

    def test_maximum_budget_is_not_reissued_to_later_native_calls(self):
        self.cfg.directory_agent_timeout_seconds = 120
        write = f"/v1/users/{fixtures.TARGET}/password"
        transport, seen = self.configure_transport(costs={
            "/v1/status": 25, f"/v1/users/by-sid/{fixtures.SID}": 50, write: 0.25,
        })
        with budget_scope(120, clock=lambda: self.elapsed), transport:
            result, _ = self.reset()
        self.assertEqual(result.operation.status, "succeeded")
        self.assertEqual([row[1] for row in seen], [120, 15, 15, 93, 43, 18])
        self.assertEqual(len({row[2] for row in seen}), 1)

    def test_successful_preview_does_not_renew_the_write_budget(self):
        transport, seen = self.configure_transport()
        with self.scope(), transport:
            result = self.service.direct_attributes(self.actor, fixtures.TARGET, UpdateAttributes(**fixtures.mutation(
                changes=[{"name": "department", "values": ["After"]}])))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual([row[1] for row in seen], [5, 4, 3, 2])
        self.assertEqual(len({row[2] for row in seen}), 1)

    def test_public_preflight_deadline_reports_conflict_not_ambiguous_submission(self):
        app = FastAPI()
        app.add_middleware(routes.DirectorySecurityMiddleware)
        app.include_router(routes.router)
        app.dependency_overrides[routes.require_directory_actor] = lambda: self.actor
        app.dependency_overrides[routes.get_service] = lambda: self.service
        self.native.failure = AgentError(503, "read_budget_exhausted")
        with patch.object(routes, "settings", self.cfg), TestClient(app, headers={"Origin": fixtures.ORIGIN}) as browser:
            response = browser.post(f"/api/directory/users/{fixtures.TARGET}/attributes", json=fixtures.mutation(
                changes=[{"name": "department", "values": ["After"]}]))
        self.assertEqual(response.status_code, 409)
        self.assertIn("更新を送信していません", response.json()["detail"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertFalse(self.native.writes)

    def test_preview_and_write_share_budget_and_preview_timeout_never_becomes_unknown_write(self):
        path = f"/v1/users/{fixtures.TARGET}/preview-attributes"
        transport, seen = self.configure_transport(costs={path: 4})
        with self.scope(), transport, self.assertRaises(AgentError) as error:
            self.service.direct_attributes(self.actor, fixtures.TARGET, UpdateAttributes(**fixtures.mutation(
                changes=[{"name": "department", "values": ["After"]}])))
        self.assertEqual(error.exception.code, "write_not_submitted")
        self.assertEqual([row[1] for row in seen], [5, 4])
        self.assertFalse(self.native.writes)
        self.assertFalse(self.rows(commands))

    def test_deadline_after_possible_write_is_unknown_and_reconciles_only_original_id(self):
        write = f"/v1/users/{fixtures.TARGET}/password"
        transport, seen = self.configure_transport(costs={"/v1/status": 0.5, write: 1})
        with self.scope(), transport:
            result, body = self.reset()
        self.assertEqual(result.operation.status, "unknown")
        self.assertFalse(result.password_reveal_available)
        self.assertEqual(len(self.native.writes), 1)
        with transport:
            again, _ = self.reset(body=body)
        self.assertEqual(again.operation.status, "succeeded")
        self.assertTrue(again.password_reveal_available)
        self.assertEqual(seen[-1][0], f"/v1/operations/{body.operation_id}")
        self.assertEqual(len(self.native.writes), 1)
        self.password_factory.assert_called_once()

    def test_budget_expiry_at_transport_admission_is_still_definitively_not_submitted(self):
        transport, seen = self.configure_transport(costs={"/v1/status": 0.5})
        original = RequestBudget.request

        def expire(budget, method, url, **kwargs):
            if url.endswith(f"/users/{fixtures.TARGET}/password"):
                self.assertIsNotNone(self.rows(reset_secrets)[0]["secret_enc"])
                self.elapsed = 5
            return original(budget, method, url, **kwargs)
        with self.scope(), transport, patch.object(RequestBudget, "request", new=expire):
            result, _ = self.reset()
        self.assertEqual((result.operation.status, result.operation.code), ("failed", "write_not_submitted"))
        self.assertEqual(len(seen), 5)
        self.assertFalse(self.native.writes)
        self.assertIsNone(self.rows(reset_secrets)[0]["secret_enc"])


@unittest.skipUnless(os.environ.get("DIRECTORY_TEST_DATABASE_URL"),
                     "No isolated local PostgreSQL URL; set DIRECTORY_TEST_DATABASE_URL")
class PostgreSQLWorkflowBudgetTests(WorkflowBudgetTests):
    database_engine = fixtures.PostgreSQLWorkflowTests.database_engine
