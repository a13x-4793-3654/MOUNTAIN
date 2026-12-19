from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Index, LargeBinary, MetaData, String, Table, Text, text, update,
)

metadata = MetaData()
commands = Table(
    "directory_commands", metadata,
    Column("id", String(36), primary_key=True),
    Column("action", String(24), nullable=False),
    Column("target_id", String(36), nullable=False),
    Column("actor_id", String(36), nullable=False),
    Column("actor_identity", String(73), nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("submission_id", String(36)),
    Column("submission_started_at", DateTime(timezone=True)),
    Column("result_submission_id", String(36)),
    Column("result_origin", String(24)),
    Column("approval_id", String(36)),
    Column("state", String(24), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("completed_at", DateTime(timezone=True)),
    Column("attribute_names", Text, nullable=False),
    Column("operation_json", Text),
    CheckConstraint("state IN ('pending_approval','processing','pending','succeeded','failed','unknown',"
                    "'rejected','cancelled','stale','expired')", name="directory_command_state"),
)
submission_id_index = Index(
    "directory_command_submission_id_unique", commands.c.submission_id, unique=True,
    postgresql_where=commands.c.submission_id.is_not(None),
    sqlite_where=commands.c.submission_id.is_not(None),
)
approvals = Table(
    "directory_approvals", metadata,
    Column("id", String(36), primary_key=True),
    Column("target_id", String(36), nullable=False, index=True),
    Column("requester_id", String(36), nullable=False),
    Column("requester_identity", String(73), nullable=False, index=True),
    Column("requester_name", String(200), nullable=False),
    Column("proposal_enc", LargeBinary, nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("status", String(24), nullable=False),
    Column("requested_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("domain_controller", String(256)),
    Column("approved_by", String(36)),
    Column("approved_identity", String(73)),
    Column("approved_by_name", String(200)),
    Column("approved_at", DateTime(timezone=True)),
    Column("completed_at", DateTime(timezone=True)),
    Column("review_token_hash", String(64)),
    Column("review_identity", String(73)),
    Column("review_actor_id", String(36)),
    Column("review_expires_at", DateTime(timezone=True)),
    Column("review_enc", LargeBinary),
    Column("review_attempt", String(36)),
    Column("decision_enc", LargeBinary),
    CheckConstraint("status IN ('pending','processing','succeeded','failed','unknown','rejected',"
                    "'cancelled','stale','expired')", name="directory_approval_status"),
)
Index("directory_approval_history", approvals.c.requested_at, approvals.c.id)
reset_secrets = Table(
    "directory_reset_secrets", metadata,
    Column("operation_id", String(36), primary_key=True),
    Column("secret_enc", LargeBinary),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
    Column("consumed_at", DateTime(timezone=True)),
)
cloud_recovery = Table(
    "directory_cloud_recovery", metadata,
    Column("id", String(36), primary_key=True),
    Column("target_id", String(36), nullable=False),
    Column("cloud_id", String(36), nullable=False),
    Column("actor_id", String(36), nullable=False),
    Column("actor_identity", String(73), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("state", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("next_poll_at", DateTime(timezone=True)),
    Column("location", Text),
    Column("secret_enc", LargeBinary),
    Column("consumed_at", DateTime(timezone=True)),
    CheckConstraint("kind IN ('password','tap')", name="directory_cloud_recovery_kind"),
    CheckConstraint("state IN ('processing','pending','succeeded','failed','unknown','expired')",
                    name="directory_cloud_recovery_state"),
)
Index(
    "directory_cloud_password_active", cloud_recovery.c.target_id, unique=True,
    postgresql_where=text("kind = 'password' AND state IN ('processing','pending','unknown','expired')"),
    sqlite_where=text("kind = 'password' AND state IN ('processing','pending','unknown','expired')"),
)
audit = Table(
    "directory_audit", metadata,
    Column("id", String(36), primary_key=True),
    Column("operation_id", String(36), nullable=False, index=True),
    Column("event", String(48), nullable=False),
    Column("actor_id", String(36), nullable=False),
    Column("actor_identity", String(73), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("executor_id", String(36)),
    Column("target_id", String(36), nullable=False),
    Column("action", String(24), nullable=False),
    Column("attribute_names", Text, nullable=False),
    Column("domain_controller", String(256)),
    Column("self_approval", Boolean, nullable=False, default=False),
)


def expire_cloud_recovery(connection, now):
    connection.execute(update(cloud_recovery).where(
        cloud_recovery.c.expires_at <= now).values(secret_enc=None))
    connection.execute(update(cloud_recovery).where(
        cloud_recovery.c.expires_at <= now,
        cloud_recovery.c.state.in_(["processing", "pending"])).values(state="expired"))


def ensure_directory_role(connection):
    connection.execute(text(
        "INSERT INTO roles (role_key, role_name, description, is_builtin) "
        "VALUES ('directory_operator', 'AD 操作担当', 'Entra グループ対応による AD 操作担当。管理者の自動兼任なし。', TRUE) "
        "ON CONFLICT (role_key) DO NOTHING"
    ))
    for key, label, category, order in (
        ("screen.directory", "AD ユーザー管理", "screen", 150),
        ("action.directory.manage", "AD 操作（承認対象は別途承認）", "action", 300),
    ):
        connection.execute(text(
            "INSERT INTO permissions (perm_key, perm_name, category, sort_order) "
            "VALUES (:key, :label, :category, :ordering) ON CONFLICT (perm_key) DO NOTHING"
        ), {"key": key, "label": label, "category": category, "ordering": order})
        connection.execute(text(
            "INSERT INTO role_permissions (role_id, perm_key) "
            "SELECT id, :key FROM roles WHERE role_key = 'directory_operator' ON CONFLICT DO NOTHING"
        ), {"key": key})


def ensure_directory_schema(engine):
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Directory workflows require PostgreSQL")
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                           {"key": "mountain.directory.schema.v2"})
        metadata.create_all(connection)
        for name, sql_type in (
            ("submission_id", "VARCHAR(36)"),
            ("submission_started_at", "TIMESTAMP WITH TIME ZONE"),
            ("result_submission_id", "VARCHAR(36)"),
            ("result_origin", "VARCHAR(24)"),
        ):
            connection.execute(text(
                f"ALTER TABLE directory_commands ADD COLUMN IF NOT EXISTS {name} {sql_type}"
            ))
        submission_id_index.create(connection, checkfirst=True)
        ensure_directory_role(connection)
