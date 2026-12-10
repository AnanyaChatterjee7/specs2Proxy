"""State DB: tracks every API and batch, plus an append-only audit log.

SQLiteStore for local runs (file-backed, so `retry` and `approve` work across CLI calls).
DynamoStore for AWS (tables from infra/template.yaml).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from ..models import ApiRun, Batch


class StateStore(Protocol):
    def put_api(self, run: ApiRun) -> None: ...
    def get_api(self, batch_id: str, api_id: str) -> ApiRun: ...
    def list_apis(self, batch_id: str) -> list[ApiRun]: ...
    def put_batch(self, batch: Batch) -> None: ...
    def get_batch(self, batch_id: str) -> Batch: ...
    def audit(self, batch_id: str, api_id: str | None, event: str, detail: dict[str, Any] | None = None) -> None: ...
    def audit_log(self, batch_id: str) -> list[dict[str, Any]]: ...


class SQLiteStore:
    def __init__(self, path: str | Path = ".work/state.db"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        with self._lock:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS apis (batch_id TEXT, api_id TEXT, data TEXT, PRIMARY KEY (batch_id, api_id));
                CREATE TABLE IF NOT EXISTS batches (batch_id TEXT PRIMARY KEY, data TEXT);
                CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, batch_id TEXT,
                                                  api_id TEXT, event TEXT, detail TEXT);
            """)
            self._conn.commit()

    def _exec(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            cur = self._conn.execute(sql, args)
            rows = cur.fetchall()
            self._conn.commit()
            return rows

    def put_api(self, run):
        self._exec("INSERT OR REPLACE INTO apis VALUES (?,?,?)", (run.batch_id, run.api_id, json.dumps(run.to_dict(), default=str)))

    def get_api(self, batch_id, api_id):
        rows = self._exec("SELECT data FROM apis WHERE batch_id=? AND api_id=?", (batch_id, api_id))
        if not rows:
            raise KeyError(f"{batch_id}/{api_id} not found")
        return ApiRun.from_dict(json.loads(rows[0][0]))

    def list_apis(self, batch_id):
        return [ApiRun.from_dict(json.loads(r[0])) for r in
                self._exec("SELECT data FROM apis WHERE batch_id=? ORDER BY api_id", (batch_id,))]

    def put_batch(self, batch):
        self._exec("INSERT OR REPLACE INTO batches VALUES (?,?)", (batch.batch_id, json.dumps(batch.to_dict(), default=str)))

    def get_batch(self, batch_id):
        rows = self._exec("SELECT data FROM batches WHERE batch_id=?", (batch_id,))
        if not rows:
            raise KeyError(f"batch {batch_id} not found")
        return Batch.from_dict(json.loads(rows[0][0]))

    def list_batches(self) -> list[Batch]:
        return [Batch.from_dict(json.loads(r[0])) for r in self._exec("SELECT data FROM batches")]

    def audit(self, batch_id, api_id, event, detail=None):
        self._exec("INSERT INTO audit (ts, batch_id, api_id, event, detail) VALUES (?,?,?,?,?)",
                   (time.time(), batch_id, api_id, event, json.dumps(detail or {}, default=str)))

    def audit_log(self, batch_id):
        return [{"ts": r[0], "api_id": r[1], "event": r[2], "detail": json.loads(r[3])} for r in
                self._exec("SELECT ts, api_id, event, detail FROM audit WHERE batch_id=? ORDER BY id", (batch_id,))]


class DynamoStore:
    """DynamoDB: state table (pk=batch_id, sk=api_id; sk='#batch' holds the batch record)
    and audit table (pk=batch_id, sk=ts#uuid)."""

    BATCH_SK = "#batch"

    def __init__(self, state_table: str, audit_table: str, region: str | None = None):
        import boto3  # lazy

        ddb = boto3.resource("dynamodb", region_name=region)
        self.state = ddb.Table(state_table)
        self.audit_t = ddb.Table(audit_table)

    def put_api(self, run):
        self.state.put_item(Item={"batch_id": run.batch_id, "sk": run.api_id,
                                  "data": json.dumps(run.to_dict(), default=str), "status": run.status.value})

    def get_api(self, batch_id, api_id):
        item = self.state.get_item(Key={"batch_id": batch_id, "sk": api_id}).get("Item")
        if not item:
            raise KeyError(f"{batch_id}/{api_id} not found")
        return ApiRun.from_dict(json.loads(item["data"]))

    def list_apis(self, batch_id):
        from boto3.dynamodb.conditions import Key

        items, kwargs = [], {"KeyConditionExpression": Key("batch_id").eq(batch_id)}
        while True:
            resp = self.state.query(**kwargs)
            items += resp["Items"]
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return [ApiRun.from_dict(json.loads(i["data"])) for i in items if i["sk"] != self.BATCH_SK]

    def put_batch(self, batch):
        self.state.put_item(Item={"batch_id": batch.batch_id, "sk": self.BATCH_SK,
                                  "data": json.dumps(batch.to_dict(), default=str), "status": batch.status.value})

    def get_batch(self, batch_id):
        item = self.state.get_item(Key={"batch_id": batch_id, "sk": self.BATCH_SK}).get("Item")
        if not item:
            raise KeyError(f"batch {batch_id} not found")
        return Batch.from_dict(json.loads(item["data"]))

    def audit(self, batch_id, api_id, event, detail=None):
        import uuid

        self.audit_t.put_item(Item={"batch_id": batch_id, "sk": f"{time.time():.6f}#{uuid.uuid4().hex[:8]}",
                                    "api_id": api_id or "-", "event": event,
                                    "detail": json.dumps(detail or {}, default=str)})

    def audit_log(self, batch_id):
        from boto3.dynamodb.conditions import Key

        resp = self.audit_t.query(KeyConditionExpression=Key("batch_id").eq(batch_id))
        return [{"ts": float(i["sk"].split("#")[0]), "api_id": i["api_id"], "event": i["event"],
                 "detail": json.loads(i["detail"])} for i in resp["Items"]]
