"""Contract tests: both tracks must match the approved spec.

Static (always): every spec operation has a Kong route and a generated provider method,
and no extra routes or methods exist.
Live (when a base URL is given): call each operation through the gateway with a PruPass
token and validate status and body against the spec; also check that calls without a
token are rejected (401), proving PruPass is enforced.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable

import jsonschema

from ..gateway.deck_gen import kong_path
from ..spec.loader import base_path, iter_operations, resolve_ref


def static_contract(manifest: dict[str, Any], deck: dict[str, Any], generated: dict[str, Any]) -> list[str]:
    errors = []
    want_routes = {(o["method"], kong_path(o["full_path"])) for o in manifest["operations"]}
    got_routes = {(m, p) for r in deck["services"][0]["routes"] for m in r["methods"] for p in r["paths"]}
    for m, p in sorted(want_routes - got_routes):
        errors.append(f"gateway: no route for {m} {p}")
    for m, p in sorted(got_routes - want_routes):
        errors.append(f"gateway: route {m} {p} is not in the spec")
    want_ops = {o["operation_id"] for o in manifest["operations"]}
    got_ops = set(generated.get("operations", []))
    for op in sorted(want_ops - got_ops):
        errors.append(f"provider: interface has no method for {op}")
    for op in sorted(got_ops - want_ops):
        errors.append(f"provider: interface method {op} is not in the spec")
    return errors


def _to_jsonschema(spec: dict[str, Any], schema: Any, depth: int = 0) -> Any:
    """Inline local $refs and translate OpenAPI 3.0 `nullable` for jsonschema."""
    if depth > 20:
        return {}
    if isinstance(schema, dict):
        schema = resolve_ref(spec, schema)
        out = {k: _to_jsonschema(spec, v, depth + 1) for k, v in schema.items()
               if k not in ("nullable", "example", "xml", "discriminator", "readOnly", "writeOnly")}
        if schema.get("nullable") and "type" in out:
            out["type"] = [out["type"], "null"] if isinstance(out["type"], str) else out["type"] + ["null"]
        return out
    if isinstance(schema, list):
        return [_to_jsonschema(spec, s, depth + 1) for s in schema]
    return schema


def _example_value(spec, schema):
    schema = resolve_ref(spec, schema or {})
    if "example" in schema:
        return schema["example"]
    if schema.get("enum"):
        return schema["enum"][0]
    return {"integer": 1, "number": 1, "boolean": True}.get(schema.get("type"), "example")


def live_contract(spec: dict[str, Any], base_url: str, token: str,
                  http: Callable[[str, str, dict, bytes | None], tuple[int, bytes]] | None = None,
                  forbidden_token: str | None = None) -> list[str]:
    """forbidden_token: a valid token from a client without the operation's scopes; when
    given, protected operations must answer it with 403."""
    http = http or _http
    errors: list[str] = []
    bp = base_path(spec)
    for op in iter_operations(spec):
        if op.method not in ("get", "head"):
            continue  # live calls are read-only; writes are covered by provider tests
        path = op.path
        params = (op.path_item.get("parameters") or []) + (op.op.get("parameters") or [])
        query = []
        for p in map(lambda x: resolve_ref(spec, x), params):
            val = p.get("example", _example_value(spec, p.get("schema")))
            if p.get("in") == "path":
                path = path.replace("{" + p["name"] + "}", str(val))
            elif p.get("in") == "query" and p.get("required"):
                query.append(f"{p['name']}={val}")
        url = base_url.rstrip("/") + bp + path + ("?" + "&".join(query) if query else "")

        status, _ = http("GET", url, {}, None)
        if status != 401:
            errors.append(f"{op.key}: call without token returned {status}, expected 401 (PruPass not enforced)")

        if forbidden_token and _op_scopes(spec, op):
            status, _ = http("GET", url, {"Authorization": f"Bearer {forbidden_token}"}, None)
            if status != 403:
                errors.append(f"{op.key}: token without {sorted(_op_scopes(spec, op))} returned {status}, "
                              f"expected 403 (scopes not enforced)")

        status, body = http("GET", url, {"Authorization": f"Bearer {token}"}, None)
        declared = {str(k): v for k, v in (op.op.get("responses") or {}).items()}
        if str(status) not in declared and "default" not in declared:
            errors.append(f"{op.key}: status {status} not declared in spec")
            continue
        resp = resolve_ref(spec, declared.get(str(status)) or declared.get("default") or {})
        schema = next(iter((resp.get("content") or {}).values()), {}).get("schema")
        if schema and body:
            try:
                jsonschema.validate(json.loads(body), _to_jsonschema(spec, schema))
            except (json.JSONDecodeError, jsonschema.ValidationError) as e:
                errors.append(f"{op.key}: body does not match spec: {str(e).splitlines()[0]}")
    return errors


def _op_scopes(spec: dict[str, Any], op) -> set[str]:
    reqs = op.op.get("security", spec.get("security")) or []
    return {s for req in reqs for scopes in req.values() for s in scopes}


def http_client(ca_file: str | None = None) -> Callable[[str, str, dict, bytes | None], tuple[int, bytes]]:
    """HTTP caller for live checks; ca_file trusts a private CA (e.g. a local gateway's cert)."""
    import ssl

    ctx = ssl.create_default_context(cafile=ca_file) if ca_file else None

    def call(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
        req = urllib.request.Request(url, method=method, headers=headers, data=body)
        try:
            with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    return call


_http = http_client()
