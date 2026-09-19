from __future__ import annotations

from sqlalchemy import func, select

from . import COVERAGE, FRESH_SECONDS, POLL_SECONDS, SOURCES
from .normalize import aware, utcnow
from .schema import events, notifications, schema_present, sources, state


def iso(value):
    return aware(value).isoformat() if value else None


def fresh(value, now):
    return value is not None and -60 <= (now - aware(value)).total_seconds() <= FRESH_SECONDS


def get_snapshot(engine, *, enabled: bool, events_offset=0, notifications_offset=0, limit=25, now=None):
    if events_offset < 0 or notifications_offset < 0 or not 1 <= limit <= 100:
        raise ValueError("snapshot_pagination_invalid")
    now = aware(now) or utcnow()
    result = {
        "initialized": False, "enabled": enabled,
        "collection_status": "not_started" if enabled else "disabled",
        "last_cycle_at": None, "last_success_at": None, "last_error_code": None,
        "coverage_warning_code": None, "coverage_gap_since": None,
        "target_user_id": None, "target_upn": None, "poll_interval_seconds": POLL_SECONDS,
        "retention_years": 1, "coverage": list(COVERAGE), "notifications_enabled": False,
        "sender": None, "recipients": {"email": None, "teams_email": None},
        "notification_status": "disabled", "pending_notifications": 0, "failed_notifications": 0,
        "oldest_pending_at": None, "event_total": 0, "notification_total": 0,
        "events_offset": events_offset, "notifications_offset": notifications_offset,
        "page_size": limit, "events": [], "notifications": [],
    }
    with engine.connect() as cn:
        if not schema_present(cn):
            return result
        row = cn.execute(select(state).where(state.c.id == 1)).mappings().first()
        if not row:
            return result
        source_rows = list(cn.execute(select(sources)).mappings())
        warnings = [item for item in source_rows if item["coverage_error_code"]]
        historical_codes = {
            source + suffix for source in SOURCES
            for suffix in ("_coverage_unverified", "_cursor_coverage_unverified")
        }
        current_error = row["last_error_code"]
        if current_error in historical_codes:
            current_error = None  # Earlier versions cached historical warnings here.
        result.update(
            initialized=True, last_cycle_at=iso(row["last_cycle_at"]),
            last_success_at=iso(row["last_success_at"]), last_error_code=current_error,
            target_user_id=row["target_user_id"], target_upn=row["target_upn"],
            notifications_enabled=row["notifications_enabled"], sender=row["sender"],
            recipients={"email": row["email_to"], "teams_email": row["teams_email_to"]},
        )
        if warnings:
            result["coverage_warning_code"] = (
                "multiple_sources_coverage_unverified" if len(warnings) > 1 else warnings[0]["coverage_error_code"]
            )
            gap_starts = [aware(item["coverage_gap_since"]) for item in warnings if item["coverage_gap_since"]]
            result["coverage_gap_since"] = iso(min(gap_starts)) if gap_starts else None
        if enabled:
            source_error = next((item["last_error_code"] for item in source_rows if item["last_error_code"]), None)
            if current_error or source_error:
                result["collection_status"] = "error"
                result["last_error_code"] = source_error or current_error
            elif row["last_success_at"] is None:
                result["collection_status"] = "not_started"
            elif (len(source_rows) == len(SOURCES) and fresh(row["last_success_at"], now)
                  and all(fresh(item["last_success_at"], now) and fresh(item["completed_until"], now)
                          for item in source_rows)):
                result["collection_status"] = "healthy"
            else:
                result["collection_status"] = "stale"
        result["event_total"] = cn.execute(select(func.count()).select_from(events)).scalar_one()
        result["notification_total"] = cn.execute(select(func.count()).select_from(notifications)).scalar_one()
        result["pending_notifications"] = cn.execute(select(func.count()).select_from(notifications).where(
            notifications.c.status.in_(("pending", "retrying")),
        )).scalar_one()
        result["failed_notifications"] = cn.execute(select(func.count()).select_from(notifications).where(
            notifications.c.status == "failed",
        )).scalar_one()
        result["oldest_pending_at"] = iso(cn.execute(select(func.min(notifications.c.created_at)).where(
            notifications.c.status.in_(("pending", "retrying")),
        )).scalar_one())
        if enabled and row["notifications_enabled"]:
            if not result["last_error_code"] and row["delivery_error_code"]:
                result["last_error_code"] = row["delivery_error_code"]
            if result["pending_notifications"] or result["failed_notifications"] or row["delivery_error_code"]:
                result["notification_status"] = "degraded"
            elif row["last_notification_work_at"] is None:
                result["notification_status"] = "not_started"
            elif fresh(row["last_notification_work_at"], now):
                result["notification_status"] = "healthy"
            else:
                result["notification_status"] = "degraded"
        for item in cn.execute(select(events).order_by(
            events.c.occurred_at.desc(), events.c.id,
        ).offset(events_offset).limit(limit)).mappings():
            entry = dict(item)
            for field in ("occurred_at", "observed_at"):
                entry[field] = iso(entry[field])
            result["events"].append(entry)
        for item in cn.execute(select(notifications).order_by(
            notifications.c.created_at.desc(), notifications.c.id,
        ).offset(notifications_offset).limit(limit)).mappings():
            entry = dict(item)
            for field in ("last_attempt_at", "accepted_at", "next_attempt_at", "created_at"):
                entry[field] = iso(entry[field])
            result["notifications"].append(entry)
    return result


def is_healthy(snapshot):
    return (snapshot["initialized"] and snapshot["enabled"]
            and snapshot["collection_status"] == "healthy"
            and snapshot["notification_status"] == (
                "healthy" if snapshot["notifications_enabled"] else "disabled"))
