from __future__ import annotations

import base64
import logging
import os
import stat
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
import jwt
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from .common import guid
from .worker_settings import WorkerError

GRAPH = "https://graph.microsoft.com"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)


def quiet_transport_logs() -> None:
    # httpx INFO lines include URLs and DEBUG can include headers.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


def retry_delay(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        seconds = int(value) if value.isdigit() else int(
            (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        return max(1, min(seconds, 3600))
    except (ValueError, TypeError, OverflowError):
        return None


def private_file(path: Path) -> bytes:
    if os.name != "nt":
        mode = path.stat().st_mode
        if not stat.S_ISREG(mode) or mode & (stat.S_IWGRP | stat.S_IRWXO):
            raise WorkerError("credential_permissions_invalid", permanent=True)
    return path.read_bytes()


def load_attestation_key(path: str) -> bytes:
    try:
        raw = private_file(Path(path)).strip()
        key = base64.b64decode(raw, validate=True)
    except WorkerError:
        raise
    except (OSError, ValueError):
        raise WorkerError("attestation_key_invalid", permanent=True) from None
    if len(key) < 32:
        raise WorkerError("attestation_key_invalid", permanent=True)
    return key


class Certificate:
    def __init__(self, certificate_path: str, private_key_path: str):
        try:
            self.certificate = x509.load_pem_x509_certificate(Path(certificate_path).read_bytes())
            self.key = serialization.load_pem_private_key(private_file(Path(private_key_path)), password=None)
            public = self.certificate.public_key()
            if (not isinstance(self.key, rsa.RSAPrivateKey) or self.key.key_size < 3072
                    or not isinstance(public, rsa.RSAPublicKey)
                    or self.key.public_key().public_numbers() != public.public_numbers()):
                raise WorkerError("certificate_key_invalid", permanent=True)
            try:
                if self.certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                    raise WorkerError("certificate_ca_forbidden", permanent=True)
            except x509.ExtensionNotFound:
                pass
            usage = self.certificate.extensions.get_extension_for_class(x509.KeyUsage).value
            if not usage.digital_signature or usage.key_cert_sign or usage.crl_sign:
                raise WorkerError("certificate_usage_invalid", permanent=True)
            self.thumbprint = base64.urlsafe_b64encode(
                self.certificate.fingerprint(hashes.SHA256())).rstrip(b"=").decode("ascii")
            self.validate_time()
        except WorkerError:
            raise
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm, x509.ExtensionNotFound,
                x509.DuplicateExtension):
            raise WorkerError("certificate_read_invalid", permanent=True) from None

    def validate_time(self) -> None:
        now = datetime.now(timezone.utc)
        before = getattr(self.certificate, "not_valid_before_utc", None) or \
            self.certificate.not_valid_before.replace(tzinfo=timezone.utc)
        after = getattr(self.certificate, "not_valid_after_utc", None) or \
            self.certificate.not_valid_after.replace(tzinfo=timezone.utc)
        if not before <= now < after:
            raise WorkerError("certificate_validity_invalid", permanent=True)

    def assertion(self, client_id: str, audience: str) -> str:
        self.validate_time()
        now = int(time.time())
        return jwt.encode(
            {"aud": audience, "iss": client_id, "sub": client_id, "jti": str(uuid4()),
             "iat": now, "nbf": now, "exp": now + 300},
            self.key, algorithm="PS256", headers={"x5t#S256": self.thumbprint})


class TokenClient:
    def __init__(self, tenant: str, client_id: str, certificate: Certificate, *, client=None):
        self.url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
        self.client_id = client_id
        self.certificate = certificate
        self.client = client or httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False, trust_env=False)
        self._token = None
        self._expires = 0.0

    def token(self) -> str:
        if self._token and time.monotonic() < self._expires:
            return self._token
        try:
            response = self.client.post(self.url, data={
                "client_id": self.client_id, "scope": GRAPH + "/.default", "grant_type": "client_credentials",
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": self.certificate.assertion(self.client_id, self.url)})
        except httpx.HTTPError:
            raise WorkerError("token_transport") from None
        if response.status_code != 200:
            raise WorkerError("token_rejected", retry_after=retry_delay(response))
        try:
            data = response.json()
            token, lifetime = data["access_token"], int(data["expires_in"])
            if not isinstance(token, str) or not token or lifetime < 1:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise WorkerError("token_response_invalid") from None
        self._token = token
        self._expires = time.monotonic() + max(0, min(lifetime, 3600) - 120)
        return token

    def invalidate(self) -> None:
        self._token = None

    def close(self) -> None:
        self.client.close()


def _next_link(url) -> str | None:
    if url is None:
        return None
    parsed = urlsplit(url) if isinstance(url, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.netloc != "graph.microsoft.com"
            or not parsed.path.startswith(("/v1.0/", "/beta/")) or parsed.fragment or len(url) > 16384):
        raise WorkerError("graph_next_link_invalid")
    return url


class WorkerGraph:
    """The only code holding the role-management credential."""

    def __init__(self, tokens: TokenClient, *, client=None):
        self.tokens = tokens
        self.client = client or httpx.Client(timeout=TIMEOUT, verify=True, follow_redirects=False, trust_env=False)

    def _call(self, method: str, url: str, code: str, **kwargs) -> httpx.Response:
        if not url.startswith(GRAPH):
            url = GRAPH + "/v1.0" + url
        try:
            response = self.client.request(method, url, headers={"Authorization": f"Bearer {self.tokens.token()}"},
                                           **kwargs)
        except httpx.HTTPError:
            raise WorkerError(code + "_transport") from None
        if response.status_code == 401:
            self.tokens.invalidate()
            raise WorkerError(code + "_unauthorized")
        if response.status_code in (429, 503, 504):
            raise WorkerError(code + "_throttled", retry_after=retry_delay(response))
        if response.status_code >= 500:
            raise WorkerError(code + "_server")
        return response

    def _json(self, response: httpx.Response, code: str) -> dict:
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except ValueError:
            raise WorkerError(code + "_invalid") from None

    def _pages(self, url: str, code: str) -> list[dict]:
        items: list[dict] = []
        next_url: str | None = url
        while next_url:
            response = self._call("GET", next_url, code)
            if response.status_code != 200:
                raise WorkerError(code + "_rejected")
            data = self._json(response, code)
            value = data.get("value")
            if not isinstance(value, list):
                raise WorkerError(code + "_invalid")
            items.extend(v for v in value if isinstance(v, dict))
            next_url = _next_link(data.get("@odata.nextLink"))
            if len(items) > 20000:
                raise WorkerError(code + "_too_large")
        return items

    def user(self, oid: str) -> dict | None:
        response = self._call("GET", f"/users/{quote(oid, safe='')}?$select=id,accountEnabled,userType,"
                                     "displayName,userPrincipalName", "user")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise WorkerError("user_rejected")
        return self._json(response, "user")

    def member_of(self, oid: str, group_ids) -> set[str]:
        wanted = sorted({g for g in group_ids if guid(g)})
        found: set[str] = set()
        for start in range(0, len(wanted), 20):
            response = self._call("POST", f"/users/{quote(oid, safe='')}/checkMemberGroups", "membership",
                                  json={"groupIds": wanted[start:start + 20]})
            if response.status_code == 404:
                return set()
            if response.status_code != 200:
                raise WorkerError("membership_rejected")
            value = self._json(response, "membership").get("value")
            if not isinstance(value, list):
                raise WorkerError("membership_invalid")
            found.update(str(v).lower() for v in value)
        return found

    def role_definitions(self) -> list[dict]:
        roles = self._pages("/roleManagement/directory/roleDefinitions?$select=id,displayName,description,isBuiltIn",
                            "roles")
        # v1.0 has no isPrivileged; the flag only drives UI hints, so beta failures are ignored.
        try:
            flags = {str(r.get("id")).lower(): r.get("isPrivileged") for r in self._pages(
                GRAPH + "/beta/roleManagement/directory/roleDefinitions?$select=id,isPrivileged", "roles_beta")}
        except WorkerError:
            flags = {}
        for role in roles:
            flag = flags.get(str(role.get("id")).lower())
            if isinstance(flag, bool):
                role["isPrivileged"] = flag
        return roles

    def principal_assignments(self, principal_id: str) -> list[dict]:
        return self._pages("/roleManagement/directory/roleAssignments?$filter="
                           + quote(f"principalId eq '{principal_id}'", safe=""), "assignments")

    def role_assignments(self, role_id: str) -> list[dict]:
        return self._pages("/roleManagement/directory/roleAssignments?$filter="
                           + quote(f"roleDefinitionId eq '{role_id}'", safe="") + "&$expand=principal",
                           "assignments")

    def create_assignment(self, principal_id: str, role_id: str) -> str:
        response = self._call("POST", "/roleManagement/directory/roleAssignments", "assignment_create", json={
            "@odata.type": "#microsoft.graph.unifiedRoleAssignment", "principalId": principal_id,
            "roleDefinitionId": role_id, "directoryScopeId": "/"})
        if response.status_code == 201:
            assignment_id = self._json(response, "assignment_create").get("id")
            if not isinstance(assignment_id, str) or not 0 < len(assignment_id) <= 160:
                raise WorkerError("assignment_create_invalid")
            return assignment_id
        if response.status_code in (400, 409):
            text = response.text.lower()
            if "conflict" in text or "already exist" in text:
                raise WorkerError("assignment_conflict", permanent=True)
        raise WorkerError("assignment_create_rejected", permanent=True)

    def get_assignment(self, assignment_id: str) -> dict | None:
        response = self._call("GET", f"/roleManagement/directory/roleAssignments/{quote(assignment_id, safe='')}",
                              "assignment_get")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise WorkerError("assignment_get_rejected")
        return self._json(response, "assignment_get")

    def delete_assignment(self, assignment_id: str) -> bool:
        response = self._call("DELETE", f"/roleManagement/directory/roleAssignments/{quote(assignment_id, safe='')}",
                              "assignment_delete")
        if response.status_code == 204:
            return True
        if response.status_code == 404:
            return False
        raise WorkerError("assignment_delete_rejected")

    def conditional_access_policies(self) -> list[dict]:
        return self._pages("/identity/conditionalAccess/policies", "policies")

    def authentication_methods(self, oid: str) -> list[dict]:
        return self._pages(f"/users/{quote(oid, safe='')}/authentication/methods", "auth_methods")

    def strength_combinations(self, strength_id: str) -> list[str]:
        response = self._call("GET", f"/policies/authenticationStrengthPolicies/{quote(strength_id, safe='')}",
                              "strength")
        if response.status_code != 200:
            raise WorkerError("strength_rejected")
        value = self._json(response, "strength").get("allowedCombinations")
        if not isinstance(value, list):
            raise WorkerError("strength_invalid")
        return [str(v) for v in value]

    def close(self) -> None:
        self.client.close()
        self.tokens.close()
