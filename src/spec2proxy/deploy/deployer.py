"""Deploys one API's Kong config to an environment with decK, then smoke-tests it.

The same kong.yaml goes to every environment; the DECK_* values for that environment are
exported just for the decK process. `--select-tag` limits the sync to this API's entities,
so other APIs on the same gateway are untouched.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Protocol

from ..config import Config
from ..gateway.deck_gen import api_tag, env_values


class Deployer(Protocol):
    def deploy(self, manifest: dict[str, Any], deck_path: str, env_name: str) -> dict[str, Any]: ...


def deck_command(config: Config, manifest: dict[str, Any], deck_path: str, env_name: str, action: str = "sync") -> list[str]:
    env = config.env(env_name)
    cmd = ["deck", "gateway", action, "--select-tag", api_tag(config, manifest["api_id"])]
    if config.kong.get("mode") == "konnect":
        cmd += ["--konnect-control-plane-name", env.konnect_control_plane]
        # Konnect token is read from DECK_KONNECT_TOKEN in the environment.
    else:
        cmd += ["--kong-addr", env.kong_addr]
    cmd.append(deck_path)
    return cmd


class DeckDeployer:
    def __init__(self, config: Config):
        self.config = config

    def deploy(self, manifest, deck_path, env_name):
        envvars = {**os.environ, **env_values(manifest, self.config, env_name)}
        out = []
        for action in ("validate", "diff", "sync"):
            cmd = deck_command(self.config, manifest, deck_path, env_name, action)
            if action == "validate":
                cmd = ["deck", "gateway", "validate", deck_path]
            proc = subprocess.run(cmd, env=envvars, capture_output=True, text=True, timeout=600)
            out.append(f"$ {' '.join(cmd)}\n{proc.stdout}{proc.stderr}")
            if proc.returncode != 0:
                raise RuntimeError(f"deck {action} failed for {env_name}:\n" + "\n".join(out)[-8000:])
        return {"env": env_name, "log": "\n".join(out)[-8000:]}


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
    """Calls the gateway in an environment using live_contract (PruPass token + no-token 401 check)."""

    def __init__(self, config: Config, tokens, gateway_url_template: str):
        self.config, self.tokens = config, tokens
        self.gateway_url_template = gateway_url_template  # e.g. "https://api.{env}.example.com"

    def smoke(self, manifest, env_name):
        from ..contract.contract_tests import live_contract
        from ..spec.loader import load_spec

        scopes = sorted({s for o in manifest["operations"] for s in o["scopes"]})
        token = self.tokens.get(env_name, scopes)
        if hasattr(self.tokens, "check_token"):
            problems = self.tokens.check_token(env_name, token, scopes)
            if problems:
                return [f"PruPass test token: {p}" for p in problems]
        return live_contract(load_spec(manifest["spec_path"]), self.gateway_url_template.format(env=env_name), token)


def write_deck(path: str | Path, deck_yaml: str) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(deck_yaml)
    return str(p)
