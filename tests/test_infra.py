import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _check(sm, path):
    names = set(sm["States"])
    assert sm["StartAt"] in names, path
    for n, s in sm["States"].items():
        targets = [s.get("Next"), s.get("Default")] + [c["Next"] for c in s.get("Catch", [])] \
            + [c["Next"] for c in s.get("Choices", [])]
        for t in filter(None, targets):
            assert t in names, (path, n, t)
        assert s.get("End") or s.get("Next") or s["Type"] in ("Choice", "Fail", "Succeed"), (path, n)
        for b in s.get("Branches", []):
            _check(b, f"{path}/{n}")
        if "ItemProcessor" in s:
            _check(s["ItemProcessor"], f"{path}/{n}")


def test_state_machines_are_well_formed():
    for name in ("api", "api_steps", "batch"):
        _check(json.loads((ROOT / "infra/stepfunctions" / f"{name}.asl.json").read_text()), name)


def test_batch_map_runs_the_whole_batch_at_once_and_tolerates_failures():
    sm = json.loads((ROOT / "infra/stepfunctions/batch.asl.json").read_text())
    run = sm["States"]["RunApis"]
    assert run["MaxConcurrency"] == 50 and run["ToleratedFailurePercentage"] == 100
    assert sm["States"]["ReleaseApis"]["MaxConcurrency"] == 50
    assert sm["States"]["WaitForApproval"]["Catch"][0]["Next"] == "WaitForBackupApproval"


def test_one_fargate_task_per_api_with_capacity_retries():
    api = json.loads((ROOT / "infra/stepfunctions/api.asl.json").read_text())
    tasks = [s for s in api["States"].values() if s["Type"] == "Task"]
    assert len(tasks) == 1 and "run-api" in tasks[0]["Parameters"]["Overrides"]["ContainerOverrides"][0]["Command.$"]
    retry = tasks[0]["Retry"][0]
    assert retry["MaxAttempts"] >= 6 and retry["JitterStrategy"] == "FULL"
    assert api["States"]["Outcome"]["Choices"][0]["Next"] == "ApiReady"


# ---------------------------------------------------------------- AWS deploy shape

import yaml  # noqa: E402


class _CfnLoader(yaml.SafeLoader):
    pass


def _any_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _any_tag)


def _template(rel):
    return yaml.load((ROOT / rel).read_text(), Loader=_CfnLoader)


def test_sam_template_has_no_nat_and_a_budget():
    t = _template("infra/template.yaml")
    types = {r["Type"] for r in t["Resources"].values()}
    assert "AWS::EC2::NatGateway" not in types and "AWS::EC2::VPCEndpoint" not in types
    assert "AWS::Budgets::Budget" in types
    assert t["Parameters"]["BudgetLimit"]["Default"] == 12 and "BudgetEmail" in t["Parameters"]
    for name in ("ApiStateMachine", "BatchStateMachine"):
        subs = t["Resources"][name]["Properties"]["DefinitionSubstitutions"]
        assert subs["AssignPublicIp"] == "ENABLED" and "PipelineMode" in subs
    for name, r in t["Resources"].items():
        if r["Type"] == "AWS::Serverless::Function":
            assert r["Properties"]["PackageType"] == "Image", name
        if r["Type"] == "AWS::IAM::Role":
            assert "PermissionsBoundary" in r["Properties"], name


def test_state_machines_take_mode_and_public_ip_from_the_template():
    api = (ROOT / "infra/stepfunctions/api.asl.json").read_text()
    assert "${PipelineMode}" in api and "${AssignPublicIp}" in api and "'aws'" not in api


def test_bootstrap_role_trusts_only_this_repo():
    t = _template("infra/bootstrap/github-oidc-role.yaml")
    cond = t["Resources"]["DeployRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]
    assert cond["StringEquals"]["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    assert cond["StringLike"]["token.actions.githubusercontent.com:sub"] == [
        {"Sub": "repo:${GitHubRepoWithIds}:${AllowedRefs}"},
        {"Sub": "repo:${GitHubRepo}:${AllowedRefs}"},
    ]
    assert t["Parameters"]["GitHubRepo"]["Default"] == "AnanyaChatterjee7/specs2Proxy"
    stmts = t["Resources"]["DeployRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    create = next(s for s in stmts if s["Sid"] == "CreateBoundedRoles")
    assert "iam:PermissionsBoundary" in create["Condition"]["StringEquals"]
    assert not any(s["Effect"] == "Allow" and s["Action"] in ("*", ["*"]) for s in stmts)


def test_aws_pilot_mode_uses_stand_ins(monkeypatch, tmp_path):

    from spec2proxy import factory
    from spec2proxy.config import load_config

    created = {}

    class FakeDynamo:
        def __init__(self, state, audit, region):
            created.update(state=state, audit=audit, region=region)

    monkeypatch.setattr(factory, "DynamoStore", FakeDynamo)
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "REPLACE_ME")
    svc = factory.build_services("aws-pilot", load_config(ROOT / "config" / "spec2proxy.yaml"), tmp_path)
    assert created == {"state": "spec2proxy-state", "audit": "spec2proxy-audit", "region": "ap-south-1"}
    assert type(svc.deployer).__name__ == "DryRunDeployer" and type(svc.agent).__name__ == "DryRunAgent"
    assert type(svc.claude).__name__ == "OfflineClaude"
    assert svc.gateway_repo.remote is None


def test_deploy_workflow_names_every_image_function():
    import re
    t = _template("infra/template.yaml")
    image_fns = {
        name for name, r in t["Resources"].items()
        if r["Type"] == "AWS::Serverless::Function" and r["Properties"].get("PackageType") == "Image"
    }
    wf = (ROOT / ".github/workflows/deploy-aws.yml").read_text(encoding="utf-8")
    listed = set(re.search(r"for fn in ([A-Za-z ]+); do", wf).group(1).split())
    assert listed == image_fns


def test_budget_stop_covers_every_role_the_stack_runs_as():
    t = _template("infra/template.yaml")
    res = t["Resources"]
    action = res["BudgetStop"]["Properties"]
    assert action["ActionType"] == "APPLY_IAM_POLICY" and action["ApprovalModel"] == "AUTOMATIC"
    assert action["ActionThreshold"] == {"Type": "PERCENTAGE", "Value": 100}
    deny = res["BudgetDenyPolicy"]["Properties"]["PolicyDocument"]["Statement"][0]
    assert deny["Effect"] == "Deny" and deny["Action"] == "*"
    expected = {f"{n}Role" for n, r in res.items() if r["Type"] == "AWS::Serverless::Function"}
    expected |= {n for n, r in res.items() if r["Type"] == "AWS::IAM::Role"}
    roles = {r["Ref"] for r in action["Definition"]["IamActionDefinition"]["Roles"]}
    assert roles == expected


def test_teardown_needs_confirmation_and_is_manual_only():
    wf = yaml.safe_load((ROOT / ".github/workflows/teardown-aws.yml").read_text(encoding="utf-8"))
    assert list(wf[True]) == ["workflow_dispatch"]
    assert wf[True]["workflow_dispatch"]["inputs"]["confirm"]["required"] is True


def test_deploy_grants_named_iam_for_the_budget_deny_policy():
    # BudgetDenyPolicy has a fixed name (the budget action role may only attach
    # spec2proxy-*-budget-deny), and CloudFormation needs CAPABILITY_NAMED_IAM for that.
    wf = (ROOT / ".github/workflows/deploy-aws.yml").read_text()
    assert "CAPABILITY_NAMED_IAM" in wf


def test_kong_mode_runs_throwaway_gateways_beside_the_step_runner():
    t = _template("infra/template.yaml")
    assert "aws-kong" in t["Parameters"]["PipelineMode"]["AllowedValues"]
    task = t["Resources"]["KongStepTask"]["Properties"]
    c = {x["Name"]: x for x in task["ContainerDefinitions"]}
    assert {"sandbox-init", "postgres", "kong-dev", "kong-qa", "kong-stage", "kong-prod", "spec2proxy"} == set(c)
    env = {e["Name"]: e["Value"] for e in c["spec2proxy"]["Environment"]}
    assert env["SPEC2PROXY_CONFIG"].endswith("spec2proxy.aws-kong.yaml")
    # Admin ports must match config/spec2proxy.aws-kong.yaml
    from spec2proxy.config import load_config
    cfg = load_config(ROOT / "config/spec2proxy.aws-kong.yaml")
    for e in cfg.environments:
        kenv = {x["Name"]: x["Value"] for x in c[f"kong-{e.name}"]["Environment"]}
        assert kenv["KONG_ADMIN_LISTEN"] == e.kong_addr.replace("http://", ""), e.name
    for k in ("kong-dev", "kong-prod"):
        assert {"ContainerName": "postgres", "Condition": "HEALTHY"} in c[k]["DependsOn"]
        assert c[k]["Image"].startswith("public.ecr.aws/")
    for x in c.values():   # ECS limits: retries <= 10, start period <= 300 s
        hc = x.get("HealthCheck") or {}
        assert hc.get("Retries", 1) <= 10 and hc.get("StartPeriod", 0) <= 300, x["Name"]


def test_api_machine_reads_the_step_runner_exit_code_by_name():
    api = json.loads((ROOT / "infra/stepfunctions/api.asl.json").read_text())
    sel = api["States"]["RunPipeline"]["ResultSelector"]["exit_codes.$"]
    assert "spec2proxy" in sel


def test_demo_gateway_opens_only_one_ip_and_cleans_up():
    t = _template("infra/template.yaml")
    sg = t["Resources"]["DemoSecurityGroup"]["Properties"]
    assert "SecurityGroupIngress" not in sg   # inbound only while a demo runs, from one IP
    assert {"Key": "spec2proxy-demo", "Value": "true"} in sg["Tags"]
    for out in ("ClusterName", "KongTaskDefinition", "PublicSubnets", "DemoSecurityGroupId", "StepLogGroup"):
        assert out in t["Outputs"], out

    boot = _template("infra/bootstrap/github-oidc-role.yaml")
    stmts = boot["Resources"]["DeployRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    ingress = next(s for s in stmts if s.get("Sid") == "DemoGatewayIngress")
    assert ingress["Condition"] == {"StringEquals": {"aws:ResourceTag/spec2proxy-demo": "true"}}

    wf = (ROOT / ".github/workflows/demo-gateway.yml").read_text()
    assert "workflow_dispatch" in wf and "push:" not in wf and "schedule:" not in wf
    assert "{{ inputs.your_ip" not in wf and "{{ github.event.inputs.your_ip" not in wf  # never echoed
    assert "::add-mask::" in wf and "/32" in wf
    assert "if: always()" in wf and "revoke-security-group-ingress" in wf and "stop-task" in wf
    assert '"--minutes"' in wf and "demo-gateway" in wf
    assert wf.count("for port in 8443 8643 8765; do") == 2   # dev + stage + issuer, opened and revoked


def test_demo_gateway_command_and_samples_ship_in_the_image():
    from spec2proxy import cli

    assert (ROOT / "samples/specs/orders.yaml").exists() and (ROOT / "samples/specs/customers.yaml").exists()
    assert "COPY samples/specs ./samples/specs" in (ROOT / "Dockerfile").read_text()
    assert cli.cmd_demo_gateway.__doc__


def test_state_machines_run_the_task_family_so_waiting_batches_survive_a_redeploy():
    t = _template("infra/template.yaml")
    res = t["Resources"]
    fams = {res["StepTask"]["Properties"]["Family"]["Sub"], res["KongStepTask"]["Properties"]["Family"]["Sub"]}
    for name in ("BatchStateMachine", "ApiStateMachine"):
        subs = res[name]["Properties"]["DefinitionSubstitutions"]["TaskDefinitionArn"]["If"]
        assert {subs[1]["Sub"], subs[2]["Sub"]} == fams, name   # a family, not !Ref (a revision ARN)



def test_batch_machine_asks_the_subscription_approval_before_prod():
    sm = json.loads((ROOT / "infra/stepfunctions/batch.asl.json").read_text())
    st = sm["States"]
    assert st["RunApis"]["Next"] == "WaitForSubscriptionApproval"
    sub = st["WaitForSubscriptionApproval"]
    assert sub["Resource"].endswith("waitForTaskToken") and sub["Parameters"]["Payload"]["gate"] == "subscription"
    assert sub["Catch"][0]["Next"] == "WaitForBackupSubscriptionApproval"
    assert st["AnythingSubscribed"]["Choices"][0]["Next"] == "WaitForApproval"
    assert st["WaitForApproval"]["Parameters"]["Payload"]["gate"] == "prod"
