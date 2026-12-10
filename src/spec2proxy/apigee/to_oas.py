"""Turns a parsed Apigee proxy bundle (plus optional trace samples) into a draft OpenAPI 3.0 spec.

Every value the bundle does not state outright is recorded as a guess in
`x-spec2proxy-draft.guesses`, so the COE review knows exactly what to confirm.
Apigee policies are kept per operation in `x-apigee-policies`, each with the Kong plugin it
maps to (or a note when it needs manual work), for the gateway track to carry over.

Paths are kept exactly as Apigee serves them, even when they break a COE naming rule,
because consumers already call them. The spec checks then flag those for the COE.
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .bundle import Flow, Policy, ProxyBundle
from .traces import infer_schema, samples_for

SECURITY_TYPES = {"OAuthV2", "VerifyJWT", "VerifyAPIKey"}
_SUCCESS = {"POST": "201", "DELETE": "204"}
_TIME_UNITS = {"second", "minute", "hour", "day", "month", "year"}


@dataclass
class Guess:
    location: str
    field: str
    value: Any
    reason: str
    source: str = "inferred"      # inferred | default | claude

    def to_dict(self) -> dict[str, Any]:
        return {"location": self.location, "field": self.field, "value": self.value,
                "reason": self.reason, "source": self.source}


@dataclass
class DraftOptions:
    public_base_url: str = "https://api.example.com"          # gateway host consumers call
    token_url: str = "https://prupass.example.com/oauth2/token"
    scheme_name: str = "prupass"
    api_owner: str | None = None
    backup_approver: str | None = None
    api_id: str | None = None


@dataclass
class Draft:
    spec: dict[str, Any]
    guesses: list[Guess] = field(default_factory=list)
    unmapped_flows: list[dict[str, Any]] = field(default_factory=list)


# --------------------------------------------------------------------------- naming helpers

def _camel(words: list[str]) -> str:
    words = [w for w in words if w]
    return words[0].lower() + "".join(w[:1].upper() + w[1:] for w in words[1:]) if words else ""


def _words(s: str) -> list[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", s) if w]


def singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if re.search(r"(ss|sh|ch|x|z)es$", word):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _pascal(word: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in _words(word))


def to_template(pattern: str, match: str | None) -> tuple[str, list[str], str | None]:
    """Apigee path pattern -> (OpenAPI path template, param names, problem)."""
    if match == "equals":
        return (pattern.rstrip("/") or "/"), [], None
    segs = [s for s in pattern.strip("/").split("/") if s != ""]
    out, params, problem = [], [], None
    for i, s in enumerate(segs):
        if s == "**":
            problem = "'**' matches any number of segments; list the real paths by hand"
            out.append("{path}")
            params.append("path")
        elif s == "*":
            prev = next((segs[j] for j in range(i - 1, -1, -1) if segs[j] not in ("*", "**")), "")
            base = _camel(_words(singular(prev))) if prev else "param"
            name = f"{base}Id"
            n = 2
            while name in params:
                name, n = f"{base}Id{n}", n + 1
            out.append("{" + name + "}")
            params.append(name)
        elif "*" in s:
            problem = f"segment {s!r} mixes text and a wildcard; write the template by hand"
            out.append(s.replace("*", "{param}"))
            params.append("param")
        else:
            out.append(s)
    return "/" + "/".join(out) if out else "/", params, problem


def derive_operation_id(method: str, template: str) -> str:
    segs = [s for s in template.strip("/").split("/") if s]
    literals = [s for s in segs if not s.startswith("{")]
    item = bool(segs) and segs[-1].startswith("{")
    res = literals[-1] if literals else "root"
    one, many = _pascal(singular(res)), _pascal(res)
    parent = ""
    if len(literals) > 1 and not item:
        parent = _pascal(singular(literals[-2]))
    verb = {("GET", False): "list", ("GET", True): "get", ("POST", False): "create", ("POST", True): "create",
            ("PUT", True): "replace", ("PUT", False): "replace", ("PATCH", True): "update",
            ("PATCH", False): "update", ("DELETE", True): "delete", ("DELETE", False): "delete",
            ("HEAD", True): "check", ("HEAD", False): "check", ("OPTIONS", False): "options",
            ("OPTIONS", True): "options"}[(method, item)]
    noun = many if (method == "GET" and not item and res.endswith("s")) else one
    if parent and noun.lower() != parent.lower() and segs and not segs[-1].startswith("{") and \
            len(segs) >= 2 and segs[-2].startswith("{"):
        noun = parent + noun          # /orders/{orderId}/cancellation -> createOrderCancellation
    return verb + noun


def _flow_operation_id(flow: Flow) -> str | None:
    """Uses the flow name when it is meaningful (getOrder, Get-Order, get_order)."""
    if not flow.name or re.fullmatch(r"(?i)(flow|conditional[-_ ]?flow|new[-_ ]?flow)[-_ ]?\d*", flow.name):
        return None
    oid = _camel(_words(flow.name))
    return oid if re.fullmatch(r"[a-z][a-zA-Z0-9]*", oid) else None


def _humanize(operation_id: str) -> str:
    w = _words(operation_id)
    if not w:
        return operation_id
    if w[0] == "list":
        return "List " + " ".join(w[1:])
    return (" ".join(w)).capitalize()


def api_id_from(bundle: ProxyBundle, base_path: str) -> str:
    first = next((s for s in base_path.strip("/").split("/") if s and not re.fullmatch(r"v\d+", s)), "")
    raw = first or bundle.name
    raw = re.sub(r"[-_]?v\d+$", "", raw)
    return "-".join(_words(raw)) or bundle.name.lower()


# --------------------------------------------------------------------------- policy mapping

def kong_mapping(p: Policy, phase: str, guesses: list[Guess], loc: str) -> dict[str, Any]:
    note: dict[str, Any] = {"name": p.name, "type": p.type, "phase": phase}
    if not p.enabled:
        note.update(kong=None, note="disabled in Apigee; not carried over")
        return note
    s = p.settings
    if p.type == "Quota" and s.get("count"):
        unit, interval, count = s.get("time_unit", "minute"), int(s.get("interval") or 1), int(s["count"])
        if unit == "week":
            unit, count = "day", max(1, count // 7)
            guesses.append(Guess(loc, f"x-apigee-policies.{p.name}", f"day:{count}",
                                 "Kong has no weekly window; weekly quota spread per day", "default"))
        if interval > 1:
            count = max(1, count // interval)
            guesses.append(Guess(loc, f"x-apigee-policies.{p.name}", f"{unit}:{count}",
                                 f"Apigee interval {interval} {unit}s has no Kong equivalent; averaged", "default"))
        note.update(kong={"plugin": "rate-limiting",
                          "config": {unit if unit in _TIME_UNITS else "minute": count, "policy": "redis"}},
                    note=("per-consumer quota (identifier " + s["identifier_ref"] + ")")
                    if s.get("identifier_ref") else "quota")
    elif p.type == "SpikeArrest" and s.get("rate"):
        m = re.fullmatch(r"(\d+)\s*(ps|pm)", s["rate"])
        if m:
            unit = "second" if m.group(2) == "ps" else "minute"
            note.update(kong={"plugin": "rate-limiting", "config": {unit: int(m.group(1)), "policy": "local"}},
                        note="SpikeArrest smooths traffic; Kong rate-limiting uses fixed windows (approximation)")
        else:
            note.update(kong=None, note=f"SpikeArrest rate {s['rate']!r} is a variable; set the limit by hand")
    elif p.type == "AssignMessage":
        side = "response" if phase.endswith("response") else "request"
        cfg: dict[str, Any] = {}
        for k, kk in (("add_headers", "add"), ("set_headers", "replace"), ("remove_headers", "remove")):
            if s.get(k):
                hdrs = s[k]
                cfg.setdefault(kk, {})["headers"] = hdrs if isinstance(hdrs, list) else \
                    [f"{n}:{v}" for n, v in hdrs.items()]
        for k, kk in (("add_query", "add"), ("set_query", "replace"), ("remove_query", "remove")):
            if s.get(k) and side == "request":
                cfg.setdefault(kk, {})["querystring"] = s[k]
        plugin = "request-transformer" if side == "request" else "response-transformer"
        extra = "; it also rewrites the payload, which needs manual work" if s.get("sets_payload") else ""
        note.update(kong={"plugin": plugin, "config": cfg} if cfg else None,
                    note=f"header/query changes{extra}" if cfg else "no header/query changes found; review by hand")
    elif p.type == "CORS":
        note.update(kong={"plugin": "cors", "config": {"origins": [o.strip() for o in str(s.get("allow_origins", "*")).split(",")]}},
                    note="CORS")
    elif p.type == "ResponseCache":
        note.update(kong={"plugin": "proxy-cache", "config": {"cache_ttl": int(s.get("expiry_seconds") or 300),
                                                              "strategy": "memory"}}, note="response cache")
    elif p.type in ("OAuthV2", "VerifyJWT"):
        note.update(kong={"plugin": "openid-connect"}, note="replaced by PruPass validation (generated by decK step)")
    elif p.type == "VerifyAPIKey":
        note.update(kong=None, note="API keys are not allowed on Kong (key-auth is forbidden). Consumers must move "
                                    "to PruPass tokens before cut-over.")
    elif p.type in ("JSONThreatProtection", "XMLThreatProtection", "RegularExpressionProtection"):
        note.update(kong={"plugin": "request-size-limiting"},
                    note="only body size carries over; structure limits need a custom check")
    elif p.type in ("JavaScript", "Javascript", "JavaCallout", "PythonScript", "ServiceCallout", "ExtensionCallout"):
        note.update(kong=None, note="custom code: move the logic to the provider or a Kong plugin")
    elif p.type in ("ExtractVariables", "KeyValueMapOperations", "RaiseFault", "AccessEntity", "FlowCallout"):
        note.update(kong=None, note="Apigee flow logic; check whether the provider already covers it")
    else:
        note.update(kong=None, note="no direct Kong mapping; review by hand")
    return note


# --------------------------------------------------------------------------- build

def build_draft(bundle: ProxyBundle, samples: list[dict[str, Any]] | None = None,
                options: DraftOptions | None = None) -> Draft:
    opt = options or DraftOptions()
    samples = samples or []
    g: list[Guess] = []
    unmapped: list[dict[str, Any]] = []
    proxy = bundle.proxies[0] if bundle.proxies else None
    if proxy is None:
        raise ValueError(f"bundle {bundle.name} has no ProxyEndpoint")
    if len(bundle.proxies) > 1:
        g.append(Guess("servers", "url", proxy.base_path,
                       f"bundle has {len(bundle.proxies)} ProxyEndpoints; only {proxy.name} was converted"))
    base_path = proxy.base_path.rstrip("/") or "/"
    api_id = opt.api_id or api_id_from(bundle, base_path)

    m = re.search(r"/v(\d+)(/|$)", base_path)
    version = f"{m.group(1)}.0.0" if m else "1.0.0"
    g.append(Guess("info", "version", version,
                   "Apigee has no API version; taken from the base path major version" if m
                   else "no version in the base path; defaulted", "inferred" if m else "default"))
    info: dict[str, Any] = {"title": bundle.display_name or bundle.name, "version": version, "x-api-id": api_id}
    if bundle.description:
        info["description"] = bundle.description
    if opt.api_owner:
        info["x-api-owner"] = opt.api_owner
    else:
        g.append(Guess("info", "x-api-owner", None, "not in Apigee; the COE must name the API owner (prod approver)",
                       "default"))
    if opt.backup_approver:
        info["x-backup-approver"] = opt.backup_approver

    schemas: dict[str, Any] = {}
    paths: dict[str, Any] = {}
    all_scopes: dict[str, str] = {}
    used_ids: set[str] = set()

    def policies(names: list[str]) -> list[Policy]:
        return [bundle.policies[n] for n in names if n in bundle.policies]

    pre_req = policies(proxy.preflow_request)
    target_names = proxy.route_targets or list(bundle.targets)
    target_pols = [p for t in target_names if t in bundle.targets for p in policies(bundle.targets[t].request_policies)]

    for flow in proxy.flows:
        if flow.unparsed or not flow.method or flow.path_pattern is None:
            unmapped.append({"flow": flow.name, "condition": flow.condition, "reason": flow.unparsed})
            continue
        template, params, problem = to_template(flow.path_pattern, flow.match)
        loc = f"{flow.method} {template}"
        if problem:
            g.append(Guess(loc, "path", template, problem))
        method = flow.method.lower()
        if method in paths.get(template, {}):
            unmapped.append({"flow": flow.name, "condition": flow.condition,
                             "reason": f"duplicate of an earlier flow for {loc}"})
            continue
        if params and flow.match != "equals":
            g.append(Guess(loc, "parameters", params, "path parameter names made up from the path; Apigee wildcards have no names"))

        # operationId and summary
        oid = _flow_operation_id(flow)
        if not oid:
            oid = derive_operation_id(flow.method, template)
            g.append(Guess(loc, "operationId", oid, f"flow name {flow.name!r} is not usable; derived from method and path"))
        base_oid, n = oid, 2
        while oid in used_ids:
            oid, n = f"{base_oid}{n}", n + 1
        used_ids.add(oid)
        summary = flow.description or _humanize(oid)
        if not flow.description:
            g.append(Guess(loc, "summary", summary, "no flow description in Apigee"))

        # security
        flow_req = policies(flow.request_policies)
        sec_pols = [p for p in pre_req + flow_req if p.type in SECURITY_TYPES and p.enabled]
        flow_scopes = [s for p in flow_req if p.type in SECURITY_TYPES and p.enabled for s in p.settings.get("scopes", [])]
        pre_scopes = [s for p in pre_req if p.type in SECURITY_TYPES and p.enabled for s in p.settings.get("scopes", [])]
        scopes = list(dict.fromkeys(flow_scopes or pre_scopes))
        if not scopes:
            placeholder = f"{api_id}.access"
            scopes = [placeholder]
            why = ("route has no authentication in Apigee; protected by default. Mark it "
                   "x-prupass-public-approved if the COE agrees it is public") if not sec_pols else \
                  (f"{', '.join(sorted({p.type for p in sec_pols}))} declares no scopes; placeholder scope")
            g.append(Guess(loc, "security", scopes, why, "default"))
        if any(p.type == "VerifyAPIKey" for p in sec_pols):
            g.append(Guess(loc, "security", scopes, "Apigee used an API key here; consumers must switch to PruPass tokens",
                           "default"))
        for s in scopes:
            all_scopes.setdefault(s, "")

        op: dict[str, Any] = {"operationId": oid, "summary": summary, "tags": [api_id],
                              "security": [{opt.scheme_name: scopes}]}
        if flow.description:
            op["description"] = flow.description

        # parameters (path + query seen in traces)
        op_samples = samples_for(samples, flow.method, template)
        parameters = []
        for pn in params:
            values = []
            rx = re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "([^/]+)", re.escape(template)) + "/?$")
            idx = params.index(pn)
            for smp in op_samples:
                mm = rx.match(smp["path"].split("?")[0])
                if mm and idx < len(mm.groups()):
                    values.append(urllib.parse.unquote(mm.group(idx + 1)))
            schema = infer_schema(values) if values else {"type": "string"}
            schema.pop("enum", None)
            parameters.append({"name": pn, "in": "path", "required": True, "schema": schema})
        qnames: dict[str, list[str]] = {}
        for smp in op_samples:
            for k, v in urllib.parse.parse_qsl(urllib.parse.urlsplit(smp["path"]).query):
                qnames.setdefault(k, []).append(v)
        for qn, vals in sorted(qnames.items()):
            parameters.append({"name": qn, "in": "query", "required": False, "schema": infer_schema(vals)})
            g.append(Guess(loc, f"parameters.{qn}", "query", "query parameter seen in trace samples; optional by default"))
        if parameters:
            op["parameters"] = parameters

        # request body
        if flow.method in ("POST", "PUT", "PATCH"):
            bodies = [s.get("request_body") for s in op_samples if s.get("request_body") is not None]
            name = f"{oid[0].upper()}{oid[1:]}Request"
            if bodies:
                schemas[name] = infer_schema(bodies)
                g.append(Guess(loc, "requestBody", f"#/components/schemas/{name}",
                               f"schema inferred from {len(bodies)} trace sample(s)"))
            else:
                schemas[name] = {"type": "object"}
                g.append(Guess(loc, "requestBody", f"#/components/schemas/{name}",
                               "no trace sample; request body schema unknown", "default"))
            op["requestBody"] = {"required": True, "content": {"application/json": {
                "schema": {"$ref": f"#/components/schemas/{name}"}}}}

        # responses
        responses: dict[str, Any] = {}
        by_status: dict[str, list[Any]] = {}
        for smp in op_samples:
            st = str(smp.get("status", ""))
            if st.startswith("2"):
                by_status.setdefault(st, []).append(smp.get("response_body"))
        if not by_status:
            st = _SUCCESS.get(flow.method, "200")
            by_status[st] = []
            g.append(Guess(loc, f"responses.{st}", None, "no trace sample; success status and body unknown", "default"))
        for st, bodies in sorted(by_status.items()):
            bodies = [b for b in bodies if b is not None]
            resp: dict[str, Any] = {"description": "Success"}
            if bodies:
                name = f"{oid[0].upper()}{oid[1:]}Response" + ("" if len(by_status) == 1 else st)
                schemas[name] = infer_schema(bodies)
                resp["content"] = {"application/json": {"schema": {"$ref": f"#/components/schemas/{name}"}}}
                g.append(Guess(loc, f"responses.{st}", f"#/components/schemas/{name}",
                               f"schema inferred from {len(bodies)} trace sample(s)"))
            responses[st] = resp
        for st in ("400", "401", "403", "500"):
            responses[st] = {"$ref": "#/components/responses/Error"}
        if "{" in template:
            responses.setdefault("404", {"$ref": "#/components/responses/Error"})
        op["responses"] = dict(sorted(responses.items()))

        # Apigee policies, with their Kong mapping
        notes = [kong_mapping(p, "preflow-request", g, loc) for p in pre_req]
        notes += [kong_mapping(p, "flow-request", g, loc) for p in flow_req]
        notes += [kong_mapping(p, "flow-response", g, loc) for p in policies(flow.response_policies)]
        notes += [kong_mapping(p, "preflow-response", g, loc) for p in policies(proxy.preflow_response)]
        notes += [kong_mapping(p, "target-request", g, loc) for p in target_pols]
        if notes:
            op["x-apigee-policies"] = notes
        paths.setdefault(template, {})[method] = op

    schemas["Error"] = {"type": "object", "required": ["code", "message"],
                        "properties": {"code": {"type": "string"}, "message": {"type": "string"}}}
    g.append(Guess("components.schemas.Error", "schema", "Error",
                   "COE default error shape; Apigee fault responses were not analysed", "default"))
    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": info,
        "servers": [{"url": opt.public_base_url.rstrip("/") + base_path}],
        "security": [{opt.scheme_name: sorted(all_scopes)[:1]}] if all_scopes else [],
        "tags": [{"name": api_id}],
        "paths": dict(sorted(paths.items())),
        "components": {
            "securitySchemes": {opt.scheme_name: {"type": "oauth2", "flows": {"clientCredentials": {
                "tokenUrl": opt.token_url, "scopes": {s: d or f"{s} (from Apigee)" for s, d in sorted(all_scopes.items())}}}}},
            "responses": {"Error": {"description": "Error", "content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/Error"}}}}},
            "schemas": dict(sorted(schemas.items())),
        },
        "x-apigee": {
            "proxy": bundle.name,
            "revision": bundle.revision,
            "base_path": base_path,
            "virtual_hosts": proxy.virtual_hosts,
            "targets": [{"name": t.name, "url": t.url, "load_balancer_servers": t.load_balancer_servers}
                        for t in bundle.targets.values()],
        },
    }
    if not spec["security"]:
        spec.pop("security")
    if unmapped:
        spec["x-apigee"]["unmapped_flows"] = unmapped
    spec["x-spec2proxy-draft"] = {
        "status": "draft-for-coe-review",
        "source": "apigee-bundle",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trace_samples": len(samples),
        "guesses": [x.to_dict() for x in g],
    }
    return Draft(spec=spec, guesses=g, unmapped_flows=unmapped)


# --------------------------------------------------------------------------- existing spec drift

def _norm(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path.rstrip("/") or "/")


def compare_with_bundle(spec: dict[str, Any], bundle: ProxyBundle) -> list[dict[str, str]]:
    """Differences between an existing spec and what the proxy actually serves."""
    from ..spec.loader import iter_operations

    out: list[dict[str, str]] = []
    proxy = bundle.proxies[0]
    base = proxy.base_path.rstrip("/")
    server = ((spec.get("servers") or [{}])[0].get("url") or "")
    spec_base = urllib.parse.urlsplit(server).path.rstrip("/")
    if spec_base != base:
        out.append({"kind": "base_path", "detail": f"spec servers path {spec_base or '/'} != proxy base path {base or '/'}"})
    spec_ops = {f"{o.method.upper()} {_norm(o.path)}" for o in iter_operations(spec)}
    proxy_ops = set()
    for f in proxy.flows:
        if f.method and f.path_pattern is not None and not f.unparsed:
            t, _, _ = to_template(f.path_pattern, f.match)
            proxy_ops.add(f"{f.method} {_norm(t)}")
    for k in sorted(proxy_ops - spec_ops):
        out.append({"kind": "missing_in_spec", "detail": f"{k} is served by the proxy but not in the spec"})
    for k in sorted(spec_ops - proxy_ops):
        out.append({"kind": "missing_in_proxy", "detail": f"{k} is in the spec but no proxy flow matches it"})
    return out
