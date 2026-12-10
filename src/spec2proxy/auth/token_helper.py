"""Token helper: fetches PruPass test JWTs (ForgeRock or Entra) per environment.

Uses the OAuth2 client-credentials grant with a test client whose secret lives in AWS
Secrets Manager (`environments[].test_client_secret`, a JSON secret with client_id and
client_secret). For Entra ID the test client is an app registration that has been granted
the API's app roles (one per spec scope). Tokens are cached until shortly before they expire.
"""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from ..config import Config
from .issuers import resolve_issuer
from ..secrets import SecretsProvider


class TokenHelper:
    def __init__(self, config: Config, secrets: SecretsProvider):
        self.config, self.secrets = config, secrets
        self._cache: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._lock = threading.Lock()

    def token_request(self, env_name: str, scopes: list[str], secret_id: str | None = None) -> tuple[str, dict[str, str]]:
        env = self.config.env(env_name)
        iss = resolve_issuer(self.config, env_name)
        creds = json.loads(self.secrets.get(secret_id or env.test_client_secret))
        form = {"grant_type": "client_credentials",
                "client_id": creds["client_id"], "client_secret": creds["client_secret"]}
        if iss.type == "entra":
            # Entra app-only tokens: always "<api app id uri>/.default". The granted app roles
            # (assigned to the test client in Entra) come back in the `roles` claim.
            form["scope"] = iss.client_credentials_scope
        else:
            form["scope"] = " ".join(scopes)
        return iss.token_url, form

    def check_token(self, env_name: str, token: str, scopes: list[str]) -> list[str]:
        """Sanity-checks claims of a fetched test token (no signature check: Kong does that)."""
        iss = resolve_issuer(self.config, env_name)
        claims = jwt_claims(token)
        problems = []
        if claims.get("iss") != iss.issuer:
            problems.append(f"iss {claims.get('iss')!r} != expected {iss.issuer!r} (check token_version)")
        if iss.audience and claims.get("aud") != iss.audience:
            problems.append(f"aud {claims.get('aud')!r} != expected {iss.audience!r}")
        granted = claims.get(iss.scopes_claim, [])
        granted = set(granted.split() if isinstance(granted, str) else granted)
        missing = set(scopes) - granted
        if missing:
            problems.append(f"test client lacks {sorted(missing)} in `{iss.scopes_claim}`")
        return problems

    def get_with(self, env_name: str, secret_id: str, scopes: list[str] | None = None) -> str:
        """A token for another test client (e.g. one without the API's roles, for 403 checks)."""
        return self.get(env_name, scopes or [], secret_id=secret_id)

    def get(self, env_name: str, scopes: list[str], secret_id: str | None = None) -> str:
        key = (env_name, " ".join(sorted(scopes)), secret_id or "")
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[1] > time.time() + 60:
                return hit[0]
        url, form = self.token_request(env_name, scopes, secret_id)
        req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body: dict[str, Any] = json.loads(r.read())
        token = body["access_token"]
        with self._lock:
            self._cache[key] = (token, time.time() + int(body.get("expires_in", 300)))
        return token


def jwt_claims(token: str) -> dict[str, Any]:
    """Decodes the JWT payload without verifying it."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


class StaticTokens:
    """For local runs: returns a fixed token (or none)."""

    def __init__(self, token: str = "dry-run-token"):
        self.token = token

    def get(self, env_name: str, scopes: list[str]) -> str:
        return self.token
