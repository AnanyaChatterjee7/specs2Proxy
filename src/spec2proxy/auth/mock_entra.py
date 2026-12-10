"""Mock Microsoft Entra ID issuer, for pilots and local runs without a real tenant.

A small HTTP service that behaves like the parts of Entra ID that Spec2Proxy and Kong use:

  GET  /{tenant}/v2.0/.well-known/openid-configuration   OIDC discovery (v2)
  GET  /{tenant}/.well-known/openid-configuration        OIDC discovery (v1)
  GET  /{tenant}/discovery/v2.0/keys                     JWKS (RS256 public key)
  GET  /{tenant}/discovery/keys                          JWKS (v1 path, same keys)
  POST /{tenant}/oauth2/v2.0/token                       client-credentials grant

Tokens are RS256 JWTs shaped like Entra app-only access tokens: `iss` is the real Entra
form (https://login.microsoftonline.com/{tenant}/v2.0, or https://sts.windows.net/{tenant}/
for v1), with `aud`, `tid`, `azp`/`appid`, `oid`, `sub`, `roles` and `ver`. Only the host
that serves discovery, keys and tokens differs. So Kong does real signature, issuer,
audience and role checks against it, and moving to real Entra is a config change
(`environments[].issuer: entra-mock` -> `entra`), not a code change.

What it does not cover: anything about the real tenant (app registrations, app role
assignments, consent, conditional access, key rollover timing).

Run it:  spec2proxy mock-entra --port 8765 --clients config/mock_entra_clients.yaml
Needs the `cryptography` package (pip install -e ".[mock-entra]").
"""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .issuers import ENTRA_LOGIN


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _int_b64(n: int) -> str:
    return _b64url(n.to_bytes((n.bit_length() + 7) // 8, "big"))


@dataclass
class MockClient:
    client_secret: str
    roles: list[str] = field(default_factory=list)
    object_id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class MockEntraSettings:
    tenant_id: str
    api_app_id_uri: str
    api_client_id: str
    token_version: int = 2
    token_lifetime_seconds: int = 3599
    clients: dict[str, MockClient] = field(default_factory=dict)

    @classmethod
    def from_issuer_config(cls, settings: dict[str, Any], clients: dict[str, Any] | None = None) -> "MockEntraSettings":
        """Builds settings from a `prupass.issuers.<name>` block plus a clients mapping
        ({client_id: {client_secret, roles}})."""
        return cls(
            tenant_id=settings["tenant_id"],
            api_app_id_uri=settings["api_app_id_uri"].rstrip("/"),
            api_client_id=settings["api_client_id"],
            token_version=int(settings.get("token_version", 2)),
            clients={cid: MockClient(client_secret=c["client_secret"], roles=list(c.get("roles", [])),
                                     **({"object_id": c["object_id"]} if c.get("object_id") else {}))
                     for cid, c in (clients or {}).items()},
        )


class MockEntraIssuer:
    """Key material, token minting and the documents Entra publishes. HTTP lives in serve()."""

    def __init__(self, settings: MockEntraSettings, key_file: str | Path | None = None):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.settings = settings
        key_path = Path(key_file) if key_file else None
        if key_path and key_path.exists():
            self._key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        else:
            self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            if key_path:  # persist so Kong's cached JWKS stays valid across restarts
                key_path.parent.mkdir(parents=True, exist_ok=True)
                key_path.write_bytes(self._key.private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        pub = self._key.public_key().public_numbers()
        self._jwk = {"kty": "RSA", "use": "sig", "alg": "RS256", "n": _int_b64(pub.n), "e": _int_b64(pub.e)}
        # Entra kids are opaque strings; use the RFC 7638 thumbprint.
        thumb_input = json.dumps({"e": self._jwk["e"], "kty": "RSA", "n": self._jwk["n"]},
                                 separators=(",", ":"), sort_keys=True).encode()
        from cryptography.hazmat.primitives import hashes
        digest = hashes.Hash(hashes.SHA256())
        digest.update(thumb_input)
        self.kid = _b64url(digest.finalize())
        self._jwk["kid"] = self.kid

    # ---- what Entra publishes -------------------------------------------------------
    @property
    def issuer(self) -> str:
        t = self.settings.tenant_id
        return f"{ENTRA_LOGIN}/{t}/v2.0" if self.settings.token_version == 2 else f"https://sts.windows.net/{t}/"

    @property
    def audience(self) -> str:
        return self.settings.api_client_id if self.settings.token_version == 2 else self.settings.api_app_id_uri

    def jwks(self) -> dict[str, Any]:
        return {"keys": [dict(self._jwk)]}

    def discovery(self, base_url: str, version: int = 2) -> dict[str, Any]:
        t = self.settings.tenant_id
        base = base_url.rstrip("/")
        v2 = version == 2
        return {
            "issuer": f"{ENTRA_LOGIN}/{t}/v2.0" if v2 else f"https://sts.windows.net/{t}/",
            "authorization_endpoint": f"{base}/{t}/oauth2/{'v2.0/' if v2 else ''}authorize",
            "token_endpoint": f"{base}/{t}/oauth2/{'v2.0/' if v2 else ''}token",
            "jwks_uri": f"{base}/{t}/discovery/{'v2.0/' if v2 else ''}keys",
            "response_types_supported": ["code", "id_token", "code id_token", "id_token token"],
            "subject_types_supported": ["pairwise"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
            "grant_types_supported": ["client_credentials"],
            "scopes_supported": ["openid", "profile", "email", "offline_access"],
            "claims_supported": ["aud", "iss", "iat", "nbf", "exp", "tid", "azp", "appid", "oid", "sub",
                                 "roles", "ver"],
            "tenant_region_scope": "EU",
            "x-spec2proxy-mock": True,
        }

    def mint(self, client_id: str, roles: list[str], lifetime: int | None = None,
             extra_claims: dict[str, Any] | None = None) -> str:
        """Signs an app-only access token for client_id with the given app roles."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        now = int(time.time())
        client = self.settings.clients.get(client_id)
        oid = client.object_id if client else str(uuid.uuid5(uuid.NAMESPACE_URL, client_id))
        claims: dict[str, Any] = {
            "aud": self.audience,
            "iss": self.issuer,
            "iat": now,
            "nbf": now,
            "exp": now + (lifetime or self.settings.token_lifetime_seconds),
            "idp": f"https://sts.windows.net/{self.settings.tenant_id}/",
            "oid": oid,
            "sub": oid,
            "rh": "0.mock.",
            "tid": self.settings.tenant_id,
            "uti": _b64url(uuid.uuid4().bytes)[:22],
            "roles": sorted(roles),
        }
        if self.settings.token_version == 2:
            claims.update({"azp": client_id, "azpacr": "1", "ver": "2.0"})
        else:
            claims.update({"appid": client_id, "appidacr": "1", "ver": "1.0"})
        if not roles:
            claims.pop("roles")  # Entra omits the claim when no app roles are granted
        claims.update(extra_claims or {})
        header = {"typ": "JWT", "alg": "RS256", "kid": self.kid}
        signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}." \
                        f"{_b64url(json.dumps(claims, separators=(',', ':')).encode())}"
        sig = self._key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64url(sig)}"

    def client_credentials(self, form: dict[str, str], basic_auth: tuple[str, str] | None = None
                           ) -> tuple[int, dict[str, Any]]:
        """Handles a token request. Returns (HTTP status, JSON body) with Entra's error shapes."""
        def err(status: int, error: str, code: str, text: str) -> tuple[int, dict[str, Any]]:
            return status, {"error": error, "error_description": f"{code}: {text}",
                            "error_codes": [int(code[6:])], "timestamp": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime()),
                            "trace_id": str(uuid.uuid4()), "correlation_id": str(uuid.uuid4())}

        if form.get("grant_type") != "client_credentials":
            return err(400, "unsupported_grant_type", "AADSTS70003",
                       "The app requested an unsupported grant type. The mock supports client_credentials only.")
        client_id, secret = basic_auth or (form.get("client_id", ""), form.get("client_secret", ""))
        client = self.settings.clients.get(client_id)
        if client is None:
            return err(400, "unauthorized_client", "AADSTS700016",
                       f"Application with identifier '{client_id}' was not found in the directory.")
        if secret != client.client_secret:
            return err(401, "invalid_client", "AADSTS7000215", "Invalid client secret provided.")
        expected = f"{self.settings.api_app_id_uri}/.default"
        scope = form.get("scope", "")
        if scope.split() != [expected]:
            return err(400, "invalid_scope", "AADSTS1002012",
                       f"The provided value for scope {scope} is not valid. Client credential flows must have "
                       f"a scope value with /.default suffixed to the resource identifier ({expected}).")
        token = self.mint(client_id, client.roles)
        life = self.settings.token_lifetime_seconds
        return 200, {"token_type": "Bearer", "expires_in": life, "ext_expires_in": life, "access_token": token}


def make_handler(issuer: MockEntraIssuer, public_base_url: str | None = None):
    tenant = issuer.settings.tenant_id

    class Handler(BaseHTTPRequestHandler):
        server_version = "MockEntra/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            if getattr(self.server, "verbose", False):
                super().log_message(fmt, *args)

        def _base(self) -> str:
            return public_base_url or f"http://{self.headers.get('Host') or '%s:%s' % self.server.server_address[:2]}"

        def _send(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store" if "access_token" in body else "max-age=300")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            routes = {
                f"/{tenant}/v2.0/.well-known/openid-configuration": lambda: issuer.discovery(self._base(), 2),
                f"/{tenant}/.well-known/openid-configuration": lambda: issuer.discovery(self._base(), 1),
                f"/{tenant}/discovery/v2.0/keys": issuer.jwks,
                f"/{tenant}/discovery/keys": issuer.jwks,
                "/health": lambda: {"status": "ok", "tenant": tenant, "kid": issuer.kid},
            }
            fn = routes.get(path)
            if fn is None:
                self._send(404, {"error": "not_found", "error_description": f"no route {path} (tenant {tenant})"})
            else:
                self._send(200, fn())

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            if path not in (f"/{tenant}/oauth2/v2.0/token", f"/{tenant}/oauth2/token"):
                self._send(404, {"error": "not_found", "error_description": f"no route {path} (tenant {tenant})"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode()).items()}
            basic = None
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("basic "):
                cid, _, sec = base64.b64decode(auth[6:]).decode().partition(":")
                basic = (urllib.parse.unquote(cid), urllib.parse.unquote(sec))
            self._send(*issuer.client_credentials(form, basic))

    return Handler


def serve(issuer: MockEntraIssuer, host: str = "127.0.0.1", port: int = 8765,
          public_base_url: str | None = None, background: bool = False, verbose: bool = False
          ) -> ThreadingHTTPServer:
    """Starts the HTTP server. With background=True it runs on a daemon thread and the
    server is returned (call .shutdown() to stop it); otherwise it blocks."""
    server = ThreadingHTTPServer((host, port), make_handler(issuer, public_base_url))
    server.verbose = verbose  # type: ignore[attr-defined]
    if background:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    else:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    return server


def verify(token: str, jwks: dict[str, Any]) -> dict[str, Any]:
    """Checks an RS256 signature against a JWKS and returns the claims. For tests and
    troubleshooting; Kong does the real validation."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    def unb64(s: str) -> bytes:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    h, p, s = token.split(".")
    header = json.loads(unb64(h))
    key = next((k for k in jwks["keys"] if k["kid"] == header.get("kid")), None)
    if key is None or header.get("alg") != "RS256":
        raise ValueError(f"no RS256 key for kid {header.get('kid')!r}")
    pub = rsa.RSAPublicNumbers(int.from_bytes(unb64(key["e"]), "big"),
                               int.from_bytes(unb64(key["n"]), "big")).public_key()
    pub.verify(unb64(s), f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())  # raises if bad
    return json.loads(unb64(p))
