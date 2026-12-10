"""Spec checks: COE rules, PruPass rules and breaking changes.

Produces a list of Findings. Any finding with severity "error" rejects the spec,
which goes back to the author with a Claude-written explanation.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

from ..config import Config, load_coe_rules
from .loader import (
    Operation,
    base_path,
    effective_security,
    iter_operations,
    major_version,
    resolve_ref,
)

SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
CAMEL = re.compile(r"^[a-z][a-zA-Z0-9]*$")
PATH_SEGMENT = re.compile(r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*|\{[a-zA-Z][a-zA-Z0-9]*\})$")
VERSION_SEG = re.compile(r"/v\d+(?:/|$)")


@dataclass
class Finding:
    rule: str
    severity: str  # error | warning
    message: str
    location: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sev(rules: dict[str, dict], rule_id: str, default: str = "error") -> str:
    return rules.get(rule_id, {}).get("severity", default)


# --------------------------------------------------------------------------- COE

def check_coe(spec: dict[str, Any], rules: dict[str, dict] | None = None) -> list[Finding]:
    rules = rules if rules is not None else load_coe_rules()
    out: list[Finding] = []
    info = spec.get("info") or {}

    if not str(spec.get("openapi", "")).startswith("3."):
        out.append(Finding("COE-000", "error", "Spec must be OpenAPI 3.x", "openapi"))

    if not SEMVER.match(str(info.get("version", ""))):
        out.append(Finding("COE-001", _sev(rules, "COE-001"),
                           f"info.version {info.get('version')!r} is not MAJOR.MINOR.PATCH", "info.version"))
    for key in ("x-api-owner", "x-api-id"):
        if not info.get(key):
            out.append(Finding("COE-002", _sev(rules, "COE-002"), f"info.{key} is missing", f"info.{key}"))

    bp = base_path(spec)
    seen_ids: dict[str, str] = {}
    for op in iter_operations(spec):
        loc = op.key
        oid = op.operation_id
        if not oid or not CAMEL.match(oid):
            out.append(Finding("COE-003", _sev(rules, "COE-003"),
                               f"operationId {oid!r} must be camelCase", loc))
        elif oid in seen_ids:
            out.append(Finding("COE-010", _sev(rules, "COE-010"),
                               f"operationId {oid!r} also used by {seen_ids[oid]}", loc))
        else:
            seen_ids[oid] = loc

        if not op.op.get("summary") or not op.op.get("tags"):
            out.append(Finding("COE-006", _sev(rules, "COE-006", "warning"), "summary and tags are required", loc))

        responses = {str(k): v for k, v in (op.op.get("responses") or {}).items()}
        if not any(k.startswith("2") for k in responses):
            out.append(Finding("COE-007", _sev(rules, "COE-007"), "no 2xx response defined", loc))
        missing = [c for c in ("400", "401", "403", "500") if c not in responses and "default" not in responses]
        if missing:
            out.append(Finding("COE-008", _sev(rules, "COE-008", "warning"),
                               f"missing error responses: {', '.join(missing)}", loc))
        out.extend(_inline_schema_findings(op, rules))

    for path in (spec.get("paths") or {}):
        segs = [s for s in path.split("/") if s]
        if path != "/" and path.endswith("/"):
            out.append(Finding("COE-004", _sev(rules, "COE-004"), "trailing slash", path))
        bad = [s for s in segs if not PATH_SEGMENT.match(s)]
        if bad:
            out.append(Finding("COE-004", _sev(rules, "COE-004"),
                               f"path segments not lowercase kebab-case: {bad}", path))
        if not VERSION_SEG.search(bp + "/") and not VERSION_SEG.search(path):
            out.append(Finding("COE-005", _sev(rules, "COE-005"),
                               "no /vN major version in servers base path or path", path))
    return out


def _inline_schema_findings(op: Operation, rules: dict[str, dict]) -> list[Finding]:
    out = []
    bodies = []
    rb = op.op.get("requestBody") or {}
    for media in (rb.get("content") or {}).values():
        bodies.append(("request", media.get("schema")))
    for code, resp in (op.op.get("responses") or {}).items():
        for media in ((resp or {}).get("content") or {}).values():
            bodies.append((f"response {code}", media.get("schema")))
    for where, schema in bodies:
        if isinstance(schema, dict) and "$ref" not in schema and schema.get("type") in ("object", None):
            if schema.get("type") == "array":
                continue
            out.append(Finding("COE-009", _sev(rules, "COE-009", "warning"),
                               f"{where} body uses an inline schema; use components/schemas", op.key))
    return out


# --------------------------------------------------------------------------- PruPass

def check_prupass(spec: dict[str, Any], config: Config) -> list[Finding]:
    """Every route must be PruPass-protected with at least one scope."""
    pp = config.prupass
    allowed = set(pp.get("security_scheme_names", ["prupass"]))
    public_ext = pp.get("allow_public_with_extension", "x-prupass-public-approved")
    schemes = ((spec.get("components") or {}).get("securitySchemes") or {})
    out: list[Finding] = []

    for name in allowed & set(schemes):
        s = schemes[name]
        if s.get("type") not in ("oauth2", "openIdConnect", "http"):
            out.append(Finding("PRU-001", "error",
                               f"security scheme {name} must be oauth2/openIdConnect/bearer", "components.securitySchemes"))
        if s.get("type") == "http" and str(s.get("scheme", "")).lower() != "bearer":
            out.append(Finding("PRU-001", "error", f"security scheme {name} must be bearer", "components.securitySchemes"))

    for op in iter_operations(spec):
        sec = effective_security(spec, op)
        if op.op.get(public_ext) is True:
            continue
        if not sec:
            out.append(Finding("PRU-002", "error", "route is not PruPass-protected (no security requirement)", op.key))
            continue
        ok = False
        for requirement in sec:
            for scheme_name, scopes in requirement.items():
                if scheme_name in allowed and scheme_name in schemes:
                    if scopes:
                        ok = True
                    else:
                        out.append(Finding("PRU-003", "error",
                                           f"PruPass requirement on {scheme_name} declares no scopes", op.key))
                elif scheme_name not in allowed:
                    out.append(Finding("PRU-004", "error",
                                       f"security scheme {scheme_name!r} is not a PruPass scheme", op.key))
                else:
                    out.append(Finding("PRU-005", "error",
                                       f"security scheme {scheme_name!r} is not defined in components", op.key))
        if not ok and not any(f.location == op.key and f.rule.startswith("PRU") for f in out):
            out.append(Finding("PRU-002", "error", "route has no PruPass requirement with scopes", op.key))
    return out


def route_scopes(spec: dict[str, Any], config: Config) -> dict[str, list[str]]:
    """Map 'METHOD /path' -> required PruPass scopes (union across requirements)."""
    allowed = set(config.prupass.get("security_scheme_names", ["prupass"]))
    res: dict[str, list[str]] = {}
    for op in iter_operations(spec):
        scopes: list[str] = []
        for req in effective_security(spec, op) or []:
            for name, sc in req.items():
                if name in allowed:
                    scopes.extend(s for s in sc if s not in scopes)
        res[op.key] = scopes
    return res


# --------------------------------------------------------------------------- breaking changes

def _schema_props(spec: dict, schema: Any) -> tuple[dict[str, Any], set[str], Any]:
    s = resolve_ref(spec, schema) or {}
    return (s.get("properties") or {}), set(s.get("required") or []), s.get("type")


def _compare_schema(old_spec, new_spec, old, new, where, direction, out, depth=0):
    """direction='request': new required fields break. 'response': removed fields break."""
    if depth > 8 or old is None or new is None:
        return
    o = resolve_ref(old_spec, old) or {}
    n = resolve_ref(new_spec, new) or {}
    if o.get("type") and n.get("type") and o.get("type") != n.get("type"):
        out.append(Finding("BRK-005", "error", f"type changed {o.get('type')} -> {n.get('type')}", where))
        return
    if o.get("enum") and n.get("enum"):
        removed = set(map(str, o["enum"])) - set(map(str, n["enum"]))
        if removed and direction == "request":
            out.append(Finding("BRK-006", "error", f"enum values removed: {sorted(removed)}", where))
        added = set(map(str, n["enum"])) - set(map(str, o["enum"]))
        if added and direction == "response":
            out.append(Finding("BRK-006", "error", f"new enum values in response: {sorted(added)}", where))
    op_, oreq, _ = _schema_props(old_spec, o)
    np_, nreq, _ = _schema_props(new_spec, n)
    if direction == "request":
        newly_required = (nreq - oreq)
        if newly_required:
            out.append(Finding("BRK-004", "error", f"new required request fields: {sorted(newly_required)}", where))
    else:
        removed = set(op_) - set(np_)
        if removed:
            out.append(Finding("BRK-007", "error", f"response fields removed: {sorted(removed)}", where))
        no_longer = oreq - nreq
        if no_longer:
            out.append(Finding("BRK-008", "error", f"response fields no longer guaranteed: {sorted(no_longer)}", where))
    for name in set(op_) & set(np_):
        _compare_schema(old_spec, new_spec, op_[name], np_[name], f"{where}.{name}", direction, out, depth + 1)
    if o.get("items") and n.get("items"):
        _compare_schema(old_spec, new_spec, o["items"], n["items"], f"{where}[]", direction, out, depth + 1)


def _responses(op: Operation) -> dict[str, Any]:
    return {str(k): v for k, v in (op.op.get("responses") or {}).items()}


def _body_schema(container: dict | None) -> Any:
    for media in ((container or {}).get("content") or {}).values():
        return media.get("schema")
    return None


def check_breaking(old: dict[str, Any] | None, new: dict[str, Any]) -> list[Finding]:
    """Breaking changes vs the baseline. Allowed only with a new major version."""
    if not old:
        return []
    out: list[Finding] = []
    old_ops = {o.key: o for o in iter_operations(old)}
    new_ops = {o.key: o for o in iter_operations(new)}

    for key in old_ops.keys() - new_ops.keys():
        out.append(Finding("BRK-001", "error", "operation removed", key))
    for key in old_ops.keys() & new_ops.keys():
        o, n = old_ops[key], new_ops[key]
        o_params = {(p.get("in"), p.get("name")): p for p in (o.op.get("parameters") or []) + (o.path_item.get("parameters") or [])}
        n_params = {(p.get("in"), p.get("name")): p for p in (n.op.get("parameters") or []) + (n.path_item.get("parameters") or [])}
        for pk, p in n_params.items():
            if p.get("required") and (pk not in o_params or not o_params[pk].get("required")):
                out.append(Finding("BRK-003", "error", f"new required parameter {pk[1]} in {pk[0]}", key))
        o_codes = {str(c) for c in (o.op.get("responses") or {})}
        n_codes = {str(c) for c in (n.op.get("responses") or {})}
        for c in sorted(o_codes - n_codes):
            if c.startswith("2"):
                out.append(Finding("BRK-002", "error", f"success response {c} removed", key))
        ob, nb = o.op.get("requestBody"), n.op.get("requestBody")
        if nb and nb.get("required") and not (ob and ob.get("required")):
            out.append(Finding("BRK-004", "error", "request body became required", key))
        _compare_schema(old, new, _body_schema(ob), _body_schema(nb), f"{key} request", "request", out)
        o_resp, n_resp = _responses(o), _responses(n)
        for c in sorted(o_codes & n_codes):
            _compare_schema(old, new, _body_schema(o_resp.get(c)), _body_schema(n_resp.get(c)),
                            f"{key} response {c}", "response", out)

    if out:
        om, nm = major_version(old), major_version(new)
        if om is not None and nm is not None and nm > om and base_path(old) != base_path(new):
            # A new major version with its own base path is a new API version: allowed.
            return [Finding(f.rule, "warning", f.message + " (allowed: new major version)", f.location) for f in out]
        out.append(Finding("BRK-000", "error",
                           "breaking changes require a new API version (bump major version and /vN base path)", "info.version"))
    return out


def run_all_checks(spec: dict[str, Any], config: Config, baseline: dict[str, Any] | None = None) -> list[Finding]:
    return check_coe(spec) + check_prupass(spec, config) + check_breaking(baseline, spec)


def has_errors(findings: list[Finding]) -> bool:
    return any(f.severity == "error" for f in findings)
