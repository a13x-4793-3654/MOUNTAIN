from __future__ import annotations

import ipaddress
import json
import re
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from .settings import MonitorError


def utcnow():
    return datetime.now(timezone.utc)


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def short(value, length=256, *, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise MonitorError("collection_record_invalid")
    value = re.sub(r"https?://\S+", "[url]", value, flags=re.IGNORECASE)
    result = "".join(c for c in value if c.isprintable()).strip()[:length]
    if required and not result:
        raise MonitorError("collection_record_invalid")
    return result


def instant(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise MonitorError("collection_record_invalid") from None


def reference(value, identities, depth=0):
    if depth > 30:
        raise MonitorError("collection_record_invalid")
    if isinstance(value, str):
        return value.casefold() in identities
    if isinstance(value, list):
        return any(reference(item, identities, depth + 1) for item in value)
    if isinstance(value, dict):
        return any(reference(item, identities, depth + 1) for item in value.values())
    return False


def directory_related(record, target_id, upn):
    identities = {target_id.casefold(), upn.casefold()}
    initiator = record.get("initiatedBy")
    resources = record.get("targetResources")
    initiator = {} if initiator is None else initiator
    resources = [] if resources is None else resources
    if not isinstance(initiator, dict) or not isinstance(resources, list):
        raise MonitorError("collection_record_invalid")
    user = initiator.get("user")
    user = {} if user is None else user
    if not isinstance(user, dict):
        raise MonitorError("collection_record_invalid")
    related = isinstance(user.get("id"), str) and user["id"].casefold() == target_id.casefold()
    uncertain_reference = False
    for resource in resources:
        if not isinstance(resource, dict):
            raise MonitorError("collection_record_invalid")
        if (isinstance(resource.get("id"), str) and resource["id"].casefold() == target_id.casefold()
                and str(resource.get("type", "User")).casefold() == "user"):
            related = True
        properties = resource.get("modifiedProperties")
        properties = [] if properties is None else properties
        if not isinstance(properties, list):
            raise MonitorError("collection_record_invalid")
        for prop in properties:
            if not isinstance(prop, dict):
                raise MonitorError("collection_record_invalid")
            for field in ("oldValue", "newValue"):
                raw = prop.get(field)
                if raw is None or raw == "":
                    continue
                if not isinstance(raw, str):
                    raise MonitorError("collection_record_invalid")
                if raw.casefold() in identities:
                    related = True
                    continue
                if related:
                    continue
                try:
                    value = json.loads(raw)
                except (ValueError, RecursionError):
                    # Graph defines these as strings, not JSON. Plaintext is valid;
                    # damaged structured text with a potential target reference is
                    # uncertain only when no independent actor/target link exists.
                    if (raw.lstrip().startswith(("{", "[", '"'))
                            and any(identity in raw.casefold() for identity in identities)):
                        uncertain_reference = True
                else:
                    try:
                        related = reference(value, identities)
                    except MonitorError:
                        if any(identity in raw.casefold() for identity in identities):
                            uncertain_reference = True
    if not related and uncertain_reference:
        raise MonitorError("collection_reference_uncertain")
    return related


def normalize(record, source, target_id, upn, observed_at):
    if not isinstance(record, dict):
        raise MonitorError("collection_record_invalid")
    if source == "sign_ins":
        user_id = record.get("userId")
        if not isinstance(user_id, str):
            raise MonitorError("collection_record_invalid")
        if user_id.casefold() != target_id.casefold():
            return None
        if record.get("isInteractive") is False:
            return None
        if "isInteractive" in record and record["isInteractive"] is not True:
            raise MonitorError("collection_related_record_invalid")
        occurred = instant(record.get("createdDateTime"))
        status = record.get("status")
        if (not isinstance(status, dict) or not isinstance(status.get("errorCode"), int)
                or isinstance(status["errorCode"], bool)):
            raise MonitorError("collection_related_record_invalid")
        outcome = "success" if status["errorCode"] == 0 else "failure"
        activity = "Interactive sign-in"
        actor = short(record.get("userPrincipalName") or target_id, 254)
        ip = record.get("ipAddress")
        app = short(record.get("appDisplayName"))
    else:
        if not directory_related(record, target_id, upn):
            return None
        occurred = instant(record.get("activityDateTime"))
        activity = short(record.get("activityDisplayName"), required=True)
        result = record.get("result")
        if not isinstance(result, str) or not result:
            raise MonitorError("collection_related_record_invalid")
        outcome = result if result in ("success", "failure", "timeout", "unknownFutureValue") else "unknown"
        initiated = record.get("initiatedBy")
        initiated = {} if initiated is None else initiated
        actor_info = initiated.get("user") or initiated.get("app") or {}
        if not isinstance(actor_info, dict):
            raise MonitorError("collection_related_record_invalid")
        actor = short(actor_info.get("userPrincipalName") or actor_info.get("id") or actor_info.get("displayName"), 254)
        ip = actor_info.get("ipAddress")
        app_info = initiated.get("app")
        app_info = {} if app_info is None else app_info
        if not isinstance(app_info, dict):
            raise MonitorError("collection_related_record_invalid")
        app = short(app_info.get("displayName"))
    source_id = record.get("id")
    if (not isinstance(source_id, str) or not source_id or len(source_id) > 256
            or any(not c.isprintable() for c in source_id) or "://" in source_id):
        raise MonitorError("collection_related_record_invalid")
    if ip:
        try:
            ip = str(ipaddress.ip_address(ip))
        except ValueError:
            raise MonitorError("collection_related_record_invalid") from None
    else:
        ip = None
    return {
        "id": str(uuid5(NAMESPACE_URL, f"emergency-monitor:{source}:{source_id}")),
        "source": source, "source_id": source_id, "occurred_at": occurred,
        "observed_at": observed_at, "activity": activity, "outcome": outcome,
        "actor": actor, "ip_address": ip, "app_display_name": app,
    }
