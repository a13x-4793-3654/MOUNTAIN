from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer,
    MetaData, String, Table, Text, UniqueConstraint, inspect, text,
)
from sqlalchemy.schema import CreateColumn

from .settings import MonitorError

metadata = MetaData()
state = Table(
    "monitor_state", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("tenant_id", String(36), nullable=False),
    Column("target_user_id", String(36), nullable=False),
    Column("target_upn", String(254), nullable=False),
    Column("notifications_enabled", Boolean, nullable=False),
    Column("sender", String(254)),
    Column("email_to", String(254)),
    Column("teams_email_to", String(254)),
    Column("last_cycle_at", DateTime(timezone=True)),
    Column("last_success_at", DateTime(timezone=True)),
    Column("last_error_code", String(64)),
    Column("last_notification_work_at", DateTime(timezone=True)),
    Column("delivery_error_code", String(64)),
    Column("retention_floor", DateTime(timezone=True), nullable=False),
    CheckConstraint("id = 1", name="monitor_single_identity"),
)
sources = Table(
    "monitor_sources", metadata,
    Column("source", String(24), primary_key=True),
    Column("completed_until", DateTime(timezone=True)),
    Column("window_start", DateTime(timezone=True)),
    Column("window_end", DateTime(timezone=True)),
    # Only the validated continuation query is stored, never a raw provider URL.
    Column("continuation", Text),
    Column("last_success_at", DateTime(timezone=True)),
    Column("last_error_code", String(64)),
    Column("coverage_error_code", String(64)),
    Column("coverage_gap_since", DateTime(timezone=True)),
    Column("coverage_detected_at", DateTime(timezone=True)),
    Column("failures", Integer, nullable=False, default=0),
    Column("next_attempt_at", DateTime(timezone=True)),
    CheckConstraint("source IN ('sign_ins','directory_audits')", name="monitor_source_valid"),
)
events = Table(
    "monitor_events", metadata,
    Column("id", String(36), primary_key=True),
    Column("source", String(24), nullable=False),
    Column("source_id", String(256), nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False, index=True),
    Column("observed_at", DateTime(timezone=True), nullable=False),
    Column("activity", String(256), nullable=False),
    Column("outcome", String(32), nullable=False),
    Column("actor", String(254)),
    Column("ip_address", String(45)),
    Column("app_display_name", String(256)),
    UniqueConstraint("source", "source_id", name="monitor_event_source_unique"),
)
notifications = Table(
    "monitor_notifications", metadata,
    Column("id", String(36), primary_key=True),
    Column("event_id", String(36), ForeignKey(events.c.id), nullable=False),
    Column("channel", String(16), nullable=False),
    Column("recipient", String(254), nullable=False),
    Column("status", String(16), nullable=False),
    Column("attempts", Integer, nullable=False, default=0),
    Column("last_attempt_at", DateTime(timezone=True)),
    Column("accepted_at", DateTime(timezone=True)),
    Column("last_error_code", String(64)),
    Column("next_attempt_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("event_id", "channel", name="monitor_notification_unique"),
    CheckConstraint("status IN ('pending','retrying','accepted','failed')", name="monitor_notification_status"),
    CheckConstraint("channel IN ('email','teams_email')", name="monitor_notification_channel"),
)
Index("monitor_notification_due", notifications.c.status, notifications.c.next_attempt_at)
attempts = Table(
    "monitor_notification_attempts", metadata,
    Column("id", String(36), primary_key=True),
    Column("notification_id", String(36), ForeignKey(notifications.c.id), nullable=False, index=True),
    Column("started_at", DateTime(timezone=True), nullable=False, index=True),
    Column("finished_at", DateTime(timezone=True)),
    Column("outcome", String(16), nullable=False),
    Column("error_code", String(64)),
)


def ensure_monitor_schema(engine) -> None:
    """API migration hook. The restricted worker never invokes DDL."""
    if engine.dialect.name != "postgresql":
        raise MonitorError("database_postgresql_required", permanent=True)
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(724391, 1)"))
        metadata.create_all(connection)
        preparer = connection.dialect.identifier_preparer
        name = preparer.quote(sources.name)
        schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
        if schema:
            name = preparer.quote_schema(schema) + "." + name
        for column in ("coverage_error_code", "coverage_gap_since", "coverage_detected_at"):
            definition = str(CreateColumn(sources.c[column]).compile(dialect=connection.dialect))
            connection.execute(text(f"ALTER TABLE {name} ADD COLUMN IF NOT EXISTS {definition}"))


def schema_present(connection) -> bool:
    schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
    inspector = inspect(connection)
    if not all(inspector.has_table(table.name, schema=schema) for table in metadata.sorted_tables):
        return False
    present = {column["name"] for column in inspector.get_columns(sources.name, schema=schema)}
    return all(column.name in present for column in sources.c)
