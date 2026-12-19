from __future__ import annotations

import hmac
import logging
import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, case, delete, insert, or_, select, update

from .gateway import Gateway, ProviderError
from .schema import advisory_lock, audit, rates, workflows
from .security import Secrets, idv_partner, linked_configuration_errors, normalize_upn, session_hash

logger = logging.getLogger("mountain.brew")
OTP_TTL = timedelta(minutes=10)
VERIFICATION_TTL = timedelta(minutes=15)
WORKFLOW_TTL = timedelta(hours=24)
ISSUING_TIMEOUT = timedelta(minutes=2)
RESEND_INTERVAL = timedelta(seconds=60)
MAX_SENDS = 3
MAX_ATTEMPTS = 5
# Route C: identity-account sign-in, then one Verified ID presentation with Face Check.
LINKED_TTL = timedelta(minutes=15)
LINKED_SIGN_IN_MAX_AGE = timedelta(minutes=10)
PRESENTATION_TTL = timedelta(minutes=5)
MAX_PRESENTATIONS = 3
LINKED_ACTIVE = {"presenting", "retrieved"}
LINKED_LABEL = "本人確認用アカウント（Verified ID・Face Check）"
LINKED_APPROVER = "自動発行（本人確認用アカウント）"
LINKED_REASON = "本人確認用アカウントのサインインと Verified ID・Face Check による本人確認"
LINKED_MISMATCH = "本人確認用アカウントを確認できません。このアカウントに紐づく本人確認用アカウントでサインインしてください。"
LINKED_REJECTED = ("Verified ID の確認に失敗しました。本人確認用アカウントの本人の {provider} の Verified ID で、"
                   "もう一度お試しください。")
# Durable one-hour windows, starting with the first attempt; not process-local.
IP_LIMITS = {"start": 20, "send": 10, "verify": 30, "reset": 30, "linked": 10}
ACCOUNT_LIMITS = {"start": 5, "send": 5, "verify": 10, "linked": 5}
MISMATCH = "入力された情報を確認できないか、このアカウントでは復旧を利用できません。"
UNCERTAIN_MESSAGE = "TAP の発行結果を確認できません。再申請せず、管理窓口へお問い合わせください。"
ACTIVE_STAGES = {"contact", "verify", "pending", "issuing", "approved"}
APPROVAL_STAGES = {"pending", "issuing", "approved", "rejected", "expired", "failed"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def row_dict(row) -> dict:
    result = dict(row)
    for key, value in result.items():
        if isinstance(value, datetime):
            result[key] = aware(value)
    return result


def registered_name(value) -> str:
    # AD accounts may hold a space for an unused name part; Entra then returns null.
    return value.strip() if isinstance(value, str) else ""


def compact_name(value) -> str:
    return "".join(unicodedata.normalize("NFKC", value if isinstance(value, str) else "").split()).casefold()


def identity_names_match(given_name, surname, claims: dict) -> bool:
    """Compare the identity account's names with the credential, tolerating order and width."""
    given, family = compact_name(given_name), compact_name(surname)
    if not given or not family:
        return False
    first, last = compact_name(claims.get("firstName")), compact_name(claims.get("lastName"))
    if (given, family) in {(first, last), (last, first)}:
        return True
    words = set()
    for value in (claims.get("firstName"), claims.get("lastName")):
        if isinstance(value, str):
            words.update(unicodedata.normalize("NFKC", value).casefold().split())
    if given in words and family in words:
        return True
    combined = {value for value in (compact_name(claims.get("fullName")), first + last, last + first) if value}
    return family + given in combined or given + family in combined


def exclude_upn_email(contacts: list[dict], upn: str) -> list[dict]:
    upn = normalize_upn(upn)
    return [item for item in contacts
            if item["kind"] != "email" or normalize_upn(item["value"]) != upn]


def registered_contacts(profile: dict, phone_enabled: bool) -> list[dict]:
    result, seen = [], set()
    email_values = [profile.get("mail")] + (profile.get("otherMails") or [])
    phone_values = [profile.get("mobilePhone")] + (profile.get("businessPhones") or [])
    for kind, values in (("email", email_values), ("phone", phone_values if phone_enabled else [])):
        for value in values[:8]:
            if not isinstance(value, str):
                continue
            value = value.strip()
            if kind == "email":
                if not re.fullmatch(r"[^@\s<>]{1,64}@[^@\s<>]{1,255}", value):
                    continue
                local, domain = value.rsplit("@", 1)
                label = local[0] + "***@" + domain
                identity = value.casefold()
            else:
                digits = re.sub(r"[^0-9]", "", value)
                if not 7 <= len(digits) <= 18:
                    continue
                label = "***" + digits[-4:]
                identity = digits
            if (kind, identity) not in seen:
                result.append({"id": secrets.token_urlsafe(12), "kind": kind, "label": label, "value": value})
                seen.add((kind, identity))
    return exclude_upn_email(result, profile.get("userPrincipalName") or "")


class BrewService:
    def __init__(self, engine, cfg, gateway: Gateway | None = None):
        self.engine, self.cfg = engine, cfg
        self.secrets = Secrets(cfg.brew_secret_key)
        self.gateway = gateway or Gateway(cfg)

    def _change(self, cn, row: dict, **values) -> None:
        cn.execute(update(workflows).where(workflows.c.id == row["id"]).values(**values))
        row.update(values)

    def _close_linked(self, cn, row: dict) -> None:
        if row.get("linked_status") in LINKED_ACTIVE:
            self._change(cn, row, linked_status="closed", presentation_state=None, presentation_enc=None)

    def _audit(self, cn, row: dict, event: str, actor: dict | None = None) -> None:
        actor = actor or {}
        cn.execute(insert(audit).values(id=str(uuid4()), workflow_id=row["id"], event=event,
                                       created_at=utcnow(), actor_oid=actor.get("oid"),
                                       actor_name=actor.get("name"), actor_upn=actor.get("upn")))

    def charge(self, action: str, ip: str, account_key: str | None = None) -> None:
        now, denied = utcnow(), False
        entries = [(f"ip:{action}:" + self.secrets.digest("ip", ip), IP_LIMITS[action])]
        if account_key and action in ACCOUNT_LIMITS:
            entries.append((f"account:{action}:" + account_key, ACCOUNT_LIMITS[action]))
        # A consistent order also prevents deadlocks when multiple workers charge both limits.
        with self.engine.begin() as cn:
            for key, limit in sorted(entries):
                advisory_lock(cn, "brew.rate." + key)
                found = cn.execute(select(rates).where(rates.c.key == key).with_for_update()).mappings().first()
                count = 0 if not found or aware(found["window_start"]) + timedelta(hours=1) <= now else found["count"]
                denied |= count >= limit
                if not found:
                    cn.execute(insert(rates).values(key=key, window_start=now, count=1))
                else:
                    cn.execute(update(rates).where(rates.c.key == key).values(
                        window_start=now if count == 0 else found["window_start"],
                        count=min(count + 1, limit + 1),
                    ))
        if denied:
            raise HTTPException(429, "復旧操作の回数制限に達しました。時間を置いて再度お試しください。",
                                headers={"Retry-After": "3600"})

    def _expire(self, cn, row: dict, now: datetime) -> None:
        self._retain_history(cn, row)
        if row["stage"] == "issuing" and aware(row["issuing_at"]) + ISSUING_TIMEOUT <= now:
            self._change(cn, row, stage="failed", decision_outcome="failed",
                         reason=UNCERTAIN_MESSAGE,
                         otp_hash=None, tap_enc=None)
            self._audit(cn, row, "issuance_uncertain", {
                "oid": row["approver_oid"], "name": row["approver_name"], "upn": row["approver_upn"],
            })
            logger.error("Brew issuance uncertain workflow=%s", row["id"])
        expired = row["expires_at"] <= now or (
            row["stage"] == "approved" and row["tap_expires_at"] and row["tap_expires_at"] <= now)
        if expired:
            was_expired = row["stage"] == "expired"
            self._change(cn, row, stage="expired", profile_enc=None, tap_enc=None,
                         otp_hash=None, otp_expires_at=None, contact_id=None,
                         presentation_state=None, presentation_enc=None)
            if not was_expired:
                self._audit(cn, row, "expired")
        elif row["otp_expires_at"] and row["otp_expires_at"] <= now:
            self._change(cn, row, otp_hash=None)
        if (row["stage"] in {"contact", "verify"} and row["linked_status"] in LINKED_ACTIVE
                and row["presentation_expires_at"] and aware(row["presentation_expires_at"]) <= now):
            self._change(cn, row, linked_status="expired", presentation_state=None, presentation_enc=None)
            self._audit(cn, row, "presentation_expired")
        elif row["stage"] not in {"contact", "verify"} and row["linked_status"] in LINKED_ACTIVE:
            # Route B, a reset, a lock or workflow expiry ended the request; later results are ignored.
            self._change(cn, row, linked_status="closed", presentation_state=None, presentation_enc=None)
        if row["active_account_key"] and (
            (row["guard_until"] and row["guard_until"] <= now)
            or (row["stage"] not in ACTIVE_STAGES and not row["guard_until"])
        ):
            self._change(cn, row, active_account_key=None, active_target_key=None)

    def sweep(self) -> None:
        now = utcnow()
        with self.engine.begin() as cn:
            candidates = cn.execute(select(workflows).where(or_(
                and_(workflows.c.expires_at <= now, or_(workflows.c.stage != "expired",
                                                       workflows.c.profile_enc.is_not(None),
                                                       workflows.c.tap_enc.is_not(None))),
                and_(workflows.c.stage == "approved", workflows.c.tap_expires_at <= now),
                and_(workflows.c.stage == "issuing", workflows.c.issuing_at <= now - ISSUING_TIMEOUT),
                and_(workflows.c.active_account_key.is_not(None), workflows.c.guard_until <= now),
                and_(workflows.c.otp_hash.is_not(None), workflows.c.otp_expires_at <= now),
                and_(workflows.c.stage.in_(("contact", "verify")), workflows.c.linked_status.in_(LINKED_ACTIVE),
                     workflows.c.presentation_expires_at <= now),
            )).limit(500).with_for_update(skip_locked=True)).mappings().all()
            for found in candidates:
                self._expire(cn, row_dict(found), now)
            cn.execute(delete(rates).where(rates.c.window_start < now - timedelta(days=2)))

    def _load(self, cn, token: str | None) -> dict | None:
        if not token or not 32 <= len(token) <= 128:
            return None
        found = cn.execute(select(workflows).where(workflows.c.session_hash == session_hash(token))
                           .with_for_update()).mappings().first()
        if found is None:
            return None
        row = row_dict(found)
        self._expire(cn, row, utcnow())
        if row["stage"] in {"contact", "verify"} and row["profile_enc"]:
            # Apply the contact policy to sessions opened before this deployment as well.
            profile = self._profile(row)
            contacts = exclude_upn_email(profile["contacts"], profile["userPrincipalName"])
            if contacts != profile["contacts"]:
                profile["contacts"] = contacts
                self._change(cn, row, profile_enc=self.secrets.encrypt(profile))
                if row["contact_id"] and not any(item["id"] == row["contact_id"] for item in contacts):
                    self._change(cn, row, stage="contact", contact_id=None, otp_hash=None,
                                 otp_expires_at=None,
                                 reason="UPN と同じメールアドレスは確認先に利用できません。"
                                        "別の登録済み連絡先を選択してください。")
                self._audit(cn, row, "contact_policy_updated")
        return row

    def _profile(self, row: dict) -> dict:
        return self.secrets.decrypt(row["profile_enc"]) if row["profile_enc"] else {}

    def _retain_history(self, cn, row: dict) -> None:
        """Backfill older verified records before their expiring registry is erased."""
        if not row["verified_at"]:
            return
        values = {}
        if not row["subject_enc"] and row["profile_enc"]:
            profile = self._profile(row)
            values["subject_enc"] = self.secrets.encrypt(
                {key: profile.get(key) for key in ("id", "userPrincipalName", "displayName")})
            selected = next((item for item in profile.get("contacts", [])
                             if item["id"] == row["contact_id"]), {})
            values["verified_contact_label"] = selected.get("label")
        if not row["decision_outcome"] and row["stage"] in {"approved", "rejected", "failed"}:
            values["decision_outcome"] = row["stage"]
            if row["stage"] in {"approved", "rejected"}:
                values["decision_reason"] = row["reason"]
            if not row["decided_at"]:
                decided_at = cn.execute(select(audit.c.created_at).where(
                    audit.c.workflow_id == row["id"], audit.c.event == row["stage"]
                ).order_by(audit.c.created_at).limit(1)).scalar()
                values["decided_at"] = aware(decided_at) or row["issuing_at"] or row["verified_at"]
        elif row["stage"] == "issuing" and not row["decided_at"]:
            values["decided_at"] = row["issuing_at"]
            values["decision_reason"] = row["reason"]
        if values:
            self._change(cn, row, **values)

    def _public(self, row: dict | None) -> dict:
        if not row:
            return {"stage": "start"}
        result = {"stage": row["stage"], "expires_at": row["expires_at"]}
        profile = self._profile(row)
        contacts = profile.get("contacts", [])
        if row["stage"] in {"contact", "verify"}:
            result["contacts"] = [{key: item[key] for key in ("id", "kind", "label")} for item in contacts]
            selected = next((item for item in contacts if item["id"] == row["contact_id"]), None)
            if selected:
                result["contact_label"] = selected["label"]
            if row["otp_expires_at"]:
                result["otp_expires_at"] = row["otp_expires_at"]
            if row["linked_status"]:
                result["linked"] = self._linked_public(row)
        if row["verified_at"]:
            result["request_id"] = row["id"]
            if row["stage"] == "approved" and row["tap_enc"]:
                result["tap"] = self.secrets.decrypt(row["tap_enc"])
                result["tap_expires_at"] = row["tap_expires_at"]
            if row["notification_warning"]:
                result["notification_warning"] = row["notification_warning"]
        if row["stage"] == "expired":
            result["reason"] = "復旧申請の有効期限が切れました。"
        elif row["reason"]:
            result["reason"] = row["reason"]
        return result

    def session(self, token: str | None) -> dict:
        with self.engine.begin() as cn:
            return self._public(self._load(cn, token))

    def _linked_public(self, row: dict) -> dict:
        attempts = row["presentation_attempts"] or 0
        status = row["linked_status"]
        if status in {"available", "failed", "expired"} and attempts >= MAX_PRESENTATIONS:
            status = "exhausted"
        result = {"status": status, "attempts_left": max(0, MAX_PRESENTATIONS - attempts),
                  "provider": idv_partner(self.cfg)[0]}
        if status in LINKED_ACTIVE and row["presentation_enc"]:
            presentation = self.secrets.decrypt(row["presentation_enc"])
            result.update({key: presentation[key] for key in ("url", "qr_code") if presentation.get(key)})
            result["expires_at"] = row["presentation_expires_at"]
        return result

    def linked_available(self) -> bool:
        return self.cfg.brew_linked_enabled and not linked_configuration_errors(self.cfg)

    def _linked_target(self, oid: str) -> str | None:
        """Identity account for a business account in the linked group; None keeps route B only."""
        if not self.linked_available():
            return None
        try:
            if not self.gateway.member(oid, self.cfg.brew_linked_group_id):
                return None
            target = self.gateway.linked_identity(oid)
        except ProviderError as exc:
            logger.warning("Brew linked identity unavailable operation=%s", exc.operation)
            return None
        return target if target and target.casefold() != oid.casefold() else None

    def start(self, token: str | None, ip: str, upn: str, given_name: str, surname: str) -> tuple[dict, str]:
        upn = normalize_upn(upn)
        account_key = self.secrets.digest("account", upn)
        self.charge("start", ip, account_key)
        # Pending/issued cookies cannot be silently replaced by a new start.
        with self.engine.begin() as cn:
            current = self._load(cn, token)
            if current and current["stage"] in ACTIVE_STAGES:
                raise HTTPException(409, "このブラウザーの復旧画面をリセットしてから、やり直してください。")
        try:
            profile = self.gateway.profile(upn)
            eligible = (profile and profile.get("accountEnabled") is True
                        and normalize_upn(profile.get("userPrincipalName", "")) == upn
                        and (given_name.strip() or surname.strip()) != ""
                        and registered_name(profile.get("givenName")) == given_name.strip()
                        and registered_name(profile.get("surname")) == surname.strip())
            if not eligible or not self.gateway.member(profile["id"], self.cfg.brew_identity_group_id):
                raise HTTPException(400, MISMATCH)
        except ProviderError as exc:
            logger.warning("Brew identity lookup failed operation=%s", exc.operation)
            raise HTTPException(503, "現在、本人確認を利用できません。時間を置いて再度お試しください。") from None
        linked_identity = self._linked_target(profile["id"])
        contacts = registered_contacts(profile, bool(self.cfg.brew_freepbx_api_url))
        if not contacts and not linked_identity:
            raise HTTPException(400, MISMATCH)
        now = utcnow()
        profile["contacts"] = contacts
        # Retain only the explicitly selected registry fields, not arbitrary Graph metadata.
        stored = {key: profile.get(key) for key in ("id", "userPrincipalName", "displayName", "contacts")}
        if linked_identity:
            stored["linked_identity"] = linked_identity
        new_token = secrets.token_urlsafe(32)
        target_key = self.secrets.digest("target", profile["id"].casefold())
        row = dict(id=str(uuid4()), account_key=account_key, active_account_key=account_key,
                   active_target_key=target_key,
                   session_hash=session_hash(new_token), stage="contact", created_at=now,
                   expires_at=now + VERIFICATION_TTL, profile_enc=self.secrets.encrypt(stored),
                   otp_attempts=0, send_count=0, presentation_attempts=0,
                   linked_status="available" if linked_identity else None)
        with self.engine.begin() as cn:
            advisory_lock(cn, "brew.account." + account_key)
            advisory_lock(cn, "brew.target." + target_key)
            existing = cn.execute(select(workflows).where(or_(workflows.c.active_account_key == account_key,
                                                              workflows.c.active_target_key == target_key))
                                  .with_for_update()).mappings().first()
            if existing:
                previous = row_dict(existing)
                self._expire(cn, previous, now)
                if previous["active_account_key"]:
                    raise HTTPException(409, MISMATCH)
            cn.execute(insert(workflows).values(**row))
            self._audit(cn, row, "started")
            loaded = row_dict(cn.execute(select(workflows).where(workflows.c.id == row["id"])).mappings().one())
            result = self._public(loaded)
        return result, new_token

    def _account_for_token(self, token: str | None) -> str:
        with self.engine.begin() as cn:
            row = self._load(cn, token)
            if row is None:
                raise HTTPException(401, "復旧セッションが必要です。最初から手続きを開始してください。")
            return row["account_key"]

    def send_code(self, token: str | None, ip: str, contact_id: str) -> dict:
        account = self._account_for_token(token)
        self.charge("send", ip, account)
        error = None
        with self.engine.begin() as cn:
            row = self._load(cn, token)
            if row is None:
                raise HTTPException(401, "復旧セッションが必要です。最初から手続きを開始してください。")
            if row["stage"] not in {"contact", "verify"}:
                return self._public(row)
            now = utcnow()
            if row["send_count"] >= MAX_SENDS:
                raise HTTPException(429, "この復旧申請の本人確認コード送信回数が上限に達しました。")
            if row["last_sent_at"] and row["last_sent_at"] + RESEND_INTERVAL > now:
                raise HTTPException(429, "再送するには、前回の送信から60秒以上お待ちください。", headers={"Retry-After": "60"})
            contact = next((item for item in self._profile(row)["contacts"] if item["id"] == contact_id), None)
            if contact is None:
                raise HTTPException(400, "登録済みの連絡先を選択してください。")
            cooldown_key = "cooldown:send:" + account
            advisory_lock(cn, "brew.rate." + cooldown_key)
            cooldown = cn.execute(select(rates).where(rates.c.key == cooldown_key)
                                  .with_for_update()).mappings().first()
            if cooldown and aware(cooldown["window_start"]) + RESEND_INTERVAL > now:
                raise HTTPException(429, "再送するには、前回の送信から60秒以上お待ちください。", headers={"Retry-After": "60"})
            if cooldown:
                cn.execute(update(rates).where(rates.c.key == cooldown_key).values(window_start=now, count=1))
            else:
                cn.execute(insert(rates).values(key=cooldown_key, window_start=now, count=1))
            code = f"{secrets.randbelow(1000000):06d}"
            expiry = min(now + OTP_TTL, row["expires_at"])
            otp_hash = self.secrets.digest("otp", row["id"] + ":" + code)
            self._change(cn, row, stage="verify", contact_id=contact_id, send_count=row["send_count"] + 1,
                         last_sent_at=now, otp_expires_at=expiry,
                         otp_hash=otp_hash, reason=None)
            self._audit(cn, row, "otp_delivery_reserved")
        # Commit the send count, code and account-wide cooldown before contacting a provider.
        # A reset, another worker or a lost delivery response cannot roll this reservation back.
        try:
            self.gateway.otp(contact, code, expiry)
        except ProviderError as exc:
            logger.warning("Brew OTP delivery failed workflow=%s operation=%s", row["id"], exc.operation)
            error = HTTPException(502, "本人確認コードの送信に失敗しました。時間を置いて再送してください。")
        with self.engine.begin() as cn:
            latest = row_dict(cn.execute(select(workflows).where(workflows.c.id == row["id"])
                                        .with_for_update()).mappings().one())
            self._expire(cn, latest, utcnow())
            if error and latest["stage"] == "verify" and latest["otp_hash"] == otp_hash:
                self._change(cn, latest, otp_hash=None, reason=error.detail)
            self._audit(cn, latest, "otp_delivery_failed" if error else "otp_sent")
            result = self._public(latest) if latest["session_hash"] == session_hash(token) else {"stage": "start"}
        if error:
            raise error
        return result

    def _notify(self, cn, row: dict, event: str, profile: dict | None = None) -> None:
        contacts = (profile or self._profile(row)).get("contacts", [])
        emails = [item["value"] for item in contacts if item["kind"] == "email"]
        warning = None
        try:
            if not emails:
                raise ProviderError("no_registered_email")
            body = {
                "pending": "Brew のアカウント復旧申請を受け付けました。現在、承認待ちです。",
                "linked_issued": ("Brew のアカウント復旧で、本人確認用アカウントと Verified ID による本人確認が完了し、"
                                  "一時アクセスパス（TAP）を発行しました。本人確認を行った元のブラウザー画面で TAP を確認してください。"),
            }.get(event, "Brew のアカウント復旧申請が承認されました。本人確認を行った元のブラウザー画面に戻り、"
                         "一時アクセスパス（TAP）を確認してください。")
            self.gateway.mail(emails, "Brew アカウント復旧の申請状況",
                              body + "\nこの申請に心当たりがない場合は、管理窓口へお問い合わせください。")
            self._audit(cn, row, event + "_notification_sent")
        except ProviderError as exc:
            warning = {"pending": "承認待ちになったことを登録メールアドレスへ通知できませんでした。",
                       "linked_issued": "TAP を発行したことを登録メールアドレスへ通知できませんでした。"}.get(
                event, "承認されたことを登録メールアドレスへ通知できませんでした。")
            logger.warning("Brew notification failed workflow=%s event=%s operation=%s",
                           row["id"], event, exc.operation)
            self._audit(cn, row, event + "_notification_failed")
        self._change(cn, row, notification_warning=warning)

    def verify(self, token: str | None, ip: str, code: str) -> dict:
        account = self._account_for_token(token)
        self.charge("verify", ip, account)
        error = None
        with self.engine.begin() as cn:
            row = self._load(cn, token)
            if row is None:
                raise HTTPException(401, "復旧セッションが必要です。最初から手続きを開始してください。")
            if row["stage"] != "verify":
                return self._public(row)
            if not row["otp_hash"] or row["otp_expires_at"] <= utcnow():
                raise HTTPException(400, "本人確認コードが無効、または有効期限切れです。コードを再送してください。")
            attempts = row["otp_attempts"] + 1
            expected = self.secrets.digest("otp", row["id"] + ":" + code)
            if not hmac.compare_digest(expected, row["otp_hash"]):
                self._change(cn, row, otp_attempts=attempts)
                self._audit(cn, row, "otp_rejected")
                if attempts >= MAX_ATTEMPTS:
                    self._change(cn, row, stage="locked", otp_hash=None, profile_enc=None, contact_id=None,
                                 active_account_key=None, active_target_key=None,
                                 reason="本人確認コードを5回誤入力したため、この復旧申請をロックしました。")
                    self._close_linked(cn, row)
                    self._audit(cn, row, "workflow_locked")
                else:
                    error = HTTPException(400, "本人確認コードが正しくありません。")
            else:
                profile = self._profile(row)
                selected = next(item for item in profile["contacts"] if item["id"] == row["contact_id"])
                self._change(cn, row, stage="pending", verified_at=utcnow(), otp_hash=None,
                             otp_expires_at=None, expires_at=row["created_at"] + WORKFLOW_TTL, reason=None,
                             subject_enc=self.secrets.encrypt(
                                 {key: profile.get(key) for key in ("id", "userPrincipalName", "displayName")}),
                             verified_contact_label=selected["label"])
                self._close_linked(cn, row)
                self._audit(cn, row, "pending")
                self._notify(cn, row, "pending")
            result = self._public(row)
        if error:
            raise error
        return result

    def reset(self, token: str | None, ip: str) -> dict:
        self.charge("reset", ip)
        with self.engine.begin() as cn:
            row = self._load(cn, token)
            if row:
                # Detach browser capability, not a pending/issued request. Rates remain durable.
                self._change(cn, row, session_hash=None)
                if row["stage"] in {"contact", "verify"}:
                    self._change(cn, row, stage="expired", active_account_key=None, active_target_key=None,
                                 profile_enc=None, otp_hash=None, otp_expires_at=None, contact_id=None,
                                 presentation_state=None, presentation_enc=None)
                    self._close_linked(cn, row)
                self._audit(cn, row, "session_reset")
        return {"stage": "start"}

    def _approval(self, row: dict) -> dict:
        profile = self._profile(row) if not row["subject_enc"] else {}
        subject = self.secrets.decrypt(row["subject_enc"]) if row["subject_enc"] else profile
        selected = next((item for item in profile.get("contacts", []) if item["id"] == row["contact_id"]), {})
        stage = row["stage"]
        if stage == "expired" and row["decision_outcome"] in {"approved", "rejected", "failed"}:
            stage = row["decision_outcome"]
        result = {"request_id": row["id"], "upn": subject.get("userPrincipalName") or "",
                  "display_name": subject.get("displayName") or "",
                  "contact_label": row["verified_contact_label"] or selected.get("label", ""),
                  "requested_at": row["verified_at"], "expires_at": row["expires_at"], "stage": stage}
        reason = row["decision_reason"] if row["decision_outcome"] in {"approved", "rejected"} else row["reason"]
        if reason:
            result["reason"] = reason
        for key in ("approver_name", "notification_warning", "decided_at"):
            if row[key]:
                result[key] = row[key]
        return result

    def approvals(self) -> dict:
        self.sweep()
        awaiting = workflows.c.stage.in_({"pending", "issuing"})
        with self.engine.begin() as cn:
            rows = cn.execute(select(workflows).where(workflows.c.verified_at.is_not(None),
                                                      workflows.c.stage.in_(APPROVAL_STAGES))
                              .order_by(
                                  case((awaiting, 0), else_=1),
                                  case((awaiting, workflows.c.verified_at)).asc(),
                                  workflows.c.verified_at.desc(),
                                  workflows.c.id,
                              ).limit(100)).mappings().all()
            return {"items": [self._approval(row_dict(row)) for row in rows]}

    def decision(self, request_id: str, decision: str, reason: str, actor: dict) -> dict:
        now = utcnow()
        with self.engine.begin() as cn:
            found = cn.execute(select(workflows).where(workflows.c.id == request_id)
                               .with_for_update()).mappings().first()
            if found is None or not found["verified_at"]:
                raise HTTPException(404, "復旧申請が見つかりません。")
            row = row_dict(found)
            self._expire(cn, row, now)
            if row["stage"] != "pending":
                # Return terminal state without replaying a decision or an external write.
                return self._approval(row)
            profile = self._profile(row)
            if (profile["id"].casefold() == actor["oid"].casefold()
                    or (actor.get("upn") and normalize_upn(profile["userPrincipalName"]) == normalize_upn(actor["upn"]))):
                self._audit(cn, row, "self_decision_denied", actor)
                error = HTTPException(403, "自分自身の復旧申請を承認・却下することはできません。")
            else:
                error = None
                self._change(cn, row, approver_oid=actor["oid"], approver_name=actor["name"],
                             approver_upn=actor["upn"], reason=reason or None,
                             decision_reason=reason or None, decided_at=now)
                if decision == "reject":
                    self._change(cn, row, stage="rejected", decision_outcome="rejected",
                                 active_account_key=None, active_target_key=None)
                    self._audit(cn, row, "rejected", actor)
                    return self._approval(row)
                guard = max(row["expires_at"], now + timedelta(minutes=self.cfg.brew_tap_minutes + 5))
                self._change(cn, row, stage="issuing", issuing_at=now, guard_until=guard)
                self._audit(cn, row, "approval_reserved", actor)
        if error:
            raise error
        return self._issue_reserved(request_id, profile, actor, row["expires_at"], reason)

    def _issue_reserved(self, request_id: str, profile: dict, actor: dict, expires_at: datetime,
                        reason: str | None, still_eligible=None, notify_event: str = "issued") -> dict:
        # The reservation MUST commit before the Graph POST. A crash or lost response is never retried.
        external_started = False
        try:
            current = self.gateway.profile(profile["id"])
            if (not current or current.get("accountEnabled") is not True
                    or normalize_upn(current.get("userPrincipalName", "")) != normalize_upn(profile["userPrincipalName"])
                    or not self.gateway.member(profile["id"], self.cfg.brew_identity_group_id)
                    or (still_eligible is not None and not still_eligible())):
                raise ProviderError("target_no_longer_eligible")
            # Do not issue when revalidation itself used up the remaining session lifetime.
            if expires_at <= utcnow():
                raise ProviderError("session_expired_before_issuance")
            external_started = True
            tap, expiry = self.gateway.create_tap(profile["id"])
        except ProviderError as exc:
            logger.error("Brew issuance failed workflow=%s operation=%s uncertain=%s",
                         request_id, exc.operation, external_started)
            with self.engine.begin() as cn:
                latest = row_dict(cn.execute(select(workflows).where(workflows.c.id == request_id)
                                            .with_for_update()).mappings().one())
                self._change(cn, latest, stage="failed", decision_outcome="failed", tap_enc=None,
                             active_account_key=latest["active_account_key"] if external_started else None,
                             active_target_key=latest["active_target_key"] if external_started else None,
                             guard_until=latest["guard_until"] if external_started else None,
                             reason=(UNCERTAIN_MESSAGE if external_started else
                                     "対象アカウントの利用条件を確認できなかったため、TAP は発行していません。"))
                self._audit(cn, latest, "issuance_uncertain" if external_started else "issuance_failed", actor)
                self._expire(cn, latest, utcnow())
                return self._approval(latest)
        with self.engine.begin() as cn:
            latest = row_dict(cn.execute(select(workflows).where(workflows.c.id == request_id)
                                        .with_for_update()).mappings().one())
            if latest["stage"] != "issuing" or latest["expires_at"] <= utcnow() or expiry <= utcnow():
                self._change(cn, latest, stage="expired", profile_enc=None, tap_enc=None,
                             decision_outcome="failed",
                             guard_until=max(aware(latest["guard_until"]), expiry),
                             reason="TAP 発行中に復旧申請の有効期限が切れました。管理窓口へお問い合わせください。")
                self._audit(cn, latest, "issued_after_expiry", actor)
            else:
                self._change(cn, latest, stage="approved", tap_enc=self.secrets.encrypt(tap),
                             tap_expires_at=expiry, guard_until=expiry, reason=reason or None,
                             decision_outcome="approved")
                self._audit(cn, latest, "approved", actor)
                self._notify(cn, latest, notify_event, profile)
            return self._approval(latest)

    def _locked_row(self, cn, workflow_id: str) -> dict:
        row = row_dict(cn.execute(select(workflows).where(workflows.c.id == workflow_id)
                                  .with_for_update()).mappings().one())
        self._expire(cn, row, utcnow())
        return row

    def linked_sign_in(self, token: str | None, ip: str, actor: dict) -> dict:
        """Start one Verified ID presentation after a fresh sign-in by the linked identity account."""
        account = self._account_for_token(token)
        self.charge("linked", ip, account)
        if not self.linked_available():
            raise HTTPException(503, "本人確認用アカウントでの確認は現在利用できません。")
        now = utcnow()
        try:
            signed_in = datetime.fromtimestamp(float(actor.get("iat")), timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            signed_in = None
        if not signed_in or not now - LINKED_SIGN_IN_MAX_AGE <= signed_in <= now + timedelta(minutes=5):
            raise HTTPException(401, "本人確認用アカウントで、もう一度サインインしてください。")
        with self.engine.begin() as cn:
            row = self._load(cn, token)
            if row is None:
                raise HTTPException(401, "復旧セッションが必要です。最初から手続きを開始してください。")
            if row["stage"] not in {"contact", "verify"} or not row["linked_status"]:
                raise HTTPException(409, "この申請では本人確認用アカウントでの確認を利用できません。")
            if row["linked_status"] in LINKED_ACTIVE:
                return self._public(row)
            profile = self._profile(row)
            expected = profile.get("linked_identity") or ""
            error = None
            if not hmac.compare_digest(actor["oid"].casefold().encode(), expected.casefold().encode()):
                self._audit(cn, row, "linked_identity_mismatch", actor)
                error = HTTPException(403, LINKED_MISMATCH)
        if error:
            raise error
        # Revalidate both accounts before starting a chargeable Face Check.
        try:
            identity = self.gateway.profile(expected)
            valid = bool(identity and identity["id"].casefold() == expected.casefold()
                         and identity.get("accountEnabled") is True
                         and registered_name(identity.get("givenName")) and registered_name(identity.get("surname"))
                         and self.gateway.member(identity["id"], self.cfg.brew_linked_identity_group_id))
        except ProviderError as exc:
            logger.warning("Brew identity account lookup failed operation=%s", exc.operation)
            raise HTTPException(503, "現在、本人確認用アカウントを確認できません。時間を置いて再度お試しください。") from None
        target = self._linked_target(profile["id"]) if valid else None
        if not target or target.casefold() != expected.casefold():
            with self.engine.begin() as cn:
                row = self._load(cn, token)
                if row:
                    self._audit(cn, row, "linked_identity_ineligible", actor)
            raise HTTPException(403, LINKED_MISMATCH)
        state = secrets.token_urlsafe(32)
        state_key = self.secrets.digest("vid-state", state)
        with self.engine.begin() as cn:
            row = self._load(cn, token)
            if row is None:
                raise HTTPException(401, "復旧セッションが必要です。最初から手続きを開始してください。")
            if row["stage"] not in {"contact", "verify"} or row["linked_status"] in LINKED_ACTIVE:
                return self._public(row)
            attempts = row["presentation_attempts"] or 0
            if attempts >= MAX_PRESENTATIONS:
                raise HTTPException(429, "この申請では、本人確認用アカウントでの確認回数の上限に達しました。")
            profile = self._profile(row)
            profile["linked_names"] = {"givenName": registered_name(identity.get("givenName")),
                                       "surname": registered_name(identity.get("surname")),
                                       "userPrincipalName": identity["userPrincipalName"]}
            now = utcnow()
            # Commit the attempt before contacting Verified ID, so retries stay bounded.
            self._change(cn, row, linked_status="presenting", presentation_attempts=attempts + 1,
                         presentation_state=state_key, presentation_request_id=None, presentation_enc=None,
                         presentation_expires_at=now + PRESENTATION_TTL, reason=None,
                         profile_enc=self.secrets.encrypt(profile),
                         expires_at=min(max(row["expires_at"], now + LINKED_TTL), row["created_at"] + WORKFLOW_TTL))
            self._audit(cn, row, "linked_signed_in", actor)
            workflow_id = row["id"]
        try:
            presentation = self.gateway.create_presentation(state)
        except ProviderError as exc:
            logger.warning("Brew presentation request failed workflow=%s operation=%s", workflow_id, exc.operation)
            message = "Verified ID の確認を開始できませんでした。時間を置いて、もう一度お試しください。"
            with self.engine.begin() as cn:
                latest = self._locked_row(cn, workflow_id)
                if latest["presentation_state"] == state_key:
                    self._change(cn, latest, linked_status="failed", presentation_state=None,
                                 presentation_enc=None, reason=message)
                    self._audit(cn, latest, "presentation_request_failed")
            raise HTTPException(502, message) from None
        with self.engine.begin() as cn:
            latest = self._locked_row(cn, workflow_id)
            if latest["presentation_state"] == state_key and latest["linked_status"] == "presenting":
                self._change(cn, latest, presentation_request_id=presentation["request_id"],
                             presentation_expires_at=min(presentation["expires_at"], utcnow() + PRESENTATION_TTL),
                             presentation_enc=self.secrets.encrypt(
                                 {"url": presentation["url"], "qr_code": presentation["qr_code"]}))
                self._audit(cn, latest, "presentation_requested")
            return self._public(latest) if latest["session_hash"] == session_hash(token) else {"stage": "start"}

    def presentation_callback(self, body: dict) -> str | None:
        """Handle a Verified ID callback. Returns a workflow ID when its TAP must now be issued."""
        state, request_id, status = body.get("state"), body.get("requestId"), body.get("requestStatus")
        if not all(isinstance(value, str) and 0 < len(value) <= 256 for value in (state, request_id, status)):
            return None
        state_key = self.secrets.digest("vid-state", state)
        now = utcnow()
        with self.engine.begin() as cn:
            found = cn.execute(select(workflows).where(workflows.c.presentation_state == state_key)
                               .with_for_update()).mappings().first()
            if found is None:
                return None
            row = row_dict(found)
            self._expire(cn, row, now)
            if (row["stage"] not in {"contact", "verify"} or row["linked_status"] not in LINKED_ACTIVE
                    or row["presentation_state"] != state_key
                    or (row["presentation_request_id"] and not hmac.compare_digest(
                        row["presentation_request_id"].encode(), request_id.encode()))):
                return None
            if status == "request_retrieved":
                if row["linked_status"] == "presenting":
                    self._change(cn, row, linked_status="retrieved")
                    self._audit(cn, row, "presentation_retrieved")
                return None
            if status not in {"presentation_verified", "presentation_error"}:
                return None
            profile = self._profile(row)
            failure = ("presentation_error" if status == "presentation_error"
                       else self._presentation_failure(body, profile.get("linked_names") or {}))
            if failure:
                logger.warning("Brew presentation not accepted workflow=%s check=%s", row["id"], failure)
                self._change(cn, row, linked_status="failed", presentation_state=None, presentation_enc=None,
                             reason=LINKED_REJECTED.format(provider=idv_partner(self.cfg)[0]))
                self._audit(cn, row, "presentation_rejected")
                return None
            names = profile.get("linked_names") or {}
            actor = {"oid": profile["linked_identity"], "name": LINKED_APPROVER, "upn": names.get("userPrincipalName")}
            subject = {key: profile.get(key) for key in ("id", "userPrincipalName", "displayName")}
            self._change(cn, row, stage="issuing", verified_at=now, issuing_at=now,
                         guard_until=max(row["expires_at"], now + timedelta(minutes=self.cfg.brew_tap_minutes + 5)),
                         expires_at=row["created_at"] + WORKFLOW_TTL, linked_status="verified",
                         presentation_state=None, presentation_enc=None, otp_hash=None, otp_expires_at=None,
                         reason=None, subject_enc=self.secrets.encrypt(subject), verified_contact_label=LINKED_LABEL,
                         approver_oid=actor["oid"], approver_name=LINKED_APPROVER, approver_upn=actor["upn"],
                         decided_at=now, decision_reason=LINKED_REASON)
            self._audit(cn, row, "linked_verified", actor)
            return row["id"]

    def _presentation_failure(self, body: dict, names: dict) -> str | None:
        items = body.get("verifiedCredentialsData")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            return "credential_count"
        item = items[0]
        if item.get("issuer") != self.cfg.brew_vid_accepted_issuer:
            return "issuer"
        types = item.get("type")
        if not isinstance(types, list) or self.cfg.brew_vid_credential_type not in types:
            return "type"
        credential_state = item.get("credentialState")
        if not isinstance(credential_state, dict) or credential_state.get("revocationStatus") != "VALID":
            return "revocation"
        face_check = item.get("faceCheck")
        score = face_check.get("matchConfidenceScore") if isinstance(face_check, dict) else None
        if (isinstance(score, bool) or not isinstance(score, (int, float))
                or score < self.cfg.brew_vid_face_check_threshold):
            return "face_check"
        expiration = item.get("expirationDate")
        if expiration is not None:
            try:
                expires = datetime.fromisoformat(str(expiration).replace("Z", "+00:00"))
            except ValueError:
                return "expiration"
            if (expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)) <= utcnow():
                return "expiration"
        claims = item.get("claims")
        if not isinstance(claims, dict) or not identity_names_match(
                names.get("givenName"), names.get("surname"), claims):
            return "name"
        return None

    def issue_linked(self, workflow_id: str) -> None:
        with self.engine.begin() as cn:
            found = cn.execute(select(workflows).where(workflows.c.id == workflow_id)
                               .with_for_update()).mappings().first()
            if found is None:
                return
            row = row_dict(found)
            if row["stage"] != "issuing" or row["linked_status"] != "verified" or row["tap_enc"]:
                return
            profile = self._profile(row)
        identity_oid = profile.get("linked_identity") or ""
        names = profile.get("linked_names") or {}
        actor = {"oid": identity_oid, "name": LINKED_APPROVER, "upn": names.get("userPrincipalName")}

        def still_linked() -> bool:
            identity = self.gateway.profile(identity_oid)
            target = self._linked_target(profile["id"])
            return bool(identity and identity.get("accountEnabled") is True
                        and target and target.casefold() == identity_oid.casefold()
                        and self.gateway.member(identity_oid, self.cfg.brew_linked_identity_group_id))

        self._issue_reserved(workflow_id, profile, actor, row["expires_at"], None, still_linked, "linked_issued")
