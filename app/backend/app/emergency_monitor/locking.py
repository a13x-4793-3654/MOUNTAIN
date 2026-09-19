from contextlib import contextmanager

from sqlalchemy import text

from .settings import MonitorError


class LockLost(RuntimeError):
    pass


class WorkerLock:
    """Session advisory lock and all writes share one physical DB connection.

    Transactions are short and committed before any network request. A reconnect
    cannot silently replace the session owning the lock.
    """

    def __init__(self, engine):
        self.engine = engine
        self.connection = None
        self.pid = None

    def __enter__(self):
        if self.engine.dialect.name != "postgresql":
            raise MonitorError("database_postgresql_required", permanent=True)
        self.connection = self.engine.connect()
        try:
            with self.connection.begin():
                acquired = self.connection.execute(text("SELECT pg_try_advisory_lock(724391, 2)")).scalar_one()
                if not acquired:
                    raise MonitorError("worker_already_running", permanent=True)
                self.pid = self.connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
        except BaseException:
            self.connection.close()
            raise
        return self

    def _verify(self):
        if self.connection.closed or self.connection.invalidated:
            raise LockLost("worker_lock_lost")
        owned = self.connection.execute(text(
            "SELECT pg_backend_pid() = :pid AND EXISTS "
            "(SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
            "AND pid = pg_backend_pid() AND classid = 724391 AND objid = 2 "
            "AND objsubid = 2 AND granted)"
        ), {"pid": self.pid}).scalar_one()
        if not owned:
            raise LockLost("worker_lock_lost")

    @contextmanager
    def transaction(self):
        with self.connection.begin():
            self._verify()
            yield self.connection

    def assert_owned(self):
        with self.transaction():
            pass

    def __exit__(self, exc_type, exc, traceback):
        try:
            if not self.connection.closed and not self.connection.invalidated:
                with self.connection.begin():
                    self.connection.execute(text("SELECT pg_advisory_unlock(724391, 2)"))
        finally:
            self.connection.close()
