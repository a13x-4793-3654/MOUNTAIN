"""JIT role worker: python -m app.jit.worker (non-public container only).

Holds the only credential that can change directory role assignments. Disabled
execution reads nothing but the enabled switch and idles without DB, key or
network access.
"""
from __future__ import annotations

import argparse
import logging
import signal
import threading
import time

from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from .schema import schema_present
from .tokens import TokenVerifier
from .worker_graph import Certificate, TokenClient, WorkerGraph, load_attestation_key, quiet_transport_logs
from .worker_service import WorkerService
from .worker_settings import WorkerEnabled, WorkerError, WorkerSettings

logger = logging.getLogger("mountain.jit.worker")
LOCK = (724392, 2)


class LockLost(RuntimeError):
    pass


class WorkerLock:
    """A session advisory lock keeps a second worker from running at the same time."""

    def __init__(self, engine):
        self.engine = engine
        self.connection = None
        self.pid = None

    def __enter__(self):
        self.connection = self.engine.connect()
        try:
            with self.connection.begin():
                if not self.connection.execute(text("SELECT pg_try_advisory_lock(:a, :b)"),
                                               {"a": LOCK[0], "b": LOCK[1]}).scalar_one():
                    raise WorkerError("worker_already_running", permanent=True)
                self.pid = self.connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
        except BaseException:
            self.connection.close()
            raise
        return self

    def assert_owned(self) -> None:
        if self.connection.closed or self.connection.invalidated:
            raise LockLost("worker_lock_lost")
        with self.connection.begin():
            owned = self.connection.execute(text(
                "SELECT pg_backend_pid() = :pid AND EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                "AND pid = pg_backend_pid() AND classid = :a AND objid = :b AND objsubid = 2 AND granted)"),
                {"pid": self.pid, "a": LOCK[0], "b": LOCK[1]}).scalar_one()
        if not owned:
            raise LockLost("worker_lock_lost")

    def __exit__(self, *_):
        try:
            if not self.connection.closed and not self.connection.invalidated:
                with self.connection.begin():
                    self.connection.execute(text("SELECT pg_advisory_unlock(:a, :b)"), {"a": LOCK[0], "b": LOCK[1]})
        finally:
            self.connection.close()


def run(cfg: WorkerSettings, *, once=False, stop_event=None) -> None:
    cfg.validate_all()
    quiet_transport_logs()
    stop = stop_event or threading.Event()
    url = make_url(cfg.database_url.get_secret_value())
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    engine = create_engine(url, pool_pre_ping=True, hide_parameters=True, connect_args={"connect_timeout": 10},
                           pool_size=3, max_overflow=0)
    graph = None
    try:
        with WorkerLock(engine) as lock:
            with engine.connect() as cn:
                if not schema_present(cn):
                    raise WorkerError("schema_missing", permanent=True)
            key = load_attestation_key(cfg.attestation_key_path)
            graph = WorkerGraph(TokenClient(cfg.tenant_id, cfg.client_id,
                                            Certificate(cfg.certificate_path, cfg.private_key_path)))
            verifier = TokenVerifier(cfg.tenant_id, cfg.api_client_id, cfg.spa_client_id, cfg.auth_context)
            service = WorkerService(engine, cfg, graph, verifier, key)
            logger.info("jit_worker operation=started")
            while not stop.is_set():
                started = time.monotonic()
                lock.assert_owned()
                service.cycle()
                if once or stop.wait(max(1.0, cfg.poll_seconds - (time.monotonic() - started))):
                    break
    finally:
        if graph:
            graph.close()
        engine.dispose()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="MOUNTAIN JIT role worker")
    parser.add_argument("--once", action="store_true", help="Run a single cycle")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    quiet_transport_logs()
    stop = threading.Event()

    def shutdown(_signum, _frame):
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, shutdown)
    try:
        if not WorkerEnabled().enabled:
            logger.info("jit_worker operation=disabled")
            if not args.once:
                stop.wait()
            return 0
        run(WorkerSettings(), once=args.once, stop_event=stop)
        return 0
    except ValidationError:
        logger.error("jit_worker operation=configuration_invalid")
    except WorkerError as error:
        logger.error("jit_worker operation=%s", error.code)
    except LockLost:
        logger.error("jit_worker operation=worker_lock_lost")
    except SQLAlchemyError:
        logger.error("jit_worker operation=database_fault")
    except Exception:  # noqa: BLE001 - never print tracebacks that may contain secrets
        logger.error("jit_worker operation=unexpected_fault")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
