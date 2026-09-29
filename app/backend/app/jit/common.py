from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, insert, select, text

from . import HARD_MAX_MINUTES, MAX_EXCLUDE_GROUPS, MAX_ROLES_PER_DEFINITION, MIN_MINUTES
from .schema import alerts, audit, outbox

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
GENESIS = "0" * 64


class JitError(Exception):
    """Carries only a fixed code; never provider or token text."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def stamp(value: datetime) -> str:
    return aware(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def jst(value: datetime | None) -> str:
    if value is None:
        return "-"
    return (aware(value) + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M (日本時間)")


def guid(value) -> str | None:
    if not isinstance(value, str) or not _GUID.fullmatch(value.strip()):
        return None
    parsed = UUID(value.strip())
    return None if parsed.int == 0 else str(parsed)


def guid_list(value) -> list[str] | None:
    if not isinstance(value, (list, tuple)):
        return None
    result = []
    for item in value:
        normalized = guid(item)
        if normalized is None:
            return None
        if normalized not in result:
            result.append(normalized)
    return sorted(result)


def csv_guids(value: str) -> list[str]:
    return [g for g in (guid(part) for part in (value or "").split(",")) if g]


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def clean_text(value, *, maximum: int, minimum: int = 0, multiline: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.replace("\r\n", "\n").strip()
    allowed = "\n\t" if multiline else ""
    if any((ord(c) < 32 and c not in allowed) or ord(c) == 127 for c in value):
        return None
    if not minimum <= len(value) <= maximum:
        return None
    return value


def definition_content(body: dict, *, max_minutes: int) -> dict:
    """Normalise and validate an administrator's definition. Raises JitError."""
    if not isinstance(body, dict):
        raise JitError("definition_invalid")
    name = clean_text(body.get("name"), minimum=1, maximum=120)
    description = clean_text(body.get("description", ""), maximum=1000, multiline=True)
    roles = guid_list(body.get("role_ids"))
    excluded = guid_list(body.get("exclude_group_ids", []))
    eligible = guid(body.get("eligible_group_id"))
    approver = guid(body.get("approver_group_id"))
    flags = [body.get(key) for key in ("allow_self_approval", "revoke_sessions", "enabled")]
    minutes = [body.get(key) for key in ("default_minutes", "max_minutes")]
    if name is None or description is None:
        raise JitError("definition_text_invalid")
    if not roles or len(roles) > MAX_ROLES_PER_DEFINITION:
        raise JitError("definition_roles_invalid")
    if excluded is None or len(excluded) > MAX_EXCLUDE_GROUPS:
        raise JitError("definition_exclusions_invalid")
    if eligible is None or approver is None or eligible in excluded or approver in excluded:
        raise JitError("definition_groups_invalid")
    if any(not isinstance(flag, bool) for flag in flags):
        raise JitError("definition_flags_invalid")
    if any(isinstance(m, bool) or not isinstance(m, int) for m in minutes):
        raise JitError("definition_minutes_invalid")
    default, maximum = minutes
    ceiling = min(max_minutes, HARD_MAX_MINUTES)
    if not MIN_MINUTES <= default <= maximum <= ceiling:
        raise JitError("definition_minutes_invalid")
    return {
        "name": name, "description": description, "role_ids": roles,
        "eligible_group_id": eligible, "approver_group_id": approver, "exclude_group_ids": excluded,
        "allow_self_approval": flags[0], "revoke_sessions": flags[1], "enabled": flags[2],
        "default_minutes": default, "max_minutes": maximum,
    }


def definition_digest(definition_id: str, version: int, content: dict) -> str:
    return sha256_hex(canonical({"definition_id": definition_id, "version": version, "content": content}))


def request_digest(request_id: str, definition_id: str, version: int, requester: str,
                   minutes: int, justification: str, self_approve: bool) -> str:
    return sha256_hex(canonical({
        "request_id": request_id, "definition_id": definition_id, "definition_version": version,
        "requester_oid": requester, "minutes": minutes, "justification": justification,
        "self_approve": bool(self_approve),
    }))


def approval_digest(request_id: str, approver: str) -> str:
    return sha256_hex(canonical({"request_id": request_id, "approver_oid": approver, "decision": "approve"}))


def attestation(key: bytes, definition_id: str, version: int, digest: str) -> str:
    message = canonical({"attested": "mountain-jit-definition", "definition_id": definition_id,
                         "version": version, "content_sha256": digest})
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()


def audit_record(seq: int, at: datetime, actor_type: str, actor_oid, actor_name, action: str,
                 request_id, definition_id, detail: str) -> str:
    return canonical({
        "seq": seq, "at": stamp(at), "actor_type": actor_type, "actor_oid": actor_oid,
        "actor_name": actor_name, "action": action, "request_id": request_id,
        "definition_id": definition_id, "detail": detail,
    })


def append_audit(cn, action: str, *, actor_type: str = "user", actor_oid=None, actor_name=None,
                 request_id=None, definition_id=None, detail: dict | None = None, at=None) -> None:
    if cn.dialect.name == "postgresql":
        cn.execute(text("SELECT pg_advisory_xact_lock(724392, 1)"))
    last = cn.execute(select(audit.c.seq, audit.c.hash).order_by(audit.c.seq.desc()).limit(1)).first()
    seq = last.seq + 1 if last else 1
    previous = last.hash if last else GENESIS
    at = aware(at or utcnow())
    body = canonical(detail or {})
    digest = sha256_hex(previous + audit_record(seq, at, actor_type, actor_oid, actor_name, action,
                                                request_id, definition_id, body))
    cn.execute(insert(audit).values(
        seq=seq, at=at, actor_type=actor_type, actor_oid=actor_oid, actor_name=actor_name,
        action=action, request_id=request_id, definition_id=definition_id, detail=body,
        prev_hash=previous, hash=digest,
    ))


def verify_audit_chain(cn) -> dict:
    previous = GENESIS
    count = 0
    for row in cn.execute(select(audit).order_by(audit.c.seq)):
        count += 1
        expected = sha256_hex(previous + audit_record(
            row.seq, row.at, row.actor_type, row.actor_oid, row.actor_name, row.action,
            row.request_id, row.definition_id, row.detail))
        if row.prev_hash != previous or row.hash != expected or row.seq != count:
            return {"ok": False, "entries": count, "first_invalid_seq": row.seq}
        previous = row.hash
    return {"ok": True, "entries": count, "first_invalid_seq": None}


def enqueue(cn, kind: str, payload: dict, *, at=None) -> None:
    at = aware(at or utcnow())
    cn.execute(insert(outbox).values(
        id=str(uuid4()), kind=kind, payload=canonical(payload), status="pending", attempts=0,
        next_attempt_at=at, created_at=at,
    ))


def notify(cn, subject: str, lines: list[str], *, requester: str | None = None, channel: bool = True,
           at=None) -> None:
    """Recipients are resolved by the API at send time: 'channel' means the configured
    administrator mailbox and Teams channel address."""
    audience = (["channel"] if channel else []) + (["requester"] if requester else [])
    if audience:
        enqueue(cn, "mail", {"audience": audience, "requester": requester,
                             "subject": subject, "body": "\n".join(lines)}, at=at)


def raise_alert(cn, kind: str, severity: str, message: str, *, request_id=None, dedupe_key=None,
                at=None) -> bool:
    at = aware(at or utcnow())
    if dedupe_key and cn.execute(select(alerts.c.id).where(and_(
            alerts.c.dedupe_key == dedupe_key, alerts.c.acknowledged_at.is_(None))).limit(1)).first():
        return False
    cn.execute(insert(alerts).values(
        id=str(uuid4()), at=at, kind=kind, severity=severity, message=message,
        request_id=request_id, dedupe_key=dedupe_key,
    ))
    append_audit(cn, "alert.raised", actor_type="system", request_id=request_id,
                 detail={"kind": kind, "severity": severity, "message": message}, at=at)
    notify(cn, f"[MOUNTAIN JIT] 警告: {message}", [
        f"種別: {kind}", f"重要度: {severity}", f"内容: {message}", f"日時: {jst(at)}",
        "MOUNTAIN の「特権ロール (JIT)」→「監視」で確認し、対応後に確認済みにしてください。",
    ], at=at)
    return True
