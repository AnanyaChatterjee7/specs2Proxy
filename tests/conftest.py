import os
from pathlib import Path

import pytest
import yaml

from spec2proxy.config import load_config
from spec2proxy.deploy.deployer import DryRunDeployer, DryRunSmoke
from spec2proxy.deploy.release import InMemoryFlags
from spec2proxy.gateway.repo import GatewayRepo
from spec2proxy.claude.client import OfflineClaude
from spec2proxy.orchestrator.batch import BatchRunner
from spec2proxy.orchestrator.pipeline import Services
from spec2proxy.provider.agent import DryRunAgent
from spec2proxy.provider.quality import DryRunGates
from spec2proxy.state.store import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
os.environ["SPEC2PROXY_OFFLINE"] = "1"


@pytest.fixture
def config():
    return load_config(ROOT / "config" / "spec2proxy.yaml")


@pytest.fixture
def orders_spec():
    return yaml.safe_load((SAMPLES / "specs" / "orders.yaml").read_text())


def make_spec(tmp_path: Path, api_id: str, owner: str = "owner@example.com") -> str:
    text = (SAMPLES / "specs" / "orders.yaml").read_text()
    spec = yaml.safe_load(text)
    spec["info"]["x-api-id"] = api_id
    spec["info"]["title"] = f"{api_id} API"
    spec["info"]["x-api-owner"] = owner
    spec["servers"][0]["url"] = f"https://api.example.com/{api_id}/v1"
    p = tmp_path / "specs" / f"{api_id}.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(spec, sort_keys=False))
    return str(p)


@pytest.fixture
def services_factory(tmp_path, config):
    def build(agent=None, gates=None, deployer=None, smoke=None):
        return Services(
            config=config,
            store=SQLiteStore(tmp_path / "state.db"),
            claude=OfflineClaude(),
            agent=agent or DryRunAgent(tmp_path / "agent"),
            gates=gates or DryRunGates(config.provider["quality_gates"]),
            deployer=deployer or DryRunDeployer(config),
            smoke=smoke or DryRunSmoke(),
            flags=InMemoryFlags(),
            gateway_repo=GatewayRepo(tmp_path / "gateway-repo"),
            work_dir=tmp_path / "work",
            release_soak_seconds=0,
        )
    return build


@pytest.fixture
def runner_factory(services_factory):
    def build(clock=None, **kw):
        svc = services_factory(**kw)
        return BatchRunner(svc, clock=clock) if clock else BatchRunner(svc)
    return build
