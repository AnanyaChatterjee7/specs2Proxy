"""Commits generated config to the gateway repo (the single source of truth)."""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(path.resolve()), threading.Lock())


class GatewayRepo:
    def __init__(self, path: str | Path, branch: str = "main", remote: str | None = None):
        self.path = Path(path)
        self.branch = branch
        self.remote = remote  # e.g. https://github.com/your-org/kong-gateway-config.git (push in CI/ECS)

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.path), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def ensure(self) -> None:
        if self.remote and not (self.path / ".git").exists():
            subprocess.run(["git", "clone", "-q", "-b", self.branch, self.remote, str(self.path)], check=True)
            self._git("config", "user.email", "spec2proxy@localhost")
            self._git("config", "user.name", "Spec2Proxy")
            return
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            subprocess.run(["git", "init", "-q", "-b", self.branch, str(self.path)], check=True)
            self._git("config", "user.email", "spec2proxy@localhost")
            self._git("config", "user.name", "Spec2Proxy")

    def commit_api(self, api_id: str, deck_yaml: str, message: str) -> dict[str, str]:
        """Writes kong/<api_id>/kong.yaml and commits. Returns path and commit sha.

        In CI, push this branch and let the repo's own checks run; here we only commit.
        """
        with _lock_for(self.path):
            return self._commit(api_id, deck_yaml, message)

    def _commit(self, api_id: str, deck_yaml: str, message: str) -> dict[str, str]:
        self.ensure()
        rel = Path("kong") / api_id / "kong.yaml"
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(deck_yaml)
        if self.remote:
            self._git("pull", "-q", "--rebase", "origin", self.branch)
            target.write_text(deck_yaml)
        self._git("add", str(rel))
        status = self._git("status", "--porcelain", "--", str(rel))
        if status:
            self._git("commit", "-q", "-m", message)
            if self.remote:
                self._git("push", "-q", "origin", f"HEAD:{self.branch}")
        sha = self._git("rev-parse", "HEAD")
        return {"path": str(target), "commit": sha, "changed": bool(status)}
