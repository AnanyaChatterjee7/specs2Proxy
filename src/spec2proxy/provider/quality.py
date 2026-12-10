"""Quality gates on the provider PR: build, tests, Sonar, security scans."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass
class GateResult:
    name: str
    passed: bool
    output: str


class QualityGates(Protocol):
    def run(self, api_id: str, pr: dict[str, Any]) -> list[GateResult]: ...


class CommandGates:
    """Runs each configured gate command in a checkout of the provider PR branch."""

    def __init__(self, gates: list[dict[str, str]], checkout_dir: str | Path, timeout: int = 3600):
        self.gates, self.checkout_dir, self.timeout = gates, Path(checkout_dir), timeout

    def run(self, api_id, pr):
        results = []
        for g in self.gates:
            proc = subprocess.run(g["command"], shell=True, cwd=self.checkout_dir / api_id,
                                  capture_output=True, text=True, timeout=self.timeout)
            results.append(GateResult(g["name"], proc.returncode == 0, (proc.stdout + proc.stderr)[-20000:]))
            if proc.returncode != 0:
                break  # later gates are meaningless on a broken build
        return results


class GitHubChecksGates:
    """Alternative: the provider repo's own CI runs the gates on the PR; this reads the result.
    Placeholder until the CI system is confirmed."""

    def run(self, api_id, pr):
        raise NotImplementedError("wire this to the provider repo's PR checks once the CI system is confirmed")


class DryRunGates:
    def __init__(self, gates: list[dict[str, str]]):
        self.gates = gates

    def run(self, api_id, pr):
        return [GateResult(g["name"], True, "dry run") for g in self.gates]
