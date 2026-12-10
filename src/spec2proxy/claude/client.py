"""The four focused jobs Claude does for the state machine (slide 9):

1. explain_spec_failures  - plain-language explanation sent back to the spec author
2. provider_change_brief  - the task brief for the headless Claude agent in CI (writes code, opens PR)
3. fix_failure_brief      - the brief for a fix attempt after a failed gate (max 2 retries)
4. evidence_summary       - one-page summary for the API Owner's prod sign-off

Phase 0 (Apigee -> OAS, before a batch): enrich_draft_spec fills text gaps in a draft spec
reverse-engineered from an Apigee proxy (summaries, descriptions), never its structure.

Jobs 1 and 4 call the Messages API directly. Jobs 2 and 3 produce the prompt the CI
agent runs with (Claude Code headless in GitHub Actions), because that agent needs the
provider repo checked out, a shell and the build tools.

Without an API key (local runs, tests) every job returns a deterministic offline text
so the pipeline still runs end to end.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Protocol

from ..config import ROOT

PROMPTS = ROOT / "prompts"


def _prompt(name: str) -> str:
    return (PROMPTS / f"{name}.md").read_text()


class ClaudeJobs(Protocol):
    def explain_spec_failures(self, api_id: str, findings: list[dict[str, Any]], spec_excerpt: str) -> str: ...
    def provider_change_brief(self, manifest: dict[str, Any], generated: dict[str, Any]) -> str: ...
    def fix_failure_brief(self, manifest: dict[str, Any], step: str, failure: str, attempt: int) -> str: ...
    def evidence_summary(self, evidence: dict[str, Any]) -> str: ...
    def enrich_draft_spec(self, draft: dict[str, Any], guesses: list[dict[str, Any]]) -> dict[str, Any]: ...


class OfflineClaude:
    """Deterministic stand-in used when no Anthropic credentials are configured."""

    def explain_spec_failures(self, api_id, findings, spec_excerpt):
        errs = [f for f in findings if f["severity"] == "error"]
        lines = [f"Spec for {api_id} needs {len(errs)} fix(es) before migration can start:"]
        lines += [f"- [{f['rule']}] {f['location']}: {f['message']}" for f in errs]
        return "\n".join(lines)

    def provider_change_brief(self, manifest, generated):
        return _render_brief(manifest, generated)

    def fix_failure_brief(self, manifest, step, failure, attempt):
        return (f"Fix attempt {attempt} for {manifest['api_id']} after {step} failed.\n\n"
                f"Failure output:\n```\n{failure[-6000:]}\n```\n\n"
                "Make the smallest change that makes this gate pass. Do not weaken tests, "
                "skip checks or change the generated interfaces.")

    def evidence_summary(self, evidence):
        apis = evidence.get("apis", [])
        ok = [a for a in apis if a.get("status") == "ready_for_approval"]
        return (f"Batch {evidence.get('batch_id')}: {len(ok)} of {len(apis)} APIs passed every gate "
                f"through STAGE and are ready for prod approval. Failed APIs are excluded and listed separately.")

    def enrich_draft_spec(self, draft, guesses):
        # Offline: no text is invented. The draft keeps its derived summaries and the
        # COE fills the rest.
        return {"notes": ["Claude enrichment skipped (offline): summaries are derived from method and path."]}


class AnthropicClaude:
    """Calls Claude via the official Anthropic SDK (`pip install spec2proxy[claude]`)."""

    def __init__(self, model: str = "claude-opus-5-5", effort: str = "high", max_tokens: int = 16000):
        import anthropic  # imported lazily so the package works without it

        self.client = anthropic.Anthropic()
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens

    def _ask(self, system: str, user: str) -> str:
        # Server-side refusal fallback is on: if the model declines, the API re-runs on a
        # fallback model inside the same call. A remaining refusal is reported, not hidden.
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request; route to a human reviewer")
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    def explain_spec_failures(self, api_id, findings, spec_excerpt):
        user = (f"API: {api_id}\n\nFindings (JSON):\n{json.dumps(findings, indent=2)}\n\n"
                f"Relevant spec excerpt:\n```yaml\n{spec_excerpt[:20000]}\n```")
        return self._ask(_prompt("explain_spec_failures"), user)

    def provider_change_brief(self, manifest, generated):
        # The brief is assembled from a template so it is reviewable and repeatable;
        # Claude's judgment is applied by the CI agent that executes it.
        return _render_brief(manifest, generated)

    def fix_failure_brief(self, manifest, step, failure, attempt):
        user = (f"API: {manifest['api_id']}\nFailed step: {step}\nAttempt: {attempt}\n\n"
                f"Change manifest:\n{json.dumps(manifest, indent=2)[:20000]}\n\n"
                f"Failure output (tail):\n```\n{failure[-20000:]}\n```")
        return self._ask(_prompt("fix_failure"), user)

    def evidence_summary(self, evidence):
        return self._ask(_prompt("evidence_summary"), json.dumps(evidence, indent=2, default=str)[:200000])

    def enrich_draft_spec(self, draft, guesses):
        user = (f"Draft spec (JSON):\n{json.dumps(draft, indent=2, default=str)[:150000]}\n\n"
                f"Guessed values (JSON):\n{json.dumps(guesses, indent=2, default=str)[:30000]}")
        text = self._ask(_prompt("enrich_draft_spec"), user)
        start, end = text.find("{"), text.rfind("}")
        try:
            return json.loads(text[start:end + 1]) if start >= 0 else {}
        except json.JSONDecodeError:
            return {"notes": ["Claude's enrichment reply was not valid JSON; nothing applied."]}


def _render_brief(manifest: dict[str, Any], generated: dict[str, Any]) -> str:
    template = _prompt("provider_change")
    ops = "\n".join(f"- {o['method']} {o['full_path']} ({o['operation_id']}, {o['change']}, scopes: {', '.join(o['scopes']) or 'public'})"
                    for o in manifest["operations"])
    return (template
            .replace("{{API_ID}}", manifest["api_id"])
            .replace("{{VERSION}}", str(manifest.get("version")))
            .replace("{{OPERATIONS}}", ops)
            .replace("{{GENERATED_FILES}}", "\n".join(f"- {p}" for p in generated.get("files", [])))
            .replace("{{INTERFACE}}", generated.get("interface", "")))


def get_claude(config_claude: dict[str, Any] | None = None) -> ClaudeJobs:
    cfg = config_claude or {}
    # A secret still holding its placeholder (as created by infra/template.yaml) counts as unset.
    has_creds = any(os.environ.get(k) and os.environ.get(k) != "REPLACE_ME"
                    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"))
    if has_creds and os.environ.get("SPEC2PROXY_OFFLINE") != "1":
        try:
            return AnthropicClaude(cfg.get("model", "claude-opus-5-5"), cfg.get("effort", "high"),
                                   int(cfg.get("max_tokens", 16000)))
        except ImportError:
            pass
    return OfflineClaude()
