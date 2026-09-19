"""Run only after explicit production approval: python -m app.emergency_monitor.worker.

Disabled execution reads only the enabled switch and exits without DB, key, or
network access. --once is intended for offline integration mocks.
"""
from __future__ import annotations

import argparse
import logging
import signal
import threading
import time

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from . import POLL_SECONDS
from .graph import Certificate, GraphReader, GraphSender, TokenClient, quiet_transport_logs
from .locking import LockLost, WorkerLock
from .service import MonitorService
from .settings import EnabledSettings, MonitorError, MonitorSettings

logger = logging.getLogger("mountain.emergency_monitor")


def run(config, *, once=False, stop_event=None):
    if not config.enabled:
        return
    config.validate_reader()
    quiet_transport_logs()
    stop = stop_event or threading.Event()
    url = make_url(config.database_url.get_secret_value())
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    engine = create_engine(
        url, pool_pre_ping=True, hide_parameters=True,
        connect_args={"connect_timeout": 10}, pool_size=2, max_overflow=0,
    )
    reader = None
    service = None
    try:
        with WorkerLock(engine) as lock:
            reader_certificate = Certificate(config.reader_certificate_path, config.reader_private_key_path)
            reader = GraphReader(TokenClient(config.tenant_id, config.reader_client_id, reader_certificate))

            def sender_factory():
                certificate = Certificate(config.sender_certificate_path, config.sender_private_key_path)
                if certificate.public_numbers == reader_certificate.public_numbers:
                    raise MonitorError("sender_reader_must_differ", permanent=True)
                return GraphSender(TokenClient(config.tenant_id, config.sender_client_id, certificate), config.mail_from)

            service = MonitorService(engine, config, reader, sender_factory=sender_factory,
                                     lock=lock, stop=stop.is_set)
            service.initialize()
            while not stop.is_set():
                started = time.monotonic()
                service.cycle()
                if once or stop.wait(max(0, POLL_SECONDS - (time.monotonic() - started))):
                    break
    finally:
        if service and service.sender:
            service.sender.close()
        if reader:
            reader.close()
        engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Opt-in production emergency-account monitor")
    parser.add_argument("--once", action="store_true", help="Single cycle (use with offline integration mocks)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    quiet_transport_logs()
    try:
        if not EnabledSettings().enabled:
            return 0
        config = MonitorSettings()
        stop = threading.Event()

        def shutdown(_signum, _frame):
            stop.set()

        previous = {}
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, shutdown)
        try:
            run(config, once=args.once, stop_event=stop)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        return 0
    except ValidationError:
        logger.error("emergency_monitor operation=configuration_invalid")
    except MonitorError as error:
        logger.error("emergency_monitor operation=%s", error.code)
    except LockLost:
        logger.error("emergency_monitor operation=worker_lock_lost")
    except SQLAlchemyError:
        logger.error("emergency_monitor operation=database_fault")
    except Exception:
        # Unexpected faults remain fatal. Never print exception strings/tracebacks
        # that can contain connection strings, HTTP headers or provider payloads.
        logger.error("emergency_monitor operation=unexpected_fault")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
