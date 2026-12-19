from __future__ import annotations

import threading
import time
from urllib.parse import quote

import httpx

from .common import JitError, guid

GRAPH = "https://graph.microsoft.com/v1.0"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
MEMBERSHIP_TTL = 60


class Directory:
    """Read-mostly Graph access for the API using the existing MOUNTAIN application
    credential (group membership, group names, mail, session revocation). It has no
    permission to change directory roles."""

    def __init__(self, tenant_id: str, client_id: str, client_secret: str, *, client=None):
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.client = client or httpx.Client(timeout=TIMEOUT, follow_redirects=False, trust_env=False)
        self._lock = threading.Lock()
        self._token = None
        self._expires = 0.0
        self._memberships: dict = {}

    @property
    def configured(self) -> bool:
        return bool(guid(self.tenant_id) and guid(self.client_id) and self.client_secret)

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
        if not self.configured:
            raise JitError("directory_not_configured", 503)
        try:
            response = self.client.post(
                f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token",
                data={"client_id": self.client_id, "client_secret": self.client_secret,
                      "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"})
        except httpx.HTTPError:
            raise JitError("directory_unavailable", 503) from None
        if response.status_code != 200:
            raise JitError("directory_token_rejected", 503)
        try:
            data = response.json()
            token, lifetime = data["access_token"], int(data["expires_in"])
        except (ValueError, KeyError, TypeError):
            raise JitError("directory_token_invalid", 503) from None
        with self._lock:
            self._token = token
            self._expires = time.monotonic() + max(0, min(lifetime, 3600) - 120)
        return token

    def _request(self, method: str, path: str, code: str, **kwargs) -> httpx.Response:
        try:
            response = self.client.request(
                method, GRAPH + path, headers={"Authorization": f"Bearer {self._access_token()}"}, **kwargs)
        except httpx.HTTPError:
            raise JitError(code + "_unavailable", 503) from None
        if response.status_code == 401:
            with self._lock:
                self._token = None
        return response

    def member_groups(self, oid: str, group_ids: list[str]) -> set[str]:
        wanted = sorted({g for g in group_ids if guid(g)})
        if not wanted or not guid(oid):
            return set()
        key = (oid, tuple(wanted))
        now = time.monotonic()
        with self._lock:
            cached = self._memberships.get(key)
            if cached and cached[0] > now:
                return set(cached[1])
        found: set[str] = set()
        for start in range(0, len(wanted), 20):
            response = self._request("POST", f"/users/{quote(oid, safe='')}/checkMemberGroups", "membership",
                                     json={"groupIds": wanted[start:start + 20]})
            if response.status_code == 404:
                return set()
            if response.status_code != 200:
                raise JitError("membership_failed", 503)
            try:
                found.update(str(v).lower() for v in response.json()["value"])
            except (ValueError, KeyError, TypeError):
                raise JitError("membership_invalid", 503) from None
        with self._lock:
            if len(self._memberships) > 2048:
                self._memberships.clear()
            self._memberships[key] = (now + MEMBERSHIP_TTL, frozenset(found))
        return found

    def group_names(self, group_ids: list[str]) -> dict[str, str | None]:
        names: dict[str, str | None] = {}
        for group_id in sorted({g for g in group_ids if guid(g)}):
            response = self._request("GET", f"/groups/{group_id}?$select=id,displayName", "group")
            if response.status_code == 200:
                try:
                    names[group_id] = str(response.json().get("displayName") or "")[:256]
                except ValueError:
                    names[group_id] = None
            elif response.status_code == 404:
                names[group_id] = None
            else:
                raise JitError("group_lookup_failed", 503)
        return names

    def send_mail(self, sender: str, recipients: list[str], subject: str, body: str) -> None:
        message = {
            "message": {
                "subject": subject[:250],
                "body": {"contentType": "Text", "content": body[:20000]},
                "toRecipients": [{"emailAddress": {"address": r}} for r in recipients],
            },
            "saveToSentItems": False,
        }
        response = self._request("POST", f"/users/{quote(sender, safe='')}/sendMail", "mail", json=message)
        if response.status_code != 202:
            raise JitError("mail_rejected", 503)

    def revoke_sessions(self, oid: str) -> None:
        response = self._request("POST", f"/users/{quote(oid, safe='')}/revokeSignInSessions", "revoke")
        if response.status_code not in (200, 204):
            raise JitError("revoke_rejected", 503)

    def close(self) -> None:
        self.client.close()
