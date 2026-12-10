"""Policy gates on generated Kong config: auth, scopes and plugin rules.

Owned by the platform/security teams ("teams own the rules, not tickets").
"""
from __future__ import annotations

from typing import Any

from ..config import Config
from .deck_gen import api_tag, kong_path


def check_policies(deck: dict[str, Any], manifest: dict[str, Any], config: Config) -> list[str]:
    errors: list[str] = []
    kong = config.kong
    tag = api_tag(config, manifest["api_id"])
    required = set(kong.get("required_plugins", []))
    forbidden = set(kong.get("forbidden_plugins", []))
    auth_name = kong.get("auth_plugin", "openid-connect")

    services = deck.get("services") or []
    if len(services) != 1:
        errors.append(f"expected exactly one service per API, found {len(services)}")
        return errors
    svc = services[0]
    if tag not in svc.get("tags", []):
        errors.append(f"service is missing the API tag {tag}")
    if not str(svc.get("url", "")).startswith("${{ env "):
        errors.append("service url must come from an environment value, not be hard-coded")

    svc_plugins = {p["name"] for p in svc.get("plugins", [])}
    expected_ops = {(op["method"], kong_path(op["full_path"])): op for op in manifest["operations"]}
    seen_ops = set()

    for route in svc.get("routes", []):
        rname = route.get("name")
        if tag not in route.get("tags", []):
            errors.append(f"route {rname}: missing API tag")
        if route.get("protocols") != ["https"]:
            errors.append(f"route {rname}: must be https only")
        route_plugins = {p["name"]: p for p in route.get("plugins", [])}
        all_plugins = svc_plugins | set(route_plugins)
        for bad in forbidden & all_plugins:
            errors.append(f"route {rname}: forbidden plugin {bad}")
        for method in route.get("methods", []):
            for path in route.get("paths", []):
                key = (method, path)
                seen_ops.add(key)
                op = expected_ops.get(key)
                if op is None:
                    errors.append(f"route {rname}: {method} {path} is not in the approved spec")
                    continue
                if op.get("public"):
                    continue
                missing = (required - all_plugins)
                if missing:
                    errors.append(f"route {rname}: missing required plugins {sorted(missing)}")
                auth = route_plugins.get(auth_name)
                if not auth:
                    errors.append(f"route {rname}: not PruPass-protected ({auth_name} missing)")
                    continue
                if auth_name == "jwt":
                    errors += _check_oss_auth(rname, route_plugins, op)
                if auth_name == "openid-connect":
                    got = set(" ".join(auth["config"].get("scopes_required", [])).split())
                    want = set(op["scopes"])
                    if got != want:
                        errors.append(f"route {rname}: scopes {sorted(got)} do not match spec {sorted(want)}")
                    if auth["config"].get("verify_signature") is not True:
                        errors.append(f"route {rname}: JWT signature verification must be on")

    for key in set(expected_ops) - seen_ops:
        errors.append(f"spec operation {key[0]} {key[1]} has no Kong route")
    return errors


def _check_oss_auth(rname: str, route_plugins: dict[str, Any], op: dict[str, Any]) -> list[str]:
    """Kong OSS: jwt (signature by kid, exp) plus spec2proxy-claims (iss, aud, roles)."""
    from .deck_gen import CLAIMS_PLUGIN

    errors = []
    jwt_cfg = route_plugins["jwt"].get("config", {})
    if jwt_cfg.get("key_claim_name") != "kid":
        errors.append(f"route {rname}: jwt must look keys up by kid (synced from the issuer JWKS)")
    if "exp" not in (jwt_cfg.get("claims_to_verify") or []):
        errors.append(f"route {rname}: jwt must verify exp")
    if jwt_cfg.get("uri_param_names") or jwt_cfg.get("cookie_names"):
        errors.append(f"route {rname}: tokens must only be read from the Authorization header")
    claims = route_plugins.get(CLAIMS_PLUGIN)
    if not claims:
        return errors + [f"route {rname}: {CLAIMS_PLUGIN} missing (no issuer/audience/role check)"]
    ccfg = claims.get("config", {})
    if not ccfg.get("allowed_issuers"):
        errors.append(f"route {rname}: {CLAIMS_PLUGIN} has no allowed issuer")
    got, want = set(ccfg.get("required_roles") or []), set(op["scopes"])
    if got != want:
        errors.append(f"route {rname}: scopes {sorted(got)} do not match spec {sorted(want)}")
    return errors
