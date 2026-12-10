"""Evidence pack: what the API Owner reads before the one prod approval."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..models import ApiRun, ApiStatus, Batch


def api_evidence(run: ApiRun) -> dict[str, Any]:
    o = run.outputs
    manifest = o.get("change_manifest", {})
    return {
        "api_id": run.api_id,
        "status": run.status.value,
        "version": manifest.get("version"),
        "api_owner": manifest.get("api_owner"),
        "operations": len(manifest.get("operations", [])),
        "added": manifest.get("added", []),
        "removed": manifest.get("removed", []),
        "scope_changes": manifest.get("scope_changes", []),
        "public_routes": [op["key"] for op in manifest.get("operations", []) if op.get("public")],
        "spec_warnings": o.get("spec_checks", {}).get("warnings", []),
        "gateway_commit": o.get("gateway_track", {}).get("commit"),
        "provider_pr": o.get("provider_track", {}).get("pr_url"),
        "fix_attempts": o.get("provider_track", {}).get("fix_attempts", 0),
        "quality_gates": o.get("provider_track", {}).get("gates", []),
        "contract_tests": o.get("contract_tests", {}),
        "deploys": {env: o.get(f"deploy_{env}", {}).get("smoke", "not run") for env in ("dev", "qa", "stage")},
        "failed_step": run.failed_step,
        "error": run.error,
    }


def write_batch_evidence(batch: Batch, runs: list[ApiRun], audit: list[dict[str, Any]], summary_fn,
                         out_dir: str | Path) -> tuple[str, dict[str, Any]]:
    evidence = {
        "batch_id": batch.batch_id,
        "apis": [api_evidence(r) for r in runs],
        "counts": {s.value: sum(1 for r in runs if r.status == s) for s in ApiStatus if any(r.status == s for r in runs)},
    }
    summary = summary_fn(evidence)
    evidence["summary"] = summary
    out = Path(out_dir) / batch.batch_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "evidence.json").write_text(json.dumps(evidence, indent=2, default=str))
    (out / "audit.json").write_text(json.dumps(audit, indent=2, default=str))

    ready = [a for a in evidence["apis"] if a["status"] == ApiStatus.READY_FOR_APPROVAL.value]
    excluded = [a for a in evidence["apis"] if a["status"] != ApiStatus.READY_FOR_APPROVAL.value]
    md = [f"# Evidence pack: batch {batch.batch_id}", "", summary, "",
          "## Ready for prod", "", "| API | Version | Ops | Scope changes | Provider PR | Fix retries | Stage smoke |",
          "|---|---|---|---|---|---|---|"]
    for a in ready:
        md.append(f"| {a['api_id']} | {a['version']} | {a['operations']} | {len(a['scope_changes'])} | "
                  f"{a['provider_pr'] or '-'} | {a['fix_attempts']} | {a['deploys']['stage']} |")
    if excluded:
        md += ["", "## Excluded from this approval", "", "| API | Status | Failed step | Reason |", "|---|---|---|---|"]
        for a in excluded:
            reason = (a["error"] or "").splitlines()[0][:160] if a["error"] else "-"
            md.append(f"| {a['api_id']} | {a['status']} | {a['failed_step'] or '-'} | {reason} |")
    path = out / "EVIDENCE.md"
    path.write_text("\n".join(md) + "\n")
    return str(path), evidence
