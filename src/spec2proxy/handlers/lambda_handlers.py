"""Lambda handlers used by the Step Functions state machines (infra/stepfunctions).

Long-running steps (provider agent, quality gates, deploys) run as ECS tasks with
`spec2proxy step ...`, so they are not bound by the Lambda 15-minute limit. These
handlers cover the short control steps: creating batches, the approval gate with its
task token, recording decisions and listing work for the Map states.
"""
from __future__ import annotations

import json
import os
from typing import Any

from ..factory import build_services
from ..models import ApiStatus
from ..orchestrator.batch import BatchRunner

_runner: BatchRunner | None = None


def runner() -> BatchRunner:
    global _runner
    if _runner is None:
        # SPEC2PROXY_MODE: aws (real integrations) or aws-pilot (stand-ins), set by the SAM template.
        _runner = BatchRunner(build_services(os.environ.get("SPEC2PROXY_MODE", "aws"), work_dir=os.environ.get("SPEC2PROXY_WORK_DIR", "/tmp/spec2proxy")))
    return _runner


def create_batch(event: dict[str, Any], _ctx=None) -> dict[str, Any]:
    """event: {"items": [{"spec": "s3-or-local-path", "baseline": optional}]} -> batches with API ids."""
    batches = runner().create_batches(event["items"])
    return {"batches": [{"batch_id": b.batch_id, "api_ids": b.api_ids} for b in batches]}


def apis_to_run(event: dict[str, Any], _ctx=None) -> dict[str, Any]:
    """APIs in a batch that still need work (pending, failed or rejected and retried)."""
    r = runner()
    only = set(event.get("api_ids") or [])
    runs = r.svc.store.list_apis(event["batch_id"])
    todo = [x.api_id for x in runs if x.status in (ApiStatus.PENDING, ApiStatus.FAILED, ApiStatus.RUNNING)
            and (not only or x.api_id in only)]
    return {"batch_id": event["batch_id"], "api_ids": todo}


def request_approval(event: dict[str, Any], _ctx=None) -> dict[str, Any]:
    """Invoked with .waitForTaskToken for one gate: event.gate is "subscription" (Associate
    Director / Director) or "prod" (API Owners, the default). Stores the token on the gate's
    open approvals and notifies the approvers (or the backups when event.escalate is true).
    Nothing to decide (gate switched off, or no API reached it): answers straight away."""
    r = runner()
    batch_id, token, gate = event["batch_id"], event["taskToken"], event.get("gate", "prod")
    if event.get("escalate"):
        r.escalate_expired(batch_id)
        batch = r.svc.store.get_batch(batch_id)
        for ap in batch.approvals:
            if ap.get("decision") is None and ap.get("gate", "prod") == gate:
                ap["escalated"] = True
    else:
        batch = r.request_approval(batch_id, gate)
    open_aps = [a for a in batch.approvals if a.get("decision") is None and a.get("gate", "prod") == gate]
    if not open_aps:
        _send_success(token, {"batch_id": batch_id, "gate": gate, "approved": _passed(r, batch_id, gate),
                              "nothing_to_approve": True})
        return {"ok": True}
    for ap in open_aps:
        ap["task_token"] = token
    r.svc.store.put_batch(batch)
    _notify(batch_id, open_aps, batch.evidence_path)
    return {"ok": True}


def _passed(r: BatchRunner, batch_id: str, gate: str) -> list[str]:
    return r.subscribed_unapproved(batch_id) if gate == "subscription" else r.approved_unreleased(batch_id)


def decide(event: dict[str, Any], _ctx=None) -> dict[str, Any]:
    """Called by the approval UI/API: {"batch_id", "approver", "approve": bool, "comment"}.
    Decides whichever gate is open (subscription first, then prod). The approver identity
    must come from the authenticated caller, not the request body, when this is exposed
    through API Gateway."""
    r = runner()
    batch_id = event["batch_id"]
    gate = r.open_gate(batch_id)
    tokens = {a.get("task_token") for a in r.svc.store.get_batch(batch_id).approvals
              if a.get("decision") is None and a.get("gate", "prod") == gate}
    batch = r.decide(batch_id, event["approver"], bool(event["approve"]), event.get("comment", ""), release=False)
    if not any(a.get("decision") is None and a.get("gate", "prod") == gate for a in batch.approvals):
        for t in filter(None, tokens):
            _send_success(t, {"batch_id": batch_id, "gate": gate, "approved": _passed(r, batch_id, gate)})
    return {"batch_id": batch_id, "gate": gate, "status": batch.status.value}


def release_api(event: dict[str, Any], _ctx=None) -> dict[str, Any]:
    run = runner().release_one(event["batch_id"], event["api_id"])
    return {"api_id": run.api_id, "status": run.status.value}


def finalize(event: dict[str, Any], _ctx=None) -> dict[str, Any]:
    return runner().status(event["batch_id"])


def _send_success(token: str, output: dict[str, Any]) -> None:
    import boto3

    boto3.client("stepfunctions").send_task_success(taskToken=token, output=json.dumps(output))


def _notify(batch_id: str, approvals: list[dict[str, Any]], evidence: str | None) -> None:
    topic = os.environ.get("SPEC2PROXY_APPROVAL_TOPIC_ARN")
    if not topic:
        return
    import boto3

    for ap in approvals:
        who = ap["backup_approver"] if ap.get("escalated") else ap["approver"]
        boto3.client("sns").publish(
            TopicArn=topic, Subject=f"Spec2Proxy: prod approval needed for batch {batch_id}",
            Message=json.dumps({"to": who, "batch_id": batch_id, "apis": ap["api_ids"], "evidence": evidence,
                                "escalated": bool(ap.get("escalated")), "gate": ap.get("gate", "prod")}),
            MessageAttributes={"approver": {"DataType": "String", "StringValue": who}})
