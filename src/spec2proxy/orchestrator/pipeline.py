"""Per-API pipeline: spec checks -> manifest -> (gateway || provider) -> contract -> DEV/QA/STAGE -> evidence.

Each step is idempotent and recorded in the state DB. A failed step leaves every earlier
step marked done, so a retry resumes from the failed step ("failed steps retry from that
step; nothing skips to prod"). The same step functions back the Step Functions Lambda
handler, so local runs and AWS runs share one implementation.
"""
from __future__ import annotations

import json
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..claude.client import ClaudeJobs
from ..config import Config
from ..contract.contract_tests import static_contract
from ..deploy.deployer import Deployer, SmokeTester, gateway_summary, write_deck
from ..deploy.release import FlagProvider
from ..evidence.pack import api_evidence
from ..gateway import deck_gen
from ..gateway.policy_gates import check_policies
from ..gateway.repo import GatewayRepo
from ..models import (PARALLEL_TRACKS, PRE_APPROVAL_STEPS, ApiRun, ApiStatus, SpecRejected, Step,
                      StepError)
from ..provider import codegen
from ..provider.agent import ProviderAgent
from ..provider.quality import QualityGates
from ..spec.checks import has_errors, run_all_checks
from ..spec.loader import load_spec
from ..spec.manifest import build_manifest
from ..state.store import StateStore


@dataclass
class Services:
    config: Config
    store: StateStore
    claude: ClaudeJobs
    agent: ProviderAgent
    gates: QualityGates
    deployer: Deployer
    smoke: SmokeTester
    flags: FlagProvider
    gateway_repo: GatewayRepo
    work_dir: Path = field(default_factory=lambda: Path(".work"))
    release_soak_seconds: float | None = None   # override config (0 for local/dry runs)


class ApiPipeline:
    def __init__(self, svc: Services):
        self.svc = svc
        self.cfg = svc.config

    # ------------------------------------------------------------------ helpers
    def _dir(self, run: ApiRun) -> Path:
        d = self.svc.work_dir / "runs" / run.batch_id / run.api_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _spec(self, run: ApiRun) -> dict[str, Any]:
        return load_spec(run.spec_path)

    def _baseline(self, run: ApiRun) -> dict[str, Any] | None:
        return load_spec(run.baseline_spec_path) if run.baseline_spec_path else None

    def _audit(self, run: ApiRun, event: str, detail: dict | None = None) -> None:
        self.svc.store.audit(run.batch_id, run.api_id, event, detail)

    # ------------------------------------------------------------------ steps
    def spec_checks(self, run: ApiRun) -> dict[str, Any]:
        spec, baseline = self._spec(run), self._baseline(run)
        findings = run_all_checks(spec, self.cfg, baseline)
        fd = [f.to_dict() for f in findings]
        (self._dir(run) / "spec_findings.json").write_text(json.dumps(fd, indent=2))
        if has_errors(findings):
            explanation = self.svc.claude.explain_spec_failures(
                run.api_id, fd, yaml.safe_dump(spec, sort_keys=False)[:20000])
            (self._dir(run) / "SPEC_FEEDBACK.md").write_text(explanation)
            raise SpecRejected("spec checks failed; feedback sent to the spec author", details={
                "findings": fd, "explanation": explanation})
        return {"errors": 0, "warnings": [f for f in fd if f["severity"] == "warning"]}

    def change_manifest(self, run: ApiRun) -> dict[str, Any]:
        manifest = build_manifest(self._spec(run), self.cfg, self._baseline(run), api_id=run.api_id)
        manifest["spec_path"] = run.spec_path
        (self._dir(run) / "manifest.json").write_text(json.dumps(manifest, indent=2))
        return manifest

    def gateway_track(self, run: ApiRun) -> dict[str, Any]:
        manifest = run.outputs[Step.CHANGE_MANIFEST.value]
        deck = deck_gen.generate_deck(manifest, self.cfg)
        violations = check_policies(deck, manifest, self.cfg)
        if violations:
            raise StepError("policy gates failed: " + "; ".join(violations[:10]), details=violations)
        text = deck_gen.to_yaml(deck)
        deck_path = write_deck(self._dir(run) / "kong.yaml", text)
        commit = self.svc.gateway_repo.commit_api(
            run.api_id, text, f"spec2proxy: {run.api_id} {manifest.get('version')} (batch {run.batch_id})")
        # deck_yaml is kept in the state DB so later steps on other machines (ECS tasks) have it.
        return {"deck_path": deck_path, "deck_yaml": text, "commit": commit["commit"],
                "repo_path": commit["path"], "policy_gates": "passed"}

    def _deck_file(self, run: ApiRun) -> str:
        out = run.outputs[Step.GATEWAY_TRACK.value]
        p = Path(out.get("deck_path", ""))
        if not p.exists():
            p = Path(write_deck(self._dir(run) / "kong.yaml", out["deck_yaml"]))
        return str(p)

    def provider_track(self, run: ApiRun) -> dict[str, Any]:
        manifest = run.outputs[Step.CHANGE_MANIFEST.value]
        spec = self._spec(run)
        generated = codegen.generate(spec, manifest, self.cfg.provider.get("base_package", "com.example.api"),
                                     self._dir(run) / "provider")
        gen_summary = {k: generated[k] for k in ("operations", "interface_path", "package")}
        if not manifest.get("provider_change_needed"):
            return {"skipped": True, "reason": "no provider change in manifest", "generated": gen_summary,
                    "fix_attempts": 0, "gates": []}

        max_fix = int(self.cfg.batch.get("max_fix_retries", 2))
        brief = self.svc.claude.provider_change_brief(manifest, generated)
        attempt, fixes = 1, 0
        while True:
            result = self.svc.agent.run(run.api_id, brief, attempt)
            self._audit(run, "provider_agent_run", {"attempt": attempt, "status": result["status"], "pr": result.get("pr_url")})
            failure_step, failure_log, gate_results = None, "", []
            if result["status"] != "success":
                failure_step, failure_log = "provider_agent", result.get("log", "")
            else:
                gate_results = self.svc.gates.run(run.api_id, result)
                failed = [g for g in gate_results if not g.passed]
                if failed:
                    failure_step, failure_log = f"quality_gate:{failed[0].name}", failed[0].output
            if failure_step is None:
                return {"pr_url": result.get("pr_url"), "fix_attempts": fixes, "generated": gen_summary,
                        "gates": [{"name": g.name, "passed": g.passed} for g in gate_results]}
            if fixes >= max_fix:
                raise StepError(f"{failure_step} still failing after {fixes} fix attempt(s)",
                                details={"log": failure_log[-4000:], "pr_url": result.get("pr_url")})
            fixes += 1
            attempt += 1
            self._audit(run, "claude_fix_requested", {"failed": failure_step, "fix_attempt": fixes})
            brief = self.svc.claude.fix_failure_brief(manifest, failure_step, failure_log, fixes)

    def contract_tests(self, run: ApiRun) -> dict[str, Any]:
        manifest = run.outputs[Step.CHANGE_MANIFEST.value]
        deck = yaml.safe_load(run.outputs[Step.GATEWAY_TRACK.value]["deck_yaml"])
        generated = run.outputs[Step.PROVIDER_TRACK.value]["generated"]
        errors = static_contract(manifest, deck, generated)
        if errors:
            raise StepError("contract tests failed: " + "; ".join(errors[:10]), details=errors)
        return {"static": "passed", "operations": len(manifest["operations"])}

    def _deploy(self, run: ApiRun, env: str) -> dict[str, Any]:
        manifest = run.outputs[Step.CHANGE_MANIFEST.value]
        deck_path = self._deck_file(run)
        result = self.svc.deployer.deploy(manifest, deck_path, env)
        failures = self.svc.smoke.smoke(manifest, env)
        if failures:
            raise StepError(f"{env} smoke tests failed: " + "; ".join(failures[:5]), details=failures)
        return {"env": env, "smoke": "passed", "log": result.get("log", "")[-2000:],
                "gateway": gateway_summary(self.cfg, manifest, env)}

    def deploy_dev(self, run):
        return self._deploy(run, "dev")

    def deploy_qa(self, run):
        return self._deploy(run, "qa")

    def deploy_stage(self, run):
        return self._deploy(run, "stage")

    def evidence_pack(self, run: ApiRun) -> dict[str, Any]:
        ev = api_evidence(run)
        p = self._dir(run) / "evidence.json"
        p.write_text(json.dumps(ev, indent=2, default=str))
        return {"path": str(p)}

    # ------------------------------------------------------------------ driver
    def execute_step(self, run: ApiRun, step: Step) -> None:
        """Run one step and persist the result. Raises StepError on failure (state already saved)."""
        fn = getattr(self, step.value)
        run.attempts[step.value] = run.attempts.get(step.value, 0) + 1
        self._audit(run, "step_started", {"step": step.value, "attempt": run.attempts[step.value]})
        try:
            out = fn(run)
        except SpecRejected as e:
            run.status, run.failed_step, run.error = ApiStatus.SPEC_REJECTED, step.value, str(e)
            run.outputs[step.value] = e.details
            self.svc.store.put_api(run)
            self._audit(run, "spec_rejected", {"step": step.value})
            raise
        except Exception as e:  # noqa: BLE001 - every failure is recorded, never propagated to the batch
            err = e if isinstance(e, StepError) else StepError(f"{type(e).__name__}: {e}", details=traceback.format_exc()[-4000:])
            run.status, run.failed_step, run.error = ApiStatus.FAILED, step.value, str(err)
            run.outputs[step.value] = {"error": str(err), "details": err.details}
            self.svc.store.put_api(run)
            self._audit(run, "step_failed", {"step": step.value, "error": str(err)})
            raise err from e
        run.mark_done(step, out)
        self.svc.store.put_api(run)
        self._audit(run, "step_succeeded", {"step": step.value})

    def run_to_approval(self, run: ApiRun) -> ApiRun:
        """Runs every pre-approval step not yet done. Never raises."""
        run.status, run.failed_step, run.error = ApiStatus.RUNNING, None, None
        self.svc.store.put_api(run)
        steps = [s for s in PRE_APPROVAL_STEPS if not run.is_done(s)]
        try:
            i = 0
            while i < len(steps):
                step = steps[i]
                if step in PARALLEL_TRACKS:
                    tracks = [s for s in PARALLEL_TRACKS if s in steps]
                    self._run_parallel(run, tracks)
                    i += len(tracks)
                    continue
                self.execute_step(run, step)
                i += 1
        except StepError:
            return run
        run.status = ApiStatus.READY_FOR_APPROVAL
        self.svc.store.put_api(run)
        self._audit(run, "ready_for_approval")
        return run

    def _run_parallel(self, run: ApiRun, tracks: list[Step]) -> None:
        """Gateway and provider tracks run side by side; both must pass."""
        if len(tracks) == 1:
            self.execute_step(run, tracks[0])
            return
        # Each track gets its own copy of the run so outputs don't race; merge afterwards.
        errors: dict[Step, StepError] = {}

        def go(step: Step) -> tuple[Step, Any]:
            local = ApiRun.from_dict(run.to_dict())
            fn = getattr(self, step.value)
            local.attempts[step.value] = local.attempts.get(step.value, 0) + 1
            self._audit(run, "step_started", {"step": step.value, "attempt": local.attempts[step.value]})
            try:
                return step, ("ok", fn(local))
            except Exception as e:  # noqa: BLE001
                err = e if isinstance(e, StepError) else StepError(f"{type(e).__name__}: {e}",
                                                                   details=traceback.format_exc()[-4000:])
                return step, ("err", err)

        with ThreadPoolExecutor(max_workers=len(tracks)) as pool:
            results = list(pool.map(go, tracks))
        for step, (kind, val) in results:
            run.attempts[step.value] = run.attempts.get(step.value, 0) + 1
            if kind == "ok":
                run.mark_done(step, val)
                self._audit(run, "step_succeeded", {"step": step.value})
            else:
                errors[step] = val
                run.outputs[step.value] = {"error": str(val), "details": val.details}
                self._audit(run, "step_failed", {"step": step.value, "error": str(val)})
        if errors:
            first = next(s for s in tracks if s in errors)
            run.status, run.failed_step = ApiStatus.FAILED, first.value
            run.error = " | ".join(f"{s.value}: {e}" for s, e in errors.items())
            self.svc.store.put_api(run)
            raise errors[first]
        self.svc.store.put_api(run)
