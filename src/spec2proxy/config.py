"""Loads config/spec2proxy.yaml into a typed-ish object."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# Repo root holding config/, rules/ and prompts/. Override with SPEC2PROXY_HOME when installed.
ROOT = Path(os.environ.get("SPEC2PROXY_HOME") or Path(__file__).resolve().parents[2])
DEFAULT_CONFIG = ROOT / "config" / "spec2proxy.yaml"
DEFAULT_RULES = ROOT / "rules" / "coe_rules.yaml"


@dataclass
class Environment:
    name: str
    kong_addr: str
    issuer: str
    upstream_url_template: str
    test_client_secret: str
    konnect_control_plane: str = ""


@dataclass
class Config:
    raw: dict[str, Any]
    environments: list[Environment] = field(default_factory=list)

    @property
    def batch(self) -> dict[str, Any]:
        return self.raw.get("batch", {})

    @property
    def kong(self) -> dict[str, Any]:
        return self.raw.get("kong", {})

    @property
    def prupass(self) -> dict[str, Any]:
        return self.raw.get("prupass", {})

    @property
    def provider(self) -> dict[str, Any]:
        return self.raw.get("provider", {})

    @property
    def approval(self) -> dict[str, Any]:
        return self.raw.get("approval", {})

    @property
    def release(self) -> dict[str, Any]:
        return self.raw.get("release", {})

    @property
    def claude(self) -> dict[str, Any]:
        return self.raw.get("claude", {})

    @property
    def gateway_repo(self) -> dict[str, Any]:
        return self.raw.get("gateway_repo", {})

    def raw_env(self, name: str) -> dict[str, Any]:
        for e in self.raw.get("environments", []):
            if e.get("name") == name:
                return e
        raise KeyError(f"unknown environment {name!r}")

    def env(self, name: str) -> Environment:
        for e in self.environments:
            if e.name == name:
                return e
        raise KeyError(f"unknown environment {name!r}")


def _merge(base: Any, over: Any) -> Any:
    """Deep-merges mappings; lists and scalars in `over` replace those in `base`."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = _merge(base.get(k), v) if k in base else v
        return out
    return over


def _read(p: Path, seen: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Reads a config file. `extends: other.yaml` (relative to this file) loads that file
    first and merges this one over it, so a profile only lists what it changes."""
    p = p.resolve()
    if p in seen:
        raise ValueError(f"config extends loop at {p}")
    raw = yaml.safe_load(p.read_text()) or {}
    parent = raw.pop("extends", None)
    if parent:
        return _merge(_read(p.parent / parent, seen + (p,)), raw)
    return raw


def load_config(path: str | os.PathLike | None = None) -> Config:
    p = Path(path or os.environ.get("SPEC2PROXY_CONFIG") or DEFAULT_CONFIG)
    raw = _read(p)
    envs = [
        Environment(
            name=e["name"],
            kong_addr=e.get("kong_addr", ""),
            issuer=e.get("issuer", "forgerock"),
            upstream_url_template=e.get("upstream_url_template", ""),
            test_client_secret=e.get("test_client_secret", ""),
            konnect_control_plane=e.get("konnect_control_plane", ""),
        )
        for e in raw.get("environments", [])
    ]
    return Config(raw=raw, environments=envs)


def load_coe_rules(path: str | os.PathLike | None = None) -> dict[str, dict[str, Any]]:
    p = Path(path or DEFAULT_RULES)
    data = yaml.safe_load(p.read_text()) or {}
    return {r["id"]: r for r in data.get("rules", [])}
