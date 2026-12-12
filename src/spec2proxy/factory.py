"""Wires the services for a mode.

dry-run: everything external is simulated (no Kong, GitHub, AWS or Claude needed).
         Spec checks, manifest, decK generation, policy gates, gateway repo commits,
         code generation, contract checks, state and evidence are all real.
live:    decK against Kong/Konnect, GitHub Actions agent, command quality gates,
         gateway smoke via PruPass tokens, AWS Secrets Manager.
aws:     like live, but state in DynamoDB (used by the Lambda handlers).
aws-pilot: AWS orchestration for a dev account before the integrations exist: state in
         DynamoDB and secrets in Secrets Manager, but the provider agent, quality gates,
         Kong deploys and smoke tests are the dry-run stand-ins.
kong-live: real gateway, simulated provider. DEV/QA/STAGE deploys run real `deck gateway sync`
         against Kong (with the JWKS sync on Kong OSS) and the smoke tests call the real
         gateway with real PruPass tokens (401 / 403 / spec-valid 2xx). The provider track
         (CI agent, quality gates) and the prod traffic flag stay simulated. Used with
         config/spec2proxy.kong-oss-local.yaml and infra/kong-local.
aws-kong: kong-live on AWS. State in DynamoDB; each Fargate task brings its own throwaway
         Kong OSS gateways (dev, qa, stage, prod) as sidecars and runs real deck syncs and
         smoke tests against them (config/spec2proxy.aws-kong.yaml, deploy/kong_sandbox.py).
         The provider track, quality gates and traffic flag stay simulated.
"""
from __future__ import annotations

import os
from pathlib import Path

from .auth.token_helper import TokenHelper
from .claude.client import get_claude
from .config import Config, load_config
from .deploy.deployer import DeckDeployer, DryRunDeployer, DryRunSmoke, GatewaySmoke
from .deploy.release import InMemoryFlags
from .gateway.repo import GatewayRepo
from .orchestrator.pipeline import Services
from .provider.agent import DryRunAgent, GitHubActionsAgent
from .provider.quality import CommandGates, DryRunGates
from .secrets import AwsSecrets, EnvSecrets
from .state.store import DynamoStore, SQLiteStore


def build_services(mode: str = "dry-run", config: Config | None = None, work_dir: str | Path = ".work") -> Services:
    cfg = config or load_config()
    work = Path(work_dir)
    repo = GatewayRepo(os.environ.get("SPEC2PROXY_GATEWAY_REPO") or cfg.gateway_repo.get("path", work / "gateway-repo"),
                       cfg.gateway_repo.get("branch", "main"),
                       remote=None if mode in ("dry-run", "kong-live", "aws-pilot", "aws-kong") else cfg.gateway_repo.get("remote"))
    claude = get_claude(cfg.claude)

    if mode == "dry-run":
        return Services(config=cfg, store=SQLiteStore(work / "state.db"), claude=claude,
                        agent=DryRunAgent(work / "agent"), gates=DryRunGates(cfg.provider.get("quality_gates", [])),
                        deployer=DryRunDeployer(cfg), smoke=DryRunSmoke(), flags=InMemoryFlags(),
                        gateway_repo=repo, work_dir=work, release_soak_seconds=0)

    if mode == "kong-live":
        secrets = AwsSecrets(cfg.raw.get("aws", {}).get("region")) \
            if os.environ.get("SPEC2PROXY_SECRETS") == "aws" else EnvSecrets()
        tokens = TokenHelper(cfg, secrets)
        gateway_url = os.environ.get("SPEC2PROXY_GATEWAY_URL", "https://api.{env}.example.com")
        return Services(config=cfg, store=SQLiteStore(work / "state.db"), claude=claude,
                        agent=DryRunAgent(work / "agent"), gates=DryRunGates(cfg.provider.get("quality_gates", [])),
                        deployer=DeckDeployer(cfg, work), smoke=GatewaySmoke(cfg, tokens, gateway_url),
                        flags=InMemoryFlags(), gateway_repo=repo, work_dir=work, release_soak_seconds=0)

    # In AWS (Lambda, Fargate) the runtime's region wins over the config placeholder.
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or cfg.raw.get("aws", {}).get("region")
    if mode == "aws-kong":
        tokens = TokenHelper(cfg, EnvSecrets())   # the sandbox's mock-issuer test clients
        return Services(config=cfg, store=DynamoStore(cfg.raw["aws"]["state_table"], cfg.raw["aws"]["audit_table"], region),
                        claude=claude, agent=DryRunAgent(work / "agent"),
                        gates=DryRunGates(cfg.provider.get("quality_gates", [])), deployer=DeckDeployer(cfg, work),
                        smoke=GatewaySmoke(cfg, tokens, "https://localhost"), flags=InMemoryFlags(),
                        gateway_repo=repo, work_dir=work, release_soak_seconds=0)
    if mode == "aws-pilot":
        return Services(config=cfg, store=DynamoStore(cfg.raw["aws"]["state_table"], cfg.raw["aws"]["audit_table"], region),
                        claude=claude, agent=DryRunAgent(work / "agent"),
                        gates=DryRunGates(cfg.provider.get("quality_gates", [])), deployer=DryRunDeployer(cfg),
                        smoke=DryRunSmoke(), flags=InMemoryFlags(), gateway_repo=repo, work_dir=work,
                        release_soak_seconds=0)
    secrets = AwsSecrets(region) if mode == "aws" or os.environ.get("SPEC2PROXY_SECRETS") == "aws" else EnvSecrets()
    store = (DynamoStore(cfg.raw["aws"]["state_table"], cfg.raw["aws"]["audit_table"], region)
             if mode == "aws" else SQLiteStore(work / "state.db"))
    tokens = TokenHelper(cfg, secrets)
    gateway_url = os.environ.get("SPEC2PROXY_GATEWAY_URL", "https://api.{env}.example.com")  # PLACEHOLDER
    return Services(
        config=cfg, store=store, claude=claude,
        agent=GitHubActionsAgent(cfg.provider["repo"], cfg.provider.get("agent_workflow", "provider-agent.yml")),
        gates=CommandGates(cfg.provider.get("quality_gates", []), work / "provider-checkouts"),
        deployer=DeckDeployer(cfg, work), smoke=GatewaySmoke(cfg, tokens, gateway_url),
        flags=InMemoryFlags(),  # PLACEHOLDER: replace with the real traffic-split provider
        gateway_repo=repo, work_dir=work)

