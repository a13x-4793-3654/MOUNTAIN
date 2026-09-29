from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import httpx
import jwt

from . import CLOCK_SKEW_SECONDS
from .common import sha256_hex

JWKS_TTL = 3600
JWKS_REFRESH_FLOOR = 60
TIME_LEEWAY_SECONDS = 60


class StepUpError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class TokenVerifier:
    """Verifies Entra access tokens for the MOUNTAIN API independently of app.auth,
    so the worker can re-check evidence with nothing but the tenant's public keys."""

    def __init__(self, tenant_id: str, api_client_id: str, spa_client_id: str, context: str, *,
                 fetch=None, clock=None):
        self.tenant_id = tenant_id
        self.audiences = [api_client_id, f"api://{api_client_id}"]
        self.issuers = {f"https://login.microsoftonline.com/{tenant_id}/v2.0",
                        f"https://sts.windows.net/{tenant_id}/"}
        self.spa_client_id = spa_client_id
        self.context = context
        self.url = f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"
        self._fetch = fetch or self._download
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._keys: dict = {}
        self._fetched = 0.0

    def _download(self) -> dict:
        with httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0), follow_redirects=False,
                          trust_env=False) as client:
            response = client.get(self.url)
        if response.status_code != 200:
            raise StepUpError("jwks_unavailable")
        return response.json()

    def _key(self, kid: str):
        with self._lock:
            now = time.monotonic()
            stale = now - self._fetched > JWKS_TTL
            if (stale or kid not in self._keys) and (stale or now - self._fetched > JWKS_REFRESH_FLOOR):
                try:
                    keyset = jwt.PyJWKSet.from_dict(self._fetch())
                except (httpx.HTTPError, ValueError, TypeError, jwt.PyJWTError):
                    raise StepUpError("jwks_unavailable") from None
                self._keys = {k.key_id: k.key for k in keyset.keys if k.key_id}
                self._fetched = now
            key = self._keys.get(kid)
        if key is None:
            raise StepUpError("token_key_unknown")
        return key

    def verify(self, token: str, *, verify_exp: bool = True) -> dict:
        if not isinstance(token, str) or not 20 < len(token) < 16384:
            raise StepUpError("token_invalid")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise StepUpError("token_invalid") from None
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise StepUpError("token_invalid")
        key = self._key(header["kid"])
        try:
            # Time claims are checked below against the injected clock.
            claims = jwt.decode(
                token, key, algorithms=["RS256"], audience=self.audiences,
                options={"require": ["exp", "iat", "iss", "aud"], "verify_exp": False,
                         "verify_iat": False, "verify_nbf": False},
            )
        except jwt.PyJWTError:
            raise StepUpError("token_invalid") from None
        now = self._clock().timestamp()
        times = [claims.get(name) for name in ("exp", "iat", "nbf") if name in claims]
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in times):
            raise StepUpError("token_invalid")
        if verify_exp and claims["exp"] + TIME_LEEWAY_SECONDS < now:
            raise StepUpError("token_expired")
        if isinstance(claims.get("nbf"), (int, float)) and claims["nbf"] - TIME_LEEWAY_SECONDS > now:
            raise StepUpError("token_invalid")
        if claims.get("iss") not in self.issuers or claims.get("tid") != self.tenant_id:
            raise StepUpError("token_issuer_invalid")
        if (claims.get("azp") or claims.get("appid")) != self.spa_client_id:
            raise StepUpError("token_client_invalid")
        if not isinstance(claims.get("oid"), str):
            raise StepUpError("token_subject_invalid")
        acrs = claims.get("acrs")
        if not isinstance(acrs, list) or self.context not in acrs:
            raise StepUpError("step_up_required")
        return claims


def check_fresh(claims: dict, *, max_age: int, now: datetime) -> None:
    iat = claims.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, (int, float)):
        raise StepUpError("step_up_required")
    current = now.timestamp()
    if iat - current > CLOCK_SKEW_SECONDS or current - iat > max_age:
        raise StepUpError("step_up_stale")


def token_identity(token: str, claims: dict) -> dict:
    uti = claims.get("uti")
    joined = lambda value: ",".join(str(v) for v in value)[:128] if isinstance(value, list) else None  # noqa: E731
    return {
        "uti": uti if isinstance(uti, str) and 0 < len(uti) <= 128 else "sha256:" + sha256_hex(token)[:64],
        "token_sha256": sha256_hex(token),
        "iat": int(claims["iat"]),
        "acrs": joined(claims.get("acrs")),
        "amr": joined(claims.get("amr")),
    }
