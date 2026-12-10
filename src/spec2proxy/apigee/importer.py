"""Apigee -> OAS: produces the draft spec the COE reviews in Phase 0.

  1. Existing spec first: if API hub / the spec store has one, use it and check it
     against the proxy bundle (drift report). Nothing is reverse-engineered.
  2. Otherwise reverse-engineer from the exported proxy bundle (to_oas.build_draft).
  3. Infer request/response schemas from trace samples when there are any.
  4. Ask Claude to fill text gaps (summaries, descriptions, scope descriptions) to COE
     rules. Claude only changes text fields; every change is recorded as a guess.
  5. Run the existing spec checks on the draft and write the spec plus a review report.
     After the COE signs it off, the spec goes into the normal batch pipeline.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..config import Config
from ..spec.checks import Finding, run_all_checks
from ..spec.loader import iter_operations
from .bundle import parse_bundle
from .mgmt import ApigeeSource
from .to_oas import DraftOptions, Guess, build_draft, compare_with_bundle


@dataclass
class ImportResult:
    proxy: str
    api_id: str
    source: str                       # apigee-bundle | <where the existing spec came from>
    spec: dict[str, Any]
    guesses: list[dict[str, Any]] = field(default_factory=list)
    drift: list[dict[str, str]] = field(default_factory=list)
    unmapped_flows: list[dict[str, Any]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    claude_notes: list[str] = field(default_factory=list)


def draft_options(config: Config, **overrides: Any) -> DraftOptions:
    a = config.raw.get("apigee", {}) or {}
    names = config.prupass.get("security_scheme_names", ["prupass"])
    opts = DraftOptions(public_base_url=a.get("public_base_url", "https://api.example.com"),
                        token_url=a.get("prupass_token_url", "https://prupass.example.com/oauth2/token"),
                        scheme_name=names[0] if names else "prupass")
    for k, v in overrides.items():
        if v is not None:
            setattr(opts, k, v)
    return opts


def apply_enrichment(spec: dict[str, Any], suggestions: dict[str, Any]) -> tuple[list[Guess], list[str]]:
    """Applies Claude's text suggestions. Only summary/description, scope and schema
    descriptions are accepted; anything structural in the reply is ignored."""
    guesses: list[Guess] = []
    ops = {op.key: op for op in iter_operations(spec)}
    for key, s in (suggestions.get("operations") or {}).items():
        op = ops.get(key)
        if op is None or not isinstance(s, dict):
            continue
        for fld in ("summary", "description"):
            val = s.get(fld)
            if isinstance(val, str) and val.strip() and len(val) <= 2000:
                op.op[fld] = val.strip()
                guesses.append(Guess(key, fld, val.strip(), "written by Claude from the Apigee flow and policies", "claude"))
    schemes = (spec.get("components") or {}).get("securitySchemes") or {}
    for scheme in schemes.values():
        scopes = (((scheme.get("flows") or {}).get("clientCredentials") or {}).get("scopes")) or {}
        for name, desc in (suggestions.get("scopes") or {}).items():
            if name in scopes and isinstance(desc, str) and desc.strip():
                scopes[name] = desc.strip()
                guesses.append(Guess(f"scope {name}", "description", desc.strip(), "written by Claude", "claude"))
    schemas = (spec.get("components") or {}).get("schemas") or {}
    for name, desc in (suggestions.get("schemas") or {}).items():
        if name in schemas and isinstance(desc, str) and desc.strip():
            schemas[name]["description"] = desc.strip()
            guesses.append(Guess(f"components.schemas.{name}", "description", desc.strip(), "written by Claude", "claude"))
    notes = [n for n in (suggestions.get("notes") or []) if isinstance(n, str)]
    return guesses, notes


def import_proxy(proxy: str, source: ApigeeSource, config: Config, claude: Any | None = None,
                 samples: list[dict[str, Any]] | None = None, revision: str | None = None,
                 options: DraftOptions | None = None, prefer_existing: bool = True) -> ImportResult:
    bundle_src, rev = source.export_bundle(proxy, revision)
    bundle = parse_bundle(bundle_src)
    opts = options or draft_options(config)

    existing = source.find_existing_spec(proxy) if prefer_existing else None
    if existing:
        spec, where = existing
        spec = copy.deepcopy(spec)
        drift = compare_with_bundle(spec, bundle)
        spec["x-spec2proxy-draft"] = {"status": "existing-spec-for-coe-review", "source": where,
                                      "apigee_proxy": bundle.name, "apigee_revision": rev, "drift": drift}
        api_id = str((spec.get("info") or {}).get("x-api-id") or proxy)
        result = ImportResult(proxy=proxy, api_id=api_id, source=where, spec=spec, drift=drift)
    else:
        samples = samples if samples is not None else source.trace_samples(proxy)
        draft = build_draft(bundle, samples, opts)
        draft.spec["x-apigee"]["revision"] = rev
        result = ImportResult(proxy=proxy, api_id=draft.spec["info"]["x-api-id"], source="apigee-bundle",
                              spec=draft.spec, guesses=[x.to_dict() for x in draft.guesses],
                              unmapped_flows=draft.unmapped_flows)
        if claude is not None and hasattr(claude, "enrich_draft_spec"):
            suggestions = claude.enrich_draft_spec(draft.spec, result.guesses) or {}
            extra, notes = apply_enrichment(draft.spec, suggestions)
            result.guesses += [x.to_dict() for x in extra]
            result.claude_notes = notes
            draft.spec["x-spec2proxy-draft"]["guesses"] = result.guesses
            if notes:
                draft.spec["x-spec2proxy-draft"]["claude_notes"] = notes

    result.findings = run_all_checks(result.spec, config)
    return result


class _NoAliasDumper(yaml.SafeDumper):
    """Writes repeated values in full instead of YAML anchors, so reviewers see plain YAML."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def to_yaml(spec: dict[str, Any]) -> str:
    return yaml.dump(spec, Dumper=_NoAliasDumper, sort_keys=False, width=120, allow_unicode=True)


def write_outputs(result: ImportResult, out_dir: str | Path) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    spec_path = out / f"{result.api_id}.yaml"
    spec_path.write_text(to_yaml(result.spec), encoding="utf-8")
    report_path = out / f"{result.api_id}.review.md"
    report_path.write_text(review_report(result), encoding="utf-8")
    return spec_path, report_path


def review_report(r: ImportResult) -> str:
    errors = [f for f in r.findings if f.severity == "error"]
    warns = [f for f in r.findings if f.severity != "error"]
    lines = [f"# COE review: {r.api_id} (from Apigee proxy {r.proxy})", "",
             f"Source: **{r.source}**. Status: draft for COE review. Spec checks: "
             f"{len(errors)} error(s), {len(warns)} warning(s).", ""]
    if r.drift:
        lines += ["## Existing spec vs the live proxy", ""] + [f"- {d['detail']}" for d in r.drift] + [""]
    if r.findings:
        lines += ["## Spec check findings", ""]
        lines += [f"- **{f.severity}** {f.rule} `{f.location}`: {f.message}" for f in r.findings] + [""]
    if r.unmapped_flows:
        lines += ["## Apigee flows that need a person", ""]
        lines += [f"- `{u['flow']}`: {u['reason']} (condition: `{u['condition']}`)" for u in r.unmapped_flows] + [""]
    if r.guesses:
        lines += ["## What was guessed (confirm or correct each)", "",
                  "| Where | Field | Value | Why | Source |", "|---|---|---|---|---|"]
        for gs in r.guesses:
            val = str(gs["value"]).replace("|", "\\|")
            if len(val) > 80:
                val = val[:77] + "..."
            lines.append(f"| `{gs['location']}` | {gs['field']} | {val} | {gs['reason'].replace('|', '/')} | {gs['source']} |")
        lines.append("")
    policies = []
    for op in iter_operations(r.spec):
        for p in op.op.get("x-apigee-policies", []):
            plugin = (p.get("kong") or {}).get("plugin", "manual")
            policies.append(f"| `{op.key}` | {p['name']} ({p['type']}) | {plugin} | {p.get('note', '')} |")
    if policies:
        lines += ["## Apigee policies and their Kong mapping", "",
                  "| Operation | Policy | Kong | Note |", "|---|---|---|---|"] + sorted(set(policies)) + [""]
    if r.claude_notes:
        lines += ["## Notes from Claude", ""] + [f"- {n}" for n in r.claude_notes] + [""]
    lines += ["## Next step", "",
              "After the COE signs off, remove `x-spec2proxy-draft`, set `x-api-owner`, and add the spec to a batch "
              "(`spec2proxy batch run`)."]
    return "\n".join(lines) + "\n"
