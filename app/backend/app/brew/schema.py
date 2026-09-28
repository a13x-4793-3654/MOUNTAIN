from sqlalchemy import (
    CheckConstraint, Column, DateTime, Index, Integer, LargeBinary, MetaData,
    String, Table, Text, text,
)
from sqlalchemy.schema import CreateColumn

metadata = MetaData()
workflows = Table(
    "brew_workflows", metadata,
    Column("id", String(36), primary_key=True),
    Column("account_key", String(64), nullable=False, index=True),
    Column("active_account_key", String(64), unique=True),
    Column("active_target_key", String(64), unique=True),
    Column("session_hash", String(64), unique=True),
    Column("stage", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
    Column("guard_until", DateTime(timezone=True)),
    Column("verified_at", DateTime(timezone=True)),
    Column("issuing_at", DateTime(timezone=True)),
    Column("profile_enc", LargeBinary),
    Column("subject_enc", LargeBinary),
    Column("verified_contact_label", String(320)),
    Column("decision_outcome", String(16)),
    Column("decision_reason", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("contact_id", String(40)),
    Column("otp_hash", String(64)),
    Column("otp_expires_at", DateTime(timezone=True)),
    Column("otp_attempts", Integer, nullable=False, default=0),
    Column("send_count", Integer, nullable=False, default=0),
    Column("last_sent_at", DateTime(timezone=True)),
    Column("tap_enc", LargeBinary),
    Column("tap_expires_at", DateTime(timezone=True)),
    Column("reason", Text),
    Column("notification_warning", Text),
    Column("approver_oid", String(36)),
    Column("approver_name", String(256)),
    Column("approver_upn", String(320)),
    # Route C (linked identity account + Verified ID presentation with Face Check).
    Column("linked_status", String(16)),
    Column("presentation_state", String(64)),
    Column("presentation_request_id", String(128)),
    Column("presentation_expires_at", DateTime(timezone=True)),
    Column("presentation_attempts", Integer),
    Column("presentation_enc", LargeBinary),
    CheckConstraint("stage IN ('contact','verify','pending','issuing','approved',"
                    "'rejected','expired','locked','failed')", name="brew_stage_valid"),
    CheckConstraint("otp_attempts >= 0 AND otp_attempts <= 5", name="brew_attempts_bounded"),
    CheckConstraint("send_count >= 0 AND send_count <= 3", name="brew_sends_bounded"),
)
Index("brew_approval_queue", workflows.c.verified_at, workflows.c.created_at)
rates = Table(
    "brew_rate_limits", metadata,
    Column("key", String(100), primary_key=True),
    Column("window_start", DateTime(timezone=True), nullable=False),
    Column("count", Integer, nullable=False),
)
audit = Table(
    "brew_audit", metadata,
    Column("id", String(36), primary_key=True),
    Column("workflow_id", String(36), index=True),
    Column("event", String(48), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("actor_oid", String(36)),
    Column("actor_name", String(256)),
    Column("actor_upn", String(320)),
)
HISTORY_COLUMNS = ("subject_enc", "verified_contact_label", "decision_outcome", "decision_reason", "decided_at")
LINKED_COLUMNS = ("linked_status", "presentation_state", "presentation_request_id",
                  "presentation_expires_at", "presentation_attempts", "presentation_enc")


def advisory_lock(connection, key: str) -> None:
    if connection.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


def ensure_brew_schema(engine) -> None:
    """Runs for both existing volumes and fresh databases, independently of baseline seeds."""
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Brew requires PostgreSQL")
    with engine.begin() as connection:
        advisory_lock(connection, "mountain.brew.schema.v1")
        metadata.create_all(connection)
        # create_all leaves existing tables unchanged. Add only the new nullable history and
        # route C fields, using the metadata's types, so earlier Brew installations also upgrade.
        preparer = connection.dialect.identifier_preparer
        table_name = preparer.quote(workflows.name)
        schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
        if schema:
            table_name = preparer.quote_schema(schema) + "." + table_name
        for name in HISTORY_COLUMNS + LINKED_COLUMNS:
            definition = str(CreateColumn(workflows.c[name]).compile(dialect=connection.dialect))
            connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {definition}"))
