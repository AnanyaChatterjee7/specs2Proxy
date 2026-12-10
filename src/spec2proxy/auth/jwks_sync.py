"""JWKS sync for Kong OSS: writes an issuer's signing keys into Kong as jwt_secrets.

Kong OSS's `jwt` plugin can't fetch keys from a JWKS URL, so this job does it:

  discovery document -> jwks_uri -> every RS256 signing key -> one jwt_secret per key,
  keyed by `kid`, on one consumer per issuer -> `deck gateway sync --select-tag` for just
  those entities.

Run it before each deploy (the deployer does) and on a schedule (hourly is plenty: Entra
publishes a new key well before it starts signing with it, and keeps the old one listed while
tokens signed with it are still valid). Keys that leave the JWKS are removed from Kong on the
next sync. A sync that finds no usable key is refused, so a bad fetch can't lock every caller out.

The output is a normal decK file, so it can be reviewed and committed to the gateway repo like
any other config.
"""
from __future__ import annotations

import base64
import json
import re
import ssl
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

from ..config import Config
from .issuers import resolve_issuer

Fetch = Callable[[str], dict[str, Any]]


def _fetch_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "spec2proxy-jwks-sync"})
    with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
        return json.loads(r.read())


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwk_to_pem(jwk: dict[str, Any]) -> str:
    """RSA JWK (n, e) -> SubjectPublicKeyInfo PEM, the format Kong's rsa_public_key takes."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pub = rsa.RSAPublicNumbers(int.from_bytes(_unb64(jwk["e"]), "big"),
                               int.from_bytes(_unb64(jwk["n"]), "big")).public_key()
    return pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def usable_keys(jwks: dict[str, Any]) -> list[dict[str, Any]]:
    """RSA signing keys with a kid (what Entra and ForgeRock publish for RS256 tokens)."""
    out = []
    for k in jwks.get("keys", []):
        if k.get("kty") != "RSA" or not k.get("kid") or not k.get("n") or not k.get("e"):
            continue
        if k.get("use", "sig") != "sig" or k.get("alg", "RS256") != "RS256":
            continue
        out.append(k)
    return out


def issuer_tag(config: Config, env_name: str) -> str:
    return f"spec2proxy-issuer:{config.env(env_name).issuer}"


def consumer_name(config: Config, env_name: str) -> str:
    return "prupass-" + re.sub(r"[^a-z0-9-]+", "-", config.env(env_name).issuer.lower())


@dataclass
class JwksResult:
    env: str
    jwks_uri: str
    kids: list[str]
    deck: dict[str, Any]


def build_issuer_keys(config: Config, env_name: str, fetch: Fetch = _fetch_json) -> JwksResult:
    iss = resolve_issuer(config, env_name)
    if not iss.discovery:
        raise ValueError(f"{env_name}: issuer {config.env(env_name).issuer!r} has no discovery URL")
    disco = fetch(iss.discovery)
    jwks_uri = disco.get("jwks_uri")
    if not jwks_uri:
        raise ValueError(f"{env_name}: discovery document {iss.discovery} has no jwks_uri")
    keys = usable_keys(fetch(jwks_uri))
    if not keys:
        raise ValueError(f"{env_name}: no RS256 signing keys at {jwks_uri}; refusing to sync an empty key set")
    tag = issuer_tag(config, env_name)
    secrets = [{"key": k["kid"], "algorithm": "RS256", "rsa_public_key": jwk_to_pem(k),
                # unused for RS256 (only rsa_public_key is), set so decK diffs stay stable
                "secret": "rs256-" + k["kid"],
                "tags": [tag]}
               for k in sorted(keys, key=lambda k: k["kid"])]
    deck = {
        "_format_version": str(config.kong.get("deck_format_version", "3.0")),
        "_info": {"select_tags": [tag]},
        "consumers": [{"username": consumer_name(config, env_name), "tags": [tag], "jwt_secrets": secrets}],
    }
    return JwksResult(env=env_name, jwks_uri=jwks_uri, kids=[s["key"] for s in secrets], deck=deck)


def write_issuer_keys(result: JwksResult, out_dir: str | Path) -> str:
    p = Path(out_dir) / f"issuer-keys-{result.env}.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(result.deck, sort_keys=False, width=200))
    return str(p)
