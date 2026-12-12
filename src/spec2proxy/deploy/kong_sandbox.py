"""The throwaway Kong OSS sandbox used by `--mode aws-kong` on AWS.

Every Fargate task of that mode carries its own gateways as sidecar containers (see
KongStepTask in infra/template.yaml): Postgres plus Kong 3.9 OSS for dev, qa, stage and prod,
all on the task's localhost, the same ports as infra/kong-local. They start with the task
and disappear with it, so nothing runs (or costs) between batches.

This module starts the two in-process helpers the gateways need, the mock Entra issuer
(:8765) and the spec-shaped upstream stand-in (:8780), then waits until every gateway's
Admin API answers. Deploys and smoke tests then run for real against those gateways.
"""
from __future__ import annotations

import time
import urllib.request
from pathlib import Path
from typing import Any

from ..config import ROOT, Config
from ..spec.loader import load_spec


def _wait(url: str, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:  # noqa: S310 - fixed localhost URLs
                if r.status < 500:
                    return
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(1)
    raise RuntimeError(f"{what} did not answer at {url} within {timeout:.0f}s: {last}")


def start(cfg: Config, specs: dict[str, str], work_dir: str | Path, envs: list[str] | None = None,
          timeout: float = 180, issuer_host: str = "127.0.0.1") -> dict[str, Any]:
    """Starts the mock issuer and the upstream stand-in for `specs` ({api_id: spec path or
    s3 uri}), then waits for the Kong Admin API of each environment in `envs`.
    issuer_host 0.0.0.0 lets a caller outside the task fetch tokens (demo-gateway only)."""
    import yaml

    from ..auth.mock_entra import MockEntraIssuer, MockEntraSettings
    from ..auth.mock_entra import serve as serve_entra
    from .mock_upstream import load_routes
    from .mock_upstream import serve as serve_upstream

    work = Path(work_dir) / "kong-sandbox"
    (work / "specs").mkdir(parents=True, exist_ok=True)

    block = cfg.prupass.get("issuers", {}).get("entra-mock") or {}
    clients_path = Path(block.get("clients_file") or "config/mock_entra_clients.yaml")
    if not clients_path.is_absolute():
        clients_path = ROOT / clients_path
    clients = (yaml.safe_load(clients_path.read_text()) or {}).get("clients", {}) if clients_path.exists() else {}
    issuer = MockEntraIssuer(MockEntraSettings.from_issuer_config(block, clients), key_file=work / "issuer-key.pem")
    servers = [serve_entra(issuer, issuer_host, 8765, background=True)]

    # The upstream stand-in names each API after its file, so the file is <api_id>.yaml.
    for api_id, spec in specs.items():
        (work / "specs" / f"{api_id}.yaml").write_text(yaml.safe_dump(load_spec(spec), sort_keys=False))
    servers.append(serve_upstream(load_routes([work / "specs"]), "127.0.0.1", 8780, background=True))

    _wait("http://127.0.0.1:8765/health", 20, "mock Entra issuer")
    wanted = envs or [e.name for e in cfg.environments]
    for env in cfg.environments:
        if env.name in wanted:
            _wait(env.kong_addr.rstrip("/") + "/status", timeout, f"Kong {env.name}")
    return {"servers": servers, "envs": wanted}
