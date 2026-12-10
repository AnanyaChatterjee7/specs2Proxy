"""Runs the headless Claude agent that writes provider business logic and opens a PR.

Production: `GitHubActionsAgent` dispatches the provider repo's `provider-agent.yml`
workflow with the brief. That workflow checks out the repo, regenerates DTOs/interfaces,
runs Claude Code headless, then opens a PR. The pipeline polls until the run finishes.

Local/tests: `DryRunAgent` records the brief and returns a fake PR.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, Protocol


class ProviderAgent(Protocol):
    def run(self, api_id: str, brief: str, attempt: int) -> dict[str, Any]:
        """Returns {"status": "success"|"failure", "pr_url": str|None, "log": str}."""


class DryRunAgent:
    def __init__(self, work_dir: str | Path = ".work/agent"):
        self.work_dir = Path(work_dir)

    def run(self, api_id: str, brief: str, attempt: int) -> dict[str, Any]:
        d = self.work_dir / api_id
        d.mkdir(parents=True, exist_ok=True)
        (d / f"brief-attempt{attempt}.md").write_text(brief)
        return {"status": "success", "pr_url": f"dry-run://provider/{api_id}/pull/{attempt}",
                "log": f"dry run: brief written to {d}"}


class GitHubActionsAgent:
    """Dispatches a workflow_dispatch run and waits for it. Needs GITHUB_TOKEN."""

    API = "https://api.github.com"

    def __init__(self, repo: str, workflow: str, ref: str = "main", token: str | None = None,
                 poll_seconds: int = 30, timeout_seconds: int = 3 * 3600):
        self.repo, self.workflow, self.ref = repo, workflow, ref
        self.token = token or os.environ["GITHUB_TOKEN"]
        self.poll_seconds, self.timeout_seconds = poll_seconds, timeout_seconds

    def _req(self, method: str, path: str, body: dict | None = None) -> Any:
        req = urllib.request.Request(
            self.API + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else None

    def run(self, api_id: str, brief: str, attempt: int) -> dict[str, Any]:
        run_key = f"spec2proxy-{api_id}-{attempt}-{int(time.time())}"
        self._req("POST", f"/repos/{self.repo}/actions/workflows/{self.workflow}/dispatches",
                  {"ref": self.ref, "inputs": {"api_id": api_id, "brief": brief[:50000], "run_key": run_key}})
        deadline = time.time() + self.timeout_seconds
        run = None
        while time.time() < deadline:
            time.sleep(self.poll_seconds)
            runs = self._req("GET", f"/repos/{self.repo}/actions/workflows/{self.workflow}/runs?event=workflow_dispatch&per_page=20")
            run = next((r for r in runs.get("workflow_runs", []) if run_key in (r.get("display_title") or "")), None)
            if run and run.get("status") == "completed":
                break
        if not run or run.get("status") != "completed":
            return {"status": "failure", "pr_url": None, "log": "agent workflow timed out"}
        prs = self._req("GET", f"/repos/{self.repo}/pulls?state=open&head={self.repo.split('/')[0]}:spec2proxy/{api_id}")
        pr_url = prs[0]["html_url"] if prs else None
        ok = run.get("conclusion") == "success" and pr_url is not None
        return {"status": "success" if ok else "failure", "pr_url": pr_url,
                "log": f"workflow run {run.get('html_url')} concluded {run.get('conclusion')}"}
