"""Parses an exported Apigee proxy bundle (zip or unpacked folder) into a neutral model.

Bundle layout (Apigee Edge, X and hybrid all export the same shape):

  apiproxy/<name>.xml          APIProxy: name, display name, description, revision
  apiproxy/proxies/*.xml       ProxyEndpoint: BasePath, PreFlow/PostFlow, conditional Flows, RouteRules
  apiproxy/targets/*.xml       TargetEndpoint: backend URL (HTTPTargetConnection/URL)
  apiproxy/policies/*.xml      one policy per file; the root element is the policy type

What the bundle gives us: paths and methods (from flow conditions), which policies run on
which flow (so security and traffic policies per operation), and the backends. What it does
not give us: request and response bodies. Those come from trace samples (traces.py) or
are left for COE review.
"""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Policy:
    name: str
    type: str                       # root element: VerifyJWT, OAuthV2, Quota, ...
    enabled: bool
    settings: dict[str, Any]        # the parts of the policy that matter for the mapping
    display_name: str = ""


@dataclass
class Flow:
    name: str
    condition: str
    description: str
    request_policies: list[str]     # policy names attached to the request side, in order
    response_policies: list[str]
    method: str | None = None       # parsed from the condition
    path_pattern: str | None = None # Apigee pattern, e.g. /orders/*
    match: str | None = None        # MatchesPath | equals | JavaRegex | None
    unparsed: str | None = None     # why the condition could not be turned into method+path


@dataclass
class ProxyEndpoint:
    name: str
    base_path: str
    preflow_request: list[str]
    preflow_response: list[str]
    flows: list[Flow]
    route_targets: list[str]
    virtual_hosts: list[str]


@dataclass
class TargetEndpoint:
    name: str
    url: str | None
    load_balancer_servers: list[str] = field(default_factory=list)
    request_policies: list[str] = field(default_factory=list)


@dataclass
class ProxyBundle:
    name: str
    display_name: str
    description: str
    revision: str
    proxies: list[ProxyEndpoint]
    targets: dict[str, TargetEndpoint]
    policies: dict[str, Policy]


# --------------------------------------------------------------------------- reading

def _read_files(source: str | Path | bytes) -> dict[str, bytes]:
    """Returns {path inside apiproxy/: bytes} from a zip (path or bytes) or a folder."""
    files: dict[str, bytes] = {}
    if isinstance(source, (bytes, bytearray)):
        zf = zipfile.ZipFile(io.BytesIO(source))
    else:
        p = Path(source)
        if p.is_dir():
            root = p / "apiproxy" if (p / "apiproxy").is_dir() else p
            for f in root.rglob("*.xml"):
                files[f.relative_to(root).as_posix()] = f.read_bytes()
            return files
        zf = zipfile.ZipFile(p)
    with zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if info.is_dir() or not name.endswith(".xml") or ".." in name.split("/"):
                continue
            if info.file_size > 5 * 1024 * 1024:
                raise ValueError(f"bundle file {name} is larger than 5 MB")
            idx = name.find("apiproxy/")
            rel = name[idx + len("apiproxy/"):] if idx >= 0 else name
            files[rel] = zf.read(info)
    return files


def _xml(data: bytes) -> ET.Element:
    if b"<!DOCTYPE" in data[:2048] or b"<!ENTITY" in data[:4096]:
        raise ValueError("bundle XML with DOCTYPE/ENTITY declarations is not accepted")
    return ET.fromstring(data)


def _text(el: ET.Element | None, path: str, default: str = "") -> str:
    if el is None:
        return default
    found = el.find(path)
    return (found.text or "").strip() if found is not None and found.text else default


def _steps(el: ET.Element | None, side: str) -> list[str]:
    if el is None:
        return []
    return [_text(s, "Name") for s in el.findall(f"{side}/Step") if _text(s, "Name")]


# --------------------------------------------------------------------------- conditions

_VERB = re.compile(r"request\.verb\s*(?:=|==|equals|Equals)\s*\"([A-Za-z]+)\"")
_PATH = re.compile(
    r"proxy\.pathsuffix\s*(MatchesPath|matchesPath|~/|=|==|equals|Equals|JavaRegex|~~)\s*\"([^\"]*)\"")


def parse_condition(cond: str) -> tuple[str | None, str | None, str | None, str | None]:
    """'(proxy.pathsuffix MatchesPath "/orders/*") and (request.verb = "GET")'
    -> ("GET", "/orders/*", "MatchesPath", None). The last item explains a failure."""
    if not cond:
        return None, None, None, "flow has no condition"
    if re.search(r"\bor\b|\bOR\b|\|\|", cond):
        return None, None, None, "condition uses OR; split it into one operation per branch by hand"
    verb = _VERB.search(cond)
    path = _PATH.search(cond)
    method = verb.group(1).upper() if verb else None
    if not path:
        return method, None, None, "condition does not test proxy.pathsuffix"
    op, pattern = path.group(1), path.group(2)
    if op in ("JavaRegex", "~~"):
        return method, pattern, "JavaRegex", "path is a JavaRegex; convert it to a path template by hand"
    match = "MatchesPath" if op.lower() in ("matchespath", "~/") else "equals"
    if not method:
        return None, pattern, match, "condition does not test request.verb"
    return method, pattern, match, None


# --------------------------------------------------------------------------- policies

def _policy(name: str, root: ET.Element) -> Policy:
    t = root.tag
    s: dict[str, Any] = {}
    if t == "OAuthV2":
        s["operation"] = _text(root, "Operation")
        scope = _text(root, "Scope")
        s["scopes"] = scope.split() if scope else []
    elif t == "VerifyJWT":
        s["algorithm"] = _text(root, "Algorithm")
        s["issuer"] = _text(root, "Issuer")
        s["audience"] = _text(root, "Audience")
        claims = {c.get("name"): (c.text or "").strip() for c in root.findall("AdditionalClaims/Claim")}
        s["additional_claims"] = claims
        s["scopes"] = next((v.replace(",", " ").split() for k, v in claims.items()
                            if k in ("scope", "scp", "roles") and v), [])
        jwks = root.find("PublicKey/JWKS")
        if jwks is not None:
            s["jwks_uri"] = jwks.get("uri", "")
    elif t == "VerifyAPIKey":
        apikey = root.find("APIKey")
        s["ref"] = apikey.get("ref", "") if apikey is not None else ""
    elif t == "Quota":
        allow = root.find("Allow")
        s["count"] = int((allow.get("count") if allow is not None else None) or _text(root, "Allow") or 0) or None
        s["interval"] = int(_text(root, "Interval", "1") or 1)
        s["time_unit"] = _text(root, "TimeUnit", "minute").lower()
        s["identifier_ref"] = (root.find("Identifier").get("ref", "") if root.find("Identifier") is not None else "")
    elif t == "SpikeArrest":
        s["rate"] = _text(root, "Rate")
        s["identifier_ref"] = (root.find("Identifier").get("ref", "") if root.find("Identifier") is not None else "")
    elif t == "AssignMessage":
        s["assign_to"] = (root.find("AssignTo").text or "").strip() if root.find("AssignTo") is not None \
            and root.find("AssignTo").text else ""
        for action in ("Add", "Set", "Remove"):
            hdrs = [h.get("name") for h in root.findall(f"{action}/Headers/Header") if h.get("name")]
            qps = [q.get("name") for q in root.findall(f"{action}/QueryParams/QueryParam") if q.get("name")]
            if hdrs:
                s[f"{action.lower()}_headers"] = {h.get("name"): (h.text or "").strip()
                                                  for h in root.findall(f"{action}/Headers/Header")} \
                    if action != "Remove" else hdrs
            if qps:
                s[f"{action.lower()}_query"] = qps
        if root.find("Set/Payload") is not None:
            s["sets_payload"] = True
    elif t == "CORS":
        s["allow_origins"] = _text(root, "AllowOrigins")
        s["allow_methods"] = _text(root, "AllowMethods")
    elif t == "ResponseCache":
        s["expiry_seconds"] = _text(root, "ExpirySettings/TimeoutInSec") or _text(root, "ExpirySettings/TimeoutInSeconds")
    elif t in ("JavaScript", "Javascript", "JavaCallout", "PythonScript", "ServiceCallout", "ExtensionCallout"):
        s["resource"] = _text(root, "ResourceURL") or _text(root, "HTTPTargetConnection/URL")
    return Policy(name=name, type=t, enabled=root.get("enabled", "true") != "false", settings=s,
                  display_name=_text(root, "DisplayName"))


# --------------------------------------------------------------------------- parse

def parse_bundle(source: str | Path | bytes) -> ProxyBundle:
    files = _read_files(source)
    top = [k for k in files if "/" not in k]
    if not top:
        raise ValueError("not an Apigee proxy bundle: no apiproxy/<name>.xml")
    meta = _xml(files[top[0]])
    name = meta.get("name") or Path(top[0]).stem

    policies: dict[str, Policy] = {}
    for path, data in files.items():
        if path.startswith("policies/"):
            root = _xml(data)
            pname = root.get("name") or Path(path).stem
            policies[pname] = _policy(pname, root)

    proxies: list[ProxyEndpoint] = []
    for path, data in sorted(files.items()):
        if not path.startswith("proxies/"):
            continue
        root = _xml(data)
        flows = []
        for f in root.findall("Flows/Flow"):
            cond = _text(f, "Condition")
            method, pattern, match, why = parse_condition(cond)
            flows.append(Flow(name=f.get("name", ""), condition=cond, description=_text(f, "Description"),
                              request_policies=_steps(f, "Request"), response_policies=_steps(f, "Response"),
                              method=method, path_pattern=pattern, match=match, unparsed=why))
        pre = root.find("PreFlow")
        proxies.append(ProxyEndpoint(
            name=root.get("name") or Path(path).stem,
            base_path=_text(root, "HTTPProxyConnection/BasePath", "/"),
            preflow_request=_steps(pre, "Request"),
            preflow_response=_steps(pre, "Response"),
            flows=flows,
            route_targets=[_text(r, "TargetEndpoint") for r in root.findall("RouteRule") if _text(r, "TargetEndpoint")],
            virtual_hosts=[(v.text or "").strip() for v in root.findall("HTTPProxyConnection/VirtualHost") if v.text],
        ))

    targets: dict[str, TargetEndpoint] = {}
    for path, data in files.items():
        if not path.startswith("targets/"):
            continue
        root = _xml(data)
        tname = root.get("name") or Path(path).stem
        targets[tname] = TargetEndpoint(
            name=tname, url=_text(root, "HTTPTargetConnection/URL") or None,
            load_balancer_servers=[s.get("name", "") for s in root.findall("HTTPTargetConnection/LoadBalancer/Server")],
            request_policies=_steps(root.find("PreFlow"), "Request"),
        )

    return ProxyBundle(name=name, display_name=_text(meta, "DisplayName", name),
                       description=_text(meta, "Description"), revision=meta.get("revision", ""),
                       proxies=proxies, targets=targets, policies=policies)
