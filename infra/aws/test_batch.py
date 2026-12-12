"""Post-deploy test batch: proves the deployed stack works end to end on AWS.

Uploads sample specs to the spec bucket, creates a batch with the CreateBatch Lambda, starts
the batch state machine and waits until it reaches the prod approval gate (every API through
DEV, QA and STAGE as Fargate tasks) or fails. Then prints each API's status, stops the
execution (nothing is released to prod) and exits non-zero if any API did not reach
ready_for_approval.

In PipelineMode=aws-pilot the external steps (provider agent, quality gates, Kong deploys,
smoke tests) are stand-ins, so this checks the AWS side: Step Functions, Fargate, Lambda,
DynamoDB, S3, IAM and networking.

With --leave-waiting the execution is left at the gate, and the script prints the DecideFn
test events that approve it (one per approver), so the approval path can be tried by hand.

Usage: python infra/aws/test_batch.py --stack spec2proxy-dev [--timeout-minutes 40] [--leave-waiting]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[2]
SPECS = [("orders", "samples/specs/orders.yaml", "samples/baselines/orders.yaml"),
         ("customers", "samples/specs/customers.yaml", None)]


def outputs(cfn, stack: str) -> dict[str, str]:
    st = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in st.get("Outputs", [])}


def invoke(lam, fn: str, payload: dict) -> dict:
    r = lam.invoke(FunctionName=fn, Payload=json.dumps(payload).encode())
    body = json.loads(r["Payload"].read() or b"{}")
    if r.get("FunctionError"):
        raise RuntimeError(f"{fn} failed: {json.dumps(body)[:2000]}")
    return body


def reached_approval(sfn, execution_arn: str) -> bool:
    pages = sfn.get_paginator("get_execution_history").paginate(executionArn=execution_arn, reverseOrder=True)
    for page in pages:
        for ev in page["events"]:
            d = ev.get("stateEnteredEventDetails")
            if d and d.get("name") in ("WaitForSubscriptionApproval", "WaitForApproval", "Finalize"):
                return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stack", required=True)
    ap.add_argument("--timeout-minutes", type=int, default=40)
    ap.add_argument("--leave-waiting", action="store_true",
                    help="leave the execution waiting at the approval gate and print how to approve it")
    a = ap.parse_args()

    session = boto3.session.Session()
    cfn, s3, lam, sfn = (session.client(x) for x in ("cloudformation", "s3", "lambda", "stepfunctions"))
    out = outputs(cfn, a.stack)
    bucket = out["SpecBucketName"]
    prefix = f"test-batches/{int(time.time())}"

    items = []
    for api, spec, baseline in SPECS:
        s3.upload_file(str(ROOT / spec), bucket, f"{prefix}/specs/{api}.yaml")
        item = {"spec": f"s3://{bucket}/{prefix}/specs/{api}.yaml"}
        if baseline:
            s3.upload_file(str(ROOT / baseline), bucket, f"{prefix}/baselines/{api}.yaml")
            item["baseline"] = f"s3://{bucket}/{prefix}/baselines/{api}.yaml"
        items.append(item)
    print(f"uploaded {len(items)} specs to s3://{bucket}/{prefix}/")

    created = invoke(lam, out["CreateBatchFunction"], {"items": items})
    batch = created["batches"][0]
    print(f"batch {batch['batch_id']}: {', '.join(batch['api_ids'])}")

    ex = sfn.start_execution(stateMachineArn=out["BatchStateMachineArn"], name=f"test-{batch['batch_id']}"[:80],
                             input=json.dumps({"batch_id": batch["batch_id"], "api_ids": batch["api_ids"]}))
    arn = ex["executionArn"]
    print(f"execution {arn}")

    deadline = time.time() + a.timeout_minutes * 60
    state = "RUNNING"
    while time.time() < deadline:
        state = sfn.describe_execution(executionArn=arn)["status"]
        if state != "RUNNING" or reached_approval(sfn, arn):
            break
        time.sleep(20)
    print(f"execution status: {state}")

    status = invoke(lam, out["FinalizeFunction"], {"batch_id": batch["batch_id"]})
    apis = status.get("apis", [])
    for x in apis:
        print(f"  {x.get('api_id'):<12} {x.get('status'):<20} {x.get('failed_step') or ''} {(x.get('error') or '')[:200]}")

    ok = apis and all(x.get("status") == "ready_for_approval" for x in apis)
    if a.leave_waiting and ok:
        def event(who: str) -> str:
            return "  " + json.dumps({"batch_id": batch["batch_id"], "approver": who, "approve": True,
                                      "comment": "approved from the console"})
        open_aps = [p for p in status.get("approvals", []) if p.get("decision") is None]
        sub = [p for p in open_aps if p.get("gate") == "subscription"]
        print("\nLeft WAITING. To approve, open Lambda > " + out["DecideFunction"]
              + " > Test and run each event below (set approve to false to reject):")
        if sub:
            print(" 1. API subscription approval (Associate Director / Director):")
            for p in sub:
                print(event(p["approver"]) + f"   # {p.get('level')}: {', '.join(p['api_ids'])}")
            print(" 2. Then the prod approval (API Owners):")
            for owner in sorted({x.get("owner") for x in apis if x.get("owner")}):
                print(event(owner))
        else:
            for p in open_aps:
                print(event(p["approver"]))
        print("TEST BATCH PASSED")
        return 0

    if sfn.describe_execution(executionArn=arn)["status"] == "RUNNING":
        sfn.stop_execution(executionArn=arn, cause="post-deploy test batch: stopped at the approval gates")
        print("stopped the execution at the approval gates (nothing released)")

    print("TEST BATCH PASSED" if ok else "TEST BATCH FAILED (see the step logs in CloudWatch: " + out.get("StepLogGroup", "") + ")")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
