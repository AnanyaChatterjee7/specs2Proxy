"""Change manifest: the exact change list that starts both tracks."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from ..config import Config
from .checks import route_scopes
from .loader import api_id_of, base_path, iter_operations


def build_manifest(spec: dict[str, Any], config: Config, baseline: dict[str, Any] | None = None,
                   api_id: str | None = None) -> dict[str, Any]:
    new_ops = {o.key: o for o in iter_operations(spec)}
    old_ops = {o.key: o for o in iter_operations(baseline)} if baseline else {}
    scopes = route_scopes(spec, config)
    info = spec.get("info") or {}

    added = sorted(new_ops.keys() - old_ops.keys())
    removed = sorted(old_ops.keys() - new_ops.keys())
    changed = sorted(
        k for k in new_ops.keys() & old_ops.keys()
        if json.dumps(new_ops[k].op, sort_keys=True, default=str) != json.dumps(old_ops[k].op, sort_keys=True, default=str)
    )
    old_scopes = route_scopes(baseline, config) if baseline else {}
    scope_changes = sorted(k for k in scopes if k in old_scopes and scopes[k] != old_scopes[k])

    operations = [
        {
            "key": k,
            "method": o.method.upper(),
            "path": o.path,
            "full_path": base_path(spec) + o.path,
            "operation_id": o.operation_id,
            "scopes": scopes.get(k, []),
            "public": bool(o.op.get(config.prupass.get("allow_public_with_extension", "x-prupass-public-approved"))),
            "change": "added" if k in added else ("changed" if k in changed else "unchanged"),
        }
        for k, o in sorted(new_ops.items())
    ]
    spec_hash = hashlib.sha256(json.dumps(spec, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return {
        "api_id": api_id or api_id_of(spec),
        "title": info.get("title"),
        "version": info.get("version"),
        "api_owner": info.get("x-api-owner"),
        "backup_approver": info.get("x-backup-approver") or config.approval.get("default_backup_approver"),
        "base_path": base_path(spec),
        "spec_sha": spec_hash,
        "is_new_api": baseline is None,
        "operations": operations,
        "added": added,
        "removed": removed,
        "changed": changed,
        "scope_changes": scope_changes,
        "gateway_change_needed": bool(added or removed or changed or scope_changes or baseline is None),
        "provider_change_needed": bool(added or changed or baseline is None),
    }
