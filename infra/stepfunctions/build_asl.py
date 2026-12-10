"""Builds the two Step Functions definitions (Amazon States Language).

  api.asl.json    one API: spec checks -> manifest -> (gateway || provider) -> contract
                  -> DEV -> QA -> STAGE -> evidence. Each step is an ECS Fargate task running
                  `spec2proxy step`, so long steps (Claude agent, scans) have no 15-minute cap.
                  Steps already done are skipped by the task, so re-running the machine
                  resumes from the failed step.
  batch.asl.json  a batch: Map over APIs (MaxConcurrency 10, failures tolerated) -> one prod
                  approval (task token, 24h timeout -> backup approver) -> Map prod releases.

Run: python infra/stepfunctions/build_asl.py   (writes the JSON files next to this script)
`${...}` placeholders are substituted by infra/template.yaml (DefinitionSubstitutions).
${PipelineMode} is `aws` (real integrations) or `aws-pilot` (AWS orchestration and state,
stand-ins for Kong, GitHub and the quality gates). ${AssignPublicIp} is ENABLED when the
tasks run in public subnets without a NAT gateway.
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).parent

ECS_RETRY = [{
    "ErrorEquals": ["ECS.AmazonECSException", "ECS.AccessDeniedException", "States.HeartbeatTimeout"],
    "IntervalSeconds": 30, "MaxAttempts": 2, "BackoffRate": 2.0,
}]


def ecs_task(command: list[str], next_state: str | None, catch_to: str | None = "ApiFailed",
             timeout: int = 4 * 3600) -> dict:
    state = {
        "Type": "Task",
        "Resource": "arn:aws:states:::ecs:runTask.sync",
        "TimeoutSeconds": timeout,
        "Parameters": {
            "Cluster": "${ClusterArn}",
            "TaskDefinition": "${TaskDefinitionArn}",
            "LaunchType": "FARGATE",
            "NetworkConfiguration": {"AwsvpcConfiguration": {
                "Subnets": ["${SubnetIds}"], "SecurityGroups": ["${SecurityGroupIds}"], "AssignPublicIp": "${AssignPublicIp}"}},
            "Overrides": {"ContainerOverrides": [{
                "Name": "spec2proxy",
                "Command.$": "States.Array(" + ", ".join(command) + ")",
            }]},
        },
        "ResultPath": None,
        "Retry": ECS_RETRY,
    }
    if catch_to:
        state["Catch"] = [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": catch_to}]
    if next_state:
        state["Next"] = next_state
    else:
        state["End"] = True
    return state


def step_cmd(step: str) -> list[str]:
    return ["'spec2proxy'", "'--mode'", "'${PipelineMode}'", "'step'", "'--batch'", "$.batch_id", "'--api'", "$.api_id",
            "'--step'", f"'{step}'"]


def api_machine() -> dict:
    order = [("SpecChecks", "spec_checks"), ("ChangeManifest", "change_manifest")]
    after = [("ContractTests", "contract_tests"), ("DeployDev", "deploy_dev"), ("DeployQa", "deploy_qa"),
             ("DeployStage", "deploy_stage"), ("EvidencePack", "evidence_pack")]
    states: dict = {}
    states["SpecChecks"] = ecs_task(step_cmd("spec_checks"), "ChangeManifest")
    states["ChangeManifest"] = ecs_task(step_cmd("change_manifest"), "Tracks")
    states["Tracks"] = {
        "Type": "Parallel",
        "Comment": "Gateway and provider tracks run in parallel and must both pass",
        "Branches": [
            {"StartAt": "GatewayTrack", "States": {"GatewayTrack": ecs_task(step_cmd("gateway_track"), None, None)}},
            {"StartAt": "ProviderTrack", "States": {"ProviderTrack": ecs_task(step_cmd("provider_track"), None, None)}},
        ],
        "ResultPath": None,
        "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": "ApiFailed"}],
        "Next": after[0][0],
    }
    for i, (name, step) in enumerate(after):
        nxt = after[i + 1][0] if i + 1 < len(after) else "ApiReady"
        states[name] = ecs_task(step_cmd(step), nxt)
    states["ApiReady"] = {"Type": "Pass", "Parameters": {"api_id.$": "$.api_id", "status": "ready_for_approval"},
                          "End": True}
    # A failed API ends this execution successfully so the batch Map keeps going.
    # Its failed step and error are in the state DB; re-running resumes from that step.
    states["ApiFailed"] = {"Type": "Pass", "Parameters": {"api_id.$": "$.api_id", "status": "failed",
                                                          "error.$": "$.error"}, "End": True}
    return {"Comment": "Spec2Proxy: one API to STAGE", "StartAt": "SpecChecks", "States": states}


def lambda_task(fn: str, payload: dict, next_state: str | None, **extra) -> dict:
    s = {"Type": "Task", "Resource": "arn:aws:states:::lambda:invoke",
         "Parameters": {"FunctionName": fn, "Payload": payload}, "ResultSelector": {"body.$": "$.Payload"},
         "Retry": [{"ErrorEquals": ["Lambda.ServiceException", "Lambda.TooManyRequestsException"],
                    "IntervalSeconds": 5, "MaxAttempts": 3, "BackoffRate": 2.0}]}
    s.update(extra)
    if next_state:
        s["Next"] = next_state
    else:
        s["End"] = True
    return s


def batch_machine() -> dict:
    approval_payload = {"batch_id.$": "$.batch_id", "taskToken.$": "$$.Task.Token"}
    states = {
        "ListApis": lambda_task("${ApisToRunFn}", {"batch_id.$": "$.batch_id", "api_ids.$": "$.api_ids"},
                                "RunApis", ResultPath="$.todo"),
        "RunApis": {
            "Type": "Map",
            "Comment": "10 APIs in parallel; a failed API never blocks the batch",
            "ItemsPath": "$.todo.body.api_ids",
            "MaxConcurrency": 10,
            "ToleratedFailurePercentage": 100,
            "ItemSelector": {"batch_id.$": "$.batch_id", "api_id.$": "$$.Map.Item.Value"},
            "ItemProcessor": {
                "ProcessorConfig": {"Mode": "INLINE"},
                "StartAt": "RunApi",
                "States": {"RunApi": {
                    "Type": "Task", "Resource": "arn:aws:states:::states:startExecution.sync:2",
                    "Parameters": {"StateMachineArn": "${ApiStateMachineArn}",
                                   "Input": {"batch_id.$": "$.batch_id", "api_id.$": "$.api_id"}},
                    "OutputPath": "$.Output", "End": True}},
            },
            "ResultPath": "$.results",
            "Next": "WaitForApproval",
        },
        "WaitForApproval": lambda_task(
            "${RequestApprovalFn}.waitForTaskToken", approval_payload, "AnythingApproved",
            Resource="arn:aws:states:::lambda:invoke.waitForTaskToken", ResultSelector=None,
            ResultPath="$.approval", TimeoutSeconds=86400,
            Catch=[{"ErrorEquals": ["States.Timeout"], "ResultPath": "$.timeout", "Next": "WaitForBackupApproval"}]),
        "WaitForBackupApproval": lambda_task(
            "${RequestApprovalFn}", {**approval_payload, "escalate": True}, "AnythingApproved",
            Resource="arn:aws:states:::lambda:invoke.waitForTaskToken", ResultSelector=None,
            ResultPath="$.approval", TimeoutSeconds=86400,
            Catch=[{"ErrorEquals": ["States.Timeout"], "ResultPath": "$.timeout", "Next": "ApprovalExpired"}]),
        "AnythingApproved": {
            "Type": "Choice",
            "Choices": [{"Variable": "$.approval.approved[0]", "IsPresent": True, "Next": "ReleaseApis"}],
            "Default": "Finalize",
        },
        "ReleaseApis": {
            "Type": "Map",
            "Comment": "Prod release behind a flag, 5% -> 100%, auto-rollback on smoke failure",
            "ItemsPath": "$.approval.approved",
            "MaxConcurrency": 10,
            "ToleratedFailurePercentage": 100,
            "ItemSelector": {"batch_id.$": "$.batch_id", "api_id.$": "$$.Map.Item.Value"},
            "ItemProcessor": {
                "ProcessorConfig": {"Mode": "INLINE"},
                "StartAt": "Release",
                "States": {"Release": ecs_task(
                    ["'spec2proxy'", "'--mode'", "'${PipelineMode}'", "'release'", "'--batch'", "$.batch_id", "'--api'", "$.api_id"],
                    None, None, timeout=3 * 3600)},
            },
            "ResultPath": None,
            "Next": "Finalize",
        },
        "Finalize": lambda_task("${FinalizeFn}", {"batch_id.$": "$.batch_id"}, None, ResultPath="$.summary"),
        "ApprovalExpired": lambda_task("${FinalizeFn}", {"batch_id.$": "$.batch_id"}, "ExpiredFail",
                                       ResultPath="$.summary"),
        "ExpiredFail": {"Type": "Fail", "Error": "ApprovalExpired",
                        "Cause": "Neither the API Owner nor the backup approver answered in time"},
    }
    # waitForTaskToken tasks return the SendTaskSuccess output directly
    for k in ("WaitForApproval", "WaitForBackupApproval"):
        states[k].pop("ResultSelector")
        states[k]["Parameters"]["FunctionName"] = "${RequestApprovalFn}"
    return {"Comment": "Spec2Proxy: a batch of up to 50 APIs", "StartAt": "ListApis", "States": states}


def main() -> None:
    (HERE / "api.asl.json").write_text(json.dumps(api_machine(), indent=2) + "\n")
    (HERE / "batch.asl.json").write_text(json.dumps(batch_machine(), indent=2) + "\n")


if __name__ == "__main__":
    main()
