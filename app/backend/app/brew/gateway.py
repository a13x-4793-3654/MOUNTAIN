from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import UUID

import httpx

from ..config import Settings
from ..request_budget import BudgetExceeded, RequestBudget, ResponseTooLarge

TIMEOUT = httpx.Timeout(15.0, connect=5.0)
VERIFIED_ID_SCOPE = "3db474b9-6a0c-4840-96ac-1fceb342124f/.default"
VERIFIED_ID_PRESENTATION_URL = "https://verifiedid.did.msidentity.com/v1.0/verifiableCredentials/createPresentationRequest"
_VERIFIED_ID_LOCK = threading.Lock()
PROFILE_FIELDS = ("id,displayName,givenName,surname,mail,otherMails,mobilePhone,"
                  "businessPhones,userPrincipalName,accountEnabled")


class ProviderError(Exception):
    """Only a local operation code is exposed; never a provider body, URL or token."""
    def __init__(self, operation: str):
        self.operation = operation
        super().__init__(operation)


class Gateway:
    def __init__(self, cfg: Settings, *, trust_env: bool = True):
        self.cfg = cfg
        self._trust_env = trust_env
        self._token = ""
        self._token_until = 0.0
        self._lock = threading.Lock()

    @contextmanager
    def _token_lock(self, budget: RequestBudget | None):
        acquired = self._lock.acquire(timeout=budget.remaining()) if budget else self._lock.acquire()
        if not acquired:
            raise BudgetExceeded()
        try:
            yield
        finally:
            self._lock.release()

    def _access_token(self, *, budget: RequestBudget | None = None) -> str:
        with self._token_lock(budget):
            if budget:
                budget.remaining()
            if self._token and time.monotonic() < self._token_until:
                return self._token
            try:
                url = f"https://login.microsoftonline.com/{self.cfg.entra_tenant_id}/oauth2/v2.0/token"
                data = {"client_id": self.cfg.brew_graph_client_id,
                        "client_secret": self.cfg.brew_graph_client_secret,
                        "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"}
                if budget:
                    response = budget.request("POST", url, verify=True, trust_env=self._trust_env,
                                              limit_seconds=15.0, data=data)
                else:
                    with httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False,
                                      trust_env=self._trust_env) as client:
                        response = client.post(url, data=data)
                response.raise_for_status()
                body = response.json()
                token = body["access_token"]
                ttl = int(body.get("expires_in", 3600))
                if not isinstance(token, str) or not token or ttl <= 0:
                    raise ValueError()
            except (httpx.HTTPError, ValueError, TypeError, KeyError, ResponseTooLarge) as exc:
                raise ProviderError("graph_token") from exc
            self._token, self._token_until = token, time.monotonic() + max(0, ttl - 60)
            return token

    def _request(self, method: str, path: str, operation: str, *, missing=False,
                 budget: RequestBudget | None = None, **kwargs):
        token = self._access_token(budget=budget) if budget else self._access_token()
        try:
            url = "https://graph.microsoft.com/v1.0/" + path
            if budget:
                response = budget.request(method, url, verify=True, trust_env=self._trust_env,
                                          limit_seconds=15.0, headers={"Authorization": f"Bearer {token}"}, **kwargs)
            else:
                with httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False,
                                  trust_env=self._trust_env) as client:
                    response = client.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
            if missing and response.status_code == 404:
                return None
            response.raise_for_status()
            if response.status_code in (202, 204):
                return {}
            return response.json()
        except (httpx.HTTPError, ValueError, ResponseTooLarge) as exc:
            raise ProviderError(operation) from exc

    def profile(self, upn_or_id: str) -> dict | None:
        body = self._request("GET", f"users/{quote(upn_or_id, safe='')}", "graph_profile",
                             missing=True, params={"$select": PROFILE_FIELDS})
        if body is None:
            return None
        try:
            body["id"] = str(UUID(body["id"]))
            if not isinstance(body["userPrincipalName"], str):
                raise ValueError()
            for field in ("displayName", "givenName", "surname", "mail", "mobilePhone"):
                if body.get(field) is not None and not isinstance(body[field], str):
                    raise ValueError()
            for field in ("otherMails", "businessPhones"):
                if body.get(field) is not None and (
                    not isinstance(body[field], list) or not all(isinstance(value, str) for value in body[field])
                ):
                    raise ValueError()
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProviderError("graph_profile") from exc
        return body

    def member(self, oid: str, group_id: str) -> bool:
        body = self._request("POST", f"users/{quote(oid, safe='')}/checkMemberGroups",
                             "graph_membership", json={"groupIds": [group_id]})
        if not isinstance(body, dict) or not isinstance(body.get("value"), list):
            raise ProviderError("graph_membership")
        return group_id.casefold() in {str(value).casefold() for value in body["value"]}

    def mail(self, recipients: list[str], subject: str, body: str) -> None:
        self._request("POST", f"users/{quote(self.cfg.brew_mail_from, safe='')}/sendMail", "graph_mail",
                      json={"message": {"subject": subject, "body": {"contentType": "Text", "content": body},
                                        "toRecipients": [{"emailAddress": {"address": value}} for value in recipients]},
                            "saveToSentItems": False})

    def otp(self, contact: dict, code: str, expires_at: datetime) -> None:
        if contact["kind"] == "email":
            deadline = expires_at.astimezone(timezone(timedelta(hours=9))).strftime("%Y/%m/%d %H:%M")
            self.mail([contact["value"]], "Brew 本人確認コード",
                      f"Brew の本人確認コード：{code}\n有効期限：{deadline}（日本時間）\n"
                      "この操作に心当たりがない場合は、コードを使用せず管理窓口へお問い合わせください。"
                      "コードは第三者に教えないでください。")
            return
        if not self.cfg.brew_freepbx_api_url or not re.fullmatch(r"[0-9]{6}", code):
            raise ProviderError("pbx_otp")
        # This endpoint accepts numeric verification OTPs, never the Graph TAP.
        number = re.sub(r"[^0-9]", "", contact["value"])
        if not number:
            raise ProviderError("pbx_otp")
        try:
            with httpx.Client(timeout=TIMEOUT, verify=self.cfg.brew_freepbx_verify_tls,
                              follow_redirects=False) as client:
                response = client.post(
                    self.cfg.brew_freepbx_api_url,
                    headers={"X-API-KEY": self.cfg.brew_freepbx_api_key},
                    json={"action": "tap_otp_call", "exten": self.cfg.brew_freepbx_prefix + number,
                          "otp": code, "expires_at": expires_at.isoformat(),
                          "caller_id": self.cfg.brew_freepbx_default_caller_id},
                )
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict) or body.get("status") != "success":
                    raise ValueError()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError("pbx_otp") from exc

    def create_tap(self, oid: str) -> tuple[str, datetime]:
        body = self._request(
            "POST", f"users/{quote(oid, safe='')}/authentication/temporaryAccessPassMethods",
            "graph_tap", json={"lifetimeInMinutes": self.cfg.brew_tap_minutes, "isUsableOnce": True},
        )
        try:
            tap = body["temporaryAccessPass"]
            if not isinstance(tap, str) or not tap or len(tap) > 1024 or body.get("isUsableOnce") is not True:
                raise ValueError()
            start = datetime.fromisoformat(body["startDateTime"].replace("Z", "+00:00"))
            lifetime = int(body["lifetimeInMinutes"])
            now = datetime.now(timezone.utc)
            if (start.tzinfo is None or not 1 <= lifetime <= self.cfg.brew_tap_minutes
                    or start > now + timedelta(minutes=5)):
                raise ValueError()
            expiry = start + timedelta(minutes=lifetime)
            if expiry <= now:
                raise ValueError()
            return tap, expiry
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            # An invalid response may still mean a credential was issued. Never retry this POST.
            raise ProviderError("graph_tap_ambiguous") from exc

    def linked_identity(self, oid: str) -> str | None:
        """Identity-account object ID from the business account's custom security attribute."""
        body = self._request("GET", f"users/{quote(oid, safe='')}", "graph_linked_identity",
                             missing=True, params={"$select": "id,customSecurityAttributes"})
        if body is None:
            return None
        try:
            attributes = body.get("customSecurityAttributes") or {}
            value = (attributes.get(self.cfg.brew_linked_attribute_set) or {}).get(self.cfg.brew_linked_attribute_name)
            if value is None:
                return None
            if not isinstance(value, str):
                raise ValueError()
            return str(UUID(value.strip()))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ProviderError("graph_linked_identity") from exc

    def _verified_id_token(self) -> str:
        with _VERIFIED_ID_LOCK:
            token, until = getattr(self, "_verified_id_cache", ("", 0.0))
            if token and time.monotonic() < until:
                return token
            try:
                with httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False,
                                  trust_env=getattr(self, "_trust_env", True)) as client:
                    response = client.post(
                        f"https://login.microsoftonline.com/{self.cfg.entra_tenant_id}/oauth2/v2.0/token",
                        data={"client_id": self.cfg.brew_graph_client_id,
                              "client_secret": self.cfg.brew_graph_client_secret,
                              "scope": VERIFIED_ID_SCOPE, "grant_type": "client_credentials"},
                    )
                    response.raise_for_status()
                    body = response.json()
                token = body["access_token"]
                ttl = int(body.get("expires_in", 3600))
                if not isinstance(token, str) or not token or ttl <= 0:
                    raise ValueError()
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                raise ProviderError("verified_id_token") from exc
            self._verified_id_cache = (token, time.monotonic() + max(0, ttl - 60))
            return token

    def create_presentation(self, state: str) -> dict:
        """Request the accepted identity credential with Face Check; results arrive by callback."""
        from .security import idv_partner

        cfg = self.cfg
        payload = {
            "authority": cfg.brew_vid_authority,
            "includeQRCode": True,
            "includeReceipt": False,
            "registration": {"clientName": "Brew（パスワード再発行サポート）"},
            "callback": {"url": cfg.brew_vid_callback_url, "state": state,
                         "headers": {"api-key": cfg.brew_vid_callback_key}},
            "requestedCredentials": [{
                "type": cfg.brew_vid_credential_type,
                "purpose": "本人確認用アカウントの本人であることを確認します",
                "acceptedIssuers": [cfg.brew_vid_accepted_issuer],
                "configuration": {"validation": {
                    "allowRevoked": False, "validateLinkedDomain": True,
                    "faceCheck": {"sourcePhotoClaimName": idv_partner(cfg)[1],
                                  "matchConfidenceThreshold": cfg.brew_vid_face_check_threshold},
                }},
            }],
        }
        token = self._verified_id_token()
        try:
            with httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False,
                              trust_env=getattr(self, "_trust_env", True)) as client:
                response = client.post(VERIFIED_ID_PRESENTATION_URL, json=payload,
                                       headers={"Authorization": "Bearer " + token})
                response.raise_for_status()
                body = response.json()
            request_id, url, qr_code = body["requestId"], body["url"], body.get("qrCode")
            if (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,128}", request_id)
                    or not isinstance(url, str) or not url.startswith("openid-vc://") or len(url) > 4096
                    or (qr_code is not None and (not isinstance(qr_code, str) or len(qr_code) > 300000
                                                 or not qr_code.startswith("data:image/png;base64,")))):
                raise ValueError()
            expires_at = datetime.fromtimestamp(int(body["expiry"]), timezone.utc)
            return {"request_id": request_id, "url": url, "qr_code": qr_code, "expires_at": expires_at}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
            raise ProviderError("verified_id_request") from exc
