from __future__ import annotations

import base64
from datetime import timedelta
import logging
import re
from urllib.parse import urlsplit
from uuid import UUID
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import Field, SecretStr
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from ..brew.gateway import Gateway, ProviderError, TIMEOUT
from ..request_budget import BudgetExceeded, ResponseTooLarge, current_budget
from .identity import canonical_sid
from .schema import cloud_recovery, expire_cloud_recovery
from .schemas import Contract, Mutation
from .security import generate_password
from .service import aware, iso, require_operator

logger = logging.getLogger("mountain.directory.cloud")
PASSWORD_METHOD = "28c10230-6103-485e-b985-444c60001490"
MESSAGES = {
    "processing": "送信結果を確認中です。再発行せず、元の操作 ID で結果を確認してください。",
    "pending": "Entra が受け付けました。AD 書き戻しを含む処理の完了待ちです。まだ使用できません。",
    "succeeded": "Entra の処理完了を確認しました。生成値を一度だけ表示できます。",
    "failed": "処理は拒否されました。Entra の権限・ポリシー・AD 書き戻し構成を確認してください。",
    "unknown": "発行・変更の結果が不明です。自動再送せず、Entra の対象アカウントを確認してください。",
    "expired": "表示期限が過ぎました。保留中の処理が完了したとは判断できません。",
}


class CloudRecoveryRequest(Mutation):
    kind: Literal["password", "tap"]


class CloudRecoveryResult(Contract):
    operation_id: UUID
    user_id: UUID
    kind: Literal["password", "tap"]
    state: Literal["processing", "pending", "succeeded", "failed", "unknown", "expired"]
    message: str
    expires_at: str
    reveal_available: bool
    consumed: bool


class CloudRecoveryReveal(Contract):
    operation_id: UUID
    kind: Literal["password", "tap"]
    value: str = Field(repr=False)


def operation_location(value: str, cloud_id: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme != "https" or parts.netloc != "graph.microsoft.com" or parts.fragment
            or len(value) > 4096 or not re.fullmatch(
                rf"/v1\.0/users/{re.escape(cloud_id)}/authentication/operations/[0-9a-fA-F-]{{36}}",
                parts.path)):
        raise ValueError("Invalid Graph operation location")
    UUID(parts.path.rsplit("/", 1)[1])
    return value


def account_sid(user) -> str:
    values = [attribute.values for attribute in user.attributes
              if attribute.name.casefold() == "objectsid" and attribute.value_state == "present"]
    try:
        if len(values) != 1 or len(values[0]) != 1:
            raise ValueError()
        value = values[0][0]
        if value.startswith("S-"):
            return canonical_sid(value)
        raw = base64.b64decode(value, validate=True)
        if len(raw) != 28 or raw[:2] != b"\x01\x05" or int.from_bytes(raw[2:8], "big") != 5:
            raise ValueError()
        return canonical_sid("S-1-5-" + "-".join(
            str(int.from_bytes(raw[start:start + 4], "little")) for start in range(8, 28, 4)))
    except (ValueError, TypeError, IndexError, AttributeError):
        raise HTTPException(403, "対象 AD アカウントの SID を確認できません。") from None


class WriteFailure(Exception):
    def __init__(self, definite: bool = False):
        self.definite = definite
        super().__init__("cloud_recovery_write")


class DelegatedRecoveryGateway(Gateway):
    def __init__(self, cfg, assertion: SecretStr):
        super().__init__(cfg.model_copy(update={"brew_tap_minutes": cfg.directory_cloud_tap_minutes}),
                         trust_env=False)
        self.assertion = assertion

    def _http(self, method, url, **kwargs):
        budget = current_budget()
        if budget:
            return budget.request(method, url, verify=True, trust_env=False,
                                  limit_seconds=15.0, **kwargs)
        with httpx.Client(timeout=TIMEOUT, verify=True, trust_env=False,
                          follow_redirects=False) as client:
            return client.request(method, url, **kwargs)

    def _access_token(self, *, budget=None):
        if self._token:
            return self._token
        try:
            response = self._http(
                "POST", f"https://login.microsoftonline.com/{UUID(self.cfg.entra_tenant_id)}/oauth2/v2.0/token",
                data={
                    "client_id": self.cfg.entra_api_client_id,
                    "client_secret": self.cfg.entra_api_client_secret.get_secret_value(),
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "requested_token_use": "on_behalf_of",
                    "assertion": self.assertion.get_secret_value(),
                    "scope": "https://graph.microsoft.com/.default",
                },
            )
            response.raise_for_status()
            token = response.json()["access_token"]
            if not isinstance(token, str) or not token:
                raise ValueError()
            self._token = token
            return token
        except (httpx.HTTPError, ValueError, KeyError, TypeError, ResponseTooLarge, BudgetExceeded):
            raise ProviderError("directory_graph_delegation") from None

    def _request(self, method, path, operation, **kwargs):
        kwargs.setdefault("budget", current_budget())
        return super()._request(method, path, operation, **kwargs)

    def reset_password(self, oid: str, password: str):
        token = self._access_token()
        try:
            response = self._http(
                "POST", f"https://graph.microsoft.com/v1.0/users/{oid}/authentication/"
                f"methods/{PASSWORD_METHOD}/resetPassword",
                headers={"Authorization": f"Bearer {token}"}, json={"newPassword": password},
            )
            if response.status_code != 202:
                raise WriteFailure(response.status_code in {400, 401, 403, 404, 422})
            location = operation_location(response.headers.get("Location", ""), oid)
            retry = response.headers.get("Retry-After", "5")
            return location, max(5, min(300, int(retry))) if retry.isdigit() else 5
        except (httpx.HTTPError, ValueError, ResponseTooLarge, BudgetExceeded):
            raise WriteFailure() from None

    def poll(self, location: str, oid: str):
        location = operation_location(location, oid)
        return self._request("GET", location.removeprefix("https://graph.microsoft.com/v1.0/"),
                             "directory_cloud_poll")


class CloudRecoveryService:
    def __init__(self, engine, cfg, directory):
        self.engine, self.cfg, self.directory = engine, cfg, directory
        self.secrets = directory.secrets

    def configuration(self):
        return {
            "enabled": self.cfg.directory_cloud_recovery_enabled,
            "password_enabled": (self.cfg.directory_cloud_recovery_enabled
                                 and self.cfg.directory_cloud_writeback_confirmed),
            "tap_minutes": self.cfg.directory_cloud_tap_minutes,
        }

    def enabled(self, actor):
        require_operator(actor)
        if not self.cfg.directory_admin_enabled or not self.cfg.directory_cloud_recovery_enabled:
            raise HTTPException(503, "Entra 起点のアカウント復旧は無効です。")
        self.directory.enabled()
        try:
            if (self.cfg.auth_mode != "entra" or actor.tenant_id != str(UUID(self.cfg.entra_tenant_id))
                    or not self.cfg.entra_api_client_secret.get_secret_value()
                    or not 10 <= self.cfg.directory_cloud_tap_minutes <= 60):
                raise ValueError()
            UUID(self.cfg.entra_api_client_id)
            UUID(self.cfg.directory_cloud_target_group_id)
            for value in self.cfg.directory_cloud_protected_user_ids.split(","):
                if value.strip():
                    UUID(value.strip())
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(503, "Entra 復旧のアプリ・対象グループ・有効期間設定を確認してください。") from None

    def target(self, actor, user, gateway):
        sid = account_sid(user)
        body = gateway._request(
            "GET", "users", "directory_cloud_target",
            params={"$filter": f"onPremisesSecurityIdentifier eq '{sid}'", "$top": "2",
                    "$select": "id,accountEnabled,userType,onPremisesSyncEnabled,onPremisesSecurityIdentifier"},
        )
        try:
            profiles = body["value"]
            if not isinstance(profiles, list) or len(profiles) != 1 or body.get("@odata.nextLink"):
                raise ValueError()
            profile = profiles[0]
            oid = str(UUID(profile["id"]))
            if (profile.get("accountEnabled") is not True or profile.get("userType") != "Member"
                    or profile.get("onPremisesSyncEnabled") is not True
                    or canonical_sid(profile["onPremisesSecurityIdentifier"]) != sid
                    or self._excluded(actor, oid)):
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError):
            raise HTTPException(403, "有効な同期アカウントとの対応、または復旧対象の制限を確認できません。") from None
        if not gateway.member(oid, self.cfg.directory_cloud_target_group_id):
            raise HTTPException(403, "このアカウントは専用の復旧対象グループに含まれていません。")
        return oid

    def _excluded(self, actor, oid):
        return oid == actor.object_id or oid in {
            str(UUID(value.strip())) for value
            in self.cfg.directory_cloud_protected_user_ids.split(",") if value.strip()
        }

    def _row(self, actor, operation_id):
        with self.engine.connect() as cn:
            row = cn.execute(select(cloud_recovery).where(
                cloud_recovery.c.id == str(operation_id))).mappings().first()
        if not row or row["actor_identity"] != actor.identity or row["actor_id"] != actor.id:
            raise HTTPException(404, "本人が開始した復旧操作が見つかりません。")
        return dict(row)

    def _present(self, row):
        available = (row["state"] == "succeeded" and row["secret_enc"] is not None
                     and row["consumed_at"] is None
                     and aware(row["expires_at"]) > self.directory.clock())
        message = MESSAGES[row["state"]]
        if row["state"] == "succeeded" and not available:
            message = "Entra の処理は完了していますが、生成値は表示済みか期限切れです。再表示できません。"
        return CloudRecoveryResult(
            operation_id=row["id"], user_id=row["target_id"], kind=row["kind"], state=row["state"],
            message=message, expires_at=iso(row["expires_at"]),
            consumed=row["consumed_at"] is not None,
            reveal_available=available,
        )

    def sweep(self):
        now = self.directory.clock()
        with self.engine.begin() as cn:
            expire_cloud_recovery(cn, now)

    def start(self, actor, target_id, body: CloudRecoveryRequest, gateway):
        self.enabled(actor)
        self.sweep()
        fingerprint = self.secrets.digest("cloud_recovery", [
            actor.identity, str(target_id), body.model_dump(mode="json"),
            self.cfg.directory_cloud_target_group_id, self.cfg.directory_cloud_tap_minutes,
        ])
        with self.engine.connect() as cn:
            exists = cn.execute(select(cloud_recovery.c.id).where(
                cloud_recovery.c.id == str(body.operation_id))).scalar()
        if exists:
            row = self._row(actor, body.operation_id)
            if row["fingerprint"] != fingerprint:
                raise HTTPException(409, "この操作 ID は別の内容で使用済みです。再送できません。")
            return self._present(row)
        if body.kind == "password" and not self.cfg.directory_cloud_writeback_confirmed:
            raise HTTPException(503, "AD 書き戻し・対象ユーザーのライセンスを確認してから有効化してください。AD のみの再設定は行いません。")
        user = self.directory.detail(actor, target_id)
        if user.version != body.expected_version:
            raise HTTPException(409, "対象の情報が変わりました。再取得・再確認してください。")
        oid = self.target(actor, user, gateway)
        password = generate_password() if body.kind == "password" else None
        now = self.directory.clock()
        row = dict(
            id=str(body.operation_id), target_id=str(target_id), cloud_id=oid, actor_id=actor.id,
            actor_identity=actor.identity, kind=body.kind, fingerprint=fingerprint, state="processing",
            created_at=now, expires_at=now + timedelta(seconds=self.cfg.directory_password_reveal_ttl_seconds),
            secret_enc=self.secrets.encrypt("cloud_password", str(body.operation_id), password) if password else None,
        )
        try:
            with self.engine.begin() as cn:
                cn.execute(insert(cloud_recovery).values(**row))
                self.directory._audit(cn, row["id"], "cloud_recovery_started", actor, target_id, body.kind)
        except IntegrityError:
            with self.engine.connect() as cn:
                exists = cn.execute(select(cloud_recovery.c.id).where(
                    cloud_recovery.c.id == row["id"])).scalar()
            if exists:
                return self.start(actor, target_id, body, gateway)
            raise HTTPException(409, "対象アカウントには未確定のパスワード再設定があります。元の結果を確認してください。") from None
        try:
            if body.kind == "password":
                location, retry = gateway.reset_password(oid, password)
                values = dict(state="pending", location=location,
                              next_poll_at=now + timedelta(seconds=retry))
            else:
                tap, expiry = gateway.create_tap(oid)
                values = dict(state="succeeded", expires_at=min(aware(row["expires_at"]), expiry),
                              secret_enc=self.secrets.encrypt("cloud_tap", row["id"], tap))
        except (WriteFailure, ProviderError, BudgetExceeded) as error:
            state = "failed" if isinstance(error, WriteFailure) and error.definite else "unknown"
            logger.warning("Cloud recovery outcome=%s operation_id=%s", state, row["id"])
            values = dict(state=state, secret_enc=None)
        finally:
            password = None
        with self.engine.begin() as cn:
            changed = cn.execute(update(cloud_recovery).where(
                cloud_recovery.c.id == row["id"], cloud_recovery.c.state == "processing").values(**values)).rowcount
            if changed:
                self.directory._audit(cn, row["id"], "cloud_recovery_" + values["state"],
                                      actor, target_id, body.kind)
        return self._present(self._row(actor, row["id"]))

    def get(self, actor, operation_id, gateway):
        self.enabled(actor)
        self.sweep()
        row = self._row(actor, operation_id)
        now = self.directory.clock()
        if (row["state"] in {"pending", "unknown", "expired"} and row["location"]
                and row["next_poll_at"] and aware(row["next_poll_at"]) <= now):
            result = gateway.poll(row["location"], row["cloud_id"])
            state = result.get("status") if isinstance(result, dict) else None
            if not isinstance(state, str):
                state = None
            try:
                if str(UUID(result["id"])) != str(UUID(urlsplit(row["location"]).path.rsplit("/", 1)[1])):
                    state = None
            except (ValueError, TypeError, KeyError, AttributeError):
                state = None
            if state in {"succeeded", "failed"}:
                values = dict(state=state)
                if state == "failed":
                    values["secret_enc"] = None
            elif state in {"notStarted", "running"}:
                values = dict(next_poll_at=now + timedelta(seconds=5))
            else:
                logger.warning("Unknown cloud operation state operation_id=%s", row["id"])
                values = dict(state="unknown", secret_enc=None,
                              next_poll_at=now + timedelta(seconds=5))
            with self.engine.begin() as cn:
                changed = cn.execute(update(cloud_recovery).where(
                    cloud_recovery.c.id == row["id"],
                    cloud_recovery.c.state == row["state"]).values(**values)).rowcount
                if changed and "state" in values:
                    self.directory._audit(cn, row["id"], "cloud_recovery_" + values["state"],
                                          actor, row["target_id"], row["kind"])
            row = self._row(actor, operation_id)
        return self._present(row)

    def reveal(self, actor, operation_id, gateway):
        self.enabled(actor)
        self.sweep()
        row = self._row(actor, operation_id)
        if (self._excluded(actor, row["cloud_id"])
                or not gateway.member(row["cloud_id"], self.cfg.directory_cloud_target_group_id)):
            raise HTTPException(403, "対象アカウントは現在の復旧対象グループに含まれていません。")
        if not self._present(row).reveal_available:
            raise HTTPException(409, "確定結果がないか、表示済み・期限切れです。再取得できません。")
        with self.engine.begin() as cn:
            changed = cn.execute(update(cloud_recovery).where(
                cloud_recovery.c.id == row["id"], cloud_recovery.c.state == "succeeded",
                cloud_recovery.c.secret_enc == row["secret_enc"], cloud_recovery.c.consumed_at.is_(None),
                cloud_recovery.c.expires_at > self.directory.clock(),
            ).values(secret_enc=None, consumed_at=self.directory.clock())).rowcount
            if changed != 1:
                raise HTTPException(409, "既に表示済み、または期限切れです。再取得できません。")
            value = self.secrets.decrypt("cloud_" + row["kind"], row["id"], row["secret_enc"])
            self.directory._audit(cn, row["id"], "cloud_recovery_consumed",
                                  actor, row["target_id"], row["kind"])
        return CloudRecoveryReveal(operation_id=row["id"], kind=row["kind"], value=value)
