"""Apigee management API access: existing specs, proxy bundles and trace samples.

Two implementations, chosen by `apigee.source` in the config:

- LocalApigee (stand-in, used in tests and dry runs): reads from a folder holding
  <proxy>.zip or <proxy>/apiproxy/..., an optional <proxy>.spec.yaml|json (as if found in
  API hub or the spec store) and an optional <proxy>.traces.json.
- ApigeeManagementApi (live, not yet run against a real org): Apigee X/hybrid via
  https://apigee.googleapis.com/v1 and API hub via https://apihub.googleapis.com/v1, or
  Apigee Edge via https://api.enterprise.apigee.com/v1. The bearer token comes from a
  secret (`apigee.token_secret`) or the APIGEE_TOKEN env var (e.g. `gcloud auth print-access-token`).
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol

import yaml


class ApigeeSource(Protocol):
    def find_existing_spec(self, proxy: str) -> tuple[dict[str, Any], str] | None:
        """An existing OpenAPI spec for the proxy and where it came from, or None."""
    def export_bundle(self, proxy: str, revision: str | None = None) -> tuple[bytes | Path, str]:
        """The proxy bundle (zip bytes, or a local path) and the revision exported."""
    def trace_samples(self, proxy: str) -> list[dict[str, Any]]:
        """Request/response samples for schema inference (may be empty)."""


class LocalApigee:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def find_existing_spec(self, proxy):
        for ext in (".spec.yaml", ".spec.yml", ".spec.json"):
            p = self.folder / f"{proxy}{ext}"
            if p.exists():
                text = p.read_text()
                return (json.loads(text) if ext.endswith("json") else yaml.safe_load(text)), f"local:{p.name}"
        return None

    def export_bundle(self, proxy, revision=None):
        for p in (self.folder / f"{proxy}.zip", self.folder / proxy):
            if p.exists():
                return p, revision or "local"
        raise FileNotFoundError(f"no bundle for {proxy} in {self.folder} (expected {proxy}.zip or {proxy}/apiproxy)")

    def trace_samples(self, proxy):
        from .traces import load_samples

        p = self.folder / f"{proxy}.traces.json"
        return load_samples(p) if p.exists() else []


class BundleFileSource:
    """One bundle given on the command line, optionally with an existing spec to check."""

    def __init__(self, bundle: str | Path, spec: str | Path | None = None):
        self.bundle, self.spec = Path(bundle), spec

    def find_existing_spec(self, proxy):
        if not self.spec:
            return None
        from ..spec.loader import load_spec

        return load_spec(self.spec), f"file:{Path(self.spec).name}"

    def export_bundle(self, proxy, revision=None):
        return self.bundle, revision or "local"

    def trace_samples(self, proxy):
        return []


class ApigeeManagementApi:
    """Live client. PLACEHOLDER until it is pointed at a real org: endpoints follow the
    public Apigee X / API hub / Edge management APIs."""

    def __init__(self, settings: dict[str, Any], token: str | None = None):
        self.s = settings
        self.flavor = settings.get("flavor", "x")             # x | hybrid | edge
        self.org = settings["org"]
        self.token = token or os.environ.get("APIGEE_TOKEN", "")
        default = "https://api.enterprise.apigee.com/v1" if self.flavor == "edge" else "https://apigee.googleapis.com/v1"
        self.base = settings.get("management_url", default).rstrip("/")

    def _get(self, url: str, accept: str = "application/json") -> bytes:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}", "Accept": accept})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()

    def find_existing_spec(self, proxy):
        hub = self.s.get("api_hub") or {}
        if hub.get("project") and hub.get("location"):
            # API hub: apis/{api}/versions/-/specs, then specs/{id}:contents
            parent = f"https://apihub.googleapis.com/v1/projects/{hub['project']}/locations/{hub['location']}"
            api_id = hub.get("api_id_template", "{proxy}").format(proxy=proxy)
            try:
                specs = json.loads(self._get(f"{parent}/apis/{urllib.parse.quote(api_id)}/versions/-/specs"))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
            for spec in specs.get("specs", []):
                contents = json.loads(self._get(f"https://apihub.googleapis.com/v1/{spec['name']}:contents"))
                import base64

                text = base64.b64decode(contents.get("contents", "")).decode()
                doc = yaml.safe_load(text)
                if isinstance(doc, dict) and str(doc.get("openapi", "")).startswith("3"):
                    return doc, f"apihub:{spec['name']}"
        return None

    def export_bundle(self, proxy, revision=None):
        q = urllib.parse.quote
        if not revision:
            if self.flavor == "edge":
                revs = json.loads(self._get(f"{self.base}/organizations/{q(self.org)}/apis/{q(proxy)}/revisions"))
            else:
                revs = json.loads(self._get(f"{self.base}/organizations/{q(self.org)}/apis/{q(proxy)}")).get("revision", [])
            revision = str(max(int(r) for r in revs))
        url = f"{self.base}/organizations/{q(self.org)}/apis/{q(proxy)}/revisions/{q(revision)}?format=bundle"
        return self._get(url, accept="application/octet-stream"), revision

    def trace_samples(self, proxy):
        # Debug sessions are short-lived and need live traffic; export them separately
        # (Apigee UI or debugsessions API) and pass them with --traces.
        return []


def get_source(settings: dict[str, Any], folder: str | Path | None = None) -> ApigeeSource:
    if folder or settings.get("source", "local") == "local":
        return LocalApigee(folder or settings.get("local_folder", "samples/apigee"))
    return ApigeeManagementApi(settings)
