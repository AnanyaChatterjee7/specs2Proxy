"""spec2proxy command line.

  spec2proxy check SPEC [--baseline OLD]          run spec checks only (what the spec PR runs)
  spec2proxy generate SPEC                        print the generated decK config
  spec2proxy batch run SPEC|DIR ... [--baseline-dir DIR] [--mode dry-run|live]
  spec2proxy batch status BATCH_ID
  spec2proxy batch retry BATCH_ID [--api API_ID] [--spec FIXED_SPEC]
  spec2proxy batch approve|reject BATCH_ID --by EMAIL [--comment TEXT]
  spec2proxy batch escalate BATCH_ID
  spec2proxy step --batch B --api A --step S      one step (used by the ECS task in Step Functions)
  spec2proxy release --batch B --api A            prod release for one approved API
  spec2proxy apigee import PROXY [--bundle ZIP|DIR] [--traces JSON] [--owner EMAIL] [--out DIR]
                                                  Phase 0: draft OAS from an Apigee proxy for COE review
  spec2proxy mock-entra [--issuer entra-mock] [--port 8765]   run the mock Entra issuer
  spec2proxy mock-entra --mint CLIENT_ID [--roles R ...]     print one signed mock token
  spec2proxy jwks-sync --env ENV [--write-only]   Kong OSS: issuer signing keys -> jwt_secrets (decK)
  spec2proxy mock-upstream SPEC|DIR ... [--port 8780]         spec-shaped upstream stand-in
  spec2proxy demo-gateway SPEC|DIR ... [--minutes 60]
                                                  aws-kong task only: deploy to the sandbox Kong,
                                                  keep it up for a hands-on demo, then exit
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .claude.client import get_claude
from .config import load_config
from .gateway import deck_gen
from .models import ApiStatus, Step, StepError
from .spec.checks import has_errors, run_all_checks
from .spec.loader import load_spec
from .spec.manifest import build_manifest


def _collect(paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            out += sorted(x for x in p.iterdir() if x.suffix in (".yaml", ".yml", ".json"))
        else:
            out.append(p)
    return out


def cmd_check(a) -> int:
    cfg = load_config(a.config)
    spec = load_spec(a.spec)
    base = load_spec(a.baseline) if a.baseline else None
    findings = run_all_checks(spec, cfg, base)
    for f in findings:
        print(f"{f.severity.upper():7} {f.rule:8} {f.location:40} {f.message}")
    if has_errors(findings):
        if a.explain:
            print("\n" + get_claude(cfg.claude).explain_spec_failures(
                Path(a.spec).stem, [f.to_dict() for f in findings], Path(a.spec).read_text()))
        return 1
    print("spec checks passed" + (f" with {len(findings)} warning(s)" if findings else ""))
    return 0


def cmd_generate(a) -> int:
    cfg = load_config(a.config)
    spec = load_spec(a.spec)
    print(deck_gen.to_yaml(deck_gen.generate_deck(build_manifest(spec, cfg), cfg)))
    return 0


def _runner(a):
    from .factory import build_services
    from .orchestrator.batch import BatchRunner

    return BatchRunner(build_services(a.mode, load_config(a.config), a.work_dir))


def cmd_batch(a) -> int:
    runner = _runner(a)
    if a.action == "run":
        items = []
        for spec in _collect(a.specs):
            base = Path(a.baseline_dir) / spec.name if a.baseline_dir else None
            items.append({"spec": str(spec), "baseline": str(base) if base and base.exists() else None})
        batches = runner.create_batches(items)
        for b in batches:
            runner.run(b.batch_id)
            print(json.dumps(runner.status(b.batch_id), indent=2))
        return 0
    if a.action == "status":
        print(json.dumps(runner.status(a.batch_id), indent=2))
    elif a.action == "retry":
        runner.retry(a.batch_id, a.api, a.spec)
        print(json.dumps(runner.status(a.batch_id), indent=2))
    elif a.action in ("approve", "reject"):
        runner.decide(a.batch_id, a.by, a.action == "approve", a.comment or "")
        print(json.dumps(runner.status(a.batch_id), indent=2))
    elif a.action == "escalate":
        print(json.dumps(runner.escalate_expired(a.batch_id), indent=2, default=str))
    return 0


def cmd_step(a) -> int:
    runner = _runner(a)
    run = runner.svc.store.get_api(a.batch, a.api)
    step = Step(a.step)
    if run.is_done(step):
        print(json.dumps({"step": step.value, "skipped": "already done"}))
        return 0
    if step in (Step.GATEWAY_TRACK, Step.PROVIDER_TRACK, Step.CONTRACT_TESTS) and run.status != ApiStatus.RUNNING:
        run.status = ApiStatus.RUNNING
    try:
        runner.pipeline.execute_step(run, step)
    except StepError as e:
        print(json.dumps({"step": step.value, "ok": False, "error": str(e)}))
        return 2
    if step == Step.EVIDENCE_PACK:
        run.status = ApiStatus.READY_FOR_APPROVAL
        runner.svc.store.put_api(run)
    print(json.dumps({"step": step.value, "ok": True}))
    return 0


def cmd_run_api(a) -> int:
    """Every pre-approval step not yet done, in one process (one Fargate task per API).
    Exit 0 = ready for approval, 2 = failed or rejected (details in the state DB)."""
    runner = _runner(a)
    run = runner.svc.store.get_api(a.batch, a.api)
    _start_kong_sandbox(a, runner, {run.api_id: run.spec_path}, ["dev", "qa", "stage"])
    run = runner.pipeline.run_to_approval(run)
    print(json.dumps({"api_id": run.api_id, "status": run.status.value, "failed_step": run.failed_step,
                      "error": (run.error or "")[:500] or None}))
    return 0 if run.status == ApiStatus.READY_FOR_APPROVAL else 2


def _start_kong_sandbox(a, runner, specs: dict[str, str], envs: list[str]) -> None:
    """--mode aws-kong: the task's sidecar Kong gateways need the mock issuer and upstream."""
    if a.mode == "aws-kong":
        from .deploy import kong_sandbox

        kong_sandbox.start(runner.svc.config, specs, a.work_dir, envs)


def cmd_demo_gateway(a) -> int:
    """Inside a KongStepTask started by the demo-gateway workflow: runs the specs through the
    pipeline on the task's own Kong gateways (real deck syncs and smoke tests), prints
    DEMO READY, keeps the gateways up for --minutes so a person can call the dev gateway,
    then exits, which stops the task and every gateway in it."""
    import time

    from .deploy import kong_sandbox
    from .factory import build_services
    from .orchestrator.batch import BatchRunner
    from .spec.loader import api_id_of

    cfg = load_config(a.config)
    specs = {api_id_of(load_spec(str(s)), fallback=s.stem): str(s) for s in _collect(a.specs)}
    kong_sandbox.start(cfg, specs, a.work_dir, ["dev", "qa", "stage"], issuer_host="0.0.0.0")
    runner = BatchRunner(build_services("kong-live", cfg, a.work_dir))
    batch = runner.create_batch([{"spec": p} for p in specs.values()])
    runner.run(batch.batch_id)
    status = runner.status(batch.batch_id)
    print(json.dumps(status, indent=2, default=str), flush=True)
    if any(x["status"] != ApiStatus.READY_FOR_APPROVAL.value for x in status["apis"]):
        print("DEMO FAILED: an API did not pass its deploys and smoke tests", flush=True)
        return 2
    print(f"DEMO READY for {a.minutes} minutes", flush=True)
    time.sleep(a.minutes * 60)
    print("DEMO OVER: stopping the gateways", flush=True)
    return 0


def cmd_release(a) -> int:
    runner = _runner(a)
    r = runner.svc.store.get_api(a.batch, a.api)
    _start_kong_sandbox(a, runner, {r.api_id: r.spec_path}, ["prod"])
    run = runner.release_one(a.batch, a.api)
    print(json.dumps({"api_id": run.api_id, "status": run.status.value}))
    return 0 if run.status == ApiStatus.LIVE else 3


def cmd_apigee(a) -> int:
    from .apigee.importer import draft_options, import_proxy, write_outputs
    from .apigee.mgmt import BundleFileSource, get_source
    from .apigee.traces import load_samples

    cfg = load_config(a.config)
    settings = cfg.raw.get("apigee", {}) or {}
    source = BundleFileSource(a.bundle, a.spec) if a.bundle else get_source(settings, a.from_dir)
    samples = load_samples(a.traces) if a.traces else None
    opts = draft_options(cfg, api_owner=a.owner, backup_approver=a.backup_approver, api_id=a.api_id)
    claude = None if a.no_claude else get_claude(cfg.claude)
    result = import_proxy(a.proxy, source, cfg, claude=claude, samples=samples, revision=a.revision,
                          options=opts, prefer_existing=not a.ignore_existing)
    spec_path, report_path = write_outputs(result, a.out)
    errors = sum(1 for f in result.findings if f.severity == "error")
    print(f"{result.api_id}: draft from {result.source} -> {spec_path}")
    print(f"  review report: {report_path}")
    print(f"  {len(result.guesses)} guessed value(s), {len(result.unmapped_flows)} unmapped flow(s), "
          f"{len(result.drift)} drift item(s), spec checks: {errors} error(s)")
    return 0


def cmd_mock_entra(a) -> int:
    import yaml

    from .auth.mock_entra import MockEntraIssuer, MockEntraSettings, serve
    from .config import ROOT

    cfg = load_config(a.config)
    block = cfg.prupass.get("issuers", {}).get(a.issuer)
    if not block or block.get("type") != "entra":
        raise ValueError(f"prupass.issuers.{a.issuer} is not an Entra issuer block")
    clients_path = Path(a.clients or block.get("clients_file") or "config/mock_entra_clients.yaml")
    if not clients_path.is_absolute() and not clients_path.exists():
        clients_path = ROOT / clients_path
    clients = (yaml.safe_load(clients_path.read_text()) or {}).get("clients", {}) if clients_path.exists() else {}
    issuer = MockEntraIssuer(MockEntraSettings.from_issuer_config(block, clients), key_file=a.key_file)
    if a.mint:
        roles = a.roles if a.roles is not None else (clients.get(a.mint, {}).get("roles") or [])
        print(issuer.mint(a.mint, roles))
        return 0
    print(f"mock Entra issuer for tenant {issuer.settings.tenant_id} on http://{a.host}:{a.port}")
    print(f"  discovery: http://{a.host}:{a.port}/{issuer.settings.tenant_id}/v2.0/.well-known/openid-configuration")
    print(f"  clients:   {', '.join(issuer.settings.clients) or '(none)'} from {clients_path}")
    serve(issuer, a.host, a.port, public_base_url=a.public_url, verbose=True)
    return 0


def cmd_jwks_sync(a) -> int:
    from .auth.jwks_sync import build_issuer_keys, write_issuer_keys
    from .deploy.deployer import DeckDeployer

    cfg = load_config(a.config)
    for env in a.env:
        if a.write_only:
            res = build_issuer_keys(cfg, env)
            print(f"{env}: {len(res.kids)} key(s) {', '.join(res.kids)} -> "
                  f"{write_issuer_keys(res, Path(a.work_dir) / 'issuer-keys')}")
            continue
        out = DeckDeployer(cfg, a.work_dir).sync_issuer_keys(env)
        print(f"{env}: synced {len(out['kids'])} key(s) {', '.join(out['kids'])} from {out['jwks_uri']}")
    return 0


def cmd_mock_upstream(a) -> int:
    from .deploy.mock_upstream import load_routes, serve

    routes = load_routes(a.specs)
    apis = sorted({r.api_id for r in routes})
    print(f"upstream stand-in on http://{a.host}:{a.port} for {', '.join(apis)} ({len(routes)} operations)")
    serve(routes, a.host, a.port, verbose=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="spec2proxy")
    p.add_argument("--config", default=None)
    p.add_argument("--work-dir", default=os.environ.get("SPEC2PROXY_WORK_DIR", ".work"))
    p.add_argument("--mode", default="dry-run", choices=["dry-run", "kong-live", "live", "aws", "aws-pilot", "aws-kong"],
                   help="kong-live: real Kong deploys + smoke tests, simulated provider track")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check")
    c.add_argument("spec")
    c.add_argument("--baseline")
    c.add_argument("--explain", action="store_true", help="ask Claude to explain failures")
    c.set_defaults(fn=cmd_check)

    g = sub.add_parser("generate")
    g.add_argument("spec")
    g.set_defaults(fn=cmd_generate)

    b = sub.add_parser("batch")
    bs = b.add_subparsers(dest="action", required=True)
    r = bs.add_parser("run")
    r.add_argument("specs", nargs="+")
    r.add_argument("--baseline-dir")
    for name in ("status", "escalate"):
        x = bs.add_parser(name)
        x.add_argument("batch_id")
    rt = bs.add_parser("retry")
    rt.add_argument("batch_id")
    rt.add_argument("--api")
    rt.add_argument("--spec")
    for name in ("approve", "reject"):
        x = bs.add_parser(name)
        x.add_argument("batch_id")
        x.add_argument("--by", required=True)
        x.add_argument("--comment")
    b.set_defaults(fn=cmd_batch)

    s = sub.add_parser("step")
    s.add_argument("--batch", required=True)
    s.add_argument("--api", required=True)
    s.add_argument("--step", required=True, choices=[x.value for x in Step])
    s.set_defaults(fn=cmd_step)

    ra = sub.add_parser("run-api", help="all pre-approval steps for one API (resumes after the last done step)")
    ra.add_argument("--batch", required=True)
    ra.add_argument("--api", required=True)
    ra.set_defaults(fn=cmd_run_api)

    rl = sub.add_parser("release")
    rl.add_argument("--batch", required=True)
    rl.add_argument("--api", required=True)
    rl.set_defaults(fn=cmd_release)

    ap = sub.add_parser("apigee", help="Phase 0: Apigee proxy -> draft OpenAPI spec")
    aps = ap.add_subparsers(dest="action", required=True)
    ai = aps.add_parser("import")
    ai.add_argument("proxy", help="Apigee proxy name")
    ai.add_argument("--bundle", help="exported proxy bundle (zip or unpacked folder)")
    ai.add_argument("--spec", help="with --bundle: an existing spec to check against the bundle")
    ai.add_argument("--from-dir", help="folder of bundles/specs/traces (local source)")
    ai.add_argument("--revision")
    ai.add_argument("--traces", help="JSON trace samples for schema inference")
    ai.add_argument("--owner", help="x-api-owner for the draft")
    ai.add_argument("--backup-approver")
    ai.add_argument("--api-id", help="override the derived x-api-id")
    ai.add_argument("--out", default="drafts", help="output folder for the draft spec and review report")
    ai.add_argument("--ignore-existing", action="store_true", help="reverse-engineer even if a spec exists")
    ai.add_argument("--no-claude", action="store_true", help="skip Claude enrichment")
    ap.set_defaults(fn=cmd_apigee)

    me = sub.add_parser("mock-entra", help="run a mock Microsoft Entra ID issuer (pilot/local only)")
    me.add_argument("--issuer", default="entra-mock", help="prupass.issuers block to mirror")
    me.add_argument("--host", default="127.0.0.1", help="bind address (0.0.0.0 to reach it from Kong in Docker)")
    me.add_argument("--port", type=int, default=8765)
    me.add_argument("--clients", help="YAML with test clients (default: the block's clients_file)")
    me.add_argument("--key-file", default=".work/mock-entra-key.pem",
                    help="signing key, created if missing, so keys survive restarts")
    me.add_argument("--public-url", help="base URL written into discovery (default: the Host header of each request)")
    me.add_argument("--mint", metavar="CLIENT_ID", help="print one signed token for this client and exit")
    me.add_argument("--roles", nargs="*", help="with --mint: app roles to put in the token")
    me.set_defaults(fn=cmd_mock_entra)

    js = sub.add_parser("jwks-sync", help="Kong OSS: write the issuer's signing keys into Kong (jwt_secrets)")
    js.add_argument("--env", action="append", required=True, help="environment (repeatable)")
    js.add_argument("--write-only", action="store_true", help="write the decK file, don't sync it")
    js.set_defaults(fn=cmd_jwks_sync)

    mu = sub.add_parser("mock-upstream", help="spec-shaped upstream stand-in behind Kong")
    mu.add_argument("specs", nargs="+")
    mu.add_argument("--host", default="127.0.0.1")
    mu.add_argument("--port", type=int, default=8780)
    mu.set_defaults(fn=cmd_mock_upstream)

    dg = sub.add_parser("demo-gateway", help="aws-kong task only: hands-on demo of the sandbox Kong")
    dg.add_argument("specs", nargs="+")
    dg.add_argument("--minutes", type=int, default=60)
    dg.set_defaults(fn=cmd_demo_gateway)

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except (PermissionError, KeyError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
