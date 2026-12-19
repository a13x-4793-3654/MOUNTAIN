from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Index, Integer, MetaData, String, Table, Text, inspect, text,
)

REQUEST_STATUSES = ("pending", "approved", "activating", "active", "ended",
                    "rejected", "cancelled", "expired", "failed")
OPEN_STATUSES = ("pending", "approved", "activating", "active")
ASSIGNMENT_STATUSES = ("creating", "active", "removed", "missing", "conflict", "failed")

metadata = MetaData()

definitions = Table(
    "jit_definitions", metadata,
    Column("id", String(36), primary_key=True),
    Column("name", String(120), nullable=False, unique=True),
    Column("enabled", Boolean, nullable=False),
    Column("current_version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", String(36), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("updated_by", String(36), nullable=False),
)

# Immutable, one row per saved version. Only the worker can produce "attestation".
definition_versions = Table(
    "jit_definition_versions", metadata,
    Column("definition_id", String(36), primary_key=True),
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("content", Text, nullable=False),
    Column("content_sha256", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", String(36), nullable=False),
    Column("created_by_name", String(256)),
    Column("evidence_id", String(36), nullable=False),
    Column("attestation", String(64)),
    Column("attested_at", DateTime(timezone=True)),
    Column("attest_error", String(64)),
)

# Entra-issued step-up access tokens recorded by the API. The worker verifies
# them independently and clears the raw token once it no longer needs it.
evidence = Table(
    "jit_evidence", metadata,
    Column("id", String(36), primary_key=True),
    Column("purpose", String(16), nullable=False),
    Column("subject", String(96), nullable=False),
    Column("actor_oid", String(36), nullable=False),
    Column("content_sha256", String(64), nullable=False),
    Column("token", Text),
    Column("token_sha256", String(64), nullable=False),
    Column("uti", String(128), nullable=False, unique=True),
    Column("issued_at", DateTime(timezone=True), nullable=False),
    Column("acrs", String(128)),
    Column("amr", String(128)),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("verified_at", DateTime(timezone=True)),
    Column("verify_error", String(64)),
    CheckConstraint("purpose IN ('definition','request','approval')", name="jit_evidence_purpose"),
)

requests = Table(
    "jit_requests", metadata,
    Column("id", String(36), primary_key=True),
    Column("definition_id", String(36), nullable=False, index=True),
    Column("definition_version", Integer, nullable=False),
    Column("requester_oid", String(36), nullable=False, index=True),
    Column("requester_upn", String(320)),
    Column("requester_name", String(256)),
    Column("justification", Text, nullable=False),
    Column("minutes", Integer, nullable=False),
    # Part of the signed request digest: whether the requester chose to approve it themselves.
    Column("self_approve", Boolean, nullable=False, default=False),
    Column("status", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("approval_deadline", DateTime(timezone=True), nullable=False),
    Column("decided_at", DateTime(timezone=True)),
    Column("approver_oid", String(36)),
    Column("approver_upn", String(320)),
    Column("approver_name", String(256)),
    Column("decision_comment", Text),
    Column("request_evidence_id", String(36), nullable=False),
    Column("approval_evidence_id", String(36)),
    Column("activated_at", DateTime(timezone=True)),
    Column("expires_at", DateTime(timezone=True)),
    Column("end_requested_at", DateTime(timezone=True)),
    Column("end_requested_by", String(36)),
    Column("end_requested_by_name", String(256)),
    Column("end_reason", String(24)),
    Column("ended_at", DateTime(timezone=True)),
    Column("failure_code", String(64)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("status IN ('pending','approved','activating','active','ended',"
                    "'rejected','cancelled','expired','failed')", name="jit_request_status"),
    CheckConstraint("minutes > 0", name="jit_request_minutes"),
)
Index("jit_request_queue", requests.c.status, requests.c.created_at)

assignments = Table(
    "jit_assignments", metadata,
    Column("id", String(36), primary_key=True),
    Column("request_id", String(36), nullable=False, index=True),
    Column("role_id", String(36), nullable=False),
    Column("principal_id", String(36), nullable=False),
    Column("assignment_id", String(160)),
    Column("status", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("removed_at", DateTime(timezone=True)),
    Column("checked_at", DateTime(timezone=True)),
    Column("error_code", String(64)),
    CheckConstraint("status IN ('creating','active','removed','missing','conflict','failed')",
                    name="jit_assignment_status"),
)

# Hash-chained, append-only by convention; the chain makes silent edits detectable.
audit = Table(
    "jit_audit", metadata,
    Column("seq", Integer, primary_key=True, autoincrement=False),
    Column("at", DateTime(timezone=True), nullable=False, index=True),
    Column("actor_type", String(16), nullable=False),
    Column("actor_oid", String(36)),
    Column("actor_name", String(256)),
    Column("action", String(48), nullable=False),
    Column("request_id", String(36), index=True),
    Column("definition_id", String(36)),
    Column("detail", Text, nullable=False),
    Column("prev_hash", String(64), nullable=False),
    Column("hash", String(64), nullable=False, unique=True),
)

outbox = Table(
    "jit_outbox", metadata,
    Column("id", String(36), primary_key=True),
    Column("kind", String(24), nullable=False),
    Column("payload", Text, nullable=False),
    Column("status", String(16), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("done_at", DateTime(timezone=True)),
    Column("last_error", String(64)),
    CheckConstraint("kind IN ('mail','revoke_sessions')", name="jit_outbox_kind"),
    CheckConstraint("status IN ('pending','done','failed')", name="jit_outbox_status"),
)
Index("jit_outbox_due", outbox.c.status, outbox.c.next_attempt_at)

alerts = Table(
    "jit_alerts", metadata,
    Column("id", String(36), primary_key=True),
    Column("at", DateTime(timezone=True), nullable=False, index=True),
    Column("kind", String(48), nullable=False),
    Column("severity", String(16), nullable=False),
    Column("message", Text, nullable=False),
    Column("request_id", String(36)),
    Column("dedupe_key", String(200)),
    Column("acknowledged_at", DateTime(timezone=True)),
    Column("acknowledged_by", String(36)),
    Column("acknowledged_by_name", String(256)),
    CheckConstraint("severity IN ('info','warning','critical')", name="jit_alert_severity"),
)
Index("jit_alert_dedupe", alerts.c.dedupe_key, alerts.c.acknowledged_at)

role_catalog = Table(
    "jit_role_catalog", metadata,
    Column("role_id", String(36), primary_key=True),
    Column("display_name", String(256), nullable=False),
    Column("description", Text),
    Column("is_builtin", Boolean, nullable=False),
    Column("is_privileged", Boolean),
    Column("synced_at", DateTime(timezone=True), nullable=False),
    # First time the worker listed this role's assignments; earlier ones become the baseline.
    Column("baseline_at", DateTime(timezone=True)),
)

# Role assignments of watched roles that JIT did not create (standing/out-of-band).
standing = Table(
    "jit_standing", metadata,
    Column("assignment_id", String(160), primary_key=True),
    Column("role_id", String(36), nullable=False),
    Column("principal_id", String(36), nullable=False),
    Column("principal_type", String(32)),
    Column("principal_name", String(256)),
    Column("principal_upn", String(320)),
    Column("first_seen", DateTime(timezone=True), nullable=False),
    Column("last_seen", DateTime(timezone=True), nullable=False),
    Column("status", String(16), nullable=False),
    Column("acknowledged_at", DateTime(timezone=True)),
    Column("acknowledged_by", String(36)),
    CheckConstraint("status IN ('baseline','new','gone')", name="jit_standing_status"),
)

worker_state = Table(
    "jit_worker_state", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("heartbeat_at", DateTime(timezone=True)),
    Column("last_success_at", DateTime(timezone=True)),
    Column("last_reconcile_at", DateTime(timezone=True)),
    Column("last_catalog_at", DateTime(timezone=True)),
    Column("policy_ok", Boolean),
    Column("policy_checked_at", DateTime(timezone=True)),
    # Evidence issued before the step-up policy was confirmed is never accepted.
    Column("policy_ok_since", DateTime(timezone=True)),
    Column("policy_error", String(64)),
    Column("last_error_code", String(64)),
    CheckConstraint("id = 1", name="jit_worker_single"),
)

WORKER_TABLES = tuple(table.name for table in metadata.sorted_tables)


def ensure_jit_schema(engine) -> None:
    """API migration hook. The restricted worker login never runs DDL."""
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(724392, 0)"))
        metadata.create_all(connection)


def schema_present(connection) -> bool:
    inspector = inspect(connection)
    return all(inspector.has_table(table.name) for table in metadata.sorted_tables)
