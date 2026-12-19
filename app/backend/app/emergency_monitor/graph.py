from __future__ import annotations

import base64
import logging
import os
import stat
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

import httpx
import jwt
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from .settings import MonitorError

COLLECTIONS = {
    "sign_ins": "/v1.0/auditLogs/signIns",
    "directory_audits": "/v1.0/auditLogs/directoryAudits",
}
GRAPH = "https://graph.microsoft.com"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)


def quiet_transport_logs() -> None:
    # httpx INFO messages include URLs, while DEBUG can include headers.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


def continuation_query(url: str, source: str) -> str:
    try:
        parsed = urlsplit(url)
        if (not isinstance(url, str) or len(url) > 16384
                or any(ord(c) <= 32 or ord(c) >= 127 for c in url)
                or parsed.scheme != "https" or parsed.netloc != "graph.microsoft.com"
                or parsed.path != COLLECTIONS[source] or parsed.fragment or not parsed.query
                or "\\" in url):
            raise ValueError
        return parsed.query
    except (ValueError, TypeError, KeyError):
        raise MonitorError("collection_next_link_invalid") from None


def retry_delay(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        seconds = int(value) if value.isdigit() else int(
            (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        )
        return max(1, min(seconds, 86400))
    except (ValueError, TypeError, OverflowError):
        return None


class Certificate:
    def __init__(self, certificate_path: str, private_key_path: str):
        try:
            path = Path(private_key_path)
            if os.name != "nt":
                mode = path.stat().st_mode
                if not stat.S_ISREG(mode) or mode & (stat.S_IWGRP | stat.S_IRWXO):
                    raise MonitorError("certificate_permissions_invalid", permanent=True)
            self.certificate = x509.load_pem_x509_certificate(Path(certificate_path).read_bytes())
            self.key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            public = self.certificate.public_key()
            if (not isinstance(self.key, rsa.RSAPrivateKey) or self.key.key_size < 3072
                    or not isinstance(public, rsa.RSAPublicKey)
                    or self.key.public_key().public_numbers() != public.public_numbers()):
                raise MonitorError("certificate_key_invalid", permanent=True)
            try:
                if self.certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                    raise MonitorError("certificate_ca_forbidden", permanent=True)
            except x509.ExtensionNotFound:
                pass  # The approved CA-issued leaf intentionally omits BasicConstraints.
            usage = self.certificate.extensions.get_extension_for_class(x509.KeyUsage).value
            if not usage.digital_signature or usage.key_cert_sign or usage.crl_sign:
                raise MonitorError("certificate_usage_invalid", permanent=True)
            self.thumbprint = base64.urlsafe_b64encode(
                self.certificate.fingerprint(hashes.SHA256())
            ).rstrip(b"=").decode("ascii")
            self.public_numbers = public.public_numbers()
            self.validate_time()
        except MonitorError:
            raise
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm,
                x509.ExtensionNotFound, x509.DuplicateExtension):
            raise MonitorError("certificate_read_invalid", permanent=True) from None

    def validate_time(self) -> None:
        now = datetime.now(timezone.utc)
        before = getattr(self.certificate, "not_valid_before_utc", None)
        after = getattr(self.certificate, "not_valid_after_utc", None)
        if before is None:
            before = self.certificate.not_valid_before.replace(tzinfo=timezone.utc)
        if after is None:
            after = self.certificate.not_valid_after.replace(tzinfo=timezone.utc)
        if not before <= now < after:
            raise MonitorError("certificate_validity_invalid", permanent=True)

    def assertion(self, client_id: str, audience: str) -> str:
        self.validate_time()
        now = int(time.time())
        return jwt.encode(
            {"aud": audience, "iss": client_id, "sub": client_id, "jti": str(uuid4()),
             "iat": now, "nbf": now, "exp": now + 300},
            self.key, algorithm="PS256", headers={"x5t#S256": self.thumbprint},
        )


class TokenClient:
    """Tokens are opaque, kept in memory only; reader and sender own separate clients."""

    def __init__(self, tenant: str, client_id: str, certificate: Certificate, *, client=None):
        self.url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
        self.client_id = client_id
        self.certificate = certificate
        self.client = client or httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False, trust_env=False)
        self._token = None
        self._expires = 0

    def token(self) -> str:
        self.certificate.validate_time()
        if self._token and time.monotonic() < self._expires:
            return self._token
        try:
            response = self.client.post(
                self.url,
                data={"client_id": self.client_id, "scope": GRAPH + "/.default",
                      "grant_type": "client_credentials",
                      "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                      "client_assertion": self.certificate.assertion(self.client_id, self.url)},
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise MonitorError("token_transport") from None
        if response.status_code != 200:
            raise MonitorError("token_rejected", retry_after=retry_delay(response))
        try:
            data = response.json()
            token = data["access_token"]
            lifetime = int(data["expires_in"])
            if (not isinstance(token, str) or not token or len(token) > 65536
                    or any(ord(c) <= 32 or ord(c) >= 127 for c in token)
                    or lifetime < 1 or str(data.get("token_type", "")).lower() != "bearer"):
                raise ValueError
        except (ValueError, TypeError, KeyError, OverflowError):
            raise MonitorError("token_response_invalid") from None
        self._token = token
        self._expires = time.monotonic() + max(0, min(lifetime, 3600) - 60)
        return token

    def invalidate(self) -> None:
        self._token = None

    def close(self) -> None:
        self.client.close()


class GraphReader:
    def __init__(self, tokens: TokenClient, *, client=None):
        self.tokens = tokens
        self.client = client or httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False, trust_env=False)

    def page(self, source, target_id, start, end, continuation=None):
        path = COLLECTIONS[source]
        if continuation:
            url = GRAPH + path + "?" + continuation
            continuation_query(url, source)
        else:
            field = "createdDateTime" if source == "sign_ins" else "activityDateTime"
            clause = f"{field} ge {start.isoformat()} and {field} le {end.isoformat()}"
            if source == "sign_ins":
                clause += f" and userId eq '{target_id}'"
            fields = ("id,createdDateTime,userId,userPrincipalName,ipAddress,appDisplayName,status,isInteractive"
                      if source == "sign_ins" else "id,activityDateTime,activityDisplayName,result,initiatedBy,targetResources")
            url = GRAPH + path + "?" + urlencode({"$filter": clause, "$top": 100, "$select": fields})
        try:
            response = self.client.get(url, headers={"Authorization": "Bearer " + self.tokens.token()},
                                       follow_redirects=False)
        except httpx.HTTPError:
            raise MonitorError("collection_transport") from None
        if response.status_code != 200:
            if response.status_code == 401:
                self.tokens.invalidate()
            code = "collection_cursor_expired" if continuation and response.status_code in (400, 404, 410) else "collection_http"
            raise MonitorError(code, retry_after=retry_delay(response))
        try:
            payload = response.json()
            rows = payload["value"]
            if not isinstance(rows, list):
                raise ValueError
            next_url = payload.get("@odata.nextLink")
            if next_url is not None and (not isinstance(next_url, str) or not next_url):
                raise ValueError
            query = continuation_query(next_url, source) if next_url else None
        except (ValueError, KeyError, TypeError):
            raise MonitorError("collection_response_invalid") from None
        return rows, query

    def close(self) -> None:
        self.client.close()
        self.tokens.close()


class GraphSender:
    """Exchange Application RBAC must restrict Application Mail.Send to this mailbox.

    This code cannot prove server-side RBAC configuration. No directory lookup,
    role provisioning or tenant-wide Entra Mail.Send permission is requested.
    """

    def __init__(self, tokens: TokenClient, mailbox: str, *, client=None):
        self.tokens = tokens
        self.mailbox = mailbox
        self.client = client or httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False, trust_env=False)

    def send(self, recipient: str, event: dict) -> None:
        body = "\n".join([
            "Emergency-account activity detected",
            f"Source: {event['source']}", f"Activity: {event['activity']}",
            f"Outcome: {event['outcome']}", f"Occurred: {event['occurred_at']}",
            f"Actor: {event.get('actor') or '(not available)'}",
            f"IP address: {event.get('ip_address') or '(not available)'}",
            f"Application: {event.get('app_display_name') or '(not available)'}",
            f"Event reference: {event['id']}",
            "Coverage: interactive sign-ins and explicitly user-referenced directory audits only.",
            "At-least-once notification; a retry can duplicate a message.",
        ])
        # Obtain credentials before the ambiguous send boundary.
        token = self.tokens.token()
        try:
            response = self.client.post(
                GRAPH + "/v1.0/users/" + quote(self.mailbox, safe="") + "/sendMail",
                headers={"Authorization": "Bearer " + token},
                json={"message": {"subject": "Emergency account activity",
                                  "body": {"contentType": "Text", "content": body},
                                  "toRecipients": [{"emailAddress": {"address": recipient}}]},
                      "saveToSentItems": True},
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise MonitorError("send_uncertain") from None
        if response.status_code != 202:
            if response.status_code == 401:
                self.tokens.invalidate()
            raise MonitorError(
                "send_uncertain" if response.status_code >= 500 else "send_rejected",
                retry_after=retry_delay(response),
                permanent=response.status_code in (400, 403, 404, 405, 413, 422),
            )

    def close(self) -> None:
        self.client.close()
        self.tokens.close()
