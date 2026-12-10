"""PruPass identity providers: ForgeRock and Microsoft Entra ID (Azure AD).

Resolves, for one environment, everything both Kong and the token helper need:
issuer, OIDC discovery URL (Kong fetches the JWKS from it), token endpoint, audience,
which claim holds the scopes, and the scope to request with client credentials.

Entra ID (OAuth2 access tokens, client-credentials flow):
- Token endpoint: https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token
- Requested scope: "{api_app_id_uri}/.default" (app-only tokens can only ask for .default)
- v2 tokens (the API app registration sets requestedAccessTokenVersion = 2):
    iss = https://login.microsoftonline.com/{tenant}/v2.0, aud = the API app's client id
  v1 tokens (the default if the API app manifest is unchanged):
    iss = https://sts.windows.net/{tenant}/, aud = the API app id URI
- App-only tokens carry the granted app roles in `roles`. User (delegated) tokens carry
  scopes in `scp`. Route "scopes" in the spec map to Entra app roles by default.

`authority` (optional, default https://login.microsoftonline.com) is the host that serves
discovery, keys and tokens. Pointing it at the mock issuer (auth/mock_entra.py) is the only
difference between the `entra-mock` and `entra` issuer blocks: the expected `iss` and `aud`
keep the real Entra form, because the mock signs tokens that way.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..config import Config

ENTRA_LOGIN = "https://login.microsoftonline.com"


@dataclass
class IssuerInfo:
    type: str                 # "entra" | "forgerock"
    issuer: str               # expected `iss` claim
    discovery: str            # OIDC discovery URL (Kong openid-connect `issuer` setting)
    token_url: str
    scopes_claim: str         # claim Kong reads required scopes from
    audience: str | None      # expected `aud` claim
    client_credentials_scope: str | None  # fixed scope to request (Entra: <app id uri>/.default)
    mock: bool = False        # True when `authority` is not the real Entra login host


def resolve_issuer(config: Config, env_name: str) -> IssuerInfo:
    env = config.env(env_name)
    base = dict(config.prupass.get("issuers", {}).get(env.issuer, {}))
    base.update(config.raw_env(env_name).get("issuer_settings", {}) or {})  # per-env overrides
    kind = base.get("type", env.issuer)

    if kind == "entra":
        tenant = base["tenant_id"]
        version = int(base.get("token_version", 2))
        authority = str(base.get("authority") or ENTRA_LOGIN).rstrip("/")
        if version == 2:
            issuer = f"{ENTRA_LOGIN}/{tenant}/v2.0"
            discovery = f"{authority}/{tenant}/v2.0/.well-known/openid-configuration"
            audience = base.get("api_client_id")
        else:
            issuer = f"https://sts.windows.net/{tenant}/"
            discovery = f"{authority}/{tenant}/.well-known/openid-configuration"
            audience = base.get("api_app_id_uri")
        mock = authority != ENTRA_LOGIN
        if mock and env.name in config.prupass.get("mock_issuer_forbidden_envs", ["prod"]):
            raise ValueError(f"environment {env.name!r} may not use a mock Entra issuer ({authority}); "
                             f"set its issuer to the real `entra` block")
        return IssuerInfo(
            type="entra", issuer=issuer, discovery=discovery,
            token_url=f"{authority}/{tenant}/oauth2/v2.0/token",
            mock=mock,
            scopes_claim=base.get("scopes_claim", "roles"),
            audience=audience,
            client_credentials_scope=f"{base['api_app_id_uri'].rstrip('/')}/.default",
        )

    fmt = {"env": env.name}
    discovery = base.get("discovery", "").format(**fmt)
    return IssuerInfo(
        type="forgerock",
        issuer=base.get("issuer", discovery.replace("/.well-known/openid-configuration", "")).format(**fmt),
        discovery=discovery,
        token_url=base.get("token_url", "").format(**fmt),
        scopes_claim=base.get("scopes_claim", "scope"),
        audience=(base.get("audience") or None),
        client_credentials_scope=None,
    )
