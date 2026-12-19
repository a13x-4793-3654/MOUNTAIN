from __future__ import annotations

from datetime import timedelta
import time
from uuid import uuid4

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from . import LOOKBACK_HOURS, SOURCES
from .graph import continuation_query, COLLECTIONS, GRAPH
from .normalize import aware, normalize, utcnow
from .schema import attempts, events, notifications, schema_present, sources, state
from .settings import MonitorError, address

MAX_PAGES = 10
MAX_DELIVERIES_PER_CHANNEL = 25
MAX_ATTEMPTS = 8
MAX_DELIVERY_SECONDS = 60


def year_ago(now):
    try:
        return now.replace(year=now.year - 1)
    except ValueError:
        return now.replace(year=now.year - 1, day=28)


def backoff(failures, retry_after=None):
    return max(min(30 * 2 ** min(max(failures - 1, 0), 7), 3600), retry_after or 0)


def safe_address(value):
    try:
        return address(value)
    except MonitorError:
        return None


class MonitorService:
    def __init__(self, engine, config, reader, *, sender=None, sender_factory=None,
                 lock=None, clock=utcnow, stop=None):
        self.engine = engine
        self.config = config
        self.reader = reader
        self.sender = sender
        self.sender_factory = sender_factory
        self.lock = lock
        self.clock = clock
        self.stop = stop or (lambda: False)

    def transaction(self):
        return self.lock.transaction() if self.lock else self.engine.begin()

    def guard(self):
        if self.lock:
            self.lock.assert_owned()

    def initialize(self):
        now = self.clock()
        with self.transaction() as cn:
            if not schema_present(cn):
                raise MonitorError("monitor_schema_missing", permanent=True)
            existing = cn.execute(select(state).where(state.c.id == 1)).mappings().first()
            if existing and (existing["tenant_id"] != self.config.tenant_id
                             or existing["target_user_id"] != self.config.target_user_id):
                raise MonitorError("monitor_identity_mismatch", permanent=True)
            snapshot = {
                "target_upn": self.config.target_upn,
                "notifications_enabled": self.config.notifications_enabled,
                "sender": safe_address(self.config.mail_from),
                "email_to": safe_address(self.config.email_to),
                "teams_email_to": safe_address(self.config.teams_email_to),
            }
            if existing:
                cn.execute(update(state).where(state.c.id == 1).values(**snapshot))
            else:
                cn.execute(insert(state).values(
                    id=1, tenant_id=self.config.tenant_id, target_user_id=self.config.target_user_id,
                    retention_floor=year_ago(now), **snapshot,
                ))
                for source in SOURCES:
                    cn.execute(insert(sources).values(source=source, failures=0))
            if cn.execute(select(func.count()).select_from(sources)).scalar_one() != len(SOURCES):
                raise MonitorError("monitor_state_incomplete", permanent=True)

    def retain(self):
        now = self.clock()
        with self.transaction() as cn:
            previous = aware(cn.execute(select(state.c.retention_floor)).scalar_one())
            floor = max(previous, year_ago(now))
            cn.execute(update(state).values(retention_floor=floor))
            cn.execute(update(sources).where(sources.c.coverage_detected_at < floor).values(
                coverage_error_code=None, coverage_gap_since=None, coverage_detected_at=None,
            ))
            cn.execute(delete(attempts).where(attempts.c.started_at < floor))
            cn.execute(delete(notifications).where(
                notifications.c.created_at < floor,
                ~select(attempts.c.id).where(attempts.c.notification_id == notifications.c.id).exists(),
            ))
            cn.execute(delete(events).where(
                events.c.observed_at < floor,
                ~select(notifications.c.id).where(notifications.c.event_id == events.c.id).exists(),
            ))

    def _queue_recipients(self):
        if not self.config.notifications_enabled:
            return []
        if self.config.email_to.casefold() == self.config.teams_email_to.casefold():
            return []
        # Bad sender credentials must not block collection. Valid recipients are
        # captured at event ingestion; invalid addresses never become an outbox.
        return [(channel, recipient) for channel, value in (
            ("email", self.config.email_to), ("teams_email", self.config.teams_email_to),
        ) if (recipient := safe_address(value))]

    def _persist(self, cn, event, floor):
        if event["occurred_at"] < floor:
            return
        insert_event = pg_insert if cn.dialect.name == "postgresql" else sqlite_insert
        added = cn.execute(insert_event(events).values(**event).on_conflict_do_nothing(
            index_elements=["source", "source_id"]
        ).returning(events.c.id)).scalar_one_or_none()
        if added is None:
            return
        for channel, recipient in self._queue_recipients():
            cn.execute(insert(notifications).values(
                id=str(uuid4()), event_id=event["id"], channel=channel, recipient=recipient,
                status="pending", attempts=0, created_at=event["observed_at"],
                next_attempt_at=event["observed_at"],
            ))

    def collect(self, source, max_pages=MAX_PAGES):
        now = self.clock()
        with self.transaction() as cn:
            row = dict(cn.execute(select(sources).where(sources.c.source == source)).mappings().one())
            previous = aware(row["completed_until"]) or aware(row["window_end"])
            if previous is not None and now - previous > timedelta(hours=LOOKBACK_HOURS):
                row["coverage_error_code"] = row["coverage_error_code"] or source + "_coverage_unverified"
                row["coverage_gap_since"] = min(aware(row["coverage_gap_since"]) or previous, previous)
                cn.execute(update(sources).where(sources.c.source == source).values(
                    coverage_error_code=row["coverage_error_code"],
                    coverage_gap_since=row["coverage_gap_since"], coverage_detected_at=now,
                ))
            if row["next_attempt_at"] and aware(row["next_attempt_at"]) > now:
                return False
            floor = aware(cn.execute(select(state.c.retention_floor)).scalar_one())
            if row["window_end"] is None:
                anchor = aware(row["completed_until"]) or now
                start = max(anchor - timedelta(hours=LOOKBACK_HOURS), floor)
                row.update(window_start=start, window_end=now, continuation=None)
                cn.execute(update(sources).where(sources.c.source == source).values(
                    window_start=start, window_end=now, continuation=None,
                ))
        for _ in range(max_pages):
            if self.stop():
                return False
            try:
                self.guard()
                records, continuation = self.reader.page(
                    source, self.config.target_user_id, aware(row["window_start"]),
                    aware(row["window_end"]), row["continuation"],
                )
                self.guard()
                if not isinstance(records, list):
                    raise MonitorError("collection_response_invalid")
                if continuation is not None:
                    continuation_query(GRAPH + COLLECTIONS[source] + "?" + continuation, source)
                    if continuation == row["continuation"]:
                        raise MonitorError("collection_pagination_loop")
                observed = self.clock()
                normalized = []
                for record in records:
                    event = normalize(record, source, self.config.target_user_id, self.config.target_upn, observed)
                    if event:
                        if not aware(row["window_start"]) <= event["occurred_at"] <= aware(row["window_end"]):
                            raise MonitorError("collection_record_outside_window")
                        normalized.append(event)
                # Events, both outboxes, and the page checkpoint are atomic.
                # No provider request executes inside this transaction.
                with self.transaction() as cn:
                    floor = aware(cn.execute(select(state.c.retention_floor)).scalar_one())
                    for event in normalized:
                        self._persist(cn, event, floor)
                    values = dict(continuation=continuation, failures=0, next_attempt_at=None, last_error_code=None)
                    if continuation is None:
                        values.update(completed_until=row["window_end"], window_start=None,
                                      window_end=None, last_success_at=observed)
                    cn.execute(update(sources).where(sources.c.source == source).values(**values))
                row["continuation"] = continuation
                if continuation is None:
                    return True
            except MonitorError as error:
                with self.transaction() as cn:
                    failures = cn.execute(select(sources.c.failures).where(sources.c.source == source)).scalar_one() + 1
                    values = dict(
                        failures=failures, last_error_code=error.code,
                        next_attempt_at=self.clock() + timedelta(seconds=backoff(failures, error.retry_after)),
                    )
                    if error.code == "collection_cursor_expired":
                        # Replay the SAME frozen window; never advance past an expired cursor.
                        values["continuation"] = None
                        values.update(
                            coverage_error_code=row["coverage_error_code"] or source + "_cursor_coverage_unverified",
                            coverage_gap_since=min(aware(row["coverage_gap_since"]) or aware(row["window_start"]),
                                                   aware(row["window_start"])),
                            coverage_detected_at=self.clock(),
                        )
                    cn.execute(update(sources).where(sources.c.source == source).values(**values))
                return False
        return False

    def _claim(self, channel):
        now = self.clock()
        with self.transaction() as cn:
            item = cn.execute(select(notifications).where(
                notifications.c.channel == channel,
                notifications.c.status.in_(("pending", "retrying")),
                notifications.c.next_attempt_at <= now,
            ).order_by(notifications.c.next_attempt_at, notifications.c.id).limit(1)).mappings().first()
            if not item:
                return None
            item = dict(item)
            if item["attempts"] >= MAX_ATTEMPTS:
                cn.execute(update(notifications).where(notifications.c.id == item["id"]).values(
                    status="failed", next_attempt_at=None,
                ))
                return False
            event = dict(cn.execute(select(events).where(events.c.id == item["event_id"])).mappings().one())
            attempt_id = str(uuid4())
            item["attempts"] += 1
            # Persist uncertainty BEFORE the network boundary. A crash leaves
            # durable, visible uncertainty and a bounded retry after restart.
            cn.execute(update(notifications).where(notifications.c.id == item["id"]).values(
                status="retrying", attempts=item["attempts"], last_attempt_at=now,
                last_error_code="send_uncertain", next_attempt_at=now + timedelta(seconds=120),
            ))
            cn.execute(insert(attempts).values(
                id=attempt_id, notification_id=item["id"], started_at=now,
                outcome="uncertain", error_code="send_uncertain",
            ))
        return item, event, attempt_id

    def deliver(self):
        if not self.config.notifications_enabled:
            return
        try:
            self.config.validate_sender(include_recipients=False)
            if self.sender is None:
                if self.sender_factory is None:
                    raise MonitorError("sender_unavailable")
                self.sender = self.sender_factory()
        except MonitorError as error:
            with self.transaction() as cn:
                cn.execute(update(state).values(delivery_error_code=error.code,
                                                last_notification_work_at=self.clock()))
            return
        recipient_error = None
        if len(self._queue_recipients()) != 2:
            recipient_error = "recipient_configuration_invalid"
        with self.transaction() as cn:
            cn.execute(update(state).values(delivery_error_code=recipient_error))
        # Round-robin keeps either destination from starving the other.
        deadline = time.monotonic() + MAX_DELIVERY_SECONDS
        for _ in range(MAX_DELIVERIES_PER_CHANNEL):
            for channel in ("email", "teams_email"):
                if self.stop() or time.monotonic() >= deadline:
                    with self.transaction() as cn:
                        cn.execute(update(state).values(last_notification_work_at=self.clock()))
                    return
                claimed = self._claim(channel)
                if not claimed:
                    continue
                item, event, attempt_id = claimed
                error = None
                self.guard()
                try:
                    self.sender.send(item["recipient"], event)
                except MonitorError as exc:
                    error = exc
                self.guard()
                now = self.clock()
                with self.transaction() as cn:
                    if error:
                        terminal = error.permanent or item["attempts"] >= MAX_ATTEMPTS
                        values = dict(
                            status="failed" if terminal else "retrying", last_error_code=error.code,
                            next_attempt_at=None if terminal else now + timedelta(
                                seconds=backoff(item["attempts"], error.retry_after)),
                        )
                    else:
                        values = dict(status="accepted", accepted_at=now, last_error_code=None, next_attempt_at=None)
                    cn.execute(update(notifications).where(notifications.c.id == item["id"]).values(**values))
                    cn.execute(update(attempts).where(attempts.c.id == attempt_id).values(
                        finished_at=now, outcome="accepted" if error is None else (
                            "uncertain" if error.code == "send_uncertain" else "failed"),
                        error_code=error.code if error else None,
                    ))
        with self.transaction() as cn:
            cn.execute(update(state).values(last_notification_work_at=self.clock()))

    def cycle(self):
        self.retain()
        with self.transaction() as cn:
            cn.execute(update(state).values(last_cycle_at=self.clock()))
        completed = [self.collect(source) for source in SOURCES]
        with self.transaction() as cn:
            errors = list(cn.execute(select(sources.c.last_error_code)).scalars())
            values = {"last_error_code": next((error for error in errors if error), None)}
            if all(completed) and not values["last_error_code"]:
                values["last_success_at"] = self.clock()
            cn.execute(update(state).values(**values))
        if not self.stop():
            self.deliver()
