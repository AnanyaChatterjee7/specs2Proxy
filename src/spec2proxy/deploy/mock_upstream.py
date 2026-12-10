"""Upstream stand-in: answers every spec operation with a response built from the spec.

Used behind a real Kong when the provider service isn't deployed yet (local Kong, pilots),
so the gateway's smoke tests have something spec-shaped to reach. Requests arrive as
/{api_id}{base path}{operation path}, matching an upstream_url_template of
http://<host>:<port>/{api}. Each response is the first 2xx response the operation declares,
with a body built from its schema (examples, enums and formats are honoured).

It is not the provider: it does not keep state or check requests. Point the environment's
upstream_url_template at the real provider once it is deployed.

Run it:  spec2proxy mock-upstream samples/specs --port 8780
"""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..spec.loader import api_id_of, base_path, iter_operations, load_spec, resolve_ref

FORMAT_EXAMPLES = {
    "uuid": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "date-time": "2026-01-01T00:00:00Z",
    "date": "2026-01-01",
    "email": "user@example.com",
    "uri": "https://example.com",
}


def example_for(spec: dict[str, Any], schema: Any, depth: int = 0) -> Any:
    schema = resolve_ref(spec, schema or {})
    if depth > 12 or not isinstance(schema, dict):
        return None
    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    if schema.get("enum"):
        return schema["enum"][0]
    for combo in ("allOf", "oneOf", "anyOf"):
        if schema.get(combo):
            if combo == "allOf":
                out: dict[str, Any] = {}
                for part in schema["allOf"]:
                    v = example_for(spec, part, depth + 1)
                    if isinstance(v, dict):
                        out.update(v)
                return out
            return example_for(spec, schema[combo][0], depth + 1)
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if t == "object" or "properties" in schema:
        return {name: example_for(spec, sub, depth + 1) for name, sub in (schema.get("properties") or {}).items()}
    if t == "array":
        n = max(1, int(schema.get("minItems", 1)))
        return [example_for(spec, schema.get("items"), depth + 1) for _ in range(n)]
    if t == "integer":
        return int(schema.get("minimum", 1))
    if t == "number":
        return float(schema.get("minimum", 1))
    if t == "boolean":
        return True
    fmt = schema.get("format")
    if fmt in FORMAT_EXAMPLES:
        return FORMAT_EXAMPLES[fmt]
    return "example"


class Route:
    def __init__(self, spec: dict[str, Any], api_id: str, method: str, path: str, op: dict[str, Any]):
        self.spec, self.api_id, self.method = spec, api_id, method.upper()
        pattern = re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path))
        self.regex = re.compile(f"^/{re.escape(api_id)}{re.escape(base_path(spec))}{pattern}/?$")
        self.op = op

    def response(self) -> tuple[int, Any]:
        responses = {str(k): v for k, v in (self.op.get("responses") or {}).items()}
        code = next((c for c in sorted(responses) if c.startswith("2")), "200")
        resp = resolve_ref(self.spec, responses.get(code) or {})
        content = (resp.get("content") or {}).get("application/json") or next(iter((resp.get("content") or {}).values()), None)
        if not content:
            return int(code), None
        if "example" in content:
            return int(code), content["example"]
        return int(code), example_for(self.spec, content.get("schema"))


def load_routes(paths: list[str | Path]) -> list[Route]:
    routes = []
    for p in paths:
        p = Path(p)
        files = sorted(x for x in p.iterdir() if x.suffix in (".yaml", ".yml", ".json")) if p.is_dir() else [p]
        for f in files:
            spec = load_spec(f)
            api = api_id_of(spec, f.stem)
            routes += [Route(spec, api, o.method, o.path, o.op) for o in iter_operations(spec)]
    return routes


def make_handler(routes: list[Route]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Spec2ProxyUpstreamStandIn/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            if getattr(self.server, "verbose", False):
                super().log_message(fmt, *args)

        def _handle(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            match = next((r for r in routes if r.method == self.command and r.regex.match(path)), None)
            status, body = (404, {"code": "NOT_FOUND", "message": f"no operation for {self.command} {path}"}) \
                if match is None else match.response()
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if data:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Spec2Proxy-Upstream", "stand-in")
            self.end_headers()
            if data and self.command != "HEAD":
                self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _handle

    return Handler


def serve(routes: list[Route], host: str = "127.0.0.1", port: int = 8780, background: bool = False,
          verbose: bool = False) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(routes))
    server.verbose = verbose  # type: ignore[attr-defined]
    if background:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return server
