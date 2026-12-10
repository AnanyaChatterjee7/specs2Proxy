"""Infers request/response JSON schemas from Apigee trace (debug session) samples.

The bundle has no bodies, so schemas come from real traffic. Input is a list of samples,
either our simple shape or an Apigee debug-session export reduced to the same fields:

  [{"method": "GET", "path": "/orders/3fa8...", "status": 200,
    "request_body": {...} | null, "response_body": {...} | null}, ...]

`path` is the path suffix after the proxy base path. Samples are matched to operations by
path template. Required properties are the ones present in every sample; formats (uuid,
date-time, date, email, uri) are detected from values. Everything inferred is a guess that
the COE review confirms, and the import report says how many samples each schema came from.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URI = re.compile(r"^https?://")


def load_samples(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text())
    samples = data.get("samples", data) if isinstance(data, dict) else data
    return [s for s in samples if isinstance(s, dict) and s.get("method") and s.get("path")]


def template_regex(template: str) -> re.Pattern[str]:
    """/orders/{orderId}/items -> ^/orders/[^/]+/items/?$"""
    parts = re.split(r"(\{[^}]+\})", template)
    rx = "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts)
    return re.compile(f"^{rx}/?$")


def samples_for(samples: list[dict[str, Any]], method: str, template: str) -> list[dict[str, Any]]:
    rx = template_regex(template)
    return [s for s in samples if s["method"].upper() == method.upper() and rx.match(s["path"].split("?")[0])]


def _string_format(values: list[str]) -> str | None:
    for fmt, rx in (("uuid", _UUID), ("date-time", _DATETIME), ("date", _DATE), ("email", _EMAIL), ("uri", _URI)):
        if values and all(rx.match(v) for v in values):
            return fmt
    return None


def infer_schema(values: list[Any]) -> dict[str, Any]:
    """Merges the shapes of several JSON values into one schema."""
    values = [v for v in values if v is not None]
    if not values:
        return {}
    kinds = {type(v) for v in values}
    if kinds <= {dict}:
        keys: dict[str, list[Any]] = {}
        for v in values:
            for k, x in v.items():
                keys.setdefault(k, []).append(x)
        props = {k: infer_schema(xs) for k, xs in keys.items()}
        required = sorted(k for k in keys if all(k in v and v[k] is not None for v in values))
        out: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            out["required"] = required
        return out
    if kinds <= {list}:
        return {"type": "array", "items": infer_schema([x for v in values for x in v])}
    if kinds <= {bool}:
        return {"type": "boolean"}
    if kinds <= {int}:
        return {"type": "integer", "format": "int64" if any(abs(v) > 2**31 for v in values) else "int32"}
    if kinds <= {int, float}:
        return {"type": "number"}
    if kinds <= {str}:
        out = {"type": "string"}
        fmt = _string_format(values)
        if fmt:
            out["format"] = fmt
        distinct = sorted(set(values))
        # A small set of UPPER_CASE values repeated across samples looks like an enum.
        if not fmt and 1 < len(distinct) <= 6 and len(values) >= 2 * len(distinct) and \
                all(re.fullmatch(r"[A-Z][A-Z0-9_]*", v) for v in distinct):
            out["enum"] = distinct
        out["example"] = values[0]
        return out
    return {}  # mixed types: leave open for review
