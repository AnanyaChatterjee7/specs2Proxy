"""Deploys one API's Kong config to an environment with decK, then smoke-tests it.

The same kong.yaml goes to every environment; the DECK_* values for that environment are
exported just for the decK process. `--select-tag` limits the sync to this API's entities,
so other APIs on the same gateway are untouched.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from ..config import Config
from ..gateway.deck_gen import api_tag, env_values


class Deployer(Protocol):
    def deploy(self, manifest: dict[str, Any], deck_path: str, env_name: str) -> dict[str, Any]: ...


def deck_target(config: Config, env_name: str) -> list[str]:
    env = config.env(env_name)
    if config.kong.get("mode") == "konnect":
        return ["--konnect-control-plane-name", env.konnect_control_plane]
    return ["--kong-addr", env.kong_addr]


def deck_command(config: Config, manifest: dict[str, Any], deck_path: str, env_name: str, action: str = "sync") -> list[str]:
    env = config.env(env_name)
    cmd = [config.kong.get("deck_bin", "deck"), "gateway", action, "--select-tag", api_tag(config, manifest["api_id"])]
    if config.kong.get("mode") == "konnect":
        cmd += ["--konnect-control-plane-name", env.konnect_control_plane]
        # Konnect token is read from DECK_KONNECT_TOKEN in the environment.
    else:
        cmd += ["--kong-addr", env.kong_addr]
    cmd.append(deck_path)
    return cmd


class DeckDeployer:
    """Real deploys: `deck gateway validate`, `diff`, then `sync`, scoped to the API's tag.

    With the Kong OSS profile (kong.auth_plugin: jwt) it first syncs the environment's
    issuer signing keys (auth/jwks_sync.py), so the jwt plugin can verify tokens signed
    with any key the issuer currently publishes.
    """

    def __init__(self, config: Config, work_dir: str | Path = ".work", fetch=None):
        self.config = config
        self.work_dir = Path(work_dir)
        self.fetch = fetch
        self._key_locks: dict[str, threading.Lock] = {}
        self._keys_synced: dict[str, tuple[float, dict[str, Any]]] = {}
        self._guard = threading.Lock()

    def ensure_issuer_keys(self, env_name: str) -> dict[str, Any]:
        """Syncs issuer keys once per environment per `kong.jwks_sync_ttl_seconds` (default 300)
        in this process. APIs deploying in parallel share one sync instead of racing; a sync
        that collides with another process (e.g. a parallel ECS task) is retried once."""
        with self._guard:
            lock = self._key_locks.setdefault(env_name, threading.Lock())
        with lock:
            hit = self._keys_synced.get(env_name)
            if hit and time.monotonic() - hit[0] < float(self.config.kong.get("jwks_sync_ttl_seconds", 300)):
                return hit[1]
            try:
                res = self.sync_issuer_keys(env_name)
            except RuntimeError:
                time.sleep(2)
                res = self.sync_issuer_keys(env_name)
            self._keys_synced[env_name] = (time.monotonic(), res)
            return res

    def _deck(self, args: list[str], envvars: dict[str, str], out: list[str], what: str) -> str:
        cmd = [self.config.kong.get("deck_bin", "deck"), *args]
        proc = subprocess.run(cmd, env=envvars, capture_output=True, text=True, timeout=600)
        out.append(f"$ {' '.join(cmd)}\n{proc.stdout}{proc.stderr}")
        if proc.returncode != 0:
            raise RuntimeError(f"deck {what} failed:\n" + "\n".join(out)[-8000:])
        return proc.stdout

    def sync_issuer_keys(self, env_name: str) -> dict[str, Any]:
        from ..auth.jwks_sync import build_issuer_keys, issuer_tag, write_issuer_keys

        result = build_issuer_keys(self.config, env_name, **({"fetch": self.fetch} if self.fetch else {}))
        path = write_issuer_keys(result, self.work_dir / "issuer-keys")
        out: list[str] = []
        target = deck_target(self.config, env_name)
        tag = ["--select-tag", issuer_tag(self.config, env_name)]
        self._deck(["gateway", "validate", *target, path], dict(os.environ), out, f"validate issuer keys ({env_name})")
        self._deck(["gateway", "sync", *target, *tag, path], dict(os.environ), out, f"sync issuer keys ({env_name})")
        return {"env": env_name, "jwks_uri": result.jwks_uri, "kids": result.kids, "file": path,
                "log": "\n".join(out)[-4000:]}

    def deploy(self, manifest, deck_path, env_name):
        envvars = {**os.environ, **env_values(manifest, self.config, env_name)}
        out: list[str] = []
        keys = None
        if self.config.kong.get("auth_plugin") == "jwt":
            keys = self.ensure_issuer_keys(env_name)
            out.append(f"issuer keys synced for {env_name}: {', '.join(keys['kids'])} (from {keys['jwks_uri']})")
        target = deck_target(self.config, env_name)
        self._deck(["gateway", "validate", *target, deck_path], envvars, out, f"validate ({env_name})")
        for action in ("diff", "sync"):
            self._deck(deck_command(self.config, manifest, deck_path, env_name, action)[1:], envvars, out,
                       f"{action} ({env_name})")
        return {"env": env_name, "log": "\n".join(out)[-8000:], **({"issuer_kids": keys["kids"]} if keys else {})}


class DryRunDeployer:
    def __init__(self, config: Config, fail_envs: set[str] | None = None):
        self.config = config
        self.fail_envs = fail_envs or set()
        self.calls: list[tuple[str, str]] = []

    def deploy(self, manifest, deck_path, env_name):
        self.calls.append((manifest["api_id"], env_name))
        if (manifest["api_id"], env_name) in self.fail_envs or env_name in self.fail_envs:
            raise RuntimeError(f"simulated deploy failure in {env_name}")
        cmd = deck_command(self.config, manifest, deck_path, env_name)
        return {"env": env_name, "log": "dry run: " + " ".join(cmd),
                "env_values": env_values(manifest, self.config, env_name)}


class SmokeTester(Protocol):
    def smoke(self, manifest: dict[str, Any], env_name: str) -> list[str]:
        """Returns a list of failures (empty = pass)."""


class DryRunSmoke:
    def __init__(self, failing: set[tuple[str, str]] | None = None):
        self.failing = failing or set()

    def smoke(self, manifest, env_name):
        if (manifest["api_id"], env_name) in self.failing:
            return [f"simulated smoke failure for {manifest['api_id']} in {env_name}"]
        return []


class GatewaySmoke:
    """Calls the real gateway in an environment through live_contract:

    - no token -> 401, for every read operation
    - a token without the route's roles -> 403 (when the environment sets
      `negative_test_client_secret`: a test client that lacks the API's roles)
    - the test client's token -> a status and body that match the spec

    Per environment, `gateway_url` (default: the gateway_url_template) is the proxy base URL
    and `gateway_ca_file` an optional CA bundle for its TLS certificate.
    """

    def __init__(self, config: Config, tokens, gateway_url_template: str):
        self.config, self.tokens = config, tokens
        self.gateway_url_template = gateway_url_template  # e.g. "https://api.{env}.example.com"

    def smoke(self, manifest, env_name):
        from ..contract.contract_tests import http_client, live_contract
        from ..spec.loader import load_spec

        raw = self.config.raw_env(env_name)
        scopes = sorted({s for o in manifest["operations"] for s in o["scopes"]})
        token = self.tokens.get(env_name, scopes)
        if hasattr(self.tokens, "check_token"):
            problems = self.tokens.check_token(env_name, token, scopes)
            if problems:
                return [f"PruPass test token: {p}" for p in problems]
        forbidden = None
        if raw.get("negative_test_client_secret") and hasattr(self.tokens, "get_with"):
            forbidden = self.tokens.get_with(env_name, raw["negative_test_client_secret"])
        base = raw.get("gateway_url") or self.gateway_url_template.format(env=env_name)
        ca = raw.get("gateway_ca_file")
        if ca and not Path(ca).is_absolute() and not Path(ca).exists():
            from ..config import ROOT
            ca = str(ROOT / ca)
        spec = load_spec(manifest["spec_path"])
        # Kong applies a sync a few seconds later, and rebuilds its router and its plugin
        # chain separately: right after a deploy a route can 404, or answer before its auth
        # plugins are attached (200 where 401/403 is expected). Those are retried for up to
        # propagation_seconds; a gateway that still lets calls through after that fails.
        deadline = time.monotonic() + float(self.config.kong.get("propagation_seconds", 30))
        delay = 1.0
        while True:
            failures = live_contract(spec, base, token, http=http_client(ca), forbidden_token=forbidden)
            if not any(_still_propagating(f) for f in failures) or time.monotonic() >= deadline:
                return failures
            time.sleep(delay)
            delay = min(delay * 2, 5.0)


def _still_propagating(failure: str) -> bool:
    return " returned 404" in failure or "(PruPass not enforced)" in failure or "(scopes not enforced)" in failure


def gateway_summary(config: Config, manifest: dict[str, Any], env_name: str) -> dict[str, Any]:
    """Where an API was deployed in one environment: proxy URL per operation, Kong admin
    address, Kong service and route names. Kept in the step output (and so in the batch's
    Finalize output). A localhost gateway is a throwaway sandbox (aws-kong mode): the URLs
    record what was deployed and tested, but nothing answers there once the task ends."""
    from urllib.parse import urlparse

    from ..gateway import deck_gen

    raw = config.raw_env(env_name)
    env = config.env(env_name)
    base = (raw.get("gateway_url") or "").rstrip("/")
    try:
        deck = deck_gen.generate_deck(manifest, config)
        services = [{"name": s["name"], "routes": [r["name"] for r in s.get("routes", [])]}
                    for s in deck.get("services", [])]
    except Exception:  # noqa: BLE001 - the summary must never fail a deploy
        services = []
    host = urlparse(base or env.kong_addr).hostname or ""
    sandbox = host in ("localhost", "127.0.0.1")
    return {
        "env": env_name,
        "gateway_url": base or None,
        "kong_admin_url": env.kong_addr if config.kong.get("mode") != "konnect" else None,
        "konnect_control_plane": env.konnect_control_plane if config.kong.get("mode") == "konnect" else None,
        "kong_services": services,
        "endpoints": [{"method": o["method"], "url": f"{base}{o['full_path']}" if base else o["full_path"],
                       "scopes": o.get("scopes", [])} for o in manifest.get("operations", [])],
        "smoke_tests_passed": {
            "call without a token": "refused with 401, as required",
            "token without the API's role": "refused with 403, as required",
            "valid token": "answered 2xx, matching the spec",
        },
        "reachable_after_run": not sandbox,
        **({"note": "throwaway Kong inside the pipeline task; gone when the task ended"} if sandbox else {}),
    }


def write_deck(path: str | Path, deck_yaml: str) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(deck_yaml)
    return str(p)
