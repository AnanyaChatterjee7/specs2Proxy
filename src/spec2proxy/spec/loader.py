"""OpenAPI loading and small helpers shared by the checks and generators."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import yaml

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


def load_spec(path: str | Path) -> dict[str, Any]:
    """Local path or s3://bucket/key (used when steps run as ECS tasks)."""
    if str(path).startswith("s3://"):
        import boto3  # lazy

        bucket, _, key = str(path)[5:].partition("/")
        text = boto3.client("s3").get_object(Bucket=bucket, Key=key)["Body"].read().decode()
    else:
        text = Path(path).read_text()
    if str(path).endswith(".json"):
        return json.loads(text)
    return yaml.safe_load(text)


@dataclass
class Operation:
    path: str
    method: str
    op: dict[str, Any]
    path_item: dict[str, Any]

    @property
    def operation_id(self) -> str:
        return self.op.get("operationId", "")

    @property
    def key(self) -> str:
        return f"{self.method.upper()} {self.path}"


def iter_operations(spec: dict[str, Any]) -> Iterator[Operation]:
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method in HTTP_METHODS:
            if method in item:
                yield Operation(path=path, method=method, op=item[method] or {}, path_item=item)


def resolve_ref(spec: dict[str, Any], node: Any) -> Any:
    """Resolve a local $ref (one level, repeated). Remote refs are not supported."""
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 20:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            raise ValueError(f"only local $refs are supported: {ref}")
        cur: Any = spec
        for part in ref[2:].split("/"):
            cur = cur[part.replace("~1", "/").replace("~0", "~")]
        node = cur
        seen += 1
    return node


def base_path(spec: dict[str, Any]) -> str:
    servers = spec.get("servers") or []
    if servers:
        url = servers[0].get("url", "")
        m = re.match(r"^(?:https?://[^/]+)?(/.*)?$", url)
        if m and m.group(1):
            return m.group(1).rstrip("/")
    return ""


def api_id_of(spec: dict[str, Any], fallback: str = "") -> str:
    info = spec.get("info") or {}
    raw = info.get("x-api-id") or fallback or info.get("title", "api")
    return re.sub(r"[^a-z0-9-]+", "-", str(raw).lower()).strip("-")


def major_version(spec: dict[str, Any]) -> int | None:
    v = str((spec.get("info") or {}).get("version", ""))
    m = re.match(r"^(\d+)\.", v)
    return int(m.group(1)) if m else None


def effective_security(spec: dict[str, Any], op: Operation) -> list[dict[str, list[str]]] | None:
    """Operation-level security overrides global. None means 'not declared anywhere'."""
    if "security" in op.op:
        return op.op["security"]
    if "security" in spec:
        return spec["security"]
    return None
