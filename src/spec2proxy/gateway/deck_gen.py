"""Generates decK declarative config once for all environments.

Environment-specific values (upstream URL, PruPass issuer, scope claim) are decK
environment placeholders (`${{ env "DECK_..." }}`) filled in at deploy time, so
the same file is promoted unchanged DEV -> QA -> STAGE -> PROD.
Everything is tagged with the API id so `deck gateway sync --select-tag` only
touches this API ("deploys scoped per API; others untouched").
"""
from __future__ import annotations

import re
from typing import Any

import yaml

from ..config import Config


def env_var_prefix(api_id: str) -> str:
    return "DECK_" + re.sub(r"[^A-Z0-9]", "_", api_id.upper())


def api_tag(config: Config, api_id: str) -> str:
    return f"{config.kong.get('tag_prefix', 'spec2proxy-api')}:{api_id}"


def kong_path(full_path: str) -> str:
    """'/v1/orders/{orderId}' -> '~/v1/orders/(?<orderId>[^/]+)$' (Kong 3.x regex route)."""
    out = []
    for part in re.split(r"(\{[^}]+\})", full_path):
        if part.startswith("{") and part.endswith("}"):
            name = re.sub(r"[^A-Za-z0-9_]", "_", part[1:-1])
            out.append(f"(?<{name}>[^/]+)")
        else:
            out.append(re.escape(part).replace("\\/", "/").replace("\\-", "-"))
    return "~" + "".join(out) + "$"


def _route_name(api_id: str, op: dict[str, Any]) -> str:
    oid = op.get("operation_id") or f"{op['method'].lower()}-{op['path']}"
    slug = re.sub(r"(?<!^)(?=[A-Z])", "-", oid).lower()
    return re.sub(r"[^a-z0-9-]+", "-", f"{api_id}-{slug}").strip("-")


CLAIMS_PLUGIN = "spec2proxy-claims"


def auth_plugins(config: Config, prefix: str, scopes: list[str], tag: str) -> list[dict[str, Any]]:
    """The PruPass plugins for one protected route.

    openid-connect (Konnect / Enterprise): one plugin does signature (JWKS from discovery),
    issuer, audience and scope checks.

    jwt (Kong OSS): the bundled `jwt` plugin checks the RS256 signature, exp and nbf. It looks
    the key up by the token header's `kid` (claims are tried first, and Entra/ForgeRock
    access tokens carry no `kid` claim) in jwt_secrets that `spec2proxy jwks-sync` writes from
    the issuer's JWKS, so several keys can be live during a rotation. Then the small custom
    plugin `spec2proxy-claims` (kong-plugins/) checks issuer and audience (401) and the
    required roles/scopes (403).
    """
    if config.kong.get("auth_plugin", "openid-connect") == "jwt":
        return [
            {"name": "jwt", "tags": [tag], "config": {
                "key_claim_name": "kid",
                "claims_to_verify": ["exp", "nbf"],
                "header_names": ["authorization"],
                "uri_param_names": [],
                "cookie_names": [],
                "secret_is_base64": False,
                "run_on_preflight": True,
            }},
            {"name": CLAIMS_PLUGIN, "tags": [tag], "config": {
                "allowed_issuers": [f'${{{{ env "{prefix}_PRUPASS_ISS" }}}}'],
                "audiences": [f'${{{{ env "{prefix}_PRUPASS_AUDIENCE" }}}}'],
                "roles_claim": f'${{{{ env "{prefix}_PRUPASS_SCOPES_CLAIM" }}}}',
                "required_roles": sorted(scopes),
            }},
        ]
    return [{
        "name": "openid-connect",
        "tags": [tag],
        "config": {
            "issuer": f'${{{{ env "{prefix}_PRUPASS_ISSUER" }}}}',
            "auth_methods": ["bearer"],
            "bearer_token_param_type": ["header"],
            "scopes_claim": [f'${{{{ env "{prefix}_PRUPASS_SCOPES_CLAIM" }}}}'],
            "scopes_required": [" ".join(scopes)] if scopes else [],
            "audience_claim": ["aud"],
            "audience_required": [f'${{{{ env "{prefix}_PRUPASS_AUDIENCE" }}}}'],
            "issuers_allowed": [f'${{{{ env "{prefix}_PRUPASS_ISS" }}}}'],
            "verify_signature": True,
            "verify_claims": True,
        },
    }]


def generate_deck(manifest: dict[str, Any], config: Config) -> dict[str, Any]:
    api_id = manifest["api_id"]
    prefix = env_var_prefix(api_id)
    tag = api_tag(config, api_id)
    kong = config.kong

    routes = []
    for op in manifest["operations"]:
        route: dict[str, Any] = {
            "name": _route_name(api_id, op),
            "paths": [kong_path(op["full_path"])],
            "methods": [op["method"]],
            "strip_path": False,
            "preserve_host": False,
            "protocols": ["https"],
            "tags": [tag, f"operation:{op['operation_id']}"],
        }
        if not op.get("public"):
            route["plugins"] = auth_plugins(config, prefix, op["scopes"], tag)
        routes.append(route)

    service_plugins = [
        {"name": "correlation-id", "tags": [tag],
         "config": {"header_name": "X-Correlation-ID", "generator": "uuid#counter", "echo_downstream": True}},
        {"name": "rate-limiting", "tags": [tag],
         "config": {"minute": int(kong.get("default_rate_limit_per_minute", 600)), "policy": "local"}},
        {"name": "request-size-limiting", "tags": [tag],
         "config": {"allowed_payload_size": int(kong.get("max_request_body_mb", 10)), "size_unit": "megabytes"}},
    ]

    return {
        "_format_version": str(kong.get("deck_format_version", "3.0")),
        "_info": {"select_tags": [tag], "defaults": {}},
        "services": [
            {
                "name": api_id,
                "url": f'${{{{ env "{prefix}_UPSTREAM_URL" }}}}',
                "connect_timeout": 60000,
                "read_timeout": 60000,
                "write_timeout": 60000,
                "retries": 3,
                "tags": [tag, f"version:{manifest.get('version')}", f"spec-sha:{manifest.get('spec_sha')}"],
                "routes": routes,
                "plugins": service_plugins,
            }
        ],
    }


def env_values(manifest: dict[str, Any], config: Config, env_name: str) -> dict[str, str]:
    """The DECK_* variables to export for one environment at deploy time."""
    from ..auth.issuers import resolve_issuer

    env = config.env(env_name)
    iss = resolve_issuer(config, env_name)
    prefix = env_var_prefix(manifest["api_id"])
    return {
        f"{prefix}_UPSTREAM_URL": env.upstream_url_template.format(api=manifest["api_id"], env=env.name),
        # Kong's openid-connect `issuer` takes the discovery document; JWKS come from it.
        f"{prefix}_PRUPASS_ISSUER": iss.discovery,
        f"{prefix}_PRUPASS_ISS": iss.issuer,
        f"{prefix}_PRUPASS_AUDIENCE": iss.audience or "",
        f"{prefix}_PRUPASS_SCOPES_CLAIM": iss.scopes_claim,
    }


def to_yaml(deck: dict[str, Any]) -> str:
    return yaml.safe_dump(deck, sort_keys=False, width=120)
